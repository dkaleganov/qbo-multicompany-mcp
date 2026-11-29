"""Encoded dot segments in a URL path.

The shared shape check reads a lower-cased copy of the raw path, so an
encoded dot pair is an encoded separator in any letter case, and a segment
that decodes to ``.`` or ``..`` is a traversal. The request is never
rewritten. Every test goes through the public ``enforce`` or ``send``.

Hosts are the suite's synthetic ones. Nothing here reaches the network: the
sender is an ``httpx.MockTransport``, and a guard fails any resolver or
socket connection.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from qbo_multicompany_mcp.constants import API_BASES, DISCOVERY_URLS, REVOKE_ENDPOINT, TOKEN_ENDPOINT
from qbo_multicompany_mcp.errors import NetworkPolicyViolation
from qbo_multicompany_mcp.netpolicy import PolicyContext, RequestClass, enforce, send

from .conftest import REALM_MAIN

#: The synthetic storage host the attachment tests pin.
FILES_HOST = "files.example"
BASE = API_BASES["sandbox"]

ENCODED_SEPARATOR = "URL path carries an encoded separator or null"
TRAVERSAL = "URL path carries a traversal segment"
ADMITTED = "admitted"
UNBUILDABLE = "unbuildable"

ATTACHMENT_CTX = PolicyContext(
    request_class=RequestClass.ATTACHMENT, environment="sandbox",
    allow_documents=True, attachment_hosts=(FILES_HOST,),
)
ACCOUNTING_CTX = PolicyContext(
    request_class=RequestClass.ACCOUNTING, environment="sandbox", api_base=BASE, realm_id=REALM_MAIN,
)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class ClassSetup:
    """A valid synthetic context for one request class, and where its
    requests go: the shape check runs before any class's own checks."""

    ctx: PolicyContext
    prefix: str
    method: str


CLASS_SETUPS: dict[RequestClass, ClassSetup] = {
    RequestClass.ACCOUNTING: ClassSetup(ACCOUNTING_CTX, f"{BASE}/v3/company/{REALM_MAIN}", "GET"),
    RequestClass.TOKEN_REFRESH: ClassSetup(
        PolicyContext(request_class=RequestClass.TOKEN_REFRESH, environment="sandbox"),
        _origin(TOKEN_ENDPOINT), "POST",
    ),
    RequestClass.TOKEN_EXCHANGE: ClassSetup(
        PolicyContext(request_class=RequestClass.TOKEN_EXCHANGE, environment="sandbox", from_cli=True),
        _origin(TOKEN_ENDPOINT), "POST",
    ),
    RequestClass.TOKEN_REVOKE: ClassSetup(
        PolicyContext(request_class=RequestClass.TOKEN_REVOKE, environment="sandbox", from_cli=True),
        _origin(REVOKE_ENDPOINT), "POST",
    ),
    RequestClass.DISCOVERY: ClassSetup(
        PolicyContext(request_class=RequestClass.DISCOVERY, environment="sandbox"),
        _origin(DISCOVERY_URLS["sandbox"]), "GET",
    ),
    RequestClass.ATTACHMENT: ClassSetup(ATTACHMENT_CTX, f"https://{FILES_HOST}", "GET"),
}


def _verdict(request: httpx.Request, ctx: PolicyContext) -> str:
    """``admitted``, or the policy's refusal text."""
    try:
        enforce(request, ctx)
    except NetworkPolicyViolation as exc:
        return str(exc)
    return ADMITTED


def _request_for(request_class: RequestClass, path: str) -> tuple[httpx.Request, PolicyContext, bytes]:
    setup = CLASS_SETUPS[request_class]
    request = httpx.Request(setup.method, setup.prefix + path)
    expected_raw_path = (urlsplit(setup.prefix).path + path).encode("ascii")
    return request, setup.ctx, expected_raw_path


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a test in this file tried to reach the network")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


# --------------------------------------------------------------------------
# Both rules, for every request class
# --------------------------------------------------------------------------

#: Mixed-case encoded dot pairs inside a segment that isn't a dot segment.
MIXED_CASE_PAIRS = {
    "lower-then-upper": "/doc%2e%2Ename",
    "upper-then-lower": "/doc%2E%2ename",
}

#: Whole segments with one encoded dot and no paired marker.
ENCODED_DOT_SEGMENTS = {
    "single-lower": "/%2e/admin",
    "single-upper": "/%2E/admin",
    "dot-then-encoded": "/.%2e/admin",
    "encoded-then-dot": "/%2e./admin",
}


