#!/usr/bin/env python3
"""
360news 수집기 — RSS 섹션 피드 상시 폴링 아카이브

설계 원칙 (sources.yaml / lexicon.yaml / scope.md 의 결정을 코드로 옮긴 것)
  · 본문은 저장하지 않는다. 제목 + URL + 파생 수치만 영구 보관한다.
  · 종합(total) 피드는 쓰지 않는다. 섹션 편중이 심해 침묵 지도를 오염시킨다.
  · 피드 도달 범위가 84분(프레시안)뿐이므로 30분 간격 폴링이 필요하다.
  · 한 피드가 죽어도 나머지는 수집한다. 죽은 사실은 feed_health 에 기록한다.

사용법
  python3 collector.py            # 1회 수집 (cron 용)
  python3 collector.py --stats    # 아카이브 현황
  python3 collector.py --health   # 피드 건강 상태 (커버리지 공개용)
  python3 collector.py --dry-run  # DB 기록 없이 수집만 시도
"""
import argparse, hashlib, html, json, os, re, sqlite3, sys, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import yaml

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "archive.db")
KST = timezone(timedelta(hours=9))
UA = "360newsbot/0.1 (+https://github.com/YOUR_HANDLE/360news; contact: YOUR_EMAIL)"
TIMEOUT = 20
DELAY = 1.0          # 피드 간 간격(초). 서버 부담 회피
POLL_MINUTES = 30    # launchd/cron 폴링 주기. 공백 판정 기준
MAX_AGE_DAYS = 7     # 이보다 오래된 기사는 이상치로 배제 (매경 등 구기사 혼입 대응)
WIRE = {"연합뉴스", "뉴시스"}          # 통신사 — 전재 판별 기준
SYND_WINDOW_H = 72                     # 전재 비교 시간창
SYND_THRESHOLD = 0.62                  # 제목 토큰 자카드 임계값

DATA = os.path.join(BASE, "data")

# ══ JSONL = 원본(source of truth). archive.db 는 여기서 재생성되는 파생 인덱스다. ══
# GitHub Actions 는 실행마다 컨테이너가 초기화되므로 DB를 상태로 쓸 수 없다.
# 중복 판정·전재 비교·공백 감지에 필요한 상태는 전부 JSONL 에서 읽는다.

def jsonl_path(kind, day):
    return os.path.join(DATA, kind, f"{day}.jsonl")

def append_jsonl(kind, day, records):
    if not records:
        return
    d = os.path.join(DATA, kind)
    os.makedirs(d, exist_ok=True)
    with open(jsonl_path(kind, day), "a") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

def read_jsonl_days(kind, days):
    """최근 N일치 JSONL을 읽는다. 파일이 없으면 건너뛴다."""
    today = datetime.now(KST).date()
    out = []
    for i in range(days + 1):
        p = jsonl_path(kind, (today - timedelta(days=i)).isoformat())
        if not os.path.exists(p):
            continue
        with open(p) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    return out

def all_jsonl_files(kind):
    d = os.path.join(DATA, kind)
    if not os.path.isdir(d):
        return []
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".jsonl"))


# ────────────────────────── 설정 로드 ──────────────────────────

def load_config():
    with open(os.path.join(BASE, "sources.yaml")) as f:
        src = yaml.safe_load(f)
    with open(os.path.join(BASE, "lexicon.yaml")) as f:
        lex = yaml.safe_load(f)
    feeds = []
    for o in src["outlets"]:
        fs = o.get("feeds") or {}
        got = False
        for sec in ("politics", "society", "economy"):     # total 은 원칙적으로 제외
            if fs.get(sec):
                feeds.append({"outlet": o["name"], "outlet_id": o["id"],
                              "section": sec, "url": fs[sec]})
                got = True
        # 섹션 피드가 없고 total 편중이 없다고 확인된 소규모 매체만 total 허용
        if not got and o.get("total_ok") and fs.get("total"):
            feeds.append({"outlet": o["name"], "outlet_id": o["id"],
                          "section": "total", "url": fs["total"]})
    return feeds, lex

# ────────────────────────── 텍스트 처리 ──────────────────────────

BROKEN_ENTITIES = {"middot;": "·", "hellip;": "…", "amp;": "&",
                   "quot;": '"', "lsquo;": "'", "rsquo;": "'",
                   "ldquo;": '"', "rdquo;": '"', "nbsp;": " "}

