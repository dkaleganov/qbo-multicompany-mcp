"""Company-file text in results: one pass over each completed result.

Every result is dumped once (:func:`qbo_multicompany_mcp.envelopes.dump`) and
handed here, with the validated envelope it came from, before the SDK builds
either output. So the text block and ``structured_content`` stay one dump.

Each string takes its owner's role:

* **Display text**: names, memos, notes, descriptions, report text, file names
  and this server's own sentences (:data:`FREE_TEXT_KEYS`). It is cut to its
  first :data:`MAX_TEXT_CHARS` code points, then every disallowed code point in
  what is kept arrives as a visible ``\\uXXXX`` or ``\\UXXXXXXXX`` escape with
  lowercase hex digits. A cut is listed in ``truncated_fields`` of the
  innermost object holding the value. ``summary`` and ``statement`` are
  escaped and never cut (:data:`UNCUT_TEXT_KEYS`).
* **Exact values**: ids, keys, amounts, dates, enums, documented selectors and
  report data codes, and every dict key. Never changed. A result holding one
  with a disallowed code point, or over :data:`MAX_EXACT_CHARS` code points
  measured on the complete value, is withheld whole
  (:class:`~qbo_multicompany_mcp.errors.ExactValueError`); a prefix is never
  substituted.

A string's role comes from the pydantic model that declares it (the actual
validated child, so a union resolves to its concrete row model), from the
parent field for a reference model several fields share, from the entity's
model for an open query or change row, and, for a report cell's ``text``, from
the cell's report, admission, original column and row slot. Owner rules come
first; otherwise a name in :data:`FREE_TEXT_KEYS` is display text and every
other string is exact.

The escape set is a fixed table of 24 code-point ranges (2,314 code points)
built from Unicode 16.0: the control
characters other than tab and line feed, the format characters, the
surrogates, the line and paragraph separators, and the whole tag block, its
unassigned code points included. Being fixed, it doesn't depend on the
interpreter's Unicode tables.

Escaping makes these code points visible in a transcript. It doesn't stop
visible text, an attachment's contents, or characters outside the set from
carrying an instruction.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple, get_args

from pydantic import BaseModel

from .errors import (
    EXACT_KEY_TEXT,
    RESULT_SOURCE,
    ExactValueError,
    exact_path_text,
)

#: The display cut: this server's own policy, set at the largest maximum Intuit
#: reports for the fields it applies to (PrivateNote and Item Description,
#: 4,000 characters).
MAX_TEXT_CHARS: Final = 4000
#: The bound on an exact value, measured on the complete value.
MAX_EXACT_CHARS: Final = 1000

#: The disallowed code points, one range per line: Cc except TAB and LF; Cf;
#: Cs; U+2028 and U+2029; and the whole block U+E0000 to U+E007F.
DISALLOWED_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (0x0000, 0x0008),
    (0x000B, 0x001F),
    (0x007F, 0x009F),
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x180E, 0x180E),
    (0x200B, 0x200F),
    (0x2028, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x206F),
    (0xD800, 0xDFFF),
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE007F),
)

_DISALLOWED: Final = re.compile(
    "[" + "".join(f"\\U{low:08x}-\\U{high:08x}" for low, high in DISALLOWED_RANGES) + "]"
)


def is_disallowed(char: str) -> bool:
    """Whether one code point is in the escape set."""
    return _DISALLOWED.fullmatch(char) is not None


def escape_code_point(char: str) -> str:
    """``\\u`` and four lowercase hex digits, or above U+FFFF ``\\U`` and eight."""
    code = ord(char)
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def escape_text(text: str) -> tuple[str, int]:
    """``text`` with every disallowed code point escaped, and how many were."""
    count = 0

    def substitute(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return escape_code_point(match.group())

    return _DISALLOWED.sub(substitute, text), count


def exact_value_ok(value: str) -> bool:
    """Whether an exact value can be returned unchanged: no disallowed code
    point, and at most :data:`MAX_EXACT_CHARS` code points."""
    if len(value) > MAX_EXACT_CHARS or _DISALLOWED.search(value) is not None:
        return False
    return True


def without_disallowed(text: str) -> str:
    """``text`` with the disallowed code points removed. Used only to compare
    a label with a fixed caption, never to build output."""
    return _DISALLOWED.sub("", text)


# --------------------------------------------------------------------------
# Roles
# --------------------------------------------------------------------------

DISPLAY: Final = "display"
UNCUT: Final = "uncut"
EXACT: Final = "exact"

#: Display text, cut at :data:`MAX_TEXT_CHARS` and escaped, by field name.
FREE_TEXT_KEYS: Final[frozenset[str]] = frozenset(
    {
        # Names. ``display_name_from_registry`` is the operator's own registry text.
        "name",
        "display_name",
        "company_name",
        "legal_name",
        "fully_qualified_name",
        "vendor_name",
        "display_name_from_registry",
        # Memos, notes and descriptions.
        "private_note",
        "note",
        "description",
        "purchase_description",
        # Report text.
        "text",
        "label",
        "title",
        "parent_title",
        "group",
        "scope",
        # Labels and typed codes: text a user types, which no tool takes as an argument.
        "file_name",
        "tag",
        "category",
        "acct_num",
        "department_terminology",
        # This server's sentences.
        "guard_note",
        "token_store_note",
        "credential_use_note",
        "download_note",
        "feature_note",
        "completeness_reason",
        "interpretation",
        "interpretation_note",
        "deduplication_note",
        "resolution_basis",
        "tax_id_on_file_reason",
        "reason",
        "detail",
        "disclosures",
        # Escaped and never cut (UNCUT_TEXT_KEYS).
        "summary",
        "statement",
    }
)

#: The subset of :data:`FREE_TEXT_KEYS` that is escaped and never cut: this
#: server's summary sentence, which carries the partial-result disclosure, and
#: the display of a query's canonical statement, which the grammar bounds.
UNCUT_TEXT_KEYS: Final[frozenset[str]] = frozenset({"summary", "statement"})

#: Owner rules, which take precedence over the name lists: ``(model, field)``.
OWNER_RULES: Final[dict[tuple[str, str], str]] = {
    # The server's own identity.
    ("ServerInfoEnvelope", "name"): EXACT,
    # run_report's payment_method filter takes the name; an id can't stand in.
    ("PaymentMethodBlock", "name"): EXACT,
    # An enum.
    ("ReportEnvelope", "detail"): EXACT,
    # A stable reason code; SourceWalked.reason stays a sentence.
    ("UnclassifiedRow", "reason"): EXACT,
}

#: Rules for a reference model several fields share, by its parent field:
#: ``(parent model, parent field, field)``. The payment-method name feeds
#: run_report's ``payment_method`` filter.
EDGE_RULES: Final[dict[tuple[str, str, str], str]] = {
    ("TransactionBlock", "payment_method", "name"): EXACT,
    ("LineDepositDetail", "payment_method", "name"): EXACT,
}

#: The open rows. A query row takes the role of the projected entity's model,
#: one of the eleven ``project_entity`` serves.
QUERY_ROW_MODELS: Final[dict[str, str]] = {
    "Account": "AccountBlock",
    "Attachable": "AttachableBlock",
    "Class": "ClassBlock",
    "Customer": "CustomerBlock",
    "Department": "DepartmentBlock",
    "Item": "ItemBlock",
    "PaymentMethod": "PaymentMethodBlock",
    "TaxCode": "TaxCodeBlock",
    "TaxRate": "TaxRateBlock",
    "Term": "TermBlock",
    "Vendor": "VendorBlock",
}
#: A populated change row: the same set without TaxCode and TaxRate, which are
#: outside change data capture.
CHANGE_ROW_MODELS: Final[dict[str, str]] = {
    entity: model for entity, model in QUERY_ROW_MODELS.items() if entity not in ("TaxCode", "TaxRate")
}

#: The metadata names the pass writes. No model field, alias, projection
#: target or generated field uses them.
METADATA_NAMES: Final[frozenset[str]] = frozenset(
    {"truncated_fields", "truncated_field_count", "escaped_characters"}
)

# -- report cells ------------------------------------------------------------

#: How a column came to be published (``ReportColumn.admitted_by``).
ADMITTED_BY_KEY: Final = "key"
#: Admissions by shape: a period, an entity grouping, a title-admitted money
#: column and the positional label column. Their cells are display text
#: whatever the leaf is spelled.
SHAPE_ADMISSIONS: Final[frozenset[str]] = frozenset({"period", "grouping", "title", "label_position"})
#: The row types whose first cell carrying text is the heading or subtotal label.
LABEL_ROW_TYPES: Final[frozenset[str]] = frozenset({"section_header", "section_summary"})

#: In a key-admitted slot these leaves are exact: the selectors a later call takes...
REPORT_SELECTORS: Final[frozenset[str]] = frozenset(
    {"txn_type", "doc_num", "pmt_mthd", "Item/ItemSKU", "currency",
     "tx_date", "due_date", "inv_date", "paid_date", "create_date", "last_mod_date"}
)
#: ... the data codes ...
REPORT_DATA_CODES: Final[frozenset[str]] = frozenset({"account_type", "detail_acc_type", "po_status"})
#: ... the state and flag leaves ...
REPORT_FLAGS: Final[frozenset[str]] = frozenset(
    {"is_adj", "is_cleared", "is_ap_paid", "is_ar_paid", "is_no_post", "is_billable",
     "printed", "sale_sent_state", "olb_status"}
)
#: ... and the number-like ids, kept as supplied, with no promise that they
#: equal a transaction id or a ``docnum`` argument.
REPORT_NUMBER_IDS: Final[frozenset[str]] = frozenset({"extra_doc_num", "txn_num"})

#: Every measure an allowlist admits, by report and original leaf. A measure
#: cell's text is exact where it is the measure's only representation (no
#: separate ``amount``, and no anomaly for that cell), a measure carried in a
#: String column included; beside a separate exact ``amount`` it is
#: presentation text, and a malformed value keeps its anomaly and display
#: handling.
_AGING_BUCKETS: Final[frozenset[str]] = frozenset({"current", "0", "1", "2", "3", "total"})
REPORT_MEASURES: Final[dict[str, frozenset[str]]] = {
    "TransactionList": frozenset(
        {"subt_nat_amount", "nat_amount", "nat_open_bal", "subt_nat_home_amount", "nat_home_amount",
         "nat_home_open_bal", "exch_rate"}
    ),
    "ProfitAndLoss": frozenset({"total"}),
    "BalanceSheet": frozenset({"total"}),
    "GeneralLedger": frozenset({"subt_nat_amount", "rbal_nat_amount", "quantity", "rate", "net_amount", "tax_amount"}),
    "AgedPayables": _AGING_BUCKETS,
    "AgedReceivables": _AGING_BUCKETS,
    "AgedPayableDetail": frozenset({"past_due", "subt_neg_amount", "subt_neg_open_bal"}),
    "AgedReceivableDetail": frozenset({"subt_amount", "subt_open_bal", "past_due"}),
    "ItemSales": frozenset({"Quantity", "Amount", "PercentSales", "AvgPrice", "Cogs", "GrossMargin", "GrossMarginPerc"}),
    "InventoryValuationDetail": frozenset({"quantity", "rate", "home_amount", "qty_on_hand", "home_asset_value"}),
    "TrialBalance": frozenset(),
    "AccountList": frozenset({"account_bal"}),
    "CashFlow": frozenset({"total"}),
    "CustomerBalance": frozenset({"total"}),
    "CustomerBalanceDetail": frozenset({"subt_amount", "subt_open_bal", "rbal_open_bal"}),
    "CustomerIncome": frozenset({"income", "expense", "total"}),
    "InventoryValuationSummary": frozenset({"Quantity", "HomeAmount", "AvgCost"}),
    "JournalReport": frozenset({"debt_amt", "credit_amt", "quantity", "rate", "neg_open_bal"}),
    "ProfitAndLossDetail": frozenset({"subt_nat_amount", "rbal_nat_amount"}),
    "ClassSales": frozenset({"total"}),
    "CustomerSales": frozenset({"total"}),
    "DepartmentSales": frozenset({"total"}),
    "TaxSummary": frozenset(),
    "TransactionListByCustomer": frozenset({"amount"}),
    "TransactionListByVendor": frozenset({"nat_amount"}),
    "TransactionListWithSplits": frozenset(
        {"nat_amount", "amount", "rate", "quantity", "nat_open_bal", "debt_amt", "credit_amt"}
    ),
    "VendorBalance": frozenset({"total"}),
    "VendorBalanceDetail": frozenset({"subt_neg_amount", "subt_neg_open_bal", "rbal_neg_open_bal"}),
    "VendorExpenses": frozenset({"total"}),
}

#: The anomaly kinds that apply to one cell: its value could not be read.
_CELL_ANOMALIES: Final[frozenset[str]] = frozenset({"malformed_amount", "malformed_cell"})

#: The GeneralLedger opening-balance label, on its structural row.
OPENING_BALANCE_REPORT: Final = "GeneralLedger"
OPENING_BALANCE_LABEL: Final = "Beginning Balance"
_OPENING_DATE_LEAF: Final = "tx_date"
_OPENING_BALANCE_LEAF: Final = "rbal_nat_amount"


class ColumnRecord(NamedTuple):
    """A published report column's original record, kept by both report
    producers for the pass and never serialized: its declared leaf (``None``
    for a synthetic key), its physical index and how it was admitted."""

    leaf: str | None
    index: int
    admitted_by: str | None


def column_records(columns: Iterable[Any]) -> dict[str, ColumnRecord]:
    """Each published column's record, keyed by its final unique key. The leaf
    is the declared ColKey, never derived by splitting the key: the literal
    leaf ``Item/ItemSKU`` holds a slash."""
    return {
        column.key: ColumnRecord(leaf=column.leaf_key, index=column.index, admitted_by=column.admitted_by)
        for column in columns
    }


def field_role(owner: str | None, key: str, edge: tuple[str, str] | None = None) -> str:
    """The role of a string field: an owner rule first, then a rule for the
    reference model's parent field, then the name lists. ``owner`` is the
    declaring model's name, ``edge`` the parent model and field a reference
    model sits under."""
    if owner is not None and (owner, key) in OWNER_RULES:
        return OWNER_RULES[(owner, key)]
    if edge is not None and (edge[0], edge[1], key) in EDGE_RULES:
        return EDGE_RULES[(edge[0], edge[1], key)]
    if key in FREE_TEXT_KEYS:
        return UNCUT if key in UNCUT_TEXT_KEYS else DISPLAY
    return EXACT


def report_leaf_role(report: str, leaf: str, *, amount: bool, anomalous: bool) -> str:
    """The role of a key-admitted data cell's text by report and original leaf."""
    if leaf in REPORT_SELECTORS or leaf in REPORT_DATA_CODES or leaf in REPORT_FLAGS or leaf in REPORT_NUMBER_IDS:
        return EXACT
    if leaf in REPORT_MEASURES.get(report, frozenset()):
        if amount or anomalous:
            return DISPLAY
        return EXACT
    return DISPLAY


