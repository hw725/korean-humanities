#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""KCI 코퍼스를 임베딩으로 의미가 가까운 논문끼리 묶고, 묶음마다 연도별 비중을 견준다.

kci_trend_analysis.py 의 주제 묶음은 자주 나온 낱말 하나를 씨앗으로 삼아, 같은 주제를 다른 낱말로 쓴
논문이 다른 묶음으로 갈라진다. 이 스크립트는 제목·키워드·초록 전체를 문장 임베딩으로 바꿔 가까운 논문끼리
묶는다. 묶음 이름은 붙이지 않는다 — 대표 논문·특징 낱말을 내놓고, 이름은 사람이나 Claude 가
`topic_labels.json` 에 적은 뒤 `--check-labels` 로 검사한다(인용한 KCI ID 가 그 묶음의 논문인지).

기본 모델은 수업 노트북에서 돌릴 수 있는 작은 다국어 모델이다. 더 큰 모델(`--model`)을 쓰면 묶음이 더
의미에 가까워질 수 있다 — 보고서가 쓴 모델을 밝힌다.

설치(이 스크립트만 필요): uv add sentence-transformers
사용:
  python kci_topic_embed.py --corpus corpus_2024-2025.jsonl --out-dir analysis
  python kci_topic_embed.py --out-dir analysis --check-labels
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

for _s in (sys.stdout, sys.stderr):  # CJK-TEXT-CONTRACT E3
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

DEFAULT_MODEL = "intfloat/multilingual-e5-small"
# e5 계열은 문서 앞에 "passage: " 를 붙여야 학습 때와 같은 조건이 된다
PREFIX = {"intfloat/": "passage: "}
MIN_PER_YEAR_FOR_CHANGE = 10  # 한 해에 이보다 적으면 늘었다·줄었다를 말하지 않는다


