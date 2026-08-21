# 360news 수집기

한 사건에 대해 매체별로 어떻게 다르게 보도하는지를 **통계로** 보여주기 위한 뉴스 아카이브 수집기.
기사 본문은 저장하지 않는다. 제목·URL·발행시각·파생 수치만 보관하고, 독자는 아웃링크로 원문에 간다.

## 빠른 시작

```bash
pip3 install pyyaml
python3 collector.py            # 1회 수집
python3 collector.py --stats    # 아카이브 현황
python3 collector.py --health   # 피드 건강 상태
```

## 상시 수집 (30분 간격)

RSS 피드는 과거 **84분(프레시안) ~ 24시간**까지만 도달한다.
단발 수집으로는 "지난주 무엇을 보도했나"를 알 수 없으므로 상시 폴링이 필요하다.

macOS (launchd, 권장):
```bash
cp com.360news.collector.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.360news.collector.plist
```

Linux (cron):
```
*/30 * * * * /Users/han/dev/360news/run.sh
```

## 파일

| 파일 | 역할 |
|---|---|
| `collector.py` | 수집기 본체 |
| `sources.yaml` | 매체별 섹션 피드 URL, robots 상태, 실측 도달범위, 데이터 품질 이슈 |
| `lexicon.yaml` | 명명 대립쌍 사전, 판단어, 토픽 필터, 발행 게이트 |
| `scope.md` | 토픽 범위 결정과 근거 |
| `archive.db` | SQLite 아카이브 (git 제외) |

## 설계 결정

- **종합(total) 피드를 쓰지 않는다.** 섹션 편중이 심하다 — 조선일보 종합 피드 100건 중 정치 0건.
  이걸로 침묵 지도를 만들면 "조선일보가 침묵했다"는 허위 결론이 나온다.
- **본문 미저장.** 저작권법상 안전한 위치를 유지하고 트래픽은 원 매체로 보낸다.
- **전재 판별.** 연합·뉴시스 기사를 그대로 실은 것은 그 매체의 어휘로 집계하지 않는다.
- **발행 게이트.** 아카이브 14일 미만, 매체당 3건 미만이면 비율 지표를 공개하지 않는다.
  (`lexicon.yaml` §publish_gate)
- **"보도하지 않았다"라고 쓰지 않는다.** "우리 수집 범위에서 확인되지 않음"으로 쓴다.

## 사전을 고쳤을 때

```bash
python3 collector.py --reclassify
```
제목만으로 산출되는 값이므로 재수집 없이 전체 아카이브를 다시 분류한다.

## 수집 원칙

- `User-Agent` 에 연락처를 명시한다 (`collector.py` 의 `UA` 상수를 본인 것으로 바꿀 것)
- 피드 간 1초 간격, robots.txt 준수
- 노컷뉴스(전면 차단), 한국일보(AI 이용 명시적 금지)는 수집하지 않는다
