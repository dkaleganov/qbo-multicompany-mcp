"""The text pass itself: the escape table, the cut, the counts, the roles.

These tests call the pass and its helpers directly, with synthetic payloads
and the package's own models; ``tests/test_text_in_results.py`` holds the
behaviour as a client sees it. Every expected escape here is written out
independently of the module.
"""

from __future__ import annotations

import json
import sys
import typing
import unicodedata
from contextlib import contextmanager
from dataclasses import replace as dc_replace
from datetime import datetime
from typing import Any

import anyio
import jsonschema
import pytest
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from qbo_multicompany_mcp import envelopes as E
from qbo_multicompany_mcp import live_values
from qbo_multicompany_mcp import tools as tools_mod
from qbo_multicompany_mcp import untrusted_text as U
from qbo_multicompany_mcp import vendor_payments as vp
from qbo_multicompany_mcp.errors import (
    BINDING_SOURCE,
    RESULT_SOURCE,
    ExactValueError,
    QboMcpError,
)
from qbo_multicompany_mcp.tools import make_result, register_tools, tool_errors

from .conftest import REALM_MAIN, MockIntuit, make_token_response
from .test_text_in_results import DISALLOWED_RANGES, escaped, tags

# --------------------------------------------------------------------------
# Synthetic payloads
# --------------------------------------------------------------------------


class Leaf(E.Strict):
    description: str | None = None


class Payload(E.Strict):
    id: str | None = None
    note: str | None = None
    statement: str | None = None
    summary: str | None = None
    disclosures: list[str] = []
    child: Leaf | None = None


def harden(model: E.Strict) -> dict[str, Any]:
    return U.harden(model.model_dump(mode="json"), model)


# --------------------------------------------------------------------------
# The cut and the escape
# --------------------------------------------------------------------------


@pytest.mark.parametrize("length", [3999, 4000, 4001])
def test_display_text_is_cut_at_4000_code_points(length: int) -> None:
    """Up to 4,000 code points a display field is whole; past them it keeps
    its first 4,000 and is named in its object's truncated_fields."""
    text = "".join(chr(0x61 + (i % 26)) for i in range(length))
    out = harden(Payload(note=text))
    assert out["note"] == text[:4000]
    if length > 4000:
        assert out["truncated_fields"] == ["note"] and out["truncated_field_count"] == 1
    else:
        assert "truncated_fields" not in out and "truncated_field_count" not in out


def test_a_tag_character_at_the_cut_is_kept_escaped_and_the_field_marked_cut() -> None:
    """The cut comes first and the escape after it, so a code point at
    position 4,000 is kept whole as its escape, and nothing past the cut is
    escaped or counted."""
    text = "a" * 3999 + chr(0xE0041) + chr(0xE0042) * 10
    out = harden(Payload(note=text))
    assert out["note"] == "a" * 3999 + "\\U000e0041"
    assert out["truncated_fields"] == ["note"]
    assert out["truncated_field_count"] == 1 and out["escaped_characters"] == 1


def test_a_tag_character_only_past_the_cut_is_cut_and_not_counted() -> None:
    out = harden(Payload(note="a" * 4000 + chr(0xE0041)))
    assert out["note"] == "a" * 4000
    assert out["truncated_field_count"] == 1 and "escaped_characters" not in out


def test_4000_tag_characters_become_40000_characters_with_no_cut() -> None:
    """Escaping never makes a value count as cut: 4,000 tag characters arrive
    as 40,000 characters of escapes."""
    out = harden(Payload(note=tags("q" * 4000)))
    assert out["note"] == "\\U000e0071" * 4000 and len(out["note"]) == 40000
    assert "truncated_fields" not in out and "truncated_field_count" not in out
    assert out["escaped_characters"] == 4000


def test_text_that_already_reads_like_an_escape_is_unchanged() -> None:
    out = harden(Payload(note="\\u200b and \\U000e0049"))
    assert out["note"] == "\\u200b and \\U000e0049" and "escaped_characters" not in out


def test_a_cut_item_of_a_list_is_named_with_its_index() -> None:
    """An item of a list of strings is named key[i], on the object holding
    the list."""
    out = harden(Payload(disclosures=["short", "b" * 4000 + "\u200b", "tail"]))
    assert out["disclosures"] == ["short", "b" * 4000, "tail"]
    assert out["truncated_fields"] == ["disclosures[1]"]


def test_the_marker_goes_on_the_innermost_object_holding_the_cut_value() -> None:
    """A strictly modelled child carries its own marker; its clean parent
    carries none."""
    out = harden(Payload(id="1", child=Leaf(description="d" * 4001)))
    assert out["child"]["truncated_fields"] == ["description"]
    assert "truncated_fields" not in out
    assert out["truncated_field_count"] == 1


def test_counts_are_absent_at_zero_and_each_sets_only_its_own() -> None:
    assert not set(harden(Payload(note="clean"))) & {"truncated_field_count", "escaped_characters", "truncated_fields"}
    cut_only = harden(Payload(note="c" * 4001))
    assert "truncated_field_count" in cut_only and "escaped_characters" not in cut_only
    escape_only = harden(Payload(note="e\u200b"))
    assert "escaped_characters" in escape_only and "truncated_field_count" not in escape_only
    two_cuts = harden(Payload(note="c" * 4001, child=Leaf(description="d" * 4001)))
    assert two_cuts["truncated_field_count"] == 2


def test_the_counts_come_first_in_the_pass_and_after_the_summary_in_a_result() -> None:
    """The pass puts the cut count, then the escape count, before every
    ordinary field, and moves nothing else; make_result alone moves the
    summary to the front, in the dict and in the text block."""
    model = Payload(id="1", note="\u200b" + "c" * 4000, summary="Example summary.")
    direct = harden(Payload(id="1", note="\u200b" + "c" * 4000))
    assert list(direct)[:3] == ["truncated_field_count", "escaped_characters", "id"]
    result = make_result(model)
    published = ["summary", "truncated_field_count", "escaped_characters"]
    assert list(result.structured_content)[:3] == published
    assert list(json.loads(result.content[0].text))[:3] == published


def test_a_summary_and_a_statement_are_escaped_and_never_cut() -> None:
    """A 5,000-code-point summary, and a statement display, come back whole,
    with no cut metadata; their disallowed code points are escaped."""
    out = harden(Payload(summary="s" * 5000, statement="t" * 4500 + "\u200b"))
    assert out["summary"] == "s" * 5000
    assert out["statement"] == "t" * 4500 + "\\u200b"
    assert "truncated_fields" not in out and "truncated_field_count" not in out


