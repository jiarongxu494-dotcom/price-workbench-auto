// Browser storage is available before application bootstrap. Native automation is opt-in.
const PRICE_BROWSER_DB='topdon-price-workbench-browser-v1';
const priceSpace=LOCAL_PAYLOAD.demo?'demo':'main';
const priceStorage={mode:'browser',browserRevision:0,seedFingerprint:'',sync:null};
const priceNativeBase=['127.0.0.1','localhost'].includes(location.hostname)?location.origin:'http://127.0.0.1:8770';
let priceBrowserDatabase;
function priceFingerprint(project){
  if(!project)return '';
  const copy=structuredClone(project);delete copy.savedAt;
  for(const key of ['page','month','start','end','status','view','pageIndex','scenario','editRules','density','anchor','anchorAuto','trialOverrides','activeAsin','selectedAsins','activityFilter','trialOverridesByAsin','compareAsins','comparePreset','compareStart','compareEnd','compareStatus','compareMode','rangePreset','scheduleTab','plannerMode'])delete copy.state?.[key];
  function sorted(value){return Array.isArray(value)?value.map(sorted):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(key=>[key,sorted(value[key])])):value;}
  return JSON.stringify(sorted(copy));
}
function priceValidate(project){
  if(project?.format!=='price-local-project'||project.version!==1)throw Error('项目格式不正确。');
  validateWorkspace(project.state);
  if(JSON.stringify(project).length>10*1024*1024)throw Error('项目超过10MB，请先导出备份。');
}
function priceOpenBrowserDatabase(){
  if(!priceBrowserDatabase)priceBrowserDatabase=new Promise((resolve,reject)=>{
    if(!globalThis.indexedDB){reject(Error('当前浏览器不允许保存网页数据，请使用普通浏览窗口。'));return;}
    const request=indexedDB.open(PRICE_BROWSER_DB,1);
    request.onupgradeneeded=()=>{for(const store of ['workspace','backups','requests','meta'])request.result.createObjectStore(store);};
    request.onsuccess=()=>{request.result.onversionchange=()=>request.result.close();resolve(request.result);};
    request.onerror=()=>reject(Error('无法打开网页数据库：'+(request.error?.message||'请允许此网站保存数据。')));
    request.onblocked=()=>reject(Error('另一个旧页面正在使用数据库，请关闭旧页面后刷新。'));
  });
  return priceBrowserDatabase;
}
async function priceTransaction(mode,work){
  const db=await priceOpenBrowserDatabase();
  return new Promise((resolve,reject)=>{
    const tx=db.transaction(['workspace','backups','requests','meta'],mode),stores=Object.fromEntries(['workspace','backups','requests','meta'].map(name=>[name,tx.objectStore(name)]));
    let result,error;
    const fail=value=>{error=value;try{tx.abort();}catch{};};
    tx.oncomplete=()=>resolve(result);tx.onabort=()=>reject(error||tx.error||Error('网页数据未保存。'));tx.onerror=()=>{error=error||tx.error;};
    try{work(stores,value=>{result=value;},fail);}catch(value){fail(value);}
  });
}
const priceBrowserLocation=()=>({databasePath:'当前浏览器 · '+location.host+' · 网页数据库',backupPath:'当前浏览器 · 自动备份',warning:''});
async function priceBrowserLoad(){
  const record=await priceTransaction('readonly',(stores,done)=>{const request=stores.workspace.get(priceSpace);request.onsuccess=()=>done(request.result||{revision:0,project:null,savedAt:null});});
  priceStorage.browserRevision=record.revision;
  return {...record,...priceBrowserLocation()};
}
async function priceBrowserSave(project,expectedRevision,requestId,{seed=false}={}){
  priceValidate(project);
  const result=await priceTransaction('readwrite',(stores,done,fail)=>{
    const previous=stores.requests.get(priceSpace+'|'+requestId);
    previous.onsuccess=()=>{
      if(previous.result){done(previous.result);return;}
      const read=stores.workspace.get(priceSpace);
      read.onsuccess=()=>{
        const record=read.result||{revision:0};
        if(record.revision!==expectedRevision){fail(Object.assign(Error('另一页面已保存更新。本页修改仍在，请先导出业务备份，再重新读取网页数据。'),{conflict:true}));return;}
        const savedAt=new Date().toISOString(),next={revision:record.revision+1,savedAt,project:{...structuredClone(project),savedAt},seedFingerprint:record.seedFingerprint||(seed?priceFingerprint(project):priceStorage.seedFingerprint)};
        stores.workspace.put(next,priceSpace);
        const value={revision:next.revision,savedAt,...priceBrowserLocation()};stores.requests.put(value,priceSpace+'|'+requestId);done(value);
        const day=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date()),name=priceSpace+'|daily-'+day;
        const daily=stores.backups.get(name);daily.onsuccess=()=>{if(!daily.result)stores.backups.put({name:'每日备份 '+day,savedAt,project:next.project,space:priceSpace},name);};
        const all=stores.backups.getAllKeys();all.onsuccess=()=>{const old=all.result.filter(key=>key.startsWith(priceSpace+'|daily-')).sort();for(const key of old.slice(0,Math.max(0,old.length-45)))stores.backups.delete(key);};
      };
    };
  });
  priceStorage.browserRevision=result.revision;
  return result;
}
async function priceBrowserBackup(kind='手动备份'){
  return priceTransaction('readwrite',(stores,done)=>{const read=stores.workspace.get(priceSpace);read.onsuccess=()=>{
    if(!read.result?.project){done({backup:null,...priceBrowserLocation()});return;}
    const savedAt=new Date().toISOString(),key=priceSpace+'|manual-'+savedAt+'-'+crypto.randomUUID();
    stores.backups.put({name:kind,savedAt,project:read.result.project,space:priceSpace},key);done({backup:{name:key,savedAt},...priceBrowserLocation()});
  };});
}
async function priceBrowserRoute(route,data={}){
  if(route==='load'){
    let loaded=await priceBrowserLoad();
    if(!loaded.project){
      const project={format:'price-local-project',version:1,state:structuredClone(LOCAL_PAYLOAD.state),proposals:structuredClone(LOCAL_PAYLOAD.proposals||[]),proposalAsin:LOCAL_PAYLOAD.proposalAsin,plannerDrafts:structuredClone(LOCAL_PAYLOAD.plannerDrafts||{})};
      try{await priceBrowserSave(project,0,'initialize-browser-workspace',{seed:true});}catch(error){if(!error.conflict)throw error;}
      loaded=await priceBrowserLoad();
    }
    priceStorage.seedFingerprint=loaded.seedFingerprint||'';
    priceStorage.sync=await priceTransaction('readonly',(stores,done)=>{const read=stores.meta.get(priceSpace+'|native-sync');read.onsuccess=()=>done(read.result||null);});
    return loaded;
  }
  if(route==='save')return priceBrowserSave(data.project,data.expectedRevision,data.requestId);
  if(route==='backup')return priceBrowserBackup();
  if(route==='backups')return priceTransaction('readonly',(stores,done)=>{const read=stores.backups.openCursor();const items=[];read.onsuccess=()=>{const cursor=read.result;if(!cursor){done({items:items.sort((a,b)=>b.savedAt.localeCompare(a.savedAt)),...priceBrowserLocation()});return;}if(cursor.value.space===priceSpace)items.push({name:cursor.key,savedAt:cursor.value.savedAt});cursor.continue();};});
  if(route==='restore'){
    const backup=await priceTransaction('readonly',(stores,done)=>{const read=stores.backups.get(data.name);read.onsuccess=()=>done(read.result);});
    if(!backup||backup.space!==priceSpace)throw Error('找不到这份网页备份。');
    await priceBrowserBackup('恢复前备份');
    return priceBrowserSave(backup.project,data.expectedRevision,'restore-'+crypto.randomUUID());
  }
  throw Error('网页保存操作不存在。');
}
async function nativeRequest(route,data={},timeout=15000){
  if(LOCAL_FROZEN)throw Error('分享网页不连接自动组件。');
  let response;
  try{response=await fetch(priceNativeBase+'/api/'+route,{method:'POST',headers:{'Content-Type':'application/json','X-Price-Client':'price-desktop-workbench'},body:JSON.stringify({...data,space:priceSpace}),signal:AbortSignal.timeout(route==='auto/register'?60000:timeout)});}
  catch{throw Object.assign(Error('自动组件未启动；网页编辑、手动上传和保存仍可使用。'),{nativeUnavailable:true});}
  let result;try{result=await response.json();}catch{throw Object.assign(Error('自动组件未能响应；网页可继续使用。'),{nativeUnavailable:true});}
  if(!response.ok||!result.ok)throw Object.assign(Error(result.message||'自动组件操作失败。'),{conflict:result.conflict});
  return result.result;
}
async function priceRememberSync(project){
  const record={fingerprint:priceFingerprint(project),savedAt:new Date().toISOString()};
  await priceTransaction('readwrite',(stores,done)=>{stores.meta.put(record,priceSpace+'|native-sync');done(record);});priceStorage.sync=record;
}
async function priceMirror(project){
  if(!project)return;
  await priceBrowserSave(project,priceStorage.browserRevision,'mirror-'+crypto.randomUUID());
  await priceRememberSync(project);
}
async function desktopRequest(route,data={}){
  if(LOCAL_FROZEN)throw Error('分享网页的数据源固定。');
  if(route.startsWith('auto/'))return nativeRequest(route,data);
  if(priceStorage.mode==='browser')return priceBrowserRoute(route,data);
  // Browser backups are always available, including after an automation session.
  if(route==='restore'){priceStorage.mode='browser';return priceBrowserRoute(route,{...data,expectedRevision:priceStorage.browserRevision});}
  if(['backup','backups'].includes(route))return priceBrowserRoute(route,data);
  try{
    if(route==='save'){
      const browserRevision=await priceTransaction('readonly',(stores,done)=>{const read=stores.workspace.get(priceSpace);read.onsuccess=()=>done(read.result?.revision||0);});
      if(browserRevision!==priceStorage.browserRevision)throw Object.assign(Error('另一页面已保存更新，请先导出本页备份，再重新读取网页数据。'),{conflict:true});
    }
    const result=await nativeRequest(route,data);
    if(route==='load')await priceMirror(result.project);
    if(route==='save')await priceMirror({...data.project,savedAt:result.savedAt});
    return {...result,databasePath:priceBrowserLocation().databasePath,backupPath:priceBrowserLocation().backupPath};
  }catch(error){
    if(!error.nativeUnavailable)throw error;
    priceStorage.mode='browser';
    const result=await priceBrowserRoute(route,route==='save'?{...data,expectedRevision:priceStorage.browserRevision}:data);
    return {...result,warning:'自动组件已离线，当前数据已保存到网页；手动上传和编辑可继续使用。'};
  }
}
function priceNativeChoice(browserProject,nativeProject){
  if(!nativeProject)return 'browser';
  const browser=priceFingerprint(browserProject),native=priceFingerprint(nativeProject),last=priceStorage.sync?.fingerprint;
  if(browser===native)return 'same';
  if(browser===priceStorage.seedFingerprint||browser===last)return 'native';
  if(native===priceStorage.seedFingerprint||native===last)return 'browser';
  return 'choose';
}
async function priceConnectNative(project,choice){
  const loaded=await nativeRequest('load',{},2000),proposed=priceNativeChoice(project,loaded.project);
  if(proposed==='choose'&&!choice)return {needsChoice:true,browserProject:project,nativeProject:loaded.project};
  const selected=choice||proposed;
  await priceBrowserBackup('连接自动组件前备份');
  if(selected==='browser'){
    await nativeRequest('backup');
    await nativeRequest('save',{project,expectedRevision:loaded.revision,requestId:crypto.randomUUID()});
  }
  const fresh=await nativeRequest('load');
  await priceMirror(fresh.project);
  priceStorage.mode='desktop';
  return {connected:true};
}
