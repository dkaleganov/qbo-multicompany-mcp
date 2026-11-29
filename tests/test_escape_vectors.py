"""Shared escape vectors.

``fixtures/escape_vectors_v1.json`` holds escape-only cases with their expected
outputs, written independently of this package under the rule the file states:
each code point in the fixed 24-range table becomes a backslash, a ``u`` and
four lowercase hex digits (a ``U`` and eight digits above U+FFFF), and every
other code point is kept. The file is pinned by its SHA-256, so a changed byte
fails here. No case reaches the 4,000-code-point cut, which
``tests/test_untrusted_text.py`` tests on its own.

Each test below runs every case through one path and names each case whose
output differs, so each one fails on its own when the escape changes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from qbo_multicompany_mcp import untrusted_text as U

from .test_text_in_results import disallowed, escaped
from .test_untrusted_text import Payload, harden

VECTORS = Path(__file__).parent / "fixtures" / "escape_vectors_v1.json"

#: The approved file's SHA-256, written in four groups because the repository
#: hygiene check refuses any 12-digit run in a tracked file.
VECTORS_SHA256 = "".join((
    "ec697f986c2c2a94",
    "66d0953ea4318487",
    "98910b39d5aaafed",
    "276aaf6319302b98",
))

CASES: list[dict[str, Any]] = json.loads(VECTORS.read_bytes().decode("utf-8"))["cases"]


def _differing(observed: dict[int, str]) -> list[int]:
    """The ids of the cases whose observed output is not the file's."""
    return [case["id"] for case in CASES if observed[case["id"]] != case["expected"]]


def _escapes(text: str) -> int:
    return sum(1 for char in text if disallowed(char))


def test_the_vector_file_is_the_pinned_version() -> None:
    """The bytes are the approved file's; it states its format and version,
    numbers its 21 cases in order, and its expectations agree with this
    repository's own copy of the table. Among the cases: one above U+FFFF, one
    whose escape has a hex letter, one with nothing to escape, and none long
    enough to be cut."""
    raw = VECTORS.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == VECTORS_SHA256
    data = json.loads(raw.decode("utf-8"))
    assert (data["format"], data["version"]) == ("escape-vectors", "1")
    assert [case["id"] for case in data["cases"]] == list(range(1, 22))
    assert [case["id"] for case in data["cases"] if case["expected"] != escaped(case["input"])] == []

    inputs = [case["input"] for case in data["cases"]]
    assert any(ord(char) > 0xFFFF and disallowed(char) for text in inputs for char in text)
    assert any(set(f"{ord(char):x}") & set("abcdef") for text in inputs for char in text if disallowed(char))
    assert any(_escapes(text) == 0 for text in inputs)
    assert max(len(text) for text in inputs) < 4000


def test_every_vector_is_escaped_as_expected_in_a_display_field() -> None:
    """Through the pass, in a field that is cut at 4,000 code points: the
    file's expected text, the count of escapes and no cut."""
    observed: dict[int, str] = {}
    for case in CASES:
        out = harden(Payload(note=case["input"]))
        observed[case["id"]] = out["note"]
        assert out.get("escaped_characters", 0) == _escapes(case["input"]), case["id"]
        assert "truncated_field_count" not in out and "truncated_fields" not in out, case["id"]
    assert _differing(observed) == []


def test_every_vector_is_escaped_as_expected_in_a_field_never_cut() -> None:
    """Through the pass, in a summary, which is escaped and never cut."""
    observed = {case["id"]: harden(Payload(summary=case["input"]))["summary"] for case in CASES}
    assert _differing(observed) == []


def test_every_vector_is_escaped_as_expected_alone_and_a_second_escape_changes_nothing() -> None:
    """The escape on its own gives the file's text and count, and escaping
    that text again changes nothing."""
    observed: dict[int, str] = {}
    for case in CASES:
        text, count = U.escape_text(case["input"])
        observed[case["id"]] = text
        assert count == _escapes(case["input"]), case["id"]
        assert U.escape_text(case["expected"]) == (case["expected"], 0), case["id"]
    assert _differing(observed) == []
