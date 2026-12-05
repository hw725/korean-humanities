---
name: kci-korean-studies-trends
description: "KCI에서 연도×분야 코퍼스를 모아 주제 클러스터·대표 논문 후보·학술지 분포가 붙은 동향 보고서를 만든다. 《KCI 동향 코퍼스》·《연도별 전공별 동향 보고서》처럼 학술지 전수조사가 필요할 때 쓴다(API 키 불필요)."
metadata:
  version: 2.3.2
  category: academic-research
  suite: korean-humanities
  tier: portable
  share: kci-korean-studies-trends
---

# KCI Korean Studies Trends

## 완료 조건

- 코퍼스: 요청한 연도×분야의 JSONL이 있고, 행마다 KCI ID·제목·학술지·연도가 있으며, 같은 인자로 **재실행해도** 중복 행이 늘지 않는다.
- 보고서: frontmatter에 `verification_scope: abstract-only`가 있고, 논문 언급마다 제목·저자·학술지·연도·KCI ID가 붙어 있으며, 코퍼스에 없는 학술지·논문·수치가 없다.
- 위 조건의 기계 판정은 원본 저장소(hw725/claude-skills) `tests/test_kci_ingest_corpus_resume.py`다.

기억이 아니라 **자기 코퍼스**로 동향 보고서를 만든다. 스크립트·저널 프로파일이 전부
이 스킬에 동봉돼 있어(2026-08-26 이식) 별도 파이프라인 없이 동작한다 — 코퍼스는
각자 수집한다. 필요한 세부 분야가 사람마다 다르기 때문이다.

## 사용자 설정 지점 (이식의 핵심)

| 설정 | 무엇 | 기본값 |
|---|---|---|
| **저널 프로파일** | 어떤 학술지를 어떤 전공(field)으로 묶는지 — **이 스킬의 핵심 설정**. 손으로 고치지 않고 `scripts/kci_add_journal.py`로 만들고 추가한다(아래 《분야 하나로 시작하기》). 동봉: `assets/kci_korean_studies_journals_6fields.json`(한국학 6분야 141종, 2026-11-29 KCI 실측, 모두 sereId) · 그 분야별 파일 `assets/profiles/<분야>.json` · 옛 `assets/kci_korean_studies_journals.json`(47종) | 동봉 47종 |
| `KCI_TRENDS_DIR` (환경변수) | 코퍼스·큐·보고서가 쌓이는 작업 루트 | cwd의 `kci-trends/` |
| `--sleep` | KCI 요청 간격(초) — 수집 에티켓상 줄이지 않는다 | 스크립트 기본 |
| `--citation-lag-years` | 인용수 사용 하한(발행 후 N년 — 최신 논문 인용수는 무의미) | 2 |
| (선택) `--inbox` / `KCI_VAULT_NAME` | Obsidian vault 노트 적재 — **명시할 때만 켜짐**, 동향 용도에는 불필요 | 꺼짐 |

API 키 불필요 — 공개 검색 페이지를 수집한다. **robots 고지**: KCI의 robots.txt는
전면 Disallow라, robots를 준수하면 이 수집 자체가 불가능하다. 스크립트는 요청 간격
(sleep)·소규모 개인 연구 범위를 지키는 조건으로 `--no-robots-check`를 쓰며, 그 판단과
책임은 사용자에게 있다 — 대량·상업적 수집에는 쓰지 않는다. LLM 호출은 어떤 스크립트에도 없다.

## Grounding Rules

- 학술지·주제·논문·인용수·동향 주장을 지어내지 않는다 — 코퍼스에 없으면 없다.
- KCI 메타데이터·초록·키워드는 검증 layer가 아니다. 서지 사실(저자·연도·권호)의 확인에만 쓰고, 보고서·노트는 `verification_scope: abstract-only`만 명시한다(보류 상태 필드는 두지 않는다). 초록 산출물은 vault의 wiki 밖에 두고 wiki 근거로 인용하지 않는다.
- 원문 PDF를 읽기 전에는 주제·대표 논문을 《후보》라고 부른다.
- 논문 개별 언급에는 최소 제목·저자·학술지·연도·KCI ID를 붙인다.
- 인용수는 발행 연도가 `citation-lag-years`(기본 2년) 이상 지난 논문에만 적용한다.

## Workflow

### 0. 한 줄 호출로 시작한다

