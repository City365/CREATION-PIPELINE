'use strict';
(function(){let mounted=null,templatePromise;const {createApp,ref,shallowRef,computed,onMounted,onUnmounted,watch,nextTick}=Vue;
const assetEpisodes=['开棺','一截骨','匠气'];
const assetExamples=[
 {name:'沈砚',type:'角色',summary:'木匠，常穿靛蓝短褂。以发式、服装和伤势区分造型。',states:[
  {ep:1,scene:'校场 → 沈家作坊',at:'进山前',look:'靛蓝短褂 · 右手完好',event:'白天在校场外，夜里回到作坊。',carry:'同一集内发式和短褂一致。',ref:'沈砚 / 木匠短褂'},
  {ep:1,scene:'城西坡地',at:'起棺时',look:'右手虎口破皮',event:'锤子回弹，右手虎口受伤。',carry:'之后镜头保持右手伤口位置。',ref:'沈砚 / 右手伤势'},
  {ep:2,scene:'沈家作坊',at:'次日清晨',look:'虎口缠布',event:'伤口简单包扎，继续检查木料。',carry:'伤口可被布条遮盖，位置仍在右手虎口。',ref:'沈砚 / 包扎'},
  {ep:3,scene:'作坊后院',at:'两日后',look:'袖口沾木屑 · 布条仍在',event:'搬动旧木料后衣袖沾灰。',carry:'只更新衣物状态，保留包扎。',ref:'沈砚 / 后院造型'},
 ]},
 {name:'阿棠',type:'角色',summary:'木匠学徒，随身带小本和炭笔。',states:[
  {ep:1,scene:'城西告示墙',at:'午后',look:'灰色短打 · 腰挂小本',event:'在告示墙旁记录消息。',carry:'小本挂在腰侧，取用后放回。',ref:'阿棠 / 学徒短打'},
  {ep:2,scene:'沈家作坊',at:'次日清晨',look:'短打袖口卷起',event:'在木案旁帮忙整理工具。',carry:'仍穿同一套短打，小本留在腰侧。',ref:'阿棠 / 卷袖'},
 ]},
 {name:'沈家作坊',type:'场景',summary:'木案、工具墙和院门构成固定空间。',states:[
  {ep:1,scene:'作坊内',at:'入夜',look:'木案整齐 · 油灯照明',event:'人物在木案边做工。',carry:'固定木案和工具墙的相对位置。',ref:'作坊 / 夜间常态'},
  {ep:2,scene:'作坊内',at:'次日',look:'木案新增骨段和木屑',event:'人物开始检查带回的骨段。',carry:'沿用同一空间，仅更新台面陈设。',ref:'作坊 / 检查骨段'},
  {ep:3,scene:'作坊内',at:'傍晚',look:'工具归位 · 木案清理',event:'收工后整理作坊。',carry:'保持门窗方位和木案位置。',ref:'作坊 / 收工'},
 ]},
 {name:'城西坡地',type:'场景',summary:'坡地、坟坑和远处城墙的相对位置固定。',states:[
  {ep:1,scene:'坡地',at:'开挖前',look:'薄雾 · 土面完整',event:'两人抵达坡地。',carry:'远景城墙保持在西侧。',ref:'坡地 / 开挖前'},
  {ep:1,scene:'坡地坟坑',at:'起棺后',look:'坑口敞开 · 露出棺角',event:'挖开浮土。',carry:'土堆保留在坑口外侧。',ref:'坡地 / 起棺后'},
 ]},
 {name:'第四根棺钉',type:'道具',summary:'带细密环纹，剧情变化由位置与表面状态体现。',states:[
  {ep:1,scene:'城西坡地',at:'开棺时',look:'钉在棺盖远端',event:'前三根拔出，第四根仍留在棺盖。',carry:'钉的位置固定在远端右角。',ref:'棺钉 / 留在棺盖'},
  {ep:2,scene:'沈家作坊',at:'次日',look:'钉身带暗色痕迹',event:'取出后放到木案上检查。',carry:'环纹和长度沿用原道具。',ref:'棺钉 / 取出后'},
 ]},
];

const Component={props:['projectId','initialMode'],setup(props){
const assetView=ref('assets'),assetType=ref(''),assetEpisode=ref(0),assetQuery=ref(''),assetName=ref('沈砚');
const assetList=computed(()=>assetExamples.filter(asset=>
 (!assetType.value||asset.type===assetType.value)
 &&(!assetEpisode.value||asset.states.some(state=>state.ep===assetEpisode.value))
 &&asset.name.includes(assetQuery.value.trim())
));
const activeAsset=computed(()=>assetList.value.find(asset=>asset.name===assetName.value)||assetList.value[0]);
const assetDocument=computed(()=>assetList.value.flatMap(asset=>asset.states
 .filter(state=>!assetEpisode.value||state.ep===assetEpisode.value)
 .map(state=>({...state,name:asset.name,type:asset.type}))).sort((a,b)=>a.ep-b.ep));
function viewAsset(name){assetName.value=name;assetView.value='assets';}

const loading=ref(false),error=ref(''),data=ref(null),episode=ref(null),tab=ref('script'),layout=ref('cards'),scene=ref(''),selected=ref(null),mode=ref(props.initialMode||'script'),text=ref(''),files=ref([]),source=ref(''),editor=ref(null),notice=ref(''),promptTab=ref('video');const parameters=ref({model:'Seedance 2.0 Fast',ratio:'16:9 横屏',resolution:'760p',style:''});const manager=ref(true),creating=ref(false),history=ref([]),search=ref(''),creation=ref(''),projectTitle=ref(''),historyLoading=ref(false),historyLoaded=ref(false),projectView=ref('list'),sortBy=ref('updated'),statusFilter=ref('all');const stages=[['script','剧本'],['settings','设定'],['board','分镜'],['prompts','提示词']];
const pageSection=ref('workbench');
let restoringRoute=true,restoredHash='';
function writeLocation(replace=false){
 if(restoringRoute||loading.value)return;
 const params=new URLSearchParams();
 if(pageSection.value!=='workbench')params.set('section',pageSection.value);
 if(creating.value)params.set('view','new');
 if(creation.value&&data.value?.exists){params.set('creation',creation.value);if(episode.value){params.set('episode',episode.value.id);params.set('step',tab.value);}}
 params.sort();
 const next='#oneclick'+(params.size?'?'+params.toString():'');
 if(location.hash!==next){window.history[replace===true?'replaceState':'pushState'](null,'',next);restoredHash=next;window.dispatchEvent(new Event('oneclick-route'));}
}
async function restoreLocation(){
 const targetHash=location.hash;
 if(!targetHash.startsWith('#oneclick')||targetHash===restoredHash)return;
 restoringRoute=true;
 const params=new URLSearchParams(targetHash.split('?')[1]||'');
 try{
  pageSection.value=['assetlinks','taskmanage'].includes(params.get('section'))?params.get('section'):'workbench';
  if(pageSection.value==='assetlinks')return;
  if(params.get('view')==='new'){await showManager();newCreation();return;}
  const cid=params.get('creation');
  if(!cid){if(data.value?.exists){manager.value=false;episodeGrid.value=pageSection.value==='taskmanage';return;}await showManager();return;}
  if(creation.value!==cid||!data.value?.exists)await openCreation({id:cid,episodeId:params.get('episode')||''});
  if(error.value)return;
  manager.value=false;episodeGrid.value=pageSection.value==='taskmanage';
  if(pageSection.value==='taskmanage'){if(!historyLoaded.value)await loadHistory();return;}
  const eid=params.get('episode')||(pageSection.value==='workbench'?rows.value[0]?.id:'');
  if(eid){
   if(!rows.value.some(e=>e.id===eid)){error.value='该分集不存在，请从全部剧集中选择';return;}
   if(episode.value?.id!==eid||episodeGrid.value)await openEpisode(eid);
   if(error.value)return;
   const key=params.get('step')||tab.value||'script';
   if(['script','board','prompts','json','generation'].includes(key)){goStep(key);}
  }
 }finally{restoringRoute=false;restoredHash=targetHash;if(location.hash!==targetHash)queueMicrotask(()=>restoreLocation());else if(!error.value)writeLocation(true);}
}
function onLocationChange(){if(!restoringRoute)void restoreLocation();}
const taskSummary=ref(''),taskChapterCount=ref(1),taskCover=ref(''),editingTask=ref(null),taskMenu=ref(null),detailTask=ref(null),taskOperation=ref(null),renameValue=ref('');
function openTaskMenu(item,event){const rect=event.currentTarget.getBoundingClientRect();taskMenu.value={item,x:Math.max(8,Math.min(event.clientX||rect.right,window.innerWidth-170)),y:Math.max(8,Math.min(event.clientY||rect.bottom,window.innerHeight-200))};}
function taskCommand(command){const item=taskMenu.value.item;taskMenu.value=null;if(command==='details'){detailTask.value=item;return}if(command==='edit'){previousParameters={...parameters.value};editingTask.value=item;projectTitle.value=item.title;taskSummary.value=item.summary||'';taskChapterCount.value=item.chapterCount||item.episodeCount||1;taskCover.value=item.cover||'';creating.value=true;return}taskOperation.value={command,item};renameValue.value=item.title;}
async function uploadCover(event){const file=event.target.files[0];if(!file)return;if(!['image/png','image/jpeg','image/webp'].includes(file.type)||file.size>1400000){error.value='封面请选择 1.4MB 以内的 PNG、JPEG 或 WebP 图片';return}taskCover.value=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=reject;reader.readAsDataURL(file);});}
function taskPayload(title=projectTitle.value){return {title:title.trim(),summary:taskSummary.value,chapterCount:Number(taskChapterCount.value),cover:taskCover.value};}
async function submitTask(){if(!editingTask.value){await begin();return}await action(async()=>{await request('/projects/'+editingTask.value.id,{method:'PUT',body:taskPayload()});await loadHistory();if(creation.value===editingTask.value.id)data.value=await request();creating.value=false;editingTask.value=null;});}
async function runTaskOperation(){const op=taskOperation.value;await action(async()=>{if(op.command==='delete'){await request('/projects/'+op.item.id,{method:'DELETE'});workflowCache.clear();if(creation.value===op.item.id){creation.value='';data.value=null;episode.value=null;manager.value=true;episodeGrid.value=true;}await showManager();}else{await request('/projects/'+op.item.id,{method:'PUT',body:{title:renameValue.value.trim(),summary:op.item.summary||'',chapterCount:op.item.chapterCount||op.item.episodeCount||1,cover:op.item.cover||''}});await loadHistory();if(creation.value===op.item.id)data.value=await request();}taskOperation.value=null;});}
const episodeSearch=ref(''),newEpisodeDialog=ref(false),newEpisodeTitle=ref(''),newEpisodeSource=ref('');
const visibleEpisodes=computed(()=>rows.value.filter(r=>(r.id+' '+(r.title||'')+' 第'+Number(r.id.slice(2))+'集').toLowerCase().includes(episodeSearch.value.trim().toLowerCase())));
function episodeLabel(row){return '第'+Number(row.id.slice(2))+'集 '+(row.title||'').replace(/^第[一二三四五六七八九十百千万零〇两0-9]+[集章节回][ ·：:、.\s]*/, '');}
async function addEpisode(){await action(async()=>{if(!newEpisodeTitle.value.trim())throw Error('请填写集名称');await request('/episodes',{method:'POST',body:{title:newEpisodeTitle.value.trim(),source:newEpisodeSource.value}});data.value=await request();await loadHistory();newEpisodeDialog.value=false;newEpisodeTitle.value='';newEpisodeSource.value='';episodeSearch.value='';})}
const episodeGrid=ref(false),workflowData=ref({}),workflowVersion=ref(''),models=ref([]),sourceNovel=ref('');
const workflow=computed(()=>[
{title:'小说转剧本',steps:[{key:'script',title:'输入与剧本调优',done:!!workflowData.value.script?.result?.trim()}]},
{title:'剧本转分镜',steps:[{key:'board',title:'镜头编排与调优',done:!!workflowData.value.board?.result?.trim()}]},
{title:'分镜转提示词',steps:[{key:'prompts',title:'视频提示词调优',done:!!workflowData.value.prompts?.result?.trim()}]},
{title:'批量任务整理',steps:[{key:'json',title:'任务参数 JSON',done:!!episode.value?.workflow?.documents?.json}]},
{title:'参考生视频',steps:[{key:'generation',title:'镜头与视频管理',done:false}]}
]);
const defaultSkills={
 script:'plugin:dir:3-分集小说转分集剧本',
 board:'plugin:dir:4-分集剧本转分镜剧本',
 prompts:'plugin:dir:5-分镜剧本转分镜提示词',
};
function readBatch(text){
 try{
  const batch=JSON.parse(text||'null');
  return batch?.version===1&&Array.isArray(batch.items)&&batch.items.length
   &&batch.items.every(item=>item&&typeof item.title==='string'&&typeof item.prompt==='string'
    &&Array.isArray(item.images)&&item.images.every(image=>image&&typeof image.path==='string'))?batch:null;
 }catch{return null;}
}
const batchTasks=computed(()=>readBatch(episode.value?.workflow?.documents?.json));
const batchDraft=computed(()=>readBatch(workflowData.value.json?.result));
const batchIndex=ref(0),showBatchJson=ref(false);
const batchItem=computed(()=>batchDraft.value?.items[batchIndex.value]||batchDraft.value?.items[0]);
const batchImageDialog=ref(null),batchImage=ref(null);
watch(()=>[creation.value,episode.value?.id],()=>{batchIndex.value=0;showBatchJson.value=false;});
function editBatchDraft(field,value){
 const batch=batchDraft.value;
 if(!batchItem.value)return;
 batchItem.value[field]=value;
 workflowData.value.json.result=JSON.stringify(batch,null,2);
}
function batchImageName(path){
 return path.replaceAll(String.fromCharCode(92),'/').split('/').pop()||'参考图';
}
function batchImageUrl(path){
 return '/api/assets/file?rel='+encodeURIComponent(path.replaceAll(String.fromCharCode(92),'/').replace(/^assets[/]/i,''));
}
async function previewBatchImage(image){
 batchImage.value=image;
 await nextTick();
 if(batchImageDialog.value&&!batchImageDialog.value.open)batchImageDialog.value.showModal();
}
const batchAssetDialog=ref(null),batchAssets=ref([]),batchAssetQuery=ref('');
const batchAssetBusy=ref(false),batchAssetError=ref(''),batchAssetTarget=shallowRef(null);
const visibleBatchAssets=computed(()=>{
 const query=batchAssetQuery.value.trim().toLowerCase();
 return batchAssets.value.filter(item=>[item.name,item.typeLabel,item.folder].some(text=>text?.toLowerCase().includes(query)));
});
const batchGroups=computed(()=>{
 const groups=readBoard(adoptedBoard.value)?.groups;
 return batchDraft.value?.items.map((_,index)=>groups?.length===batchDraft.value.items.length
  ?groups[index].id:'G'+String(index+1).padStart(2,'0'))||[];
});
const editableBatchItem=computed(()=>tab.value==='generation'?taskForm.value?.item:batchItem.value);
function writeBatchReferences(){
 if(tab.value==='json')workflowData.value.json.result=JSON.stringify(batchDraft.value,null,2);
}
async function openBatchAssetPicker(index=null){
 if(!editableBatchItem.value||loading.value)return;
 const target={index,item:editableBatchItem.value};
 batchAssetTarget.value=target;
 batchAssetQuery.value='';
 batchAssets.value=[];
 batchAssetError.value='';
 batchAssetBusy.value=true;
 batchAssetDialog.value.showModal();
 try{
  const library=await api('/api/assets/dir?rel='+encodeURIComponent('素材')+'&deep=1');
  if(batchAssetTarget.value===target){
   batchAssets.value=(library.files||[]).filter(item=>item.media==='image')
    .map(item=>({...item,path:library.root+'/'+item.rel}));
  }
 }catch(err){
  if(batchAssetTarget.value===target)batchAssetError.value=err.message;
 }finally{
  if(batchAssetTarget.value===target)batchAssetBusy.value=false;
 }
}
function selectBatchAsset(asset){
 const target=batchAssetTarget.value;
 if(!target||target.item!==editableBatchItem.value)return;
 const images=[...target.item.images];
 const index=target.index??images.length;
 if(index>=9)return;
 const note=images[index]?.note||'<Picture '+(index+1)+'> '+(asset.subject||asset.name);
 images[index]={path:asset.path,note};
 target.item.images=images;
 writeBatchReferences();
 batchAssetDialog.value.close();
}
function removeBatchImage(index){
 const item=editableBatchItem.value;
 if(!item?.images[index])return;
 const number=index+1;
 const tags=/<Picture\s+(\d+)>|图[ \t]*(\d+)(?!\d)/gi;
 const drafts=['prompt','prefixPrompt'];
 const prefix=item.prefixPrompt??parameters.value.style??'';
 const texts=[item.prompt,prefix];
 if(texts.some(text=>Array.from(text.matchAll(tags)).some(match=>Number(match[1]||match[2])===number))){
  const message='图 '+number+' 仍被提示词引用，请先移除对应引用再删除。';
  if(tab.value==='generation'&&taskForm.value)taskForm.value.error=message;
  else toast(message,true);
  return;
 }
 const renumber=text=>text.replace(tags,(tag,picture,figure)=>{
  const value=Number(picture||figure);
  return value>number?tag.replace(/\d+/,String(value-1)):tag;
 });
 if(tab.value==='generation'&&taskForm.value)taskForm.value.error='';
 for(const field of drafts){
   const text=field==='prefixPrompt'?prefix:item.prompt;
  const updated=renumber(text);
  if(updated!==text)item[field]=updated;
 }
 item.images=item.images.filter((_,i)=>i!==index)
  .map(image=>({...image,note:renumber(image.note||'')}));
 writeBatchReferences();
}
const taskForm=ref(null),batchTaskDialog=ref(null);
async function editBatchTask(index,editing=false){
 taskForm.value={index,editing,item:JSON.parse(JSON.stringify(batchTasks.value.items[index]))};
 await nextTick();
 if(batchTaskDialog.value&&!batchTaskDialog.value.open)batchTaskDialog.value.showModal();
}
const generationWorkflowId=ref('');
const generationWorkflows=computed(()=>{
 const channels=(state.channels?.video||[]).filter(channel=>channel.enabled!==false);
 return (state.workflows||[]).filter(workflow=>channels.some(channel=>channel.id===workflow.channelId));
});
const generationRuns=ref({});
const pendingGeneration=ref(false);
const generationProbe=ref(null),generationProbeDialog=ref(null);
const terminalGeneration=['success','failed','canceled','skipped','unknown'];
function generationLabel(index){
 const run=generationRuns.value[index];
 if(run?.status)return {queued:'排队中',running:'生成中',paused:'已暂停',success:'完成',failed:'失败',canceled:'已取消',skipped:'已跳过',unknown:'状态未知',unscheduled:'待入队',draft:'待入队',removed:'已移除'}[run.status]||run.status;
 return batchTasks.value?.items[index]?.generation?.eventId?'读取状态…':'未提交';
}
function generationMedia(index){
 const path=generationRuns.value[index]?.video;
 return path?'/api/file?path='+encodeURIComponent(path):'';
}
async function refreshGeneration(){
 const batch=batchTasks.value,cid=creation.value,eid=episode.value?.id;
 if(tab.value!=='generation'||!batch)return;
 const entries=await Promise.allSettled(batch.items.map(async (item,index)=>{
  const link=item.generation;
  if(!link?.eventId)return [index,null];
  const id=encodeURIComponent(link.eventId);
  const [event,jobData]=await Promise.all([
   api('/api/events/'+id),api('/api/jobs?eventId='+id).catch(()=>({jobs:[]})),
  ]);
  const row=event.items?.find(row=>row.id===link.itemId);
  if(!row)return [index,{status:'removed'}];
  const job=jobData.jobs?.find(job=>job.id===row.refId||job.eventItemId===row.id);
  const status=['unscheduled','draft'].includes(event.status)?event.status:row.status||event.status;
  return [index,{status,jobId:row.refId||job?.id,error:row.error||job?.failureAnalysis?.reason,video:job?.outputs?.find(out=>out.type==='video'&&out.path)?.path}];
 }));
 if(creation.value!==cid||episode.value?.id!==eid||tab.value!=='generation'||batchTasks.value!==batch)return;
 const next={...generationRuns.value};
 for(const result of entries)if(result.status==='fulfilled')next[result.value[0]]=result.value[1];
 generationRuns.value=next;
}
watch([tab,creation,()=>episode.value?.id],(_,__,onCleanup)=>{
 generationRuns.value={};
 if(tab.value!=='generation')return;
 let busy=false;
 const refresh=async()=>{
  if(busy||pendingGeneration.value)return;
  busy=true;
  try{await refreshGeneration()}finally{busy=false;}
 };
 void refresh();
 const timer=setInterval(refresh,4500);
 onCleanup(()=>clearInterval(timer));
},{flush:'post'});
async function submitBatchGeneration(index){
 if(pendingGeneration.value||loading.value)return;
 pendingGeneration.value=true;
 error.value='';
 const cid=creation.value,eid=episode.value?.id;
 const sameEpisode=()=>creation.value===cid&&episode.value?.id===eid&&tab.value==='generation';
 try{
  const item=batchTasks.value?.items[index];
  if(!item)throw Error('找不到当前分镜');
  let link=item.generation;
  if(!link?.eventId){
   const choices=generationWorkflows.value;
   const active=(state.channels?.video||[]).find(channel=>channel.active&&channel.enabled!==false);
   const workflow=choices.find(w=>w.id===generationWorkflowId.value)||choices.find(w=>w.channelId===active?.id)||choices[0];
   if(!workflow)throw Error('请先配置并启用视频生成渠道');
   const input={title:item.title,prompt:item.prompt,prefixPrompt:item.prefixPrompt??parameters.value.style??'',
    images:item.images.filter(image=>image.path),duration:item.duration??workflow.durationDefault??10,
    ratio:item.ratio,aspectRatio:item.ratio,workflowId:workflow.id};
   const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(input)));
   const digest=Array.from(new Uint8Array(bytes),n=>n.toString(16).padStart(2,'0')).join('');
   if(!sameEpisode())return;
   const event=await api('/api/events',{method:'POST',body:{
    kind:'video',title:item.title,source:'studio',pendingSchedule:true,workflowId:workflow.id,
    projectId:props.projectId,requestId:['oneclick',props.projectId,cid,eid,index,digest].join(':'),items:[input],
   }});
   if(!event?.id||!event.items?.[0]?.id)throw Error('任务接口未返回分镜编号');
   if(!sameEpisode())return;
   link={eventId:event.id,itemId:event.items[0].id};
   const batch=JSON.parse(JSON.stringify(batchTasks.value));
   batch.items[index].generation=link;
   await persistGenerationBatch(batch);
  }else{
   const event=await api('/api/events/'+encodeURIComponent(link.eventId));
   if(!['draft','unscheduled'].includes(event.status))return;
  }
  if(!sameEpisode())return;
  await api('/api/events/'+encodeURIComponent(link.eventId)+'/queue',{method:'POST',body:{}});
  await refreshGeneration();
  toast('已提交生成');
 }catch(err){error.value=err.message;}
 finally{pendingGeneration.value=false;}
}
async function persistGenerationBatch(batch){
 const step=workflowData.value.json;
 const previous=step.result;
 const result=JSON.stringify(batch,null,2);
 step.result=result;
 await saveConversion('json');
 if(error.value){
  if(step.result===result)step.result=previous;
  throw Error(error.value);
 }
}
async function runGenerationAction(index,operation){
 const link=batchTasks.value?.items[index]?.generation;
 const run=generationRuns.value[index];
 if(!link||!run||pendingGeneration.value||loading.value)return;
 if(operation==='retry'&&!window.confirm('确认重新生成这条分镜？'))return;
 if(operation==='delete'&&!window.confirm('确认从任务中移除这条分镜？'))return;
 pendingGeneration.value=true;
 try{
  const path='/api/events/'+encodeURIComponent(link.eventId)+'/items/'+encodeURIComponent(link.itemId);
  if(operation==='probe'){
   generationProbe.value=await api('/api/tasks/'+encodeURIComponent(run.jobId)+'/probe',{method:'POST',body:{}});
   await nextTick();
   generationProbeDialog.value?.showModal();
  }else if(operation==='delete'){
   await api(path,{method:'DELETE'});
   await refreshGeneration();
  }else{
   await api(path+'/retry',{method:'POST',body:{}});
   await refreshGeneration();
  }
 }catch(err){error.value=err.message;}
 finally{pendingGeneration.value=false;}
}
async function saveBatchTask(generate=false){
 if(loading.value||!taskForm.value)return;
 taskForm.value.error='';
 const batch=JSON.parse(JSON.stringify(batchTasks.value));
 const index=taskForm.value.index;
 const item={...taskForm.value.item};
 if(item.duration==='')item.duration=null;
 batch.items[taskForm.value.index]=item;
 workflowData.value.json.result=JSON.stringify(batch,null,2);
 await saveConversion('json');
 if(error.value&&taskForm.value)taskForm.value.error=error.value;
 else {
  batchTaskDialog.value?.close();
  if(generate)await submitBatchGeneration(index);
 }
}
const workflowCache=new Map();function cacheWorkflow(){if(episode.value)workflowCache.set(creation.value+':'+episode.value.id,{values:workflowData.value,version:workflowVersion.value,source:sourceNovel.value});}
const skillOptions=ref([]),editingPane=ref({input:false,result:false,optimized:false});
function renderContent(text){return typeof markdownLite==='function'?markdownLite(text||''):String(text||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
const conversion=computed(()=>workflowData.value[tab.value]||{});
const boardVersion=ref('result');
const editedShot=ref(null);
function shotIsEditing(group,shot){
 return editedShot.value===JSON.stringify([creation.value,episode.value?.id,boardVersion.value,group.id,shot.id]);
}
function toggleShotEditor(group,shot){
 editedShot.value=shotIsEditing(group,shot)?null:JSON.stringify([creation.value,episode.value?.id,boardVersion.value,group.id,shot.id]);
}
function readBoard(text){
 try{const value=JSON.parse(text);return value?.version===1&&Array.isArray(value.groups)?value:null;}catch{return null;}
}
const promptStream=ref(null);
const promptRowVersions=ref(new Map());
function promptRowKey(id){
 return JSON.stringify([creation.value,episode.value?.id,id]);
}
function selectPromptVersion(id,field){
 promptRowVersions.value.set(promptRowKey(id),field);
}
const promptSource=computed(()=>readBoard(adoptedBoard.value||conversion.value.input));
function readPromptRows(source, groups){
 if(!source?.trim())return [];
 try{
  const doc=JSON.parse(source);
  if(doc?.version===1&&Array.isArray(doc.groups))return doc.groups;
 }catch{}
 const markers=/^[ \t]*([_*])::~(OUTPUT_START|OUTPUT_END|RECORD)::~\1[ \t]*\r?$/gmi;
 const bodies=[];
 let start=null;
 for(const marker of source.matchAll(markers)){
  const type=marker[2].toUpperCase();
  if(start!==null&&type!=='OUTPUT_START'){
   const prompt=source.slice(start,marker.index).trim();
   if(prompt)bodies.push(prompt);
  }
  start=type==='OUTPUT_END'?null:marker.index+marker[0].length;
 }
 // Older outputs with a complete sequence used the storyboard's order.
 return bodies.length===groups.length
  ? bodies.map((prompt,index)=>({id:groups[index].id,prompt}))
  : null;
}
const promptRows=computed(()=>{
 const groups=promptSource.value?.groups||[];
 return Object.fromEntries(['result','optimized'].map(field=>[field,readPromptRows(conversion.value[field],groups)]));
});
const promptTable=computed(()=>{
 const rows=Object.fromEntries(Object.entries(promptRows.value).map(([field,items])=>
  [field,new Map((items||[]).map(row=>[row.id,row.prompt]))]));
 return (promptSource.value?.groups||[]).map(group=>({
  group,result:rows.result.get(group.id)||'',optimized:rows.optimized.get(group.id)||'',
  version:promptRowVersions.value.get(promptRowKey(group.id))||'result',
 }));
});
function writePromptRows(field, updates, replace=false){
 const step=conversion.value;
 for(const key of ['result','optimized']){
  if(!promptRows.value[key]&&step[key]){
   step[key==='result'?'legacyResult':'legacyOptimized']=step[key];
   step[key]='';
  }
 }
 const rows=new Map((replace?[]:promptRows.value[field]||[]).map(row=>[row.id,row.prompt]));
 for(const {id,prompt} of updates){
  if(prompt.trim())rows.set(id,prompt);
  else rows.delete(id);
 }
 const groups=promptSource.value.groups.filter(group=>rows.has(group.id))
  .map(({id})=>({id,prompt:rows.get(id)}));
 step[field]=groups.length?JSON.stringify({version:1,groups}):'';
 for(const key of ['result','optimized']){
  if(key!==field&&step[key])step[key]=JSON.stringify({version:1,groups:promptRows.value[key]});
 }
 step.format='prompt-rows-v1';
}
const promptDialog=ref(null);
const promptRun=ref(null);
async function openPromptRun(field,id=null){
 const optimize=field==='optimized';
 const count=id?1:optimize?promptTable.value.filter(row=>row.result).length:promptTable.value.length;
 promptRun.value={
  field,id,scope:id||'本集 '+count+' 组',
  title:optimize?'优化视频提示词':'转换视频提示词',
  advice:optimize
   ?'优化措辞和镜头衔接，保留镜号、顺序、时长、对白和参考素材。'
   :'保留分镜组号、镜头顺序、时长和对白，保持人物、场景与道具状态连续。',
 };
 await nextTick();
 const dialog=promptDialog.value;
 if(dialog&&!dialog.open)dialog.showModal();
}
function confirmPromptRun(){
 if(loading.value||!promptRun.value)return;
 const {field,id,advice}=promptRun.value;
 promptDialog.value.close();
 void convertPromptRows(field,id,advice.trim());
}
async function convertPromptRows(field,id,advice){
 if(id)selectPromptVersion(id,field);
 const step=conversion.value,eid=episode.value.id,cid=creation.value;
 const optimize=field==='optimized';
 const draft=promptTable.value.filter(row=>row.result).map(row=>({id:row.group.id,prompt:row.result}));
 const ids=id?[id]:optimize?draft.map(row=>row.id):[];
 await action(async()=>{
  promptStream.value={id,field,content:''};
  try{
   const result=await request('/workflow/'+eid+'/convert?stream=true',{
    method:'POST',
    body:{stage:'prompts',input:adoptedBoard.value,model:step.model||'',advice,
     skill:(optimize?step.optimizeSkillId:step.skillId)||'',optimize,prompt_group_ids:ids,
     prompt_draft:optimize?JSON.stringify({version:1,groups:draft}):''},
    onDelta(content){promptStream.value.content=content;},
   });
   if(creation.value!==cid||episode.value?.id!==eid||tab.value!=='prompts')return;
   writePromptRows(field,JSON.parse(result.content).groups,!id&&!optimize);
   toast('转换完成');
  }finally{promptStream.value=null;}
 });
}
const boardDraft=computed(()=>readBoard(conversion.value[boardVersion.value]));
function editBoardField(groupIndex,shotIndex,field,event){
 const draft=boardDraft.value;
 const group=draft.groups[groupIndex];
 const target=shotIndex===null?group:group.shots[shotIndex];
 target[field]=event.target.type==='number'?event.target.valueAsNumber:event.target.value;
 conversion.value[boardVersion.value]=JSON.stringify(draft,null,2);
}
async function adoptBoard(){
 if(!boardDraft.value)return;
 const step=conversion.value;
 const previous={adopted:step.adopted,adoptedContent:step.adoptedContent};
 step.adopted=boardVersion.value;
 step.adoptedContent=step[boardVersion.value];
 await saveConversion('board','已采用'+(boardVersion.value==='optimized'?'优化稿':'转换稿'));
 if(error.value)Object.assign(step,previous);
}
const adoptedBoard=computed(()=>episode.value?.workflow?.documents?.board||'');
function taskId(row){const title=data.value?.series?.title||'';const prefix=parameters.value.taskPrefix||[...title].map(c=>/[a-z0-9]/i.test(c)?c.toUpperCase():({'龙':'L','骨':'G','匠':'J'}[c]||'')).join('')||'TASK';return prefix+'-'+row.id.replace('EP','');}
async function loadWorkflow(){if(!episode.value)return;const cached=workflowCache.get(creation.value+':'+episode.value.id);if(cached){workflowData.value=cached.values;workflowVersion.value=cached.version;sourceNovel.value=cached.source;return}const result=episode.value.workflow||await request('/workflow/'+episode.value.id);workflowData.value=result.values;workflowVersion.value=result.version;sourceNovel.value=result.source;for(const key of ['script','board','prompts','json']){if(!workflowData.value[key])workflowData.value[key]={input:'',result:result.documents[key]||'',optimized:'',advice:'',skill:'忠实保留原文事实、对白和因果；保持人物、场景与道具状态连续。',model:'',skillId:defaultSkills[key]||''};}for(const key of ['script','board','prompts']){const step=workflowData.value[key];if(!step.skillId||['script','storyboard','prompt'].includes(step.skillId))step.skillId=defaultSkills[key];if(step.optimizeSkillId==null)step.optimizeSkillId=defaultSkills[key];}for(const [index,key] of ['script','board','prompts'].entries()){const step=workflowData.value[key];if(!step.input)step.input=index===0?result.source:workflowData.value[['script','board'][index-1]].result;}}
async function saveConversion(stage=tab.value,message='已保存'){if(typeof stage!=='string')stage=tab.value;const cid=creation.value,eid=episode.value.id,values=JSON.parse(JSON.stringify(workflowData.value[stage])),version=workflowVersion.value;await action(async()=>{const r=await request('/workflow/'+eid,{method:'PUT',body:{stage,values,version}});const cached=workflowCache.get(cid+':'+eid);if(cached)cached.version=r.version;if(creation.value===cid&&episode.value?.id===eid){workflowVersion.value=r.version;episode.value=await request('/episodes/'+eid);notice.value='';toast(message);}})}
async function convertText(optimize=false){
 const target=conversion.value,field=optimize?'optimized':'result',stage=tab.value;
 const input=optimize?target.result:target.input;
 if(!input?.trim()){error.value=optimize?'请先提供转换结果':'请先填写输入';return}
 const previous=target[field];
 if(stage==='board')boardVersion.value=field;
 await action(async()=>{
  notice.value='正在等待模型输出…';
  try{
   const result=await request('/workflow/'+episode.value.id+'/convert?stream=true'+(stage==='board'?'&structured=true':''),{
    method:'POST',
    body:{stage,model:target.model||'',input,advice:target.advice||'',skill:(optimize?target.optimizeSkillId:target.skillId)||'',optimize},
    onDelta(content){target[field]=content;notice.value='正在生成…';}
   });
   if(stage==='board'&&readBoard(result.content)){
    for(const key of ['result','optimized']){
     const old=key===field?previous:target[key];
     if(old&&!readBoard(old)){
      target[key==='result'?'legacyResult':'legacyOptimized']=old;
      if(key!==field)target[key]='';
     }
    }
    target.format='board-v1';
   }
   target[field]=result.content;
   notice.value='AI 转换完成，请审阅并保存';
  }catch(err){target[field]=previous;notice.value='';throw err;}
 });
}
async function readConversionStream(response,onDelta){
 const reader=response.body.pipeThrough(new TextDecoderStream()).getReader();
 let pending='',content='',done=false;
 try{
  while(true){
   const chunk=await reader.read();
   if(chunk.done)break;
   pending+=chunk.value;
   const lines=pending.split(String.fromCharCode(10));
   pending=lines.pop();
   for(const line of lines){
    if(!line.trim())continue;
    const event=JSON.parse(line);
    if(event.error)throw Error(event.error);
    if(typeof event.replace==='string'){content=event.replace;onDelta(content);}
    if(event.delta){content+=event.delta;onDelta(content);}
    if(event.done)done=true;
   }
  }
  if(!done||!content.trim())throw Error('生成连接中断，请重试');
  return {content};
 }finally{
  await reader.cancel().catch(()=>{});
  reader.releaseLock();
 }
}
function swapConversion(){const s=conversion.value;[s.result,s.optimized]=[s.optimized,s.result];}
function syncConversion(){if(tab.value==='prompts'&&workflowData.value.board?.format==='board-v1'){conversion.value.input=adoptedBoard.value;return;}const index=['script','board','prompts'].indexOf(tab.value);conversion.value.input=index===0?sourceNovel.value:workflowData.value[['script','board'][index-1]]?.result||'';}
async function prepareJson(){
 await action(async()=>{
  const batch=await request('/workflow/'+episode.value.id+'/batch',{method:'POST'});
  const existing=batchDraft.value?.items||[];
  if(existing.some(item=>item.generation?.eventId)){
   if(existing.length!==batch.items.length)throw Error('分镜组数已变化，已提交任务的关联无法对应');
   existing.forEach((item,index)=>{if(item.generation?.eventId)batch.items[index]=item;});
  }
  for(const item of batch.items)item.prefixPrompt??=parameters.value.style||'';
  workflowData.value.json.result=JSON.stringify(batch,null,2);
  batchIndex.value=0;
  showBatchJson.value=false;
  toast('已整理 '+batch.items.length+' 条任务');
 });
}
function validateParameters(){try{JSON.parse(conversion.value.result);notice.value='JSON 语法有效，参考图和模型参数仍需检查'}catch{error.value='JSON 格式无效，请修正后保存'}}
async function backToEpisodes(){pageSection.value='taskmanage';episodeGrid.value=true;writeLocation();}

const currentStep=computed(()=>tab.value),flatSteps=computed(()=>workflow.value.flatMap(g=>g.steps)),completedSteps=computed(()=>flatSteps.value.filter(s=>s.done).length),stepIndex=computed(()=>flatSteps.value.findIndex(s=>s.key===currentStep.value));
const openGroups=ref({}),drafts=new Map();
const activeGroup=computed(()=>workflow.value.findIndex(g=>g.steps.some(s=>s.key===currentStep.value)));
const progressPercent=computed(()=>Math.round(completedSteps.value/flatSteps.value.length*100));
const currentTitle=computed(()=>flatSteps.value[stepIndex.value]?.title||'等待分集');
function groupOpen(index){return openGroups.value[index]??index===activeGroup.value;}
function toggleGroup(index){openGroups.value[index]=!groupOpen(index);}
function draftKey(path){return creation.value+':'+path;}
function stashEditor(){if(editor.value)drafts.set(draftKey(editor.value.path),editor.value);}
function restoreEditor(){const path=episode.value?.docs?.[documentName.value];editor.value=path?drafts.get(draftKey(path))||null:null;}
function goStep(key){if(loading.value)return;tab.value=key;taskForm.value=null;selected.value=null;editor.value=null;openGroups.value[activeGroup.value]=true;if(['script','board','prompts'].includes(key)&&(!conversion.value.input||key==='prompts'&&workflowData.value.board?.format==='board-v1'))syncConversion();writeLocation();}
function cancelEdit(){if(editor.value)drafts.delete(draftKey(editor.value.path));editor.value=null;}
function moveStep(delta){const step=flatSteps.value[stepIndex.value+delta];if(step)goStep(step.key);}
async function request(path='',options={}){const r=await fetch('/api/agent/oneclick'+path+(!path.startsWith('/projects')&&creation.value?(path.includes('?')?'&':'?')+'creation='+encodeURIComponent(creation.value):''),{signal:AbortSignal.timeout(options.onDelta?600000:20000),method:options.method||'GET',headers:{'X-Project-Id':props.projectId,...(options.body?{'Content-Type':'application/json'}:{})},body:options.body?JSON.stringify(options.body):undefined});if(r.ok&&options.onDelta&&r.headers.get('content-type')?.includes('application/x-ndjson'))return readConversionStream(r,options.onDelta);const result=await r.json();if(!r.ok)throw Error(typeof result.detail==='string'?result.detail:Array.isArray(result.detail)?'输入参数无效，请检查字段类型和长度':result.error||'请求失败，请检查后端');return result;}
async function action(fn){loading.value=true;error.value='';try{return await fn()}catch(e){error.value=e.name==='TimeoutError'?'读取超时，请重试；已保存的项目不会丢失。':e.message}finally{loading.value=false}}
async function refresh(){return action(async()=>{data.value=await request();if(data.value.parameters)parameters.value={...parameters.value,...data.value.parameters}})}
async function begin(){await action(async()=>{if(!projectTitle.value.trim())throw Error('请填写制作项目名称');if(!taskSummary.value.trim())throw Error('请填写简介');if(!taskCover.value)throw Error('请上传封面');if(mode.value!=='idea'&&!files.value.length)throw Error('请先上传文件或 ZIP');if(mode.value==='idea'&&!text.value.trim())throw Error('请填写灵感和想法');const result=await request('/projects',{method:'POST',body:{title:projectTitle.value.trim(),mode:mode.value,text:mode.value==='idea'?text.value:'',files:mode.value==='idea'?[]:files.value,parameters:parameters.value,...taskPayload()}});creation.value=result.id;data.value=result;const first=result.series?.episodes?.[0];episode.value=first?await request('/episodes/'+encodeURIComponent(first.id)):null;tab.value='script';creating.value=false;manager.value=false;episodeGrid.value=pageSection.value==='taskmanage';if(episode.value)await loadWorkflow();await loadHistory()})}
async function loadHistory(){historyLoading.value=true;try{const result=await request('/projects');history.value=result.items;historyLoaded.value=true}finally{historyLoading.value=false}}
async function showManager(){cacheWorkflow();stashEditor();notice.value='';await action(async()=>{await loadHistory();manager.value=true;creating.value=false;episode.value=null;editor.value=null;selected.value=null});const first=history.value.find(x=>x.id===creation.value)||history.value[0];if(first)await openCreation(first)}
async function openCreation(item){cacheWorkflow();stashEditor();const previous={creation:creation.value,data:data.value,episode:episode.value,parameters:parameters.value};creation.value=item.id;await action(async()=>{try{if(!historyLoaded.value)await loadHistory();data.value=await request('/workspace'+(item.episodeId?'?episode_id='+encodeURIComponent(item.episodeId):''));parameters.value={model:'Seedance 2.0 Fast',ratio:'16:9 横屏',resolution:'760p',style:'',...(data.value.parameters||{})};const first=data.value.series?.episodes?.[0];episode.value=data.value.episode||(first?await request('/episodes/'+encodeURIComponent(first.id)):null);tab.value='script';selected.value=null;scene.value='';editor.value=null;manager.value=false;creating.value=false;episodeGrid.value=pageSection.value==='taskmanage';if(episode.value)await loadWorkflow();restoreEditor()}catch(e){creation.value=previous.creation;data.value=previous.data;episode.value=previous.episode;parameters.value=previous.parameters;throw e}})}
let previousParameters=null;
function newCreation(){previousParameters={...parameters.value};parameters.value={model:'Seedance 2.0 Fast',ratio:'16:9 横屏',resolution:'760p',style:'',taskPrefix:''};editingTask.value=null;taskSummary.value='';taskChapterCount.value=1;taskCover.value='';notice.value='';projectTitle.value='';text.value='';files.value=[];source.value='';creating.value=true;error.value='';}
function closeCreation(){creating.value=false;if(previousParameters)parameters.value=previousParameters;error.value='';}
function changeCreationMode(value){mode.value=value;text.value='';files.value=[];source.value='';error.value='';}
async function uploadCreation(event){const picked=[...event.target.files];if(!picked.length)return;await action(async()=>{const form=new FormData();for(const file of picked)form.append('files',file);const response=await fetch('/api/agent/oneclick/upload',{method:'POST',headers:{'X-Project-Id':props.projectId},body:form});const body=await response.json();if(!response.ok)throw Error(body.detail||'上传失败');files.value=body.files;source.value=picked.map(f=>f.name).join('、');});event.target.value='';}
function projectStatus(x){return x.episodeCount===0?'待分集':x.promptCount===x.episodeCount?'提示词就绪':x.boardCount?'分镜制作中':x.scriptCount?'剧本制作中':'待制作'}
const filteredHistory=computed(()=>history.value.filter(x=>x.title.toLowerCase().includes(search.value.toLowerCase())&&(statusFilter.value==='all'||(statusFilter.value==='ready'?x.episodeCount>0&&x.promptCount===x.episodeCount:!(x.episodeCount>0&&x.promptCount===x.episodeCount)))).sort((a,b)=>sortBy.value==='name'?a.title.localeCompare(b.title,'zh-CN'):b.updatedAt-a.updatedAt));
function dateLabel(value){return new Date(value*1000).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})}
async function openEpisode(id){pageSection.value='workbench';cacheWorkflow();stashEditor();await action(async()=>{episode.value=await request('/episodes/'+encodeURIComponent(id));tab.value='script';selected.value=null;scene.value='';episodeGrid.value=false;await loadWorkflow();restoreEditor()})}
async function upload(event,folder=false){const picked=[...event.target.files];if(picked.reduce((n,f)=>n+f.size,0)>12*1024*1024){error.value='文件总量超过 12MB';return}if(folder){files.value=await Promise.all(picked.filter(f=>f.name.endsWith('.md')&&!f.webkitRelativePath.includes('/.')).map(async f=>({name:f.webkitRelativePath,content:await f.text()})));source.value='已选择 '+files.value.length+' 份文档'}else if(picked[0]){text.value=await picked[0].text();source.value=picked[0].name}}
const rows=computed(()=>data.value?.series?.episodes||[]),shots=computed(()=>episode.value?.board?.shots||[]),filtered=computed(()=>shots.value.filter(s=>!scene.value||s.scene===scene.value));const total=computed(()=>shots.value.reduce((n,s)=>n+s.sec,0)),avg=computed(()=>shots.value.length?(total.value/shots.value.length).toFixed(2):'0'),closeShare=computed(()=>shots.value.length?Math.round(shots.value.filter(s=>s.close).length/shots.value.length*100):0),scenes=computed(()=>episode.value?.script?.scenes||[]);const prompts=computed(()=>promptTab.value==='image'?(episode.value?.imagePrompts||[]):(episode.value?.videoPrompts||[])),shotPrompt=computed(()=>episode.value?.videoPrompts?.find(p=>p.shot===selected.value?.id));const documentName=computed(()=>({script:'剧本.md',settings:'视觉设定.md',board:'分镜.md',prompts:promptTab.value==='image'?'图片提示词.md':'视频提示词.md'}[tab.value]));
async function edit(name=documentName.value){const path=episode.value?.docs?.[name];if(!path){error.value='这一阶段还没有文档';return}if(drafts.has(draftKey(path))){editor.value=drafts.get(draftKey(path));return}await action(async()=>{editor.value=await request('/document?path='+encodeURIComponent(path));editor.value.label=name;editor.value.path=path})}
async function save(){await action(async()=>{await request('/document',{method:'PUT',body:{path:editor.value.path,content:editor.value.content,expectedVersion:editor.value.version}});drafts.delete(draftKey(editor.value.path));episode.value=await request('/episodes/'+episode.value.id);editor.value=null;data.value=await request();notice.value='';toast('已保存')})}
async function copy(value){try{await navigator.clipboard.writeText(value);notice.value='已复制'}catch{error.value='复制失败，请手动复制原文'}}function pickStage(key){goStep(key==='prompts'?promptTab.value:key)}function scaleClass(s){return s.close?'close':s.scale==='中景'||s.scale==='中近景'?'middle':'wide'}function shotNumber(s){return shots.value.indexOf(s)+1}watch([pageSection,manager,creating,episodeGrid,creation,()=>episode.value?.id,tab,loading],writeLocation,{flush:'post'});onUnmounted(()=>{window.removeEventListener('hashchange',onLocationChange);window.removeEventListener('popstate',onLocationChange);});onMounted(async()=>{window.addEventListener('hashchange',onLocationChange);window.addEventListener('popstate',onLocationChange);await restoreLocation();try{const r=await fetch('/api/agent/models',{headers:{'X-Project-Id':props.projectId}});const d=await r.json();models.value=d.models||d.data?.models||[];const sr=await fetch('/api/agent/skills',{headers:{'X-Project-Id':props.projectId}});const sd=await sr.json();skillOptions.value=(sd.items||sd.data?.items||[]).filter(s=>s.enabled!==false&&s.runtime_status==='available')}catch{}});
return {assetView,assetType,assetEpisode,assetQuery,assetEpisodes,assetList,activeAsset,assetDocument,viewAsset,selectPromptVersion,promptSource,promptRows,promptTable,promptStream,writePromptRows,promptDialog,promptRun,openPromptRun,confirmPromptRun,adoptedBoard,readBoard,shotIsEditing,toggleShotEditor,workflowData,boardVersion,boardDraft,editBoardField,adoptBoard,pageSection,taskSummary,taskChapterCount,taskCover,editingTask,taskMenu,detailTask,taskOperation,renameValue,openTaskMenu,taskCommand,uploadCover,submitTask,runTaskOperation,closeCreation,changeCreationMode,uploadCreation,episodeSearch,newEpisodeDialog,newEpisodeTitle,newEpisodeSource,visibleEpisodes,episodeLabel,addEpisode,skillOptions,editingPane,renderContent,episodeGrid,batchTasks,batchDraft,batchIndex,batchItem,showBatchJson,editBatchDraft,batchImageName,batchImageUrl,previewBatchImage,batchImageDialog,batchImage,batchGroups,batchAssetDialog,batchAssetQuery,batchAssetBusy,batchAssetError,batchAssetTarget,visibleBatchAssets,openBatchAssetPicker,selectBatchAsset,removeBatchImage,taskForm,batchTaskDialog,generationWorkflowId,generationWorkflows,generationRuns,pendingGeneration,terminalGeneration,generationLabel,generationMedia,submitBatchGeneration,runGenerationAction,generationProbe,generationProbeDialog,editBatchTask,saveBatchTask,conversion,models,taskId,saveConversion,convertText,swapConversion,syncConversion,prepareJson,validateParameters,backToEpisodes,groupOpen,toggleGroup,activeGroup,progressPercent,currentTitle,cancelEdit,workflow,currentStep,flatSteps,completedSteps,stepIndex,goStep,moveStep,historyLoading,historyLoaded,projectView,sortBy,statusFilter,projectStatus,manager,creating,history,search,creation,projectTitle,filteredHistory,loadHistory,showManager,openCreation,newCreation,dateLabel,loading,error,data,episode,tab,layout,scene,selected,mode,text,files,source,parameters,stages,refresh,begin,openEpisode,upload,rows,shots,filtered,total,avg,closeShare,scenes,prompts,promptTab,shotPrompt,documentName,edit,save,copy,pickStage,scaleClass,shotNumber,editor,notice};}};
window.ONECLICK_VUE={async mount(host,options){this.unmount();host.textContent='正在打开制作工作区…';try{templatePromise=templatePromise||fetch('/oneclick-vue.html').then(r=>{if(!r.ok)throw Error('组件模板加载失败');return r.text()});const template=await templatePromise;if(!host.isConnected)return;mounted=createApp({...Component,template},options);mounted.mount(host)}catch(e){host.textContent=e.message}},unmount(){if(mounted){mounted.unmount();mounted=null}}};})();