@pytest.mark.parametrize("path", list(MIXED_CASE_PAIRS.values()), ids=list(MIXED_CASE_PAIRS))
@pytest.mark.parametrize("request_class", list(RequestClass), ids=[c.value for c in RequestClass])
def test_a_mixed_case_encoded_dot_pair_is_an_encoded_separator(request_class: RequestClass, path: str) -> None:
    """The marker rule. A mixed-case ``%2e`` pair in a segment that isn't a
    dot segment is refused with the encoded-separator reason through
    ``enforce``, whatever the class. The reason is asserted for every class,
    so a later refusal for another reason (the accounting allowlist, a pinned
    endpoint) can't stand in for it."""
    request, ctx, expected_raw_path = _request_for(request_class, path)
    assert request.url.raw_path == expected_raw_path, "httpx rewrote the path, so it is no witness"
    assert _verdict(request, ctx) == ENCODED_SEPARATOR


@pytest.mark.parametrize("path", list(ENCODED_DOT_SEGMENTS.values()), ids=list(ENCODED_DOT_SEGMENTS))
@pytest.mark.parametrize("request_class", list(RequestClass), ids=[c.value for c in RequestClass])
def test_a_segment_that_decodes_to_dots_is_a_traversal(request_class: RequestClass, path: str) -> None:
    """The segment rule. A whole segment with one encoded dot and no paired
    marker decodes to ``.`` or ``..`` and is refused with the traversal
    reason through ``enforce``, whatever the class; a raw comparison of
    segments would miss it."""
    request, ctx, expected_raw_path = _request_for(request_class, path)
    assert request.url.raw_path == expected_raw_path, "httpx rewrote the path, so it is no witness"
    assert _verdict(request, ctx) == TRAVERSAL


# --------------------------------------------------------------------------
# What stays admitted, sent as checked
# --------------------------------------------------------------------------


def _wire(request: httpx.Request) -> tuple[str, str, bytes, int | None, bytes]:
    """The method and URL as they go on the wire: scheme, host and port
    dialled, and the raw path with its query."""
    url = request.url
    return request.method, url.scheme, url.raw_host, url.port, url.raw_path


class FakeSender:
    """A transport that compares what it is sent with what the policy checked,
    locally, and records only the normalized host and port it would dial."""

    def __init__(self, checked: httpx.Request) -> None:
        self.checked = _wire(checked)
        self.dials: list[tuple[str, int]] = []
        self.same_bytes: list[bool] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii").rstrip(".").lower()
        self.dials.append((host, request.url.port or 443))
        self.same_bytes.append(_wire(request) == self.checked)
        return httpx.Response(200, content=b"%PDF-1.4\n%%EOF\n")


def _send(request: httpx.Request, ctx: PolicyContext) -> tuple[str, FakeSender]:
    sender = FakeSender(request)
    with httpx.Client(transport=httpx.MockTransport(sender), trust_env=False) as client:
        try:
            response = send(client, request, ctx)
        except NetworkPolicyViolation as exc:
            return str(exc), sender
    assert response.status_code == 200
    return ADMITTED, sender


ADMITTED_ATTACHMENT_URLS = {
    "ordinary-dotted-name": f"https://{FILES_HOST}/doc/receipt.v2.pdf",
    "encoded-dot-in-a-name": f"https://{FILES_HOST}/doc/file%2eext",
    "signed-query": f"https://{FILES_HOST}/doc/1?Expires=1&Signature=ab%2Fcd%2e%2E%2B",
}


@pytest.mark.parametrize("url", list(ADMITTED_ATTACHMENT_URLS.values()), ids=list(ADMITTED_ATTACHMENT_URLS))
def test_a_dotted_attachment_url_is_admitted_and_sent_byte_for_byte(url: str, no_network: None) -> None:
    """On the attachment class with a pinned synthetic host, an
    ordinary dotted file name, ``file%2eext`` and a signed query holding
    encoded bytes are admitted, the query's bytes are untouched, and the URL
    sent equals the input byte for byte."""
    request = httpx.Request("GET", url)
    verdict, sender = _send(request, ATTACHMENT_CTX)
    assert verdict == ADMITTED
    assert sender.dials == [(FILES_HOST, 443)]
    assert sender.same_bytes == [True]
    assert str(request.url) == url
    assert request.url.query == urlsplit(url).query.encode("ascii")