def clean(text):
    """HTML 태그 제거 + 엔티티 디코딩. 프레시안의 세미콜론 누락 엔티티까지 처리."""
    if not text:
        return ""
    t = re.sub(r"<[^>]+>", " ", text)
    t = html.unescape(t)
    for bad, good in BROKEN_ENTITIES.items():       # '&' 없이 남은 잔해
        t = t.replace(bad, good)
    return re.sub(r"\s+", " ", t).strip()

def repair_xml(raw: bytes) -> bytes:
    """이스케이프되지 않은 & 복구. 연합뉴스 RSS가 이것 때문에 표준 파서로 못 읽힌다."""
    return re.sub(rb"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", b"&amp;", raw)

DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y.%m.%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y.%m.%d")

def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        return parsedate_to_datetime(s).astimezone(KST)
    except Exception:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s[:len(datetime.now().strftime(fmt))], fmt).replace(tzinfo=KST)
        except Exception:
            continue
    return None

TRACKING = re.compile(r"^(utm_|fbclid|gclid|from|ref|cid|sid$)")

def url_key(u):
    """추적 파라미터를 제거한 정규화 URL의 해시. 동일 기사 중복 방지."""
    u = (u or "").strip()
    u = re.sub(r"#.*$", "", u)
    if "?" in u:
        base, q = u.split("?", 1)
        keep = [p for p in q.split("&") if p and not TRACKING.match(p.split("=")[0])]
        u = base + ("?" + "&".join(sorted(keep)) if keep else "")
    u = re.sub(r"/+$", "", u)
    u = re.sub(r"^http://", "https://", u)
    return hashlib.sha1(u.encode()).hexdigest()

def build_normalizer(lex):
    pairs = []
    for group in ("표기", "약칭", "엔티티"):
        for canon, variants in (lex.get("normalize", {}).get(group) or {}).items():
            for v in variants:
                pairs.append((v, canon))
    pairs.sort(key=lambda p: -len(p[0]))          # 긴 것부터 치환
    def norm(t):
        for v, canon in pairs:
            t = t.replace(v, canon)
        return t
    return norm

# ────────────────────────── 지표 계산 ──────────────────────────

QUOTE_RE = re.compile(r"[‘'『「]([^’'』」]{1,60})[’'』」]|[“\"]([^”\"]{1,120})[”\"]")

def voice_counts(text, evaluative):
    """판단어를 따옴표 밖(자기 목소리)에서 썼는지 안에서 썼는지 센다."""
    spans = [(m.start(), m.end()) for m in QUOTE_RE.finditer(text)]
    own = quoted = 0
    for w in evaluative:
        for m in re.finditer(re.escape(w), text):
            if any(a <= m.start() < b for a, b in spans):
                quoted += 1
            else:
                own += 1
    return own, quoted

ANON_RE = re.compile(r"관계자에 따르면|고위 관계자|소식통|알려졌다|전해졌다|복수의")
NAMED_RE = re.compile(r"라고 (말|밝|전|덧붙)|은 \"|는 \"|이라고")

def make_classifier(lex):
    topics = [(name, re.compile(cfg["pattern"]), cfg["priority"])
              for name, cfg in lex["topics"].items()]
    topics.sort(key=lambda t: (t[2] == 0, t[2]))       # priority 1 → 2 → 3 → 0(배제)
    conflict = re.compile(lex["topic_filters"]["conflict"])
    noise = re.compile(lex["topic_filters"]["noise"])
    def classify(title):
        topic = None
        for name, pat, _ in topics:
            if pat.search(title):
                topic = name
                break
        return topic, bool(conflict.search(title)), bool(noise.search(title))
    return classify

def tokens(title):
    return set(w for w in re.findall(r"[가-힣]{2,}", title) if len(w) >= 2)

def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)

