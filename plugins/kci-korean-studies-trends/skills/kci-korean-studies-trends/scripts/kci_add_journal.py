#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""내 학술지 목록(프로파일 JSON) 만들기·학술지 더하기 — JSON 을 손으로 고치지 않게 한다.

  1) 분야 하나로 시작:   kci_add_journal.py --start 국어학 --profile kci-trends/my_journals.json
  2) 학술지 더하기:      kci_add_journal.py "한국어학" --profile kci-trends/my_journals.json --no-robots-check
  3) 목록 보기:          kci_add_journal.py --list --profile kci-trends/my_journals.json

더하기는 KCI 에서 학술지명 정확일치를 찾아 sereId·발행기관을 채우고, 학술지 권호 페이지에서 연도 범위(기본 2021–2025)
논문이 실제로 있는지 표본 1편으로 확인한 뒤에만 넣는다. 이름이 같은 학술지가 여럿이면 후보를 보여 주고
--sere-id 로 고르게 한다. 분야는 목록에 분야가 하나뿐이면 그 분야, 아니면 --field 로 준다(키·이름 모두 된다).
목록에 없는 새 분야는 --new-field 와 함께 이름을 준다.

종료 코드: 0 = 더함·이미 있음·만듦, 1 = 찾지 못함·범위 논문 없음, 2 = 고를 것이 있음·잘못된 사용
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import shutil
import sys
from pathlib import Path
from typing import Optional

for _stream in (sys.stdout, sys.stderr):  # CJK-TEXT-CONTRACT E3
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kci_ingest as k  # noqa: E402

ASSETS = Path(__file__).resolve().parent.parent / "assets"
COMBINED_PROFILE = ASSETS / "kci_korean_studies_journals_6fields.json"
FIELD_PROFILE_DIR = ASSETS / "profiles"


def read_profile(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("journals"), list):
        raise SystemExit(f"학술지 목록 형식이 아닙니다(journals 배열 없음): {path}")
    data.setdefault("field_definitions", {})
    return data


def write_profile(path: Path, data: dict) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))  # 바로 앞 판 하나
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def field_key(data: dict, value: str) -> Optional[str]:
    """키 또는 이름 → 이 목록의 field 키. 없으면 None."""
    value = k.clean_text(value)
    defs = {**k.BUILTIN_FIELD_LABELS, **data.get("field_definitions", {})}
    present = {k.clean_text(str(j.get("field") or "")) for j in data["journals"]} | set(data.get("field_definitions", {}))
    if value in present:
        return value
    for key, label in defs.items():
        if k.clean_text(label) == value and key in present:
            return key
    return None


def label_of(data: dict, key: str) -> str:
    return {**k.BUILTIN_FIELD_LABELS, **data.get("field_definitions", {})}.get(key, key)


def cmd_start(field: str, out: Path) -> int:
    if out.exists():
        print(f"이미 있습니다: {out} — 덮어쓰지 않습니다. 다른 --profile 경로를 주거나 그 파일에 학술지를 더하세요.")
        return 2
    combined = read_profile(COMBINED_PROFILE)
    key = field_key(combined, field)
    if not key:
        have = ", ".join(f"{v}({kk})" for kk, v in combined["field_definitions"].items())
        print(f"분야 '{field}'를 찾지 못했습니다. 고를 수 있는 분야: {have}")
        return 2
    src = FIELD_PROFILE_DIR / f"{key}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, out)
    n = len(read_profile(out)["journals"])
    print(f"{label_of(combined, key)} {n}종으로 내 목록을 만들었습니다: {out}")
    return 0


def cmd_list(path: Path) -> int:
    data = read_profile(path)
    by = collections.defaultdict(list)
    for j in data["journals"]:
        by[j.get("field", "")].append(j)
    for key, items in by.items():
        print(f"## {label_of(data, key)} ({len(items)}종)")
        for j in items:
            print(f"- {j.get('name')} | {j.get('source_subfield', '')} | {j.get('publisher', '')} | sereId {j.get('kci_sere_id', '')}")
    return 0


def find_candidates(client, name: str, since: int, until: int) -> tuple[dict[str, dict], list[str]]:
    """SERE_NM 검색에서 학술지명 정확일치 후보(sereId 별)와, 없을 때 참고할 부분일치 이름."""
    hits = k.search_kci(client, name, 300, since, "SERE_NM", until=until)
    want = k.journal_accepted_keys(name)
    exact: dict[str, dict] = {}
    near: list[str] = []
    for a in hits:
        if k.journal_candidate_keys(a.journal) & want:
            c = exact.setdefault(a.sere_id, {"sere_id": a.sere_id, "title": a.journal, "publisher": a.publisher, "n": 0})
            c["n"] += 1
        elif a.journal and a.journal not in near:
            near.append(a.journal)
    return exact, near[:10]


