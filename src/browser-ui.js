// Ordinary editing stays in the webpage. Only automation opens the helper setup.
toolGuide.remove();
if(localBrand&&!LOCAL_FROZEN)localBrand.textContent='网页工作台';
const webLocalSync=localSync;
localSync=function(){
  webLocalSync();
  if(LOCAL_FROZEN)return;
  $('pw-local-location').textContent=priceBrowserLocation().databasePath;
  if(!localError&&!localSaving)$('pw-local-status').textContent=maintenance&&localChanged()?'有修改待保存':'已保存到网页';
  $('pw-local-detail').textContent=localError?'未保存：'+localError:localWarning||('当前浏览器自动保存'+(localLastSaved?' · '+timeLabel(localLastSaved):''));
  localBar.querySelector('[data-local="edit"]').disabled=!localConnected;
  const reload=localBar.querySelector('[data-local="reload"]');reload.textContent='重新读取网页数据';reload.hidden=!localError;
  localStoragePanel.querySelector('.pw-local-storage-note').textContent='同一浏览器、同一网址保存；清除网站数据会删除记录，重要数据请导出备份。';
  $('pw-storage-description').textContent='价格数据保存在当前浏览器，编辑和手动上传无需安装组件。关闭后重新打开同一网址可恢复；换浏览器或电脑时，请导出并导入业务备份。';
  if(!localError&&localWarning){localStoragePanel.dataset.saveState=localChanged()?'pending':'saved';$('pw-local-status').classList.remove('pw-warn');}
};
localStoragePanel.querySelector('.pw-local-location>summary').textContent='保存位置';
localStoragePanel.querySelector('.pw-local-backup-actions').insertAdjacentHTML('beforeend','<button type="button" data-web="legacy-import">导入旧版电脑数据</button>');
localEmpty.querySelector('p').textContent='点击“开始编辑”手动上传价格。网页自动保存，无需安装软件。';
const webBackups=localBackups;
localBackups=async function(){await webBackups();const note=$('pw-local-backups').querySelector('p');if(note)note.textContent='备份保存在当前浏览器。清除网站数据前，请先导出业务备份文件。';};
if(!LOCAL_FROZEN)root.insertAdjacentHTML('beforeend','<dialog id="pw-auto-setup" class="pw-upgrade-dialog" aria-label="启用中台导入与自动抓价" hidden></dialog>');
const WEB_HELPER_URL='https://github.com/jiarongxu494-dotcom/price-workbench-auto/releases/download/auto-v2026.12.04-r4/Start.exe';
let webAutoConnecting=false,webAutoDeadline=0,webAutoTimer=null,webAutoOriginal=openAutoDialog;
function webUseBrowser(){priceStorage.mode='browser';localRevision=priceStorage.browserRevision;localSync();}
function webSetup(message='正在检测自动组件…'){
  showX('pw-auto-setup',`<div class="pw-detail-head"><h2>中台导入 / 自动抓价</h2><button class="pw-button" data-web="close-auto">关闭</button></div><p>此功能需要本机自动组件。开始编辑、手动上传和网页保存可直接使用。</p><p id="pw-web-auto-status" class="pw-small" role="status">${escapeHtml(message)}</p><div class="pw-row pw-wrap"><a class="pw-button pw-primary" data-web="download-helper" href="${WEB_HELPER_URL}" download="Start.exe">下载自动组件</a><a class="pw-button" data-web="start-helper" href="topdon-price://open">启动已有组件</a><button class="pw-button" data-web="retry-auto">已启动，重新检测</button></div><p class="pw-small">Windows 10/11：下载后双击 Start.exe，再返回此页面。组件启动成功后自动连接；无法启动时仍可继续手动使用网页。</p>`);
}
function webProjectCount(project){return (project?.state?.baseRows?.length||0)+(project?.state?.added?.length||0);}
async function webConnectAuto(choice){
  if(webAutoConnecting)return;webAutoConnecting=true;
  try{
    if(maintenance){await localWriteProject();if(localChanged())await localWriteProject();}
    const result=await priceConnectNative(localEnvelope(),choice);
    if(result.needsChoice){
      clearInterval(webAutoTimer);
      showX('pw-auto-setup',`<div class="pw-detail-head"><h2>选择本次自动功能使用的数据</h2><button class="pw-button" data-web="close-auto">取消</button></div><p>网页与旧版电脑数据不同。选择后会先备份两边的数据。</p><div class="pw-row pw-wrap"><button class="pw-button pw-primary" data-web="choose-browser">使用网页数据（${webProjectCount(result.browserProject)} 条）</button><button class="pw-button" data-web="choose-native">读取电脑数据（${webProjectCount(result.nativeProject)} 条）</button></div><p class="pw-small">自动抓价任务和抓取历史保留在电脑数据库；网页仍保留备份。</p>`);return;
    }
    const editing=maintenance,page=state.page;await localReload(true);state.page=page;maintenance=editing;if(editing)localEditCheckpoint();renderAll();
    clearInterval(webAutoTimer);closeX('pw-auto-setup');await webAutoOriginal();
  }catch(error){
    if(error.nativeUnavailable)webUseBrowser();
    const message=$('pw-web-auto-status');if(message)message.textContent=error.message;else webSetup(error.message);
  }finally{webAutoConnecting=false;}
}
openAutoDialog=async function(){
  if(LOCAL_FROZEN)return;
  if(priceStorage.mode==='desktop'){
    try{return await webAutoOriginal();}catch(error){if(!error.nativeUnavailable)throw error;webUseBrowser();}
  }
  webSetup();await webConnectAuto();
};
autoSaveBeforeRun=async function(){
  if(!maintenance)throw Error('请先点击“开始编辑”，再导入或新增任务。');
  if(priceStorage.mode!=='desktop')throw Error('请在“中台导入 / 自动抓价”中连接自动组件；手动上传和编辑可继续使用。');
  if(localError)throw Error('当前项目有未保存修改，请先处理保存提示。');
  await localWriteProject();if(localChanged())await localWriteProject();
  if(priceStorage.mode!=='desktop')throw Error('自动组件已离线，修改已保存到网页。重新启动组件后再执行自动任务。');
};
window.addEventListener('click',async event=>{
  const button=event.target.closest('[data-web]');if(!button||!root.contains(button))return;
  const action=button.dataset.web;
  if(['download-helper','start-helper'].includes(action)){
    webAutoDeadline=Date.now()+180000;clearInterval(webAutoTimer);webAutoTimer=setInterval(()=>{if(!$('pw-auto-setup').open||Date.now()>webAutoDeadline){clearInterval(webAutoTimer);return;}webConnectAuto();},2000);return;
  }
  event.preventDefault();event.stopImmediatePropagation();
  if(action==='close-auto'){clearInterval(webAutoTimer);closeX('pw-auto-setup');return;}
  if(action==='retry-auto')return webConnectAuto();
  if(action==='choose-browser'||action==='choose-native')return webConnectAuto(action==='choose-browser'?'browser':'native');
  if(action==='legacy-import'){
    try{
      const loaded=await nativeRequest('load',{},2000);
      if(!loaded.project){alertMessage('旧版电脑数据库暂无项目，可直接手动上传或导入业务备份。');return;}
      if(!confirm('将导入旧版电脑中的 '+webProjectCount(loaded.project)+' 条记录。当前网页数据会先备份，是否继续？'))return;
      if(maintenance)await localWriteProject();
      await priceBrowserBackup('导入旧版电脑数据前备份');
      await priceBrowserSave(loaded.project,priceStorage.browserRevision,'legacy-'+crypto.randomUUID());
      webUseBrowser();await priceRememberSync(loaded.project);await localReload(true);alertMessage('旧版数据已导入网页，后续可直接编辑和手动上传。');
    }catch(error){alertMessage(error.nativeUnavailable?'未找到运行中的旧版组件。可在旧版导出业务备份，再通过“导入业务备份”恢复；也可直接手动上传。':error.message);}
  }
},true);
window.addEventListener('focus',()=>{if($('pw-auto-setup')?.open&&Date.now()<webAutoDeadline)webConnectAuto();});
if(!LOCAL_FROZEN&&new URLSearchParams(location.search).get('auto')==='1')setTimeout(()=>openAutoDialog().catch(autoError),0);
localSync();
