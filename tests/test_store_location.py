"""Where the token store may live.

A store inside a git working copy or a known cloud-sync folder is refused, in
any letter case and through a link or another spelling that names the same
folder; so is one in ``~/Desktop`` or ``~/Documents`` when iCloud Drive holds an
entry of that name, or when that entry or the folder's identity can't be read;
and so is one whose location can't be resolved. These tests go through the
real ``TokenStore`` constructor with arguments that are valid on their own, so
a location rule is the only thing that can refuse.

Every fixture lives in the test's temporary tree, below a fake home folder.
Nothing here reads the real home folder, its Desktop or Documents, iCloud
Drive or any real sync folder.

A test that stands in for one metadata read sets ``store._stat`` with
``raising=False``, so a build without that seam still runs the test and fails
it on its assertion rather than on an attribute error. The refusal texts are
written out here, apart from the code that produces them.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from qbo_multicompany_mcp import store as store_module
from qbo_multicompany_mcp.crypto import KeySource
from qbo_multicompany_mcp.errors import StoreLocationRefused
from qbo_multicompany_mcp.store import AppCredentials, TokenStore

from .conftest import run_stdio, stdio_env

#: iCloud Drive's top level, below the home folder.
ICLOUD_DRIVE = ("Library", "Mobile Documents", "com~apple~CloudDocs")

SYNC_ROOT = (
    "refusing a token store inside a cloud-sync directory (~/{root}). "
    "A rotating credential must not be replicated to another machine."
)
ENTRY = (
    "refusing a token store under ~/{folder}. iCloud Drive contains a {folder} entry, "
    "so Desktop & Documents Folders may sync this location. Choose a private local folder."
)
UNDETERMINED = (
    "refusing a token store that may be under ~/{folder}: its iCloud Drive status could "
    "not be determined. Choose a private local folder."
)
UNRESOLVED = (
    "refusing a token store whose location could not be resolved (a link loop, an "
    "unreadable folder, or a file in place of a folder on its path). Choose a private "
    "local folder."
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def use_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    """Point ``Path.home()`` at ``home``, which may or may not exist."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def open_at(directory: Path) -> TokenStore:
    """The real constructor, with environment, key-source and plaintext arguments that are valid."""
    return TokenStore(
        directory,
        environment="sandbox",
        key_source=KeySource.ENV,
        allow_plaintext=False,
        credentials=AppCredentials(client_id="test-client-id", client_secret="test-client-secret"),
    )


def refused(directory: Path) -> str:
    """The refusal's text. Fails when the constructor allows ``directory``."""
    with pytest.raises(StoreLocationRefused) as caught:
        open_at(directory)
    return str(caught.value)


def mac_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home folder laid out like a Mac's: Desktop, Documents and an empty iCloud Drive."""
    home = tmp_path / "home"
    for folder in ("Desktop", "Documents"):
        (home / folder).mkdir(parents=True)
    home.joinpath(*ICLOUD_DRIVE).mkdir(parents=True)
    return use_home(monkeypatch, home)


def icloud_entry(home: Path, folder: str, kind: str = "folder") -> Path:
    """An entry of ``kind`` named ``folder`` at iCloud Drive's top level."""
    drive = home.joinpath(*ICLOUD_DRIVE)
    drive.mkdir(parents=True, exist_ok=True)
    entry = drive / folder
    if kind == "folder":
        entry.mkdir()
    elif kind == "file":
        entry.write_text("", encoding="utf-8")
    elif kind == "link":
        entry.symlink_to(home / folder)
    elif kind == "dangling":
        entry.symlink_to(drive / "moved-away" / folder)
    else:
        raise AssertionError(f"no entry kind {kind}")
    return entry


def identity(found: os.stat_result) -> tuple[int, int]:
    return (found.st_dev, found.st_ino)


def stat_as(monkeypatch: pytest.MonkeyPatch, alias: Path, original: Path) -> None:
    """Make every identity read that reaches ``alias`` report ``original``'s identity.

    Keyed by the alias's own identity, so a spelling through a link to it reports
    the same. Only the location checks' identity reads go through this seam.
    """
    real_stat = os.stat
    alias_identity = identity(real_stat(alias))

    def seam(path: str) -> os.stat_result:
        found = real_stat(path)
        return real_stat(original) if identity(found) == alias_identity else found

    monkeypatch.setattr(store_module, "_stat", seam, raising=False)