“2025년 hanmun 분야 동향 코퍼스 만들어 보고서 내줘”처럼 **연도·분야만 지정하면** 이 스킬이
아래 1→3을 대신 실행한다. 프로파일에 없는 분야면 아래 《분야 하나로 시작하기》로 내 목록부터 만든다.

### 분야 하나로 시작하기 (내 학술지 목록)

동봉 141종의 분야별 파일 가운데 하나로 내 목록을 만들고, 필요한 학술지를 이름으로 추가한다. 분야는 이름(국어학)이나 키(korean_language) 모두 된다.

| 분야 | 키 | 종수 |
|---|---|---|
| 한국사 | `korean_history` | 30 |
| 국문학(고전·현대·어문 종합) | `korean_literature` | 40 |
| 국어학 | `korean_language` | 16 |
| 한문학 | `hanmun` | 16 |
| 기타 한국학 | `korean_studies` | 23 |
| 국어교육 | `korean_language_education` | 16 |

```bash
py -3 ${SKILL_DIR}/scripts/kci_add_journal.py --start 국어학 --profile kci-trends/my_journals.json
py -3 ${SKILL_DIR}/scripts/kci_add_journal.py "한국어 의미학" --profile kci-trends/my_journals.json --no-robots-check
py -3 ${SKILL_DIR}/scripts/kci_add_journal.py --sere-id 001498 --profile kci-trends/my_journals.json --no-robots-check
py -3 ${SKILL_DIR}/scripts/kci_add_journal.py --list --profile kci-trends/my_journals.json
```

- 추가는 KCI에서 이름이 똑같은 학술지를 찾아 sereId·발행기관을 채우고, 권호 페이지에서 2021–2025 논문 표본 1편을 확인한 뒤에만 넣는다(`--since`·`--until`로 범위를 바꾼다). `--dry-run`은 찾아서 보여 주기만 한다.
- 이름이 정확히 맞지 않거나 같은 이름이 여럿이면 검색에 잡힌 학술지를 한 줄씩(`--sere-id`·이름·발행기관·검색에 잡힌 논문 수) 보여 주고 멈춘다. 맞는 줄의 `--sere-id 000000` 부분을 학술지 이름 대신 넣어 다시 실행한다. 띄어 쓴 낱말 하나(「의미학」, 한자 「大東漢文學」)로도 찾는다 — KCI 검색은 낱말 단위라 「대동한문」처럼 낱말 앞부분만 주면 잡히지 않는다(2026-12-01 실측).
- `--sere-id`만 주면 이름 검색을 건너뛰고 학술지 페이지에서 이름을, 표본 논문에서 발행기관을 읽는다. sereId는 KCI 학술지 페이지 주소의 `sereId=` 뒤 숫자다 — 손으로 찾으려면 KCI 첫 화면 위 메뉴 「학술지 검색」을 누르고(1번), 학술지 이름을 넣어 검색한 뒤, 결과의 학술지 이름을 누르면(2번) 학술지 상세 화면 주소창에 `poCitaView.kci?sereId=001498&from=sereDetail`처럼 보인다. 화면 본문에는 sereId가 없다. 웹사이트 학술지 검색도 낱말 단위라 「대동한문」은 0건, 「대동한문학」은 1건이다(2026-12-01 실측).
- 내 목록에 분야가 하나면 `--field`를 생략한다. 목록에 없는 새 분야는 `--field 유학 --new-field`.
- 고치기 전 판은 `<목록>.json.bak`에 남는다.

내 목록으로 5년을 한 번에 받고(`--per-journal-max 0` = 제한 없음), 나중에 추가한 학술지만 받을 때는 `--journal-sere-id`를 붙인다:

```bash
py -3 ${SKILL_DIR}/scripts/kci_ingest.py --journal-profile kci-trends/my_journals.json --since 2021 --until 2025 --per-journal-max 0 --dry-run --corpus-out kci-trends/my_2021-2025_corpus.jsonl --no-robots-check
py -3 ${SKILL_DIR}/scripts/kci_ingest.py --journal-profile kci-trends/my_journals.json --journal-sere-id 000626 --since 2021 --until 2025 --per-journal-max 0 --dry-run --corpus-out kci-trends/my_2021-2025_corpus.jsonl --no-robots-check
```

소요(2026-11-29 실측 요청당 2.06초로 어림): 학술지 하나 5년 약 6분, 분야 하나 5년 1.3시간(한문학)～4.4시간(국문학). 끊기면 같은 명령을 다시 돌리면 이어 받는다.