def test_a_summary_opens_with_a_cut_once_and_keeps_an_anomalys_wording() -> None:
    clean = U.summary_with_cut("Example: 1 row returned; completeness unknown.", 1)
    assert clean == ("PARTIAL RESULT: 1 text field was cut to 4,000 characters; truncated_fields names it. "
                     "Example: 1 row returned; completeness unknown.")
    partial = U.summary_with_cut("PARTIAL RESULT: this Example report has 1 anomaly.", 2)
    assert partial == ("PARTIAL RESULT: 2 text fields were cut to 4,000 characters; truncated_fields names each. "
                       "Also, this Example report has 1 anomaly.")


# --------------------------------------------------------------------------
# The table
# --------------------------------------------------------------------------

#: The test's own copy of the table, as 24 ranges: 2,314 code points.
TABLE = {code for low, high in DISALLOWED_RANGES for code in range(low, high + 1)}


def test_the_table_holds_exactly_the_24_ranges() -> None:
    """Over the whole code space, the production predicate holds exactly the
    test's own copy of the 24 ranges, interiors included."""
    assert len(DISALLOWED_RANGES) == 24 and len(TABLE) == 2314
    held = {code for code in range(sys.maxunicode + 1) if U.is_disallowed(chr(code))}
    assert held == TABLE


def test_the_table_against_this_interpreters_unicode_tables() -> None:
    """Every Cc but tab and line feed, every Cf and Cs, the two separators and
    the whole tag block are in it; among assigned code points it holds nothing
    outside Cc, Cf, Cs, Zl and Zp; a member this interpreter calls unassigned
    stays."""
    for code in range(sys.maxunicode + 1):
        category = unicodedata.category(chr(code))
        if category in ("Cc", "Cf", "Cs") and code not in (0x09, 0x0A):
            assert code in TABLE, f"U+{code:04X} ({category}) is not escaped"
        if code in TABLE and category != "Cn":
            assert category in ("Cc", "Cf", "Cs", "Zl", "Zp"), f"U+{code:04X} ({category}) should not be"
    assert {0x2028, 0x2029} | set(range(0xE0000, 0xE0080)) <= TABLE
    unassigned_members = [code for code in TABLE if unicodedata.category(chr(code)) == "Cn"]
    assert all(U.is_disallowed(chr(code)) for code in unassigned_members)


def _probes() -> list[int]:
    """Each range's endpoints, an interior member of every range wider than
    two code points, and the nonmembers next to each endpoint."""
    codes: set[int] = set()
    for low, high in DISALLOWED_RANGES:
        codes |= {low, high, low - 1, high + 1}
        if high - low >= 2:
            codes.add((low + high) // 2)
    return sorted(code for code in codes if 0 <= code <= sys.maxunicode)


@pytest.mark.parametrize("code", _probes(), ids=lambda code: f"U+{code:04X}")
def test_each_boundary_is_substituted_through_the_pass(code: int) -> None:
    char = chr(code)
    expected = (f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}") if code in TABLE else char
    assert harden(Payload(note=f"<{char}>"))["note"] == f"<{expected}>"


def test_tab_and_line_feed_are_kept() -> None:
    out = harden(Payload(note="a\tb\nc"))
    assert out["note"] == "a\tb\nc" and "escaped_characters" not in out


# --------------------------------------------------------------------------
# Exact values and keys
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["1\u200b", "9" * 1001], ids=["disallowed", "over-1000"])
def test_an_unsafe_exact_value_withholds_with_its_path_and_no_value(value: str) -> None:
    with pytest.raises(ExactValueError) as caught:
        harden(Payload(id=value))
    assert str(caught.value) == (
        "result withheld: id contains a disallowed code point or exceeds 1,000 code points; exact values "
        "are returned unchanged or not at all"
    )
    assert value not in repr(caught.value.args)


def test_an_unsafe_key_built_past_the_producer_is_refused_on_output() -> None:
    """The output check stands on its own: an excluded_summary key placed by
    building the envelope directly is still refused, naming only the map."""
    envelope = E.VendorPaymentsEnvelope(
        entity="acme_main", environment="sandbox", display_name_from_registry="Acme Main",
        realm_id_last4="0001", request_started_at=datetime(2026, 1, 1), fetched_at=datetime(2026, 1, 1),
        year=2025, sources=[], accounts_payable="unknown", excluded_payment_types=[], vendors=[],
        needs_review=E.NeedsReview(no_payee=[], journal_entry_vendor_lines=[]), unclassified=[],
        excluded_summary={"payee_is_\u200bx": 1}, deduplication_note="n", interpretation_note="n",
        walk_started_at=datetime(2026, 1, 1), walk_finished_at=datetime(2026, 1, 1),
    )
    with pytest.raises(ExactValueError) as caught:
        E.dump(envelope)
    assert str(caught.value).startswith("result withheld: a key of excluded_summary contains")
    assert "\u200b" not in repr(caught.value.args)


# --------------------------------------------------------------------------
# excluded_summary, checked where it is built
# --------------------------------------------------------------------------


def _state(classification: vp.Classification) -> tuple[Any, ...]:
    return dict(classification.excluded), dict(classification.origins)


def test_exclude_refuses_an_unsafe_key_a_collision_and_a_number_and_changes_nothing() -> None:
    c = vp.Classification()
    c.exclude("payee_is_customer", "Customer")
    before = _state(c)
    for key, source, text in (
        ("payee_is_\u200bx", "\u200bx", "a key of excluded_summary"),
        ("payee_is_customer", "CUSTOMER", "two different payee types"),
        ("payee_is_7", 7, "source value"),
        ("payee_is_0.1", 0.1, "source value"),
    ):
        with pytest.raises(ExactValueError, match=text) as caught:
            c.exclude(key, source)
        assert caught.value.source == BINDING_SOURCE
        assert _state(c) == before
    c.exclude("payee_is_customer", "Customer")
    assert c.excluded == {"payee_is_customer": 2}


def test_a_boolean_and_a_string_are_two_origins() -> None:
    c = vp.Classification()
    c.exclude("payee_is_true", True)
    with pytest.raises(ExactValueError, match="two different payee types"):
        c.exclude("payee_is_true", "True")


