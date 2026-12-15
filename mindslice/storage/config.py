"""``mounts.toml`` (workspace mount table) and ``slice.toml`` (slice manifest) handling."""

from __future__ import annotations

import ntpath
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..model import tomlfmt
from ..model.addressing import normalize_alias
from ..errors import MountError

MOUNTS_FILE = "mounts.toml"
SLICE_FILE = "slice.toml"
OVERVIEW_PATH = "overview"
DESCRIPTION_CHARS = 160

DEFAULT_OVERLAY = {"path": "./overlay", "alias": "@overlay", "precedence": 100, "role": "runtime"}

_MOUNTS_HEADER = (
    "MindSlice mount table.\n"
    "precedence only decides which mount wins for unqualified paths (and breaks exact score ties);\n"
    "role is opaque provenance metadata that callers may use as a trust policy (follow_supersedes);\n"
    "projects (optional) limits a slice's always-loaded cards to sessions inside these directories."
)


@dataclass(frozen=True)
class Mount:
    alias: str
    path: str  # as written in mounts.toml
    precedence: int
    role: str
    kind: str  # "overlay" | "slice"
    root: Path  # absolute, resolved directory
    # Directories (as written) whose sessions load this slice's always-loaded cards; empty: every session.
    projects: tuple[str, ...] = ()

    @property
    def writable(self) -> bool:
        return self.kind == "overlay"

    def serves(self, workspace: Path, cwd: str | os.PathLike[str]) -> bool:
        """True when a session in ``cwd`` loads this mount's always-loaded cards."""
        if not self.projects:
            return True
        here = _directory_key(str(cwd))
        for project in self.projects:
            root = _directory_key(project, workspace)
            if root[0] is not here[0]:  # a Windows path never lies inside a POSIX one, nor the reverse
                continue
            try:
                if root[0].commonpath([root[1], here[1]]) == root[1]:
                    return True
            except ValueError:  # different drives
                continue
        return False

    def to_toml(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "alias": self.alias, "precedence": self.precedence, "role": self.role}
        if self.projects:
            out["projects"] = list(self.projects)
        return out


@dataclass
class MountTable:
    overlay: Mount
    mounts: list[Mount] = field(default_factory=list)

    def all(self) -> list[Mount]:
        """All mounts, overlay included, ordered by precedence (desc) then alias."""
        return sorted([self.overlay, *self.mounts], key=lambda m: (-m.precedence, m.alias))

    def by_alias(self) -> dict[str, Mount]:
        return {m.alias: m for m in self.all()}

    def get(self, alias: str) -> Mount | None:
        return self.by_alias().get(alias)


def _resolve_root(workspace: Path, path: str) -> Path:
    p = Path(os.path.expanduser(path))
    if not p.is_absolute():
        p = workspace / p
    return Path(os.path.abspath(p))


