"""Offline acceptance of the real claim scheduler, with no signed-in session or network."""
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import patch
from collections import Counter
import tempfile
import sys
import sqlite3
import time

sys.path.insert(0,str(Path(__file__).resolve().parent))
from fab_shelf.free_task import FreeTask

class Fixture:
    def __init__(self, root, name):
        self.name = name
        self.events = []
        self.pause_at = None
        self.answer = "owned"
        self.pages = 50
        self.host = SimpleNamespace(cache=root, stop=Event(), api=self.api,mark_library_dirty=lambda *a:None)
        self.task = FreeTask(self.host)
        self.path = self.task.inspect(dict(uid=name),"quixel","personal")
        self.task.path = self.path

    def api(self, q):
        self.events.append(q)
        op=q["op"]
        if op=="freePage":
            i=int(q["cursor"] or 0)
            if i==self.pause_at:self.task.pause.set()
            return {"items":[dict(uid=str(i*24+j)) for j in range(24)],"next":str(i+1) if i+1<self.pages else ""}
        assert q["account"]==self.name
        if op=="ownedBatch":
            if self.answer=="all-fast":
                result=dict(owned=q["uids"])
                if q.get("nextCursor"):
                    i=int(q["nextCursor"])
                    assert i in range(1,5) and q["range"]=="quixel"
                    result["nextPage"]=dict(items=[dict(uid=str(i*24+j)) for j in range(24)],next=str(i+1))
                return result
            if self.answer=="owned":return dict(owned=q["uids"])
            return dict(owned=[],available=q["uids"])
        if op=="checkFree":
            if q.get("prepare"):
                if self.answer=="pause":self.task.pause.set()
                return dict(status="awaitAccount")
            return dict(status="available")
        assert op=="submitFree"
        if self.answer=="terms":return dict(status="manual",reason="terms")
        if self.answer=="login":return dict(status="beforeSubmitError",message="请先登录 Fab")
        if self.answer=="limit":return dict(status="rejected",message="Fab HTTP 429 retry=31")
        if self.answer=="pause":return dict(status="added")
        return dict(status=self.answer)

    def run(self,mode="full",fast=False):
        self.task.pause.clear()
        self.events.clear()
        self.task.info={}
        with patch.object(self.task.pause,"wait",return_value=False):
            self.task.run(self.name,"quixel","personal",self.path,mode=mode,preflight=fast)
        s=self.task.status()
        return s,Counter(q["op"] for q in self.events)

    def full(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT cursor,finished FROM checkpoint WHERE id=1").fetchone()

with tempfile.TemporaryDirectory() as td:
    root=Path(td)
    f=Fixture(root,"all-owned")
    s,n=f.run()
    assert n=={"freePage":50,"ownedBatch":50} and s["finished"] and s["counts"]=={"owned":1200},(n,s)
    assert f.run()[1]=={"freePage":50}
    s,n=f.run("recent")
    assert s["recentFinished"] and s["hasOlder"] and s["seen"]==120 and n=={"freePage":5},(s,n)
    assert f.full()==("END",1)
    print("1200 owned: full repeat 50 GET pages -> recent 5, no additional ownership calls")

    f=Fixture(root,"read-next")
    f.answer="all-fast"
    s,n=f.run("recent",True)
    assert s["recentFinished"] and s["recentPages"]==5 and s["counts"]=={"owned":120}
    assert n=={"freePage":1,"ownedBatch":5} and f.full()==("",0) and "nextCursor" not in f.events[-1]

    f=Fixture(root,"checkpoints")
    f.pause_at=8
    s,n=f.run()
    assert f.full()==("9",0) and s["counts"]["pending"]==24
    f.pause_at=1
    s,n=f.run("recent")
    assert s["recentPages"]==2 and not s["recentFinished"] and f.full()==("9",0)
    f=Fixture(root,"checkpoints")
    s,n=f.run("recent")
    assert n=={"freePage":3} and s["recentFinished"] and f.full()==("9",0) and s["counts"]["pending"]==24
    s,n=f.run()
    assert s["counts"]=={"owned":1200} and n["freePage"]==41 and s["finished"]
    assert f.task.status(f.task.inspect(dict(uid="other"),"all","personal"))["counts"]=={}

    f=Fixture(root,"unconfirmed")
    f.answer="verify"
    s,n=f.run()
    assert n["submitFree"]==3 and n["ownedBatch"]==2 and not s["finished"] and not s["settled"] and "3" in s["message"],s
    f.answer="added"
    s,n=f.run("verify")
    assert n=={"ownedBatch":1} and s["counts"]=={"verify":3,"pending":21},(s,n)
    s,n=f.run("reclaim")
    assert n["submitFree"]==3 and n["checkFree"]==3 and s["counts"]=={"added":3,"pending":21},s

    f=Fixture(root,"preflight")
    f.pages=1
    f.answer="added"
    s,n=f.run("recent",True)
    assert n=={"ownedBatch":1,"freePage":1,"submitFree":24,"checkFree":23} and s["newAdds"]==24 and s["settled"],(s,n)
    assert all(q.get("prepare") for q in f.events if q["op"]=="checkFree")
    assert [q["recheckOwnership"] for q in f.events if q["op"]=="submitFree"]==[True]+[False]*23
    f=Fixture(root,"pause")
    f.answer="pause"
    s,n=f.run("recent",True)
    assert n["submitFree"]==1 and s["counts"]=={"added":1,"pending":23} and not s["recentFinished"],s

    f=Fixture(root,"license")
    f.answer="terms"
    s,n=f.run()
    assert n["submitFree"]==1 and s["counts"]=={"manual":1,"pending":23} and "条款" in s["message"]
    s,n=f.run("verify")
    assert n=={"checkFree":1} and s["counts"]["manual"]==1
    f=Fixture(root,"login")
    f.answer="login"
    s,n=f.run()
    assert s["counts"]=={"pending":24} and "登录" in s["message"],s

    f=Fixture(root,"throttle")
    f.answer="limit"
    s,n=f.run("recent",True)
    assert n["submitFree"]==3 and not s["preflight"] and s["cooldownUntil"]>=time.time()+29 and "限流" in s["message"],(s,n)
    f=Fixture(root,"throttle")
    with patch.object(f.task.pause,"wait",return_value=True) as wait:
        f.task.run(f.name,"quixel","personal",f.path,mode="recent",preflight=True)
        assert wait.call_args.args[0]>28 and not f.events and not f.task.status()["preflight"]
    print("CLAIMS_0155_PASS checkpoints, verification, reclaims, cooldown, pause, login, terms, limits")
