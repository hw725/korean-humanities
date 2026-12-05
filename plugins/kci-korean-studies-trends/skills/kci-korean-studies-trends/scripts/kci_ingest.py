#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kci_ingest.py - KCI 서지정보·초록 수집기 (corpus JSONL / 선택적 vault 노트 적재).

[korean-humanities trends 벤더링본] 개인 경로 기본값을 전부 환경변수+cwd 폴백으로
교체했다. 동향(trends) 용도는 --dry-run --corpus-out 경로만 쓰며 vault 적재는
--inbox를 명시한 사용자만 켠다. 원본: 개인 corpus pipeline.

용법:
  python scripts/kci_ingest.py --url "https://www.kci.go.kr/kciportal/ci/sereArticleSearch/ciSereArtiView.kci?sereArticleSearchBean.artiId=ART003019392"
  python scripts/kci_ingest.py --query "蒙求" --max 20 --since 2020
  python scripts/kci_ingest.py --journal "민족문화" --since 2010 --per-journal-max 50
  python scripts/kci_ingest.py --journal-profile config/kci_korean_studies_journals.json --since 2010
  python scripts/kci_ingest.py --html saved_kci_article.html
  python scripts/kci_ingest.py --html saved_kci_article.html --download-pdf
  python scripts/kci_ingest.py --query "蒙求" --dry-run

원칙:
  - 기본값은 본문 PDF를 확보하지 않고 서지와 초록만 abstract-only로 기록한다(초록은 검증 layer가 아니다).
  - classify_and_route.py를 거치지 않는 독립 ingest 경로다.
  - .queue/kci-seen.jsonl로 dedupe, .queue/kci-pending.jsonl로 처리 로그를 남긴다.
  - User-Agent, robots.txt 확인, 요청 간 sleep을 적용한다.
  - robots.txt가 live fetch를 막으면 --html로 수동 저장한 상세 페이지를 처리한다.
  - --download-pdf 사용 시 PDF 후보를 PAPERS_ROOT/_global_inbox에 넣어 classify_and_route.py부터 태운다.
  - 원문 확보는 KCI/KOAJ의 KCI_FI 다운로드 후보만 사용한다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
import re
import sys

# CJK Text Contract E3: Windows cp949 콘솔에서 한글 출력이 UnicodeEncodeError로 죽는 것 차단
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        # line_buffering: 화면 대신 파일·파이프로 보내도 진행 줄이 쌓이지 않고 바로 나간다
        _s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import time
import unicodedata
import http.client
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional


# 작업 루트: KCI_TRENDS_DIR 환경변수, 없으면 cwd의 kci-trends/
DEFAULT_PIPELINE = Path(os.environ.get("KCI_TRENDS_DIR", "kci-trends"))
DEFAULT_QUEUE = DEFAULT_PIPELINE / ".queue"
DEFAULT_LOGS = DEFAULT_PIPELINE / "logs"
# 저널 프로파일: 스킬 동봉 기본값 — 사용자는 사본을 만들어 자기 분야로 편집한다
DEFAULT_JOURNAL_PROFILE = Path(__file__).resolve().parent.parent / "assets" / "kci_korean_studies_journals.json"
# vault 적재는 선택 기능 — KCI_INGEST_INBOX 환경변수 또는 --inbox 인자로만 켠다
DEFAULT_INBOX = Path(os.environ["KCI_INGEST_INBOX"]) if os.environ.get("KCI_INGEST_INBOX") else (DEFAULT_PIPELINE / "inbox")
DEFAULT_PAPERS_ROOT = Path(os.environ.get("PAPERS_ROOT", str(DEFAULT_PIPELINE / "papers")))
DEFAULT_GLOBAL_INBOX = DEFAULT_PAPERS_ROOT / "_global_inbox"

KCI_BASE = "https://www.kci.go.kr"
KCI_SEARCH_URL = f"{KCI_BASE}/kciportal/po/search/poArtiSearList.kci"
KCI_ARTICLE_URL = f"{KCI_BASE}/kciportal/ci/sereArticleSearch/ciSereArtiView.kci"
KCI_LANDING_URL = f"{KCI_BASE}/kciportal/landing/article.kci"
KCI_PDF_DOWNLOAD_URL = f"{KCI_BASE}/kciportal/ci/sereArticleSearch/ciSereArtiOrteServHistIFrame.kci"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "kci_ingest/0.1; personal research KCI/KOAJ ingest"
)

_ARTI_ID_RE = re.compile(r"\bART\d{9}\b")
def _contains_hanja(text: str) -> bool:
    """한자 포함 여부 — upstream 문자클래스 [㐀-鿿]는 확장 B(U+20000+)를 놓쳐 교체."""
    return any(0x3400 <= ord(c) <= 0x9FFF or 0xF900 <= ord(c) <= 0xFAFF
               or 0x20000 <= ord(c) <= 0x2FA1F for c in text)
# 지우는 것은 실제 HTML 태그(이름이 아래 목록에 있는 것)·주석·네임스페이스 태그(<o:p> 등)뿐이다.
# 예전 `<[^>]+>`는 KCI 원문에 흔한 꺾쇠 서명·작품명(<朝鮮經國典>·<주례>·<<華東唱酬集>>)까지 태그로 보고 지웠다.
# clean_text 가 RIS 값에 두 번 걸리면(extract_element_by_id → first_field) 첫 번에 &lt; 가 풀리고 두 번째에
# 지워져 제목·키워드가 잘렸다(2026-11-29 hanmun 코퍼스: 제목 264편·키워드 194편, tests/test_kci_angle_bracket_text.py).
_HTML_TAG_NAMES = (
    "a|abbr|address|area|article|aside|b|base|bdi|bdo|big|blockquote|body|br|button|caption|center|cite|code|"
    "col|colgroup|dd|del|details|dfn|div|dl|dt|em|embed|fieldset|figcaption|figure|font|footer|form|frame|"
    "h[1-6]|head|header|hr|html|i|iframe|img|input|ins|kbd|label|legend|li|link|main|mark|meta|nav|nobr|"
    "noscript|object|ol|optgroup|option|p|param|pre|q|rb|rp|rt|ruby|s|samp|script|section|select|small|"
    "source|span|strike|strong|style|sub|summary|sup|table|tbody|td|textarea|tfoot|th|thead|time|title|tr|"
    "tt|u|ul|var|wbr"
)
_TAG_RE = re.compile(
    rf"<!--.*?-->|</?(?:{_HTML_TAG_NAMES})(?=[\s/>])[^<>]*>|</?[A-Za-z][\w-]*:[\w-]+[^<>]*>",
    re.I | re.S,
)
_ASCII_TAG_RE = _TAG_RE


@dataclass
class KCIArticle:
    kci_id: str
    url: str
    title: str = ""
    title_en: str = ""
    authors: list[str] = field(default_factory=list)
    year: str = ""
    journal: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    doi: str = ""
    issn: str = ""
    publisher: str = ""
    abstract: str = ""
    abstract_en: str = ""
    keywords: list[str] = field(default_factory=list)
    subject: str = ""
    citation_count: Optional[int] = None
    sere_id: str = ""
    publisher_id: str = ""
    pdf_url: str = ""
    pdf_file_id: str = ""
    pdf_source: str = ""
    nfc_applied: bool = False
    local_html: Optional[str] = None
    journal_profile: dict[str, object] = field(default_factory=dict)
    # 받은 상세 페이지 자체가 밝힌 논문 ID·학술지 sereId(목록에서 물려받은 값이 아니다) — 받은 내용 검사의 근거
    kci_page_arti_id: str = ""
    kci_page_sere_id: str = ""


@dataclass
class IngestResult:
    timestamp: str
    kci_id: str
    title: str
    url: str
    action: str
    query: Optional[str] = None
    year: str = ""
    out_path: Optional[str] = None
    pdf_action: Optional[str] = None
    pdf_path: Optional[str] = None
    pdf_url: Optional[str] = None
    pdf_source: Optional[str] = None
    nfc_applied: bool = False
    error: Optional[str] = None
    transient: bool = False  # 일시 오류(연결·시간 초과·429·5xx)를 다시 시도하고도 끝내 실패했다


# 일시 오류로 끝내 실패한 논문이 이만큼 연달아 나오면 KCI 가 이 인터넷의 요청을 막고 있다고 보고 멈춘다.
# 강의실처럼 여러 명이 같은 IP로 받으면 생길 수 있다 — 멈추지 않으면 논문마다 재시도 50초를 쓰며
# 막힌 곳에 요청을 계속 보낸다(2026-11-29 검토). 받은 논문은 코퍼스에 있으니 다시 실행하면 이어 받는다.
BLOCKED_AFTER = 5


class ConsoleFormatter(logging.Formatter):
    """화면에는 오류를 한 줄로만 — 전체 Traceback 은 로그 파일(kci_ingest.log)에만 남긴다.
    논문 한 편의 오류는 수집을 멈추지 않는데, 화면의 Traceback 은 수강생에게 멈춘 것처럼 보인다."""

    def format(self, record: logging.LogRecord) -> str:
        r = logging.makeLogRecord(record.__dict__)
        if r.exc_info and r.exc_info[1] is not None:
            r.msg = f"{r.getMessage()} — {type(r.exc_info[1]).__name__}: {r.exc_info[1]} (자세한 내용은 로그 파일)"
            r.args = None
        r.exc_info = r.exc_text = r.stack_info = None
        return super().format(r)


