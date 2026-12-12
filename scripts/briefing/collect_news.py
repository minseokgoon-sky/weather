#!/usr/bin/env python3
"""뉴스 후보 수집·검증 → news.json

사용:
  python3 collect_news.py --since 2026-12-11T06:32+09:00 /tmp/news.json
  python3 collect_news.py /tmp/news.json          # --since 생략: 직전 평일 같은 시각부터(월요일이면 금요일)

하는 일
- 국내: 구글뉴스 RSS(ko) 검색어 묶음 → 중계 링크를 원문 URL로 바꾸고 원문 페이지에서 보도일시를 읽는다.
- 해외: 매체 RSS(FlightGlobal·AeroTime·AirlineGeeks)는 RSS 발행시각을 그대로 쓰고,
        구글뉴스(en) 보조 검색 결과는 국내와 같은 방식으로 원문을 확인한다.
- 같은 사건을 다룬 기사는 하나로 묶고(alternates), 대표 기사의 원문을 못 열면 다른 매체 기사로 대체한다.
- 스포츠·연예·단순 주가 기사는 걸러낸다.

결과(news.json)
- window: 수집 기간(since/until, 헤더용 문구)
- candidates[]: section(airbusan|domestic|global), title, source, url, published_kst, basis(rss|meta|text|url),
                verified(수집 기간 안의 보도일시를 확인함), reason(old|no_date|fetch_fail|future), desc, alternates
- 모델은 verified=true 후보 중에서만 고른다.
"""
import argparse, concurrent.futures as cf, difflib, email.utils, html, json, math, os, re, subprocess, sys, urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from resolve_links import resolve  # 구글뉴스 중계 링크 → 원문 URL

KST = timezone(timedelta(hours=9))
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'
MAX_HOURS = 72

KR_QUERIES = ['에어부산', '진에어 통합', '통합 LCC', '대한항공', '아시아나항공', '진에어', '제주항공', '티웨이항공',
              '에어서울', '이스타항공', '에어프레미아', '파라타항공', '김해공항', '가덕도신공항', '항공업계',
              '국토교통부 항공', '유류할증료', '항공기 회항']
EN_QUERIES = ['airline', 'airlines Asia Pacific', 'Airbus order airline', 'Boeing deliveries', 'IATA airlines',
              'site:simpleflying.com', 'site:airwaysmag.com', 'site:aviationweek.com']
GLOBAL_FEEDS = {'FlightGlobal': 'https://www.flightglobal.com/rss',
                'AeroTime': 'https://www.aerotime.aero/feed',
                'AirlineGeeks': 'https://airlinegeeks.com/feed/'}
# 해외 매체 RSS에서 항공 운송과 무관한 분야(군·우주 등)는 뺀다
GLOBAL_SKIP_URL = re.compile(r'/(defen[cs]e|military|space|business-aviation|helicopters?|drones?|advanced-air-mobility)/', re.I)
NOISE = re.compile(r'배구|\[[가-힣]{2,4} ?현장\]|\[MD[가-힣]+\]|V-?리그|점보스|프로농구|야구|축구|골프|감독 .*재계약|득점|세트 스코어|연예|드라마|콘서트|아이돌|'
                   r'특징주|상한가|하한가|마감시황|급등락|주가 .*(상승|하락)|애프터마켓|ETF|명예의 전당|부고|인사\]|포토\]|\[사진\]')
NOISE_EN = re.compile(r'\b(high school|basketball|football|baseball|soccer|missiles?|military|army|navy|air force|USAF|fighter|F-\d+|helicopters?|drones?|satellites?|NASA|rockets?|Starship|defen[cs]e|warplanes?|bombers?|Cessna|Citation|business jets?|eVTOL|Airline (Drive|Highway|Road|Vikings|Lady))\b', re.I)
# 항공 관련어가 제목(또는 설명 앞부분)에 있어야 후보로 둔다
AVIA_KO = re.compile(r'항공|공항|여객기|비행|운항|노선|취항|LCC|기내|승무원|조종사|기장|마일리지|활주로|관제|에어|진에어|티웨이|이스타|아시아나|파라타|트리니티|유류할증|항공권|회항|결항|지연 출발|면세')
AVIA_EN = re.compile(r'\b(airlines?|airports?|aircraft|airliners?|carriers?|flights?|aviation|Airbus|Boeing|Embraer|ATR|COMAC|IATA|ICAO|pilots?|FAA|EASA|routes?|fleet|jets?|cabin|passengers?|A3\d\d|7[3-8]7)\b', re.I)
AIRBUSAN = re.compile(r'에어부산|Air Busan', re.I)
UNIFIED = re.compile(r'통합\s*LCC|통합\s*진에어|진에어.*(합병|통합)|(합병|통합).*진에어')


