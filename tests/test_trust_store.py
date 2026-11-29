"""The trust store every HTTP client is built on, and the lock that pins it.

The roots are certifi's bundle, read when a client is built, minus a short
list of roots certifi withdrew, and every block of that bundle must first load
in OpenSSL as exactly one CA. The tests reach that through the public builders
-- ``isolated_tls``, ``isolated_client`` and ``isolated_transport`` -- and
``certifi.where``, never through a private helper, and they patch the
withdrawn-root list with ``raising=False``: each one also runs against a build
that has no list, and fails there on what its factory does.

Certificates are generated here with ``cryptography`` (public certificates
only), independently of the code under test, and every bundle is a file in
``tmp_path``. Nothing here reaches the network or writes a key log.
"""

from __future__ import annotations

import base64
import hashlib
import os
import ssl
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import certifi
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from packaging.requirements import Requirement
from packaging.version import Version

import qbo_multicompany_mcp
from qbo_multicompany_mcp import netpolicy
from qbo_multicompany_mcp.errors import NetworkPolicyViolation

#: emSign ECC Root CA - G3: the SHA-256 of its DER, as certifi prints it above
#: the certificate (PYSEC-2026-4320, GHSA-6q48-6c7w-9gw2).
G3_SHA256 = "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"

#: The one text a refused bundle gets.
REFUSAL = "refusing TLS trust bundle: unable to load a complete set of permitted CA certificates"

#: The first certifi release the advisory recommends (PYSEC-2026-4320).
CERTIFI_FLOOR = Version("2026.10.19")

BEGIN = "-----BEGIN CERTIFICATE-----"
END = "-----END CERTIFICATE-----"


# --------------------------------------------------------------------------
# Synthetic certificates and certifi-shaped bundles
# --------------------------------------------------------------------------


def _certificate(common_name: str, *, ca: bool, key: Any = None) -> x509.Certificate:
    """A self-signed certificate: a CA, or an end-entity one when ``ca`` is False."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
    return builder.sign(key, hashes.SHA256())


def _der(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.DER)


def _sha256(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def _entry(certificate: x509.Certificate, label: str) -> str:
    """One certificate as certifi lays it out: a blank line, comment lines,
    then the PEM block (cryptography's encoding, not the code under test's)."""
    return (
        f"\n# Issuer: CN={label}\n# Subject: CN={label}\n# Label: \"{label}\"\n"
        f"# SHA256 Fingerprint: {_sha256(_der(certificate))}\n"
        + certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    )


def _block(body: bytes, *, label: str = "CERTIFICATE") -> str:
    """A well-framed block around arbitrary bytes, in 64-character lines."""
    encoded = base64.b64encode(body).decode("ascii")
    lines = [encoded[i:i + 64] for i in range(0, len(encoded), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"


def _fingerprints(context: ssl.SSLContext) -> set[str]:
    return {_sha256(der) for der in context.get_ca_certs(binary_form=True)}


def _subjects(context: ssl.SSLContext) -> list[str]:
    """CA subject names, for failure messages only."""
    return sorted(
        ", ".join(f"{key}={value}" for rdn in ca["subject"] for key, value in rdn)
        for ca in context.get_ca_certs()
    )


@dataclass(frozen=True)
class Pki:
    """Public test certificates: two CAs, a CA sharing one's subject, a non-CA."""

    retained: x509.Certificate
    other: x509.Certificate
    other_twin: x509.Certificate
    end_entity: x509.Certificate


@pytest.fixture(scope="module")
def pki() -> Pki:
    return Pki(
        retained=_certificate("Synthetic Retained Root", ca=True),
        other=_certificate("Synthetic Other Root", ca=True),
        # Same subject as `other`, a different key: matching is by the DER's
        # SHA-256, never by name.
        other_twin=_certificate("Synthetic Other Root", ca=True),
        end_entity=_certificate("synthetic-leaf.example", ca=False),
    )


@pytest.fixture
def bundle_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[bytes], Path]:
    """Write a bundle and point ``certifi.where`` at it, as the clients read
    it: through the module attribute, at call time."""

    def install(content: bytes, name: str = "cacert.pem") -> Path:
        path = tmp_path / name
        path.write_bytes(content)
        monkeypatch.setattr(certifi, "where", lambda: str(path))
        return path

    return install