# 다시 시도할 만한 네트워크 오류. HTTPError·URLError 는 OSError 의 하위, IncompleteRead 등은 HTTPException 이다.
NETWORK_ERRORS = (OSError, http.client.HTTPException)


class HTTPClient:
    def __init__(self, sleep_seconds: float, respect_robots: bool = True) -> None:
        self.sleep_seconds = sleep_seconds
        self.respect_robots = respect_robots
        self._last_request = 0.0
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _wait(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.sleep_seconds:
            time.sleep(self.sleep_seconds - elapsed)

    def _headers(self, referer: Optional[str] = None) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.7,en;q=0.5",
        }
        if referer:
            headers["Referer"] = referer
        return headers

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser:
        parsed = urllib.parse.urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if root in self._robots_cache:
            return self._robots_cache[root]

        rp = urllib.robotparser.RobotFileParser()
        robots_url = urllib.parse.urljoin(root, "/robots.txt")
        try:
            req = urllib.request.Request(robots_url, headers=self._headers())
            with urllib.request.urlopen(req, timeout=10) as resp:
                lines = resp.read().decode("utf-8", errors="ignore").splitlines()
            rp.parse(lines)
            logging.info("robots.txt 확인: %s", robots_url)
        except Exception as e:
            logging.warning("robots.txt 확인 실패. 보수적 rate limit만 적용: %s", e)
            rp.parse([])
        self._robots_cache[root] = rp
        return rp

    def _check_robots(self, url: str) -> None:
        if not self.respect_robots:
            return
        rp = self._robots_for(url)
        if not rp.can_fetch(USER_AGENT, url):
            raise PermissionError(f"robots.txt disallow: {url}")

    # 일시 오류는 쉬었다가 다시 시도한다(2026-11-29: 17종 수집이 셋째 학술지 목록 요청 하나의 오류로 통째 끝났다).
    RETRY_WAITS = (5.0, 15.0, 30.0)

    @staticmethod
    def _transient(e: Exception) -> bool:
        if isinstance(e, urllib.error.HTTPError):
            return e.code == 429 or e.code >= 500
        return isinstance(e, NETWORK_ERRORS)

    def _open(self, req: urllib.request.Request) -> str:
        for attempt in range(len(self.RETRY_WAITS) + 1):
            self._wait()
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
            except Exception as e:  # noqa: BLE001 — 일시 오류만 다시 시도하고 나머지는 그대로 올린다
                if not self._transient(e) or attempt == len(self.RETRY_WAITS):
                    raise
                wait = self.RETRY_WAITS[attempt]
                print(f"      요청 오류({e}) — {wait:.0f}초 쉬고 다시 시도합니다 ({attempt + 1}/{len(self.RETRY_WAITS)})",
                      flush=True)
                time.sleep(wait)
            finally:
                self._last_request = time.monotonic()
        raise AssertionError("unreachable")

    def get(self, url: str, referer: Optional[str] = None) -> str:
        self._check_robots(url)
        return self._open(urllib.request.Request(url, headers=self._headers(referer)))

    def post(self, url: str, data: dict[str, str], referer: Optional[str] = None) -> str:
        self._check_robots(url)
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        headers = self._headers(referer)
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        headers["X-Requested-With"] = "XMLHttpRequest"
        return self._open(urllib.request.Request(url, data=encoded, headers=headers))

    def get_bytes(self, url: str, referer: Optional[str] = None) -> tuple[bytes, str]:
        self._check_robots(url)
        self._wait()
        req = urllib.request.Request(url, headers=self._headers(referer))
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            content_type = resp.headers.get("Content-Type", "")
        self._last_request = time.monotonic()
        return raw, content_type


def canonical_article_url(kci_id: str) -> str:
    return f"{KCI_ARTICLE_URL}?sereArticleSearchBean.artiId={kci_id}"


def kci_pdf_download_url(kci_id: str, file_id: str) -> str:
    return KCI_PDF_DOWNLOAD_URL + "?" + urllib.parse.urlencode({
        "sereArticleSearchBean.artiId": kci_id,
        "sereArticleSearchBean.orteFileId": file_id,
    })


def canonical_landing_url(kci_id: str) -> str:
    return f"{KCI_LANDING_URL}?arti_id={kci_id}"


def extract_kci_id(value: str) -> Optional[str]:
    parsed = urllib.parse.urlparse(value)
    qs = urllib.parse.parse_qs(parsed.query)
    for key in ("sereArticleSearchBean.artiId", "artiId", "arti_id"):
        if key in qs and qs[key]:
            found = _ARTI_ID_RE.search(qs[key][0])
            if found:
                return found.group(0)
    found = _ARTI_ID_RE.search(value)
    return found.group(0) if found else None


def clean_text(value: str) -> str:
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    value = _TAG_RE.sub(" ", value)
    value = html.unescape(value)
    value = html.unescape(value)
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    value = _ASCII_TAG_RE.sub(" ", value)
    value = value.replace("\xa0", " ")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n[ \t]+", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def extract_element_by_id(page: str, element_id: str) -> str:
    pattern = re.compile(
        rf"<(?P<tag>[a-zA-Z0-9]+)\b[^>]*\bid=[\"']{re.escape(element_id)}[\"'][^>]*>"
        rf"(?P<body>.*?)</(?P=tag)>",
        re.S | re.I,
    )
    match = pattern.search(page)
    if not match:
        return ""
    return clean_text(match.group("body"))