def deny_identity(monkeypatch: pytest.MonkeyPatch, denied: Path) -> list[str]:
    """Make the identity read of ``denied`` fail with ``EACCES``; returns each denied read."""
    real_stat = os.stat
    seen: list[str] = []

    def seam(path: str) -> os.stat_result:
        if os.fspath(path) == str(denied):
            seen.append(os.fspath(path))
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(denied))
        return real_stat(path)

    monkeypatch.setattr(store_module, "_stat", seam, raising=False)
    return seen


def folded(path: Path) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


def outside_by_name(home: Path, *spellings: Path) -> bool:
    """Whether no spelling starts with the home folder's components, in any case."""
    anchor = folded(home)
    return all(folded(spelling)[: len(anchor)] != anchor for spelling in spellings)


def snapshot(root: Path) -> list[tuple[str, str]]:
    """Every entry below ``root`` and its kind, no link followed."""
    found: list[tuple[str, str]] = []
    for here, folders, files in os.walk(root):
        for name in folders + files:
            path = Path(here, name)
            kind = "link" if path.is_symlink() else "folder" if path.is_dir() else "file"
            found.append((str(path.relative_to(root)), kind))
    return sorted(found)


def spelled(path: Any) -> str:
    if isinstance(path, int):
        return f"<descriptor {path}>"
    return os.fsdecode(os.fspath(path))


@contextmanager
def recorded_reads() -> Iterator[list[str]]:
    """The path of every ``os.stat``, ``os.lstat`` and ``os.path.lexists`` call while open."""
    seen: list[str] = []
    real = {"stat": os.stat, "lstat": os.lstat, "lexists": os.path.lexists}

    def recording(name: str) -> Callable[..., Any]:
        def read(path: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append(spelled(path))
            return real[name](path, *args, **kwargs)

        return read

    os.stat, os.lstat, os.path.lexists = recording("stat"), recording("lstat"), recording("lexists")
    try:
        yield seen
    finally:
        os.stat, os.lstat, os.path.lexists = real["stat"], real["lstat"], real["lexists"]


def reads_of(seen: list[str], target: Path) -> int:
    """Reads of ``target`` or of anything below it, in any letter case."""
    key = str(target).casefold()
    return sum(1 for path in seen if path.casefold() == key or path.casefold().startswith(key + "/"))


#: The calls a store makes to create or change anything on disk.
_STORE_IO = ("open", "mkdir", "makedirs", "replace", "rename", "unlink")


@contextmanager
def store_io() -> Iterator[list[tuple[str, str]]]:
    """Every call that could create or change a file or folder while open, by path."""
    calls: list[tuple[str, str]] = []
    real = {name: getattr(os, name) for name in _STORE_IO}

    def recording(name: str) -> Callable[..., Any]:
        def call(path: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append((name, spelled(path)))
            return real[name](path, *args, **kwargs)

        return call

    for name in _STORE_IO:
        setattr(os, name, recording(name))
    try:
        yield calls
    finally:
        for name in _STORE_IO:
            setattr(os, name, real[name])


def quiet_env() -> dict[str, str]:
    """``PYTHONDONTWRITEBYTECODE`` for a subprocess, when this run sets it."""
    value = os.environ.get("PYTHONDONTWRITEBYTECODE")
    return {"PYTHONDONTWRITEBYTECODE": value} if value else {}


# --------------------------------------------------------------------------
# Known sync roots: by name
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spelling", "root"),
    [
        ("dropbox", "Dropbox"),
        ("DROPBOX", "Dropbox"),
        ("library/cloudstorage", "Library/CloudStorage"),
    ],
    ids=["dropbox", "upper-dropbox", "library-cloudstorage"],
)
def test_a_sync_root_spelled_in_another_case_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, spelling: str, root: str
) -> None:
    """Whole components compared without regard to case.

    macOS volumes are case-insensitive by default, so ``~/dropbox`` is
    ``~/Dropbox``. The fake home isn't on disk, so no identity can refuse: only
    the name check, with the home folder spelled as given, is under test.
    """
    home = use_home(monkeypatch, tmp_path / "home")
    assert not home.exists()
    assert refused(home / spelling / "x") == SYNC_ROOT.format(root=root)
    assert not home.exists(), "a refusal creates nothing"


