# -*- coding: utf-8 -*-
"""PreToolUse(Write|Edit|MultiEdit): 한글·한자가 든 스크립트가 깨진 채 만들어지는 것만 막는다.

막는 경우는 셋뿐이다(CJK-TEXT-CONTRACT.md E4·E5).
  1. .ps1/.psm1/.psd1 을 Write 로 쓰는데 내용에 비ASCII가 있고 첫 글자가 BOM(U+FEFF)이 아니다.
     (Windows PowerShell 5.1 은 BOM 없는 파일을 ANSI(cp949)로 읽어 한글 경로·문자열이 깨진다.)
  2. .ps1/.psm1/.psd1 을 Edit·MultiEdit 로 고치는데 이번에 넣는 글에 비ASCII가 있고 그 파일에 BOM이 없다.
  3. .bat/.cmd 에 이번에 쓰는 글에 비ASCII가 있다.
     (chcp 뒤 줄 시작이 밀려 echo·REM 이 명령으로 실행된다.)
그 밖은 모두 통과한다 — 다른 확장자, ASCII 만 넣는 수정, 없는 파일의 Edit, 다른 도구.
이 훅 자체가 실패해도 통과한다(작업을 막지 않는다).

시험: tests/test_script_encoding_harness.py
"""
import json
import os
import sys

PS_EXT = (".ps1", ".psm1", ".psd1")
BAT_EXT = (".bat", ".cmd")
BOM = "﻿"


def non_ascii(s):
    return any(ord(c) > 127 for c in s.lstrip(BOM))


def file_has_bom(path):
    try:
        with open(path, "rb") as f:
            return f.read(3) == b"\xef\xbb\xbf"
    except OSError:
        return None  # 파일 없음·못 읽음


def decide(data):
    """막을 까닭(문자열) 또는 None."""
    tool = data.get("tool_name") or ""
    ti = data.get("tool_input") or {}
    path = ti.get("file_path") or ""
    low = path.lower()
    if tool == "Write":
        new_texts = [ti.get("content") or ""]
    elif tool == "Edit":
        new_texts = [ti.get("new_string") or ""]
    elif tool == "MultiEdit":
        new_texts = [(e or {}).get("new_string") or "" for e in (ti.get("edits") or [])]
    else:
        return None
    if not any(non_ascii(t) for t in new_texts):
        return None

    if low.endswith(BAT_EXT):
        return ("%s: .bat/.cmd 에 한글·한자를 넣으면 cmd 가 줄을 밀어 읽어 엉뚱한 명령이 실행된다. "
                "배치 파일은 ASCII 로만 쓰고, 한글 경로·문구는 Python 파일로 옮기거나 인자로 넘긴다."
                % os.path.basename(path))

    if low.endswith(PS_EXT):
        if tool == "Write":
            if (ti.get("content") or "").startswith(BOM):
                return None
            return ("%s: 한글·한자가 든 PowerShell 스크립트인데 BOM이 없다(5.1 이 cp949 로 읽어 깨진다). "
                    "같은 내용의 맨 앞에 U+FEFF 한 글자를 붙여 다시 Write 하거나, Python 파일로 옮긴다."
                    % os.path.basename(path))
        if file_has_bom(path) is False:
            return ("%s: 이 파일에는 BOM이 없는데 이번 수정이 한글·한자를 넣는다(5.1 이 cp949 로 읽어 깨진다). "
                    "파일 전체를 맨 앞에 U+FEFF 를 붙여 Write 로 다시 쓰거나, 한글은 인자·별도 파일로 뺀다."
                    % os.path.basename(path))
    return None


def main(raw=None):
    """raw: 훅 입력 JSON 바이트(없으면 표준 입력). 종료 코드 — 0 통과, 2 거부(까닭은 stderr)."""
    try:
        if raw is None:
            raw = sys.stdin.buffer.read()
        reason = decide(json.loads(raw.decode("utf-8", errors="replace") or "{}"))
    except Exception:
        return 0  # 훅이 고장 나도 작업은 막지 않는다
    if not reason:
        return 0
    if hasattr(sys.stderr, "reconfigure"):  # 콘솔이 cp949 여도 까닭이 깨지지 않게(CJK 계약 E3)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.write("[script_encoding_gate] " + reason + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
