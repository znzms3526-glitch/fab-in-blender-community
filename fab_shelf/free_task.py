"""An explicitly started, account-scoped free-library task."""
import hashlib
import sqlite3
import threading
import re
import time
from contextlib import closing
from pathlib import Path


def retry_after_seconds(error):
    if "HTTP 429" not in str(error):
        return None
    hint = re.search(r"retry=(\d+)", str(error))
    return max(1, int(hint[1])) if hint else 60


def _db_error_message(exc):
    msg = str(exc).lower()
    if any(word in msg for word in ("not a database", "malformed", "corrupt", "file is encrypted")):
        return f"本地入库记录已损坏，已保留原文件并停止，请检查或备份后再试：{exc}"
    return f"无法读取本地入库记录，已停止以保留原数据：{exc}"


def _table_columns(db, table):
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


def _require_columns(db, table, required):
    cols = _table_columns(db, table)
    if cols and not required.issubset(cols):
        raise ValueError(f"本地入库记录表 {table} 结构不受支持，已停止以保留原数据")
    return cols


def _read_checkpoint(db, repair=True):
    cols = _require_columns(db, "checkpoint", {"id", "cursor", "finished"})
    if not cols:
        if not repair:
            return "", False
        db.execute("CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, cursor TEXT, finished INTEGER)")
        db.execute("INSERT OR IGNORE INTO checkpoint(id, cursor, finished) VALUES(1,'',0)")
        db.commit()
        return "", False
    row = db.execute("SELECT cursor, finished FROM checkpoint WHERE id=1").fetchone()
    if row is None:
        if repair:
            try:
                db.execute("INSERT INTO checkpoint(id, cursor, finished) VALUES(1,'',0)")
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"本地入库记录表 checkpoint 结构不受支持，已停止以保留原数据：{exc}") from exc
            db.commit()
        return "", False
    cursor, finished = row
    cursor_ok = isinstance(cursor, str)
    finished_ok = type(finished) is int and finished in (0, 1)
    if not cursor_ok or not finished_ok:
        cursor = cursor if cursor_ok else ""
        finished = finished if (cursor_ok and finished_ok) else 0
        if repair:
            db.execute("UPDATE checkpoint SET cursor=?, finished=? WHERE id=1", (cursor, finished))
            db.commit()
        return cursor, bool(finished)
    return cursor, bool(finished)