@dataclass(frozen=True, slots=True)
class _Report:
    """What a report cell's role is read from."""

    name: str
    records: Mapping[str, ColumnRecord]
    anomalous: frozenset[tuple[str | None, str | None]]
    opening_rows: frozenset[str]

    @classmethod
    def of(cls, envelope: BaseModel) -> _Report | None:
        records = getattr(envelope, "_column_records", None)
        name = getattr(envelope, "report_name", None)
        if records is None or not isinstance(name, str):
            return None
        anomalous = frozenset(
            (anomaly.row_id, anomaly.column_key)
            for anomaly in getattr(envelope, "anomalies", ())
            if anomaly.kind in _CELL_ANOMALIES or anomaly.row_id is None
        )
        return cls(name, records, anomalous, _opening_rows(name, getattr(envelope, "rows", ()), records))

    def cell_role(self, row: Any, position: int, cell: Any) -> str:
        """The role of one cell's text: report, admission, original leaf, row
        type and position, in that order."""
        # 1. The label slot: in a heading or subtotal row, the first cell
        # carrying text, even when its physical column is a date column.
        if row.row_type in LABEL_ROW_TYPES:
            first = next((i for i, c in enumerate(row.cells) if c.text is not None), None)
            if position == first:
                return DISPLAY
        record = self.records.get(cell.column_key)
        # 5. A column that isn't found is an incomplete machine slot.
        if record is None:
            return EXACT
        # 2. A column admitted by its shape.
        if record.admitted_by in SHAPE_ADMISSIONS:
            return DISPLAY
        if record.admitted_by != ADMITTED_BY_KEY or record.leaf is None:
            return EXACT
        # 1, continued: GeneralLedger's opening-balance label on its own row.
        if row.row_id in self.opening_rows and record.leaf == _OPENING_DATE_LEAF:
            return DISPLAY
        # 3 and 4. The original leaf.
        anomalous = (row.row_id, cell.column_key) in self.anomalous or (None, cell.column_key) in self.anomalous
        return report_leaf_role(self.name, record.leaf, amount=cell.amount is not None, anomalous=anomalous)


