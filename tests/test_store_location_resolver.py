"""How a store location is resolved, through each of the two resolvers.

The store path and the home folder are resolved with missing-only semantics.
Where the interpreter has ``os.path.realpath(..., strict=os.path.ALLOW_MISSING)``
its answer is the resolved spelling, and a component walk runs beside it for
the directory checks it doesn't make; elsewhere the walk resolves alone. Each
branch is forced here, so both are exercised on any interpreter that has both,
and the native one is skipped, saying why, on one that lacks it.

Errors are raised from ``os.lstat`` itself, which both resolvers call, so one
seam reaches either branch on every interpreter. These tests use the store
module's own seams and run against the current build only.
"""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from qbo_multicompany_mcp import store as store_module

from .test_store_location import (
    UNRESOLVED,
    mac_home,
    open_at,
    recorded_reads,
    refused,
    snapshot,
    spelled,
    store_io,
    use_home,
)

BRANCHES = ("native", "fallback")

ERRORS: dict[str, Callable[[str], OSError]] = {
    "loop": lambda path: OSError(errno.ELOOP, os.strerror(errno.ELOOP), path),
    "eacces": lambda path: PermissionError(errno.EACCES, os.strerror(errno.EACCES), path),
    "eio": lambda path: OSError(errno.EIO, os.strerror(errno.EIO), path),
}


def has_native() -> bool:
    return hasattr(os.path, "ALLOW_MISSING")