# ────────────────────────── DB ──────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
  id INTEGER PRIMARY KEY,
  url_key TEXT UNIQUE NOT NULL,
  url TEXT NOT NULL,
  outlet TEXT NOT NULL,
  outlet_id TEXT,
  section TEXT NOT NULL,
  title TEXT NOT NULL,
  title_norm TEXT NOT NULL,
  byline TEXT,
  published_at TEXT,
  published_estimated INTEGER NOT NULL DEFAULT 0,
  first_seen TEXT NOT NULL,
  topic TEXT,
  has_conflict INTEGER NOT NULL DEFAULT 0,
  is_noise INTEGER NOT NULL DEFAULT 0,
  syndicated_from TEXT,
  metrics TEXT
);
CREATE INDEX IF NOT EXISTS idx_pub    ON articles(published_at);
CREATE INDEX IF NOT EXISTS idx_outlet ON articles(outlet, published_at);
CREATE INDEX IF NOT EXISTS idx_topic  ON articles(topic, published_at);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL, finished_at TEXT,
  feeds_ok INTEGER DEFAULT 0, feeds_err INTEGER DEFAULT 0,
  new_articles INTEGER DEFAULT 0, seen_articles INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gaps (
  id INTEGER PRIMARY KEY,
  gap_start TEXT NOT NULL, gap_end TEXT NOT NULL, minutes INTEGER NOT NULL,
  note TEXT
);
CREATE TABLE IF NOT EXISTS feed_health (
  id INTEGER PRIMARY KEY,
  outlet TEXT NOT NULL, section TEXT NOT NULL, checked_at TEXT NOT NULL,
  status TEXT NOT NULL, items INTEGER DEFAULT 0, new_items INTEGER DEFAULT 0,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_health ON feed_health(outlet, section, checked_at);
"""

def db_connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn

# ────────────────────────── 수집 ──────────────────────────

def fetch(url, retries=2):
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept": "application/rss+xml, application/xml, text/xml, */*"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read()
        except Exception as e:
            last = e
            if attempt < retries:
                time.sleep(2 ** attempt)
    raise last

def parse_items(raw):
    root = ET.fromstring(repair_xml(raw))
    items = root.findall(".//item")
    if not items:
        items = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out = []
    for it in items:
        def g(*tags):
            for t in tags:
                e = it.find(t)
                if e is not None and e.text:
                    return clean(e.text)
            return ""
        title = g("title", "{http://www.w3.org/2005/Atom}title")
        link = g("link", "guid")
        if not link:
            e = it.find("{http://www.w3.org/2005/Atom}link")
            link = e.get("href") if e is not None else ""
        if not title or not link:
            continue
        body = it.find("{http://purl.org/rss/1.0/modules/content/}encoded")
        out.append({
            "title": title,
            "link": link,
            "pub": g("pubDate", "{http://purl.org/dc/elements/1.1/}date",
                     "{http://www.w3.org/2005/Atom}published"),
            "byline": g("author", "{http://purl.org/dc/elements/1.1/}creator")[:60],
            "desc": g("description") + " " + (clean(body.text) if body is not None and body.text else ""),
        })
    return out

def run_once(dry_run=False, verbose=True):
    feeds, lex = load_config()
    normalize = build_normalizer(lex)
    classify = make_classifier(lex)
    evaluative = lex["markers"]["evaluative"]["terms"]

    now = datetime.now(KST)
    today = now.date().isoformat()
    cutoff = now - timedelta(days=MAX_AGE_DAYS)

    # ── 상태를 JSONL 에서 읽는다 (DB 없이도 동작해야 한다) ──
    recent = read_jsonl_days("articles", MAX_AGE_DAYS)
    known_keys = {r["url_key"] for r in recent}
    wire_prev = [(r["outlet"], tokens(r["title_norm"]), r["published_at"])
                 for r in recent if r["outlet"] in WIRE
                 and r["published_at"] >= (now - timedelta(hours=SYND_WINDOW_H)).isoformat()]

    run_records = []

    # ── 수집 공백 감지: 직전 실행 기록도 JSONL 에서 ──
    prev_runs = [r for r in read_jsonl_days("runs", 3) if r.get("_kind") == "run"]
    if prev_runs:
        prev_at = datetime.fromisoformat(max(r["started_at"] for r in prev_runs))
        minutes = int((now - prev_at).total_seconds() // 60)
        if minutes > POLL_MINUTES * 1.5:
            run_records.append({"_kind": "gap", "gap_start": prev_at.isoformat(),
                                "gap_end": now.isoformat(), "minutes": minutes,
                                "note": "폴링 중단 — 절전/종료/네트워크 추정"})
            if verbose:
                print(f"  ⚠️ 수집 공백 {minutes}분 ({prev_at:%m-%d %H:%M} → {now:%m-%d %H:%M})")

    ok = err = 0
    pending = []

    for f in feeds:
        status, items_n, error = "ok", 0, None
        try:
            raw = fetch(f["url"])
            items = parse_items(raw)
            items_n = len(items)
            if items_n == 0:
                status, error = "empty", "0 items"
            for it in items:
                key = url_key(it["link"])
                if key in known_keys:
                    continue
                pub = parse_date(it["pub"])
                estimated = 0
                if pub is None:
                    pub, estimated = now, 1        # 한겨레: pubDate 부재 → 수집시각 근사
                elif pub < cutoff or pub > now + timedelta(hours=6):
                    continue                        # 구기사·미래시각 이상치 배제
                title_norm = normalize(it["title"])
                topic, conflict, noise = classify(title_norm)
                own, quoted = voice_counts(title_norm, evaluative)
                d = it["desc"]
                known_keys.add(key)
                pending.append({
                    "url_key": key, "url": it["link"],
                    "outlet": f["outlet"], "outlet_id": f["outlet_id"], "section": f["section"],
                    "title": it["title"], "title_norm": title_norm, "byline": it["byline"],
                    "published_at": pub.isoformat(), "published_estimated": estimated,
                    "first_seen": now.isoformat(), "topic": topic,
                    "has_conflict": int(conflict), "is_noise": int(noise),
                    "syndicated_from": None,
                    "metrics": json.dumps({
                        "title_ev_own": own, "title_ev_quote": quoted,
                        "desc_len": len(d),
                        "desc_anon": len(ANON_RE.findall(d)),
                        "desc_named": len(NAMED_RE.findall(d)),
                    }, ensure_ascii=False),
                })
            ok += 1
        except Exception as e:
            err += 1
            status = "error"
            error = f"{type(e).__name__}: {str(e)[:150]}"
            if verbose:
                print(f"  ✗ {f['outlet']:<8} {f['section']:<9} {error}")
        run_records.append({"_kind": "feed", "outlet": f["outlet"], "section": f["section"],
                            "checked_at": now.isoformat(), "status": status,
                            "items": items_n, "new_items": 0, "error": error})
        time.sleep(DELAY)

    # ── 전재 판별 ──
    wire = wire_prev + [(p["outlet"], tokens(p["title_norm"]), p["published_at"])
                        for p in pending if p["outlet"] in WIRE]
    for p in pending:
        if p["outlet"] in WIRE:
            continue
        best, best_src = 0.0, None
        for w_outlet, w_tok, w_pub in wire:
            if w_pub > p["published_at"]:
                continue                            # 통신사보다 먼저 나왔으면 전재 아님
            sim = jaccard(tokens(p["title_norm"]), w_tok)
            if sim > best:
                best, best_src = sim, w_outlet
        if best >= SYND_THRESHOLD:
            p["syndicated_from"] = best_src

    run_records.append({"_kind": "run", "started_at": now.isoformat(),
                        "finished_at": datetime.now(KST).isoformat(),
                        "feeds_ok": ok, "feeds_err": err,
                        "new_articles": len(pending), "seen_articles": 0})

    if not dry_run:
        append_jsonl("articles", today, pending)
        append_jsonl("runs", today, run_records)

    if verbose:
        tag = "[dry-run] " if dry_run else ""
        print(f"{tag}{now:%m-%d %H:%M}  피드 {ok}/{ok+err} 성공  신규 {len(pending)}건")
    return len(pending)


def rebuild_db(verbose=True):
    """JSONL 전체에서 archive.db 를 다시 만든다. DB는 언제든 버리고 재생성 가능하다."""
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    conn = db_connect()
    cols = ["url_key", "url", "outlet", "outlet_id", "section", "title", "title_norm",
            "byline", "published_at", "published_estimated", "first_seen", "topic",
            "has_conflict", "is_noise", "syndicated_from", "metrics"]
    n = 0
    for path in all_jsonl_files("articles"):
        with open(path) as f:
            for line in f:
                if not line.strip():
                    continue
                d = json.loads(line)
                conn.execute(
                    f"INSERT OR IGNORE INTO articles ({','.join(cols)})"
                    f" VALUES ({','.join('?' * len(cols))})",
                    [d.get(c) for c in cols])
                n += 1
    r = g = h = 0
    for path in all_jsonl_files("runs"):
        with open(path) as f:
            for line in f:
                if not line.strip():
                    continue
                d = json.loads(line)
                k = d.pop("_kind", None)
                if k == "run":
                    conn.execute("INSERT INTO runs (started_at,finished_at,feeds_ok,feeds_err,"
                                 "new_articles,seen_articles) VALUES (?,?,?,?,?,?)",
                                 (d["started_at"], d.get("finished_at"), d.get("feeds_ok", 0),
                                  d.get("feeds_err", 0), d.get("new_articles", 0),
                                  d.get("seen_articles", 0))); r += 1
                elif k == "feed":
                    conn.execute("INSERT INTO feed_health (outlet,section,checked_at,status,"
                                 "items,new_items,error) VALUES (?,?,?,?,?,?,?)",
                                 (d["outlet"], d["section"], d["checked_at"], d["status"],
                                  d.get("items", 0), d.get("new_items", 0), d.get("error"))); h += 1
                elif k == "gap":
                    conn.execute("INSERT INTO gaps (gap_start,gap_end,minutes,note) VALUES (?,?,?,?)",
                                 (d["gap_start"], d["gap_end"], d["minutes"], d.get("note"))); g += 1
    conn.commit()
    total = conn.execute("SELECT COUNT(*) c FROM articles").fetchone()["c"]
    conn.close()
    if verbose:
        print(f"재생성 완료 — 기사 {total:,}건 (JSONL {n:,}줄) / 실행 {r} · 피드점검 {h} · 공백 {g}")


def ensure_db():
    """JSONL 이 DB보다 새로우면 자동 재생성한다."""
    files = all_jsonl_files("articles") + all_jsonl_files("runs")
    if not files:
        return
    newest = max(os.path.getmtime(f) for f in files)
    if not os.path.exists(DB_PATH) or os.path.getmtime(DB_PATH) < newest:
        rebuild_db(verbose=False)


# ────────────────────────── 리포트 ──────────────────────────

def show_stats():
    conn = db_connect()
    tot = conn.execute("SELECT COUNT(*) c FROM articles").fetchone()["c"]
    if not tot:
        print("아카이브가 비어 있습니다. `python3 collector.py` 를 먼저 실행하세요.")
        return
    span = conn.execute("SELECT MIN(published_at) a, MAX(published_at) b FROM articles").fetchone()
    days = (datetime.fromisoformat(span["b"]) - datetime.fromisoformat(span["a"])).days + 1
    print(f"아카이브 {tot:,}건 / {span['a'][:10]} ~ {span['b'][:10]} ({days}일)\n")

    gate = yaml.safe_load(open(os.path.join(BASE, "lexicon.yaml")))["publish_gate"]
    ready = days >= gate["min_archive_days"]
    print(f"발행 게이트: 아카이브 {days}일 / 기준 {gate['min_archive_days']}일  "
          f"{'✅ 발행 가능' if ready else '⛔ 아직 발행 불가'}\n")

    print(f"{'매체':<10} {'전체':>6} {'자체생산':>7} {'전재':>5} {'추정시각':>7}")
    print("-" * 44)
    for r in conn.execute(
        "SELECT outlet, COUNT(*) n,"
        " SUM(syndicated_from IS NULL) own, SUM(syndicated_from IS NOT NULL) synd,"
        " SUM(published_estimated) est"
        " FROM articles GROUP BY outlet ORDER BY n DESC"):
        print(f"{r['outlet']:<10} {r['n']:>6} {r['own']:>7} {r['synd']:>5} {r['est']:>7}")

    gaps = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(minutes),0) m FROM gaps").fetchone()
    if gaps["n"]:
        print(f"\n⚠️ 수집 공백 {gaps['n']}회 / 누적 {gaps['m']}분 ({gaps['m']/60:.1f}시간)")
        for g in conn.execute("SELECT * FROM gaps ORDER BY id DESC LIMIT 5"):
            print(f"   {g['gap_start'][:16]} → {g['gap_end'][:16]}  {g['minutes']}분")
        print("   ※ 이 구간의 기사는 영구 유실. 커버리지 페이지에 공개할 것.")

    print(f"\n{'토픽':<12} {'전체':>6} {'갈등구조':>7} {'노이즈':>6} {'사건후보':>7}")
    print("-" * 44)
    for r in conn.execute(
        "SELECT topic, COUNT(*) n, SUM(has_conflict) c, SUM(is_noise) x,"
        " SUM(has_conflict=1 AND is_noise=0 AND syndicated_from IS NULL) cand"
        " FROM articles WHERE topic IS NOT NULL GROUP BY topic ORDER BY cand DESC"):
        print(f"{r['topic']:<12} {r['n']:>6} {r['c']:>7} {r['x']:>6} {r['cand']:>7}")
    conn.close()

def show_health():
    conn = db_connect()
    print("피드 건강 상태 — 최근 24시간 (수집 커버리지 공개용)\n")
    since = (datetime.now(KST) - timedelta(hours=24)).isoformat()
    print(f"{'매체':<10} {'섹션':<9} {'점검':>4} {'실패':>4} {'평균건수':>7}  상태")
    print("-" * 56)
    for r in conn.execute(
        "SELECT outlet, section, COUNT(*) n, SUM(status!='ok') bad, AVG(items) avg_items"
        " FROM feed_health WHERE checked_at >= ? GROUP BY outlet, section"
        " ORDER BY bad DESC, outlet", (since,)):
        rate = r["bad"] / r["n"] if r["n"] else 0
        mark = "✅ 정상" if rate == 0 else ("⚠️ 불안정" if rate < 0.5 else "🔴 장애")
        print(f"{r['outlet']:<10} {r['section']:<9} {r['n']:>4} {r['bad']:>4} {r['avg_items'] or 0:>7.0f}  {mark}")
    last = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        print(f"\n마지막 수집: {last['started_at'][:16]}  "
              f"피드 {last['feeds_ok']}/{last['feeds_ok']+last['feeds_err']}  신규 {last['new_articles']}건")
    conn.close()

def reclassify():
    """lexicon.yaml 변경 후 기존 아카이브의 topic/노이즈/지표를 다시 계산한다.
    제목만으로 산출되는 값이므로 재수집 없이 가능하다."""
    _, lex = load_config()
    normalize = build_normalizer(lex)
    classify = make_classifier(lex)
    evaluative = lex["markers"]["evaluative"]["terms"]
    conn = db_connect()
    rows = conn.execute("SELECT id, title, metrics FROM articles").fetchall()
    changed = 0
    for r in rows:
        tn = normalize(r["title"])
        topic, conflict, noise = classify(tn)
        own, quoted = voice_counts(tn, evaluative)
        m = json.loads(r["metrics"] or "{}")
        m["title_ev_own"], m["title_ev_quote"] = own, quoted
        cur = conn.execute(
            "UPDATE articles SET title_norm=?, topic=?, has_conflict=?, is_noise=?, metrics=?"
            " WHERE id=? AND (title_norm IS NOT ? OR topic IS NOT ? OR has_conflict IS NOT ?"
            "                 OR is_noise IS NOT ?)",
            (tn, topic, int(conflict), int(noise), json.dumps(m, ensure_ascii=False),
             r["id"], tn, topic, int(conflict), int(noise)))
        changed += cur.rowcount
    conn.commit(); conn.close()
    print(f"재분류 완료 — {len(rows):,}건 검사, {changed:,}건 갱신")


def main():
    ap = argparse.ArgumentParser(description="360news RSS 수집기")
    ap.add_argument("--stats", action="store_true", help="아카이브 현황")
    ap.add_argument("--health", action="store_true", help="피드 건강 상태")
    ap.add_argument("--dry-run", action="store_true", help="DB 기록 없이 수집만")
    ap.add_argument("--reclassify", action="store_true", help="사전 변경 후 기존 아카이브 재분류")
    ap.add_argument("--rebuild", action="store_true", help="JSONL에서 archive.db 재생성")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args()
    if a.rebuild:
        rebuild_db()
    elif a.reclassify:
        reclassify()
    elif a.stats:
        ensure_db(); show_stats()
    elif a.health:
        ensure_db(); show_health()
    else:
        run_once(dry_run=a.dry_run, verbose=not a.quiet)

if __name__ == "__main__":
    main()
