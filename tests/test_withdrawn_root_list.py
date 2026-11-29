"""The withdrawn-root list, pinned by value.

The client-factory tests in ``test_trust_store.py`` replace the list, and the
bundle the lock installs no longer holds the root, so neither would notice a
wrong digit here. This test would.
"""

from __future__ import annotations

from qbo_multicompany_mcp.netpolicy import WITHDRAWN_ROOT_SHA256


def test_the_withdrawn_list_is_exactly_the_emsign_g3_fingerprint() -> None:
    """``WITHDRAWN_ROOT_SHA256`` equals a set holding the published SHA-256 of
    emSign ECC Root CA - G3's DER, written here as a literal (PYSEC-2026-4320,
    GHSA-6q48-6c7w-9gw2)."""
    assert isinstance(WITHDRAWN_ROOT_SHA256, frozenset)
    assert WITHDRAWN_ROOT_SHA256 == {"86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"}
