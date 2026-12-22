import {createRequire} from 'node:module';
import {readFile,writeFile,mkdir} from 'node:fs/promises';
import {dirname,join,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {execFileSync} from 'node:child_process';

const here=dirname(fileURLToPath(import.meta.url)),require=createRequire(import.meta.url);
const report=(stage,progress)=>process.stdout.write(JSON.stringify({stage,progress})+'\n');
function playwright(){try{return require(join(here,'runtime/node_modules/playwright'));}catch{return require(join(process.env.USERPROFILE,'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'));}}
const ENTRY='https://lenkor.lingxing.com/erp/home';
const REPORT='/sales-statistics/report/list',RANK='/bd/bgHomePage/index/ranking';
const CURRENCY={US:'USD',CA:'CAD',UK:'GBP',DE:'EUR',ES:'EUR',FR:'EUR',IT:'EUR'};
const TZ={US:'America/Los_Angeles',CA:'America/Los_Angeles',UK:'Europe/London',DE:'Europe/Berlin',ES:'Europe/Madrid',FR:'Europe/Paris',IT:'Europe/Rome'};
const utcDay=(s,delta=0)=>new Date(Date.parse(s+'T12:00:00Z')+delta*86400000).toISOString().slice(0,10);
function today(site){return new Intl.DateTimeFormat('en-CA',{timeZone:TZ[site],year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());}
function cleanStore(s,site){return String(s||'').trim().toUpperCase().replace(new RegExp('[-_ ]'+site+'$'),'');}
function requestFilter(r){try{return r.request().postDataJSON()||{};}catch{return {};}}
async function responseFor(page,path,condition,action){
  const pause=1800-(Date.now()-(page.__salesQueryAt||0));if(pause>0)await page.waitForTimeout(pause);
  const pending=page.waitForResponse(r=>new URL(r.url()).pathname===path&&condition(requestFilter(r)),{timeout:45000});
  try{page.__salesQueryAt=Date.now();await action();const response=await pending,value=await response.json();if(!response.ok()||value.code!==1)throw Error('领星返回取数失败（'+response.status()+'/'+value.code+'）：'+String(value.msg||value.message||'请检查数据权限').slice(0,160));return {filter:requestFilter(response),value};}
  catch(error){pending.catch(()=>{});if(error.name==='TimeoutError')throw Error('领星未返回当前店铺、ASIN和日期的数据，请重试；原销量保留。');throw error;}
}
export function selectStore(metadata,config){
  const site=config.site||'US',candidates=metadata.sellers.filter(s=>cleanStore(s.seller_simple_name,site)===cleanStore(config.store,site)&&s.currency_code===CURRENCY[site]);
  const hit=config.storeId?candidates.filter(s=>String(s.sid)===String(config.storeId)):candidates;
  if(hit.length!==1)throw Error('领星店铺无法唯一匹配“'+config.store+'”，请确认店铺名称与当前账号权限。');
  const market=metadata.markets.find(m=>m.code===site);if(!market)throw Error('领星没有此站点的数据权限。');
  return {storeId:String(hit[0].sid),sourceStore:hit[0].seller_simple_name,market};
}
async function setReportDates(page,start,end){
  const input=page.getByPlaceholder('开始日期',{exact:true});await input.waitFor({state:'visible'});await input.click();
  const panel=page.locator('.el-picker-panel:visible').filter({has:page.locator('.el-date-range-picker__content')});
  async function move(side,day){
    const box=panel.locator('.el-date-range-picker__content.'+side),target=Number(day.slice(0,4))*12+Number(day.slice(5,7));
    for(let i=0;i<25;i++){
      const match=(await box.locator('.el-date-range-picker__header').innerText()).match(/(\d{4})\s*年\s*(\d+)\s*月/);if(!match)throw Error('领星日期控件格式发生变化。');
      const current=Number(match[1])*12+Number(match[2]);if(current===target)return box;
      await box.locator('button.'+(current>target?'arrow-left.ak-rotate-90':'arrow-right.ak-rotate-270')+':not(.is-disabled)').click();
    }throw Error('领星日期超出允许的选择范围。');
  }
  const left=await move('is-left',start);await left.locator('td.available').filter({hasText:new RegExp('^\\s*'+Number(start.slice(8))+'\\s*$')}).click();
  const side=start.slice(0,7)===end.slice(0,7)?'is-left':'is-right',box=await move(side,end);
  await box.locator('td.available').filter({hasText:new RegExp('^\\s*'+Number(end.slice(8))+'\\s*$')}).click();
  page.__salesQueryAt=Date.now();
  if(await input.inputValue()!==start||await page.getByPlaceholder('结束日期',{exact:true}).inputValue()!==end)throw Error('领星日期区间未选中，本次未写入。');
}
export function historyRows(units,revenue,config,selection){
  const {asin,site,store}=config,sid=selection.storeId,sourceTime=new Date().toISOString();
  const matching=packet=>{
    const f=packet.filter;if(f.groupType!=='asin'||f.filterDateType!=='day'||f.searchField!=='asin'||f.searchValue!==asin)throw Error('领星返回的ASIN或日维度不匹配。');
    const list=packet.value.data?.list||[];
    const hits=list.filter(r=>r.sid?.length===1&&String(r.sid[0])===sid&&r.asin?.some(a=>a.asin===asin&&String(a.sid)===sid));
    if(hits.length!==1)throw Error('领星未返回该店铺/ASIN的唯一日销量，请检查Listing权限。');
    if(hits[0].currency_code!==CURRENCY[site])throw Error('领星销售额币种不匹配。');return hits[0];
  };
  if(units.filter.queryType!=='volume'||revenue.filter.queryType!=='amount')throw Error('须读取销量和销售额，订单量不能作为销量。');
  if(units.filter.startDate!==revenue.filter.startDate||units.filter.endDate!==revenue.filter.endDate)throw Error('销量与销售额日期不一致。');
  const u=matching(units),s=matching(revenue),dates=Object.keys(u.trend_data.main).sort();
  const expectedDays=config.requestedDate?1:90;
  if(dates.length!==expectedDays||dates.some((d,i)=>d!==utcDay(units.filter.startDate,i))||dates.at(-1)!==units.filter.endDate)throw Error(config.requestedDate?'领星未返回所选日期的完整日数据，原有销量保留。':'领星未返回完整90天日数据，原有数据已保留。');
  return dates.map(date=>{if(!s.trend_data.main[date])throw Error('领星缺少 '+date+' 的销售额。');return {asin,site,store,storeId:sid,sourceStore:selection.sourceStore,date,units:u.trend_data.main[date].value,sales:s.trend_data.main[date].value,currency:CURRENCY[site],sourceTime,source:'领星销售统计',isPartial:date>=today(site)};});
}
async function collectHistory(page,config,selection){
  report('打开领星销量统计，筛选店铺和 ASIN',20);
  await page.getByText('统计',{exact:true}).filter({visible:true}).first().click();await page.getByText('销量统计',{exact:true}).filter({visible:true}).first().click();
  await page.waitForURL('**/erp/mreport/salesStat');
  const search=page.locator('.ak-flex-1.search-input > input:not([readonly]):visible');await search.waitFor({state:'visible'});
  page.__salesQueryAt=Date.now();
  await responseFor(page,REPORT,f=>f.searchValue===config.asin,async()=>{await search.fill(config.asin);await search.press('Enter');});
  const end=config.requestedDate||today(config.site),start=config.requestedDate||utcDay(end,-89);await setReportDates(page,start,end);
  report('读取近90天销售额',45);
  const amount=await responseFor(page,REPORT,f=>f.queryType==='amount'&&f.startDate===start&&f.endDate===end&&f.searchValue===config.asin,()=>page.getByText('销售额',{exact:true}).filter({visible:true}).first().click());
  report('读取近90天销量（件数）',65);
  const volume=await responseFor(page,REPORT,f=>f.queryType==='volume'&&f.startDate===start&&f.endDate===end&&f.searchValue===config.asin,()=>page.getByText('销量',{exact:true}).filter({visible:true}).first().click());
  return historyRows(volume,amount,config,selection);
}
export async function selectHomeStore(page,selection){
  let trigger=page.locator('.el-select').filter({has:page.locator('.fake-placeholder')}).filter({hasText:/全部店铺|TOPDON|Topdon/}).filter({visible:true}).first();
  await trigger.click();const popup=page.locator('.el-select-dropdown:visible');
  const exact=popup.locator('li[title="'+selection.sourceStore.replaceAll('"','\\"')+'"]');
  await exact.first().waitFor({state:'visible',timeout:10000});
  if(await exact.count()!==1)throw Error('领星店铺选项无法唯一匹配，请检查店铺权限。');
  // Use the UI's explicit single-store command. Toggling selected entries can
  // hit a reindexed locator and leave the prior task's store selected.
  await exact.hover();await exact.getByRole('button',{name:'仅筛选此项'}).click();
  await popup.waitFor({state:'hidden',timeout:8000});
}
export async function collectDaily(page,config,selection){
  page.on('response',r=>{if(new URL(r.url()).pathname===RANK)page.__lastRankFilter=requestFilter(r);});
  report('按店铺筛选领星首页',30);
  await selectHomeStore(page,selection);
  const rank=page.locator('.home-card-box.rank-fifty');await rank.waitFor({state:'visible'});
  const search=rank.locator('.ak-flex-1.search-input > input:not([readonly])');
  const initial=await responseFor(page,RANK,f=>f.searchValue===config.asin&&f.sids?.length===1&&String(f.sids[0])===selection.storeId,async()=>{await search.fill(config.asin);await search.press('Enter');});
  report('读取首页当日销量和销售额',65);
  // Toggle yesterday then today so a fresh response is guaranteed even if 今日 was already selected.
  const previousDay=utcDay(today(config.site),-1);
  const yesterday=initial.filter.startDate===previousDay&&initial.filter.endDate===previousDay?initial:await responseFor(page,RANK,f=>f.searchValue===config.asin&&f.startDate===f.endDate&&f.startDate===previousDay,()=>rank.locator('label.el-radio-button').filter({hasText:/^昨日$/}).click());
  const packet=await responseFor(page,RANK,f=>f.searchValue===config.asin&&f.startDate===f.endDate&&f.startDate===today(config.site),()=>rank.locator('label.el-radio-button').filter({hasText:/^今日$/}).click());
  return [[yesterday,previousDay],[packet,today(config.site)]].map(([packet,day])=>{
    const f=packet.filter;
    if(f.startDate!==day||f.endDate!==day||f.sids?.length!==1||String(f.sids[0])!==selection.storeId||f.currencyCode!==CURRENCY[config.site])throw Error('领星首页的店铺、日期或币种不匹配，未写入销量。');
    const hits=(packet.value.data?.lists||[]).filter(r=>r.dimensionKey===config.asin);
    if(!hits.length&&packet.value.data?.total===0&&config.salesInitialImported&&String(config.storeId)===selection.storeId){
      return {asin:config.asin,site:config.site,store:config.store,storeId:selection.storeId,sourceStore:selection.sourceStore,date:day,units:0,sales:0,currency:CURRENCY[config.site],sourceTime:new Date().toISOString(),source:'领星首页（已验证Listing，筛选结果无销售）',isPartial:day===today(config.site)};
    }
    if(hits.length!==1||hits[0].priceList?.some(p=>String(p.sid)!==selection.storeId))throw Error('领星首页没有当前店铺/ASIN的明确销量记录，原数据保留。');
    return {asin:config.asin,site:config.site,store:config.store,storeId:selection.storeId,sourceStore:selection.sourceStore,date:day,units:hits[0].volume,sales:hits[0].amount,currency:CURRENCY[config.site],sourceTime:new Date().toISOString(),source:'领星首页',isPartial:day===today(config.site)};
  });
}
export async function ensureLingxingLogin(context,page,{timeout=120000}={}){
  const deadline=Date.now()+timeout,clicked=new WeakMap();let announced=false;
  while(Date.now()<deadline){
    for(const p of context.pages()){
      if(p.isClosed())continue;
      const url=new URL(p.url());
      if(url.origin==='https://lenkor.lingxing.com'&&url.pathname.startsWith('/erp/')){
        const text=await p.locator('body').innerText({timeout:4000}).catch(()=>'');
        if(/首页|销售统计|今日销量|实时销量|销售看板|销量统计|数据看板/.test(text)&&!await p.locator('input[type="password"]:visible').count())return p;
      }
      for(const frame of p.frames())for(const pattern of [/使用已登录(?:的)?(?:账号|帐号)(?:登录)?/,/^\s*钉钉(?:扫码)?登录\s*$/]){
        const node=frame.getByText(pattern).filter({visible:true}).first();
        if(!await node.isVisible().catch(()=>false))continue;
        const history=clicked.get(frame)||new Map(),key=pattern.source;
        if(Date.now()-(history.get(key)||0)<8000)continue;
        history.set(key,Date.now());clicked.set(frame,history);await node.click({timeout:4000}).catch(()=>{});
      }
    }
    if(!announced){report('等待领星登录：请在自动版浏览器窗口完成登录或验证',8);announced=true;}
    await page.waitForTimeout(1200);
  }
  throw Error('领星登录尚未完成，请在自动版浏览器窗口登录后重试；原有销量数据已保留。');
}

export async function inspectLingxing(page){
  await page.waitForFunction(()=>document.body.innerText.length>1500,{timeout:10000}).catch(()=>{});
  return {url:page.url(),title:await page.title(),text:(await page.locator('body').innerText()).slice(0,24000),
    inputs:await page.locator('input:visible').evaluateAll(nodes=>nodes.map(n=>({placeholder:n.placeholder,value:n.type==='password'?'':n.value,role:n.getAttribute('role'),type:n.type,css:n.className,parent:(n.closest('label,.el-input,.el-select,.el-cascader')?.outerHTML||'').slice(0,1000)}))),
    tables:await page.locator('table').evaluateAll(nodes=>nodes.map(n=>({css:n.className,headers:[...n.querySelectorAll('th')].map(x=>x.innerText),rows:[...n.querySelectorAll('tbody tr')].slice(0,3).map(x=>x.innerText.slice(0,1500))}))),
    links:await page.locator('a[href]:visible').evaluateAll(nodes=>nodes.map(n=>({text:(n.innerText||'').trim(),href:n.getAttribute('href')})).filter(n=>n.text).slice(0,100))};
}

async function main(){
  const config=JSON.parse(await readFile(process.argv[2],'utf8'));
  if(!['sales-inspect','sales-login','sales-import','sales-daily'].includes(config.kind))throw Error('领星任务类型无效。');
  if(config.lingxingUrl&&config.lingxingUrl!==ENTRY)throw Error('领星登录入口须为已确认的公司地址。');
  const {chromium}=playwright(),args=[];
  let profile=config.salesBrowserProfile||config.browserProfile||join(config.directory,'LingxingEdgeProfile');
  const last=profile.split(/[\\/]/).at(-1);
  if(last==='Default'||/^Profile \d+$/.test(last)){args.push('--profile-directory='+last);profile=dirname(profile);}
  await mkdir(profile,{recursive:true});await mkdir(dirname(config.output),{recursive:true});
  if(process.platform==='win32'){
    const count=Number(execFileSync('powershell',['-NoProfile','-Command',"@(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($env:TOPDON_PRICE_PROFILE) -and $_.CommandLine.Contains('--user-data-dir') -and $_.CommandLine -notmatch '--type=' }).Count"],{encoding:'utf8',windowsHide:true,env:{...process.env,TOPDON_PRICE_PROFILE:profile}}).trim());
    if(count)throw Error('中台或领星任务正在使用同一浏览器配置，请等待该任务完成后重试。');
  }
  let context;
  try{
    report('按中台方式打开已保存的浏览器配置',3);
    const browser=config.browser||'msedge';
    context=await chromium.launchPersistentContext(profile,{...(browser==='custom'?{executablePath:config.browserExecutable}:{channel:browser}),args,headless:false,acceptDownloads:true,viewport:{width:1440,height:1000},locale:'zh-CN',timeout:30000});
    const page=context.pages()[0]||await context.newPage(),network=[],observed=[];let metadata;
    page.on('response',async r=>{if(new URL(r.url()).pathname==='/api/seller/getCountrySeller')try{const v=await r.json();if(v.code===1&&Array.isArray(v.sellers))metadata=v;}catch{}});
    if(config.kind==='sales-inspect')page.on('response',async response=>{
      const request=response.request(),url=new URL(response.url());
      if(!['xhr','fetch'].includes(request.resourceType()))return;
      observed.push({url:url.origin+url.pathname,status:response.status()});
      if(!/lingxing|lingxingerp/.test(url.hostname)||!/bgHomePage|sellers|CountrySeller|statistics|statistic|report|sales|sale\/|volume/i.test(url.pathname)||/login|auth|token|account|user|message|notification/i.test(url.pathname))return;
      try{const value=await response.json();network.push({url:url.origin+url.pathname,status:response.status(),keys:Object.keys(value||{}),value,...(url.pathname==='/sales-statistics/report/list'?{filter:request.postDataJSON()}: {})});}catch{}
    });
    await page.goto(ENTRY,{waitUntil:'domcontentloaded',timeout:45000});
    await page.waitForTimeout(2500);
    if(config.kind==='sales-inspect'){
      await ensureLingxingLogin(context,page,{timeout:config.loginTimeout||30000});
      await page.waitForTimeout(7000);
      if(config.inspectionStep==='statistics-menu'){await page.getByText('统计',{exact:true}).filter({visible:true}).first().click();await page.waitForTimeout(800);}
      if(['sales-statistics','sales-filter'].includes(config.inspectionStep)){
        await page.getByText('统计',{exact:true}).filter({visible:true}).first().click();await page.getByText('销量统计',{exact:true}).filter({visible:true}).first().click();await page.waitForTimeout(5000);
        if(config.inspectionStep==='sales-filter'){
          await page.locator('.search-input input:visible').fill('B0CTHJW813');await page.locator('.search-input input:visible').press('Enter');await page.waitForTimeout(3000);
          await page.getByText(/^20\d{2}-\d{2}-\d{2}\s*-\s*20\d{2}-\d{2}-\d{2}$/).filter({visible:true}).first().click();await page.waitForTimeout(500);
        }
      }
      if(config.inspectionStep==='store-menu'){await page.getByPlaceholder('全部店铺',{exact:true}).first().click();await page.waitForTimeout(800);}
      const inspection=await inspectLingxing(page);inspection.network=network;inspection.observed=observed;await page.screenshot({path:join(dirname(config.output),'lingxing-inspect.png'),fullPage:false});
      await writeFile(config.output,JSON.stringify({ok:true,inspection},null,2),'utf8');report('已保存领星页面检查结果',100);return;
    }
    const active=await ensureLingxingLogin(context,page,{timeout:config.loginTimeout||120000});
    if(config.kind==='sales-login'){await writeFile(config.output,JSON.stringify({ok:true,loggedIn:true,url:active.url()}),'utf8');report('领星已连接',100);return;}
    for(let i=0;!metadata&&i<60;i++)await active.waitForTimeout(250);
    if(!metadata)throw Error('无法确认领星店铺权限，本次未写入销量。');
    const selection=selectStore(metadata,config);
    const rows=config.kind==='sales-import'||config.requestedDate?await collectHistory(active,config,selection):await collectDaily(active,config,selection);
    await active.screenshot({path:join(dirname(config.output),'lingxing-sales.png'),fullPage:false});
    await writeFile(config.output,JSON.stringify({ok:true,rows,selection:{storeId:selection.storeId,sourceStore:selection.sourceStore},businessDate:today(config.site)}),'utf8');report('销量与销售额已读取，准备保存',95);
  }catch(error){
    if(context){const p=context.pages()[0];if(p)await p.screenshot({path:join(dirname(config.output),'lingxing-failed.png'),fullPage:false}).catch(()=>{});}
    await writeFile(config.output,JSON.stringify({ok:false,error:error.message.split('\n').slice(0,3).join(' '),lastRankFilter:context?.pages()[0]?.__lastRankFilter}),'utf8');process.exitCode=1;
  }finally{if(context)await context.close();}
}
if(process.argv[1]&&resolve(process.argv[1])===fileURLToPath(import.meta.url))main().catch(error=>{console.error(error.message);process.exitCode=1;});