def test_the_key_bound_is_measured_after_lower_casing() -> None:
    """The nine-character prefix leaves 991 code points of type: 991 fit,
    992 don't, measured on the lower-cased key, which can be longer than the
    type (U+0130 lower-cases to two code points)."""
    fits = "a" * 991
    assert len(f"payee_is_{fits.lower()}") == 1000
    vp.Classification().exclude(f"payee_is_{fits.lower()}", fits)
    with pytest.raises(ExactValueError, match="a key of excluded_summary"):
        vp.Classification().exclude(f"payee_is_{('a' * 992).lower()}", "a" * 992)
    grows = "a" * 990 + "\u0130"
    assert len(grows) == 991 and len(grows.lower()) == 992
    with pytest.raises(ExactValueError, match="a key of excluded_summary"):
        vp.Classification().exclude(f"payee_is_{grows.lower()}", grows)


# --------------------------------------------------------------------------
# Numbers
# --------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [123, 12.0, 1e400, -1e400, float("nan"), 10**400, True, "7"],
                         ids=["int", "finite-float", "inf", "minus-inf", "nan", "oversized-int", "bool", "text"])
def test_the_optional_integer_projection(raw: Any) -> None:
    from qbo_multicompany_mcp.projections import as_optional_int

    expected = {123: 123, 12.0: 12}.get(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
    if isinstance(raw, int) and not isinstance(raw, bool):
        expected = raw
    out = as_optional_int(raw)
    assert out == expected and type(out) is type(expected)


@pytest.mark.parametrize("builder", ["ordinary", "attachment"])
def test_each_serializer_refuses_a_non_finite_number_with_fixed_text(
    builder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-finite number that gets past the projection is refused by the
    strict text writer both result builders use, with value-free text."""
    from qbo_multicompany_mcp import tools_attachments

    if builder == "ordinary":
        envelope = Payload(id="1")
        monkeypatch.setattr(tools_mod, "dump", lambda _: {"entity": "acme_main", "environment": "sandbox",
                                                         "amount": float("nan")})
        call = lambda: make_result(envelope)  # noqa: E731
    else:
        monkeypatch.setattr(tools_attachments, "dump", lambda _: {"entity": "acme_main", "environment": "sandbox",
                                                                  "amount": float("inf")})
        envelope = type("Stub", (), {"resource_uri": "qbo://acme_main/attachable/1", "content_type": "text/plain"})()
        call = lambda: tools_attachments.make_attachment_result(envelope, b"x")  # noqa: E731
    with pytest.raises(ExactValueError) as caught:
        call()
    assert str(caught.value) == "result withheld: a number in the result is not a finite JSON number"
    assert caught.value.source == RESULT_SOURCE


# --------------------------------------------------------------------------
# The role oracle
# --------------------------------------------------------------------------

#: Every display field, by owner model, pinned here. Every other string leaf
#: of every model is exact.
DISPLAY_LEAVES = {
    "AccountBlock": {"name", "fully_qualified_name", "description", "acct_num"},
    "AttachableBlock": {"file_name", "note", "category", "tag"},
    "AttachmentEnvelope": {"display_name_from_registry", "note"},
    "AttachmentListEnvelope": {"display_name_from_registry", "download_note"},
    "CandidatePaymentRow": {"vendor_name"},
    "CandidateVendorRow": {"display_name"},
    "ChangesEnvelope": {"display_name_from_registry", "completeness_reason", "note"},
    "ClassBlock": {"name", "fully_qualified_name"},
    "CompanyInfoBlock": {"company_name", "legal_name"},
    "CompanyInfoEnvelope": {"display_name_from_registry", "guard_note"},
    "CompanySettings": {"department_terminology"},
    "CustomerBlock": {"display_name", "company_name"},
    "CustomerListEnvelope": {"display_name_from_registry"},
    "DepartmentBlock": {"name", "fully_qualified_name"},
    "EntityRefBlock": {"name"},
    "EntitySummary": {"display_name_from_registry"},
    "HardExpiryBlock": {"note"},
    "IntuitBacked": {"display_name_from_registry"},
    "ItemBlock": {"name", "fully_qualified_name", "description", "purchase_description"},
    "JournalReviewLine": {"vendor_name"},
    "ListAccountsEnvelope": {"display_name_from_registry"},
    "ListEntitiesEnvelope": {"token_store_note"},
    "ListEnvelope": {"display_name_from_registry"},
    "QueryEnvelope": {"display_name_from_registry"},
    "ReferenceListEnvelope": {"display_name_from_registry", "feature_note"},
    "ReportAnomalyBlock": {"detail"},
    "ReportCellBlock": {"label"},
    "ReportColumnBlock": {"title", "parent_title"},
    "ReportEnvelope": {"display_name_from_registry", "resolution_basis", "disclosures", "note"},
    "ReportRowBlock": {"group", "scope"},
    "ServerInfoEnvelope": {"token_store_note", "credential_use_note"},
    "SourceWalked": {"reason"},
    "TaxCodeBlock": {"name", "description"},
    "TaxRateBlock": {"name", "description"},
    "TermBlock": {"name"},
    "TransactionBlock": {"private_note"},
    "TransactionEnvelope": {"display_name_from_registry"},
    "TransactionLine": {"description"},
    "TransactionListEnvelope": {"display_name_from_registry", "note"},
    "VendorBlock": {"display_name", "company_name", "tax_id_on_file_reason"},
    "VendorListEnvelope": {"display_name_from_registry"},
    "VendorPaymentsEnvelope": {"display_name_from_registry", "deduplication_note", "interpretation_note"},
    "VendorRef": {"name"},
    "WalkedList": {"display_name_from_registry"},
    "ZeroRowRecheck": {"interpretation"},
}
#: Escaped and never cut.
UNCUT_LEAVES = {"QueryEnvelope": {"statement"}, "ReportEnvelope": {"summary"},
                "TransactionListEnvelope": {"summary"}}
#: The payment-method name is exact where the reference sits, on these two
#: edges; every other edge of the shared reference model keeps its name display.
EXACT_EDGES = {("TransactionBlock", "payment_method"), ("LineDepositDetail", "payment_method")}

#: The plan's two role sets, literal: the display names and the exact names.
FREE_TEXT_LITERAL = {
    "name", "display_name", "company_name", "legal_name", "fully_qualified_name", "vendor_name",
    "display_name_from_registry", "private_note", "note", "description", "purchase_description", "text",
    "label", "title", "parent_title", "group", "scope", "file_name", "tag", "category", "acct_num",
    "department_terminology", "guard_note", "token_store_note", "credential_use_note", "download_note",
    "feature_note", "completeness_reason", "interpretation", "interpretation_note", "deduplication_note",
    "resolution_basis", "tax_id_on_file_reason", "reason", "detail", "disclosures", "summary", "statement",
}
EXACT_LITERAL = {
    "id", "entity_id", "transaction_id", "transaction_line_id", "line_id", "vendor_id", "line_num", "no_payee",
    "employer_id_last4", "realm_id_last4", "doc_number", "sku", "entity", "stale_entities", "key", "leaf_key",
    "column_key", "excluded_column_keys", "row_id", "parent_row_id", "amount", "candidate_card_amount",
    "candidate_non_card_amount", "signed_amount", "txn_date", "due_date", "company_start_date", "book_close_date",
    "inv_start_date", "create_time", "last_updated_time", "created_at", "last_updated_at", "start_period",
    "end_period", "period", "period_start", "period_end", "resolved_start", "resolved_end", "since", "fetched_at",
    "request_started_at", "walk_started_at", "walk_finished_at", "guard_checked_at", "last_refresh_at",
    "name_mismatch_checked_at", "type", "entity_type", "transaction_type", "account_type", "account_sub_type",
    "classification", "detail_type", "billable_status", "posting_type", "payment_type", "pay_type", "txn_status",
    "po_status", "email_status", "print_status", "config_type", "special_tax_type", "display_type", "status",
    "content_type", "row_type", "covers", "admitted_by", "direction", "source", "sources", "kind", "feature",
    "query_entity", "report", "report_name", "tool", "summarize_columns_by", "date_macro", "date_macro_sent",
    "accounting_method_sent", "report_basis", "accounting_basis", "accounts_payable_fault_code",
    "company_name_mismatch_difference_class", "environment", "token_store_protection", "fiscal_year_start_month",
    "country", "supported_languages", "filters_sent", "parameters_sent", "capabilities_checked",
    "filterable_transaction_types", "filterable_source_account_types", "excluded_payment_types", "types",
    "uncertain_types", "currency", "currency_basis", "home_currency", "value", "resource_uri", "download_host",
    "api_base", "sha256", "version", "build",
}


def _holds_text(annotation: Any) -> bool:
    if annotation is str or annotation is datetime or typing.get_origin(annotation) is typing.Literal:
        return True
    return any(_holds_text(argument) for argument in typing.get_args(annotation))


def _models() -> list[type[E.Strict]]:
    return sorted(
        (m for m in vars(E).values()
         if isinstance(m, type) and issubclass(m, E.Strict) and m.__module__ == E.__name__),
        key=lambda m: m.__name__,
    )


def test_the_two_literal_role_sets_are_disjoint_and_the_name_list_is_pinned() -> None:
    assert not FREE_TEXT_LITERAL & EXACT_LITERAL
    assert set(U.FREE_TEXT_KEYS) == FREE_TEXT_LITERAL
    assert set(U.UNCUT_TEXT_KEYS) == {"summary", "statement"}


def test_every_string_leaf_of_every_model_has_its_pinned_role() -> None:
    """Each model and field holding text, by owner: the production policy
    gives the pinned role, so a new field that reuses a display spelling fails
    until it is pinned here."""
    for model in _models():
        for name, info in model.model_fields.items():
            if info.exclude or not _holds_text(info.annotation):
                continue
            if model.__name__ == "ReportCellBlock" and name == "text":
                continue  # by report, admission, leaf and row slot; pinned below
            if name in UNCUT_LEAVES.get(model.__name__, set()):
                expected = U.UNCUT
            elif name in DISPLAY_LEAVES.get(model.__name__, set()):
                expected = U.DISPLAY
            else:
                expected = U.EXACT
            assert U.field_role(model.__name__, name) == expected, f"{model.__name__}.{name}"


def test_every_reference_edge_has_its_pinned_role() -> None:
    """The shared reference model's name is display on every edge but the two
    payment-method edges, where it is exact."""
    for model in _models():
        for name, info in model.model_fields.items():
            if U._model_of(info.annotation) is E.VendorRef:
                expected = U.EXACT if (model.__name__, name) in EXACT_EDGES else U.DISPLAY
                assert U.field_role("VendorRef", "name", (model.__name__, name)) == expected, f"{model.__name__}.{name}"
    assert U.field_role("PaymentMethodBlock", "name") == U.EXACT
    assert U.field_role("ServerInfoEnvelope", "name") == U.EXACT
    assert U.field_role("ReportEnvelope", "detail") == U.EXACT
    assert U.field_role("UnclassifiedRow", "reason") == U.EXACT


QUERY_ROWS = {"Account": "AccountBlock", "Attachable": "AttachableBlock", "Class": "ClassBlock",
              "Customer": "CustomerBlock", "Department": "DepartmentBlock", "Item": "ItemBlock",
              "PaymentMethod": "PaymentMethodBlock", "TaxCode": "TaxCodeBlock", "TaxRate": "TaxRateBlock",
              "Term": "TermBlock", "Vendor": "VendorBlock"}
CHANGE_ROWS = {entity: model for entity, model in QUERY_ROWS.items() if entity not in ("TaxCode", "TaxRate")}


def test_the_open_row_maps_are_pinned_and_each_projection_targets_its_models_fields() -> None:
    from qbo_multicompany_mcp.projections import has_projection, project_entity
    from qbo_multicompany_mcp.query_grammar import served_entities

    assert U.QUERY_ROW_MODELS == QUERY_ROWS
    assert U.CHANGE_ROW_MODELS == CHANGE_ROWS
    projected = {entity for entity in served_entities() if has_projection(entity)}
    assert projected == set(QUERY_ROWS)
    for entity, model_name in QUERY_ROWS.items():
        model = getattr(E, model_name)
        row = project_entity(entity, _everything(entity))
        assert set(row) <= set(model.model_fields), f"{entity}: {set(row) - set(model.model_fields)}"
        assert not set(row) & U.METADATA_NAMES


def _everything(entity: str) -> dict[str, Any]:
    """A row carrying every key any projection reads, each a string."""
    from qbo_multicompany_mcp import projections

    keys: set[str] = set()
    for value in vars(projections).values():
        if isinstance(value, tuple):
            for rule in value:
                source = getattr(rule, "source", None)
                if isinstance(source, str):
                    keys.add(source)
    return {key: "x" for key in keys} | {"Id": "1"}


#: Every allowlisted leaf, by report: exact selectors and codes, measures
#: (exact when their text is the only representation, display beside an
#: amount or an anomaly), and display text.
EXACT_LEAVES = {
    "txn_type", "doc_num", "pmt_mthd", "Item/ItemSKU", "currency", "tx_date", "due_date", "inv_date", "paid_date",
    "create_date", "last_mod_date", "account_type", "detail_acc_type", "po_status", "is_adj", "is_cleared",
    "is_ap_paid", "is_ar_paid", "is_no_post", "is_billable", "printed", "sale_sent_state", "olb_status",
    "extra_doc_num", "txn_num",
}
MEASURES = {
    "TransactionList": {"subt_nat_amount", "nat_amount", "nat_open_bal", "subt_nat_home_amount", "nat_home_amount",
                        "nat_home_open_bal", "exch_rate"},
    "ProfitAndLoss": {"total"}, "BalanceSheet": {"total"},
    "GeneralLedger": {"subt_nat_amount", "rbal_nat_amount", "quantity", "rate", "net_amount", "tax_amount"},
    "AgedPayables": {"current", "0", "1", "2", "3", "total"}, "AgedReceivables": {"current", "0", "1", "2", "3", "total"},
    "AgedPayableDetail": {"past_due", "subt_neg_amount", "subt_neg_open_bal"},
    "AgedReceivableDetail": {"subt_amount", "subt_open_bal", "past_due"},
    "ItemSales": {"Quantity", "Amount", "PercentSales", "AvgPrice", "Cogs", "GrossMargin", "GrossMarginPerc"},
    "InventoryValuationDetail": {"quantity", "rate", "home_amount", "qty_on_hand", "home_asset_value"},
    "TrialBalance": set(), "AccountList": {"account_bal"}, "CashFlow": {"total"}, "CustomerBalance": {"total"},
    "CustomerBalanceDetail": {"subt_amount", "subt_open_bal", "rbal_open_bal"},
    "CustomerIncome": {"income", "expense", "total"},
    "InventoryValuationSummary": {"Quantity", "HomeAmount", "AvgCost"},
    "JournalReport": {"debt_amt", "credit_amt", "quantity", "rate", "neg_open_bal"},
    "ProfitAndLossDetail": {"subt_nat_amount", "rbal_nat_amount"},
    "ClassSales": {"total"}, "CustomerSales": {"total"}, "DepartmentSales": {"total"}, "TaxSummary": set(),
    "TransactionListByCustomer": {"amount"}, "TransactionListByVendor": {"nat_amount"},
    "TransactionListWithSplits": {"nat_amount", "amount", "rate", "quantity", "nat_open_bal", "debt_amt", "credit_amt"},
    "VendorBalance": {"total"},
    "VendorBalanceDetail": {"subt_neg_amount", "subt_neg_open_bal", "rbal_neg_open_bal"}, "VendorExpenses": {"total"},
}


def test_every_allowlisted_report_leaf_has_its_pinned_role() -> None:
    from qbo_multicompany_mcp.reports import REPORT_SHAPES

    leaves = {leaf for shape in REPORT_SHAPES.values() for leaf in shape.allowed_keys}
    assert len(leaves) == 89
    assert set(REPORT_SHAPES) == set(MEASURES)
    for report, shape in REPORT_SHAPES.items():
        assert MEASURES[report] <= shape.allowed_keys, report
        for leaf in shape.allowed_keys:
            plain = U.report_leaf_role(report, leaf, amount=False, anomalous=False)
            beside = U.report_leaf_role(report, leaf, amount=True, anomalous=False)
            flagged = U.report_leaf_role(report, leaf, amount=False, anomalous=True)
            if leaf in EXACT_LEAVES:
                assert (plain, beside, flagged) == (U.EXACT,) * 3, (report, leaf)
            elif leaf in MEASURES[report]:
                assert (plain, beside, flagged) == (U.EXACT, U.DISPLAY, U.DISPLAY), (report, leaf)
            else:
                assert (plain, beside, flagged) == (U.DISPLAY,) * 3, (report, leaf)


def _cell_role(report: str, *, admitted_by: str | None, leaf: str | None, row_type: str = "data",
               position: int = 0, first_text: int = 0, found: bool = True) -> str:
    cells = [type("Cell", (), {"text": "t" if i >= first_text else None, "column_key": f"c{i}", "amount": None})()
             for i in range(3)]
    row = type("Row", (), {"row_type": row_type, "row_id": "0", "cells": cells})()
    records = {f"c{i}": U.ColumnRecord(leaf=leaf, index=i, admitted_by=admitted_by) for i in range(3)} if found else {}
    return U._Report(report, records, frozenset(), frozenset()).cell_role(row, position, cells[position])


def test_label_slots_shape_admissions_and_unmatched_columns() -> None:
    """A heading or subtotal row's first cell with text is display text even
    in a date column; a shape-admitted column is display text whatever its
    leaf; a cell whose column isn't found is exact."""
    for row_type in ("section_header", "section_summary"):
        assert _cell_role("GeneralLedger", admitted_by="key", leaf="tx_date", row_type=row_type) == U.DISPLAY
        assert _cell_role("GeneralLedger", admitted_by="key", leaf="tx_date", row_type=row_type,
                          position=1, first_text=1) == U.DISPLAY
        assert _cell_role("GeneralLedger", admitted_by="key", leaf="txn_type", row_type=row_type,
                          position=1, first_text=0) == U.EXACT
    for admission in ("period", "grouping", "title", "label_position"):
        assert _cell_role("ProfitAndLoss", admitted_by=admission, leaf="currency") == U.DISPLAY
    assert _cell_role("TransactionList", admitted_by="key", leaf="tx_date") == U.EXACT
    assert _cell_role("TransactionList", admitted_by="key", leaf="tx_date", found=False) == U.EXACT
    assert _cell_role("TransactionList", admitted_by=None, leaf="memo") == U.EXACT


def test_the_metadata_names_are_declared_only_where_the_pass_writes_them() -> None:
    owners = {m.__name__: set(typing.get_type_hints(m, include_extras=False)) & set(m.__dict__.get("__annotations__", {}))
              for m in _models()}
    declared = {name: {field for field in fields if field in U.METADATA_NAMES} for name, fields in owners.items()}
    assert {name for name, fields in declared.items() if fields} == {
        "Strict", "IntuitBacked", "ListEntitiesEnvelope", "ServerInfoEnvelope"}
    assert declared["Strict"] == {"truncated_fields"}
    for name in ("IntuitBacked", "ListEntitiesEnvelope", "ServerInfoEnvelope"):
        assert declared[name] == {"truncated_field_count", "escaped_characters"}
    for model in _models():
        for field, info in model.model_fields.items():
            if field in U.METADATA_NAMES:
                assert info.exclude is True and info.default is None
            assert info.alias not in U.METADATA_NAMES


# --------------------------------------------------------------------------
# The private column records
# --------------------------------------------------------------------------


def test_list_transactions_hands_the_pass_each_columns_original_record(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The short producer publishes no leaf_key, so it hands the pass a
    private record of each column: a grouped key after an excluded column has
    a physical index different from its place among the published columns."""
    from .fixtures import report_shapes as S

    mock_intuit.reports["TransactionList"] = {
        "Header": {"ReportName": "TransactionList", "StartPeriod": "2026-01-01", "EndPeriod": "2026-06-30",
                   "Currency": "USD"},
        "Columns": {"Column": [
            S.col("tx_date", "Date", "Date"), S.col("not_listed", "String", "Withheld"),
            S.col("amounts", None, "Amounts", children=[S.col("nat_amount", "Money", "Amount")]),
        ]},
        "Rows": {"Row": [S.data([S.cell("2026-02-01"), S.cell("x"), S.cell("10.00")])]},
    }
    seen: list[Any] = []
    real = E.harden

    def capture(result: Any, envelope: Any) -> Any:
        seen.append(envelope)
        return real(result, envelope)

    monkeypatch.setattr(E, "harden", capture)
    server = _server(mock_settings, registry, credentials, actor)
    result = anyio.run(lambda: server.call_tool("list_transactions", {
        "entity": "acme_main", "start_date": "2026-01-01", "end_date": "2026-06-30",
        "columns": ["tx_date", "nat_amount"]}))
    assert result.is_error is not True
    records = seen[-1]._column_records
    assert "amounts/nat_amount" in records
    assert records["amounts/nat_amount"] == U.ColumnRecord(leaf="nat_amount", index=2, admitted_by="key")
    assert [c["key"] for c in result.structured_content["columns"]].index("amounts/nat_amount") == 1


def _server(mock_settings, registry, credentials, actor, **overrides) -> MCPServer:
    settings = dc_replace(mock_settings, **overrides) if overrides else mock_settings
    settings.open_store(credentials=credentials).commit_consent(
        entity="acme_main", realm_id=REALM_MAIN, response=make_token_response(), actor=actor,
    )
    server = MCPServer(name="t", version="0")
    register_tools(server, settings, registry)
    return server


# --------------------------------------------------------------------------
# One pass per result, through the registered server
# --------------------------------------------------------------------------


def _counting(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = E.harden

    def spy(result: Any, envelope: Any) -> Any:
        calls.append("called")
        out = real(result, envelope)
        calls[-1] = "returned"
        return out

    monkeypatch.setattr(E, "harden", spy)
    return calls


@pytest.mark.parametrize("documents", [False, True], ids=["default", "documents-enabled"])
def test_the_pass_runs_once_per_result_and_never_before_one_exists(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit, monkeypatch: pytest.MonkeyPatch,
    documents: bool,
) -> None:
    """Exactly one pass on a clean success and on a planted one; none when the
    call fails before a result exists; one attempted pass when the pass itself
    withholds."""
    overrides = {"allow_documents": True, "attachment_hosts": ("127.0.0.1",)} if documents else {}
    calls = _counting(monkeypatch)
    server = _server(mock_settings, registry, credentials, actor, **overrides)
    run = lambda tool, args: anyio.run(lambda: server.call_tool(tool, {"entity": "acme_main", **args}))  # noqa: E731

    mock_intuit.tables["Vendor"] = [{"Id": "7", "DisplayName": "Example Vendor", "Active": True}]
    run("list_vendors", {})
    assert calls == ["returned"]
    mock_intuit.tables["Vendor"] = [{"Id": "7", "DisplayName": "Example\u202e Vendor", "Active": True}]
    run("list_vendors", {})
    assert calls == ["returned"] * 2
    with pytest.raises(ToolError):
        run("list_transactions", {"start_date": "2026-06-30", "end_date": "2026-01-01"})
    assert calls == ["returned"] * 2
    mock_intuit.tables["Vendor"] = [{"Id": "7\u200b", "DisplayName": "Example Vendor", "Active": True}]
    with pytest.raises(ToolError, match="result withheld"):
        run("list_vendors", {})
    assert calls == ["returned"] * 2 + ["called"]


def test_an_attachment_refused_for_size_had_one_completed_pass(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit, monkeypatch: pytest.MonkeyPatch
) -> None:
    from qbo_multicompany_mcp import attachments as attachments_mod

    from .test_attachments import PDF, _attachable_filter, attachable_rows

    mock_intuit.tables["Attachable"] = attachable_rows(mock_intuit.base_url)
    mock_intuit.filters["Attachable"] = [_attachable_filter]
    mock_intuit.files["/files/receipt.pdf"] = ("application/pdf", PDF)
    monkeypatch.setattr(attachments_mod, "MAX_ATTACHMENT_OUTPUT_BYTES", 100)
    calls = _counting(monkeypatch)
    server = _server(mock_settings, registry, credentials, actor, allow_documents=True,
                     attachment_hosts=("127.0.0.1",))
    with pytest.raises(ToolError, match="output limit"):
        anyio.run(lambda: server.call_tool("get_attachment", {"entity": "acme_main", "attachable_id": "5000"}))
    assert calls == ["returned"]


def _tool_schema(server: MCPServer, name: str) -> dict[str, Any]:
    tools = {tool.name: tool for tool in anyio.run(server.list_tools)}
    return tools[name].output_schema


def test_cuts_in_strict_open_and_change_rows_validate_and_decode_equal(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit
) -> None:
    """Through the registered path, a cut in a strictly modelled row, in an
    open query row and in a change row each carries its marker and both
    counts, the result validates against the tool's published schema, and the
    text block decodes to the structured content."""
    long_name = "n" * 4001 + "\u200b"
    mock_intuit.tables["Vendor"] = [{"Id": "7", "DisplayName": long_name, "Active": True}]
    mock_intuit.cdc = {"CDCResponse": [{"QueryResponse": [{"Vendor": [
        {"Id": "7", "DisplayName": long_name, "MetaData": {"LastUpdatedTime": "2026-09-01T00:00:00Z"}}]}]}]}
    server = _server(mock_settings, registry, credentials, actor)
    from .test_text_in_results import _since

    for tool, args, read in (
        ("list_vendors", {}, lambda b: b["rows"][0]),
        ("run_query", {"statement": "SELECT * FROM Vendor"}, lambda b: b["rows"][0]),
        ("list_changes", {"since": _since(), "types": ["Vendor"], "full": True}, lambda b: b["objects"][0]["row"]),
    ):
        result = anyio.run(lambda: server.call_tool(tool, {"entity": "acme_main", **args}))
        decoded = json.loads(result.content[0].text)
        assert decoded == result.structured_content
        assert read(decoded)["truncated_fields"] == ["display_name"]
        assert decoded["truncated_field_count"] == 1 and "escaped_characters" not in decoded
        jsonschema.validate(result.structured_content, _tool_schema(server, tool))


def test_the_published_schemas_accept_the_metadata_only_where_it_is_declared(
    mock_settings, registry, credentials, actor
) -> None:
    """Independent literal payloads, validated against the fetched output
    schema: a marker on a strictly modelled child and both counts on an
    Intuit-backed root are accepted; a payload where the declarations are
    removed from the schema is refused at that location."""
    server = _server(mock_settings, registry, credentials, actor)
    schema = _tool_schema(server, "list_vendors")
    payload = {
        "entity": "acme_main", "environment": "sandbox", "display_name_from_registry": "Acme Main",
        "realm_id_last4": "0001", "request_started_at": "2026-01-01T00:00:00Z", "fetched_at": "2026-01-01T00:00:00Z",
        "count": 1, "truncated": False, "duplicates_dropped": 0, "pages_walked": 1,
        "walk_started_at": "2026-01-01T00:00:00Z", "walk_finished_at": "2026-01-01T00:00:00Z",
        "consistency": "non_snapshot",
        "truncated_field_count": 1, "escaped_characters": 2,
        "rows": [{"id": "7", "display_name": "n" * 4000, "truncated_fields": ["display_name"]}],
    }
    jsonschema.validate(payload, schema)
    stripped = json.loads(json.dumps(schema))
    stripped["properties"].pop("truncated_field_count")
    with pytest.raises(jsonschema.ValidationError) as root:
        jsonschema.validate(payload, stripped)
    assert list(root.value.absolute_path) == []
    child = stripped
    child["properties"]["truncated_field_count"] = schema["properties"]["truncated_field_count"]
    definitions = child.get("$defs", {})
    definitions["VendorBlock"]["properties"].pop("truncated_fields")
    with pytest.raises(jsonschema.ValidationError) as nested:
        jsonschema.validate(payload, child)
    assert list(nested.value.absolute_path) == ["rows", 0]


# --------------------------------------------------------------------------
# The error boundary
# --------------------------------------------------------------------------

NEUTRAL = "result withheld: an example exact value; exact values are returned unchanged or not at all"
#: 64 characters with separators, so no run is long enough for the redactor.
KEY_64 = ("ab_" * 22)[:64]
CANARY = "Zq9BoundaryCanary"


@pytest.fixture
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process-local credential registry for this test only."""
    monkeypatch.setattr(live_values, "_VALUES", set())


def _probe_server(raise_it: Any, *, bind: tuple[str, str] | None) -> MCPServer:
    server = MCPServer(name="t", version="0")

    @server.tool(name="probe")
    def probe() -> str:
        with tool_errors() as bound:
            if bind is not None:
                bound.bind(type("Entity", (), {"key": bind[0], "environment": bind[1]})())
            raise_it()
        return "unreachable"

    return server


def _wire(server: MCPServer) -> str:
    with pytest.raises(ToolError) as caught:
        anyio.run(lambda: server.call_tool("probe", {}))
    return str(caught.value)


@pytest.mark.parametrize(
    ("pair", "suffix"),
    [
        pytest.param(("acme_main", "sandbox"), " (entity=acme_main environment=sandbox)", id="short-safe"),
        pytest.param((KEY_64, "sandbox"), f" (entity={KEY_64} environment=sandbox)", id="64-characters"),
        pytest.param((KEY_64 + "b", "sandbox"), "", id="65-characters"),
        pytest.param(("acme_main\n", "sandbox"), "", id="final-line-feed"),
        pytest.param(("acme_main", "staging"), "", id="unknown-environment"),
        pytest.param(("abcdefghijabcdefghijabcdefghijabcdefghij", "sandbox"), "", id="redactor-cuts-40-letters"),
        pytest.param(("acme_12345678", "sandbox"), "", id="redactor-cuts-eight-digits"),
        pytest.param(("a_b", "sandbox"), " (entity=a_b environment=sandbox)", id="separators"),
    ],
)
def test_a_post_dump_error_names_the_results_own_identity_or_none(
    fresh_registry: None, pair: tuple[str, str], suffix: str, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A withheld result names the result root's own company, never the
    call's binding, and only when that identity can be printed safely."""

    def raise_it() -> None:
        raise ExactValueError(NEUTRAL, source=RESULT_SOURCE, pair=pair)

    message = _wire(_probe_server(raise_it, bind=("acme_ops", "sandbox")))
    assert message == f"Error executing tool probe: {NEUTRAL}{suffix}"
    assert "acme_ops" not in message
    assert "Traceback" not in caplog.text and "Traceback" not in capsys.readouterr().err


def test_a_key_holding_a_registered_value_gets_no_suffix(
    fresh_registry: None, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """A short registered value, equal to a key or held strictly inside one,
    keeps the whole suffix out, and the value reaches no message, log or
    stream."""
    live_values.register("zq9tok")
    for key in ("zq9tok", "acme_zq9tok_main"):
        def raise_it(key: str = key) -> None:
            raise ExactValueError(NEUTRAL, source=RESULT_SOURCE, pair=(key, "sandbox"))

        message = _wire(_probe_server(raise_it, bind=None))
        assert message == f"Error executing tool probe: {NEUTRAL}"
        assert "zq9tok" not in caplog.text and "zq9tok" not in capsys.readouterr().err


def test_a_pre_dump_error_takes_the_bindings_identity_once(fresh_registry: None) -> None:
    def raise_it() -> None:
        raise ExactValueError(NEUTRAL, source=BINDING_SOURCE)

    assert _wire(_probe_server(raise_it, bind=("acme_main", "sandbox"))) == (
        f"Error executing tool probe: {NEUTRAL} (entity=acme_main environment=sandbox)"
    )
    assert _wire(_probe_server(raise_it, bind=None)) == f"Error executing tool probe: {NEUTRAL}"


def test_an_invalid_result_identity_falls_back_to_nothing(fresh_registry: None) -> None:
    def raise_it() -> None:
        raise ExactValueError(NEUTRAL, source=RESULT_SOURCE, pair=None)

    assert _wire(_probe_server(raise_it, bind=("acme_main", "sandbox"))) == f"Error executing tool probe: {NEUTRAL}"


def test_a_generic_error_keeps_its_base_text_and_its_one_binding(fresh_registry: None) -> None:
    """The existing branches are unchanged: a generic error gets the bound
    company once, and a text that already names it is left alone."""
    def generic() -> None:
        raise QboMcpError(f"an example failure for {CANARY[:0]}nothing")

    assert _wire(_probe_server(generic, bind=("acme_main", "sandbox"))) == (
        "Error executing tool probe: an example failure for nothing (entity=acme_main environment=sandbox)"
    )

    def named() -> None:
        raise QboMcpError("already named (entity=acme_main environment=sandbox)")

    assert _wire(_probe_server(named, bind=("acme_main", "sandbox"))) == (
        "Error executing tool probe: already named (entity=acme_main environment=sandbox)"
    )


def test_the_exact_error_holds_no_rejected_identity() -> None:
    error = ExactValueError(NEUTRAL, source=RESULT_SOURCE, pair=("k" * 65, "sandbox"))
    assert "k" * 65 not in repr(error.args) and "k" * 65 not in repr(vars(error))


# -- the vendor summary's binding --------------------------------------------


def _vendor_registry(tmp_path: Any, key: str) -> Any:
    import yaml

    from qbo_multicompany_mcp.registry import load_registry

    path = tmp_path / "vendor-entities.yaml"
    path.write_text(yaml.safe_dump({"entities": {
        key: {"display_name": "Acme Main", "realm_id": REALM_MAIN, "environment": "sandbox"}}}), encoding="utf-8")
    return path, load_registry(path, expected_environment="sandbox")


@pytest.mark.parametrize(
    ("key", "bound", "suffix"),
    [
        pytest.param("ab_" * 21 + "ab", False, "", id="65-characters"),
        pytest.param("acme_main", True, " (entity=acme_main environment=sandbox)", id="eligible"),
    ],
)
def test_the_vendor_summary_binds_only_an_identity_it_can_print(
    mock_settings, credentials, actor, mock_intuit: MockIntuit, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    fresh_registry: None, key: str, bound: bool, suffix: str,
) -> None:
    """The binding is observed before the failure is rendered: a key the
    suffix rule rejects leaves it empty, an eligible key fills it; the client
    reads a neutral generic failure alone, or with that one suffix."""
    from qbo_multicompany_mcp import tools_data

    assert len(key) == (65 if not bound else len(key))
    path, registry = _vendor_registry(tmp_path, key)
    mock_settings.open_store(credentials=credentials).commit_consent(
        entity=key, realm_id=REALM_MAIN, response=make_token_response(), actor=actor)
    observed: list[bool] = []
    real = tools_data.tool_errors

    @contextmanager
    def watching():
        with real() as binding:
            try:
                yield binding
            except BaseException:
                observed.append(binding.pair() is not None)
                raise

    monkeypatch.setattr(tools_data, "tool_errors", watching)

    def neutral(_: Any) -> None:
        raise QboMcpError("an example neutral failure")

    monkeypatch.setattr(vp, "require_single_currency", neutral)
    server = MCPServer(name="t", version="0")
    register_tools(server, dc_replace(mock_settings, entities_file=path), registry)
    with pytest.raises(ToolError) as caught:
        anyio.run(lambda: server.call_tool("summarize_vendor_payments", {"entity": key, "year": 2025}))
    assert observed == [bound]
    assert str(caught.value) == f"Error executing tool summarize_vendor_payments: an example neutral failure{suffix}"


@pytest.mark.parametrize("key", ["zq9val", "acme_zq9val_main"], ids=["equal", "contains"])
def test_a_value_registered_after_the_vendor_bind_keeps_the_suffix_out(
    mock_settings, credentials, actor, mock_intuit: MockIntuit, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    fresh_registry: None, key: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
) -> None:
    path, registry = _vendor_registry(tmp_path, key)
    mock_settings.open_store(credentials=credentials).commit_consent(
        entity=key, realm_id=REALM_MAIN, response=make_token_response(), actor=actor)

    def neutral(_: Any) -> None:
        live_values.register("zq9val")
        raise QboMcpError("an example neutral failure")

    monkeypatch.setattr(vp, "require_single_currency", neutral)
    server = MCPServer(name="t", version="0")
    register_tools(server, dc_replace(mock_settings, entities_file=path), registry)
    with pytest.raises(ToolError) as caught:
        anyio.run(lambda: server.call_tool("summarize_vendor_payments", {"entity": key, "year": 2025}))
    assert str(caught.value) == "Error executing tool summarize_vendor_payments: an example neutral failure"
    assert "zq9val" not in caplog.text and "zq9val" not in capsys.readouterr().err


@pytest.mark.parametrize("code", [0x2028, 0x2029], ids=["line-separator", "paragraph-separator"])
def test_both_separators_are_escaped(code: int) -> None:
    assert harden(Payload(note=f"a{chr(code)}b"))["note"] == f"a\\u{code:04x}b"


@pytest.mark.parametrize(
    "key", [pytest.param(KEY_64 + "b", id="65-characters"), pytest.param("acme_main\n", id="final-line-feed")]
)
def test_a_binding_identity_the_rule_rejects_is_never_appended(fresh_registry: None, key: str) -> None:
    """A payee-type error takes its identity from the binding, through the
    same rule: a key the rule rejects is never appended, whatever branch
    would otherwise render the error."""

    def raise_it() -> None:
        raise ExactValueError(NEUTRAL, source=BINDING_SOURCE)

    message = _wire(_probe_server(raise_it, bind=(key, "sandbox")))
    assert message == f"Error executing tool probe: {NEUTRAL}"
    assert key.strip() not in message