def _canonical(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


_WINDOWS_ABSOLUTE = re.compile(r"[A-Za-z]:[\\/]|\\\\[^\\]")


def is_foreign_path(path: str) -> bool:
    """True for an absolute Windows path (``C:\\...``, ``\\\\server\\share``) seen on a POSIX host, such as
    the working directory of a session on a Windows machine that uses this workspace remotely."""
    return os.name != "nt" and bool(_WINDOWS_ABSOLUTE.match(path))


def _directory_key(path: str, workspace: Path | None = None) -> tuple[Any, str]:
    """``(path module, comparable form)`` of a session or project directory. A Windows path on a POSIX host
    is compared in Windows syntax (case and separators ignored) without touching the file system."""
    if is_foreign_path(path):
        return ntpath, ntpath.normcase(ntpath.normpath(path))
    return os.path, _canonical(_resolve_root(workspace, path) if workspace is not None else path)


def _int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MountError(f"{what}: precedence must be an integer (got {value!r})")
    return value


def _mount_from(entry: dict[str, Any], workspace: Path, kind: str, what: str) -> Mount:
    if not isinstance(entry, dict):
        raise MountError(f"{what}: expected a table")
    path = entry.get("path")
    if not isinstance(path, str) or not path.strip():
        raise MountError(f"{what}: 'path' is required")
    alias = normalize_alias(str(entry.get("alias") or ""))
    role = entry.get("role", "runtime" if kind == "overlay" else "baseline")
    if not isinstance(role, str):
        raise MountError(f"{what}: role must be a string")
    precedence = _int(entry.get("precedence", 100 if kind == "overlay" else 50), what)
    projects = entry.get("projects", [])
    if not isinstance(projects, list) or not all(isinstance(p, str) and p.strip() for p in projects):
        raise MountError(f"{what}: projects must be a list of directory paths")
    if projects and kind == "overlay":
        raise MountError(f"{what}: projects applies to slice mounts, not the overlay")
    return Mount(alias, path, precedence, role, kind, _resolve_root(workspace, path), tuple(projects))


def load_mounts(workspace: Path) -> MountTable:
    path = workspace / MOUNTS_FILE
    data: dict[str, Any] = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise MountError(f"{path}: invalid TOML: {exc}") from exc
    overlay_entry = dict(DEFAULT_OVERLAY)
    overlay_entry.update(data.get("overlay") or {})
    overlay = _mount_from(overlay_entry, workspace, "overlay", "[overlay]")
    mounts: list[Mount] = []
    seen = {overlay.alias}
    raw_mounts = data.get("mounts") or []
    if not isinstance(raw_mounts, list):
        raise MountError("mounts.toml: 'mounts' must be an array of tables ([[mounts]])")
    for i, entry in enumerate(raw_mounts):
        m = _mount_from(entry, workspace, "slice", f"[[mounts]] #{i + 1}")
        if m.alias in seen:
            raise MountError(f"mounts.toml: duplicate alias {m.alias}")
        seen.add(m.alias)
        mounts.append(m)
    return MountTable(overlay, mounts)


def dump_mounts(table: MountTable) -> str:
    return tomlfmt.dumps_document(
        tables={"overlay": table.overlay.to_toml()},
        array_tables={"mounts": [m.to_toml() for m in table.mounts]},
        header=_MOUNTS_HEADER,
    )


def save_mounts(workspace: Path, table: MountTable) -> str:
    from .fsutil import atomic_write_text

    text = dump_mounts(table)
    atomic_write_text(workspace / MOUNTS_FILE, text)
    return text


def portable_path(workspace: Path, target: Path) -> str:
    """Prefer ``./relative`` paths for mounts living inside the workspace."""
    target = Path(os.path.abspath(target))
    try:
        rel = target.relative_to(Path(os.path.abspath(workspace)))
    except ValueError:
        return str(target)
    return "./" + rel.as_posix() if rel.as_posix() != "." else "."


# ---------------------------------------------------------------------------
# slice.toml
# ---------------------------------------------------------------------------


@dataclass
class SliceManifest:
    name: str = ""
    version: str = ""
    description: str = ""
    alias: str = ""
    dependencies: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    present: bool = False

    def to_toml(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key in ("name", "version", "description", "alias"):
            value = getattr(self, key)
            if value:
                out[key] = value
        out["dependencies"] = list(self.dependencies)
        out.update(self.extra)
        return out


def load_slice_manifest(root: Path) -> SliceManifest:
    path = root / SLICE_FILE
    if not path.is_file():
        return SliceManifest()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return SliceManifest(errors=[f"invalid slice.toml: {exc}"], present=True)
    sm = SliceManifest(present=True)
    for key in ("name", "version", "description", "alias"):
        value = data.pop(key, "")
        if isinstance(value, str):
            setattr(sm, key, value)
        else:
            sm.errors.append(f"slice.toml: {key!r} must be a string")
    deps = data.pop("dependencies", [])
    if isinstance(deps, list) and all(isinstance(d, str) for d in deps):
        sm.dependencies = list(deps)
    else:
        sm.errors.append("slice.toml: 'dependencies' must be a list of strings")
    sm.extra = data
    return sm


def dump_slice_manifest(sm: SliceManifest) -> str:
    return tomlfmt.dumps_document(top=sm.to_toml())
