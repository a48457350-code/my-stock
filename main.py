#!/usr/bin/env python3
"""
차트 0% — 오로지 실시간 기사·증권사 리포트·수주공시·선물·환율·옵션만기일 기반 추천 엔진
"""
import concurrent.futures
import datetime
import email.utils
import json
import os
import re
import html
import urllib.parse
import xml.etree.ElementTree as ET
import requests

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

FUND_RE = re.compile(r"^(?:KODEX|TIGER|RISE|PLUS|SOL|ACE|HANARO|TIME|KIWOOM|1Q|WON|KoAct|FOCUS|HK|BNK|UNICORN|VITA|TREX|ITFOLIO|DAISHIN|TRUSTON)\s|ETF|ETN", re.I)
RISK_RE = re.compile(r"해지|취소|철회|파기|무산|불발|유상증자|전환사채|(?<![A-Za-z])(?:CB|BW)(?![A-Za-z])|오버행|적자\s*전환|거래정지(?!\s*(?:지정\s*)?해제)|횡령|승인\s*거절|임상\s*실패", re.I)
RISK_CANCEL_RE = re.compile(
    r"(?:거래\s*정지|관리\s*종목|투자\s*(?:경고|위험)|단기\s*과열)\s*(?:지정\s*)?해제"
    r"|(?:유상\s*증자|전환\s*사채|신주\s*인수권부\s*사채|물적\s*분할|감자)\s*(?:결정\s*)?철회"
    r"|소송\s*승소|과징금\s*취소",
    re.I,
)
DENIAL_RE = re.compile(r"사실\s*무근|사실이\s*아니|부인|결정된\s*바\s*없|허위\s*사실|무혐의", re.I)
UNCERTAIN_RE = re.compile(r"가능성|기대감|검토|추진|협의|추정|의혹|소문|미정|앞두고", re.I)
REALTIME_RISK_RE = re.compile(
    r"유상증자|전환사채|(?<![A-Za-z])(?:CB|BW)(?![A-Za-z])|오버행|급락|폭락|악재|(?:영업|당기순)?적자(?!\s*(?:탈출|축소|벗어나))",
    re.I,
)
OVERHANG_RE = re.compile(
    r"유상\s*증자|전환\s*사채|영구\s*전환\s*사채|신주\s*인수권|관리\s*종목|오버행|자사주\s*처분|(?<![A-Za-z])(?:CB|BW)(?![A-Za-z])",
    re.I,
)
KR_BUY_COST = 0.00015
KR_SELL_COST = 0.00215
KR_ROUND_TRIP_COST = KR_BUY_COST + KR_SELL_COST
US_BUY_COST = 0.0005
US_SELL_COST = 0.0005
FX_EMERGENCY_LEVEL = 1500.0
FX_DAILY_SPIKE_PCT = 0.8

SHORT_KR_AFFILIATES = {
    "LG": re.compile(r"^(?:전자|에너지\s*솔루션|화학|이노텍|생활건강|디스플레이|유플러스|헬로비전|CNS\b)", re.I),
    "SK": re.compile(r"^(?:하이닉스|이노베이션|텔레콤|스퀘어|바이오|가스|네트웍스|케미칼|리츠|디스커버리|C\s*&\s*C)", re.I),
    "KT": re.compile(r"^(?:&\s*G\b|스카이라이프|클라우드|알파|텔레캅|is\b|cs\b)", re.I),
}
KR_INTRADAY_CUM_SHARE = [
    (9 * 60 + 30, 0.22),
    (10 * 60 + 30, 0.42),
    (12 * 60, 0.59),
    (14 * 60, 0.75),
    (15 * 60, 0.87),
    (15 * 60 + 30, 1.00),
]

def clean_news_text(text):
    t = html.unescape(str(text or ""))
    t = re.sub(r"<[^>]*>", " ", t)
    return re.sub(r"\s+", " ", t).strip()