### 1. 코퍼스 수집 (연도 × 분야 샤드)

`${SKILL_DIR}` = 이 스킬 디렉터리. (macOS/Linux는 `py -3` 대신 `python3`.)

```bash
py -3 ${SKILL_DIR}/scripts/kci_ingest.py --journal-profile --journal-field hanmun \
    --year 2025 --dry-run --corpus-out kci-trends/kci_2025_hanmun_corpus.jsonl --no-robots-check
```

- `--journal-profile`(값 없이) = 동봉 기본 프로파일. 사본 경로를 주면 그것을 쓴다.
- `--dry-run`이 핵심 — vault 적재 없이 코퍼스 JSONL만 쓴다.
- **프로파일 항목에 `kci_sere_id`를 적으면 그 학술지 권호 페이지에서 논문 목록을 받는다**(기본 `--journal-source auto`). 학술지명 검색은 부분일치에 300건 상한이라 이름이 짧은 학술지가 다른 학술지 논문에 밀려 덜 잡힌다(2025 실측: 「한글」 검색 8편 / 권호 33편). `kci_sere_id`가 없으면 검색을 쓰고, `--journal-source search`는 언제나 검색이다. 이름이 같아도 `kci_sere_id`가 다르면 다른 학술지로 둘 다 수집한다.
- 체크포인트 내장(`.queue/`) — 끊겨도 재실행하면 이어서 받는다. 코퍼스 수집(`--dry-run --corpus-out`)은 **노트 생성과 별개로, 지금 쓰는 코퍼스 파일에 이미 있는 행**을 받은 것으로 친다 — 같은 파일로 다시 돌리면 이어 받고, 파일을 지우거나 새 이름을 주면 처음부터 채운다. 행이 곧 완료 기록이므로 중간에 끊겨도 쓴 데까지가 완료이고, 재실행이 같은 논문을 다시 요청해 중복 행을 더하지 않는다. 수집 창을 닫아 마지막 줄이 반쯤 쓰였으면 그 줄은 받은 것으로 치지 않아 다시 받고, 새 행은 줄을 바꿔 그 아래에 쓴다. 깨진 줄은 분석기 둘(`kci_trend_analysis.py`·`kci_topic_embed.py`)이 건너뛰고, `kci_trend_analysis.py`는 건너뛴 줄 수를 보고서 「조사 범위」에 적는다. 노트 체크포인트와 독립이라 코퍼스를 받아 둔 논문도 나중에 `--dry-run` 없이 돌리면 노트가 만들어지고, 이미 노트가 있는 논문도 코퍼스에는 들어간다.
- **받은 내용 검사**: 상세 페이지가 밝힌 논문 ID(`hdnArtiId`)·학술지 sereId(「이 학술지 논문 검색」 링크)를 코퍼스 행에 `kci_page_arti_id`·`kci_page_sere_id`로 남기고, ID가 요청과 다르거나 학술지가 목록의 학술지와 다르거나 연도가 `--since`·`--until` 밖이면 저장하지 않고 쉬었다가 다시 받는다. 끝내 안 되면 실패로 남기고 마지막 요약에 ID와 사유를 적는다(2026-12-01: KCI가 동방한문학 논문 자리에 2009년 다른 학회지 논문의 내용을 돌려줬다). 같은 명령을 다시 보내면 이미 코퍼스에 있는 행 가운데 이 검사에 걸리는 행은 받은 논문으로 치지 않고 다시 받아 그 행을 바꿔 쓴다.
- 논문 목록이 0편인 학술지는 목록을 받는 자리에서 경고하고 마지막 요약에도 적는다 — sereId가 틀렸거나 그 기간에 발행이 없는 경우다.
- 일시 오류(연결·시간 초과·429·5xx)는 쉬었다가 다시 시도한다. 그래도 받지 못한 논문이 연달아 5편이면 KCI가 이 인터넷의 요청을 막고 있다고 보고 남은 논문에 요청하지 않고 멈춘다 — 강의실처럼 여럿이 같은 IP로 받을 때 생길 수 있다. 10분쯤 뒤 같은 명령을 다시 보내면 받은 논문은 건너뛰고 이어 받는다.
- **소요 시간 고지**: 분야 하나·한 해 전수는 저널 수 × 논문 수 × sleep으로 수십 분,
  다년 전분야 전수는 며칠 단위다. `--per-journal-max`·`--journal-scan-max`로
  표본 수집부터 시작한다. 실측(2026-08-26): hanmun 11저널 × 저널당 최대 2편
  (`--per-journal-max 2`) → 총 18편, 수 분.

