const appUrl=path=>path.startsWith("/")&&!path.startsWith("//")?new URL(path.slice(1),document.baseURI).href:path;
const randomId=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
const $=id=>document.getElementById(id);
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Show hundredths when exact; retain a nonzero millisecond digit.
const displayTimeline=value=>String(value??'').replace(/(\b\d+:\d{2}\.\d{2})0(?!\d)/g,'$1');
const labels={paused:'已暂停',resume_queued:'等待继续',draft:'待确认',queued:'排队中',downloading:'下载正片',indexing:'生成镜头索引',producing:'制作中',review:'待预览',partial:'部分制作失败',failed:'制作失败',publishing:'上传 FBBM',complete:'全部已入库',interrupted:'任务已中断',pending:'等待制作',processing:'制作中',qc_passed:'可预览',safety_passed:'可预览',upload_queued:'等待上传',uploading:'上传中',fbbm_queued:'FBBM 同步中',fbbm_ready:'FBBM 已就绪',publish_failed:'FBBM 交付失败',unverified:'交付待核实'};
const stageNames={source_check:'校验原片',title_extraction:'提取封面剧名',storage_check:'检查可用空间',rendering:'准备渲染',ai_emphasis:'AI 理解重点词',base_cache_check:'校验剪辑缓存',base_cut:'剪辑片段',concat:'拼接片段',frame_sampling:'抽样检查 Hook 遮挡',hook_overlay:'排版与合成 Hook',ending_overlay:'合成静态片尾',qc:'格式与时长检查',preview:'生成轻量预览'};
const activeStatuses=['queued','downloading','indexing','producing','publishing'];
let archivedView=false,batchCache=[],batchRenderKey='';
let currentUser=null;
let current=null,dirty=false,selectedId=null,activeTab='editor',assetKeys='',polling=true,toastTimer;
let prefetching=false,prefetchTimer;
let savedDraftBaseline=null;
function rememberSavedDraft(item){savedDraftBaseline={id:item.id,draft:JSON.stringify(item.draft)}}
const busy=new Set();
const hookPreviews=new Map();
const hookTasks=new Map(),hookWatchers=new Map(),hookInputEpochs=new Map();
const hookTaskKey=(id,rid)=>id+':'+rid;
const hookPreviewKey=i=>hookTaskKey(current.id,current.draft.rows[i]?.request_id);
const hookPending=job=>['queued','running','cancelling'].includes(job?.status);
function hookIndex(job){return current?.draft.rows.findIndex(row=>row.request_id===job.request_id)??-1;}
function hookInput(job){return JSON.stringify([current?.id,current?.draft.drama_id,current?.draft.rows[hookIndex(job)],hookInputEpochs.get(hookTaskKey(current?.id,job.request_id))||0]);}
function paintHookTask(job){
 if(!current)return;const i=hookIndex(job);if(i<0)return;
 const result=document.querySelector(`[data-hook-result="${i}"]`);if(result)result.innerHTML=hookPreviewMarkup(i);
 const button=document.querySelector(`[data-hook-preview="${i}"]`);if(button){controls();button.textContent=job.status==='queued'?'Hook 已排队':job.status==='running'?'Hook 处理中':'预览 Hook';}
}
async function watchHookJob(id,initial){
 const key=hookTaskKey(id,initial.request_id);
 if(hookWatchers.has(initial.id))return;
 hookTasks.set(key,initial);
 // A save can clear dirty before an old response arrives; project revisions can also change for unrelated rows.
 const input=hookInput(initial);
 hookWatchers.set(initial.id,true);
 try{
  let job=await api(`/api/batches/${id}/hook-previews/${initial.id}`);
  while(current?.id===id&&selectedId===id){
   if(hookTasks.get(key)?.id!==initial.id)return;
   hookTasks.set(key,job);paintHookTask(job);
   if(!hookPending(job)){
    const i=hookIndex(job);
    if(job.status==='completed'&&job.input_current===true&&!dirty&&i>=0&&hookInput(job)===input){
     hookPreviews.set(key,job.result);paintHookTask(job);
    }
    return;
   }
   await new Promise(resolve=>setTimeout(resolve,1000));
   if(current?.id!==id||selectedId!==id)return;
   job=await api(`/api/batches/${id}/hook-previews/${job.id}`);
  }
 }catch(error){if(current?.id===id)toast(error.message,true);}
 finally{hookWatchers.delete(initial.id);}
}
async function restoreHookPreviews(id){
 try{
  const state=await api(`/api/batches/${id}/hook-previews`);if(current?.id!==id)return;
  const seen=new Set();
  for(const job of state.jobs||[]){if(seen.has(job.request_id))continue;seen.add(job.request_id);watchHookJob(id,job);}
 }catch(error){/* A missing old report never blocks opening or editing a project. */}
}
async function submitHookPreview(i,button){
 if(button.disabled)return;
 button.disabled=true;
 try{
  if(!await saveCurrent())throw Error('请先修正制作内容再预览');
  const id=current.id,revision=current.revision;
  const job=await api(`/api/batches/${id}/hook-preview`,{index:i,revision});
  if(current?.id!==id)return;
  toast(job.status==='queued'?'Hook 预览已接收，后台等待处理；可继续编辑。':'Hook 预览已就绪。');
  watchHookJob(id,job);
 }catch(error){toast(error.message,true);}
 finally{if(button.isConnected)controls();}
}
const statusLabel=s=>labels[s]||s;
const badgeClass=s=>['fbbm_ready','complete','qc_passed','safety_passed','review'].includes(s)?'good':['failed','partial','interrupted','publish_failed','unverified'].includes(s)?'bad':activeStatuses.includes(s)||['uploading','upload_queued','fbbm_queued','processing'].includes(s)?'running':'';
// Draft writes use project revisions; delivery also binds the confirmed media identity.
// A conflict is reported as synced only after its project detail was safely applied.
function isRevisionConflict(response,batch,body){return response.status===409&&!!batch?.media_managed&&/已在其他页面更新/.test(String(body?.error||''))}
async function api(path,data,{signal}={}){
 const batchMatch=path.match(/^\/api\/batches\/([0-9a-f]{32})\//),batch=batchMatch?(current?.id===batchMatch[1]?current:batchCache.find(b=>b.id===batchMatch[1])):null;
 if(data!==undefined&&batch?.media_managed)data={revision:batch.revision,...data};
 const submitting=data!==undefined&&(batch?.media_managed||/\/(start|publish)$/.test(path)),delivery=data!==undefined&&batch?.media_managed&&path.endsWith('/publish');
 const {revision:ignoredRevision,...identity}=data||{},key=delivery?'exactcut.delivery.'+path+JSON.stringify(identity):'exactcut.submit.'+path+JSON.stringify(data);
 if(delivery){const saved=sessionStorage.getItem(key);data=saved?JSON.parse(saved):{...data,submission_token:randomId()};if(!saved)sessionStorage.setItem(key,JSON.stringify(data))}
 else if(submitting){let token=sessionStorage.getItem(key);if(!token){token=randomId();sessionStorage.setItem(key,token)}data={...data,submission_token:token}}
 const navigation=typeof openingBatchRequest==='undefined'?null:openingBatchRequest,write=data!==undefined&&batchMatch?{id:batchMatch[1]}:null;
 api.pendingWrites??=new Set();if(write)api.pendingWrites.add(write);
 const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),path.endsWith("/hook-preview")?210000:/\/(cuts|mosaics)\/open$/.test(path)?120000:submitting?20000:120000);
 const cancel=()=>abort.abort(signal.reason);if(signal?.aborted)abort.abort(signal.reason);else signal?.addEventListener('abort',cancel,{once:true});
 try{const response=await fetch(appUrl(path),data===undefined?{cache:'no-store',signal:abort.signal}:{method:'POST',headers:{'Content-Type':'application/json','X-Exactcut-Request':'1'},body:JSON.stringify(data),signal:abort.signal});if(response.status===401){location.replace(appUrl('/login'));throw Error('登录已过期')}let body;try{body=await response.json()}catch(e){if(signal?.aborted)throw e;if(e.name==='AbortError'&&response.ok)throw e;throw Object.assign(Error(`服务响应异常 (${response.status})`),{status:response.ok?undefined:response.status,outcomeUnknown:data!==undefined&&response.ok})}if(!response.ok){if(submitting&&response.status<500)sessionStorage.removeItem(key);if(isRevisionConflict(response,batch,body)){api.pendingWrites.delete(write);let message;try{const synced=await refreshSelectedBatch(true,{id:batchMatch[1],request:navigation});message=synced?'页面已同步最新状态，请检查后再操作一次':dirty&&selectedId===batchMatch[1]?'项目已更新，当前未保存修改已保留；请核对修改后重新打开项目':'项目已更新，本次未同步；请重新打开项目后再操作'}catch(error){message='项目已更新，但同步失败：'+error.message+'。请稍后重新打开项目'}throw Object.assign(Error(message),{status:409,conflict:true})}throw EditorBusy.error(response,body)}if(submitting)sessionStorage.removeItem(key);return body}
 catch(e){if(signal?.aborted)throw new DOMException('已取消等待','AbortError');if(submitting&&(e.name==='AbortError'||e instanceof TypeError))throw Object.assign(Error('暂未收到提交回执，后台可能已接收。查看进度或再次点击可查询同一任务。'),{outcomeUnknown:true});if(e.name==='AbortError')throw Object.assign(Error('请求超时，请稍后重试'),{outcomeUnknown:true});throw e}finally{api.pendingWrites.delete(write);clearTimeout(timer);signal?.removeEventListener('abort',cancel)}
}
function positionToast(){const notice=$('toast'),toolbar=$('editorToolbar');if(notice.hidden)return;const rect=toolbar?.getBoundingClientRect(),above=rect&&rect.width&&rect.height&&rect.top<innerHeight&&rect.bottom>0;notice.style.bottom=above?`${Math.max(24,innerHeight-rect.top+12)}px`:'24px';notice.style.maxHeight=above?`${Math.max(0,rect.top-24)}px`:'calc(100dvh - 48px)'}
function toast(message,error=false){$('toast').textContent=EditorBusy.message(message);$('toast').className=error?'error':'';$('toast').hidden=false;positionToast();clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,error?12000:5000)}
window.addEventListener('scroll',positionToast,{passive:true});window.addEventListener('resize',positionToast);
async function operation(button,fn){if(busy.has(button))return;busy.add(button);button.disabled=true;const original=button.textContent;button.textContent='处理中…';controls();try{await fn()}catch(e){toast(e.message,true)}finally{busy.delete(button);button.textContent=original;button.disabled=button.id==='cleanupCache'?!storageInfo?.cleanup_count:false;controls();if(focusValidationIssue.pending!==undefined){const index=focusValidationIssue.pending;delete focusValidationIssue.pending;focusValidationIssue(index)}if(current)renderAssets()}}
function hasDraftIdentity(draft){return !!(String(draft?.drama_id||'').trim()&&String(draft?.author||'').trim()&&(draft?.standard_template_version===2||String(draft?.business_date||'').trim()))}
function hasDraftData(draft){if(!hasDraftIdentity(draft))return false;const rows=draft.rows||[];if(!rows.length)return false;return rows.some(r=>{if(r.composition)return (r.composition.plots||[]).some(p=>String(p.episode||'').trim()&&String(p.start||'').trim()&&String(p.end||'').trim());if(Array.isArray(r.clips))return r.clips.some(c=>c.time_format==='source_frames_v1'?frameClipFilled(c):String(c.episode||'').trim()&&['end_m','end_s','end_ms'].some(key=>Number(c[key])>0));return Boolean(String(r.timeline_text||'').trim())});}
function controls(){if(!current)return;const r=current.runtime,editable=(r.status==='draft'||current.media_managed&&controls.editingId===current.id)&&!r.archived&&!current.deleted_at;$('pauseButton').hidden=!activeStatuses.includes(r.status)&&r.status!=='resume_queued'||r.archived||!!r.cutting_active;$('resumeButton').hidden=!r.paused||r.archived;$('archiveButton').hidden=!!r.archived;$('unarchiveButton').hidden=!r.archived;$('controlHint').textContent=r.archived?'归档保留原片、成片和记录；取消归档后可继续。':r.paused?'制作进度已保留。已提交到外部平台的请求可能仍会完成。':'归档会暂停正在执行的项目并保留全部文件；剪切/打码任务会被取消。';$('controlHint').hidden=!r.archived&&!r.paused;const ready=hasDraftData(current.draft),saveReady=ready||current.media_managed&&r.status!=='draft'&&current.draft.rows?.length===0&&hasDraftIdentity(current.draft);for(const id of ['saveButton','confirmButton','addRow'])$(id).disabled=!editable||busy.has($(id))||(current.media_managed&&busy.size>0)||Boolean(controls.endingUploads?.size);$('saveButton').disabled||=!saveReady;$('saveButton').title=!saveReady?'请填写剧 ID、编导、业务日期及片段时间后再保存并校验':'';$('confirmButton').disabled||=current.errors.length>0&&!dirty||!ready;$('retryButton').hidden=r.archived||r.paused||!['failed','partial','interrupted'].includes(current.runtime.status);$('previewButton').hidden=!!current.media_managed||!current.assets.some(a=>a.preview&&a.preview_kind!=='lightweight')||activeStatuses.includes(r.status)||r.archived||r.paused;$('previewButton').disabled=busy.has($('previewButton'))||current.submission?.action==='preview'&&['queued','running'].includes(current.submission.status);$('cloneButton').hidden=editable&&!current.media_managed;const repair=['failed','partial','interrupted','review'].includes(r.status);$('cloneButton').textContent=current.media_managed?'复制为新项目':repair?'修改后重新制作':'复制为新草稿';$('reworkButton').hidden=!repair||r.archived; $('reworkButton').disabled=busy.has($('reworkButton'));for(const element of document.querySelectorAll('#editorTab [data-meta],#editorTab [data-brand],#editorTab [data-subtitle-lang],#editorTab [data-row],#editorTab [data-delete],#editorTab [data-hook-token],#editorTab [data-hook-preview],#editorTab [data-restore-asset],#requests input,#requests textarea,#requests select,#requests button'))element.disabled=!editable||Boolean(controls.endingUploads?.size)||(current.media_managed&&busy.size>0)||(element.dataset.hookPreview!==undefined&&(busy.size>0||hookPending(hookTasks.get(hookTaskKey(current.id,current.draft.rows[Number(element.dataset.hookPreview)]?.request_id)))));if(typeof paintSubtitleLanguages==='function')paintSubtitleLanguages();$('editorToolbar').hidden=!editable;$('addRow').hidden=!editable;document.querySelectorAll('#requests [data-delete]').forEach(button=>button.hidden=!editable);}
function showPage(name){if(name!=='workspace')stopPreviewLoads();$('emptyWorkspace').hidden=name!=='empty';$('workspace').hidden=name!=='workspace';$('feedbackPage').hidden=name!=='feedback';}
function setTab(name){if(name!=='review')stopPreviewLoads();activeTab=name;for(const key of ['editor','progress','review'])$(key+'Tab').hidden=key!==name;document.querySelectorAll('[data-tab]').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));if(name==='review')preparePreviewLoads();}
function renderBatches(items){batchCache=items;const key=JSON.stringify([items,selectedId,archivedView]);if(key===batchRenderKey)return;batchRenderKey=key;$('currentBatches').textContent='当前项目 ('+items.filter(b=>!b.archived).length+')';$('archivedBatches').textContent='已归档 ('+items.filter(b=>b.archived).length+')';$('currentBatches').classList.toggle('active',!archivedView);$('archivedBatches').classList.toggle('active',archivedView);items=items.filter(b=>!!b.archived===archivedView);$('batchList').innerHTML=items.length?items.map(b=>`<div class="batch-card"><button class="batch ${selectedId===b.id?'selected':''}" data-batch="${esc(b.id)}"><strong>${esc(b.drama_id?b.drama_id+' · ':'')}${esc(b.drama_title||b.display_name||'未命名项目')}</strong>${b.owner&&currentUser?.role==='admin'?`<small>${esc(b.owner)}</small>`:''}<small><span class="batch-meta"><span>${esc(b.count)} 条素材</span><span>${esc(new Date(b.created_at).toLocaleDateString())}</span></span></small><span class="badge ${badgeClass(b.status)}">${esc(statusLabel(b.status))}</span></button><div class="batch-actions">${b.archived?`<button class="secondary" data-batch-action="${b.deleted_at?'restore':'unarchive'}" data-id="${esc(b.id)}" aria-label="复原项目">复原</button><button class="secondary danger" data-batch-action="delete" data-id="${esc(b.id)}" aria-label="永久删除项目">删除</button>`:`<button class="secondary" data-batch-action="archive" data-id="${esc(b.id)}" aria-label="归档项目">归档</button>`}</div></div>`).join(''):`<p class="hint">${archivedView?'暂无已归档项目。':'点击“＋新建项目”开始填写。'}</p>`}
let openingBatchId=null,openingBatchRequest=0;
const batchDetails=new Map(),batchWarmRequests=new Map();
function rememberBatch(item){
 batchDetails.delete(item.id);batchDetails.set(item.id,JSON.parse(JSON.stringify(item)));
 while(batchDetails.size>8)batchDetails.delete(batchDetails.keys().next().value);
}
function warmBatch(id){
 if(!id||id===selectedId||batchDetails.has(id)||batchWarmRequests.size)return;
 const promise=api('/api/batches/'+id);
 batchWarmRequests.set(id,promise);
 promise.then(item=>{if(selectedId!==id)rememberBatch(item)},()=>{}).finally(()=>batchWarmRequests.delete(id));
}
function displayBatch(item){
 archivedView=!!item.runtime.archived;current=item;rememberSavedDraft(item);dirty=false;assetKeys='';hookPreviews.clear();validationDismissed=false;
 localStorage.setItem('exactcut.batch',item.id);history.replaceState(null,'','#'+item.id);
 setTab(item.runtime.status==='draft'?'editor':'progress');
 showPage('workspace');renderEditor();renderRuntime();scheduleSourcePrefetch(true);
}
async function openBatch(id,{refreshList=false}={}){
 if(dirty&&!window.confirm('当前修改尚未保存，是否离开？'))return;
 if(current?.id===selectedId&&!dirty&&current.runtime)rememberBatch(current);
 const request=++openingBatchRequest;
 const cached=batchDetails.get(id);
 try{
  controls.editingId=null;openingBatchId=id;selectedId=id;renderBatches(batchCache);
  if(current?.id!==id)stopOriginalDownloads();
  cancelBatchLookups();
  stopPreviewLoads();
  if(cached){displayBatch(JSON.parse(JSON.stringify(cached)));$('liveMessage').textContent='正在同步最新进度…'}
  else{showPage('empty');$('emptyWorkspaceTitle').textContent='正在加载项目…';$('emptyWorkspaceHint').textContent='正在读取所选项目的最新内容。';$('retryWorkspace').hidden=true}
  const item=await (batchWarmRequests.get(id)||api('/api/batches/'+id));
  if(request!==openingBatchRequest)return;
  openBatch.lastDetail={id,at:Date.now()};
  api('/api/workspace',{batch_id:id}).catch(()=>{});
  if(cached&&(item.revision<current.revision||Date.parse(item.runtime.updated_at)<Date.parse(current.runtime.updated_at))){renderRuntime();return}
  rememberBatch(item);
  if(cached){
   if(dirty){current.runtime=item.runtime;current.assets=item.assets;current.feedback_count=item.feedback_count;current.feedback=item.feedback}
   else{current=item;rememberSavedDraft(item);archivedView=!!item.runtime.archived;renderEditor()}
   renderRuntime();
  }else displayBatch(item);
  if(refreshList)refreshBatches().catch(()=>{});scheduleSourcePrefetch(true);
 }catch(e){if(request!==openingBatchRequest)return;cancelBatchLookups();batchDetails.delete(id);if(!cached||!dirty)showEmptyWorkspace(true);throw e}
 finally{if(request===openingBatchRequest){openingBatchId=null;if(current?.id===id)restoreHookPreviews(id);}}
}
function isoDate(value){const text=String(value||'').replace(/\D/g,'');return /^\d{8}$/.test(text)?`${text.slice(0,4)}-${text.slice(4,6)}-${text.slice(6)}`:''}
function inputField(label,key,value,attrs=''){const date=attrs.includes('type="date"');const input=`<input id="meta-${key}" ${attrs} value="${esc(date?isoDate(value):value)}" data-meta="${key}">`;if(key==='drama_id')return `<div class="field"><label for="meta-${key}">${esc(label)}</label><div class="drama-id-line">${input}<button type="button" class="secondary" id="originalsOpen" disabled>下载原片</button></div><div class="originals-lookup" id="originalsLookup" hidden><p id="originalsStatus" role="status"></p><button type="button" class="quiet" id="originalsLookupRetry" hidden>重试</button></div></div>`;return `<div class="field"><label for="meta-${key}">${esc(label)}</label>${input}</div>`}
function brandOverlay(){const b=current.draft.brand_overlay&&typeof current.draft.brand_overlay==='object'?current.draft.brand_overlay:(current.draft.brand_overlay={title_enabled:false,logo_enabled:false,logo:''});b.title_enabled=!!b.title_enabled;b.logo_enabled=!!b.logo_enabled;if(b.logo!=='reelai'&&b.logo!=='loreker')b.logo='';return b}
function brandFields(){const b=brandOverlay();return `<div class="brand-overlay"><span class="brand-title">视频水印</span><label><input type="checkbox" data-brand="title_enabled" ${b.title_enabled?'checked':''}>剧名</label><label><input type="checkbox" data-brand="logo_enabled" ${b.logo_enabled?'checked':''}>LOGO</label><div class="brand-logos" ${b.logo_enabled?'':'hidden'}><label><input type="radio" name="brand-logo" data-brand="logo" value="reelai" ${b.logo==='reelai'?'checked':''}>Reel.AI</label><label><input type="radio" name="brand-logo" data-brand="logo" value="loreker" ${b.logo==='loreker'?'checked':''}>Loreker</label></div><button type="button" class="secondary brand-help" data-brand-help aria-haspopup="dialog" aria-controls="brandStyleDialog">参考</button></div>`}
const originalLanguageNames={'en-US':'英语','ja-JP':'日语','ko-KR':'韩语','de-DE':'德语','es-ES':'西语','fr-FR':'法语','it-IT':'意语','pt-PT':'葡语'};
const SUBTITLE_LANGUAGES=Object.entries(originalLanguageNames).map(([locale,label])=>({
 code:locale.split('-')[0],locale,label,defaultHint:locale==='en-US'?'默认 · 英字原片':'填完剧 ID 后检查'
}));
function subtitleLanguage(draft=current?.draft){const v=String(draft?.subtitle_language||'en').trim().toLowerCase();return SUBTITLE_LANGUAGES.some(l=>l.code===v)?v:'en'}
function subtitleLanguageLabel(code){return SUBTITLE_LANGUAGES.find(l=>l.code===code)?.label||'英语'}
function subtitleLanguageFields(){const selected=subtitleLanguage();return `<div class="field" id="subtitleLanguageBox"><label for="meta-subtitle_language">字幕语言（最终成片视频中的字幕）</label><select id="meta-subtitle_language" class="subtitle-lang-select" data-subtitle-lang="1">${SUBTITLE_LANGUAGES.map(l=>`<option value="${l.code}" ${selected===l.code?'selected':''}>${esc(l.label)}（${esc(l.defaultHint)}）</option>`).join('')}</select><div class="subtitle-lang-lookup" id="subtitleLangStatusBox" hidden><p id="subtitleLangStatus" role="status"></p><button type="button" class="quiet" id="subtitleLangRetry" hidden>重试</button></div></div>`}
function padPart(value,width){const text=String(value??'').replace(/\D/g,'');return (text||'').padStart(width,'0')}
function frameClipFilled(clip){const episode=String(clip.episode||'').trim().replace(/^EP/i,'');return /^\d{1,3}$/.test(episode)&&Number(episode)>=1&&Number(episode)<=500&&['start_m','start_s','start_f','end_m','end_s','end_f'].every(key=>/^\d{1,3}$/.test(String(clip[key]??'').trim()))}
function blankClip(){const frames=current?.draft?.editor_time_format==='source_frames_v1',unit=frames?'f':'ms';return {episode:'',...(frames?{time_format:'source_frames_v1'}:{}),start_m:'00',start_s:'00',['start_'+unit]:'000',end_m:'00',end_s:'00',['end_'+unit]:'000'}}
const clipTextUndo=new WeakMap();
let clipTextSession=null;
function clipTextTarget(row){if(row.composition)return {key:'plots',value:row.composition.plots};if(editorClips(row))return {key:'clips',value:editorClips(row)};return {key:'timeline_text',value:row.timeline_text||''}}
function setClipTextTarget(row,key,value){if(key==='plots')row.composition.plots=value;else row[key]=value}
function clipTextEditable(){return current&&!current.runtime.archived&&!current.deleted_at&&(current.runtime.status==='draft'||current.media_managed&&controls.editingId===current.id)}
function renderClipTextActions(){document.querySelectorAll('#requests .request').forEach((card,i)=>{const row=current.draft.rows[i],body=card.querySelector('.story-section .material-section-body');if(!row||!body)return;body.insertAdjacentHTML('afterbegin',`<div class="actions clip-text-actions"><button type="button" class="secondary" data-row="${i}" data-clip-text="open">粘贴文本识别</button>${clipTextUndo.has(row)?`<button type="button" class="quiet" data-row="${i}" data-clip-text="undo">撤销本次填入</button>`:''}</div>`)})}
function openClipText(i){
 if(!clipTextEditable())return;
 const row=current.draft.rows[i],target=clipTextTarget(row);
 const frames=target.key==='clips'&&(current.draft.editor_time_format==='source_frames_v1'||target.value.some(c=>c.time_format==='source_frames_v1'));
 $('clipTextHelp').textContent=frames?'一次填写当前一条成片，按原文顺序保留片段。时间用分:秒:帧；帧从 0 开始，结束帧保留。省略帧数时按第 0 帧，原片就绪后校验。':'一次填写当前一条成片，按原文顺序保留片段。时间用分:秒或分:秒:毫秒；沿用编导约定，1.52s 表示 1分52秒。请提供明确的开始和结束时间。';
 $('clipTextInput').placeholder=frames?'第4集 00:00:000-00:50:019\nEP5 00:00:000 至 01:28:012':'第30集 1分20秒到1分47秒\n31集 00:00-01:57\nEP32 00:00 至 01:17';
 clipTextSession={id:current.id,navigation:openingBatchRequest,index:i,timeFormat:frames?'source_frames_v1':'',rowId:row.request_id||row.client_id,row,key:target.key,before:JSON.stringify(target.value)};
 $('clipTextInput').value='';$('clipTextMode').value='append';$('clipTextMessage').textContent='';$('parseClipText').disabled=false;$('parseClipText').textContent='识别并填入';$('clipTextInput').disabled=false;$('clipTextMode').disabled=false;
 $('clipTextDialog').showModal();$('clipTextInput').focus();
}
function closeClipText(){clipTextSession=null;$('clipTextDialog').close()}
function mergeClipText(target,clips,mode){
 const clock=(c,side)=>`${c[side+'_m']}:${c[side+'_s']}.${c[side+'_ms']}`;
 if(target.key==='timeline_text'){const added=clips.map(c=>`EP${c.episode} ${clock(c,'start')}-${clock(c,'end')}`).join('\n');return mode==='replace'?added:[target.value,added].filter(Boolean).join('\n')}
 const plots=target.key==='plots',existing=mode==='replace'?[]:target.value.filter(c=>c.segment_caption?.text?.trim()||c.transition_in==='flash_white'||(plots?['episode','start','end'].some(k=>String(c[k]||'').trim()):String(c.episode||'').trim()||Object.entries(c).some(([k,v])=>/^(start|end)_(m|s|ms|f)$/.test(k)&&!/^0*$/.test(String(v||'').trim()))));
 const added=plots?clips.map(c=>({episode:c.episode,start:clock(c,'start'),end:clock(c,'end')})):clips;
 if(existing.length+added.length>(plots?12:30))throw Error(`一条成片最多 ${plots?12:30} 段，请减少片段或选择替换`);
 return [...existing,...added];
}
async function parseClipText(){
 const session=clipTextSession;if(!session||session.pending)return;
 const text=$('clipTextInput').value,mode=$('clipTextMode').value;
 if(!text.trim()){$('clipTextMessage').textContent='请先粘贴集号和时间段';return}
 session.pending=true;$('parseClipText').disabled=true;$('parseClipText').textContent='正在识别…';$('clipTextInput').disabled=true;$('clipTextMode').disabled=true;$('clipTextMessage').textContent='正在识别集号和时间段…';
 try{
  const result=await api('/api/clip-text',{text,...(session.timeFormat?{time_format:session.timeFormat}:{})});
  if(clipTextSession!==session||!$('clipTextDialog').open)return;
  if(result.errors.length){$('clipTextMessage').textContent=result.errors.join('\n');return}
  const row=current?.draft.rows[session.index];
  if(current?.id!==session.id||selectedId!==session.id||openingBatchRequest!==session.navigation||!row||!clipTextEditable()||(session.rowId?(row.request_id||row.client_id)!==session.rowId:row!==session.row))throw Error('当前成片已变化，请关闭后重新识别');
  const target=clipTextTarget(row);
  if(target.key!==session.key||JSON.stringify(target.value)!==session.before)throw Error('片段已被修改，请关闭后重新识别');
  if(!result.clips.length)throw Error('未识别到片段，请检查原文');
  if(result.clips.some(c=>(c.time_format||'')!==session.timeFormat))throw Error('识别结果的时间格式不匹配，请刷新后重试');
  if(mode==='replace'&&Array.isArray(target.value)&&target.value.some(c=>c.segment_caption?.text?.trim()||c.transition_in==='flash_white')&&!window.confirm('替换会清除原片段的本段字幕和闪白设置，是否继续？'))return;
  const value=mergeClipText(target,result.clips,mode);
  clipTextUndo.set(row,{key:target.key,before:structuredClone(target.value),after:JSON.stringify(value)});
  setClipTextTarget(row,target.key,value);invalidateHook(session.index);closeClipText();changed();renderEditor();toast(`已填入 ${result.clips.length} 段，请核对时间后保存`);
 }catch(error){if(clipTextSession===session)$('clipTextMessage').textContent=error.message}
 finally{session.pending=false;if(clipTextSession===session){$('parseClipText').disabled=false;$('parseClipText').textContent='识别并填入';$('clipTextInput').disabled=false;$('clipTextMode').disabled=false}}
}
function undoClipText(i){const row=current.draft.rows[i],undo=clipTextUndo.get(row);if(!undo||!clipTextEditable())return;if(JSON.stringify(clipTextTarget(row).value)!==undo.after&&!window.confirm('填入后又修改了片段，撤销会恢复填入前的时间线，是否继续？'))return;setClipTextTarget(row,undo.key,undo.before);clipTextUndo.delete(row);invalidateHook(i);changed();renderEditor()}
function timePart(i,n,clip,side,label){const fields=[['m','分',2],['s','秒',2],clip.time_format==='source_frames_v1'?['f','帧',3]:['ms','毫秒',3]];return `<span class="time-part">${fields.map(([key,name,width])=>`<input inputmode="numeric" maxlength="3" aria-label="片段 ${n+1} ${label} ${name}" data-row="${i}" data-clip="${n}" data-clip-part="${side}_${key}" value="${esc(padPart(clip[side+'_'+key],width))}">`).join('<span aria-hidden="true">:</span>')}</span>`}
function editorClips(row){return row.clips??current?.clip_editor?.[row.request_id]}
function ensureEditorClips(row){return row.clips??=structuredClone(editorClips(row)||[blankClip()])}
function plotMillis(value){
 const text=String(value||'').toLowerCase().replace(/\s/g,'');
 if(/^\d+(?:\.\d+)?$/.test(text))return Math.round(Number(text)*1000);
 if(/^(?:\d+:)?\d+:\d+(?:\.\d+)?$/.test(text)){const parts=text.split(':').map(Number);if(parts.at(-1)>=60||parts.length===3&&parts[1]>=60)return null;return Math.round(parts.reduce((n,v)=>n*60+v,0)*1000)}
 const units=text.match(/^(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?$/);
 return units&&text?Math.round((Number(units[1]||0)*3600+Number(units[2]||0)*60+Number(units[3]||0))*1000):null;
}
function segmentDurationNotice(segment,kind){
 const start=kind==='plots'?plotMillis(segment.start):clipMillis(segment,'start'),end=kind==='plots'?plotMillis(segment.end):clipMillis(segment,'end');
 return segment.segment_caption?.text?.trim()&&start!==null&&end!==null&&end>start&&segment.segment_caption.duration_ms>end-start?`字幕显示到本段结束（约 ${Number(((end-start)/1000).toFixed(3))} 秒，以成片实际帧为准）`:'';
}
function refreshSegmentDurationNotices(i){const row=current.draft.rows[i];document.querySelectorAll(`[data-segment-notice][data-row="${i}"]`).forEach(box=>{const kind=box.dataset.segmentKind,segment=(kind==='plots'?row.composition.plots:editorClips(row))[Number(box.dataset.segment)];box.textContent=segmentDurationNotice(segment,kind)})}
function segmentDurationControl(segment,i,n,kind){return segment.segment_caption?.text?.trim()?`<label>本段字幕时长（秒）<input type="number" min="0.1" max="10" step="0.1" data-row="${i}" data-segment="${n}" data-segment-kind="${kind}" data-segment-effect="duration" value="${esc(segment.segment_caption.duration_ms==null?'':segment.segment_caption.duration_ms/1000)}"></label>`:''}
function segmentEffects(segment,i,n,kind){return `<div class="segment-effects"><label for="segment-caption-${kind}-${i}-${n}">本段字幕（选填）</label><textarea id="segment-caption-${kind}-${i}-${n}" rows="2" maxlength="120" data-row="${i}" data-segment="${n}" data-segment-kind="${kind}" data-segment-effect="text" placeholder="普通白字 · 黑描边 · 中上部 · 最多三行">${esc(segment.segment_caption?.text||'')}</textarea><div class="segment-duration">${segmentDurationControl(segment,i,n,kind)}</div><p class="hint segment-duration-notice" data-segment-notice data-row="${i}" data-segment="${n}" data-segment-kind="${kind}" aria-live="polite">${segmentDurationNotice(segment,kind)}</p><p class="hint segment-effect-error" aria-live="polite"></p></div>`}
function transitionDurationControl(segment,i,n,kind){return segment.transition_in==='flash_white'?`<label>闪白时长（秒）<input type="number" min="0.2" max="5" step="0.1" data-row="${i}" data-segment="${n}" data-segment-kind="${kind}" data-segment-effect="transition-duration" value="${esc(segment.transition_duration_ms===null?'':(segment.transition_duration_ms??500)/1000)}"></label>`:''}
function segmentTransition(segment,i,n,kind){return n?`<div class="segment-transition"><label><input type="checkbox" data-row="${i}" data-segment="${n}" data-segment-kind="${kind}" data-segment-effect="transition" ${segment.transition_in==='flash_white'?'checked':''}>进入本段时闪白</label><div class="transition-duration">${transitionDurationControl(segment,i,n,kind)}</div></div>`:''}
function removeSegment(segments,index){
 segments.splice(index,1);
 if(!index&&segments[0]?.transition_in==='flash_white'){segments[0].transition_in='none';toast('已清除新首段的进入闪白')}
 else if(segments[index]?.transition_in==='flash_white')toast('衔接已改为进入新的下一段，请预览核对');
}
function applySegmentEffect(input){
 if(!clipTextEditable())return;
 const i=Number(input.dataset.row),n=Number(input.dataset.segment),kind=input.dataset.segmentKind,row=current.draft.rows[i],segment=kind==='plots'?compositionOf(row).plots[n]:ensureEditorClips(row)[n];
 const effect=input.dataset.segmentEffect;
 if(effect==='transition'){segment.transition_in=n&&input.checked?'flash_white':'none';if(segment.transition_duration_ms==null)segment.transition_duration_ms=500;input.closest('.segment-transition').querySelector('.transition-duration').innerHTML=transitionDurationControl(segment,i,n,kind)}
 else if(effect==='transition-duration'){segment.transition_duration_ms=input.value===''?null:Math.round(Number(input.value)*1000)}
 else if(effect==='duration'){segment.segment_caption.duration_ms=input.value===''?null:Math.round(Number(input.value)*1000)}
 else{
  if(input.value.trim())segment.segment_caption={text:input.value,duration_ms:segment.segment_caption?.duration_ms??1500};else delete segment.segment_caption;
  const error=input.value.split('\n').length>3?'本段字幕最多三行，请减少换行':'';
  input.setCustomValidity(error);input.closest('.segment-effects').querySelector('.segment-effect-error').textContent=error;
  input.closest('.segment-effects').querySelector('.segment-duration').innerHTML=segmentDurationControl(segment,i,n,kind);
 }
 refreshSegmentDurationNotices(i);invalidateHook(i);changed();
}
function clipEditor(r,i){const clips=r.clips.length?r.clips:[blankClip()];const rows=clips.map((clip,n)=>`${segmentTransition(clip,i,n,'clips')}<div class="clip-row"><input aria-label="片段 ${n+1} 集号" inputmode="numeric" placeholder="集号" data-row="${i}" data-clip="${n}" data-clip-part="episode" value="${esc(clip.episode)}">${timePart(i,n,clip,'start','开始')}<span class="hint">至</span>${timePart(i,n,clip,'end','结束')}${segmentEffects(clip,i,n,'clips')}${clips.length>1?`<button type="button" class="quiet danger" data-row="${i}" data-remove-clip="${n}">移除</button>`:''}</div>`).join('');return `<label>剪辑时间线 <span class="hint">按从上到下的顺序 · ${clips.some(c=>c.time_format==='source_frames_v1')?'分:秒:帧（从 0 开始，结束帧保留）':'时间用分:秒:毫秒'}</span></label>${rows}<button type="button" class="secondary" data-row="${i}" data-add-clip="1">＋ 添加片段</button>${timingMarkup(i)}`}
function blankComposition(){return {opening:{text:'',style:'default',size:'m',length:'standard',position:'bottom',duration_s:5},plots:[{episode:'',start:'',end:''}],ending:{guide:'',image:''}}}
function compositionOf(row){return row.composition||(row.composition=blankComposition())}
const composeStyles={default:'清晰简洁',neon_reversal:'反转霓虹',danger_warning:'危险警示',ceo_luxury:'身份权力',emotional_diary:'情感日记',cold_mystery:'冷调悬疑',raw_conflict:'直接冲突'};
function composeSelect(i,path,label,value,items){return `<div><label>${label}</label><select data-row="${i}" data-compose="${path}">${Object.entries(items).map(([k,v])=>`<option value="${esc(k)}" ${String(value)===k?'selected':''}>${esc(v)}</option>`).join('')}</select></div>`}
function compositionCard(r,i){const c=compositionOf(r),o=c.opening,ending=c.ending||{};const plots=(c.plots||[]).map((p,n)=>`${segmentTransition(p,i,n,'plots')}<div class="plot-row"><span>剧情 ${n+1}</span><input aria-label="剧情 ${n+1} 集号" data-row="${i}" data-compose="plots.${n}.episode" value="${esc(p.episode)}" placeholder="集号，如 12" inputmode="numeric"><input aria-label="剧情 ${n+1} 开头" data-row="${i}" data-compose="plots.${n}.start" value="${esc(p.start)}" placeholder="开头 01:22"><input aria-label="剧情 ${n+1} 结尾" data-row="${i}" data-compose="plots.${n}.end" value="${esc(p.end)}" placeholder="结尾 01:48">${segmentEffects(p,i,n,'plots')}${c.plots.length>1?`<button type="button" class="quiet danger" data-row="${i}" data-remove-plot="${n}">移除</button>`:''}</div>`).join('');return `<article class="request composition-card"><div class="requesthead"><div class="request-number"><label for="material-seq-${i}">成片</label><input id="material-seq-${i}" aria-label="成片序号" data-row="${i}" data-field="seq" value="${esc(r.seq)}"></div><button type="button" class="quiet danger" data-delete="${i}">删除这条成片</button></div><div class="material-flow"><section class="material-section opening-section"><div class="material-section-head"><span class="material-step">01</span><div><h3>开头字幕</h3><p>叠加在剧情开头 · 不需要可留空</p></div></div><div class="material-section-body"><label for="opening-text-${i}">字幕</label><textarea id="opening-text-${i}" data-row="${i}" data-compose="opening.text" placeholder="开头字幕，可留空">${esc(o.text||'')}</textarea>${hookSettings(r,i)}</div></section><section class="material-section story-section"><div class="material-section-head"><span class="material-step">02</span><div><h3>剧情片段</h3><p>按填写顺序拼接 · 时间用分:秒，例如 01:22</p></div></div><div class="material-section-body">${plots}<button type="button" class="secondary" data-row="${i}" data-add-plot="1">＋ 添加剧情</button>${timingMarkup(i)}</div></section>${endingSettings(r,i)}</div></article>`}
function applyComposition(input){const row=current.draft.rows[Number(input.dataset.row)],parts=input.dataset.compose.split('.');let node=compositionOf(row);for(const part of parts.slice(0,-1))node=node[part];node[parts.at(-1)]=input.type==='number'?(input.value===''?'':Number(input.value)):input.value;refreshSegmentDurationNotices(Number(input.dataset.row));invalidateHook(Number(input.dataset.row))}
const endingImages=new Map();
function endingOf(row){return {mode:'none',image:'',guide:'',duration_ms:3000,...(row.ending||row.composition?.ending||{})}}
function setEnding(row,ending){if(row.composition)row.composition.ending=ending;else row.ending=ending}
function endingSettings(row,i){const e=endingOf(row),active=e.mode!=='none';const image=e.image?`<img class="ending-preview" loading="lazy" decoding="async" fetchpriority="low" alt="结尾图片预览" src="${esc(endingImages.get(`${current.id}:${e.image}`)||appUrl(`/api/batches/${current.id}/ending-thumbnail/${encodeURIComponent(row.request_id)}?v=${encodeURIComponent(e.image)}`))}">`:'<p class="hint">请上传 PNG、JPEG 或 WebP 图片，最大 4 MB。</p>';return `<section class="material-section ending-settings" data-ending-settings="${i}"><div class="material-section-head"><span class="material-step">03</span><div><h3>结尾画面</h3><p>可选 · 在剧情结束后追加静态画面</p></div></div><div class="material-section-body"><div class="ending-main-fields"><div><label for="ending-mode-${i}">结尾画面</label><select id="ending-mode-${i}" data-row="${i}" data-ending-field="mode">${Object.entries({none:'不添加',last_frame:'素材最后一帧',image:'上传海报或图片'}).map(([k,v])=>`<option value="${k}" ${e.mode===k?'selected':''}>${v}</option>`).join('')}</select></div>${active?`<div><label for="ending-duration-${i}">停留时长（秒）</label><input id="ending-duration-${i}" type="number" min="1" max="15" step="0.1" data-row="${i}" data-ending-field="duration_ms" value="${e.duration_ms==null?'':e.duration_ms/1000}"></div>`:''}</div>${active?`${e.mode==='image'?`<label for="ending-file-${i}">结尾图片</label><input id="ending-file-${i}" type="file" accept="image/png,image/jpeg,image/webp" data-row="${i}" data-ending-file="1">${image}`:'<p class="hint">将剪辑后剧情的最后一帧定格。</p>'}<label for="ending-guide-${i}">引导文案（选填）</label><textarea id="ending-guide-${i}" maxlength="200" data-row="${i}" data-ending-field="guide" placeholder="图片已有文字时可留空，支持换行">${esc(e.guide)}</textarea><p class="hint">在剧情结束后追加，片尾静音。图片完整显示，比例不同时补黑边；文案为下方白字黑描边。制作后可在成片预览中查看效果。</p>`:''}</div></section>`}
function applyEnding(input){const i=Number(input.dataset.row),row=current.draft.rows[i],e=endingOf(row),key=input.dataset.endingField;e[key]=key==='duration_ms'?(input.value===''?null:Math.round(Number(input.value)*1000)):input.value;setEnding(row,e);changed();if(key==='mode'){document.querySelector(`[data-ending-settings="${i}"]`).outerHTML=endingSettings(row,i);renderValidation();controls()}refreshClipTiming(i)}
function withEndingTiming(t,row){const e=endingOf(row),ms=e.mode==='none'?0:Number(e.duration_ms)||0,delta=ms-(t.ending_duration_ms||0);return {...t,ending_duration_ms:ms,known_duration_ms:t.known_duration_ms+delta,planned_duration_ms:t.planned_duration_ms==null?null:t.planned_duration_ms+delta}}
async function uploadEnding(input){
 const file=input.files[0];if(!file)return;
 if(file.size>4000000){toast('结尾图片需在 4 MB 以内',true);input.value='';return}
 const id=current.id,i=Number(input.dataset.row),navigation=openingBatchRequest;
 let row=current.draft.rows[i];
 const key=`${id}:${row.request_id||row.client_id||i}`,token={};
 const uploads=controls.endingUploads??=new Map();uploads.set(key,token);controls();
 const stillCurrent=()=>uploads.get(key)===token&&openingBatchRequest===navigation&&current?.id===id&&selectedId===id;
 try{
  if(!row.request_id){await saveCurrent();if(!stillCurrent())return;row=current.draft.rows[i]}
  const rid=row.request_id;
  const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=()=>reject(Error('图片读取失败'));reader.readAsDataURL(file)});
  if(!stillCurrent())return;
  const saved=await api(`/api/batches/${id}/ending-image`,{request_id:rid,content});
  if(!stillCurrent())return;
  const target=current.draft.rows.find(r=>r.request_id===rid);if(!target)return;
  if(endingImages.size>=20)endingImages.clear();endingImages.set(`${id}:${saved.image}`,`data:${file.type||'image/png'};base64,${content}`);
  setEnding(target,{...endingOf(target),image:saved.image});changed();renderEditor();toast('结尾图片已上传，请保存设置后确认制作。');
 }catch(error){if(stillCurrent())throw error}
 finally{if(uploads.get(key)===token)uploads.delete(key);controls()}
}