@pytest.mark.parametrize("sibling", ["Dropbox2", "Library/CloudStorageX"], ids=["dropbox2", "cloudstoragex"])
def test_a_sibling_of_a_sync_root_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, sibling: str
) -> None:
    """A component is compared whole, never as a string prefix."""
    home = use_home(monkeypatch, tmp_path / "home")
    store = open_at(home / sibling / "x")
    assert store.directory == home / sibling / "x"
    assert not home.exists()


def test_a_sync_root_below_a_home_spelled_in_another_case_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """``/users/me`` is ``/Users/me`` on a case-insensitive volume.

    The fake home isn't on disk, so no identity stands in for the name check.
    """
    home = use_home(monkeypatch, tmp_path / "Users" / "me")
    assert not home.exists()
    spelling = tmp_path / "users" / "me" / "Dropbox" / "x"
    assert not str(spelling).startswith(str(home))
    assert refused(spelling) == SYNC_ROOT.format(root="Dropbox")


# --------------------------------------------------------------------------
# Known sync roots: by identity, and below another spelling of home
# --------------------------------------------------------------------------


def linked_sync_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dangling: bool = False) -> tuple[Path, Path]:
    """A home folder whose ``Dropbox`` is a link to a folder outside it."""
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / ("nowhere" if dangling else "sync-target") / "folder"
    if not dangling:
        target.mkdir(parents=True)
    (home / "Dropbox").symlink_to(target)
    use_home(monkeypatch, home)
    return home, target


def test_a_store_in_the_target_of_a_linked_sync_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A root that is a link counts as its target, compared by file identity.

    The store is named by the target's own path, outside the home folder, so
    only the root's identity can refuse it.
    """
    home, target = linked_sync_root(tmp_path, monkeypatch)
    store = target / "creds"
    assert outside_by_name(home, store)
    assert refused(store) == SYNC_ROOT.format(root="Dropbox")


def test_a_store_supplied_through_a_linked_sync_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Following the link out of the home folder doesn't let the store through.

    The supplied spelling can refuse by name and the resolved one by identity;
    which rule refuses first isn't asserted.
    """
    home, _ = linked_sync_root(tmp_path, monkeypatch)
    assert refused(home / "Dropbox" / "creds") == SYNC_ROOT.format(root="Dropbox")


def test_a_store_below_a_dangling_sync_root_link_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """The supplied spelling keeps its name when the link it goes through dangles."""
    home, target = linked_sync_root(tmp_path, monkeypatch, dangling=True)
    assert not target.exists()
    assert refused(home / "Dropbox" / "x") == SYNC_ROOT.format(root="Dropbox")
    assert not target.parent.exists(), "nothing is created at the link's target"


@dataclass(frozen=True)
class AliasedHome:
    """A home folder, and a second spelling of it through a link to a distinct folder."""

    home: Path
    #: The supplied prefix: a link to ``target``.
    link: Path
    #: The resolved prefix, which identity reads report as the home folder.
    target: Path


def aliased_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, entries: tuple[str, ...] = ()) -> AliasedHome:
    home = tmp_path / "home"
    home.mkdir()
    for folder in entries:
        icloud_entry(home, folder)
    target = tmp_path / "volumes" / "data" / "home"
    target.mkdir(parents=True)
    link = tmp_path / "firm" / "home"
    link.parent.mkdir()
    link.symlink_to(target)
    stat_as(monkeypatch, target, home)
    use_home(monkeypatch, home)
    return AliasedHome(home=home, link=link, target=target)


def test_a_missing_sync_root_below_another_spelling_of_home_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """The components below a folder with the home folder's identity are compared too.

    The supplied and the resolved prefixes are both distinct from the home
    folder's spelling, and no root exists below the home folder, so the name
    check and the roots' identities both miss.
    """
    alias = aliased_home(tmp_path, monkeypatch)
    store = alias.link / "Dropbox" / "x"
    resolved = alias.target / "Dropbox" / "x"
    assert store != resolved
    assert outside_by_name(alias.home, store, resolved)
    assert snapshot(alias.home) == [], "no root exists below the home folder"
    assert refused(store) == SYNC_ROOT.format(root="Dropbox")