### 2. (다년/다분야일 때) 샤드 병합

```bash
py -3 ${SKILL_DIR}/scripts/kci_merge_year_corpus.py --year 2025
```

샤드를 손으로 이어붙이지 않는다 — 중복 제거·프로파일 정합은 병합기가 한다.

### 3. 분석·보고서

```bash
py -3 ${SKILL_DIR}/scripts/kci_trend_analysis.py \
    --corpus kci-trends/kci_2025_hanmun_corpus.jsonl --year 2025 --field hanmun \
    --out-dir kci-trends --report kci-trends/2025_hanmun_trend.md
```

산출: 분야·세부분야·학술지·주제 CSV + 토픽 클러스터 JSON + 대표 논문 후보 +
Markdown 보고서(frontmatter에 `verification_scope: abstract-only` 명시).
`--field`를 빼면 전분야 종합 보고서.

대상 기간은 `--since`·`--until`(없으면 `--year`, 코퍼스에 적힌 수집 기간, `--window-label`, 코퍼스 파일 이름 `corpus_2024-2025` 순으로 읽는다)이다. 기간 밖 연도이거나 받은 내용이 목록의 학술지와 다른 행은 빼고 세며, 몇 편을 왜 뺐는지 「조사 범위」에 적는다. 「0건 또는 미수집 후보」는 학술지 이름이 아니라 sereId로 견준다(KCI 표기 漢文學報와 목록 이름 한문학보가 달라도 같은 학술지).

이 보고서는 대상 기간을 **한 덩어리로 센 분포**다. 여러 해를 넣어도 연도별 변화(동향)는 나오지 않으므로 《동향》이라 부르지 않는다.

### 4. (선택) 의미 기반 주제 묶음과 연도 비교

```bash
uv add sentence-transformers          # 이 단계만 필요(torch CPU판 포함 설치 후 약 0.9 GB)
uv run python ${SKILL_DIR}/scripts/kci_topic_embed.py --corpus corpus_2024-2025.jsonl --out-dir analysis
# analysis/topic_labels.json 에 묶음마다 name·summary·cited(그 묶음의 KCI ID)를 적은 뒤
uv run python ${SKILL_DIR}/scripts/kci_topic_embed.py --out-dir analysis --check-labels
```

- 제목·키워드·초록을 문장 임베딩(기본 `intfloat/multilingual-e5-small`, 처음 한 번 약 0.5 GB 내려받음)으로 바꿔 KMeans로 묶는다. 묶음 수는 실루엣이 가장 높은 값, `random_state=0`이라 같은 입력이면 같은 묶음이다.
- 기간(`--since`·`--until`, 없으면 코퍼스 파일 이름) 밖 연도이거나 받은 내용이 목록의 학술지와 다른 행은 빼고 묶으며, 몇 편을 왜 뺐는지 「읽기 전에」에 적는다.
- 두 해 이상이면 묶음별로 해마다 차지하는 비중과 그 차이(%p)를 낸다. 두 시점 비교이지 추세선이 아니며, 한 해 편수가 10편 미만이면 차이를 내지 않는다. 한 해뿐이면 《현황》만 쓴다.
- 묶음 이름은 붙이지 않는다 — 대표 논문·특징 낱말을 보고 사람이나 Claude가 적고, `--check-labels`가 빈 이름·근거 없음·다른 묶음 논문 인용을 잡는다.
- 기본 모델은 수업 노트북용 작은 모델이다. `--model`로 더 큰 다국어 임베딩 모델을 주면 묶음이 의미에 더 가까워질 수 있다.

## 알려진 한계

- 초록·키워드 기반이다 — 본문을 읽은 분석이 아니다. 보고서가 그 사실을 스스로 밝힌다.
- 프로파일에 없는 학술지는 존재하지 않는 것과 같다 — 커버리지는 프로파일 편집 품질에 비례한다.
- `kci_sere_id`가 없는 학술지는 KCI 검색 화면 기준이라 등재 지연·검색 누락이 있을 수 있다(0-result 저널은 보고서 residual risk에 기록).

## Related

- `kci-citation-network` (같은 마켓플레이스) — 동향이 넓게 훑는다면 인용망은 깊게 잇는다.
- `academic-research-workflow` — 동향 보고서에서 연구사 서술로 넘어갈 때.