def _load_terms_module():
    p = Path(__file__).with_name("kci_trend_analysis.py")
    spec = importlib.util.spec_from_file_location("kci_trend_terms", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def read_corpus(path: Path) -> list[dict]:
    rows, seen = [], set()
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            kid = r.get("kci_id")
            if not kid or kid in seen or r.get("error"):
                continue
            seen.add(kid)
            rows.append(r)
    return rows


_CHECKS = None


def _checks():
    """행 검사는 kci_trend_analysis.py 와 같은 판정을 쓴다(수집기 kci_ingest.py 도 같은 기준)."""
    global _CHECKS
    if _CHECKS is None:
        _CHECKS = _load_terms_module()
    return _CHECKS


def resolve_period(since, until, rows, corpus_path=None):
    return _checks().resolve_period(since, until, rows, corpus_path)


def exclude_invalid_rows(rows: list[dict], since, until):
    """기간 밖 연도·목록 학술지와 다른 행을 뺀다. 2026-12-01: 동방한문학 논문 자리에 2009년 다른 학회지 논문이
    저장된 한 편 때문에 비중 표가 《2009 → 2025》가 되고 차이 열이 전부 비었다."""
    return _checks().exclude_invalid_rows(rows, since, until)


def paper_text(r: dict) -> str:
    kw = r.get("keywords") or []
    parts = [r.get("title") or "", " · ".join(kw) if isinstance(kw, list) else str(kw), r.get("abstract") or ""]
    return "\n".join(p for p in parts if p).strip()


def embed(texts: list[str], model_name: str):
    from sentence_transformers import SentenceTransformer  # 무거운 import 는 필요할 때만

    prefix = next((v for k, v in PREFIX.items() if model_name.startswith(k)), "")
    print(f"모델 불러오는 중: {model_name} (처음 한 번은 내려받느라 몇 분 걸립니다)", flush=True)
    model = SentenceTransformer(model_name, device="cpu")
    print(f"논문 {len(texts)}편의 문장 벡터를 만듭니다…", flush=True)
    return model.encode([prefix + t for t in texts], batch_size=32, normalize_embeddings=True,
                        show_progress_bar=False, convert_to_numpy=True)


def choose_k(vecs, k_min: int, k_max: int):
    from sklearn.cluster import KMeans
    from sklearn.metrics import silhouette_score

    best = None
    for k in range(k_min, k_max + 1):
        km = KMeans(n_clusters=k, n_init=10, random_state=0).fit(vecs)
        s = float(silhouette_score(vecs, km.labels_, metric="cosine"))
        print(f"  묶음 {k}개: 실루엣 {s:.3f}", flush=True)
        if best is None or s > best[1]:
            best = (k, s, km)
    return best


def distinctive_terms(groups: dict[int, list[dict]], tokenize, top: int = 8) -> dict[int, list[str]]:
    """묶음 안에서 자주, 다른 묶음보다 더 많이 나온 낱말(c-TF-IDF). 제목·키워드만 쓴다."""
    tf: dict[int, Counter] = {}
    df: Counter = Counter()
    for c, rows in groups.items():
        cnt: Counter = Counter()
        for r in rows:
            kw = r.get("keywords") or []
            text = (r.get("title") or "") + " " + (" ".join(kw) if isinstance(kw, list) else str(kw))
            cnt.update(set(tokenize(text)))
        tf[c] = cnt
        df.update(set(cnt))
    n = len(groups)
    out = {}
    for c, cnt in tf.items():
        size = max(1, len(groups[c]))
        scored = sorted(cnt.items(), key=lambda kv: (-(kv[1] / size) * math.log(1 + n / df[kv[0]]), kv[0]))
        out[c] = [t for t, v in scored if v >= 2][:top]
    return out


def analyze(args) -> int:
    import numpy as np

    rows = read_corpus(args.corpus)
    since, until, period_source = resolve_period(getattr(args, "since", None), getattr(args, "until", None),
                                                 rows, args.corpus)
    rows, excluded = exclude_invalid_rows(rows, since, until)
    if excluded:
        print(_checks().describe_excluded(excluded), flush=True)
    rows = [r for r in rows if paper_text(r)]
    if len(rows) < 20:
        print(f"논문이 {len(rows)}편뿐이라 묶을 수 없습니다(20편 이상 필요).")
        return 2
    years = sorted({str(r.get("year") or "") for r in rows if r.get("year")})
    vecs = embed([paper_text(r) for r in rows], args.model)
    k_max = max(args.k_min, min(args.k_max, len(rows) // 15))
    print(f"묶음 수를 고릅니다({args.k_min}～{k_max}개 가운데 실루엣이 가장 높은 것):", flush=True)
    k, sil, km = choose_k(vecs, args.k_min, k_max)

    terms_mod = _load_terms_module()
    groups: dict[int, list[dict]] = defaultdict(list)
    idx_by_cluster: dict[int, list[int]] = defaultdict(list)
    for i, (r, c) in enumerate(zip(rows, km.labels_)):
        groups[int(c)].append(r)
        idx_by_cluster[int(c)].append(i)
    terms = distinctive_terms(groups, terms_mod.tokenize)
    year_total = Counter(str(r.get("year")) for r in rows)

    clusters = []
    for c in sorted(groups, key=lambda c: -len(groups[c])):
        idx = idx_by_cluster[c]
        centroid = km.cluster_centers_[c] / (np.linalg.norm(km.cluster_centers_[c]) or 1)
        sims = vecs[idx] @ centroid
        order = [idx[j] for j in np.argsort(-sims)]
        by_year = Counter(str(rows[i].get("year")) for i in idx)
        share = {y: round(100 * by_year.get(y, 0) / year_total[y], 1) for y in years}
        change = None
        if len(years) >= 2:
            first, last = years[0], years[-1]
            if year_total[first] >= MIN_PER_YEAR_FOR_CHANGE and year_total[last] >= MIN_PER_YEAR_FOR_CHANGE:
                change = round(share[last] - share[first], 1)
        clusters.append({
            "id": f"T{len(clusters) + 1:02d}",
            "size": len(idx),
            "by_year": {y: by_year.get(y, 0) for y in years},
            "share_by_year_pct": share,
            "change_pp": change,
            "journals": dict(Counter(rows[i].get("journal") for i in idx).most_common()),
            "terms": terms.get(c, []),
            "representatives": [
                {"kci_id": rows[i]["kci_id"], "title": rows[i].get("title"), "journal": rows[i].get("journal"),
                 "year": rows[i].get("year"), "authors": rows[i].get("authors") or []}
                for i in order[: args.representatives]
            ],
            "members": [rows[i]["kci_id"] for i in order],
        })

    args.out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"corpus": str(args.corpus), "papers": len(rows), "years": years,
            "papers_by_year": {y: year_total[y] for y in years}, "model": args.model,
            "k": k, "silhouette_cosine": round(sil, 3), "text": "title + keywords + abstract",
            "verification_scope": "abstract-only",
            "period": _checks().format_period(since, until) or None, "period_source": period_source or None,
            "excluded": [{"kci_id": r.get("kci_id"), "reasons": why} for r, why in excluded]}
    (args.out_dir / "topic_clusters.json").write_text(
        json.dumps({"meta": meta, "clusters": clusters}, ensure_ascii=False, indent=1), encoding="utf-8")
    with (args.out_dir / "topic_assignments.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["topic", "kci_id", "year", "journal", "title"])
        by_id = {r["kci_id"]: r for r in rows}
        for cl in clusters:
            for kid in cl["members"]:
                r = by_id[kid]
                w.writerow([cl["id"], kid, r.get("year"), r.get("journal"), r.get("title")])
    labels = args.out_dir / "topic_labels.json"
    if not labels.exists():
        labels.write_text(json.dumps(
            {cl["id"]: {"name": "", "summary": "", "cited": []} for cl in clusters},
            ensure_ascii=False, indent=1), encoding="utf-8")
    write_report(args.out_dir / "topic_report.md", meta, clusters, None)
    print(f"묶음 {k}개 (실루엣 {sil:.3f}) → {args.out_dir / 'topic_clusters.json'}, topic_report.md")
    print(f"다음: 묶음마다 이름을 {labels} 에 적고 --check-labels 로 검사합니다.")
    return 0


def write_report(path: Path, meta: dict, clusters: list[dict], labels: dict | None) -> None:
    years = meta["years"]
    two = len(years) >= 2
    span = f"{years[0]}–{years[-1]}" if two else (years[0] if years else "?")
    L = ["---", "verification_scope: abstract-only", f"model: {meta['model']}", "---", "",
         f"# {span} KCI 의미 기반 주제 묶음" + (" — 연도 비교" if two else " — 한 해 현황"), "",
         "## 읽기 전에", "",
         f"- 논문 {meta['papers']}편(" + ", ".join(f"{y}년 {n}편" for y, n in meta["papers_by_year"].items())
         + ")의 제목·키워드·초록을 문장 임베딩으로 바꿔, 가까운 것끼리 "
         f"{meta['k']}묶음으로 나눴다(KMeans, 실루엣 {meta['silhouette_cosine']}).",
         f"- 모델은 `{meta['model']}` — 수업용 작은 모델이다. 더 큰 임베딩 모델을 쓰면 묶음이 의미에 더 가까워질 수 있다.",
         "- 초록 기반이다. 원문을 읽기 전에는 주제·대표 논문 모두 《후보》다.",
         *_excluded_lines(meta),
         ("- 연도 비교는 두 시점의 비중 차이다. 추세선이 아니며, 한 해 편수 차이가 작으면 우연일 수 있다."
          if two else "- 한 해만 있어 늘었다·줄었다는 말할 수 없다. 이 문서는 그해의 현황이다."), ""]
    if two:
        L += [f"## 비중 변화 ({years[0]} → {years[-1]})", "",
              "| 묶음 | 이름 | 편수 | " + " | ".join(f"{y} 비중" for y in years) + " | 차이(%p) |",
              "|---|---|---|" + "---|" * len(years) + "---|"]
        for cl in sorted(clusters, key=lambda c: -(c["change_pp"] or 0)):
            name = (labels or {}).get(cl["id"], {}).get("name") or "(이름 전)"
            ch = "—" if cl["change_pp"] is None else f"{cl['change_pp']:+.1f}"
            L.append(f"| {cl['id']} | {name} | {cl['size']} | "
                     + " | ".join(f"{cl['share_by_year_pct'][y]}%" for y in years) + f" | {ch} |")
        L.append("")
    L += ["## 묶음별 대표 논문 후보", ""]
    for cl in clusters:
        lab = (labels or {}).get(cl["id"], {})
        L.append(f"### {cl['id']} {lab.get('name') or '(이름 전)'} — {cl['size']}편")
        if lab.get("summary"):
            L.append("")
            L.append(lab["summary"])
        L += ["", "특징 낱말: " + (", ".join(cl["terms"]) or "—"), ""]
        for p in cl["representatives"]:
            au = ", ".join(p["authors"][:3])
            L.append(f"- 「{p['title']}」, {au}, 『{p['journal']}』, {p['year']} (KCI {p['kci_id']})")
        L.append("")
    path.write_text("\n".join(L), encoding="utf-8")


def _excluded_lines(meta: dict) -> list[str]:
    ex = meta.get("excluded") or []
    if not ex:
        return []
    period = meta.get("period") or "?"
    parts = [f"{e.get('kci_id')}({'; '.join(e.get('reasons') or [])})" for e in ex[:10]]
    more = f" 외 {len(ex) - 10}편" if len(ex) > 10 else ""
    return [f"- 기간({period}) 밖이거나 받은 내용이 목록의 학술지와 다른 행 {len(ex)}편을 뺐다: "
            + ", ".join(parts) + more + ". 수집 명령을 다시 보내면 이런 행을 다시 받아 바로잡는다."]


def check_labels(args) -> int:
    data = json.loads((args.out_dir / "topic_clusters.json").read_text(encoding="utf-8"))
    labels = json.loads((args.out_dir / "topic_labels.json").read_text(encoding="utf-8"))
    clusters = {c["id"]: c for c in data["clusters"]}
    problems = []
    for cid, cl in clusters.items():
        lab = labels.get(cid)
        if not lab or not str(lab.get("name", "")).strip():
            problems.append(f"{cid}: 이름이 비어 있다")
            continue
        cited = lab.get("cited") or []
        if not cited:
            problems.append(f"{cid}: 근거로 든 논문(cited)이 없다")
        members = set(cl["members"])
        for kid in cited:
            if kid not in members:
                problems.append(f"{cid}: {kid} 는 이 묶음의 논문이 아니다")
    for cid in labels:
        if cid not in clusters:
            problems.append(f"{cid}: 없는 묶음이다")
    if problems:
        print(f"검사 실패 {len(problems)}건:")
        for p in problems:
            print("  - " + p)
        return 1
    write_report(args.out_dir / "topic_report.md", data["meta"], data["clusters"], labels)
    print(f"검사 통과: 묶음 {len(clusters)}개 모두 이름과 근거 논문이 있다 → topic_report.md 에 반영")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="KCI 코퍼스 의미 기반 주제 묶음(임베딩)")
    ap.add_argument("--corpus", type=Path)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"임베딩 모델(기본 {DEFAULT_MODEL})")
    ap.add_argument("--k-min", type=int, default=6)
    ap.add_argument("--k-max", type=int, default=14)
    ap.add_argument("--representatives", type=int, default=5)
    ap.add_argument("--since", type=int, help="대상 기간 첫 해. 없으면 코퍼스 파일 이름(corpus_2024-2025.jsonl)에서 읽는다")
    ap.add_argument("--until", type=int, help="대상 기간 끝 해")
    ap.add_argument("--check-labels", action="store_true", help="topic_labels.json 을 검사하고 보고서에 반영")
    a = ap.parse_args(argv)
    if a.check_labels:
        return check_labels(a)
    if not a.corpus:
        ap.error("--corpus 가 필요합니다")
    return analyze(a)


if __name__ == "__main__":
    sys.exit(main())