def _opening_rows(name: str, rows: Iterable[Any], records: Mapping[str, ColumnRecord]) -> frozenset[str]:
    """GeneralLedger rows that hold an opening-balance label: the first data
    row of an account section, from its original layout (every transaction and
    detail slot empty, the running balance filled) and its caption (the fixed
    label, once disallowed code points are set aside). Anything less is an
    ambiguous sparse row, and its date slot stays exact."""
    if name != OPENING_BALANCE_REPORT:
        return frozenset()
    seen: set[str] = set()
    found: set[str] = set()
    for row in rows:
        if row.row_type != "data" or row.parent_row_id is None or row.parent_row_id in seen:
            continue
        seen.add(row.parent_row_id)
        if _is_opening_row(row, records):
            found.add(row.row_id)
    return frozenset(found)


def _is_opening_row(row: Any, records: Mapping[str, ColumnRecord]) -> bool:
    date_text: str | None = None
    balance_filled = False
    for cell in row.cells:
        record = records.get(cell.column_key)
        leaf = record.leaf if record is not None and record.admitted_by == ADMITTED_BY_KEY else None
        if leaf == _OPENING_DATE_LEAF:
            date_text = cell.text
        elif leaf == _OPENING_BALANCE_LEAF:
            balance_filled = cell.text is not None
        elif cell.text is not None:
            return False
    return balance_filled and date_text is not None and without_disallowed(date_text) == OPENING_BALANCE_LABEL