def parse_hidden_inputs(row_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    pattern = re.compile(
        r"<input\b[^>]*\bname=[\"']([^\"']+)[\"'][^>]*\bvalue=[\"'](.*?)[\"'][^>]*>",
        re.S | re.I,
    )
    for name, value in pattern.findall(row_html):
        out[name] = clean_text(value)
    return out


def parse_int(value: str) -> Optional[int]:
    value = clean_text(value)
    if not value:
        return None
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else None


def parse_search_results(
    page: str,
    since: Optional[int],
    until: Optional[int],
    limit: int,
) -> list[KCIArticle]:
    articles: list[KCIArticle] = []
    seen: set[str] = set()

    for row_match in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
        row = row_match.group(1)
        fields = parse_hidden_inputs(row)
        kci_id = fields.get("R_SYST_LOCA_ID1") or extract_kci_id(row) or ""
        if not kci_id or kci_id in seen:
            continue

        year = fields.get("R_PUBI_DT", "")[:4]
        if since and year.isdigit() and int(year) < since:
            continue
        if until and year.isdigit() and int(year) > until:
            continue

        st_pg = fields.get("R_ST_PG", "")
        end_pg = fields.get("R_END_PG", "")
        pages = f"{st_pg}-{end_pg}" if st_pg and end_pg else st_pg or end_pg
        authors = split_authors(fields.get("R_CRET_NM", ""))
        article = KCIArticle(
            kci_id=kci_id,
            url=canonical_article_url(kci_id),
            title=fields.get("R_INDE_TITL", ""),
            authors=authors,
            year=year,
            journal=fields.get("R_SERE_NM", ""),
            volume=fields.get("R_VOL", ""),
            issue=fields.get("R_ISSE", ""),
            pages=pages,
            publisher=fields.get("R_PUBI_INSI_NM", ""),
            subject=fields.get("R_MAJOR", ""),
            citation_count=parse_int(fields.get("R_CITATED_IDX", "")),
            sere_id=fields.get("R_SERE_ID", ""),
            publisher_id=fields.get("R_PUBI_INSI_ID", ""),
        )
        articles.append(normalize_article(article))
        seen.add(kci_id)
        if len(articles) >= limit:
            return articles

    if articles:
        return articles

    for kci_id in _ARTI_ID_RE.findall(page):
        if kci_id in seen:
            continue
        articles.append(KCIArticle(kci_id=kci_id, url=canonical_article_url(kci_id)))
        seen.add(kci_id)
        if len(articles) >= limit:
            break
    return articles


def extract_pdf_info(page: str, kci_id: str) -> tuple[str, str]:
    direct_patterns = [
        r"href=[\"']([^\"']*(?:articlePdf|\.pdf)(?:\?[^\"']*)?)[\"']",
        r"(https?://[^\"'\s<>]+(?:articlePdf|\.pdf)[^\"'\s<>]*)",
    ]
    for pattern in direct_patterns:
        for match in re.finditer(pattern, page, flags=re.I):
            url = html.unescape(match.group(1))
            if "kci_data_filed.pdf" in url:
                continue
            return urllib.parse.urljoin(KCI_BASE, url), ""

    for match in re.finditer(r"fncDown\(\s*[\"'](KCI_FI[^\"']+)[\"']\s*\)", page):
        file_id = match.group(1)
        return kci_pdf_download_url(kci_id, file_id), file_id

    pattern = r"fncDown\(\s*[\"'](ART\d{9})[\"']\s*,\s*[\"'](KCI_FI[^\"']+)[\"']\s*\)"
    for match in re.finditer(pattern, page):
        arti_id, file_id = match.groups()
        if arti_id == kci_id:
            return kci_pdf_download_url(kci_id, file_id), file_id
    return "", ""


def split_authors(value: str) -> list[str]:
    value = clean_text(value)
    if not value:
        return []
    parts = re.split(r"\s+and\s+|[,;]\s*|ㆍ|·", value)
    return [p.strip() for p in parts if p.strip()]


def split_keywords(value: str) -> list[str]:
    value = clean_text(value)
    if not value:
        return []
    # KCI RIS 의 KW 구분자는 쉼표다. 가운뎃점(·ㆍ)은 《지식·정보》처럼 키워드 안의 글자라 나누지 않는다.
    return [p.strip() for p in re.split(r"[,;]", value) if p.strip()]


def parse_ris(text: str) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    current: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = re.match(r"^([A-Z0-9]{2})\s+-\s*(.*)$", line)
        if match:
            current = match.group(1)
            fields.setdefault(current, []).append(match.group(2).strip())
        elif current and fields.get(current):
            fields[current][-1] = (fields[current][-1] + "\n" + line).strip()
    return fields


def first_field(fields: dict[str, list[str]], *keys: str) -> str:
    for key in keys:
        values = fields.get(key) or []
        for value in values:
            if value.strip():
                return clean_text(value)
    return ""


def article_from_ris(kci_id: str, url: str, ris_text: str) -> KCIArticle:
    fields = parse_ris(ris_text)
    start_page = first_field(fields, "SP")
    end_page = first_field(fields, "EP")
    pages = f"{start_page}-{end_page}" if start_page and end_page else start_page or end_page
    return KCIArticle(
        kci_id=kci_id,
        url=url,
        title=first_field(fields, "TI"),
        authors=[clean_text(v) for v in fields.get("AU", []) if clean_text(v)],
        year=first_field(fields, "PY"),
        journal=first_field(fields, "T2", "JO"),
        volume=first_field(fields, "VL"),
        issue=first_field(fields, "IS"),
        pages=pages,
        doi=first_field(fields, "DO"),
        issn=first_field(fields, "SN"),
        publisher=first_field(fields, "PB"),
        abstract=first_field(fields, "AB"),
        keywords=split_keywords(first_field(fields, "KW")),
    )


def merge_article(primary: KCIArticle, fallback: Optional[KCIArticle]) -> KCIArticle:
    if fallback is None:
        return primary
    for field_name in (
        "title",
        "title_en",
        "year",
        "journal",
        "volume",
        "issue",
        "pages",
        "doi",
        "issn",
        "publisher",
        "abstract",
        "abstract_en",
        "subject",
        "sere_id",
        "publisher_id",
        "pdf_url",
        "pdf_file_id",
        "pdf_source",
    ):
        if not getattr(primary, field_name) and getattr(fallback, field_name):
            setattr(primary, field_name, getattr(fallback, field_name))
    if not primary.authors and fallback.authors:
        primary.authors = fallback.authors
    if not primary.keywords and fallback.keywords:
        primary.keywords = fallback.keywords
    if primary.citation_count is None and fallback.citation_count is not None:
        primary.citation_count = fallback.citation_count
    if not primary.journal_profile and fallback.journal_profile:
        primary.journal_profile = fallback.journal_profile
    primary.nfc_applied = primary.nfc_applied or fallback.nfc_applied
    return primary


def normalize_article(article: KCIArticle) -> KCIArticle:
    before = json.dumps(asdict(article), ensure_ascii=False, sort_keys=True)
    for field_name in (
        "kci_id",
        "url",
        "title",
        "title_en",
        "year",
        "journal",
        "volume",
        "issue",
        "pages",
        "doi",
        "issn",
        "publisher",
        "abstract",
        "abstract_en",
        "subject",
        "sere_id",
        "publisher_id",
        "pdf_url",
        "pdf_file_id",
        "pdf_source",
    ):
        setattr(article, field_name, unicodedata.normalize("NFC", getattr(article, field_name)))
    article.authors = [unicodedata.normalize("NFC", a) for a in article.authors]
    article.keywords = [unicodedata.normalize("NFC", k) for k in article.keywords]
    after = json.dumps(asdict(article), ensure_ascii=False, sort_keys=True)
    combined = after
    article.nfc_applied = article.nfc_applied or before != after or bool(_contains_hanja(combined))
    return article


_HIDDEN_INPUT_RE = re.compile(r"<input\b[^>]*>", re.I)
_VALUE_RE = re.compile(r"""\bvalue\s*=\s*(["'])(.*?)\1""", re.I | re.S)
_CANONICAL_ARTI_RE = re.compile(r"""<link\b[^>]*rel=["']canonical["'][^>]*artiId=(ART\d+)""", re.I)
_SERE_LINK_RE = re.compile(r"poSereArtiList\.kci\?sereId=(\d+)", re.I)


def _hidden_value(page: str, name: str) -> str:
    for tag in _HIDDEN_INPUT_RE.findall(page):
        if re.search(rf"""\b(?:id|name)\s*=\s*["']{re.escape(name)}["']""", tag, re.I):
            m = _VALUE_RE.search(tag)
            if m:
                return clean_text(m.group(2))
    return ""


def parse_page_identity(page: str) -> tuple[str, str, str]:
    """상세 페이지가 스스로 밝힌 (논문 ID, 학술지 sereId, 학술지 이름). 못 찾은 칸은 빈 문자열.

    ID 는 hdnArtiId(없으면 canonical 링크), sereId 는 「이 학술지 논문 검색」 링크(poSereArtiList.kci?sereId=),
    이름은 hdnJournalNm 에서 읽는다(2026-12-01 받은 KCI 페이지 기준).
    """
    arti = _hidden_value(page, "hdnArtiId")
    if not re.fullmatch(r"ART\d+", arti):
        m = _CANONICAL_ARTI_RE.search(page)
        arti = m.group(1) if m else ""
    m = _SERE_LINK_RE.search(page)
    sere = m.group(1) if m else ""
    return arti, sere, _hidden_value(page, "hdnJournalNm")


_CHECKS_MOD = None


def _checks():
    """코퍼스 행 검사 — kci_trend_analysis.py 의 corpus_row_problems 를 그대로 쓴다(분석·의미 묶기와 같은 기준)."""
    global _CHECKS_MOD
    if _CHECKS_MOD is None:
        import importlib.util
        path = Path(__file__).with_name("kci_trend_analysis.py")
        spec = importlib.util.spec_from_file_location("kci_trend_checks", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        _CHECKS_MOD = mod
    return _CHECKS_MOD


def article_problems(article: KCIArticle, since: Optional[int], until: Optional[int]) -> list[str]:
    """받은 논문을 코퍼스에 넣을 수 없는 사유(ID 불일치·기간 밖 연도·목록과 다른 학술지). 없으면 빈 목록."""
    return _checks().corpus_row_problems(asdict(article), since, until)


def row_problems(row: dict, since: Optional[int], until: Optional[int]) -> list[str]:
    return _checks().corpus_row_problems(row, since, until)


def article_from_page(page: str, kci_id: str, url: str, stub: Optional[KCIArticle] = None) -> KCIArticle:
    ris_text = extract_element_by_id(page, "RIS")
    article = article_from_ris(kci_id, url, ris_text) if ris_text else KCIArticle(kci_id=kci_id, url=url)

    kor_abst = extract_element_by_id(page, "korAbst")
    eng_abst = extract_element_by_id(page, "engAbst")
    if kor_abst:
        article.abstract = kor_abst
    if eng_abst:
        article.abstract_en = eng_abst
    pdf_url, pdf_file_id = extract_pdf_info(page, kci_id)
    article.pdf_url = pdf_url
    article.pdf_file_id = pdf_file_id
    if pdf_url:
        article.pdf_source = "KCI/KOAJ" if "landing/article.kci" in page else "KCI"

    article.kci_page_arti_id, article.kci_page_sere_id, _ = parse_page_identity(page)
    article = merge_article(article, stub)
    return normalize_article(article)


def fetch_article(client: HTTPClient, kci_id: str, stub: Optional[KCIArticle] = None) -> KCIArticle:
    url = canonical_article_url(kci_id)
    page = client.get(url, referer=KCI_SEARCH_URL)
    return article_from_page(page, kci_id, url, stub)


def read_article_html(path: Path) -> KCIArticle:
    page = path.read_text(encoding="utf-8", errors="replace")
    kci_id = extract_kci_id(page) or extract_kci_id(path.name)
    if not kci_id:
        raise ValueError(f"KCI 논문 ID를 찾을 수 없음: {path}")
    stub = KCIArticle(kci_id=kci_id, url=canonical_article_url(kci_id), local_html=str(path))
    article = article_from_page(page, kci_id, canonical_article_url(kci_id), stub)
    article.local_html = str(path)
    return article


def search_kci(
    client: HTTPClient,
    query: str,
    max_results: int,
    since: Optional[int],
    condition: str,
    until: Optional[int] = None,
) -> list[KCIArticle]:
    docs_count = str(min(max(max_results, 1), 300))
    data = {
        "poSearchBean.searType": "thesis",
        "poSearchBean.conditionList": condition,
        "poSearchBean.keywordList": query,
        "poSearchBean.startPg": "1",
        "poSearchBean.docsCount": docs_count,
        "poSearchBean.sortName": "PUBI_DT",
        "poSearchBean.sortDir": "desc",
        "poSearchBean.isAdvanceSearch": "false",
        "poSearchBean.resultForm": "Y",
    }
    if since:
        data["poSearchBean.pubiStYr"] = str(since)
    if since or until:
        data["poSearchBean.pubiEndYr"] = str(until or dt.date.today().year)
    page = client.post(KCI_SEARCH_URL, data)
    return parse_search_results(page, since, until, max_results)


def load_journal_profile(
    path: Path,
    priorities: Optional[set[int]] = None,
    fields: Optional[set[str]] = None,
) -> list[dict[str, object]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    journals = data.get("journals")
    if not isinstance(journals, list):
        raise ValueError(f"journal profile에 journals 배열이 없음: {path}")

    out: list[dict[str, object]] = []
    # 중복 판정은 (이름, sereId) — 이름만 보면 발행기관이 다른 동명 학술지(어문연구 둘 등)가 말없이 빠진다
    seen: set[tuple[str, str]] = set()
    for item in journals:
        if not isinstance(item, dict):
            continue
        name = clean_text(str(item.get("name") or ""))
        key = (name, sere_id_key(item.get("kci_sere_id")))
        if not name or key in seen:
            continue
        priority_raw = item.get("priority", 999)
        try:
            priority = int(priority_raw)
        except (TypeError, ValueError):
            priority = 999
        field_name = clean_text(str(item.get("field") or ""))
        if priorities and priority not in priorities:
            continue
        if fields and field_name not in fields:
            continue
        out.append({**item, "name": name, "priority": priority, "field": field_name})
        seen.add(key)
    return out


BUILTIN_FIELD_LABELS = {
    "hanmun": "한문학", "hanmun_education": "한문교육", "korean_literature": "국문학", "korean_language": "국어학",
    "korean_history": "한국사", "history_education": "역사교육", "korean_studies": "한국학 종합",
    "korean_language_education": "국어교육",
}


def profile_field_definitions(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    defs = data.get("field_definitions") if isinstance(data, dict) else None
    return {str(k): str(v) for k, v in defs.items()} if isinstance(defs, dict) else {}


def resolve_field_keys(values: Optional[list[str]], path: Path) -> Optional[set[str]]:
    """분야 필터 값(키 또는 이름, 쉼표 구분 가능) → 프로파일 field 키. 프로파일에 없는 분야면 있는 분야를 알려 주고 멈춘다.

    종전에는 틀린 분야를 주면 학술지 0종으로 조용히 끝났다.
    """
    if not values:
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    journals = data.get("journals") if isinstance(data, dict) else None
    present = {clean_text(str(j.get("field") or "")) for j in (journals or []) if isinstance(j, dict)} - {""}
    defs = {**BUILTIN_FIELD_LABELS, **profile_field_definitions(path)}
    by_label = {clean_text(v): k for k, v in defs.items()}
    out: set[str] = set()
    for value in values:
        for part in (clean_text(p) for p in str(value).split(",")):
            if not part:
                continue
            key = part if part in present else by_label.get(part, part)
            if key not in present:
                have = ", ".join(f"{defs.get(k, k)}({k})" for k in sorted(present))
                raise ValueError(f"분야 '{part}'가 프로파일에 없습니다. 있는 분야: {have}")
            out.add(key)
    return out


def parse_sere_title(page: str) -> str:
    """학술지 페이지(poSereArtiList.kci?sereId=…)의 학술지 이름 — 등재 구분 표지 뒤 첫 <strong>."""
    grade = re.search(r'class="s-state-type-ico[^"]*">', page)
    m = re.search(r"<strong>([^<]+?)(?:&nbsp;|<)", page[grade.end():] if grade else page)
    return clean_text(m.group(1)) if m else ""


def journal_match_key(value: str) -> str:
    value = unicodedata.normalize("NFC", clean_text(value))
    return re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE).lower()


def journal_accepted_keys(name: str, aliases: Optional[list[str]] = None) -> set[str]:
    values = [name, *(aliases or [])]
    return {journal_match_key(value) for value in values if journal_match_key(value)}


def journal_candidate_keys(value: str) -> set[str]:
    stripped = re.sub(r"\s*[\(\（][^\)\）]+[\)\）]\s*", "", value or "")
    return {journal_match_key(value), journal_match_key(stripped)} - {""}


def sere_id_key(value: object) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def profile_allows_article(profile_item: Optional[dict[str, object]], article: KCIArticle) -> bool:
    if not profile_item:
        return True

    expected_sere_id = sere_id_key(profile_item.get("kci_sere_id"))
    if expected_sere_id:
        article_sere_id = sere_id_key(article.sere_id)
        return bool(article_sere_id and article_sere_id == expected_sere_id)

    publisher_aliases_raw = profile_item.get("publisher_aliases") or []
    if isinstance(publisher_aliases_raw, str):
        publisher_aliases_raw = [publisher_aliases_raw]
    publisher_aliases = [profile_item.get("publisher"), *publisher_aliases_raw]
    accepted_publishers = {journal_match_key(str(value)) for value in publisher_aliases if value}
    if accepted_publishers and article.publisher:
        article_publisher = journal_match_key(article.publisher)
        return any(key in article_publisher or article_publisher in key for key in accepted_publishers)
    return True


def filter_journal_hits(
    articles: list[KCIArticle],
    name: str,
    aliases: Optional[list[str]] = None,
    limit: Optional[int] = None,
    profile_item: Optional[dict[str, object]] = None,
) -> list[KCIArticle]:
    accepted = journal_accepted_keys(name, aliases)
    out: list[KCIArticle] = []
    seen: set[str] = set()
    for article in articles:
        if not (journal_candidate_keys(article.journal) & accepted):
            continue
        if not profile_allows_article(profile_item, article):
            continue
        if article.kci_id in seen:
            continue
        if profile_item:
            article.journal_profile = profile_item
        out.append(article)
        seen.add(article.kci_id)
        if limit and len(out) >= limit:
            break
    return out


def search_kci_journal(
    client: HTTPClient,
    name: str,
    aliases: Optional[list[str]],
    per_journal_max: int,
    scan_max: int,
    since: Optional[int],
    until: Optional[int] = None,
    profile_item: Optional[dict[str, object]] = None,
) -> list[KCIArticle]:
    queries = [name, *(aliases or [])]
    collected: list[KCIArticle] = []
    seen: set[str] = set()
    for query in queries:
        hits = search_kci(client, query, scan_max, since, "SERE_NM", until=until)
        for article in filter_journal_hits(hits, name, aliases, profile_item=profile_item):
            if article.kci_id in seen:
                continue
            if profile_item:
                article.journal_profile = profile_item
            collected.append(article)
            seen.add(article.kci_id)
            if per_journal_max and len(collected) >= per_journal_max:
                return collected
    return collected


SERE_PAGE_URL = f"{KCI_BASE}/kciportal/po/search/poSereArtiList.kci"
_SERE_ISSUE_RE = re.compile(r"fncList\('(\d{4})','(VOL\d+)'\)")
_ISSUE_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_ISSUE_TITLE_RE = re.compile(r"artiId=(ART\d+)\"[^>]*>(.*?)</a>", re.S)
_ISSUE_AUTHOR_RE = re.compile(r"cretId=[^\"]*\"[^>]*>(.*?)</a>", re.S)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)


def parse_sere_issues(page: str) -> list[tuple[str, str]]:
    """학술지 페이지의 권호 목록 → [(연도, volIsseId)] (페이지 순서, 중복 제거)."""
    out: list[tuple[str, str]] = []
    for year, vol in _SERE_ISSUE_RE.findall(page):
        if (year, vol) not in out:
            out.append((year, vol))
    return out


def parse_issue_articles(page: str, year: str, sere_id: str, journal: str, publisher: str) -> list[KCIArticle]:
    """권호 페이지 논문 목록 표 → 논문 stub. 제목 링크와 피인용 링크가 같은 artiId 라 행 단위로 한 편만 센다."""
    articles: list[KCIArticle] = []
    seen: set[str] = set()
    for row in _ISSUE_ROW_RE.findall(page):
        m = _ISSUE_TITLE_RE.search(row)
        if not m or m.group(1) in seen:
            continue
        kci_id = m.group(1)
        tds = _TD_RE.findall(row)
        pages = clean_text(tds[3]).replace("~", "-") if len(tds) >= 4 else ""
        articles.append(normalize_article(KCIArticle(
            kci_id=kci_id,
            url=canonical_article_url(kci_id),
            title=clean_text(m.group(2)),
            authors=[a for a in (clean_text(x) for x in _ISSUE_AUTHOR_RE.findall(row)) if a],
            year=year,
            journal=journal,
            pages=pages,
            publisher=publisher,
            sere_id=sere_id,
        )))
        seen.add(kci_id)
    return articles


def list_sere_articles(
    client: HTTPClient,
    sere_id: str,
    per_journal_max: int,
    since: Optional[int],
    until: Optional[int] = None,
    profile_item: Optional[dict[str, object]] = None,
) -> list[KCIArticle]:
    """학술지 권호 페이지에서 연도 범위의 논문 목록을 받는다.

    SERE_NM 검색은 부분일치에 300건 상한이라, 이름이 짧은 학술지(한글·한국문화 등)는 다른 학술지
    논문에 밀려 덜 잡힌다(2025 실측: 한글 검색 8 / 권호 33). 권호 페이지는 그 학술지 것만 보여 준다.
    """
    item = profile_item or {}
    journal = str(item.get("name") or "")
    publisher = str(item.get("publisher") or "")
    page = client.get(f"{SERE_PAGE_URL}?sereId={sere_id}", referer=KCI_SEARCH_URL)
    out: list[KCIArticle] = []
    seen: set[str] = set()
    for year, vol in parse_sere_issues(page):
        if since and int(year) < since:
            continue
        if until and int(year) > until:
            continue
        issue_page = client.get(f"{SERE_PAGE_URL}?sereId={sere_id}&volIsseId={vol}", referer=KCI_SEARCH_URL)
        for article in parse_issue_articles(issue_page, year, sere_id, journal, publisher):
            if article.kci_id in seen:
                continue
            if profile_item:
                article.journal_profile = profile_item
            out.append(article)
            seen.add(article.kci_id)
            if per_journal_max and len(out) >= per_journal_max:
                return out
    return out


def parse_priority_filter(values: Optional[list[str]]) -> Optional[set[int]]:
    if not values:
        return None
    out: set[int] = set()
    for value in values:
        for part in re.split(r"[, ]+", value.strip()):
            if part:
                out.add(int(part))
    return out


def load_seen(queue_dir: Path) -> set[str]:
    seen_path = queue_dir / "kci-seen.jsonl"
    if not seen_path.exists():
        return set()
    out: set[str] = set()
    with seen_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if data.get("kci_id"):
                out.add(data["kci_id"])
            if data.get("url"):
                out.add(data["url"])
    return out


CORPUS_SEEN_NAME = "kci-corpus-seen.jsonl"


def _ids_in_corpus(corpus_out: Path) -> set[str]:
    out: set[str] = set()
    if not corpus_out.exists():
        return out
    with corpus_out.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue  # 끊길 때 반쯤 쓰인 마지막 줄 — 그 논문은 다시 받는다
            for key in ("kci_id", "url"):
                if data.get(key):
                    out.add(data[key])
    return out


def load_corpus_seen(queue_dir: Path, corpus_out: Optional[Path] = None) -> set[str]:
    """코퍼스에 이미 적재한 논문 집합.

    `corpus_out` 을 주면 **그 파일에 실제로 있는 행**이 기준이다(2026-11-29). 큐 폴더 기록만 보면
    체크포인트가 코퍼스 파일과 따로 놀아, 코퍼스를 지우고 다시 받거나 새 이름으로 받을 때
    다른 파일에 받은 논문을 「이미 받았다」로 건너뛰어 그 파일에서 말없이 빠졌다
    (`tests/test_kci_corpus_checkpoint_per_file.py`). 행을 쓴 뒤에만 기록하던 성질은 같다 — 행이 곧 기록이다.

    노트 생성 체크포인트(`kci-seen.jsonl`)와 **분리한다.** 둘은 완료 조건이 다르다 —
    `--dry-run --corpus-out`은 노트를 만들지 않고 코퍼스 행만 쌓는데, 예전 판은
    dry-run 분기에서 `append_corpus` 뒤 바로 반환해 `mark_seen`을 건너뛰었다. 그래서
    문서대로 수집하다 끊고 재실행하면 **이미 받은 논문을 다시 요청하고 같은 코퍼스에
    중복 행을 더했다**(2026-09-15 Codex 교차검증 Important 5).

    하나로 합치지 않는 이유: dry-run 수집 뒤 노트를 만들려고 `--dry-run` 없이 다시 돌리면,
    체크포인트가 하나뿐일 때 전부 「이미 봤다」로 건너뛰어 노트가 하나도 안 생긴다.
    """
    if corpus_out is not None:
        return _ids_in_corpus(corpus_out)
    path = queue_dir / CORPUS_SEEN_NAME
    if not path.exists():
        return set()
    out: set[str] = set()
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if data.get("kci_id"):
                out.add(data["kci_id"])
            if data.get("url"):
                out.add(data["url"])
    return out


def load_corpus_state(
    corpus_out: Path,
    since: Optional[int] = None,
    until: Optional[int] = None,
) -> tuple[set[str], dict[str, list[str]]]:
    """(받은 논문 집합, 다시 받을 논문 {ID: 사유}).

    2026-12-01: KCI 가 ART003067664 요청에 다른 논문(2009년 구조물 학회지)의 내용을 돌려준 행이 코퍼스에 남았고,
    같은 명령을 다시 보내도 《이미 받은 논문》으로 건너뛰어 고쳐지지 않았다. 이제 검사(kci_trend_analysis.
    corpus_row_problems)에 걸리는 행은 받은 논문으로 치지 않고, 다시 받으면 그 행을 바꿔 쓴다.
    """
    seen: set[str] = set()
    bad: dict[str, list[str]] = {}
    urls: dict[str, set[str]] = {}
    if not corpus_out.exists():
        return seen, bad
    with corpus_out.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue  # 끊길 때 반쯤 쓰인 마지막 줄 — 그 논문은 다시 받는다
            if not isinstance(data, dict):
                continue
            kid = data.get("kci_id")
            if kid:
                urls.setdefault(kid, set())
            if data.get("url"):
                (urls.setdefault(kid, set()) if kid else seen).add(data["url"])
            problems = row_problems(data, since, until) if kid else []
            if problems:
                bad.setdefault(kid, []).extend(x for x in problems if x not in bad.get(kid, []))
    for kid, kid_urls in urls.items():
        if kid in bad:
            continue
        seen.add(kid)
        seen |= kid_urls
    return seen, bad


def replace_corpus_row(corpus_out: Path, kci_id: str, record: dict) -> None:
    """같은 kci_id 의 행을 모두 빼고 새 행 하나를 그 자리(첫 자리)에 쓴다. 임시 파일에 쓴 뒤 바꿔 끼운다."""
    tmp = corpus_out.with_name(corpus_out.name + ".tmp")
    placed = False
    with corpus_out.open("r", encoding="utf-8", errors="replace") as src, tmp.open("w", encoding="utf-8", newline="") as dst:
        for line in src:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict) and data.get("kci_id") == kci_id:
                if not placed:
                    dst.write(json.dumps(record, ensure_ascii=False) + "\n")
                    placed = True
                continue
            if line.strip():
                dst.write(line if line.endswith("\n") else line + "\n")
        if not placed:
            dst.write(json.dumps(record, ensure_ascii=False) + "\n")
    os.replace(tmp, corpus_out)


def mark_corpus_seen(queue_dir: Path, article: KCIArticle) -> None:
    queue_dir.mkdir(parents=True, exist_ok=True)
    with (queue_dir / CORPUS_SEEN_NAME).open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "kci_id": article.kci_id,
            "url": article.url,
            "title": article.title,
            "seen_at": dt.datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False) + "\n")