def curl(url, timeout=20):
    r = subprocess.run(['curl', '-sS', '-L', '-m', str(timeout), '-A', UA, '--compressed', url],
                       capture_output=True, text=True, errors='ignore')
    return r.stdout


def parse_any_dt(s, default_tz=KST):
    """ISO·RFC2822·한국식 'YYYYMMDDHHMMSS' 등을 aware datetime 으로."""
    if not s: return None
    s = s.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)
        if d: return d if d.tzinfo else d.replace(tzinfo=default_tz)
    except Exception:
        pass
    m = re.fullmatch(r'(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?', s)
    if m:
        y, mo, d, h, mi = map(int, m.groups()[:5]); return datetime(y, mo, d, h, mi, tzinfo=default_tz)
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00').replace(' ', 'T', 1))
        return d if d.tzinfo else d.replace(tzinfo=default_tz)
    except Exception:
        return None


META_PATTERNS = [
    r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|og:article:published_time|datePublished|pubdate|publishdate|publish-date|og:regDate|dable:published_time|parsely-pub-date)["\'][^>]*content=["\']([^"\']+)',
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name|itemprop)=["\'](?:article:published_time|og:article:published_time|datePublished|pubdate|og:regDate)["\']',
    r'"datePublished"\s*:\s*"([^"]+)"',
    r'<time[^>]+datetime=["\']([^"\']+)["\']',
]
TEXT_PATTERN = re.compile(r'(?:입력|등록|게재|송고|발행|승인|최초)\s*[:：]?\s*(20\d\d)[.\-/년]\s?(\d{1,2})[.\-/월]\s?(\d{1,2})일?\.?\s+(?:(오전|오후)\s*)?(\d{1,2}):(\d{2})')


def page_info(url):
    """원문 페이지에서 (보도일시, 근거, 설명) 을 읽는다. 실패하면 (None, 사유, '')."""
    t = curl(url)
    if len(t) < 2000:
        return None, 'fetch_fail', ''
    desc = ''
    m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]*content=["\']([^"\']*)', t)
    if m: desc = html.unescape(m.group(1)).strip()
    tz = KST if re.search(r'\.kr/|[가-힣]{20}', url + t[:20000]) else timezone.utc
    for p in META_PATTERNS:
        m = re.search(p, t, re.I)
        if m:
            d = parse_any_dt(html.unescape(m.group(1)), tz)
            if d: return d, 'meta', desc
    m = TEXT_PATTERN.search(re.sub(r'<[^>]+>', ' ', t))
    if m:
        y, mo, d, ampm, h, mi = m.groups(); h = int(h)
        if ampm == '오후' and h < 12: h += 12
        if ampm == '오전' and h == 12: h = 0
        return datetime(int(y), int(mo), int(d), h, int(mi), tzinfo=KST), 'text', desc
    m = re.search(r'/(20\d\d)[/-]?(\d{2})[/-]?(\d{2})[/-]', url)  # 주소 속 날짜(시각 없음) — 날짜만 맞는지 보는 약한 근거
    if m:
        return datetime(int(m[1]), int(m[2]), int(m[3]), 12, 0, tzinfo=KST), 'url', desc
    return None, 'no_date', desc


def rss_items(xml_text):
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []
    out = []
    for it in root.iter('item'):
        g = lambda tag: (it.findtext(tag) or '').strip()
        out.append(dict(title=html.unescape(g('title')), link=g('link'), pub=parse_any_dt(g('pubDate'), timezone.utc),
                        source=g('source'), desc=html.unescape(re.sub(r'<[^>]+>', ' ', g('description'))).strip()))
    return out


