"""A backslash inside a query literal is refused.

``\\'`` is this server's only escape. How Intuit's query language reads
``\\\\`` has not been observed (docs/api-findings.md, item 20): under the
reading where it is no escape, a literal ending in a backslash would not close
where this parser thinks it does, and the rest of the caller's statement would
become syntax. So the parser refuses ``\\\\`` before anything is rendered, the
single renderer refuses a backslash, and the four tools that put an id or a
vendor into a query refuse one before anything that can make a request.

Every test here uses names that exist in 0.1.2 as well, so each regression
(R) test runs against the frozen release and fails there on its assertion.
"""

from __future__ import annotations

import logging
from dataclasses import replace as dc_replace
from typing import Any

import anyio
import httpx
import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from qbo_multicompany_mcp.query_grammar import QueryError, escape_literal, parse
from qbo_multicompany_mcp.session import QboSession
from qbo_multicompany_mcp.tools import register_tools

from .conftest import REALM_MAIN, MockIntuit, make_token_response

#: Caller text that no package string contains.
MARKER = "Zq9BackslashMarker"

LITERAL_REFUSAL = (
    "a backslash is not allowed inside a literal (position {position}); "
    "this server's only escape is \\' for an apostrophe"
)
RENDER_REFUSAL = (
    "a backslash is not allowed in a value sent to QuickBooks; "
    "this server's only escape is \\' for an apostrophe"
)


def _refused_by_parse(statement: str) -> QueryError | None:
    try:
        parse(statement)
    except QueryError as exc:
        return exc
    return None


# --------------------------------------------------------------------------
# The parser refuses \\ before anything is rendered
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "literal",
    [
        pytest.param(f"'{MARKER}C:\\\\'", id="trailing"),
        pytest.param(f"'{MARKER}a\\\\b'", id="paired"),
        pytest.param(f"'\\\\{MARKER}'", id="leading"),
    ],
)
def test_the_parser_refuses_a_backslash_inside_a_literal(
    literal: str, caplog: pytest.LogCaptureFixture
) -> None:
    """``parse()`` itself refuses ``\\\\`` in a literal, with the fixed
    text and the position of the first backslash, and neither the error nor
    the log holds the caller's text. 0.1.2 parses these and renders them."""
    statement = f"SELECT * FROM Vendor WHERE DisplayName = {literal}"
    caplog.set_level(logging.DEBUG)

    refused = _refused_by_parse(statement)

    assert refused is not None, "parse() accepted a backslash inside a literal"
    assert str(refused) == LITERAL_REFUSAL.format(position=statement.index("\\"))
    assert MARKER not in str(refused)
    assert MARKER not in caplog.text


def test_a_malformed_escape_is_still_refused_without_the_callers_text(caplog: pytest.LogCaptureFixture) -> None:
    """An escape 0.1.2 already refused stays refused, and its text repeats
    nothing the caller wrote."""
    statement = f"SELECT * FROM Vendor WHERE DisplayName = '{MARKER}\\x'"
    caplog.set_level(logging.DEBUG)

    refused = _refused_by_parse(statement)

    assert refused is not None
    assert str(refused).startswith("unsupported escape sequence in a literal (position ")
    assert MARKER not in str(refused)
    assert MARKER not in caplog.text


# --------------------------------------------------------------------------
# The apostrophe escape, LIKE and the URL encoding are unchanged
# --------------------------------------------------------------------------


def test_the_apostrophe_escape_like_and_the_url_encoding_are_unchanged() -> None:
    """``O\\'Brien`` round-trips; LIKE's ``%`` is untouched; the
    statement is URL-encoded exactly once."""
    parsed = parse("SELECT * FROM Vendor WHERE DisplayName = 'O\\'Brien'")
    assert parsed.conditions[0].values == ("O'Brien",)
    assert parsed.canonical() == "SELECT * FROM Vendor WHERE DisplayName = 'O\\'Brien'"

    like = parse("SELECT * FROM Vendor WHERE DisplayName LIKE '25%'")
    assert like.conditions[0].values == ("25%",)
    assert like.canonical().endswith("DisplayName LIKE '25%'")

    statement = parse("SELECT * FROM Vendor WHERE DisplayName = 'O\\'Brien & Co'").canonical()
    request = httpx.Request("GET", "https://x.example.com/v3/company/1/query", params={"query": statement})
    from urllib.parse import parse_qs, urlsplit

    raw = urlsplit(str(request.url)).query
    assert parse_qs(raw)["query"][0] == statement
    assert "%25" not in raw