def _ensure_schema(db):
    items_cols = _require_columns(db, "items", {"uid", "title", "status"})
    reasons_cols = _require_columns(db, "item_reasons", {"uid", "reason"})
    cp_cols = _require_columns(db, "checkpoint", {"id", "cursor", "finished"})
    if items_cols:
        db.execute("SELECT COUNT(*) FROM items").fetchone()
    if not items_cols:
        db.execute("CREATE TABLE IF NOT EXISTS items(uid TEXT PRIMARY KEY, title TEXT, status TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS items_status ON items(status)")
    # Keep old clients' three-column INSERTs valid when they share this download library.
    if not reasons_cols:
        db.execute("CREATE TABLE IF NOT EXISTS item_reasons(uid TEXT PRIMARY KEY, reason TEXT NOT NULL)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS remove_resolved_item_reason
               AFTER UPDATE OF status ON items WHEN OLD.status='manual' AND NEW.status<>'manual'
               BEGIN DELETE FROM item_reasons WHERE uid=OLD.uid; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS remove_deleted_item_reason AFTER DELETE ON items
               BEGIN DELETE FROM item_reasons WHERE uid=OLD.uid; END""")
    if not cp_cols:
        db.execute("CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, cursor TEXT, finished INTEGER)")
    _read_checkpoint(db, repair=True)
    # Both scans share entitlements and the task lock, never pagination.
    db.execute("""CREATE TABLE IF NOT EXISTS recent_scan(
        id INTEGER PRIMARY KEY, cursor TEXT, pages INTEGER, finished INTEGER, more INTEGER)""")
    db.execute("INSERT OR IGNORE INTO recent_scan VALUES(1,'',0,0,0)")
    db.execute("CREATE TABLE IF NOT EXISTS recent_items(uid TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS claim_cooldown(id INTEGER PRIMARY KEY, until_time REAL)")
    db.commit()


RECENT_PAGES = 5
UNCONFIRMED_LIMIT = 3


def _cooldown(db):
    row = db.execute("SELECT until_time FROM claim_cooldown WHERE id=1").fetchone()
    return row[0] if row else 0


def _scan_state(db, recent):
    if not recent:
        return _read_checkpoint(db, repair=True)
    cursor, pages, finished = db.execute("SELECT cursor,pages,finished FROM recent_scan WHERE id=1").fetchone()
    if not isinstance(cursor,str) or not isinstance(pages,int) or not 0 <= pages <= RECENT_PAGES or finished not in (0,1):
        raise ValueError("最近上新的进度异常，已保留原记录")
    return cursor, bool(finished)


def _save_page(db, recent, items, cursor):
    db.executemany("INSERT OR IGNORE INTO items(uid,title,status) VALUES(?,?,'pending')", items)
    if recent:
        db.executemany("INSERT OR IGNORE INTO recent_items VALUES(?)", [(uid,) for uid,_ in items])
        db.execute("""UPDATE recent_scan SET pages=pages+1,
                   cursor=CASE WHEN pages+1>=? THEN 'END' ELSE ? END,
                   more=(pages+1>=? AND ?!='') WHERE id=1""",
                   (RECENT_PAGES, cursor or "END", RECENT_PAGES, cursor))
    else:
        db.execute("UPDATE checkpoint SET cursor=? WHERE id=1",(cursor or "END",))
    db.commit()


class FreeTask:
    def __init__(self, gallery):
        self.gallery=gallery
        self.running=False
        self.pause=threading.Event()
        self.lock=threading.Lock()
        self.info={}
        self.path=None
        self.next_submit=0.0
        self._run_id=0
        self._local=threading.local()

    def _is_current_run(self, run_id=None):
        if run_id is None:
            run_id = getattr(self._local, "run_id", None)
        if run_id is None:
            return True
        return self._run_id == run_id

    def _update_info(self, run_id=None, **updates):
        with self.lock:
            if not self._is_current_run(run_id):
                return False
            for key, value in updates.items():
                if value is None:
                    self.info.pop(key, None)
                else:
                    self.info[key] = value
            return True

    def inspect(self, account, scope, tier):
        if scope not in {"all","quixel"} or tier not in {"personal","professional"}:
            raise ValueError("请选择范围与许可")
        path=self.gallery.cache/"free-tasks"/(hashlib.sha256((account["uid"]+scope+tier).encode()).hexdigest()+".db")
        path.parent.mkdir(parents=True,exist_ok=True)
        try:
            with closing(sqlite3.connect(path)) as db:
                _ensure_schema(db)
        except sqlite3.DatabaseError as exc:
            raise ValueError(_db_error_message(exc)) from exc
        return path

    def status(self,path=None):
        with self.lock:
            info=dict(self.info)
            running=self.running
            active_path=self.path
        if path is not None and path!=active_path:
            info={}
            running=False
        counts={}
        recent_pages=0
        recent_finished=more=False
        full_cursor=""
        cooldown=0
        path=path or active_path
        finished=False
        manual=[]
        if path:
            try:
                with closing(sqlite3.connect(path)) as db:
                    _require_columns(db, "items", {"uid", "title", "status"})
                    counts=dict(db.execute("SELECT status,count(*) FROM items GROUP BY status"))
                    manual = [dict(uid=uid, title=title, status=status, reason=reason or "")
                              for uid, title, status, reason in db.execute(
                                  """SELECT items.uid, title, status, reason FROM items
                                     LEFT JOIN item_reasons ON items.uid=item_reasons.uid AND status='manual'
                                     WHERE status IN ('manual','retry','verify') ORDER BY items.rowid DESC LIMIT 12""")]
                    full_cursor, finished = _read_checkpoint(db, repair=False)
                    if _table_columns(db,"recent_scan"):
                        recent_pages,recent_finished,more=db.execute(
                            "SELECT pages,finished,more FROM recent_scan WHERE id=1").fetchone()
                        cooldown=_cooldown(db)
            except sqlite3.DatabaseError as exc:
                raise ValueError(_db_error_message(exc)) from exc
        unresolved=sum(counts.get(key,0) for key in ("verify","retry","manual"))
        return dict(info,running=running,counts=counts,finished=finished,manual=manual,
                    fullStarted=bool(full_cursor),recentPages=recent_pages,recentFinished=bool(recent_finished),hasOlder=bool(more),
                    cooldownUntil=cooldown if cooldown>time.time() else 0,
                    settled=not (running or unresolved or counts.get("pending")))

    def start(self,account,scope,tier,retry_only=False,library_revision=None,*,mode="full",preflight=False):
        if retry_only:mode="verify"
        if mode not in ("full","recent","verify","reclaim"):
            raise ValueError("请选择扫描方式")
        with self.lock:
            if self.running:
                already_running=True
            else:
                already_running=False
                try:
                    path=self.inspect(account,scope,tier)
                except Exception as exc:
                    self.info["message"]=str(exc)
                    raise
                self._run_id+=1
                run_id=self._run_id
                self.path=path
                self.info=dict(account=account["name"],scope=scope,tier=tier,message="",mode=mode,
                               preflight=preflight is True and mode in ("full","recent"),pages=0,seen=0,newAdds=0)
                self.pause.clear()
                self.running=True
        if already_running:
            return self.status()
        try:
            self.gallery.pool.submit(self.run,account["uid"],scope,tier,path,retry_only,library_revision,run_id,mode,preflight)
        except Exception as exc:
            with self.lock:
                if self._run_id==run_id:
                    self.info["message"]=str(exc)
                    self.running=False
            raise
        return self.status()

    def request(self, **q):
        for attempt in range(3):
            if self.pause.is_set() or self.gallery.stop.is_set():
                raise InterruptedError
            try:
                result=self.gallery.api(q)
                self._update_info(message="")
                return result
            except ValueError as exc:
                transient=any(word in str(exc) for word in (
                    "响应格式异常","Failed to fetch","NetworkError","超时","HTTP 5","HTTP 408"))
                if not transient or attempt==2:raise
                self._update_info(message="Fab 暂时未返回有效结果，正在重试")
                self.pause.wait(2**attempt)


    def wait_limit(self, delay):
        self._update_info(retryAt=time.time()+delay, message="Fab 限流，等待恢复")
        try:
            if self.pause.wait(delay) or self.gallery.stop.is_set():
                raise InterruptedError
        finally:
            self._update_info(retryAt=None,message="")

    def back_off(self, db, exc):
        delay=retry_after_seconds(exc)
        if delay is None:raise exc
        self._local.limits+=1
        self._local.preflight=False
        self._update_info(preflight=False)
        if "retry=" not in str(exc):
            delay*=2**min(3,self._local.limits-1)
        db.execute("INSERT OR REPLACE INTO claim_cooldown VALUES(1,?)",(time.time()+delay,))
        db.commit()
        if self._local.limits>=3:
            raise ValueError("多次触发 Fab 限流，已暂停，请稍后继续")
        self.wait_limit(delay)
        db.execute("DELETE FROM claim_cooldown")
        db.commit()

    def process_item(self,db,uid,account,tier,recovering,batch_available,retry_only=False):
        # During the local spacing interval only start reads. The second account
        # guard runs in submitFree before any quote, even when a pause intervenes.
        prepared_at=None
        if (batch_available and not recovering and getattr(self._local,"preflight",False)
                and self.next_submit>time.monotonic()):
            prepared_at=time.monotonic()
            check=self.request(op="checkFree",uid=uid,account=account,prepare=True)
            if check["status"]=="owned":return "owned"
            if check["status"]!="awaitAccount":return "retry"
        recheck=batch_available and not recovering
        if not recheck:
            state=self.request(op="checkFree",uid=uid,account=account)["status"]
            if state=="owned":return "confirmed" if recovering else "owned"
            if state not in {"available","unknown"}:raise ValueError("Fab 结果未知")
            if recovering:
                # Only an explicit retry can replay a legacy/uncertain task after Fab confirms absence.
                if not retry_only or state!="available":return "verify"
                recheck=True
            if state=="unknown":return "retry"
        remaining=self.next_submit-time.monotonic()
        if remaining>0:self.pause.wait(remaining)
        if self.pause.is_set() or self.gallery.stop.is_set():raise InterruptedError
        if prepared_at is not None and time.monotonic()-prepared_at<=2.0:
            recheck=False
        db.execute("UPDATE items SET status='verify' WHERE uid=?",(uid,))
        db.commit()
        try:
            result=self.gallery.api(dict(op="submitFree",uid=uid,account=account,tier=tier,recheckOwnership=recheck))
        except ValueError as exc:
            if any(msg in str(exc) for msg in ("超时","Failed to fetch","NetworkError","响应格式异常","HTTP 5")):
                return "verify"
            raise
        status=result["status"]
        if recheck and status=="owned":return "confirmed" if recovering else "owned"
        if recheck and status=="retry":return "verify" if recovering else "retry"
        if recheck and status=="readSeparately":
            if recovering:return "verify"
            db.execute("UPDATE items SET status='retry' WHERE uid=?",(uid,))
            db.commit()
            return self.process_item(db,uid,account,tier,False,False)
        if status in {"beforeSubmitError","rejected"}:
            # The host confirmed either no POST or an explicit HTTP rejection.
            next_status="verify" if recovering else "retry"
            if status=="beforeSubmitError" and not recovering and not retry_only and any(
                    k in result.get("message","") for k in ("登录","账号","HTTP 401","HTTP 403")):
                next_status="pending"
            db.execute("UPDATE items SET status=? WHERE uid=?",(next_status,uid))
            db.commit()
            message=result.get("message","")
            if any(msg in message for msg in ("响应格式异常","HTTP 404","HTTP 400")):return next_status
            raise ValueError(message)
        if status not in {"added","confirmed","manual","verify"}:raise ValueError("Fab 结果未知")
        if status=="manual" and result.get("reason") in {"bundle","terms","no_free_offer"}:
            db.execute("INSERT OR REPLACE INTO item_reasons(uid,reason) VALUES(?,?)",(uid,result["reason"]))
        return status

    def run(self,account,scope,tier,path,retry_only=False,library_revision=None,run_id=None,mode="full",preflight=False):
        if retry_only:mode="verify"
        recent=mode=="recent"
        exceptions=mode in ("verify","reclaim")
        self._local.preflight=preflight is True and not exceptions
        self._local.limits=0
        prev_run_id=getattr(self._local,"run_id",None)
        self._local.run_id=run_id
        lockfile=None
        close_error=None
        try:
            with self.lock:
                if not self._is_current_run(run_id):
                    return
            from .desktop import lock_file
            lockfile=path.with_suffix(".lock").open("a+b")
            if not lockfile.tell():lockfile.write(b"0");lockfile.flush()
            lockfile.seek(0)
            try:lock_file(lockfile)
            except OSError:raise ValueError("其他窗口正在执行此任务")
            with closing(sqlite3.connect(path)) as db:
                _ensure_schema(db)
                delay=_cooldown(db)-time.time()
                if delay>0:
                    self._local.preflight=False
                    self._update_info(preflight=False)
                    self.wait_limit(delay)
                db.execute("DELETE FROM claim_cooldown")
                db.commit()
                _,finished=_scan_state(db,recent)
                if finished and not exceptions:
                    if recent:
                        db.execute("DELETE FROM recent_items")
                        db.execute("UPDATE recent_scan SET cursor='',pages=0,finished=0,more=0 WHERE id=1")
                    else:
                        db.execute("UPDATE checkpoint SET cursor='',finished=0 WHERE id=1")
                    db.commit()
                # A recent scan never drains the full scan's old backlog.
                states=("verify","retry","manual") if exceptions else ("verify","retry","pending")
                where="status IN ("+",".join("?" for _ in states)+")"
                if recent:where+=" AND uid IN (SELECT uid FROM recent_items)"
                pages=seen=added=0
                uncertain=[]
                # Revisit unresolved items on the next explicit run, never in a tight loop.
                db.execute("CREATE TEMP TABLE deferred(uid TEXT PRIMARY KEY)")
                batch_reads=True
                consecutive_retries=0
                seen_cursors=set()
                ahead=None
                while not self.pause.is_set() and not self.gallery.stop.is_set():
                    with self.lock:
                        if not self._is_current_run(run_id):
                            break
                    # Reconcile interrupted submissions first. Persist intent before the HTTP call.
                    batch=list(db.execute(
                        f"SELECT uid,status FROM items WHERE {where} AND uid NOT IN (SELECT uid FROM deferred) "
                        "ORDER BY (status='retry'),rowid LIMIT 25",states))
                    if exceptions and not batch:break
                    if batch:
                        last_batch=len(batch)<=24
                        batch=batch[:24]
                        rows=[r[0] for r in batch]
                        recovering={uid for uid,status in batch if status=="verify"}
                        try:
                            owned=set()
                            available=set()
                            if len(rows)>1 and batch_reads:
                                options={}
                                if self._local.preflight and last_batch:
                                    next_cursor,_=_scan_state(db,recent)
                                    if next_cursor and next_cursor!="END":
                                        options=dict(nextCursor=next_cursor,range=scope)
                                try:
                                    reply=self.request(op="ownedBatch",uids=rows,account=account,**options)
                                except ValueError as exc:
                                    if not any(msg in str(exc) for msg in ("响应格式异常","HTTP 400","HTTP 404")):raise
                                    # The per-item path checks ownership again before any submission.
                                    reply={"owned":[]}
                                owned=set(reply["owned"]).intersection(rows)
                                available=set(reply.get("available",())).intersection(rows)-owned
                                db.executemany("UPDATE items SET status=? WHERE uid=?",
                                               [("confirmed" if uid in recovering else "owned",uid) for uid in owned])
                                db.commit()
                                if reconciled := owned & recovering:
                                    self.gallery.mark_library_dirty(account,reconciled,library_revision)
                                if options and len(owned)==len(rows) and isinstance(reply.get("nextPage"),dict):
                                    ahead=(options["nextCursor"],reply["nextPage"])
                                # Little overlap: use the ordinary pre-submit check until the next page.
                                batch_reads=bool(owned or available)
                            for uid in rows:
                                if self.pause.is_set() or self.gallery.stop.is_set() or not self._is_current_run(run_id):break
                                if uid in owned:
                                    consecutive_retries=0
                                    continue
                                if mode=="verify":
                                    # Read-only, including legacy tasks and items explicitly absent on Fab.
                                    if uid not in available and self.request(op="checkFree",uid=uid,account=account)["status"]=="owned":
                                        db.execute("UPDATE items SET status=? WHERE uid=?",
                                                   ("confirmed" if uid in recovering else "owned",uid))
                                        self.gallery.mark_library_dirty(account,(uid,),library_revision)
                                    db.execute("INSERT OR IGNORE INTO deferred VALUES(?)",(uid,))
                                    db.commit()
                                    continue
                                status=self.process_item(db,uid,account,tier,uid in recovering,uid in available,mode=="reclaim")
                                if status in {"retry","verify","manual"}:
                                    db.execute("INSERT OR IGNORE INTO deferred VALUES(?)",(uid,))
                                db.execute("UPDATE items SET status=? WHERE uid=?",(status,uid))
                                db.commit()
                                if status=="manual" and db.execute(
                                        "SELECT reason FROM item_reasons WHERE uid=?",(uid,)).fetchone()==("terms",):
                                    cursor,_=_scan_state(db,recent)
                                    if not exceptions and cursor=="END" and not db.execute(
                                            f"SELECT 1 FROM items WHERE {where} AND uid NOT IN (SELECT uid FROM deferred) LIMIT 1",states).fetchone():
                                        table="recent_scan" if recent else "checkpoint"
                                        db.execute(f"UPDATE {table} SET finished=1 WHERE id=1")
                                        db.commit()
                                    raise ValueError("请先在 Fab 确认适用条款，再继续入库并重试该项")
                                if status=="verify" and uid not in recovering:
                                    uncertain.append(uid)
                                    self._local.preflight=False
                                    self._update_info(preflight=False)
                                    if len(uncertain)>=UNCONFIRMED_LIMIT:
                                        found=set(self.request(op="ownedBatch",uids=uncertain,account=account)["owned"]).intersection(uncertain)
                                        if found:
                                            db.executemany("UPDATE items SET status='confirmed' WHERE uid=?",[(u,) for u in found])
                                            db.commit()
                                            self.gallery.mark_library_dirty(account,found,library_revision)
                                        if len(found)!=len(uncertain):
                                            raise ValueError("连续 3 次提交未确认，已暂停新增。请先只核验结果。")
                                        uncertain.clear()
                                elif status in {"added","confirmed"}:
                                    uncertain.clear()
                                consecutive_retries=consecutive_retries+1 if status=="retry" else 0
                                if consecutive_retries>=24:
                                    raise ValueError("连续 24 项无法核实，扫描已暂停。请在 Fab 官网检查登录和资产状态后继续。")
                                if status in {"added","confirmed"}:
                                    self.gallery.mark_library_dirty(account,(uid,),library_revision)
                                    if status=="added":
                                        added+=1
                                        self._update_info(newAdds=added)
                                        self.next_submit=time.monotonic()+.8
                        except ValueError as exc:
                            self.back_off(db,exc)
                            if len(uncertain)>=UNCONFIRMED_LIMIT:
                                raise ValueError("连续 3 次提交未确认，已暂停新增。请先只核验结果。")
                        continue
                    cursor,finished=_scan_state(db,recent)
                    if finished:break
                    if cursor=="END":
                        table="recent_scan" if recent else "checkpoint"
                        db.execute(f"UPDATE {table} SET finished=1 WHERE id=1")
                        db.commit()
                        break
                    try:
                        if ahead is not None and ahead[0]==cursor:
                            page=ahead[1]
                            ahead=None
                        else:
                            page=self.request(op="freePage",cursor=cursor,range=scope)
                    except ValueError as exc:
                        if cursor and "" not in seen_cursors and any(msg in str(exc) for msg in ("HTTP 400","HTTP 404")):
                            if recent:
                                db.execute("DELETE FROM recent_items")
                                db.execute("UPDATE recent_scan SET cursor='',pages=0,finished=0,more=0 WHERE id=1")
                            else:
                                db.execute("UPDATE checkpoint SET cursor='',finished=0 WHERE id=1")
                            db.commit()
                            continue
                        self.back_off(db,exc);continue
                    if not isinstance(page,dict) or not isinstance(page.get("items"),list):
                        raise ValueError("Fab 返回页格式异常")
                    next_cursor=page.get("next")
                    if next_cursor is None:
                        next_cursor=""
                    elif not isinstance(next_cursor,str):
                        raise ValueError("Fab 返回页码格式异常")
                    seen_cursors.add(cursor)
                    if next_cursor and next_cursor in seen_cursors:
                        raise ValueError("Fab 返回重复页码，已保存进度，请稍后继续")
                    batch_reads=True
                    if any(not isinstance(r,dict) or not isinstance(r.get("uid"),str) or not r["uid"] for r in page["items"]):
                        raise ValueError("Fab 返回页格式异常")
                    items=[(r["uid"],r.get("title") or "") for r in page["items"]]
                    _save_page(db,recent,items,next_cursor)
                    pages+=1
                    seen+=len(items)
                    self._update_info(pages=pages,seen=seen)
        except InterruptedError:pass
        except sqlite3.DatabaseError as exc:
            self._update_info(run_id,message=_db_error_message(exc))
        except Exception as exc:
            self._update_info(run_id,message=str(exc))
        finally:
            if lockfile is not None:
                try:
                    lockfile.close()
                except Exception as exc:
                    close_error=exc
            with self.lock:
                if self._is_current_run(run_id):
                    if close_error is not None and not self.info.get("message"):
                        self.info["message"]=str(close_error)
                    if self.pause.is_set() and not self.info.get("message"):
                        self.info["message"]="本轮已暂停，进度已保存。"
                    self.info.pop("retryAt",None)
                    self.running=False
            self._local.run_id=prev_run_id