def gnews(query, lang, days):
    hl, gl, ceid = ('ko', 'KR', 'KR:ko') if lang == 'ko' else ('en-US', 'US', 'US:en')
    qq = query if (query.startswith('site:') or lang != 'ko') else f'"{query}"'  # 국내는 정확한 구로 검색(예: 제주항공 → 제주+항공 분리 방지)
    q = urllib.parse.quote(f'{qq} when:{days}d')
    items = rss_items(curl(f'https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}'))
    for i in items:
        if i['source'] and i['title'].endswith(' - ' + i['source']):
            i['title'] = i['title'][: -len(' - ' + i['source'])].strip()
        i['query'] = query; i['gn'] = True
    return items


def norm(t):
    t = re.sub(r'\[[^\]]*\]|\([^)]*\)|<[^>]*>|[“”"\'‘’…·,.!?:;\-–—|/]', ' ', t)
    return re.sub(r'\s+', '', t).lower()


def cluster(items):
    """제목이 비슷한 기사를 묶는다(앞에 있는 것이 대표)."""
    groups = []
    for it in items:
        n = norm(it['title'])
        for g in groups:
            if difflib.SequenceMatcher(None, n, g['key']).ratio() >= 0.6:
                g['members'].append(it); break
        else:
            groups.append(dict(key=n, members=[it]))
    return groups


def verify_member(it, since, until):
    if not it.get('gn'):  # 매체 RSS: 발행시각을 그대로 근거로 쓴다
        d, basis, desc = it['pub'], 'rss', it['desc']
    else:
        url = resolve(it['link'])
        if not url:
            return dict(it, url=it['link'], verified=False, reason='fetch_fail', basis='', published=None, desc='')
        it = dict(it, link=url)
        d, basis, desc = page_info(url)
        if d is None:
            return dict(it, url=url, verified=False, reason=basis, basis='', published=None, desc=desc)
    url = it['link']
    if basis == 'url':  # 날짜만 있는 근거: 수집 기간의 날짜 범위 안이면 인정
        ok = since.astimezone(KST).date() <= d.date() <= until.astimezone(KST).date()
        reason = '' if ok else 'old'
    else:
        ok = since <= d <= until + timedelta(minutes=10)
        reason = '' if ok else ('future' if d > until else 'old')
    return dict(it, url=url, verified=ok, reason=reason, basis=basis, published=d, desc=desc[:300])


