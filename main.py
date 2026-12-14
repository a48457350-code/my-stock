#!/usr/bin/env python3
"""
국내외 주식 뉴스 제목 및 시세 기반 규칙 분석. 시각은 한국 기준.
"""
import concurrent.futures
import datetime
import email.utils
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
import urllib.request
import math
from pathlib import Path

def download(url, headers, timeout):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def save_json(path, data):
    tmp = Path(path + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8")
    tmp.replace(path)

def numeric(v):
    try:
        return math.isfinite(float(str(v).replace(",", "")))
    except ValueError:
        return False

def recent(ts, now, seconds):
    return numeric(ts) and 0 <= now.timestamp() - float(ts) <= seconds

def quote_time(value):
    try:
        t = datetime.datetime.fromisoformat(str(value))
        return (t if t.tzinfo else t.replace(tzinfo=KST)).timestamp()
    except ValueError:
        return 0


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}
KST = datetime.timezone(datetime.timedelta(hours=9))

POS_RULES = [
    (r"목표가\s*상향|목표주가\s*상향|목표가\s*2배", 26, "목표가 상향"),
    (r"공급계약|대규모\s*수주|수주\s*호조|수주잔고|수주\s*확대|신규\s*수주", 22, "수주·계약"),
    (r"최대\s*실적|어닝\s*서프라이즈|영업익.*증가|흑자\s*전환|실적\s*개선|수익성\s*개선", 20, "실적 성장"),
    (r"최선호주|탑픽|매수\s*유지|비중\s*확대|강력\s*매수", 18, "증권사 매수"),
    (r"외국인.*순매수|기관.*순매수|쌍끌이|외인.*사자", 16, "외인·기관 수급"),
    (r"자사주|주주환원|밸류업|배당\s*확대|책임경영", 16, "주주환원"),
]
SM_POS_RULES = POS_RULES + [
    (r"특허|임상|FDA|기술이전|품목허가|신약|승인", 22, "바이오·기술 호재"),
    (r"개발|양산|납품|협력|MOU|계약|출시|선정", 18, "사업·계약 모멘텀"),
    (r"특징주|신고가|강세|급등|상한가|수혜", 14, "시장 주도·특징주"),
]

NEG_RULES = [
    (r"유상증자|적자\s*전환|어닝\s*쇼크|거래정지|감사의견|횡령", -40, "중대 악재"),
    (r"목표가\s*하향|목표주가\s*하향|목표가\s*줄하향|매도\s*의견", -22, "목표가 하향"),
    (r"급락|폭락|사이드카|약세|우려|부진", -12, "변동성 주의"),
]


RISK = re.compile(r"해지|해제|취소|철회|파기|무산|불발|유상증자|유증|전환사채|(?<![A-Za-z])CB(?![A-Za-z])|오버행|적자|악재|거래정지|횡령|폭락|급락|목표(?:주)?가\s*하향|승인\s*거절|임상\s*실패", re.I)
NEG_RULES.append((RISK, -50, "악재 검토"))


def to_num(v):
    try:
        return float(str(v).replace(",", "").strip()) if numeric(v) else 0.0
    except Exception:
        return 0.0


def fetch_json(url, timeout=10):
    try:
        return json.loads(download(url, headers=HEADERS, timeout=timeout))


    except Exception:
        pass
    return None


def fetch_yahoo_change(sym):
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=1d"
    j = fetch_json(url)
    try:
        m = j["chart"]["result"][0]["meta"]
        px = float(m.get("regularMarketPrice") or 0)
        pct = m.get("regularMarketChangePercent")
        if pct is None:
            closes = j["chart"]["result"][0]["indicators"]["quote"][0]["close"]
            pct = (px / float(closes[-2]) - 1) * 100
        if not numeric(pct) or not numeric(px) or px <= 0:
            raise ValueError("quote unavailable")
        return {"px": round(px, 4), "pct": round(float(pct), 2), "ts": m.get("regularMarketTime")}


    except Exception:
        return {"px": 0.0, "pct": 0.0}


def nth_weekday(y, m, wd, n):
    first = datetime.date(y, m, 1)
    offset = (wd - first.weekday() + 7) % 7
    return first + datetime.timedelta(days=offset + (n - 1) * 7)


def check_market_events(today):
    # 한국 옵션만기일: 매월 둘째 주 목요일(weekday=3), 3·6·9·12월은 네 마녀의 날
    y, m = today.year, today.month
    kr_exp = nth_weekday(y, m, 3, 2)
    if kr_exp < today:
        m += 1
        if m > 12:
            m, y = 1, y + 1
        kr_exp = nth_weekday(y, m, 3, 2)
    kr_d = (kr_exp - today).days
    is_quad = kr_exp.month in (3, 6, 9, 12)

    # MSCI 리밸런싱: 2·5·8·11월 마지막 평일
    msci_dt = None
    for add_y in (0, 1):
        for mm in (2, 5, 8, 11):
            nxt_m = datetime.date(today.year + add_y + (1 if mm == 12 else 0), (mm % 12) + 1, 1)
            dt = nxt_m - datetime.timedelta(days=1)
            while dt.weekday() >= 5:
                dt -= datetime.timedelta(days=1)
            if dt >= today:
                msci_dt = dt
                break
        if msci_dt:
            break
    msci_d = (msci_dt - today).days if msci_dt else 99

    warns = []
    scale = 1.0
    if kr_d == 0:
        scale = 0.7
        warns.append("오늘 한국 네 마녀의 날(동시만기) — 동시호가 급변동 주의" if is_quad else "오늘 한국 옵션만기일 — 종가 동시호가 주의")
    elif kr_d == 1:
        warns.append("내일 한국 옵션만기일 — 변동성 대비")
    if msci_d == 0:
        scale = min(scale, 0.75)
        warns.append("오늘 MSCI 리밸런싱일 — 종가 수급 왜곡 주의")

    return {
        "krExpiryLabel": f"{'네 마녀의 날' if is_quad else '옵션만기일'} D-{kr_d} ({kr_exp.strftime('%m/%d')})",
        "msciLabel": f"MSCI 리밸런싱 D-{msci_d} ({msci_dt.strftime('%m/%d')})" if msci_dt else "",
        "eventScale": scale,
        "warns": warns,
    }


CACHE_FILE = "daily_cache.json"