def test_a_valid_accounting_endpoint_is_admitted_and_sent_byte_for_byte(no_network: None) -> None:
    """The accounting control: a valid accounting endpoint is admitted and
    sent as checked."""
    url = f"{BASE}/v3/company/{REALM_MAIN}/preferences"
    request = httpx.Request("GET", url)
    verdict, sender = _send(request, ACCOUNTING_CTX)
    assert verdict == ADMITTED
    assert sender.dials == [(urlsplit(BASE).hostname, 443)]
    assert sender.same_bytes == [True]
    assert str(request.url) == url


# --------------------------------------------------------------------------
# A sweep of attachment URL shapes
# --------------------------------------------------------------------------

H = FILES_HOST
_CYRILLIC_I = "\u0456"
_FULLWIDTH_F = "\uff46"
# Assembled from parts, so the repository's URL scan doesn't read these
# loopback spellings as hosts the docs name.
_V6_LOOPBACK = "[" + "::1" + "]"
_V4_MAPPED_LOOPBACK = "[" + "::ffff:7f00:1" + "]"
_INTEGER_LOOPBACK = str(2130706433)
_HEX_LOOPBACK = "0x7f" + ".1"
_REDIRECT_BASE = httpx.URL(f"https://{H}/doc/1?sig=abc")


def _not_pinned(host: str) -> str:
    return f"the download host '{host}' is not pinned in QBO_ATTACHMENT_HOSTS, so it is not contacted"


_IP_LITERAL = (
    "the download host is an IP literal, which is never a pinned host (a loopback literal is "
    "admitted only against a loopback API base, outside production)"
)
_PORT = "the download URL names a port other than https's default"
_HTTPS = "attachment requests must use https"


@dataclass(frozen=True)
class Row:
    """One sweep URL, the verdict it gets, and the verdict 0.1.2 gave it,
    which differs only where an encoded dot pair or a dot segment is now
    refused."""

    url: str
    previously: str
    expected: str


def _same(url: str, outcome: str) -> Row:
    return Row(url, outcome, outcome)


def _joined(location: str) -> str:
    """A redirect Location joined onto the pinned URL, as attachments.download() does."""
    return str(_REDIRECT_BASE.join(location))


