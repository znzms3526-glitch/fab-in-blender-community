// Compare the real WebView JS in a closed VM. Fake HTTP only, no cookies or login from the device.
const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const source=fs.readFileSync(require("node:path").join(__dirname,"fab_shelf/runtime/owned.js"),'utf8');
async function trial(shift,mode='added',count=24,rtt=250) {
  let elapsed=0, gate=0, user='a', quoted=false, serial=0, lastFinish=0;
  let calls={}, posts=0;
  let uid='x',acquired=false;
  let reactions={};
  // Simulate equal-duration requests. Promise.all dispatches 2 requests in the same round.
  let round=null;
  async function fetch(url,o={}){
    assert(url.startsWith('/i/'));
    if(!round)round=Promise.resolve().then(()=>{elapsed+=rtt;serial++;round=null});
    let out,tag;
    if(url.endsWith('users/me')){
      tag='account';out={uid:user,hasAcceptedBuyerTos:mode==='terms'?'pending':'accepted'};
    }else if(url.includes('listings-states?')){
      tag='batch';out=new URL(url,'https://www.fab.com').searchParams.getAll('listing_ids').map(uid=>({uid,acquired:mode==='owned'}));
    }else if(url.includes('listings-states/')){
      tag='one';out={uid,ownership:acquired?['ok']:[]};
      if(mode==='switch-before')user='b';
    }else if(url.endsWith('/prices-infos')){
      tag='price';quoted=true;out={offers:[{offerId:'offer',price:mode==='paid'?5:0}]};
      if(mode==='switch-quote')user='b';
    }else if(url.endsWith('/add-to-library')){
      tag='post';assert.equal(o.method,'POST');assert.ok(quoted&&user==='a');assert.ok(elapsed>=gate);
      if(posts)assert.ok(elapsed-lastFinish>=800);posts++;acquired=mode!=='uncertain';out={};
    }else{
      tag='detail';out={listingType:'3d-model',licenses:[{slug:'personal',offerId:'offer'}]};
    }
    calls[tag]=(calls[tag]||0)+1;
    await round;
    return {ok:true,status:200,text:async()=>JSON.stringify(out)};
  }
  const wait=async()=>{elapsed=Math.max(elapsed,gate)};
  const fn=vm.runInNewContext(source+';fabRequest',
     {location:{origin:'https://www.fab.com'},document:{cookie:'fab_csrftoken=fake'},URLSearchParams,fetch,wait});
  const ids=Array.from({length:count},(_,i)=>'asset'+i);
  const batch=await fn({op:'ownedBatch',uids:ids,account:'a'});
  for (uid of batch.available){
    acquired=quoted=false;
    const early=shift && elapsed<gate;
    if(early){
      const pre=await fn({op:'checkFree',uid,account:'a',prepare:true});
      assert.equal(pre.status,'awaitAccount');
      if(mode==='switch-in-gap')user='b';
    }
    await wait();
    const r=await fn({op:'submitFree',uid,account:'a',tier:'personal',recheckOwnership:!early});
    reactions[r.status]=(reactions[r.status]||0)+1;
    if(r.status==='added'){lastFinish=elapsed;gate=elapsed+800}
  }
  return {calls,serial,posts,reactions,simulatedSeconds:elapsed/1000};
}
async function allOwned({switchUser=false,limited=false,mixed=false}={}){
  let guards=0, pages=0;
  const fetch=async (url,opts)=>{
    assert.ok(!opts.method);
    let data;
    if(url==='/i/users/me'){
      guards++;
      data={uid:switchUser&&guards>1?'b':'a'};
    }else if(url.startsWith('/i/users/me/listings-states?')){
      data=[{uid:'x',acquired:true},{uid:'y',acquired:!mixed}];
    }else{
      const params=new URL(url,'https://www.fab.com').searchParams;
      assert.equal(params.get('cursor'),'page2');
      assert.equal(params.get('seller'),'Quixel Megascans');
      assert.equal(params.get('is_free'),'1');
      pages++;
      if(limited)return {ok:false,status:429,headers:{get:()=>'90'}};
      data={results:[{uid:'z',title:'Z'}],cursors:{next:'page3'}};
    }
    return {ok:true,text:async()=>JSON.stringify(data)};
  };
  const fn=vm.runInNewContext(source+';fabRequest',{location:{origin:'https://www.fab.com'},URLSearchParams,fetch});
  const res=await fn({op:'ownedBatch',uids:['x','y'],account:'a',range:'quixel',nextCursor:'page2'});
  assert.equal(guards,2);
  assert.equal(pages,mixed?0:1);
  assert.equal(res.nextPage?.next,mixed?undefined:'page3');
}
(async()=>{
  await allOwned();
  await allOwned({mixed:true});
  await assert.rejects(allOwned({limited:true}),/429 retry=90/);
  await assert.rejects(allOwned({switchUser:true}),/账号已变更/);
  const rows={};
  for(const mode of ['owned','terms','paid','switch-before','switch-quote','uncertain','added']){
    const a=await trial(false,mode),b=await trial(true,mode);
    assert.deepEqual(a.calls,b.calls);assert.deepEqual(a.reactions,b.reactions);
    if(!['uncertain','added'].includes(mode))assert.equal(a.posts+b.posts,0);
    rows[mode]=[a,b];
  }
  rows.timing=[];
  for(const delay of [100,250,400]){
    let before=await trial(false,'added',24,delay), after=await trial(true,'added',24,delay);
    rows.timing.push({delay,before:before.simulatedSeconds,after:after.simulatedSeconds,savedPercent:+(100*(1-after.simulatedSeconds/before.simulatedSeconds)).toFixed(1)});
  }
  assert.equal(rows.added[0].calls.account,98);
  const switched=await trial(true,'switch-in-gap',2);
  assert.equal(switched.posts,1);
  assert.equal(switched.reactions.beforeSubmitError,1);
  assert.ok(rows.timing.every(r=>r.after<r.before));
  console.log("PASS",rows.added,rows.timing);
})().catch(e=>{console.error(e);process.exitCode=1});