def mark_seen(queue_dir: Path, article: KCIArticle) -> None:
    queue_dir.mkdir(parents=True, exist_ok=True)
    with (queue_dir / "kci-seen.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "kci_id": article.kci_id,
            "url": article.url,
            "title": article.title,
            "seen_at": dt.datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False) + "\n")


def append_log(queue_dir: Path, result: IngestResult) -> None:
    queue_dir.mkdir(parents=True, exist_ok=True)
    with (queue_dir / "kci-pending.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")


def append_corpus(
    corpus_out: Optional[Path],
    article: KCIArticle,
    result: IngestResult,
    query: Optional[str],
    replace: bool = False,
    since: Optional[int] = None,
    until: Optional[int] = None,
) -> None:
    if not corpus_out:
        return
    corpus_out.parent.mkdir(parents=True, exist_ok=True)
    record = asdict(article)
    if since or until:
        record.update({"collect_since": since, "collect_until": until})
    record.update({
        "collected_at": result.timestamp,
        "ingest_action": result.action,
        "query": query,
        "out_path": result.out_path,
        "pdf_action": result.pdf_action,
        "pdf_path": result.pdf_path,
        "error": result.error,
    })
    if replace and corpus_out.exists():
        replace_corpus_row(corpus_out, article.kci_id, record)
        return
    with corpus_out.open("a", encoding="utf-8") as f:
        if _ends_without_newline(corpus_out):
            # 수집 중 창을 닫아 마지막 줄이 반쯤 쓰였다(2026-12-05) — 새 행이 그 뒤에 붙어 함께 깨지지 않게 줄을 바꾼다
            f.write("\n")
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _ends_without_newline(path: Path) -> bool:
    """비어 있지 않은 파일이 줄바꿈으로 끝나지 않으면 True."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    with path.open("rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) != b"\n"


def unique_pdf_path(target_dir: Path, article: KCIArticle) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    author = article.authors[0] if article.authors else "unknown-author"
    title = article.title or article.kci_id
    year = article.year or "unknown-year"
    stem = slugify_filename(f"{author}_{title}_{year}", maxlen=140)
    base = target_dir / f"{stem}.pdf"
    if not base.exists():
        return base
    for idx in range(2, 1000):
        candidate = target_dir / f"{stem}_{idx}.pdf"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"PDF 파일명 충돌이 너무 많음: {base}")


def slugify_filename(text: str, maxlen: int = 140) -> str:
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.replace(" ", "-")
    text = re.sub(r"_+", "_", text)
    return text[:maxlen].strip(" ._-") or "untitled"


def download_pdf(
    article: KCIArticle,
    client: HTTPClient,
    target_dir: Path,
    dry_run: bool,
) -> tuple[str, Optional[Path], str]:
    if not article.pdf_url:
        return "no-pdf-link", None, ""
    target = unique_pdf_path(target_dir, article)
    if dry_run:
        return "dry-run", target, article.pdf_url

    payload, content_type = client.get_bytes(article.pdf_url, referer=article.url)
    if not payload.startswith(b"%PDF") and "pdf" not in content_type.lower():
        raise ValueError(f"PDF 응답이 아님: content-type={content_type or 'unknown'} url={article.pdf_url}")
    target.write_bytes(payload)
    return "downloaded", target, article.pdf_url


def slugify(text: str, maxlen: int = 60) -> str:
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "", text)
    # [local divergence] 문자클래스 범위 대신 코드포인트 판별 — 옛한글·한자 확장 B 커버
    def _keep(c):
        o = ord(c)
        return (c.isalnum() or c in "_ \t" or c.isspace()
                or 0xAC00 <= o <= 0xD7A3 or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F
                or 0xA960 <= o <= 0xA97F or 0xD7B0 <= o <= 0xD7FF
                or 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FA1F
                or 0x3040 <= o <= 0x30FF or c in "ー々〆〤")
    text = "".join(c for c in text if _keep(c))
    text = re.sub(r"\s+", "-", text).strip("-_ ")
    return text[:maxlen] or "untitled"


def unique_note_path(inbox: Path, article: KCIArticle) -> Path:
    slug = slugify(article.title or article.kci_id)
    base = inbox / f"{dt.date.today().isoformat()}_kci_{slug}.md"
    if not base.exists():
        return base
    with_id = inbox / f"{dt.date.today().isoformat()}_kci_{slug}_{article.kci_id}.md"
    if not with_id.exists():
        return with_id
    stem = with_id.stem
    for idx in range(2, 1000):
        candidate = inbox / f"{stem}_{idx}.md"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"노트 파일명 충돌이 너무 많음: {with_id}")


def yaml_scalar(value: str) -> str:
    return json.dumps(value or "", ensure_ascii=False)


def yaml_list(items: list[str]) -> list[str]:
    return [f"  - {yaml_scalar(item)}" for item in items]


def curly_quotes(text: str) -> str:
    out: list[str] = []
    double_open = True
    single_open = True
    for idx, ch in enumerate(text):
        if ch == '"':
            out.append("“" if double_open else "”")
            double_open = not double_open
        elif ch == "'":
            prev_ch = text[idx - 1] if idx > 0 else ""
            next_ch = text[idx + 1] if idx + 1 < len(text) else ""
            if prev_ch.isalnum() and next_ch.isalnum():
                out.append("’")
            else:
                out.append("‘" if single_open else "’")
                single_open = not single_open
        else:
            out.append(ch)
    return "".join(out)


def display_value(value: str) -> str:
    value = clean_text(value)
    return curly_quotes(value) if value else "-"


def write_note(article: KCIArticle, inbox: Path) -> Path:
    inbox.mkdir(parents=True, exist_ok=True)
    note_path = unique_note_path(inbox, article)

    front = [
        "---",
        "type: source",
        f"title: {yaml_scalar(article.title or article.kci_id)}",
        f"primary_vault: {os.environ.get('KCI_VAULT_NAME', 'vault')}",
        "source_db: KCI",
        f"source_url: {yaml_scalar(article.url)}",
        f"source_path: {yaml_scalar(article.url)}",
        f"kci_id: {yaml_scalar(article.kci_id)}",
        f"doi: {yaml_scalar(article.doi)}",
        f"year: {yaml_scalar(article.year)}",
        f"journal: {yaml_scalar(article.journal)}",
        f"volume: {yaml_scalar(article.volume)}",
        f"issue: {yaml_scalar(article.issue)}",
        f"pages: {yaml_scalar(article.pages)}",
        f"issn: {yaml_scalar(article.issn)}",
        f"publisher: {yaml_scalar(article.publisher)}",
        f"pdf_source_url: {yaml_scalar(article.pdf_url)}",
        f"pdf_source: {yaml_scalar(article.pdf_source)}",
        "verification_scope: abstract-only",
        "pdf_status: not-acquired",
        f"nfc_applied: {str(article.nfc_applied).lower()}",
        f"arrived: {dt.date.today().isoformat()}",
        "tags:",
        "  - inbox-auto",
        "  - kci",
        "  - 학술서지",
        "---",
        "",
    ]
    if article.authors:
        front[9:9] = ["authors:", *yaml_list(article.authors)]
    else:
        front[9:9] = ["authors: []"]

    title = display_value(article.title or article.kci_id)
    authors = ", ".join(display_value(a) for a in article.authors) if article.authors else "-"
    keywords = ", ".join(display_value(k) for k in article.keywords) if article.keywords else "-"
    doi = display_value(article.doi)
    abstract = display_value(article.abstract) if article.abstract else "_KCI 상세 페이지에 초록 없음._"
    abstract_en = display_value(article.abstract_en) if article.abstract_en else ""

    body = "\n".join(front)
    body += f"# {title}\n\n"
    body += (
        "> KCI 서지와 초록만 적재한 보조 자료입니다(abstract-only — 검증 layer가 아니다). "
        "본문 PDF 확보 전에는 본문 인용이나 논증 근거로 승격하지 않습니다.\n"
    )
    body += f"> KCI: <{article.url}>\n"
    if article.doi:
        body += f"> DOI: {doi}\n"
    body += "\n## 서지\n\n"
    body += "| 항목 | 값 |\n|---|---|\n"
    body += f"| 저자 | {authors} |\n"
    body += f"| 연도 | {display_value(article.year)} |\n"
    body += f"| 학술지 | {display_value(article.journal)} |\n"
    volume_issue = display_value(article.volume)
    if article.issue:
        volume_issue = f"{volume_issue}({display_value(article.issue)})"
    body += f"| 권호 | {volume_issue} |\n"
    body += f"| 페이지 | {display_value(article.pages)} |\n"
    body += f"| 발행기관 | {display_value(article.publisher)} |\n"
    body += f"| KCI ID | {display_value(article.kci_id)} |\n"
    body += f"| DOI | {doi} |\n"
    body += f"| 키워드 | {keywords} |\n\n"
    body += "## 초록\n\n"
    body += abstract + "\n"
    if abstract_en:
        body += "\n## 영문 초록\n\n"
        body += abstract_en + "\n"
    body += "\n## 검토 후 액션\n\n"
    body += "- [ ] PDF 원문 확보\n"
    body += "- [ ] PDF 원문을 local ingest해 대조하면 그때 `verification_layer: Layer 1`로 적는다\n"
    body += "- [ ] 필요한 경우 `_논문index/`로 이동\n"

    note_path.write_text(body, encoding="utf-8")
    return note_path


class ContentMismatch(ValueError):
    """받은 상세 페이지가 요청한 논문·목록의 학술지·수집 기간과 맞지 않는다."""


CONTENT_RETRY_WAITS = (5.0, 15.0, 30.0)


def process_article(
    article_stub: KCIArticle,
    client: HTTPClient,
    inbox: Path,
    queue_dir: Path,
    pdf_output_dir: Path,
    corpus_out: Optional[Path],
    dry_run: bool,
    download_pdf_enabled: bool,
    seen: set[str],
    query: Optional[str],
    corpus_seen: Optional[set[str]] = None,
    since: Optional[int] = None,
    until: Optional[int] = None,
    corpus_replace: Optional[set[str]] = None,
) -> IngestResult:
    ts = dt.datetime.now().isoformat(timespec="seconds")
    replace_row = bool(corpus_replace and article_stub.kci_id in corpus_replace)
    # 코퍼스 수집(dry-run + --corpus-out)과 노트 생성은 완료 조건이 다르므로
    # **보는 체크포인트도 다르다.** 코퍼스 수집이 노트 체크포인트를 보면, 이미 노트를 만든
    # 논문이 코퍼스에서 통째로 빠진다(코퍼스 행은 쓴 적이 없는데도).
    corpus_mode = bool(dry_run and corpus_out is not None)
    dedupe_against = corpus_seen if (corpus_mode and corpus_seen is not None) else seen
    if article_stub.kci_id in dedupe_against or article_stub.url in dedupe_against:
        result = IngestResult(
            timestamp=ts,
            kci_id=article_stub.kci_id,
            title=article_stub.title,
            url=article_stub.url,
            action="skipped-dup",
            query=query,
            year=article_stub.year,
            pdf_url=article_stub.pdf_url or None,
        )
        append_log(queue_dir, result)
        return result

    try:
        if article_stub.local_html:
            article = read_article_html(Path(article_stub.local_html))
            article = merge_article(article, article_stub)
            problems = article_problems(article, since, until)
        else:
            # 받은 페이지가 요청한 논문인지 본다. 아니면 일시 오류처럼 쉬었다가 다시 받는다(2026-12-01 ART003067664).
            for attempt in range(len(CONTENT_RETRY_WAITS) + 1):
                article = fetch_article(client, article_stub.kci_id, article_stub)
                problems = article_problems(article, since, until)
                if not problems or attempt == len(CONTENT_RETRY_WAITS):
                    break
                wait = CONTENT_RETRY_WAITS[attempt]
                print(f"      받은 내용이 요청과 다릅니다({'; '.join(problems)}) — {wait:.0f}초 쉬고 다시 받습니다 "
                      f"({attempt + 1}/{len(CONTENT_RETRY_WAITS)})", flush=True)
                time.sleep(wait)
        if problems:
            raise ContentMismatch("받은 내용 검사 불일치: " + "; ".join(problems))
        pdf_action: Optional[str] = None
        pdf_path: Optional[Path] = None
        pdf_url: Optional[str] = article.pdf_url or None
        if download_pdf_enabled:
            pdf_action, pdf_path, pdf_url_value = download_pdf(article, client, pdf_output_dir, dry_run=True)
            pdf_url = pdf_url_value or pdf_url
        if dry_run:
            result = IngestResult(
                timestamp=ts,
                kci_id=article.kci_id,
                title=article.title,
                url=article.url,
                action="dry-run",
                query=query,
                year=article.year,
                pdf_action=pdf_action,
                pdf_path=str(pdf_path) if pdf_path else None,
                pdf_url=pdf_url,
                pdf_source=article.pdf_source or None,
                nfc_applied=article.nfc_applied,
            )
            append_log(queue_dir, result)
            append_corpus(corpus_out, article, result, query, replace=replace_row, since=since, until=until)
            if corpus_out:
                # 코퍼스 행을 쓴 뒤에만 완료로 기록한다 — 중간에 끊겨도 쓴 데까지가 완료다.
                mark_corpus_seen(queue_dir, article)
                if corpus_seen is not None:
                    corpus_seen.add(article.kci_id)
                    corpus_seen.add(article.url)
                if replace_row:
                    corpus_replace.discard(article.kci_id)
            return result

        out_path = write_note(article, inbox)
        if download_pdf_enabled:
            pdf_action, pdf_path, pdf_url_value = download_pdf(article, client, pdf_output_dir, dry_run=False)
            pdf_url = pdf_url_value or pdf_url
        mark_seen(queue_dir, article)
        seen.add(article.kci_id)
        seen.add(article.url)
        result = IngestResult(
            timestamp=ts,
            kci_id=article.kci_id,
            title=article.title,
            url=article.url,
            action="ingested",
            query=query,
            year=article.year,
            out_path=str(out_path),
            pdf_action=pdf_action,
            pdf_path=str(pdf_path) if pdf_path else None,
            pdf_url=pdf_url,
            pdf_source=article.pdf_source or None,
            nfc_applied=article.nfc_applied,
        )
        append_log(queue_dir, result)
        append_corpus(corpus_out, article, result, query, replace=replace_row, since=since, until=until)
        if replace_row:
            corpus_replace.discard(article.kci_id)
        return result
    except ContentMismatch as e:
        logging.warning("KCI 받은 내용 불일치: %s — %s", article_stub.kci_id, e)
        result = IngestResult(
            timestamp=ts,
            kci_id=article_stub.kci_id,
            title=article_stub.title,
            url=article_stub.url,
            action="failed",
            query=query,
            year=article_stub.year,
            pdf_url=article_stub.pdf_url or None,
            error=str(e),
            transient=False,
        )
        append_log(queue_dir, result)
        return result
    except Exception as e:
        logging.exception("KCI 처리 실패: %s", article_stub.kci_id)
        result = IngestResult(
            timestamp=ts,
            kci_id=article_stub.kci_id,
            title=article_stub.title,
            url=article_stub.url,
            action="failed",
            query=query,
            year=article_stub.year,
            pdf_url=article_stub.pdf_url or None,
            error=str(e),
            transient=HTTPClient._transient(e),
        )
        append_log(queue_dir, result)
        return result


def build_targets(
    args: argparse.Namespace,
    client: HTTPClient,
) -> tuple[list[KCIArticle], Optional[str]]:
    targets: list[KCIArticle] = []
    query_labels: list[str] = []

    for url in args.url or []:
        kci_id = extract_kci_id(url)
        if not kci_id:
            raise ValueError(f"KCI 논문 ID를 찾을 수 없음: {url}")
        targets.append(KCIArticle(kci_id=kci_id, url=canonical_article_url(kci_id)))

    for html_path in args.html or []:
        article = read_article_html(html_path)
        targets.append(article)

    if args.query:
        query_labels.append(f"query:{args.query}")
        targets.extend(search_kci(client, args.query, args.max, args.since, args.condition, until=args.until))

    for journal in args.journal or []:
        journal = clean_text(journal)
        if not journal:
            continue
        query_labels.append(f"journal:{journal}")
        targets.extend(search_kci_journal(
            client,
            name=journal,
            aliases=None,
            per_journal_max=args.per_journal_max,
            scan_max=args.journal_scan_max,
            since=args.since,
            until=args.until,
        ))

    if args.journal_profile:
        priorities = parse_priority_filter(args.journal_priority)
        fields = resolve_field_keys(args.journal_field, args.journal_profile)
        journals = load_journal_profile(args.journal_profile, priorities=priorities, fields=fields)
        only_sere = {sere_id_key(x) for x in (getattr(args, "journal_sere_id", None) or []) if sere_id_key(x)}
        if only_sere:
            journals = [j for j in journals if sere_id_key(j.get("kci_sere_id")) in only_sere]
            if not journals:
                raise ValueError(f"프로파일에 그 sereId 학술지가 없습니다: {', '.join(sorted(only_sere))}")
        query_labels.append(f"journal-profile:{args.journal_profile.name}")
        source = getattr(args, "journal_source", "auto")
        # 권호 목록을 다 받은 뒤에야 첫 논문 줄이 나오므로, 그동안 학술지마다 진행을 찍는다
        # (2026-11-29: 17종 5년 수집이 약 10분 동안 화면이 비어 수강생이 멈춘 줄 안다).
        print(f"논문 목록을 먼저 받습니다: 학술지 {len(journals)}종", flush=True)
        failed_journals: list[str] = []
        zero_journals: list[str] = []
        span = _checks().format_period(args.since, args.until) or "전체 기간"
        for idx, item in enumerate(journals, 1):
            journal = str(item["name"])
            aliases = [str(alias) for alias in item.get("aliases", []) if str(alias).strip()]
            sere_id = str(item.get("kci_sere_id") or "").strip()
            print(f"  ({idx}/{len(journals)}) {journal} 권호 목록 받는 중…", flush=True)
            try:
                if sere_id and source != "search":
                    found = list_sere_articles(
                        client,
                        sere_id,
                        per_journal_max=args.per_journal_max,
                        since=args.since,
                        until=args.until,
                        profile_item=item,
                    )
                else:
                    found = search_kci_journal(
                        client,
                        name=journal,
                        aliases=aliases,
                        per_journal_max=args.per_journal_max,
                        scan_max=args.journal_scan_max,
                        since=args.since,
                        until=args.until,
                        profile_item=item,
                    )
            except NETWORK_ERRORS as e:
                # 다시 시도해도 안 된 학술지 하나 때문에 나머지를 버리지 않는다(목록은 실행마다 새로 받으므로 다시 보내면 다시 시도한다)
                failed_journals.append(journal)
                print(f"      {journal} 목록을 받지 못했습니다({e}). 이 학술지는 빼고 계속합니다.", flush=True)
                continue
            targets.extend(found)
            if found:
                print(f"      {len(found)}편", flush=True)
            else:
                # 2026-12-01: 한국한시연구·漢字漢文敎育이 0편인데 아무 말 없이 지나갔다
                zero_journals.append(journal)
                print(f"      [경고] 0편 — {span} 권호에 논문이 없습니다. 목록의 sereId({sere_id or '없음'})가 맞는지, "
                      "그 기간에 실제로 발행이 없었는지 KCI 에서 확인하세요.", flush=True)
        args.zero_journals = zero_journals
        args.failed_journals = failed_journals
        if failed_journals:
            print(f"목록을 받지 못한 학술지 {len(failed_journals)}종: {', '.join(failed_journals)} — "
                  "수집이 끝난 뒤 같은 명령을 다시 보내면 이 학술지들을 다시 시도합니다(받은 논문은 건너뜁니다).",
                  flush=True)

    deduped: list[KCIArticle] = []
    ids: set[str] = set()
    for target in targets:
        if target.kci_id in ids:
            continue
        deduped.append(target)
        ids.add(target.kci_id)
    if args.query and not (args.journal or args.journal_profile):
        deduped = deduped[:args.max]
    return deduped, ";".join(query_labels) or None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="KCI 서지정보·초록 수집 (corpus JSONL; --inbox 지정 시 vault 노트 적재)")
    parser.add_argument("--url", action="append", help="KCI 논문 상세 URL. 여러 번 지정 가능")
    parser.add_argument("--html", action="append", type=Path, help="수동 저장한 KCI 논문 상세 HTML. 여러 번 지정 가능")
    parser.add_argument("--query", help="KCI 논문 검색어")
    parser.add_argument("--condition", default="KEYALL",
                        choices=["KEYALL", "INDE_TITL", "CRET_NM", "AFFI_NM", "PUBI_INSI_NM",
                                 "SERE_NM", "KEYWORD", "INDE_CONE", "ORCID"],
                        help="KCI 검색 조건. 기본 KEYALL")
    parser.add_argument("--journal", action="append", help="학술지명 검색. KCI SERE_NM 조건 사용, 여러 번 지정 가능")
    parser.add_argument("--journal-profile", nargs="?", const=DEFAULT_JOURNAL_PROFILE, type=Path,
                        help="학술지 프로필 JSON. 값 없이 쓰면 기본 한국학 프로필 사용")
    parser.add_argument("--journal-priority", action="append",
                        help="프로필 priority 필터. 예: --journal-priority 1 또는 1,2")
    parser.add_argument("--journal-field", action="append",
                        help="프로필 field 필터. 키(korean_language) 또는 프로필 field_definitions 의 이름(국어학) 모두 된다")
    parser.add_argument("--journal-sere-id", action="append",
                        help="프로필에서 이 sereId 학술지만 수집(새로 추가한 학술지만 받을 때). 여러 번 지정 가능")
    parser.add_argument("--per-journal-max", type=int, default=20, help="학술지별 적재 최대 건수. 0 = 제한 없음(연도 범위 전수)")
    parser.add_argument("--journal-scan-max", type=int, default=300,
                        help="학술지명 부분일치 결과에서 정확일치 후보를 찾기 위해 스캔할 최대 건수")
    parser.add_argument("--journal-source", choices=["auto", "search", "issues"], default="auto",
                        help="프로파일 학술지 논문 목록 원천. auto(기본)·issues = kci_sere_id 가 있으면 학술지 권호 페이지, "
                             "없으면 검색. search = 언제나 SERE_NM 검색(300건 상한·부분일치)")
    parser.add_argument("--max", type=int, default=20, help="검색 적재 최대 건수")
    parser.add_argument("--year", type=int, help="발행연도 정확 필터. 예: --year 2025")
    parser.add_argument("--since", type=int, help="발행연도 하한")
    parser.add_argument("--until", type=int, help="발행연도 상한")
    parser.add_argument("--dry-run", action="store_true", help="노트 생성과 seen 기록 없이 로그만 기록")
    parser.add_argument("--corpus-out", type=Path,
                        help="수집한 상세 서지·초록을 JSONL 코퍼스로 저장. --dry-run과 함께 써도 기록됨")
    parser.add_argument("--download-pdf", action="store_true",
                        help="상세 페이지의 PDF 후보를 PAPERS_ROOT/_global_inbox에 저장해 llm-pipeline 분류부터 태움")
    parser.add_argument("--inbox", type=Path, default=DEFAULT_INBOX, help="vault inbox 경로 (vault 적재를 쓸 때만)")
    parser.add_argument("--queue", type=Path, default=DEFAULT_QUEUE, help="작업 큐 경로 (기본: 작업 루트/.queue)")
    parser.add_argument("--pdf-output-dir", type=Path, default=DEFAULT_GLOBAL_INBOX,
                        help="PDF 저장 위치. 기본: PAPERS_ROOT/_global_inbox")
    parser.add_argument("--sleep", type=float, default=1.5, help="요청 간 sleep 초")
    parser.add_argument("--no-robots-check", action="store_true", help="명시적 허가가 있을 때만 robots.txt 확인 생략")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    if not args.url and not args.query and not args.html and not args.journal and not args.journal_profile:
        parser.error("--url, --query, --html, --journal, --journal-profile 중 하나는 필요합니다")
    if args.max < 1:
        parser.error("--max는 1 이상이어야 합니다")
    if args.per_journal_max < 0:
        parser.error("--per-journal-max는 0(제한 없음) 이상이어야 합니다")
    if args.per_journal_max and args.journal_scan_max < args.per_journal_max:
        parser.error("--journal-scan-max는 --per-journal-max 이상이어야 합니다")
    if args.year and (args.since or args.until):
        parser.error("--year는 --since 또는 --until과 함께 쓸 수 없습니다")
    if args.year:
        args.since = args.year
        args.until = args.year
    if args.since and args.until and args.until < args.since:
        parser.error("--until은 --since 이상이어야 합니다")

    DEFAULT_LOGS.mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s %(levelname)s %(message)s"
    console = logging.StreamHandler()
    console.setFormatter(ConsoleFormatter(fmt))
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format=fmt,
        handlers=[
            logging.FileHandler(DEFAULT_LOGS / "kci_ingest.log", encoding="utf-8"),
            console,
        ],
    )

    if args.max >= 100 or args.per_journal_max >= 100:
        logging.info("100건 이상 처리: kci-seen.jsonl dedupe와 kci-pending.jsonl checkpoint로 재실행 resume")

    client = HTTPClient(sleep_seconds=args.sleep, respect_robots=not args.no_robots_check)
    try:
        targets, query_label = build_targets(args, client)
    except ValueError as e:  # 프로파일에 없는 분야·sereId — 추적 대신 한 줄로 알린다
        parser.error(str(e))
    seen = load_seen(args.queue)
    # 코퍼스 수집은 노트 생성과 별개 체크포인트를 쓴다(load_corpus_seen 주석 참조).
    # 검사에 걸리는 행(다른 논문 내용·기간 밖·다른 학술지)은 받은 논문으로 치지 않고 다시 받아 바꿔 쓴다.
    if args.corpus_out:
        corpus_seen, corpus_bad = load_corpus_state(args.corpus_out, args.since, args.until)
    else:
        corpus_seen, corpus_bad = set(), {}
    corpus_replace = set(corpus_bad)
    results: list[IngestResult] = []

    print("=" * 60)
    print(f"KCI ingest - targets={len(targets)}, dry-run={args.dry_run}, since={args.since}, until={args.until}")
    print(f"inbox: {args.inbox}")
    print(f"queue: {args.queue}")
    if args.journal_profile:
        print(f"journal profile: {args.journal_profile}")
    if args.journal:
        print(f"journal queries: {len(args.journal)}")
    if args.download_pdf:
        print(f"pdf output: {args.pdf_output_dir}")
    if args.corpus_out:
        print(f"corpus out: {args.corpus_out} (이 파일에 이미 있는 {len({x for x in corpus_seen if not x.startswith('http')})}편은 건너뜀)")
        if corpus_bad:
            print(f"  이 파일에서 검사에 걸린 {len(corpus_bad)}편은 다시 받습니다:")
            for kid, why in sorted(corpus_bad.items()):
                print(f"    {kid} — {'; '.join(why)}")
    print("=" * 60)

    blocked_run = 0
    for idx, target in enumerate(targets, start=1):
        if blocked_run >= BLOCKED_AFTER:
            print(f"\nKCI가 논문 {BLOCKED_AFTER}편을 연달아 받지 않아 여기서 멈춥니다({idx - 1}/{len(targets)}). "
                  "여러 명이 같은 인터넷으로 받을 때 생길 수 있습니다. 10분쯤 뒤 같은 명령을 다시 보내면 "
                  "받은 논문은 건너뛰고 이어 받습니다.", flush=True)
            break
        print(f"[{idx}/{len(targets)}] {target.kci_id} {target.title or ''}".rstrip())
        result = process_article(
            article_stub=target,
            client=client,
            inbox=args.inbox,
            queue_dir=args.queue,
            pdf_output_dir=args.pdf_output_dir,
            corpus_out=args.corpus_out,
            dry_run=args.dry_run,
            download_pdf_enabled=args.download_pdf,
            seen=seen,
            query=query_label,
            corpus_seen=corpus_seen,
            since=args.since,
            until=args.until,
            corpus_replace=corpus_replace,
        )
        results.append(result)
        if result.action == "failed" and result.transient:
            blocked_run += 1
        elif result.action != "skipped-dup":  # 받았거나 KCI 가 응답한 실패면 막힌 것이 아니다
            blocked_run = 0
        if result.action == "ingested":
            print(f"  -> {result.out_path}")
            if result.pdf_action:
                print(f"  pdf {result.pdf_action}: {result.pdf_path or result.pdf_url or ''}")
        elif result.action == "dry-run":
            print(f"  dry-run: {result.title}")
            if result.pdf_action:
                print(f"  pdf {result.pdf_action}: {result.pdf_path or result.pdf_url or ''}")
        elif result.action == "skipped-dup":
            print("  skipped duplicate")
        else:
            print(f"  {result.action}: {result.error or ''}")

    by_action: dict[str, int] = {}
    for result in results:
        by_action[result.action] = by_action.get(result.action, 0) + 1

    print("\nsummary")
    for action, count in sorted(by_action.items()):
        print(f"  {action:<12} {count}")
    failed = [r for r in results if r.action == "failed"]
    if failed:
        print(f"받지 못한 논문 {len(failed)}편(수집을 다시 실행하면 이 논문들을 다시 시도합니다):")
        for r in failed:
            print(f"  {r.kci_id} {r.title or ''} — {r.error or ''}".rstrip())
    zero = getattr(args, "zero_journals", None) or []
    if zero:
        print(f"논문 목록이 0편인 학술지 {len(zero)}종: {', '.join(zero)} — KCI 권호 페이지와 목록의 sereId 를 확인하세요")
    missed_journals = getattr(args, "failed_journals", None) or []
    if missed_journals:
        print(f"목록을 받지 못한 학술지 {len(missed_journals)}종: {', '.join(missed_journals)}")
    left = sorted(corpus_replace)
    if left:
        print(f"검사에 걸린 채 남은 코퍼스 행 {len(left)}편: {', '.join(left)} — 이번 대상에 없거나 다시 받지 못했습니다. "
              "분석 스크립트는 이런 행을 빼고 셉니다.")
    print(f"log: {args.queue / 'kci-pending.jsonl'}")
    return 0 if not any(r.action == "failed" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