def parse_pub_kst(pub_str, now_kst):
    """RSS pubDate를 KST 시각 문자열(MM/DD HH:MM), 타임스탬프, 최근 2시간 이내 여부로 변환."""
    try:
        dt = email.utils.parsedate_to_datetime(pub_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        dt_kst = dt.astimezone(KST)
        age_min = (now_kst - dt_kst).total_seconds() / 60.0
        return dt_kst.strftime("%m/%d %H:%M"), dt_kst.timestamp(), (0 <= age_min <= 120)
    except Exception:
        return (pub_str or "")[:16], 0.0, False


import html
from decimal import Decimal

def plain(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", " ", s))).strip()

def read_pair(body, stamp, now, code, name, url):
    # Only paired, explicitly timed net quantities. Never interpret a multi-day streak as today.
    if not recent(stamp,now,7200): return
    posted=datetime.datetime.fromtimestamp(float(stamp),KST)
    if posted.date()!=now.date() or now.weekday()>4: return
    text=re.sub(r"\s+","",plain(body))
    unit=r"([0-9,]+(?:\.\d{1,4})?)(만?)주"
    pattern=(r"(?<!\d)(\d{1,2})일(\d{1,2})시(\d{1,2})분현재"+re.escape(re.sub(r"\s+","",name))+
             r"\("+re.escape(code)+r"\)(?:은|는|이|가)?외국인과기관이각각"+unit+","+unit+r"순매(수|도)\(잠정\)")
    m=re.search(pattern,text)
    if not m:return
    try:
        day,hour,minute=map(int,m.groups()[:3])
        at=posted.replace(day=day,hour=hour,minute=minute,second=0,microsecond=0)
        if day!=now.day or not 540<=hour*60+minute<=930 or not recent(at.timestamp(),posted,1800) or not recent(at.timestamp(),now,7200):return
        def shares(n,u):
            if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?",n):raise ValueError
            v=Decimal(n.replace(",",""))*(10000 if u else 1)
            if not 0<v<=2_000_000_000 or int(v)!=v:raise ValueError
            return int(v)*(1 if m[8]=="수" else -1)
        return dict(date=at.strftime("%Y%m%d"),time=at.strftime("%H:%M"),ts=int(at.timestamp()),
                    foreign=shares(m[4],m[5]),inst=shares(m[6],m[7]),url=url,provisional=True)
    except (ValueError,ArithmeticError):return

def public_pairs(universe,now,direct):
    names={re.sub(r"\s+","",x["name"]):x for x in universe if recent(x.get("ts"),now,1200)}
    found={c:a["pair"] for c,a in direct.items() if a.get("pair")}
    day=now.strftime("%Y%m%d")
    pending={}
    def get(url):
        try:return download(url,headers=HEADERS,timeout=4).decode("utf-8","replace")
        except Exception:return ""
    query=urllib.parse.urlencode({"period":"all","searchfor[0]":"1","searchrange[0]":"title",
                                 "searchword":"외국인/기관 동시 순매수","sort":"desc","type":"news"})
    pages=["https://m.newspim.com/lists?category_cd=602"]+["https://www.newspim.com/search?page="+str(i)+"&"+query for i in range(1,4)]
    for url in pages:
        page=get(url)
        for aid,markup in re.findall(r'<a\b[^>]*?/news/view/('+day+r'\d{6})[^>]*>(.*?)</a>',page,re.I|re.S):
            m=re.search(r"장중수급포착\](.+?),외국인/기관동시순매수",re.sub(r"\s+","",plain(markup)))
            if m and m[1] in names:
                x=names[m[1]]
                pending[aid]=x
    def parse(aid):
        x=pending[aid]
        url="https://www.newspim.com/news/view/"+aid
        body=plain(get(url))
        when=re.search(r"기사입력\s*:?\s*(\d{4})년\s*(\d+)월\s*(\d+)일\s*(\d+):(\d+)",body)
        if when:
            posted=datetime.datetime(*map(int,when.groups()),tzinfo=KST)
            return read_pair(body,posted.timestamp(),now,x["code"],x["name"],url)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        jobs={pool.submit(parse,a):pending[a]["code"] for a in sorted(pending,reverse=True)[:28]}
        for job,c in jobs.items():
            try:
                v=job.result()
                if v and v["ts"]>found.get(c,{}).get("ts",0):found[c]=v
            except Exception:continue
    return found,len(pending)

def fetch_stock_realtime_news(code, name, now_kst):
    """추천 종목 전용 최신 기사(네이버 종목뉴스 + Google News 24h) 및 최근 유증/CB 오버행 이력 조회."""
    out = []
    pair = None
    overhang_hits = []
    seen_t = set()
    # (1) 네이버 증권 종목 전용 뉴스 API (국내 중소형주 공시·특징주·유증/CB 가장 빠름)
    try:
        nj = fetch_json(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize=10&page=1", timeout=5)
        groups = nj if isinstance(nj, list) else []
        for grp in groups:
            for it in (grp.get("items") or []):
                title = (it.get("title") or "").strip()
                if not title or title in seen_t:
                    continue
                if "장중수급포착" in title:
                    try:
                        dt=datetime.datetime.strptime(str(it.get("datetime"))[:12],"%Y%m%d%H%M").replace(tzinfo=KST)
                        oid,aid=str(it["officeId"]),str(it["articleId"])
                        if oid.isdigit() and aid.isdigit():
                            value=read_pair(str(it.get("body") or it.get("summary") or it.get("content") or ""),dt.timestamp(),now_kst,code,name,f"https://n.news.naver.com/mnews/article/{oid}/{aid}")
                            if value and (not pair or pair["ts"]<value["ts"]):pair=value
                    except Exception:pass
                    continue
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                if kr_subject(name,title) and re.search(r"유상증자|전환사채|영구전환사채|신주인수권|관리종목|오버행|자사주\s*처분", title):
                    overhang_hits.append(title)
                oid = str(it.get("officeId") or "")
                aid = str(it.get("articleId") or "")
                link = f"https://n.news.naver.com/mnews/article/{oid}/{aid}" if (oid and aid) else "#"
                dt_raw = str(it.get("datetime") or "")  # YYYYMMDDHHMM
                pub_lbl, pub_ts, is_fresh = dt_raw, 0.0, False
                if len(dt_raw) >= 12 and dt_raw[:12].isdigit():
                    try:
                        dt_kst = datetime.datetime.strptime(dt_raw[:12], "%Y%m%d%H%M").replace(tzinfo=KST)
                        age_min = (now_kst - dt_kst).total_seconds() / 60.0
                        pub_lbl = dt_kst.strftime("%m/%d %H:%M")
                        pub_ts = dt_kst.timestamp()
                        is_fresh = (0 <= age_min <= 120)
                    except Exception:
                        pass
                seen_t.add(title)
                out.append({
                    "src": "🆕네이버속보" if is_fresh else "네이버종목",
                    "title": title,
                    "url": link,
                    "date": pub_lbl,
                    "pubTs": pub_ts,
                    "isFresh": is_fresh,
                })
    except Exception:
        pass

    # (2) Google News RSS 종목 전용 최근 24시간 보강
    try:
        q_str = f'"{name}" (주가 OR 특징주 OR 수주 OR 공시 OR 실적 OR 리포트 OR 전환사채 OR 유상증자) when:1d'
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q_str) + "&hl=ko&gl=KR&ceid=KR:ko"
        root = ET.fromstring(download(url, headers=HEADERS, timeout=5))
        if root is not None:

            for it in root.findall(".//item")[:5]:
                raw_t = (it.findtext("title") or "").strip()
                title = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                link = (it.findtext("link") or "#").strip()
                raw_pub = (it.findtext("pubDate") or "").strip()
                if not title or name not in title or title in seen_t:
                    continue
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                if kr_subject(name,title) and re.search(r"유상증자|전환사채|영구전환사채|신주인수권|관리종목|오버행|자사주\s*처분", title):
                    overhang_hits.append(title)
                pub_lbl, pub_ts, is_fresh = parse_pub_kst(raw_pub, now_kst)
                seen_t.add(title)
                out.append({
                    "src": "🆕최근" if is_fresh else "종목뉴스",
                    "title": title,
                    "url": link,
                    "date": pub_lbl,
                    "pubTs": pub_ts,
                    "isFresh": is_fresh,
                })
    except Exception:
        pass
    return {"news": out, "overhang": overhang_hits[:2],"pair":pair}
    return {"news": out[:6], "overhang": overhang_hits[:2]}


def load_daily_cache(today_str):
    if os.path.exists(CACHE_FILE):
        try:
            data = json.load(open(CACHE_FILE, encoding="utf-8"))
            if data.get("date") == today_str:
                data.setdefault("snapshots", {})
                return data
        except Exception:
            pass
    return {"date": today_str, "kr_news": [], "us_news": [], "snapshots": {}}


def merge_news_cache(existing, fresh, limit=250):
    seen = set()
    merged = []
    # 새 기사 우선 + 당일 기존 누적 기사 유지 (오전 리포트 증발 방지!)
    for it in (fresh + existing):
        t = (it.get("title") or "").strip()
        key = re.sub(r"[^가-힣a-z0-9]", "", t.lower())
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(it)
        if len(merged) >= limit:
            break
    return merged


def save_daily_cache(cache_obj):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache_obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def feed_roots(feeds):
    def read(feed):
        try:
            return ET.fromstring(download(feed[1],headers=HEADERS,timeout=8))
        except Exception:
            return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for feed, root in zip(feeds,pool.map(read,feeds)):
            if root is not None:
                yield feed,root

def fetch_all_news(now_kst=None):
    feeds = [
        ("한국경제", "https://www.hankyung.com/feed/finance"),
        ("매일경제", "https://www.mk.co.kr/rss/50200011/"),
        ("이데일리", "https://www.edaily.co.kr/rss/rss_stock.xml"),
        ("구글·리포트", "https://news.google.com/rss/search?q=" + urllib.parse.quote("목표주가 상향 OR 모닝 리포트 증권 when:2d") + "&hl=ko&gl=KR&ceid=KR:ko"),
        ("구글·수급", "https://news.google.com/rss/search?q=" + urllib.parse.quote("코스닥 특징주 OR 공급계약 OR 중소형주 목표가 상향 OR 외국인 순매수 when:2d") + "&hl=ko&gl=KR&ceid=KR:ko"),
    ]
    items, seen = [], set()
    for (src,url), root in feed_roots(feeds):
        try:


            for it in root.findall(".//item")[:30]:
                raw_t = (it.findtext("title") or "").strip()
                title = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                link = (it.findtext("link") or "#").strip()
                raw_pub = (it.findtext("pubDate") or "").strip()
                pub, pub_ts, is_fresh = parse_pub_kst(raw_pub, now_kst or datetime.datetime.now(KST))
                if not title or title in seen:
                    continue
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                seen.add(title)
                pos_s = sum(pts for pat, pts, _ in POS_RULES if re.search(pat, title))
                if RISK.search(title): pos_s = 0
                neg_s = sum(pts for pat, pts, _ in NEG_RULES if re.search(pat, title))
                items.append({
                    "src": src, "title": title, "url": link, "date": pub,
                    "pubTs": pub_ts, "isFresh": is_fresh,
                    "pos": pos_s, "neg": neg_s, "net": pos_s + neg_s
                })
        except Exception:
            continue
    return items


def collect_universe_300():
    # 코스피 시총 1~100위·코스닥 1~30위 = 대형주 / 나머지 코스피 101~400위 + 코스닥 31~600위 + 최근 상승/거래량 상위 = 중소형주 800개+ 스캔!
    urls = [
        ("코스피", 100, "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=1&pageSize=100"),
        ("코스피", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=2&pageSize=100"),
        ("코스피", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=3&pageSize=100"),
        ("코스피", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=4&pageSize=100"),
        ("코스닥", 30,  "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=1&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=2&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=3&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=4&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=5&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page=6&pageSize=100"),
        ("코스피", 0,   "https://m.stock.naver.com/api/stocks/up/KOSPI?page=1&pageSize=100"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/up/KOSDAQ?page=1&pageSize=100"),
        ("코스피", 0,   "https://m.stock.naver.com/api/stocks/quantTop/KOSPI?page=1&pageSize=50"),
        ("코스닥", 0,   "https://m.stock.naver.com/api/stocks/quantTop/KOSDAQ?page=1&pageSize=50"),
    ]
    out, seen = [], set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        pages = list(pool.map(fetch_json, [u[2] for u in urls]))
    for (market, large_cutoff, url), j in zip(urls, pages):
        for idx, st in enumerate((j or {}).get("stocks", [])):
            code = str(st.get("itemCode") or "").strip()
            name = str(st.get("stockName") or "").strip()
            if not re.fullmatch(r"\d{6}", code) or code in seen:
                continue
            if re.search(r"(우$|우B$|스팩|SPAC|ETF|ETN|리츠)", name):
                continue
            px = to_num(st.get("closePrice"))
            if px <= 0:
                continue
            cap_type = "대형주" if idx < large_cutoff else "중소형주"
            seen.add(code)
            out.append({
                "code": code, "name": name, "market": market, "capType": cap_type, "px": px,
                "dayChg": round(to_num(st.get("fluctuationsRatio")), 2),
                "ts": quote_time(st.get("localTradedAt")),
                "tradingVal": to_num(st.get("accumulatedTradingValue")) * 1_000_000,
                "vol": to_num(st.get("accumulatedTradingVolume")),
            })
    return out


US_UNIVERSE = [
    # 빅테크 · AI · 클라우드 (16)
    ("AAPL", "애플", ["AAPL", "Apple", "애플"], "빅테크"),
    ("MSFT", "마이크로소프트", ["MSFT", "Microsoft", "마이크로소프트"], "빅테크·AI"),
    ("AMZN", "아마존", ["AMZN", "Amazon", "아마존"], "클라우드·커머스"),
    ("GOOGL", "알파벳(구글)", ["GOOGL", "GOOG", "Alphabet", "Google", "알파벳", "구글"], "빅테크·AI"),
    ("META", "메타", ["META", "Meta Platforms", "메타"], "빅테크·AI"),
    ("ORCL", "오라클", ["ORCL", "Oracle", "오라클"], "AI·클라우드"),
    ("IBM", "IBM", ["IBM"], "AI·엔터프라이즈"),
    ("CSCO", "시스코", ["CSCO", "Cisco", "시스코"], "네트워크"),
    ("PLTR", "팔란티어", ["PLTR", "Palantir", "팔란티어"], "AI·소프트웨어"),
    ("CRM", "세일즈포스", ["CRM", "Salesforce", "세일즈포스"], "클라우드·SW"),
    ("NOW", "서비스나우", ["ServiceNow", "서비스나우"], "AI·클라우드"),
    ("ADBE", "어도비", ["ADBE", "Adobe", "어도비"], "소프트웨어"),
    ("INTU", "인튜이트", ["INTU", "Intuit", "인튜이트"], "소프트웨어"),
    ("SNOW", "스노우플레이크", ["Snowflake", "스노우플레이크"], "데이터·AI"),
    ("DDOG", "데이터독", ["DDOG", "Datadog", "데이터독"], "클라우드·AI"),
    ("MDB", "몽고DB", ["MDB", "MongoDB", "몽고DB"], "데이터·AI"),
    # 반도체 · AI 인프라 (20)
    ("NVDA", "엔비디아", ["NVDA", "Nvidia", "NVIDIA", "엔비디아"], "AI·반도체"),
    ("AVGO", "브로드컴", ["AVGO", "Broadcom", "브로드컴"], "AI·반도체"),
    ("TSM", "TSMC", ["TSM", "TSMC", "Taiwan Semiconductor"], "파운드리"),
    ("AMD", "AMD", ["AMD", "Advanced Micro Devices"], "AI·반도체"),
    ("MU", "마이크론", ["MU", "Micron", "마이크론"], "메모리·HBM"),
    ("QCOM", "퀄컴", ["QCOM", "Qualcomm", "퀄컴"], "반도체"),
    ("INTC", "인텔", ["INTC", "Intel", "인텔"], "반도체"),
    ("TXN", "텍사스인스트루먼트", ["TXN", "Texas Instruments"], "반도체"),
    ("AMAT", "어플라이드머티리얼즈", ["AMAT", "Applied Materials"], "반도체 장비"),
    ("LRCX", "램리서치", ["LRCX", "Lam Research", "램리서치"], "반도체 장비"),
    ("KLAC", "KLA", ["KLAC", "KLA Corp"], "반도체 장비"),
    ("ASML", "ASML", ["ASML"], "반도체 장비"),
    ("ARM", "ARM", ["Arm Holdings", "ARM"], "반도체 설계"),
    ("MRVL", "마벨테크놀로지", ["MRVL", "Marvell", "마벨"], "AI·반도체"),
    ("ADI", "아날로그디바이스", ["ADI", "Analog Devices"], "반도체"),
    ("NXPI", "NXP반도체", ["NXPI", "NXP"], "차량용 반도체"),
    ("ON", "온세미컨덕터", ["ON Semiconductor", "onsemi"], "전력 반도체"),
    ("SMCI", "슈퍼마이크로", ["SMCI", "Super Micro", "슈퍼마이크로"], "AI 서버"),
    ("DELL", "델테크놀로지", ["DELL", "Dell Technologies", "델테크놀로지"], "AI 서버"),
    ("VRT", "버티브홀딩스", ["VRT", "Vertiv", "버티브"], "AI 데이터센터"),
    # 사이버보안 · 광고 · 플랫폼 (12)
    ("PANW", "팔로알토", ["PANW", "Palo Alto", "팔로알토"], "사이버보안"),
    ("CRWD", "크라우드스트라이크", ["CRWD", "CrowdStrike", "크라우드스트라이크"], "사이버보안"),
    ("FTNT", "포티넷", ["FTNT", "Fortinet", "포티넷"], "사이버보안"),
    ("ZS", "지스케일러", ["Zscaler", "지스케일러"], "사이버보안"),
    ("NET", "클라우드플레어", ["Cloudflare", "클라우드플레어"], "클라우드·보안"),
    ("APP", "앱러빈", ["AppLovin", "앱러빈"], "AI·광고"),
    ("TTD", "트레이드데스크", ["TTD", "Trade Desk", "트레이드데스크"], "애드테크"),
    ("NFLX", "넷플릭스", ["NFLX", "Netflix", "넷플릭스"], "미디어"),
    ("SPOT", "스포티파이", ["SPOT", "Spotify", "스포티파이"], "미디어"),
    ("DIS", "디즈니", ["Disney", "Walt Disney", "디즈니"], "미디어·엔터"),
    ("UBER", "우버", ["UBER", "Uber", "우버"], "플랫폼·자율주행"),
    ("ABNB", "에어비앤비", ["ABNB", "Airbnb", "에어비앤비"], "플랫폼·여행"),
    # 전기차 · 로봇 · 양자 · 우주 · 방산 (14)
    ("TSLA", "테슬라", ["TSLA", "Tesla", "테슬라"], "전기차·로봇"),
    ("RIVN", "리비안", ["RIVN", "Rivian", "리비안"], "전기차"),
    ("GM", "제너럴모터스", ["General Motors", "제너럴모터스"], "자동차"),
    ("F", "포드", ["Ford Motor", "포드"], "자동차"),
    ("IONQ", "아이온큐", ["IONQ", "IonQ", "아이온큐"], "양자컴퓨터"),
    ("RGTI", "리게티컴퓨팅", ["RGTI", "Rigetti", "리게티"], "양자컴퓨터"),
    ("RKLB", "로켓랩", ["RKLB", "Rocket Lab", "로켓랩"], "우주·방산"),
    ("ASTS", "AST스페이스모바일", ["ASTS", "AST SpaceMobile"], "우주통신"),
    ("LMT", "록히드마틴", ["LMT", "Lockheed Martin", "록히드마틴"], "방산"),
    ("RTX", "RTX(레이시온)", ["RTX", "Raytheon", "레이시온"], "방산·항공"),
    ("NOC", "노스롭그루먼", ["NOC", "Northrop Grumman"], "방산"),
    ("GD", "제너럴다이내믹스", ["General Dynamics"], "방산"),
    ("BA", "보잉", ["Boeing", "보잉"], "항공·방산"),
    ("GE", "GE에어로스페이스", ["GE Aerospace"], "항공엔진"),
    # 원전 · 전력 · 에너지 · 산업재 (12)
    ("CEG", "컨스텔레이션에너지", ["CEG", "Constellation Energy", "컨스텔레이션"], "원전·전력"),
    ("VST", "비스트라", ["VST", "Vistra", "비스트라"], "전력·에너지"),
    ("GEV", "GE버노바", ["GEV", "GE Vernova", "GE버노바"], "전력기기"),
    ("SMR", "뉴스케일파워", ["SMR", "NuScale", "뉴스케일"], "소형원전"),
    ("OKLO", "오클로", ["OKLO", "Oklo", "오클로"], "소형원전"),
    ("NEE", "넥스트에라에너지", ["NEE", "NextEra Energy"], "신재생·전력"),
    ("ETN", "이튼", ["ETN", "Eaton"], "전력기기"),
    ("CAT", "캐터필러", ["Caterpillar", "캐터필러"], "산업재·인프라"),
    ("DE", "디어앤컴퍼니", ["John Deere", "Deere & Co"], "농기계·로봇"),
    ("HON", "허니웰", ["HON", "Honeywell", "허니웰"], "산업재"),
    ("XOM", "엑슨모빌", ["XOM", "Exxon", "ExxonMobil", "엑슨모빌"], "에너지"),
    ("CVX", "셰브론", ["CVX", "Chevron", "셰브론"], "에너지"),
    # 헬스케어 · 바이오 · 비만치료 (12)
    ("LLY", "일라이릴리", ["LLY", "Eli Lilly", "Lilly", "일라이릴리"], "비만치료·바이오"),
    ("NVO", "노보노디스크", ["NVO", "Novo Nordisk", "노보노디스크"], "비만치료·바이오"),
    ("UNH", "유나이티드헬스", ["UNH", "UnitedHealth", "유나이티드헬스"], "헬스케어"),
    ("JNJ", "존슨앤드존슨", ["JNJ", "Johnson & Johnson", "존슨앤드존슨"], "헬스케어"),
    ("ABBV", "애브비", ["ABBV", "AbbVie", "애브비"], "바이오·제약"),
    ("MRK", "머크", ["MRK", "Merck", "머크"], "제약"),
    ("PFE", "화이자", ["PFE", "Pfizer", "화이자"], "제약"),
    ("AMGN", "암젠", ["AMGN", "Amgen", "암젠"], "바이오"),
    ("GILD", "길리어드사이언스", ["GILD", "Gilead", "길리어드"], "바이오"),
    ("ISRG", "인튜이티브서지컬", ["ISRG", "Intuitive Surgical"], "의료로봇"),
    ("TMO", "써모피셔", ["TMO", "Thermo Fisher"], "바이오장비"),
    ("VRTX", "버텍스파마", ["VRTX", "Vertex Pharmaceuticals"], "바이오"),
    # 금융 · 핀테크 · 가상자산 (16)
    ("JPM", "JP모건", ["JPM", "JPMorgan", "JP모건"], "금융"),
    ("BAC", "뱅크오브아메리카", ["Bank of America", "뱅크오브아메리카"], "금융"),
    ("WFC", "웰스파고", ["WFC", "Wells Fargo", "웰스파고"], "금융"),
    ("GS", "골드만삭스", ["Goldman Sachs", "골드만삭스"], "투자은행"),
    ("MS", "모건스탠리", ["Morgan Stanley", "모건스탠리"], "투자은행"),
    ("BLK", "블랙록", ["BLK", "BlackRock", "블랙록"], "자산운용"),
    ("BRK-B", "버크셔해서웨이", ["Berkshire Hathaway", "버크셔해서웨이", "버크셔"], "지주·금융"),
    ("V", "비자", ["Visa", "비자"], "결제"),
    ("MA", "마스터카드", ["Mastercard", "마스터카드"], "결제"),
    ("AXP", "아메리칸익스프레스", ["AXP", "American Express"], "결제"),
    ("PYPL", "페이팔", ["PYPL", "PayPal", "페이팔"], "핀테크"),
    ("SQ", "블록(스퀘어)", ["Block Inc", "Cash App"], "핀테크"),
    ("SOFI", "소파이", ["SOFI", "SoFi", "소파이"], "핀테크"),
    ("HOOD", "로빈후드", ["HOOD", "Robinhood", "로빈후드"], "핀테크"),
    ("COIN", "코인베이스", ["COIN", "Coinbase", "코인베이스"], "가상자산"),
    ("MSTR", "스트래티지", ["MSTR", "MicroStrategy", "마이크로스트래티지", "스트래티지"], "가상자산"),
    # 유통 · 소비재 · 통신 · 커머스 (18)
    ("WMT", "월마트", ["WMT", "Walmart", "월마트"], "유통·소비"),
    ("COST", "코스트코", ["COST", "Costco", "코스트코"], "유통·소비"),
    ("HD", "홈디포", ["Home Depot", "홈디포"], "유통·리테일"),
    ("TGT", "타겟", ["Target Corp", "타겟"], "유통·리테일"),
    ("PG", "프록터앤갬블", ["Procter & Gamble", "P&G"], "필수소비재"),
    ("KO", "코카콜라", ["Coca-Cola", "코카콜라"], "필수소비재"),
    ("PEP", "펩시코", ["PepsiCo", "펩시코"], "필수소비재"),
    ("MCD", "맥도날드", ["MCD", "McDonald", "맥도날드"], "외식·소비"),
    ("SBUX", "스타벅스", ["SBUX", "Starbucks", "스타벅스"], "외식·소비"),
    ("NKE", "나이키", ["NKE", "Nike", "나이키"], "의류·소비"),
    ("CMG", "치폴레", ["CMG", "Chipotle", "치폴레"], "외식·소비"),
    ("SHOP", "쇼피파이", ["SHOP", "Shopify", "쇼피파이"], "이커머스"),
    ("MELI", "메르카도리브레", ["MELI", "MercadoLibre"], "이커머스"),
    ("CPNG", "쿠팡", ["CPNG", "Coupang", "쿠팡"], "이커머스"),
    ("DASH", "도어대시", ["DASH", "DoorDash", "도어대시"], "플랫폼"),
    ("TMUS", "T모바일", ["TMUS", "T-Mobile"], "통신"),
    ("VZ", "버라이즌", ["Verizon", "버라이즌"], "통신"),
    ("T", "AT&T", ["AT&T"], "통신"),
]

US_SMALL_MID_EXTRA = [
    # AI · 광통신 · 데이터센터 중소형 (20)
    ("SOUN", "사운드하운드AI", ["SOUN", "SoundHound", "사운드하운드"], "AI·음성"),
    ("BBAI", "빅베어AI", ["BBAI", "BigBear.ai", "빅베어"], "AI·국방"),
    ("AI", "C3.ai", ["C3.ai", "C3 AI"], "AI·소프트웨어"),
    ("PATH", "유아이패스", ["PATH", "UiPath", "유아이패스"], "AI·자동화"),
    ("SYM", "심보틱", ["SYM", "Symbotic", "심보틱"], "AI·물류로봇"),
    ("GTLB", "깃랩", ["GTLB", "GitLab", "깃랩"], "AI·개발SW"),
    ("IOT", "삼사라", ["Samsara", "삼사라"], "AI·IoT"),
    ("ESTC", "엘라스틱", ["ESTC", "Elastic NV", "엘라스틱"], "AI·검색SW"),
    ("DOCN", "디지털오션", ["DOCN", "DigitalOcean"], "클라우드"),
    ("AAOI", "어플라이드옵토", ["AAOI", "Applied Optoelectronics"], "AI·광통신"),
    ("COHR", "코히런트", ["COHR", "Coherent Corp", "코히런트"], "AI·광통신"),
    ("LITE", "루멘텀", ["LITE", "Lumentum", "루멘텀"], "AI·광통신"),
    ("NBIS", "네비우스", ["NBIS", "Nebius", "네비우스"], "AI·클라우드"),
    ("APLD", "어플라이드디지털", ["APLD", "Applied Digital", "어플라이드디지털"], "AI·데이터센터"),
    ("WULF", "테라울프", ["WULF", "TeraWulf", "테라울프"], "AI·데이터센터"),
    ("CORZ", "코어사이언티픽", ["CORZ", "Core Scientific", "코어사이언티픽"], "AI·데이터센터"),
    ("IREN", "아이렌", ["IREN", "Iris Energy", "아이렌"], "AI·데이터센터"),
    ("CIFR", "사이퍼마이닝", ["CIFR", "Cipher Mining", "사이퍼마이닝"], "AI·크립토"),
    ("HUT", "헛8", ["HUT", "Hut 8", "헛8"], "AI·크립토"),
    ("CRDO", "크레도테크", ["CRDO", "Credo Technology", "크레도"], "AI·고속연결"),
    # 양자컴퓨터 · 반도체 중소형 (10)
    ("QBTS", "디웨이브퀀텀", ["QBTS", "D-Wave", "디웨이브"], "양자컴퓨터"),
    ("QUBT", "퀀텀컴퓨팅", ["QUBT", "Quantum Computing", "퀀텀컴퓨팅"], "양자컴퓨터"),
    ("LAES", "실SQ", ["LAES", "SEALSQ", "실SQ"], "양자보안"),
    ("ARQQ", "아킷퀀텀", ["ARQQ", "Arqit", "아킷"], "양자보안"),
    ("WOLF", "울프스피드", ["WOLF", "Wolfspeed", "울프스피드"], "전력반도체"),
    ("ALAB", "아스테라랩스", ["ALAB", "Astera Labs", "아스테라랩스"], "AI·반도체"),
    ("RMBS", "램버스", ["RMBS", "Rambus", "램버스"], "메모리·IP"),
    ("LSCC", "래티스반도체", ["LSCC", "Lattice Semiconductor", "래티스"], "반도체"),
    ("ACLS", "액셀리스", ["ACLS", "Axcelis"], "반도체장비"),
    ("AEHR", "에어테스트", ["AEHR", "Aehr Test", "에어테스트"], "반도체장비"),
    # 우주 · 드론 · 도심항공(eVTOL) · 방산 중소형 (10)
    ("LUNR", "인튜이티브머신스", ["LUNR", "Intuitive Machines", "인튜이티브머신스"], "우주·달탐사"),
    ("RDW", "레드와이어", ["RDW", "Redwire", "레드와이어"], "우주인프라"),
    ("PL", "플래닛랩스", ["Planet Labs", "플래닛랩스"], "우주위성"),
    ("BKSY", "블랙스카이", ["BKSY", "BlackSky", "블랙스카이"], "우주위성"),
    ("JOBY", "조비에비에이션", ["JOBY", "Joby Aviation", "조비"], "도심항공·eVTOL"),
    ("ACHR", "아처에비에이션", ["ACHR", "Archer Aviation", "아처"], "도심항공·eVTOL"),
    ("KTOS", "크라토스방산", ["KTOS", "Kratos Defense", "크라토스"], "드론·방산"),
    ("AVAV", "에어로바이런먼트", ["AVAV", "AeroVironment", "에어로바이런먼트"], "드론·방산"),
    ("RCAT", "레드캣드론", ["RCAT", "Red Cat", "레드캣"], "군용드론"),
    ("ONDS", "온다스홀딩스", ["ONDS", "Ondas", "온다스"], "드론·통신"),
    # SMR · 원전 · 우라늄 · 배터리 중소형 (10)
    ("NNE", "나노뉴클리어", ["NNE", "Nano Nuclear", "나노뉴클리어"], "소형원전"),
    ("UEC", "우라늄에너지", ["UEC", "Uranium Energy", "우라늄에너지"], "우라늄·원전"),
    ("UUUU", "에너지퓨얼스", ["UUUU", "Energy Fuels", "에너지퓨얼스"], "우라늄·희토류"),
    ("DNN", "데니슨마인즈", ["DNN", "Denison Mines"], "우라늄·원전"),
    ("CCJ", "카메코", ["CCJ", "Cameco", "카메코"], "우라늄·원전"),
    ("EOSE", "이오스에너지", ["EOSE", "Eos Energy", "이오스"], "ESS·배터리"),
    ("ENVX", "에노빅스", ["ENVX", "Enovix", "에노빅스"], "차세대배터리"),
    ("QS", "퀀텀스케이프", ["QS", "QuantumScape", "퀀텀스케이프"], "전고체배터리"),
    ("FLNC", "플루언스에너지", ["FLNC", "Fluence Energy", "플루언스"], "ESS·에너지"),
    ("BE", "블룸에너지", ["Bloom Energy", "블룸에너지"], "연료전지·AI전력"),
    # 로봇 · 자율주행 · 핀테크 · 크립토 · 바이오 중소형 (20)
    ("SERV", "서브로보틱스", ["SERV", "Serve Robotics", "서브로보틱스"], "배달로봇"),
    ("RR", "리치테크로보틱스", ["Richtech Robotics", "리치테크"], "서비스로봇"),
    ("OUST", "아우스터", ["OUST", "Ouster", "아우스터"], "라이다·로봇"),
    ("AUR", "오로라이노베이션", ["AUR", "Aurora Innovation", "오로라"], "자율주행"),
    ("WRD", "위라이드", ["WRD", "WeRide", "위라이드"], "로보택시"),
    ("PONY", "포니AI", ["PONY", "Pony AI", "포니AI"], "로보택시"),
    ("GRAB", "그랩", ["GRAB", "Grab Holdings", "그랩"], "플랫폼·모빌리티"),
    ("LYFT", "리프트", ["LYFT", "Lyft", "리프트"], "모빌리티"),
    ("LCID", "루시드", ["LCID", "Lucid Group", "루시드"], "전기차"),
    ("UPST", "업스타트", ["UPST", "Upstart", "업스타트"], "AI·핀테크"),
    ("AFRM", "어펌", ["AFRM", "Affirm", "어펌"], "핀테크"),
    ("NU", "누홀딩스", ["Nu Holdings", "Nubank", "누홀딩스"], "핀테크·은행"),
    ("MARA", "마라홀딩스", ["MARA", "MARA Holdings", "마라홀딩스"], "비트코인·채굴"),
    ("RIOT", "라이엇플랫폼스", ["RIOT", "Riot Platforms", "라이엇"], "비트코인·채굴"),
    ("CLSK", "클린스파크", ["CLSK", "CleanSpark", "클린스파크"], "비트코인·채굴"),
    ("HIMS", "힘스앤허스", ["HIMS", "Hims & Hers", "힘스앤허스"], "원격의료·비만"),
    ("TEM", "템퍼스AI", ["TEM", "Tempus AI", "템퍼스AI"], "AI·헬스케어"),
    ("RXRX", "리커전파마", ["RXRX", "Recursion", "리커전"], "AI·신약"),
    ("VKTX", "바이킹테라퓨틱스", ["VKTX", "Viking Therapeutics", "바이킹"], "비만치료·바이오"),
    ("OSCR", "오스카헬스", ["OSCR", "Oscar Health", "오스카헬스"], "헬스케어"),
    ("CELH", "셀시어스", ["CELH", "Celsius Holdings", "셀시어스"], "음료·소비재"),
    ("BROS", "더치브로스", ["BROS", "Dutch Bros", "더치브로스"], "외식·소비재"),
]
US_SMALL_MID_TICKERS = {x[0] for x in US_SMALL_MID_EXTRA} | {
    "IONQ", "RGTI", "RKLB", "ASTS", "SMR", "OKLO", "SOFI", "HOOD", "RIVN", "SMCI", "PYPL", "SQ", "CPNG", "SNAP"
}
US_UNIVERSE = US_UNIVERSE + [x for x in US_SMALL_MID_EXTRA if x[0] not in {u[0] for u in US_UNIVERSE}]

US_POS_RULES = [
    (r"price target (?:raised|hiked|lifted|boosted)|raises (?:price )?target|PT raised|목표가\s*상향|목표주가\s*상향", 32, "월가 목표가 상향"),
    (r"upgrade[sd]? to (?:buy|outperform|overweight)|top pick|strong buy|initiates.*buy|투자의견\s*상향|최선호주|매수\s*의견", 24, "월가 매수·상향"),
    (r"earnings beat|beats? on earnings|beats? (?:estimates|expectations|q[1-4])|raises? guidance|record revenue|어닝\s*서프라이즈|실적\s*호조|최대\s*실적", 25, "실적 서프라이즈"),
    (r"contract|partnership|deal|buyback|ai demand|ai chip|data center|수주|공급계약|자사주", 20, "AI·수주·환원"),

]
US_SM_POS_RULES = US_POS_RULES + [
    (r"FDA|approval|launch|awarded|order|expansion|breakthrough|특허|승인|임상|출시", 20, "신규계약·기술호재"),
    (r"surges?|rallies|soars?|jumps?|breakout|급등|강세|특징주|폭등", 14, "미장 급등·주목"),
]
US_NEG_RULES = [
    (r"pending final contracts?|won['’]t pursue|weak outlook|deal falls through|contract cancel|denied approval|fails trial", -30, "미확정 계약·전망 주의"),
    (r"downgrade[sd]?|cut[s]? price target|underweight|sell rating|목표가\s*하향|투자의견\s*하향", -25, "월가 하향 주의"),
    (r"earnings miss|misses estimates|cuts? guidance|lawsuit|probe|recall|tariff hit|어닝\s*쇼크|실적\s*부진|급락|폭락", -28, "악재·변동성 주의"),
]


FUND = re.compile(r"^(?:KODEX|TIGER|RISE|PLUS|SOL|ACE|HANARO|TIME|KIWOOM|1Q|WON|KoAct|FOCUS|HK|BNK|UNICORN|VITA|TREX|ITFOLIO|DAISHIN|TRUSTON)\s|ETF|ETN", re.I)

def kr_subject(name, title):
    if name not in title:
        return False
    if name.endswith("증권") and (re.search(re.escape(name)+r"""\s*["'“‘]""",title)
            or re.search(r"[-–—]\s*"+re.escape(name)+r"\s*$",title)):
        return False
    return bool(re.search(r"(?<![가-힣a-zA-Z0-9])"+re.escape(name)+r"(?:은|는|이|가|의|도|를|을|에|와|과|에서|으로|로)?(?![가-힣a-zA-Z0-9])", title))

def us_subject(aliases, title):
    for alias in aliases:
        flags = 0 if alias.isascii() and len(alias)<=5 else re.I
        for hit in re.finditer(r"(?<!\w)"+re.escape(alias)+r"(?!\w)", title, flags):
            if re.search(r"\b(?:by|at|from)\s+$",title[:hit.start()],re.I) and re.search(r"target|upgrade|downgrade|rating", title,re.I):
                continue
            if re.match(r"\s+(?:raises|cuts|upgrades|downgrades|initiates)\b",title[hit.end():],re.I):
                continue
            return True
    return False

def evidence(rows, positive, negative):
    pos, neg, hits = {}, {}, []
    for row in rows:
        title = row["title"]
        found = {tag:pts for pat,pts,tag in positive if (pat.search(title) if isinstance(pat,re.Pattern) else re.search(pat,title,re.I))}
        neg.update({tag:pts for pat,pts,tag in negative if (pat.search(title) if isinstance(pat,re.Pattern) else re.search(pat,title,re.I))})
        if found:
            hits.append((sum(found.values()),row))
            pos.update(found)
    hits.sort(key=lambda h:h[0],reverse=True)
    return [row for _,row in hits], list(pos), list(neg), sum(pos.values())+sum(neg.values())

def fetch_us_news():
    feeds = [
        ("Yahoo·US", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,AAPL,MSFT,AMZN,META,GOOGL,TSLA,AVGO,AMD,PLTR,MU,LLY,ORCL,CEG,COIN,JPM,WMT,NFLX,ARM,CRWD&region=US&lang=en-US"),
        ("WallSt·PT", "https://news.google.com/rss/search?q=" + urllib.parse.quote('("price target" raised OR upgraded to buy OR "earnings beat") stock when:2d') + "&hl=en-US&gl=US&ceid=US:en"),
        ("US·Movers", "https://news.google.com/rss/search?q=" + urllib.parse.quote('(NASDAQ OR NYSE) (surges OR rallies OR "top pick" OR "beats estimates") when:2d') + "&hl=en-US&gl=US&ceid=US:en"),
        ("CNBC·US", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839135"),
        ("구글·미장", "https://news.google.com/rss/search?q=" + urllib.parse.quote("미국증시 특징주 OR 월가 목표가 상향 OR 서학개미 실적 when:2d") + "&hl=ko&gl=KR&ceid=KR:ko"),
        ("Yahoo·미중소", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=IONQ,RGTI,QBTS,SOUN,BBAI,RKLB,LUNR,ASTS,JOBY,ACHR,OKLO,SMR,NNE,SOFI,HOOD,MARA,CLSK,IREN,HIMS,SERV,TEM,RXRX,ENVX,AAOI,NU&region=US&lang=en-US"),
        ("US·SmallCap", "https://news.google.com/rss/search?q=" + urllib.parse.quote('(quantum OR eVTOL OR "small cap" OR "nuclear" OR drone OR robotics OR biotech) stock (surges OR rallies OR contract OR "price target" OR FDA) when:2d') + "&hl=en-US&gl=US&ceid=US:en"),
    ]
    items, seen = [], set()
    for (src,url), root in feed_roots(feeds):
        try:


            for it in root.findall(".//item")[:30]:
                raw_t = (it.findtext("title") or "").strip()
                title = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                link = (it.findtext("link") or "#").strip()
                pub, pub_ts, _ = parse_pub_kst(it.findtext("pubDate") or "", datetime.datetime.now(KST))
                if not title or title in seen:
                    continue
                seen.add(title)
                pos_s = sum(pts for pat, pts, _ in US_POS_RULES if re.search(pat, title, re.IGNORECASE))
                neg_s = sum(pts for pat, pts, _ in US_NEG_RULES if re.search(pat, title, re.IGNORECASE))
                items.append({
                    "src": src, "title": title, "url": link, "date": pub, "pubTs": pub_ts,
                    "pos": pos_s, "neg": neg_s, "net": pos_s + neg_s
                })
        except Exception:
            continue
    return items


def build_us_section(now_kst, cached_us_news=None, live_run=False):
    sp500 = fetch_yahoo_change("^GSPC")
    nasdaq = fetch_yahoo_change("^IXIC")
    sox = fetch_yahoo_change("^SOX")
    vix = fetch_yahoo_change("^VIX")
    fresh_us_news = fetch_us_news()
    us_news = merge_news_cache(cached_us_news or [], fresh_us_news, limit=250)

    us_news = [n for n in us_news if recent(n.get("pubTs"),now_kst,86400)] if fresh_us_news else []
    pos_cnt = sum(1 for n in us_news if n["net"] > 0)
    neg_cnt = sum(1 for n in us_news if n["net"] < 0)
    news_pts = max(15, min(90, 50 + (pos_cnt - neg_cnt) * 3))
    idx_avg = sp500["pct"] * 0.35 + nasdaq["pct"] * 0.40 + sox["pct"] * 0.25
    vix_pen = -15 if vix["px"] >= 25 else (-7 if vix["px"] >= 20 else 5)
    idx_pts = max(10, min(95, round(55 + idx_avg * 18 + vix_pen)))
    us_score = max(10, min(95, round(idx_pts * 0.6 + news_pts * 0.4)))

    if us_score >= 66:
        u_type, u_badge = "bull", "🟢 미장 지수·뉴스 강세"
        u_title = "미국 지수와 뉴스 강세"
    elif us_score >= 42:
        u_type, u_badge = "neutral", "🟡 미장 혼조 · 선별 대응"
        u_title = "목표가 상향·덜 오른 실적주만 50% 분할"
    else:
        u_type, u_badge = "bear", "🔴 미장 약세/변동성 경계"
        u_title = "추격 금지 · VIX 진정 및 현금 방어 우선"

    scored_us = []
    for ticker, kr_name, aliases, sector in US_UNIVERSE:
        is_sm_us = ticker in US_SMALL_MID_TICKERS
        rows = [n for n in us_news if us_subject(aliases,n["title"])]
        matched, pos_tags, neg_tags, delta = evidence(rows, US_SM_POS_RULES if is_sm_us else US_POS_RULES, US_NEG_RULES)
        pts = 44 + delta
        if not matched or neg_tags or pts < (56 if is_sm_us else 62):
            continue

        scored_us.append({
            "code": ticker,
            "name": kr_name,
            "sector": sector,
            "capType": "중소형주" if is_sm_us else "대형주",
            "posTags": pos_tags,
            "negTags": neg_tags,
            "matched": matched,
            "score": min(99, pts),
        })

    # 대형주 상위 12 + 중소형주 상위 15 균형 선발 (대형주에 밀려 중소형주 누락 방지!)
    us_large_cands = sorted([x for x in scored_us if x["capType"] == "대형주"], key=lambda x: x["score"], reverse=True)[:12]
    us_sm_cands = sorted([x for x in scored_us if x["capType"] == "중소형주"], key=lambda x: x["score"], reverse=True)[:15]

    eval_us = us_large_cands + us_sm_cands
    quote_targets = list({x["code"] for x in eval_us})
    us_quotes = {}
    if quote_targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(fetch_yahoo_change, tk): tk for tk in quote_targets}
            for fut in concurrent.futures.as_completed(futs):
                tk = futs[fut]
                try:
                    us_quotes[tk] = fut.result() or {"px": 0.0, "pct": 0.0}
                except Exception:
                    us_quotes[tk] = {"px": 0.0, "pct": 0.0}

    if live_run: now_kst = datetime.datetime.now(KST)
    final_us = []
    for item in eval_us:
        q = us_quotes.get(item["code"]) or {"px": 0.0, "pct": 0.0}
        px = q["px"]
        if px <= 0 or not recent(q.get("ts"), now_kst, 1200) or item.get("negTags") or not item["matched"]:
            continue
        chg = q["pct"]
        cap_type = item["capType"]
        sl_px = round(px * 0.94, 2) if px > 0 else 0
        tp_px = round(px * 1.12, 2) if px > 0 else 0
        matched = item["matched"]
        pos_tags = item["posTags"]
        neg_tags = item["negTags"]
        headline_u = matched[0]["title"] if matched else f"미국 인기 중소형주 최근 강세 포착 (${px:.2f} · {chg:+.2f}%)"
        why = [
            f"미국 최근 기사 {len(matched)}건 포착: {', '.join(pos_tags[:3]) if pos_tags else '월가 주목'}",
            f"핵심 근거: {headline_u}",
            f"미국 지수 반영: S&P500 {sp500['pct']:+.2f}% · 나스닥 {nasdaq['pct']:+.2f}% · 필라반도체 {sox['pct']:+.2f}%",
        ]
        if neg_tags:
            why.append(f"⚠️ 주의 키워드 동반({', '.join(neg_tags[:2])}) — 눌림 분할 필수")
        final_us.append({
            "code": item["code"],
            "name": item["name"],
            "sector": item["sector"],
            "capType": cap_type,
            "px": px,
            "dayChg": chg,
            "slPx": sl_px,
            "tpPx": tp_px,
            "posTags": pos_tags,
            "why": why,
            "score": item["score"], "quoteTs": q["ts"],
            "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in matched[:3]],
        })

    final_us.sort(key=lambda x: x["score"], reverse=True)
    us_pullback = [x for x in final_us if -2.0 <= x["dayChg"] <= 3.0 and x["score"] >= 60][:10]
    us_small_mid = [x for x in final_us if x.get("capType") == "중소형주"][:15]

    return {
        "updatedAt": now_kst.strftime("%Y-%m-%d %H:%M KST (미국 대형·중소형 190+종목)"),
        "regime": {
            "score": us_score,
            "type": u_type,
            "badge": u_badge,
            "title": u_title,
            "desc": f"미국 대형+중소형 {len(US_UNIVERSE)}종목과 최근 월가 기사 {len(us_news)}건(호재 {pos_cnt} · 주의 {neg_cnt}), S&P500·나스닥·필라델피아 반도체·VIX를 종합 분석한 결과입니다.",
        },
        "indices": {
            "sp500": sp500,
            "nasdaq": nasdaq,
            "sox": sox,
            "vix": vix,
        },
        "picks": final_us[:25],
        "smallMid": us_small_mid,
        "pullback": us_pullback,
        "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in us_news[:60]],
    }, us_news


def fetch_kr_flow_and_intraday(code, today_ymd="", today_vol=0.0):
    """네이버 금융에서 당일 고가/저가(윗꼬리·고가유지율), 외인·기관 순매수, 전일 등락률(피로감), 전일비 거래량(%) 조회."""
    info = {
        "high": 0.0, "low": 0.0, "open": 0.0,
        "high52": 0.0, "low52": 0.0,
        "foreignNet": 0, "instNet": 0, "flowLabel": "",
        "prevDayChg": 0.0, "volRatio": 0,
    }
    try:
        j = fetch_json(f"https://m.stock.naver.com/api/stock/{code}/integration", timeout=6) or {}
        for item in (j.get("totalInfos") or []):
            k = str(item.get("code") or "")
            v = to_num(item.get("value"))
            if k == "highPrice":
                info["high"] = v
            elif k == "lowPrice":
                info["low"] = v
            elif k == "openPrice":
                info["open"] = v
            elif k == "highPriceOf52Weeks":
                info["high52"] = v
            elif k == "lowPriceOf52Weeks":
                info["low52"] = v
        trends = [r for r in (j.get("dealTrendInfos") or []) if isinstance(r,dict)]
        today_ymd = today_ymd or datetime.datetime.now(KST).strftime("%Y%m%d")
        def day(r):
            return re.sub(r"[^0-9]","",str(r.get("bizdate") or r.get("bizDate") or r.get("businessDate") or ""))[:8]
        def complete(r):
            return all(numeric(r.get(k)) for k in ("foreignerPureBuyQuant","organPureBuyQuant"))
        if not any(day(r)==today_ymd and complete(r) for r in trends):
            extra=fetch_json(f"https://m.stock.naver.com/api/stock/{code}/trend?pageSize=10&page=1",timeout=4)
            if isinstance(extra,dict): extra=extra.get("dealTrendInfos") or extra.get("items")
            if isinstance(extra,list): trends=list(trends)+[r for r in extra if isinstance(r,dict)]
        byday={}
        for r in trends:
            dt=day(r)
            if len(dt)==8 and dt<=today_ymd and (dt not in byday or not complete(byday[dt])):
                byday[dt]=r
        trends=[byday[d] for d in sorted(byday,reverse=True)]
        for r in trends:
            if not complete(r): continue
            dt=day(r)
            age=(datetime.datetime.strptime(today_ymd,"%Y%m%d")-datetime.datetime.strptime(dt,"%Y%m%d")).days
            if 0<=age<=7:
                info["published"]={"date":dt,"foreign":int(to_num(r["foreignerPureBuyQuant"])),"inst":int(to_num(r["organPureBuyQuant"]))}
            break
        if trends:
            t0=trends[0]
            tdate=day(t0)
            valid=tdate==today_ymd and complete(t0)
            info.update(flowValid=valid, flowDate=tdate)
            f_net=int(to_num(t0.get("foreignerPureBuyQuant")))
            i_net=int(to_num(t0.get("organPureBuyQuant")))
            info.update(foreignNet=f_net,instNet=i_net)
            if f_net > 0 and i_net > 0:
                info["flowLabel"] = "외인·기관 쌍끌이"
            elif f_net > 0:
                info["flowLabel"] = "외국인 순매수"
            elif i_net > 0:
                info["flowLabel"] = "기관 순매수"
            elif f_net < 0 and i_net < 0:
                info["flowLabel"] = "외인·기관 동반매도"
            if not valid:
                info.update(foreignNet=0, instNet=0, flowLabel="당일 수급 미확인")

            # 장중이면 trends[0]이 전일, 장마감 후 trends[0]이 당일이면 trends[1]이 전일
            t0_date = day(t0)
            prev_idx = 1 if (today_ymd and t0_date == today_ymd) else 0
            if len(trends) > prev_idx:
                prev_day = trends[prev_idx]
                prev_vol = to_num(prev_day.get("accumulatedTradingVolume"))
                if today_vol > 0 and prev_vol > 0:
                    info["volRatio"] = round((today_vol / prev_vol) * 100.0)
                if len(trends) > prev_idx + 1:
                    p1 = to_num(prev_day.get("closePrice"))
                    p2 = to_num(trends[prev_idx + 1].get("closePrice"))
                    if p1 > 0 and p2 > 0:
                        info["prevDayChg"] = round((p1 / p2 - 1.0) * 100.0, 2)
    except Exception:
        pass
    return info


def evaluate_chase_verdict(px, day_chg, tv_eok, pos_tags, score, flow_info):
    """호재 강도 + 거래대금 + 고가유지율(윗꼬리) + 외인/기관 매수세로 추격매수 가능 여부 판정."""
    strong_catalyst = any(t in pos_tags for t in ("목표가 상향", "수주·계약", "실적 성장", "증권사 매수", "외인·기관 수급"))
    high = flow_info.get("high") or 0.0
    if not flow_info.get("flowValid") or not (0 < px <= high):
        return dict(level="wait", badge="판정 보류", reason="당일 수급 또는 고가 미확인", orderbookTip="자료 확인 후 재평가")
    wick_pct = (high - px) / high * 100
    f_net = flow_info.get("foreignNet", 0)
    i_net = flow_info.get("instNet", 0)
    has_buy_flow = (f_net > 0) or (i_net > 0)
    double_sell = (f_net < 0 and i_net < 0)

    if day_chg >= 7 or day_chg < 0 or double_sell or wick_pct >= 3.5 or flow_info.get("prevDayChg",0) >= 10:
        return dict(level="no", badge="관찰 전용", reason="등락률·수급·고점 이탈 또는 전일 급등 조건", orderbookTip="자동 배분 제외")
    if strong_catalyst and 2 <= day_chg < 7 and tv_eok >= 500 and wick_pct <= 2 and has_buy_flow and score >= 75:
        return dict(level="ok", badge="추격 가능 조건 충족", reason="당일 순매수와 고가 유지 확인", orderbookTip="호가·체결강도는 별도 확인")
    if day_chg < 2 and has_buy_flow:
        return dict(level="normal", badge="눌림 후보", reason="당일 순매수 확인", orderbookTip="호가 데이터 미연동")
    return dict(level="wait", badge="관찰 전용", reason="매수 조건 미충족", orderbookTip="자동 배분 제외")


SECTOR_GROUPS = [
    ("반도체·HBM·소부장", ["반도체", "HBM", "AI칩", "엔비디아", "메모리", "소부장"], [
        "삼성전자", "SK하이닉스", "한미반도체", "리노공업", "HPSP", "이오테크닉스", "주성엔지니어링",
        "원익IPS", "원익홀딩스", "피에스케이홀딩스", "테크윙", "이수페타시스", "대덕전자", "삼성전기",
        "DB하이텍", "SFA반도체", "동진쎄미켐", "솔브레인", "하나마이크론", "두산테스나", "디아이",
        "제우스", "고영", "유진테크", "SK스퀘어", "ISC", "티씨케이", "한솔케미칼",
    ]),
    ("전력기기·원전·AI인프라", ["전력", "변압기", "원전", "데이터센터", "전선", "ESS"], [
        "HD현대일렉트릭", "효성중공업", "LS ELECTRIC", "산일전기", "일진전기", "제룡전기",
        "가온전선", "대한전선", "LS", "두산에너빌리티", "한전기술", "한전KPS", "한국전력",
        "우리기술", "비에이치아이", "현대건설", "GS건설", "삼성E&A", "보성파워텍",
    ]),
    ("방산·우주항공", ["방산", "우주", "위성", "로켓", "스페이스X", "수출"], [
        "한화에어로스페이스", "한화시스템", "현대로템", "LIG넥스원", "한국항공우주", "풍산",
        "SNT다이내믹스", "쎄트렉아이", "AP위성", "에이치브이엠", "컨텍", "인텔리안테크", "한화",
    ]),
    ("조선·기자재", ["조선", "선박", "LNG", "함정", "MRO", "엔진"], [
        "HD한국조선해양", "HD현대중공업", "한화오션", "삼성중공업", "HD현대미포", "한화엔진",
        "HD현대마린엔진", "HD현대마린솔루션", "STX엔진", "한국카본", "동성화인텍", "세진중공업",
        "태광", "성광벤드",
    ]),
    ("바이오·제약·비만치료", ["바이오", "신약", "임상", "비만", "기술이전", "항체"], [
        "삼성바이오로직스", "셀트리온", "알테오젠", "리가켐바이오", "유한양행", "HLB",
        "삼천당제약", "펩트론", "에이비엘바이오", "한미약품", "SK바이오팜", "파마리서치",
        "휴젤", "클래시스", "보로노이", "올릭스", "디앤디파마텍", "오스코텍", "에스티팜",
        "셀트리온제약", "아이엠바이오로직스",
    ]),
    ("2차전지·ESS", ["2차전지", "배터리", "양극재", "ESS", "리튬", "전기차"], [
        "LG에너지솔루션", "삼성SDI", "포스코퓨처엠", "에코프로비엠", "에코프로", "엘앤에프",
        "POSCO홀딩스", "SK이노베이션", "엔켐", "대주전자재료", "나노신소재", "천보",
        "에코프로머티", "롯데에너지머티리얼즈", "서진시스템",
    ]),
    ("로봇·AI·소프트웨어", ["로봇", "휴머노이드", "자율주행", "AI", "소프트웨어"], [
        "레인보우로보틱스", "두산로보틱스", "로보티즈", "유진로봇", "티로보틱스", "라온로보틱스",
        "하이젠알앤엠", "클로봇", "NAVER", "카카오", "더존비즈온", "솔트룩스", "코난테크놀로지",
        "마음AI", "이스트소프트", "에스피지",
    ]),
    ("증권·금융·밸류업", ["증권", "은행", "밸류업", "증안펀드", "배당", "주주환원"], [
        "KB금융", "신한지주", "하나금융지주", "우리금융지주", "메리츠금융지주", "삼성생명",
        "삼성화재", "DB손해보험", "키움증권", "미래에셋증권", "NH투자증권", "한국금융지주",
        "삼성증권", "대신증권", "기업은행", "BNK금융지주",
    ]),
    ("자동차·전장부품", ["자동차", "현대차", "기아", "하이브리드", "전장", "부품"], [
        "현대차", "기아", "현대모비스", "HL만도", "현대위아", "에스엘", "현대오토에버",
        "한국타이어앤테크놀로지", "코리아에프티", "화신", "명신산업", "성우하이텍",
    ]),
    ("화장품·K푸드·엔터", ["화장품", "뷰티", "라면", "식품", "엔터", "게임", "수출"], [
        "에이피알", "아모레퍼시픽", "실리콘투", "코스맥스", "한국콜마", "LG생활건강",
        "삼양식품", "농심", "CJ제일제당", "오리온", "빙그레", "하이브", "에스엠",
        "JYP Ent.", "와이지엔터테인먼트", "크래프톤", "넷마블", "엔씨소프트", "아로마티카",
    ]),
]


def build_leading_sectors(universe, news_list, is_premarket=False, min_tv=200):
    """당일 상승률+거래대금+뉴스로 주도 섹터 TOP 4를 뽑고, 대장주(1등)와 공략 후속주(2~3등)를 짝지어 반환.
    장 초반(09:00~09:20: 30억↑, 09:20~10:00: 80억↑, 10:00~: 200억↑) 시간대별 거래대금 기준 자동 적용."""
    uni_by_name = {u["name"]: u for u in universe}
    sectors_raw = []

    for sec_name, kw_list, members in SECTOR_GROUPS:
        stocks = []
        for nm in members:
            st = uni_by_name.get(nm)
            if st and st["px"] > 0:
                stocks.append({
                    "code": st["code"],
                    "name": st["name"],
                    "market": st["market"],
                    "px": st["px"],
                    "dayChg": st["dayChg"],
                    "tv": round(st["tradingVal"] / 1e8),
                })
        if len(stocks) < 2:
            continue

        # 상승률 순 정렬 (시간대별 거래대금 기준 min_tv 적용)
        stocks.sort(key=lambda x: x["dayChg"], reverse=True)
        if is_premarket:
            liquid = stocks
        else:
            liquid = [s for s in stocks if s["tv"] >= min_tv] or [s for s in stocks if s["tv"] >= max(15, min_tv // 2)]
        if not liquid:
            continue
        leader = liquid[0]
        if not is_premarket and leader["dayChg"] < 1.5:
            continue

        top3_avg = round(sum(s["dayChg"] for s in liquid[:3]) / max(1, len(liquid[:3])), 2)
        total_tv = sum(s["tv"] for s in stocks)
        up_cnt = sum(1 for s in stocks if s["dayChg"] > 0)

        # 섹터 관련 당일 누적 뉴스 매칭
        sec_news = []
        member_set = set(s["name"] for s in stocks)
        for n in news_list:
            t = n.get("title", "")
            if any(k in t for k in kw_list) or any(m in t for m in member_set):
                sec_news.append({"src": n.get("src", "뉴스"), "title": t, "url": n.get("url", "#"), "date": n.get("date", "")})

        # 섹터 주도 점수: 상위 3종목 평균 상승률 + 대장주 탄력 + 섹터 거래대금 + 뉴스 건수
        heat_score = round(
            top3_avg * 6.0
            + min(30, leader["dayChg"] * 2.0)
            + min(25, total_tv / 800.0)
            + min(20, len(sec_news) * 2.5),
            1,
        )

        # 공략 후속주(2~3등): 시간대별 거래대금(09:00~09:20 30억↑ / 09:20~10:00 80억↑ / 10시~ 200억↑) 적용
        if is_premarket:
            followers = [s for s in stocks if s["code"] != leader["code"] and -1.0 <= s["dayChg"] <= 6.5]
            followers.sort(key=lambda x: (x["dayChg"], x["tv"]), reverse=True)
        else:
            followers = [
                s for s in stocks
                if s["code"] != leader["code"] and 0.5 <= s["dayChg"] <= 6.5 and s["tv"] >= min_tv
            ]
            followers.sort(key=lambda x: (x["tv"] >= min_tv * 2, x["dayChg"], x["tv"]), reverse=True)

        sectors_raw.append({
            "sector": sec_name,
            "heatScore": heat_score,
            "top3Avg": top3_avg,
            "totalTv": total_tv,
            "upRatio": f"{up_cnt}/{len(stocks)}",
            "newsCount": len(sec_news),
            "leader": leader,
            "followers": followers[:3],
            "news": sec_news[:3],
        })

    sectors_raw.sort(key=lambda x: x["heatScore"], reverse=True)
    top_sectors = sectors_raw[:4]

    # TOP 4 주도 섹터의 대장주 + 후속주에만 네이버 고가유지율(윗꼬리) & 외인/기관 수급 보강
    for sec in top_sectors:
        ld = sec["leader"]
        ld_fl = fetch_kr_flow_and_intraday(ld["code"])
        ld_high = ld_fl.get("high") or 0.0
        ld_wick = round(((ld_high - ld["px"]) / ld_high) * 100.0, 2) if (ld_high > 0 and ld_high >= ld["px"]) else 0.0
        ld["wickPct"] = ld_wick
        ld["flowLabel"] = ld_fl.get("flowLabel", "")
        ld["holdingHigh"] = ld_high >= ld["px"] and ld_wick <= 2.5 and ld_fl.get("flowValid",False)

        for fw in sec["followers"]:
            fw_fl = fetch_kr_flow_and_intraday(fw["code"])
            fw_high = fw_fl.get("high") or 0.0
            fw_wick = round(((fw_high - fw["px"]) / fw_high) * 100.0, 2) if (fw_high > 0 and fw_high >= fw["px"]) else 0.0
            fw["wickPct"] = fw_wick if fw_high >= fw["px"] else None
            fw["flowLabel"] = fw_fl.get("flowLabel", "")
            fw["slPx"] = round(fw["px"] * 0.97)   # 소액 1타 후속주 칼손절 (-3%)
            fw["tpPx"] = round(fw["px"] * 1.07)   # 키맞추기 1차 익절 (+7%)

    return top_sectors


def build_watchlist_section(universe, news_list, us_section):
    """저장소에 watchlist.txt가 있으면 한 줄에 1종목씩 읽어 전용 시세+전용 뉴스(Google RSS)를 별도 추적."""
    wl_path = "watchlist.txt"
    if not os.path.exists(wl_path):
        return []
    try:
        raw_lines = [ln.strip() for ln in open(wl_path, encoding="utf-8").read().splitlines()]
        targets = [ln for ln in raw_lines if ln and not ln.startswith("#")][:20]
    except Exception:
        return []

    uni_by_name = {u["name"]: u for u in universe}
    uni_by_code = {u["code"]: u for u in universe}
    us_by_code = {u["code"].upper(): u for u in (us_section or {}).get("picks", [])}
    us_uni_map = {}
    for tk, kr_nm, aliases, sec in US_UNIVERSE:
        us_uni_map[tk.upper()] = (tk, kr_nm, sec)
        us_uni_map[kr_nm] = (tk, kr_nm, sec)

    out = []
    for item in targets:
        px, chg, code, name, is_us = 0.0, 0.0, "", item, False
        if item in uni_by_name:
            u = uni_by_name[item]
            code, name, px, chg = u["code"], u["name"], u["px"], u["dayChg"]
        elif item in uni_by_code:
            u = uni_by_code[item]
            code, name, px, chg = u["code"], u["name"], u["px"], u["dayChg"]
        elif item.upper() in us_uni_map or item in us_uni_map:
            tk, kr_nm, _ = us_uni_map.get(item.upper()) or us_uni_map[item]
            is_us, code, name = True, tk, kr_nm
            if tk in us_by_code:
                px, chg = us_by_code[tk]["px"], us_by_code[tk]["dayChg"]
            else:
                q = fetch_yahoo_change(tk)
                px, chg = (q["px"], q["pct"]) if recent(q.get("ts"),datetime.datetime.now(KST),1200) else (0,0)
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,5}", item):
            is_us, code, name = True, item.upper(), item.upper()
            q = fetch_yahoo_change(code)
            px, chg = (q["px"], q["pct"]) if recent(q.get("ts"),datetime.datetime.now(KST),1200) else (0,0)
        elif re.fullmatch(r"\d{6}", item):
            code = item
            j = fetch_json(f"https://m.stock.naver.com/api/stock/{code}/basic") or {}
            name = str(j.get("stockName") or code)
            px = to_num(j.get("closePrice"))
            chg = round(to_num(j.get("fluctuationsRatio")), 2)

        # 전용 뉴스: 기존 뉴스 매칭 + 종목별 Google News RSS 직접 검색
        w_news, seen_t = [], set()
        for n in news_list:
            if name in n["title"] or (code and code in n["title"]):
                if n["title"] not in seen_t:
                    seen_t.add(n["title"])
                    w_news.append({"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]})
        try:
            q_str = f"{code} stock when:3d" if is_us else f"{name} 주가 OR 공시 OR 리포트 when:3d"
            hl_part = "&hl=en-US&gl=US&ceid=US:en" if is_us else "&hl=ko&gl=KR&ceid=KR:ko"
            rss_url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q_str) + hl_part
            root = ET.fromstring(download(rss_url, headers=HEADERS, timeout=7))
            if root is not None:

                for it in root.findall(".//item")[:5]:
                    raw_t = (it.findtext("title") or "").strip()
                    t = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                    lnk = (it.findtext("link") or "#").strip()
                    pub, pub_ts, _ = parse_pub_kst(it.findtext("pubDate") or "", datetime.datetime.now(KST))
                    if t and t not in seen_t:
                        seen_t.add(t)
                        w_news.append({"src": "전용속보", "title": t, "url": lnk, "date": pub})
        except Exception:
            pass

        out.append({
            "query": item, "code": code, "name": name, "isUs": is_us,
            "px": px, "dayChg": chg, "news": w_news[:5]
        })
    return out


def fresh_us_available(section,now):
    return all(v["px"]>0 and recent(v.get("ts"),now,1800) for v in section["indices"].values())

def track(now, universe, picks):
    # 최초 포착가 대비 후속 관측일 마지막 가격. 당일 중복 실행은 덮어쓴다.
    path = Path("performance.json")
    db = json.loads(path.read_text(encoding="utf8")) if path.exists() else {"days": [], "signals": {}}
    day = now.date().isoformat()
    prices = {u["code"]:u["px"] for u in universe if recent(u.get("ts"),now,1200)}
    days, signals = db["days"], db["signals"]
    if prices and now.weekday()<5 and 540 <= now.hour*60+now.minute <= 930:
        if day not in days: days.append(day)
        for p in picks:
            signals.setdefault(day+"/"+p["code"],dict(day=day,code=p["code"],px=p["px"],time=now.isoformat(),returns={}))
        for row in signals.values():
            n = len(days)-1-days.index(row["day"])
            if n in (1,3,5,10) and row["code"] in prices:
                row["returns"][str(n)] = (prices[row["code"]]/row["px"]-1)*100
        save_json(str(path), db)
    stats = {}
    for n in ("1","3","5","10"):
        vals = [s["returns"][n] for s in signals.values() if n in s["returns"]]
        stats[n] = dict(count=len(vals), positive=sum(v>0 for v in vals), mean=round(sum(vals)/len(vals),2) if vals else None)
    return stats


def kospi200(now):
    q = fetch_yahoo_change("^KS200")
    if q["px"] > 0 and recent(q.get("ts"),now,300):
        return dict(q,source="Yahoo KS200")
    for code in ("KPI200","KOSPI200"):
        row=fetch_json(f"https://m.stock.naver.com/api/index/{code}/basic") or {}
        if not isinstance(row,dict): continue
        name=str(row.get("indexName") or row.get("stockName") or "").replace(" ","").upper()
        if name not in ("코스피200","KOSPI200"): continue
        ts=quote_time(row.get("localTradedAt"))
        if recent(ts,now,1800) and ts>to_num(q.get("ts")) and numeric(row.get("closePrice")) and numeric(row.get("fluctuationsRatio")) and to_num(row["closePrice"])>0:
            return dict(px=to_num(row["closePrice"]),pct=to_num(row["fluctuationsRatio"]),ts=ts,source="Naver "+code)
    return dict(q,source="Yahoo KS200")

def main(now_kst=None):
    live_run = now_kst is None
    now_kst = now_kst or datetime.datetime.now(KST)
    ev_cal = check_market_events(now_kst.date())

    ks_basic = fetch_json("https://m.stock.naver.com/api/index/KOSPI/basic") or {}
    kq_basic = fetch_json("https://m.stock.naver.com/api/index/KOSDAQ/basic") or {}
    fut_ks = kospi200(now_kst)
    fut_nq = fetch_yahoo_change("NQ=F")
    fx_krw = fetch_yahoo_change("KRW=X")

    today_str = now_kst.strftime("%Y-%m-%d")
    hm = now_kst.hour * 60 + now_kst.minute
    is_premarket = (now_kst.hour == 8)
    # 시간대별 실수급 거래대금 기준 (장 초반 09:10에 후속주 증발 방지!)
    if is_premarket:
        min_tv_sector, min_tv_base = 0, 0
    elif hm < 9 * 60 + 20:     # 09:00 ~ 09:19
        min_tv_sector, min_tv_base = 30, 20
    elif hm < 10 * 60:         # 09:20 ~ 09:59
        min_tv_sector, min_tv_base = 80, 50
    else:                      # 10:00 이후
        min_tv_sector, min_tv_base = 200, 100
    daily_cache = load_daily_cache(today_str)
    fresh_kr_news = fetch_all_news(now_kst)
    news_list = merge_news_cache(daily_cache.get("kr_news", []), fresh_kr_news, limit=250)
    news_list = [n for n in news_list if recent(n.get("pubTs"), now_kst, 86400)]
    universe = collect_universe_300()
    if live_run:
        now_kst = datetime.datetime.now(KST)
        hm = now_kst.hour*60 + now_kst.minute
    session = now_kst.weekday()<5 and 540 <= hm <= 930
    macro_ok = all(x["px"]>0 and recent(x.get("ts"),now_kst,1800) for x in (fut_ks,fut_nq,fx_krw))
    reasons = []
    if not session: reasons.append("정규장 외")
    for label,q in (("코스피200 지수",fut_ks),("나스닥 선물",fut_nq),("환율",fx_krw)):
        if not (q["px"]>0 and recent(q.get("ts"),now_kst,1800)):
            reasons.append(label+" 지연 또는 누락")
    if not news_list or not any(recent(n.get("pubTs"),now_kst,86400) for n in fresh_kr_news): reasons.append("최근 뉴스 미확인")
    if not any(recent(s.get("ts"),now_kst,1200) for s in universe): reasons.append("종목 시세 시각 미확인")
    ready = not reasons
    blocked = {}

    # 1) 오로지 선물 + 환율 + 뉴스 심리 + 옵션만기일로만 시장 점수(0~100) 산출 (차트 0%)
    pos_news = sum(1 for n in news_list if n["net"] > 0)
    neg_news = sum(1 for n in news_list if n["net"] < 0)
    news_pts = max(10, min(90, 50 + (pos_news - neg_news) * 2))
    fut_avg = fut_ks["pct"] * 0.6 + fut_nq["pct"] * 0.4
    fut_pts = 85 if (fut_avg >= 0.3 and fx_krw["pct"] <= 0.4) else 20 if (fut_avg <= -0.9 or fx_krw["pct"] >= 1.2) else 50
    score = round(fut_pts * 0.6 + news_pts * 0.4)

    if score >= 68:
        r_type, badge = "bull", f"🟢 선물·뉴스 강세 ({ev_cal['krExpiryLabel']})"
        title = "뉴스·시장 지표 강세"
    elif score >= 42:
        r_type, badge = "neutral", f"🟡 선물·뉴스 혼조 ({ev_cal['krExpiryLabel']})"
        title = "시장 혼조 · 배분 한도 축소"
    else:
        r_type, badge = "bear", f"🔴 선물급락/환율주의 ({ev_cal['krExpiryLabel']})"
        title = "신규 매수 최소화 · 현금 방어 우선"
    if ev_cal["warns"]:
        title = "⚠️ " + ev_cal["warns"][0]

    ks_px, ks_chg = round(to_num(ks_basic.get("closePrice")), 2), round(to_num(ks_basic.get("fluctuationsRatio")), 2)
    kq_px, kq_chg = round(to_num(kq_basic.get("closePrice")), 2), round(to_num(kq_basic.get("fluctuationsRatio")), 2)

    regime = {
        "score": score, "type": r_type, "badge": badge, "title": title,
        "maxSlots": 4 if r_type == "bull" else 2 if r_type == "neutral" else 1,
        "riskScale": (1.0 if r_type == "bull" else 0.5 if r_type == "neutral" else 0.25) * ev_cal["eventScale"],
        "items": [
            {"name": "코스피", "close": ks_px, "chg": ks_chg, "state": ev_cal["krExpiryLabel"]},
            {"name": "코스닥", "close": kq_px, "chg": kq_chg, "state": ev_cal["msciLabel"]},
        ],
    }

    # 2) 당일 누적 팩트 호재(50%) + 실제 거래대금·외인/기관 순매수(50%) 합산 점수화 (허수 키워드 컷!)
    # Check liquid names directly before applying the evidence gate.
    direct = {}
    targets=[]
    if session:
        targets = []
        for group in ("대형주", "중소형주"):
            eligible = [u for u in universe if u["capType"]==group and not FUND.search(u["name"])
                        and recent(u.get("ts"),now_kst,1200) and u["tradingVal"]>=1e8*(min_tv_base if group=="대형주" else max(15,min_tv_base//2))]
            ordered = sorted(eligible,key=lambda u:u["tradingVal"],reverse=True)
            # Reserve a separate budget for names still inside the strategy ranges.
            active = [u for u in ordered if 0<=u["dayChg"]<7 and u["tradingVal"]>=300e8]
            targets.extend({u["code"]:u for u in active[:36]+[u for u in ordered if 0<=u["dayChg"]<7 and u["tradingVal"]>=100e8][:32]+ordered[:6]}.values())
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            jobs={ex.submit(fetch_stock_realtime_news,u["code"],u["name"],now_kst):u["code"] for u in targets}
            for job in concurrent.futures.as_completed(jobs):
                try: direct[jobs[job]]=job.result() or {}
                except Exception: direct[jobs[job]]={}
    pairs,links=public_pairs(universe,now_kst,direct) if session and targets else ({},0)
    if pairs:
        more=[x for x in universe if x["code"] in pairs and x["code"] not in direct and not FUND.search(x["name"])]
        targets.extend(more)
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
            jobs={ex.submit(fetch_stock_realtime_news,x["code"],x["name"],now_kst):x["code"] for x in more}
            for job,c in jobs.items():
                try:direct[c]=job.result() or {}
                except Exception:direct[c]={}
    diagnostics = {}
    for code,pack in direct.items():
        diagnostics[code] = "종목 뉴스 미수신" if not pack.get("news") else "최근 호재 근거 부족"
    candidates = []
    for st in universe:
        nm = st["name"]
        if len(nm) < 2 or FUND.search(nm):
            continue
        tv_eok = int(st["tradingVal"] // 1e8)
        eff_min_tv = max(15, min_tv_base // 2) if st.get("capType") == "중소형주" else min_tv_base
        if not is_premarket and tv_eok < eff_min_tv:  # 시간대별 거래대금 하한 미달 소외주 제외
            continue
        is_sm = (st.get("capType") == "중소형주")
        if direct.get(st["code"],{}).get("overhang"):
            blocked[st["code"]]="오버행 검토"
            continue
        extra=direct.get(st["code"],{}).get("news",[])
        matched=list({n["title"]:n for n in news_list+extra if recent(n.get("pubTs"),now_kst,86400) and kr_subject(nm,n["title"])}.values())
        if not session or not recent(st.get("ts"),now_kst,1200):
            continue
        if any(RISK.search(n["title"]) for n in matched):
            blocked[st["code"]] = "부정 기사"
            continue
        rules = SM_POS_RULES if is_sm else POS_RULES

        matched, pos_tags, neg_tags, delta = evidence(matched, rules, NEG_RULES)
        news_pts = 15 + delta
        if neg_tags:
            blocked[st["code"]]="부정 기사"
            continue
        if not matched or news_pts < (20 if is_sm else 28):
            continue

        diagnostics[st["code"]]="상세 확인 대기"
        news_pts = min(50, news_pts)
        # 중소형주는 거래대금 200억만 넘어도 대형주 1000억급 탄력 + 당일 상승 탄력(+3~18%) 가점
        tv_bonus = min(16, tv_eok / (30.0 if is_sm else 100.0))
        mom_bonus = min(14, max(0.0, st["dayChg"]) * 1.2) if (is_sm and 3.0 <= st["dayChg"] <= 20.0) else 0.0
        candidates.append({
            "st": st, "tv_eok": tv_eok, "matched": matched, "is_sm": is_sm,
            "pos_tags": pos_tags, "neg_tags": neg_tags, "news_pts": news_pts,
            "pre_rank": news_pts + tv_bonus + mom_bonus,
        })

    # 대형주 상위 15 + 중소형주 상위 25 균형 선발 (중소형주 800개+ 스캔 → 25개 정밀 검증, 병렬 조회로 고속 처리!)
    large_cands = sorted([c for c in candidates if not c["is_sm"]], key=lambda x: (x["pre_rank"], x["tv_eok"]), reverse=True)[:15]
    small_cands = sorted([c for c in candidates if c["is_sm"]], key=lambda x: (x["pre_rank"], x["st"]["dayChg"]), reverse=True)[:25]
    eval_cands = large_cands + small_cands
    today_ymd = now_kst.strftime("%Y%m%d")

    flow_map = {}
    detail_stocks={u["code"]:u for u in targets+[c["st"] for c in eval_cands]}
    if detail_stocks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = {
                ex.submit(fetch_kr_flow_and_intraday, u["code"], today_ymd, u.get("vol", 0.0)): u["code"]
                for u in detail_stocks.values()
            }
            for fut in concurrent.futures.as_completed(futs):
                cd = futs[fut]
                try:
                    flow_map[cd] = fut.result() or {}
                except Exception:
                    flow_map[cd] = {}

    research={}
    for code,u in detail_stocks.items():
        if len(u["name"])<2: continue
        fl=flow_map.get(code) or {}
        pack=direct.get(code,{})
        rows=list({n["title"]:n for n in pack.get("news",[])+news_list
                   if recent(n.get("pubTs"),now_kst,86400) and kr_subject(u["name"],n["title"])}.values())
        hits,tags,neg,_=evidence(rows,SM_POS_RULES if u["capType"]=="중소형주" else POS_RULES,NEG_RULES)
        if neg or pack.get("overhang") or any(RISK.search(n["title"]) for n in rows):
            blocked.setdefault(code,"위험 기사 검토")
            continue
        tv=int(u["tradingVal"]//1e8)
        hi=fl.get("high") or 0
        wick=round(100*(1-u["px"]/hi),2) if hi>=u["px"]>0 else None
        pub=fl.get("published")
        same=bool(pub and pub["date"]==today_ymd and fl.get("flowValid"))
        estimate=pairs.get(code) if not same else None
        vr=fl.get("volRatio") or 0
        scores={"news":min(35, sum(8 if t=="시장 주도·특징주" else 18 for t in tags)),
                "tv":25 if tv>=1000 else 21 if tv>=500 else 16 if tv>=300 else 10 if tv>=100 else 4,
                "flow":(10*(pub["foreign"]>0)+10*(pub["inst"]>0)) if same else None,
                "high":(10 if wick<=1 else 6 if wick<=2 else 0) if wick is not None else None,
                "volume":(10 if vr>=150 else 6 if vr>=100 else 3 if vr>=50 else 0) if vr else None}
        ordered_news=hits+[r for r in rows if r not in hits]
        research[code]=dict(parts=scores,points=sum(v or 0 for v in scores.values()),tags=tags,
            published=pub,sameDay=same,estimate=estimate,estimatePoints=(10*(estimate["foreign"]>0)+10*(estimate["inst"]>0)) if estimate else None,wick=wick,volume=vr,previous=fl.get("prevDayChg"),
            articles=[{k:n.get(k) for k in ("title","url","date","src","pubTs")} for n in ordered_news[:3]],
            related=len(rows),received=len(pack.get("news",[])))
    scored = []
    for c in eval_cands if ready else []:
        st = c["st"]
        nm = st["name"]
        px = st["px"]
        tv_eok = c["tv_eok"]
        is_sm = c["is_sm"]
        matched = c["matched"]
        pos_tags = c["pos_tags"]
        neg_tags = c["neg_tags"]
        news_pts = c["news_pts"]

        fl = flow_map.get(st["code"]) or {}
        prev_chg = fl.get("prevDayChg", 0.0)
        vol_ratio = fl.get("volRatio", 0)
        if not fl.get("flowValid") or fl.get("flowDate") != today_ymd or not (0 < px <= (fl.get("high") or 0)) or neg_tags:
            gaps=[]
            if not fl.get("flowValid") or fl.get("flowDate")!=today_ymd: gaps.append("당일 수급 미확인")
            if not (0 < px <= (fl.get("high") or 0)): gaps.append("고가 미확인")
            if neg_tags: gaps.append("부정 기사")
            blocked[st["code"]]=" · ".join(gaps)
            continue

        # 실수급·거래대금·고가유지 점수 (중소형주는 100~300억 구간 공정 가점)
        if is_sm:
            tv_pts = 20 if tv_eok >= 300 else 16 if tv_eok >= 150 else 12 if tv_eok >= 70 else 8
        else:
            tv_pts = 20 if tv_eok >= 1000 else 16 if tv_eok >= 500 else 12 if tv_eok >= 300 else 7
        f_net, i_net = fl.get("foreignNet", 0), fl.get("instNet", 0)
        flow_pts = 18 if (f_net > 0 and i_net > 0) else 10 if (f_net > 0 or i_net > 0) else (-14 if (f_net < 0 and i_net < 0) else 0)
        high = fl.get("high") or 0.0
        wick_pct = ((high - px) / high * 100.0) if (high > 0 and px > 0 and high >= px) else 0.0
        struct_pts = 8 if (wick_pct <= 2.0 and 0.0 <= st["dayChg"] <= 12.0) else (-10 if wick_pct >= 4.0 else 3)

        # 전일 급등 피로감 강력 감점 (어제 +10~15%↑ 이미 뛴 '어제 테마' 횡보·설거지 방지!)
        fatigue_pen = -25 if prev_chg >= 15.0 else (-16 if prev_chg >= 10.0 else (-8 if prev_chg >= 7.0 else 0))
        # 당일 거래량 폭발력 가점/급감 감점 (전일비 300%↑ 폭발 가점, 10시 이후 65% 미만 급감 감점)
        vol_pts = 12 if vol_ratio >= 300 else (6 if vol_ratio >= 150 else (-12 if (not is_premarket and hm >= 10 * 60 and 0 < vol_ratio < 65) else 0))

        total_pts = max(10, min(99, round(news_pts + tv_pts + flow_pts + struct_pts + vol_pts + fatigue_pen)))
        diagnostics[st["code"]]=f"종합 점수 {total_pts}점"
        if total_pts < (55 if is_sm else 60):
            continue


        sl_px = round(px * 0.95)
        tp_px = round(px * 1.10)
        fl_txt = fl.get("flowLabel") or "수급 중립"
        vol_txt = f" · 🔥거래량 {vol_ratio:,}%" if vol_ratio >= 300 else (f" · 거래량 {vol_ratio:,}%" if vol_ratio > 0 else "")
        headline_txt = matched[0]["title"] if matched else f"당일 중소형 수급 급증 포착 (거래대금 {tv_eok:,}억 · {st['dayChg']:+.2f}%)"
        why = [
            f"최근 24시간 관련 기사 {len(matched)}건({news_pts}/50점): {', '.join(pos_tags[:3])}",
            f"실수급 반영({tv_pts + flow_pts + struct_pts + vol_pts}점): 거래대금 {tv_eok:,}억{vol_txt} · {fl_txt} · 고점대비 -{wick_pct:.1f}%",
            f"핵심 근거: {headline_txt}",
        ]
        high52 = fl.get("high52") or 0.0
        if high52 > 0 and px > 0:
            gap52 = round((px / high52 - 1.0) * 100.0, 1)
            if gap52 >= -6.0:
                why.append(f"🔥 52주 신고가 근접(고점 {int(high52):,}원 대비 {gap52:+.1f}%) — 돌파 탄력 구간")
            elif gap52 <= -35.0:
                why.append(f"🌱 52주 고점 대비 낙폭과대({gap52:+.1f}%) — 반등 여부 미확인")
        if prev_chg >= 10.0:
            why.append(f"⚠️ 전일 급등 피로감(전일 {prev_chg:+.1f}%) — 당일 차익매물·횡보 주의")
        if neg_tags:
            why.append(f"⚠️ 주의 키워드 동반({', '.join(neg_tags[:2])}) — 눌림 분할 필수")

        scored.append({
            "code": st["code"], "name": nm, "market": st["market"], "capType": st.get("capType", "대형주"),
            "px": px, "dayChg": st["dayChg"], "slPx": sl_px, "tpPx": tp_px,
            "tradingVal": tv_eok, "quoteTs": st["ts"],

            "posTags": pos_tags, "why": why, "score": total_pts,
            "scoreParts": dict(news=news_pts,tv=tv_pts,flow=flow_pts,high=struct_pts,volume=vol_pts,fatigue=fatigue_pen), "flowLabel": fl.get("flowLabel", ""), "prevDayChg": prev_chg, "volRatio": vol_ratio,
            "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in matched[:3]],
        })

    scored.sort(key=lambda x: (x["score"], x["tradingVal"]), reverse=True)

    # 2.5) 모든 후보 전용 최근 최신 속보 보강 + 최초 포착 대비 장중 변화(가격·거래대금) 자동 기록!
    snapshots = daily_cache.get("snapshots", {})
    now_hhmm = now_kst.strftime("%H:%M")
    top_enrich = [x for x in scored if x["code"] not in direct]
    rt_news_map = dict(direct)
    if top_enrich:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            fut_map = {ex.submit(fetch_stock_realtime_news, x["code"], x["name"], now_kst): x["code"] for x in top_enrich}
            for fut in concurrent.futures.as_completed(fut_map):
                code = fut_map[fut]
                try:
                    rt_news_map[code] = fut.result() or {"news": [], "overhang": []}
                except Exception:
                    rt_news_map[code] = {"news": [], "overhang": []}

    for x in scored:
        code = x["code"]
        # (A) 최초 포착 대비 최근 가격/거래대금 변화 추적
        snap = snapshots.get(code)
        if not snap:
            snapshots[code] = {
                "firstTime": now_hhmm,
                "firstPx": x["px"],
                "firstChg": x["dayChg"],
                "firstTv": x["tradingVal"],
            }
            delta_line = f"🆕 오늘 첫 포착({now_hhmm}): 현재 {x['dayChg']:+.1f}% · 거래대금 {x['tradingVal']:,}억"
        else:
            chg_diff = round(x["dayChg"] - float(snap.get("firstChg", 0)), 1)
            tv_diff = x["tradingVal"] - int(snap.get("firstTv", 0))
            ft = snap.get("firstTime", "")
            fc = float(snap.get("firstChg", 0))
            if chg_diff >= 1.5:
                delta_line = f"📈 최근 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% ({chg_diff:+.1f}%p 추가상승 · 거래대금 {tv_diff:+,}억)"
            elif chg_diff <= -1.5:
                delta_line = f"🔻 최근 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% ({chg_diff:+.1f}%p 힘 빠짐 · 추격 주의)"
            else:
                delta_line = f"⏱️ 최근 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% (횡보 · 거래대금 {int(snap.get('firstTv', 0)):,}억→{x['tradingVal']:,}억)"
        x["why"].insert(0, delta_line)

        # (B) 종목 전용 최신 기사 병합 (네이버 종목뉴스 + Google News 최신순 + 유증/CB 오버행 자동 지뢰탐지!)
        rt_pack = rt_news_map.get(code) or {}
        rt_list = rt_pack.get("news", []) if isinstance(rt_pack, dict) else []
        rt_list = [n for n in rt_list if recent(n.get("pubTs"),now_kst,86400) and kr_subject(x["name"],n["title"])]
        overhang_hits = rt_pack.get("overhang", []) if isinstance(rt_pack, dict) else []
        if overhang_hits:
            x["score"] = max(10, x["score"] - 15)
            x["why"].insert(1, f"🚨 유증·CB 오버행 이력 주의: {overhang_hits[0]}")
        if rt_list:
            combined = []
            seen_t = set()
            for n in (x.get("news", []) + rt_list):
                t = (n.get("title") or "").strip()
                if not t or t in seen_t:
                    continue
                seen_t.add(t)
                combined.append(n)
            # Keep the scoring evidence visible before secondary headlines.
            x["news"] = [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in combined[:4]]
            fresh_hits = [n for n in combined if n.get("isFresh")]
            if fresh_hits:
                top_f = fresh_hits[0]
                x["why"].insert(1, f"🆕 최근 속보({top_f['date']}): {top_f['title']}")
        risk = any(RISK.search(n["title"]) for n in rt_list)
        if risk:
            x["score"] = max(10, x["score"] - 20)
        if risk or overhang_hits or not rt_list or evidence(rt_list,POS_RULES,NEG_RULES)[2] or x["score"] < (55 if x["capType"]=="중소형주" else 60):
            blocked[code] = "악재 또는 최신 종목뉴스 미확인"
            continue
        x["chase"] = evaluate_chase_verdict(x["px"], x["dayChg"], x["tradingVal"], x["posTags"], x["score"], flow_map[code])
    scored = [x for x in scored if "chase" in x]


    scored.sort(key=lambda x: (x["score"], x["tradingVal"]), reverse=True)

    # 3) 전략별 자동 배치 (기사·선물·만기 100% + 거래대금 300억/500억 실수급 필터 적용)
    swing = [x for x in scored if any(t in x["posTags"] for t in ("목표가 상향", "실적 성장", "수주·계약", "증권사 매수", "주주환원"))][:8] or scored[:6]
    pullback = sorted(
        [x for x in scored if 0.0 <= x["dayChg"] <= 4.0 and x.get("prevDayChg", 0) < 10.0 and x["tradingVal"] >= 300 and x["score"] >= 60],
        key=lambda x: x["score"] + min(20, x["tradingVal"] / 100.0),
        reverse=True,
    )
    close_bet = sorted(
        [x for x in scored if 1.5 <= x["dayChg"] <= 6.5 and x["tradingVal"] >= 500 and x["score"] >= 60 and ev_cal["eventScale"] > 0.75 and x["chase"]["level"]!="no"],
        key=lambda x: x["score"] + min(25, x["tradingVal"] / 100.0),
        reverse=True,
    )
    open_bet = [x for x in scored if 0.0 <= x["dayChg"] <= 5.0 and x.get("prevDayChg", 0) < 10.0 and x["tradingVal"] >= 300][:6]
    nxt = []  # 거래 대상 원본 목록이 연결된 경우에만 별도 제공
    small_mid = [x for x in scored if x.get("capType") == "중소형주"][:15]

    us_section, merged_us_news = build_us_section(now_kst, daily_cache.get("us_news", []), live_run)
    save_daily_cache({"date": today_str, "kr_news": news_list, "us_news": merged_us_news, "snapshots": snapshots})
    watchlist_section = build_watchlist_section(universe, news_list, us_section)
    for w in watchlist_section:
        if not w["isUs"] and not any(u["code"]==w["code"] and recent(u.get("ts"),now_kst,1200) for u in universe):
            w["px"]=0
    leading_sectors = build_leading_sectors([u for u in universe if recent(u.get("ts"),now_kst,1200) and not FUND.search(u["name"])], news_list, min_tv=min_tv_sector) if ready else []
    exposed = {x["code"]:x for x in scored if x["chase"]["level"] in ("ok","normal")}
    stats = track(now_kst,universe,exposed.values())
    if not ready:
        regime.update(title="장외 또는 필수 자료 미확인", badge="국장 판정 보류",riskScale=0,maxSlots=0)
    if not merged_us_news or not fresh_us_available(us_section, datetime.datetime.now(KST) if live_run else now_kst):
        us_section = None
    kr_prices = {u["code"]: {"name": u["name"], "px": u["px"], "dayChg": u["dayChg"], "market": u["market"], "capType": u["capType"] if not FUND.search(u["name"]) else "펀드", "quoteTs": u["ts"], "tv": int(u["tradingVal"]//1e8)} for u in universe if recent(u.get("ts"), now_kst, 1200)}

    payload = {
        "schema": 2, "engineVersion": "2.8","intraday":pairs,"flowLinks":links, "research":research, "session":session, "reasons": reasons, "asOf": now_kst.timestamp(), "krReady": ready, "macroOk": macro_ok,
        "performance": stats, "blocked": blocked, "diagnostics": {**diagnostics,**blocked},
        "confirmed": scored, "evaluated":len(eval_cands), "closeAllowed": ev_cal["eventScale"]>0.75,
        "updatedAt": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "us": us_section,
        "watchlist": watchlist_section,
        "sectors": leading_sectors,
        "krPrices": kr_prices,
        "scannedTotal": len(universe),
        "newsCount": len(news_list), "directChecked": len(direct), "analyzedDetail": len(candidates),
        "regime": regime,
        "macro": {"futKospi": fut_ks, "futNasdaq": fut_nq, "fxKrw": fx_krw},
        "swing": swing,
        "pullback": pullback,
        "closeBet": close_bet,
        "openBet": open_bet,
        "nxt": nxt,
        "smallMid": small_mid,
        "rankedTable": [{"code": x["code"], "name": x["name"], "market": x["market"], "px": x["px"], "dayChg": x["dayChg"], "score": x["score"]} for x in scored[:40]],
        "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in news_list[:80]],
    }

    save_json("data.json", payload)
    print(" / ".join(reasons) or "필수 시장 자료 확인")
    print(f"국장 {len(universe)}개 / 뉴스 {len(news_list)}건 / 후보 {len(scored)}개 / 자료 유효 {ready}")


if __name__ == "__main__":
    main()
