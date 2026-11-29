"""A clean result is unchanged.

One call for each result family, with fixed inputs and nothing to escape, cut
or refuse, compared with the same call frozen from release 0.1.2 in
``fixtures/clean_results_0_1_2.json``: strict JSON (no NaN or infinity), with
scalar types and values, list order and key order at every depth. Values that
change from run to run (timestamps, ages, the loopback port) are set aside
first, and the version fields are compared on their own.

``QBO_RECORD_CLEAN_RESULTS=<file>`` writes the observed results there instead
of comparing; that is how the fixture was frozen, from the 0.1.2 tree.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.server import MCPServer

from qbo_multicompany_mcp import __version__
from qbo_multicompany_mcp.tools import register_tools

from .conftest import REALM_MAIN, MockIntuit, make_token_response
from .fixtures import report_shapes as S
from .test_attachments import PDF, _attachable_filter, attachable_rows

FROZEN = Path(__file__).parent / "fixtures" / "clean_results_0_1_2.json"

#: Fields whose values change from run to run, set aside before comparing.
VARYING = frozenset({
    "request_started_at", "fetched_at", "walk_started_at", "walk_finished_at", "guard_checked_at",
    "last_refresh_at", "name_mismatch_checked_at", "refresh_age_seconds", "days_to_refresh_token_expiry",
    "days_to_access_token_expiry", "api_base", "since",
})
VERSION_FIELDS = ("version", "build")


def _strict(text: str) -> Any:
    def refuse(constant: str) -> Any:
        raise ValueError(f"non-finite constant {constant}")

    return json.loads(text, parse_constant=refuse)


def _set_aside(value: Any, *, under: str | None = None) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key in VARYING:
                out[key] = "<varies>"
            elif key == "refresh_token_hard_expiry" and isinstance(item, dict):
                out[key] = {k: ("<varies>" if k in ("days", "note") else v) for k, v in item.items()}
            else:
                out[key] = _set_aside(item, under=key)
        return out
    if isinstance(value, list):
        return [_set_aside(item, under=under) for item in value]
    return value


TRANSACTION_LIST = {
    "Header": {"ReportName": "TransactionList", "StartPeriod": "2026-01-01", "EndPeriod": "2026-06-30",
               "Currency": "USD"},
    "Columns": {"Column": [
        S.col("tx_date", "Date", "Date"), S.col("txn_type", "String", "Type"), S.col("doc_num", "String", "Num"),
        S.col("memo", "String", "Memo"), S.col("subt_nat_amount", "Money", "Amount"),
    ]},
    "Rows": {"Row": [S.data([S.cell("2026-02-01"), S.cell("Purchase", "42"), S.cell("00123"),
                             S.cell("Example memo"), S.cell("1,234.50")])]},
}


def _seed(mock: MockIntuit) -> None:
    mock.tables["Vendor"] = [{"Id": "7", "DisplayName": "Example Vendor", "Active": True, "Balance": 12.5}]
    mock.tables["Customer"] = [{"Id": "8", "DisplayName": "Example Customer", "Active": True}]
    mock.tables["Item"] = [{"Id": "9", "Name": "Example Item", "Sku": "SKU-001", "Type": "Service",
                            "UnitPrice": 10.0, "Level": 0}]
    mock.tables["Purchase"] = [{
        "Id": "42", "TxnDate": "2025-03-01", "TotalAmt": 100.0, "PaymentType": "Cash", "DocNumber": "00123",
        "PrivateNote": "Example note", "EntityRef": {"value": "7", "name": "Example Vendor", "type": "Vendor"},
        "Line": [{"Id": "1", "Amount": 100.0, "DetailType": "AccountBasedExpenseLineDetail",
                  "Description": "Example line",
                  "AccountBasedExpenseLineDetail": {"AccountRef": {"value": "2", "name": "Rent"}}}],
    }]
    mock.tables["Attachable"] = attachable_rows(mock.base_url)
    mock.filters["Attachable"] = [_attachable_filter]
    mock.files["/files/receipt.pdf"] = ("application/pdf", PDF)
    mock.reports["TransactionList"] = TRANSACTION_LIST
    mock.reports["GeneralLedger"] = S.general_ledger()
    mock.reports["AgedPayables"] = S.aged_payables()
    mock.reports["TrialBalance"] = S.trial_balance()
    mock.cdc = {"CDCResponse": [{"QueryResponse": [
        {"Vendor": [{"Id": "7", "DisplayName": "Example Vendor", "MetaData": {"LastUpdatedTime": "2026-09-01T00:00:00Z"}}]},
    ]}]}


#: One clean call per result family.
CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "list_entities": ("list_entities", {}),
    "server_info": ("server_info", {}),
    "get_company_info": ("get_company_info", {"entity": "acme_main"}),
    "list_accounts": ("list_accounts", {"entity": "acme_main"}),
    "list_vendors": ("list_vendors", {"entity": "acme_main"}),
    "list_customers": ("list_customers", {"entity": "acme_main"}),
    "run_query": ("run_query", {"entity": "acme_main", "statement": "SELECT * FROM Vendor"}),
    "get_transaction": ("get_transaction", {"entity": "acme_main", "transaction_type": "Purchase", "id": "42"}),
    "list_transactions": ("list_transactions", {"entity": "acme_main", "start_date": "2026-01-01",
                                                "end_date": "2026-06-30"}),
    "report_general_ledger": ("report_general_ledger", {"entity": "acme_main", "start_date": "2026-01-01",
                                                        "end_date": "2026-06-30"}),
    "report_aging": ("report_aging", {"entity": "acme_main", "side": "payables"}),
    "run_report": ("run_report", {"entity": "acme_main", "report": "TrialBalance"}),
    "summarize_vendor_payments": ("summarize_vendor_payments", {"entity": "acme_main", "year": 2025,
                                                                "detail": "rows"}),
    "list_reference_data": ("list_reference_data", {"entity": "acme_main", "kind": "items"}),
    "list_attachments": ("list_attachments", {"entity": "acme_main"}),
    "get_attachment": ("get_attachment", {"entity": "acme_main", "attachable_id": "5000"}),
    "list_changes": ("list_changes", {"entity": "acme_main", "types": ["Vendor"], "full": True}),
}


def _arguments(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The change feed reaches back 30 days, so its ``since`` is a day ago."""
    if tool != "list_changes":
        return arguments
    from datetime import UTC, datetime, timedelta

    since = (datetime.now(UTC) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    return {**arguments, "since": since}


def _observe(mock_settings, registry, credentials, actor, mock_intuit: MockIntuit) -> dict[str, Any]:
    _seed(mock_intuit)
    settings = dc_replace(mock_settings, allow_documents=True, attachment_hosts=("127.0.0.1",))
    settings.open_store(credentials=credentials).commit_consent(
        entity="acme_main", realm_id=REALM_MAIN, response=make_token_response(), actor=actor,
    )
    server = MCPServer(name="t", version="0")
    register_tools(server, settings, registry)
    observed: dict[str, Any] = {}
    for label, (tool, arguments) in CALLS.items():
        result = anyio.run(lambda: server.call_tool(tool, _arguments(tool, arguments)))
        assert result.is_error is not True, label
        decoded = _strict(result.content[0].text)
        assert decoded == result.structured_content, label
        entry: dict[str, Any] = {"result": _set_aside(decoded)}
        if tool == "get_attachment":
            blob = base64.b64decode(result.content[1].resource.blob)
            entry["resource"] = {"uri": str(result.content[1].resource.uri),
                                 "sha256": hashlib.sha256(blob).hexdigest()}
        observed[label] = entry
    return observed


def test_every_clean_result_equals_the_frozen_release(
    mock_settings, registry, credentials, actor, mock_intuit: MockIntuit
) -> None:
    observed = _observe(mock_settings, registry, credentials, actor, mock_intuit)
    versions = {field: observed["server_info"]["result"][field] for field in VERSION_FIELDS}
    for field in VERSION_FIELDS:
        observed["server_info"]["result"][field] = "<version>"
    record = os.environ.get("QBO_RECORD_CLEAN_RESULTS")
    if record:
        Path(record).write_text(json.dumps(observed, indent=1, ensure_ascii=False, allow_nan=False) + "\n",
                                encoding="utf-8")
        pytest.skip(f"recorded {len(observed)} results")
    assert versions == {"version": __version__, "build": __version__}
    frozen = _strict(FROZEN.read_text(encoding="utf-8"))
    assert list(observed) == list(frozen)
    for label in frozen:
        assert json.dumps(observed[label], ensure_ascii=False, allow_nan=False) == json.dumps(
            frozen[label], ensure_ascii=False, allow_nan=False
        ), label
    flat = json.dumps(observed)
    for name in ("truncated_fields", "truncated_field_count", "escaped_characters"):
        assert name not in flat
