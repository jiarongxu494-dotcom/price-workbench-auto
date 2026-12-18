import {createRequire} from 'node:module';
import {readFile,writeFile,mkdir,access} from 'node:fs/promises';
import {join,dirname,resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {execFileSync} from 'node:child_process';
import {ensureErpLogin} from './login_helpers.mjs';

const here=dirname(fileURLToPath(import.meta.url));
const require=createRequire(import.meta.url);
function playwright(){try{return require(join(here,'runtime/node_modules/playwright'));}catch{return require(join(process.env.USERPROFILE,'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright'));}}
const report=(stage,progress,extra={})=>process.stdout.write(JSON.stringify({stage,progress,...extra})+'\n');
const exact=(page,text)=>page.getByText(text,{exact:true}).filter({visible:true}).first();
export async function waitIfPaused(config){
  if(!config.pauseControl)return;
  let paused=false;
  try{await access(config.pauseControl);paused=true;}catch{}
  if(!paused)return;
  report('已暂停，等待继续',30,{paused:true});
  while(true){try{await access(config.pauseControl);}catch{report('继续执行',31);return;}await new Promise(r=>setTimeout(r,500));}
}
export function dollars(value){const match=String(value||'').replaceAll(',','').match(/(?:US\s*\$|USD\s*|\$)\s*(\d+(?:\.\d{1,2})?)/i);return match?Number(match[1]):null;}
export function couponValue(text,offer){
  const raw=String(text||'').replace(/\s+/g,' ').trim();
  if(!raw)return{price:offer,status:'none',raw};
  if(/subscribe|first order|prime members|with prime|buy\s+\d|up to|maximum|eligible items|select items|personalized|business price/i.test(raw))return{price:offer,status:'unconfirmed',raw};
  const rates=[...new Set([...raw.matchAll(/(\d+(?:\.\d+)?)\s*%/g)].map(m=>Number(m[1])))];
  const amounts=[...new Set([...raw.matchAll(/\$\s*([\d,]+(?:\.\d{1,2})?)/g)].map(m=>Number(m[1].replaceAll(',',''))))];
  if(rates.length+amounts.length!==1)return{price:offer,status:'unconfirmed',raw};
  const discount=rates.length?offer*rates[0]/100:amounts[0];
  if(discount<=0||discount>=offer)return{price:offer,status:'unconfirmed',raw};
  return{price:Math.round((offer-discount)*100)/100,status:'public_coupon',raw};
}
// Read only rendered offer information. textContent on coupon containers includes
// scripts/styles and hidden success messages, which can invalidate a public coupon.
export function readOfferDom(){
  const visible=e=>!!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden'&&getComputedStyle(e).display!=='none';
  const rendered=e=>(typeof e.innerText==='string'?e.innerText:'').replace(/\s+/g,' ').trim();
  const texts=selectors=>[...new Set(selectors.flatMap(s=>[...document.querySelectorAll(s)].filter(visible).map(rendered)).filter(Boolean))];
  const text=selectors=>texts(selectors)[0]||'';
  const price=selectors=>{for(const selector of selectors)for(const e of document.querySelectorAll(selector))if(visible(e)){const value=(e.textContent||'').replace(/\s+/g,' ').trim();if(value)return value;}return '';};
  const attr=(s,k)=>document.querySelector(s)?.getAttribute(k)||'';
  const couponParts=texts(['#couponFeature','#coupon_feature_div','#couponBadgeRegularVpc','#couponText','#couponLabelText','[id^="couponText"]','[id^="couponLabelText"]']).filter(t=>/coupon|优惠券/i.test(t));
  const promoParts=texts(['#promoPriceBlockMessage_feature_div','#promotions_feature_div','#redeemPromotion_feature_div','#apex_desktop [id*="promoMessage"]']);
  const labelledCoupons=promoParts.filter(t=>/coupon|优惠券/i.test(t));
  // The green "Save 21% at checkout" badge is CODE, even outside promoMessage.
  // Read visible, short labels only; never scan full page text or hidden scripts.
  const checkoutLabels=[...document.querySelectorAll('#apex_desktop span,#apex_desktop label,#apex_desktop a,#centerCol span,#centerCol label,#centerCol a')]
    .filter(visible).map(rendered).filter(t=>/^Save\s+(?:\d+(?:\.\d+)?\s*%|\$[\d,.]+)\s+at\s+checkout(?:\s+Terms)?$/i.test(t));
  const badgeParts=texts(['#dealBadge_feature_div','#dealBadgeSupportingText','#apex_desktop .dealBadge','#corePriceDisplay_desktop_feature_div .dealBadge']);
  const primeSelectors=['#primeExclusivePricing_feature_div','#primePrice_feature_div','#primeExclusivePrice','#priceToPayPrime_feature_div','#apex_desktop .primeExclusivePrice'];
  const priceRoots=[...new Set([...primeSelectors,'#corePrice_feature_div','#corePriceDisplay_desktop_feature_div','#corePrice_desktop'].flatMap(s=>[...document.querySelectorAll(s)]))].filter(visible);
  const primeIcon=priceRoots.some(root=>[...root.querySelectorAll('.a-icon-prime,img[alt*="Prime"],img[alt*="prime"],[aria-label*="Prime"],[aria-label*="prime"]')].some(visible));
  // A generic crossed-out Was/Typical price is not evidence of a List Price.
  const referenceRoots=texts(['#corePrice_feature_div','#corePriceDisplay_desktop_feature_div','#corePrice_desktop','#apex_desktop .basisPrice']);
  const crossed=[...new Set(['#corePrice_feature_div','#corePriceDisplay_desktop_feature_div','#corePrice_desktop','#apex_desktop .basisPrice'].flatMap(s=>[...document.querySelectorAll(s+' .a-text-price,'+s+' [data-a-strike="true"]')]))].filter(visible);
  let listPriceDisplay={status:referenceRoots.length?'missing':'unconfirmed',text:'',amountText:'',label:'List Price'};
  for(const node of crossed){
    let context=node;
    for(let level=0;context&&level<4;level++,context=context.parentElement){
      const label=rendered(context);
      if(!/\blist\s*price\b|\bwas\s*:|\btypical\s*price\b|\bRRP\b|\bMSRP\b/i.test(label))continue;
      if(/\blist\s*price\b/i.test(label)){
        const amountText=(node.querySelector('.a-offscreen')?.textContent||node.textContent||'').replace(/\s+/g,' ').trim();
        if(/\d/.test(amountText))listPriceDisplay={status:'present',text:label.slice(0,500),amountText,label:'List Price'};
      }
      break;
    }
    if(listPriceDisplay.status==='present')break;
  }
  // Read the Buy Box seller, never Ships from, the brand or other sellers.
  const sellerLink=['#merchantInfoFeature_feature_div #sellerProfileTriggerId','#tabular-buybox #sellerProfileTriggerId','#buybox #sellerProfileTriggerId','#sellerProfileTriggerId'].map(s=>[...document.querySelectorAll(s)].find(visible)).find(Boolean);
  let sellerName=sellerLink?rendered(sellerLink):'',sellerSource=sellerName?'Sold by link':'';
  if(!sellerName){
    for(const row of document.querySelectorAll('#tabular-buybox .tabular-buybox-container > .a-row,#tabular-buybox .tabular-buybox-text[tabular-attribute-name],#merchantInfoFeature_feature_div .offer-display-feature-text')){
      if(!visible(row))continue;
      const name=row.getAttribute('tabular-attribute-name')||row.getAttribute('offer-display-feature-name')||'',value=rendered(row);
      if(/^sold\s*by$/i.test(name)){sellerName=value.replace(/^sold\s*by\s*/i,'').trim();sellerSource='Sold by row';break;}
      if(/^sold\s*by\s+/i.test(value)){sellerName=value.replace(/^sold\s*by\s*/i,'').trim();sellerSource='Sold by row';break;}
    }
  }
  if(!sellerName){const old=text(['#merchant-info']),match=old.match(/(?:sold by|ships from and sold by)\s+(.+?)(?=\s+(?:and\s+fulfilled|returns|customer service)|\.\s*(?:for|learn|read)|$)/i);if(match){sellerName=match[1].replace(/\.$/,'').trim();sellerSource='Sold by message';}}
  let sellerId='';try{sellerId=new URL(sellerLink?.href||location.href,location.href).searchParams.get('seller')||new URL(sellerLink?.href||location.href,location.href).searchParams.get('me')||'';}catch{}
  return {actualAsin:attr('input#ASIN','value')||location.pathname.match(/\/(?:dp|gp\/product)\/([A-Z0-9]{10})/)?.[1],
    offer:price(['#corePrice_feature_div .priceToPay .a-offscreen','#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen','#corePrice_desktop .priceToPay .a-offscreen','#apex_desktop .priceToPay .a-offscreen','#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price) .a-offscreen','#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen','#corePrice_desktop .a-price:not(.a-text-price) .a-offscreen','#apex_desktop .a-price:not(.a-text-price) .a-offscreen','#price_inside_buybox','#priceblock_dealprice','#priceblock_ourprice']),
    strike:price(['#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen','#corePrice_feature_div .a-text-price .a-offscreen','#corePrice_desktop .a-text-price .a-offscreen','#apex_desktop .basisPrice .a-offscreen']),
    couponText:[...new Set([...couponParts,...labelledCoupons])].join(' '),
    codeText:[...new Set([...promoParts.filter(t=>/save|code|checkout|促销码|优惠码/i.test(t)&&!/coupon/i.test(t)),...checkoutLabels])].join(' '),
    badge:badgeParts.join(' '),
    countdownText:texts(['#dealExpiryTime','#dealCountdownTimer','#dealTimer','#lightningDealCountdown','[id*="dealCountdown"]','#lightningDeal_feature_div']).join(' '),
    primeText:texts([...primeSelectors,'#corePrice_feature_div [id*="primeExclusive"]','#corePriceDisplay_desktop_feature_div [id*="primeExclusive"]']).join(' '),primeIcon,
    primeOffer:price(primeSelectors.map(s=>s+' .a-price .a-offscreen')),
    delivery:text(['#glow-ingress-line2']),title:text(['#productTitle']),
    ranksText:[...document.querySelectorAll('#detailBulletsWrapper_feature_div li,#productDetails_detailBullets_sections1 tr,#productDetails_techSpec_section_2 tr')].filter(e=>/Best Sellers Rank/i.test(e.innerText||'')).map(rendered).join('\n'),
    merchant:sellerName,sellerObservation:{status:sellerName?'observed':'unconfirmed',name:sellerName,sellerId,source:sellerSource},listPriceDisplay,url:location.href};
}
export function resolvePromotion(raw,{referenceListPrice=null}={}){
  const strike=dollars(raw.strike),badge=String(raw.badge||''),prime=String(raw.primeText||''),codeText=String(raw.codeText||'').trim();
  const countdown=String(raw.countdownText||'');
  const isLd=/lightning|闪电|秒杀/i.test(badge)||(/\d+\s*:\s*\d+|ends?\s+in|剩余|倒计时/i.test(countdown));
  const isPed=raw.primeIcon===true||/prime|会员专享|会员独享/i.test(prime)||/prime.*exclusive|exclusive.*prime|prime deal|with prime/i.test(badge);
  const primeOffer=dollars(raw.primeOffer),offer=isPed&&primeOffer>0?primeOffer:dollars(raw.offer);
  if(!(offer>0))throw Error('未找到可确认的推荐报价，本次未用空值覆盖。');
  const coupon=couponValue(raw.couponText,offer);
  const isDeal=/\bdeal\b|特价|限时优惠/i.test(badge);
  const hasCoupon=!!String(raw.couponText||'').trim();
  const hasCode=/\bsave\b|\bcode\b|checkout|促销码|优惠码/i.test(codeText);
  const code=hasCode?couponValue(codeText,offer):{price:offer,status:'none',raw:''};
  const primary=isLd?'LD':isPed?'PED':isDeal?'BD':null;
  const detectedActivities=[...(primary?[primary]:[]),...(hasCoupon?['COUPON']:[]),...(hasCode?['CODE']:[])];
  const warnings=[];let price=offer,type=primary||'平销',priceBasis='页面推荐报价（未确认实际订单成交）';
  if(hasCoupon){
    if(coupon.status==='public_coupon'){price=coupon.price;priceBasis=`推荐报价 ${offer.toFixed(2)} − Coupon ${(offer-price).toFixed(2)}（估算到手价）`;}
    else warnings.push('Coupon有门槛或金额不明确，未直接扣减，请核对优惠条件');
    if(!primary)type='COUPON';
  }
  if(hasCode){
    if(!hasCoupon&&code.status==='public_coupon'){price=code.price;priceBasis=`推荐报价 ${offer.toFixed(2)} − CODE ${(offer-price).toFixed(2)}（结账优惠估算）`;}
    else if(!hasCoupon)warnings.push('CODE存在件数、商品范围或其他条件，未按单件直接扣减');
    else warnings.push('同时发现Coupon与CODE，叠加条件待核对，未重复扣减');
    if(!primary&&!hasCoupon)type='CODE';
  }
  if(isPed){priceBasis+=(priceBasis.includes('Prime')?'':'；Prime会员专享条件');}
  if(!detectedActivities.length&&strike>offer)type='直降';
  const reference=Number(referenceListPrice),matches=Number.isFinite(reference)&&reference>0&&Math.abs(offer-reference)<0.005;
  if(hasCoupon&&(primary||!matches&&(strike>offer+.005||reference>offer+.005)))warnings.push('折扣价叠加Coupon，请核对优惠叠加');
  if(hasCode&&(primary||!matches&&(strike>offer+.005||reference>offer+.005)))warnings.push('折扣价叠加CODE，请核对优惠叠加');
  if(!primary&&matches){
    if(hasCoupon)type='刷参考价 · 挂 Coupon';
    else if(hasCode)type='刷参考价 · 挂 CODE';
    else type='刷参考价';
  }
  const listPrice=raw.listPriceDisplay?.status==='present'?dollars(raw.listPriceDisplay.amountText):null;
  return {list:strike>0?strike:offer,listPrice,offerPrice:offer,price,eventPrice:detectedActivities.length?price:null,
    listPriceDisplay:raw.listPriceDisplay?{...raw.listPriceDisplay,value:dollars(raw.listPriceDisplay.amountText)}:{status:'unconfirmed',value:null},
    sellerObservation:raw.sellerObservation||{status:raw.merchant?'observed':'unconfirmed',name:String(raw.merchant||''),sellerId:''},
    referenceMaintenance:!primary&&matches,
    type,event:type==='平销'?'':type,coupon,code,detectedActivities,
    activityEvidence:{badge,couponText:String(raw.couponText||''),codeText,countdownText:countdown,primeText:prime,primeIcon:raw.primeIcon===true,referenceListPrice:reference>0?reference:null},
    activityWarnings:warnings,priceBasis,needsReview:warnings.length>0,activityNeedsReview:warnings.length>0,captureRuleVersion:'2026.12.15-code-health-r1'};
}
export function verification(url,text){return /\/ap\/(signin|register)|\/signin/i.test(url)?'页面需要登录':/validatecaptcha|\/checkpoint\//i.test(url)||/enter the characters|type the characters|not a robot|robot check|check the box to continue|I am human/i.test(text)?'页面需要人工验证':null;}

async function login(context,page,erpUrl){
  const deadline=Date.now()+120000,clicked=new WeakMap();
  while(Date.now()<deadline){
    for(const p of context.pages()){
      if(p.isClosed())continue;
      if(new URL(p.url()).origin===new URL(erpUrl).origin&&await exact(p,'市场分析').isVisible().catch(()=>false)){report('中台已登录',15);return p;}
      for(const frame of p.frames())for(const pattern of [/使用已登录(?:的)?(?:账号|帐号)(?:登录)?/,/^\s*立即登录\s*$/,/^\s*钉钉(?:扫码)?登录\s*$/]){
        const node=frame.getByText(pattern).filter({visible:true}).first();
        if(!await node.isVisible().catch(()=>false))continue;
        const key=pattern.source,history=clicked.get(frame)||new Map();if(Date.now()-(history.get(key)||0)<8000)continue;
        history.set(key,Date.now());clicked.set(frame,history);await node.click({timeout:4000}).catch(()=>{});
      }
    }
    report('等待中台登录：请保持钉钉在线；如需扫码，请在自动版 Edge 窗口完成',8);
    await page.waitForTimeout(1200);
  }
  throw Error('中台登录未完成。已检查钉钉并尝试快捷登录；请点击“登录中台”完成扫码后重试。');
}

async function reportFrame(page){
  for(let attempt=0;attempt<30;attempt++){
    for(const frame of page.frames())if(await frame.getByPlaceholder(/asin/i).filter({visible:true}).first().isVisible().catch(()=>false))return frame;
    await page.waitForTimeout(500);
  }
  throw Error('未找到价格数据报表筛选区。请检查中台权限或页面是否更新。');
}
export function reportQueryMatches(payload,asin,site,start,end){
  return payload?.asin===asin&&Array.isArray(payload.site)&&payload.site.length===1&&payload.site[0]===site&&
    payload.crawlTime0===start+' 00:00:00'&&payload.crawlTime1===end+' 23:59:59';
}
export async function selectReportDates(frame,start,end){
  if(![start,end].every(d=>/^\d{4}-\d{2}-\d{2}$/.test(d)&&new Date(d+'T00:00:00Z').toISOString().slice(0,10)===d)||start>end)throw Error('中台查询日期无效。');
  const range=frame.locator('.el-date-editor--daterange:visible,.el-date-editor--datetimerange:visible').first();
  const begin=range.locator('input').nth(0),finish=range.locator('input').nth(1);
  await begin.click();
  const panel=frame.locator('.el-date-range-picker:visible').first();
  await panel.waitFor({state:'visible',timeout:10000});
  async function choose(day){
    const target=Number(day.slice(0,4))*12+Number(day.slice(5,7))-1;
    for(let step=0;step<240;step++){
      const sides=[panel.locator('.el-date-range-picker__content.is-left'),panel.locator('.el-date-range-picker__content.is-right')];
      const months=[];
      for(const side of sides){
        const label=await side.locator('.el-date-range-picker__header').innerText();
        const match=label.match(/(\d{4})\s*年\s*(\d{1,2})\s*月/);
        if(!match)throw Error('中台日历月份格式已变化，未提交查询。');
        months.push(Number(match[1])*12+Number(match[2])-1);
      }
      const index=months.indexOf(target);
      if(index>=0){
        const cell=sides[index].locator('td.available:not(.prev-month):not(.next-month):not(.disabled)').filter({hasText:new RegExp('^\\s*'+Number(day.slice(8,10))+'\\s*$')});
        if(await cell.count()!==1)throw Error('中台日期 '+day+' 不可选择，未提交查询。');
        await cell.click();return;
      }
      const button=target<months[0]?sides[0].locator('button.el-icon-arrow-left'):sides[1].locator('button.el-icon-arrow-right');
      await button.click();
    }
    throw Error('中台日历未能定位到 '+day+'，未提交查询。');
  }
  // Click both date cells so Element UI applies its configured full-day defaultTime.
  // Filling text inputs loses the end-of-day time and queries midnight only.
  await choose(start);await choose(end);
  await panel.waitFor({state:'hidden',timeout:10000});
  if(!(await begin.inputValue()).startsWith(start)||!(await finish.inputValue()).startsWith(end))throw Error('中台日历选择未生效，已停止导出。');
}
export async function queryReport(page,frame,{asin,site,start,end}){
  const pending=page.waitForResponse(response=>{
    const request=response.request();
    return request.method()==='POST'&&new URL(response.url()).pathname==='/lenkor-sms/amazon/price/report/page';
  },{timeout:60000});
  const [response]=await Promise.all([pending,frame.getByRole('button',{name:'查询',exact:true}).filter({visible:true}).first().click()]);
  const payload=response.request().postDataJSON();
  if(!reportQueryMatches(payload,asin,site,start,end))throw Error('中台实际查询的 ASIN、站点或日期不符，已停止导出。');
  if(!response.ok())throw Error('中台价格查询失败：HTTP '+response.status());
  const body=await response.json();
  if(body.success!==true||!Number.isInteger(body.data?.total)||body.data.total<0)throw Error('中台价格查询未返回可确认的记录数量，未判定为无数据。');
  await frame.locator('.el-loading-mask:visible').first().waitFor({state:'hidden',timeout:60000});
  if(body.data.total>0)await frame.locator('.el-table__body-wrapper .el-table__row:visible').first().waitFor({state:'visible',timeout:15000});
  else await frame.locator('.el-table__empty-text:visible').first().waitFor({state:'visible',timeout:15000});
  return {start,end,asin,site,total:body.data.total,from:payload.crawlTime0,to:payload.crawlTime1};
}
async function exportPrices(context,config){
  await waitIfPaused(config);
  if(process.platform==='win32'){
    const running=execFileSync('tasklist',['/FI','IMAGENAME eq DingTalk.exe','/NH'],{encoding:'utf8',windowsHide:true});
    if(!/DingTalk\.exe/i.test(running))throw Error('未检测到钉钉在线，请先打开并登录钉钉，再导入中台价格表。');
  }
  report('检查钉钉与中台登录',4);
  const page=context.pages()[0]||await context.newPage();
  const erpUrl=config.loginUrl||'https://erp.topdon.com.cn/erp/#/wel/index';
  await page.goto(erpUrl,{waitUntil:'domcontentloaded',timeout:45000});
  const active=await ensureErpLogin(context,page,erpUrl,{timeout:120000,log:message=>report(message,10)});
  await waitIfPaused(config);
  if(config.kind==='login'){report('中台登录完成',100);return{loggedIn:true};}
  await exact(active,'市场分析').click({timeout:12000});
  if(!await exact(active,'价格数据报表').isVisible().catch(()=>false))await exact(active,'Amazon').click({timeout:10000});
  await exact(active,'价格数据报表').click({timeout:15000});
  const frame=await reportFrame(active);
  if(config.kind==='inspect')return{inputs:await frame.locator('input:visible').evaluateAll(nodes=>nodes.map(n=>({placeholder:n.placeholder,value:n.value,outer:n.outerHTML.slice(0,400)}))),text:(await frame.locator('body').innerText()).slice(0,8000)};
  const asinInput=frame.getByPlaceholder(/asin/i).filter({visible:true}).first();await asinInput.fill(config.asin);
  const siteBox=frame.locator('.el-select:visible').first();
  const tags=await siteBox.locator('.el-tag__content,.el-select__tags-text').allTextContents();
  if(tags.length!==1||tags[0].trim()!=='US'){
    for(let i=0;i<20;i++){const close=siteBox.locator('.el-tag__close').first();if(!await close.isVisible().catch(()=>false))break;await close.click();}
    await siteBox.click();await frame.locator('.el-select-dropdown:visible').getByText('US',{exact:true}).click();await asinInput.click();
  }
  await mkdir(config.downloadDir,{recursive:true});
  const files=[],queries=[],queryEvidence=[];
  for(let i=0;i<config.ranges.length;i++){
    await waitIfPaused(config);
    const [start,end]=config.ranges[i];report(`下载第${i+1}/${config.ranges.length}段：${start} 至 ${end}`,20+i*23);
    await selectReportDates(frame,start,end);
    await asinInput.click();
    await waitIfPaused(config);
    const query=await queryReport(active,frame,{asin:config.asin,site:config.site,start,end});queries.push(query);
    await waitIfPaused(config);
    if(query.total===0){
      const file=`erp-range-${String(i+1).padStart(3,'0')}.png`;
      await active.screenshot({path:join(dirname(config.output),file),fullPage:false});
      queryEvidence.push({...query,file});files.push(null);continue;
    }
    const button=frame.getByRole('button',{name:'导出',exact:true}).filter({visible:true}).first();
    const [download]=await Promise.all([active.waitForEvent('download',{timeout:180000}),button.click()]);
    const suggested=download.suggestedFilename();if(!/\.xlsx$/i.test(suggested))throw Error('中台导出未返回 XLSX 文件，请手动检查报表。');
    const filename=join(config.downloadDir,`中台价格_${config.asin}_${start}_${end}_${Date.now()}.xlsx`);
    await download.saveAs(filename);files.push(filename);
    await waitIfPaused(config);
  }
  await waitIfPaused(config);report('合并去重并生成取数预览',94);return{files,queries,queryEvidence};
}

export async function setRegion(page,postalCode){
  const delivery=()=>page.locator('#glow-ingress-line2').innerText({timeout:3000}).catch(()=>'');
  if((await delivery()).includes(postalCode))return;
  let reason='',submitted=false;
  for(let attempt=0;attempt<18;attempt++){
    try{
      await enterStore(page);
      if((await delivery()).includes(postalCode))return;
      const body=await page.locator('body').innerText({timeout:3000});
      const problem=verification(page.url(),body);if(problem)throw Error(problem);
      const zip=page.locator('#GLUXZipUpdateInput').filter({visible:true}).first();
      if(await zip.isVisible().catch(()=>false)){
        await zip.fill(postalCode,{timeout:3000});
        await page.locator('#GLUXZipUpdate').filter({visible:true}).first().click({timeout:3000});
        submitted=true;await page.waitForTimeout(600);continue;
      }
      if(submitted){await page.waitForTimeout(600);if(attempt<12)continue;}
      const change=page.getByText('Change Address',{exact:true}).filter({visible:true}).first();
      if(await change.isVisible().catch(()=>false))await change.click({force:true,timeout:3000});
      else{
        const dismiss=page.getByText('Dismiss',{exact:true}).filter({visible:true}).first();
        if(await dismiss.isVisible().catch(()=>false))await dismiss.click({force:true,timeout:3000});
        await page.locator('#nav-global-location-popover-link').click({force:true,timeout:3000});
      }
      await page.waitForTimeout(500);
    }catch(error){reason=error.message.split('\n')[0];console.error(error.message);if(/需要登录|需要人工验证/.test(reason))throw error;await page.waitForTimeout(400);}
  }
  throw Error(`未能确认美国收货邮编${postalCode}，本次不采用前台价格。${/需要/.test(reason)?reason:''}`);
}
export async function enterStore(page){
  let clicked=0;
  for(let attempt=0;attempt<8;attempt++){
    const body=await page.locator('body').innerText({timeout:10000});
    if(verification(page.url(),body)||await page.locator('#captchacharacters,input[name="cvf_captcha_input"]').count())return clicked;
    const name=/^\s*(Continue|Continue shopping|Click to continue shopping|Go to Amazon|Done|继续|继续购物|完成)\s*$/i;
    const button=page.getByRole('button',{name}).filter({visible:true}).first();
    const link=page.getByRole('link',{name}).filter({visible:true}).first();
    const target=await button.isVisible().catch(()=>false)?button:await link.isVisible().catch(()=>false)?link:null;
    if(!target)return clicked;
    report('点击 Continue / Done 继续进入',28);
    try{await target.click({timeout:2500});clicked++;}catch(error){console.error('普通确认按钮已变化，重新定位：'+error.message.split('\n')[0]);}
    await page.waitForLoadState('domcontentloaded',{timeout:4000}).catch(()=>{});await page.waitForTimeout(450);
  }
  return clicked;
}
async function capturePrice(context,config){
  const page=context.pages()[0]||await context.newPage();
  const url=`https://www.amazon.com/dp/${config.asin}?th=1&psc=1&currency=USD`;
  report('打开 Amazon 商品详情页',15);await page.goto(url,{waitUntil:'domcontentloaded',timeout:45000});
  await enterStore(page);
  let body=await page.locator('body').innerText({timeout:10000}),problem=verification(page.url(),body.slice(0,15000));
  if(problem){
    report(problem+'：请在自动版Edge商品页手动完成，等待最多90秒',20);
    const deadline=Date.now()+90000;
    while(problem&&Date.now()<deadline){await page.waitForTimeout(1500);body=await page.locator('body').innerText({timeout:5000});problem=verification(page.url(),body.slice(0,15000));}
    if(problem)throw Error(problem+'未完成；本次未覆盖价格，请立即抓取后在打开的商品页完成验证。');
  }
  report('核对美国收货地区',32);await setRegion(page,config.postalCode);
  await page.goto(url,{waitUntil:'domcontentloaded',timeout:45000});
  await enterStore(page);
  body=await page.locator('body').innerText({timeout:10000});problem=verification(page.url(),body.slice(0,15000));if(problem)throw Error(problem+'；本次未覆盖价格。');
  await page.locator('#productTitle').filter({visible:true}).first().waitFor({state:'visible',timeout:20000});report('读取推荐报价、活动和排名',65);
  let raw=await page.evaluate(readOfferDom);
  // Offer widgets hydrate after the title; allow a short, bounded settling period.
  let previous='';for(let attempt=0;attempt<4;attempt++){
    const signature=JSON.stringify([raw.offer,raw.primeOffer,raw.primeIcon,raw.couponText,raw.codeText,raw.badge,raw.primeText,raw.countdownText]);
    if(attempt>0&&signature===previous)break;
    previous=signature;await page.waitForTimeout(700);raw=await page.evaluate(readOfferDom);
  }
  if(raw.actualAsin!==config.asin)throw Error('页面 ASIN 与任务不一致，未采用价格。');
  if(!raw.delivery.includes(config.postalCode))throw Error('美国收货地区未确认，未采用价格。');
  const offer=dollars(raw.offer);if(!(offer>0)){await writeFile(join(dirname(config.output),'price-evidence.json'),JSON.stringify(raw,null,2),'utf8');throw Error('未找到可确认的推荐报价，本次未用空值覆盖。');}
  const promotion=resolvePromotion(raw,config);
  const instant=new Date(),day=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(instant);
  const businessDate=new Intl.DateTimeFormat('en-CA',{timeZone:'America/Los_Angeles',year:'numeric',month:'2-digit',day:'2-digit'}).format(instant);
  const observation={asin:config.asin,date:day,businessDate,sourceTime:instant.toISOString(),sourceTimezone:'UTC',site:'US',currency:'USD',source:'Amazon前台',
    ...promotion,raw,
    ranks:[...raw.ranksText.matchAll(/#\s*([\d,]+)\s+in\s+([^\n#(]+)/g)].map(m=>({rank:Number(m[1].replaceAll(',','')),name:m[2].trim()}))};
  await page.screenshot({path:join(dirname(config.output),'amazon.png'),fullPage:false});report('核对完成，保存抓取证据',95);return{observation};
}
async function main(){
  const config=JSON.parse(await readFile(process.argv[2],'utf8'));
  if(!/^[A-Z0-9]{10}$/.test(config.asin)||config.site!=='US'||!['capture','import','login','inspect'].includes(config.kind))throw Error('抓取目标或站点无效。');
  const {chromium}=playwright(),isErp=config.kind!=='capture';
  let profile=join(config.directory,isErp?'ErpEdgeProfile':'AmazonEdgeProfile');
  const args=[];
  if(isErp&&config.browserProfile){
    profile=config.browserProfile;
    const last=profile.split(/[\\/]/).at(-1);
    if(last==='Default'||/^Profile \d+$/.test(last)){args.push('--profile-directory='+last);profile=dirname(profile);}
  }
  await mkdir(profile,{recursive:true});
  let context;
  try{
    const browser=isErp?(config.browser||'msedge'):'msedge';
    if(isErp&&config.browserProfile&&process.platform==='win32'){
      const deadline=Date.now()+90000;
      while(true){
        const count=Number(execFileSync('powershell',['-NoProfile','-Command',"@(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR Name='chrome.exe'\" | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($env:TOPDON_PRICE_PROFILE) -and $_.CommandLine.Contains('--user-data-dir') }).Count"],{encoding:'utf8',windowsHide:true,env:{...process.env,TOPDON_PRICE_PROFILE:profile}}).trim());
        if(!count)break;
        if(Date.now()>deadline)throw Error('中台浏览器正在被流量同步或其他任务占用，等待90秒后仍未释放，请稍后重试。没有关闭或改动现有浏览器。');
        report('流量同步正在使用中台登录，等待浏览器释放后继续',3);await new Promise(resolve=>setTimeout(resolve,3000));
      }
    }
    try{
      context=await chromium.launchPersistentContext(profile,{...(browser==='custom'?{executablePath:config.browserExecutable}:{channel:browser}),args,headless:false,acceptDownloads:true,viewport:{width:1440,height:960},locale:isErp?'zh-CN':'en-US',timeout:30000});
    }catch(error){
      if(isErp&&config.browserProfile)throw Error('无法复用所选浏览器配置。可能正被已打开的浏览器占用，或浏览器不允许自动化该配置。请关闭该浏览器后重试，或清空配置目录使用自动版专用窗口登录一次；程序没有关闭你的浏览器。');
      throw error;
    }
    const output=isErp?await exportPrices(context,config):await capturePrice(context,config);
    await writeFile(config.output,JSON.stringify({ok:true,...output},null,2),'utf8');
  }catch(error){
    if(context){const page=context.pages()[0];if(page)await page.screenshot({path:join(dirname(config.output),'failed.png'),fullPage:false}).catch(()=>{});}
    await writeFile(config.output,JSON.stringify({ok:false,error:error.message.split('\n').slice(0,3).join(' ')},null,2),'utf8');process.exitCode=1;
  }finally{if(context)await context.close();}
}
if(process.argv[1]&&resolve(process.argv[1])===fileURLToPath(import.meta.url))main().catch(error=>{console.error(error.message);process.exitCode=1;});