# --------------------------------------------------------------------------
# The single renderer refuses a backslash
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["a\\b", "a\\'b", "C:\\"], ids=["interior", "before-apostrophe", "trailing"])
def test_escape_literal_refuses_a_backslash(value: str) -> None:
    """``escape_literal()``, called alone, refuses a backslash with
    fixed text. 0.1.2 doubled it."""
    try:
        rendered: str | None = escape_literal(value)
    except QueryError as exc:
        rendered = None
        assert str(exc) == RENDER_REFUSAL
    assert rendered is None, "escape_literal() rendered a backslash"


# --------------------------------------------------------------------------
# Each id-taking tool refuses before anything that can make a request
# --------------------------------------------------------------------------


def _cold_server(mock_settings, registry, credentials, actor, *, documents: bool) -> MCPServer:
    """A fresh server, so no guard is cached: a stored synthetic credential
    and, for get_attachment, documents enabled with a host pinned."""
    settings = mock_settings
    if documents:
        settings = dc_replace(mock_settings, allow_documents=True, attachment_hosts=("127.0.0.1",))
    settings.open_store(credentials=credentials).commit_consent(
        entity="acme_main", realm_id=REALM_MAIN, response=make_token_response(), actor=actor,
    )
    server = MCPServer(name="t", version="0")
    register_tools(server, settings, registry)
    return server


ID_TOOLS = [
    pytest.param("get_transaction", {"transaction_type": "Purchase", "id": f"{MARKER}\\"}, "id", False,
                 id="get_transaction"),
    pytest.param("list_attachments", {"transaction_type": "Purchase", "transaction_id": f"{MARKER}\\"},
                 "transaction_id", False, id="list_attachments"),
    pytest.param("get_attachment", {"attachable_id": f"{MARKER}\\"}, "attachable_id", True, id="get_attachment"),
    pytest.param("summarize_vendor_payments", {"year": 2025, "vendor": f"{MARKER}\\"}, "vendor", False,
                 id="summarize_vendor_payments"),
]


@pytest.mark.parametrize(("tool", "arguments", "parameter", "documents"), ID_TOOLS)
def test_each_id_taking_tool_refuses_a_backslash_before_any_request(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit,
    patch_refresh, monkeypatch: pytest.MonkeyPatch,
    tool: str, arguments: dict[str, Any], parameter: str, documents: bool,
) -> None:
    """On a cold session with working synthetic credentials and a
    valid type pairing, a backslash in the value draws the tool's own refusal,
    and nothing happens first: no readiness call, no token refresh and no
    request of any kind. 0.1.2 reached readiness and sent the query."""
    server = _cold_server(mock_settings, registry, credentials, actor, documents=documents)
    readiness: list[str] = []
    original = QboSession.ensure_ready

    def observed(self: QboSession, entity: Any, *args: Any, **kwargs: Any) -> Any:
        readiness.append(entity.key)
        return original(self, entity, *args, **kwargs)

    monkeypatch.setattr(QboSession, "ensure_ready", observed)
    refreshed = patch_refresh(lambda count, kwargs: make_token_response())

    refusal: str | None = None
    try:
        anyio.run(lambda: server.call_tool(tool, {"entity": "acme_main", **arguments}))
    except ToolError as exc:
        refusal = str(exc)

    assert readiness == [], "readiness ran before the backslash refusal"
    assert refreshed == [], "a token refresh ran before the backslash refusal"
    assert mock_intuit.requests == [] and mock_intuit.report_queries == [] and mock_intuit.cdc_queries == [], (
        "a request was made before the backslash refusal"
    )
    assert refusal is not None, "the call answered"
    assert f"{parameter} may not contain a backslash; nothing was requested." in refusal
    assert MARKER not in refusal


# --------------------------------------------------------------------------
# A literal ending in a backslash, followed by text that would become syntax
# --------------------------------------------------------------------------


def test_a_literal_ending_in_a_backslash_is_refused_before_rendering() -> None:
    """A literal ending in a backslash, followed by text that would become
    syntax under a lexer where ``\\\\`` is no escape, is refused by ``parse()``
    before anything is rendered. No claim about Intuit's lexer follows from it."""
    caller = (
        "SELECT * FROM Vendor WHERE DisplayName = 'C:\\\\' AND CompanyName = ' OR X = 1 AND CompanyName = '"
    )
    refused = _refused_by_parse(caller)
    assert refused is not None, "the simulated statement parsed and would be rendered"
    assert str(refused) == LITERAL_REFUSAL.format(position=caller.index("\\"))