function renderEditor(){const d=current.draft;const structured=d.rows.some(r=>r.composition);const webForm=current.filename==='网页填写'||d.rows.some(r=>Array.isArray(r.clips));const plain=structured||webForm;const lang=subtitleLanguage(d);const heading=document.querySelector('#editorTab h2');heading.textContent=structured?'编辑确认':'检查并编辑制作内容';heading.nextElementSibling.textContent=structured?'一条成片包含开头、至少一段剧情和结尾。剧情按填写顺序剪辑。':webForm?`每一条素材填写 Hook 和剪辑时间。时间用${d.editor_time_format==='source_frames_v1'?'分:秒:帧':'分:秒:毫秒'}。`:'按原表顺序保留片段、回溯和文案。每一行对应一条素材。';$('addRow').textContent=structured?'＋ 添加一条成片':'＋ 添加素材';document.querySelector('[data-tab="editor"]').textContent=structured?'编辑内容':'标准化内容';$('batchTitle').textContent=`${d.drama_id?d.drama_id+' · ':''}${d.drama_title||current.display_name||'未命名项目'}`;$('batchName').textContent=`${current.filename} / ${d.rows.length} 条素材${lang!=='en'?' · '+subtitleLanguageLabel(lang)+'字幕':''}`;$('metadata').innerHTML=`<div class="meta-row meta-row-drama">${inputField(plain?'剧 ID':'剧 ID（从表格识别）','drama_id',d.drama_id)}${inputField('剧名（选填）','drama_title',d.drama_title)}${subtitleLanguageFields()}</div><div class="meta-row meta-row-batch">${inputField(plain?(current.filename==='网页填写'?'制作人 / 编导（制作人姓名会写进成片文件名）':'制作人 / 编导'):'制作人 / 编导（从 Excel 读取）','author',d.author,'placeholder="例如：徐明飞" required')}${inputField('业务日期','business_date',d.business_date,webForm&&!structured?'type="date"':'')}${inputField('素材类型','material_type',d.material_type)}${inputField('制作标识（固定）','creator2','agent','readonly')}</div>`+brandFields();
$('directorHint').textContent=d.source_author?`Excel 识别制作人：${d.source_author}。可在制作前修改，成片命名以确认后的姓名为准。`:current.filename==='网页填写'?'':'Excel 未识别到制作人，请补填实际编导姓名后再开始制作。';$('directorHint').hidden=!$('directorHint').textContent;$('warnings').innerHTML=current.warnings.length?`<div class="notice warning" style="margin-bottom:20px"><strong>${structured?'以下仅为核对提醒，不会阻止制作。剧名和开头字幕可留空。':'以下仅为核对提醒，不会阻止制作；确认内容无误后即可继续。剧名和 Hook 可留空。'}</strong><br>${current.warnings.map(esc).join('<br>')}</div>`:'';
$('requests').innerHTML=d.rows.map((r,i)=>r.composition?compositionCard(r,i):`<article class="request compact-request"><div class="requesthead"><div class="request-number"><label for="material-seq-${i}">素材</label><input id="material-seq-${i}" aria-label="素材序号" data-row="${i}" data-field="seq" value="${esc(r.seq)}"></div><button class="quiet danger" data-delete="${i}">删除</button></div><div class="requestbody material-flow"><section class="material-section opening-section"><div class="material-section-head"><span class="material-step">01</span><div><h3>开头字幕</h3><p>叠加在剧情开头 · 不需要可留空</p></div></div><div class="material-section-body"><label for="material-hook-${i}">字幕文案（Hook）</label><textarea id="material-hook-${i}" class="compact-hook" data-row="${i}" data-field="hook_text" placeholder="输入标题字幕，按 Enter 换行；不需要可留空">${esc(r.hook_text)}</textarea>${hookSettings(r,i)}</div></section><section class="material-section story-section"><div class="material-section-head"><span class="material-step">02</span><div><h3>剧情片段</h3><p>按填写顺序拼接 · 时间校对属于本段剧情</p></div></div><div class="material-section-body">${editorClips(r)?clipEditor({...r,clips:editorClips(r)},i):`<label for="material-timeline-${i}">剪辑时间线 <span class="hint">按行顺序执行 · 时间统一用 分:秒</span></label><textarea id="material-timeline-${i}" class="timeline" data-row="${i}" data-field="timeline_text" spellcheck="false">${esc(displayTimeline(r.timeline_text))}</textarea><p class="hint">时间线写法：EP1 00:15-02:04；EP4 表示全集；EP5 01:22 表示从该时间剪到结尾。字卡：字卡|文案|1.5s。</p>${/全集|-结尾/.test(r.timeline_text)?'<p class="hint pending-end">片尾按实际原片确定，以以下时长校对结果为准。</p>':''}${timingMarkup(i)}`}</div></section>${endingSettings(r,i)}</div><details class="request-extra"><summary>更多信息${r.notes?' · 有备注':''}</summary><div class="request-extra-body"><div class="fields">${rowField('需求编号','request_id',r.request_id,i)}${rowField('素材标题','title_cn',r.title_cn,i)}${rowField('结构','structure',r.structure,i)}${rowField('备注 / 特殊授权','notes',r.notes,i)}</div><p class="hint">来源：${esc(r.source||'手动添加')}</p>${r.conversion_notes?.length?`<p class="hint">${r.conversion_notes.map(esc).join('<br>')}</p>`:''}${r.original_cells?`<details><summary class="hint">Excel 原始内容</summary><p class="hint">${r.original_cells.filter(Boolean).map(esc).join(' · ')}</p></details>`:''}</div></details></article>`).join('')+(current.media_managed?(current.deleted_assets||[]).map(a=>`<p class="hint">已删除：${esc(a.title)} <button type="button" class="secondary" data-restore-asset="${esc(a.request_id)}">恢复素材</button></p>`).join(''):'');renderClipTextActions();renderValidation();$('saveState').textContent=!hasDraftData(d)?'标准化内容待填写':dirty?'有未保存修改 · 正片按时间线自动准备':(structured?'编辑内容已保存':'标准化内容已保存');controls();scheduleOriginalsLookup();scheduleSubtitleLangLookup()}
const hookStyleNames={auto:'AI 自动风格',default:'清晰简洁',neon_reversal:'反转霓虹',danger_warning:'危险警示',ceo_luxury:'身份权力',emotional_diary:'情感日记',cold_mystery:'冷调悬疑',raw_conflict:'直接冲突'};
function hookOptions(r){return r.hook_options??={mode:'ai',style:'auto',position:'auto',duration_ms:null,manual_ranges:[]}}
function hookPlain(text){return String(text||'').replace(/\*\*(.+?)\*\*/gs,'$1').replace(/\s+/gu,' ').trim()}
function hookTokens(text){return Array.from(hookPlain(text).matchAll(/[\p{Script=Han}]|[\p{L}\p{N}]+(?:['’-][\p{L}\p{N}]+)*/gu),m=>({text:m[0],start:Array.from(hookPlain(text).slice(0,m.index)).length,end:Array.from(hookPlain(text).slice(0,m.index)).length+Array.from(m[0]).length}))}
function hookTypography(r,i){const o=hookOptions(r),custom=(o.font&&o.font!=='auto')||o.font_size!=null||o.text_color||o.accent_color;return `<details class="hook-typography" ${custom?'open':''}><summary>自定义字体与颜色 <span class="hint">${custom?'已自定义':'可选'}</span></summary><p class="hint">只覆盖你修改的项目，其余沿用风格默认。切换风格会保留自定义设置。</p><div class="fields">${hookSelect(i,'font','字体',o.font||'auto',{auto:'随风格',sans:'无衬线粗体',sans_italic:'无衬线粗斜体',serif:'衬线粗体',cjk:'思源黑体 · 中日韩'})}<div><label for="hook-size-${i}">字号（32～96，留空为自动）</label><input id="hook-size-${i}" type="number" min="32" max="96" step="1" placeholder="自动适配" data-row="${i}" data-hook-field="font_size" value="${o.font_size??''}"></div>${[['text_color','文字颜色','#ffffff'],...r.composition?[]:[['accent_color','强调颜色','#ffb347']]].map(([key,label,fallback])=>`<div><label for="hook-${key}-${i}">${label} <span class="hint" data-color-state="${i}-${key}">${o[key]?'自定义':'随风格'}</span></label><input id="hook-${key}-${i}" type="color" data-row="${i}" data-hook-field="${key}" value="${esc(o[key]||fallback)}"></div>`).join('')}</div><p class="hint">字号按 1080 宽画面设置，预览等比例缩放。${r.composition?'':'强调颜色只作用于画重点的词；选择「不强调」时不生效。'}</p><button type="button" class="quiet" data-row="${i}" data-reset-typography="${i}">清除自定义，恢复风格默认</button></details>`}
function hookSettings(r,i){const o=hookOptions(r),opening=r.composition?.opening;const style=opening?composeSelect(i,'opening.style','字幕风格',opening.style,composeStyles):hookSelect(i,'style','字幕风格',o.style,hookStyleNames);const behavior=opening?`${composeSelect(i,'opening.position','位置',opening.position,{top:'上方',middle:'中间',bottom:'下方'})}<div><label for="opening-duration-${i}">显示时长（秒）</label><input id="opening-duration-${i}" type="number" min="1" max="20" step="0.1" data-row="${i}" data-compose="opening.duration_s" value="${esc(opening.duration_s)}"></div>`:`${hookSelect(i,'mode','画重点',o.mode,{ai:'AI 理解语义',manual:'手工选词',none:'不强调'})}${hookSelect(i,'position','位置',o.position,{auto:'AI 避让人物和字幕',top:'上方',middle:'中间',bottom:'下方'})}<div><label for="hook-duration-${i}">显示时长（秒）</label><input id="hook-duration-${i}" type="number" min="1" max="20" step="0.1" placeholder="自动 4.5～9 秒" data-row="${i}" data-hook-field="duration_ms" value="${o.duration_ms==null?'':o.duration_ms/1000}"></div>`;return `<section class="hook-settings"><details class="hook-display" ${!opening&&o.mode==='manual'?'open':''}><summary>字幕样式与显示 <span class="hint">风格、字体、位置、时长</span></summary><div class="hook-display-body">${style}${hookTypography(r,i)}<div class="fields">${behavior}</div>${opening?'':`<div class="hook-word-tools" data-hook-words="${i}">${hookWords(r,i)}</div>`}<p class="hint">以上设置仅作用于开头字幕，显示时长可设为 1～20 秒，最多三行，支持 Enter 换行。</p></div></details><button type="button" class="secondary" data-row="${i}" data-hook-preview="${i}">保存并预览字幕</button><div class="hook-preview-result" data-hook-result="${i}">${hookPreviewMarkup(i)}</div></section>`}

function hookSelect(i,key,label,value,items){return `<div><label for="hook-${key}-${i}">${label}</label><select id="hook-${key}-${i}" data-row="${i}" data-hook-field="${key}">${Object.entries(items).map(([k,v])=>`<option value="${k}" ${value===k?'selected':''}>${v}</option>`).join('')}</select></div>`}
function hookWords(r,i){const o=hookOptions(r);if(o.mode!=='manual')return `<p class="hint">${o.mode==='none'?'整段文字使用文字颜色，不使用强调颜色。':'AI 选择需要强调的词，并使用强调颜色；也可改为手工选词。'}</p>`;return `<p class="hint">点击词语切换强调；相邻词会合并。</p><div class="hook-words">${hookTokens(r.hook_text).map((t,n)=>`<button type="button" aria-pressed="${(o.manual_ranges||[]).some(s=>s.start<=t.start&&s.end>=t.end)}" class="${(o.manual_ranges||[]).some(s=>s.start<=t.start&&s.end>=t.end)?'chosen':''}" data-hook-token="${i}" data-token="${n}">${esc(t.text)}</button>`).join('')}</div>`}
function hookPreviewMarkup(i){const job=current&&hookTasks.get(hookTaskKey(current.id,current.draft.rows[i]?.request_id));const preview=hookPreviews.get(hookPreviewKey(i));if(!preview){if(hookPending(job))return `<p class="hint" role="status">${job.status==='queued'?'Hook 预览已排队，轮到后自动处理；可以继续编辑。':esc(job.progress||'Hook 在后台处理中，可以继续编辑。')}</p>`;if(job?.status==='failed')return `<p class="notice warning">${esc(job.error||'Hook 预览未完成，可重试。')}</p>`;if(job?.status==='superseded')return '<p class="hint">设置已更新，旧预览未采用；保存后可重新预览。</p>';return '<p class="hint">保存后生成手机尺寸预览；尚未下载原片时展示排版。</p>';}const d=preview.decision;return `<img class="hook-preview-image" src="${preview.image}" alt="Hook 手机尺寸预览"><p class="hint">${esc(preview.notice)} 显示 ${seconds(d.duration_ms)} · ${esc(d.label_zh||hookStyleNames[d.style_id])}</p><p>${esc(d.emphasis?.reason||'')} ${esc((d.emphasis?.highlights||[]).map(h=>h.phrase).join(' · '))}</p>${[d.placement?.warning,d.readability_warning,d.sampling?.warning].filter(Boolean).map(w=>`<p class="notice warning">${esc(w)}</p>`).join('')}<p class="hint">${preview.sources_complete?'确认制作时，设置与原片仍匹配的预览会用于新版本。':'原片未齐或片尾未确定；制作时会重新检查画面位置。'}</p>`}
function invalidateHook(i){const key=hookTaskKey(current.id,current.draft.rows[i].request_id);hookInputEpochs.set(key,(hookInputEpochs.get(key)||0)+1);delete hookOptions(current.draft.rows[i]).preview_key;hookPreviews.delete(key);const box=document.querySelector(`[data-hook-result="${i}"]`);if(box)box.innerHTML='<p class="hint">设置已变化，请重新预览。</p>'}
function seconds(ms){return (Number(ms)/1000).toFixed(3)+' 秒'}
function clock(ms){if(ms===null||ms===undefined)return '待读取片尾';const n=Number(ms);return String(Math.floor(n/60000)).padStart(2,'0')+':'+((n%60000)/1000).toFixed(3).padStart(6,'0')}
function clipMillis(clip,side){if(clip.time_format)return null;const values=['m','s','ms'].map(key=>{const text=String(clip[side+'_'+key]??'').trim();return text===''?'0':text});if(values.some(value=>!/^\d{1,3}$/.test(value)))return null;const [minutes,secs,millis]=values.map(Number);if(secs>59||millis>999||minutes>999)return null;return minutes*60000+secs*1000+millis}
function localTiming(row){const segments=[];let total=0;(row.clips||[]).forEach(clip=>{const episode=String(clip.episode||'').replace(/^ep/i,'').trim();const start=clipMillis(clip,'start'),end=clipMillis(clip,'end');if(!/^[1-9]\d{0,2}$/.test(episode)||Number(episode)>500||start===null||end===null||end<=start)return;segments.push({segment:segments.length+1,type:'episode',episode:'EP'+Number(episode),start_ms:start,end_ms:end,duration_ms:end-start,error:'',source_status:'missing'});total+=end-start});return {segments,planned_duration_ms:total,known_duration_ms:total,pending_endings:0}}
function mergedTiming(local,server){if(!server)return local;return {...local,segments:local.segments.map((segment,index)=>{const remote=(server.segments||[])[index];if(!remote||remote.episode!==segment.episode||remote.start_ms!==segment.start_ms||remote.end_ms!==segment.end_ms)return segment;return {...segment,error:remote.error||'',source_status:remote.source_status||segment.source_status,source_duration_ms:remote.source_duration_ms}})}}
function timingTable(t,hint){const invalid=t.segments.some(s=>s.error),failed=t.segments.filter(s=>s.source_status==='failed').length,pending=t.segments.filter(s=>!s.error&&s.source_status!=='failed'&&(s.duration_ms===null||['missing','waiting','queued','downloading','checking'].includes(s.source_status))).length;const summary=!t.segments.length?'填写集号和时间后显示时长':invalid?'选段需要核对':t.pending_endings?'已确定 '+seconds(t.known_duration_ms)+'，另有 '+t.pending_endings+' 段待读取片尾':'预计总时长 '+seconds(t.planned_duration_ms);const rows=t.segments.length?t.segments.map(s=>`<tr><td>${s.segment}</td><td>${esc(s.type==='episode'?s.episode:'字卡：'+s.text)}</td><td>${s.type==='episode'?clock(s.start_ms):'—'}</td><td>${s.type==='episode'?clock(s.end_ms):'—'}</td><td>${s.duration_ms===null?'待核对':seconds(s.duration_ms)}</td><td>${esc(s.error||({missing:'等待正片',waiting:'等待下载位置',queued:'正片下载排队中',downloading:'正在下载正片',failed:'下载失败，可重试',checking:'正在读取时长',ready:s.type==='episode'?'已核对 · '+seconds(s.source_duration_ms):'字卡'}[s.source_status]||'待核对'))}</td></tr>`).join(''):'<tr><td colspan="6">填好一段集号和时间后，这里显示时长。</td></tr>';return `<details class="timing-explanation" open data-needs-review="${invalid||failed?'1':'0'}"><summary>时间解析校对 · ${summary}${failed?' · '+failed+' 段下载失败':''}${pending?' · '+pending+' 段待核对':''}</summary><p class="hint">${hint}</p><div class="timing-table"><table><thead><tr><th>片段</th><th>来源</th><th>起点</th><th>终点</th><th>计划时长</th><th>原片核对</th></tr></thead><tbody>${rows}${t.ending_duration_ms?`<tr><td>结尾</td><td>静态画面</td><td>—</td><td>—</td><td>${seconds(t.ending_duration_ms)}</td><td>追加 · 静音</td></tr>`:''}</tbody></table></div></details>`}
function timingMarkup(i){const original=current.draft.rows[i],row={...original,clips:editorClips(original)};const server=(current.timing_explanation||[]).find(t=>t.request_id===row.request_id);if(row.clips?.some(c=>c.time_format==='source_frames_v1')){const lines=row.clips.map((c,n)=>{const format=side=>['m','s',c.time_format==='source_frames_v1'?'f':'ms'].map((key,j)=>padPart(c[side+'_'+key],j===2?3:2)).join(':');return `<tr><td>${n+1}</td><td>EP${esc(c.episode)}</td><td>${esc(format('start'))}</td><td>${esc(format('end'))}</td></tr>`}).join('');return `<div data-timing-index="${i}"><details class="timing-explanation" open><summary>时间解析校对 · 分:秒:帧</summary><p class="hint">帧从 0 开始，结束帧保留。请按原片填写分、秒、帧；旧项目时间保持原格式。</p><div class="timing-table"><table><thead><tr><th>片段</th><th>来源</th><th>开始画面</th><th>结束画面</th></tr></thead><tbody>${lines}</tbody></table></div></details></div>`}if(Array.isArray(row.clips))return `<div data-timing-index="${i}">${timingTable(withEndingTiming(mergedTiming(localTiming(row),server),original),'按填写的分:秒:毫秒计算，改时间后立即更新。原片就绪后核对片长。')}</div>`;if(!server)return `<div data-timing-index="${i}"><p class="hint">保存并校验后显示时间解析说明。</p></div>`;return `<div data-timing-index="${i}">${timingTable(withEndingTiming(server,original),'请对照 Excel 原文核对。原片就绪后自动更新片尾；修改时间线后需保存。')}</div>`}
function refreshClipTiming(i){const box=document.querySelector(`[data-timing-index="${i}"]`);if(!box)return;const markup=timingMarkup(i);if(box.timingMarkup===markup)return;const open=box.querySelector('details')?.open;box.outerHTML=markup;const updated=document.querySelector(`[data-timing-index="${i}"]`);updated.timingMarkup=markup;const details=updated.querySelector('details');if(details&&open!==undefined)details.open=open||details.dataset.needsReview==='1'}
function refreshTiming(){for(const box of document.querySelectorAll('[data-timing-index]'))refreshClipTiming(Number(box.dataset.timingIndex))}

function rowField(label,key,value,index){return `<div><label>${esc(label)}</label><input ${current?.media_managed&&key==='request_id'?'readonly':''} data-row="${index}" data-field="${key}" value="${esc(value)}"></div>`}
function renderPlan(){if(!$('planBox'))return;const p=current?.plan;$('planBox').innerHTML=p?`<h2>本批次的正片准备计划</h2><p>优先获取 EP1～EP10 的实际可用正片；只有 8 集的剧按 8 集处理。${p.extra.length?`本批引用后续集数，获取上限扩展到 EP${p.episode_limit}。`:''}</p><div class="hint">剪辑必须用到</div><div class="chips">${p.required.map(ep=>`<span class="chip">${esc(ep)}</span>`).join('')||'<span class="hint">仅字卡内容</span>'}</div><p class="hint">已有正片自动去重，所需集数未到齐时会暂停制作并提示。</p>`:'<h2>正片准备计划</h2><p>修正标准化内容并保存后，将按时间线自动计算所需集数。</p>'}
let originalsTicket=0;
const VIDEO_CONCURRENCY=1;
let originalsDownload={running:false,choosingDirectory:false,stopped:false,abort:null,frames:[],text:'',ratio:0};
function originalSize(bytes){const n=Number(bytes)||0;if(n<=0)return '';if(n<1024*1024)return `${Math.max(1,Math.round(n/1024))} KB`;return `${(n/1024/1024).toFixed(n>=10*1024*1024?0:1)} MB`}
function enteredDramaId(){const field=document.querySelector('#metadata [data-meta="drama_id"]');return String((field&&field.value)||current?.draft?.drama_id||'').trim()}
function originalUrl(episode){return appUrl('/api/batches/'+current.id+'/originals/'+encodeURIComponent(episode)+'?drama_id='+encodeURIComponent(enteredDramaId()))}
function originalFileUrl(episode){return appUrl('/api/batches/'+current.id+'/originals/'+encodeURIComponent(episode)+'/file?drama_id='+encodeURIComponent(enteredDramaId()))}
function originalsEpisodes(){return [...document.querySelectorAll('#originalsBox [data-original-pick]')].map(el=>el.dataset.originalPick)}
function originalsPicked(){return [...document.querySelectorAll('#originalsBox [data-original-pick]:checked')].map(el=>el.dataset.originalPick)}
function refreshOriginalsSelection(){
 const busy=originalsDownload.running||originalsDownload.choosingDirectory;
 for(const el of document.querySelectorAll('#originalsBox input:not([data-unavailable]),[data-languages],[data-original-download],#originalsRetry'))el.disabled=busy;
 const zip=$('originalsZip');if(zip)zip.hidden=busy;
 const picks=[...document.querySelectorAll('#originalsBox [data-original-pick]')],selected=picks.filter(el=>el.checked).length,all=$('originalsSelectAll');if(all){all.checked=picks.length>0&&selected===picks.length;all.indeterminate=selected>0&&selected<picks.length}const chosen=$('originalsDownloadSelected');if(chosen)chosen.disabled=busy||selected===0;const every=$('originalsDownloadAll');if(every)every.disabled=busy||picks.length===0;const choose=$('originalsChooseDir');if(choose)choose.disabled=busy;const note=$('originalsSelectedCount');if(note)note.textContent=selected?`已选 ${selected} 集`:'未选择'}
function originalsDirSupported(){return window.isSecureContext&&typeof window.showDirectoryPicker==='function'}
function originalsDirDb(){return new Promise((resolve,reject)=>{const request=indexedDB.open('exactcut-originals',1);request.onupgradeneeded=()=>request.result.createObjectStore('dirs');request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error)})}
function readOriginalsDir(){return originalsDirDb().then(db=>new Promise((resolve,reject)=>{const request=db.transaction('dirs','readonly').objectStore('dirs').get('save');request.onsuccess=()=>resolve(request.result||null);request.onerror=()=>reject(request.error)}))}
function writeOriginalsDir(handle){return originalsDirDb().then(db=>new Promise(resolve=>{const tx=db.transaction('dirs','readwrite');tx.objectStore('dirs').put(handle,'save');tx.oncomplete=()=>resolve();tx.onerror=()=>resolve()})).catch(()=>{})}
async function refreshOriginalsDirLabel(){const label=$('originalsDirLabel');if(!label)return;if(!originalsDirSupported()){label.textContent='当前浏览器不能选择目录，文件会保存到浏览器的下载文件夹。';return}try{const saved=await readOriginalsDir();if(saved&&await saved.queryPermission({mode:'readwrite'})==='granted'){label.textContent=`保存到「${saved.name}」下的剧号目录`;return}}catch{}label.textContent='下载前选择一个文件夹，文件会放进其中的剧号目录。'}
async function ensureOriginalsDir(force){if(!force){try{const saved=await readOriginalsDir();if(saved){let perm=await saved.queryPermission({mode:'readwrite'});if(perm==='prompt')perm=await saved.requestPermission({mode:'readwrite'});if(perm==='granted')return saved}}catch{}}const picked=await window.showDirectoryPicker({id:'exactcut-originals',mode:'readwrite',startIn:'downloads'});await writeOriginalsDir(picked);return picked}
function originalBytes(episode){const row=document.querySelector(`#originalsBox [data-original-pick="${episode}"]`)?.closest('.original-row');return Number(row?.dataset.bytes)||0}
function originalsJob(){let el=$('originalsJob');if(el)return el;el=document.createElement('div');el.id='originalsJob';el.hidden=true;el.innerHTML='<div class="originals-job-row"><p class="originals-job-text"></p><button type="button" class="secondary" id="originalsStop">停止</button></div><div class="originals-job-bar" aria-hidden="true"><span></span></div>';document.body.appendChild(el);el.querySelector('#originalsStop').onclick=()=>{if(originalsDownload.running)stopOriginalDownloads();else el.hidden=true};return el}
function paintOriginalsProgress(text,ratio,done){originalsDownload.text=text;originalsDownload.ratio=ratio;const inline=document.querySelector('[data-originals-progress]');if(inline)inline.textContent=text;const inlineStop=$('originalsStopInline');if(inlineStop)inlineStop.hidden=!originalsDownload.running;const job=originalsJob();job.hidden=false;job.querySelector('.originals-job-text').textContent=text;job.querySelector('.originals-job-bar span').style.width=`${Math.round(Math.max(0,Math.min(1,ratio||0))*100)}%`;const stop=job.querySelector('#originalsStop');stop.textContent=done?'关闭':'停止'}
function restoreOriginalsProgress(){if(!originalsDownload.text)return;const inline=document.querySelector('[data-originals-progress]');if(inline)inline.textContent=originalsDownload.text;const inlineStop=$('originalsStopInline');if(inlineStop)inlineStop.hidden=!originalsDownload.running;const job=$('originalsJob');if(originalsDownload.running||(job&&!job.hidden))paintOriginalsProgress(originalsDownload.text,originalsDownload.ratio,!originalsDownload.running)}
function stopOriginalDownloads(){if(!originalsDownload.running)return;originalsDownload.stopped=true;const abort=originalsDownload.abort;abort?.abort();for(const frame of originalsDownload.frames)frame.remove();originalsDownload.frames=[];if(abort)return;originalsDownload.running=false;refreshOriginalsSelection();paintOriginalsProgress('已停止。',originalsDownload.ratio,true)}
async function writeOriginalFile(dir,drama,episode,expected,onProgress,sourceUrl=originalFileUrl(episode),clean=false){const root=await dir.getDirectoryHandle(String(drama),{create:true});const folder=clean?await root.getDirectoryHandle('video',{create:true}):root;const name=episode+'.mp4';try{const existing=await folder.getFileHandle(name);const file=await existing.getFile();if(expected>0&&file.size===expected)return 'cached'}catch(error){if(error?.name!=='NotFoundError')throw error}if(originalsDownload.stopped){const error=new Error('已停止');error.name='AbortError';throw error}const handle=await folder.getFileHandle(name,{create:true});const writable=await handle.createWritable();let response;try{response=await fetch(sourceUrl,{cache:'no-store',credentials:'same-origin',referrerPolicy:'no-referrer',signal:originalsDownload.abort.signal})}catch(error){await writable.abort().catch(()=>{});throw error}if(!response.ok||!response.body){let message='保存失败';try{message=(await response.json()).error||message}catch{}await writable.abort().catch(()=>{});throw Error(message)}const reader=response.body.getReader();const total=Number(response.headers.get('Content-Length'))||expected;let received=0;try{while(true){if(originalsDownload.stopped){const error=new Error('已停止');error.name='AbortError';throw error}const step=await reader.read();originalsDownload.abort.signal.throwIfAborted();if(step.done)break;await writable.write(step.value);received+=step.value.byteLength;onProgress(received,total)}if((total>0&&received!==total)||(expected>0&&received!==expected))throw Error('这集原片下载异常，请刷新原片列表后重新下载')}catch(error){await reader.cancel().catch(()=>{});await writable.abort().catch(()=>{});throw error}await writable.close();return 'saved'}
function startBrowserOriginalDownloads(list,clean,urls){
 const frames=[];
 Object.assign(originalsDownload,{running:true,stopped:false,frames});
 refreshOriginalsSelection();
 function next(index){
  if(frames!==originalsDownload.frames||originalsDownload.stopped)return;
  if(clean){
   paintOriginalsProgress(`正在下载无字幕视频 (${index+1}/${list.length})`,index/list.length,false);
   frames.push(originalDownloadFrame(urls[index]));
   if(index+1<list.length){setTimeout(()=>next(index+1),150);return}
  }else for(const url of urls)frames.push(originalDownloadFrame(url));
  const message=list.length===1?`${list[0]} 已开始下载。`:`${list.length} 集已逐个开始，每集单独保存。`;
  paintOriginalsProgress(message,1,false);toast(list.length===1?`开始下载 ${list[0]}`:`开始逐集下载 ${list.length} 集`);
  setTimeout(()=>{
   if(frames!==originalsDownload.frames)return;
   originalsDownload.running=false;refreshOriginalsSelection();paintOriginalsProgress(message,1,true);
  },1500);
 }
 next(0);
}
function originalDownloadFrame(url){
 const frame=document.createElement('iframe');frame.setAttribute('aria-hidden','true');frame.referrerPolicy='no-referrer';
 frame.style.cssText='position:fixed;left:0;top:0;width:0;height:0;border:0';frame.src=url;
 document.body.appendChild(frame);setTimeout(()=>frame.remove(),120000);return frame;
}
function selectedOriginalLanguages(){return [...document.querySelectorAll('[data-original-language]:checked')].map(el=>el.value)}
function originalSubtitlePath(batch,drama,episodes,locales,format){
 const query=new URLSearchParams({drama_id:drama,episodes:episodes.map(ep=>ep.slice(2)).join(','),locales:locales.join(','),format});
 return `/api/batches/${batch}/originals/subtitles?${query}`;
}
async function downloadOriginalZip(batch,drama,list,locales){
 const selected=new Set(list),available=new Set();
 const matching=originalsLookup.catalog.subtitles.filter(sub=>locales.includes(sub.locale)&&sub.episodes.some(ep=>selected.has(ep)));
 if(!matching.length)return false;
 for(const sub of matching)for(const ep of sub.episodes)available.add(ep);
 const path=originalSubtitlePath(batch,drama,list.filter(ep=>available.has(ep)),matching.map(sub=>sub.locale),'zip');
 const controller=new AbortController(),signal=controller.signal;
 Object.assign(originalsDownload,{running:true,stopped:false,abort:controller,frames:[]});
 refreshOriginalsSelection();paintOriginalsProgress('正在下载字幕 (.zip)',0,false);
 try{
  const response=await fetch(appUrl(path),{cache:'no-store',signal});
  if(!response.ok){
   const body=await response.json().catch(()=>null);
   throw Error(body?.error||`字幕下载失败 (${response.status})`);
  }
  const blob=await response.blob();
  signal.throwIfAborted();
  const link=document.createElement('a'),url=URL.createObjectURL(blob);
  link.href=url;link.download=drama+'_srt.zip';document.body.appendChild(link);
  try{link.click()}finally{link.remove();setTimeout(()=>URL.revokeObjectURL(url),60000)}
  return true;
 }finally{
  originalsDownload.running=false;originalsDownload.abort=null;refreshOriginalsSelection();
 }
}
async function saveOriginalSubtitles(dir,batch,drama,list,locales,signal){
 const root=await dir.getDirectoryHandle(drama,{create:true});
 const folder=await root.getDirectoryHandle('subtitle',{create:true});
 let missing=0;
 const groups=list.length===1?[locales]:locales.map(loc=>[loc]);
 for(const [index,group] of groups.entries()){
  signal.throwIfAborted();
  paintOriginalsProgress(`正在下载字幕 (${list.length===1?locales.length:index+1}/${locales.length} 语种)`,index/groups.length,false);
  const bundle=await api(originalSubtitlePath(batch,drama,list,group,'json'),undefined,{signal});
  missing+=bundle.missing?.length||0;
  for(const f of bundle.files){
   signal.throwIfAborted();
   if(!group.includes(f.locale)||!list.includes(f.episode)||f.name!==f.episode+'.srt')throw Error('字幕文件不匹配，请刷新原片列表');
   const sub=await folder.getDirectoryHandle(f.locale,{create:true});
   const handle=await sub.getFileHandle(f.name,{create:true});
   const writable=await handle.createWritable();
   try{
    const bytes=Uint8Array.from(atob(f.b64),c=>c.charCodeAt(0));
    if(bytes.byteLength!==f.bytes)throw Error('字幕文件大小异常，请重试');
    signal.throwIfAborted();
    await writable.write(bytes);
    signal.throwIfAborted();
    await writable.close();
   }catch(error){await writable.abort().catch(()=>{});throw error}
  }
 }
 return missing;
}
async function startOriginalDownloads(episodes,zipOnly=false){
 const list=[...new Set(episodes)].filter(Boolean);
 if(!list.length){toast('请先选择要下载的集',true);return}
 if(!current)return;
 if(originalsDownload.running||originalsDownload.choosingDirectory){toast('正在处理下载，请稍候',true);return}
 const batch=current.id,drama=enteredDramaId(),clean=document.querySelector('[name=originalVariant]:checked')?.value==='clean';
 const locales=selectedOriginalLanguages();
 if(!originalsDirSupported()){
  const urls=list.map(ep=>originalUrl(ep)+(clean?'&variant=clean':''));
  try{
   const saved=clean&&locales.length&&await downloadOriginalZip(batch,drama,list,locales);
   if(zipOnly){
    const message=saved?'字幕 ZIP 已开始下载。':'所选集暂无对应语种字幕';
    paintOriginalsProgress(message,saved?1:0,true);toast(message,!saved);return;
   }
   startBrowserOriginalDownloads(list,clean,urls);
  }catch(error){
   const stopped=error.name==='AbortError',message=stopped?'已停止。':error.message||'字幕下载失败';
   paintOriginalsProgress(message,0,true);toast(message,!stopped);
  }
  return;
 }
 const files=list.map(episode=>({episode,expected:originalBytes(episode),url:originalFileUrl(episode)+(clean?'&variant=clean':'')}));
 let dir;
 originalsDownload.choosingDirectory=true;refreshOriginalsSelection();
 try{dir=await ensureOriginalsDir(false)}
 catch(error){if(error?.name!=='AbortError')toast('请允许选择保存目录',true);return}
 finally{originalsDownload.choosingDirectory=false;refreshOriginalsSelection()}
 if(batch!==current?.id||batch!==selectedId)return;
 const controller=new AbortController(),signal=controller.signal;
 Object.assign(originalsDownload,{running:true,stopped:false,abort:controller,frames:[]});
 refreshOriginalsSelection();
 let saved=0,skipped=0;
 const target=dir.name+'/'+drama+(clean?'/video':'');
 async function save({episode,expected,url},index){
  signal.throwIfAborted();
  const title=clean?`正在下载无字幕视频 (${index+1}/${list.length})`:`正在保存 ${episode}（${index+1}/${list.length}）`;
  paintOriginalsProgress(`${title} 到 ${target}`,index/list.length,false);
  const outcome=await writeOriginalFile(dir,drama,episode,expected,(received,total)=>{
   const ratio=total?received/total:0;
   paintOriginalsProgress(`${title} ${originalSize(received)}${total?` / ${originalSize(total)}`:''}，到 ${target}`,(index+ratio)/list.length,false);
  },url,clean);
  if(outcome==='cached')skipped++;else saved++;
 }
 try{
  const missing=clean&&locales.length?await saveOriginalSubtitles(dir,batch,drama,list,locales,signal):0;
  for(let i=0;i<files.length;i+=VIDEO_CONCURRENCY){
   await Promise.all(files.slice(i,i+VIDEO_CONCURRENCY).map((file,j)=>save(file,i+j)));
  }
  signal.throwIfAborted();
  paintOriginalsProgress(`已保存到「${target}」。新写入 ${saved} 集${skipped?`，已有 ${skipped} 集跳过`:''}。${missing?`字幕缺失 ${missing} 个。`:''}`,1,true);
  toast(saved?`已保存 ${saved} 集到「${target}」`:`「${target}」里已有这些集`);
 }catch(error){
  const message=signal.aborted?`已停止。已写入 ${saved} 集到「${target}」。`:error?.name==='NotFoundError'?'之前选的保存目录已经不在了，请点「选择目录」再选一次。':(error.message||'保存失败');
  paintOriginalsProgress(message,originalsDownload.ratio,true);toast(message,!signal.aborted);
 }finally{
  originalsDownload.running=false;originalsDownload.abort=null;refreshOriginalsSelection();refreshOriginalsDirLabel();
  const inlineStop=$('originalsStopInline');if(inlineStop)inlineStop.hidden=true;
 }
}
function refreshOriginalsPending(){const note=document.querySelector('[data-originals-pending]');if(!note)return;note.hidden=String(current?.draft?.drama_id||'').trim()===($('originalsBox')?.dataset.drama||'')}
let originalsController=null;
// 切项目主动取消的请求带这个原因，诊断脚本据此不记为 network_error。
function navigationAbort(){return Object.assign(Error('切换项目，已取消旧请求'),{name:'NavigationAbort'})}
function cancelBatchLookups(){clearTimeout(originalsLookupTimer);originalsLookupTimer=0;originalsController?.abort(navigationAbort());originalsController=null;originalsLookup.ticket++;originalsLookup.batchId='';originalsLookup.status='idle';clearTimeout(subtitleLangTimer);subtitleLangTimer=0;subtitleLangController?.abort(navigationAbort());subtitleLangController=null;subtitleLangLookup.ticket++;subtitleLangLookup.batchId='';subtitleLangLookup.status='idle';const box=$('originalsBox');if(box){box.dataset.key='';box.dataset.state=''}clearTimeout(prefetchTimer);prefetchSources.controller?.abort(navigationAbort());prefetchSources.controller=null;prefetchSources.ticket=(prefetchSources.ticket||0)+1;prefetching=false;delete scheduleSourcePrefetch.navigationKey}
let originalsLookup={ticket:0,batchId:'',drama:'',status:'idle',episodes:[],notice:'',catalog:null},originalsLookupTimer=0;
let subtitleLangController=null,subtitleLangLookup={ticket:0,batchId:'',drama:'',status:'idle',languages:{},notice:''},subtitleLangTimer=0;
function isDraftEditable(){if(!current)return false;const r=current.runtime;return (r.status==='draft'||current.media_managed&&controls.editingId===current.id)&&!r.archived&&!current.deleted_at&&!Boolean(controls.endingUploads?.size)&&!(current.media_managed&&busy.size>0)}
function paintSubtitleLanguages(){const select=$('meta-subtitle_language');if(!select||!current)return;const selected=subtitleLanguage(),drama=enteredDramaId(),editable=isDraftEditable(),matched=subtitleLangLookup.batchId===current.id&&subtitleLangLookup.drama===drama;select.value=selected;select.disabled=!editable;for(const item of SUBTITLE_LANGUAGES){const code=item.code,opt=select.querySelector(`option[value="${code}"]`);if(!opt)continue;let hint=item.defaultHint,disabled=false;if(code==='en'){hint=item.defaultHint;disabled=false}else if(!validDramaId(drama)){hint='填完剧 ID 后检查';disabled=selected!==code}else if(!matched||subtitleLangLookup.status==='idle'||subtitleLangLookup.status==='loading'){hint='检查中…';disabled=selected!==code}else if(subtitleLangLookup.status==='error'){hint='暂未确认';disabled=false}else{const info=subtitleLangLookup.languages[code];if(info?.available===true){hint=info.subtitle_count?`可用 · ${info.subtitle_count} 集字幕`:'可用';disabled=false}else if(info?.available===false){hint=info.reason||'该剧暂无字幕';disabled=selected!==code}else{hint='暂未确认';disabled=false}}opt.textContent=`${item.label}（${hint}）`;opt.disabled=disabled}const selectedInfo=matched&&subtitleLangLookup.status==='ready'?subtitleLangLookup.languages[selected]:null;const invalidSelection=selected!=='en'&&selectedInfo&&selectedInfo.available===false;select.classList.toggle('invalid',!!invalidSelection);const statusBox=$('subtitleLangStatusBox'),statusEl=$('subtitleLangStatus'),retry=$('subtitleLangRetry');if(!statusBox||!statusEl)return;let msg='',state='',showRetry=false;if(invalidSelection){msg=`当前已选${subtitleLanguageLabel(selected)}，但${selectedInfo.reason||'该剧暂无对应字幕'}，请切换语言或核对剧 ID。`;state='missing'}else if(matched&&subtitleLangLookup.status==='error'){msg='字幕目录暂时读不到';state='missing';showRetry=true}else if(matched&&subtitleLangLookup.notice){msg=subtitleLangLookup.notice;state='missing';showRetry=true}else if(matched&&subtitleLangLookup.status==='loading'){msg='正在检查该剧的字幕语言…'}else if(matched&&subtitleLangLookup.status==='ready'){const extras=SUBTITLE_LANGUAGES.filter(l=>l.code!=='en'&&subtitleLangLookup.languages[l.code]?.available===true).map(l=>{const c=subtitleLangLookup.languages[l.code]?.subtitle_count;return c?`${l.label} ${c} 集`:l.label});msg=extras.length?`可选：英语、${extras.join('、')}`:'当前仅英语原片可用';state=extras.length?'ready':''}else if(!validDramaId(drama)){msg='填完剧 ID 后自动检查多语言字幕'}statusEl.textContent=msg;statusBox.hidden=!msg;statusBox.className='subtitle-lang-lookup'+(state?' '+state:'');if(retry)retry.hidden=!showRetry}
function beginSubtitleLangLookup(refresh=false){subtitleLangTimer=0;if(!current)return;const drama=enteredDramaId(),batchId=current.id;if(!validDramaId(drama))return;subtitleLangController?.abort(navigationAbort());const controller=new AbortController();subtitleLangController=controller;const ticket=++subtitleLangLookup.ticket;subtitleLangLookup={ticket,batchId,drama,status:'loading',languages:{},notice:''};paintSubtitleLanguages();api('/api/batches/'+batchId+'/subtitle-languages?drama_id='+encodeURIComponent(drama)+(refresh?'&refresh=1':''),undefined,{signal:controller.signal}).then(data=>{if(controller.signal.aborted||ticket!==subtitleLangLookup.ticket||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama||(data.drama_id&&data.drama_id!==drama))return;const map={};for(const item of (data.languages||[]))if(item&&item.code)map[item.code]=item;subtitleLangLookup={ticket,batchId,drama,status:'ready',languages:map,notice:data.notice||''};paintSubtitleLanguages()}).catch(()=>{if(controller.signal.aborted||ticket!==subtitleLangLookup.ticket||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama)return;subtitleLangLookup={ticket,batchId,drama,status:'error',languages:{},notice:''};paintSubtitleLanguages()})}
function scheduleSubtitleLangLookup(force=false){if(!current)return;const drama=enteredDramaId(),batchId=current.id;if(!validDramaId(drama)){clearTimeout(subtitleLangTimer);subtitleLangTimer=0;subtitleLangLookup={ticket:++subtitleLangLookup.ticket,batchId,drama:'',status:'idle',languages:{},notice:''};paintSubtitleLanguages();return}if(!force&&subtitleLangLookup.batchId===batchId&&subtitleLangLookup.drama===drama&&['loading','ready','error'].includes(subtitleLangLookup.status)){clearTimeout(subtitleLangTimer);subtitleLangTimer=0;paintSubtitleLanguages();return}const navigation=subtitleLangLookup.batchId!==batchId;if(force){clearTimeout(subtitleLangTimer);subtitleLangTimer=0;beginSubtitleLangLookup(true);return}if(subtitleLangTimer&&subtitleLangLookup.batchId===batchId&&subtitleLangLookup.drama===drama&&subtitleLangLookup.status==='idle'){paintSubtitleLanguages();return}clearTimeout(subtitleLangTimer);subtitleLangLookup={ticket:++subtitleLangLookup.ticket,batchId,drama,status:'idle',languages:{},notice:''};paintSubtitleLanguages();subtitleLangTimer=setTimeout(()=>beginSubtitleLangLookup(false),navigation?150:500)}
function validDramaId(value){return /^\d{6}$/.test(value)&&Number(value)>=101050&&Number(value)<=999999}
function episodeNumbers(labels){return labels.map(label=>Number(String(label).replace(/^EP/i,''))).filter(number=>Number.isInteger(number)&&number>0).sort((a,b)=>a-b)}
function episodeSpan(labels){const numbers=episodeNumbers(labels);if(!numbers.length)return '';const contiguous=numbers.every((number,index)=>index===0||number===numbers[index-1]+1);if(contiguous)return numbers.length===1?`EP${numbers[0]}`:`EP${numbers[0]}–EP${numbers[numbers.length-1]}`;if(numbers.length<=8)return numbers.map(number=>'EP'+number).join('、');return numbers.slice(0,6).map(number=>'EP'+number).join('、')+` 等 ${numbers.length} 集`}
function draftEpisodeLabels(){const found=new Set();const add=value=>{const text=String(value||'').replace(/^ep/i,'').trim();if(/^[1-9]\d{0,2}$/.test(text))found.add(Number(text))};for(const row of current?.draft?.rows||[]){for(const clip of row.clips||[])add(clip.episode);for(const plot of row.composition?.plots||[])add(plot.episode)}return [...found].sort((a,b)=>a-b).map(number=>'EP'+number)}
function allOriginalEpisodes(){
 const catalog=originalsLookup.catalog;
 const labels=[...(catalog?.episodes||[]),...(catalog?.clean?.episodes||[])].map(row=>row.episode);
 return [...new Set(episodeNumbers(labels))].map(n=>'EP'+n);
}
function missingDraftEpisodes(){
 if(originalsLookup.status!=='ready'||originalsLookup.notice)return [];
 const catalog=originalsLookup.catalog,lang=subtitleLanguage();
 const locale=SUBTITLE_LANGUAGES.find(l=>l.code===lang).locale;
 const subtitles=new Set(catalog?.subtitles?.find(s=>s.locale===locale)?.episodes||[]);
 const present=new Set(lang==='en'?originalsLookup.episodes:[]);
 for(const row of catalog?.clean?.episodes||[])if(subtitles.has(row.episode))present.add(row.episode);
 return draftEpisodeLabels().filter(label=>!present.has(label));
}
function originalsStatusText(){
 if(originalsLookup.status==='loading')return '正在检查阿里云原片…';
 if(originalsLookup.status==='error')return '原片列表暂时读不到';
 if(originalsLookup.status==='missing')return '物料库里暂未找到这部剧的原片';
 if(originalsLookup.status!=='ready')return '';
 const episodes=allOriginalEpisodes(),missing=missingDraftEpisodes();
 let text=`有 ${episodes.length} 集原片（${episodeSpan(episodes)}）`;
 if(missing.length){
  const clean=new Set((originalsLookup.catalog?.clean?.episodes||[]).map(row=>row.episode));
  const absent=missing.filter(ep=>!episodes.includes(ep));
  const noClean=missing.filter(ep=>episodes.includes(ep)&&!clean.has(ep));
  const noSubtitle=missing.filter(ep=>clean.has(ep));
  if(absent.length)text+=`。时间线里的 ${absent.join('、')} 不在物料库`;
  if(noClean.length)text+=`。时间线里的 ${noClean.join('、')} 缺少无字幕视频`;
  if(noSubtitle.length)text+=`。时间线里的 ${noSubtitle.join('、')} 缺少${subtitleLanguageLabel(subtitleLanguage())}字幕`;
 }
 if(originalsLookup.notice)text+=`。${originalsLookup.notice}`;
 return text;
}
function paintOriginalsAvailability(){const button=$('originalsOpen'),note=$('originalsStatus'),box=$('originalsLookup'),retry=$('originalsLookupRetry');if(!button||!note||!box)return;const drama=enteredDramaId(),currentLookup=originalsLookup.batchId===current?.id&&originalsLookup.drama===drama;button.disabled=!(currentLookup&&originalsLookup.status==='ready');button.textContent='下载原片';const text=currentLookup?originalsStatusText():'';note.textContent=text;box.hidden=!text;box.className='originals-lookup'+(currentLookup&&(originalsLookup.status==='missing'||originalsLookup.status==='error'||missingDraftEpisodes().length)?' missing':'');if(retry)retry.hidden=!(currentLookup&&originalsLookup.status==='error')}
function rememberOriginals(batchId,drama,data){const rows=(Array.isArray(data.episodes)?data.episodes:[]).filter(item=>item&&item.episode).map(item=>({episode:String(item.episode),listed:item.listed===null?null:!!item.listed,bytes:Number(item.bytes)||0}));const available=rows.length||data.clean?.episodes?.length;const uncertain=!available&&!!data.notice;const status=available?'ready':uncertain?'error':'missing';originalsLookup.batchId=batchId;originalsLookup.drama=drama;originalsLookup.status=status;originalsLookup.episodes=rows.map(item=>item.episode);originalsLookup.notice=rows.length?(data.notice||''):'';originalsLookup.catalog=status==='ready'?{...data,drama_id:data.drama_id||drama,episodes:rows,notice:data.notice||''}:null;paintOriginalsAvailability()}
function beginOriginalsLookup(){originalsLookupTimer=0;if(!current)return;const drama=enteredDramaId(),batchId=current.id;if(!validDramaId(drama))return;originalsController?.abort(navigationAbort());const controller=new AbortController();originalsController=controller;const ticket=++originalsLookup.ticket;originalsLookup={ticket,batchId,drama,status:'loading',episodes:[],notice:'',catalog:null};paintOriginalsAvailability();api('/api/batches/'+batchId+'/originals?drama_id='+encodeURIComponent(drama),undefined,{signal:controller.signal}).then(data=>{if(controller.signal.aborted||ticket!==originalsLookup.ticket||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama||(data.drama_id&&data.drama_id!==drama))return;rememberOriginals(batchId,drama,data)}).catch(()=>{if(controller.signal.aborted||ticket!==originalsLookup.ticket||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama)return;originalsLookup.status='error';originalsLookup.episodes=[];originalsLookup.notice='';originalsLookup.catalog=null;paintOriginalsAvailability()})}
function scheduleOriginalsLookup(force=false){if(!current)return;const drama=enteredDramaId(),batchId=current.id;if(!validDramaId(drama)){clearTimeout(originalsLookupTimer);originalsLookupTimer=0;originalsLookup={ticket:++originalsLookup.ticket,batchId,drama:'',status:'idle',episodes:[],notice:'',catalog:null};paintOriginalsAvailability();return}if(!force&&originalsLookup.batchId===batchId&&originalsLookup.drama===drama&&['loading','ready','missing','error'].includes(originalsLookup.status)){clearTimeout(originalsLookupTimer);originalsLookupTimer=0;paintOriginalsAvailability();return}const navigation=originalsLookup.batchId!==batchId;if(force){clearTimeout(originalsLookupTimer);originalsLookupTimer=0;beginOriginalsLookup();return}if(originalsLookupTimer&&originalsLookup.batchId===batchId&&originalsLookup.drama===drama&&originalsLookup.status==='idle'){paintOriginalsAvailability();return}clearTimeout(originalsLookupTimer);originalsLookup={ticket:++originalsLookup.ticket,batchId,drama,status:'idle',episodes:[],notice:'',catalog:null};paintOriginalsAvailability();originalsLookupTimer=setTimeout(beginOriginalsLookup,navigation?150:600)}
const originalLanguageKey='exactcut.originals.languages';
function originalPreferences(){
 let prefs;
 try{prefs=JSON.parse(localStorage.getItem(originalLanguageKey))}catch{}
 return {unchecked:Array.isArray(prefs?.unchecked)?prefs.unchecked:[],cleared:prefs?.cleared===true};
}
function rememberOriginalLanguages(action){
 const unchecked=new Set(originalPreferences().unchecked);
 for(const el of document.querySelectorAll('[data-original-language]')){
  if(action)el.checked=action==='all';
  if(el.checked)unchecked.delete(el.value);else unchecked.add(el.value);
 }
 const allUnchecked=!selectedOriginalLanguages().length;
 try{localStorage.setItem(originalLanguageKey,JSON.stringify({unchecked:[...unchecked],cleared:action==='none'||allUnchecked}))}catch{}
}
function originalLanguages(data,episodes){
 const subs=data.subtitles||[];
 if(!subs.length)return '<p class="hint">该剧暂无多语言 SRT，仅下载无字幕视频</p>';
 const prefs=originalPreferences(),unchecked=new Set(prefs.unchecked);
 if(!prefs.cleared&&subs.every(s=>unchecked.has(s.locale)))unchecked.clear();
 const labels=subs.map(({locale,episodes:available})=>{
  const present=new Set(available),missing=episodes.filter(ep=>!present.has(ep.episode)).length;
  return `<label><input type="checkbox" data-original-language value="${esc(locale)}" ${unchecked.has(locale)?'':'checked'}>${esc(originalLanguageNames[locale]||locale)}${missing?` <span class="hint">缺 ${missing} 集</span>`:''}</label>`;
 }).join('');
 return `<div class="original-languages"><div class="originals-actions">SRT 语种<button type="button" class="quiet" data-languages="all">全选</button><button type="button" class="quiet" data-languages="none">清空</button>${originalsDirSupported()?'':'<a href="#" id="originalsZip">仅下载字幕 (.zip)</a>'}</div><div class="original-options">${labels}</div></div>`;
}
function renderOriginalsList(data,clean=false){const box=$('originalsBox');if(!box||!current)return;const drama=data.drama_id||enteredDramaId();const episodes=(clean?data.clean.episodes:data.episodes)||[];
 const modes=`<div class="original-options"><label><input type="radio" name="originalVariant" value="subtitled" ${clean?'':'checked'}>内嵌字幕视频（${data.episodes?.length||0} 集）</label><label><input type="radio" name="originalVariant" value="clean" ${clean?'checked':''} ${data.clean?.episodes?.length?'':'disabled data-unavailable'}>无字幕视频+SRT（${data.clean?.episodes?.length||0} 集）</label></div>
 ${!data.notice&&!data.clean?.episodes?.length?'<p class="hint">该剧暂无无字幕视频与多语言 SRT</p>':clean?originalLanguages(data,episodes):''}`;
 box.dataset.key=current.id+':'+drama;box.dataset.state='ready';box.dataset.drama=drama;
 const directory=originalsDirSupported();
 const hint=directory?(clean?'视频保存到 video/，同大小会跳过；字幕保存到 subtitle/语种/，每次覆盖。':'每集保存为单独文件，同大小的已有文件会跳过。'):'';
 const saveAction=ep=>clean||directory?`<button type="button" class="quiet" data-original-download="${esc(ep.episode)}">下载</button>`:`<a href="${esc(originalUrl(ep.episode))}" target="_blank" rel="noopener" referrerpolicy="no-referrer">下载</a>`;
 const rows=episodes.length?episodes.map(ep=>`<div class="original-row" data-bytes="${Number(ep.bytes)||0}"><label><input type="checkbox" data-original-pick="${esc(ep.episode)}"><strong>${esc(ep.episode)}</strong></label>${ep.listed===false?'<span class="badge unlisted">未上架</span>':''}${originalSize(ep.bytes)?`<span class="hint">${esc(originalSize(ep.bytes))}</span>`:''}${saveAction(ep)}</div>`).join(''):'<p class="hint">该剧暂无内嵌字幕视频。</p>';
 const toolbar=episodes.length?`<div class="originals-actions"><label class="originals-all"><input type="checkbox" id="originalsSelectAll">全选</label><span class="hint" id="originalsSelectedCount">未选择</span>${directory?'<button type="button" class="secondary" id="originalsChooseDir">选择目录</button>':''}<button type="button" class="secondary" id="originalsDownloadSelected" disabled>下载所选</button><button type="button" id="originalsDownloadAll">下载全部</button></div><p class="hint" id="originalsDirLabel"></p><div class="originals-progress-line"><p class="hint" data-originals-progress></p><button type="button" class="secondary" id="originalsStopInline" hidden>停止</button></div>`:'';
 box.innerHTML=`<div class="row"><p class="hint">剧 ${esc(drama)}。${hint}</p><button type="button" class="secondary" id="originalsRetry">刷新</button></div>${modes}${data.notice?`<p class="notice warning">${esc(data.notice)}</p>`:''}<p class="hint" data-originals-pending hidden>剧号已修改，刷新后按新剧号更新列表。</p>${toolbar}${rows}`;refreshOriginalsPending();refreshOriginalsSelection();refreshOriginalsDirLabel();restoreOriginalsProgress()}
function openOriginals(){if(!current)return;const drama=enteredDramaId();if(!validDramaId(drama)){toast('请先填写有效剧号',true);return}if($('originalsOpen')?.disabled)return;$('originalsDialog').showModal();if(!originalsDownload.running&&!originalsDownload.choosingDirectory)$('originalsBox').dataset.key='';loadOriginals()}
function loadOriginals(force=false){const box=$('originalsBox');if(!box||!current)return;const drama=enteredDramaId();refreshOriginalsPending();if(!validDramaId(drama)){box.dataset.key='';box.dataset.state='';box.innerHTML='<p class="hint">填写有效剧号后，可以下载这部剧在阿里云上的原片。</p>';return}const key=current.id+':'+drama;if(!force&&box.dataset.key===key&&(box.dataset.state==='ready'||box.dataset.state==='loading'))return;const cached=!force&&originalsLookup.batchId===current.id&&originalsLookup.drama===drama&&originalsLookup.status==='ready'&&originalsLookup.catalog;if(cached){renderOriginalsList(originalsLookup.catalog);return}originalsController?.abort(navigationAbort());const controller=new AbortController();originalsController=controller;const batchId=current.id,ticket=++originalsLookup.ticket;originalsLookup={ticket,batchId,drama,status:'loading',episodes:[],notice:'',catalog:null};paintOriginalsAvailability();box.dataset.key=key;box.dataset.state='loading';const listTicket=++originalsTicket;box.innerHTML='<p class="hint">正在读取阿里云上的原片…</p>';api('/api/batches/'+batchId+'/originals?drama_id='+encodeURIComponent(drama),undefined,{signal:controller.signal}).then(data=>{if(controller.signal.aborted||ticket!==originalsLookup.ticket||listTicket!==originalsTicket||box.dataset.key!==key||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama||(data.drama_id&&data.drama_id!==drama))return;if(ticket===originalsLookup.ticket&&current?.id===batchId&&enteredDramaId()===drama)rememberOriginals(batchId,drama,data);renderOriginalsList(data)}).catch(e=>{if(controller.signal.aborted||ticket!==originalsLookup.ticket||listTicket!==originalsTicket||box.dataset.key!==key||selectedId!==batchId||current?.id!==batchId||enteredDramaId()!==drama)return;if(ticket===originalsLookup.ticket&&current?.id===batchId&&enteredDramaId()===drama){originalsLookup.status='error';originalsLookup.episodes=[];originalsLookup.notice='';originalsLookup.catalog=null;paintOriginalsAvailability()}box.dataset.state='error';box.innerHTML=`<p class="hint">${esc(e.message)}</p><button type="button" class="secondary" id="originalsRetry">重试</button>`})}
let validationDismissed=false;
const validationTargets=new WeakMap();
function activeValidationIssues(){
 return (current?.validation_issues||[]).flatMap(issue=>{
  if(!validationTargets.has(issue)){const row=current.draft.rows[issue.row_index];validationTargets.set(issue,{row,clip:row?.clips?.[issue.clip_index]})}
  const {row,clip}=validationTargets.get(issue),rowIndex=current.draft.rows.indexOf(row),clipIndex=clip?row?.clips?.indexOf(clip):issue.clip_index;
  if(rowIndex<0||clipIndex<0)return [];
  if(issue.section==='ending'){
   const ending=endingOf(row);
   if(issue.code==='ending_image_required'&&(ending.mode!=='image'||ending.image))return [];
   if(issue.code==='ending_duration'&&Number.isInteger(ending.duration_ms)&&ending.duration_ms>=1000&&ending.duration_ms<=15000)return [];
   if(issue.code==='ending_guide'&&typeof ending.guide==='string'&&ending.guide.length<=200)return [];
   if(issue.code==='ending_mode'&&['none','last_frame','image'].includes(ending.mode))return [];
  }
  if(clip&&issue.code){
   const fields=issue.fields||[],value=key=>String(clip[key]??'').trim();
   if(issue.code==='episode'){const ep=value('episode').replace(/^ep/i,'');if(/^\d+$/.test(ep)&&Number(ep)>=1&&Number(ep)<=500)return []}
   const validNumber=k=>/^\d{1,3}$/.test(value(k))&&Number(value(k))<=(k.endsWith('_s')?59:999);
   if(['required','number'].includes(issue.code)&&fields.every(validNumber))return [];
   if(issue.code==='time_order'){
    const suffix=clip.time_format?'f':'ms',keys=['m','s',suffix];
    if(keys.every(k=>['start','end'].every(s=>validNumber(s+'_'+k)))){
     const clock=side=>keys.reduce((v,k)=>v*1000+Number(value(side+'_'+k)),0),start=clock('start'),end=clock('end');
     if(clip.time_format==='source_frames_v1'?end>=start:end>start)return [];
    }
   }
  }
  const section=issue.section==='ending'?' · 结尾画面':'';
  const label=(row.composition?'成片':'素材')+' '+row.seq,text=label+(clipIndex!=null?' · 片段 '+(clipIndex+1):section)+'：'+issue.message;
  return [{...issue,row_index:rowIndex,clip_index:clipIndex,text}];
 });
}
function validationInputs(card,issue){
 const fields=issue.fields||[];
 if(issue.section==='ending')return Array.from(card.querySelectorAll('[data-ending-file],[data-ending-field]')).filter(input=>fields.includes(input.dataset.endingFile!==undefined?'image':input.dataset.endingField));
 return Array.from(card.querySelectorAll('[data-clip-part]')).filter(input=>Number(input.dataset.clip)===issue.clip_index&&fields.includes(input.dataset.clipPart));
}
function validationTarget(issue){
 const card=document.querySelectorAll('#requests .request')[issue.row_index];if(!card)return null;
 return validationInputs(card,issue)[0]||(issue.section==='ending'?card.querySelector('.ending-settings'):null)||(issue.clip_index!=null?card.querySelectorAll('.clip-row')[issue.clip_index]:null)||card;
}
function focusValidationIssue(index=0){
 const issue=activeValidationIssues()[index],target=issue&&validationTarget(issue);if(!target){$('validation').scrollIntoView({behavior:'smooth',block:'center'});return}
 if(target.disabled){focusValidationIssue.pending=index;return}
 setTab('editor');for(let parent=target.parentElement;parent;parent=parent.parentElement)if(parent.tagName==='DETAILS')parent.open=true;
 target.scrollIntoView({behavior:'smooth',block:'center'});if(!target.matches('input,textarea,select,button'))target.tabIndex=-1;target.focus({preventScroll:true});
}
function paintValidationIssues(issues){
 const root=$('requests');root.querySelectorAll('.validation-error,.validation-clip-error').forEach(el=>el.classList.remove('validation-error','validation-clip-error'));
 root.querySelectorAll('[data-validation-message]').forEach(el=>el.remove());root.querySelectorAll('[data-validation-invalid]').forEach(el=>{el.removeAttribute('aria-invalid');el.removeAttribute('aria-describedby');delete el.dataset.validationInvalid});
 const groups=new Map();issues.forEach((issue,index)=>{
  const card=root.querySelectorAll('.request')[issue.row_index];if(!card)return;card.classList.add('validation-error');groups.set(card,(groups.get(card)||0)+1);
  const target=validationTarget(issue),segment=issue.section==='ending'?card.querySelector('.ending-settings .material-section-body'):target?.closest('.clip-row'),message=document.createElement('p');
  message.id='validation-field-'+index;message.dataset.validationMessage='';message.className='validation-field-message';message.textContent=(issue.clip_index!=null?'片段 '+(issue.clip_index+1)+'：':'')+issue.message;
  (segment||card.querySelector('.requesthead')||card).append(message);segment?.classList.add('validation-clip-error');
  for(const input of validationInputs(card,issue)){input.setAttribute('aria-invalid','true');input.dataset.validationInvalid='';input.setAttribute('aria-describedby',((input.getAttribute('aria-describedby')||'')+' '+message.id).trim())}
 });
 groups.forEach((count,card)=>{const badge=document.createElement('span');badge.dataset.validationMessage='';badge.className='validation-card-summary';badge.textContent=count+' 处需要修改';card.querySelector('.requesthead').append(badge)});
}
function renderValidation(forceShow=false){
 renderPlan();const pending=!forceShow&&current?.filename==='网页填写'&&current?.revision===1;
 const issues=pending?[]:activeValidationIssues();paintValidationIssues(issues);
 const located=new Set((current?.validation_issues||[]).map(issue=>issue.text)),general=dirty?[]:(current?.errors||[]).filter(error=>!located.has(error));
 if((validationDismissed&&!forceShow)||pending||(!issues.length&&!general.length)){$('validation').hidden=true;return}
 $('validation').hidden=false;$('validation').innerHTML=`<div class="notice-head"><strong>请检查以下内容，修改后再开始制作：</strong><button type="button" class="close-notice" data-dismiss-validation="1" aria-label="关闭提示">✕</button></div><div class="validation-links">${issues.map((issue,index)=>`<button type="button" class="validation-link" data-validation-issue="${index}">${esc(issue.text)}</button>`).join('')}${general.map(error=>`<p>${esc(error)}</p>`).join('')}</div>`;
}
function durationLabel(s){if(s==null)return '';return s<60?`${s} 秒`:`${Math.floor(s/60)} 分 ${s%60} 秒`}
function errorHtml(info){return info?`<strong>${esc(info.title)}</strong><p>${esc(info.action)}</p><details><summary>技术详情</summary><p style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(info.detail)}</p></details>`:''}
function setErrorHtml(element,info,fallback=''){const markup=errorHtml(info)||esc(EditorBusy.message(fallback,''));if(element.dataset.errorMarkup!==markup){element.innerHTML=markup;element.dataset.errorMarkup=markup}}
function observationText(o){if(!o)return '';const d=o.details||{},step=o.step==='排版与合成 Hook'?'正在合成字幕':o.step;const progress=step==='剪辑片段'&&d.total?`正在剪第 ${d.segment||d.total}/${d.total} 段，已剪好 ${d.completed||0} 段`:step==='拼接片段'&&d.total?`正在拼接视频，${d.total} 个片段已剪好`:step;return [progress,o.stage_seconds!=null?`此步骤已用时 ${durationLabel(o.stage_seconds)}`:''].filter(Boolean).join(' · ')}
function materialLabel(requestId){const rows=current?.draft?.rows||[],index=rows.findIndex(row=>row.request_id===requestId);if(index>=0)return `素材${rows[index].seq||index+1}`;const assetIndex=(current?.assets||[]).findIndex(a=>a.request_id===requestId);return assetIndex>=0?`素材${assetIndex+1}`:requestId}
function materialMessage(message){const ids=[...new Set([...(current?.draft?.rows||[]),...(current?.assets||[])].map(item=>item.request_id).filter(Boolean))].sort((a,b)=>b.length-a.length);if(!ids.length)return message||'';const pattern=ids.map(id=>id.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('|');return String(message||'').replace(new RegExp(`(?<![A-Za-z0-9_-])(?:${pattern})(?![A-Za-z0-9_-])`,'g'),id=>materialLabel(id))}
function displayEvents(events,requestId=null){
 const ids=[...new Set([...(current?.draft?.rows||[]),...(current?.assets||[])].map(a=>a.request_id).filter(Boolean))].sort((a,b)=>b.length-a.length),result=[],waiting=new Set();let previous='';
 for(const event of [...(events||[])].sort((a,b)=>a.at.localeCompare(b.at))){const message=String(event.message||''),owner=ids.find(id=>message.startsWith(id+'：')||message.startsWith(id+':')||message.startsWith(id+' '))||null;if(owner!==requestId)continue;
 const important=/失败|错误|重试|暂停|恢复|继续执行/.test(message),idle=/^准备正片：|^等待资源，稍后继续本阶段$|^所需正片已在本地并通过时间检查，直接复用$|^开始制作：按 Excel 时间线渲染，再检查格式与时长$/.test(message);
 if(!important&&(message===previous||(idle&&waiting.has(message))))continue;
 if(idle)waiting.add(message);else waiting.clear();result.push(event);previous=message;
 }return result;
}
function eventMarkup(events){return events.map(e=>{const date=new Date(e.at),time=date.toDateString()===new Date().toDateString()?date.toLocaleTimeString():date.toLocaleString();return `<div class="event"><time title="${esc(date.toLocaleString())}">${esc(time)}</time><span>${esc(materialMessage(e.message))}</span></div>`}).join('')||'<p class="hint">暂无记录。</p>'}
function operationEvents(events){return displayEvents(events).filter(e=>/项目已创建|内容已确认|已请求暂停|已请求继续|已继续执行|已归档|已取消归档|重试/.test(e.message))}
function emphasisSummary(info){if(!info)return '';if(info.source==='user_none')return 'AI 重点：未启用';if(info.source==='manual')return '字幕重点：手动设置';if(info.source!=='ai_semantic')return 'AI 重点：未获得有效分析结果';return 'AI 重点：'+(info.cache_reused?'复用已有分析':'分析完成')+((info.highlights||[]).length?'，'+info.highlights.map(h=>h.phrase).join('、'):'，无需强调')}
function materialEventDetails(a,r){
 const events=displayEvents(a.production_events??r.events,a.request_id).map(e=>({...e,message:e.message.slice(a.request_id.length).replace(/^[：:\s]+/,'')}));
 const names={'开始制作':'开始制作','剪辑片段':'剪辑画面','拼接片段':'拼接画面','排版与合成 Hook':'添加字幕','格式与时长检查':'检查成片','生成轻量预览':'生成预览','已完成，待预览':'制作完成，可以预览','waiting_resource':'等待资源，稍后继续'};
 const main=events.map(e=>({...e,message:names[e.message]||e.message}));
 const emphasis=emphasisSummary(a.hook_emphasis);
 return `<details class="material-events" data-event-request="${esc(a.request_id)}" data-event-batch="${esc(current?.id||'')}" data-failed="${a.status==='failed'}" ${a.status==='failed'?'open':''}><summary>查看制作过程</summary>${eventMarkup(main)}${emphasis?`<p class="hint">${esc(emphasis)}</p>`:''}</details>`;
}
function renderRequestProgress(assets,r){const box=$('requestProgress'),previous=new Map([...box.querySelectorAll('details[data-event-request]')].filter(d=>d.dataset.eventBatch===current.id).map(d=>[d.dataset.eventRequest,{open:d.open,failed:d.dataset.failed}]));box.innerHTML=assets.map(a=>productionProgress(a,r)).join('');for(const d of box.querySelectorAll('details[data-event-request]')){const old=previous.get(d.dataset.eventRequest);if(old){if(!(d.dataset.failed==='true'&&old.failed!=='true'))d.open=old.open}}}
function executionAsset(a){if(!a.candidate&&a.production_scope==='pending')return {...a,retainedPreview:a.retainedPreview??!!a.preview,preview:null,status:'pending',timing:{},production_events:[],hook_emphasis:null};return a.candidate?{...a,...a.candidate,preview:null,candidate:null,hook_emphasis:a.candidate.hook_emphasis??null,timing:a.candidate.timing||{}}:a}
function productionProgress(a,r){
 a=executionAsset(a);
 const done=!!a.preview,failed=a.status==='failed',paused=!!(r.paused||r.archived||r.status==='resume_queued'),running=a.status==='processing'&&!paused&&!done;
 const o=a.observation||{},d=o.details||{},stage=a.stage;
 const groups=[['准备',['source_check','storage_check','rendering','ai_emphasis','base_cache_check']],['剪辑拼接',['base_cut','concat']],['字幕合成',['frame_sampling','hook_overlay']],['静态片尾',['ending_overlay']],['质检',['qc']],['生成预览',['preview']]];
 const active=done?groups.length:groups.findIndex(g=>g[1].includes(stage));
 const label=a.production_scope==='pending'?(a.retainedPreview?'配置已修改，待确认制作':'待确认制作'):r.cutting_active?(r.cutting_message||'剪切/打码处理中').split('；')[0]:done&&a.production_scope==='reused'?'沿用已有成片':done?'制作完成':failed?'制作失败':paused?'已暂停':running?(stageNames[stage]||'制作中'):'等待制作位置';
 const segment=running&&stage==='base_cut'&&d.total>0;
 const progress=running?(segment?`<p>已剪好 ${esc(d.completed||0)}/${esc(d.total)} 段</p><progress value="${Number(d.completed)||0}" max="${Number(d.total)}" aria-label="片段完成数量"></progress>`:`<progress aria-label="${esc(label)}，处理中"></progress>`):'';
 const totals=a.production_scope==='reused'?{}:a.timing||{},elapsed=[totals.total_seconds!=null?(totals.complete?'总耗时 ':'总用时 ')+durationLabel(totals.total_seconds):'',totals.queue_seconds!=null?(totals.total_seconds!=null?'其中制作排队 ':'制作排队 ')+durationLabel(totals.queue_seconds):''].filter(Boolean).join('，');
 const timing=a.production_scope==='pending'?(a.retainedPreview?'请确认修改并提交制作，当前成片仍可预览':'请确认内容并提交制作'):done?'成片已就绪，可前往预览':running?`当前步骤已用时 ${durationLabel(o.stage_seconds||0)}`:paused?'保留当前进度，继续后恢复':failed?'请查看失败原因后重试':r.download_complete?'等待全局制作空位，按用户轮转调度':'等待正片准备和制作位置';
 return `<article class="production-task"><div class="row"><strong>${esc(materialLabel(a.request_id))}${a.title&&a.title!==a.request_id?` · ${esc(a.title)}`:''}</strong><span class="badge ${done&&!r.cutting_active?'good':failed?'bad':(running||r.cutting_active)?'running':''}">${esc(label)}</span></div>${r.cutting_active?`<p class="hint">${esc(r.cutting_message||'剪切/打码处理中')}</p>`:!done?`<p class="hint">${esc(timing)}</p>`:''}${elapsed?`<p class="hint">${esc(elapsed)}</p>`:''}${!done?`<div class="stage-track">${groups.map((g,i)=>`<span class="${done?'reached':i===active?'current':i<active?'reached':''}" ${i===active&&!done?'aria-current="step"':''}>${g[0]}</span>`).join('')}</div>`:''}${progress}${running&&o.notice?`<p class="hint">${esc(o.notice)}</p>`:''}${failed?`<p class="danger">${esc(a.error_info?.title||a.error||'制作未完成')}</p>${a.error_info?.action?`<p class="hint">${esc(a.error_info.action)}</p>`:''}`:''}${a.production_scope==='reused'?'<p class="hint">配置未变化，本轮无需重新制作；未计入本轮耗时和排队。</p>':a.production_scope==='pending'?'':materialEventDetails(a,r)}</article>`;
}
function renderQueue(data){
 const poolNames={fetch:'下载',render:'制作'};
 $('queueSummary').innerHTML=Object.entries(data.pools).map(([lane,p])=>`<span><strong>${poolNames[lane]} ${p.running}/${p.limit}</strong> 路执行中${p.queued?' · '+p.queued+' 条等待':''}${p.paused?' · '+p.paused+' 条暂停':''}</span>`).join('');
 $('queueScope').textContent=(data.scope==='all'?'全局任务详情（管理员）':'我的任务详情')+` · ${data.tasks.length} 条`;
 $('queueTasks').innerHTML=data.tasks.map(t=>`<div class="event"><div><strong>${esc(t.project_name)}</strong><div class="hint">${esc(t.request_id||'正片准备')}${t.owner?' · '+esc(t.owner):''}</div></div><span>${poolNames[t.lane]} · ${t.status==='running'?'执行中':t.status==='paused'?'已暂停':'排队中'}</span><span class="hint">${t.queue_seconds!=null?'排队 '+esc(durationLabel(t.queue_seconds))+' · ':''}${esc(t.wait_reason||(t.observation?.step?observationText(t.observation):t.elapsed_seconds!=null?'已用时 '+durationLabel(t.elapsed_seconds):'正在启动'))}</span></div>`).join('')||'<p class="hint">当前没有等待或执行中的任务。</p>';
 $('queueFreshness').textContent='更新于 '+new Date(data.updated_at*1000).toLocaleTimeString();
}
async function refreshQueue(){$('taskQueue').hidden=currentUser?.role!=='admin';if($('taskQueue').hidden)return;try{renderQueue(await api('/api/queue'))}catch(e){$('queueFreshness').textContent='队列更新失败，以上可能是旧状态；正在重试'}}

function runtimeMessage(runtime){if(runtime.cutting_active)return runtime.cutting_message||'剪切/打码处理中';const info=runtime.error_info;return info?[info.title,info.action].filter(Boolean).join('。'):EditorBusy.message(runtime.message,'')}
function renderRuntime(){if(!current)return;renderSourcePrefetch();const r=current.runtime,assets=current.assets.map(executionAsset),done=assets.filter(a=>a.preview).length,previewable=current.assets.filter(a=>a.preview).length,uploaded=assets.filter(a=>a.status==='fbbm_ready').length;$('batchStatus').textContent=(r.archived?'已归档 · ':'')+(r.cutting_active?'剪切/打码中':statusLabel(r.status));$('batchStatus').className='badge '+(r.cutting_active?'running':badgeClass(r.status));$('liveMessage').textContent=materialMessage(runtimeMessage(r))||statusLabel(r.status);$('liveMessage').className='notice '+(['failed','partial','interrupted'].includes(r.status)?'error':'');
const webForm=current.filename==='网页填写';const steps=webForm?[['编辑确认',r.status!=='draft'],['下载正片',r.download_complete],['制作与预览',assets.length>0&&done===assets.length],['上传 FBBM',r.status==='complete']]:[['导入 Excel',true],['编辑确认',r.status!=='draft'],['下载正片',r.download_complete],['制作与预览',assets.length>0&&done===assets.length],['上传 FBBM',r.status==='complete']];let firstIncomplete=steps.findIndex(s=>!s[1]);$('steps').innerHTML=steps.map((s,i)=>`<div class="step ${s[1]?'done':i===firstIncomplete?'active':''}">${s[1]?'✓':String(i+1).padStart(2,'0')}<b>${s[0]}</b></div>`).join('');
let overview=$('stageOverview');if(!overview){overview=document.createElement('div');overview.id='stageOverview';overview.className='stage-overview';$('liveMessage').after(overview)}
const queued=assets.filter(a=>['upload_queued','uploading','fbbm_queued'].includes(a.status)).length;
const submitted=assets.filter(a=>['upload_queued','uploading','fbbm_queued','fbbm_ready','publish_failed'].includes(a.status)).length;
function meter(title,value,total,hint,indeterminate=false){return `<div class="stage-progress"><strong>${title}</strong><div class="hint">${esc(hint)}</div><progress ${indeterminate?'':`value="${value}"`} max="${Math.max(total,1)}" aria-label="${title}"></progress></div>`}
const downloading=r.status==='downloading'||!!r.download_prefetch;
const required=r.plan?.required??current.plan?.required??[];
const downloadedMb=((r.download_bytes||0)/1048576).toFixed(1),episode=r.download_current_episode,currentMb=((r.download_current_received||0)/1048576).toFixed(1),totalMb=((r.download_current_total||0)/1048576).toFixed(1),percent=r.download_current_total?Math.min(100,Math.floor(100*(r.download_current_received||0)/r.download_current_total)):null,episodeIndex=required.indexOf(episode)+1,speed=r.download_speed_bps!=null?` · 近一段 ${Math.round(r.download_speed_bps/1024)} KB/s`:'';
const activityAge=r.download_activity_at?Math.max(0,Math.floor((Date.now()-Date.parse(r.download_activity_at))/1000)):null,activity=r.status==='downloading'&&episode?(activityAge!=null&&activityAge<20?' · 正在接收分片，完成后更新百分比':` · ${activityAge==null?'等待首个分片':'最近写入 '+activityAge+' 秒前'}`):'';
const downloadHint=r.download_complete?'所需正片已就绪，可复用，无需重复下载。':downloading&&episode?`${episode}${episodeIndex>0?`（${episodeIndex}/${required.length}）`:''} · ${currentMb}${r.download_current_total?` / ${totalMb} MB · ${percent}%`:' MB，正在确认总大小'}${speed}${activity} · 已完成 ${r.download_files||0} 集`:downloading?`正在准备正片 · 已写入 ${downloadedMb} MB`:`已完成 ${r.download_files||0} 集 · ${downloadedMb} MB。确认执行后自动获取；暂停时保留已有文件。`;
overview.hidden=r.status==='draft';overview.innerHTML=r.download_complete?'<p class="hint">✓ 所需正片已就绪</p>':meter('下载正片',r.download_current_received||0,r.download_current_total||1,downloadHint,downloading&&!r.download_current_total);
const runAssets=assets.filter(a=>a.production_scope!=='reused'),reused=assets.length-runAssets.length;
$('progressCount').textContent=runAssets.length?`${runAssets.filter(a=>a.preview).length}/${runAssets.length} 条${current.media_managed?'制作完成':'可预览'}${reused?' · '+reused+' 条沿用已有成片':''}${assets.some(a=>a.status==='processing')?' · '+assets.filter(a=>a.status==='processing').length+' 条制作中':''}${assets.some(a=>a.status==='failed')?' · '+assets.filter(a=>a.status==='failed').length+' 条失败':''}` : reused?`${reused} 条沿用已有成片，本轮无需制作`:'暂无素材';
$('progressMessage').textContent=materialMessage(runtimeMessage(r));$('progressMessage').hidden=done===assets.length&&done>0&&!r.error_info&&!r.cutting_active;
$('progressHint').textContent='';$('progressHint').hidden=true;
let observation=$('executionObservation');if(!observation){observation=document.createElement('div');observation.id='executionObservation';observation.className='notice';$('progressHint').after(observation)}observation.hidden=!!r.download_complete||assets.some(a=>a.status==='processing')||(!r.observation?.elapsed_seconds&&!r.observation?.step);observation.textContent=['queued','resume_queued'].includes(r.status)?'任务排队中，等待开始制作。':observationText(r.observation,r.status==='downloading');let runtimeError=$('runtimeError');if(!runtimeError){runtimeError=document.createElement('div');runtimeError.id='runtimeError';runtimeError.className='notice error';observation.after(runtimeError)}runtimeError.hidden=!r.error_info;setErrorHtml(runtimeError,r.error_info);
renderRequestProgress(assets,r);
$('events').innerHTML=eventMarkup(operationEvents(r.events));
$('previewReady').hidden=previewable===0;$('previewReadyTitle').textContent=`${previewable} 条成片可在线播放`;if($('statusBanner'))$('statusBanner').hidden=!$('liveMessage').textContent.trim()&&$('previewReady').hidden;document.querySelector('[data-tab="review"]').textContent=previewable?`成片预览 (${previewable})`:'成片预览';$('reviewCount').textContent=`${previewable} 条可预览 · ${current.feedback_count} 条反馈`;renderAssets();controls()}
const previewRequests=new Map(),downloadWaiters=new Map();
function stopPreviewLoads(){
 globalThis.PreviewSubtitles?.dispose();
 for(const controller of previewRequests.values())controller.abort();previewRequests.clear();
 for(const controller of downloadWaiters.values())controller.abort();downloadWaiters.clear();
 for(const video of $('assets').querySelectorAll('video')){video.onplay=null;video.onseeking=null;video.onerror=null;video.onloadedmetadata=null;video.pause();video.removeAttribute('src');for(const source of video.querySelectorAll('source'))source.removeAttribute('src');video.load();delete video.dataset.previewState;delete video.dataset.expiresAt}
}
function previewIsActive(video,id){return video.isConnected&&video.dataset.previewBatch===id&&current?.id===id&&selectedId===id&&current.assets.some(a=>a.request_id===video.dataset.previewRequest&&a.preview)&&activeTab==='review'&&!$('workspace').hidden}
function downloadWait(ms,signal){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>{signal.removeEventListener('abort',stop);resolve()},Math.max(250,Number(ms)||1500));const stop=()=>{clearTimeout(timer);reject(new DOMException('Aborted','AbortError'))};if(signal.aborted){stop();return}signal.addEventListener('abort',stop,{once:true})})}
async function prepareDownload(link){
 const id=current?.id,rid=link.dataset.downloadOriginal;if(!id||!rid)return;
 const key=id+':'+rid;if(downloadWaiters.has(key))return;
 const controller=new AbortController();downloadWaiters.set(key,controller);
 const note=link.parentElement.querySelector('.download-status');
 const timer=setTimeout(()=>controller.abort(),120000);
 link.dataset.waiting='1';
 try{
  let retry=true;
  for(;;){
   const query='?status=1'+(retry?'&retry=1':'');retry=false;
   const response=await fetch(appUrl(`/api/batches/${id}/download/${encodeURIComponent(rid)}${query}`),{signal:controller.signal,cache:'no-store'});
   const data=await response.json().catch(()=>({}));
   if(response.status===503)throw Error(data.error||'下载准备失败，请重试');
   if(!response.ok)throw Error('下载准备暂时失败，请重试');
   if(data.status==='ready'){
    if(note)note.textContent='';
    const trigger=document.createElement('a');trigger.href=link.href;trigger.download=link.getAttribute('download')||'';trigger.rel='noopener';
    document.body.appendChild(trigger);trigger.click();trigger.remove();return;
   }
   if(data.status!=='preparing')throw Error('下载准备暂时失败，请重试');
   if(note)note.textContent='正在准备下载，就绪后会自动开始…';
   await downloadWait(data.retry_after_ms,controller.signal);
   if(controller.signal.aborted||!link.isConnected||current?.id!==id)return;
  }
 }catch(error){
  if(error?.name!=='AbortError'&&note&&link.isConnected&&current?.id===id)note.textContent=error.message||'下载准备失败，请重试';
 }finally{clearTimeout(timer);downloadWaiters.delete(key);if(link.isConnected)delete link.dataset.waiting}
}
async function loadPreview(video,{resume=false,position=0,force=false}={}){
 const id=video.dataset.previewBatch;if(!previewIsActive(video,id)||previewRequests.has(video))return;
 const controller=new AbortController();previewRequests.set(video,controller);video.dataset.previewState='loading';
 const card=video.closest('.asset'),message=card.querySelector('.playback-message'),retry=card.querySelector('.preview-retry');
 retry.hidden=true;message.textContent='正在准备预览视频…';
 const timer=setTimeout(()=>controller.abort(),90000);
 try{
  let result;
  for(;;){
   const response=await fetch(appUrl(`/api/batches/${id}/preview-url/${encodeURIComponent(video.dataset.previewRequest)}${force?'?retry=1':''}`),{signal:controller.signal,cache:'no-store'});force=false;
   if(!response.ok)throw Error('预览暂时不可用，请重试');
   result=await response.json();
   if(!result||result.status!=='preparing')break;
   message.textContent='正在准备预览视频…';
   await new Promise((resolve,reject)=>{const wait=setTimeout(()=>{controller.signal.removeEventListener('abort',stop);resolve()},Math.max(250,Number(result.retry_after_ms)||1500));const stop=()=>{clearTimeout(wait);reject(new DOMException('Aborted','AbortError'))};controller.signal.addEventListener('abort',stop,{once:true})});
   if(controller.signal.aborted||!previewIsActive(video,id))return;
  }
  if(controller.signal.aborted||!previewIsActive(video,id))return;
  video.dataset.previewState='ready';video.dataset.expiresAt=result.expires_in?String(Date.now()+result.expires_in*1000):'';
  const renew=(resume=!video.paused)=>{const savedPosition=video.currentTime||0;video.onplay=null;video.onseeking=null;video.onerror=null;video.pause();video.removeAttribute('src');video.load();delete video.dataset.previewState;loadPreview(video,{resume,position:savedPosition})};
  video.onplay=()=>{if(video.dataset.expiresAt&&Date.now()>Number(video.dataset.expiresAt)-30000)renew(true)};
  video.onseeking=()=>{if(video.dataset.expiresAt&&Date.now()>Number(video.dataset.expiresAt)-30000)renew()};
  video.onerror=()=>{if(!previewIsActive(video,id))return;if(video.dataset.expiresAt&&Date.now()>Number(video.dataset.expiresAt)){renew();return}message.textContent='视频加载失败，请重试';retry.hidden=false};
  video.onloadedmetadata=()=>{if(position)video.currentTime=Math.min(position,video.duration||position);if(resume)video.play().catch(()=>{});video.onloadedmetadata=null};
  video.preload='auto';video.src=appUrl(result.url);video.load();message.textContent='视频正在预加载，可点击 ▶ 播放。';
 }catch(error){if(previewIsActive(video,id)&&previewRequests.get(video)===controller){video.dataset.previewState='failed';message.textContent='预览准备失败，请点击重试';retry.hidden=false}}
 finally{clearTimeout(timer);if(previewRequests.get(video)===controller)previewRequests.delete(video)}
 retry.onclick=()=>{video.onerror=null;video.pause();video.removeAttribute('src');video.load();delete video.dataset.previewState;loadPreview(video,{force:true})};
}
function preparePreviewLoads(){
 if(activeTab!=='review'||!current||$('workspace').hidden)return;
 globalThis.PreviewSubtitles?.mount();
 requestAnimationFrame(()=>{
  if(activeTab!=='review'||!current||$('workspace').hidden)return;
  // Limit simultaneous preparation requests; completed videos download directly from OSS.
  const videos=Array.from($('assets').querySelectorAll('video[data-preview-request]')).filter(v=>!v.dataset.previewState);
  const id=current.id;
  async function next(){while(videos.length&&current?.id===id&&activeTab==='review'&&!$('workspace').hidden){const video=videos.shift();await loadPreview(video)}}
  for(let i=previewRequests.size;i<2;i++)next();
 });
}
function renderAssets(){const key=current.id+JSON.stringify(current.assets.map(a=>[a.request_id,a.preview,a.sha256,a.version_id]));if(key!==assetKeys){stopPreviewLoads();assetKeys=key;$('assets').innerHTML=current.assets.map((a,i)=>`<article class="asset" data-asset="${i}"><div class="videoarea">${a.preview?`<video controls playsinline preload="none" data-preview-batch="${esc(current.id)}" data-preview-request="${esc(a.request_id)}"></video>`:'<span>等待剪辑与格式检查</span>'}</div><div class="assetbody"><p class="hint playback-message" role="status">${a.preview?'进入成片预览后自动准备视频，可拖动进度或全屏查看。':''}</p><button type="button" class="secondary preview-retry" hidden>重试预览</button><div class="row"><h3>${esc(a.title)}</h3><span class="badge assetstatus"></span></div><p class="filename">${esc(a.filename)}</p>${a.preview?`<p class="hint">${a.preview_kind==='lightweight'?'轻量预览 · 上传使用正式成片':'正式成片预览'} · <a href="${esc(appUrl(a.original||a.preview))}" download="${esc(a.filename)}" data-download-original="${esc(a.request_id)}">下载正式成片</a><span class="hint download-status" role="status"></span></p>`:''}<p class="hint assetdetail"></p><p class="hint candidate-status"></p><p class="hint hook-emphasis" hidden></p><details class="stage-times" hidden><summary>各阶段耗时</summary><div></div></details><p class="hint hook-warnings" hidden></p><details class="timing-checks" hidden><summary>制作时长校对</summary><div></div></details><div class="notice error asseterror" hidden></div><div class="notice previewwarning" hidden></div><label class="approve"><input type="checkbox" data-reviewed="${i}">我已预览，确认这条素材可以上传</label><button data-publish="${i}">确认上传 FBBM</button><details><summary>预览有问题？记录反馈</summary><select data-category="${i}" style="margin-top:14px">${['剪辑节奏','剧情衔接','Hook 字幕','画面声音','其他'].map(c=>`<option>${c}</option>`).join('')}</select><textarea data-feedback="${i}" placeholder="描述问题，建议附上视频时间点，如 00:12 衔接突兀…"></textarea><button class="secondary" data-send-feedback="${i}">保存反馈</button><p class="hint feedbackreceipt"></p></details><div class="saved-feedback" aria-live="polite"></div><div class="upload-progress"></div></div></article>`).join('')||'<div class="empty-review-notice"><h3>🎬 暂无成片预览</h3><p>当前项目尚未开始制作。请先在「标准化内容」确认时间线并开始制作。</p><button type="button" class="secondary" onclick="setTab(\'editor\')">← 返回编辑标准化内容</button></div>'}
for(const [i,a] of current.assets.entries()){const card=document.querySelector(`[data-asset="${i}"]`);card.querySelector('.assetstatus').textContent=statusLabel(a.status);card.querySelector('.assetstatus').className='badge assetstatus '+badgeClass(a.status);card.querySelector('.assetdetail').textContent=[a.duration_ms?`${(a.duration_ms/1000).toFixed(1)} 秒`:'',a.video_id?`Facebook 视频 ID：${a.video_id}`:''].filter(Boolean).join(' · ');card.querySelector('.candidate-status').textContent=(current.media_managed&&!current.media_delivery_enabled?'新版交付尚未开放；可预览和下载。 ':'')+(a.candidate?`新版本：${statusLabel(a.candidate.status)}${a.candidate.stage?' · '+(stageNames[a.candidate.stage]||a.candidate.stage):''}${a.preview?' · 当前成片仍可预览下载':''}`:'');const metrics=card.querySelector('.stage-times');metrics.hidden=!Object.keys(a.stage_seconds||{}).length;const names={ai_emphasis:'AI 选词',base_cut:a.base_cache_reused?'复用剪辑画面':'剪辑拼接',frame_sampling:'抽样画面',hook_overlay:'Hook 排版与合成',ending_overlay:'静态片尾合成',qc:'成片质检',preview:'轻量预览',upload:'文件上传',fbbm:'平台处理'};metrics.querySelector('div').innerHTML=Object.entries(a.stage_seconds||{}).map(([k,v])=>`<p class="hint">${esc(names[k]||k)}：${Number(v).toFixed(1)} 秒</p>`).join('');const warnings=card.querySelector('.hook-warnings');warnings.hidden=!(a.hook_warnings||[]).length;warnings.textContent=(a.hook_warnings||[]).join('；');const timing=card.querySelector('.timing-checks');timing.hidden=a.planned_duration_ms==null||!a.duration_ms;timing.querySelector('div').innerHTML=timing.hidden?'':`<p>计划 ${seconds(a.planned_duration_ms)} · 实际 ${seconds(a.duration_ms)} · 差值 ${seconds(a.duration_ms-a.planned_duration_ms)}</p>${(a.unit_checks||[]).map(c=>`<p class="hint">片段 ${c.segment}：计划 ${seconds(c.expected_ms)} / 实际 ${seconds(c.actual_ms)}</p>`).join('')}`;const emphasis=card.querySelector('.hook-emphasis');emphasis.hidden=!a.hook_emphasis;emphasis.textContent=a.hook_emphasis?`${a.hook_emphasis.source==='manual'?'手工重点':a.hook_emphasis.source==='ai_semantic'?'AI 重点':a.hook_emphasis.source==='user_none'?'不强调':'测试重点'}：${a.hook_emphasis.highlights.map(h=>h.phrase).join(' · ')||'无局部强调'}${a.hook_emphasis.reason?'。'+a.hook_emphasis.reason:''}`:'';card.querySelector('.asseterror').hidden=!a.error;setErrorHtml(card.querySelector('.asseterror'),a.error_info,a.error||'');const previewWarning=card.querySelector('.previewwarning');previewWarning.hidden=!a.preview_warning;setErrorHtml(previewWarning,a.preview_warning);card.querySelector('.saved-feedback').innerHTML=(current.feedback||[]).filter(f=>f.request_id===a.request_id).map(f=>`<div class="feedbackitem"><strong>已保存反馈 · ${esc(f.category)}</strong><p style="white-space:pre-wrap">${esc(f.message)}</p><small>${esc(new Date(f.created_at).toLocaleString())}</small></div>`).join('');card.querySelector('.upload-progress').innerHTML=['upload_queued','uploading','fbbm_queued','fbbm_ready'].includes(a.status)?`<div class="stage-track">${['已提交','文件上传','平台处理','已就绪'].map((t,n)=>`<span class="${n<=['upload_queued','uploading','fbbm_queued','fbbm_ready'].indexOf(a.status)?'reached':''}">${t}</span>`).join('')}</div><p class="hint">${a.status==='fbbm_ready'?'已完成，可在 FBBM 使用。':a.status==='upload_queued'?'已进入队列，无需重复点击。可以继续提交其他素材。':a.status==='fbbm_queued'?'视频已提交飞书，正在等待自动化处理并回写 FBBM 结果，页面会自动更新。':'正在上传文件，耗时取决于文件大小和网络。可以离开页面，后台会继续。'}</p>`:'';const check=card.querySelector('[data-reviewed]'),button=card.querySelector('[data-publish]');check.closest('.approve').hidden=a.status==='fbbm_ready';if(a.status==='fbbm_ready')check.checked=false;check.disabled=!a.preview||a.status==='fbbm_ready';button.disabled=(current.media_managed&&!current.media_delivery_enabled)||!a.preview||!check.checked||a.status==='fbbm_ready'||current.runtime.archived||current.runtime.paused||current.runtime.status==='resume_queued'||(!current.media_managed&&activeStatuses.filter(s=>s!=='publishing').includes(current.runtime.status))||a.deliveries?.some(d=>['pending','upload_queued','uploading','fbbm_queued','unverified'].includes(d.status))||['upload_queued','uploading','fbbm_queued'].includes(a.status)||busy.has(button);button.textContent=['upload_queued','uploading','fbbm_queued'].includes(a.status)?statusLabel(a.status):a.status==='fbbm_ready'?'已入库':a.status==='unverified'?'待管理员核实':a.status==='publish_failed'?(a.can_continue_fbbm?'继续查询 FBBM':'重试交付 FBBM'):'确认上传 FBBM';}preparePreviewLoads();window.Cutting?.mount();window.Mosaic?.mount();}async function saveCurrent(){const id=current.id;const saved=await api(`/api/batches/${id}/save`,{revision:current.revision,draft:current.draft});if(selectedId!==id)return false;current=saved;rememberSavedDraft(saved);dirty=false;renderEditor();renderRuntime();return !current.errors.length}
async function refreshBatches(){const result=await api('/api/batches/sidebar');renderBatches(result.batches);return result.batches}
function pollInterval(){const active=!!current?.runtime?.cutting_active||activeStatuses.includes(current?.runtime?.status)||batchCache.some(b=>!b.archived&&activeStatuses.includes(b.status))||(current?.source_prefetch?.episodes||[]).some(e=>['waiting','queued','downloading','indexing','waiting_resource'].includes(e.status));return active?3000:15000}
function scheduledPoll(force=false){if(document.hidden||openingBatchId)return;const now=Date.now();if(!force&&scheduledPoll.lastAttempt!==undefined&&now-scheduledPoll.lastAttempt<pollInterval())return;scheduledPoll.lastAttempt=now;return poll()}
async function poll(){if(polling||openingBatchId)return;polling=true;try{const results=await Promise.allSettled([refreshBatches(),refreshQueue(),refreshSelectedBatch()]);if(results.some(result=>result.status==='rejected'))throw Error('状态同步失败');await prefetchSources();$('connection').textContent='● 已连接 · 状态自动同步'}catch(e){$('connection').textContent='连接中断，正在重试'}finally{polling=false}}
async function refreshSelectedBatch(force=false,{id=selectedId,request=openingBatchRequest,detail=null}={}){if(!force&&typeof openBatch!=='undefined'&&openBatch.lastDetail?.id===selectedId&&Date.now()-openBatch.lastDetail.at<pollInterval())return;if(id&&selectedId===id&&current?.id===id&&request===openingBatchRequest&&!openingBatchId){const revision=current.revision,result=detail||await api('/api/batches/'+id);if(request===openingBatchRequest&&!openingBatchId&&selectedId===id&&current?.id===id&&(!busy.size||force&&current.revision===revision&&!Array.from(api.pendingWrites||[]).some(write=>write.id===id))&&result.id===id&&result.revision>=current.revision&&Date.parse(result.runtime.updated_at)>=Date.parse(current.runtime.updated_at)){if(dirty){if(current.media_managed&&savedDraftBaseline?.id===id&&savedDraftBaseline.draft===JSON.stringify(result.draft))current.revision=result.revision;current.runtime=result.runtime;current.assets=result.assets;current.feedback_count=result.feedback_count;current.feedback=result.feedback}else{const draftChanged=savedDraftBaseline?.id!==id||savedDraftBaseline.draft!==JSON.stringify(result.draft);if(!draftChanged&&result.source_prefetch===undefined&&current.source_prefetch){result.source_prefetch=current.source_prefetch;if(current.media_managed)result.timing_explanation=current.timing_explanation}const timingChanged=JSON.stringify(result.timing_explanation)!==JSON.stringify(current.timing_explanation);current=result;rememberSavedDraft(result);if(!draftChanged&&timingChanged)refreshTiming();if(draftChanged){validationDismissed=false;hookPreviews.clear();renderEditor()}}renderRuntime();return current.revision===result.revision&&savedDraftBaseline?.id===id&&savedDraftBaseline.draft===JSON.stringify(result.draft)}}return false}
async function feedbackPage(){if(dirty&&!window.confirm('当前修改尚未保存，是否离开？'))return;showPage('feedback');const data=await api('/api/feedback');$('feedbackStats').innerHTML=`<div class="stat"><span>累计反馈</span><strong>${data.total}</strong><span>条待复盘</span></div>`+Object.entries(data.categories).map(([category,n])=>`<div class="stat"><span>${esc(category)}</span><strong>${n}</strong><span>条反馈</span></div>`).join('');$('feedbackEntries').innerHTML=data.entries.map(e=>`<div class="feedbackitem"><div class="row"><strong>${esc(e.drama_id)} · ${esc(e.request_id)}</strong><span class="badge">${esc(e.category)}</span></div><p style="white-space:pre-wrap">${esc(e.message)}</p><div class="hint">${esc(new Date(e.created_at).toLocaleString())} · ${esc(e.filename)} · ${esc(e.status)}</div></div>`).join('')||'<p>还没有反馈。可在每条成片下记录预览问题。</p>'}
function renderSourcePrefetch(){
 let box=$('sourcePrefetch');if(!box){box=document.createElement('div');box.id='sourcePrefetch';box.className='notice';box.setAttribute('role','status');$('metadata').after(box)}
 const data=current?.source_prefetch,episodes=data?.episodes||[];
 const activeStatusesPrefetch=['waiting','queued','downloading','indexing','waiting_resource'];
 const inProgress=episodes.some(e=>activeStatusesPrefetch.includes(e.status));
 const failed=episodes.some(e=>e.status==='failed');
 const allReady=episodes.length>0&&episodes.every(e=>e.status==='ready');
 box.hidden=(!current?.media_managed&&current?.runtime.status!=='draft')||current?.runtime.archived||(!data?.error&&!failed&&!inProgress)||allReady&&!data?.error&&!failed;
 if(box.hidden)return;
 const names={waiting:'等待下载',queued:'下载排队中',downloading:'下载中',indexing:'建帧索引',ready:'已就绪',failed:'失败，可重试',waiting_resource:'等待资源'};
 const mb=n=>{const v=n/(1024*1024);return (v>=10?v.toFixed(0):v.toFixed(1)).replace(/\.0$/,'')};
 const progress=e=>{if(e.status==='downloading'&&e.total_bytes){const pct=Math.min(100,Math.floor(e.received_bytes/e.total_bytes*100));return ` ${mb(e.received_bytes)}/${mb(e.total_bytes)} MB（${pct}%）`;}return '';};
 const lang=subtitleLanguage();
 const prefix=lang!=='en'?`${subtitleLanguageLabel(lang)}无字幕原片与字幕准备：`:'正片准备：';
 const text=data?.error||(prefix+episodes.map(e=>`${e.episode} ${names[e.status]||e.status}${progress(e)}${e.error_info?.action?' · '+e.error_info.action:''}`).join('；'));
 const key=JSON.stringify([text,failed]);if(box.dataset.statusKey===key)return;box.dataset.statusKey=key;box.textContent=text;
 if(failed){const button=document.createElement('button');button.type='button';button.className='secondary';button.textContent='重试正片下载';button.onclick=()=>operation(button,()=>prefetchSources(true));box.append(button)}
}
// Sources POST writes prefetch state and can enqueue downloads; wait briefly for navigation to settle.
function scheduleSourcePrefetch(navigation=false){const key=current?.id+':'+JSON.stringify(current?.draft);if(navigation&&scheduleSourcePrefetch.navigationKey===key)return;clearTimeout(prefetchTimer);if(navigation)scheduleSourcePrefetch.navigationKey=key;else delete scheduleSourcePrefetch.navigationKey;const id=current?.id,ticket=prefetchSources.ticket;prefetchTimer=setTimeout(()=>{prefetchTimer=0;if(selectedId===id&&current?.id===id&&prefetchSources.ticket===ticket)prefetchSources()},navigation?150:600)}
async function prefetchSources(retry=false){
 if((openingBatchId&&openingBatchId!==current?.id)||selectedId!==current?.id||prefetching||prefetchTimer||!current||(!current.media_managed&&current.runtime.status!=='draft')||current.runtime.archived||current.runtime.paused||(!currentUser?.features.material_fetch&&!current.draft.rows.some(r=>(r.clips||[]).some(c=>c.time_format==='source_frames_v1'))))return;
 const id=current.id,draft=JSON.parse(JSON.stringify(current.draft)),key=JSON.stringify(draft);
 const cancel=!/^\d{6}$/.test(String(draft.drama_id||''))||Number(draft.drama_id)<101050;
 const controller=new AbortController(),ticket=(prefetchSources.ticket||0)+1;prefetchSources.ticket=ticket;prefetchSources.controller=controller;prefetching=true;
 try{const result=await api(`/api/batches/${id}/sources`,cancel?{cancel:true}:{draft,retry},{signal:controller.signal});if(controller.signal.aborted||prefetchSources.ticket!==ticket||selectedId!==id||current?.id!==id||JSON.stringify(current.draft)!==key)return;current.source_prefetch=result;current.timing_explanation=result.timing_explanation;refreshTiming();renderSourcePrefetch()}
 catch(e){if(!controller.signal.aborted&&prefetchSources.ticket===ticket&&selectedId===id&&current?.id===id&&JSON.stringify(current.draft)===key){current.source_prefetch={...(current.source_prefetch||{}),error:e.message};renderSourcePrefetch()}}
 finally{if(prefetchSources.controller===controller){prefetching=false;prefetchSources.controller=null}}
}
function changed(){dirty=true;validationDismissed=false;renderValidation();$('saveState').textContent='有未保存修改 · 正片按时间线自动准备';controls();scheduleSourcePrefetch();paintOriginalsAvailability()}
$('metadata').addEventListener('input',e=>{if(e.target.dataset.meta){current.draft[e.target.dataset.meta]=e.target.type==='date'?e.target.value.replace(/-/g,''):e.target.value;if(e.target.dataset.meta==='drama_id'){delete brandOverlay().title_asset;current.draft.rows.forEach((_,i)=>invalidateHook(i));current.source_prefetch=null;current.timing_explanation=[];refreshTiming();renderSourcePrefetch();refreshOriginalsPending();scheduleOriginalsLookup();scheduleSubtitleLangLookup()}changed()}});
$('metadata').addEventListener('click',e=>{if(e.target.id==='subtitleLangRetry'){scheduleSubtitleLangLookup(true);return}if(e.target.id==='originalsLookupRetry'){scheduleOriginalsLookup(true);return}if(e.target.id!=='originalsOpen')return;openOriginals()});
$('originalsBox').addEventListener('click',e=>{
 if(e.target.id==='originalsZip'){
  e.preventDefault();
  const list=originalsPicked(),locales=selectedOriginalLanguages();
  if(!list.length||!locales.length){toast('请先选择集数和字幕语种',true);return}
  startOriginalDownloads(list,true);return;
 }
 if(e.target.dataset.languages){rememberOriginalLanguages(e.target.dataset.languages);return}if(e.target.closest('#originalsStopInline')){stopOriginalDownloads();return}if(e.target.id==='originalsRetry'){e.target.disabled=true;loadOriginals(true);return}if(e.target.id==='originalsChooseDir'){ensureOriginalsDir(true).then(dir=>{const label=$('originalsDirLabel');if(label&&dir)label.textContent=`保存到「${dir.name}」下的剧号目录`}).catch(error=>{if(error?.name!=='AbortError')toast('没有选中保存目录',true)});return}const one=e.target.closest('[data-original-download]');if(one){startOriginalDownloads([one.dataset.originalDownload]);return}if(e.target.id==='originalsDownloadSelected'){startOriginalDownloads(originalsPicked());return}if(e.target.id==='originalsDownloadAll')startOriginalDownloads(originalsEpisodes())});
$('originalsBox').addEventListener('change',e=>{if(e.target.name==='originalVariant'){renderOriginalsList(originalsLookup.catalog,e.target.value==='clean');return}if(e.target.hasAttribute('data-original-language'))rememberOriginalLanguages();if(e.target.id==='originalsSelectAll'){const on=e.target.checked;for(const el of document.querySelectorAll('#originalsBox [data-original-pick]'))el.checked=on}if(e.target.id==='originalsSelectAll'||e.target.dataset.originalPick!==undefined)refreshOriginalsSelection()});
$('closeOriginals').onclick=()=>$('originalsDialog').close();
$('metadata').addEventListener('change',e=>{if(e.target.dataset.subtitleLang){const next=e.target.value;if(next==='en')delete current.draft.subtitle_language;else current.draft.subtitle_language=next;const lang=subtitleLanguage(current.draft);$('batchName').textContent=`${current.filename} / ${current.draft.rows.length} 条素材${lang!=='en'?' · '+subtitleLanguageLabel(lang)+'字幕':''}`;current.draft.rows.forEach((_,i)=>invalidateHook(i));current.source_prefetch=null;current.timing_explanation=[];refreshTiming();renderSourcePrefetch();paintSubtitleLanguages();paintOriginalsAvailability();changed();return}const key=e.target.dataset.brand;if(!key)return;const b=brandOverlay();if(key==='logo')b.logo=e.target.value;else b[key]=e.target.checked;if(key==='title_enabled'&&e.target.checked)b.title_mode='cover';if(key==='logo_enabled'){const logos=document.querySelector('.brand-logos');if(logos)logos.hidden=!e.target.checked}changed()});
$('requests').addEventListener('click',e=>{const button=e.target.closest('[data-clip-text]');if(!button)return;const i=Number(button.dataset.row);if(button.dataset.clipText==='undo')undoClipText(i);else openClipText(i)});
$('parseClipText').addEventListener('click',parseClipText);
$('cancelClipText').addEventListener('click',closeClipText);
$('clipTextDialog').addEventListener('cancel',()=>{clipTextSession=null});
$('requests').addEventListener('focusout',e=>{const part=e.target.dataset.clipPart;if(!part||part==='episode'||!Array.isArray(current.draft.rows[Number(e.target.dataset.row)].clips))return;const width=/_(ms|f)$/.test(part)?3:2,padded=padPart(e.target.value,width);e.target.value=padded;current.draft.rows[Number(e.target.dataset.row)].clips[Number(e.target.dataset.clip)][part]=padded;refreshClipTiming(Number(e.target.dataset.row))});
$('requests').addEventListener('input',e=>{if(e.target.dataset.segmentEffect){applySegmentEffect(e.target);return}if(e.target.dataset.endingFile)return;if(e.target.dataset.endingField){applyEnding(e.target);return}if(e.target.dataset.clipPart){const row=current.draft.rows[Number(e.target.dataset.row)],clip=ensureEditorClips(row)[Number(e.target.dataset.clip)],part=e.target.dataset.clipPart;if(part==='episode')clip[part]=e.target.value;else{const digits=e.target.value.replace(/\D/g,'').slice(0,3);if(digits!==e.target.value)e.target.value=digits;clip[part]=digits}invalidateHook(Number(e.target.dataset.row));changed();refreshClipTiming(Number(e.target.dataset.row));refreshSegmentDurationNotices(Number(e.target.dataset.row));return}if(e.target.dataset.compose){applyComposition(e.target);changed();return}if(e.target.dataset.row!==undefined){const i=Number(e.target.dataset.row),r=current.draft.rows[i],o=hookOptions(r);if(e.target.dataset.hookField){const f=e.target.dataset.hookField;if(f==='mode'&&e.target.value==='manual'&&o.mode==='ai'){o.manual_ranges=(hookPreviews.get(hookPreviewKey(i))?.decision.emphasis?.highlights||[]).map(h=>({start:h.start,end:h.end}))}o[f]=f==='duration_ms'?(e.target.value===''?null:Math.round(Number(e.target.value)*1000)):f==='font_size'?(e.target.value===''?null:Number(e.target.value)):e.target.value;const colorState=document.querySelector(`[data-color-state="${i}-${f}"]`);if(colorState)colorState.textContent='自定义';const customState=e.target.closest('.hook-typography')?.querySelector('summary .hint');if(customState)customState.textContent=(o.font&&o.font!=='auto')||o.font_size!=null||o.text_color||o.accent_color?'已自定义':'可选';invalidateHook(i);if(f==='mode')document.querySelector(`[data-hook-words="${i}"]`).innerHTML=hookWords(r,i)}else{r[e.target.dataset.field]=e.target.value;if(['hook_text','timeline_text'].includes(e.target.dataset.field)){invalidateHook(i);if(e.target.dataset.field==='hook_text'){o.manual_ranges=[];document.querySelector(`[data-hook-words="${i}"]`).innerHTML=hookWords(r,i);if(o.mode==='manual'){const panel=document.querySelector(`[data-hook-words="${i}"]`).closest('.hook-display');if(panel)panel.open=true;document.querySelector(`[data-hook-result="${i}"]`).innerHTML='<p class="hint">文案已修改，请重新选择重点词并预览。</p>'}}}}changed()}});
$('requests').addEventListener('click',e=>{const button=e.target.closest('[data-reset-typography]');if(!button)return;const i=Number(button.dataset.resetTypography),o=hookOptions(current.draft.rows[i]);o.font='auto';o.font_size=null;o.text_color=null;o.accent_color=null;invalidateHook(i);changed();renderEditor()});
$('requests').addEventListener('click',e=>{const restore=e.target.closest('[data-restore-asset]');if(restore){if(dirty){toast('请先保存当前修改，再恢复素材',true);return}operation(restore,async()=>{const id=current.id,result=await api(`/api/batches/${id}/restore`,{request_id:restore.dataset.restoreAsset});if(selectedId!==id||current?.id!==id)return;current=result;rememberSavedDraft(current);renderEditor();renderRuntime()});return}const button=e.target.closest('[data-delete]');if(button){current.draft.rows.splice(Number(button.dataset.delete),1);renderEditor();changed()}});
$('requests').addEventListener('change',e=>{if(e.target.dataset.compose){applyComposition(e.target);changed()}if(e.target.dataset.endingFile!==undefined)uploadEnding(e.target).catch(err=>toast(err.message,true))});
$('requests').addEventListener('click',e=>{const addClip=e.target.closest('[data-add-clip]'),removeClip=e.target.closest('[data-remove-clip]');if(addClip||removeClip){const i=Number((addClip||removeClip).dataset.row),clips=ensureEditorClips(current.draft.rows[i]);if(addClip){if(clips.length>=30){toast('一条素材最多 30 段',true);return}clips.push(blankClip())}else removeSegment(clips,Number(removeClip.dataset.removeClip));invalidateHook(i);changed();renderEditor();return}const addPlot=e.target.closest('[data-add-plot]'),removePlot=e.target.closest('[data-remove-plot]');if(addPlot||removePlot){const i=Number((addPlot||removePlot).dataset.row),plots=compositionOf(current.draft.rows[i]).plots;if(addPlot){if(plots.length>=12){toast('一条成片最多 12 段剧情',true);return}plots.push({episode:'',start:'',end:''})}else removeSegment(plots,Number(removePlot.dataset.removePlot));invalidateHook(i);changed();renderEditor();return}const word=e.target.closest('[data-hook-token]'),preview=e.target.closest('[data-hook-preview]');if(word){const i=Number(word.dataset.hookToken),r=current.draft.rows[i],o=hookOptions(r),tokens=hookTokens(r.hook_text),text=Array.from(hookPlain(r.hook_text));const selected=new Set(tokens.map((t,n)=>(o.manual_ranges||[]).some(s=>s.start<=t.start&&s.end>=t.end)?n:-1).filter(n=>n>=0)),n=Number(word.dataset.token);selected.has(n)?selected.delete(n):selected.add(n);const spans=[];for(const j of Array.from(selected).sort((a,b)=>a-b)){const t=tokens[j],last=spans.at(-1);if(last&&/^\s*$/.test(text.slice(last.end,t.start).join('')))last.end=t.end;else spans.push({start:t.start,end:t.end})}if(spans.length>4){toast('最多四处重点，请先取消一处',true);return}o.manual_ranges=spans;invalidateHook(i);document.querySelector(`[data-hook-words="${i}"]`).innerHTML=hookWords(r,i);changed();controls()}if(preview)submitHookPreview(Number(preview.dataset.hookPreview),preview);});
$('addRow').onclick=()=>{const seq=Math.max(0,...current.draft.rows.map(r=>Number(r.seq)||0))+1;const row={request_id:current.media_managed?null:'R'+Date.now().toString().slice(-8),seq:String(seq),title_cn:'',hook_text:'',structure:'顺叙',notes:'',timeline_text:'',source:current.filename==='网页填写'?'网页填写':'手动添加'};if(current.draft.rows.some(item=>item.composition)){row.composition=blankComposition();row.hook_options={mode:'none',style:'default',position:'bottom',duration_ms:5000,manual_ranges:[]}}else if(current.filename==='网页填写'||current.draft.rows.some(item=>Array.isArray(item.clips))){row.clips=[blankClip()];row.hook_options={mode:'ai',style:'auto',position:'auto',duration_ms:null,manual_ranges:[]};row.source='网页填写'}current.draft.rows.push(row);renderEditor();changed()};
$('saveButton').onclick=()=>operation($('saveButton'),async()=>{validationDismissed=false;const okay=await saveCurrent();toast(okay?'已保存，校验通过':'已保存，请修正标出的内容',!okay);if(!okay){renderValidation(true);focusValidationIssue()}});
$('confirmButton').onclick=()=>operation($('confirmButton'),async()=>{validationDismissed=false;if(!await saveCurrent()){toast('请先修正标准化内容',true);renderValidation(true);focusValidationIssue();return}const p=current.plan,lang=subtitleLanguage();const langLine=lang!=='en'?`\n字幕语言：${subtitleLanguageLabel(lang)}（无字幕原片 + ${subtitleLanguageLabel(lang)}字幕）`:'';$('confirmSummary').textContent=`剧集：${current.draft.drama_id} · ${current.draft.drama_title}${langLine}\n编导：${current.draft.author}\n素材：${current.draft.rows.length} 条\n命名示例：${current.assets[0]?.filename||''}\n必需正片：${p.required.join('、')||'无'}\n下载范围：前 ${p.episode_limit} 集中实际可用的正片\n\n确认后制作此版本；已纳管项目可继续编辑，当前成片保留。`;const dialogHint=document.querySelector('#confirmDialog .hint');if(dialogHint)dialogHint.textContent=current.filename==='网页填写'?'将下载实际可用正片，按填写的剧情时间剪辑并检查格式与时长。启用的结尾会作为静态画面追加到成片。预览通过后再决定上传。物料同步结果会发送至飞书「🤖物料D」。':'将下载实际可用正片，按 Excel 时间线剪辑并检查格式与时长。素材库上传需要你在预览后另行确认。物料同步结果会发送至飞书「🤖物料D」。';$('confirmDialog').showModal()});
$('validation').addEventListener('click',e=>{const link=e.target.closest('[data-validation-issue]');if(link){focusValidationIssue(Number(link.dataset.validationIssue));return}if(e.target.closest('[data-dismiss-validation]')){validationDismissed=true;$('validation').hidden=true}});
$('cancelStart').onclick=()=>$('confirmDialog').close();$('startNow').onclick=()=>operation($('startNow'),async()=>{const id=current.id,result=await api(`/api/batches/${id}/start`,{revision:current.revision});if(selectedId!==id||current?.id!==id)return;controls.editingId=null;current=result;$('confirmDialog').close();renderEditor();renderRuntime();setTab('progress');toast('提交成功 · 任务 '+(current.submission?.id.slice(0,8)||'')+' 已进入队列')});
$('retryButton').onclick=()=>operation($('retryButton'),async()=>{if(dirty){toast('请先保存当前修改，再重试制作',true);return}const id=current.id,result=await api(`/api/batches/${id}/start`,{revision:current.revision});if(selectedId!==id||current?.id!==id)return;current=result;renderRuntime();toast('已加入重试队列')});
for(const id of ['cloneButton','reworkButton'])$(id).onclick=()=>operation($(id),async()=>{if(dirty){toast('请先保存当前修改，再复制或重新制作',true);return}const purpose=current.media_managed?(id==='reworkButton'?'repair':'copy'):['failed','partial','interrupted','review'].includes(current.runtime.status)?'repair':'copy';const batchId=current.id,result=await api(`/api/batches/${batchId}/clone`,{purpose});if(selectedId!==batchId||current?.id!==batchId)return;await openBatch(result.id,{refreshList:true});if(selectedId!==result.id||current?.id!==result.id)return;if(purpose==='repair'&&result.media_managed){controls.editingId=result.id;controls()}setTab('editor');toast(purpose==='repair'&&result.media_managed?'可在本项目修改并确认制作；当前成片保留':'新项目已创建并填好配置，请修改、保存并确认制作')});
$('assets').addEventListener('change',e=>{if(e.target.dataset.reviewed!==undefined)renderAssets()});
const publishSubmissions=new Map();
function submitPublication(intent){
 const {id,request,request_id,version_id,sha256,managed}=intent;
 const previous=publishSubmissions.get(id)||Promise.resolve();
 const submission=previous.catch(()=>{}).then(async()=>{
  const asset=current?.assets.find(a=>a.request_id===request_id);
  if(selectedId!==id||current?.id!==id||request!==openingBatchRequest||openingBatchId)throw Error('项目页面已切换，请重新预览确认上传');
  if(dirty)throw Error('请先保存当前修改，再确认上传');
  if(!asset||asset.version_id!==version_id||asset.sha256!==sha256||!asset.preview)throw Error('成片版本已变化，请重新预览确认');
  if((managed&&!current.media_delivery_enabled)||(!managed&&activeStatuses.filter(s=>s!=='publishing').includes(current.runtime.status))||current.runtime.archived||current.runtime.paused||current.runtime.status==='resume_queued'||asset.status==='fbbm_ready'||['pending','upload_queued','uploading','fbbm_queued','unverified'].includes(asset.status)||asset.deliveries?.some(d=>['pending','upload_queued','uploading','fbbm_queued','unverified'].includes(d.status)))throw Error('当前交付状态不允许再次提交，请检查素材进度');
  const result=await api(`/api/batches/${id}/publish`,{request_id,sha256,...(managed?{version_id}: {})});
  await refreshSelectedBatch(true,{id,request,detail:result});
  toast('预览确认已记录，已加入上传队列，可继续提交其他素材');
 });
 publishSubmissions.set(id,submission);
 return submission.finally(()=>{if(publishSubmissions.get(id)===submission)publishSubmissions.delete(id)});
}
$('assets').addEventListener('click',e=>{const download=e.target.closest('[data-download-original]');if(download&&/\/download\//.test(download.getAttribute('href')||'')){e.preventDefault();prepareDownload(download);return}const publish=e.target.closest('[data-publish]'),feedback=e.target.closest('[data-send-feedback]');if(publish){if(dirty){toast('请先保存当前修改，再确认上传',true);return}const asset=current.assets[Number(publish.dataset.publish)],intent={id:current.id,request:openingBatchRequest,request_id:asset.request_id,version_id:asset.version_id,sha256:asset.sha256,managed:current.media_managed};operation(publish,()=>submitPublication(intent))}if(feedback){const index=Number(feedback.dataset.sendFeedback),asset=current.assets[index],id=current.id,card=feedback.closest('.asset'),input=card.querySelector('[data-feedback]'),category=card.querySelector('[data-category]');operation(feedback,async()=>{const saved=await api(`/api/batches/${id}/feedback`,{request_id:asset.request_id,category:category.value,message:input.value});input.value='';if(selectedId===id&&current?.id===id){current.feedback=[saved,...(current.feedback||[])];current.feedback_count=current.feedback.length;renderRuntime()}card.querySelector('.feedbackreceipt').textContent='已保存到本项目反馈记录，可在「反馈汇总」查看。';toast('反馈已保存')})}});
$('previewButton').onclick=()=>operation($('previewButton'),async()=>{const id=current.id,result=await api(`/api/batches/${id}/preview`,{});if(selectedId!==id||current?.id!==id)return;current=result;renderRuntime();toast('轻量预览已加入队列；正式成片保留')});
$('newBatch').onclick=()=>{if(dirty&&!window.confirm('当前修改尚未保存，是否离开？'))return;operation($('newBatch'),async()=>{dirty=false;const result=await api('/api/batches/blank',{time_format:'source_frames_v1'});await openBatch(result.id,{refreshList:true});toast('项目已创建，请填写 Hook 和剪辑时间。')})};
$('batchList').onclick=e=>{const action=e.target.closest('[data-batch-action]');if(action){sidebarAction(action);return}const b=e.target.closest('[data-batch]');if(b)openBatch(b.dataset.batch).catch(e=>toast(e.message,true))};
for(const event of ['pointerover','focusin'])$('batchList').addEventListener(event,e=>warmBatch(e.target.closest('[data-batch]')?.dataset.batch));
window.addEventListener('pagehide',stopPreviewLoads);
document.querySelectorAll('[data-tab]').forEach(button=>button.onclick=()=>setTab(button.dataset.tab));$('feedbackNav').onclick=()=>feedbackPage().catch(e=>toast(e.message,true));
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue=''}});
function showEmptyWorkspace(error=false){showPage('empty');$('emptyWorkspaceTitle').textContent=error?'暂时无法打开项目':'暂无项目';$('emptyWorkspaceHint').textContent=error?'请重试，已有项目和填写内容会保留。':'点击左侧“＋新建项目”开始填写。';$('retryWorkspace').hidden=!error}
async function restoreWorkspace(workspace){
 const hash=location.hash.slice(1),linked=/^[0-9a-f]{32}$/.test(hash)?hash:null;
 workspace=workspace||(!linked?await api('/api/workspace',{}):null);
 const id=linked||workspace?.batch_id;
 const opening=id?openBatch(id,{refreshList:false}):Promise.resolve(showEmptyWorkspace());
 refreshBatches().catch(()=>toast('项目列表加载失败，请稍后重试',true));
 try{await opening}catch(e){
  if(!linked||e.status!==404)throw e;
  workspace=workspace||await api('/api/workspace',{});
  if(workspace.batch_id&&workspace.batch_id!==linked)await openBatch(workspace.batch_id,{refreshList:false});else showEmptyWorkspace();
 }
}
window.addEventListener('hashchange',()=>{const id=location.hash.slice(1);if(id&&id!==selectedId&&batchCache.some(b=>b.id===id))openBatch(id).catch(e=>toast(e.message,true))});
(async()=>{try{const initial=await api('/api/me');currentUser=initial;$('accountName').textContent=currentUser.name+' · '+(currentUser.role==='admin'?'管理员':'制作人');$('accountsNav').hidden=currentUser.role!=='admin';$('storageNav').hidden=currentUser.role!=='admin';$('usageNav').hidden=currentUser.role!=='admin';await restoreWorkspace();refreshQueue();$('connection').textContent='● 已连接 · 状态自动同步'}catch(e){showEmptyWorkspace(true);toast(e.message,true)}finally{polling=false}})();setInterval(scheduledPoll,3000);document.addEventListener('visibilitychange',()=>{if(!document.hidden)scheduledPoll(true)});
$('retryWorkspace').onclick=()=>operation($('retryWorkspace'),async()=>{if(selectedId)await openBatch(selectedId);else await restoreWorkspace();await poll()});

$('currentBatches').onclick=()=>{archivedView=false;renderBatches(batchCache)};
$('archivedBatches').onclick=()=>{archivedView=true;renderBatches(batchCache)};
for(const [id,action,message] of [['pauseButton','pause','已请求暂停'],['resumeButton','resume','已申请继续执行'],['archiveButton','archive','项目已归档，文件和记录均保留'],['unarchiveButton','unarchive','项目已复原']]){
 $(id).onclick=()=>operation($(id),async()=>{
  if(dirty){toast('请先保存标准化内容，再操作项目',true);return}
  const batchId=current.id,result=await api(`/api/batches/${batchId}/${action}`,{});
  if(selectedId===batchId){current=result;archivedView=!!result.runtime.archived;renderRuntime()}
  await refreshBatches();toast(controlMessage(result,action,message));
 });
}

function clearDeletedSelection(id){
 batchDetails.delete(id);
 if(selectedId===id){selectedId=null;current=null;dirty=false;assetKeys='';history.replaceState(null,'',location.pathname);showEmptyWorkspace()}
 if(localStorage.getItem('exactcut.batch')===id)localStorage.removeItem('exactcut.batch');
}
function controlMessage(result,action,fallback){const prefix={pause:'已请求暂停',archive:'已归档'}[action],said=result?.runtime?.events?.at(-1)?.message;return prefix&&said?.startsWith(prefix)?said:fallback}
async function sidebarAction(button){
 const id=button.dataset.id,action=button.dataset.batchAction,item=batchCache.find(b=>b.id===id);
 if(!item)return;
 if(selectedId===id&&dirty){toast('请先保存标准化内容，再操作项目',true);return}
 if(action==='delete'&&!item.media_managed&&!window.confirm(`永久删除 ${item.drama_id} · ${item.drama_title||item.filename}？\n\n本项目的制作内容、成片及记录将永久删除，无法复原。共用原片和已上传到 FBBM 的素材不受影响。`))return;
 await operation(button,async()=>{
  const result=await api(`/api/batches/${id}/${action}`,action==='delete'?{confirmation:id}:{});
  batchDetails.delete(id);
  if(action==='delete')clearDeletedSelection(id);
  else if(selectedId===id){current=result;renderRuntime()}
  await refreshBatches();toast(action==='delete'?(item.media_managed?'项目已逻辑删除，可在归档列表恢复':'项目已永久删除'):action==='archive'?controlMessage(result,action,'已归档，可在已归档列表复原'):'项目已复原到当前项目');
 });
}

$('openPreview').onclick=()=>{setTab('review');$('reviewTab').scrollIntoView({behavior:'smooth',block:'start'})};

$('assets').addEventListener('play',e=>{if(e.target.tagName==='VIDEO')for(const video of $('assets').querySelectorAll('video'))if(video!==e.target)video.pause()},true);

for(const event of ['waiting','playing','error'])$('assets').addEventListener(event,e=>{if(e.target.tagName!=='VIDEO')return;const message=e.target.closest('.asset').querySelector('.playback-message');message.textContent=event==='waiting'?'正在缓冲视频，请稍候…':event==='playing'?'正在播放 · 可暂停、拖动进度或全屏查看':'视频加载失败，请刷新页面重试。'},true);

$('logoutButton').onclick=()=>operation($('logoutButton'),async()=>{if(dirty&&!confirm('有未保存内容，仍然退出？'))return;await api('/api/logout',{});dirty=false;localStorage.removeItem('exactcut.batch');location.replace(appUrl('/login'))});
async function loadAccounts(){const result=await api('/api/users');$('accountsList').innerHTML=result.users.map(u=>`<div class="event" style="flex-wrap:wrap"><strong>${esc(u.name)}</strong><span>${esc(u.username)} · ${u.enabled?'启用':'停用'}</span>${u.role==='admin'?'<span>管理员</span>':`<button class="secondary" data-user="${esc(u.username)}" data-user-action="${u.enabled?'disable':'enable'}">${u.enabled?'停用':'启用'}</button><button class="secondary" data-user="${esc(u.username)}" data-user-action="reset_password">重置密码</button>`}</div>`).join('')}
$('accountsNav').onclick=()=>operation($('accountsNav'),async()=>{await loadAccounts();$('accountsDialog').showModal()});
$('closeAccounts').onclick=()=>$('accountsDialog').close();
$('createAccount').onsubmit=e=>{e.preventDefault();operation($('createAccountButton'),async()=>{await api('/api/users',{action:'create',username:$('newUsername').value,name:$('newName').value,password:$('newPassword').value});$('newPassword').value='';$('accountReceipt').textContent='账户已创建，请将登录名和初始密码交给对应制作人。';await loadAccounts()})};
$('accountsList').onclick=e=>{const b=e.target.closest('[data-user-action]');if(!b)return;operation(b,async()=>{const action=b.dataset.userAction;let password;if(action==='reset_password'){password=prompt('输入新密码（至少12位），原登录会立即失效');if(password===null)return}await api('/api/users',{action,username:b.dataset.user,password});await loadAccounts();toast('账户已更新')})};

let storageInfo=null;
function renderStorage(data){storageInfo=data;const gb=n=>(n/1024**3).toFixed(2)+' GB';$('storageInfo').innerHTML=`<p>磁盘剩余：<strong>${gb(data.free_bytes)}</strong> / ${gb(data.total_bytes)}</p><p>基础剪辑缓存：${gb(data.cache_bytes)} · ${data.cleanup_count} 项</p><p>基础缓存上限：${gb(data.cache_limit_bytes)} · 最多保留 ${data.cache_days} 天</p><p>正片缓存上限：${gb(data.source_cache_limit_bytes)} · 磁盘预留：${gb(data.reserve_bytes)}</p><p class="hint">最多可清理 ${gb(data.cleanup_bytes)}，实际清理量会扣除正在使用或已变化的缓存。</p>`;$('cleanupCache').disabled=!data.cleanup_count}
$('storageNav').onclick=()=>operation($('storageNav'),async()=>{renderStorage(await api('/api/storage'));$('storageReceipt').textContent='';$('storageDialog').showModal()});
$('closeStorage').onclick=()=>$('storageDialog').close();
$('cleanupCache').onclick=()=>operation($('cleanupCache'),async()=>{if(!storageInfo||!window.confirm(`清理 ${storageInfo.cleanup_count} 项可重建的基础剪辑缓存？下次使用会重新剪辑，原片和正式成片保留。`))return;const data=await api('/api/storage/cleanup',{token:storageInfo.cleanup_token});renderStorage(data);$('storageReceipt').textContent=`已清理 ${data.result.removed} 项，释放 ${(data.result.freed_bytes/1024**2).toFixed(1)} MB；跳过 ${data.result.skipped_busy_or_changed} 项正在使用或已变化的缓存。`});

document.addEventListener('click',e=>{if(e.target.closest('[data-brand-help]'))$('brandStyleDialog').showModal()});
$('closeBrandStyle').onclick=()=>$('brandStyleDialog').close();
function renderUsage(data){
 const bytes=n=>n<1024?`${n} B`:n<1024**2?`${(n/1024).toFixed(2)} KiB`:n<1024**3?`${(n/1024**2).toFixed(2)} MiB`:`${(n/1024**3).toFixed(2)} GiB`;
 const rows=(items,cells,columns)=>items.length?items.map(item=>'<tr>'+cells(item).map(value=>`<td>${esc(value)}</td>`).join('')+'</tr>').join(''):`<tr><td colspan="${columns}" class="hint">暂无数据</td></tr>`;
 const descending=items=>[...items].sort((a,b)=>b.bytes-a.bytes);
 $('usageTotals').innerHTML=`<p>数据根合计：<strong>${bytes(data.totals.bytes)}</strong></p><p>磁盘剩余：<strong>${bytes(data.totals.free_bytes)}</strong> / ${bytes(data.totals.total_bytes)}</p><p class="hint">生成时间：${esc(new Date(data.generated_at).toLocaleString())}</p>`;
 $('usageProjects').innerHTML=rows(descending(data.projects),p=>[p.name,p.owner,p.drama_id||'未选择',p.assets,bytes(p.bytes)],5);
 $('usageUsers').innerHTML=rows(descending(data.users),u=>[u.username,u.projects,bytes(u.bytes)],3);
 const shared=[...data.shared].sort((a,b)=>(b.sources_bytes+b.cache_bytes+b.episodes_bytes)-(a.sources_bytes+a.cache_bytes+a.episodes_bytes));
 $('usageShared').innerHTML=rows(shared,s=>[s.drama_id,bytes(s.sources_bytes),bytes(s.cache_bytes),bytes(s.episodes_bytes),s.referenced_by.join('、')||'无引用'],5);
}
$('usageNav').onclick=()=>operation($('usageNav'),async()=>{renderUsage(await api('/api/usage'));$('usageDialog').showModal()});
$('closeUsage').onclick=()=>$('usageDialog').close();
