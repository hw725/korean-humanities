"""지식 저장소(Obsidian vault 등) 없이 쓰는 사람의 구조분석 노트 — 일반 마크다운 기본값(2026-11-29).

사용자: 「옵시디언 안 쓰는 사람에게는 논문 구조분석을 일반 마크다운 파일로 출력해줘야지 맞을 것 같네」
「옵시디언도 분명 사람마다 구조가 다를 거고」 — 저장소 구조는 binding 이 맡고, binding 이 없으면 일반 마크다운이다.

- `기존 위키와의 연결` 절은 선택이다(있으면 순서는 그대로 검사).
- `--plain`(check_page(plain=True))이면 위키링크·임베드와 위키 절이 오류다 — 다른 뷰어에서 깨진 글자로 보인다.
- `--plain` 없이(vault 쪽 기존 호출)는 위키링크를 문제 삼지 않는다.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))
import check_structure as cs  # noqa: E402
from test_check_structure import TEXT, GOOD_TREE, page  # noqa: E402

WIKI = "## 기존 위키와의 연결\n라.\n\n"


class PlainMarkdownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def errs(self, content, **kw):
        p = self.dir / "n.md"
        p.write_text(content, encoding="utf-8")
        return cs.check_page(p, TEXT, None, **kw)

    def test_wiki_section_is_optional(self):
        note = page()
        self.assertIn(WIKI, note)
        self.assertEqual(self.errs(note.replace(WIKI, "")), [])

    def test_wiki_section_order_still_checked_when_present(self):
        note = page().replace(WIKI, "")
        moved = note.replace("## 서지 정보", "## 기존 위키와의 연결\n라.\n\n## 서지 정보", 1)
        self.assertTrue(any("절 순서" in x for x in self.errs(moved)))

    def test_plain_rejects_wikilinks_and_wiki_section(self):
        note = page().replace(WIKI, "").replace("## 학술 대화\n다.", "## 학술 대화\n다. [[김윤식]] ![[그림.png]]")
        e = self.errs(note, plain=True)
        self.assertTrue(any("[[김윤식]]" in x for x in e), e)
        self.assertTrue(any("![[그림.png]]" in x for x in e), e)
        e2 = self.errs(page(), plain=True)
        self.assertTrue(any("기존 위키와의 연결" in x for x in e2), e2)
        self.assertEqual(self.errs(page().replace(WIKI, ""), plain=True), [])

    def test_vault_mode_allows_wikilinks(self):
        note = page().replace("## 학술 대화\n다.", "## 학술 대화\n다. [[김윤식]]")
        self.assertEqual(self.errs(note), [])

    def test_wikilink_inside_code_is_not_flagged(self):
        note = page().replace(WIKI, "").replace("## 학술 대화\n다.", "## 학술 대화\n다. `[[예시]]`")
        self.assertEqual(self.errs(note, plain=True), [])

    def test_cli_plain_flag(self):
        text = self.dir / "x.md"
        text.write_text(TEXT, encoding="utf-8")
        note = self.dir / "p.md"
        note.write_text(page(), encoding="utf-8")
        script = HERE.parent / "scripts" / "check_structure.py"
        run = lambda *a: subprocess.run([sys.executable, str(script), "page", str(note), "--text", str(text), *a],
                                        capture_output=True, text=True, encoding="utf-8").returncode
        self.assertEqual(run(), 0)
        self.assertEqual(run("--plain"), 1)


if __name__ == "__main__":
    unittest.main()