@pytest.mark.parametrize(("folder", "other"), [("Documents", "Desktop"), ("Desktop", "Documents")], ids=["documents", "desktop"])
def test_a_home_folder_below_another_spelling_of_home_is_refused_by_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, folder: str, other: str
) -> None:
    """``<alias>/Documents`` is a candidate even though ``~/Documents`` doesn't exist.

    The home folder of that name is missing, so no identity can make it a
    candidate: only the comparison below the home folder's identity can. Its
    own entry is read, and the other folder's never.
    """
    alias = aliased_home(tmp_path, monkeypatch, entries=(folder,))
    store = alias.link / folder / "qbo"
    assert outside_by_name(alias.home, store, alias.target / folder / "qbo")
    assert not (alias.home / folder).exists()
    with recorded_reads() as reads:
        text = refused(store)
    assert text == ENTRY.format(folder=folder)
    assert reads_of(reads, alias.home.joinpath(*ICLOUD_DRIVE, folder)) >= 1
    assert reads_of(reads, alias.home.joinpath(*ICLOUD_DRIVE, other)) == 0


@pytest.mark.parametrize(("folder", "other"), [("Documents", "Desktop"), ("Desktop", "Documents")], ids=["documents", "desktop"])
def test_only_the_other_folders_entry_below_another_spelling_of_home_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, folder: str, other: str
) -> None:
    """Each name has its own entry: the other folder's entry alone refuses nothing, and isn't read."""
    alias = aliased_home(tmp_path, monkeypatch, entries=(other,))
    store = alias.link / folder / "qbo"
    with recorded_reads() as reads:
        opened = open_at(store)
    assert opened.directory == store
    assert reads_of(reads, alias.home.joinpath(*ICLOUD_DRIVE, other)) == 0


def test_a_link_to_the_usual_home_spelling_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A second spelling of home through a plain link is no reason to refuse an ordinary folder."""
    home = tmp_path / "home"
    home.mkdir()
    use_home(monkeypatch, home)
    link = tmp_path / "home-link"
    link.symlink_to(home)
    store = link / ".local" / "state" / "qbo-multicompany-mcp"
    assert open_at(store).directory == store
    assert snapshot(home) == []


# --------------------------------------------------------------------------
# Platform spellings
# --------------------------------------------------------------------------


def test_a_case_changed_spelling_of_the_whole_path_is_refused_on_a_case_insensitive_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Every component of the path in another case, home folder included.

    Needs a case-insensitive volume; it measures that first and skips elsewhere.
    It can't tell the name check from the identity check.
    """
    home = use_home(monkeypatch, tmp_path / "home")
    (home / "Dropbox").mkdir(parents=True)
    changed = Path(str(home / "Dropbox").swapcase())
    insensitive = changed.exists() and os.path.samefile(changed, home / "Dropbox")
    print(f"case-changed spelling of the fake ~/Dropbox reaches the same folder: {insensitive}")
    if not insensitive:
        pytest.skip("this volume is case-sensitive, so a case-changed spelling names another folder")
    assert refused(changed / "X") == SYNC_ROOT.format(root="Dropbox")


DATA_VOLUME = Path("/System/Volumes/Data")


def through_the_data_volume(home: Path, folder: Path) -> Path | None:
    """``folder`` spelled through macOS's data volume, when that names the same folder
    and stays outside the name check; ``None`` otherwise. Prints what it measured."""
    spelling = Path(f"{DATA_VOLUME}{folder}")
    same = spelling.exists() and os.path.samefile(spelling, folder)
    resolved = Path(os.path.realpath(spelling))
    outside = outside_by_name(home, spelling, resolved) and outside_by_name(Path(os.path.realpath(home)), spelling, resolved)
    print(f"data-volume spelling reaches the same folder: {same}; stays outside the name check: {outside}")
    return spelling if same and outside else None


def test_a_sync_root_spelled_through_the_data_volume_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """``/System/Volumes/Data`` names the same folder under another prefix.

    macOS only. It runs when the spelling reaches the same folder and the name
    check can't match it, and skips otherwise.
    """
    home = use_home(monkeypatch, tmp_path / "home")
    root = home / "Library" / "CloudStorage"
    root.mkdir(parents=True)
    spelling = through_the_data_volume(home, root)
    if spelling is None:
        pytest.skip("no data-volume spelling of this folder that the name check can't match")
    assert refused(spelling / "Drive-x" / "qbo") == SYNC_ROOT.format(root="Library/CloudStorage")


