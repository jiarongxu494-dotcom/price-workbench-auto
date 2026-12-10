"""Validated local daily sales. Quantities are units, never order counts."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import copy
import csv
import io
import math
import re

SITE_INFO={'US':('America/Los_Angeles','USD'),'CA':('America/Los_Angeles','CAD'),'UK':('Europe/London','GBP'),
           'DE':('Europe/Berlin','EUR'),'ES':('Europe/Madrid','EUR'),'FR':('Europe/Paris','EUR'),'IT':('Europe/Rome','EUR')}
ASIN=re.compile(r'^[A-Z0-9]{10}$')


def nonnegative(value,integer=False):
    if value is None or isinstance(value,bool) or str(value).strip() in ('','-','—','--'):return None
    text=re.sub(r'[,$£€¥\s\u200e\u200f\u202a-\u202e\u2066-\u2069]','',str(value))
    text=re.sub(r'^(USD|CAD|GBP|EUR)','',text,flags=re.I)
    try:number=float(text)
    except (ValueError,TypeError):return None
    if not math.isfinite(number) or number<0:return None
    if integer:return int(number) if number.is_integer() else None
    return round(number,2)


def instant(value):
    parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone(timedelta(hours=8)))


def business_today(site,now=None):
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(SITE_INFO[site][0])).date().isoformat()


def normalize_sales(rows,target):
    site=str(target.get('site','US')).upper();asin=str(target['asin']).strip().upper();store=str(target.get('store','')).strip()
    if site not in SITE_INFO or not ASIN.fullmatch(asin) or not store:raise ValueError('销量取数需要明确的店铺、站点和 ASIN。')
    timezone_name,currency=SITE_INFO[site]
    aliases={store,str(target.get('sourceStore') or store).strip()}
    by_sku={}
    for row in rows:
        source_asin=str(row.get('asin','')).strip().upper();source_store=str(row.get('store') or '').strip()
        if source_asin!=asin:continue
        if source_store not in aliases and not (target.get('storeId') and str(row.get('storeId'))==str(target['storeId'])):continue
        if row.get('site',site)!=site:continue
        try:day=date.fromisoformat(str(row['date'])[:10]).isoformat();captured=instant(row.get('sourceTime') or datetime.now(timezone.utc).isoformat())
        except (ValueError,TypeError,KeyError):raise ValueError('销量日期或采集时间格式不正确。') from None
        units=nonnegative(row.get('units'),True);sales=nonnegative(row.get('sales'))
        if row.get('units') not in (None,'','-','—') and units is None:raise ValueError(day+' 的销量须为非负整数，未采用订单量或空值。')
        if row.get('sales') not in (None,'','-','—') and sales is None:raise ValueError(day+' 的销售额格式无效。')
        if units is None and sales is None:continue
        row_currency=str(row.get('currency') or currency).upper()
        if row_currency!=currency:raise ValueError('销售额币种与站点不一致，请使用店铺原币种导出。')
        normalized={'site':site,'store':store,'asin':asin,'date':day,'units':units,'sales':sales,'currency':currency,
                    'sourceTime':captured.isoformat(),'source':str(row.get('source') or '领星导出'),
                    'businessTimezone':timezone_name,'isPartial':bool(row.get('isPartial',day>=business_today(site))),
                    'sourceStore':source_store,'storeId':str(row.get('storeId') or target.get('storeId') or ''),'sku':str(row.get('sku') or '')}
        key=(day,normalized['sku']);previous=by_sku.get(key)
        if previous and instant(previous['sourceTime'])==captured and any(previous[k]!=normalized[k] for k in ('units','sales')):
            raise ValueError(day+' 同一店铺/ASIN/SKU 的销量记录冲突，请核对源表。')
        if not previous or captured>=instant(previous['sourceTime']):by_sku[key]=normalized
    groups=defaultdict(list)
    for row in by_sku.values():groups[row['date']].append(row)
    result=[]
    for day,group in groups.items():
        total=next((r for r in group if not r['sku']),None)
        if total:result.append(total);continue
        merged=copy.deepcopy(max(group,key=lambda r:instant(r['sourceTime'])))
        for field in ('units','sales'):
            merged[field]=round(sum(r[field] for r in group),2) if all(r[field] is not None for r in group) else None
        merged['sku']='';merged['skuCount']=len(group);result.append(merged)
    return sorted(result,key=lambda r:r['date'])


def merge_sales(project,rows):
    result=copy.deepcopy(project);current={}
    for row in result['state'].get('salesDaily',[]):
        current[(row['site'],row['store'],row['asin'],row['date'])]=row
    for row in rows:
        key=(row['site'],row['store'],row['asin'],row['date']);previous=current.get(key)
        if previous and instant(previous['sourceTime'])>instant(row['sourceTime']):continue
        current[key]=copy.deepcopy(row)
    result['state']['salesDaily']=sorted(current.values(),key=lambda r:(r['date'],r['site'],r['store'],r['asin']))
    return result


def validate_sales(rows):
    if not isinstance(rows,list) or len(rows)>300000:raise ValueError('销量数据格式或条数不正确。')
    seen=set()
    for row in rows:
        if not isinstance(row,dict):raise ValueError('销量记录格式不正确。')
        if row.get('site') not in SITE_INFO or not ASIN.fullmatch(str(row.get('asin',''))) or not str(row.get('store','')).strip():raise ValueError('销量记录缺少店铺/站点/ASIN。')
        try:date.fromisoformat(row['date']);instant(row['sourceTime'])
        except (KeyError,ValueError,TypeError):raise ValueError('销量日期或时间无效。') from None
        key=tuple(row.get(k) for k in ('site','store','asin','date'))
        if key in seen:raise ValueError('销量记录存在重复的店铺/ASIN/日期。')
        seen.add(key)
        if row.get('units') is not None and nonnegative(row['units'],True) is None:raise ValueError('销量须为非负整数。')
        if row.get('sales') is not None and nonnegative(row['sales']) is None:raise ValueError('销售额须为非负数。')
        if row.get('currency')!=SITE_INFO[row['site']][1]:raise ValueError('销量币种与站点不一致。')


def report_date(value,start,end):
    if isinstance(value,(date,datetime)):return value.date().isoformat() if isinstance(value,datetime) else value.isoformat()
    text=str(value or '').strip().replace('/','-')
    match=re.search(r'(20\d{2})-?(\d{2})-?(\d{2})',text)
    if match:
        try:return date(*map(int,match.groups())).isoformat()
        except ValueError:return None
    match=re.fullmatch(r'(\d{1,2})-(\d{1,2})',text)
    if match:
        hits=[]
        for year in range(int(start[:4]),int(end[:4])+1):
            try:
                candidate=date(year,*map(int,match.groups())).isoformat()
                if start<=candidate<=end:hits.append(candidate)
            except ValueError:pass
        if len(hits)==1:return hits[0]
    return None


ALIASES={'asin':['asin','子asin'],'store':['店铺','店铺名称','店铺名'],'date':['日期','统计日期','时间'],
         'units':['销量','销售数量','销售数量(件)','销售数量（件）'],'sales':['销售额','销售金额','销售额(usd)','销售额（usd）'],
         'sku':['msku','seller sku'],'site':['站点','国家'],'currency':['币种','货币']}


def parse_sales_reports(files,target,start,end,source_time=None):
    """Read long tables or the separate wide 销量/销售额 sheets. Ignore 订单量."""
    collected={};captured=source_time or datetime.now(timezone.utc).isoformat();saw_orders=False
    for filename in files:
        path=Path(filename)
        if path.suffix.lower() in ('.csv','.tsv','.txt'):
            content=path.read_bytes()
            try:text=content.decode('utf-8-sig')
            except UnicodeDecodeError:text=content.decode('gb18030')
            delimiter='\t' if '\t' in text.splitlines()[0] else ','
            sheets=[('数据',list(csv.reader(io.StringIO(text),delimiter=delimiter)))];book=None
        else:
            from openpyxl import load_workbook
            book=load_workbook(path,read_only=True,data_only=True);sheets=[]
            for sheet in book:
                sheet.reset_dimensions();sheets.append((sheet.title,list(sheet.values)))
        try:
            for title,matrix in sheets:
                if '订单量' in title:saw_orders=True;continue
                header=None;mapping=None;date_columns=[]
                for index,values in enumerate(matrix[:15]):
                    normalized=[str(v or '').strip().lower() for v in values]
                    lookup={k:next((normalized.index(alias) for alias in names if alias in normalized),-1) for k,names in ALIASES.items()}
                    if lookup['asin']>=0:
                        header=index;mapping=lookup
                        date_columns=[(i,report_date(v,start,end)) for i,v in enumerate(values) if report_date(v,start,end)]
                        saw_orders=saw_orders or '订单量' in normalized
                        break
                if header is None:continue
                metric='units' if '销量' in title else 'sales' if '销售额' in title else None
                for cells in matrix[header+1:]:
                    get=lambda k:cells[mapping[k]] if 0<=mapping[k]<len(cells) else None
                    asin=str(get('asin') or '').strip().upper()
                    if asin!=target['asin']:continue
                    store=str(get('store') or (target.get('sourceStore') or target['store'] if target.get('verifiedStoreFilter') else '')).strip()
                    if not store:raise ValueError('销量源表没有店铺列，请使用包含店铺的报表导出。')
                    base={'asin':asin,'store':store,'site':target.get('site','US'),'sourceTime':captured,'source':'领星销售统计导出','sku':str(get('sku') or ''),'currency':get('currency') or SITE_INFO[target.get('site','US')][1]}
                    if mapping['date']>=0:
                        day=report_date(get('date'),start,end)
                        if not day or not start<=day<=end:continue
                        if mapping['units']<0 and mapping['sales']<0:continue
                        item={**base,'date':day,'units':get('units'),'sales':get('sales')}
                        key=(store,asin,day,base['sku']);collected[key]={**collected.get(key,{}),**item}
                    elif metric and date_columns:
                        for column,day in date_columns:
                            if not start<=day<=end or column>=len(cells):continue
                            key=(store,asin,day,base['sku']);item=collected.setdefault(key,{**base,'date':day})
                            item[metric]=cells[column]
        finally:
            if book:book.close()
    result=normalize_sales(list(collected.values()),target)
    if not result:
        if saw_orders:raise ValueError('未找到有效销量/销售额；订单量不作为销量，请导出“销量”和“销售额”。')
        raise ValueError('领星报表中没有当前店铺/ASIN在所选日期内的销量数据。')
    return result
