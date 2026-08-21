import json, re, yaml, collections
OUT="/private/tmp/claude-501/-Users-han-dev-360news/0993f0fd-744b-46ca-98ec-68e3392dacf5/scratchpad/v2"
LEX=yaml.safe_load(open("/Users/han/dev/360news/lexicon.yaml"))

rows=json.load(open(f"{OUT}/articles.json"))
seen=set(); arts=[]
for r in rows:
    k=(r["outlet"], r["title"])
    if k in seen: continue
    seen.add(k); arts.append(r)

# ── 정규화 적용 ──
def normalize(t):
    for canon, variants in LEX["normalize"]["표기"].items():
        for v in variants: t=t.replace(v, canon)
    for canon, variants in LEX["normalize"]["엔티티"].items():
        for v in variants: t=t.replace(v, canon)
    return t
for r in arts: r["ntitle"]=normalize(r["title"])

def terms_of(v):
    t=v["term"]; return t if isinstance(t,list) else [t]

# ── 축(axis) 적용: 검증된 것만 ──
print("="*80)
print("사전 검증 1 — 지시어 대립쌍이 실제로 매체를 가르는가")
print("="*80)
for ax in LEX["axes"]:
    if not ax.get("verified"): continue
    hits=collections.defaultdict(collections.Counter)
    for r in arts:
        for v in ax["variants"]:
            for term in terms_of(v):
                if term in r["ntitle"]:
                    hits[r["outlet"]][str(v["term"])+f"[{v['stance']}]"]+=1
    if not hits: continue
    print(f"\n▸ {ax['id']} — {ax['referent'][:46]}")
    labels=[]
    for v in ax["variants"]:
        disp = "/".join(terms_of(v))
        labels.append((str(v["term"])+f"[{v['stance']}]", f"{disp}({v['stance']})"))
    for o in sorted(hits, key=lambda x:-sum(hits[x].values())):
        cells=" ".join(f"{d}:{hits[o][k]}" for k,d in labels if hits[o][k])
        print(f"   {o:<10} {cells}")

# ── voice 지표 ──
print()
print("="*80)
print("사전 검증 2 — 판단어 자기목소리 비율 (정규화 후)")
print("="*80)
EV=LEX["markers"]["evaluative"]["terms"]
QS=re.compile(r"[‘'『「']([^’'』」']{1,40})[’'』」']|[“\"]([^”\"]{1,80})[”\"]")
def spans(t): return [(m.start(),m.end()) for m in QS.finditer(t)]
res=collections.defaultdict(lambda:[0,0])
for r in arts:
    t=r["ntitle"]; sp=spans(t)
    for w in EV:
        for m in re.finditer(re.escape(w), t):
            q=any(a<=m.start()<b for a,b in sp)
            res[r["outlet"]][1 if q else 0]+=1
gate=LEX["publish_gate"]["min_articles_per_outlet"]
print(f"{'매체':<10} {'자기':>4} {'인용':>4} {'비율':>7}   발행게이트(자체생산 {gate}건↑)")
for o in sorted(res, key=lambda x:-sum(res[x])):
    own,quo=res[o]; tot=own+quo
    ok = "✅ 공개가능" if tot>=gate else f"⛔ 표본부족({tot})"
    ratio=f"{100*own/tot:.0f}%" if tot else "-"
    print(f"{o:<10} {own:>4} {quo:>4} {ratio:>7}   {ok}")

# ── 발행 게이트 판정 ──
print()
print("="*80)
print("사전 검증 3 — 발행 게이트 실제 판정")
print("="*80)
g=LEX["publish_gate"]
ev=[r for r in arts if "이진숙" in r["ntitle"]]
byo=collections.Counter(r["outlet"] for r in ev)
n_out=len(byo); enough=[o for o,c in byo.items() if c>=g["min_articles_per_outlet"]]
print(f"  사건: 이진숙 5·18 논란")
print(f"  다룬 매체 수      : {n_out}  (기준 {g['min_outlets']}) {'✅' if n_out>=g['min_outlets'] else '❌'}")
print(f"  매체당 3건 이상   : {len(enough)}개 {enough}")
print(f"  아카이브 일수     : 1  (기준 {g['min_archive_days']}) ❌")
print(f"\n  ⛔ 최종 판정: 발행 불가 — 아카이브 부족. 비율 지표 비공개, 건수만 표기 가능")