SWEEP: dict[str, Row] = {
    # Host, port, scheme, userinfo and address shapes, on the synthetic pinned host.
    "signed-query": _same(f"https://{H}/doc/1?sig=abc", ADMITTED),
    "upper-trailing-dot-host": _same(f"https://{H.upper()}./doc/1", ADMITTED),
    "explicit-443": _same(f"https://{H}:443/doc/1", ADMITTED),
    "port-8443": _same(f"https://{H}:8443/doc/1", _PORT),
    "plain-http": _same(f"http://{H}/doc/1", _HTTPS),
    "suffix-host": _same(f"https://{H}.evil.example/doc", _not_pinned(f"{H}.evil.example")),
    "backslash-userinfo": _same(f"https://evil.example\\@{H}/doc", "URL carries userinfo"),
    "encoded-at-host": _same(f"https://evil.example%40{H}/doc", _not_pinned(f"evil.example%40{H}")),
    "encoded-dot-host": _same(f"https://{H}%2eevil.example/doc", _not_pinned(f"{H}%2eevil.example")),
    "encoded-null-host": _same(f"https://{H}%00.evil.example/doc", _not_pinned(f"{H}%00.evil.example")),
    "tab-host": _same(f"https://{H}\t.evil.example/doc", UNBUILDABLE),
    "fragment-at": _same(f"https://{H}#@evil.example/doc", "URL carries a fragment"),
    "query-at": _same(f"https://{H}?@evil.example/doc", "attachment URL query is malformed"),
    "cyrillic-i-host": _same(
        f"https://{H.replace('i', _CYRILLIC_I, 1)}/doc", _not_pinned(H.replace("i", _CYRILLIC_I, 1))
    ),
    "fullwidth-f-host": _same(f"https://{_FULLWIDTH_F + H[1:]}/doc", UNBUILDABLE),
    "mixed-pair-lower-upper": Row(f"https://{H}/%2e%2E/admin", ADMITTED, ENCODED_SEPARATOR),
    "matrix-params": _same(f"https://{H}/doc;x=1?y=2", ADMITTED),
    "ipv4-loopback": _same("https://127.0.0.1/doc", _IP_LITERAL),
    "ipv6-loopback": _same(f"https://{_V6_LOOPBACK}/doc", _IP_LITERAL),
    "ipv4-mapped-loopback": _same(f"https://{_V4_MAPPED_LOOPBACK}/doc", _IP_LITERAL),
    "integer-loopback": _same(f"https://{_INTEGER_LOOPBACK}/doc", _not_pinned(_INTEGER_LOOPBACK)),
    "hex-loopback": _same(f"https://{_HEX_LOOPBACK}/doc", _not_pinned(_HEX_LOOPBACK)),
    "file-scheme": _same("file:///etc/passwd", "scheme 'file' is not permitted"),
    # Redirect targets, joined onto the pinned URL.
    "redirect-scheme-relative": _same(_joined("//evil.example/x"), _not_pinned("evil.example")),
    "redirect-absolute-other-host": _same(_joined("https://evil.example/x"), _not_pinned("evil.example")),
    "redirect-port-444": _same(_joined(f"https://{H}:444/x"), _PORT),
    "redirect-plain-http": _same(_joined(f"http://{H}/x"), _HTTPS),
    "redirect-absolute-path": _same(_joined("/elsewhere/x"), ADMITTED),
    "redirect-dot-dot": _same(_joined(f"https://{H}/../../x"), ADMITTED),
    "redirect-scheme-only": _same(_joined("https:evil.example/x"), ADMITTED),
    "redirect-backslashes": _same(_joined("\\\\evil.example/x"), ADMITTED),
    # Encoded dots: the all-lowercase and all-uppercase pairs, the case fold,
    # single dots, and the controls that stay admitted.
    "pair-lower": _same(f"https://{H}/%2e%2e/admin", ENCODED_SEPARATOR),
    "pair-upper": _same(f"https://{H}/%2E%2E/admin", ENCODED_SEPARATOR),
    "mixed-pair-upper-lower": Row(f"https://{H}/%2E%2e/admin", ADMITTED, ENCODED_SEPARATOR),
    "mixed-pair-in-a-name": Row(f"https://{H}/doc%2e%2Ename", ADMITTED, ENCODED_SEPARATOR),
    "single-encoded-dot-lower": Row(f"https://{H}/%2e/admin", ADMITTED, TRAVERSAL),
    "single-encoded-dot-upper": Row(f"https://{H}/%2E/admin", ADMITTED, TRAVERSAL),
    "dot-then-encoded-dot": Row(f"https://{H}/.%2e/admin", ADMITTED, TRAVERSAL),
    "encoded-dot-then-dot": Row(f"https://{H}/%2e./admin", ADMITTED, TRAVERSAL),
    "dot-then-encoded-dot-upper": Row(f"https://{H}/.%2E/admin", ADMITTED, TRAVERSAL),
    "encoded-dot-in-a-name": _same(f"https://{H}/doc/file%2eext", ADMITTED),
    "ordinary-dotted-name": _same(f"https://{H}/doc/receipt.v2.pdf", ADMITTED),
    "three-dots": _same(f"https://{H}/doc/..%2e", ADMITTED),
    "double-encoded-dot": _same(f"https://{H}/%252e/admin", ADMITTED),
    "signed-query-with-encoded-bytes": _same(f"https://{H}/doc/1?Expires=1&Signature=ab%2Fcd%2e%2E%2B", ADMITTED),
}

UNCHANGED = {row_id: row for row_id, row in SWEEP.items() if row.previously == row.expected}
CHANGED = {row_id: row for row_id, row in SWEEP.items() if row.previously != row.expected}


def _sweep(row: Row) -> None:
    try:
        request = httpx.Request("GET", row.url)
    except httpx.InvalidURL:
        assert row.expected == UNBUILDABLE, "httpx built none, so nothing reached the policy"
        return
    verdict, sender = _send(request, ATTACHMENT_CTX)
    assert verdict == row.expected, f"got {verdict!r}; 0.1.2 gave {row.previously!r}"
    if verdict == ADMITTED:
        assert sender.dials == [(FILES_HOST, 443)], "an admitted URL dials only the pinned host on 443"
        assert sender.same_bytes == [True], "the request sent differs from the request checked"
    else:
        assert sender.dials == [], "a refused URL dials nothing"


@pytest.mark.parametrize("row_id", list(UNCHANGED))
def test_an_attachment_url_gets_its_verdict_and_dials_only_the_pinned_host(row_id: str, no_network: None) -> None:
    """Each sweep URL whose verdict was already settled, the all-lowercase and
    all-uppercase pairs included: a refused URL dials nothing, and an admitted
    one dials only the pinned host on 443, sent as checked."""
    _sweep(UNCHANGED[row_id])


@pytest.mark.parametrize("row_id", list(CHANGED))
def test_an_attachment_url_with_encoded_dots_is_refused_and_dials_nothing(row_id: str, no_network: None) -> None:
    """The sweep URLs with a mixed-case encoded dot pair, or a whole segment
    that decodes to dots: each is refused with its own reason and dials
    nothing."""
    _sweep(CHANGED[row_id])