def default_since(now):
    """직전 평일 같은 시각(월요일이면 금요일)."""
    d = now - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def wlabel(since):
    wd = '월화수목금토일'[since.astimezone(KST).weekday()]
    return f'{since.astimezone(KST):%m/%d}({wd}) {since.astimezone(KST):%H:%M} 이후'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('out')
    ap.add_argument('--since', help='수집 시작 시각(ISO 8601, 예: 2026-12-11T06:32+09:00). 보통 지난 정식 브리핑 발송 시각')
    ap.add_argument('--max-kr', type=int, default=45, help='원문을 확인할 국내 기사 묶음 수 상한')
    ap.add_argument('--max-en', type=int, default=20, help='원문을 확인할 해외(구글뉴스) 기사 묶음 수 상한')
    a = ap.parse_args()

    now = datetime.now(KST)
    since = parse_any_dt(a.since) if a.since else default_since(now)
    if since is None:
        sys.exit('--since 를 해석할 수 없음: ' + a.since)
    capped = False
    if now - since > timedelta(hours=MAX_HOURS):
        since, capped = now - timedelta(hours=MAX_HOURS), True
    hours = (now - since).total_seconds() / 3600
    days = max(1, math.ceil(hours / 24))
    # 구글뉴스 표시 시각은 원문과 몇 시간씩 어긋나므로 1차 거르기는 넉넉하게(6시간 여유) 하고, 확정은 원문 시각으로 한다
    loose = since - timedelta(hours=6)

    with cf.ThreadPoolExecutor(8) as ex:
        kr = [i for r in ex.map(lambda q: gnews(q, 'ko', days), KR_QUERIES) for i in r]
        en = [i for r in ex.map(lambda q: gnews(q, 'en', days), EN_QUERIES) for i in r]
        feeds = list(ex.map(lambda kv: (kv[0], rss_items(curl(kv[1]))), GLOBAL_FEEDS.items()))

    def relevant(i, ko):
        text = i['title'] + ' ' + i.get('desc', '')[:120]
        if ko:
            return not NOISE.search(i['title']) and AVIA_KO.search(text)
        return not NOISE_EN.search(i['title']) and AVIA_EN.search(i['title'])

    def keep(i, ko):
        return i['pub'] and i['pub'] >= loose and relevant(i, ko)
    kr = sorted([i for i in kr if keep(i, True)], key=lambda i: i['pub'], reverse=True)
    en = sorted([i for i in en if keep(i, False)], key=lambda i: i['pub'], reverse=True)
    pub_feed = []
    for name, items in feeds:
        for i in items:
            if i['pub'] and since <= i['pub'] <= now + timedelta(minutes=10) and not GLOBAL_SKIP_URL.search(i['link']) and relevant(i, False):
                pub_feed.append(dict(i, source=name, gn=False, query='feed:' + name))
    pub_feed.sort(key=lambda i: i['pub'], reverse=True)

    kr_groups = cluster(kr)[: a.max_kr]
    en_groups = cluster(pub_feed + en)  # 매체 RSS 를 앞에 두어 대표로 삼는다
    en_groups = [g for g in en_groups if not g['members'][0].get('gn')] + [g for g in en_groups if g['members'][0].get('gn')][: a.max_en]

    def settle(group, section):
        """묶음 안에서 원문 확인이 되는 첫 기사를 대표로 삼는다(최대 3개 시도)."""
        tried = []
        for m in group['members'][:3]:
            v = verify_member(m, since, now)
            tried.append(v)
            if v['verified']:
                break
        best = next((v for v in tried if v['verified']), tried[0])
        text = best['title'] + ' ' + (best.get('desc') or '')
        sec = section
        mentions = bool(AIRBUSAN.search(text))
        if section == 'domestic' and (AIRBUSAN.search(best['title']) or (UNIFIED.search(best['title']) and '부산' in text)):
            sec = 'airbusan'  # 제목에 에어부산(또는 부산 관련 통합 LCC)이 있는 기사만 강조 박스 후보
        alts = [dict(title=m['title'], source=m.get('source', ''), link=m['link']) for m in group['members'] if m is not best and m['title'] != best['title']][:4]
        pub = best.get('published')
        return dict(section=sec, title=best['title'], source=best.get('source', ''), url=best['url'],
                    published_kst=pub.astimezone(KST).strftime('%Y-%m-%d %H:%M') if pub else None,
                    basis=best.get('basis', ''), verified=best['verified'], reason=best.get('reason', ''),
                    desc=best.get('desc', ''), query=best.get('query', ''), mentions_airbusan=mentions, alternates=alts)

    jobs = [(g, 'domestic') for g in kr_groups] + [(g, 'global') for g in en_groups]
    with cf.ThreadPoolExecutor(8) as ex:
        cands = list(ex.map(lambda j: settle(*j), jobs))

    # 같은 매체가 같은 분에 올린 사진 기사 묶음(예: 행사 사진 여러 장)은 하나만 남긴다
    seen, uniq = set(), []
    for c in cands:
        k = (c['source'], c['published_kst'])
        if c['published_kst'] and k in seen:
            continue
        seen.add(k); uniq.append(c)
    cands = uniq
    order = {'airbusan': 0, 'domestic': 1, 'global': 2}
    cands.sort(key=lambda c: (order[c['section']], not c['verified'], -(datetime.strptime(c['published_kst'], '%Y-%m-%d %H:%M').timestamp() if c['published_kst'] else 0)))
    counts = {s: dict(verified=sum(1 for c in cands if c['section'] == s and c['verified']),
                      total=sum(1 for c in cands if c['section'] == s)) for s in order}
    out = dict(generated_kst=now.strftime('%Y-%m-%d %H:%M'),
               window=dict(since=since.isoformat(), until=now.isoformat(), label=wlabel(since), hours=round(hours, 1), capped=capped),
               counts=counts, candidates=cands)
    json.dump(out, open(a.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f'saved {a.out} · 기간 {wlabel(since)} ({hours:.1f}h{", 72h 상한 적용" if capped else ""}) · ' +
          ' / '.join(f'{s} {v["verified"]}/{v["total"]}' for s, v in counts.items()))


if __name__ == '__main__':
    main()