def round_kr_tick(price, mode="floor"):
    px = float(price or 0.0)
    if px <= 0:
        return 0
    if px < 2000: step = 1
    elif px < 5000: step = 5
    elif px < 20000: step = 10
    elif px < 50000: step = 50
    elif px < 200000: step = 100
    elif px < 500000: step = 500
    else: step = 1000
    q = px / step
    if mode == "ceil": ticks = int(-(-q // 1))
    elif mode == "round": ticks = int(q + 0.5)
    else: ticks = int(q // 1)
    return max(step, ticks * step)

def build_kr_price_plan(px, day_chg):
    px = float(px or 0.0)
    if px <= 0: return None
    buy_low = round_kr_tick(px * (0.95 if day_chg >= 7.0 else 0.985), "floor")
    buy_high = round_kr_tick(px * (0.975 if day_chg >= 7.0 else 1.005), "floor")
    entry_ref = buy_high if buy_high > 0 else px
    tp1 = round_kr_tick(entry_ref * 1.06, "floor")
    tp2 = round_kr_tick(entry_ref * 1.12, "floor")
    sl = round_kr_tick(entry_ref * 0.972, "floor")
    outlay = entry_ref * (1.0 + KR_BUY_COST)
    net_reward = tp1 * (1.0 - KR_SELL_COST) - outlay
    net_risk = outlay - sl * (1.0 - KR_SELL_COST)
    return {
        "buyLow": buy_low, "buyHigh": buy_high, "tp1": tp1, "tp2": tp2, "sl": sl,
        "netRR": round(net_reward / net_risk, 2) if net_risk > 0 else 0.0,
        "netTp1Pct": round(net_reward / outlay * 100.0, 2) if outlay > 0 else 0.0,
    }

def build_us_price_plan(px, day_chg):
    px = float(px or 0.0)
    if px <= 0: return None
    buy_low = round(px * (0.94 if day_chg >= 7.0 else 0.98), 2)
    buy_high = round(px * (0.97 if day_chg >= 7.0 else 1.005), 2)
    entry_ref = buy_high if buy_high > 0 else px
    tp1 = round(entry_ref * 1.08, 2)
    tp2 = round(entry_ref * 1.14, 2)
    sl = round(entry_ref * 0.955, 2)
    outlay = entry_ref * (1.0 + US_BUY_COST)
    net_reward = tp1 * (1.0 - US_SELL_COST) - outlay
    net_risk = outlay - sl * (1.0 - US_SELL_COST)
    return {
        "buyLow": buy_low, "buyHigh": buy_high, "tp1": tp1, "tp2": tp2, "sl": sl,
        "netRR": round(net_reward / net_risk, 2) if net_risk > 0 else 0.0,
        "netTp1Pct": round(net_reward / outlay * 100.0, 2) if outlay > 0 else 0.0,
    }

def kr_subject(name, title):
    norm_name = html.unescape(str(name or "")).strip()
    norm_title = clean_news_text(title)
    if not norm_name or not norm_title:
        return False
    if norm_name.upper() in SHORT_KR_AFFILIATES:
        aff_re = SHORT_KR_AFFILIATES[norm_name.upper()]
        for m in re.finditer(r"(?<![A-Za-z0-9&])" + re.escape(norm_name) + r"(?![A-Za-z0-9&])", norm_title, re.I):
            tail = norm_title[m.end():].lstrip()
            if tail.startswith("&") or aff_re.match(tail):
                continue
            return True
        return False
    if norm_name not in norm_title:
        return False
    if norm_name.endswith("증권") and (
        re.search(re.escape(norm_name) + r"\s*[\"\'\u201c\u2018]", norm_title)
        or re.search(r"[-\u2013\u2014]\s*" + re.escape(norm_name) + r"\s*$", norm_title)
    ):
        return False
    return bool(re.search(r"(?<![가-힣a-zA-Z0-9&])" + re.escape(norm_name) + r"(?:은|는|이|가|의|도|를|을|에|와|과|에서|으로|로)?(?![가-힣a-zA-Z0-9&])", norm_title))

def us_subject(aliases, title):
    norm_title = clean_news_text(title)
    for al in aliases:
        flags = 0 if (al.isascii() and len(al) <= 5) else re.I
        for m in re.finditer(r"(?<!\w)" + re.escape(al) + r"(?!\w)", norm_title, flags):
            if re.search(r"\b(?:by|at|from)\s+$", norm_title[:m.start()], re.I) and re.search(r"target|upgrade|downgrade|rating", norm_title, re.I):
                continue
            if re.match(r"\s+(?:raises|cuts|upgrades|downgrades|initiates)\b", norm_title[m.end():], re.I):
                continue
            return True
    return False

def to_num(v):
    try:
        return float(str(v or "0").replace(",", "").strip())
    except Exception:
        return 0.0


def fetch_json(url, timeout=10):
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.ok:
            return r.json()
    except Exception:
        pass
    return None


US_OFFERING_RE = re.compile(
    r"public offering|direct offering|secondary offering|registered direct|shelf offering|dilution|reverse stock split|reverse split|at-the-market|ATM offering|convertible notes|유상증자|주식\s*희석|액면병합|오퍼링",
    re.IGNORECASE,
)


def fetch_yahoo_change(sym):
    url = f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5d&interval=1d"
    j = fetch_json(url)
    try:
        res0 = j["chart"]["result"][0]
        m = res0["meta"]
        px = float(m.get("regularMarketPrice") or 0)
        pct = m.get("regularMarketChangePercent")
        if pct is None and px > 0 and m.get("chartPreviousClose"):
            pct = (px / float(m["chartPreviousClose"]) - 1.0) * 100.0

        q0 = (res0.get("indicators", {}).get("quote") or [{}])[0]
        closes = [float(c) for c in (q0.get("close") or []) if c is not None and float(c) > 0]
        vols = [float(v) for v in (q0.get("volume") or []) if v is not None and float(v) > 0]

        prev_chg = 0.0
        if len(closes) >= 3 and closes[-3] > 0:
            prev_chg = round((closes[-2] / closes[-3] - 1.0) * 100.0, 2)
        chg3d = 0.0
        if len(closes) >= 2 and closes[0] > 0:
            base_c = closes[-4] if len(closes) >= 4 else closes[0]
            if base_c > 0:
                chg3d = round(((px if px > 0 else closes[-1]) / base_c - 1.0) * 100.0, 2)

        vol_cur = float(m.get("regularMarketVolume") or (vols[-1] if vols else 0) or 0)
        prev_vols = vols[:-1] if len(vols) >= 2 else vols
        avg_vol = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0.0
        vol_ratio = round(vol_cur / avg_vol * 100.0, 1) if (avg_vol > 0 and vol_cur > 0) else 0.0
        tv_m = round(vol_cur * px / 1e6, 2) if (vol_cur > 0 and px > 0) else 0.0

        hi52 = float(m.get("fiftyTwoWeekHigh") or 0)
        lo52 = float(m.get("fiftyTwoWeekLow") or 0)
        pos52 = round((px - lo52) / (hi52 - lo52) * 100.0, 1) if (hi52 > lo52 > 0 and px > 0) else None

        return {
            "px": round(px, 2),
            "pct": round(float(pct or 0), 2),
            "prevChg": prev_chg,
            "chg3d": chg3d,
            "volRatio": vol_ratio,
            "tradingValM": tv_m,
            "pos52": pos52,
        }
    except Exception:
        return {"px": 0.0, "pct": 0.0, "prevChg": 0.0, "chg3d": 0.0, "volRatio": 0.0, "tradingValM": 0.0, "pos52": None}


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


def fetch_stock_realtime_news(code, name, now_kst):
    """추천 종목 전용 최신 기사(네이버 종목뉴스 + Google News 24h) 및 최근 14일 유증/CB 오버행 이력 조회."""
    out = []
    overhang_hits = []
    seen_t = set()
    checked = False
    cutoff_ts = (now_kst - datetime.timedelta(days=14)).timestamp()
    try:
        nj = fetch_json(f"https://m.stock.naver.com/api/news/stock/{code}?pageSize=10&page=1", timeout=5)
        if isinstance(nj, list):
            checked = True
            for grp in nj:
                for it in (grp.get("items") or []):
                    title = clean_news_text(it.get("title") or "")
                    if not title or title in seen_t:
                        continue
                    if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                        continue
                    oid = str(it.get("officeId") or "")
                    aid = str(it.get("articleId") or "")
                    link = f"https://n.news.naver.com/mnews/article/{oid}/{aid}" if (oid and aid) else "#"
                    dt_raw = str(it.get("datetime") or "")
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
                    if (
                        OVERHANG_RE.search(title)
                        and not RISK_CANCEL_RE.search(title)
                        and not DENIAL_RE.search(title)
                        and (pub_ts == 0.0 or pub_ts >= cutoff_ts)
                    ):
                        overhang_hits.append(title)
                    seen_t.add(title)
                    out.append({"src": "🆕네이버속보" if is_fresh else "네이버종목", "title": title, "url": link, "date": pub_lbl, "pubTs": pub_ts, "isFresh": is_fresh})
    except Exception:
        pass
    try:
        q_str = f'"{name}" (주가 OR 특징주 OR 수주 OR 공시 OR 실적 OR 리포트 OR 전환사채 OR 유상증자) when:1d'
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q_str) + "&hl=ko&gl=KR&ceid=KR:ko"
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.ok:
            checked = True
            root = ET.fromstring(r.content)
            for it in root.findall(".//item")[:5]:
                title = re.sub(r"\s+-\s+[^-]+$", "", clean_news_text(it.findtext("title") or "")).strip()
                link = (it.findtext("link") or "#").strip()
                raw_pub = (it.findtext("pubDate") or "").strip()
                if not title or not kr_subject(name, title) or title in seen_t:
                    continue
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                pub_lbl, pub_ts, is_fresh = parse_pub_kst(raw_pub, now_kst)
                if (
                    OVERHANG_RE.search(title)
                    and not RISK_CANCEL_RE.search(title)
                    and not DENIAL_RE.search(title)
                    and (pub_ts == 0.0 or pub_ts >= cutoff_ts)
                ):
                    overhang_hits.append(title)
                seen_t.add(title)
                out.append({"src": "🆕실시간" if is_fresh else "종목뉴스", "title": title, "url": link, "date": pub_lbl, "pubTs": pub_ts, "isFresh": is_fresh})
    except Exception:
        pass
    out.sort(key=lambda item: float(item.get("pubTs") or 0.0), reverse=True)
    return {"news": out[:6], "overhang": overhang_hits[:2], "checked": checked}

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


def fetch_stock_realtime_news(code, name, now_kst):
    """추천 종목 전용 최신 기사(네이버 종목뉴스 + Google News 24h) 및 최근 유증/CB 오버행 이력 조회."""
    out = []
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
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                if re.search(r"유상증자|전환사채|영구전환사채|신주인수권|관리종목|오버행|자사주\s*처분", title):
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
        r = requests.get(url, headers=HEADERS, timeout=5)
        if r.ok:
            root = ET.fromstring(r.content)
            for it in root.findall(".//item")[:5]:
                raw_t = (it.findtext("title") or "").strip()
                title = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                link = (it.findtext("link") or "#").strip()
                raw_pub = (it.findtext("pubDate") or "").strip()
                if not title or name not in title or title in seen_t:
                    continue
                if re.search(r"장중수급포착|로보뉴스|체결강도\s*강세", title):
                    continue
                if re.search(r"유상증자|전환사채|영구전환사채|신주인수권|관리종목|오버행|자사주\s*처분", title):
                    overhang_hits.append(title)
                pub_lbl, pub_ts, is_fresh = parse_pub_kst(raw_pub, now_kst)
                seen_t.add(title)
                out.append({
                    "src": "🆕실시간" if is_fresh else "종목뉴스",
                    "title": title,
                    "url": link,
                    "date": pub_lbl,
                    "pubTs": pub_ts,
                    "isFresh": is_fresh,
                })
    except Exception:
        pass
    out.sort(key=lambda item: float(item.get("pubTs") or 0.0), reverse=True)
    return {"news": out[:6], "overhang": overhang_hits[:2]}


def load_daily_cache(today_str):
    pick_history = {}
    if os.path.exists("data.json"):
        try:
            prev_data = json.load(open("data.json", encoding="utf-8"))
            if isinstance(prev_data.get("pickHistory"), dict):
                pick_history.update(prev_data["pickHistory"])
        except Exception:
            pass
    if os.path.exists(CACHE_FILE):
        try:
            data = json.load(open(CACHE_FILE, encoding="utf-8"))
            if isinstance(data.get("pickHistory"), dict):
                pick_history.update(data["pickHistory"])
            if data.get("date") == today_str:
                data.setdefault("snapshots", {})
                data["pickHistory"] = pick_history
                return data
        except Exception:
            pass
    return {"date": today_str, "kr_news": [], "us_news": [], "snapshots": {}, "pickHistory": pick_history}


def merge_news_cache(existing, fresh, limit=250):
    seen = set()
    merged = []
    # 새 기사 우선 + 당일 기존 누적 기사 유지 (오전 리포트 증발 방지!)
    for it in (fresh + existing):
        t = (it.get("title") or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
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


def fetch_all_news(now_kst=None):
    feeds = [
        ("한국경제", "https://www.hankyung.com/feed/finance"),
        ("매일경제", "https://www.mk.co.kr/rss/50200011/"),
        ("이데일리", "https://www.edaily.co.kr/rss/rss_stock.xml"),
        ("구글·리포트", "https://news.google.com/rss/search?q=" + urllib.parse.quote("목표주가 상향 OR 모닝 리포트 증권 when:2d") + "&hl=ko&gl=KR&ceid=KR:ko"),
        ("구글·수급", "https://news.google.com/rss/search?q=" + urllib.parse.quote("코스닥 특징주 OR 공급계약 OR 중소형주 목표가 상향 OR 외국인 순매수 when:2d") + "&hl=ko&gl=KR&ceid=KR:ko"),
    ]
    items, seen = [], set()
    for src, url in feeds:
        try:
            r = requests.get(url, headers=HEADERS, timeout=8)
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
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
    # 코스피 시총 1~100위·코스닥 1~30위 = 대형주 / 나머지 코스피 101~400위 + 코스닥 31~600위 + 실시간 상승/거래량 상위 = 중소형주 800개+ 스캔!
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
    for market, large_cutoff, url in urls:
        j = fetch_json(url)
        for idx, st in enumerate((j or {}).get("stocks", [])):
            code = str(st.get("itemCode") or "").strip()
            name = str(st.get("stockName") or "").strip()
            if not re.fullmatch(r"[0-9A-Z]{6}", code) or code in seen:
                continue
            if re.search(r"(우$|우B$|스팩|SPAC|ETF|ETN|리츠)", name) or FUND_RE.search(name):
                continue
            px = to_num(st.get("closePrice"))
            if px <= 0:
                continue
            cap_type = "대형주" if idx < large_cutoff else "중소형주"
            seen.add(code)
            out.append({
                "code": code, "name": name, "market": market, "capType": cap_type, "px": px,
                "dayChg": round(to_num(st.get("fluctuationsRatio")), 2),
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

US_NEG_CONTEXT_RE = re.compile(
    r"\b(?:loses?|lost|cancels?|canceled|cancelled|terminates?|scraps?|halts?|delays?|denied|rejected|misses?|cuts?|lowers?)\b",
    re.I,
)
US_POS_RULES = [
    (r"price target (?:raised|hiked|lifted|boosted)|raises (?:price )?target|PT raised|목표가\s*상향|목표주가\s*상향", 32, "월가 목표가 상향"),
    (r"upgrade[sd]? to (?:buy|outperform|overweight)|top pick|strong buy|initiates.*buy|투자의견\s*상향|최선호주|매수\s*의견", 24, "월가 매수·상향"),
    (r"earnings beat|beats? (?:estimates|expectations|q[1-4])|raises? guidance|record revenue|어닝\s*서프라이즈|실적\s*호조|최대\s*실적", 25, "실적 서프라이즈"),
    (r"\b(?:buyback|ai demand|ai chip|data center)\b|수주|공급계약|자사주", 20, "AI·수주·환원"),
]
US_SM_POS_RULES = US_POS_RULES + [
    (r"\b(?:FDA|approval|launch|awarded|order|expansion|breakthrough)\b|특허|승인|임상|출시", 20, "신규계약·기술호재"),
    (r"\b(?:surges?|rallies|soars?|jumps?|breakout)\b|급등|강세|특징주|폭등", 14, "미장 급등·주목"),
]
US_NEG_RULES = [
    (r"\b(?:downgrade[sd]?|underweight|sell rating)\b|cut[s]? (?:\w+\s+){0,2}price target|목표가\s*하향|투자의견\s*하향", -25, "월가 하향 주의"),
    (r"\b(?:earnings miss|misses? (?:earnings|estimates|expectations|revenue|sales|eps|forecasts?|targets?)|cuts? (?:\w+\s+){0,2}guidance|lowers? (?:\w+\s+){0,2}guidance|lawsuit|probe|recall|tariff hit)\b|어닝\s*쇼크|실적\s*부진|급락|폭락", -28, "악재·변동성 주의"),
]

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
    for src, url in feeds:
        try:
            r = requests.get(url, headers=HEADERS, timeout=8)
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
            for it in root.findall(".//item")[:30]:
                title = re.sub(r"\s+-\s+[^-]+$", "", clean_news_text(it.findtext("title") or "")).strip()
                link = (it.findtext("link") or "#").strip()
                raw_pub = (it.findtext("pubDate") or "").strip()
                pub, pub_ts, is_fresh = parse_pub_kst(raw_pub, datetime.datetime.now(KST))
                if not title or title in seen:
                    continue
                seen.add(title)
                has_neg_ctx = bool(US_NEG_CONTEXT_RE.search(title))
                pos_s = 0 if has_neg_ctx else sum(pts for pat, pts, _ in US_POS_RULES if re.search(pat, title, re.IGNORECASE))
                neg_s = sum(pts for pat, pts, _ in US_NEG_RULES if re.search(pat, title, re.IGNORECASE))
                items.append({
                    "src": src, "title": title, "url": link, "date": pub,
                    "pubTs": pub_ts, "isFresh": is_fresh,
                    "pos": pos_s, "neg": neg_s, "net": pos_s + neg_s
                })
        except Exception:
            continue
    return items


def build_us_section(now_kst, cached_us_news=None):
    sp500 = fetch_yahoo_change("^GSPC")
    nasdaq = fetch_yahoo_change("^IXIC")
    sox = fetch_yahoo_change("^SOX")
    vix = fetch_yahoo_change("^VIX")
    fresh_us_news = fetch_us_news()
    us_news = merge_news_cache(cached_us_news or [], fresh_us_news, limit=250)

    pos_cnt = sum(1 for n in us_news if n["net"] > 0)
    neg_cnt = sum(1 for n in us_news if n["net"] < 0)
    news_pts = max(15, min(90, 50 + (pos_cnt - neg_cnt) * 3))
    idx_avg = sp500["pct"] * 0.35 + nasdaq["pct"] * 0.40 + sox["pct"] * 0.25
    vix_pen = -15 if vix["px"] >= 25 else (-7 if vix["px"] >= 20 else 5)
    idx_pts = max(10, min(95, round(55 + idx_avg * 18 + vix_pen)))
    us_score = max(10, min(95, round(idx_pts * 0.6 + news_pts * 0.4)))

    if us_score >= 66:
        u_type, u_badge = "bull", "🟢 미장 지수·뉴스 강세"
        u_title = "월가 상향·실적주 적극 분할 매수"
    elif us_score >= 42:
        u_type, u_badge = "neutral", "🟡 미장 혼조 · 선별 대응"
        u_title = "목표가 상향·덜 오른 실적주만 50% 분할"
    else:
        u_type, u_badge = "bear", "🔴 미장 약세/변동성 경계"
        u_title = "추격 금지 · VIX 진정 및 현금 방어 우선"

    scored_us = []
    for ticker, kr_name, aliases, sector in US_UNIVERSE:
        is_sm_us = ticker in US_SMALL_MID_TICKERS
        matched = [n for n in us_news if us_subject(aliases, n["title"])]
        if not matched:
            continue

        pts = 44
        pos_tags, neg_tags = [], []
        rules_u = US_SM_POS_RULES if is_sm_us else US_POS_RULES
        for n in matched:
            for pat, p, tg in rules_u:
                if re.search(pat, n["title"], re.IGNORECASE):
                    pts += p
                    if tg not in pos_tags:
                        pos_tags.append(tg)
            for pat, p, tg in US_NEG_RULES:
                if re.search(pat, n["title"], re.IGNORECASE):
                    pts += p
                    if tg not in neg_tags:
                        neg_tags.append(tg)
            pts += 5

        if is_sm_us:
            if not pos_tags and pts >= 49:
                pos_tags.append("미장 중소형 뉴스 포착")
                pts = max(pts, 60)
            if pts < 56:
                continue
        else:
            if not pos_tags or pts < 62:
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

    # 중소형주 뉴스 매칭이 8개 미만이면 인기 서학개미 저가·중소형주 실시간 시세로 자동 보강!
    sm_codes = {x["code"] for x in us_sm_cands}
    fallback_sm_tickers = [
        "SOUN", "IONQ", "RGTI", "QBTS", "RKLB", "LUNR", "ASTS", "JOBY", "ACHR",
        "OKLO", "SMR", "NNE", "SOFI", "MARA", "CLSK", "IREN", "HIMS", "SERV", "TEM", "NU", "GRAB", "AAOI"
    ]
    us_meta_map = {t: (nm, sec) for t, nm, _, sec in US_UNIVERSE}
    extra_check = [t for t in fallback_sm_tickers if t not in sm_codes] if len(us_sm_cands) < 8 else []

    eval_us = us_large_cands + us_sm_cands
    quote_targets = list({x["code"] for x in eval_us} | set(extra_check))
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

    for tk in extra_check:
        q = us_quotes.get(tk) or {"px": 0.0, "pct": 0.0}
        if q["px"] > 0 and 1.5 <= q["pct"] <= 25.0:
            nm, sec = us_meta_map.get(tk, (tk, "미장 중소형"))
            eval_us.append({
                "code": tk,
                "name": nm,
                "sector": sec,
                "capType": "중소형주",
                "posTags": ["미장 중소형 강세 포착"],
                "negTags": [],
                "matched": [],
                "score": min(85, round(62 + q["pct"] * 1.5)),
            })

    final_us = []
    for item in eval_us:
        q = us_quotes.get(item["code"]) or {"px": 0.0, "pct": 0.0}
        px = q["px"]
        chg = q["pct"]
        # 주가 $60 이하 소액 매수 가능 종목은 중소형주/저가주 태그 보강
        cap_type = "중소형주" if (item["capType"] == "중소형주" or (0 < px <= 60)) else "대형주"
        price_plan_u = build_us_price_plan(px, chg)
        sl_px = price_plan_u["sl"] if price_plan_u else 0
        tp_px = price_plan_u["tp1"] if price_plan_u else 0
        matched = item["matched"]
        pos_tags = item["posTags"]
        neg_tags = item["negTags"]
        prev_chg_u = float(q.get("prevChg") or 0.0)
        chg3d_u = float(q.get("chg3d") or 0.0)
        vol_ratio_u = float(q.get("volRatio") or 0.0)
        tv_m_u = float(q.get("tradingValM") or 0.0)
        pos52_u = q.get("pos52")

        sc_u = int(item["score"])
        offering_hits = [n["title"] for n in matched if US_OFFERING_RE.search(n["title"])]
        us_checks = []
        if offering_hits:
            sc_u = max(10, sc_u - 18)
            us_checks.append({"ok": False, "text": "🚨 오퍼링·희석 주의"})
        elif matched:
            us_checks.append({"ok": True, "text": "✅ 오퍼링 없음"})
        else:
            us_checks.append({"ok": None, "text": "⚪ 오퍼링 미확인"})

        if chg >= 7.0 or prev_chg_u >= 10.0 or chg3d_u >= 15.0:
            if chg >= 12.0 or prev_chg_u >= 12.0:
                sc_u = max(10, sc_u - 12)
            us_checks.append({"ok": False, "text": f"⚠️ 급등피로 (당일 {chg:+.1f}%/3일 {chg3d_u:+.1f}%)"})
        else:
            us_checks.append({"ok": True, "text": "✅ 급등피로 없음"})

        if tv_m_u >= 1000.0:
            us_checks.append({"ok": True, "text": f"✅ 거래대금 ${tv_m_u/1000.0:.1f}B"})
        elif tv_m_u >= 20.0:
            us_checks.append({"ok": True, "text": f"✅ 거래대금 ${tv_m_u:,.0f}M"})
        elif tv_m_u > 0:
            us_checks.append({"ok": False, "text": f"⚠️ 거래대금 얇음 (${tv_m_u:.1f}M)"})

        if vol_ratio_u >= 180.0:
            sc_u = min(99, sc_u + 6)
            us_checks.append({"ok": True, "text": f"✅ 거래량 폭증 ({vol_ratio_u:.0f}%)"})
        elif vol_ratio_u >= 110.0:
            us_checks.append({"ok": True, "text": f"✅ 거래량 활발 ({vol_ratio_u:.0f}%)"})
        elif 0 < vol_ratio_u < 65.0:
            us_checks.append({"ok": False, "text": f"⚠️ 거래량 저조 ({vol_ratio_u:.0f}%)"})

        if pos52_u is not None:
            if pos52_u >= 90.0:
                us_checks.append({"ok": True, "text": f"🔥 52주 신고가권 ({pos52_u:.0f}%)"})
            elif pos52_u <= 30.0:
                us_checks.append({"ok": True, "text": f"💎 52주 바닥권 ({pos52_u:.0f}%)"})

        headline_u = matched[0]["title"] if matched else f"미국 인기 중소형주 실시간 강세 포착 (${px:.2f} · {chg:+.2f}%)"
        why = [
            f"미국 실시간 기사 {len(matched)}건 포착: {', '.join(pos_tags[:3]) if pos_tags else '월가 주목'}",
            f"핵심 근거: {headline_u}",
            f"미국 지수 반영: S&P500 {sp500['pct']:+.2f}% · 나스닥 {nasdaq['pct']:+.2f}% · 필라반도체 {sox['pct']:+.2f}%",
        ]
        if offering_hits:
            why.insert(0, f"🚨 유증·오퍼링·희석 주의: {offering_hits[0]}")
        if neg_tags:
            why.append(f"⚠️ 주의 키워드 동반({', '.join(neg_tags[:2])}) — 눌림 분할 필수")
        final_us.append({
            "code": item["code"],
            "name": item["name"],
            "sector": item["sector"],
            "capType": cap_type,
            "px": px,
            "dayChg": chg,
            "prevChg": prev_chg_u,
            "chg3d": chg3d_u,
            "volRatio": vol_ratio_u,
            "tradingValM": tv_m_u,
            "pos52": pos52_u,
            "safetyChecks": us_checks,
            "slPx": sl_px,
            "tpPx": tp_px,
            "pricePlan": price_plan_u,
            "posTags": pos_tags,
            "why": why,
            "score": sc_u,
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
            "desc": f"미국 대형+중소형 {len(US_UNIVERSE)}종목과 실시간 월가 기사 {len(us_news)}건(호재 {pos_cnt} · 주의 {neg_cnt}), S&P500·나스닥·필라델피아 반도체·VIX를 종합 분석한 결과입니다.",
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
        trends = j.get("dealTrendInfos") or []
        if trends:
            t0 = trends[0]
            f_net = int(to_num(t0.get("foreignerPureBuyQuant")))
            i_net = int(to_num(t0.get("organPureBuyQuant")))
            info["foreignNet"] = f_net
            info["instNet"] = i_net
            if f_net > 0 and i_net > 0:
                info["flowLabel"] = "외인·기관 쌍끌이"
            elif f_net > 0:
                info["flowLabel"] = "외국인 순매수"
            elif i_net > 0:
                info["flowLabel"] = "기관 순매수"
            elif f_net < 0 and i_net < 0:
                info["flowLabel"] = "외인·기관 동반매도"

            # 장중이면 trends[0]이 전일, 장마감 후 trends[0]이 당일이면 trends[1]이 전일
            t0_date = re.sub(r"\D", "", str(t0.get("bizdate") or ""))
            prev_idx = 1 if (today_ymd and t0_date == today_ymd) else 0
            if len(trends) > prev_idx:
                prev_day = trends[prev_idx]
                prev_vol = to_num(prev_day.get("accumulatedTradingVolume"))
                if today_vol > 0 and prev_vol > 0:
                    raw_ratio = (today_vol / prev_vol) * 100.0
                    info["volRawRatio"] = round(raw_ratio)
                    now_hm = datetime.datetime.now(KST).hour * 60 + datetime.datetime.now(KST).minute
                    share = next((s for end_hm, s in KR_INTRADAY_CUM_SHARE if now_hm <= end_hm), 1.0)
                    if 9 * 60 + 5 <= now_hm < 15 * 60 + 30:
                        info["volRatio"] = round(raw_ratio / max(0.15, share))
                        info["volMethod"] = "intraday_pace"
                    else:
                        info["volRatio"] = round(raw_ratio)
                        info["volMethod"] = "full_day"
                if len(trends) > prev_idx + 1:
                    p1 = to_num(prev_day.get("closePrice"))
                    p2 = to_num(trends[prev_idx + 1].get("closePrice"))
                    if p1 > 0 and p2 > 0:
                        info["prevDayChg"] = round((p1 / p2 - 1.0) * 100.0, 2)
    except Exception:
        pass
    return info


def evaluate_chase_verdict(px, day_chg, tv_eok, pos_tags, score, flow_info, has_risk_alert=False):
    """호재 강도 + 거래대금 + 고가유지율(윗꼬리) + 외인/기관 매수세로 추격매수 가능 여부 판정."""
    strong_catalyst = any(t in pos_tags for t in ("목표가 상향", "수주·계약", "실적 성장", "증권사 매수", "외인·기관 수급"))
    high = flow_info.get("high") or 0.0
    wick_pct = round(((high - px) / high) * 100.0, 2) if (high > 0 and px > 0 and high >= px) else 0.0
    f_net = flow_info.get("foreignNet", 0)
    i_net = flow_info.get("instNet", 0)
    has_buy_flow = (f_net > 0) or (i_net > 0)
    double_sell = (f_net < 0 and i_net < 0)

    # 기본 판정
    if day_chg < 2.0:
        return {
            "level": "normal",
            "badge": "💎 추격 전 눌림 구간",
            "reason": f"아직 급등 전({day_chg:+.1f}%) · 거래대금 {int(tv_eok)}억" + (f" · {flow_info['flowLabel']}" if flow_info.get("flowLabel") else ""),
            "orderbookTip": "호가창 매수잔량이 받쳐줄 때 지정가 2회 분할 진입"
        }

    prev_chg = flow_info.get("prevDayChg", 0.0)
    low = flow_info.get("low") or 0.0
    wick_range_ratio = ((high - px) / (high - low)) if (high > low > 0 and high >= px) else 0.0
    if has_risk_alert:
        return {"level": "no", "badge": "🔴 추격 금지 (오버행·실시간 악재)", "reason": "유증·CB 오버행 또는 실시간 악재 경보 감지", "orderbookTip": "악재·오버행 해소 전까지 추격 진입 보류"}
    if tv_eok < 300 or wick_pct >= 3.5 or wick_range_ratio > 0.65 or double_sell or day_chg >= 18.0 or prev_chg >= 12.0:
        reasons = []
        if prev_chg >= 12.0:
            reasons.append(f"전일 급등 피로감(전일 {prev_chg:+.1f}% · 차익매물 주의)")
        if tv_eok < 300:
            reasons.append(f"거래대금 부족({int(tv_eok)}억)")
        if wick_pct >= 3.5:
            reasons.append(f"고점 대비 -{wick_pct:.1f}% 윗꼬리(매도세 출회)")
        if double_sell:
            reasons.append("외인·기관 동반 매도")
        if day_chg >= 18.0:
            reasons.append(f"단기 과열(+{day_chg:.1f}%)")
        return {
            "level": "no",
            "badge": "🔴 추격 금지 (설거지·과열 주의)",
            "reason": " · ".join(reasons),
            "orderbookTip": "매도벽 쏟아지거나 윗꼬리 길어지면 절대 추격 금지 · 다음 날 눌림 대기"
        }

    # 추격 가능 조건: 확실한 호재 + 거래대금 500억↑ + 고가권 유지(윗꼬리 2% 이내) + 수급 양호
    if strong_catalyst and tv_eok >= 500 and wick_pct <= 2.0 and day_chg <= 12.0 and (has_buy_flow or score >= 75):
        fl = flow_info.get("flowLabel") or "강한 수급 유입"
        return {
            "level": "ok",
            "badge": "🟢 추격 가능 (강한 매수세·고가유지)",
            "reason": f"실체 호재 + 거래대금 {int(tv_eok)}억 + 고가권 유지(윗꼬리 -{wick_pct:.1f}%) · {fl}",
            "orderbookTip": "MTS 호가창에서 체결강도 120%↑ · 직전 고점 매도벽을 시장가로 뚫어먹을 때만 1차 소액 추격 (-3% 손절)"
        }

    # 조건부 (눌림 후 추격)
    return {
        "level": "wait",
        "badge": "🟡 눌림 후 진입 (조건부 추격)",
        "reason": f"등락 {day_chg:+.1f}% · 거래대금 {int(tv_eok)}억 · 고점대비 -{wick_pct:.1f}%" + (f" · {flow_info['flowLabel']}" if flow_info.get("flowLabel") else ""),
        "orderbookTip": "바로 시장가 추격 대신 1~3% 눌림에서 호가창 매수벽 지지 확인 후 진입"
    }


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

    now_ymd = datetime.datetime.now(KST).strftime("%Y%m%d")
    targets = []
    for sec in top_sectors:
        sec["minTv"] = min_tv
        targets.append(sec["leader"])
        targets.extend(sec["followers"])
    fl_map = {}
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(fetch_kr_flow_and_intraday, t["code"], now_ymd, 0.0): t["code"] for t in targets}
            for fut in concurrent.futures.as_completed(futs):
                cd = futs[fut]
                try: fl_map[cd] = fut.result() or {}
                except Exception: fl_map[cd] = {}
    for sec in top_sectors:
        ld = sec["leader"]
        ld_fl = fl_map.get(ld["code"]) or {}
        ld_high = ld_fl.get("high") or 0.0
        ld["wickPct"] = round(((ld_high - ld["px"]) / ld_high) * 100.0, 2) if (ld_high > 0 and ld_high >= ld["px"]) else 0.0
        ld["flowLabel"] = ld_fl.get("flowLabel", "")
        ld["holdingHigh"] = (ld["wickPct"] <= 2.5)
        for fw in sec["followers"]:
            fw_fl = fl_map.get(fw["code"]) or {}
            fw_high = fw_fl.get("high") or 0.0
            fw["wickPct"] = round(((fw_high - fw["px"]) / fw_high) * 100.0, 2) if (fw_high > 0 and fw_high >= fw["px"]) else 0.0
            fw["flowLabel"] = fw_fl.get("flowLabel", "")
            fw["slPx"] = round_kr_tick(fw["px"] * 0.97, "floor")
            fw["tpPx"] = round_kr_tick(fw["px"] * 1.07, "floor")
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
                px, chg = q["px"], q["pct"]
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,5}", item):
            is_us, code, name = True, item.upper(), item.upper()
            q = fetch_yahoo_change(code)
            px, chg = q["px"], q["pct"]
        elif re.fullmatch(r"[0-9A-Z]{6}", item):
            code = item
            j = fetch_json(f"https://m.stock.naver.com/api/stock/{code}/basic") or {}
            name = str(j.get("stockName") or code)
            px = to_num(j.get("closePrice"))
            chg = round(to_num(j.get("fluctuationsRatio")), 2)

        # 전용 뉴스: 기존 뉴스 매칭 + 종목별 Google News RSS 직접 검색
        w_news, seen_t = [], set()
        for n in news_list:
            if (us_subject([code, name], n["title"]) if is_us else kr_subject(name, n["title"])):
                if n["title"] not in seen_t:
                    seen_t.add(n["title"])
                    w_news.append({"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]})
        try:
            q_str = f"{code} stock when:3d" if is_us else f"{name} 주가 OR 공시 OR 리포트 when:3d"
            hl_part = "&hl=en-US&gl=US&ceid=US:en" if is_us else "&hl=ko&gl=KR&ceid=KR:ko"
            rss_url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q_str) + hl_part
            r = requests.get(rss_url, headers=HEADERS, timeout=7)
            if r.ok:
                root = ET.fromstring(r.content)
                for it in root.findall(".//item")[:5]:
                    raw_t = (it.findtext("title") or "").strip()
                    t = re.sub(r"\s+-\s+[^-]+$", "", raw_t).strip()
                    lnk = (it.findtext("link") or "#").strip()
                    pub = (it.findtext("pubDate") or "")[:16]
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


def main():
    now_kst = datetime.datetime.now(KST)
    ev_cal = check_market_events(now_kst.date())

    ks_basic = fetch_json("https://m.stock.naver.com/api/index/KOSPI/basic") or {}
    kq_basic = fetch_json("https://m.stock.naver.com/api/index/KOSDAQ/basic") or {}
    fut_ks = fetch_yahoo_change("^KS200")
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
    universe = collect_universe_300()

    # 1) 오로지 선물 + 환율 + 뉴스 심리 + 옵션만기일로만 시장 점수(0~100) 산출 (차트 0%)
    pos_news = sum(1 for n in news_list if n["net"] > 0)
    neg_news = sum(1 for n in news_list if n["net"] < 0)
    news_pts = max(10, min(90, 50 + (pos_news - neg_news) * 2))
    fut_avg = fut_ks["pct"] * 0.6 + fut_nq["pct"] * 0.4
    fut_pts = 85 if (fut_avg >= 0.3 and fx_krw["pct"] <= 0.4) else 20 if (fut_avg <= -0.9 or fx_krw["pct"] >= 1.2) else 50
    score = round(fut_pts * 0.6 + news_pts * 0.4)

    if score >= 68:
        r_type, badge = "bull", f"🟢 선물·뉴스 강세 ({ev_cal['krExpiryLabel']})"
        title = "호재·리포트 종목 적극 분할 매수"
    elif score >= 42:
        r_type, badge = "neutral", f"🟡 선물·뉴스 혼조 ({ev_cal['krExpiryLabel']})"
        title = "목표가 상향·수주 확실 종목만 50% 비중"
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
    candidates = []
    for st in universe:
        nm = st["name"]
        if len(nm) < 2:
            continue
        tv_eok = round(st["tradingVal"] / 1e8)
        eff_min_tv = max(15, min_tv_base // 2) if st.get("capType") == "중소형주" else min_tv_base
        if not is_premarket and tv_eok < eff_min_tv:  # 시간대별 거래대금 하한 미달 소외주 제외
            continue
        is_sm = (st.get("capType") == "중소형주")
        matched = [n for n in news_list if kr_subject(nm, n["title"])]
        rules = SM_POS_RULES if is_sm else POS_RULES

        news_pts = 15
        pos_tags, neg_tags = [], []
        for n in matched:
            t_clean = clean_news_text(n["title"])
            is_cancelled = bool(RISK_CANCEL_RE.search(t_clean))
            is_denied = bool(DENIAL_RE.search(t_clean))
            has_risk = bool(RISK_RE.search(t_clean)) and not is_cancelled and not is_denied
            has_uncertain = bool(UNCERTAIN_RE.search(t_clean))
            if not has_risk:
                if not is_denied and not has_uncertain:
                    for pat, p, tg in rules:
                        if re.search(pat, t_clean):
                            news_pts += p
                            if tg not in pos_tags: pos_tags.append(tg)
            else:
                if has_uncertain:
                    news_pts -= 15
                    if "미확정 위험 주의" not in neg_tags: neg_tags.append("미확정 위험 주의")
                else:
                    news_pts -= 30
                    if "계약취소·악재 주의" not in neg_tags: neg_tags.append("계약취소·악재 주의")
            if not is_cancelled and not is_denied:
                neg_hit_pts = 0
                for pat, p, tg in NEG_RULES:
                    if re.search(pat, t_clean):
                        neg_hit_pts = max(neg_hit_pts, abs(p))
                        if tg not in neg_tags: neg_tags.append(tg)
                if neg_hit_pts:
                    news_pts -= (neg_hit_pts // 2 if has_uncertain else neg_hit_pts)
            news_pts += 3
        if is_sm:
            if matched and (pos_tags or news_pts >= 20):
                if not pos_tags:
                    pos_tags.append("중소형 뉴스 포착")
                    news_pts = max(news_pts, 28)
            elif tv_eok >= 150 and 2.0 <= st["dayChg"] <= 15.0:
                pos_tags.append("중소형 수급·강세 포착")
                news_pts = 32
            else:
                continue
        else:
            if not matched or not pos_tags or news_pts < 28:
                continue
        news_pts = min(50, news_pts)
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
    if eval_cands:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            futs = {
                ex.submit(fetch_kr_flow_and_intraday, c["st"]["code"], today_ymd, c["st"].get("vol", 0.0)): c["st"]["code"]
                for c in eval_cands
            }
            for fut in concurrent.futures.as_completed(futs):
                cd = futs[fut]
                try:
                    flow_map[cd] = fut.result() or {}
                except Exception:
                    flow_map[cd] = {}

    scored = []
    for c in eval_cands:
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

        # 실수급·거래대금·고가유지 점수 (중소형주는 100~300억 구간 공정 가점)
        if is_sm:
            tv_pts = 20 if tv_eok >= 300 else 16 if tv_eok >= 150 else 12 if tv_eok >= 70 else 8
        else:
            tv_pts = 20 if tv_eok >= 1000 else 16 if tv_eok >= 500 else 12 if tv_eok >= 300 else 7
        f_net, i_net = fl.get("foreignNet", 0), fl.get("instNet", 0)
        flow_pts = 18 if (f_net > 0 and i_net > 0) else 10 if (f_net > 0 or i_net > 0) else (-14 if (f_net < 0 and i_net < 0) else 4)
        high = fl.get("high") or 0.0
        wick_pct = ((high - px) / high * 100.0) if (high > 0 and px > 0 and high >= px) else 0.0
        struct_pts = 8 if (wick_pct <= 2.0 and 0.0 <= st["dayChg"] <= 12.0) else (-10 if wick_pct >= 4.0 else 3)

        # 전일 급등 피로감 강력 감점 (어제 +10~15%↑ 이미 뛴 '어제 테마' 횡보·설거지 방지!)
        fatigue_pen = -25 if prev_chg >= 15.0 else (-16 if prev_chg >= 10.0 else (-8 if prev_chg >= 7.0 else 0))
        vol_pts = 12 if vol_ratio >= 300 else (6 if vol_ratio >= 150 else (-12 if (not is_premarket and hm >= 9 * 60 + 30 and 0 < vol_ratio < 65) else 0))
        total_pts = max(10, min(99, round(news_pts + tv_pts + flow_pts + struct_pts + vol_pts + fatigue_pen)))
        if total_pts < (55 if is_sm else 60):
            continue
        price_plan = build_kr_price_plan(px, st["dayChg"])
        cv = evaluate_chase_verdict(px, st["dayChg"], tv_eok, pos_tags, total_pts, fl, has_risk_alert=bool(neg_tags))
        sl_px = price_plan["sl"] if price_plan else round_kr_tick(px * 0.972, "floor")
        tp_px = price_plan["tp1"] if price_plan else round_kr_tick(px * 1.06, "floor")
        fl_txt = fl.get("flowLabel") or "수급 중립"
        vol_txt = f" · 🔥거래량 {vol_ratio:,}%" if vol_ratio >= 300 else (f" · 거래량 {vol_ratio:,}%" if vol_ratio > 0 else "")
        headline_txt = matched[0]["title"] if matched else f"당일 중소형 수급 급증 포착 (거래대금 {tv_eok:,}억 · {st['dayChg']:+.2f}%)"
        why = [
            f"당일 누적 호재 {len(matched)}건({news_pts}/50점): {', '.join(pos_tags[:3])}",
            f"실수급 반영({tv_pts + flow_pts + struct_pts + vol_pts}점): 거래대금 {tv_eok:,}억{vol_txt} · {fl_txt} · 고점대비 -{wick_pct:.1f}%",
            f"핵심 근거: {headline_txt}",
        ]
        high52 = fl.get("high52") or 0.0
        if high52 > 0 and px > 0:
            gap52 = round((px / high52 - 1.0) * 100.0, 1)
            if gap52 >= -6.0:
                why.append(f"🔥 52주 신고가 근접(고점 {int(high52):,}원 대비 {gap52:+.1f}%) — 돌파 탄력 구간")
            elif gap52 <= -35.0:
                why.append(f"🌱 52주 고점 대비 낙폭과대({gap52:+.1f}%) — 바닥 반등 구간")
        if prev_chg >= 10.0:
            why.append(f"⚠️ 전일 급등 피로감(전일 {prev_chg:+.1f}%) — 당일 차익매물·횡보 주의")
        if neg_tags:
            why.append(f"⚠️ 주의 키워드 동반({', '.join(neg_tags[:2])}) — 눌림 분할 필수")
        scored.append({
            "code": st["code"], "name": nm, "market": st["market"], "capType": st.get("capType", "대형주"),
            "px": px, "dayChg": st["dayChg"], "slPx": sl_px, "tpPx": tp_px,
            "pricePlan": price_plan, "tradingVal": tv_eok,
            "posTags": pos_tags, "why": why, "score": total_pts,
            "flowLabel": fl.get("flowLabel", ""), "prevDayChg": prev_chg, "volRatio": vol_ratio, "chase": cv,
            "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in matched[:3]],
        })

    scored.sort(key=lambda x: (x["score"], x["tradingVal"]), reverse=True)

    # 2.5) 상위 추천 종목(최대 15개) 전용 실시간 최신 속보 보강 + 최초 포착 대비 장중 변화(가격·거래대금) 자동 기록!
    snapshots = daily_cache.get("snapshots", {})
    now_hhmm = now_kst.strftime("%H:%M")
    top_enrich = scored[:18]
    rt_news_map = {}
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
        # (A) 최초 포착 대비 실시간 가격/거래대금 변화 추적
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
                delta_line = f"📈 실시간 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% ({chg_diff:+.1f}%p 추가상승 · 거래대금 {tv_diff:+,}억)"
            elif chg_diff <= -1.5:
                delta_line = f"🔻 실시간 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% ({chg_diff:+.1f}%p 힘 빠짐 · 추격 주의)"
            else:
                delta_line = f"⏱️ 실시간 변화({ft}→{now_hhmm}): {fc:+.1f}% → {x['dayChg']:+.1f}% (횡보 · 거래대금 {int(snap.get('firstTv', 0)):,}억→{x['tradingVal']:,}억)"
        x["why"].insert(0, delta_line)

        # (B) 종목 전용 최신 기사 병합 (네이버 종목뉴스 + Google News 최신순 + 유증/CB 오버행 자동 지뢰탐지!)
        rt_pack = rt_news_map.get(code) or {}
        rt_list = rt_pack.get("news", []) if isinstance(rt_pack, dict) else []
        rt_checked = bool(rt_pack.get("checked")) if isinstance(rt_pack, dict) else False
        overhang_hits = rt_pack.get("overhang", []) if isinstance(rt_pack, dict) else []
        fresh_risk_hits = []
        if overhang_hits:
            x["score"] = max(10, x["score"] - 15)
            x["why"].insert(1, f"🚨 유증·CB 오버행 이력 주의: {overhang_hits[0]}")
        if rt_list:
            combined, seen_t = [], set()
            for n in (rt_list + x.get("news", [])):
                t = clean_news_text(n.get("title") or "")
                if not t or t in seen_t:
                    continue
                seen_t.add(t)
                combined.append({**n, "title": t})
            combined.sort(key=lambda item: float(item.get("pubTs") or 0.0), reverse=True)
            x["news"] = [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in combined[:4]]
            fresh_hits = [n for n in combined if n.get("isFresh")]
            if fresh_hits:
                top_f = fresh_hits[0]
                x["why"].insert(1, f"🆕 최근 속보({top_f['date']}): {top_f['title']}")
                if REALTIME_RISK_RE.search(top_f["title"]) and not RISK_CANCEL_RE.search(top_f["title"]) and not DENIAL_RE.search(top_f["title"]):
                    fresh_risk_hits.append(top_f["title"])
                    x["score"] = max(10, x["score"] - 20)
                    x["why"].insert(1, f"🚨 실시간 악재/물량 주의: {top_f['title']}")
        x["hasRiskAlert"] = bool(overhang_hits or fresh_risk_hits)
        if x["hasRiskAlert"]:
            x["chase"] = evaluate_chase_verdict(
                x["px"], x["dayChg"], x["tradingVal"], x["posTags"], x["score"],
                {"high": 0.0, "low": 0.0, "foreignNet": 0, "instNet": 0, "flowLabel": x.get("flowLabel", ""), "prevDayChg": x.get("prevDayChg", 0.0)},
                has_risk_alert=True,
            )
        checks = []
        if overhang_hits: checks.append({"ok": False, "text": "🚨 유증·CB 오버행 주의"})
        elif rt_checked: checks.append({"ok": True, "text": "✅ 오버행 없음"})
        else: checks.append({"ok": None, "text": "⚪ 오버행 미조회"})
        prev_c = float(x.get("prevDayChg", 0) or 0)
        day_c = float(x.get("dayChg", 0) or 0)
        checks.append({"ok": False, "text": f"⚠️ 급등피로 (전일 {prev_c:+.1f}%/당일 {day_c:+.1f}%)"} if (prev_c >= 10.0 or day_c >= 7.0) else {"ok": True, "text": "✅ 급등피로 없음"})
        tv_val = int(x.get("tradingVal", 0) or 0)
        checks.append({"ok": True, "text": f"✅ 거래대금 {tv_val:,}억"} if tv_val >= 100 else {"ok": False, "text": f"⚠️ 거래대금 얇음 ({tv_val:,}억)"})
        fl_lbl = str(x.get("flowLabel") or "")
        if any(k in fl_lbl for k in ("쌍끌이", "순매수", "외인+", "기관+")):
            checks.append({"ok": True, "text": "✅ 외인·기관 수급"})
        if fresh_risk_hits or any("계약해지" in w or "악재" in w for w in x.get("why", [])):
            checks.append({"ok": False, "text": "🚨 악재·해지 기사 주의"})
        x["safetyChecks"] = checks
        px_cur = float(x.get("px", 0) or 0)
        if px_cur > 0:
            pp = build_kr_price_plan(px_cur, day_c)
            x["pricePlan"] = pp
            if pp:
                x["slPx"] = pp["sl"]
                x["tpPx"] = pp["tp1"]

    scored.sort(key=lambda x: (x["score"], x["tradingVal"]), reverse=True)

    # 3) 전략별 자동 배치 (위험·오버행 종목 제외)
    safe_scored = [x for x in scored if not x.get("hasRiskAlert")]
    swing = [x for x in safe_scored if any(t in x["posTags"] for t in ("목표가 상향", "실적 성장", "수주·계약", "증권사 매수", "주주환원"))][:8] or safe_scored[:6]
    pullback = sorted([x for x in safe_scored if 0.0 <= x["dayChg"] <= 4.0 and x.get("prevDayChg", 0) < 10.0 and x["tradingVal"] >= 300 and x["score"] >= 60], key=lambda x: x["score"] + min(20, x["tradingVal"] / 100.0), reverse=True)[:10]
    close_bet = sorted([x for x in safe_scored if 1.5 <= x["dayChg"] <= 6.5 and x["tradingVal"] >= 500 and x["score"] >= 60 and ev_cal["eventScale"] > 0.75], key=lambda x: x["score"] + min(25, x["tradingVal"] / 100.0), reverse=True)[:8]
    open_bet = [x for x in safe_scored if 0.0 <= x["dayChg"] <= 5.0 and x.get("prevDayChg", 0) < 10.0 and x["tradingVal"] >= 300][:6]
    nxt = [x for x in safe_scored if x["tradingVal"] >= 300][:6]
    small_mid = [x for x in scored if x.get("capType") == "중소형주"][:15]

    us_section, merged_us_news = build_us_section(now_kst, daily_cache.get("us_news", []))
    watchlist_section = build_watchlist_section(universe, news_list, us_section)
    leading_sectors = build_leading_sectors(universe, news_list, is_premarket=is_premarket, min_tv=min_tv_sector)
    kr_prices = {u["code"]: {"name": u["name"], "px": u["px"], "dayChg": u["dayChg"], "market": u["market"]} for u in universe}

    # 4) 전일 추천주 복기 성적표(prevDayReport) & 누적 기록(pickHistory)
    pick_history = daily_cache.get("pickHistory", {})
    if not isinstance(pick_history, dict):
        pick_history = {}
    today_hist = pick_history.get(today_str, [])
    existing_codes = {it["code"] for it in today_hist if isinstance(it, dict) and it.get("code")}
    if hm >= 9 * 60:
        for cand in safe_scored[:6]:
            if cand["code"] not in existing_codes and cand.get("px", 0) > 0:
                today_hist.append({"code": cand["code"], "name": cand["name"], "entryPx": round(float(cand["px"])), "score": int(cand["score"]), "tag": (cand.get("posTags") or ["뉴스 포착"])[0]})
                existing_codes.add(cand["code"])
        if today_hist:
            pick_history[today_str] = today_hist[:6]
    keep_dates = sorted(pick_history.keys())[-5:]
    pick_history = {d: pick_history[d] for d in keep_dates}
    prev_dates = [d for d in sorted(pick_history.keys()) if d < today_str]
    prev_day_report = None
    if prev_dates:
        pdate = prev_dates[-1]
        prev_entries = pick_history.get(pdate, [])
        missing_codes = [it["code"] for it in prev_entries if it.get("code") and it["code"] not in kr_prices]
        fallback_px = {}
        if missing_codes:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                futs = {ex.submit(fetch_json, f"https://m.stock.naver.com/api/stock/{cd}/basic", 5): cd for cd in missing_codes}
                for fut in concurrent.futures.as_completed(futs):
                    cd = futs[fut]
                    try:
                        px_v = to_num((fut.result() or {}).get("closePrice"))
                        if px_v > 0: fallback_px[cd] = px_v
                    except Exception: pass
        pitems, missing_cnt = [], 0
        for it in prev_entries:
            cur_info = kr_prices.get(it["code"])
            cur_px = float(cur_info["px"]) if cur_info and cur_info.get("px") else float(fallback_px.get(it["code"], 0.0))
            ent_px = float(it.get("entryPx") or 0.0)
            ret_pct = round((cur_px - ent_px) / ent_px * 100.0, 2) if (ent_px > 0 and cur_px > 0) else None
            net_ret_pct = round(ret_pct - KR_ROUND_TRIP_COST * 100.0, 2) if ret_pct is not None else None
            if ret_pct is None: missing_cnt += 1
            pitems.append({"code": it["code"], "name": it["name"], "entryPx": round(ent_px), "curPx": round(cur_px) if cur_px > 0 else 0, "retPct": ret_pct, "netRetPct": net_ret_pct, "tag": it.get("tag", "")})
        valid_rets = [x["retPct"] for x in pitems if x["retPct"] is not None]
        valid_net_rets = [x["netRetPct"] for x in pitems if x["netRetPct"] is not None]
        if valid_rets:
            prev_day_report = {
                "date": pdate,
                "winRate": round(sum(1 for r in valid_rets if r > 0) / len(valid_rets) * 100),
                "avgRet": round(sum(valid_rets) / len(valid_rets), 2),
                "netWinRate": round(sum(1 for r in valid_net_rets if r > 0) / len(valid_net_rets) * 100),
                "avgNetRet": round(sum(valid_net_rets) / len(valid_net_rets), 2),
                "costPct": round(KR_ROUND_TRIP_COST * 100.0, 2),
                "missingCount": missing_cnt,
                "items": pitems,
            }

    # 5) 매매 금지(No-Trade) 경고 조건 자동 판별
    nt_reasons = []
    fk_pct = float((fut_ks or {}).get("pct") or 0.0)
    fx_px = float((fx_krw or {}).get("px") or 0.0)
    reg_sc = int((regime or {}).get("score") or 50)
    if fk_pct <= -1.2:
        nt_reasons.append(f"코스피200 선물 {fk_pct:+.2f}% 급락")
    fx_pct = float((fx_krw or {}).get("pct") or 0.0)
    if fx_px >= FX_EMERGENCY_LEVEL:
        nt_reasons.append(f"원/달러 환율 {fx_px:,.1f}원 비상구간 돌파")
    elif fx_pct >= FX_DAILY_SPIKE_PCT:
        nt_reasons.append(f"원/달러 환율 당일 {fx_pct:+.2f}% 급등 (외인 수급 경계)")
    if reg_sc <= 35:
        nt_reasons.append(f"시장 심리 {reg_sc}점 극단적 위축")
    no_trade_alert = {
        "active": len(nt_reasons) > 0,
        "reasons": nt_reasons,
        "guide": "신규 추격 매수 전면 중단 · 현금 비중 50% 이상 방어 (장 초반 30분 안정 확인 후 초소액만 대응)" if nt_reasons else "정상 매매 가능 구간 (단, 시초 갭 +6%↑ 추격 금지 · -2.8% 칼손절 준수)",
    }

    save_daily_cache({"date": today_str, "kr_news": news_list, "us_news": merged_us_news, "snapshots": snapshots, "pickHistory": pick_history})

    payload = {
        "updatedAt": now_kst.strftime("%Y-%m-%d %H:%M KST (국장·미장 뉴스 100%)"),
        "us": us_section,
        "watchlist": watchlist_section,
        "sectors": leading_sectors,
        "krPrices": kr_prices,
        "scannedTotal": len(universe),
        "analyzedDetail": len(news_list),
        "regime": regime,
        "noTradeAlert": no_trade_alert,
        "prevDayReport": prev_day_report,
        "pickHistory": pick_history,
        "macro": {"futKospi": fut_ks, "futNasdaq": fut_nq, "fxKrw": fx_krw},
        "swing": swing,
        "pullback": pullback,
        "closeBet": close_bet,
        "openBet": open_bet,
        "nxt": nxt,
        "smallMid": small_mid,
        "rankedTable": [{"code": x["code"], "name": x["name"], "market": x["market"], "px": x["px"], "dayChg": x["dayChg"], "score": x["score"], "netRR": (x.get("pricePlan") or {}).get("netRR")} for x in scored[:40]],
        "news": [{"src": n["src"], "title": n["title"], "url": n["url"], "date": n["date"]} for n in news_list[:80]],
    }

    tmp_path = "data.json.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, "data.json")
    print(f"Saved news/futures/expiry-only data.json: {len(news_list)} news, {len(scored)} matched stocks.")


if __name__ == "__main__":
    main()