def force(branch: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``branch`` the one the store resolves with."""
    if branch == "native":
        if not has_native():
            pytest.skip("this interpreter has no os.path.ALLOW_MISSING, so it has no native resolver to force")
        monkeypatch.setattr(store_module, "_NATIVE_RESOLVER", store_module._realpath_missing_only)
    else:
        monkeypatch.setattr(store_module, "_NATIVE_RESOLVER", None)


@contextmanager
def realpath_calls() -> Iterator[list[str]]:
    """Every ``os.path.realpath`` call while open: the native branch makes them, the walk never does."""
    seen: list[str] = []
    real = os.path.realpath

    def recording(path: Any, *args: Any, **kwargs: Any) -> str:
        seen.append(spelled(path))
        return real(path, *args, **kwargs)

    os.path.realpath = recording
    try:
        yield seen
    finally:
        os.path.realpath = real


@contextmanager
def failing_lstat(at: Path, error: Callable[[str], OSError]) -> Iterator[list[str]]:
    """``os.lstat`` of ``at`` raises ``error`` while open; returns each raise."""
    raised: list[str] = []
    real = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if spelled(path) == str(at):
            raised.append(spelled(path))
            raise error(str(at))
        return real(path, *args, **kwargs)

    os.lstat = lstat
    try:
        yield raised
    finally:
        os.lstat = real


def native_alone(path: Path, base: Path) -> str:
    """What the native resolver returns on its own, relative to ``base``, or the error it raises."""
    try:
        return os.path.relpath(os.path.realpath(path, strict=os.path.ALLOW_MISSING), base)
    except OSError as exc:
        return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


# --------------------------------------------------------------------------
# Errors on the way
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("branch", "error"),
    [(branch, error) for branch in BRANCHES for error in ERRORS],
    ids=[f"{branch}-{error}" for branch in BRANCHES for error in ERRORS],
)
def test_a_resolution_error_refuses_with_fixed_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str, error: str
) -> None:
    """A link loop, a denied read or an I/O error on the path refuses, before any store I/O.

    Each is raised for a folder in the middle of the path, which exists: only
    the resolver's handling of the error can refuse.
    """
    use_home(monkeypatch, tmp_path / "home")
    force(branch, monkeypatch)
    inner = tmp_path / "tree" / "inner"
    inner.mkdir(parents=True)
    before = snapshot(tmp_path)
    with failing_lstat(inner, ERRORS[error]) as raised, realpath_calls() as asked, store_io() as calls:
        text = refused(inner / "store")
    assert text == UNRESOLVED
    assert raised, "the error was met while resolving"
    assert bool(asked) == (branch == "native")
    assert calls == []
    assert snapshot(tmp_path) == before


# --------------------------------------------------------------------------
# What a missing folder resolves to
# --------------------------------------------------------------------------


@pytest.mark.parametrize("branch", BRANCHES)
def test_a_missing_tail_resolves_as_spelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str
) -> None:
    """Folders that don't exist yet are kept as spelled, and the store opens with no I/O.

    The recorder that sees no I/O then sees the store's own, once it is read.
    """
    use_home(monkeypatch, tmp_path / "home")
    force(branch, monkeypatch)
    (tmp_path / "tree").mkdir()
    store = tmp_path / "tree" / "missing" / "tail"
    with realpath_calls() as asked:
        resolved = store_module._resolve_location(store)
    assert resolved == store
    assert bool(asked) == (branch == "native")
    with store_io() as calls:
        opened = open_at(store)
    assert calls == []
    with store_io() as calls:
        opened.read()
    assert calls, "reading the store does I/O the recorder sees"


@pytest.mark.parametrize("branch", BRANCHES)
def test_a_store_folder_not_yet_created_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str
) -> None:
    use_home(monkeypatch, tmp_path / "home")
    force(branch, monkeypatch)
    (tmp_path / "tree").mkdir()
    store = tmp_path / "tree" / "store"
    assert store_module._resolve_location(store) == store
    with store_io() as calls:
        assert open_at(store).directory == store
    assert calls == []
    assert not store.exists()


# --------------------------------------------------------------------------
# A file in place of a folder
# --------------------------------------------------------------------------

FILE_CASES: dict[str, Callable[[Path], Path]] = {
    "terminal": lambda tmp: tmp / "plain",
    "before-parent": lambda tmp: Path(f"{tmp}/plain/../directory"),
}


@pytest.mark.parametrize(
    ("branch", "case"),
    [(branch, case) for branch in BRANCHES for case in FILE_CASES],
    ids=[f"{branch}-{case}" for branch in BRANCHES for case in FILE_CASES],
)
def test_a_regular_file_on_the_path_is_refused_before_any_store_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str, case: str
) -> None:
    """A regular file as the store folder, and one followed by ``..``, refuse on each branch.

    The kernel refuses to traverse ``plain/..``, and a store folder that is a
    file can't hold a store. What the native resolver returns on its own for
    the same path is printed for the record.
    """
    use_home(monkeypatch, tmp_path / "home")
    (tmp_path / "plain").write_text("", encoding="utf-8")
    (tmp_path / "directory").mkdir()
    path = FILE_CASES[case](tmp_path)
    if has_native():
        print(f"native resolver alone, {case}: {native_alone(path, tmp_path)}")
    force(branch, monkeypatch)
    before = snapshot(tmp_path)
    with realpath_calls() as asked, store_io() as calls:
        text = refused(path)
    assert text == UNRESOLVED
    assert bool(asked) == (branch == "native")
    assert calls == []
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("branch", BRANCHES)
def test_a_home_folder_that_is_a_regular_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str
) -> None:
    """The home folder is resolved by the same rules as the store."""
    force(branch, monkeypatch)
    home = tmp_path / "home-file"
    home.write_text("", encoding="utf-8")
    use_home(monkeypatch, home)
    assert refused(tmp_path / "store") == UNRESOLVED


@pytest.mark.parametrize("branch", BRANCHES)
def test_a_link_loop_is_refused_by_each_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, branch: str
) -> None:
    """A real two-link loop on the store path, through each branch.

    Needs a file system where the loop can be built and the kernel reports
    ``ELOOP`` for it; it checks that first and skips elsewhere.
    """
    use_home(monkeypatch, tmp_path / "home")
    first, second = tmp_path / "loop-a", tmp_path / "loop-b"
    first.symlink_to(second)
    second.symlink_to(first)
    try:
        os.stat(first)
    except OSError as exc:
        looped = exc.errno == errno.ELOOP
    else:
        looped = False
    print(f"a two-link loop was built and os.stat reports ELOOP for it: {looped} (Python {sys.version.split()[0]})")
    if not looped:
        pytest.skip("no link loop the kernel reports as ELOOP on this file system")
    force(branch, monkeypatch)
    assert refused(first / "store") == UNRESOLVED


# --------------------------------------------------------------------------
# Both branches resolve links alike
# --------------------------------------------------------------------------

LINK_CASES = {
    "relative": ("relative/x", "real/x"),
    "absolute": ("absolute/x", "real/x"),
    "chain": ("chain/x", "real/x"),
    "link-then-parent": ("to-deep/../x", "real/x"),
    "target-climbs": ("climbs/x", "real/x"),
    "dangling": ("dangling/x", "nowhere/target/x"),
    "missing-then-parent": ("missing/../real/x", "real/x"),
}


def link_tree(base: Path) -> None:
    (base / "real" / "deep").mkdir(parents=True)
    (base / "relative").symlink_to("real")
    (base / "absolute").symlink_to(base / "real")
    (base / "chain").symlink_to("relative")
    (base / "to-deep").symlink_to("real/deep")
    (base / "climbs").symlink_to("real/deep/..")
    (base / "dangling").symlink_to(base / "nowhere" / "target")


@pytest.mark.parametrize("case", list(LINK_CASES))
def test_both_resolvers_follow_links_alike(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Each link is followed before the next component, so ``..`` keeps its meaning.

    The walk gives what the expected spelling says, and so does the native
    resolver where the interpreter has one.
    """
    base = tmp_path / "links"
    link_tree(base)
    spelling, expected = LINK_CASES[case]
    path = Path(f"{base}/{spelling}")
    want = base / expected
    assert store_module._walk_missing_only(str(path)) == str(want)
    for branch in BRANCHES:
        if branch == "native" and not has_native():
            continue
        with monkeypatch.context() as patch:
            force(branch, patch)
            assert store_module._resolve_location(path) == want, branch


# --------------------------------------------------------------------------
# The reads an ordinary location makes
# --------------------------------------------------------------------------


def test_an_ordinary_path_still_reads_every_known_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Every known root is read for its identity, ``~/Library/Mobile Documents`` among
    them, even for a store that is nowhere near one."""
    home = mac_home(tmp_path, monkeypatch)
    store = home / ".local" / "state" / "qbo-multicompany-mcp"
    with recorded_reads() as reads:
        open_at(store)
    unread = [root for root in store_module._CLOUD_SYNC_ROOTS if str(home / root) not in reads]
    assert unread == []
    assert str(home / "Library" / "Mobile Documents") in reads