def test_documents_spelled_through_the_data_volume_is_refused_by_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """The Documents folder found by identity under the data volume's spelling.

    macOS only, under the same two conditions as the sync-root case.
    """
    home = mac_home(tmp_path, monkeypatch)
    icloud_entry(home, "Documents")
    spelling = through_the_data_volume(home, home / "Documents")
    if spelling is None:
        pytest.skip("no data-volume spelling of this folder that the name check can't match")
    assert refused(spelling / "qbo") == ENTRY.format(folder="Documents")


# --------------------------------------------------------------------------
# Desktop and Documents
# --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["folder", "link", "dangling", "file"])
def test_an_icloud_documents_entry_of_any_kind_refuses_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, kind: str
) -> None:
    """The entry is read with ``lstat``: a folder, a link to ``~/Documents``, a
    dangling link and a file all show that iCloud Drive has held the folder."""
    home = mac_home(tmp_path, monkeypatch)
    icloud_entry(home, "Documents", kind)
    assert refused(home / "Documents" / "qbo") == ENTRY.format(folder="Documents")


def test_a_documents_entry_alone_leaves_desktop_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Each folder answers to its own entry."""
    home = mac_home(tmp_path, monkeypatch)
    icloud_entry(home, "Documents")
    assert open_at(home / "Desktop" / "qbo").directory == home / "Desktop" / "qbo"


def test_an_icloud_desktop_entry_refuses_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    home = mac_home(tmp_path, monkeypatch)
    icloud_entry(home, "Desktop")
    assert refused(home / "Desktop" / "qbo") == ENTRY.format(folder="Desktop")


def test_a_missing_documents_folder_with_its_entry_present_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A candidate by name needs no folder on disk."""
    home = mac_home(tmp_path, monkeypatch)
    (home / "Documents").rmdir()
    icloud_entry(home, "Documents")
    assert refused(home / "Documents" / "qbo") == ENTRY.format(folder="Documents")


def test_an_entry_left_after_the_feature_is_turned_off_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Turned off, the files stay in iCloud Drive and a new, empty Documents folder
    appears in the home folder. The entry can't say whether sync is on, so it refuses."""
    home = mac_home(tmp_path, monkeypatch)
    entry = icloud_entry(home, "Documents")
    (entry / "notes.txt").write_text("synthetic", encoding="utf-8")
    assert not os.path.samefile(entry, home / "Documents")
    assert refused(home / "Documents" / "qbo") == ENTRY.format(folder="Documents")


def test_a_folder_named_documents_with_the_documents_identity_is_refused_by_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A folder of that name outside the home folder's spelling, whose identity is
    ``~/Documents``', is a candidate. The identity comes from a seam, so this needs
    no platform's aliasing."""
    home = mac_home(tmp_path, monkeypatch)
    icloud_entry(home, "Documents")
    named = tmp_path / "elsewhere" / "Documents"
    named.mkdir(parents=True)
    stat_as(monkeypatch, named, home / "Documents")
    assert outside_by_name(home, named)
    assert refused(named / "qbo") == ENTRY.format(folder="Documents")


def test_documents_linked_to_a_differently_named_folder_is_refused_by_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """The supplied spelling keeps the name that resolving loses.

    ``~/Documents`` is a link to ``notes`` outside the home folder: the resolved
    path has no component of that name, no home-folder ancestor and no root's
    identity.
    """
    home = tmp_path / "home"
    home.mkdir()
    use_home(monkeypatch, home)
    notes = tmp_path / "elsewhere" / "notes"
    notes.mkdir(parents=True)
    (home / "Documents").symlink_to(notes)
    icloud_entry(home, "Documents")
    resolved = notes / "qbo"
    assert "documents" not in folded(resolved)
    assert outside_by_name(home, resolved)
    assert refused(home / "Documents" / "qbo") == ENTRY.format(folder="Documents")


def test_documents_without_an_icloud_entry_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    home = mac_home(tmp_path, monkeypatch)
    assert open_at(home / "Documents" / "qbo").directory == home / "Documents" / "qbo"