# --------------------------------------------------------------------------
# The pass
# --------------------------------------------------------------------------

#: A field name printed in an error path; any other prints as ``?``.
_PRINTABLE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

PARTIAL_MARKER: Final = "PARTIAL RESULT: "


def summary_with_cut(summary: str, cuts: int) -> str:
    """A report summary that opens with its cut: the marker once, the new
    clause first, and an anomaly's own wording kept after "Also,"."""
    clause = (
        "1 text field was cut to 4,000 characters; truncated_fields names it. "
        if cuts == 1
        else f"{cuts:,} text fields were cut to 4,000 characters; truncated_fields names each. "
    )
    if summary.startswith(PARTIAL_MARKER):
        return f"{PARTIAL_MARKER}{clause}Also, {summary[len(PARTIAL_MARKER):]}"
    return f"{PARTIAL_MARKER}{clause}{summary}"


def _model_of(annotation: Any) -> type[BaseModel] | None:
    """The first pydantic model an annotation holds, at any depth."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for argument in get_args(annotation):
        found = _model_of(argument)
        if found is not None:
            return found
    return None


def _envelope_model(name: str) -> type[BaseModel] | None:
    from . import envelopes

    model = getattr(envelopes, name, None)
    return model if isinstance(model, type) and issubclass(model, BaseModel) else None


@dataclass(slots=True)
class _Pass:
    """One walk of one result."""

    pair: tuple[str, str] | None
    report: _Report | None
    cuts: int = 0
    escapes: int = 0
    _models: dict[str, type[BaseModel] | None] = field(default_factory=dict)

    # -- errors ------------------------------------------------------------

    def withheld(self, path: tuple[str, ...]) -> ExactValueError:
        return ExactValueError(exact_path_text(_render(path)), source=RESULT_SOURCE, pair=self.pair)

    # -- keys --------------------------------------------------------------

    def check_key(self, key: Any, path: tuple[str, ...], *, map_label: str | None) -> None:
        if isinstance(key, str) and exact_value_ok(key):
            return
        if map_label is not None:
            raise ExactValueError(EXACT_KEY_TEXT, source=RESULT_SOURCE, pair=self.pair)
        raise self.withheld(path + ("?",))

    # -- strings -----------------------------------------------------------

    def string(self, value: str, role: str, path: tuple[str, ...], marker: list[str], name: str) -> str:
        if role == EXACT:
            if not exact_value_ok(value):
                raise self.withheld(path)
            return value
        return self.display(value, cut=role != UNCUT, marker=marker, name=name)

    def display(self, value: str, *, cut: bool, marker: list[str], name: str) -> str:
        was_cut = cut and len(value) > MAX_TEXT_CHARS
        kept = value[:MAX_TEXT_CHARS] if was_cut else value
        escaped, count = escape_text(kept)
        if was_cut:
            self.cuts += 1
            marker.append(name)
        self.escapes += count
        return escaped

    def role(self, owner: type[BaseModel] | None, key: str, edge: tuple[str, str] | None) -> str:
        return field_role(owner.__name__ if owner is not None else None, key, edge)

    # -- containers --------------------------------------------------------

    def model(self, name: str | None) -> type[BaseModel] | None:
        if name is None:
            return None
        if name not in self._models:
            self._models[name] = _envelope_model(name)
        return self._models[name]

    def mapping(
        self,
        value: Mapping[str, Any],
        owner: type[BaseModel] | None,
        instance: Any,
        path: tuple[str, ...],
        *,
        edge: tuple[str, str] | None = None,
        parent_cuts: list[str] | None = None,
        map_label: str | None = None,
        row: Any = None,
        position: int | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        cuts_here: list[str] = []
        fields = owner.model_fields if owner is not None else {}
        for key, child in value.items():
            self.check_key(key, path, map_label=map_label)
            marker = cuts_here
            info = fields.get(key)
            here = path + (key if info is not None and _PRINTABLE.fullmatch(key) else "?",)
            child_instance = getattr(instance, key, None) if isinstance(instance, BaseModel) and info is not None else None
            if isinstance(child, str):
                if owner is not None and owner.__name__ == "ReportCellBlock" and key == "text":
                    role = self.report.cell_role(row, position, instance) if self.report and row is not None else EXACT
                else:
                    role = self.role(owner, key, edge)
                out[key] = self.string(child, role, here, marker, key)
            elif isinstance(child, Mapping):
                out[key] = self.nested(child, owner, key, info, child_instance, here, marker, instance)
            elif isinstance(child, list):
                out[key] = self.sequence(child, owner, key, info, child_instance, here, marker, instance)
            else:
                out[key] = child
        if cuts_here:
            out["truncated_fields"] = cuts_here
        return out

    def nested(
        self,
        child: Mapping[str, Any],
        owner: type[BaseModel] | None,
        key: str,
        info: Any,
        child_instance: Any,
        path: tuple[str, ...],
        marker: list[str],
        instance: Any,
    ) -> dict[str, Any]:
        owner_name = owner.__name__ if owner is not None else None
        if isinstance(child_instance, BaseModel):
            return self.mapping(child, type(child_instance), child_instance, path,
                                edge=(owner_name or "", key), parent_cuts=marker)
        if owner_name == "ChangedObject" and key == "row":
            entity = getattr(instance, "entity_type", None)
            model = self.model(CHANGE_ROW_MODELS.get(entity)) if isinstance(entity, str) else None
            return self.mapping(child, model, None, path, parent_cuts=marker)
        if owner_name == "VendorPaymentsEnvelope" and key == "excluded_summary":
            return self.mapping(child, None, None, path, parent_cuts=marker, map_label="excluded_summary")
        nested_model = _model_of(info.annotation) if info is not None else None
        return self.mapping(child, nested_model, None, path, edge=(owner_name or "", key), parent_cuts=marker)

    def sequence(
        self,
        items: list[Any],
        owner: type[BaseModel] | None,
        key: str,
        info: Any,
        child_instance: Any,
        path: tuple[str, ...],
        marker: list[str],
        instance: Any,
    ) -> list[Any]:
        owner_name = owner.__name__ if owner is not None else None
        instances = child_instance if isinstance(child_instance, list) else [None] * len(items)
        open_model = None
        if owner_name == "QueryEnvelope" and key == "rows":
            entity = getattr(instance, "query_entity", None)
            open_model = self.model(QUERY_ROW_MODELS.get(entity)) if isinstance(entity, str) else None
        item_model = _model_of(info.annotation) if info is not None else None
        out: list[Any] = []
        for index, (item, item_instance) in enumerate(zip(items, instances)):
            here = path[:-1] + (f"{path[-1]}[{index}]",)
            if isinstance(item, str):
                out.append(self.string(item, self.role(owner, key, None), here, marker, f"{key}[{index}]"))
            elif isinstance(item, Mapping):
                if isinstance(item_instance, BaseModel):
                    is_row = type(item_instance).__name__ == "ReportRowBlock"
                    out.append(self.row(item, item_instance, here, marker) if is_row else
                               self.mapping(item, type(item_instance), item_instance, here,
                                            edge=(owner_name or "", key), parent_cuts=marker))
                elif owner_name == "QueryEnvelope" and key == "rows":
                    out.append(self.mapping(item, open_model, None, here, parent_cuts=marker))
                else:
                    out.append(self.mapping(item, item_model, None, here, parent_cuts=marker))
            elif isinstance(item, list):
                out.append(self.sequence(item, None, key, None, None, here, marker, None))
            else:
                out.append(item)
        return out

    def row(self, value: Mapping[str, Any], row: Any, path: tuple[str, ...], marker: list[str]) -> dict[str, Any]:
        """A report row: its cells take the role their report gives them."""
        out: dict[str, Any] = {}
        cuts_here: list[str] = []
        owner = type(row)
        for key, child in value.items():
            self.check_key(key, path, map_label=None)
            here = path + (key if key in owner.model_fields and _PRINTABLE.fullmatch(key) else "?",)
            if key == "cells" and isinstance(child, list):
                cells: list[Any] = []
                for position, (cell, cell_instance) in enumerate(zip(child, row.cells)):
                    cell_path = here[:-1] + (f"{here[-1]}[{position}]",)
                    cells.append(self.mapping(cell, type(cell_instance), cell_instance, cell_path,
                                              parent_cuts=cuts_here, row=row, position=position))
                out[key] = cells
            elif isinstance(child, str):
                out[key] = self.string(child, self.role(owner, key, None), here, cuts_here, key)
            else:
                out[key] = child
        if cuts_here:
            out["truncated_fields"] = cuts_here
        return out


def _render(path: tuple[str, ...]) -> str:
    return ".".join(path) if path else "?"


def _root_pair(result: Mapping[str, Any]) -> tuple[str, str] | None:
    entity, environment = result.get("entity"), result.get("environment")
    if isinstance(entity, str) and isinstance(environment, str):
        return entity, environment
    return None


def harden(result: dict[str, Any], envelope: BaseModel) -> dict[str, Any]:
    """The one pass over a completed result (module docstring).

    ``result`` is the envelope's JSON dump, ``envelope`` the validated
    envelope it came from, so each string's owner is known. Returns the
    result with display text cut and escaped, the sparse counts first (the
    cut count, then the escape count), and any summary rewritten to open with
    a cut. It never moves ``summary``: :func:`qbo_multicompany_mcp.tools.make_result`
    stays its only mover. Raises :class:`ExactValueError` for an exact value
    that can't be returned unchanged, before anything is returned.
    """
    state = _Pass(pair=_root_pair(result), report=_Report.of(envelope))
    hardened = state.mapping(result, type(envelope), envelope, ())
    if state.cuts and isinstance(hardened.get("summary"), str):
        hardened["summary"] = summary_with_cut(hardened["summary"], state.cuts)
    counts = {
        name: count
        for name, count in (("truncated_field_count", state.cuts), ("escaped_characters", state.escapes))
        if count
    }
    return {**counts, **hardened}
