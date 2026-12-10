#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SH Sentiment 40/52 周五更新器（Python 3.10+）
首次安装:
    python -m pip install -U pandas numpy matplotlib xlrd exchange-calendars tzdata
周五沪港均收盘（北京时间16:10）后:
    python update_sh_sentiment.py
离线重画或核对历史:
    python update_sh_sentiment.py --offline
    python update_sh_sentiment.py --as-of 2026-11-06 --out ./replay

数据: 历史逐股净上涨家数、历史上证综指成分，附2007年以来预热底表；
增量使用中证指数官网名单/每日成分数、新浪成分变动和免费日K线；
沪港股指为本地交易时段的收市价。脚本末尾是内置数据的压缩文本。
输出同目录 SH_Sentiment_4052.csv、SH_Sentiment_4052.png（总图）和 SH_Sentiment_4052_3Y.png（近三年放大图）。
"""
import numpy as np
import pandas as pd
from pathlib import Path


"""Verified incremental SHCOMP-member breadth. Wire refresh_breadth(start,end,cache)
into the chart runner. Requires pandas and xlrd. Internet endpoints are public.
"""
import io
import json
import html
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import pandas as pd

_BREADTH_CSI='https://www.csindex.com.cn/csindex-home/perf/index-perf'
_BREADTH_LIST='https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/cons/000001cons.xls'
_BREADTH_K='https://push2his.eastmoney.com/api/qt/stock/kline/get'
_BREADTH_SINA='https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpXiangGuan/stockid/sh{}.phtml'

def _breadth_read(url,params=None):
    if params:url+='?'+urllib.parse.urlencode(params)
    headers={'User-Agent':'Mozilla/5.0','Accept':'*/*'}
    if 'query.sse.com.cn' in url:headers['Referer']='https://www.sse.com.cn/'
    req=urllib.request.Request(url,headers=headers)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req,timeout=25) as rs:
                return rs.read()
        except (OSError,TimeoutError):
            if attempt==3:raise
            time.sleep(2**attempt)

def _breadth_store(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        tmp.write_bytes(data);tmp.replace(path)
    finally:tmp.unlink(missing_ok=True)

def _breadth_facts(start,end):
    v=json.loads(_breadth_read(_BREADTH_CSI,dict(indexCode='000001',startDate=start.strftime('%Y%m%d'),endDate=end.strftime('%Y%m%d'))))
    if str(v.get('code'))!='200':raise RuntimeError('CSI daily index statistics unavailable')
    r={pd.Timestamp(k['tradeDate']):int(k['consNumber']) for k in v['data'] if float(k.get('tradingVol') or 0)>0 and k.get('consNumber')}
    warm=start-pd.Timedelta(days=35)
    try:
        k=json.loads(_breadth_read(_BREADTH_K,dict(secid='1.000001',klt=101,fqt=0,beg=warm.strftime('%Y%m%d'),end=end.strftime('%Y%m%d'),fields1='f1,f2,f3',fields2='f51,f56')))
        stock=k.get('data') or {}
        if k.get('rc')!=0 or stock.get('code')!='000001' or not stock.get('klines'):
            raise RuntimeError('Unable to confirm the SHCOMP trading calendar')
        ks={pd.Timestamp(v.split(',')[0]) for v in stock['klines'] if float(v.split(',')[1])>0 and start<=pd.Timestamp(v.split(',')[0])<=end}
    except (OSError, ValueError, KeyError, RuntimeError):
        tape = _breadth_tencent('000001.SH', start, end, index=True)
        ks = {pd.Timestamp(day) for day in tape}
        if ks != set(r):
            raise RuntimeError("CSI and backup exchange calendars disagree")
    if ks-set(r):raise RuntimeError(f'Missing official member count on traded date(s): {sorted(ks-set(r))}')
    if any(start<=day<=end and day.weekday()<5 for day in set(r)-ks):
        # CSI can repeat the previous session at the interval's start on a
        # weekday holiday. Require two actual exchange-quote series to agree.
        verified=_breadth_tencent('000001.SH',start,end,index=True)
        if {pd.Timestamp(d) for d in verified}!=ks:
            raise RuntimeError('SHCOMP calendars disagree across quote vendors')
    return pd.Series({d:r[d] for d in ks},dtype=int).sort_index()

def _breadth_tencent(code,start,end,index=False):
    symbol='sh'+code[:6]; adjustment='hfq' if code.startswith('900') else 'qfq'
    cursor=start-pd.Timedelta(days=190)
    tape={}
    while cursor<=end:
        stop=min(end,cursor+pd.Timedelta(days=650))
        param=f'{symbol},day,{cursor:%Y-%m-%d},{stop:%Y-%m-%d},640,{adjustment}'
        r=json.loads(_breadth_read('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',{'param':param}))
        if r.get('code')!=0 or not isinstance(r.get('data'),dict) or symbol not in r['data']:
            raise ValueError('Unidentified secondary quote response for '+symbol)
        data=r['data'][symbol]
        lines=data.get(adjustment+'day') or data.get('day') or []
        for line in lines:
            if float(line[5])>0:tape[line[0]]=float(line[2])
        cursor=stop+pd.Timedelta(days=1)
    if not tape:raise ValueError('No identifiable secondary quote history for '+symbol)
    previous=None;votes={}
    for day,price in sorted(tape.items()):
        if str(start.date())<=day<=str(end.date()) and (previous is not None or index):
            votes[day]=0 if index else int(price>previous)-int(price<previous)
        previous=price
    return votes

def _breadth_issuer(code):
    page=_breadth_read(_BREADTH_SINA.format(code[:6])).decode('gb18030','replace')
    if '相关资料' not in page:raise RuntimeError('Unrecognized membership page '+code)
    spans=[]
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>',page,re.S|re.I):
        cells=[html.unescape(re.sub('<[^>]*>','',s)).strip() for s in re.findall(r'<div[^>]*>(.*?)</div>',row,re.S)]
        if len(cells)==4 and cells[1]=='000001' and re.fullmatch(r'\d{4}-\d\d-\d\d',cells[2]):
            spans.append([code,cells[2],cells[3] or None])
    return spans

def _breadth_listed_during(freeze):
    names=set()
    for status in ('2,4,5,7,8','3'):
        params={'sqlId':'COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L','isPagination':'true','STOCK_TYPE':'1,2,8',
                'COMPANY_STATUS':status,'type':'inParams','pageHelp.pageSize':10000,'pageHelp.pageNo':1}
        r=json.loads(_breadth_read('https://query.sse.com.cn/commonQuery.do',params))
        if len(r['result'])!=int(r['pageHelp']['total']):raise ValueError('Truncated Shanghai exchange directory')
        for v in r['result']:
            date=str(v.get('DELIST_DATE',''))
            if status=='3' and re.fullmatch(r'\d{8}',date) and date<=freeze.strftime('%Y%m%d'):continue
            for key in ('A_STOCK_CODE','B_STOCK_CODE','COMPANY_CODE'):
                s=str(v.get(key,''))
                if re.fullmatch(r'(?:60\d{4}|68[89]\d{3}|900\d{3})',s):names.add(s+'.SH')
    return names

def _breadth_recent_entries(freeze):
    changes=[];n=1
    while True:
        url='https://money.finance.sina.com.cn/corp/view/vII_NewestComponent.php'
        page=_breadth_read(url,{'page':n,'indexid':'000001'}).decode('gb18030','replace')
        dates=[]
        for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>',page,re.S|re.I):
            cells=[html.unescape(re.sub('<[^>]*>','',s)).strip() for s in re.findall(r'<div[^>]*>(.*?)</div>',row,re.S)]
            if len(cells)==3 and re.fullmatch(r'\d{6}',cells[0]) and re.fullmatch(r'\d{4}-\d\d-\d\d',cells[2]):
                t=pd.Timestamp(cells[2]);dates.append(t)
                if t>freeze:changes.append((cells[0]+'.SH',t,True))
        if not dates:raise ValueError('Unrecognized SHCOMP current-component archive')
        # Source lists latest inclusions first; the last page has no next link.
        if min(dates)<=freeze or f'page={n+1}&indexid=000001' not in page:break
        n+=1
    return changes

def _breadth_spans(cache,start,end):
    # Local snapshots contain historical effective dates in quote-code space.
    # Adaptive updates only replace changed names, cross-validated against the
    # official list and CSI daily counts before publishing any signals.
    seed=cache/'member_spells_seed.csv'
    seed_meta=cache/'member_seed_date.txt'
    if not seed.exists() or not seed_meta.exists():
        raise FileNotFoundError('Missing member_spells_seed.csv and/or member_seed_date.txt in '+str(cache))
    freeze=pd.Timestamp(seed_meta.read_text().strip())
    spans=pd.read_csv(seed,dtype=str,keep_default_na=False)
    spans['start']=pd.to_datetime(spans['start']);spans['end']=pd.to_datetime(spans['end'])
    if end<=freeze:return spans
    # Advance from the most recent saved official identity reconciliation.
    state=cache/'member_states'
    for f in sorted(state.glob('????????.csv'),reverse=True):
        d=pd.Timestamp(f.stem)
        if d>freeze:
            spans=pd.read_csv(f,parse_dates=['start','end'])
            if end<=d:return spans
            freeze=d
            break
    latest=pd.read_excel(io.BytesIO(_breadth_read(_BREADTH_LIST)),engine='xlrd',dtype=str)
    dates=pd.to_datetime(latest.iloc[:,0].astype(str),format='%Y%m%d')
    if dates.nunique()!=1 or not len(dates):raise ValueError('Unrecognized official member file')
    asof=dates.iloc[0];today=set(latest.iloc[:,4].astype(str).str.zfill(6)+'.SH')
    through=max(asof,end)
    held=lambda f,t:set(f.loc[(f.start<=t)&(f.end.isna()|(f.end>t)),'code'])
    previous=held(spans,freeze)
    # Sequential official snapshots retain even a stock that enters then exits
    # during a multi-week gap when intermediate snapshots were already cached.
    snapdir=cache/'member_snapshots';snapdir.mkdir(parents=True,exist_ok=True)
    snap=snapdir/(asof.strftime('%Y%m%d')+'.json')
    _breadth_store(snap,json.dumps(sorted(today)).encode('ascii'))
    seen=set();previously=previous
    for f in sorted(snapdir.glob('????????.json')):
        t=pd.Timestamp(f.stem)
        if freeze<t<=asof:
            these=set(json.loads(f.read_bytes()));seen.update(previously^these);previously=these
    # Across an unsampled stretch, audit every exchange-traded issuer's
    # effective-date history, including already-delisted names. This captures
    # a security added and removed between two snapshots whenever recorded.
    anchors=[freeze]+sorted(pd.Timestamp(p.stem) for p in snapdir.glob('????????.json') if freeze<pd.Timestamp(p.stem)<=asof)
    gap=any((y-x).days>14 for x,y in zip(anchors,anchors[1:]))
    if asof<end or gap:seen.update(_breadth_listed_during(freeze)|today|previous)
    entries=_breadth_recent_entries(freeze)
    seen.update(code for code,t,inc in entries if t<=through)
    events=set(entries)
    if seen:
        archive=cache/'issuer_history'/through.strftime('%Y%m%d')
        def lookup(code):
            p=archive/(code+'.json')
            if p.exists():return json.loads(p.read_bytes())
            rows=_breadth_issuer(code)
            _breadth_store(p,json.dumps(rows).encode('ascii'))
            return rows
        with ThreadPoolExecutor(max_workers=8) as ex:
            for records in ex.map(lookup,sorted(seen)):
                for code,a,b in records:
                    if a:events.add((code,pd.Timestamp(a),True))
                    if b:events.add((code,pd.Timestamp(b),False))
    # Preserve exactly the authenticated pre-freeze quote-code mapping, even
    # when an issuer has no old-code history on the public vendor web page.
    old=spans.loc[spans.start<=freeze].copy()
    old.loc[old.end>freeze,'end']=pd.NaT
    rows=old.to_dict('records')
    active={r['code']:i for i,r in enumerate(rows) if pd.isna(r['end'])}
    for code,t,include in sorted(events,key=lambda e:(e[1],e[2],e[0])):
        if not freeze<t<=through:continue
        if include and code not in active:
            active[code]=len(rows);rows.append({'code':code,'start':t,'end':pd.NaT})
        elif not include and code in active:rows[active.pop(code)]['end']=t
    spans=pd.DataFrame(rows)
    for check in anchors[1:]:
        if freeze<check<=asof:
            names=set(json.loads((snapdir/(check.strftime('%Y%m%d')+'.json')).read_bytes()))
            if held(spans,check)!=names:raise RuntimeError(f'Member identities disagree on snapshot {check.date()}')
    if gap or asof<end:
        audit=_breadth_facts(freeze+pd.Timedelta(days=1),through)
        for d,n in audit.items():
            if len(held(spans,d))!=n:
                raise RuntimeError(f'Public event history and CSI constituents disagree on {d.date()}; latest official list {asof.date()}')
    if asof>freeze:
        # Persist only through a reconciled official list, never tentative later days.
        verified=spans.loc[spans.start<=asof].copy()
        verified.loc[verified.end>asof,'end']=pd.NaT
        _breadth_store(state/(asof.strftime('%Y%m%d')+'.csv'),verified.to_csv(index=False).encode('utf-8'))
    return spans

def _breadth_kline(code,start,end,cache):
    # A: f60 on the corporate-action-comparable (fqt=1) quotation, verified
    # on overlapping vendor reference closes. fqt=0 mishandles ex-dividend dates.
    # B: compare consecutive positive-volume adjusted closes, with full warm-up.
    is_b=code.startswith('900')
    beg='19900101' if is_b else (start-pd.Timedelta(days=40)).strftime('%Y%m%d')
    endstr=end.strftime('%Y%m%d');vote_cache=cache/'quote_votes_v2'/f'{start:%Y%m%d}_{endstr}'/(code[:6]+'.json')
    if vote_cache.exists():return json.loads(vote_cache.read_bytes())
    # A completed per-security file may cover several weekly requests.
    # The provider response was validated before the atomic rename.
    lo,hi=start.strftime('%Y%m%d'),end.strftime('%Y%m%d')
    for folder in sorted(vote_cache.parent.parent.glob('????????_????????')):
        left,right=folder.name.split('_')
        stored=folder/vote_cache.name
        if left<=lo and right>=hi and stored.is_file():
            rows=json.loads(stored.read_bytes())
            return {d:v for d,v in rows.items() if str(start.date())<=d<=str(end.date())}
    def get(fromday):
        q=dict(secid='1.'+code[:6],fields1='f1,f2,f3',fields2='f51,f52,f53,f54,f55,f56,f57,f58,f59,f60',klt=101,fqt=2 if is_b else 1,beg=fromday,end=endstr)
        r=json.loads(_breadth_read(_BREADTH_K,q))
        if r.get('rc')!=0:raise ValueError(f'K-line query failed: {code}')
        return r.get('data') or {}
    data=get(beg)
    if not data.get('klines') and not is_b:data=get('19900101')
    if data.get('code')!=code[:6] or not data.get('klines'):
        raise ValueError('No identifiable historical quote response for '+code)
    out={};prev=None;startstr=str(start.date())
    for line in data['klines']:
        cols=line.split(',');day=cols[0];close=float(cols[2]);volume=float(cols[5])
        if volume<=0 or close<=0:continue
        diff=(close-prev if prev is not None else None) if is_b else float(cols[9])
        if diff is not None and day>=startstr:out[day]=(diff>0)-(diff<0)
        prev=close
    _breadth_store(vote_cache,json.dumps(out,separators=(',',':')).encode('ascii'))
    return out

def _breadth_suspensions(date,cache):
    stored=cache/'suspensions'/(date+'.json')
    if stored.exists():return set(json.loads(stored.read_bytes()))
    params={'reportName':'RPT_CUSTOM_SUSPEND_DATA_INTERFACE','columns':'ALL','pageSize':500,'pageNumber':1,
            'source':'WEB','client':'WEB','filter':f'''(MARKET="全部")(DATETIME='{date}')'''}
    held=set()
    while True:
        response=json.loads(_breadth_read('https://datacenter-web.eastmoney.com/api/data/v1/get',params))
        result=response.get('result') or {}
        if not result.get('data'):
            if response.get('success') or str(response.get('code'))=='9201':break
            raise ValueError('Suspension report unavailable for '+date)
        for row in result['data']:
            lo=str(row.get('SUSPEND_START_TIME') or '')
            hi=str(row.get('SUSPEND_END_TIME') or '')
            resume=str(row.get('PREDICT_RESUME_DATE') or '')
            if lo and lo<=date+' 09:30:00' and (hi>=date+' 15:00:00' or not hi and (not resume or resume[:10]>date)):
                held.add(row['SECUCODE'])
        if params['pageNumber']>=int(result['pages']):break
        params['pageNumber']+=1
    _breadth_store(stored,json.dumps(sorted(held)).encode('ascii'))
    return held

def refresh_breadth(start,end,cache:Path)->pd.DataFrame:
    """Resolve sessions and membership, then retrieve all quotes. A holiday-only
    interval has zero rows. Raising on unresolved identities or failed downloads
    preserves the prior validated output; cached quotes make reruns inexpensive.
    Stop at the last completed session when calling this function intraday.
    """
    start=pd.Timestamp(start).normalize();end=pd.Timestamp(end).normalize();cache=Path(cache)
    cols=['net_advances','members','advances','declines','unchanged','quoted','without_trade_or_quote','b_members','cdr_members',
          'confirmed_suspended','dual_source_no_trade','secondary_quotes']
    if start>end:raise ValueError('start exceeds end')
    facts=_breadth_facts(start,end)
    if facts.empty:return pd.DataFrame(columns=cols,index=pd.DatetimeIndex([],name='date'))
    spans=_breadth_spans(cache,start,facts.index[-1])
    members={t:set(spans.loc[(spans.start<=t)&(spans.end.isna()|(spans.end>t)),'code']) for t in facts.index}
    for t,n in facts.items():
        if len(members[t])!=n:raise ValueError(f'{t.date()} has {len(members[t])} reconstructed members, CSI reports {n}')
    codes=sorted(set.union(*members.values()))
    def quotes(k):
        try:return _breadth_kline(k,start,end,cache)
        except (OSError,ValueError,KeyError,TypeError):return None
    # Check one uncached primary request before sending the full batch to a failing host.
    period = f'{start:%Y%m%d}_{end:%Y%m%d}'
    primary_dir = cache / 'quote_votes_v2' / period
    probe = next((code for code in codes if not (primary_dir / (code[:6]+'.json')).exists()), None)
    use_secondary = probe is not None and quotes(probe) is None
    alt = {}
    if use_secondary:
        def backup(code):
            path = cache / 'tencent_votes' / period / (code+'.json')
            if path.exists():
                return json.loads(path.read_bytes())
            tape = _breadth_tencent(code, start, end)
            _breadth_store(path, json.dumps(tape).encode('ascii'))
            return tape
        cached = [code for code in codes if (primary_dir / (code[:6]+'.json')).exists()]
        with ThreadPoolExecutor(max_workers=8) as ex:
            alt = dict(zip(codes, ex.map(backup, codes)))
        bycode = {code: quotes(code) if code in cached else None for code in codes}
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            bycode=dict(zip(codes,ex.map(quotes,codes)))
    rows=[];details=[]
    for day,names in members.items():
        ds=str(day.date());votes=[bycode[k][ds] for k in names if ds in (bycode[k] or {})]
        missing={k for k in names if ds not in (bycode[k] or {})}
        statuses={'confirmed_suspended':0,'dual_source_no_trade':0,'secondary_quotes':0}
        if missing:
            try:suspended=_breadth_suspensions(ds,cache)
            except (OSError,ValueError,KeyError,TypeError):suspended=set()
            for k in sorted(missing):
                if k in suspended:
                    status='confirmed_suspended'
                else:
                    if k not in alt:alt[k]=_breadth_tencent(k,start,end)
                    if ds in alt[k]:
                        status='secondary_quotes';votes.append(alt[k][ds])
                    elif bycode[k] is not None:status='dual_source_no_trade'
                    else:raise ValueError(f'{k}, {ds}: unverifiable missing quote and no full-day suspension record')
                details.append((ds,k,status));statuses[status]+=1
        if not votes:raise RuntimeError('Missing market quotes for '+ds)
        up=votes.count(1);down=votes.count(-1)
        rows.append([up-down,len(names),up,down,votes.count(0),len(votes),len(names)-len(votes),
                     sum(k.startswith('900') for k in names),sum(k.startswith('689') for k in names),
                     statuses['confirmed_suspended'],statuses['dual_source_no_trade'],statuses['secondary_quotes']])
    log=cache/'breadth_reconciliation'/f'{start:%Y%m%d}_{end:%Y%m%d}.csv'
    _breadth_store(log,pd.DataFrame(details,columns=['date','code','reason']).to_csv(index=False).encode('utf-8'))
    return pd.DataFrame(rows,index=pd.DatetimeIndex(facts.index,name='date'),columns=cols)


"""Daily SHCOMP and HSI closes, independently checked against local market sessions."""
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.parse
import urllib.request
import uuid

import pandas as pd


def _index_request(url):
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as res:
                return json.load(res)
        except (OSError, ValueError) as err:
            if attempt == 2:
                raise RuntimeError(f"Index data request failed at {urllib.parse.urlsplit(url).netloc}") from err
            time.sleep(0.5 * (attempt+1))


def _index_bars(rows, code, start, end):
    s = pd.Series([float(r[2]) for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)
    if s.empty or s.index.has_duplicates or s.isna().any() or not s.between(0.1, 1e8).all():
        raise ValueError(f"{code}: invalid or empty daily bars")
    s = s.sort_index().loc[start:end]
    if s.empty or any(s.index.day_of_week > 4):
        raise ValueError(f"{code}: invalid index sessions")
    return s


def _index_eastmoney(secid, start, end):
    params = dict(secid=secid, fields1="f1,f2,f3,f4,f5,f6", fields2="f51,f52,f53",
                  klt=101, fqt=0, beg=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"))
    payload = _index_request("https://push2his.eastmoney.com/api/qt/stock/kline/get?" + urllib.parse.urlencode(params))
    data = payload.get("data") or {}
    if payload.get("rc") != 0 or str(data.get("code", "")).upper() != secid.split(".")[1]:
        raise RuntimeError(f"{secid}: missing Eastmoney quote data")
    return _index_bars([r.split(",") for r in data["klines"]], secid, start, end)


def _index_tencent(code, start, end):
    frames = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + pd.Timedelta(days=700), end)
        query = f"{code},day,{cursor:%Y-%m-%d},{stop:%Y-%m-%d},640,qfq"
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?" + urllib.parse.urlencode({"param":query})
        payload = _index_request(url)
        data = payload.get("data", {}).get(code, {})
        rows = data.get("day") or data.get("qfqday") or []
        if payload.get("code") != 0:
            raise RuntimeError(f"{code}: invalid Tencent response")
        if rows:
            frames.append(_index_bars(rows, code, cursor, stop))
        elif (stop-cursor).days > 14:
            raise RuntimeError(f"{code}: empty Tencent period {cursor.date()}–{stop.date()}")
        cursor = stop + pd.Timedelta(days=1)
    if not frames:
        raise RuntimeError(f"{code}: no Tencent bars in range")
    return pd.concat(frames).sort_index()


def _index_vendor_series(secid, alt, lo, hi):
    try:
        return _index_eastmoney(secid, lo, hi), "Eastmoney"
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as first_error:
        try:
            return _index_tencent(alt, lo, hi), "Tencent"
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as second_error:
            raise RuntimeError(f"No usable daily bars for {secid}. Eastmoney: {first_error}; Tencent: {second_error}") from second_error


def _index_scheduled_sessions(exchange, start, end):
    try:
        import exchange_calendars as xcals
        cal = xcals.get_calendar(exchange, start=start-pd.Timedelta(days=30),
                                 end=end+pd.Timedelta(days=30))
        return pd.DatetimeIndex(cal.sessions_in_range(start, end)).tz_localize(None)
    except (ImportError, TypeError, ValueError, KeyError):
        return None


def _index_fetch_verified(lo, hi):
    # Padding permits open sessions on both sides of an internal holiday. No
    # value after hi ever enters the returned histories or factors.
    left, right = lo-pd.Timedelta(days=17), hi+pd.Timedelta(days=17)
    values, sources = {}, {}
    for col, secid, alt, control, ctl_alt, exchange in [
        ("sh_close","1.000001","sh000001","1.000016","sh000016","XSHG"),
        ("hsi_close","100.HSI","hkHSI","100.HSCEI","hkHSCEI","XHKG")
    ]:
        price, provider = _index_vendor_series(secid, alt, left, right)
        clock, ctl_provider = _index_vendor_series(control, ctl_alt, left, right)
        sessions = clock.loc[lo:hi].index
        if clock.index.min() > lo:
            raise RuntimeError(f"{col}: market calendar does not cover the beginning of {lo.date()}")
        # When the provider already shows a session after hi, earlier dates in
        # its market series are historical. A stale final weekday needs proof.
        tail = pd.bdate_range(clock.index[-1]+pd.Timedelta(days=1), hi)
        planned = _index_scheduled_sessions(exchange, lo, hi) if (hi-lo).days<=730 or len(tail) else None
        if len(tail) and (planned is None or len(tail.intersection(planned))):
            raise RuntimeError(f"{col}: latest market session {clock.index[-1].date()}, cannot confirm closures through {hi.date()}")
        actual = price.loc[lo:hi]
        missing, extra = sessions.difference(actual.index), actual.index.difference(sessions)
        repairs = {}
        if len(missing) and provider == "Eastmoney":
            # A dated backup bar is required. For example Eastmoney HSI has
            # a gap on 2012-04-02, an open session in the HKEX fact book.
            backup = _index_tencent(alt, missing.min()-pd.Timedelta(days=4), missing.max()+pd.Timedelta(days=4))
            replacement = backup.reindex(missing).dropna()
            actual = pd.concat([actual,replacement]).sort_index()
            repairs = {str(d.date()):float(v) for d,v in replacement.items()}
            missing = sessions.difference(actual.index)
        if len(extra) and ctl_provider == "Eastmoney":
            backup_clock = _index_tencent(ctl_alt,extra.min()-pd.Timedelta(days=4),extra.max()+pd.Timedelta(days=4))
            extra = extra.difference(backup_clock.index)
        if len(missing) or len(extra):
            sample = [d.strftime("%Y-%m-%d") for d in missing.union(extra)[:10]]
            raise RuntimeError(f"{col}: quotation/calendar mismatch on {sample}; update rejected")
        if (hi-lo).days<=730:
            if planned is not None:
                off = planned.symmetric_difference(actual.index)
                if len(off):
                    raise RuntimeError(f"{col}: exchange calendar and price dates differ on {list(off.strftime('%Y-%m-%d')[:10])}")
            else:
                # Two independent providers must agree throughout the
                # increment when a maintained session calendar is unavailable.
                other = _index_tencent(alt,left,right) if provider=="Eastmoney" else _index_eastmoney(secid,left,right)
                peer = other.loc[lo:hi]
                if not peer.index.equals(actual.index) or (peer-actual).abs().gt(.011).any():
                    raise RuntimeError(f"{col}: dates or closing levels differ between Tencent and Eastmoney")
        values[col] = actual
        sources[col] = dict(index=provider, check_index=control, calendar_source=ctl_provider,
                            tencent_repairs=repairs,
                            observations=len(actual), last=str(actual.index.max().date()) if len(actual) else None)
    return pd.DataFrame(values).rename_axis("date"), sources


def refresh_indices(start, end, cache:Path) -> pd.DataFrame:
    """Return true local sessions (outer join, no fill). Unverified requests raise.

    cache is a directory for index_history.csv plus its coverage and integrity
    sidecar. Cache hits are usable offline. A partial vendor result cannot replace
    a known-good snapshot. The date argument denotes a completed daily close.
    """
    start, end = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
    if start > end: raise ValueError("start > end")
    clock = pd.Timestamp.now(tz="Asia/Shanghai")
    today = clock.tz_localize(None).normalize()
    if end > today or (end == today and today.weekday() < 5 and (clock.hour,clock.minute) < (16,10)):
        raise ValueError("Request includes a future or incomplete daily close")
    cache = Path(cache); cache.mkdir(exist_ok=True, parents=True)
    file, desc = cache/"index_history.csv", cache/"index_coverage.json"
    old = pd.DataFrame(columns=["sh_close","hsi_close"],index=pd.DatetimeIndex([],name="date"), dtype=float)
    meta = {}
    if file.exists() and desc.exists():
        meta = json.loads(desc.read_text(encoding="utf8"))
        if meta.get("sha256")!=hashlib.sha256(file.read_bytes()).hexdigest():
            raise ValueError("Index cache checksum mismatch; verify the local snapshot before reuse")
        old = pd.read_csv(file, index_col="date", parse_dates=True)
        if old.index.has_duplicates or list(old)!=["sh_close","hsi_close"]:
            raise ValueError("Invalid index cache schema or dates")
        since, until = pd.Timestamp(meta["since"]), pd.Timestamp(meta["until"])
        if since <= start and end <= until:
            return old.loc[start:end].copy()
    else:
        since, until = start, end
    lo, hi = min(start,since), max(end,until)
    pull_lo = max(since, until-pd.Timedelta(days=14)) if meta and start>=since else lo
    fresh, status = _index_fetch_verified(pull_lo, hi)
    data = pd.concat([old.loc[old.index<pull_lo],fresh]).sort_index()
    data.index.name="date"
    tag=uuid.uuid4().hex
    tmp, side = file.with_suffix("."+tag+".tmp"), desc.with_suffix("."+tag+".tmp")
    try:
        data.to_csv(tmp,date_format="%Y-%m-%d",float_format="%.2f")
        description=dict(since=str(lo.date()),until=str(hi.date()),pull_from=str(pull_lo.date()),
                         sources=status,sha256=hashlib.sha256(tmp.read_bytes()).hexdigest())
        side.write_text(json.dumps(description,ensure_ascii=False,indent=2), encoding="utf8")
        os.replace(tmp,file); os.replace(side,desc)
    finally:
        tmp.unlink(missing_ok=True); side.unlink(missing_ok=True)
    return data.loc[start:end].copy()


def plot_history(weekly, png, *, recent_only=False):
    """Save the full monitoring chart or a standalone three-year detail.

    weekly has dated observations in its index. Missing returns remain gaps.
    Scale each panel to its own observations, with both zero lines aligned.
    """
    from pathlib import Path
    import math
    import numpy as np
    import pandas as pd
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import dates as mdates, font_manager, ticker
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D

    required = ["sentiment", "sh_close", "hsi_close", "sh_log52", "hsi_log52"]
    data = weekly.loc[:, required].copy()
    data.index = pd.DatetimeIndex(pd.to_datetime(data.index))
    if data.index.has_duplicates:
        raise ValueError("The weekly chart input contains duplicate dates.")
    data = data.sort_index().apply(pd.to_numeric, errors="raise").replace([np.inf, -np.inf], np.nan)
    data = data.loc["2009":]
    sentiment = data.sentiment.dropna()
    if sentiment.empty:
        raise ValueError("Weekly sentiment has no finite observations since 2009.")
    first, last = sentiment.index[[0, -1]]
    data = data.loc[first:last]
    recent_from = max(first, last - pd.DateOffset(years=3))
    # Use a Latin fallback on machines with no Chinese typeface installed.
    choices = ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Droid Sans Fallback", "Microsoft YaHei", "SimHei", "PingFang SC"]
    installed = {face.name for face in font_manager.fontManager.ttflist}
    family = next((f for f in choices if f in installed), "DejaVu Sans")
    def tr(zh, en):
        return en if family == "DejaVu Sans" else zh

    bg, panel, fg, muted = "#09182A", "#10243A", "#F4F7FA", "#AAC0D1"
    orange, blue, rule = "#FFAC55", "#6FA9FF", "#3B5062"
    latest = data.iloc[-1]
    def kpi(val, pct=False):
        if pd.isna(val):
            return tr("缺数", "n/a")
        return f"{100*val:+.2f}%" if pct else f"{val:+.2f}"

    def close_text(val):
        return (tr("收盘 ", "Close ") + f"{val:,.2f}") if pd.notna(val) else tr("收盘缺数", "Close n/a")

    with matplotlib.rc_context({"font.family": family, "axes.unicode_minus": False,
                                "font.size": 10, "savefig.facecolor": bg}):
        fig = Figure(figsize=(12.4, 8.8) if recent_only else (14.4, 12.6), facecolor=bg, dpi=150)
        FigureCanvasAgg(fig)
        chart_title = (tr("近三年沪市情绪与股指表现", "Shanghai sentiment and indices | Last three years")
                       if recent_only else tr("沪市情绪与股指表现", "Shanghai sentiment and equity indices"))
        fig.text(.068, .953, chart_title,
                 color=fg, fontsize=24, weight="bold", va="center")
        fig.text(.933, .956, tr("数据截至 ", "As of ") + last.strftime("%Y-%m-%d"),
                 color=muted, fontsize=11, ha="right", va="center")
        series_cards = [
            (.069, fg, "SH Sentiment", kpi(latest.sentiment), tr("点  ·  40/52 周宽度模型", "points  ·  40/52-week breadth model")),
            (.378, orange, tr("上证综指  SHCOMP", "Shanghai Composite  SHCOMP"), kpi(latest.sh_log52, True), close_text(latest.sh_close)),
            (.680, blue, tr("恒生指数  HSI", "Hang Seng Index  HSI"), kpi(latest.hsi_log52, True), close_text(latest.hsi_close)),
        ]
        for x, color, label, value, secondary in series_cards:
            fig.add_artist(Line2D([x, x+.023], [.901, .901], transform=fig.transFigure,
                                  color=color, lw=2.4, solid_capstyle="round"))
            fig.text(x+.030, .901, label, color=muted, fontsize=10.8, va="center")
            fig.text(x, .865, value, color=color, fontsize=20, weight="bold", va="center")
            fig.text(x, .837, secondary, color=muted, fontsize=9.1, va="center")

        panels = [
            (0, first, .563, .218, tr("全样本", "Full history")),
            (1, recent_from, .094, .407, tr("近三年放大", "Three-year detail")),
        ]
        if recent_only:
            panels = [(1, recent_from, .112, .644,
                       tr("周度走势", "Weekly history") + f"   {data.loc[recent_from:].index[0]:%Y.%m} – {last:%Y.%m}")]
        for n, lo, bottom, height, title in panels:
            part = data.loc[lo:last]
            smax = part.sentiment.abs().max()
            pctmax = 100 * part[["sh_log52", "hsi_log52"]].abs().max().max()
            s_step, p_step = (25, 5) if n else (50, 20)
            slim = max(225, s_step * math.ceil(1.06 * smax / s_step))
            plim = max(5, p_step * math.ceil(1.08 * pctmax / p_step)) if np.isfinite(pctmax) else 100
            ax = fig.add_axes([.071, bottom, .858, height], facecolor=panel)
            ref = ax.twinx()
            # Draw white signal over the two return curves.
            ax.set_zorder(ref.get_zorder()+1)
            ax.patch.set_visible(False)
            ref.patch.set_visible(True)
            ref.patch.set_facecolor(panel)
            ax.set_ylim(-slim, slim)
            ref.set_ylim(-plim, plim)
            ticks = (np.arange(-int(slim//50)*50, int(slim//50)*50+1, 50) if n
                     else sorted({0, -150, 150, -200, 200, -int(slim), int(slim)}))
            ax.set_yticks(ticks)
            ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: "0" if v == 0 else f"{v:+.0f}"))
            ref.yaxis.set_major_locator(ticker.MaxNLocator(nbins=10 if n else 6, symmetric=True, steps=[1, 2, 2.5, 5, 10]))
            ref.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: "0%" if v == 0 else f"{v:+.0f}%"))
            for a in (ax, ref):
                a.tick_params(axis="both", colors=muted, labelsize=8.7, pad=6, length=0)
                for spine in a.spines.values():
                    spine.set_visible(False)
            if n:
                for lower, upper in [(-slim,-200),(200,slim)]:
                    ax.axhspan(lower, upper, color="#ACC4DA", alpha=.065, lw=0, zorder=0)
            for level in (-200, -150, 0, 150, 200):
                ax.axhline(level, color=("#8092A1" if level == 0 else rule),
                           alpha=(.68 if level == 0 else .88), lw=(.8 if level == 0 else .65),
                           ls="-" if level == 0 else (0, (2, 4)), zorder=0)
            ax.grid(axis="x", ls=(0,(1,4)), lw=.58, color=rule, alpha=.8)
            for col, color in [("sh_log52", orange), ("hsi_log52", blue)]:
                ref.plot(part.index, 100*part[col], color=color, lw=(1.03 if n==0 else 1.65),
                         alpha=.96, solid_capstyle="round")
            ax.plot(part.index, part.sentiment, color=fg, lw=(1.35 if n==0 else 1.9),
                    marker="." if n else None, markersize=3, solid_capstyle="round", zorder=3)
            ax.plot(last, latest.sentiment, "o", ms=5.4, color=fg, mec=panel, mew=.9, zorder=5, clip_on=False)
            ax.set_xlim(lo-pd.Timedelta(days=3), last+pd.Timedelta(days=6))
            if n == 0 and (last-lo).days>1800:
                ax.xaxis.set_major_locator(mdates.YearLocator(2))
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
            elif n and (last-lo).days>600:
                ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1,4,7,10]))
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y.%m"))
            else:
                locator = mdates.AutoDateLocator(minticks=5, maxticks=9, interval_multiples=True)
                ax.xaxis.set_major_locator(locator)
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y.%m" if (last-lo).days>70 else "%m.%d"))
            fig.text(.071, bottom+height+.019, title, color=fg, fontsize=14, weight="bold")
            fig.text(.929, bottom+height+.019, tr("左轴  情绪点数      右轴  指数 52 周对数同比",
                     "Left  sentiment points      Right  52-week log return"), color=muted, fontsize=9.6, ha="right")

            # Full-history callouts use actual observed local extremes within
            # the named years. The zoom selects the extrema of its own window.
            windows = ([(str(y), op) for y, op in [(2009, "max"), (2015, "max"), (2016, "min")]]
                       if n==0 else [(None,"min"),(None,"max"),("2025-06","max")])
            seen = set()
            for key, op in windows:
                seg = part.sentiment.dropna()
                if key is not None:
                    seg = seg[seg.index.strftime("%Y-%m" if "-" in key else "%Y")==key]
                if seg.empty:
                    continue
                d = seg.idxmax() if op=="max" else seg.idxmin()
                if any(abs((d-old).days)<42 for old in seen):
                    continue
                seen.add(d)
                y = seg.loc[d]
                frac = (d-lo)/max(last-lo, pd.Timedelta(days=1))
                align = "right" if frac>.78 else "left"
                side = -9 if align=="right" else 9
                up = (op=="max" and y<.93*slim) or (op=="min" and y<-.93*slim)
                ax.plot(d, y, "o", mfc=panel, mec=fg, ms=4.1, mew=1, zorder=4)
                annotation = f"{d:%Y.%m.%d}   {y:+.1f}" if n else f"{d:%Y.%m}   {y:+.0f}"
                ax.annotate(annotation, (d, y), xytext=(side, 7 if up else -7),
                            textcoords="offset points", ha=align, va="bottom" if up else "top",
                            fontsize=8.3, color=fg, zorder=6, bbox=dict(boxstyle="round,pad=.20",
                            fc=panel, ec="none", alpha=.93))
        fig.text(.071, .048, tr("情绪虚线阈值为 ±150、±200 点。股指收益率 = 100 × ln(本周收盘 / 52 周前收盘)。",
                 "Dashed sentiment levels are ±150 and ±200 points. Index return = 100 × ln(close / close 52 weeks ago)."),
                 color=muted, fontsize=9.4)
        path = Path(png)
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=150, facecolor=bg)
        fig.clear()

def completed_friday(asof=None):
    """HK closing auction ends by 16:10 in UTC+8 on ordinary full sessions."""
    from datetime import datetime, timezone, timedelta
    clock = datetime.now(timezone(timedelta(hours=8)))
    today = pd.Timestamp(clock.date())
    last = today - pd.Timedelta(days=(today.weekday() - 4) % 7)
    if today.weekday() == 4 and (clock.hour, clock.minute) < (16, 10):
        last -= pd.Timedelta(days=7)
    if asof is None:
        return last
    date = pd.Timestamp(asof).normalize()
    requested = date - pd.Timedelta(days=(date.weekday() - 4) % 7)
    if requested > last:
        raise ValueError("请求的周五尚未收盘。")
    return requested


def _check_series(daily):
    if daily.index.has_duplicates or not daily.index.is_monotonic_increasing:
        raise ValueError("输入日线必须按日期排序且每个日期唯一。")
    cols = ['net_advances', 'sh_close', 'hsi_close']
    if not np.isfinite(daily[cols].stack().dropna().to_numpy(dtype=float)).all():
        raise ValueError("发现无穷大或非法收盘数据。")
    vote = daily.net_advances.dropna()
    if not np.equal(vote, np.trunc(vote)).all():
        raise ValueError("每日净上涨家数必须为整数。")
    if (daily[['sh_close', 'hsi_close']].stack() <= 0).any():
        raise ValueError("指数收盘必须为正数。")
    sh_open = daily.sh_close.notna()
    bad = daily.index[sh_open != daily.net_advances.notna()]
    if len(bad):
        raise ValueError(f"上证开市日与净家数日期不一致：{list(bad.strftime('%Y-%m-%d')[:12])}")


def weekly_values(daily, through):
    daily = daily.loc[:through].copy()
    _check_series(daily)
    fridays = pd.date_range(daily.index.min(), through, freq='W-FRI', name='date')
    week = pd.DataFrame(index=fridays)
    b = daily.net_advances.resample('W-FRI')
    week['sh_sessions'] = b.count().reindex(fridays, fill_value=0).astype(int)
    week['net_observed'] = b.mean().reindex(fridays)
    week['net_input'] = week.net_observed.ffill()
    week['mean40'] = week.net_input.rolling(40, min_periods=40).mean()
    week['prev_mean40'] = week.mean40.shift(52)
    week['sentiment'] = week.mean40 - week.prev_mean40
    for code in ('sh','hsi'):
        price = daily[code+'_close'].dropna()
        close = price.resample('W-FRI').last().reindex(fridays).ffill()
        last_session = pd.Series(price.index, index=price.index).resample('W-FRI').last()
        week[code+'_close'] = close
        week[code+'_price_date'] = last_session.reindex(fridays).ffill()
        week[code+'_log52'] = np.log(close / close.shift(52))
    week = week.loc['2009':]
    if week.empty or week[['sentiment','sh_log52','hsi_log52']].isna().any().any():
        raise ValueError("样本的预热历史不足，须有 92 个自然周的输入。")
    return week


def export_table(weekly):
    return pd.DataFrame({
        '周五日期':weekly.index.strftime('%Y-%m-%d'),
        '当周日均净上涨家数':weekly.net_observed,
        '当期40周均值':weekly.mean40,
        '52周前40周均值':weekly.prev_mean40,
        'SH Sentiment':weekly.sentiment,
        '上证综指收盘':weekly.sh_close,
        '沪市交易日数':weekly.sh_sessions,
        '公式采用周净上涨家数':weekly.net_input,
        '上证实际收盘日期':weekly.sh_price_date.dt.strftime('%Y-%m-%d'),
        '恒生指数收盘':weekly.hsi_close,
        '恒生实际收盘日期':weekly.hsi_price_date.dt.strftime('%Y-%m-%d'),
        '上证52周对数同比_pct':100*weekly.sh_log52,
        '恒生52周对数同比_pct':100*weekly.hsi_log52,
    })


def _daily_csv(data):
    from io import BytesIO
    return pd.read_csv(BytesIO(data), index_col='date', parse_dates=['date']).sort_index()


def _embedded_snapshot():
    import base64, gzip
    return _daily_csv(gzip.decompress(base64.b64decode(SEED_DATA)))


def _seed_files(cache):
    import base64, gzip, os, tempfile
    for name, payload in SEED_AUX.items():
        path = cache / name
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            f.write(gzip.decompress(base64.b64decode(payload)))
            temp_path = Path(f.name)
        os.replace(temp_path, path)


def _load_daily(cache):
    import gzip
    path = cache/'validated_daily.csv.gz'
    if path.exists():
        with gzip.open(path,'rb') as f:
            line = f.readline().decode('ascii').strip().split('=')
            if len(line)!=2 or line[0]!='# verified_friday':
                raise ValueError(f'缓存头部损坏：{path}')
            end = pd.Timestamp(line[1])
            frame = _daily_csv(f.read())
        if end >= pd.Timestamp(SEED_END):
            _check_series(frame)
            return end,frame
    return pd.Timestamp(SEED_END),_embedded_snapshot()


def _save_daily(path, end, daily):
    import gzip
    with gzip.open(path,'wt',encoding='utf8',newline='') as f:
        f.write('# verified_friday='+end.date().isoformat()+'\n')
        daily.to_csv(f,index_label='date',date_format='%Y-%m-%d',float_format='%.10g')


def append_verified(daily, last_checked, end, cache):
    start = last_checked + pd.Timedelta(days=1)
    if start>end:
        return daily
    # Each price column is sparse on its own exchange calendar.
    indices = refresh_indices(start, end, cache)[['sh_close','hsi_close']].sort_index().loc[start:end]
    sh_dates = indices.sh_close.dropna().index
    if len(sh_dates):
        # CSI can echo the previous close for a requested non-session boundary.
        breadth = refresh_breadth(sh_dates.min(), sh_dates.max(), cache)[['net_advances']].sort_index().loc[start:end]
    else:
        breadth = pd.DataFrame({'net_advances': pd.Series(dtype=float)},index=pd.DatetimeIndex([]))
    increment = indices.join(breadth, how='outer').dropna(how='all')
    _check_series(increment)
    return pd.concat([daily.loc[:last_checked], increment]).sort_index()


from contextlib import contextmanager
@contextmanager
def _writer_lock(path):
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as lock:
        if not lock.tell():
            lock.write(b'0');lock.flush()
        lock.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError("已有更新程序在运行，请待其结束再运行。") from e
        yield


def main():
    import argparse, os, tempfile
    default_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="按真实综指成分更新40/52情绪、两地收盘与周线图。")
    parser.add_argument('--out',type=Path,default=default_dir,help='图表、CSV 和缓存的目录')
    parser.add_argument('--as-of',help='取该日期前最后已收周；格式 YYYY-MM-DD')
    parser.add_argument('--offline',action='store_true',help='用内置快照或已验证的本地缓存重画')
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True,exist_ok=True)
    cache = out/'.sh4052_cache'
    with _writer_lock(cache/'update.lock'):
        _seed_files(cache)
        checked,daily = _load_daily(cache)
        end = completed_friday(args.as_of)
        requested_end = end
        status = {'target_week': str(end.date()), 'verified_cache_current': checked >= end}
        used_older_week = False
        if args.offline:
            end = min(end, checked)
        elif end>checked:
            print(f'正在校验并更新 {checked.date()} 之后至 {end.date()} 的沪港收盘和每日成分涨跌。',flush=True)
            try:
                daily = append_verified(daily,checked,end,cache)
            except (OSError, ValueError, RuntimeError, ImportError, KeyError) as exc:
                if args.as_of:
                    raise SystemExit(f'指定日期的行情未能核实：{exc}') from exc
                end = checked
                used_older_week = True
                status["error"] = str(exc)
                print(f'{requested_end.date()} 的数据暂未核实：{exc}\n将用截至 {end.date()} 的已验证数据重画两张图。',flush=True)
        weekly = weekly_values(daily,end)
        table = export_table(weekly)
        # Build both deliverables successfully before publishing any new data.
        with tempfile.TemporaryDirectory(dir=out) as stage:
            stage = Path(stage)
            table.to_csv(stage/'SH_Sentiment_4052.csv',index=False,encoding='utf-8-sig',float_format='%.9f')
            plot_history(weekly,stage/'SH_Sentiment_4052.png')
            plot_history(weekly,stage/'SH_Sentiment_4052_3Y.png',recent_only=True)
            if end>checked:
                _save_daily(stage/'validated_daily.csv.gz',end,daily)
                os.replace(stage/'validated_daily.csv.gz',cache/'validated_daily.csv.gz')
            for n in ('SH_Sentiment_4052.csv','SH_Sentiment_4052.png','SH_Sentiment_4052_3Y.png'):
                os.replace(stage/n,out/n)
        print(f'样本 {weekly.index[0].date()} 至 {end.date()}，共 {len(weekly)} 个完整自然周。')
        print(table.iloc[-12:,:6].to_string(index=False,na_rep='休市',float_format=lambda x:f'{x:.2f}'))
        print(f'两张图已生成，数据截至 {end.date()}。')
        print('全样本走势：',out/'SH_Sentiment_4052.png')
        print('近三年放大：',out/'SH_Sentiment_4052_3Y.png')
        print('周度数据表：',out/'SH_Sentiment_4052.csv')
        if used_older_week:
            print(f'本次使用历史数据；{requested_end.date()} 这周可稍后再次更新。')
            status["fallback"] = True
        return status




# Frozen input snapshot. No credentials or external project files are required.

SEED_END = '2026-11-27'

SEED_DATA = (
    b"H4sIAAAAAAACCny926otTbMcdm/wm4y5qPPhaYSQNshg5Ist/PyuyO45KyJzyBsh/o+1cnWP6qqsPERE/vf/+r/+4/M//+N//Zf/+t//3//6"
    b"P//bf/zn5z//x3/5b//3//Of//H5H//5fz3/6//8P0pK8yfln1Q+n09JNad/eSX7P/rDan/Ycv1Xd/jD9vnZ/9L7f58yc/83y+9/pVT6vx7/"
    b"xf7pM5HVaPlfrX9WJed/JVqtz+yZn5Xmv5LoWfvfGMFqf0biN1zHav3+V95rr38pPCunz6j8rEU/5Fj1sf7VFqzyJ1dZjfMrc/6zqqv/qzNY"
    b"lc9Pa4OX4/zrZDbOyrcczPpn7s4P2+3fpOU4/0gPy5HHp+0qP+z8TP5g89/uwWp+fkpe8svWv80Pa/96/GXr0wY/bPbxb6/7nef81+MP25+Z"
    b"5YvV8q/kP6t6XvF3i12rUj5zNbLatf7L+89qzvOPRKv6+Vn8u3bb/3K7VmP/rSlZtU8uvH/37P/y3b+2pmERS//8DDFbff6r489snIetGszG"
    b"56fzK65V/j4sFnHlv2eT1dn2s8sP6/8KWdXxb4RtX9PnfGtZj5r4YW2kfy1sqprPLxtyNNfgA53T+Nfc4pdj+cniBuY5H+1anf/5L49gheOS"
    b"+KeNWXl/9LPl/E8r8Dn1LDdZ5bOM90u33v+N+Irj07sczbOodMjGsSopWM1PK3I08/hzrLCax1PtYLU+PfGzZj0b/S7HrD3sqgL/9tPljJ1V"
    b"q5ueNYNXLPA5sxTnFfO8a7ijyzlW9dNkd6zjI9e1yjio4Q1z+8C/057C17tvWI573vFZx71NsYLboq9c15ctddxbHuIFjntv9LvG/PKsku2G"
    b"G+d2if9kee7Gdd6y1PCHz904z4U1wg8/J3fwRq2ppX/jbp6eoq89VsfXzqm+Nv+bd71ym3+LTmbrM7Z80eMX0ryXyPlx3tdWHMGfuqbcIvO6"
    b"zXNlnYtppGBWPk0OEzZCr39WrZW/b0VWxwEeT+UOfP276NY4n26tYDY+emO1G6WcZ6Ue77mKIzibvOEe//rf71r73GajBauziHIsdll30+Wd"
    b"4ednsDpHMDf1mnebwax++13nDLYme7U3tsIi+u1YcQarRCb7LNqkD4ZrL/ywcwbPxpJflshD57XOfbBrMOsnDJIfdnbRn/s7q3hurBYfdm6s"
    b"lpu7Rdq6Zsdh9bCpzr2fOVqoZ6f//evnl52w6N8MDyvp08dgKzihG99VhBzhWefENz4tNeEqpvjuOOwWNvBxBUUedQ5mubv+uPTg/ipcRFEv"
    b"MNu/ssmqfNmJ5jvoM9d89uW6m2OO/m/FZ83zz/Mb5vP11n3Def5w7mC1cKPyyudzo/4FhWc1zvdaYdufEONncKBWzwPulXpC6xMGzbDtT4xR"
    b"t/yyVW9QmPG/wk5s8Di4Dq9V6YXO84Z79oFaQ+oiF3Et58mVwtZUvlm1T+Hta1YUKuDCmjlYnaQmsdVZjhtK0t8bWF/+e6Xe1IL+3j6XbeK/"
    b"d66y3+uC/l5GzMZfAU6l3OuifrkuGlKVJUYnlSg3DWgnDG7hIxyP1dmJ1A5PdCOUc4D+AjGyqggq+Sv043zLpDc8Xzy+4dAAoPbjwRuF5ufE"
    b"9viKJ/Sq/KyRJUSZJ9of8RVPotK2WB3fmyh5mH8RC1nhAKQlS785mTrRx5eNcjzWyrIcJ2+hPBburIeHHTcyC2+v8w//W/czI0ztYRFPpqJG"
    b"J//o94Pha66w/5GoZPGps50jOij2GuFgN7is49vY6hzsxOnN/NuXZHXCndzlYX3zF+vH5fbwjseL5MEPWyfE5D11tth2r9j/6hxnE7Qd/vCJ"
    b"5caJm3q0bE8UiEA2/uF8/vBsUO/Ju5UtMv++c4Y5kIVPrj1Ynb21yaqd4PrvyfYiLXyCDl8gGVVLbXO6Mk80V2awOkFgZv/f0vHcY1HWt8K5"
    b"7ogpdpNnDU489klySliNE1Gc2IDd2jqHhHKjhdpHWI7jDMbmz71PgpmuM0DAVUawmsdqySsudo37vP+Iv+tch52NTvBCmfM+Tn6F34WAYsn3"
    b"Qr3hnrSNokX4WSegqHzQWj5LU/krn3NXglX9dI5tG67rSTsKF0X4yscV/NRW2KzfysGH/mJHFiD//P7ba3YgU8goO4IIuRsaws1M+Vo5/0i0"
    b"2kgCyKqeUHnTPXQCzB5OKsoUs8pqIwWmlPIkDPFhKFPULStwbvLfvA1H/zy8uYUbliONymbn//uLRGF2oogVzc56Lwn8xjmafKmU+NsGwggu"
    b"SNV5vFxOtCNKOB4DMYXGmHOes3iXceV46w3LkYoexXRLo0h5Y/1lwJ/VxsHiSW+4ZNbPmsY3PD7m7DS2OgEHuZhxbsQWFuMEHLhD9VTRs0Yd"
    b"oSY9EHBI1nI28LjpB269Fc7isBQJAQwfxs51pTWijxnm0DLXYRuqIPf+ygnBXnzauRU4Wjxhav27Bo5VX+Xvdierc1y6WOF8FHeEB0KMn57k"
    b"DJ9b7W6IPE7IMcKWLbgIxKcfD/ZvXTNkqF/MCsp/cu2cgLndH7N3rPCMpx665Wak2/WYrZPy1LByJ8woXa6C4/3qXe91brIe33F+epYzfDbB"
    b"rcWcW7OHKsKwzGiwfzqbnWM1lPRDVXlYZtSXnKxzziY97Wzj6WJXVHE+RbIVJOV/1xX9vYrYyl2ht+lSzK+38K+f/d0lrVmoSv4tXEGBv/dg"
    b"dr7SlPgMR3WR2UnE9g5m47Mkf53YgH9boiBzmPEd97GSVzwh5E1LyjpnqYV1QwbUMz9sdcpfj9nq4cqe5pLE1a7Bvatz1OffP0JWqAHI9jvL"
    b"sfd9VtrfrE4OpN8WG+leBvXEIiE4nlZJGbogJzK792NBJWXHX4a4Rx37oF7IU+xIweo4dtnqKNWN+8NaDrHINI8k4dw+p2y3+6izx0p4FFKg"
    b"KgFnX3/ljGOFhHtHq/pZfPO0gpbk3xvWOuIZnhb3SF2p4YVvc+LkxyVU5ya8k6SfDWn6nvSwEnqlE86pq9UJitt9RXQ2R/jMKNuMLladflhB"
    b"s9RXoyaioMFtw5P3HydzD+as+8siVjRd+HJsk3P4kze1sKPWEwPJ5Yjb/DaGCtondQSz8pnyw47bpZZGaedz+orZgn+Ts9LOc/iHWek/vuLA"
    b"VUBWo1AXFa56BJ+7EAOdjc+riEL5DdzPqZnBvS0EQT9VdvA4WyzTJ0N/bQazDfdMVvNcqDe6K+18sriK8G9NAtB50jq68uYJan2dYT11FzHD"
    b"LXRPNIrgfw8ns3aiJ17HhcvqOrjz1/4iCbI610RRM3Qz72VeZw9d22X9miQLcrZLo4j8PLuG1bd2tER4g6ofluDP0BNd8DpT0kFL5SjmQkga"
    b"rfJn8SLuzlFhRhRfwxZGpViyoY3D87caBW7B+5z1lIrpkHXUsttd+n1yxR02lTk4elbP5wuNe1z22XErrCHqLoWLV/0E7f/y39VS+5xfzgsi"
    b"IsE4dASMY5NfjKnXsohIaqodqdft9dZUUugzLXNxS97xXL13U9V2nFUPnuC4uMIV1o7IZt1n7WPl46MNrwNUx7WqOKnXdWOz+BrgtqiqsIs7"
    b"eW6jysSJMMZfG47M+ocbYR3Imxt6tHTOTo5GQ113P1f0XyYOq37zS7I6H7rxXuyAXdyKy1mOEpLDDafTijwM+/5+Z8T0MzwMpaRZ5TtnuTb3"
    b"iRZLWHsEVVw67OdY/R3F88sMmBSt0I6WpT+ZwF9P4FxJNQZwG/6tsMM/a19oORoAQTkux8kf5FkniqBqV+tnOWp8Q3RWslix82j9JKa+i7Ot"
    b"rlyrfuhOxc3ekYaFhxXr6vHDJrv74x4jUGRbznfiLTajJO+YIeTylcZtTkeMToh9i5qjn0t0xze0XDm59bjneQDxUcIZAwKmcn2yY3VC2rst"
    b"jpLN1+BkCC92DmoOy22dc/60/ezRStgN9GH1MOb0lpJXxjHo4Q+tlDzb3H4V8IdWSh5IW12FGn/YzdL66SX8IZwvt206moezX6DADOsHs/3J"
    b"fIV1gPRu6+Ck2evPY10rRB3STOyIh28su87D/8JoMjv7qXX+xqgP3YDq/Ff1pxJmQPUs/sb7fPFbdj2J4PLYOZidHcXFgIFi7S0E7o6QOCxy"
    b"RgmhsxWqgvdZKHP08FERdWTu/56HjT+cIrACx3O4MAxm8AGcQHdgCcmsjYDrgRlABYt9B4p4yfX/zl9E9aVxEbmj0XLzm1XPRhvhOxUUyeTj"
    b"VvJnu8IzjWB0Tr3eCvAON8g29EGPz0INgYPD3kfhp62z4C3sWzv3/LB+9v7frQA0TffFF1htlD/5lzE0o+a+AiDgWCHS4JzjPIpwMDWPWOiB"
    b"Vf5MhkV27Jy/TKXmiia1237ZkqnO+69bVek+DNCEFc3woSVqQFvyDxNQrU3j7qBsYFt8TNoeqHL3u9mPe3PxPKyG1ms7EpobYe921sNdJrDC"
    b"EeEUvQPEcHsHJxBYvrmfDdmrZbbj4BMVcNYJKMPq5wd3w6f/XOWdGvULDUiXN+cHb1vkJfPirHQO1IHCS2YE5xL49kXx8kTd0SUCsGqfldj3"
    b"thNt3HB5W581vqJ1yeSXDY4AFoDQJZqdA5NlOQYZzYGSU/xd++x8iZaRuN3fBcini0WPVUkKBezWciHI2vz2ghZsbA3NG10OY5zTlHcwO19s"
    b"cpWpWQj/57DP/2i+NpUN3KvHDOnUhemOjtAsPsy8jqSJUpya49wBIz7MclLJtkcm1zhRdfqyIq7ZaLtoEwI0+3A5G7h3SliZYHU9flvFp0X5"
    b"Afe2opk9H851wi+fCOTyVJvlFcdtJsGqByAmrACR5vrI1phjzdD8ygbSHZMDuHSc023QbdTFWg9WKCJs+c79Qh9PEHDecMc3nJ/BuOqOpsWk"
    b"gONL2FcQFc2iGSkXZM82CTUVWGVgQyS/6VQO2OVsKVegzgbS5W7leUHxbp3yUzKqx5fys2z73oR0zta+rKGBdIdsKYIwArhffcoBq/mR2tlx"
    b"1LSEA4gdf/0VC4gKr3xDn+M2IsasoZ8Ks7PpufDQ0C26u3eC/lHCchT752VHVVrEad25sA+Pn+qSEmS5xswFxB11oqMuO6qcm5ZC2Hw2zgp7"
    b"4wRHVWKIgi3k8GD5QRNrVaNSx5D+3gSam2+Bc+fekzexr/0VbPDhn8LB7bkGMhV4jycKBZpjVvOTruSi+Of1soqGlkYmYRixp5ImOeulG0mn"
    b"rgNHt+6mOq5DyUHrl4fE9I9zYWaKV8596SD3j9X8nMzdVVTq3R1APrRoBZ+tccc5BRdWNTN6ICmYwWtLKHDcFC2H9dXCIlodRrLzwfvXGrQj"
    b"GGWU26bk543a7QO9bAk7HrP2qfqwc1dvYmkNF/Stl4iUq5RGUDHYt4AAGkP4YIhVKtO5OooX915pSCK/LAeqWUtKRecfuaWink9AsePTFgDE"
    b"EvKlPzj8scKZE5djVsV4LVNuMYIkl4qULK4+wpXFkK/W+6Y0PQO6OMI6IiMT3M1EzaPf8t52gdh6uUhd2h5n01IwW8+WVsjX+uUiyaNGpqi0"
    b"A2xco9FCK1jaOXlTTdBQOCPsqhOtNAEVgDpwW4QNzb4VTgsAflwSbIiHqUU48KxwNI2JJJ2BujigquhTSd95vUykH7CvuNvHLaeWCaNLZie4"
    b"5zisoV1xLzKLN1O06giCeXdsBumdEHBpZXW9TKQP3h+I++H/MJsbPh57aOlyvVyfz9sGGDP8IRrTAqU6/o5K0SeF2FoLWS+nR9CozWpmVMAm"
    b"ACFZ4ZczzrbBwdyIvIFF0WowWx8QRbgfeDGC5xUBGC3xFbfSjhrYJbRZ8UlzWA8gZ+qUXwYHQOfpLE/cCcdTFIHknbuOa+yDYmGyQkYvgLRK"
    b"BTw0UwDqCrvVgDNVIEfnH7n3T0UGl6MZ2geC0EMOf99xHt82wzIWEGm2Q+iRV0J0teKz1oeRZQ0ork51753D4S2Po6jSBl901zXwXvwOrogX"
    b"5pI9VRldbujqHa3Qt1mKPOTOY815hxuhPsUU+V2cn1RcPrUFo7PwcsTqCXw2feXm0EDrZTD9CPfwablf7AdSjRrMULYdS9ChwOXeHjOQTqkH"
    b"swxEOVsNrswXwPVqtALyS1LKNKWJ2M5FMkcwQ47SBUOIPPd2z+v5aSOsIxB6WWD6exTudKIB7f1ftZBhCnjY+uD3Ok6rhWurWpqyMr8kaNk3"
    b"Gsr1u9l2SGW7Wq/VQg83/DS0pgUkbjCo+4rnHbUAtl4WUxWcz6SE60N/D9CvKvyGQoAg+ov9fMElf2//1TqATwDNO77GQCtZ/vk0KGQvlreE"
    b"lTKiI4cTteXM7W5z2PFpS2sEFUg7ug1OYqysSrNCYDCFGoWe6AVNl3U2VnEeullgsIQahV7ZrTzVfLacv4+NrfSjL2ksnOtrganwF53RlTqf"
    b"pgpZgEKR0lmQEa1OEt5kQTZ/tGZw1/iKS3URqvKhW83RRRsp6Xwzobygv5ult96nN4OcAuNeKkBHF0HdUIDNYfGPT+pcQ6pWF783OELzGV4x"
    b"G+46CX1rkJc4QXv+8qUzNCm2fLFFgMVzzqK3bQ9AryTHFbvH/XzoFfymsZR+Bjd3aoGjpC+NklX4ZnBJithOm3u1DQQ8n2o1uAnZizmzCsM5"
    b"B/FabRablCGdkzYprTs3tcN5r5empOQmwPtvabKX5Vgh66UpLWH3ddRsrhWgZ19+10k8BfaJpPymWR0kzi9WvtJxNmOjiLePMbSJ+phtpWpU"
    b"bM12M0hkhnE5Thaje3Fs7pd1+D+/PX5pSqO0rJ3S5w/7Z47sLhhqvRudMv6T8NHiJWa9JFw8bJSQ2xuz6Wco5W9u8rZ9+Kr2+uU8KWa43wIn"
    b"IOygJe1ghX6OHHhTPrlpaRoxZO8IQuru7nLb/hbsDx5Oog4UoK57tb7/jP/8SbAF8Dv6JORS72cd2wpWwMNNWYI6KUM6m7Nqs3i9PCclIZwf"
    b"ww2SPr5UHLo1i4UrCtDwJOhHKypeYFbIdabsCVRu7uXW85dk06hOGkycz0no4o6GUQkfF/5Eea+AjFDhBoXZHHY7BFqEAnJOK1N9GrKWFD6a"
    b"iaZIbFFH4+stn3u2huVH7VSYquh83EPeCmAULVgt7QlUqynerPb4SpVeWC/1yV0d7VwxjW5gHOSwjqiLyOo3LgMD9BSXcRi1QI6xveJ9FvAm"
    b"dQQrnJgm3+zkMRdQ0wzUGc2AEhAo+XF7FCRY6u0T9vHIQyjjuWfKrlohBBqZoempsRaC1nsptuSQ2maGPGlV5eUXhoXjt/WwkAZvaWKGA3pL"
    b"glAnGimY4TYVmZZN9GXDP9Zwro3J9DP5Oi1ovl2K1rl2iiL5HzMIMHBjpqzJOONqUllhJS1RakFSqgtvYEezda58UXto3Pg8K9JDfc+oTD+r"
    b"iGbQCbiIV4KUzadXxmwCnoV+WeVIsuD94/LDizRuKhQgCtpNbOBFdlj+E5bMJCpgSXglBusJW+SEJUtFMxJj4wpKNzk+a3zE8RcEnLfeaQB7"
    b"H6WNN4cabhXv7VTQQK3hqJkTESEWdODutsqphIRtPrgVEREBVv4v2KW/CJ2A5f7erUlnMN9aD//8CR2r6rtVOiK5oEyyghWKAkyRKSaj9XdB"
    b"5IaTVYLZSZq6bnVm/EOzRZurj9XChcwbAvvmpulnvf86OmS1P5Lnlg0WfifGWv9iZawm0TJakytUOchrrJfV9FOmKN+c/XHv2QKCRw+LjyhH"
    b"5YPOB6SKjGmxhPXIVomUb4aOGdUtZgsh1UNrOmdWPjVzys46OoGY9dKafioH/AU0xtuWzUAez/CpUT7OyWnXMWFwNsWcmBVg/6I/BTgHeYxe"
    b"Y49vIsqRQ7xOAp/J6FwOLXwyeCfBtwKzx70O6AfFT2ZJk0j6ZCkepzW/rEax7oNeKZ3PPj7MDLsR9G59WKri1NCVjVYgQhbdjOkqPoE8uEJd"
    b"fD4ydFuFxjiFL2C3jWhm4HP90sLomzWHMoNxm3qV1YfnJfYgiozRqkH9Rq6UJjcRuJa7BDM7Mfw0/BbqDUKA0FfhjdyU1c1nYgDR35sfAY2e"
    b"oG/eiiAcewu1j4fNpFcWdMvuwmUQKP3XXeZqFuOtiyHO6WT1Hcrh68Xf8dPQECRS7WhJCSvrl87EhdXSpK6dAUCrYb2B9hcdsIY6A9GSPHVq"
    b"/bKZ5ByjGX170zmP2ARaT8WY69OlZpEyAaPS3+ELkVCT5QBUiDTr0LqvwQoUSnHzqEdcVPF5VlY4zHrJTD9dBC8b4qerFFAJCU1mxeF+i2Fv"
    b"a9h/5l1kR2QhZ2P/zfBpka0JT7DUznSpnHCFxbean6HrVqg0kVGsnmFDWBPbPYkUBTZkO+ILbheaAMRIPwtYGb9j9xMvyWlEKMwPg/RLDmbl"
    b"k7fsItDUbkCDkM5fxUZf+uEue0H1YZCMDjqo0apBE0isJiW8qa4dLqz9cMLlfJQTMP5d++ftaw0Ynf3AfOWXASt879SEdMNjFbYJYbG6wLHq"
    b"rEfSdg5dH+MvVU7vCuhtfyURSBLsED09/CV1z9AJIHUyIEP9pnr4S0uMKAOFBl2MFbZFQZ3dRYaozfjTTwNjLWRA+0HA8NPyBn3nb/EnCk05"
    b"bEY4p8Ete8jw3ZoczL5tq+OcFifX0N265Zfz08oMvcttYRDXegogBo0UjUmjj6yQ7YrCM2A5/epDomviIUFGRepFdn4eJJW3NhCaYT3A75aA"
    b"pkC8jhanttCheahIok1ssOerbDhQIIrP2p8PqHvnyIyw5U6wc/5wGVFeP/YvywiRftjivyyj8+FWUdrf84foTEgybypBf997IJd1tRuYnd0l"
    b"lQMA7FdTR/9SkYbErODQ/Ek15G73Sg3//EYirkelkbB232CEN2+GXGiyVAiec+F9ueEPXbceZhU4QHlYJathzL+wBGggDbnEABL9K92elauO"
    b"nrF+qUiiApo3N2fOTzsRbQ3f6cmFKpulyxo7ZkD4uTrUQ0YSp5gttvhzAg0Uwbid0Gae4nFwtv+OSofGQYpW2RXOMyDFV+61JxR8wuojaOhc"
    b"An88zt86Ngh6jrAgxwvUJH5qXlmHT65WudnBCjVHBgkd90ldUNzQ609Zi8yw3bl4lWehcuo5c7l7eAvMljILMugO95cVAJ9LfEer0hc2Q3z4"
    b"t/zF/jCsYzWpLrYaF2Z3lhHlTucVH2rSj2j0ZtSor1Bs3YDxu4cZ+van6tPOO8570hCc1mgG8STuSmWTGk3XbAVkzMNNWsw9zfi49NNM6ncE"
    b"K1yc7h1vqostAlBEfNgJF/VTo6F5HwZOkPP42fC3iyMkKxfc+QENDZQRrUB0YfBIXk0+GqSgXUjwUJMm52GWQd1JABU9V3e9PMykxapQGWJz"
    b"91kVkhOuBvgyk0Z10ceV260d1Iuw9kD8q/8Wad8KmbcelwNBN3dPj5O7AIiz85kdQmYn+BCZaTjiv8woF3SaV1hE8KD1d1UK/ApYmj38LmMm"
    b"DfHeoLfu6z96wIdkQ9/+DFlF8AbTfRpjXckM3UFGt57YZtFetOrbiE8bEJN2D1t38dFmaeFDHx/XOAuBjPVF55xP1kPK9xKTahPvfXxcvmZ4"
    b"Y39TG5JWLurzio33PYBMK1qVjxT2znJsioQrsk3v4oyZ5Pb9oG7d+WHQeh3BqqGnIqFEpsCvQjfNJQa/zKQtW/H+41gNLNUOVuuzhgQgm2DF"
    b"uDhbCFseSX8d0pEAoW/X5/TqgVEvNalVl4XkG5GZoEdY+mxFfflllcQ/c0cP3nsqAxWfVSwSE9yIw95xqXLLY9YB5JZPdq8TW5DhwQvZVP3d"
    b"2Zydwxb0MnywY+SkluRZ4DRThBrpJw87aWgud5zMHzQ+GyVixWdtqE667fHHlT9vWKZvAecH/5ubLCJqtn9mDWL0cRFtaElazg8UCqwAXo9m"
    b"CJGmnLLjuegqy14XZb38pPOSSS6lK0z/ob84XF3v/MXsZBqev+hGVmQUhe8dcgKa5YsOoBolp4qREYdvur9Put/DRrU4aIlHoiaNRSauJr//"
    b"JiJl4x/K197v/CLhd2RkdpNO2lnXGq3GZ3XZj0jU+7VKDiawX4qSu9s5Ym/YMJK17z+GknPehPXODQHljs/an6lJBSpPdzuCVy/CW/udX9Sk"
    b"sHB2HoXQhu2VGv9jVV3ryHbjdQWGthWc8n4pStK3y5jQsK4VWosj/LDjdoqes5LIWVX84Q6rCJmI6l0cRUjAI8QPhsZ2KOrcF6xQZdveqCT/"
    b"gufavIFf2X1rH23/8pMEeHse1km4H9wrDU73y09qLpmmLiZCnfntFQ2JI4HVTnQFlu5jlv2yf85BOimFK6fsl+SDPwRGsLiFtKBgyniglPli"
    b"ehpyO1hVRdxBnldyLFwC0ap9hvRawT2adw8DefbFCjR9AQgkdK1uIpJpShaZHUcg7XG0bMrdVxgqlFqwOsGw9JvKOXQ3ZKwYVZWGt8rJDTCC"
    b"WJVEcUmR9vvlE/3kpGYkBJsfVln4YscTZAFn2HWwKRFxFZD9UpCWjMWqdH1ZfOpEZ/c76afJF0Op+sbrRvRaK1gBzyhBElo090zbmKwWXxHV"
    b"LmlQ4NhRDJ3oOiCz/ekCcSmF6E7ZQD81fDIUaWQkD7oL93osKKHnsB4mjindkERVcmzFrr3Px8q6mPKhE9eRCgTzJEjaLwNJFvEcMqqrnR/Y"
    b"lfe2X/7Rz+Kkp+SzOOU+C6nCDnvRIC7yimndMrBlgVkh5/sdUSQUbnTEqEVRgEX0F6eRiaRujQkvlKamWsOmMi7Rkg+WN8/vK+At5R6sOqJf"
    b"2Rykfnzy1OykH/bLJTr+W3ooPBcrZ9D8/Ad7RhQN9Tl5kYPLKOv08MuQUsjsOWie3A+dx27hjq4PBEUKqIZYLPcdq1OQ379koirLSKuNxU9Z"
    b"Swv7l0tUtT1UFm+P7uFn+51R1Lu8InKqm+4jV5g5WM3PWuIGMqHbn7Q97WAF1JC6gXrhUOdo5hkOtBGJpiBy4LlvblCR9OzwoYHpLeqDVyYf"
    b"XKC728MPM+5xcZ1KKuu0NlXkY7+8ItHfKZWGsiHyg9Bu2MJIKLoMvrL5OveyRdaT4ysO5fkVrClVGFFZ2GEHH++hA+FA7rz+voHm18PuQK4x"
    b"pElMEhq4W4ZyQfZLMcpZrhaeS3jusenQgvtlGAkFtBgBi25avGALVsWBXospC+5b/4dO9AxmNfTxM812OGatKzB0vyOLPsg19gpxidGPKits"
    b"mIgtpRoI0L+8CW7ULrf+2WL3/m4gZawRzDDNVXbcJJXZ8zBAqLO3Qg2XGR/FRiQJemG/k4qq9NANpJ/i32sAWwn2gti+J5Nbrmy9X4ZREaCi"
    b"9aZujQC4xRH2R0awKEaNQoiOOQE7fDBDyklRp6fKTSXIcpXwUYyFyLsDhBqqYpz7ImSNRi/6YRbiecVOQ8c6CHkrvKINDZDFboMU4nODL209"
    b"mFXl0hYMmL25i+lJtbD0NvtEJtECcXPHh/VCEk9kNh1P1WAv/I4tBbdoDKPqrDL7HLSOclzG4++T/rJFkxjb7q40tl+CkW7Zhpm6t6CGYS1+"
    b"f/RHuEB2VSeAPsTucrjXjXlUJZwFL6bejrKJ061gNT4if2iY9c7d1BbCt4d4VMQvQuXixm8T8iYr/rD1kd8FTb8bzU7kCCs8y0AfEgygIHqD"
    b"owkk5Q7LceIVIVpbi/FP/SFPRBQ+tTIWkqJ70D64JeGZevQC/RlOIiDnSiDnbFJmI6wGlFkETzF4CHAe6JPNFKwW/kFBbxe6I2YqJXgBoyCV"
    b"oZNyB2Xr02786q2KL+oZVPzW8CcEfldYxGJFPVmPE2rcbu/EErewHsfnZImdsacGtyxLiJ37UwAVWCkedkPuiTRmRTOnXlnQjiDwwd5Z+1D7"
    b"ZSDJatQr1mQIkh7cdn9LLCt/qbPZ9CKN7ED3LIv6TkuF2PbLF5oCNy3tYi3zwjnyJ93oQorrBNCaZq4iAGozWDU3ba5g5NEthxy3XELt62UL"
    b"SW6Crsg9EgvtGp8u2PSiH4FNThLNRG24uyn3j9WWMXoF+Tk9CtMrWjDKJocgZIFB6e6CponPgh6CUdEx95vRJ2vuHA7SQzASgeqCXtBNF5Z1"
    b"1MInA+t5ye5Ym0Lx1fYKhdGHX+TgyBTbYiuOHqJq4xd1GYu9MolFnGWEoEK0WjrbqmC4yybkxRzflnF/BNK9Lmjkg3kJbsbo/p1jVCRKwNwU"
    b"2vbwzb0Hs+rEto5Zocxkdi9dvF9ykcz3hAogPWziH8nxYegcS4y2Syf03zL+Yvxp48McVptrXGjwckoKFt7vGKPCokg25p7GNZ/ILqSSxi36"
    b"0egYxet6dyJmF033hkYuUhZvSiTyQ3+vKKC7or5Lp8oU8nv41ys+H1st4oCgJVRD2c+GGMlU3MJ4rokBhz7XMGKRSDiktTlsAZnAe3DjFZWp"
    b"r8d94gmfnaLVdhIORp6+twWud+/ajVfEt3s1gX4ySiuEtPMRv63uBS8oa2Iq2Qjf1FSiVEKAi892ncWdgDxJiJl5LfZJiNX9gX84RZW7NTZX"
    b"eBKaduQQ+xmnSAgTFfrqZAVuVnwYhk5zkaUi9Nk0MDmVcOLnA74XMWoMMLrHcEPRJ67HcUuDU55HzyJTQ3CF8pGRimTMQbWuKg1MBmQq7HhL"
    b"lJIyoAuFSBvDImbYU0DiO56wjM7DhTbCpoJIlAzhbpWJWQlwZV/6eDhFc063+JfymHKNl49xikT0uSKVufqWyQqWK1hl7fRWY5HSJNxZQyVo"
    b"PaNERLhk0LBqDFacwd0ao0iIxejV87zjPUIHbflBIhXVnavqkCC852MnYxN5gjZVtGyS7Q6152dWkso2oSs0aNQ07ofwtGxlJrZqm8QJEuDr"
    b"Puo2clERCQmI3xCH1Kao52AFWIrMxoMWJ/FbbGOGX3bcmwwiBN6B9gY6jb5vZdSiHx3JbOiVSav4bXOgNoPJhky1TETQTJAUGj2YLWgNO7bf"
    b"VRRKGNVQ4trjsCjL+vjci7fehtoJ7whykRCZds5EI0vwJStsYFAmJeDdMrcrWd4bPjTg+1LJ3LvycUY1aYcvVqz1KmYEBvzffmgUkYXAu09Y"
    b"RCfTKrvxFSeCGGG4swxCMmZy+GI2PFKKrUuPC5rFIzwMgBWR0Cmmc3TJNdhz2bngh2ykiTSuv0LAohL2sHGNRAXvIcJf5kqnjUpW1ZFCVmPY"
    b"wTbJsxWsnFKpNfAHcY1yXA4bX1STLOK5ri+lNkGhzGNtjGokCollM0z1+I2xA67HmEZSJsZnpsnPht5p3sjmpEiGDYjO0mf5RN+YRkPK5ntt"
    b"klfKmejGZHUiKrlZ0nnhyXOwHbHmsUJEJeFlpQYU/NsIfvvhJ2VpyG2aZw8a1olydnxFTBXuPkC/U+eQcPew9NZh13RItP0yFDR9OdimF+n+"
    b"3SRsjFf0jKH90pMcywsAOmLk26ik8KWLly0s0NImmiwazj0sCGIq5aAig6WnYW6XD/ueYUlVdDVA0b0iShnCIy1862dkrVY4KslGJpShWlh/"
    b"w+RpSt9ZMCdj/nwOewTcBMmYjf9PY88h2aLr/zc7ycIFVzb5m4CUGgp1M/yhqeAma/nX8IcTf5gRbPT4zy77Q/TaHCLnoSWtOdx9Rx+27e2B"
    b"b8/MIhExAH6BfAxki2r47SfUUDQD5lJmkqtATX0EqwaBUknFE2tjYMqcAzE+lKSiRuJicJxTNDLxGLFi/QhjG8YVBFSfiXHHxbAKq8FKWvhZ"
    b"yKMYplhRArryEQWskR2tsmv5V6iO3lscQ0x9g+XhI3GykbjQDPBF8mf3nZIk83eBCyNVFkwkmmEjovQrGqAYT9Gn1jJe9tHgWl+FbvIdsVVM"
    b"fDlsZfSXpljVTNF7xvXbw3c1vam0XHjWmMTcfKvoYR/1LqHg7jw0c/bi0+pnVtHSD4tN1MmbJx/DPOSjKcp8WabDnJOdPMTt4R4JIqYCAEKe"
    b"C6SfGd/QS53m3llxFbPb/OHIjw6D1IQGT3vMYDPNEqwwJFnecHZWZQAVxNUVH+bRTy5S0Zg8eQWiG77N/FCPslSgDPlFqqpl+sTpYR5l0W2E"
    b"VPSmk7in79I9zKOqS78mfWaI4/my0DOmSNrM1WqW1woc0B2WHpUaWUSIsS0ajuoFGPfLPJKTCJ2Vu6MKGrg1viCEqEULtLD8A+YUfll4ODPJ"
    b"qRMLiJqAk+tkvTOKJF9FN+zO9CwgFtZwUBBSTJldboo5NFgZ4ubxYd2dykIjBQxnmD1U6h2IJLTFCpW2vcR1trCj4Nz6EI+7OZzOpmoTngbF"
    b"TNHZzFCeJqhsycHKaEfCiKioINIEbRQ5/eYwhLEMhzHh9KvFUiBW6je9IYwz92Iry/K+m35FK2gwM1a4mhri1YtBq+XLK4K0WGR/ZBKhLrXE"
    b"G9J4Rz9FlLKtZkhyTiPedg/xSHLxs4x0cR1n37JyxvdLPBJQUUU1mCP+lHze9BKPVO4PQfJVyDSKoL/FbfKADiw456zwiiQUlcM6IhSSmuFs"
    b"dNFmCH3vsB4IhYqILRYd/owDM+Mv84jVmukyAa6xzeAWy0uSbK40T8IfcOQOffrOKup6/RWuQm2Uh8OBsRRIHA+ykJsmZBuJGX4a4iEpl4NR"
    b"TwpcKAzFBYFSlcRruENv7JU7dc/Iqn+ylKJzy27g0X5HF6mMOPoF9E4nLla23H5JSFJ7Btz2FiW/RvwPByl3MSNxKDMbvobxcJDaUFHkSTow"
    b"GbUZ9mnISPKrbCfnilu6cIWqsvKadS2Y2D2ZyVujLx6tTEWz+0NMWodZB9q/ZtPxXytGUUx6mqOkvmbLeQyPhD7/OYMVSib6yXj4bYF6PPu0"
    b"16g4ZX2gY+/xwLAMQem8VkAVi7S+TaQmn9aU7PKanY1e9BW71BWyYrheK6RpKgbeWMgI2CQON16rhema4qsn6bhlk4fIwQrsJHnDNlh5D6WD"
    b"HXYHYDruM3dWpwQZR6oDr1l2lX8ANhbX1cuXPWW6EeouyuIiLXKEHN8RsGKRA4c4OmkZ9b0kyn7NEN0sCVMyEUnw13TM8WsGhKWKOq7B1UyU"
    b"2FL8bSsUuxsrQlkfJlrtj0xVtVphoVcsqnBjJRarCAthy4RZK7W84E56MCsBYVCJaHTMZgnLb1GR9jYxk3JV+mg6C+m1ahCMdtllpZpwy+F0"
    b"PryrPrS8S4O+jzMZ/dvD1kcwYxtCrFTr7io79xptAOVkEakKlzea7CU8Ck127U6sQiTzDaxHKcEqe3IH+HzUzrMRaeEVzcVJxTUvmqqUkCd+"
    b"sbJqWQKe2LsJi0WeIpxiUN4/NLzZRrkrhd9gOt/F7QPqlYBDWmawAj5j+/XiVrDOT3qt2mdO1WLmqy6hljbD7oHy0/QIksESeBr1v1bDi9Mn"
    b"mnFvNEMd22UCTSYuORQPMqWIC1RvDVaA9+/q4qyrqWzKcTkHM8wPkSKc9FuSjefcwQrJpGsqsGhfAq5srmAGOPtwVShqjQMjt2ewgnKOriIn"
    b"5Dk7IafXaqvsVk004QrXjyugPFYooMhk9JraHT9tZktkel4zlBel6IcvXaiwC/BU+NI2C0ma6iiZU5QLyqDfjfWZiSYkGtRbN+0QqDjEp41P"
    b"lybyxmwUbg6UL/sK/KVZXNBPJWvUW1tckPWRUCiR1oWxtFK4xY2+1GXyReIuZgFTW0CzjxVqtFmWnuXB0N9S5fjXCtHa9LuKPKDJKoQdjCqK"
    b"BgydhOOQ5mlD8rUy+pIPGMjrGOo1vuP4DF3FvrnFYG8cTjRGokmyCxe0iOpWp4BCHquaFMFtARRVesGBin6gepkvK1tnfpg2NGBmBCYP8pok"
    b"6nj+xRlctxGYhCxVQST7LWR86O+Nj3h4RJBjxb+GPESS4LYoezGVgDnDSyz8YjHLizucNia1BbOztXdzsDaq9MGt9PCLMc1Z0YSbBbZzXSGC"
    b"bs94RonX0Rcu91mZNNLJrH1khHkFwJpyQASMLVp5V2TVbcqVTAuwBDNUSbTccTwCl+xGF7jTa4YBAEnvfDED1yauSDFog2tqUScMkUJdwSqr"
    b"VJB1wMml95yCu3w4SllfcW/2l60rY/k1s5ma0stePHQ6YxCPd7PtyUQUPrMp+Ds7f0r347XCznfK3FMuOdAk48NQIdRuUEoMAYMOdQub2JpI"
    b"ggzCQApq+ML57bBFbPS8NBUN80SCyklZCNYHfgQun25vHeEP4b11yAUgP+SHRxUk8GvWP0MQA1AYu8l2gqBpb8HKFIoFKF95aGsCV7nlYGbT"
    b"ilWx/soQWh6QQgTSnxmOwhHaixFz7UvN4qUxCQUAmEwKojEIsod3NNq1tImhP8H5Xi5htxqPaQrCBhr7d8SnpQ4tfDQ4JvldQ5BvEF+owQaA"
    b"OaGKGlut3hTsJD8+HjMaU1WrTcMCILASz+4zSUkkVQqO3SKM7lyhQPLwmLrk2iD5XcLlBrF2hZ923NIQ2SgItohi0vv3oDAgCzdJOBn57pS6"
    b"/GsFfy7sDjCr/9b7JFyrh4vKiEu5ZUeiu3ocGyF6C+cKc2IF9Y9dRJBo6MH6ykZ/3NDye28Skkxp+I+VCf0XzynMBJEbXdrLhhx59Li7LPdx"
    b"XpcLtVG99eW58ShJyEaamRcfON2VghWo1sJyx6OvXM6eK/40Y0NV4cggW7ocqm2y2zNYTTc2DHPQSWJgg3OR4y9bTlkbfOdLpt3NSWO9VtuT"
    b"R1clCaaNSY+leSv4tJKVPVoYiYpLbIZltC6RcvYGy+M+uMbwjsfP4OawFD2scX4QRmD7xTWBt5HBbaUzwQSefoWLcTzNm7rdWt4INJWvnxuj"
    b"GQVZ2tdg4PzOsdZmRKUqJxSYLrqMDIkTrUza1S8ljSewQTHxFU3iUqwGJXIJcwRbOGuWJfXltv8i3OZOISwZ5g8EEWRkcr7UyxBo6WuGWFKw"
    b"WA3dvk6lThVieswQlnSh1dYtDATkTb6w+sxBaqp7gS7Ydm7buEqiB7GoUQn1rC5Y49fGgnCR4hCG+wbm0N92RlVaSnA/lxhJ6wNYlePDplZj"
    b"zrIRuBZqYjN4G2Mr/VS5tiAnRzGUtRJHMDt+Y/lpIZvqblN5PY8VWNbCvdT59Fbj8zGD8ZVUe9omeFDJvFGxisyaK9viFYmD0YfOd3qtMNNF"
    b"h2owXRb0lx4KCcZYKlLzhNWFzB2rFNo+89HE1Vfs8qHP8vg7bD7TQsTPlMUIYEAYetjoRrN2Z5E6I7geSlj645ym7Cn4eW7DrB38/HxJlOLT"
    b"UKgijPLZYjU+bHxG9iTrcd0FRMB3+GDImYoGAsRcsSkgygJ+zaDmqiT8yj3BhEEUK1htZHISlS8CsGfoUq2wOazTLAoeGOtA2SBG+PmtuAx3"
    b"J1E5uN/U1Qd9yXtd4yv9jKy6CVMHbsxwNB/CkgzWQvmTHobhFmsFq65VtwIsIHW1e88CoXutoP6jogSL9mIGlsEHYcsqNdJus+Ug2GzKYduv"
    b"d9qARDi708nMGEE6wsMwrlqztiRfrOwWMsuHsSSFUtuLVGMABmKGD430S9zAYL11VI1zaGIsE5MRkPdAcYDScIQbYe1PSFQFmj9mFlzKlyLk"
    b"Mw2paO47ZGATStQzmu2PG/E2CWuWMaSzhZ1o/Wk50ANzDymOWjkcsmVdJ/1idbMbAGc+haUHYanpFESeaZawM+MHs4BIcjgMCaDSNkZO7HBa"
    b"MBZSWr8YutHIKpdwjxlhyQl/nHNKNBHwcHwldxn0TkVGOGNBpDdD0/LhK+kXqzyiNEHlyMeHD11JEe3ITYnPhjqeT5iNr6RVB8sXyd+PWH56"
    b"+Eq+wEH3GARqfRq8Deor5SUUKwo1MChTJasJ0KYr3VTCFaVYjTO6UlbK1yY1r7Prl/LtXivTUZZXBHyApi+O2Gs1wlKWUhaQHQRqOw4oXH4b"
    b"DkcvBatkFQKprLCljK/0s339i64IrKkvsBtf6UcVarETyZWCYDSiGUbeFPXAhfse47xKi++ICqpEHnsRTS+DahEXPyrX9CW9gz2niN+9Zkj4"
    b"5FkkfYfDVcKFZHylj81yncGxGL3oYwjXHZzwfqoy/mJn9BNG7cWXhOvWLZIzdzhQFN9hIZGF1RpUeW7bwSL8sB+P2xnbn2nCqkJ8z/UBrKps"
    b"P3vkkDT8cYjMnecW/tA4RI8kSA5/ON8/bD43ezhES2YeYVgHjXxESdEFgPh/+VMFQbISN3grmtc1vAjyHhk/2piuUtHBcVH0Qy7KWmYfjPip"
    b"FsftYNX8CIA1afzCyVvP6YtfAOpSRRvXNCDifOyuKNfXarmZ4sU4YncSdsPcjbiI21FDkoxHrij2z/AwHFKFqybKpc/OOv6yh1VEVbb67s19"
    b"QfQ/WnhBjDzrTivlorsrIK49bEUA8gXiaqSkch+F0xq2BpIe7cdn6i5V0/aLjzJJQCGebS6RWK+vx5+1/HhlAA1u2FIB/l/hAAKxlnU5FqHB"
    b"jArgz1e2VvJQTHKjedsVt4Ar2T9co3NaFObRqSdVx1Qq7WtmXTpZ/Hq18lDTaM17q4dtNBVTsvg0N+TIftc/bCOFkxbu7bVFoynIan1GVvzk"
    b"ph5L4+EZZIUWhnSaJWJqaNS47OVlG3XlXjGDAtemLw6+c45a6a77f10iLl+hnb9mxUtBoxVxCy2tlBI2owFlZexWtanUdz0SyXCSFcICKUWu"
    b"3eTA7OqBbA/fyLXTjH87aOc3n4rkCMu18cqX0liRxrvo6mEcDbVisTic6ZAEZkPKOoYwjYqF0yntyw9DqaVL+XgVaoMUU73K4ZihB6Wr2Ddf"
    b"YwCNrbAcx8N1Ua1fm+eK2wkf4ZPZKBFxpxg+dNPbgtG3DgeUDSf7U3Rm9+DrDyiIEtbDxH6lnAs5+ouWONt3+irwQzmSht8igjp2B4ofKRgV"
    b"bFq51mksGCb/Lg9UehhHZ4c0RzwnDwd+moO+5/LIvEjB33rd5LtrDAeMctR0+DZ4JxRElNBLeilHMjiuQI7+hrY17fLtHQEoEKwEROHois6x"
    b"u/ZQjnReA8Ijum6R4PiL85k0MJeTXKNngZE1olXT+XsF49Uum6eilJzDKiKHKcVzyolwbGJqYRlNdEFjMfDCboyJsShxh6BEI2u/KwemUPVY"
    b"4VnWtJZXRKB3K/IWP6fwLBCOZDNiSkymH7ajI3hwwU0/NKgGt8uBSzsuozkrPWcIF+87giXmYKbvrCOtqqEseoNTk0GP28pmDVTVQ8wXvUx/"
    b"MchVwGwzyzaHeNRIRypLgnG3RNu0mXPhraxNJRo+nVl5BkpymeZDOpLZisUIkuTVatdkOBszxyA31UCH8Q9P7JOr2y+D7rahg5teq/5RuaPK"
    b"bA5LEyT0yX98JMklV2k0JL6ifS5LlV8+Ukn+yqZO2hoanJnRA7cR7YuTlV8gaIW8twDY8ktH+tGdmRoH1BilJJ8lv3ykuvTyzVQVbRmljRys"
    b"qlc7XYWGV4Lv62Ap+eUjuSm9+GWV4qxVtYXzmOEYSMUMytQ3JW8Q/5RDl19GUhGpgEmS/GZVv73j1olOBRMnLuq04QYbYX/Ad00Z4wfm0t2L"
    b"DZneDPsDvkt2sGGH7ma0ODx8aZucVnx97jYhK/oIM/yyB3+T3DvStQ0K9wqrf4IfnWCEZaTduNyI5NdqfoYcs3kCkEy7cX5dxqXz+ArkHCad"
    b"aHSFglVFgizP2ixsZdMi/M5/+EhZhW2vuCysVtGiUn7pSHBIO6kQ7fuHVq2pjJGhP1yPK1stOIon7tA5GRONoiHpcKreDJMENJzNi6+V6SHj"
    b"+eX1VCmn4fBWUiEormr9WB1v2zV03gRqtxJQCktiY6hndWalUXS/w161uEOLcLtUvp2/nfiH6SyRwIkm6Isi1F1hH6ACpBgne6W7fazbFsxQ"
    b"OXWSXoXq8RXTn1tYxOLnVFr80Cl+2K6ln18+UhdMpFEV6aJGCS9squMn6tTIeRE7uKAyk+IPQ6Q4nVWnFCmrmOhrtT4iHVMAJ6Hbx2rTbjmM"
    b"jqSJxM6LIr5age2LVkZHUj3Ayi4JvJoxghkgcErTQ7C2aAeXb087+z6p2h738ipkW1Z8GKAsEttvRlJVTGPOO1gt1XKwWIqS2plzuEUeOpJS"
    b"RlNhX2u61tlbmVCc6ql1poFXCNWs8IpGR9I6a2UOyCOnuYJZ8zj5OmkH19pUTOC1MhJtcxLYRFNAn730YDY+XS5jyO3dV0QP6tvDpgfpQIbt"
    b"xkKQZ9GeRn7pSDp0D4eRhGAqxKyDlQ2xr2q2JbFaXYsD+SUk/YhRFiMk1DvsD6gk6L5vi5q2x9/rkLnXCjy87eQHJ+VVuSvTNL90pKoM2jn5"
    b"aBphZgarpV32LcCsmmj0CBlhLrFyBrqmFIh4w8k0QXA9mgzyRVcif/nMNrg1FydanjUq7+6DGR1p6GcGQCxLqOa/WHu7SSdCTVp2zC8HKa/l"
    b"eg9UGrVKVQ9W8yMYo6eMRBH7coWN/FKSmtaykTP/OegGB52mt8p+erkxYW8c1yB79MUME0yc+hiVD0FErNGoftrywiGNEpjaQ+DUHtkWrd1i"
    b"vvzNRBJ5HTJDCD28SkmlKH99+13Y3WrF8VZdNWnHLf8SkppkjyaQRz2ckkJw9xKShvvOZGXV1PDDTLiyOSHPK3fZgDKOr2gTCpSySLJ1H/qL"
    b"Br8VFzRoxiv9RdQItUxVJWnDr6nhSKBQ4pxw6XLMiI5KZkBJNx3MoIuVekjQjXU0RvZyxPdhs8QYzthDYw0XMF4htDo8lzT/0oqG4J1NjopC"
    b"pByjU6MVFa0hA6hElzRp3ZLVUPX5sgYr/li/J8dn7U8T770IFGWh3whHyUhFMmPgXLYkO01/L3+0TLcqtyQx2mHFf7x4+dDVmlwNsypDJb8k"
    b"oqat8ZkJ9FkBxC8zWKE2pN2BdsVCrYyWwi56eESqP9wLXUMFs+PSClZwyP7D0uWFocTxE8GXqDzIkprdSS9rOFYPjUixOWi50KdFFF53MMNA"
    b"eE2tZ+MKIcJYnwz0R5h2usE7iZLZsw9mfEeAc3RmTMtSbD7Zf4lmw/Mq5tmmXPtMjhCQX1qRjgk/22FLfyDHG6A/JVNpEKCCxa0gD/DIL7FI"
    b"1ONtiE6jNty6w/d+rYxX1IQTCStu3pUR4hujFf10idCR9XB3BjpyLZjVz1w6monmRQKDomrTr9XJjgQpNhsj1I3F6aPE8WRHWh1iEL2hR0f8"
    b"YdCc1zlQJ/qoFGljdnIwAyxN0j5bDtLHO06+hlc0gnTRh6XLsCzHwa9wqo0fNKuW75OK8UUXOp7sqFb3jregh7q5YgLz77ikKVQw9K6Ifbw9"
    b"9z//MpEcoLgxhSYbSDB8agOmSS958JhlqFRvpYHml4k0pOs32mAYMhiYvsb2jEzKiq08+49ggdYkDiuCYdVShgUssLCobLz3jIkk8pVnE3OK"
    b"D3mtUEAc8CDKcUF9mSRAgZ6J3wyzSaprudzuA3C3wTWOlx3tDyclfjDLwew4qylFGWMaE2xurxBBGgtJx4lOHrNEf++smvaOM++ic1Ukmcr2"
    b"WnWV7rLhZYQAhJP3a20spJ/lJ3zR7zcUVLSaKC/J0d/MhDmOMIVle2hIOflJaXShzy9+d1p8o7COVKh4bXNoS7QydZegj37PB0C0eQQzPykB"
    b"bD86VSiYrvDLwJKe0y/j1Q/YLSkFLP/NTUoexnDRr2jj1/iss4rbfWcCv6KnNcMXs1RJDxWos/S7UgkVDmMh/Wi3YTc+wOjZjB2sskfOg95L"
    b"/AOou5RoVvAxJSZKVGW2GcArvmLHDm7ONbEm7K7fHjY+1V1eNIqrPGSmsPZA52p3rlwuJazcVM/XCvVzjVISC16ehyUVGsq/c5OqzCudNG7K"
    b"FiSFfGiZm9EvnVjx08Dj/lo2HtKPDj/EOEaqIzYSOiczUFS1YUZDq6BYX5QblF8ekurcIUxjUe7zn349Hh7SFKa/xWmXSYfyW45my49nAYSC"
    b"iK3A+fW4IOg3KY223EoOGNo1hUqzUZGmkoMaD9fe6NKO8LDj4qZybxfly8fV7v7ll2GcgUQAwF1k5nU7QcnHqn90wBBWkYb+YERUjr8LZQel"
    b"tyUanvuITvgD88xOKiLqYGBXkjQEY6cGM5Qd3GDrTXF9Sjnmmc/wpDabG759JxluKMXtsB2tSKNmmQBUoNU7jbP8kpG0tdgZ/Aon11XpJ79k"
    b"JP8weNgrGAABNJ9WGRtpqe5C5snAG43HFpbfcjgxooLK2VarhMtsPVVjJdRjDuzdjQBI5rCvTDJGh6yfX0IqoAh+cljFR8Sq/++GVD96h8t5"
    b"ud/pSfK0PsiHpL4c/TS/dKSfoUIUAqW0bbxzMOs+Q2qTiATnqOURrs/9YGKUMTyp+gchlKRw9vxSkpZqDGTWb0uJ3oSswMSXWM5mwd533BRG"
    b"khmU+gQb0LZMr0I1bYSFzMUkJVHs7i38odFTlfNMmBn6i82hAtH7v5Pot+HC4z9vhFR5ZXim+8oo0cVlzV6uCUWRO0l4Q++/hk9vA9lUqaBO"
    b"UldZO8fA2thGTRn3TVYV1fMVXvFETlswIYDibpoJXOIReqYjLclyG0q2d2wnqq9fXhF3t27qWnnaJ9BhK3x5U72SoLDi2rmDwxFGfPlp86PC"
    b"SgbRpDGw2EnxHQHb2/owmucIPnDEVDzEpuk0Gfr91vcvPk6L/x7SxjuWHDI1TfeEae9h84/lxVbzH88pD9x67ob6pTKdtPdEl67i9ktlwkDX"
    b"6a9t42ggHhENi9ZoH84ZV+LhMkkkjg/eae6zG730GpWzDeVbcZclL4wQafFR9aOUXkyspINiuMH4uzDAdKtZJsWt1T0B8zGbyrZCLHz1hNeC"
    b"Zng0Qiio8iGL4vezm3DRxR+2vfQakr0bnp0zsn0n+o/LJE8jSSUcy/NwF2m9w5IU8gaUc7mjj1PpPqaGGaR1k7wjycOd1Z/Ze/+XzyQldqiQ"
    b"3JHJa4/lE9eHz9TScOIt7Qa5CRd/C1ZTR9Rj4CNNxR1r+Xj6oTOphAOo/CROASnPEh4F/X7ZUoOqVbjSmo/nHjKTyvfbbU0BXYWQ0Qhm5UT8"
    b"Es8xuvrc8Rjdl4NVdfmnlT1vaIYJle4Ke7hMis+x6IVmBLcSzsqj+a+KFj1drgOWHgiEaGbSPpLLpMpK2pbrxWXcH/XYILWQaoxRgKq3Mkiv"
    b"3s6QiWy0E+uXdzQBbg0gbk8IkQAk9sMrQvVfXI6Jq/BY5+XLVw+ZqYrmBqSbJyUXwIy0YDW8aiYCfLrT0fva4UsjccqSfjZSR4SHO68SF988"
    b"nB7NEzveud8LEXoJq398TlalH+gDXedRSvcx+MNm+imSWQP+Me7tginSPXwzxB1KFrc58jRlfHzbIcXPkXlGXN1J7aYOHxbSul9DVZ0SX/Fj"
    b"bZ85ZcPZ/vBwZ7sp7qj2lWq8zIzPNHt2C1I3LcgI7vThMy2VpyJxSrsonI5vfvlMUzB+dQ3KWhcwbiVa2RwZWUY0XwfF3Ml3LPOj4L+kdot3"
    b"LDdUBwdmRLPhwo+zkfa9OAEU9LvRQMIyxAd0KdbGw1Q5B/p5+UxZzifClHXdt00CzMFse06N4QXuFWgCb+EdrX8uqR367OSvIArjEJYPoeln"
    b"SfAMobMrF7iQJniH9cxQknntgNpxHAdEWYsvibRV6kpnV5Ci2QKGxXUsH0rTlLoSxptcv78An4o7JJvku/y0vC6OGcFVkjl2j5l10KXwCJey"
    b"6aStUDt/OE0/U6D6ePZVlFzwey3s/ofUNGRFSOPmLORcX7420MX6sRNLky6IWMSvhkxJdOlRZr+hAf1Fo2+wtzHi45e/iD0umZ4N5LoHqufQ"
    b"Fn5YTFqlBd6cLgU4UlcWe1hMMiEU1VyS0VwNtTXeBuWPj4QAfGriVH4nJKkKEuR8yEHO4qQVyktIOpm7fDXctXwZ1m9PGx8V5gOGg5IEo6mN"
    b"YIU5UzrciJoXGNzqwu/yUpK2iIvgkFCBKKWmGV/5ZSRl+WGGuKBKBo2sILPiG2k2kPEGMGm7zlH55SStos6nsaIndnWLP80imC67f3AZEXh3"
    b"OaHl5SRtqSuVLUrKkEqQRlV5KUk/2mJBEZ7NwN6P7wiFd/XGUqzHRbPDwwqGvkheB7DwDVXPUdVWSXnpPjZqxWuVlJfVY0NaztcZwfKpNgy3"
    b"S6homUf6so8rBoTK+p/gleewH6/S3EF82DuKfTB4+S114gL3v87iAxeLnK/bWVPKzQcr7zChWTSCSZymzT6USfZYDUA2XYJMw5UMOdSCFbxl"
    b"6+7qvdSXNEC7ieuBoRgS0UFs+0rLYQZPG8Fqf5QkXdumonYGnDNlbxWgexXnmERRl2PcPlbV1QyrzOxKgF62FKxs6tzwhSHSRjxBkZTxyks7"
    b"Whr2DNGjQ8GsRCtUtLe+IwWdJWNQXgkf2tpAWsYTYntGWjKKNzO+c3fKqjy8r7ixGOXlHY2pRZ5MmJ9spfv4rOJlOlPlD40+XvxhEKTLrnxC"
    b"4+OQauz4gu2j+xeuhAZ2o7YSd4eNZ02uopxo5fGZo5UNFpWHYVOReuNYynt+zGywqKTjRRq7A7GXWw5jK5WlVoMYABnt7D2C1Vl60euGxjVB"
    b"GqBHWqLVCQrUSn5mLqOHUKJaS6YXzVkTyUAkZM+lBzPAp7WWt6n6CvU7N7CmvGyl6RRjE3ebDEJZgxXQ09PtD5p9mpbDupV3nJGghhCeLR3e"
    b"m8MLwuXIWUETZPKoIKf9Wl6q0o9SgCuVFWCWXEGp/HKV2lhehpnG3HQ3G6W8XCXlxbfUCL6aUZRZ4YshImjZfWfyOJl4xNfKWMpFX3HQmKYE"
    b"mZfSgllG2UKsFqHPHqHu8MMMiydVbOCc2HND7TRsfNRPtINvdxINNhtOWrW884x0OnnBtIWR1Cw+DYWoOt29SQuJ4VI7nDP4nSX9HrAnSC5y"
    b"efZn+WUsKcMMlJzL102Aotbw2TA/SQKdwmcTvIrutn57ecoJQ7m8c2m/g0xAk97R8lydoh4Nbe3CYp01nE8jJVUR363H03QheJR3WNFPl5DD"
    b"UokV/iIkVXQbJJZ9sdGUfqsa88hVSRKPWEvn9gmRqxGPltBAsHf4WWUqOru8zKMq6Ep01+hjTk+vLe94opyqixVIWNo0CqMVcOfaloQ+K+2C"
    b"UcJ9YMyjJT1QXNkUc6HG4D30wzxSIVpTSqRhPLuHsNCYR4qQ4Jv+DSbjL7M+rfqkJeNVIbfuz0R7gSbVmdGAT5Tbc9j50H9SafTEM9YS4LIl"
    b"Pmz44o85afKAmKUXF2T6gSeVdOaw/C2HbMOmE31MiLtpQakY2aZ8mvxstCEJi4lmnY9cjHukd0xLPAAclF1/Mxn1qMpObSg35P/fi9pmDGUp"
    b"FSAiuwQJ098dPVgtJdYVKE+RPwVyYkYrAJyHXp6yd2wWYPNmQLENd3cWEp8vMch/xhlV6RchRto0wGe0cAv2J3+ZxR1BKveaiEB8RZDwtSA9"
    b"uUpp005r2B1IYLqeiibFDAiirPiS86PDQnDeF1klN46svFSknxFSMyrbbkrwrhlqm3u6pj3VKAER8c62m4x/9TMuKtWE6la0QvllItXqc6x2"
    b"q7bgrvhk+mEiNY0Az4Wwb9UcjLwWtr41YwT5iSLE7eGs+aWQZ0OHZEwqmPfUSMcpCGlWt2aMFJbrIpHU85vO+/uEv7/icmLVuCOOMSglLL6h"
    b"2Fz7vVB7xCrE3Zk9A45U3gEfjVYfCgm1BbPmMc+4xGkZQbbrO5h1NximAhfE7TqHxXysrIqtgcvmh4Fl26PZ9GxwQH6pp2jCBPEdLV8Vs5W5"
    b"1NtT+bIigLlozMCxEA5aDa5nWB3V1+M2Q1ZAHfQB+Hg4ArJFWJMDUPrx5VubaK9EXuUECZuK2GmFIzOeOo2LGtctEJ8DFEpkNtxoSM+5Zikr"
    b"A6+xcrAyeXJ9WOJBYuip+Njw4S9pcQf1yXX9PpoS3ssZf8kRBYE8JjMk8Ck+zYCHCwFWDh+0dC8yhdbVBWMsgF1afJXhhJGhZpoIBbOcLE55"
    b"eUo/1TW8Bo+5Q2V/x4ctH6iCSkMXF/A9Jf7u/RnSjUFbot2HQRXKezMbaKQafoULMvT3Tvijy7b5UsQV7I+4EZVUIqAUat/ADEFfD2b4SFIG"
    b"wD1eCZ6Tdvi2RlXyn7Zy8wKXgI9k5sNt1BboTDweEHWttL2ZSb9o8wughEZI8qHKGeWlKmlxKROFxw7QVuBRealKfWlPshMqzTZEzsEKMIrk"
    b"zWhcFfQ7R1hG6+YItxECwBePsqFSVcM6ngCoL23cZd4hBp6ND3PiGNbuy4m8lxs4U16yko4UAzaFDgi4AClsK+MqyR2QwZEluFJLoSwyX3Fd"
    b"HZ5DCpIIE6oCbR6z5rIMm9VJqODzJiU+zFQeZBlPTE9da7RN4zKa5oPUOkU+G26thEL4fEs3WhRdjFgCD2GHTWwRkFQtbXoAwaNWDxfVtBBI"
    b"lYiQxQ+K4/cIl47RlVRgAgOzibIBTpxvZb50Jck1cs7Ms7EwLQUzzBURZ3CuOwbC0dRlshoOJJl74/t+79hQWKbKq013yOsTDg6xRQ9WFv/o"
    b"QWOR85RGD8GFsZVU+jqfT3s1GU9EssMmfuYmKdIGR4aSfdud4WHwPEqPxt+jzmJaOTjHZbK8EpTkxqOuEmKIERY/hzE8EBDYPLuuhDjy4StV"
    b"0bfI1KW2ZDR2hI2vpKqdmSS+rCM8Qkyy3qqx7HyW1UvQ4y/RCvit5H4YjZPLCLrDDzMEi6Ia0mTwIrqEMyxjqQ5+b8Pc6WG1hGLhQ1bS04lL"
    b"hRw4ZnL4lGE9eBaBMCeeUAxXsEIguUzbUu5BaJDQkFgoZqxwpo2uJBBheOyLO9oQ7ezB71gvXgoq2EgUT2D85Y5m+ZPlxGDGCzF6wCnp7pft"
    b"pz2e5VmbfxluNF/J2o+yTdaH1SuZithlh1c0slKRKB5YxUGY2BbjauMqqdO3UayFKhxO6bi8VKWtl2eZfMOAqu1rjDbQSCH/aE5RNQVqmzm8"
    b"odWX9PIsiRJRG37powljKrXpOoPUoz1+uIfq6Uth0nsps0xFwnf30ZURmrSWhduMyskoA8z4ihiYLUWHBEVJas30FSLA/QxskyYtthU3giCd"
    b"Ft/xhFei+pvG5Low8IlxVxmbQfxwYlQgHp0CMGc/Kn7y0Uw3a9MRbyGBtRlJVZS9Uq0kBZXGbqEvuZ/yktTAMHSxsNkKV8zDaFr6NKIqmmOY"
    b"oQlgjKaddfW1dj3ixWSMpiW1VRSJ6VmYiuvinV/G0dt9jH/4zE7eafob7W+yUjZN0mi5/EysNBtTqkE4cwUQmwH12ZL3WTOVuh91fnnN7Lsf"
    b"mIB1pTsTlBpHClY2Olyj0cJDkE3zLfxsg8jpLdmozZURsbQarLonI6XNg5ozcIclPswPYIfVogFtaXqP+1CYpBQKMZ3Bkz+Hz2cfCpM24qD3"
    b"w1iJvHyf5ZfB5Fzn4tGONsMzfGdTZGguXKbJn2NPH8LCChmVfjFQPlyn86EsiRgxdtGNdLNNiAq7yM641AGAhCRdj5WTBy49lKWf6bwea9Ec"
    b"H9X9xf2MRfpRZkTqRKrFeucvuw/9aGm1Y3Q5zflD0aGHn3ZiCx1FCFXPRYolzVG4yktbWlLDxE4nuBMQn67m8LCWquavmYdLWTrlEtFnKpLT"
    b"qsanJdmMk5741DA/swG6VlO0cIE5bC0+LeavmKpDTztH3xUWX97SEhaGzValTz0CYuGdwiROLQ3WqMvoA3gPalBcLZkmyGbQ5NmafNiUXyRu"
    b"8mEkT2jFVOTwyyARrFadR0ln1ABdH+ThLf2sLFdOZVWwnAkBQGbIoATcBubW1dDP0DpMYRmPq1HJWUg1kNCMjSkc3urRwJJ1TKxznUuJN5/x"
    b"lpSWj19GYlagntX4sOIVI1MmKiJy51C8eXhLRdOTMikiBNnMg0XeyUg6fTaBuTWIf5B9WSQbjviEW2QG/r6IA7XmM6+XtjSLmAHqX6j4ub69"
    b"5HZ1qQy6Heu4YNZr2FnQwWKgGuJ9wk8/X8NZPcORJldJoW/CMDD8m/5Yo++vcBdoXhBYOIMLtWew6p8tEKtUM4n6Quk6+IJnEFMRtRMLJBt1"
    b"FXb4aIZM3kkdeGYFo0yf8FphRIEmh4tRcUYJcOUlW37AQbcL3WjiVi2hM/TyltT5nhiPfSo4njUsvqVDtbufRkJhAF/6G82wyVsOGvSaB80r"
    b"Ov58R6v50b5KpsEsJkpWVZr1sVqeHwhhzkYKRsgZajBDg8AZ0YfGVOMaPhmAPK5qRlJro4ck72UsuWJbpwY9Vj4ga57BSFNrj5vvaWAcc3zW"
    b"2fVSIyq0ZB/6eyfpF8mtkmliBf09NHObEqCo14Cprl9/8vo41hop+BqzY/g29TMHyfMWeIyGzUyWRLMabecZO2It7RX+8BmSBF0+yTDqLylJ"
    b"G9w4cTcQrWAlSCGuvpOLWs8OpkeCpWAfSvPrsVonsc2e8EMys9nNJqsvJ+lHcm/wfSpNpM2OiV1fTlKWDAPDgwa9YXcImfrLSZpyFRdF/hUU"
    b"2+LDzlHvHlxwUbq1nR0oOMvHqruqEwiidwBxraSDRVZAmylJJfF0zorK7w6raPqcyi06Md2mkRN1axZUX0rSUlpGnvzJhp8lVN/BRVUxK4hg"
    b"CiEh3cXzWIFWqjiS3GXkBNKP8MsQmsijEv+s4YnR9XdGkhZpAWMdjNVcSkyvvzOSsrhZ1O0rmWFMcw1mZxGVANIGfzGMfF1xEfenKsyys9Z5"
    b"xeDpHLbiCUscdbvQVVUh25LCVzYET1W4JAfXFUWI7n6XsayqwvKQ57CVgw48VsC8bU+voIEkmG2RcjDrn+akiKoMGAKXOL7i+Dh9lcbLAU76"
    b"jkZTlcNaXjxSOdOdREYYf6vEFtVUz12rwfUlMH1+HUQPf9ifP2yuDlXfwURSbIVGIc3hgfPYYe1x4eulh/1Bx+XkbOFk2pU/u1cfIPFnUB5a"
    b"tLLq1fAM+HsFYhTKmMGs+FmUGBvLY6uwpcNPO2ezBW9KyrFW5FzBCuN2x3RILYm3HLW/vnwkbVRiYA/NeTT6UFwQ6Ll0J8xEwwVTcbJJ9XcK"
    b"0vQyTTejt9HwpQQreLip1yYRgCFT62BQ9SUWrabudEicNpxoW32JRUMRokKTKBMaKy1YBWmWiqmJm8xy+ND1qdsq1BbEb5rvtJ3iV/2bTKTA"
    b"tSSLj9FaYRmzTeSS4A9TGRkzl0JYVR98ilKiT065SSS4O5xzfblFKkeHDI1mHSPSzCtYGRpYrJZ+aSfYXd/BRD+ONtx4eItlYnUEs3MrCcsN"
    b"gySaClSvYHUciIpqIYyolOad5Yhf+ksY0SQRLT3cm8YsEhhS1XnRNik8fDDc7MrGLYPqPfADCiCuv7QiRQKX4xjvYBSLA1N8w/lRKKrIghY0"
    b"dONONFKRlKSQ8PH8qb21KVdfUpHuKADsZQRLfQcRac5fcFGm+PfgnPUfLDxCHcFMePn2SOUOLyxARx2jxtoOZk//BpeID8bagxYRhQkMmyHW"
    b"qomo9mC23XABvMlk4Wk3CLW+fKOfrLg9gAlp39d4Sb+jjjRRykyStfq9d/ntEVhRXZBzVZKOcVr7y097FP+lZkxRAFbkRAwjPm04hDlQ2bdv"
    b"mwfijBqswORQDRIe9JYxDODLs6zpJlaTWc3QfOxh+xynsxVOfS7fO44Jf037F/Vv/pA6uEJVxLN3mpY36i/jSFlR6IF0EmhG1JKDWfssBZue"
    b"3XerscXmDoQvZpg4haZgZkoml5wVmlJ/GUeqMYqYlCp7APXN+I4bx6kgSZnhdz+8omI0Cmf58IqyR1hRKWus4FONVrREfAp1k0434nKScvWd"
    b"MrRE/bhUrv3aYDlfkDBekXSqSu081AQdhi9GC10V2SDsUSt2We3BavvZ8XCI926vcENteTPrADf3sEUjDjH3ogQrBBLiCFrmoedQx1rhcxnc"
    b"vquu0CRylk08LPEVTwhdg/YRXVOthc1orKKhd2CXedSosY74LNyBWo6gzvb9eydyUIUqXHNUnzJGTfX/OiKHNR0lgqbx4S7yR78/nGQl9qQw"
    b"FyuFn2I9Xz370L+adDz2lxUozdcfF6eZ51krOFAbMeTuISwAhYhrBD9jJKKqQxMBdKZthMAqWu1P1uJPaRwhomuyw9oDXJb3csEeDSWwGcdh"
    b"z9oERc2OEgfoJn7rE2ibMHSuy+02CNVZsa98UfFhEU1X9yxU8bCCpr+IjEWkDQRroVAUMHY4IQ+LSMfV2E10e27A5fqy0cMiGkvvFFIwA6a2"
    b"h7KijSb6GEQ9+knjCn1MbKCpQFv9HU+kOncoqlQVYUnh50HIenfXRiBhnz2cWFD9HRiUk2KEB+XQGXGZj/qM3VMU6N4Z5ZS/5QQPu8e1/DEr"
    b"qxNmZWiPr/6yezQdTotPQKrktMjM9NmXA3OSiDmSQX8CbGLQz+b7yBqRJDO4fJO1/vJ+qrY9uUAAaKAT7aov70eSb1CVqOuZAI3qPVihjKzv"
    b"2EmEDTFVLLMY70ccK1CwBEBJ4K8Vt/w2NKjzscmbZm1/6O8hOpG2Xhos24S6sU+25zPwuUnfVwb5JHBD/Fcy4k9PxT2M0OZtRLf98n6khXjC"
    b"exHJaN+slgPngX/Ar9i/ODfj/RSuHJ991HmzD8Si4YdBxU3BC1CCJWBbihmOsX62nGJA+wnI1L4kds+Aoi7XPxi61HMPUkr1HRqkOs/AfFZS"
    b"bEn1yxc7AUpTxAOp2BmIzMED60v6+eni1hD+ECqjzhzO/jOhSIWsUuG6W8Yoax/nPTOKZpXjCAYTqSkNN328vmODNDoCeJNAaiaAm4IVOJwe"
    b"Wr0YzNG/Pav56WnApd5BtZCnC+HAQ/uRY4Y5EwzmwPbZYV/Z9A5FI2YWp3ieFg61DTVznoYLmDYZLgezaqM3ZPUT60uBQhvfEXh4hYBoCryo"
    b"5fhrZaSfLZcs4BU0DzStpXym+pJ+anVGFK5AXHPPYNTd4ECbfryogFaCIzDKj3LrAHfgxTgbeqZgBUao5BwQx7k1iwxlDV8EXq9y7fLHjGKJ"
    b"Hi904/woOtOYMJykz+CsbGjQlHvZyi+0HjMHr2OUH2VlIwSkfoTBEGqwQmddAaRno2d/e70kH4lgQSFaNCGr7hCcPySfocDtQbqgz/i6FT7u"
    b"cTSOnXIC3cFJ6bePaxC14Oap1rZnChf4euZGD385EPwrO2x5/RtJlIsD6Wca07gdB6++LJ+fqujy7sBmNfTTbUyQEtpPvErTlsCxUsGJ+rJ8"
    b"qtxE4Pt1riK2UGNZj4Rt2IAMRT4bZoRPbUDcrO84WXJskiLvNbNR9sMhswmzN2kiw6+VTQma3oh2VSbwBRnVzyjTUT9ugmNiKH0FK5QpqiPQ"
    b"EEIKNXh/VT7ziPRmANyYWhAdir7xd7l4t4DKtGk87Jf6i00IUkhCyczbsxmz/oMZx6e5avqk1n3BnfTFKrsYEbUeGiwJZkEOSw/pOym+yHHG"
    b"xTXDr7I5tHW6tgD1LxEBlPC9clBRQ22O6yO9hD7ww/AZ+p2RXPN44xRybWP4KLUNCMLFs5SdnEF9CT4fE2Qp4azb1B+Vmi4l80B3hHQ9rLCJ"
    b"SXXl7E8FBOyQFj+EnKp8qL14EDzgzL5h8xByhnIjcANSix7drWgG8mZyuEEeTp7ml3c8LkLpUCjsUuUKA3FdNw8UGIOblb2ar3P+sXVqyc37"
    b"6D+2ToUElFvn3xFAOBzVB3YPW0dvOyxm4RKT09moL1mnKnQvZ5mHXqt3Fe+4oZqH0y6nMg9S5Rp+HAYZapdCcS3cESCr9nE6EpXmwtLfM+UI"
    b"hydsjN8a/hA97Jyzm4Zr0xCAC+9YazBDcUYbSYt6IBXqYyt8+owJ3NU9axJMpCWPxXpm/ixVeBa4cUVJOocv+8wtXK44dhOmWolQQ2bVC68g"
    b"paGbCoyquPvgAqqajcYF1FW7b3u+fJ1RPYnoBkAFVcEaDoLp1srqn1VddCpR3girb6mP9pLKIoW9gnHU8dQBx66yANDhJiBRuhUvskKJy5UK"
    b"M4Mw0LB0wcXD1xGHSOPfrbq8febzzP1x4XdjxeCKIYOjBCvAxbJTIKBdlWpIH1+yjjODPDE1M84pc7Cql6yjRSGUpBtX9rP32S9ZZ+TsM4vr"
    b"Z2zufViQjF79dBIVjZza2MEVPmSdIKNBSHvkpO7ufsk66tQSZIyb5Asr/LLj1FTGE7kPYZYwdz3HV+yfpQIEOFWVFr98swKp1LeUCWw6RvKQ"
    b"x4eq85OL719nMushfXq4OjoetFA32OaOpXBh5gf+riJLiUEHhhst4UPDx2lKnTfNAzjveP7ThWnv1J9clpvzQd0vTBxuYR0hBNWdY2Sk78rf"
    b"njU/XRycyRJeK7iqGh91QrvsUREXDlRNNzoux3Y93pIYRYsz5tfwGfkztYOaGHrUUqxzPzwdRTyiVHIDo4o6vQOdPzSdqbq/RC01QOzyyfU7"
    b"XkhS8iLi5hXnr8dnmeqoTzLoK4PIlePDUBvW9rrEUYAY5fCw7DSGqahrT2q+Cv2SdIZe7MIsr+gwuGbZQ9LRfm8q3INGEJVLMKqfnt054SCn"
    b"dV++e0b9/MzkuTaL8pIcumT51fPX6Tud5q49/rfUYBaQL41xaYa8XfGHmSZ09yITm26W5ZkW72AhnYeLxhWbYRjyCmbIC5X2uK50rfWJsy+r"
    b"PTSdqmWeraDiub8cMYjtluouv9pd4PtAdKf8RZNGSfEvzo+Of7PqHsXfrX7Zb5j040srlNsBA7LCeTjhT9W8KXfG5kOoUC7u9tJ0HKOXuxcW"
    b"Hkvrvr30HRckAJh5WREFRTRxzO2d//Ojck+YJ0yfEpdAjk+bH011gZyhOBe+aMaHIWDdvohLKOq9Hdmp/TJ7HD1UC0BzOUWw9lJ7froqXRz3"
    b"WZMEuiX8NIQyqj2cEoefz1EawczPFuW5YXjHnb8s/wllsusBVQa+F2UQtJfZowOzExXaLd8eGqG1X2LP0GYz1B6oTlIdqbG9439+ymiOY0u4"
    b"iV1cgNxeZs8MVOWaJaEW99xeZs/WBi3uxS4QofjB4I2y6H+mVgRWjuw9LCNwNU6apNExO3eBiwfbO7vop6qSUuVNZX2kHB8Gry7frHKNJ2PA"
    b"pQhZtJfao4LhqW2G73Euda1MtUk7tFWwP6m6vl17+TYG+dhTK9LtZdV8LBXY2gJtL3nmY4INVfsb7SXJ9OSPfKertA7NQto7HGipo1h8U58k"
    b"bSuk5bFCxpO9uh61EKFnFl4/Q+aheCm/IRCfuYOVTehcvgJOoepweqDtJfLo9EvcCItgSPhHcrCan6Eg2sq8qwI0727BCu5WDgbUZKiF2CGD"
    b"FjZCRs+seg06ZqQ2rSC13zlETRMljLZeUttPYfGR8jQnhFJJrKVg9k4JP80KLSr7NVky6ZH/DxvEtG/1RJ2shAraNkY6BTOMpdBzKD7QwAvx"
    b"HacHs9sl2QnJ6Ebotpf9o6UFk0xifurQILUZ2+UkIuo6Z2cORE9uZEX7Zf9kJ82RuauF7HbUYNbDPd7Fw+B4+uv/mSuUgxQX+elUtMraLv0n"
    b"u34deUEk7m17M9z+q+jFtSldQnFBYQjtpf8UXf0THGa22sHlGv1H8UeT9YZQMvFXpHF/+lTpkM1gP8srwxpau1g7/IlDqNwJIENm8zO16V7E"
    b"MzZfTG8v90e1ZUx2mfKZE2H2FKyCSMzJBq56gk3TGuENH33I5FASjYYRLYfrbC/3ZxUfiLJCVB2aSj9WzSvSjEFJVkZk2MJymGKAazcTZGRW"
    b"N3Kg/Y0Ucmay9KZFGZ+FUqHKI7F4Lqou7dsrIs6QpBOuisL59OVWqlamLSoHVEV3wVJXt/jGBtKJhlh8VpNorn/TXm6QZlJE17ZZRjXcZQ8z"
    b"qEhzEGAkino7MMErmJ0gryf3sEU94Jy+WT0dporhLz384XKz7HHvEziknxzGezGjE1W9wZP4ZwiW5WCVLep1IpCVCY3xLnjYRDoXHQwcbssg"
    b"LApLbB2m4mTTupbCVwpWwG2p9izmehJ9Y+YQqj0DjLTjAeQ9UUVQmcnBCndBDSpyRAU9d0GJv2w5gDqS9yklBPt7JrevOdKgyjL9xQKSnQOs"
    b"0LYCmmqEbWWJigrtDFZHKtCqid/lmSPiL0ASFMPUpvhhrKmkORi1/qxSWYMraI86kh60xDJH1pr6YoZ5fCr8JHo07fyTa3urk6q4ZKoM0gex"
    b"hpY/S/23r4xRCCP+YXeIG1Og6pKf+VqBsYmULpFwqTT34fuDtR/JwQ1pCNJETWGEf35BJN2JaZEC2qozpMO/DCIJcjPPfsXEFO1dmln202mB"
    b"eaO2INgpPoR5GERFH9YTix5hTLTP/d7JRCHIZYoZpJPCV7IutcL5TqxGxGecoBXWEV5DA/HCChlWdtrxp0H9WGr7AGtxgSC1EMcYpSg7uPhi"
    b"F4UbeIQFwWTVGn5Yl/C9h09tbWqtYZTMxFcD6IT1wMx1FbcFvZSadaN/WcUyPBq4iU4V6AQ5/rDpZwcwlxVmrSnaof3OJVrTbatCzTqvjt1e"
    b"StGJIfW6Vxp+Tgpyai+nSG+HyvSBCsDkcBf6Qw0qmpdUKVZZ9tGCmc2q8V+a2pCImWYOZv0z5nI/bFF9H3fACFYQGpzNAXupSLHpgiAz8yDV"
    b"if9RM8zAUdObYbRZ8h6Eit3ATMywIJiaqHjgLgVGKACUHaxKCD07R6wVSMJUghl2vhb7E4H1q00pjz/sJPIaVC9Xj49XykNB6hpFyhzoWmgM"
    b"MplZzc8rvN8LuIJ1PeMvA8TfXaWVHHEFlnxWbwYCZPWukTqRNkIr7KvjQDQsTaQGaRCSpt3t9jKQmnTsDB9VqUIeq5kvAWn6dJK89xoxVzMC"
    b"0kzdnU6Sv0Ibf8XlwGSJ7IMfOtPoUIW1hyqSSvm3RdSFikvcfzHjH5U2nIurywUPxj9yPr4zOL9ifPaI/zo+0Xb5IzlQfHVffHrnDuk36psx"
    b"AZgeU0cwg6Rmc1abHtacgHl7+UdZj/Bg+lsF8t2HDs/YoeGUSUWgJU83SKK9/KMcSums81ZXCIqeqUNju3R6E6ao1pBOT6vW6s0whoDH2gj+"
    b"wuhHGqRAKuI+qvUdkrb5To2vLjmgxi/y4hIW8ekyT+9kNpklbUy2l36kw5jxnakT3noLNe/54FOa75k0lqKb4VY29pHielGbJCsINeUcrKoH"
    b"LkDwn+AE2xOr2ks/UuERJJa37NfQM/GxnrGPVOQGqKe7FRumlqX4iuuzVEB9TrrxGgTLfPXUuEdaPDVo4d/vapjB1IOVdXW8ZsctIDRUn0p4"
    b"Q+hE6qTAxPJfDUVG330x6pFruAKJfesODcWzVoNZO4lHcdPHrvdEYSgUW4x8lBVCkzcvIlyEz6he8pETLrh164Y5XDm+IC7yqUvPOjwN+7fH"
    b"Z61PzdMJn1wiQQPi0/dslo1bdDDfRr6jYUiwj2vWo5XtkOed9sba3x6F3n9xKKQbUzaIT9UWrFBXaB6kRosIjncNqwE5yt6cws0NT9ruLdTv"
    b"lk1bVEh9ZTBi237QaHtZSPqVW6cN1UEy2GH3WiV5OMGqmwV0MMFneFSUnkXl7RYzG1i/vrFrJCSFgONhix6Wi4J8HiuEQiOAmec18/Lr7eUg"
    b"/bi1T4zl6pA37vEdoQWhVrr2eYUK9ENCUlC8zWAs13e0mHIYCWkoCSIzg/lYlRCHbqskj+2FWTL5qaJIv/ZykJaiCgeN8MSzdjhiRkKquhUX"
    b"zyXvOOt+VxkJScfLVZlL3qHoteOz+kfQE8ZVuq6jY7fk+KyFAldHtNniH243fgv/ZPc1yodcVJ36HblwxNQ1fAcrHU8vUXuj7YaKog/tjVw0"
    b"ZKvAJZIPB0G6hsWBjowOH66bylstKNS2X3bRVLe1eVhRM+XVHMxOQlB0HDBPE2igBLZotT5FRXQB4LrODkXDGX/YcVsqYweY933DSsTQa2W6"
    b"tqqrszYV7qr5yLAeJ05SHhB0fikTRm3RR9FGVppVtWaZmFiB4BthOYpJCKqCYydVg4qZpf7eNa6S9hGh+0iviIJIXPvjSZpIbgLjPDmF2yHi"
    b"MaqSU5UZQorYNWBALhsJeYu7//GH45XN7r4M9MdGqq0Un08+bCSd6QEhkAuvrCbwUYOVYc6zm8pNuGdAqXswMzqSzkSfTRo4K7TjYFY9BsBA"
    b"C6r1WsOKZWO7Tac3SlG91YFnMOuuyQS5FS5TRHDjS0/qUp+Hb6DSgYkDxJ+GkqVAeypJwZtsU/VbCAyZ5Oa44mFUgEE+V8IuMSSLmtXNUuK2"
    b"/GEd7dRnLyl53VlFzTWuo4lJ6T5PLExUARLI8WntXB7FWRUugBWPf4HV/GgfouBmarJDStiPJ4DY6isgJTslM61xGfdn9uQ2CBEUlx8P3F52"
    b"kgQCNhuBMsxUvhxdzBISpejzX7Q5MLLURSrZcLYKz7EBppUe3MPnevTztbvSqEWIn3X86IgP6/46hnQ2YZUhqORKRg89SdtNqNYRYB13dc3B"
    b"avppjxC0JiA+aqCuuZoNZjukPtf0RAP176p6DzlJBThOaLHZDJPeXbnjYSdN+dDQyiOns2uAVL3spCpAhbZ4mE1LNGWNzEyBXL412KM3AgbH"
    b"qcanTVewayjcE+ECPjpandPCx7n1IS6/hHr2w06SgiowqzyUYdYv3xn5kQQMGJXKIw9a6EI/3KQuYSfGkNJV1mILMz8gW7lbUDmgbsfa1ReM"
    b"HmaSki/7YPXPurz6eHuJSdJcHwKMatlPvWgvMUkdInCWt8jUgK6K29AEGuSqHYsBAHWv6UP3bEL4P6K4VKDblmnpx1czH11j6lvneQeh8fZQ"
    b"k6okABP0intBWHGqBKvm0re1N9M8F7r/I1gBayAIC4gQULEjpZA22KxYvVceZfObchuWawar7alaC4pwVLxc3XcE3hFCglPZjRXJKjQ1eliP"
    b"46eaXEe7dB7ZAVGoHn4YyEnSGjS/NIXBWsIXs3yIjzOavnSlA8mwwu6wwjHHRjVRb8MAOMkXBV56UmeplmryPYQpxirGXwapMbHqkx+2Yhny"
    b"pScVRmVUzFMbnGQOXynNj8S/bKsKVlPj2Ggp5a390pOkumKM0JElNnIIxIee1KXCuqd2PXFrhgWBr1ryrHl3xIf+3vhUjoaqjTpP8e9th+Cr"
    b"9nFpWsaMgZ3Rk36ESluBPyc5iA4ca9gFJwSSHKsWAjXY3BaX83SaI2SzhEv4w36iZ4oi6nk0+51JkqJkBdmVIlZZvjQGjeRgZSELWxGO9ZeM"
    b"Ov4/uq4sWXIbhl2op0r7cv+LxaDcTwDZyV/qNce2LEsUiSVEGUgy81MDasqLnANJ9ktDksGim7LUz2kCWJhp2PEWYwfXSlkESkLhJtHgZhR+"
    b"RUWM6jfF55n9ZSH9q00erRRK1RvqkeJD0L8WQ7x3mkoE1T7xCncYfQjmMRKyoobSKXtMVVfUE4Xlm89J9vFfhFaFzICUOfpLRNpyMfPY7FQc"
    b"yVpT6S8PSVoSFY5vlPhV8jOnqPLpDAOs2EgplQAwd4T5YctOzW4OX1pvg6ZcC/MD/e0i38uqdAxpOEPt8MaAxsky9p0VIxqEzUp8MMx8zror"
    b"BI/vdtaC0WJ/eUjPgiqzCl6tSep7KzyZtaxkbYT2xu2ENtOud2GHil04uapqxNtwyp4thFWVl62gEV8gWoMK8VwhCk0QN68aaSs8q6PrFvSX"
    b"D/VPZLorqo53s2hz9DCJDxl7cD24ohVKN4mr1Rhmwl6SKG1Gyz4T0pXi+0uiEk5wtd7npqilW0J/SVRSvLSNatK5NTs8Tv+SqPhQYZ/nzV0a"
    b"6mM5vOpnkZuyfgNJs2jwl8uuThQQIcmtcTStJhXEKWoq+qICs0FDjzVphfmRrRTfkNak8MdS3z+OH1OkGJ+uWTFjhj/iYM85vQnsLGrnzhW+"
    b"3+NFmOXJIQxDParkmiv960JUZDnLib+nVZyqbjfeTVEgo+0JhZqKy5Ge+stD+lf5AGE1Tu7JpBI+QyMidVmX4DJCnxMUv2uMAopUX+miakAz"
    b"PEW8xeHwfhWMH2rAc7OMwrZas1ut7O7+DVJ2fjEzGlLRWxQiY4Ut9Q4PlrMrrlZU3DbVxPIMu7/RkLLcYeNEwwoPe4SgJ9EYskVOYeUvXyM9"
    b"UeOzZSGD9SUxE3ZzXP7+0pAa8+FNf4202kxcJsxEWJgxj7sC80rzN3vLrv7SkOQDAxD5HhIb9JdXuBQwv9xbqqAIU65WiVVHUc8yxjDcJ++c"
    b"3BLHTtHDEJpenBxTxs48oyqcesI8LE4GxIRr6GJY1UsNUabJJ2GrkNb4c4/zxyCi8itLB24x81Y89CBrUYDRSTI/n591Ahb0rrWi/iUhVT6A"
    b"VZzyN5X6IJrjXpmRkBaX26qZ2+/bE0fLpYeoou3cCm2xy1btZs3QQlR95i+/aGiFbum99pdApIdC+CsrIrB/vYkq16ArUAb31Dagt7hGuA0A"
    b"2rmZ+WS/rEYxtheE6i+bSDzOGwDcF+c8sVD9iEJeRddqaE3dNtyCd3kNI/UcRCSmspLj7CN+54dKNBgy06BGcstjE1YX/sD5+hJNvthuVKV9"
    b"zstbcdj9pRJJKa4BRVepxNZrmKPtsJxZkLzZTvI3byYU73YNYc8cbRL17EyXpTjtZBDG4zmGLIb2NXjz3trk3JB7CzMbqt089C03QlLMVaaW"
    b"4/uXYyROhQ3Z3OWwrierCPtUs+WBOwYNL+Jy4Be8N3t8LuiZcVGtQSvrInTWky3++GQNWTJd1B1EJE8/JqLZjFQJa5lKk4ulCL9h3dTkuBb3"
    b"rHSMBlpYS/1U7CchYXpQQ4J2P5Y5Ac5sIWw4Dl1TONAEJNCfvw8ZSXy87HRf6INeO2QJRkba8mjmU30no+2u4R4h4M+HiYYi2iVvT7B5ShhG"
    b"wNlkyTGjqnst4D/yClH1I8Jktu3eg/S08mmMah8Z+mfXkdVtjZCRHCJS4YNLq2nRxJ9wwv1xrYVtTFYPJsnNTiIpFLWfo36Rb3NSq3cCxxFn"
    b"R0mqjt0A2it0Lew04VpQYJH31UUJfqK4NMMERuWDT8NtcJXyWXJ20dL6ieqKw2pwIFnJbXdGPBJrwrbFqGbhvfrdzohHfK5/kindf1DjC9+G"
    b"0RgZ0dsGuaZi5nlj7/7yjrhc1IYYdE9sutmtZ8MyEG7SNjDSKQpC0740Nex8xbmwDcbdwye8KPwLen2MGDR16kOL9i3H6OlfspIgt59RnJTI"
    b"PetSDrmVkZUat+86ABMUBQrmjyczrX4OA5P4dv0mEJP+m3rJSpOjcpWkZu1QTjSuUuNCWDcO0t/gD6TiPpEzrlIdcoeCs32+/xm2VuMqiaCH"
    b"wTRv5XJC7q3Ha5nxzuZRHOx9Mn4V3caR5JUFzU7cdzy6p8v0l6zUmnwug5PoAW7vDC8abZ3Bp9sGAexbWRhIAUd406jlbl3RJhckBjZDX4oZ"
    b"WGU+yJVW+jHIT/6SmWb4JNyDl1bsOy3cCfBsUxaunUhUeaLGt8NnYRzp7ROYewyYGWJo8RafV7MlgcmbKbZjEOaMwlD55ipHM9mUiwbdIxYD"
    b"jJQk5lLNTG/KPSN0x6DsLynp32LwtF1s+kXZWEn/lhzK4aF5RUcHqma+YXNskZZUQGEpd9OIASxdziEMqU6Vs6FUQHupcW14eUnSPoPwBFVA"
    b"kZvUeDXsAnJYRsk5EzsmD21n95eZNDgdqxMKfAT43yV8Q0ZMEgncumBnzcfX/OPJnlzHjT7YQvf4avYl4cFMq4HrFHDmux9JR0lkxyhzl5Kz"
    b"Msr/F2YB7tAMw4E+D9O7rCR0OxQdPm4zPhi27e7OqHex7I0o8DcKwrlZHmyzBV5vnpDYX2KS5s/pSaxuG7PDybeFTwQO0PJhoRN3t46OiT/C"
    b"xH/WJ3kuK/zded9xSPOr2nFF0lMqUIQ075Hw9vhgEyuNzns+STe0mHZ4Y8h+Gp9uq5potp6cyEp/mUmbcwsT2L2whQZf8RYeDSesIe9simqx"
    b"lZZ2mB9W7pnN3SMVssaPlWAdO7YqhazC9coGxeBWQlj7yEZVwXy6GJoGJ6Mco7B1d7nYZoL981m0kACtw9ZOWqNjKZVTRoyP9nwxUqIDdK5w"
    b"B6uE1G6ZHxtzmioUGZv2huKTgawto7jLlFGEqE0OUVCaFqzJehZ9KjGbfGO8WHVdWHCEaBKn7JRl+stPylobG8z+qRCi9PvesvxHiqqQkWJc"
    b"YXbWOf2lJ/1z8+M53hEyCxi+HcfegVXr3I21lUHVXuFiRlCqUvh99koSe5g/cvjDUFqcrNhmRp7qLe2wXq1jFzm0ycYqkhns+x6vBqd7AeGh"
    b"3r9JMgwZVZj6SI2U9I6JRcabSPp8kdEoSlKarBCvFbWrFTJroyjtqhiJwlovKCbGa2HhcV201NmL0ABT7us0itKTS0jLd3D9KYMj6TcZ4yj9"
    b"a9IcgHr0XVTTri0sxftV40zI4EYOf0SOX2S0En3yyXTZSohaaihXn5sgiM0zD3bolhndSPcEyCMnlgPKIfEy8pH6Zxya/h1jtJx6CmHQSx7y"
    b"ZlgsJKM2UWeIalBjEmxVbuoxnwOEwuhHmiFXk4WhGf5s8yW8UHS+mkwDWMqR7R1mxQhRE6lXlnc22C3PnD3jxdZnCDohEc3MPPZSqMdsrBRi"
    b"tlmzbHYmLbhjFE630sJfnef33OPHZ2FEhClhUDRls80SUtGXfyRRz4QmzUQAHHa8WHfQzwoJcfriM21HFPaMorSIYDPxV0+k30GRQJAn0Ba4"
    b"jLQnPR6hI2eUIwF8V8il3ENkWmQX/0b9uSM9U3oos/H88ejtYlL0GHn0dtfzfbnl/rojAQvoMvnDR9rSzjNuzyDSZfPv6vCRhoI3gVAi+dMe"
    b"tm+Qb5yYc0WD5cLMTeHJTcLDRhKRIYPmFXI7T8mf/l8yUhfQJABKjbbGun882LMC7CogKgAeyEBnLQXd95eMNARpCbIJ4ddM1C1GAQIrqw20"
    b"8CfTEbtf6g8XacjSBipHJYupJ0MvYRJYqlDlYoXoJvRDtJjkWQaXLgtoKfFZrN/Nr/Y5A1FlypSP3JaGKCBgBTJQWP7VYICuZn64R/9kVWqV"
    b"Yf22bswwjazFNGQAJkuXlt2HT3oO+ahLlQGCACSDuTxPpL/kI+WJVND8SBkL7Ru3s2ZD0f5TiGctnVV0TccuhlXFNaCYKjqYy2chh3+05TwI"
    b"GMYgamCvYTgMyit13Arg4yJAes+/bnA4pKb5CZE60HBq/Sdqa0W2Qh+B3E0n2RDdqGxDL1FM38DRwtdID/moCbQJ3UjScwaWMsdrFQDtBeYB"
    b"LmmS5WKXEIYD61IkSmJngOdcoxyYEzY+Yiv9rNIsWHNsjuPFIAejUJQkhh5go/uPzMhH/xS0bdPoroTwdXNA6kM/WnqPmR1pTHS6hHssVhiW"
    b"YUwi4gegZowK6Frk8JVloLtP8g4BKcuqi0pFZnnC6dOul4AkCLEBJMqdwiz8TlHDGUA+T9ZZOb1hgoQ3bTWerEucKH7DsLeGAbFVJwkCi9Ho"
    b"GV4arg5yKEgiPlONZ0YOrCurC0T/uiPJloeCGok8wsV07BD1HPslDQWr9i4fBd1PV9o8DKR/Vb5OMHNIIBhA+BUvNlWT7NzifWVAlpY4HNgn"
    b"BBXaZmKjAXTKcw1h2/EyK2jGjX2la0i/DJD7r0iVAUcMMkOAEOUII5LNRK+7PfDunNn8T8NLe5KipbXvklh4GnSUFaM62rwchc+MTokzHMEO"
    b"CUncua2wfuvsGf5JJT7Y/GwZxa5+SWsGOOtLQcpaB5mL7aINZBHCQGBUaF8rtMRl+AKMFaIKmkeyVbAzaLYsK0wrLFZNcXN18KmZ1SwpDF1a"
    b"OWyjgsHauy35wtChIDVJCQbX8uh3Ju0rb6my8WYGgWXEh3nSf8mSO+q0jRaaX1EmxSkf/2Tm57OhBED44SP9G4Jsg5595lt0frHDqDlg6iaH"
    b"jB58Kq/F0VPHy1X6V4Y/pFxwQca+N2PYcNkUyBF3R097JW1SjC9ZKSdZo7JXUayKvBkvXUlcok31+y70CdLKM1wNi8ZWEhwninkjW+lhJAEh"
    b"nlKmQMo3/qJmzrqwja9n0hKmNPC/414MxywB14+XrbRl4qZErNHnFiHqFZ+su87jUX+Yf2FY5yRVPGFwBpbCJEAq7S/KzOp6iNroRmd3j/OG"
    b"YYuP79pwgiKJuNmf5JlWy9UExktX0pdmUpp/iHbUA9xXM16+0spCUqW2JqQAVtLe0onqihAykuofUjBvs+ENs9GAxEloqpBZmvceF9zx4qOB"
    b"qifjPxkTio22/Bh/rFmCVitQDRg3zESpagjbny2qiACQ03wc5Ob7jTr87C7SjVCDX3dCIiP334xlRzmJthBGpN8JCcDWaiEMlTO5RZJ2yAvt"
    b"DdkixstX2qIDbEaS5Q7HqlpOGpeuVByF/G9jeSa/r3SMlwr0sUnXwws1xg/+CAJ3X+GPaJwJ29qE0dN9urzC5DppRBIJCpPLviNptvLxarBH"
    b"kqhxIYy4WGl6uh1fe6Qs6wj01NcdFKuGxovtj6zamO70AsAJjVMEzmb6rZULfMQMQQYXXpulESKAtxMpKj5h2XHaxss8qrr2wKMt0ScTv7SX"
    b"kpREwHmyzRHWLKcTN15OUhHa9IRuKS0jo4Ul69Ccd1EFhdslxk1CrsF91/VA7UQKoV7fDAxImloeHC+VKSeROV7Ynm6Fli0OKOw5v8isIuFA"
    b"7GktboXHUmmIqtmajaqlCeeGmULY/Cy92KYpjPRoh0SkHqSd6AxAsnHf53oG0X+cxmT6t8QYEROfluK9nYnBuI5KEobawp2NG37B4R6z6SJx"
    b"lJzbU/Ysl/H6HOUkNisY/XtUSg106BbCTGNarjYa6agkLHQ+N6hHX0oETxd6Y/WG9fnjpeH8IkqCqHtd+mICysLnBkZn2iJdDjgJTRAYpoww"
    b"8wvU1SXD5a45wlb8zqpJKDSRPEe6fkv+Ca4dM4ZBI1E6jOKJl1AAL/EeMfdlm4Gv4e0ZJ9B7RhgQiO+KS+p+PvEmrJrxNTdqYsS7SYGAfxgs"
    b"7nGyoRcDFGcNrxPScUkKsgl68PfN4FRfwzIBGSkNYjxQmj++93akYMp0I3zRrgklpl1CGCyoROsD6JRBi8vUwtSJGpJpVOiT3+Z6Mm/yGYLQ"
    b"sZSiD/wvqMvMYpsUhpckqReWBZo6qGq3cIugF0jDwiTlb1Rr8UjVXjyKKshUfmNoGLcWwjxfz2S974kW+pozXgxaRhK1mHacTd4sRmFbFQgR"
    b"ZKwvcjGjft/C6BsgVzQIMCC3fZZhJNTjMEJbWvrFjSv2ZodWwj3itLLW9tIn99QNUGaNYUiXi36PhVu/QGaVMEOeJalJCguA21WyziZIEt6Z"
    b"SeZK4rXb0HLWr1cNxrQ4OgHFctslGQlDCaNfprdjgRQPX2zksGm1d4GSfK2xGHuGK2WqIcyqicmdxC6qKqOj6L80UCY/W4zlAJW8s/gJGlpt"
    b"Hi+xyck9mqHvXaN7iQcqYzapExk8DqnkgQLUKiFqOPiiHboLJUPJqfmNr/HRlnMY+PeZcgbIlmcflp37i2lV0TIHhMEKQcY6laymTkKBJmBi"
    b"yw5hWHk0ramdCyXQAfSZ6OuyJNJ8yKhypvrK/nW14dJeEAbpYhC22mGCmPylnEtBQqS0N3vc3Xi5Tf9cLvp8JFQYWGWEsoyRm7KcA2Cyvm8U"
    b"kJM1zCv0t2USg4d7Cx4buMESbhEcR5EDtQejwhGauPFaSE9Ean5B5faeHlDMbTEMK4+motgWN2UT68fnCdFbnVeixJMg1ZrDKPp2t91iog1t"
    b"jpC/mu+RO27bxSinLDtkLh2ZS06iJ47C0YX8JH7Qb5jxnXJq7qO+FNM0PVd0vHynLod0KKldZEdCfl9KiKof0cmwpZGmMGhMpYWo4RV0UYC8"
    b"xCU7Df64mInqaBgjwjO48D+uhmVfj2FlEng0Q81mhQF5livAeLBDj/BvYqHY+skDLkXLdHbebyesqdxEAXMk01RdU/k442Uo5SRagaAaFSox"
    b"j6mAwvFlKLlZNznbSEBPtRg2P23qxVhD+vnV/jF9LEeRbxeluUzjkcJCMV5RXj2NL4JmPInfClmDEZTUQg8lyNvITXP30E0Yp1zjxBMzJ7FY"
    b"s2q8WHNw4ALYV6GN6/kycnhpoEXKGQet+JvZJJwuahyQ9ekiKAuyT+cDRAnbljGXsh50K9PlEtLKOB5YlWQK77JJfCsBLF3dWnaIS1kXCriN"
    b"LHfKM4ujrUjjxZqCGZY2fkZM84cU+CZKXlQyAZ7bF1qMtpSlJw2CCb2itmOSMN8jlGvBLJpGaYQz3iEtVU3skDbei3VU1MK4Hel+TdEaH0TR"
    b"SuhhPCDdL+C+1NgnKoN/NFuIqmCiyAkqMXwTLmvx1ZqgrvRgbfcpAtRNI4ShS1eSC7sAiQwerT9nzNd/Ta4GjfshTfq8Qtgz1/XR6uBpNZ61"
    b"K04rLE9FgItQ69xJ+p0tXAxVHXfK2yRKiuuEwuQ8upiCk05Zjnk45JQw/KWrTVeFC+mtihzD7fCqQdrWW+yMX8fupgC88SUuLZG63VsdavIK"
    b"+5cRl9zZpNFBCPaqYQE12tK/Jv432DnJEx3LsJ+Nx+VoiEA5Dnl1y5P5HsVCHjO1tjQvr+9Dv6voecvvFilIZLR7/JppPCUh9j3fPkMrs+mr"
    b"1hBlZc/q2o2ECrSvboew9ZlNKzyNrayhW+Qr3MvgwE1bxJ1SsgL6jS/yGU3pX8vZ1S8ngaN2Ccm38ZT+LVeF4lNuAWSk9xAGXGt2k3aQvaz3"
    b"1xmvtVFOo7gGPaNGcaKMYQC2Cqo6J8oaC4j9K8yjJw0SThSOwoQVg3iBb+0cnlLuKqQrjCMj6IdXBvCxeHOa/m7mB5shH16v/q4svIuJFVYE"
    b"iMMIBrdgONLa7EEPYf0d3rSlQXqtzgDQha5+GBAczuRYUQ0tR2jT3MLReJ2mldTypoAJIarQwyuzNGi4KEa2Qto2RCEN2lKjnKKxmwiRSFHP"
    b"zqBf2eoMBcIH7s8Uh6Q0RFERbpHsGA/hzhbCihPJOSB28m4dsYht7kZVp8dkTTHzGfDf5kYutfQW4apJ+vhrhjrNPgxwZX5kdqZEr9KXhIzz"
    b"5PZX8EpIcC7vX8Oxw7yfhAMA0W7/GA7UhLa2aEpme1lUfkYMg6NEcjVstir1VI7xJT3VndzCSFp6cIAY4dFyP142tQdwgfkWLf2WCvtpmQFE"
    b"C+/zpD7+Ae5WVLv38h4vSSmLOim2EbIHGcPp3o6XpOR2keeAS17NoLevGAXwcJ6+vXBvEdoFLcw503kokiEsbgtWsworIWx+hlR+sOCxj8bM"
    b"v57MtHkli3nmO7t2AJ0XRx8V/+Euxuaa5LN3o4DO683t/OxojOKUXuu6JAHG63Zq/NEYi9UcClv445l2cy3fR7j+SmgeuPPJ9Vda0Kcp/o/g"
    b"PgvEFX69uWkuht/lj4qjpydHIRsVOO/2+K8X53b1ZBGL3bNbCnX511DJdZcyM1YAJ6vhOc1PqRS3cpOAOxxq49ihxit+4hVm7jTZ0rOs9/A+"
    b"4P+aVFF4VTbmqLv5guGXxJSmSwjYdtvLrIyXxOTOwZhBZHsxA6jzJTHVud1GsePbBZdQtZhRpiMVeBQrV/jn+6fINgQm676vqT9TJIfxLqZf"
    b"EtTLyVug9B8fh6HfhAScmbdYMxGXKQq0DOkdItsrZGbWm9/0jq/RP5kSOQkpBrVQPyXy0dGUFFHq1dWK2TNEgcSkdNhUSMXB0B7+qzYSU3fG"
    b"DosGvwCf5xLtr4tSnS4/p/MhIN2jhLD5UQJ2rZIhQnQ23uFyUrV4/rUlQ2xxOOAREObixZ8UqJ7k7cPgaZ0cNzvzSQwKpzmMB+jSAk43WDyd"
    b"jdAOixdr6g51VNnvLWIVKmEQcTYSkitQA8TKgLD+jneIQryyQMWOuZhkVg1hKMRXFXNf1M8ooHe67PelMVV9aZtzolJJUOOGPQtNEUMC1CYy"
    b"08GmP3lkA91qjghBwPtJF1uVwwQxurRsRSY+TTOfcMIU1lxD2sKIqDnS8oWiw2MqqsXNS1yZpfp87pgbidQ/fzuYicljKfNxCOgqxfDc7S0+"
    b"Gv42job1rdRYoMuJCgI0rt11SEyCO3jusQpNcy5fJHlJTFO4T1j/iYiHuqrPMcqrAZOcsQAdZzv1BihsaMO8Gs6Np0cPGZaxmERK0KTtC/Fx"
    b"gXSPt4gGlBBQcWYgXvcifgKFoSogp6Mi7lzlRyPvmBsFHgPMJ2iRw0wId4maseTguXderYCSdoeqw2JyvL/cWCfRjNJGvFh/vk5VJWBFKPO7"
    b"b/Fi49NTd3vgpijUIMJLQ1YkR3WjQi2p2Y0wjCU5f3vbOYkhM3HyGCEMTslyi3VKgTCFA9DrpKTLN/6PauEmthTDkMpqQSyzrF7uM1QIj9dR"
    b"EZUgDOMfipt+NxW+arodY8TfmWGPTzIKC1qEJsVrpaQq+glUW6Lb7RT2LGMuKZcNcoRUcURNXuhl01g60DiSSVBZVRdCDzrh5ktcUia9Qc9Y"
    b"XaVpljG/tCX9JAZTP88nsUOUb9c+F5PqOuCqwsecr+2RWkRZakKrZl8/LmZmtHKcAWCNK7DPVizsw/llLU0d/Dq4SrwB+41hKFSqsAXhaKwy"
    b"55zA55e2pLIRSMuv0LCVRcV2Yr6+R/5qwI/TrkX5A4XB/KC7GuwktYmW9Ow0X9qSY51DFpV869J21Oz5dVmqeuJImQuBaPPtEAb/g6RhpXJ6"
    b"gl79DnMEghCitmBvjR7tuccehv8YIAwnAkM18O31gOfLW1Jxtdy4cm5PluPFsLTr5GdtOzuD5jD65VQf6nC15/nShY4v9NKj8nxJQR8zXW/h"
    b"yQ/1Rx3qsKnR3WTvbT1f+6AprUng4Ki+CECawFNO1Axrf2cJp4rttc8QthwHPg+5GJydBJUwX6uiLtYPWdysKtCFOdyiEaOXO8hQOQrbzA7j"
    b"D2cCKc+UPCifqzOnX1FoQqu3Sp5SSf6xDB5Gk7jjPmGs4nucG8IoIqPQdL9sQlg1aDnPFKIMBSZHEpyWr+4gypczDKOJxcghoTJqv1kXMAwI"
    b"iNGy5Ba0QUnTb1TlI8yX0aTaIDhbXFXa9vwurC8noShSxof6XCXLHih3xbDnyCqVINwi1WHBmYyjaFi6np3JEjndAoGWeghb6vB8jlrcaUja"
    b"8J4vMymP7u2lKIpUjCkqOFwWtZOexZ0i59dlSbAedmSlKhSkImcJYeOz9B7hIHHHo2+nuDlfapI4ewFHS66HRrSId7i8jSXEj2jsJ9nxUBg6"
    b"LypWmHn/NxtLn3wdalLOzX2ck57sSUdHuBoWkKbjMdlqE1nDj6jm4Sj4zEiYEpDe3UMYUCxSrSmN7QHrpFoFhQ1lC1Vk1vcM30Boiu/M5OZq"
    b"co92CygN4g87TOJid+WO44sUSPFRh0lsVgNuJSCPxb5r2I9fYpJUoMEipAUEilUthzCb+dmVXTo9WIkLqjGT1FoI3i88HE8SG2ejnU/0gxlD"
    b"FtRdf11s+US74HxMV2s9bBWHtaRKkZgglf2gSliujLX0b0mmjXpeIbHZ5KqA88taGsVVGjrZmWVHP56vARJM7fCG2wp/7J4/Bc9fNm5Mjhk+"
    b"X3ZSkXkg6JqG2o5fyg47KWvlaDF0uUFiqIZrYaFwtqpjE+anYUxyeDIIRiW92KKCR0trKWpyftlJWuXGs5C9YQVuOt5jRU4mUZ0nnX1e8WIQ"
    b"wdQyVSOnOfohdkXR58Kbzz9+iO7DCFkZ+d0W10eYLwXJd0gmYwPNaWuFIT7lEHWQLGw1lvoI2dzhIOknCuPJTK160DrD9MHRQ+BplnGT4SAS"
    b"5jjDUU/Vkk0VOWic73YYEZRDpk/2CU0A+ZpWQ9T8VG0JdIZyt0F9XooCgG64M/7ddhuImz5r7wf/oT2SVulVN5gk/AhDNtdczeOvBE6/g8mq"
    b"9trKpJZDG9R8pLDu/BLsnJ1ItHuOUAzoR/RfkQXPAPOGNGc4w/bj71idqC7NCCPIhSHAgrIVWSDinx0Yy1ZCGOiftbom8W0tdzS2eng0Q5h0"
    b"L5NMIvLdebHN1+NIHco3i+r255wUVvp+pBj0nWV2GO6AkOx4rQkSk+tYNtLU3/EwcShHepTDPd6yQzd33TiKKGAXHzbuowEv6jdaMzlyS6Vp"
    b"b953ZoKe4dGQeixJ4PDONjkapBrKPsY6cl1saD3MG1VW2ASMdDTVLh6ONPfJoJk3wxdjsDYPRBwUtEOWY55Hz57eIdEV34z1kqero5P3A0Q2"
    b"h3vmccxH1nAF27s7d1SpSwlhsERSTGQn3eKODSfFi3Wn7gtk2F3y+holJK1GEWpa+nvuMJMXCxAwLUQ901ubp1jL72G5Q5wljxCGjFDLms/8"
    b"u0eGAaxHimHOwhTF4euuN4zEFB4Ma8TSjeMZndtXeF70Un7tfAlHu3VXJLoNxg4iXk4hyoS3tF7LQNu+plNlnC/hSJW3gX8g+xJgL2q8RdOW"
    b"D8XJe7FR4hnbTIrUjDM3loSwWdXDrDJUW6nuTd+6azcMY7jH4rhxVqK7TKpu/hErROGd5eHQBvd80sczrXoNYahfJ2fVvWg8UCKITzZUG8l0"
    b"vmmJXtNZgc2XbuTyLNCG74YFhEL8ykyHt3lfcAozoEeYH8+S1FRTHG3K+0mj3tPC8mFGSa75f4tEfY449OZjNARCBkEp8mWBLbivC8+T0bhB"
    b"LISM7nXtUEQ08pEIr1SAqWjRQVd7x4sBRCEzGNUNemNA3PvV1NhHdSRf56QNvKVQb5hvKXa6i9GeClFXv1Qd9tFY21m5J55Vzodtvuyjf0U7"
    b"B3vSkj+QgvwIAyu0eMTGtR2rz9EnvjRrJetxHhCna1mFl1ZqCDPdPumTQ8Pn4tdG84YR8+UfDV1AQL68vlomaxofbX+2VvZqorL7GDgVheEv"
    b"prQkh79Glb2BmmUJ0/EcnpqrEtHFphenn6+XUVPYQE/EkBrQu19hGIHUb/pkjS1mh1nEhPloorpaAHuWxrvDDMgwpTD5gcHVShaL1JUJsF+c"
    b"IViuSvW18FtLGUYsCgPyJElVNmq74WvlaNgoF3X4R4qoEv2G2VsKs3GdivHSWgQjqibEp3zP0thIRTCBoAnf8vQ0qFgOUVjmVI5/FLY7ho3H"
    b"iBebn66fJwR96BafDKqOELUMV+IqQXc7m8u7E8yXjpRcseR+ZBNWOikMvdmTZF+znGQXSJBGCjNPveZgabRaLQ9bnF8joySwNHxmlfxs+683"
    b"DcSdlsJ7JknTicPNDqOYh/paWxmosRHiDuX6dRT0sqsyN5rBAM6VEIXPRWtOYxEceKKV3MPFnmVnzOJKd3fLnVayCJMKOVLXjUnOsRMVuhEv"
    b"5jX0jsRrckWKwz/qTT+RzM7ZaJKNMCeKcedFDBbtVPL2JiMpClvORQbi9xceNmEsX8K8NaWYpWEsojANGhQmYE16LKzU0YNOx3aq0/MlIBWp"
    b"JCGZuL2Auam2+40yAlKWfK8O9mmcoFj60TC3o38Cg8GJmc2lsRTGqO5Xa4CEKjm/txzqQ8Y/0iNthdXpNRhFOjjjxabnL2Lob8VmwhthlxC2"
    b"PvKB2Pu6a/wgmf0b9KwzI+lwDPZuNsG4GqLMaaq5UWS/+FkCPMDoR7oz1MV6hdOkdleIQi4lBz+UkWjFgMBWCdMjeOFW2OsN+logNbND2HKu"
    b"kPhaFrmxdwcTnS+d6Z9qUMNc6gIEFvwrfIvJ+EyilVrF8xfW7zN0MYzO5OTSABu+38tCLaaGl3baYHI10GDuOC4PkJ5/RkiyYNdnrpOVOLL0"
    b"Gt71k0ypBU0TD/eeI/LB6EziCV7RvhJz+hLK14fO1PVilS1HZis5LKdGZxJXbMO0bEqKiPn/Rv0Rk5adLXP4oxGTFj4G19n54x4tk+1o4Y/7"
    b"s5rO8UZghYVKu5ush5Sklj1QUrxAkfV8kT49PhQlVxGu1NnFxdb2e+nLUWq6uC/GOC4jMcSrVdgIi4dRok1robLeYtRAWU/ucbJNyIL44wpv"
    b"xw5QElToZLjguNXiKKJyoOvtkw1eaOQKSuTzy1CauidMRlbZUpHC1QqIZM092N2OF876JcwPqGRKfwKIhwtbWjBtWGHKIdFoAnuzN93pFpuv"
    b"Ahy+0tDJuAdRGBd81lZ8sPERO0bjrN38eAFXVOMtTrRJ1eFp8GIG+xxXO3iNkLYO/k5EfVu1DmW/zJevNIZOxspRAAa4PuPhK0GvWMK4crOM"
    b"hzNCGM5PbvSZPLAszYtXQ6lNatPY7ybNYoCEcwgbDg5XF1NBFxA3/oMxwlJ1/lqVX5qpYsRbXM4TupEEHaLS9Avu67skJyGsC/cz27mOsOwc"
    b"eG+RgjZMve+pfJsBdQlhQG9IDt8atzU2qmh+kc7H3k3wgWYd1m8YitPxatAGkEJFe2Y7rXIAbDvo8stZUvOOukmZHRrLK6w8L2cp1ekX/nzv"
    b"cu+wyXytAuRqhar8G+WxGiaWlW62vm12UdorB+DYIS052ESr11DPBG9rWIwPaylnXY3h8fY3lM9yNX0x69CWykou27s6NXsNZ9c4v4ZICjwA"
    b"kvyecjbY2jne5PIdyyqSqU9YKHh+qUvyZJVp1xs1PL9dH+ZSk+8GX1Gm72ZOf/Y4zCW1ykbUTX83pCH8PnMskbQRXhOjSDe0qRwI7GUuaS0R"
    b"uOnb51wQh/Orj6GMHax2sxTvgiLUj6jpuXcmRNdpf6rhpRnKeAve/FmnOFlCZ2+FYczgqoYJcvdC9AdKuJZ1z93F+Ei75g4whMNbmpqhS2V7"
    b"G3wmjAfWLK3Ibq7Zb6Cpa7wWiqTqYzMGNcKXVRNyCFu+WQX4E32ekL9pMexJtuU7g5JApyfr1SONXuLS7NU7e9KKVVtIsco5IMnXmbg5vVEo"
    b"SPFiaBBo1Xizx9wGeCaFJ7PzkYLiFq1z9MPxUevgSkbw/Dsc/7V3MDsVlHff89dYLfyLboTvCWKjzDPj3e+PVroq2kR3c4VqiQANlhF1ymcJ"
    b"7AVHp79qCMwau24k6+Ut9a5H60s1RhQ4gPFaVixzNZR5o2Z1ehrry1sKzql/VdeazJu9hSi498omfqFZpi209YC8XtaSmzfIoTazYdzZf31p"
    b"S7Op32q+CQpQGA6NuF7akuLCzKW1EXLGmZ6vL2upCqWgMQu+ZhQGehgPrBG7+a3/r84DevtS1Mt6WUtTth6wGfqNgnfBDC8aeB71Jmzt5nkV"
    b"mrm/hhFW4+KO1+g9F0iz7vhcRtcTmzsWQHmWeKgdhFE0RRhxDAPRaRA2+9cdPhmNIAlgDdd5x0sK7F0vYUlfM2wL/o6/T5Snwq2Xr/QvyyEA"
    b"Zea/E8ezVD/P1cLIHzdJcTR8/vm/ZnE1ZF8OUxHpzJTExOFd4U8eR/G4SYo777oLK24yTd1STxg6ItIgAqjmfi9HSNbNxfKe3aTzCPbvX+ex"
    b"mpJD2iEOu4Hs4I37UbjLrLCo9bU/UqEqzCx63Qw9pzBTEe6+mDDuggU/qBbjnuObFumBdro5NtqBJYWo9Zna5B+UP9UEO7EfI4mOgKMRl03o"
    b"0mftnj/uET5v2YGLGhXqtxkE1xBW4YIlPW02d9hAgfQYhWNAd1z4PGRnGmFATKrqWTuzE1RZL9Xpg8V/1h93WbJFtprDTD/EpVK6a1r1QRzh"
    b"ru2n9TKXWvKJ6h9X5Bn0MbWhvF5zJDNP4EyVrMFAXVw/Ht38B5TPson/hastzTbWy1xyRXlIB7e7LaN56XevY6rkAOeVlutnWXCewetLXWqO"
    b"lHVBSqaVVMOyVo0koLygzjypbcZ4O0SNz9Z2/qJicjX151lD1PQ6bmjp3d0r4QS943gsB0ME2p9GEet1j1H7s8v/Jm3PtNrOesOinu9QRIwr"
    b"asqTSapONX+9xKV/ii2pzPmoGetgHHucSdTttmxi3+GLce3D9WUu9eLDbo74rBxZT0Dra6qUVW9jEBAREEiHdjphcFxcDjxQ7mzsvj23/phL"
    b"rjd850eGwNcOw4gjSXEnmZvtWgL2600b9VEeq1JC+qSIWXEs64+4pLUvVK0mbQtphx22Gm9ZoXD1ZqCmhOwMrdbLXMpFcZmwuLm7yfRNiPVl"
    b"Ljn6Lg7W+5aHSgnruzGXHJliJF4JEuq5y0c9KUdXOYJBNnXf3zVbaEQLCKiIvOLv8FG4oRq3zw292RSmaTt+02U6IbArqbqtILxDmDWONlZU"
    b"n8o225WVAoMCzR1GkID78lHP4UPP/kAa0wEOXNAZrgVukuQo9t75fDT1iLn+uEmSgNnoDCIWZC0prZeb9M9JTqHmQ0e45+I1hqHlrpjkLInU"
    b"889oJ219qUpqSWhOTev+H9R6/aHFmEtq9QxEeLv/B7WnEqNg7OglY+7imICbbmH4jbeUlIQA3Mjdm2AN4ZfwdpjQuTjh2ptwJ+ymLcxWMKFL"
    b"C8ppd5KbkEu8S0Alsnu2PSklXaGi0F6vV9VqRYWBvuw0Q65k1CVlusIpq1Qa/6RIHYuqb0pHSl/fP74MJb2Tle8qgI/D1e7Wy1BSHj06RovW"
    b"3GczqTNEgeGb/QS6gL69y1DU8gkzckBYgG49DX2bMkLY8lJFTAV65g8aezlEba+6aoIWdDapQwkM6+uR5KCsTTJET8xYX7rSVCwr8EmDChzO"
    b"qf2EBY1aXO1OH0scUnhpT74x5fPF6TnfVBv7ZqohCm2bofdIEkc4SKRw7DomSWp4j4NQuRNre8vl9TKWnIDhJp3laiIqO7y0J+HYDshNCmSg"
    b"MzRtGqyXr5QVwZabo9mtP4KSkg+wow5aO3uorx1bJM80bJIrjBQqKMcWqak2VCOFGeT/DlNxwoxV2h1pkPYr0ODjR2LkaJ3uRRpXbbWwpR5j"
    b"pKziJ9BHbXd1Bq107hBnzkheOPqWelKjM+M37PCemvpmzqt3Yt4aJUyLcaqpnsGUNx0dplJf18t7ctbkkEAoNy1H2uVX0kN8UkJXp3U0m9lM"
    b"CkE4SekGksiOFVl5CQfxw3tyTLsxeZFCxayE8TDLWB0QJlU+1x41lOeM+TTk0PzMJUoWsrFHwzszpyVVFm8c9uwsPSwA41WB0InVOIFqpOhD"
    b"YWZeX7xGeJJTQNshzJiOqg6dJrdSMSHjXUIRxvnvddIy2cbrDTdpNvRVzKdmp0bZNsXpeLHiVEwLOLOTWjxPFhxfm/mrVW+0TPiPPXIoCRiN"
    b"qYvBCFLxC9dd8H9o8WLTyfiUlVmgaAEiWMIkwao1xX1yLkHfNNg1lxD2nGVrVaO6SUjOZUhON/+nJTtb7CfBZ+7DrfhGXloiz4m7uiK15tze"
    b"Z/jnm3dlnOQwZYCbHPKzebo3IuZq7tuXWbiA3vBFW6MvyfnqSQ0ndfMXcv9RQtQzdEVczGEDco9lC7aePgcz+tJwrnvcYF8of/jU//VOyuJv"
    b"CfzqVTB7bjKHQ6DRl3LN3ZlHXsjB4mo4hdVPVv/tmnkOQiTLnzTmqaeIwRP6ZQSk6wBYjhA2P/Jcm91nn1eWQwL/WifJ4MOUoRDgNseisnGX"
    b"/q2s87ZQQ3nBwHqFOwT4ztkybgKYGuCghXt8sp3hPDE3Xwt1xRxuEecn4TEea7f7ZGOUH5+M9XCymGslNhp+lvSkPNf1JS8tcY7kgxB0anPI"
    b"0Y93UlVDuFnJbm0tsum5Ych1nL3l2IzAwNeaw2QEzl+9/4D9pFFdNdQED3lpq9F6oervM6OhktVCmGnHikfexLGXMPsouY0QB/idrPagBDQC"
    b"0s8R1t/1+s/K2vO87UsUnOj9/7jac5ATlPpzW5sowwuaQ/6weQhMSyxQIXKZaBHpO7zudVa6JsvqFpixMbqSD7NqkXyiuzOOEaj1EUbEDGjF"
    b"vBNNJyJZbY/3Wy+F6Z+43U4USgdtTyXUV9fxvhZTA5OcJg4TWmG+7rNOuWg0/9oukyF7Dup6SUzPqIj9JeAtV6dn4rjVwlxG7Vg8EU1aZdLm"
    b"uJRhuF4W057db4ZVhmSGRzOmd5VHy43ESSZ6CD1MLXSfZOmfz9dGtAmUc1sYkOJJGgWawkTSGDMHpMCy4nHVzXAlTnbQRSkxbH00OZjMJV3Y"
    b"T+J8LNubsM3Byq0LwOMWvhlDGg9NRSbDcY3W2kOY1THkoylsBDLhdNdd2D46N0OHP1EaPecPoIaxmnISO1mYSxLfAsJuNYZ1a45Xmf6NEuJp"
    b"uuXxLoezwnrmMbt0DmhTrBLCQBPXJbKQaNfATbbpo0xxz39rhMt5/g/fWrjak2llST3HYEex0Ur58QKQZ0lWh33u5oLDtN3CQD5r3RJrHOBG"
    b"afjT8+X5o9ZhNg0dRuRINPprhEVk2+KjfqyQnpw0+rX8eGkwYhEg9fPDTaIyE1YpPqkzatOWTRtif4tZnjPUNY9TUyvDrQdER4P83IhhGYLY"
    b"soqDsrGE1OfXrI3V54N/c+9wettv9UgzzOyse9ZLWXKOxomZCBOyGSveMt6G+EZPQM2IF4xDRwxbn72zc9++ng4T/kWuHwiakEn9PmvA8K2P"
    b"P2rSREXHHSv/qEnDIMYz/NE8k0afISHFH5dJH8n+84zEPf8OMDt+xG3VIiu2HN4oiK65AtWhNJXR3bJ5iXTDqt7hWnaqEpB0MUzAlaAAuLXG"
    b"ODT8ZPsfbCUP9aDsP1yEARcnKxlA5JcK1VvrPmt4SU360tE7uto8HUXO+Oqe733K1tpZ9ZJ+Zy+Kqb5P8shszueM3vySd4hMOUvGa+5rV9wF"
    b"13P1DTB3sFIOXYYandEHZH1yuBpKx5sxIAXAg1te6lDUiDdp+H5ZKlOlzbuz6AJFdUewsLC7CTT0SVoYcRR8it6imPIB9eZKkIjaDvQNxS3W"
    b"FbQDa/NhT4KxufFocymRZt+TNfdwMSsbi904xH0vSrhBP8KVEQ6VSU6ymO6F5F0oraIg1B7EUxdnINqAMc1cMyEbBrfqHY7OKjkwh6rxDiG9"
    b"JGkryopXwmAY32eEMGNyyARp7IU2sKv/GA/A2TW3eI7Dl7E+4G3ucEyv+VKTg5TNENJDStnDfXI+RRw5kkJc7dKE+qjOJ3q9XCbDpv3fl9ZN"
    b"z3eGMBO912djL4tuaNAawjrwet0dbS4mfKC47XLJw2Xqkl2jZEKJE9TZe7zY/mhOAkl02lrY+vtGWSdcT3tQV75faIfmV7xH6I/rk3WRQoS/"
    b"cgvjaEwmVmG2izWSVMvbp2lfJpOI8+JF0WfTcQAb4W1bK3xrGJfEB06QcZI8eYjIRJUu3q8DWhHxs0EaImU0g7U2evPFVy1eIlPO4gLdn+3w"
    b"FkkGIKQpvG3gcKSSg8bdPWyPnobHWGSzMMhNSgI2/SkbWXFdNSrTGNstP1RIwDGrxSjQOZZcjHs0yNB3eGkvgDdJkjQSdbuwG8aczQC8Iitp"
    b"Ubesbmp9DoKWj4mBtF8x4em80VERiBeD2MNYbue97gx9zlCMP1ym7feZK9owYFPsQD+HySSiI8WwETcKilQ1vGnT+NMSISS9aT5CQMSVOrKZ"
    b"GGgMIU7gVxZ6mi+RSev3fRJu7RnRHKA7rwPTlkKrOXqyBmQPu5qBiKsmPQDPsJ5gXB0PkWnIubI/G/QtInSQo9zJN5uHwZRDVEdThJQByQiB"
    b"oqxfKGlgosSMfmjdAUkzN2HO6IfTp3ptsR1IbzMUNw+TSbzCCsRyNyenzaMr4KVkFikdVVFp/O2XsPSvMGrTrOMpfURHRubjfhlLauDxhDXK"
    b"RXqi/6Ww9mzzmh3kJtkBTsY1hAHUM+V4UGW4Vv35bEhhGOeMww4ffdBRbfHZnp03abLKlZ+Bs4iUufef2ZIu/M9NZVqZS9acYr+spdlkRnau"
    b"YA6Q8qXMd6KMjL3dxW6Xd5Tt8G77ZS1pJb5PlgYYy4uZ7q/VUhk+jCT7dnLky/2ylv7NJqPfWXxkgE074j2uz+wShc/81hqgLixILIsqUH+T"
    b"VRVMbJKzIlIlRZlZeHN5yKSUK/2aICgEyxyWktMTtPQr3F/ekvyu70zKe9OS9xWiupM8OGnILTqjIZPDKzOATx5uFDepzMyhOc/+8pZWb24f"
    b"pNIsFOpGuElzP9DsRQXgQCRaYRhPIXj5vZraIBC1cXPfeEtuDXl2WtbfMt5YC2GnEra3E2HcL+/H/thG+LItOciCt32+ZV52VyYLSwoDEkOS"
    b"ikGirqaUk8M3etg9Qq861aEpKIe+Q9izsnatRPFMXpCGSD1EoQogGTXSWtLh2oBqxkd79qGmxcjOq/8y17MwygagkavZEtCpyby0ObpfmpHW"
    b"S8XkaGEHiU9mCYI0Yifcy6kt+yyfO7xrIyZl6cRiT70tVZQ6awphz8mwseVwAV6GhIMA9fgRhnxBmgwQ0iRxDHMaGyFsOnnYskXSYUFwsYW3"
    b"Bh60HBZ2I6IFaP7uiL1fYlKVrhcKQ4kgPrkoeulEocUvBI1EPbV3QPwsPsSkpELtnRcggyGNFMKGgheOjjjDBOavKMiTqtI51wQX+s1+8a9v"
    b"0VdHZGwWQsMsbsXH2SoiegmpsHnzgjNeDTf5rCKrK/g+cYcZmIcVhh8dZvW0tIt1Qi/MH892lMSlVoH1chDqoTsY2H7JSTkpwLOwlOdO2ZVv"
    b"T9hCWue9QRvh6dIOy0g98lLFW9IvQuE5B639kpP+iSl4YnZS2bA62mEgURepyzk43gxyG80gPNiziihZJrGa3waZu8agDuqMeEQ0VrBdKLzW"
    b"8M4OP0C2J5PNJ/DIGNpO2C87SR0cQSuaNPvL0kPe/pKTlmy+WA6uNtwCSK7EiwFeMaYbfUIlQgXQD0k7QpZKtJiJ9pkN6dtUQhjKUtlJRRNM"
    b"E6LEY4ao+mTi3bmeVXpOT4rcL3NJhKwAIumkElFjRtGOFYGKFUMq+jIA0pzaINgvoymrYC6BzcCt6k7EbX/tlorqBz+bDLFVssff7JfSpPjH"
    b"mtf2NOMW7hFZT3Gi8YNIG2lr1eYE9YBsniKAtUAtDcMIe5Ssxo4QS7lzzFjY4UWjJqKE1FGJ2vBEtZDkHiemoQzdnkjvZm9iY1DYhsKGs+Na"
    b"QrCz3+EoMpUWmsmZm34IgkFRhtoihMG5j+bv4zl+dLWKTGwQ9yyfXUGS+0tZykUJgoXPp7s3Z3W9v6QltU5JiwFtG8U8v7K3t0+kfKwiglq7"
    b"hMOfkZbUfA1eQ/dYu9HNzy6qvx3jjWKcz3r66Rg/T7mydtzOH7HkNt0mExcWnk15K8pjv9ykJU1OUJhusr0hCZxiVKhirF1l7Uw1nDcPN2lI"
    b"sQgkAEoBgKZN04c9q0Vucv4GCL2QNF9PYXr14+IcsJkzu+l76EgKT4WY5SCJ1lJ+DAIyjLpkxJ9tmWS0TPQ6vONnhRBbmgKs97XUWtaGj2Ng"
    b"Zr3SDgFmtDI2cGhz1OKQYlTp+67JovwTAN4RbhLQDuEJGxyWEHOjzx9DbiuG7PuYXFS8AF5vxzDjQEtJAaL/JJZtKgo1xKFnpjjazpKqE7Jy"
    b"O4YBxyatNnzDF1g5wetPO4Qhz5BPBV6Zt55Tf1SBjKCU5Voo7kzGPfYfkwTli978+BO8xfxwwxJRDa8u4Oe96GpP1pzDkw2rnIorKEQhSc5/"
    b"4OteI4Q1x1nBCZZOmAOn4l5CGARLJShz5W7tHg6K46xvuSyH4KdWj2m7LR/3rB3aezG/IvI3mE7Vc79Eo9z0EFw6l7jm2tqx3F+LpTGSmyI0"
    b"sQC6bGEcIborZYGdE7VRZkEbJYeoZtBzwXWvzN9oBsG4h7jpqjKQ4iHIKHroOd6jHTGXmyKEmEZXYc4QZmgVnf781kxnNoeBhG2JglzAxCJ6"
    b"gmFeagjLDlhZQTsirCnMg+JIYhkR3gU2WTocrU7VFwpD81FKjJabkqTw6qF8Ot4CC0fNwWWZUvKvqPkRmiNyKlY9RqrawqdmS5bAujY1cYwI"
    b"VBR8u41jg+kv+Rw4bNtniPM91Qx3PqSj1yJ+EoVZKUCyoyexJBrJ6j3MisNPKiLAilo4VWKAdPdz0PhJRRRRIfF2lQIXNiyfZs5TU6n6WdYq"
    b"BcXqqD/75ScV2aZ34UrwwnD5ZWq++nLFEfIqfyftx8VMHNx9XJNYRjWHRNjISaJObaJmnTStZ/4xJ0C+LloWZNvR1XvckIyblKvsmVVpV3n/"
    b"uhaILrJq78qNiWXW0eFF2xqVpSuE/Y4IVM1b5O6XntT1IymNVUNhntHCMB6gibIhwf0jWsfM4fRl/KStJB4Aexvdo5NI3F9+UpJu0gZjgrlh"
    b"TWEV++UnZTeQ7DBjWtg1Ptr4CMkL5xFiUMFrb8ZLQdtEkjFzYKIsOjl89H7ZSV2fC2gIAuw3J6mwX3LSv6kE1so21WYzMd3ed9hJQ7ejtBj+"
    b"Cwa6b9p+2UlLKVSTga772Wr7CnFAnu7hcMOdmkQoMZUQZrnO8KxDgi3YltFC3HRuksahIv9SFOF8J9voSV0mJGhGvQuEz6+qxk5yRK/JYo6A"
    b"gsT2wjr6ckrPfTLZTW3z0kJZ5dCThgBbADUvhBhe+dfV2qc7kPhiwDC08Ut4bUZP0rBnMV6MIekhjTN2kjugFe6A9FmdV9KJ2hBxSO7wST16"
    b"aGqt8K4NVNd08RHQW6k5dJeNnKRnGESR36g1EWJU+Sj6HWht9uJbP15ZMUkgCQM7oBKkfIde4zplGuVvDha572OlX2GAZlVd+nl/6oPcdSnM"
    b"hAj+t47RYYvdwgQ5S113yfCmV51qWLQOOWnt5TYMgniCvDXdo20D9CrLCPtTzgJQ8RUhIyeJ47Jt8zep7YAZrRjVPlM3bBRwMyFGqlqS7Zea"
    b"NHUHBXlwEHDToaL3S0wqVZsEm/0CB9XjKcoI4NrYaYqCzGG7folJ07WDCqNma6iwGi3JGV7gaMDncNxJuEcoToh3EvQ4iE8DkNsI45EPJQRG"
    b"Pz7V25ZJyUMDUdAJqtF+zAGrGokahR0A7kFqgCDodxJjH+3lXucg10ivMLtf7tHUchjsEQh3Ds5luEXrgUnPJ7Ev3YD0oG+M7MNLSJKOomm3"
    b"CAlefkwC83Ib7sEIbMRoGIo6xLvkanYMjm89nLT3OemJcyEUMggjNhJ1PSgOpnvV5TZkZ7x7C4WmbavLFH7aFnLsSBDQ0ZH8Iyk9dxIm3R9J"
    b"aZhFVQ5/bAfDV7JPKg4PSc/v4lTSscy613NISErvxUK3aDVeodR+SEiKXgWtY5JTLywowg2ixCNIGPAZaY5Xr+p2ooAh0G4A5FaWIOrcqvpS"
    b"kJYwPo1ZRAjbVH/do7Us/PH9PtrApubyl9dXSaSv7eOgXR5mAS28bByflPCEenYmcFzePskFkQZ2pYLWROY3aIkp3a+sh5C0JMfCrK5UO8TW"
    b"GGYIvvspxBEcMuhiaCzPMJBW4ekeZsKr4PRL0+uspPsTDJgUB1nDMAKkr0CYlfhVrx1OhV86UpnuYlnHY4YwSynSdIN/rQ7tHmf4ZKohkaZf"
    b"mAbViYdP6Q4fSTF1JtNE8K4UNuxsAFvtdwDhugmlNX3mfuhIWfsPO9MJaGK7bjFquMKSfTCDz0Oh3HvoSEp/1c9sLhKmoajlrF7KHvzKJpDb"
    b"OVzM2I/VpaqbIfA75nMvHWkn10hY5Kka69+vs5Iot9quQM7FfWZ/ljlsJJeapU2Y6AF9Br9dHAeCnGQ6YrbTBgsV4xGv9pxANd+A2mCSjC7F"
    b"qxmAY7sCHXV/oHO2whw5NiU6kLIWQ5zKdcS+xkpreKUXhmAPXwB76UhdvrS1GMs+IBWfYlj/+CkymNVl2tBhaiHhqDoj05TPGl4X4bM27J4e"
    b"FciTB2G9+bQo5+jkaLJebNyNs1T4bODkKO1IrtCbQ7vfmspbZ87/Kzw2WgtVg8NF6ir6tLj3NmAz4pee46pUVPhGUmbr/48QBRx7cmW9S8sd"
    b"Be+lhajxaTry6EPTcwEzP0PU/mhzKjcheO5wjDw0pFxdrZg2CoifjTCCVmCWChZSMurWMbmOwjDr5/D6ctSse24xh9Ew6qSu+mNSAetZvmfY"
    b"YMrB3GiVczVGDPcU+rmHh5TVKBBws8YOzaFb9PVU0hMLvVrTCmkebvZ6KvUQRSbmKf2Y+LZYJe1oMbZt4vNxJ49c3oa6boSkiGwg6lCMPVyk"
    b"nLWGuwq/gDV+PZupCOsGCof2pf2iQ0YSup5lz6pYuv9clcQNAJ0ekjSDUUMLs/XJhkZStGIiDalV8w4Jm3GRmjajnu9YpNC2lJJLeklKz+6j"
    b"YsaduwYdHrolhKEqI+/zSWSoj9eI40pRA+B2F9UIM1LU+O6Nmp+twreJmZirOnHeN8ofA4629qYS6pRN5A2DPL8DszZpNQ49W58wlGXUht2O"
    b"qWz0psyVNwwib9mplbITZlf59TcKx4CdHbyaQOrYm3MMMxRsdkjRxABTVat6w5CMau1oNqpRLLPMjVfD3Fec2mRD8Q1l2hbG39ypvTAt2+KS"
    b"CSpFZe8ZBUXVe+abViCpIcxUtz0EfBKQC4fd8GiHZK3HlWeXIFdrJH45PtvLk2lbkvf3j/uorDw3MMKNmnY40oMt8KH3j0ZCHNVJ1OKP5bAJ"
    b"m5xrIT49iNndhzTq3zhkD0LMnIu1Lwbw1D/CwOPfKuK4uFRk578WwuAjo8CpwWovE0yamULYs/WpYuQUtnUDwWT6KGBpVnFVbzrJFdJwoCik"
    b"EMU3ZQf13JYqtL9hoCppwlJYWXWiuzJGCENhUDjJJtdBAj+Ec6Iw4zK77CixmpA6Eb1RE/JTWvcW13owSn6EQdg9u3SFcDu9prDkHaaS+Oqc"
    b"gzSdbXuX6tgJMyjNyq5yfPsAEyprOYyjkRdlU0RRZwqS6cfFmncLs8I3VZ5ADQnv+iBppDiPN9/lJFHCJ3q0F6ZDCXGBZuth4g3Dad9VFqg4"
    b"BkjPKCHI4CBr+tYZ9XKLWskgztyQsmqPwHmV7hHtvbFCmPMWhbUATf4B1OMqIao9u2JzSJcxpSieZojqIQ+emcUoJnrdMWx487RUWWh5YIMY"
    b"MczUKIoW40QcCElbGz4Ox5eUAwLqFoehedNzCEMDp8t6MBaLuKBPOmJYCXBD4C3uYtegxx3HEsvPEjoh0HW3U9BSLWEbfi2RisqfLvaWhn+H"
    b"qHa9cdMTvNE6vUUJoxHMMCkNKJOkfWIeMn+DWazpHOaX9aq3kwS8YMoMeH0OV8MKlLpupJ1WyQKcfxxKSxbEHq4AW3mLINlEyuPlgpIvDF9v"
    b"u/r5V2pYFYzqlGXFM+G5y2Go6JfmGIYkT7YpdDAuxKBWgrNQmJVcnCDyPTxUuBaUsCqYuqXKVKIyeS+Wp8qGv2EGlnFyk3flqlDZau5iRnT6"
    b"15UZWxt9OXbemTuEAeBRmhMJ5Sm5Ujh1HJMmhWrMwcW8Crc8/2hft6UKa1afNjbLcppKGBdmeDVQc0p8gvUpyaM/rshvxQJeZ4jaH7G5htA0"
    b"rdhYAkIi3V65TBUw3mRORb80NkN1eWXq8YfNQ/cBlL592IaOakvhTswZWYE5mb62BpUpP5GN76So4MxgtsbNXAqaQbG8LllcV0zSzFKpK6Ck"
    b"FwIqNdOmDbPAWNcOl8O5XYW7dw/3CPtYFc0GsvVvFCtW+RqmsYFeZPbjye7hrVonLt4jlPe1lPq8wXsuqhCCj7PnrCJ+qtI44lvL4Z2ZaUHX"
    b"t8Z1ktbpNEBhQLbKMPKy2kaLh2DjQe2laB5iFnx/199mcoU47HIvvr+Kl3U5c8v3j6gpDV+uvfcFZLdf3Yz39K+pTvlkmntF186fCo345OgE"
    b"mwEErVQ19zhRdgQSzPfaXIlpUGlK4cmsipo8m6bT+tV6yB2N96SYwy0KhZnSVgpqjutnPKH7ZBXa+/782V9fenm9i0hn1QRh43iAa+ptRBqN"
    b"/bPRzBi1P0N7AHsRfb/BvyqHN4YK6mjNodcuXKhV0tWlsOzVSoD4vC1j+7RSvBrUW3SNgi3l3yp6QFhhGJ/kQ04WbMJWDBFbYgyq3iKMskiL"
    b"E5mHUwh+w7Bm6MJWyTrvCUs5LGyH/FTU0eK52pW8qLkWKc2/YfujLTos2Vc41yQp/PwYR05FHm1nxts8KW8JtdWB1MPJQhSy93um1e6hKHjI"
    b"T2J9Zpn+3e9bLT0cCI38pBXvzPl6g8q+/8qM+vRPn6smXgfmVEetNwrpevMo7jupGmQVZhzFrUd4UNMZNphA4QvPZQVZhUi3yrheuCD5I8Wx"
    b"ZtKvk50vkHWsJPTxN6yE/lLe8nUmVT97wzCO2bOREk2QOcJHPU6jyHWMWROimV7TDmHzoz2Rys4Iz5PlHy/tWeOUvye4jAZpsjgXjZmdff+r"
    b"yh67wv1h0SlF1T866dW1nmNhbliu4jhFoIbee0Tz+EcYzAPUceo5c1IaZuem8MqKZerNDHfjE5jaf3daNXc3tmlQwr9ZcbLU0uJqVPBo7ceZ"
    b"zehNzenA3JLsh35XPuIlYGV/ArHhmPPjX68fdb4HsXUR5nzWcFYxM6QsZhMVmKrFiqCxTDcNucIlmNo4HemoEI4YtLyiTUsC6EYpK68QZlw+"
    b"rtKBlE0+As9B9MctGrVJ6kSQWa0Eli4zfD/HC0nN4ZuWiXBijuNohiTiowYk3CBV7ScBX+GlmUa46KOANF0J8v9jUr/WS1W9rHNiFWn7pOLl"
    b"pkIMzLnxFlJ6elJmn0aaH1IWfsezVrCIi63oO1zMAHoy/ijCEjK+/pokZkhSZD5W4nuea7UQhVOq+F9i96RNp4waTnbzZWBm+Wr2kC0uxT7U"
    b"cUTK6kAOdBMtmEkFMN6w9RkiIIH+xG1/NEytGaNg2pbUTJyJMs2IG2FIULQRG7sKafTbdGwzp3BwMoaTqvzAyf2eWhtwQ9XtcOaH9KxK8rIH"
    b"55INltA+SV7WtGri/gjmxoXyNPQIRwzrH2k+PVFCUwL2ubcQBe1G0R+pi5UqmvERVwiDdqPITlmKeFMFEwIsPizDTVzGcWqiNqcAWN6obBVS"
    b"ebaWaPlpSDhGuMljUaCvjT3Luin+x5usn6oDKT4yHcdKX0o3dpMUNp53zWtPz86h640yC3hZWJ95RuwmCOXV8NaefEYgHtVEo+8qgnlW43hA"
    b"F0uGsaXFK12eK9TDD7tpCnQBOiSUTcK1o+4Q9mzsbmIl5r/lrKKIb1QTPYIKZs+tV/be84/ZaCKYuj7OyqLOUNkv4UWjXLyXTOLC+e6THuVQ"
    b"VDV20xC71AqIShb2Ww6LwbPMTUFkYJunTKT9wH8cLyQpzj2ZR5dRRKfOXWzbmU0c2WFZf7vlHbCiFaOQuorrbxOMSjcp9x3CQAeU1AyH3Vud"
    b"6+Y/nkJY89AtEKHpqDd2D+VKc0L6t1QHCb2muxZ04B5j2Pp0t1uzklyD5Jf/zvbhVaoqElyXK50cVugzfn2XxHcWAF7aZrC99nA5qIwLmQpM"
    b"s0p+FlAAzCGqqUB2LZNZUc85JYV0fSPJkhiZVm3+KCAY7emfOBVUSD9RHcbYBXE4TC7HSVxRsRKLeZyNJv4nQhCmjrhp9+whVd0nwZLEGG/6"
    b"VsErgKEjTOJyeowinjYbN2bg3BPvsgBCpvJdm9DqFToCPd6kIRwEU1cKO9xWL770xsGFl2sWT666uVgHARsPR9pvjVmynjy5ot3m+LGKPDmW"
    b"uNRUeHxevnqFOFIPb9tSLB2SzDXPaqbRerE/I6WK9vZc4Y+ns2Rl4Bg57TBboCE8wh9NuLeZ8XuMBGhdzidmaHI/A8j3uATtWB/542FnL8IG"
    b"34MRHgJNo+oWvAtm/NAPUf4V2Trz6by3BR6JW4dfXlOX94VTa6anee7SLTqH1ySnH6TH9yU3pIMzXmtjx5XdHcAtqnK04nN9EGugLyCrcGHz"
    b"pwax6niH+KTn9ucYapGAAulm/SE1/Wsu/WOxuIZORXy7pp/nJoVK6j/TOU5Rg/s3lf/LF7lKP8RquLrbU6gaBRGwHEYc37AMHUq5lzrS4HPl"
    b"mjUvk6nqloLjVKXdcvi9+WUy5eTWJ3aOfdbdGYb8mAWIuUkFNjhzpS35LDgfHG7Sg/tkSeuGep0rcx4u079aNIytVBoY3e4M+LKZsn6+T15D"
    b"aTASjx2fbWA6JTed6BAOjNCeIcwKNcnlppMtcIYvL+QDxRXn5HOe6ESJzL6T9vKZWpMEujGWYeDYsGNYEVdQ22kJc4QybY1BMNzM/lRMYgnw"
    b"bfErsiFxl6b4jYVaRl3ZH6/yAeJqTQI1OAJhNSyYO4StT5WEpRLBzdxwmgcdHDJTX+68Q+hPw5qGOzSfkunO3/SeDUweJuOz2ohll1XIbtPY"
    b"/MEc/DDnU/aVI1l7znWLmJdr/QrrriFWobxXmUQZ0PUvk6noKI7NjwacQYthz9l2NXfavMrUA23XEWaVpQ96lsMpjLjALXvEUDbR/126OxFv"
    b"YtaNGS5mVCYpRwCaTLTXjs5WDMK8lzcNCWKm5pblaQMvk8ldjI2HBixK/Kpj4OB/I+sEGazLAOMnl5bmcuiQUmfECZAYrFB06iOEbYOMZld7"
    b"2iQegXnWfJy5KmW3xrHaQKyqvXwm8X61r1NMrbrHOh6ro7KXm41ECYMMaA8DaXTIvl0xjtCwsHQp8R5HSHQGG2UMbAk/wlAjGP4kPQl3vsKK"
    b"ethMVavDu8kit1fYrQ0e3HQxKNwaed71+DH3y3F5lxXrueVJyz51USmufgTRVPG1EncNSVCO94jZ33wRid2BYfsbJuSzYvUuE2vfn33odya+"
    b"rD+cDPRHcd6dTBGG9MiVIxMvGuvHUoNGlyyitmST+gcmcQ5R+TO1zTMrQ+EBfZVkNL9+SF1K6vj+mBswVYThjTIKGF+slyXUvbZ1Z84vsemf"
    b"YLoqlB0Xhe2iffT8Mpv+LSmYgm1ITHSk/PJB5pfaJOsaPIMygfyfL6SEIBMdFzEXFJo74fXSz7Dy6QyXenIpFoBeZap73huFwpZ0D0GMZjuS"
    b"6ogI+SU2VeleQceM3GDaHj8G/1mf9GgE8YRKjK1Zf0WheTLkDhkIsqABK2CEE7XdJ6zX2rDjkYpRfklN/4qwJrt4km2wGlu4GHRA5Y1BHfOK"
    b"hW0ILczwYCZeLKSmQQ6HpoKniklvmJEXslyt3WMSpC3VMeINQ27fdUQ2YVx2dToRb9j8iB9DJ6t4U3GYWh/JX+ulKSXdLnaHJqca31kxUwtJ"
    b"BBYvIAuluOmezPIibUHhYqRUaILpI0QV92C10vKxS1vKY8pfktbUMLCaM8FrpnIJ8pejtYRv0p+jzRWaMTeMHq8GsJvs5/iubi67oRs9Vgh7"
    b"Vp2t60ehxXujQ+TncDl8Skn5DKZ9pz4KaHJmzy9Hq0lPCKygvw/mudWqWm1vVDZpeZyje7iTPOyPxn4LQ5lRCXsGfDk4S/56MiknFOS3et0h"
    b"0MQs8YI4v8oJxZD+83INmxLcTxgQu7KcYU1pjZhIW3Re3yigYJaMM1ejQLwoyjrMX6aTm+WDyZ3PmWcpaC9/mU5CgKwwjP6rVIIP3fRonr9M"
    b"p6ZbFw5HZF201EIMYfX0ZHTqdUbE7dZLeOHGWfrXt34eYucAaqn/go2ztHt3e/ImaM5KWr/JL2fpn7pAdJ3nAP7PHcL6p0lFC1/w5ltcmiPn"
    b"r1HSlOSulcxEauhZ+DlyOEtbE/nn/4ikDAJwCWEH+aLZ7qRm3wLAqocRgTJVkSQZ2gzkb2ENyvCyUVAR/5aGjfNOkYmCVrxY/+gKn7d4MtUa"
    b"dkqjKwk7rYLhdg/nG5isEQb/WSo0phN4YoM8luPtAfooBWY7dlwzm5b6r6eyGuRyh6Gr7rVgIeXXK/NIyil7zFFrwg+vMQxJ29KTbyYmnNnj"
    b"1RXCMPOls2JNpJtpo+qb49VsCSnuWHO/zgnhkTg9niVkyTfd8qK9a6EG38IUNu9omYmiSo2inc/OD02pSb0NTIrBieUM26vRlLQb1qCOd0ex"
    b"TpWzR5TRlGQnhwwPPRYkzGYLQcWJDjYWDKHfjY8QiCocBv8Kh/S7+alb5g1oeJWg400r5flrudR1lq4i3wQy5hnC8E50unWGOayx14+rmTmB"
    b"lNQaqsek+91rSMEP70icue083NT7sYTX8pxIVkquhkRWXmbiWEMUqoXShXoeZbOIQQ1fhHGQRHGtQsyLRMbhhefTVHNBGjpzMCvJEQ2KS+G5"
    b"cCLpWhx7zsO36rcz/DzCg6Gf1OT8Y2E0Q6D6X0IY4EQyrwaj6Ra8KmsYD1uPth78G1G5NryIZny04cik9gFmFtUoP96ZabVoHRRakmQH2FwV"
    b"Or8kpCKqK62zHo652P14tK2dQzzYZjR9DWem9q5H2e1X5I6IQ85yM//1W3qWnee+/O1/+UoL0l45/tEaywvicDv+swNIfDfKdDwaNR5ZDl8p"
    b"u+rqovLegrnw6D7MJBvky5ji77h7yOmNriQqYnaH6y4UIOf7CpCxlbo0nZooDi1Um1IYqlPw0Ixsk9j8RB49ZghrH23PPgkjly7M2TNGmazQ"
    b"dsdFWinydvj//NKVtKNjNteUNO6f4wG9BkGZwoxqD7d5HIZSK5rcD3EE6Cnksoeh5A7nVKdElAqYvlHtU+WmbPkmhwTnivlGdSdeBXtpKmbB"
    b"sGbFqPFRd9G+2UBj5zFCYaQfE8jkCmdLnSpLClHYS6sWbxjAsAHWb+FiT85R9fBHgt9GO8phKzV+UpUNGBWfi8DZDAGgKIADtlbOJjVxrHgz"
    b"SgjDFyKzg/TFbHdTe/o3CudTOUR00pG3V7a0Zn7CnhxdZKb75q9xASjgc4RDUJJlpq8k29TKIf8dBwrjbrARJbA5WZ78pSfJaAyaenbKWWEp"
    b"P+ykJt2iTqJepgtYQin80IyWHru7fGMQp+oxbDguVO2aa9t5roWwZ+LLIJZOXbeFTLHvEOQMlC2KjFYXiDPTR0HdRVLtTowP3CAtkhQFfp1M"
    b"DtGGX9UZab5RVcmeVvnlejHp4FEU2s0hjArhAGS2eLHnOCvY5pEYkW4VuhI+sWJNMFf4vbDQDSO/GocD5VH9MicD6paJHIawamxaN+9JNw7s"
    b"9O028vk6l8jisS4m6EM/RPFmbDf5yBQIiAlfhjGTpJ61/soIIfOT90e2w1qScopJF91rpRlLvYe0JJPv2VrIW22PFJbB48ck1i0206kNk59/"
    b"xX/CRlqqujSVRg2EWcna5kYhl9HafGO7l4mhKjGqus0EU7bzg9WwBR3G0hjTdc7owbDmtjCI2XCZ0xUgqQwAeRz/5b+MJe2ckU8LXllqoYY9"
    b"T0FFv/3KHfCJFWOGMCNf66xi17IJH4cS5jqay9KHgaXyLd5Mw4XFa5WPQqz6bFSUmnCvWuGd2VlJdzxYy93Rr86O7Q0b2PHkiDWmUOh2UZ2H"
    b"/OUrbW1JLzao6mZJGyaxuZQoamGwNk1HY3fFm9yfXX1ZalLbHLom4R7Ra9aq1GbLqA5mps83zCLJ8WVQAaJuOBqXPpNar+yLHDX4gDKQkK8S"
    b"opw6tR3dC2nZOgHtN6r7XjNqRWR05D3W3jBTGZOUubOjm/nYtPhk+zmhaK+IYfyjOAHzE/WkN6MstzGzolnqYW1cp2I8XYdpsAi8I2bmL1fJ"
    b"dezFRwVnozj2OLBlbQ6IJ7mJKv+4xWenEGkya9TR97JyWOTW61+iRavGWJgOKak1Q9z6iOZDbSK63aHl4E8eh6xUS3LlljtBOmD9NUx9KwmJ"
    b"6B1O2Tfda6vFyrv5I+2x3SRmZtTz2D3MxnB+QzHqVuOMTLvjtTymBX2Oe1x+8oUaco5DVhI6ujVZ7kLcAYCMH4wpTOgGXwS12pKj4OavO1KR"
    b"gx/2QTYsqjts1UZXKnp4FgfKDlDHdhc7bCXFdMBg+E7iVGL7yNhKVZtOm5WfB/jhfvU+RkwipYjDM5H7NnWuKGp81CITFUKyVMpPMjHitaba"
    b"N9UBfVXGkf6MWp8u3C20aQkUh49ix6j9kcHAJKL5Ownee4OyGRvztIdXFoGykL7vHMIq+EIcJZpcff0oSRlN6d+WeY8M8p6pOqBNJTwYeEpS"
    b"/wKu7m4vPT1nhRIvNpzXqp09iDyEJM/DRw5TSSEu0EAixu4uKZyqzDYJJJMEG/kW/pgPPaXEwus+TS552YW0t+h39dPlAGYQHRKJQjVrhX8d"
    b"Qz6mexzC1SMxyvFxpvFt5dtahZqeDeihGS+3nLcrlJT4JqG6Fr4t62ppHBLTwu8qHnf20Zuo2vRfrJEG4SyHFfgzSmqpDtWNy5eE1KCa6roN"
    b"REIaTsc0EwkJ8vCu4XBISCJUVWECQne6apiMxxTpn8skgIQm8YrSfYH0sJPAZJNconEJswGn1WPcszIKihRcoukqpK/rkmTNOJyVFX8HoW7d"
    b"DJ4llJYJIF33CLexHG3Y3ipxctP27ZLDR1ItcTOlvduVlcqyj7Jir15MRGWfr2UoQTx/+Uhdt2KYPCyidATg18tHGm7v4QVwZHAzYhhAAbL3"
    b"pC17D2SxY9QIBW8UNGl7hJR7+ADOp6+TDhQB9jcMPdyXnbSTL3RcYmJ//vvxYTzfvnJBeuNEtINC4Y72x/lIsUVgcTTiRBOfiqKgoaFpRup0"
    b"COhYvl1z43CTXCdlLyrCdvM77CGqfebQo8OgBlE3WtQOUcZjl0MRNOZooZhJ2aT59T4qUo0ymPhdrUHen/HB0HJVqA/P/YZd3JVwDi+pyNhD"
    b"34XlIvbwe+ChJanGB85Et/TQS5s+63pZSQqURJkj0fo3lYeTX98j93HCKZyigDYJY2j+AFpzK5lvEbqybss7tKTZtKYyeY0zoYAYZeUzza6T"
    b"rOw5HFIOLWlnXaETXwxiYHE8nmVHK5BLKK5IyWp4YQbyL65Ez+mT12HILy1p+W3u+sy0sbrfx19SUl7F9VSItvqsNj5JeUlJIw2P+bu3CPpi"
    b"D2N4xK38+nZvsi6v75dfVpKryI5Ksj0VwvOuU3dISXN4EB5FjWfndOfD119pFl/KvgXPCtcWv0+8/krDZbws04eS/Q5R0MDQZOF505Ukk9v2"
    b"7aKXllSqNowI2gqqdvXN7ENLmrqX1UnrW8Xq4QoIh5WkCKYxK2vNgD+7wrVMhEE+F5Tsr5qCKRDOMPowM5FDCtbjy8uHl0kPw2GMbUnPURK8"
    b"Yw9VJ3ekfylJUssajQXmjMYz43M9Z9HqYbyXDG1T0X9lBg3+N0QyBlBaIvPjKDDCpLIMaW+XWN2cpcz2a+yB+U9Nm7KdzqNA5PrizZeSpFQB"
    b"Lp1VSBj9iKpeLwnKfKSWioKhPwh8GUkyIqpTAEWGOPzoiGu7+VkXPArtMJKKoq0rt2FNebvHf32jXFN8VeMuT6hJ9/AsWJ6aHls31QxqJiMz"
    b"ioKqlUTVTWms1ZolISqvadLHxB9c3lNevtIUjJTNskpPvbXuX758pa092s2UCHPOK/Fi49M1ClSYe/+h4VX+6Ery2H1yW73CpUVWvPJ6I/Xm"
    b"TxgkUQxEfg9PhjOcaj50aU1UAIFTuMcn85nu5CfGBWD75vBmUA2eyhbrnTqADWieGcPQ8+o+9SksAVE1ny6vNdIQgBqGhxQgjBpeQxSgIckz"
    b"bS6wtGGqzjj6+6PtNSinkbKFs08/QcVUDESqCQOSKFslAVyKs/ZudzVTSsM3VaIpDLptOrHEGr6hctXCu7b8xx0x8K+wsnRVDHF5OUuq5Ag9"
    b"HB7/dfnxFIUDnqYy4JiSuQU72FIcbHKma3rRPO4+0S3X1On5Jx2OqbzEHxMhnU73v3xNkVwLq2wWmO6kc0ph67OVZdkLH4VQt2zxYvsz23SI"
    b"4U1agsXppJaX3fNP2yhobNBUhjtjDbd4yjqtO3AeXQ4mSSMMFz5T0S1/RmQRO7MZHGaGsC5Ok9ayoSwZmlszhyCAeH3vhep/wAH6uXVyDE1B"
    b"DXtFGiW7hPXnODDpO9tiDIFjXrzF5yMd7tDLEmfNTo7hWkfmSaXRgBq907+XFKa/5RhL1VYhCnqjcJorK0SZzJPyQDCVBm1sWbOA8hKTpoPs"
    b"MzGmQCQpx6stu5qbV5XCMBHcOm68JF3923O8uO/6uVgOw2+0JJVeAWj/ZhwFLPAdrwWhFwnKtEAWtO1rC0GoYqt0HvLkv8HPZqK8QxhWOhXa"
    b"qZQQPHEgv48a4kzgW4o3kKm72XzCmW7NELc9nADK7tf4NI0f89h4SeoLaaXwGwVpS792Gi3JLeKJIXTJUDxhSMxYTY0JkeT+PVreJtsZr4Yt"
    b"akhCAgukv6w3L1NfWSEOiCSpxeCrvHWOBPfKnkIY1n4BsZvY/d86ktH5LOHFPevITt0JMN1mRwaatoWLYR0RVCH6P1dsNaNvE+fk8VwUfaTO"
    b"VdkMPEoJA/IsI6N4maP7qRnUIwa1UJMtnZFdeTd3vCx/3KSlQmyFJKOyaVLEy5m5QHN6yBcClQcZ5FHYhgqADH/i3m8Gzzt+bejiZGn+oJRJ"
    b"B8ziy9vlz0VJvzWWOcpWSHAjYvQk+WjKKgTBKXDV6zHI0hQUelV7sbycpCE9KEOS3DcailDlZSg9s0dvBVise/9wnNkrxAEaOaeb4heOndd0"
    b"5zwLOyb3kmFCOpy8wtDPqynEwT1K1uvy7CD3NJerl8crX5LSs7bKZy8iy7lCWXGGuPZZerXC2q/Z9DvDmFgRRUXAnjPh3yynH65PlX/+We3u"
    b"AY5+t52OsvEQ7kMnr1dQvlSkuVVpno3s024tHKYPFSmrvgzE4K96ZxqrKEi2/HGR1JP5GeKrxJkMDB3DuumziX8C8I35bwNYkPpqIW6YhbUa"
    b"Ll5wHCQwawubm9GRchE/oM3NwiesDfU3KV9PpKGGHpOZAAl6HTkO5v74sWzM4cxQcq9uV/xSi56JnhUIUy61KGFY/HAatUhhZWlMylwTJoTf"
    b"cfopuaozZGInoYT/3SOE7c+Wwz3AodnP8368GaXin4D2a39jPmrVQnD52iKJW3e/Gg+YF4B5zhBUPl2gXQlWz/svClPUzyajGXUpOScy2MO1"
    b"ngxlxmuhoyme7ZOsUJ6p1B3rvnxZRiWrpXWllTYBoxDfLAS2nTM4uVIUEz3w27uxjKrAV9OzDd1sP0E/eYSoZ+nYkpPBq/NWG9LMrgl6oupn"
    b"CnMtC43umfkpFJb6ySVUKCmJBWpC/SWHOQtDxrJl9SQxD4RNR20oL+nI5X+F8UXPxZy6XflzRZLmAsh2N3F5ZvcMq0Y3w3n1E2+bv35ce9cQ"
    b"lT9LYIaZF7Zi27S/xUM6ShrFqLqM0u9uIap8lJyJLajx+lTCfjqwXmzNdSoTIjLIYDveIQ7jmkQ31tGzxNxvSIc9pLA6cy29B7uUm4JHyksf"
    b"elYQQaKCV7EpNRlO9be8DKJcNdmENHmlRGiEo+440pNNdbkZHJqxEPcY1lRfAQSUW6+xoB0ezQ4/UtZ7Vjk6jWe4L/uFx3hH1WWGnVCez5LX"
    b"FZ5YXtrRPz3XZcbo50SYthtldvMqxssOXRm4nh3u0MqcKq6WmBaee98/XvUpociHVqCkd5PXROJaFPec/VWn3GRX7zsr6HKGCfmsWH2qFjKf"
    b"dJ91JxbQB5aQohohkxsi8NQNq75Rj7YW5p5TdaH6BMpe8Q4NwKasfDFMOqeRMJDPeiWmh8avv92uvKAO7aIO90hxwKC5DJ8HTMPlK1g7yaR4"
    b"PrJQnTTq0b+pNZok6e/qNdTV5slpcvJi/vc1mc7wCGHTYZvqaMT3yGZjuUIUlOGL0y28fZ8MFfoZorIdGYW3kdkkwoxy/Uo/D5wuSekbBg8X"
    b"5f18yU0RUeXlHznJ9cUUjAQzxh2GPzsEBS51WQAJcjl+qTnsI6cxXHAiurszyKyzhLhnHKt+yJPluBPaozkO5P6MIHl/J1ZC7zuFV/2sUUNl"
    b"f595dRebU+cKt2hrlJoziS9xAq/IVxWOX1JRU6GxCcebgKHL4Z3heKRcURRaqIQHrMiOYaiW/78MdUJVaoVhxBKl6vrPMkeHh4EELl5rfcRB"
    b"3WoYnRJTdMzjtYwd2V2VizIqSDV3N7GWZTnD1bg4nR09NHPX0QAfmuasy37DAWTtMIsP+0h57Yaqv2HTq96Xl36Uk6Z9i0U8k7Vo4l32j2ym"
    b"x3bqrnOppBxe9TIkb/G5GGXP6dk+/NFlnexIC3iN+7kpkeXbDctGwpApQqbKGEjQrWNYhuJ4dqvI7QwmpJk+9XgZSOqoJWilBD/zUUKYlRSy"
    b"C6MCNnAgvgtvFKQavplFZ8AaC2dGQdIDlnm/UBWiFBWiLi8BySlN4GK90cyK+dFhIC03/28FCmHIysM4QvlOC5rQAb9nYnSBfWnPCEjSqMYg"
    b"lvumIcNWwoO9p7nkKuXlHttBlp5hhjzrnDYB4B5LJ+mxAgDiEJAUdou5f+H9Kf9YsBaWHsAJ+GLsppXS8zmV8KKNf6RfTJk8IBtnuzD2ZpdU"
    b"tbCaSJsbVYIWSkDGQPrXtDjIFkbP+O8Zqr9GQVrCTLaz441C8znFi3WonsopkBAQzztD+pJCFOxSteMAObT71vCgs4YwQ7v4d31nY2otVH6N"
    b"g/Rvy/kWjNE/6lJeq7ewFuzTR5dNt9wSaN4Qm/eT2NhE/ri57gSuZYTV4+USie4tBNnvF71Wm6GKsd+jnDAxbOz/ptUCRddP/cMmympkCaz+"
    b"X6KaF5qkI7xprCBbNpmcSUbiyaVHDwcKoxNtSR3hqvh34Mym4NHC4BdvpJrz7RKjRdd+vbJDSpARSXQozgtq1ju8NGDurH/EFbJ1qxJ5bvCy"
    b"4qMN84iUTmK/zTzwAJ9zg8/MjJKU1eENZby/ctcTBih0+EDLUSxcUhLutymIo0IKudnhJCkJD6L4d12d+UcL+FgfTemBgR3wlz8+VytOtKsY"
    b"PQgF6Gf1BKIlhz+CkoR+0PQz5UtJev6Iml0Pf5z2zwI+ncIfDzqWGxYFNem/4/hzrzmc2A4pqe7m/Ibv7jYWoUopCv4iop+L/u5tOwzwplIY"
    b"GCwNAl6BV8ofZjWb0n8OIwaC0hCELOTLblV6gOTjPlaEPVNMkSGso/uEDSj0pRBm7VJ5tEXKUnns3PwZ9jVQyjnpzGy3QPTcZc6+xPylLMnm"
    b"jer+XWQHcKVuPz2UJan0gP3zl7Y+QTmr3ucJOvAVscBmT1F05NKPkbTGc1VT6kEF/o6vp8ewZ4cr2vWB3tHfR9fBAx3hG0C1uIpx9rrvCeoJ"
    b"ZfpE/iUsZQEQma39HZO2RvXHWDgjPaus8GQWejx/j9YGCGRuJPNpPGsfDO5NdJO9+9XyUJYcxREHhbvIdsjT5BhWP7nrOM7bUnzGsQYQ3KEs"
    b"5eo6kYm24oEzhVuZs8FpVS8tzatUgGm8u8+tD2Xpn1o1p0G+N09YDwnX4Sz90xpiasT5fD77Htqer5mSmKtX0D/znf9pZZ+6vqylpk0g8pTI"
    b"E/xLv0IeOK3rApG6BGRR8vat0kNbym1o04M0rPMyX434aGY7Jvs3RINvGEBIbYUwFB+2S0xuO3dhl/zxaEgLdWXdtzeFTX8XD4LOB0/bp2um"
    b"pRsF+FmcIuYAMKfLMO56PJsXkSsvc+mfinBZE+5v9s9eHDu9vNSlLAf7xDSY5x6f/MIv/ge765KuRFbNz8VmKGDm1wJAk6C5bvvi2Xt3XLPy"
    b"8bwWVZ3MtfDnXXu5oPLnqCRvLRPnC1nonh5OdchLyinAqt0u5Au1VFezOOSlogl2H3T+WqY530PUcyDNw2E47oq1Af1wCL+Xu6S9AQCcqBxg"
    b"kqkrhGHDENEvHALGPQRAZW6VEIYqgiwH6HfVTqe99GsYt5+PBYKSdNqG+O70Ydn0CRU6R2Wt52pecqK87CUU3ySMJJhxkA0d15e/pHAShNFI"
    b"Aunfwmt71iypMz3p38Vl4ry3wjZ/HJVmyg6MdFN5G8cRB2SHzjVa0PmWBGDa7T/sw2Cqo3ncwC0rwhNhhRExz0ldEGAGdKck6u0tPJw1x1S0"
    b"EZCIxiO5Q372cpi0LU9aOvbeYjZSjo64pKzIrIb2gg5paUxdE/uFGNDvkBVll81O2rwMm7HjIINVWcMg37DZYu5gtKW5mlt0y50JdtDli9WX"
    b"gJRd8z0PUnhPuTk8cH2pSVXGAOv9bdIZWCfHi/VPF+B3RqZWCEPsmDj166TUpCiaO7Pv04YuUwth+9O6/wqpsYWKaQ1RpsIp/TD4NXZqUFcn"
    b"51S/1CTn7IEMbxE+tDpX4Ppyk/4pfQF1+katvuyUFutLThqzOezDBadnaIWOeJOoeolCA4oHV0Mng3Ylna36cpP+VcUCsw3Qc49z/hh/aE9s"
    b"b3pKnX7+hijKA7MKGW4bPsNps9SXnJSTAE/Ks0pd4F/BcXCE0S/joFHH0BZnfck9+ONYjp1hf8THNn1LrBL6dTiP1foyeIpi4YVllKHVWl2U"
    b"5Q4eZ46zNF1sFt2Z62s79K87yARdC9jBOkIQ+kZ1uRIivzWs1DOEmeVTc4AVguCW4rRx6stLUpkAU0MguPh21kj1pSX921rfhzXzvUc0K3sJ"
    b"YU/C1/JyzumVphYZct+wU9tZzkeeBjJvpzp6wupn5eneGWGa8mi/otpHaMXgStDkBwN7xjtE3iziEyhbNGI95LisllcvU1FG1AfAurpciaB+"
    b"iUm6u5pKGa39eWvqYGH4RDVxBgTuEosTMLA7PBwYBcnDamij6Z6DVv+YSdrDf/aIC49JzUtm1q9jkhqQFGzYtyFckev3EGZ2J91heDJhULNr"
    b"5pwwk4dRP+l+aZ7Wl6laxKwvNcnxwYEZGJl2+q4HnvpSk2bxjssXVJLCSbp+HZNUL6CSHL+N5A77oXGTNKgsbf0754ETND5yf6XwbIRJWN4h"
    b"Zlom29xCR7gLyP22FeKgo9gd1+ASN5MV0nuIAqNcV3Duz6Jn2rVFWL92Said+ebzbW6hxrFLiKsfbdsNgRGbtfYMQVZoVOBFo+wgbxOICa/s"
    b"WUaU7YmVn6KgF7Pi1aybIzUTlB3Xplaa6wfXl5bUtef0rOj30G6H1B7etglS6gr5vF1q96WUfkziYk386Tdeavf1/+q6smTHcRh2oddV2pf7"
    b"X2wMyokAMvPZlce2LcsUFwBcwbHW03zW9e8MkjZZ9xqs4ET0Hhfreycoy4ywR0wW3DX85B5RUR1hH8OJdN3+PAjtucnh6vP1w0uaI+wRasev"
    b"GDC9vKRcXXhG2CgIX7TkzVA0yUtXMvPXBsJdDiuJKa+6j4VyCI8akoxmrkcpLJu6i7DaIVoyYtK/qYBKlD8I9TVb2JBGWXKTZWB2OdIJ6UJJ"
    b"wQyzLtXXEQnz/h0cx3YQVhozSH+Y3ZwCg+NdlIqpxDZ/GxkQ6u1uIy95LWsEK+CFlx4Ji9RPUm3R47YzaVqs6pIjGfMNwtuEn1BYLY2IQ7Cx"
    b"HEilvvQkpw4H3YhKh0lP4WRtB6SiatSYo0tvc8zgJ166Uq9+3BmZ7REc9YeutBUMzVoRCZgqn0W0E24oDGF2rqZgoN8OL9voSsoEsCSJoGR5"
    b"avu2vnQlfThYZapGPMl4iQ+HTkZ1pzJDkprjeNeXq2TAcd6RldFuGHPf3cU6gpQ/o03VsINeRhIOyx0ykH7qGIq0TZdEgAhshTfQD6636F5m"
    b"Vqe5+Brv5MmIpTArk9UOsDTFixneTVw81PEJy7c8Pr9+qEtK2M7EsgdOqwTPZMylJn1b+AA6l2dzXOj6Upee6+nemqSI9Cx/mcEBdYs5JEtC"
    b"cDkJYDRzOBcOeUnx0UgliCmFodY+eOtnjLxPyQpVc0f6sbdMY0UeDIXqWyhF6+HHtbYtiIsvCSWH0lS8GOaQjHB20Rc6V8jk+sGPuPMVwCS6"
    b"Ws0/brIErRp0GyjAydTEJTMMRNfiB7ut50baCMHsmZnUPYH6+83Q3wEusrXclAmbtXAe5PBxVXtOX6TK1JfpochjhKV/Q7fSswS3Kb/w4Xnv"
    b"Zoyl5o3GbfgB7eFD3nHmQCefA9weEFB43m0P+BqFdlYa/fu8orSU9F9flhOYsKFC2KhQv4P/PUOSHKeKOJiIk0uo2b00p+GpzZ1SgB1DrjMl"
    b"SctaNfMxhv757t7qcTVFIZCFFDaeLfC8ihrWHuUYXXpBQwNU6asx44jEuMLnYj+DuYc/zLrH1T6rRvDHVVb4PIziVLYe6hKxIOOvYSNmw1Yl"
    b"l9lQs28/H9na3gwRy3J8tiTuGrCM8MYsYtHps9ggmyCyeYUCibGVgKyCjMMOj3BQbFKWzj1xC3Fi2lANdhMN3Omw6vxpAM0QzdCVqc6KEp88"
    b"S6jTGy1Jp1SDonitFhr5vnY4jqq2ZpCoLl3vgj6tzyAnIpapxVTov1CxII2QihyKkn6ErUtH9Uf+eChKS0HPpXBHFZoFNZqFngw+lH6dmWnh"
    b"9WAGMqoE2JCruKWrVUcPFd95iI3NqWHcQsiCwpTvWxhHaVV/jly8zxrdTU2vX4qSkg1xjxffsoCO3OHRoPidte1eBb9cuxv+VD8zklr24Fsq"
    b"8jQvlXvMsJCKwk80l5f+cP0pkxT/uoiijaHQP5buxJxitoj2bgNTvZc9Q5GyeudMXH/YITMPlzNi0nJNbIpDkheEPVZNJzijpJ7vtzXGUhxn"
    b"fVlJWeuZOHXuHT6hUgsVjPk6qea0fqhUi42bWzDDVKSk8i+DDx6IROa4jitohUyG0234jR4WBOxrF6pmJu8AF+MDjHU4kNpy24nIxil5PGP9"
    b"MJPaTK6mc9E628bgrGBW/Yhna1YQYKGkUGY0YtK/2j3dmAqoqE76MvQ61eGkOlJDwgVITO/4cCscq4OPpA1GQ453aThUFaBqjMTbiMt9imfc"
    b"pK4vrnMQutEWK+HhrOesaSjOsqLfjS+ZL4P0qrjKsy8IrobGZu/BCjmvpE/opxMkvq8Ylq9THy4CzcXpTu4UKoI1BTsAiDXSAHW+kdlQyE79"
    b"sJNcspyf7/ueZxOdwxWeziKbNFVugqO2CeJkCWuJkSN6l8/2vQihOfEFhkWxhE0rP/g2CdYIQnvclqayK8iTRRpUyDvKj115Cj+K2IQHJHoB"
    b"tNXCp/p4oeWwf+vCLvKCjsQM7sR0Y5SRA8WUy3aBtl38BKptDLGaDHXD/PgVPgFTrhoesLkI57mKIn3qZ0aSkiMrNX/o754vJTsk1+T4DWzl"
    b"HP97xFS6K3rjyKP1mB8aKcmj/djFPdfaAfpwOEnPO/cMl8pAxqIk8/qyknTqduYx9vfvbAKbIszaFZUFuhUliu7/+2zz3ZN7obR04Cz4xGQf"
    b"yJ3mQRaH3LVLyUG+6pfDlD2n6NatFsSLdjTrbvgS4FrkZBDl/7jJ9ad981z4dJ7gPfW4IlYSkrIBIopLbphAlufwok5QpW8ASf/9fNe6PCiy"
    b"O/Q9z8GYSaDCLWxDc2lNP+AicGbMxg2PZ3Rv/VYyVeqfD+dZ6BLW0sZNSgkQuuS34jsxyXDHh5t/TUVtElflJojnKy7l49GWsroSheizeg5q"
    b"fflLoP4sBNj6rV+6kbV5Svix2Y8ovTiwwZeLNFEqcXf65SLNRkJJ9COYcHp6bNIryxOhl4thX5aSqihYXE3Q8dF8sfudnCRsdwsjiSwGqF+8"
    b"WPlbeuonLhQs4INKDlamdqdXW6Si8FwtV7/5YDcCwHRWKoM8Z0Ty+flhKUGd1LELLklmIhSq4c1ZkKHtJRP4or1ei0cgfWhKSVH4T9bMlLYd"
    b"nOJLU9pFeGKLNK2fDTaLr3TADIs5h1CH6v0G/+gvjeSljBoOLAYQlj1eoIPkNT3r7S4DqAk1mg1MXZanuYKJsAJWL2wNK/ck5a9NOocmGDBx"
    b"9wKop7QTjI674SCaHXFjIK7QcCTlRTjnCckU1+J8mUlSgwYf+57gE3yGGa1OxUEircfX3EroRKHYFXwOM2kLox7sppXkc3Z5W85nsLWyfjpj"
    b"sSdGsv24GGRklWk62U1DYMNFQh9mktO0K0xsxTyyFs2gsCFYpdQJCAcHl/1Z8jKTFExrzDzip4L4H672OB3VvEyN4foTM3e9qzJmUlW5QrjW"
    b"Sdtx+ID1EJOGw8/TLMDnbJ3bF9hfXlIuyl3riUMOMEVXeNePf9v6yUgcOgHZzGEZwZhWIDkkDAo5xeXjyQ8vSZJYUwCjVKjW4Nvyi/HXbUwK"
    b"/WbXfHRzmElPHCof9sjMYd5ezqO+zKR/yousCMloj0Cnq4WVNKyedNjSc+JTLGXqcOF1QwNLv5oq1CSUNHK8STsnJJqF17q1lYHTvwU7wGy6"
    b"VB9S2VRtejxr8Q3+w01SoDwe7eZ5w7StUrBCc6SrsysExXq2eQC8H3IS0pUuh0Yh9z+AQfEfTjnjScRqCOkWDJ4SraYbYFzg3W5XcNQWD9yD"
    b"MF7cmjKGaSeudG2+GZPL0Yqpch5umuuQB6L4Fq72hEpVvRYJ2BjVu/kW30tOkozHVuT26gZ6VTOsv/W0mKxoIrLE57ZpKPEeLaUVYnArvCKY"
    b"RvDDzOTfqxDj5ZAaA1lBDXZoa8lrAxOeCK2pBzd52Em5LrFLhAwH6zwgRA49aTVZkszR3MB84hzu8Uj36evONLkSmyv5/CrbPIJ/XV9cvsin"
    b"P/pDg1aqTvCmIRX0l4+f10XOjVzoALLd+8KDI65N7r9LfghH3ONz7z9t11nUR44eqbaowjSj4xSdS31CzLtYmMMmSXN76Un/StMPeFKJ07yM"
    b"rHF76Un/+lru0SqbucSqfUYnZSHWFIxzy6QjUF1Ee+ywzRdDFctaLKEyjPsSn27/LVYVNP47PRyoBdItaR+K0palXJNbRsN4xOHh4J2qcPQX"
    b"41IhfVQUpd4+DCXJGgtS6FsYHXg9PV6tGy7YXe3yvUfxE+fbS1H6N7kxbUty3VNfwxVG24eiBBYn26HD/w1aOnDaUkZonwFKc8nlWqdPuEPR"
    b"b4a9bImcVLcKAjASZYCM6Qh2pqQnYu4FS3thGW0PR7I9dlXVaMqciV5Bx+zzuJuR1WU5/KDNO0nwYDtEd3tHKBk5iJ3oYCcKbLnAx9vLpfpX"
    b"spjlRCJTHS3DEl64xTqjyVJiQtY9WZIfW9teAtbzGsTpmcrZ1w11TF+Pn5yJWglPsrDnQelrdQ1v20vCApmzuZdwa4W9D5cmtA8LC4Ultquk"
    b"1PrYPQ/RR7A7cRI7h0knM+zQIIzXG2DCVXm8zVoQmMK84uM5qdyCKU3sUpbTc28vE8vdo32e6e4wnyq0l4n1hxeENGv5H7PVzB5LNymzvVQn"
    b"/Gjy/zX8aDWzAUGOHdYTM61l7IdtT/LQoKKOsJxPSCHq6gXkxElaL89Z16OV1cz1+BEZGyjQ5RTMIOyTQmWEgqxWFHnQXtbSkwp5MftFRytK"
    b"7WFFng/WHXVzkh7iAKlmtmA1/85gDKqM0DQBBIJJGeDtO07JhdT9jpmzk9UNGTl225g/7nKkUYJKQHN3aVwnN7ugyLN1QgqRVfOiBBhicikw"
    b"R35lBjPrr63sRiWQjhNEBEa83HBwYFyNU5q6VPCufQhPropbmFQ+oMY8VzALzbw2eEVwhNRwMcQMzSX1i7r1pv7Uw4pY8VfnH3QWG4HcWE/B"
    b"qobyzROALgosV9EOc/vwnYY+GmrLdx1xpo4RzCDC331xhNJeFKBWXJEFOaDiha3u1eDrcwlmqGjpjsSkZFpI0OjCW0MpRoAxqA9RHcA0RcLy"
    b"oxRTVCDs+bTpBIcaUw7rbwmNsvohCJRoRz4BQ4uXs1BPHVAZ/N20WX/s/8cBNV9RIUcCpbkaFrKcdqc4STQgKF1+MtEVL7aA+5HLgcdIL6A5"
    b"CGh7CU9u+g6067KIPbTvNKTt17yu+Ic27EpnRjSROCM8EplVD7gDxZzKJnDy/p22t8k00BvZ8f80KOQMM146beYSnHIz4K7Ck7BP6CwFwtVv"
    b"y0Nmyq15t0xoCYgT5GiX/3SEVqo0YxPepGvXrr3cpn/LnRybsPTPmuQQop8JSEtGIaLQTUpyz4vSivUxGxaOyrOh8DcpUljh7DB6E/Q7nLwe"
    b"Xc5mUrVgBp089cvPJirkzlcPUd7hN+m4a/TaypA0NYerFeMAZ6eud5U37RCOS4m4ZPvWCyWOhoMO7820o7qX8ruIxWlkg/BojxOq+vl1Fq6b"
    b"4Hr0+GRQydNC62KMy8RIhxw+AHiF5nTCKotwGQMiezOrzwoiFekZPRqkk/1O/rCbnj+bWoVql920MKfcf+D99Hr0PqEXfOGYfbpRZcfs2ZSq"
    b"LtIEFQG4bZ3B6ngTxTcs8ugLnEQfhxq/Kas8qKFl6Cbr1KJde+lNbkQezAjxgUGQYwWzGphKwImTDjhgCync5RNlKA8xkzi5Qe2qEo/by296"
    b"rqZat/lOEv6jv0Te1rxM7YUBV5KQIiuMBAtrR7BUyNuPcFvF6ioCa8pMDRukRU1WlgIrertP6p08uZGDOLeX1JR1uFLn02LjxxE2oXWvVysO"
    b"oVRJNnmsH0t+Bjw2L3W3CPedHAy2vXOSHGChNPqkF9Qhaw9WZ0ys4lc2A+EXisdhO0HIW/1Hpj24rOobHq0mP1EBWv2D5AlRWdjBLP85NSwM"
    b"EMzSc/R7ZBygrutwAqNIQL5UQ71wvH2h7W6yEFi/tRDFj5NEdQU3QiKP7AgsRXY4eMfuLhiZdJsQ3k/BDvjS0r10MjmrMUKuPUzFUiWJF8VL"
    b"y/ThwpI8ocgWvm56PFpjdecZzvgzlqmrGCgRh3AxYpqTGRyVXIv46M+1Wg7Z4ZmUpBLlSLMvaHMCaOCzmmHJkM5SBQSBQjNw13tcROtv6sDF"
    b"LOvYagrZ6GEtOdl24GcagYJRng+3aY5raF9uMbgUC9ujGTzJdk3HSmCklfwQ4mPXdaJOEbEifG8llKKNBuXqhOiLdoIGrB3CpfE2prXWhJ7m"
    b"fQczj5C0GQ2qKghncBVhYii5dwo2L0nAegWjpGd1p9m0JKdoDXlfj2aRzg6BphGfNGY3+eEbDU+0PXy5wZhPOCqaKy6RE8YL9h0R4z7BEcnS"
    b"bYEs7P1rEeDzhRJfeFSGgQFaCCHmK0All+tbwDCAmFdvlj1Xz1Bctyo4kRaOsCgo3awpV5uJsWYmLh6vhlhfdy8SEgLuQUghLOUZBtC76wom"
    b"OmVyD6fuPHlTULcmMBjo1TtebjqZMusm8qavO7QF52lHL1fyzFWQLT+s9l/TNukqrGbboKQdbtGKuXqHnKE9ob6bY3SsDLNXslPSZszO2ApY"
    b"a18uVJMG2E7Ce6g5KxyjvXQoAe1al25SpS61kLUaG0rljAoGTlG2hUyvhoUs201be8wyvzWAQmvYIxhFqV3wuQUvmEpItowM5dtYdRGpbNbW"
    b"Qth52FBF97FADyYmXvgw5J3TVPWsSEy4HvDKvlOw3jaPXA8OkDovY6/wvpdldmNI92tMbqcPNOFbMIN2m3RBMEnyllgHOskrXs2UTJ3Vfd3D"
    b"XmMNVsaGcs/GLayZdgoOb70dZ+lbYs5xIvBlVm2iY1b/1shuRegDsNFV4dGOWpY0zIBzGWSX648XgPJxkgMUS0deOad4wh061BaB/cXz3p57"
    b"rCmkC2d6UhseKTAYR7nDwbhOwCQc2ILa1q16GpAyrWAHyPeWy/XbqzNwYw75yToFZHVC6DkQbJYV4MkOopNS0l2KUxx+jG57ZyhtfeGdZpDj"
    b"9HaA4GM1DXA4/U0SlnK2cJ4aG0p0Ycuqk1/c2CW0mw8bSoc+LB7a+9zk4299xGpsqNy3LmQh3NrzaDtUWPentizQkJxFHf55cTvaVcTx8r6T"
    b"kt+6A661lx71b4s3mTJ7erYendA+YZeAJ9CB5wPVj1FqLz3qH4qGbDe6A061d3LSP5k1UExe/fqdvEfw4RuBVpvScG+NvZXRCsMiGD1CYDU4"
    b"vgmGDbKOTxJefpReLbMA9zRBhng140cNgSGkRgqEz5PuX3f58kkgw1rCj2e2DaRdU/wRVNjub7SssOrosM+83apTUSM9jjSHVTfxLIn5YUbl"
    b"CeQRPWzZx2dUWYUmuTFKMjks+hMllezwCpUCQJMP7PEWu6PAFYiEkTRiBkgsbFjwHORquI6I1ZeInDJqU8mOtjVvIljSqOXH51FtEq8oNz3r"
    b"eDWpMjiOLkwFl6iYynGDrFMNP1b7ESegC10+5KZy3tYMP5p4coXKzIzXhCaBUBAwUHBe3bldhkddvbQn6KA4vVQSBMRUJAcVOrwnFZ6Fytod"
    b"M5nRYtnhJo1dvaTTW5gcSH8JPrXTeqICdrECcFwiS5mGCuCkzFNtIasXl+H5lJU/nwqz9SE26Vp2L9NpKztvbJ6gjSKg28KH6QQ5P0fyJ1XE"
    b"lUIx7wxIGm7s+eJJ9ZjU7HposCp/u/gh34s0DPfyFbnDcqqqGPesx9f9lgTfkqMVoB7C/LRRT6QtubYvZb+MJze2cRNOqqS+f17t2fBF5RlL"
    b"oSHfCYTpGhcEAXR3Q9YHqXEnNMJz2PA2o0QVHcbgAbWYTjGiGeQjppMVXoW24/QFg8N58sr3NlX43iSaOy3aNYyFyk77rZAZVO1KMOum0SGC"
    b"kOMCRGE/fIRzWE//VLBvET8QIsHLVzVe0tMQcioUL8bdJbtXH+B8WU/8aMDQVNqTZfk6/ZmQtNVqkj4YlJaHLwDm/ErvSZ0evBjqymDw9ArP"
    b"Br0awei0uil224hTXTz7zmPKbjY5dglLzXXfrcsvHFi7fNDYmaTbVcaPpbSKTarLKUIuEuGdw9fosiF0AemTSfeDylF70DjkawaRcsU7wbeQ"
    b"4pcxV8LVygGVOt1Q6t4hu8nRrNhiDi8cTnIhZf/YzI8XWjoNfVRWaUNwvcP2AkB36nHzhHVitlUQsr3Mp9ykowBFyAuR3qbLHbalNcZUW3B3"
    b"1jWy/soIZtuGxcnrHioPExqaZ1CSQ9/UIZJZHeOEdjAzHQ7Ve12snoY+vsvOXupT1gk/GIozWCWzhAOuHCk/2SVj8aweCFA6VOJhPuUsZ46N"
    b"CqUvdfRw4p9RSV32Fpg9FEaanllYkmxxjjiTwh6v+kGK7ct8EkY62Pk0gsC2QrjHx3dN9VyILq6fNERHtLKxTEnVfTOLy6JkXcJCovaiI+hw"
    b"dNA4p/ns0BZXxBTmBchSR2ZRn5mSx+4d7pPqsUGL5Kbwz2trvjf2Mp8US2eQCrrJxz318AE8jktF8E1GlMa9l6S6au0zKAnoHZGWZSnPDSy+"
    b"/7jLi9GpTl6Z9haUYuLndoRopO9tsszdhdSGTVacko03XPHvptMmNklwUrza6cd3aNyBJLxMjKEUscUABoRd9ph8W65Jgs3dSVb2l/r0D+M9"
    b"3TDnzuq4Vf1M/5Cf0AFxo9xo/hWCW8FC9c/AJKeFmlgfYmOmjbyeYwYwiRsTvgkMtdEFkXy1f8hPIzena5oJFUIBApltV2i3Z6ssleXwt/1D"
    b"fsKwSDcojQTcoG0UH+5xGlVYxhgPMknJZzrk27FqSH+X08m8SOaN6WQzLIlpZQmIEOtK09UQxqfw3h4H5eax1CFgnlJ+rYhHa6HeSAp/JgM7"
    b"vNXjMKZ7MB6Ya4MsJIw7VjnIPj4n3aCx9WmoU+sf3lMuOjMmMz1ro/M2w4KA97T9xhrid3t8MtCe5nD6qyTJn543k8MyFmuNVDeRYtzDyKRw"
    b"4y0uFDoSVHOzW67y1k8S6gZlhB+tfpKACt/xRwgTFfcp0nlq+2QHq/GnzSQbcUSnNxo1owQzfPhZh+xUGXFUq4In+zsZKacxXFabr1kvrrBy"
    b"zKDZ1bobH3BnSGRMCVhhRcApEKQmAvo7UgZYRkVA9ncMk5fGxjDlO9IHM9kVzNhfFtI/BdZVmo2GsWCk80Zm0w24Q0v82157rJ6ArEQri5Vl"
    b"IHstJBtYrCm+wvZCkqODwXAcfZF1j1lrGgf1l9OkNQwwGW/1rSCjiq/NZqhUl/fdmk4FZC2uPyqucl6SwtJjhCx5hOdCnLBloK4lb9/nMgB4"
    b"itca4EFpks8VhSe2n5pA988YJkVDYjLg3Y915nhavoymKQNTn2P2dkWx+jkc6jYZqXaVvB9UjayoX/gj3ahJObm8iOTNz8VmNOshmmyXvPlc"
    b"re+mpMX+MpMwfFuWJNNMpYYmw4xmgZpUAWH61iYbjgCpXPd3OlJTKzhoWn9MfN7BKvt1nNTJhlUJB3p9qyXi6jDO/vtdowinyIX+oSYtndTR"
    b"qWf47H4wvHowa0bO5Tgzk45EqTapYwWz+afC1qiN3CkkDdDjHt615RtFrCi9L2229Mtqe/01XKzdi82Zf6wjujZtaQS9qAzdEBjtsCBHk25V"
    b"lznTaxvLSTn3z3Ck1eb/ZUXPQqYeQoHDTBIoKvbttyoA99N0LEJ/eUmzJZdL3Rpvbav++K7PIKbifN0Xb/J8aigthM1/5MhDTlHJsULoNNhZ"
    b"LpK0flo7Xw9Acx+tH55SrnqwrQuhLJYq+GjdWEt6LdZwLdaD6DUYYRKWOq3GleEC1Q1/rLUjEp6HnzreVUHf+xGjM+lsaPtObmckF4fT6h8y"
    b"U1O9UoZHP382WnA/7UxX0eFUpfJQ2rFyyAyMy9TndHMyC41chHBHvNjjR6qbBFfoHnPzgn/9w2UqOuQLw8BupAVtRX/WtI9kb/JT7m4rEVJX"
    b"Oz7bE/wk31K5Ax4zpt3ksLOyFcu7u5hiSvs7LukJDb28dfvxh8VNn7cezX1q0Df99/uylYobvXKHWtmQ1RGtmtOrsPEwt4eHQRs6Maq/bKVS"
    b"qyuOUgiMVt0MS2W+Is3lVLBpOisKXztebYdZhzyQ7nmoFZIXYyvpZDPk8dflYvCpgiX7l6z0xJAYiLLCj8Ogvy74uUFkGSDFxv8TA7e9G7np"
    b"SRlU/SOr9bgs9auMHSnTU6b6d9qSCuNWQToarMy/G5uAlJMOgnvOmttzq5BUbSOYmYuUIHLSTK5iUq/+E+0/0hOQMe7xW6Go4eORLx1puBD5"
    b"9vieD9FhNPpLTiruRJy3KI9z1FV3+zsDyRXxaE4VrJ7TcoYX8EQWS1OGRRqtCBCyFlv7h5s0dCYdMdMfM9B3ZjQ7lOfpLvftwOC1tRAPvuSk"
    b"ohnbc/TUSXFkDjl/P6FFdonNosN3lZBVHmqSPBpe7r1FxOZ7ByPgdqrGB5sTDWAnfjwZjkMtW8tA8ieMcfjv/qEmuaoLpKVuCluRYvkEZbzu"
    b"Qnhk9COGyA5Xd6fwDSpa/mQeb6qkgdigZnsd3QmQ9y8BSZsDNOYOEeb4dYuetoePuVLu8hwpvnJyJh+5ysm+q4MIf7nJomb2jqJe7ibv59sg"
    b"NLHCTYK0JHkxOkEXn9KsFRduMip4w+xGD4/H6WEnHNqSI8fKB/Z8iruEWH2c4udyWfjNsBpUQHZ42TYHRaPnRTyW57WtFELFcXSfXKmAGn/I"
    b"+VOIw17iUtc8ZPDo8TO8JSwlsqUxNX4mAPWzk2sKTs3GJuWqRahnX/QlyVIO28TUfJdmgol8YTMR+7BLDspNUrp+5U4es+Zxsf0zvmlJLxTF"
    b"pesw2uNoQmxqvCVRn6mo3NxAuNm49O6tbKCS9kIxX4N2ySzanuwvbUlHIQKYOruLHA9tSVhRFQqpXy7hc1clh5jHaEtaZEEb8042bVBq8N/X"
    b"YS1t+ZgxxP1+ltWQASOYYSCqLNysnIpBeG7VYAUEkjRpMNn4HqvNOswzmFkTWTq0+851er9lH0sbZUnLR8gLxr0Y6Fg1XMxGT/JbgsJVplus"
    b"OxQwbICSavbgfgcVIlL9dYcWCUnns4soaTMkV7TzXgpKTrd22qC8PsM7e7zUFMwSGvO36NECsq2/bCUVQuBJ5o8VSGEjXMvqtGoGmMfdw6Ds"
    b"5bAbjaTNexjjXC60sltIHLYV4qAtHgpl7It06sBVxW0FD9UEMTlSJ2ffx5gqg9dfstI/kbfFCJV7IHX48BqWEYGQyDujd/Jt4T23OEpwooer"
    b"1PUOb8kTVl7Qsb9UJcfQHjRfC8s4RyhBz1PMUa41wqxb3m2ThgF+7Iys1OWj7tR/xm5MM9RX1gmQkr5rmvT+XKzW8GxGVcqp6rNNapC1/aMI"
    b"ZEwlrXiMSoKOjxVO2miFbpy4OUzKujlfR+nrh5kf7geWHVVOQSRaxVsd9Ap7HrCnqG6NLR7X8QRIco8kTgmzsUMSbDwlPYwG6tt3F0Oj1h+z"
    b"L09pJL3aoMJdh9+r8dk69Krkck/+d0PNXghkSGbrbwvwAJDFm/zbPl5hi1hDqooVF0M6NC128lbFDnV2IpNFmh+z0cP5eUhKIg1brVR9fQ8C"
    b"8xHe2uPoRJC4wo1OciJ1B/doM5QUdABgzC3kd6SsO17ryQ74o4ZixcVcmw/Z4Y0ZQUmnSyw0Jfp9ZSmHQ8YISkWKrQs66vR57l97H35OKFvV"
    b"Gqn3TUPGyte9bIJSlZ7Zmp0AQB2uoUUrk0yWJgW+yPuB9rYjfmAfIIzw3yrmgND61+dZfcJ0CEoqfWGMofsGMPqg52DWIQ+V5WoXdIW7zDPU"
    b"P89EpSQB3Sqc3XfzfPFqYZrLSvLVgLeaw7PZsAOpPOImvwRjNKhTqECccU5aJcebu85/JE9I6x+6kgI/wC2/u2vg7M3xajYUSMwwZPuaYev1"
    b"aDaU8VtB7LxFMVNGjK8NuaB0NhapcTxWOy1lVPUPvylXcayrZgorBkpAK+xJA+pldSTpErFg5gTZ+jtd6V+TfhuaGTenG+hJef+zT8Epbd1c"
    b"mWLIAfRuDu/NIi1xyatzm2IAljbCwyHSUqgqzCq9txXru2eYk4TR9nA3PR4QhCpxTfbfFLgaaDfXmYxRSqjvGuEpCzpoLZpLVoaxQXVrfflO"
    b"z2k2/Wp9+U4TEiM7/ggK3bOLeoABHUoTfsQx0OI1959yTUB+uon1MEjn9lY29Jbz6gXMz10VTOms4S5Rfpl66Dx++n5xHf90pYbDYfrXt36o"
    b"nfLxjhzLxdaHw5SrsAEwkoCObovuUjAbJqY8xW7w5bD53Bf+mdekg2FW5d5ON95fuB5kNLs+3J1Fgqv15XPmw2LKXYL5TZrlcJVl+sPq0Jie"
    b"E7WLWeV7nCv/2EHPF17kIzBNEVrJEc6cw2PS8he0ZsibZ89+6u8spSnQ8L0HpUQDAdKMq4hEStQiUb6gEwfFbOe6DouJewct8SLePzug3Kb/"
    b"/aAi2UBxfITPpKK4Kc8iJZuO2N05uDM7qQurBAirXsibOtWF/nKW/i0JA/fgboFpnLta1+Esdd0Qg8a04oDvvqp0KEtSRGlALN9tNGw2XLwW"
    b"DkFhsEB550ZKw9Ch1Ztl4MeHvKXFx/vAiwnrYRgcucPCd4hMIz6XCXNyuQwLRqDtwRLbZOY56g3/6kSD9sP7+oewpPWyDUw4HdOzBJd9Bgo4"
    b"x4Z0qFK803yh8UNXKnICQqxn0Wcc6yj5HSiQdY80EmJ5XFRNP7Zx+fHR1EwFug71B1c0+xCWtnQgVm3sEiHl5yB2+cdIgcdMskm4lR42pZWW"
    b"BZdqykS3LLJ2C570ZSyJoCQ4E7ci2G1sV3gJRqCuLsK91M4OJZYdXoFxNDURWvwJnEPCuZ8zPEl9YibZo+eqtfoo/PCV/il6BIf7JLMdOqov"
    b"X2lpTCBzQDr4AP7TKa/bSm5F2EfW6EoMg5wVM48Kz+JUoYflt6EATRqBNrpw0T324FrL23cX0AmgE9cldwxmL+HZkAa5e+QE4/n0k+/7Hr6S"
    b"G63zLEml4ntHR8YHIAZCVmgJoinKzHGKzLBHDIeTdB9PKhT152jzAe7LV3KA1oVBPteZlB8Hh4GQ197uYyv3BeBU+bEkoHovnz1NysxDFnro"
    b"SrnqLcK93hV5DmxfFDyzk3Tm284knvN8aymGSOWtNsvZlhnP12ckcXzYStLY2o0H3PeVV3AIhkJWDwmw5igucDljmjR0ZuVZ/sPtEYIbMfai"
    b"+kD/scOtpry7M8vkPHsLMfYhK0lVAULyUoxI2pkeL1UJeQymUYpm4HjHI+XCUXvDpJHGAaDTXxgvHSkL2qlhyuqg/CcnrTePl470Tya5N/ib"
    b"SVWA7rom46UjSe2gAQtw98hAziiwh/GykXKSe8Qg90bZVnWDgMY7HOk5DjkEQq3y1m4GtGYl2xovGenfynK1ujhygiJRXH+rAXMRpmHINZUc"
    b"9nZ4yvEdxcTHaDPl0EQBV9US3/iMYioS3gE4vTPdpFNCG+9spMnN56ZDcwYGFMpZM146kiB1G7gGt4s3gDXu4cmeMKZMucMseUxfTsp5vGyk"
    b"wWDKhrI0VWAwki4+V8GUULGqjFIf89lXP+7QSNeyHNBjvYuI07CHtT9g4iVmDBiYePFx7xvmZ4lZzwRCmyhI7niTcEzyzRge57si02ZQhM1v"
    b"GVvTfUWKa2UCipHd1d6JSFJebdCGvMjlAWRen8Gu2iwPNiMkHvYjBtZEs/bXOa9uNl880S6eWkYZn/FLY4vPmtzbGZi57l1dOcxL2SUQMaa9"
    b"1T1BdLwDkRRW0izK2De3AX1weDPEPqLV2XJhENrMYO+GqyH4qUW9T6aW3IRaSF3BDHUN/bKJhoObrCWcKC8DK7XmPPLVtRhgTOXwBvIpt0Fw"
    b"YYf/9HEX+BH11xqer5wqHjqEO+y+JxjY6ufRqbjfY/dVtfEykqZsPSji33KVfcUzWtluEH/9JBiDk8isSdZ4CUlCrTioLvJPP07uej4roQi1"
    b"vG5dEeH6s/dWD3bGAR/V+cPBAbvLssZnWJIiKOy9Nuosth3OvvqK7sptpkXopA75gRofb7ixEA367FR6mX0qS+uYWVqRpf60B6d14K204e2y"
    b"CYFU90XeIkXfBOAis+zmzTZQJxvVNffS1t34sJJm1YN9cysTafUPM8TDQyopUDDoFOk7Zf1jNv7URS0pmC1PrhsvJwmwPlnItikc6Ghuxm35"
    b"pBVd/eiQcCwBHRavhtc2mzh7YhYjP0OaFzaX1UNkmmBFvZ7qIWVGd19Pe2ULfBvx2Y3NW6W9TXaQ/lKzlTmkT8ONhRgvLwkT013VhoJzUHl2"
    b"+FTPQFipSiH/TAQJ6k5qabzUpMfDb1+RJqBCdwB6M6vJARUQJ97Ytk3QRsMXd7AsVVNChhI1qD1mt1EOMUmkaZ8sbfEbt+p4DWaG4JaGJpJC"
    b"Bh1kNzljfLhJbpAXUIzfb47+cjq1HWS438CP/g6qdnojnLXh26/hw2rHQymOAWlnppqaLyqPl4C0pbWNankpcrUeVtn4BgJ/QA2fGukQgfSH"
    b"hBGQ5pRadOGDrK9Zwld1+EddAz3gQagY+iP2Mv6RYhUbxsfdnTAqSKsjmKFkq1frmVM49EJq2AjGht7uFMt0RoNANYOVxVDbJaf3S7SExR9+"
    b"h5o0xM+D7TvoFmuIKo2a9G8teTKeE4wuW9e26vhwk7r60MlJRN9+OucxmzpsthkigE4+wA7DDkHqMSSEBVFpUL1hOqWM8VKT9pa8L01CWgxI"
    b"Pa+wIKAmbZfPZmqwzfjF91dvwSqr3tf1MyftHM8jhx+HjjNs1lW7ASyqzTP+l9ACkOxoCT4AXasSrZ7zskuQPRnSNyCYM8MdAjorb9qQITdb"
    b"aZ7UOV7OEsTV+Mnw3VFzBAWdHa9WMeiDrTALfgoWpMWrmWqW7Kw8uQw6DFEU7SCmsjSm6qT80BECzfC6z4i05rIchig9CV0O62/lCwkzoax9"
    b"t/HcM/jHfkRs83IxO3UqbI5YCWY4K7uUZmza8SJI6wjlAaMtrdncB0Af9kgjHJXdQB1Fiwqd3hv9IUTKpfWI1hTVgiFX2eIiTD8/0vwUwXpr"
    b"WVrgHB+m0hDPscVzIPLzya8Rlf7NLks3JI9A9lNdeIK6hTKwGsb7UZ8NQlN+VxhN6d9e3ZUDboA+IFHoT7IzQ2mM7iqfF/lhiLCSg1nzko7n"
    b"Lu+2gPiWDwmMwlRTccftfTYbLu6jynEws0OQZDaX5NoNhNAj2O0/wT81DNS8HdLWRw8Z0uEwda1m78rEDyhx7XAxJFZLzRYNlHkcUNsh/Rtv"
    b"fVZ2JJwAQZ2fjzbHm+x/azSXM97Mti3in5KVCZTrMZ2pp9rAnYjrj7hlSoaKhJiC+kqnG5ktwExkj2whSm7qFV0zRCASSmQeaVTqHCs4HGMi"
    b"bR+1dCJyxpPsHZ8kKmsNiTiRrFC7it+aqcSl5mvx1ynWNGMV8xCRsvRXTrh5KdwoOq6wkGA8SoUWQALiZlmoG+4Sctu6+I1oZ2X9qOwcHlLe"
    b"0znu1p0HfolIisfA7C+6qd6DhzciktbesYzXk5pqww+rgcBZM3uuGleoFtX4MIZTFjAWoBVkBzDv2sEO3DuBJGIw0SKez96hInOoSAI9eD7l"
    b"QeWthtFjfjcZFWmKBAKgTjdWfEKQHg7meYqWtYeUmZhglEGTHfARmsSOyQQEUHdneAOPv+nC8N2dq8ZtkPoOWeG9KSR0CWQMvP4RzWximEhp"
    b"zdGYr4a02Gch80i+SBUBJVGKVQz634MZ5vBUh+GgWAL9kBI2CUB0HvrB6McG4tkImwSMybS762LzwUkeiMyssSYTsyELVgg8P2qIXKYVVnRY"
    b"sE2qYaT+/LEnTcehZVdsuqi9DuTRiitps0Q8dJgKrsCN77An0aZpiv5IjfjjB9gSbhLzk9zuwpuiHv1qoda04IJU2n+B+ncz3PT800cuRklq"
    b"8rUBIEZba2GYbwlW/W+M5tAwVGxFWryi1XDC11vZFUB++NPMCEkqwgsMQaL0dqzgWteRyHPYAHZaHaMf2w5miHaEw7dp9oilE+XHk2HOpJB2"
    b"gCGjQj7Kt3kGK5PIUwxTGSQS9sTEI7Q2DyNJBafQH6WcB4U3v4vXGVkrnxrGqQ0qWvf4qa0T7qTlDhtiGraZQ69rvYXkrjDqRpiF3uAuwqIY"
    b"J0nPjcQl047BDfHFGSdJj43Uudto238EMwC0dCcvFkrq3Uvvj5eUlJOInBu4mylh8dwwVlJ1KJrCQCtsrh1XZOoUvOeMGpxuIdyfLViBlCRv"
    b"rUte3Kn3cK0e31NckXIIq3QM1QIYLyepKRIYinCbss8dzt6Xk1QUDd0y1xdM8joHO1RSpyI2C3+jhXw6mTUHxqhAhGZe/aQSDsds/qngMqbS"
    b"Tdr9mK1TgtX6G8MDn6ikjokO/ng6hKQmPFv0B4j+BLlZn6IdQlKuim+qHBQ3ILNbeDTD4k0FbC5mjTQU30Z4cY//qVvr953Q+W0TO5WsTOZj"
    b"eVApdXqwYj76MUrS3r6pQey6+aMGuF/tcI+8JDMwOkvYyZirmxXEnZkAdVov4WoItarwgbe26FIroXh4KElFHULnEnjH/KHZg1l1GJWKIcHX"
    b"jzQ0EuOetFhLv2687koPB/WE8LqLVWgbNAFSWLCjoteUeUQCw89CtxLOMGMedfW7ldGLDRNZe9ix1Qa3CdOSxho+10LrUK2+zCPDkbs3jh/P"
    b"06WWfO/7yzxqkFPrI/xok5YaqEI9hR8t15L992wkyiPn6t7/HsJSVfaXT36yx12AnWPsTpG7RLX0JoStzOz7FIeyJMkP2K7ULsRrLSUYnbmN"
    b"ko4MxmQ0fAk5vAX7/nWs/EyihIEG9YzXG3+KF0ZLnryGiQbWYLVtZh2b1cst+7t/+MQbXc6uWbniWoPo2HgZSv+6UqCz6Oui7LzCGpjqlVS5"
    b"nz9keneB43Y1j0NRcq3WoSUnlHtrvNywcqaYTXIUJvzukrJDUsJwgiG0/EVhQE1eYHd8hi0JUeRIhk26y/bjVdmwpSajL4b0DwumyY6w6w0F"
    b"p911lMcTPR4FnB87Q9rmKjh5G2hM2si7hqc7MwGqJO+AmFIBr5fuo7d32pLitMfiJrM1zb3/OIhfFbCF5NCm+ul2SpDjM20pdxX4eE4i0nJp"
    b"K5Ti8pkJoOR8tKPJ8UBayFVQD3lpC/MdcCaCN3TUr1uwytqfq4OmYpn/6D7n/IxbairxIRrfDVWXHu/RKOwSL2JgRyXJvhrilXxQuNqjqxh9"
    b"Qsp2GICx4tNNq76K7slqLB7VsW/CRjkDl+T5OikKvdt5xuczaSyJ4jopB5jYa/Yo4w+DaWeVueHDpgDwssK6wBcVYZYjFrmN0gKV4RmWBdHH"
    b"kLyui25fKaQeRGYHQq2yS9wSOGSqHOxs5MxyZrfWaRMbV/h+wGBKQhhBR4/04MdmqOt/U6UJICUWBAA="
)

SEED_AUX = {

'member_spells_seed.csv': (
    b"H4sIAAAAAAACCoW9S64Fu44l1jfgmbxriKI+1Azc9wgKVdWtAuycP3xih0iupVDmO60DglshUhRF8af//r//x//81//3H//t//2Pf/3P//U/"
    b"/s//Y5Tn7//6f/7vf8la6x+Rf6T8a4Nlg+2fIv/U+q9ayh9G/aeujaDxu2LP72qR8k/5QxgboT0Ifz/Tf0r7p5oP3PF3RZ/fzed30jbCSIT5"
    b"T53+u5lg/ZuIg21/pfy+Etgrp/83tH9cysaWZ5CyHCwB/qOwDAfXpODvBz629ASvnImMmMnfIBJjzw0ef0z6R2IQmPcE7EWD+Ni15Cf/KHJy"
    b"qgT4b+zqg1Sfd/ujBcD6gqX9yFEHb3L+VuG3vA52cv4Y0v+pge3k9IexOYglY3GCK+f9t5Z9g7UQY53fKogdY+smp74ziUE0P1lzLbUn8Zry"
    b"rEBOA+xJg/i81WgZAgzkaM6kWSzx37xVNriX+OSzM/yT3XfWfGYSE+yVwD521yDnWR17+DAePohshJa/68nL3hEc8tUHgeMrM8F/o7d3tz/c"
    b"nojwJyS/9dWYtOFwscf7oq/4nEZBEqsL95DrVEelsQNbr58cdzYMYkPVvUr6R8JGIIaEAIx5BzO941kNebRAtY2wkER9tGJ9d/j+3iwfTld9"
    b"/pW6EeRK36z0O98bE7jxfNLBDbF/ZMu7nlvJzo4IoZXmOOjbYOJGLd9JG31vbr78IXRE+IO2HzNc7uYiqsaWbomBjdglNfhZCSE/99kfJsQh"
    b"Z5wRP1+S+Hf6nRp/WVMt/R0Duql7uLkRGn5Z5DtCyxHGHoHnQKsU+sbGv5va/HBN9DfwXn6j9YoNarQcofZWObDP7y05pPCDQMyMffNnN2xj"
    b"YbVjlf72qb3qABF+Cug5Rl0brE6/ixmPO5j54ppmGS1UYK/b3pJSDlnfYLmDQc7s1d+PiVFdY0jRm3xKSYb8kexLLwXoXXFYSxm3hZMycZBX"
    b"UPq7hhvBcHb5u4VgN3xEkvLnQAuw0JycT1KJgnkKhYjicFX8dy0P8GcrOLgTLc4QGTTV+PjEsV+1gBpL3Cx7tqyFPIkY0uKCI7LQGn6HY1rW"
    b"f62GpALv/tbfqapkZgdLa01w29qJvlc1EB4DJX7X83fAuzoSrACeiO1nplTmQWAvXICQlbDlfvMLGevBaUdwfvjvBEksvgBaceHc0BBVsucD"
    b"ux+3lA0men/axHXsRpj4cdd/okaL5HtR6TJR+3m6SZO8m6Q6laZkh/twDW5A6z2ceXEb3YDKd+c0w4WrzqS28ir3J/Tt+zuQ0p5S08t1uA4r"
    b"NHLH9UpgV0FdERw86LBCK6WmD/pkzIQkUjZrfgofEb4UGC54DrfoKz6nUXCqCZYrBeNO7yB6Q34H7cA/Bf2qmB6iN3puh/Us0gaP+3Bw65Ww"
    b"BmUY6Qendyxk9nsO95+C2II6mXKXyCn4u9DgMyl/NLgzZMLNP28qMjuCi23pG+4xkDkQITbrnPgVP5RlJomvMG/wQuyvqbERQBO/YAPKt4HB"
    b"CtqYB7ZvCn8I+6C2vFW/3EgpZAQ/aPzLioTEElq6RyTvwGKdVIlrSwPxsDQHjHkn30n7/XblQTJQdZkRX+J7Cycd59IqOLuywKLfCELnUvkw"
    b"aclhNW9wxd+FBC4QtX6zIZbmas99PyALZ3XcQEkI8TPBE1VzqIBFsljlS5WhiyJ/t/ArLhEVXG7PTpFz0rUITtpluIYtufAOWAsxyXdKLSRJ"
    b"v6to2bfSjTDIo7b8dxNPnxzOcLgaH184SP1YRlUK+vt8ZasIefnEwZW8ivM7XM0Fb8lSIW+kfjbCRnhZ4GYK3taq0Kn8ijZ/ud8US5WBh24S"
    b"klx8NsJwsKGcxxLKQuxgbi1kKczPpKug8zYsE/X9WGtuN/A+1lrxd360V/cQPracxOas7iF8wb9plNcT0A+Etf2QJ+8cAW+67WXMRhjkhR7f"
    b"EcZNudZwR76uZ+d+NdpAlwnZYUccVmsi/Hx6yYr0z4IDuaIR3EKZ13BoFjR9qzs0S8GzvqoS2BzcEPy9ewQC3j3Q5EiEjoZN1X4MvMEDSQxZ"
    b"1EmzC8qNZKN8Z3fndCo7Jdkv9VSu1b2usfTH0V1bwam9d+x32+05tFwHke1EpUk6wiFdraIbuHwFPxD8+vYZWOnL5T9FwMUjQWywHCusptom"
    b"DazfgY2YUr9zt5j7o3NcKvyO8DuZ4gJWO0dOHLuDyx6kolecXQ6iyM+fIhEF86H2TlR93H2BcKj/PnCjBS2dZDaxiTVu89S+aJD+4VggrC3r"
    b"L3hcbsDyWjcbQRAhf0dqIJg0lLD79hg9oZKNAPvWbkduXDHc2XrK1ICTH06hMY8vb7CRbna9NIhdAZ6F1vi3GV8J2yfxpChPKMVZMRJTYzhF"
    b"AfObTp3EA/nuqwnRuAKzmx/m8ok6OS7nIjMXgj3EU63Q5vweWx/39AaTQoptYxWHC4vM9EqLNYp0udBbv2MPUrPrYyHZxI+/Vul2jjHCI0uW"
    b"C2dGezYmvQ6hP1mzCvHgy7slB88Pt0tdpGViHy+9cnH1FLCWOmKNIxB7msmLNK2M4MsOdNdlJIvO8LUoMr23t5Zy7PrjuAsEvktokUMwD3YF"
    b"QthYG0xnWAQZgotaWCmP01kWCK5DfOBOodOY5/gOx/OchBB8MdpK5uCVX0lLVTGQn9pCIZAfcQb6uLCWEf8dRVl/aywFVH8gvOGHmLR0PBUl"
    b"ZsepAAGeGYOWFGhxD4kKhZ1LULXwKzeq1nXpK6tiJ7YCk56IYOhAJ7YCk1ZEqLWyoDhVFQLuCB64cCHGFXgwAJsodytH68L1DBnTQmM7n5TS"
    b"OGKRtF4FVYkcV2eqtKQhcMpivRzMZtj87C7OJPDzS3VdedkyMeIPrB93jTbFpJqQkNav7GsDszKCIWH5/bJJQi4gX+H5vo8dJl7dZ9wGV0pJ"
    b"iUE0kx7SRtLe0Kr8XmICgQ9KDYMQLo5oymgfqNVd2WufOOnf4ULpS9rtMKs/E7KrYd48hpoIFNfQvsjL6RMaZD/Lx/8QCL7e/juQaYHhKqqS"
    b"+PhQ0hTrHS/95zo67RxfhxVUDbKb3CjVMWngANtVwwxW2j7pWTB9JqL9cZHTSaIWOgNNwxmLib/bCPIupk9jKgq0xwZ1dtpDct6XA+E48Oag"
    b"JQzwvCq6aQSOOS1aOMe2QorO956Rqn596iQ1Vg9NeNhIik7pGQ4gNaVt47RYR06/eSOYOBAI8nOCf/1zagOVbdI38ZC4zXOmo6pu8wYDtmp2"
    b"KODTTHGE+lNI7rdUI1mMw2yVYyNsMB0hwZcFyq7nLly03V43E1G1IEfEU0CIKjRKe9wrdJGovQ6Ldx06I3A+jS5QezM8S7rsuJNt8PqylBZz"
    b"XeOFrRDvXFhbEcyLrC3CDqUywk6AKO/V8MfQjaCYz1jWaRsHAtvGrYAJ0uIsamGK/oZLbDj+6sWSDgQ2p1pZeBX187GFKdowFtekY/6k68Am"
    b"A1dIPq6oQDh4LpRg6W70JmQg+cq2WjDyHJSH5fcDf91VgXCEU+K4bZU9YjGw0p3+MrD+1/kRrXbKFHX6MAt1xLnTwlz8ZXPGUmC66Ypd0bQi"
    b"uPSdctz9BteUnAxuRDSlOfn50XQQtvMgLL3fddz3XlNKgZUCod8XoTVSjf7xNtAUDIY0Q9vcXTetLTLpfJBeaU6O3SlH9rfx5RW3wQhSifJO"
    b"SbSuHVvP1YDM59YXKs3g0yArwA/GNlg2A8xr9/FztqHkBXFRGHwO5XniymhM0hkuK8NwQ4UIjUWZ1j67WYi/H7M2EI7dHBZN38rh53SQSJ5v"
    b"k7dDfI+EQj5Ziy2MEcVs/jaNNoYzaS7ina+nUbZ58MCEEvoDG2Qs44XNFNO4/GRr1una4JoiTrZmJGM1Pj5JwOPjvFxOmNF2iDmtQs5El8gl"
    b"ONX3Qoy3rraUVLzTsjr9LoYjnRWStUjgQpUtVuy+RdfC5HFfyI7eI41d0ovcpLaXiiuWYCUrYTmYTiyNTw66VX/yHgKBj8teJspcDsf0xsfB"
    b"Lk4TpUuh+1+AhW6Z08EVFZEvSBcljeOfxBPa0m8fwdNAqL+vuBR1PMIzF77LJGsjwPa1EVFFBAJnInY82S1JrAXvD257dagEgatOrxWlqAZY"
    b"aUlj7I7sK5/TPxA4d6lXsml8b/ZKuii/YuR+CgoW7RqXInT1zD0nYp9eEsD3rj8QIBqCB3BXwenHeirx7vXW1VchbgS6XgYhSmJVgxCqp/GT"
    b"oOvEUpj6yUvqaogQPNd12IMfvlzzoHor6IjxxJfe6BStn7KEQAgpPefZOh5NsX5gxkDgpDdW5847sG7ALdbbwu0ek+5XJ3Bnh5Xr394rDRLY"
    b"SstVty1UPS7Se//exYjTnbxsb5QYi2cCQRSL0Tr7qBJsRFUQSwdC6M1RaJAAk0y77dUHVbQFx4aSAec7YHTa158Khz7Yv+gbH5xFUD3VB238"
    b"79Wnj3VzV/ZJTtGgZdIZEEfhrHjMhjrFOCIcDWhnwR4GO6tUmAmvWHzSaGsH9qLzxZfG6EjzK1Q3QWxx51hz/0a3Sl9xsTbFgzOkHdILUZ1a"
    b"J2wXLqMjLccmekMU7VzIDaa7qNTTGxII7LToq5A54lNdQgLft39PPEzRVyX+xnBk3YictSYdnTJgrywKp4beXuSB/gZfAuEcbtBFzZcZPTSg"
    b"+JbRWeKysnhHfLbMiFRCRSthRAKh16IeNtsocnMLjsgwpBrWERmGdeeFvelbxY/QASHC1y24wS1/pzC7fgePO3geYC80FueBfRAOJq1ESN/C"
    b"iMxEl5+3SG56zdGQa/B+ROpixdzREamLFe8c4wgtqoMbYsPK+goJMGm9V719NW6IEJWhn/D4APMVUm2HDBzYRW1IsvlZWI3baS2I8INCGsiQ"
    b"5L4IfGUReIv/qIXAzruaLH0tzw2uBPaxqxLYOV1b7gXZl/H+ErMRBiHExyeCf+dS2RnvG8EIwTkWBTG6C5CPjIoRJu3EI3toOX63wYJgWVFt"
    b"W/f0owbGbfwjSD00g9Rw4xravr97cyA6IoC359xAUWZDt4uhA8HyKf0ZOg+EDTYE1wCvK7gBu1quWpM7uCY46+pHU8TOsdsdDPT2pLfNA3wY"
    b"yaPZ/XcLwbFzOhA2koJ+0d20Gl1uPqXR67/7nV6VexSQ/6e/a7dje3RSULFno7Inh6MsuhHmssWNTl5Fs7dNJzaHuu52BQ/iohtfYwiBA7ve"
    b"wYpgP5XHaAR2jo2OMhYbeAwSvc9VdQwI2qTBP8bE3+XH7QqeQif+xyE63C7mbN8xgcSVUjMbgoOrs9/Bg8Axp3mA3am3AztjJi2Pyvp0MRhz"
    b"HQgv2AqCxc6I0TD5IFDd8HCz+tWJsVZWj99tsCLY75/DGoEDu9/BySS4aA6bB/hcOLP779YVvAqCYzcvuYPrHawI9gvcWO0O7gf4tCoXUF4v"
    b"KX1jjf86vjTWPEbYYIit2HvUyu5LwghvOvGFucuOL2/wun1vhv08to/qEOgZhvJIlzEWKs5Sb7bjDEs6BybtOMM3a6hbZljSAy+NMyzpsUMs"
    b"n+EgkLPrYt4sliobYRwjbPCkeRYH23UaYUmPXUT298HxerkR4Q27ZbLQFGKzCuhGRHjnnAG9KRWnUWMaekxjg++8k/6ZNKWBTOk3RTpl0O+q"
    b"gyd+xU+WKcQxVzQzzOOx/TNHNsMUKHrI2/6s5fjdBsvBkEP8Z70mh856Z2TV7+zexEcfrt2n0Q/WfKbRb7tw1vFdigrxyInVP3ldnXV+vkcW"
    b"8azUtsbV3qx2n/66rqwSz+snbWkqcN/gdxXBb1LpeNP2EOHdFWkATtXjdxvc6CupOnyzRKGQ3TNvA+HwhAMh/Usp3qCmDpqaS6XSOriTd6rd"
    b"+bJoEF+UVg76NpiYGyLa6h0MvMvjfrZGYJ936zTIVxuHU9u18REZnG3gwLG92yTw2BVJxW3c2QwRakwoWfO2rXjBvRC2794uB7HHlX2GJ7yj"
    b"lTM7Mal+it9mbzQNX8/eEVxiGuM+u3nHNgS7TT07Uf4e4KQC+vo3wjvKddJDaGD/3qg0jV3s80tZ3QiKCH6ZngNYI3HFm6MT2MVxDPqKnRbT"
    b"HOOozzyulHNMHPibODsHdETwNkTEuGE0QvBl0YwdPAuC4+CfQtgumFMJ7AI22x1MTApxnIM+6bybRHn9ns/ujecSzTmB3nQazbkI7F+xQmAn"
    b"zATB31jFtIoIsYFN7+B2B0M3H+CTDcKeWwFpaHrs7ySRjzCxfVPGOCa2b8ow2cSmTVmjN1elsZ192MEpIyIT+zZlWeDEtkyZlDOxLVNmr09s"
    b"y9QA26hd3J6JgcsbFtLCZKfuhhaG+gHWO7gd4GMzWRjcx+/G53c7w0w3wrz/zggctKwrOMzsAywH+MhUNyEeuGlq0u5gIvEbczAshE//k8n4"
    b"d79LIw4KLkzm53fyllEvRIDw6WfgeZ+QfSeEJ4bJOhBecC13sPwb+jB5Mq98VoH76a22qgf40PxW2/13/Q4ed/C8gw3BNcDrCtZyB8sBPgoG"
    b"TfP2BmVQpvXzu+0A3Ouiev9eu4P7HTy+s6Pl0nEtm4/otun8jtBfB/hGuHNRgYuZ4GitHOA3TcA8TcCa3H9XP7+j+Jc1vf+ufb/X4b5gkXg6"
    b"sIrKWr8PN+7gieDgQbMruJc7GChvKaVd7+CG4Nd0Q5+fRbHRwtiT9X78boPHZzgWlD7vvwMSs3ua9XUFj3KAz6+Ma6aoDcHf+blrg5sR+ZyG"
    b"3rGBY5mJYKPfwQPBIRdjIjjWbgAbshuyhXnZsejOwrzs2xY5cmXMkz3ee/w3k9zCEn2POJfD6FXVf9rZZzch+poOXQsDtWPpvYWB2jGFz8JA"
    b"7TsTbIMnYet3qvN6IMxkjWTpiVm5g+UOTnrRCgr7s2MFqYH9CbaeGdx/0/g1sD9RMRhcajNb2MxwkJzgQuyvy99WoeE+dyODtFy/otUCZrCt"
    b"SiP0reGae2lt1SNkfa7QOrsJHc1JEmHsfkQbDDfoNGRtNZxQWA6rI7a7022R6/U1NjGAb2se7tENNhxO7PR6WTjDJd04TPbZruqwPVYplEa+"
    b"CVlRwGNY7rzcZy1z39Q2mBNjioMHfty1zvK8YBnY7215XrAMrOldAoNkHtMKU7Fhmv6KFNuC3Y6X5NjgaFsV2mdkLs5yH6QMTK1flQrX/Jay"
    b"PMtVFrHKUwLEUHst7JGZDsmliq3ZS2BTXrKL2dKB5MS8FeriMnl9eX6ovDc35wl2wsmL/uqcSxLgkYzNK/jyFEbpGJtf7sJ5rb3AHlRAFdhY"
    b"EJJp1mtwc/vqYCo3cEW/RqfihE/3gxUpjA0LLxdWh2TIfg1Y1ZkyMBZR4NiRuNgxFXFNIiykEY4q8Jau2WmCvqpzUJpjgCfJgLN4Uvzsawwv"
    b"rATJbLVlhdjgczKq1Yml4UqQHEQR7HldC9uXzFx2o1q+EG4jemuMPY/A4AYbcceViScgvr3QY96LqQwwUflrp/o24tkuwrUq/c6/skgUY30X"
    b"LWRsIQ+JysT61IXVItkjbIVqL2jarpWdiVJRSClgTEUyjJSoFsGozx+4Zou8yEuSUqBznvqulRLVIi+4OXjk2AYzmYkdxS+Sr3dMYJWUkolT"
    b"uRUkXu8QufZsl3jHQwRSOCXe8RAsKZJ4x2PXMju9frTsM8SnKsD5AtiLVLTz0ss0ZD82cBg3iUABOYkXPaTDfV3iRY/XdbIVjMQbHbvG3+dU"
    b"8/wPzyk4hCSezqgdGllJvHohFdK5pXQyJ2Kl0SFfd9Buz+NFcAVeGzx0IQW7UyF45Mk4k/LQuAYlJ1LGIj75kob6e29+ToFl8YIAtuXWw5U2"
    b"o7Q9XxqjNnTq2FCJnee/lGOj+j6IjWpQdi5SCq6YY0vYWwXqt0R8j0mBSlORAr1eLRgrYVhNKJ4QEcGNuk84EWh04w9m4EmRCFHSvsEDt95W"
    b"TBJt1nfmdmCDSAG4ClpeMXYdiO1aQiqcdZGdJVLJkIyxVW9iJ0pOSZd5UQgc1/ykgjRG9xqRsKUK9HoQiSraDnUQIp3q5VzPSjda7C1I4vaO"
    b"vA2PfYJu78iA1HyRMGcwBCAyDLufJpgSVIMnc6KqCyonUFmTSoN8vvDpSHQe3okDPkEjKoOcBRajRnlRKhPxjfPK174LSS2QWBKhA6nF8KTY"
    b"7napAto1zDeJnrLbFPaxWaRd6VaU3fCxSHUVLVgLI9H5VBrU/ki0M5UGASGJrqObnObghVcPVz3RXnS3B/RBMA14JDlxPVhoDFRU+i0kvXai"
    b"8uPcSISj7s7vkFKHobi8vURaVt1L9NSrFbVbRQmZsa2jy5oslL7osiYlShPQmSyKNkHc/SRbbU24n0l00np3m3M6mlm9+UsJJvPFpxrtqQT7"
    b"y0s2nBqoaqKz1O/AyrFDp1RofCjRJujtofHzI4rls2uAYKgBoq/PK1kJhn2XOjQa+Gwv3N4/0Rhn26o+p0NfONhAsuKiL9l5ZcLTFZI9SgYN"
    b"Ei1Iso0pySH1KAmzWqJVwVv643om6qe3l2EzOwqHa4HImkQBsPffdPBVh0XFrpcPbnClbiJOWJQVikCtsvTOJyPUx+uLMAbJ81YRUXO3bePl"
    b"YCMt7PTGihm0hZaoWJMG2TOS9V4D+qhIFD69d01XyZ03ajANFXjOe5SCFwOX/qhP2nZSgMFIjApBGeUMQoRt1BHBoa77RjEsfMjhQOais5eM"
    b"0CQDPA8SZTZbMamDB0pDYhu2ypYAL0qQ9EFQwUQwXrDQA+z+AZokc6Jk9FyQ7CQiY5B7LogfeYET+OQwMi593mOh4eqLPeakCfrY08hw9Xlb"
    b"7lW4Qw0j7PikLXIuOXiBKyptx7HYYxPYK63f6KosE+xwkF1K5l1hQk80bsORIxPVg32b+ElkJb6Jer58ExVFWhCRIlQMnuORiUq3Zr96L2tP"
    b"BAooyZzkC3X2TYP1ha/Yurz7J5M9zL5ic62bzFspqEZdpAxvN8lsK3T9cu4Y7r7kTiYVFHAEi+EaJDmGfegtxw4fboH+P2IVrH0JBWd4Caih"
    b"yayniwPcCdbBpMure4T7ZOFRaqOj2zjmDWY9HBYG2j3LMcTGQi3pysSiMnqgk8hAkMDlYBPmnbayWUGxqwEWpNKVoLlHUAZEBsRsUFFGgO14"
    b"RuAFr0LXP1/5lf3LUdjwhp2my4KDv0T/TsmIBrbVkoX3h0hplIg67O7yxcFGXeB9EFl46QpsTMWOLtuy0GmTUpUBg4qXkIwMFDQaw6m/986W"
    b"k9XgdFk5wQ73nogvyeqkjt1gCaf+y1i/bYTjnSIxEo53qWgDh7tdBp646zBDA3vRLcmXYXbcO77y4Tneg/gEjV5njXkbuUxfLd3f7OAXYbEV"
    b"75xfQla8U7Aq+T/8KytzpeD2nk5fMsvC6bstqgCzlzRmQr6kLRpaUNtG5YAWbL7X9+Ng0FIwEajMT8Mr/C7k3qsaXmEsLIHsGY3nn7dfbPrv"
    b"6D68N5yG21iwiZSG21gywxlDpIlATVi1sGGncniKNTzM0sBNrelhbtAvR9Ov3ECNafqVX0tEHawpOPFy8h+40VSXgzt5PpxPQhslViNMjg7t"
    b"QzWd0w0uT5rO6QbJvJrO6Q5vISv5nr3ZKKSFa3ih3w0WTIt3pfuO856iUMHdDItbO33PJx137Q6PNmhBb5/mGoC3L50IWsBjkoErjYenY8XY"
    b"aZEI1IxJ42VqwfoBLVjAId82C0pPV4eXX8P/voPaTov2Y7gNHoQdg0w6cn1xle0NlxAM99bvk4iJQAVHWlrB38XHm5CjyteuUUVLiGdTsiWc"
    b"Xq+ueDeKBtio7VYMsrBBcqxBJw9gdS3YIY6tuSM6BFJKzsSbAL0He8ykdwwQhDT0QXahG/h1Hx0ar2VXhZbZWtAUlNx3fVFWhWOPQraTc36Q"
    b"j7z4ZnI3cW3g5dcyFO+VQe/gFIcAj8sxrGWQFq4+bwyGNwAvOuJ9kOiEqPAuu5Yp1Pc3sCHvRnKxp1KAwBd7diqsdnLmoLwU50kYvNioQ8sk"
    b"32vo/sm2k0/QCspAbAC0g3vOO7owY7hKIy61J+ifREMG9CWEqzLFQYvNSw6GRhRLMENQI4q1tYaTswoucXxyUf1l9Q0AWVECgrxyF2X7bi1h"
    b"AxWSk0XkhECsSXooPmmoBDWw2WO1qcx4WoN7nmY8DataVUrFnBcNsFJ4cDi4Y6DS92UG5SZqlgjK7X0ZYDvOzA1e6Id0JSxQPgvHu4BZktV4"
    b"KkLeCglsvYmPoPvKkhwZJIMBngf4OEbu7yprBvw6eGc0n00mM0wqpEPF87wa4cFt9zsFEBwHkZaqZPA6GyqYYZoyUG9RaRWI04CuyNAjPhOt"
    b"GXqsaLpIZRXiVGpqRLDORNnN6JxXotK3okCK2NvG9jDrRe+EKYurU6CTsH3joFEBTEOjoicbernuJziS07Gj0lmnO7340hcwDc9ezQ3fJ5Fz"
    b"pjyqHClp8RVKAYw9PihM4PaADCGl7xTA2ZsJgxoh2k2vf3J0ssRcLgdFBGOHDDisVnJ+GN2XYt6L7gH+STx7Z26FSUXhsU4TyEnFLHj2wqrO"
    b"jjkowcE5KI8wZkJGqxsewmdvsGpSjmIsgxXSZP5JPHtXMhZfQEjjQODszcaJKka+hdCpNi6RL40g9/vCWcwbzt7bC9+JQEErFVt4Cn88xyqr"
    b"YM5NTHoJpXj6PlyVcmec8gXZMCVpWQ2rddwYETy9awognt4jFeOaVNLuS7P4uIuZkCvfJY2C+smdyj3rXBpqqXhY+LxrUTKfq4M7dqpzIall"
    b"oNXhmqwWevLMJa0WumPlJxfdORwsdJq5tRTJCC85fppVDEWmm6BC2k1mCP2BG+UTOzlRoof9K7VC1nQWZGmViTGSEvOm64qfZhUem0LG1oKR"
    b"c1eC+QBtgeRerehKyNtARVdCWr6ZRDF3pvwGkwzmJyf6FRJM5ARPKp1hrjLjRdeKraQ1Ui789VoH19tBWJVvX06OdlLHzkFO0HAFGw+vvl2N"
    b"Q+z5SM5PLlo0n2Dv9DiKY/eBxl/xmfRJEhvYhlsqBBnvrz0FYhS83LhujMcw9z3wfJwSELCsW+O1zBcc6zRIMceeGxMzfUMGhh2xw8/Hb486"
    b"abx1udWakzgL3jsTLGhixiCzoo6pZwtlrZMUc5CIt1sDMHUTC/0xyTRNsN3uwpGDIxjW1Xy2EntOaTxbuU0AJ8zI/gm1YorWUoiLdfQGhkbA"
    b"EzZ9RBWP0prkwDU2W7NrvCn5HlYh5ot8JkE8PqJjSeWaeGzGJxerQ5/ggjM7DYZ4xZG9mIoVNJGGo1r05k6LJxZfnrhwa6EM5cSeN+MgHlbc"
    b"GWgxk0Ua2GcSh1VHlaWYOZeu33hO8U0k9r2aryViLo+qkMNXYhBa+RKDTHQvuTpUvEniIFQnFPOuZCoGlZVMRVcP8fDhLgjyPkS6Y+qJsFPW"
    b"/OOV/LnBhrhqVjz74sHEzTQnjE+zoLcCG9KiitQzoWiNYn0RSKOyF9dnokJ7ztkQp9nCbR75a7vzWoAbOYPikyS7blQoO7N9zyk7s0vMxG6R"
    b"isyNG6iOtYG3SlOQWkOwH/zxZiIfoPE44nuahSD1QlrLx+6CyT8xdtxpC9RcqXbaALEMeKfNG6HCnRbcO8oJBQkmJ8OnP47qYBnwqQ7ycr0F"
    b"txi9CQRqg6YK19hswquZZ/iGCwM8L6n2qnCNzQxpVbjGwn013g98n28IPk3K7o+xJ22zUJ5zkLg6OVg45c2ziA14gJYd68G7meJRCjocL6sz"
    b"v2fUpTMOAqv0CqRLNl5WR1JunY4N3x54lC4Ye+JMYlsb373PPjuqxiWYZ4PYRDieyvQqWkDAKlqNTFDxJ6k3WHCrxTwXX4xcVhYnwgeY7nnB"
    b"g0UhgTjH4H4qO1eZKVgL3TC+APESXsWUQI2H5za9xcHUg1IDvNBc9C3ThCxb16vxEFzFblsaL7fJgJx9bZXd/e14VUDjeTJ/hGn/znXmNnY2"
    b"VyOrluPjDVVSWqhtMLMdDMmnJXIiNB5+evMt/GxtKJ5peTQo5YPwRmO3hCveeE3p3bzO+Y6OhujepvGakmC+hfZCt1CX4l5Ie7sMxPNH2+CO"
    b"Txqai37qxINGb1G0y3wmIA+8YMQLRPuT6uB5uMu4fV8ivLrPVXkX1sJOmNwSLbVzaVt8nF3izvmO8XlgWuUXq/fyxVs9+zqyHKy3OGxHE8OS"
    b"88oy4J9Uju/5BLtQAqHzpHPdxlkxmwgVXiZGx3u++jIwuNf7PIIBR85AR091xvV7ZwP3rNlPBFay8YjLzhEM8LgZ9JlGTtZ1H1f/XR/sPXcS"
    b"8QqaR2yf1yBCn+Sx8J3cjZ2An6t6IBz0wq0zWyhqPHyyDzHfd8ZlET4n8OvCoR2J8Dv7xunFjOT0WHRMIFu5kIsvdQOezdgIgyxQp2BdQ4Z9"
    b"rZtNOfD+mWIdefVUN6mjVNpJzcFKJvIn2jdAJYLTb/AFNcGkEl33DVSJ/hU0vQKBLdDBOVy+/ePVDqoB1SFEuYvwkHrpTKzxasdWROrgfrtH"
    b"DbnmTQwhg0sC226+z3FUEvtM8FqYun4c3kz/ZF14dXOTauD9Lx0gg/OQ4pM6SMxdSPiOFvzmhKMghx2RMcFmdEz4THrBDRer0/vtOhtPCOyg"
    b"p4/dJ+Y9x6KB2xIiPaOzC8lngqG/vF6NIbQ6Aa4UPXfisTrTYJB+XYZBlk+CJ7lbfbsMu8UPB1ZEp4oekyrX3LgcRxzO5z3p7AnxQRU9k3jM"
    b"gcnIbbbcXxjVGUb2e5DDOTAlBqHrZZBj4zpBm+THDjDlwLi+HrZuPuOxypEit8FKoun8XuO4MmwwO559kyy7ah9MX8m1zDKUhS67iekr6TyM"
    b"lvGRt7nB45anMgt5FUqMTfk1NWZCuWmuIaIv+16d5uBKAuFjC3EwxhZuqBODTLqPxiB2RHWO+3d2TMfiIp3o6rPdRQqvdtkaneINs9bbYTUx"
    b"FJXx+AnNgbLrm05IWs3KJp2ovDPmNCsb3HZmO8/Daj4fi9Sp5ZbuN5UykoMW5QL6wOZOTM5IpaPF71Czd0r68kE6nX1u1c1ut0BKNnfGpzR1"
    b"ojMpzZI55s3An+N0ZLzgycQ7s1kxamBPukf7ik27efnnpDTjN2CPt4RAiO7ML9igkCQNpIkemsx9m8ZaOQbhdkr1I9lsgAafFm2wBFMmdUj2"
    b"ok4bPicD+xKyBaywRznAekuLNMz6z/RCK3ZLDLdCBlLMRAoa/L7vDVQUJOWY0FXyrSjAa0UgsDowSJPLvt9qqMPiCRg1von7vje5E8axi6AA"
    b"oxE9d7vEVKvSPcvnVOlaHM9yLVcjVsctZTrL3aAHA9rhVtmLsreMcQpacEypz5vvJEOX/rzEfwOBnRTGCewx6cbuPzk3gYHBCfacQWp3NuFQ"
    b"6+PmtbFOp6OrLevUlyEWYJRjATaYju8QiqGUfdFPrW9YYdVhuEGepABTModrwSgVlIFa0MaZgXOu+RRyNbnITrqjBuV88/eDjWoJ08azSVH1"
    b"t6Myf3zdLn5mxN93zdEVEghcynQUKYa6sUpHeoCvZpVxlZlbt3YkiMUgfJw4n4wyKWKRUKOD6INhCrkotpQys3yQ1Sma5MRzunXMBIPdDcDX"
    b"O6odh8EGY3GlpBm7itxi4Iu9Cr6TVxm3/PtV2GskDqYqgxhbyGrzlV+Y5DzykzJu+fcLtDdEpZZcnWDURTKzvtYReXbsw6w8H5PRVa/rtDAM"
    b"vADMZvtw8DULaKlgUwy37LDNZBZl6tLrDWcpeXFybK4X9gXRdROk1Yyq9X2QRjZ8UNkL1az7vDtfpwN7UA21Lx+6AfJgX51NuE8hYyDsjIhP"
    b"LeEa5SrPR2BVz7jaGuMWyF2cuhSsYRes38TWYP46VZOSr9xYX5Mig64bsGskBFPWtEPPbvC6Jektdti6wRVNIXf+go9t5GCLRTKOscQgg+Ig"
    b"PhPj61WMzdf+GHvd8gLXIuXl6j/qfPeqBrjiPgxRXJkbAalbC5Nn8xKZ5b8jX2zAa0MWAlNyTnZ/bNA4Qhdo5bTFexb0FuB8j8rdnVhvDoZ4"
    b"RuS29yjM3djq4Il1zXtb94IRzggE9qi2pVtQL3LLP+8Fe/tGoKZHjesOZPgEsZFi2Du9YDONUEc9Ox9WKFHqUUS4x3YOYownzrVesIFb6Mte"
    b"Ovfa8ZmMgnfbEmBuUOTkYMMeSQ6ORY0rfN5z0gR9ECvUYtmxTQ5sNr17VJjt9CYXDaNVFWeDUf+u6uBFH68udthzGlZ1kWi4DEQB1/6kOJhf"
    b"cdyERSEU9cHoUcO0wdXBk2bin5RbdL4LpnzFAdajumhLencwCak4WKlJgsuX6LiJdFTbvI9COWMF3v3Nm0zHQpmsXe3SadF892etSoXsyx7V"
    b"J68acomJ6pMt6QHmftr+ybGo2YGDJ+mKYNW86goBj0kG6rocIu2DmFLrICeHOwrFyhstcY69KPjuS7zoAhtULrtKFQry5WnTHkUDFTt59Cq3"
    b"Hi49EuSpf1mvqNbiftorFkulNGKPvnwKq9d+C773OrgNkzjYbrJbUfXE9bNXVCFxbP6BSZASmwXJZ3JoFsfmBfF1qstuCrauddsukZjLghQZ"
    b"uDyI4qmYmlSFN5c6mBjr0hiJk1uZmYMHnheRUeaGZY+kyK2v43d0zvjRFkmRW1wdu9vt7FXs/pVnmPKpFGOzDARhg891585kQfKZoB7InR2J"
    b"dfvQ8U8eh45j27rJly7eF758uCkj+tUjp2izavMksoT2ybWp7HAWgTKJBJ/3SPYdinkhYAV0fujPd2gHBZs1gr1PGtv3XEclGPe33o0ahzkH"
    b"u7HNsJe4I6tWDoLEu2FrRkbk3MQ/4HoH6x3cvuVuD7jfsccdPO9gu4PXFSzlDr5TKXcqRb8q+wHfyZE7Ofhomff6ecB3cuROTr2TA0VXkeP6"
    b"gE9yKIT2ICj9ztepdgLHV0BXCHx84kEYglTvhNU7YQqEreSOcgmxcx7arEQG8APWf0MvFmL5VnjA4/7xFMCo/XrAfNNQBy/Clg3G9zW8vuIB"
    b"d6oN8rHboMJOX5A2sRV5YtNLH8Vn0rhgz6nEO88EMNjSmgsCjVPCO/eAlUrZCqccPgj9e3d4wHytjK/wtdKZ1u0qgGjH+DnzBx7l+8j0A77L"
    b"zqDmDwkmwzJkYPTv+fiAx7+RNDSkR8oOGtIgaYNsyViDWZBecezJDeV8ISevWGDrtwPOA6Y3ZYINk4M4BfxgG2Hep2oo/UHYpNM7FtJgxWp+"
    b"3AQVTKgxq9epGllwQZg/M4JPJzzgji8/hZaCi0OUAWTG24Mwv+6GB3zXbkZKoAqkK74I6075kuthvOguWv3jS7936Afcv46eBzyulK9JNpFT"
    b"sGAhS5512JbZQhTp2i4xQSl0Hrn0U98VBTD7aNTBLKHdwfyMYwwyCbs5mMjRmDfJZYCFioCdJyJMjjmYTqHixIt+rxAPuH3bEjzgTjzxeQsd"
    b"SX4QkCtjwNi0+0oMQi9YBHYtBHZyKsvgOGVX6tU6EjQiPGzwgDuqIz8IpJI0upaSOr+X7AdsNwMlGqxsz5uDtXwbBjxgcjsGvUp9InIQ/To1"
    b"HnC/nVTo0YnEqAc8Uen6nktHT8lo8wNetOd8ncB0iDcDHrDSs7rOqjawk0twEEwHGoSuEMGTTk27YoKdmnaFIHFztdhFaCO0nOBhGTgH+7iu"
    b"fKe3FIODeLsFDvZFYKcSLINIDX7AFz/0A+ZzJsBKO9TlGy2DmeoJLIOomX/A89te4AGTPVB8k6A9UJMn2Nal5zaf8m2/84DpDaHQWmAPEHY/"
    b"yvQ3mNu6ODloBeAEaXViN0zerk68lSsH71aAHFZAgNnTGoO0w9KnNJEHgaXRV5XtgWAaWgGwTmgFwKmI9XG6jYodhHwRwGUeD/o9YKH64QDX"
    b"66m0SC5jIVf/ptY9YJLL0NLYfU0BzAeKLztYAaCOa7kaNdm/xSMA5O96EOp9OKUr03AwtbTwOdVCPU5qfJwI8+OnYkABp7pIZfnYbA9UHwTi"
    b"WCDPVerNYMlOLpoZwg+43/wB2LIluoE9YLbWYiZ2u3RmyxZBg6VW6tMVjIV3zMHkI490A+yr/qiVOtDE6tTxDT88YFKHOYjRxolB1u1OebRs"
    b"8ZO6KvfZaQ7m1YlB9KbJqjZiVYD7t6HOAx5XcrCTy4z7ecUHOhU+uYhVPnZr3y5qD5hb+ziVjZrH1BjESJD9k21h5y9XtRV7qQ4As8HkHGSX"
    b"QIjP4Rf1meBxP+MAzw40EAJ7wFc9lAENXh2MvLacN3agyWt0ZUdAYverPhnjZmFE3xnsRfiAad45yPq+BPYHnmf/vFNRTnIixfLNSs5k45JE"
    b"RGh4wtbJCtY3DpgAYLTWOb7v2TxgdvsFmE0Ap3yum3OigoMbl92oZ1CMbfWwTil1BxE63g2jMc1eJGeDsYTGnDgkEmDqU/rWFeymUBvBbk7Y"
    b"auuq59fVlquLnFZxtKz6bef0gBV3ZA5CV6+YyeI0BufqYueiL/uikzLU0WEC7LEzykY3/mh/w8a9lnq7IVBMbgJ2v7lgFFu4KWBfuuI8YAqN"
    b"+qpq4Shug7TbA0Ezp/EPDHGFiLQ+YPlGcR9wpcuMOVhvzkWV9g3sPeBOcbP4JAVgg/NC4docxOj6PR28bldkRYOhhRpT7PEG88a+rKkRolnO"
    b"NgNjkH5zMEdXHLbEoivO3n0B5lBwgDlo6GAtFEjtDiZt424D1fptovmAryGv7IrT8kmZB3x1h2MomAaZRLwLqXL02ZdY101RaaOHL2MtW/+2"
    b"pn/A1L83Fg1DCyAQbd0CEdks543GOnaXbye7B1xvngo9Qgs+wd5vfkrl995yJvPmCdPDjoixOQDsYAwojNzF2Im9x3mhYEeg6ht6VZSD/NAh"
    b"mug2SFeKchghGDvIq+nGX4bnKWyiaF6kTahsVCR2vZ1AyjZDyMnsN2NbwW0Aji49bAYnZ9o35/ABr2/28h/YynUmxjaSD2L123XzAd+VktF7"
    b"USE+xpkbgX1p+/+Ar7EBtevlWRelIoacYIvXdIrrutrgujg7zfm96MgIYcOIgMbFSdf1bowvMkbKlVm2wtHM8HnAHO8MbL0ZMI3zR13sGxy6"
    b"8ZzcH1gK+TL9kyL4doDzJPrpbIFYDrab6m3gK48+sX/gSp9026NVfkvPB4HDC+48rRotWgyy0Dr3ZWjK+sSJP94z9gliu2+JTdLwdQ8L+W54"
    b"NoyQk9buE2wLOwTHBDtV2/ieb52D6058Z/vE5x0auaFXpHVeeQfj7asnT4Z92/M94PVtaP0HxtvQSGy89uRdrU2jU8qpnDz23peNG2iGDFq7"
    b"ncXNeNECPNB0jWU4shidHHifHI666IgU5ByXybaMEPwri90PG4zJUG8GLtVeIQLdMXuhILWT2Ev9vvj9gPW2zaID03sQ1wAPZF+JsbmXfYCv"
    b"G74XypYKeoWSv/w0p35Ntrv4oD+5oxLqSYFwb/UYTm/pENH+ie8uXUj6gw0cDHS56EK9xoNeWd/8uj9wLVfsKndsWr5gWiW14gd4ryTmQWW9"
    b"Rnx6pXXKsTnJ2Hmi0J+xA1how/kgSsd9MJbfSghB0vsE1b7pqA94XcXuULU+k9bpsPKxm9EzGr6L0EGXeQGdyxeCsZ1u2673eq83u7V3vXmx"
    b"e+c9pxB42AiXQoYHTNmeOSeSxmBap0zSGGRw6mVzsFy38GDCAltJI8XY/ZsE+oD5aPHlG2Sq5iB2s2D7YCePLzb2ix5h8vXJif0+E3xwIe3d"
    b"PvvN9d+xHXQ6afuc3xTdB2zX1ZnrSiVH5kJ27XoB6lZvdkw05qrQQuEBN3waKYTU+i3Hstu4OVQ6Homgbe2aR9VX+RYNPGChPtvOqlVpGQJ8"
    b"13HrPu81bgZ5X5wWFjOxqwweT53vQQYfyS5Vo8jtrjgKrY7zJFp97U0SY3c0+SSwOcs/Pjm/aeIP2G5n6OCkG7+hRf8u3q5D5Jsm/oCZHB+b"
    b"k25y7E7vWQU226TOKvaZBTlit9TAIZSNGJ+stOfdEhyVV0ccXI/cp8NaG3y0SvyufysPHjARpoE9icVOb7Xr8uG9BChQjq742HjigtgpZee5"
    b"bh46biHu6Cm2J+iLrVwX4mBMdZm7NRAaY4kAr5s9YMO3uVzvji5Xker0wp7fHwc8XwSx1XG4qZw7ePvBT056ksVFiut3gmncLSdWdVBlS2wc"
    b"zG5J5+cY9bp8Q29eZXosPgNvA/1Rma02Bs87xl7kFnStMcu3kOIBkzqOT85xc/EOroQMseNzLjblUWTmIm3st3RyTG7Ju8Pqt47wAetVUdnV"
    b"3BhcqRZrafOW2jyMOejzxpLLTBIY2Eg5r8NjcVTMJ7iu5saARsqQ7jQWL0OA57e45AHzMgSYl2FzcJbyrU97wPKt3X3AlR5/NAfzTJqDjXwY"
    b"MfaiBxo3Yye+hpCeyCmcGikO5hc5nByZ2Ig8B6G6AZfYKWTi++ky4RiBlLtsXtYxFDArR4KXg0cSX2IZokvZ7rjjM6lcVhTghQ2SXDQnKvh0"
    b"9E3lQL4vA2hyyDGZ0GUf/MTRY2wfhYE96Sk/X8tuZGhWBy96qMwHGf0OHlSB5Ys2OPErsO1bJ/sHPgLyzhN4Mg3O8DnpkxpgLp91Dk7O2HTi"
    b"Jxd9+SBgfCOVxlT6vI3Kz2IDGhe4O2ONPUU+9qLobQyy7FvJ/oDXrYrGSrmFgE3WLZoZna/qwPSBZfKtGreFXQl8NzzAV808L7qH1+0Hrgne"
    b"t5ofWBO8ow8/8L7VlBZXuh+4I/ZPKf3Agwbp2b5pIQIV0P3AE3/3+vbeV2DnRrBAcAvnB14J3q7CB/xquz9wlsL8wJLg3Zv8B64J3jL/A2uC"
    b"1zun8jbcKIjwgwp+pcXvPKbyA/cEy/msxQ9hEIKvoswE7wP0BzYE/wytH3gRuFNT7gehFkSoPlyVA+zEiiHCH3QQS2vF3wVLq/OuRcv/H7gl"
    b"eDtJf+CO2DnIIOwYZCJYnfJqCW65CepK8Ep6tQT4TZGJV7+2oGpNhO3O+oGTMPHOE7uAdyM0RIhJq5PYd4pK9j/fCCMQPGfnB3Zix74oYBpH"
    b"IlAw/wc2/N0v84qF1y8mpZOU6srfjWRXKwnerb7L29R7IcIfUVnK/QNL/m6bvj9wDTAytzlzZ7i/f+Ce4LGzjuUVCUSg0+kHHqG63o/Hiz/K"
    b"CKJb32P3GkSAArwfeOaELKW7GYFj+ivB+w1N2bG4F6GXQPAnX+U1G/Y8uyDCm2/8ase9mN35udcEohYbQRNhPEdvOLX8E87jtbf3yYo+EsG7"
    b"HRaa5BbEUrYViG0j/n8VE9M9sP0AAA=="
),

'member_seed_date.txt': (
    b"H4sIAAAAAAACCjMyMDLTNTTUNTLn5QIABXztLgwAAAA="
),

}

if __name__ == '__main__':
    if main().get("fallback"):
        raise SystemExit(2)