def test_a_file_in_place_of_icloud_drive_gives_no_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A component on the entry's path that isn't a folder means there is no entry."""
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    drive = home.joinpath(*ICLOUD_DRIVE)
    drive.parent.mkdir(parents=True)
    drive.write_text("", encoding="utf-8")
    use_home(monkeypatch, home)
    assert open_at(home / "Documents" / "qbo").directory == home / "Documents" / "qbo"


def test_an_ordinary_path_reads_nothing_about_desktop_or_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """A store with neither name on its path reads nothing about either folder.

    Four paths, each counted on its own: ``~/Desktop``, ``~/Documents`` and their
    two iCloud Drive entries. The store's own ancestors are still read, so a
    zero isn't a recorder that saw nothing. It shows the pattern of calls only,
    never whether macOS would prompt.
    """
    home = mac_home(tmp_path, monkeypatch)
    store = home / ".local" / "state" / "qbo-multicompany-mcp"
    watched = {
        "~/Desktop": home / "Desktop",
        "~/Documents": home / "Documents",
        "Desktop entry": home.joinpath(*ICLOUD_DRIVE, "Desktop"),
        "Documents entry": home.joinpath(*ICLOUD_DRIVE, "Documents"),
    }
    with recorded_reads() as reads:
        open_at(store)
    assert {label: reads_of(reads, path) for label, path in watched.items()} == dict.fromkeys(watched, 0)
    ancestry = {str(path) for path in (store, *store.parents)}
    assert any(path in ancestry for path in reads), "the store's own ancestors are read"


# --------------------------------------------------------------------------
# Reads that fail
# --------------------------------------------------------------------------


@pytest.mark.parametrize("folder", ["Documents", "Desktop"], ids=["documents", "desktop"])
def test_an_icloud_entry_that_cant_be_read_refuses_as_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, folder: str
) -> None:
    """An entry read that fails for any reason but a missing entry decides nothing,
    so the store isn't allowed."""
    home = mac_home(tmp_path, monkeypatch)
    entry = home.joinpath(*ICLOUD_DRIVE, folder)
    real_lstat = os.lstat
    denied: list[str] = []

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if spelled(path) == str(entry):
            denied.append(spelled(path))
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(entry))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    assert refused(home / folder / "qbo") == UNDETERMINED.format(folder=folder)
    assert denied, "the entry was read"