def cmd_add(args, client) -> int:
    path: Path = args.profile
    if not path.exists():
        print(f"내 목록이 없습니다: {path} — 먼저 --start <분야> 로 만드세요.")
        return 2
    data = read_profile(path)
    fields = {k.clean_text(str(j.get("field") or "")) for j in data["journals"]} - {""}
    if args.new_field:
        key = k.clean_text(args.field or "")
        if not key:
            print("--new-field 에는 --field <새 분야 이름> 이 필요합니다.")
            return 2
        data["field_definitions"].setdefault(key, key)
    elif args.field:
        key = field_key(data, args.field)
        if not key:
            have = ", ".join(f"{label_of(data, f)}({f})" for f in sorted(fields))
            print(f"분야 '{args.field}'가 내 목록에 없습니다. 있는 분야: {have}. 새 분야면 --new-field 를 함께 주세요.")
            return 2
    elif len(fields) == 1:
        key = next(iter(fields))
    else:
        print("내 목록에 분야가 여럿이라 --field 로 분야를 정해야 합니다.")
        return 2

    exact, near = find_candidates(client, args.name, args.since, args.until)
    if args.sere_id:
        sid = args.sere_id.strip()
        cand = exact.get(sid) or next((c for s, c in exact.items() if k.sere_id_key(s) == k.sere_id_key(sid)), None)
        if cand is None:  # 검색 상한에 밀려 안 잡혔을 수 있다 — 학술지 페이지에서 이름을 읽는다
            page = client.get(f"{k.SERE_PAGE_URL}?sereId={sid}", referer=k.KCI_SEARCH_URL)
            title = k.parse_sere_title(page)
            if not title:
                print(f"sereId {sid} 학술지 페이지에서 학술지 이름을 읽지 못했습니다.")
                return 1
            cand = {"sere_id": sid, "title": title, "publisher": args.publisher or "", "n": 0}
    elif not exact:
        print(f"이름이 {args.name} 그대로인 학술지를 {args.since}–{args.until} KCI 검색에서 찾지 못했습니다.")
        if near:
            print("비슷한 이름(검색에 잡힌 학술지): " + ", ".join(near))
        print("KCI 표기 그대로 다시 주거나, 학술지 페이지 주소의 sereId 를 --sere-id 로 주세요.")
        return 1
    elif len(exact) > 1:
        print(f"이름이 {args.name}인 학술지가 {len(exact)}개 있습니다. --sere-id 로 하나를 고르세요:")
        for c in exact.values():
            print(f"  --sere-id {c['sere_id']}  {c['title']} | {c['publisher']} | 검색에 잡힌 논문 {c['n']}편")
        return 2
    else:
        cand = next(iter(exact.values()))

    for j in data["journals"]:
        if k.sere_id_key(j.get("kci_sere_id")) == k.sere_id_key(cand["sere_id"]):
            print(f"이미 목록에 있습니다: {j.get('name')} ({label_of(data, j.get('field', ''))}, sereId {j.get('kci_sere_id')})")
            return 0
    sample = k.list_sere_articles(client, cand["sere_id"], per_journal_max=1, since=args.since, until=args.until)
    if not sample:
        print(f"{cand['title']}(sereId {cand['sere_id']}): 권호 페이지에 {args.since}–{args.until} 논문이 없어 넣지 않았습니다.")
        return 1
    s = sample[0]
    item = {
        "name": cand["title"], "field": key, "priority": 1, "source_category": label_of(data, key),
        "source_subfield": args.subfield or label_of(data, key), "publisher": cand["publisher"] or args.publisher or "",
        "kci_sere_id": cand["sere_id"], "kci_verified": True, "kci_verified_at": dt.date.today().isoformat(),
        "kci_sample": {"kci_id": s.kci_id, "journal": cand["title"], "title": s.title, "year": s.year},
        "added_by": "kci_add_journal",
    }
    if k.journal_match_key(args.name) != k.journal_match_key(cand["title"]):
        item["aliases"] = [args.name]
    print(f"더할 학술지: {item['name']} | {item['publisher']} | sereId {item['kci_sere_id']} | 분야 {item['source_category']}")
    print(f"  표본: {s.year} {s.title} ({s.kci_id})")
    if args.dry_run:
        print("--dry-run: 목록은 바꾸지 않았습니다.")
        return 0
    data["journals"].append(item)
    write_profile(path, data)
    print(f"더했습니다 — 내 목록 {len(data['journals'])}종: {path}")
    print("이 학술지만 받으려면 수집 명령에 다음을 붙이세요: --journal-sere-id " + str(item["kci_sere_id"]))
    return 0


def main(argv: Optional[list[str]] = None, client=None) -> int:
    p = argparse.ArgumentParser(description="내 KCI 학술지 목록 만들기·학술지 더하기")
    p.add_argument("name", nargs="?", help="더할 학술지 이름(KCI 표기)")
    p.add_argument("--profile", type=Path, required=True, help="내 학술지 목록 JSON 경로")
    p.add_argument("--start", metavar="분야", help="동봉 141종 가운데 이 분야 학술지로 내 목록을 새로 만든다")
    p.add_argument("--list", action="store_true", help="내 목록을 분야별로 보여 준다")
    p.add_argument("--field", help="더할 학술지의 분야(키 또는 이름). 목록에 분야가 하나면 생략")
    p.add_argument("--new-field", action="store_true", help="--field 를 목록에 없는 새 분야 이름으로 쓴다")
    p.add_argument("--subfield", help="세부분야(source_subfield). 생략하면 분야 이름")
    p.add_argument("--sere-id", help="이름이 같은 학술지가 여럿일 때 고를 sereId")
    p.add_argument("--publisher", help="--sere-id 로 고른 학술지가 검색에 안 잡힐 때 적을 발행기관")
    p.add_argument("--since", type=int, default=2021)
    p.add_argument("--until", type=int, default=2025)
    p.add_argument("--dry-run", action="store_true", help="찾아서 보여 주기만 하고 목록은 바꾸지 않는다")
    p.add_argument("--sleep", type=float, default=1.5, help="KCI 요청 간격(초) — 줄이지 않는다")
    p.add_argument("--no-robots-check", action="store_true", help="KCI robots.txt 확인 생략(SKILL.md 고지 참조)")
    args = p.parse_args(argv)
    if args.start:
        return cmd_start(args.start, args.profile)
    if args.list:
        return cmd_list(args.profile)
    if not args.name:
        p.error("학술지 이름, --start, --list 가운데 하나가 필요합니다")
    client = client or k.HTTPClient(sleep_seconds=args.sleep, respect_robots=not args.no_robots_check)
    return cmd_add(args, client)


if __name__ == "__main__":
    sys.exit(main())