@pytest.fixture
def factory_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """A forwarding spy on the client-context factory, ``ssl.create_default_context``,
    at the module attribute both releases look it up through."""
    calls: list[dict[str, Any]] = []
    real = ssl.create_default_context

    def spy(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        calls.append({"args": args, "kwargs": sorted(kwargs)})
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", spy)
    return calls


@pytest.fixture(autouse=True)
def no_key_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here writes a real key log."""
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)


def _withdraw(monkeypatch: pytest.MonkeyPatch, *certificates: x509.Certificate) -> None:
    """Replace the withdrawn-root list. ``raising=False``: a build without
    the list gets the attribute created and ignored, and its factory's own
    behaviour decides the result."""
    listed = frozenset(_sha256(_der(certificate)) for certificate in certificates)
    monkeypatch.setattr(netpolicy, "WITHDRAWN_ROOT_SHA256", listed, raising=False)


# --------------------------------------------------------------------------
# The installed bundle, through the real factory
# --------------------------------------------------------------------------


def test_no_client_context_trusts_the_withdrawn_emsign_g3_root() -> None:
    """No CA in ``isolated_tls()`` has emSign ECC Root CA - G3's SHA-256,
    written here as a literal. certifi shipped the root from 2019.03.09 until
    2026.10.18 removed it; subject names are diagnostics only."""
    context = netpolicy.isolated_tls()
    ders = context.get_ca_certs(binary_form=True)
    matched = [
        ", ".join(f"{key}={value}" for rdn in ca["subject"] for key, value in rdn)
        for der, ca in zip(ders, context.get_ca_certs(), strict=True)
        if _sha256(der) == G3_SHA256
    ]
    print(f"certifi {certifi.__version__} at {certifi.where()}: {len(ders)} CAs; G3 subject(s): {matched}")
    assert G3_SHA256 not in {_sha256(der) for der in ders}, f"trusted: {matched}"


# --------------------------------------------------------------------------
# The declared floor and the locked versions, from the tree under test
# --------------------------------------------------------------------------


def _tree_under_test() -> Path:
    """The source tree the imported package comes from: the clone under test,
    or the mutation gate's copy (which puts its own ``src`` first)."""
    root = Path(qbo_multicompany_mcp.__file__).resolve().parents[2]
    print(f"tree under test: {root}")
    return root


def _pyproject() -> dict[str, Any]:
    return tomllib.loads((_tree_under_test() / "pyproject.toml").read_text(encoding="utf-8"))


def _lock() -> dict[str, Any]:
    return tomllib.loads((_tree_under_test() / "uv.lock").read_text(encoding="utf-8"))


def _locked(name: str) -> dict[str, Any]:
    (entry,) = [package for package in _lock()["package"] if package["name"] == name]
    return entry


def _project_entry() -> dict[str, Any]:
    return _locked(_pyproject()["project"]["name"])


def test_pyproject_declares_the_certifi_floor() -> None:
    """``[project].dependencies`` holds a certifi requirement whose lower
    bound is 2026.10.19 or later, so no affected release (up to 2026.10.18)
    satisfies it."""
    requirements = [Requirement(text) for text in _pyproject()["project"]["dependencies"]]
    certifi_requirements = [requirement for requirement in requirements if requirement.name == "certifi"]
    floors = [
        Version(spec.version)
        for requirement in certifi_requirements
        for spec in requirement.specifier
        if spec.operator == ">="
    ]
    assert floors and max(floors) >= CERTIFI_FLOOR, f"certifi requirements: {[str(r) for r in certifi_requirements]}"
    assert not any(requirement.specifier.contains("2026.10.18") for requirement in certifi_requirements)


def test_the_locked_certifi_meets_the_floor() -> None:
    """The certifi version ``uv.lock`` pins is 2026.10.19 or later."""
    locked = Version(_locked("certifi")["version"])
    assert locked >= CERTIFI_FLOOR, f"uv.lock pins certifi {locked}"


def test_the_locked_opentelemetry_api_meets_its_floor() -> None:
    """opentelemetry-api is locked at 1.45.2 or later."""
    locked = Version(_locked("opentelemetry-api")["version"])
    assert locked >= Version("1.45.2"), f"uv.lock pins opentelemetry-api {locked}"


def test_the_locked_pyjwt_meets_its_floor() -> None:
    """pyjwt is locked at 2.15.0 or later."""
    locked = Version(_locked("pyjwt")["version"])
    assert locked >= Version("2.15.0"), f"uv.lock pins pyjwt {locked}"


def test_the_projects_lock_entry_depends_on_certifi() -> None:
    """The project's own entry in ``uv.lock`` lists certifi among its
    dependencies (the dependency edge)."""
    names = [dependency["name"] for dependency in _project_entry()["dependencies"]]
    assert "certifi" in names, f"the project's locked dependencies: {names}"


def test_the_projects_locked_requires_dist_carries_the_certifi_floor() -> None:
    """The project's ``requires-dist`` in ``uv.lock`` carries certifi
    ``>=2026.10.19`` with no marker (the metadata, apart from the dependency
    edge)."""
    requires = _project_entry()["metadata"]["requires-dist"]
    certifi_entries = [entry for entry in requires if entry["name"] == "certifi"]
    assert certifi_entries == [{"name": "certifi", "specifier": ">=2026.10.19"}], certifi_entries


# --------------------------------------------------------------------------
# The withdrawn list, by fingerprint, at every construction site
# --------------------------------------------------------------------------


def _context_from_isolated_tls() -> ssl.SSLContext:
    return netpolicy.isolated_tls()


def _context_from_isolated_client(monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    """The context ``isolated_client()`` hands ``httpx.Client`` as ``verify``."""
    seen: list[Any] = []
    real = httpx.Client

    class RecordingClient(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs.get("verify"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", RecordingClient)
    netpolicy.isolated_client(timeout=5).close()
    (context,) = seen
    assert isinstance(context, ssl.SSLContext)
    return context


def _context_from_isolated_transport(monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    """The context ``isolated_transport()`` hands ``httpx.HTTPTransport`` as ``verify``."""
    seen: list[Any] = []
    real = httpx.HTTPTransport

    class RecordingTransport(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs.get("verify"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "HTTPTransport", RecordingTransport)
    netpolicy.isolated_transport().close()
    (context,) = seen
    assert isinstance(context, ssl.SSLContext)
    return context


SITES: dict[str, Callable[[pytest.MonkeyPatch], ssl.SSLContext]] = {
    "isolated_tls": lambda monkeypatch: _context_from_isolated_tls(),
    "isolated_client": _context_from_isolated_client,
    "isolated_transport": _context_from_isolated_transport,
}


@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("bundle", ["a-b", "a-b-c"])
def test_a_withdrawn_root_is_left_out_of_every_context_by_its_fingerprint(
    bundle: str, site: str, pki: Pki, bundle_at: Callable[[bytes], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With CA-B's SHA-256 listed, a bundle of A and B gives exactly {A}; with
    C beside them (B's subject, a different key), exactly {A, C}: the match is
    by fingerprint, never by name. Checked for ``isolated_tls()`` and for the
    contexts passed at both HTTP construction sites."""
    a, b, c = pki.retained, pki.other, pki.other_twin
    members = [a, b] if bundle == "a-b" else [a, b, c]
    bundle_at(("".join(_entry(member, f"Synthetic {index}") for index, member in enumerate(members))).encode("ascii"))
    _withdraw(monkeypatch, b)
    expected = {_sha256(_der(a))} if bundle == "a-b" else {_sha256(_der(a)), _sha256(_der(c))}

    context = SITES[site](monkeypatch)

    assert _fingerprints(context) == expected, f"CAs in the context: {_subjects(context)}"


# --------------------------------------------------------------------------
# A bundle outside the contract refuses before any client context
# --------------------------------------------------------------------------


def _with_punctuation(certificate: x509.Certificate) -> str:
    """The certificate's block with one base64 punctuation character in its
    body. Python's default decoder discards it; ``validate=True`` refuses it."""
    pem = certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
    lines = pem.split("\n")
    lines[1] = lines[1][:20] + "!" + lines[1][20:]
    return "\n".join(lines)


#: Each bad member, built from the PKI. Every one is tried alone and again
#: after a valid CA the factory would otherwise keep.
BAD_MEMBERS: dict[str, Callable[[Pki], bytes]] = {
    # The scanner: framing, labels, encoding of the file and of a body.
    "incomplete-block": lambda p: _block(_der(p.other)).rsplit(END, 1)[0].encode("ascii"),
    "stray-closing-marker": lambda p: f"{END}\n".encode("ascii"),
    "unknown-label": lambda p: _block(_der(p.other), label="TRUSTED CERTIFICATE").encode("ascii"),
    "not-ascii": lambda p: "\n# Label: \"Synthetic R\u00f6ot\"\n".encode("utf-8") + _entry(p.other, "Other").encode("ascii"),
    "base64-punctuation": lambda p: _with_punctuation(p.other).encode("ascii"),
    # Membership: what OpenSSL makes of one well-framed body.
    "no-certificate": lambda p: _block(bytes.fromhex("3003020100")).encode("ascii"),
    "truncated-der": lambda p: _block(_der(p.other)[:-16]).encode("ascii"),
    "same-ca-twice": lambda p: _block(_der(p.other) * 2).encode("ascii"),
    "ca-and-end-entity": lambda p: _block(_der(p.other) + _der(p.end_entity)).encode("ascii"),
    "trailing-data": lambda p: _block(_der(p.other) + b"\x00").encode("ascii"),
    "single-non-ca": lambda p: _block(_der(p.end_entity)).encode("ascii"),
}


@dataclass(frozen=True)
class RefusedBundle:
    """A bundle the factory must refuse, and how to put it in place."""

    install: Callable[[Pki, Callable[..., Path], Path, pytest.MonkeyPatch], None]


def _bad_member(name: str, *, after_retained: bool) -> RefusedBundle:
    def install(p: Pki, bundle_at: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        prefix = _entry(p.retained, "Retained").encode("ascii") if after_retained else b""
        bundle_at(prefix + BAD_MEMBERS[name](p))

    return RefusedBundle(install)


def _missing_file(p: Pki, bundle_at: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "no-such-bundle.pem"
    monkeypatch.setattr(certifi, "where", lambda: str(missing))


def _read_denied(p: Pki, bundle_at: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = bundle_at(_entry(p.retained, "Retained").encode("ascii"))
    path.chmod(0)
    if os.access(path, os.R_OK):
        path.chmod(0o600)
        pytest.skip("this account reads a file whatever its mode says (root), so no read is denied")


def _empty_file(p: Pki, bundle_at: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle_at(b"")


def _fully_listed(p: Pki, bundle_at: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle_at((_entry(p.retained, "Retained") + _entry(p.other, "Other")).encode("ascii"))
    _withdraw(monkeypatch, p.retained, p.other)


REFUSED_BUNDLES: dict[str, RefusedBundle] = {
    **{f"{name}-alone": _bad_member(name, after_retained=False) for name in BAD_MEMBERS},
    **{f"{name}-after-a-valid-ca": _bad_member(name, after_retained=True) for name in BAD_MEMBERS},
    "missing-file": RefusedBundle(_missing_file),
    "read-denied": RefusedBundle(_read_denied),
    "empty-file": RefusedBundle(_empty_file),
    "fully-listed-valid-roots": RefusedBundle(_fully_listed),
}


@pytest.mark.parametrize("case", list(REFUSED_BUNDLES))
def test_a_bundle_outside_the_contract_is_refused_before_any_client_context(
    case: str,
    pki: Pki,
    bundle_at: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory_calls: list[dict[str, Any]],
) -> None:
    """The factory raises ``NetworkPolicyViolation`` with the one fixed text,
    carrying no chained exception, and the spy on
    ``ssl.create_default_context`` records no call. An incidental
    ``ssl.SSLError`` fails the test. The spy is checked first, so a build that
    hands such a bundle to the factory fails on that, whatever it raises
    afterwards."""
    REFUSED_BUNDLES[case].install(pki, bundle_at, tmp_path, monkeypatch)

    raised: BaseException | None = None
    try:
        netpolicy.isolated_tls()
    except Exception as exc:  # noqa: BLE001 - the type is asserted below, after the spy
        raised = exc

    assert factory_calls == [], "the client-context factory was reached"
    assert type(raised) is NetworkPolicyViolation, f"raised {type(raised).__name__}: {raised}"
    assert str(raised) == REFUSAL
    assert raised.__cause__ is None and raised.__context__ is None


def test_a_valid_bundle_with_nothing_withdrawn_reaches_the_factory_once(
    pki: Pki, bundle_at: Callable[..., Path], factory_calls: list[dict[str, Any]]
) -> None:
    """A bundle of two valid CAs, neither listed, builds a context through
    exactly one call to the factory the refusal cases never reach."""
    bundle_at((_entry(pki.retained, "Retained") + _entry(pki.other, "Other")).encode("ascii"))

    context = netpolicy.isolated_tls()

    assert len(factory_calls) == 1, factory_calls
    assert _fingerprints(context) == {_sha256(_der(pki.retained)), _sha256(_der(pki.other))}


# --------------------------------------------------------------------------
# The standard library's defaults, unchanged
# --------------------------------------------------------------------------


def test_the_client_context_keeps_the_standard_library_defaults() -> None:
    """The context's verify mode, hostname check, minimum and maximum
    versions, verify flags and options equal those of
    ``ssl.create_default_context(cafile=<the same bundle>)`` on this Python."""
    attributes = ("verify_mode", "check_hostname", "minimum_version", "maximum_version", "verify_flags", "options")
    ours = netpolicy.isolated_tls()
    reference = ssl.create_default_context(cafile=certifi.where())
    assert {name: getattr(ours, name) for name in attributes} == {
        name: getattr(reference, name) for name in attributes
    }