def documents_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A Mac-like home with no iCloud entry, and a folder named Documents outside it."""
    home = mac_home(tmp_path, monkeypatch)
    named = tmp_path / "elsewhere" / "Documents"
    named.mkdir(parents=True)
    return home, named


@pytest.mark.parametrize("side", ["named-folder", "home-documents"])
def test_an_identity_that_cant_be_read_refuses_as_undetermined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, side: str
) -> None:
    """A folder named Documents outside the home folder's spelling may still be it.

    Its identity, or ``~/Documents``' own, fails to read, each on its own. The
    path isn't a candidate by name, there is no entry to refuse it, and it
    resolves cleanly, so the refusal can only come from the identity read.
    """
    home, named = documents_elsewhere(tmp_path, monkeypatch)
    denied = deny_identity(monkeypatch, named if side == "named-folder" else home / "Documents")
    store = named / "qbo"
    assert outside_by_name(home, store)
    assert not home.joinpath(*ICLOUD_DRIVE, "Documents").exists()
    assert refused(store) == UNDETERMINED.format(folder="Documents")
    assert denied, "the identity read was made, and denied"


def test_a_missing_home_documents_folder_gives_no_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """With no ``~/Documents`` there is nothing to be the same folder as, so a
    folder named Documents elsewhere is allowed, even with an entry present."""
    home, named = documents_elsewhere(tmp_path, monkeypatch)
    (home / "Documents").rmdir()
    icloud_entry(home, "Documents")
    assert open_at(named / "qbo").directory == named / "qbo"


# --------------------------------------------------------------------------
# One table of spellings
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Spelling:
    id: str
    #: The store path, from the temporary tree and the home folder.
    path: Callable[[Path, Path], Path]
    #: iCloud Drive entries present.
    entries: tuple[str, ...]
    #: The refusal expected, or ``None`` where the store is allowed.
    refusal: str | None
    #: The rule that decides it.
    rule: str


SPELLINGS = (
    Spelling(
        "exact-cloudstorage",
        lambda tmp, home: home / "Library" / "CloudStorage" / "Drive-Probe" / "sub" / "store",
        (),
        SYNC_ROOT.format(root="Library/CloudStorage"),
        "a known root, by name in its own case",
    ),
    Spelling(
        "lower-cloudstorage",
        lambda tmp, home: home / "library" / "cloudstorage" / "Drive-Probe" / "sub" / "store",
        (),
        SYNC_ROOT.format(root="Library/CloudStorage"),
        "a known root, by name in any case (and by identity on a case-insensitive volume)",
    ),
    Spelling(
        "lower-users-home",
        lambda tmp, home: tmp / "users" / "me" / "Library" / "CloudStorage" / "Drive-Probe" / "sub" / "store",
        (),
        SYNC_ROOT.format(root="Library/CloudStorage"),
        "a known root below the home folder spelled in another case",
    ),
    Spelling(
        "exact-dropbox",
        lambda tmp, home: home / "Dropbox" / "qbo",
        (),
        SYNC_ROOT.format(root="Dropbox"),
        "a known root, by name in its own case",
    ),
    Spelling(
        "lower-dropbox",
        lambda tmp, home: home / "dropbox" / "qbo",
        (),
        SYNC_ROOT.format(root="Dropbox"),
        "a known root, by name in any case",
    ),
    Spelling(
        "documents-entry",
        lambda tmp, home: home / "Documents" / "qbo",
        ("Documents",),
        ENTRY.format(folder="Documents"),
        "Documents with an iCloud Drive entry of that name",
    ),
    Spelling(
        "desktop-entry",
        lambda tmp, home: home / "Desktop" / "qbo",
        ("Desktop",),
        ENTRY.format(folder="Desktop"),
        "Desktop with an iCloud Drive entry of that name",
    ),
    Spelling(
        "documents-no-entry",
        lambda tmp, home: home / "Documents" / "qbo",
        (),
        None,
        "Documents with no iCloud Drive entry",
    ),
    Spelling(
        "desktop-no-entry",
        lambda tmp, home: home / "Desktop" / "qbo",
        (),
        None,
        "Desktop with no iCloud Drive entry",
    ),
    Spelling(
        "ordinary",
        lambda tmp, home: home / ".local" / "state" / "qbo-multicompany-mcp",
        (),
        None,
        "an ordinary local folder, the usual default",
    ),
    Spelling(
        "sibling-dropbox2",
        lambda tmp, home: home / "Dropbox2" / "qbo",
        (),
        None,
        "a sibling's name is not the root's",
    ),
    Spelling(
        "sibling-cloudstoragex",
        lambda tmp, home: home / "Library" / "CloudStorageX" / "qbo",
        (),
        None,
        "a sibling's name is not the root's",
    ),
)


@pytest.mark.parametrize("row", SPELLINGS, ids=[row.id for row in SPELLINGS])
def test_each_spelling_of_a_store_location_gets_its_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str, row: Spelling
) -> None:
    """Common spellings of sync folders and of ordinary ones, each with its outcome.

    The home folder is laid out like a Mac's, its sync folders present. Nothing
    is written for any row, refused or allowed.
    """
    home = tmp_path / "Users" / "me"
    for folder in (
        home / "Library" / "CloudStorage" / "Drive-Probe" / "sub",
        home / "Dropbox",
        home / "Desktop",
        home / "Documents",
        home.joinpath(*ICLOUD_DRIVE),
    ):
        folder.mkdir(parents=True)
    for folder in row.entries:
        icloud_entry(home, folder)
    use_home(monkeypatch, home)
    path = row.path(tmp_path, home)
    before = snapshot(tmp_path)
    if row.refusal is None:
        assert open_at(path).directory == path, row.rule
    else:
        assert refused(path) == row.refusal, row.rule
    assert snapshot(tmp_path) == before, "nothing is written"


# --------------------------------------------------------------------------
# What the diagnostics and the auth CLI say
# --------------------------------------------------------------------------


def location_reports(
    home: Path, store_dir: Path, entities_file: Path, token_key: str, credentials: AppCredentials
) -> tuple[Any, Any, subprocess.CompletedProcess[str]]:
    """``server_info`` and ``list_entities`` over stdio, then ``auth status``, all with ``home`` as HOME."""
    env = stdio_env(
        entities_file=entities_file,
        store_dir=store_dir,
        token_key=token_key,
        extra={
            "HOME": str(home),
            "QBO_CLIENT_ID": credentials.client_id,
            "QBO_CLIENT_SECRET": credentials.client_secret,
            **quiet_env(),
        },
    )

    async def body(client: Any) -> tuple[Any, Any]:
        return (await client.call_tool("server_info", {}), await client.call_tool("list_entities", {}))

    info, entities = run_stdio(env, [], body)
    status = subprocess.run(
        [sys.executable, "-m", "qbo_multicompany_mcp.auth_cli", "status"],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    return info, entities, status


def assert_reported_as_refused(info: Any, entities: Any, status: subprocess.CompletedProcess[str], reason: str) -> None:
    assert info.is_error is False
    assert info.structured_content["token_store_available"] is False
    assert info.structured_content["token_store_note"] == reason
    assert entities.is_error is False
    assert entities.structured_content["token_store_available"] is False
    assert entities.structured_content["token_store_note"] == reason
    assert all(entity["auth_state"] == "unavailable" for entity in entities.structured_content["entities"])
    assert status.returncode == 2, status.stdout + status.stderr
    assert f"qbo-multicompany-mcp-auth: {reason}" in status.stderr


def test_the_diagnostics_and_auth_status_report_a_store_refused_in_a_sync_root(
    tmp_path: Path, entities_file: Path, token_key: str, credentials: AppCredentials
) -> None:
    """The two request-free tools still answer and say why, and ``auth status`` exits 2."""
    home = tmp_path / "home"
    (home / "Dropbox").mkdir(parents=True)
    store_dir = home / "Dropbox" / "x"
    info, entities, status = location_reports(home, store_dir, entities_file, token_key, credentials)
    assert_reported_as_refused(info, entities, status, SYNC_ROOT.format(root="Dropbox"))
    assert not store_dir.exists()


def test_the_diagnostics_and_auth_status_report_a_store_refused_in_another_case(
    tmp_path: Path, entities_file: Path, token_key: str, credentials: AppCredentials
) -> None:
    """The same for ``~/dropbox``: the location reason, not a generic one, in all three."""
    home = tmp_path / "home"
    (home / "Dropbox").mkdir(parents=True)
    store_dir = home / "dropbox" / "x"
    info, entities, status = location_reports(home, store_dir, entities_file, token_key, credentials)
    assert_reported_as_refused(info, entities, status, SYNC_ROOT.format(root="Dropbox"))
    assert snapshot(home) == [("Dropbox", "folder")], "nothing is written into the sync folder"


# --------------------------------------------------------------------------
# A location that can't be resolved
# --------------------------------------------------------------------------


def test_a_regular_file_as_the_store_folder_is_refused_before_any_store_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """An existing store location must be a folder."""
    use_home(monkeypatch, tmp_path / "home")
    plain = tmp_path / "plain"
    plain.write_text("", encoding="utf-8")
    before = snapshot(tmp_path)
    with store_io() as calls:
        text = refused(plain)
    assert text == UNRESOLVED
    assert calls == []
    assert snapshot(tmp_path) == before


def test_a_regular_file_followed_by_a_parent_step_is_refused_before_any_store_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """``plain/../directory`` can't be traversed: the kernel needs ``plain`` to be a folder."""
    use_home(monkeypatch, tmp_path / "home")
    (tmp_path / "plain").write_text("", encoding="utf-8")
    (tmp_path / "directory").mkdir()
    before = snapshot(tmp_path)
    with store_io() as calls:
        text = refused(Path(f"{tmp_path}/plain/../directory"))
    assert text == UNRESOLVED
    assert calls == []
    assert snapshot(tmp_path) == before


def test_a_missing_tail_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str) -> None:
    """Folders that don't exist yet are created on first use, so they're no reason to refuse."""
    use_home(monkeypatch, tmp_path / "home")
    (tmp_path / "tree").mkdir()
    store = tmp_path / "tree" / "missing" / "tail"
    with store_io() as calls:
        opened = open_at(store)
    assert opened.directory == store
    assert calls == []
    assert not (tmp_path / "tree" / "missing").exists()


def test_a_link_loop_on_the_store_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token_key: str
) -> None:
    """Two links that point at each other.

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
    assert refused(first / "store") == UNRESOLVED
