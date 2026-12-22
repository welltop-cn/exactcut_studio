import json
from pathlib import Path
import subprocess


def test_project_switch_hides_old_content_and_ignores_out_of_order_responses():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const nodes={},pending=[],rendered=[],workspaceSaves=[];
let paused=0,released=0;
const video={dataset:{},pause(){paused++},removeAttribute(){},querySelectorAll(){return []},load(){released++}};
const ctx=vm.createContext({
 dirty:false,selectedId:'old',current:{id:'old'},batchCache:[],archivedView:false,
 assetKeys:'old',hookPreviews:new Map(),validationDismissed:false,prefetchTimer:0,
 previewObserver:{disconnect(){}},clearTimeout(){},cancelBatchLookups(){},stopOriginalDownloads(){},
 $:id=>nodes[id]||(nodes[id]={hidden:false,textContent:'',querySelectorAll:()=>[video]}),
 document:{querySelectorAll:()=>[video]},window:{confirm:()=>true},
 api:(path,data)=>path.endsWith('/hook-previews')?Promise.resolve({jobs:[]}):data?(workspaceSaves.push(data.batch_id),Promise.resolve({})):new Promise((resolve,reject)=>pending.push({resolve,reject})),
 renderBatches(){},showPage(name){nodes.page=name},renderEditor(){rendered.push(ctx.current.marker)},
 controls(){},renderRuntime(){},setTab(){},scheduleSourcePrefetch(){},refreshBatches:async()=>{},
 localStorage:{setItem(){}},history:{replaceState(){}},showEmptyWorkspace(){nodes.page='error'}
});
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('const previewRequests='),source.indexOf('function renderAssets(')),ctx);
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('let openingBatchId='),source.indexOf('function isoDate(')),ctx);
vm.runInContext(source.slice(source.indexOf('async function restoreHookPreviews('),source.indexOf('async function submitHookPreview(')),ctx);
const item=marker=>({id:'a',marker,runtime:{status:'draft'},assets:[]});
(async()=>{
 ctx.dirty=true;ctx.window.confirm=()=>false;
 await vm.runInContext("openBatch('a')",ctx);
 assert.equal(pending.length,0);assert.equal(paused,0);assert.equal(ctx.selectedId,'old');
 ctx.window.confirm=()=>true;
 const first=vm.runInContext("openBatch('a')",ctx);
 assert.notEqual(nodes.page,'workspace');
 assert.equal(nodes.page,'empty','old project must be hidden before network completes');
 assert.match(nodes.emptyWorkspaceTitle.textContent,/加载/);
 assert.equal(paused,1);assert.equal(released,1);
 assert.deepEqual(workspaceSaves,[],'workspace persistence must not compete with the detail request');
 const second=vm.runInContext("openBatch('b')",ctx);
 const third=vm.runInContext("openBatch('a')",ctx);
 pending[2].resolve(item('latest'));await third;
 pending[0].resolve(item('stale'));await first;
 pending[1].reject(Error('stale failure'));await second;
 assert.deepEqual(rendered,['latest']);assert.equal(ctx.current.marker,'latest');
 assert.deepEqual(workspaceSaves,['a'],'only a successful current navigation may save selection');
 const failed=vm.runInContext("openBatch('b')",ctx);
 pending[3].reject(Error('offline'));await assert.rejects(failed,/offline/);
 assert.equal(nodes.page,'error');
 assert.deepEqual(workspaceSaves,['a'],'failed navigation must not save an inaccessible selection');
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_visited_project_displays_before_network_and_keeps_edits_during_refresh():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const nodes={},pending=[],rendered=[];
const ctx=vm.createContext({dirty:false,selectedId:null,current:null,batchCache:[],archivedView:false,
 assetKeys:'',hookPreviews:new Map(),validationDismissed:false,prefetchTimer:0,previewObserver:null,
 clearTimeout(){},cancelBatchLookups(){},stopOriginalDownloads(){},$:id=>nodes[id]||(nodes[id]={querySelectorAll:()=>[]}),window:{confirm:()=>true},
 api:(path,data)=>path.endsWith('/hook-previews')?Promise.resolve({jobs:[]}):data?Promise.resolve({}):new Promise((resolve,reject)=>pending.push({path,resolve,reject})),
 renderBatches(){},showPage(name){nodes.page=name},renderEditor(){rendered.push(ctx.current.id)},
 controls(){},renderRuntime(){},setTab(){},scheduleSourcePrefetch(){},refreshBatches:async()=>{},
 localStorage:{setItem(){}},history:{replaceState(){}},showEmptyWorkspace(){nodes.page='error'}
});
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('const previewRequests='),source.indexOf('function renderAssets(')),ctx);
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('let openingBatchId='),source.indexOf('function isoDate(')),ctx);
vm.runInContext(source.slice(source.indexOf('async function restoreHookPreviews('),source.indexOf('async function submitHookPreview(')),ctx);
const item=(id,revision=1)=>({id,revision,draft:{text:'saved'},runtime:{status:'draft'},assets:[]});
(async()=>{
 let opening=vm.runInContext("openBatch('a')",ctx);pending[0].resolve(item('a'));await opening;
 opening=vm.runInContext("openBatch('b')",ctx);pending[1].resolve(item('b'));await opening;
 opening=vm.runInContext("openBatch('a')",ctx);
 assert.equal(nodes.page,'workspace','visited project must display without waiting for network');
 assert.equal(ctx.current.id,'a');assert.equal(rendered.at(-1),'a');
 ctx.current.draft.text='unsaved edit';ctx.dirty=true;
 pending[2].resolve(item('a',2));await opening;
 assert.equal(ctx.current.draft.text,'unsaved edit');assert.equal(ctx.current.revision,1);
 assert.equal(ctx.dirty,true,'revalidation must not discard edits or bypass revision conflicts');
 ctx.dirty=false;
 await vm.runInContext("warmBatch('c')",ctx); // Starts in background; does not await network.
 assert.equal(pending.length,4);
 opening=vm.runInContext("openBatch('c')",ctx);
 assert.equal(pending.length,4,'click must reuse the hover request');
 pending[3].resolve(item('c'));await opening;
 assert.equal(ctx.current.id,'c');
 opening=vm.runInContext("openBatch('a')",ctx);
 ctx.current=item('a',3);ctx.current.draft.text='saved while refreshing';
 pending[4].resolve(item('a',2));await opening;
 assert.equal(ctx.current.revision,3);assert.equal(ctx.current.draft.text,'saved while refreshing');
 opening=vm.runInContext("openBatch('c')",ctx);pending[5].reject(Error('deleted'));await assert.rejects(opening);
 assert.equal(nodes.page,'error','failed revalidation must hide inaccessible cached data');
 vm.runInContext("for(let i=0;i<12;i++)rememberBatch({id:'cache-'+i})",ctx);
 assert.equal(vm.runInContext('batchDetails.size',ctx),8,'cache memory must be bounded');
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_poll_does_not_update_a_project_during_or_after_a_new_switch():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
let resolveDetail,calls=0,renders=0;
const old={id:'a',revision:1,runtime:{updated_at:'2026-10-10T00:00:00Z'}};
const ctx=vm.createContext({polling:false,selectedId:'a',current:old,
 openingBatchId:'b',openingBatchRequest:1,busy:new Set(),dirty:false,
 refreshBatches:async()=>{},refreshQueue:async()=>{},prefetchSources:async()=>{},
 api:()=>{calls++;return new Promise(r=>resolveDetail=r)},$:()=>({}),
 renderRuntime(){renders++},renderEditor(){},refreshTiming(){},hookPreviews:new Map()});
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('async function poll('),source.indexOf('function renderSourcePrefetch(')),ctx);
(async()=>{
 await vm.runInContext('poll()',ctx);assert.equal(calls,0);
 ctx.openingBatchId=null;
 const pending=vm.runInContext('poll()',ctx);await new Promise(setImmediate);
 assert.equal(calls,1);
 ctx.openingBatchRequest+=2; // A -> B -> A while the old A poll is pending.
 resolveDetail({...old,revision:2});await pending;
 assert.equal(ctx.current,old);assert.equal(renders,0);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_slow_admin_sidebar_does_not_delay_selected_project_refresh():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
let finishList,renders=0;
const old={id:'a',revision:1,runtime:{updated_at:'2026-10-10T00:00:00Z'}};
const ctx=vm.createContext({polling:false,selectedId:'a',current:old,
 openingBatchId:null,openingBatchRequest:1,busy:new Set(),dirty:false,savedDraftBaseline:null,
 refreshBatches:()=>new Promise(r=>finishList=r),refreshQueue:async()=>{},prefetchSources:async()=>{},
 api:async()=>({...old,runtime:{updated_at:'2026-10-10T00:00:01Z'}}),$:()=>({}),
 renderRuntime(){renders++},renderEditor(){},refreshTiming(){},hookPreviews:new Map()});
vm.runInContext(source.split('\n').find(line=>line.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('async function poll('),source.indexOf('function renderSourcePrefetch(')),ctx);
(async()=>{
 const pending=vm.runInContext('poll()',ctx);await new Promise(setImmediate);
 assert.equal(renders,1,'selected project must update while admin sidebar is still pending');
 finishList();await pending;
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_rework_opens_editor_without_starting_or_copying_managed_project():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    handler = next(line for line in source.splitlines() if line.startswith("for(const id of ['cloneButton','reworkButton'])"))
    script = r'''
const assert=require('node:assert/strict'),nodes={},calls=[];
const $=id=>nodes[id]??={id};let dirty=false,selectedId='original',current={id:'original',media_managed:true},tab='progress';
const operation=async(button,fn)=>fn(),toast=()=>{};
const api=async(path,data)=>{calls.push({path,data});return {id:data.purpose==='repair'?'original':'copy',media_managed:true}};
const openBatch=async id=>{selectedId=id;current={id,media_managed:true};tab=id==='original'?'progress':'editor'};
const setTab=value=>tab=value;const controls=()=>{};
''' + handler + r'''
(async()=>{
 await nodes.reworkButton.onclick();assert.equal(tab,'editor');assert.equal(current.id,'original');
 assert.equal(calls.length,1);assert.equal(calls[0].data.purpose,'repair');
 await nodes.cloneButton.onclick();assert.equal(current.id,'copy');assert.equal(tab,'editor');
 assert.equal(calls[1].data.purpose,'copy');assert.ok(!calls.some(c=>c.path.endsWith('/start')));
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_runtime_revision_does_not_rebuild_unchanged_editor():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    code = next(line for line in source.splitlines() if line.startswith('async function refreshSelectedBatch('))
    script = r'''
const assert=require('node:assert/strict');let renders=0;
let current={id:'a',media_managed:true,revision:1,draft:{text:'saved'},runtime:{updated_at:'2026-10-11T00:00:00Z'}};
let savedDraftBaseline={id:'a',draft:JSON.stringify(current.draft)},selectedId='a',openingBatchId=null,openingBatchRequest=1,dirty=false;
const busy=new Set(),hookPreviews=new Map();let validationDismissed=false;
let response=structuredClone(current);response.revision=2;
const api=async()=>structuredClone(response),renderRuntime=()=>{},refreshTiming=()=>{},renderEditor=()=>renders++;
const rememberSavedDraft=item=>savedDraftBaseline={id:item.id,draft:JSON.stringify(item.draft)};
''' + code + r'''
(async()=>{
 await refreshSelectedBatch();assert.equal(renders,0);assert.equal(current.revision,2);
 response.revision=3;response.draft.text='external change';await refreshSelectedBatch();assert.equal(renders,1);
 dirty=true;current.draft.text='unsaved';response.revision=4;response.draft.text='another edit';await refreshSelectedBatch();
 assert.equal(current.draft.text,'unsaved');assert.equal(current.revision,3);assert.equal(renders,1);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_detail_poll_retains_sources_until_same_draft_source_refresh_returns():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    code = next(line for line in source.splitlines() if line.startswith('async function refreshSelectedBatch('))
    script = r'''
const assert=require('node:assert/strict');
let current={id:'a',media_managed:true,revision:1,draft:{drama_id:'101494'},runtime:{updated_at:'2026-10-11T00:00:00Z'},source_prefetch:{episodes:[{episode:'EP1',status:'ready'}]},timing_explanation:[{request_id:'R1'}]};
let savedDraftBaseline={id:'a',draft:JSON.stringify(current.draft)},selectedId='a',openingBatchId=null,openingBatchRequest=1,dirty=false;
const busy=new Set(),hookPreviews=new Map();let validationDismissed=false;
let response={...structuredClone(current),timing_explanation:[]};delete response.source_prefetch;
const api=async()=>structuredClone(response),seen=[],refreshTiming=()=>{},renderEditor=()=>{};
const renderRuntime=()=>seen.push(current.source_prefetch?.episodes[0]?.status);
const rememberSavedDraft=item=>savedDraftBaseline={id:item.id,draft:JSON.stringify(item.draft)};
''' + code + r'''
(async()=>{
 await refreshSelectedBatch();await refreshSelectedBatch();
 assert.deepEqual(seen,['ready','ready']);assert.equal(current.timing_explanation.length,1);
 response.revision=2;response.draft.drama_id='101495';await refreshSelectedBatch();
 assert.equal(current.source_prefetch,undefined);assert.equal(current.timing_explanation.length,0);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_scheduled_poll_slows_idle_and_stops_hidden_tabs():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    code = next((line for line in source.splitlines() if line.startswith('function scheduledPoll(')), '')
    assert code, 'Adaptive polling is missing'
    script = r'''
const assert=require('node:assert/strict');let now=100000,calls=0;const Date={now:()=>now};
const document={hidden:false};let current={runtime:{status:'review'}},batchCache=[];
const activeStatuses=['queued','downloading','indexing','producing','publishing'];
let openingBatchId=null;const poll=()=>{calls++};
''' + next(line for line in source.splitlines() if line.startswith('function pollInterval(')) + '\n' + code + r'''
scheduledPoll();assert.equal(calls,1);now+=3000;scheduledPoll();assert.equal(calls,1);
now+=12000;scheduledPoll();assert.equal(calls,2);
current.runtime.status='producing';now+=3000;scheduledPoll();assert.equal(calls,3);
document.hidden=true;now+=60000;scheduledPoll();assert.equal(calls,3);
document.hidden=false;scheduledPoll(true);assert.equal(calls,4);
current.runtime.status='review';current.source_prefetch={episodes:[{status:'downloading'}]};now+=3000;scheduledPoll();assert.equal(calls,5);
'''
    result = subprocess.run(['node', '-e', script], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_switch_defers_all_polling_and_recent_detail_only_skips_detail():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
let now=100000,list=0,queue=0,details=0;
const ctx=vm.createContext({Date:{now:()=>now,parse:Date.parse},document:{hidden:false},
 current:{id:'a',runtime:{status:'review'}},selectedId:'a',openingBatchId:'b',openingBatchRequest:1,
 batchCache:[],activeStatuses:['producing'],polling:false,busy:new Set(),
 refreshBatches:async()=>list++,refreshQueue:async()=>queue++,prefetchSources:async()=>{},
 api:async()=>{details++;throw Error('fixture')},$:()=>({})});
vm.runInContext(source.slice(source.indexOf('function pollInterval('),source.indexOf('async function feedbackPage(')),ctx);
(async()=>{
 await vm.runInContext('scheduledPoll(true)',ctx);await vm.runInContext('poll()',ctx);
 assert.equal(list,0);assert.equal(queue,0);assert.equal(details,0);
 ctx.openingBatchId=null;
 vm.runInContext("openBatch.lastDetail={id:'a',at:Date.now()}",ctx);
 await vm.runInContext('scheduledPoll()',ctx);
 assert.equal(list,1);assert.equal(queue,1);assert.equal(details,0);
 now+=15000;await vm.runInContext('scheduledPoll()',ctx);
 assert.equal(list,2);assert.equal(queue,2);assert.equal(details,1);
 // Active projects keep the existing three-second cadence.
 ctx.current.runtime.status='producing';now+=1000;
 vm.runInContext("openBatch.lastDetail={id:'a',at:Date.now()}",ctx);
 await vm.runInContext('refreshSelectedBatch()',ctx);assert.equal(details,1);
 now+=3000;await vm.runInContext('scheduledPoll()',ctx);assert.equal(details,2);
 vm.runInContext("openBatch.lastDetail={id:'a',at:Date.now()}",ctx);
 await assert.rejects(vm.runInContext('refreshSelectedBatch(true)',ctx));assert.equal(details,3,'conflict resync bypasses the recent-detail optimization');
})().catch(e=>{console.error(e);process.exit(1)});
'''
    # Function property avoids adding a global dependency to isolated poll consumers.
    script = script.replace("vm.runInContext(source.slice", "ctx.openBatch=function(){};\nvm.runInContext(source.slice")
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_switch_lookups_start_promptly_abort_and_discard_stale_results():
    source = (Path(__file__).resolve().parents[1] / 'exactcut/web/app.js').read_text()
    script = r'''
const vm=require('node:vm'),assert=require('node:assert/strict');
const source=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const timers=new Map(),calls=[],painted=[],sourcePainted=[],dialogPainted=[],nodes={};let timerId=0;
const ctx=vm.createContext({AbortController,dirty:false,selectedId:null,current:null,batchCache:[],archivedView:false,
 assetKeys:'',hookPreviews:new Map(),validationDismissed:false,prefetching:false,prefetchTimer:0,
 currentUser:{features:{material_fetch:true}},
 setTimeout:(fn,ms)=>{timers.set(++timerId,{fn,ms});return timerId},clearTimeout:id=>timers.delete(id),
 $:id=>nodes[id]??={querySelectorAll:()=>[],dataset:{}},window:{confirm:()=>true},
 api:(path,data,options)=>{if(!path.includes('/originals?')&&!path.endsWith('/sources'))return Promise.resolve({});
 return new Promise((resolve,reject)=>calls.push({path,data,signal:options?.signal,resolve,reject}))},
 renderBatches(){},showPage(){},renderEditor(){vm.runInContext('scheduleOriginalsLookup()',ctx)},
 renderRuntime(){},setTab(){},controls(){},stopPreviewLoads(){},stopOriginalDownloads(){},restoreHookPreviews(){},refreshBatches:async()=>{},
 localStorage:{setItem(){}},history:{replaceState(){}},showEmptyWorkspace(){},
 originalsTicket:0,refreshOriginalsPending(){},renderOriginalsList:data=>dialogPainted.push(data.marker),esc:String,
 enteredDramaId:()=>ctx.current.draft.drama_id,paintOriginalsAvailability(){},refreshTiming(){},
 renderSourcePrefetch(){sourcePainted.push(ctx.current.id)},
 rememberOriginals:(id,drama,data)=>painted.push([id,data.marker])});
vm.runInContext(source.split('\n').find(l=>l.startsWith('function rememberSavedDraft(')),ctx);
vm.runInContext(source.slice(source.indexOf('let openingBatchId='),source.indexOf('function isoDate(')),ctx);
vm.runInContext(source.slice(source.indexOf('let originalsController='),source.indexOf('function validDramaId(')),ctx);
for(const name of ['validDramaId','beginOriginalsLookup','scheduleOriginalsLookup','cancelBatchLookups','loadOriginals']){
 const line=source.split('\n').find(l=>l.startsWith('function '+name+'('));assert(line,name);vm.runInContext(line,ctx);
}
vm.runInContext(source.slice(source.indexOf('function scheduleSourcePrefetch('),source.indexOf('function changed(')),ctx);
const item=id=>({id,revision:1,draft:{drama_id:'101494',rows:[]},runtime:{status:'draft'},assets:[]});
const runTimers=ms=>{for(const [id,t] of [...timers])if(t.ms===ms){timers.delete(id);t.fn()}};
const tick=()=>new Promise(setImmediate);
(async()=>{
 for(let i=0;i<5;i++){
  ctx.next=item('p'+i);await vm.runInContext("openBatch(next.id)",Object.assign(ctx,{api:(path,data,options)=>{
   if(path==='/api/batches/'+ctx.next.id)return Promise.resolve(ctx.next);
   if(!path.includes('/originals?')&&!path.endsWith('/sources'))return Promise.resolve({});
   return new Promise((resolve,reject)=>calls.push({path,data,signal:options?.signal,resolve,reject}));
  }}));
  assert.equal(calls.filter(c=>c.path.includes('/originals?')).length,0,'rapid switching waits a 150ms dwell, not 600ms');assert([...timers.values()].every(t=>t.ms===150));
 }
 await vm.runInContext('prefetchSources()',ctx);assert.equal(calls.filter(c=>c.path.endsWith('/sources')).length,0,'poll cannot bypass the settle timer');
 runTimers(150);assert.equal(calls.filter(c=>c.path.endsWith('/sources')).length,1,'only settled project posts sources');
 const originals=calls.filter(c=>c.path.includes('/originals?'));assert.equal(originals.length,1,'only settled project queries originals');assert(originals[0].path.includes('/p4/'));
 for(const call of calls)call.resolve({marker:call.path,timing_explanation:[]});await tick();
 assert.equal(painted.length,1);assert.equal(painted[0][0],'p4');assert.deepEqual(sourcePainted,['p4']);
 // Input still waits 600ms, and navigation cancels an outstanding sources POST.
 const before=calls.length;ctx.current.draft.drama_id='101606';vm.runInContext('scheduleOriginalsLookup();scheduleSourcePrefetch()',ctx);
 assert.equal(calls.length,before);assert([...timers.values()].every(t=>t.ms===600));
 runTimers(600);assert.equal(calls.length,before+2);
 const oldSources=calls.at(-1);vm.runInContext("cancelBatchLookups();selectedId='elsewhere'",ctx);
 assert(oldSources.signal.aborted);ctx.selectedId='p4';
 const freshSource=vm.runInContext('prefetchSources()',ctx);const sourceCall=calls.at(-1);
 oldSources.resolve({timing_explanation:[]});await tick();assert.deepEqual(sourcePainted,['p4']);assert(ctx.prefetching,'old cleanup cannot release the new request lock');
 sourceCall.resolve({timing_explanation:[]});await freshSource;assert.deepEqual(sourcePainted,['p4','p4']);
 // A -> B -> A cannot accept an old response merely because the ID matches again.
 ctx.selectedId='p4';vm.runInContext('scheduleOriginalsLookup(true)',ctx);
 const paintedBefore=painted.length;calls[before].resolve({marker:'stale same id'});await tick();assert.equal(painted.length,paintedBefore);
 calls.at(-1).resolve({marker:'fresh'});await tick();
 assert.equal(painted.at(-1)[1],'fresh');
 vm.runInContext('loadOriginals(true)',ctx);const dialogOld=calls.at(-1);
 vm.runInContext('cancelBatchLookups();loadOriginals(true)',ctx);const dialogNew=calls.at(-1);
 assert(dialogOld.signal.aborted);dialogOld.resolve({marker:'old dialog'});await tick();assert.deepEqual(dialogPainted,[]);
 dialogNew.resolve({marker:'new dialog'});await tick();assert.deepEqual(dialogPainted,['new dialog']);
})().catch(e=>{console.error(e);process.exit(1)});
'''
    result = subprocess.run(['node', '-e', script], input=json.dumps(source), text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
