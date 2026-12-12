"""The MindSlice workspace: mount table + overlay + staging + disposable index.

All nine primitives are methods on :class:`Workspace`:

* Group A (online, also exposed over MCP): ``manifest``, ``search``, ``read``, ``write``
  (plus ``boot``: the always-loaded cards, which ``manifest`` also returns)
* Group B (slice management):              ``mount`` / ``unmount``, ``validate``, ``bake`` (plus ``status``)
* Group C (transactional sandbox):         ``diff``, ``apply`` / ``discard``

Every operation runs under ``.cache/workspace.lock`` (``LOCK_SH`` for reads,
``LOCK_EX`` for writes). Before serving any request the workspace finishes an
interrupted ``apply()`` (if ``staging/.apply_journal.json`` exists) and
re-indexes files whose ``(mtime_ns, size)`` changed, upgrading to ``LOCK_EX``
only when there is maintenance to do.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from .baking import bake as bake_mod, slice_transfer
from .operations import boot as boot_mod, staging as staging_mod, status as status_mod, validation, writer
from .retrieval import query
from .model.addressing import alias_from_name, normalize_alias
from .storage.config import (
    MOUNTS_FILE,
    Mount,
    MountTable,
    load_mounts,
    load_slice_manifest,
    portable_path,
    save_mounts,
)
from .errors import MountError, NotFoundError, WorkspaceNotFoundError
from .storage.history import ChangeHistory
from .retrieval.index import FRONTMATTER_CODES, Index, SyncStats
from .model.lineage import FollowSpec
from .storage.locking import WorkspaceLock
from .operations.staging import StagingArea

CACHE_DIR = ".cache"
INDEX_FILE = "index.sqlite"
LOCK_FILE = "workspace.lock"
STAGING_DIR = "staging"
SLICES_DIR = "slices"


class Workspace:
    def __init__(self, root: str | os.PathLike[str], *, create: bool = False, lock_timeout: float = 30.0,
                 cwd: str | os.PathLike[str] | None = None) -> None:
        """``cwd``: the session's working directory, which decides the project-bound always-loaded cards
        it loads (``projects`` in ``mounts.toml``); None: the process's current directory."""
        self.root = Path(os.path.abspath(Path(root).expanduser()))
        self.cwd = cwd
        if not (self.root / MOUNTS_FILE).is_file():
            if not create:
                raise WorkspaceNotFoundError(
                    f"{self.root} is not a MindSlice workspace (no {MOUNTS_FILE}); run `mindslice init`", next_steps=[
                        "If the path is wrong, pass the right workspace with `-w PATH`; a hook or MCP configuration "
                        "needs the absolute path.",
                        f"If there is no workspace yet, create one: `mindslice init {self.root}`."])
            self._bootstrap()
        self.cache_dir = self.root / CACHE_DIR
        self.staging = StagingArea(self.root / STAGING_DIR)
        self.history = ChangeHistory(self.root / ".history")
        self.lock = WorkspaceLock(self.cache_dir / LOCK_FILE, timeout=lock_timeout)
        self._index: Index | None = None
        self._table: MountTable | None = None
        self.last_sync: SyncStats | None = None
        self.last_recovery: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # construction helpers
    # ------------------------------------------------------------------
    @classmethod
    def init(cls, root: str | os.PathLike[str], **kwargs: Any) -> "Workspace":
        """Create (or open) a workspace with an empty overlay and default mount table."""
        return cls(root, create=True, **kwargs)

    @classmethod
    def discover(cls, start: str | os.PathLike[str] | None = None, **kwargs: Any) -> "Workspace":
        """Find the nearest enclosing workspace (directory containing ``mounts.toml``)."""
        current = Path(os.path.abspath(Path(start or os.getcwd()).expanduser()))
        for candidate in (current, *current.parents):
            if (candidate / MOUNTS_FILE).is_file():
                return cls(candidate, **kwargs)
        raise WorkspaceNotFoundError(f"no {MOUNTS_FILE} found in {current} or any parent directory", next_steps=[
            "Name the workspace: `mindslice -w PATH <command>`, or set `MINDSLICE_WORKSPACE=PATH`.",
            "If there is no workspace yet, create one: `mindslice init PATH`."])

    def _bootstrap(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in ("overlay", STAGING_DIR, SLICES_DIR, CACHE_DIR):
            (self.root / sub).mkdir(exist_ok=True)
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(f"{CACHE_DIR}/\n", encoding="utf-8")
        table = load_mounts(self.root)  # defaults: ./overlay @overlay precedence=100 role=runtime
        save_mounts(self.root, table)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    @property
    def index(self) -> Index:
        if self._index is None:
            self._index = Index(self.cache_dir / INDEX_FILE)
        return self._index

    def close(self) -> None:
        if self._index is not None:
            self._index.close()
            self._index = None
        self.lock.close()

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"Workspace({str(self.root)!r})"

    # ------------------------------------------------------------------
    # mount table / maintenance
    # ------------------------------------------------------------------
    def table(self) -> MountTable:
        if self._table is None:
            self._table = load_mounts(self.root)
        return self._table

    def _reload_table(self) -> MountTable:
        self._table = load_mounts(self.root)
        return self._table

    def _exclude(self) -> list[Path]:
        return [self.staging.root, self.cache_dir, self.history.root]

    def _sync(self, table: MountTable | None = None, verify: bool = False) -> SyncStats:
        stats = self.index.sync(table or self.table(), self._exclude(), verify=verify)
        self.last_sync = stats
        return stats

    def _recover(self, table: MountTable) -> None:
        if self.history.recover():
            self.last_recovery = {"recovered": True, "history": True}
            table = self._reload_table()
        journal = self.staging.read_journal()
        if journal is None:
            return
        if journal.get("corrupt"):
            moved_to = self.staging.quarantine_journal()
            self.last_recovery = {"recovered": False, "corrupt_journal": str(moved_to)}
            return
        report = staging_mod.replay(self, table, journal)
        report["recovered"] = True
        self.last_recovery = report

    def _needs_maintenance(self, table: MountTable) -> bool:
        return self.history.has_journal() or self.staging.has_journal() or self.index.is_stale(table, self._exclude())

    @contextmanager
    def _reading(self) -> Iterator[MountTable]:
        """Shared lock; upgrades to exclusive only if a journal or stale files need handling."""
        with self.lock.shared():
            table = self._reload_table()
            if not self._needs_maintenance(table):
                yield table
                return
        with self.lock.exclusive():
            table = self._reload_table()
            self._recover(table)
            table = self._reload_table()
            self._sync(table)
            yield table

    @contextmanager
    def _writing(self, sync: bool = True) -> Iterator[MountTable]:
        with self.lock.exclusive():
            table = self._reload_table()
            self._recover(table)
            table = self._reload_table()
            if sync:
                self._sync(table)
            yield table

    # ------------------------------------------------------------------
    # Group A: online read/write
    # ------------------------------------------------------------------
    def manifest(self, limit: int = 20, offset: int = 0, max_folders_per_mount: int = 10,
                 include_overview: bool = False, include_always: bool = True) -> dict[str, Any]:
        return query.manifest(self, limit, offset, max_folders_per_mount, include_overview, include_always)

    def boot(self) -> dict[str, Any]:
        """The always-loaded cards (``load = "always"``), resolved and composed, for a session's start
        in ``self.cwd`` (cards of a mount bound to other ``projects`` are left out)."""
        return boot_mod.boot(self)

    def search(self, query_text: str, source: str | Sequence[str] | None = None,
               tags: str | Sequence[str] | None = None, k: int = 10, offset: int = 0,
               max_neighbors: int = 3, follow_supersedes: FollowSpec = True) -> dict[str, Any]:
        return query.search(self, query_text, source, tags, k, offset, max_neighbors, follow_supersedes)

    def read(self, address: str | Sequence[str], follow_supersedes: FollowSpec = True, max_backlinks: int = 10,
             backlinks_offset: int = 0, max_extensions: int = 5, extensions_offset: int = 0) -> dict[str, Any]:
        """One card, or for a list of addresses ``{"cards": [...]}`` with each card (or its error) in order."""
        read = query.read if isinstance(address, str) else query.read_many
        return read(self, address, follow_supersedes, max_backlinks, backlinks_offset, max_extensions, extensions_offset)

    def write(self, id: str, op: str = "create", content: Any = None, summary: str | None = None,
              title: str | None = None, tags: Sequence[str] | None = None, aliases: Sequence[str] | None = None,
              extends: Sequence[str] | None = None, supersedes: Sequence[str] | None = None,
              stage: bool | None = None, if_match: str | None = None, load: str | None = None, reason: str | None = None,
              edits: Any = None, also: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
        """``stage=None`` stages changes to the always-loaded context for approval (see ``boot``).

        ``also`` lists further writes (dicts of these arguments, without ``stage`` and ``also``) saved in the
        same transaction, in order after this one: all of them are saved or none. Their results come back
        under ``also``; one without a ``reason`` takes this call's.
        """
        if not also:
            return writer.write(self, id, op, content, summary, title, tags, aliases, extends, supersedes, stage,
                                if_match, load, reason, edits)
        first = {"id": id, "op": op, "content": content, "summary": summary, "title": title, "tags": tags,
                 "aliases": aliases, "extends": extends, "supersedes": supersedes, "if_match": if_match,
                 "load": load, "reason": reason, "edits": edits}
        rest = [{"reason": reason, **spec} if isinstance(spec, dict) else spec for spec in also]
        result, *others = writer.write_many(self, [first, *rest], stage)
        return {**result, "also": others}

    # ------------------------------------------------------------------
    # Group B: slice management, linting & packaging
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Mounts, pending review and unbaked overlay changes, without card bodies."""
        return status_mod.status(self)

    def card_history(self, address: str | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        from .operations.audit import card_history
        return card_history(self, address, limit, offset)

    def explain(self, address: str, follow_supersedes=True, max_extensions: int = 5,
                extensions_offset: int = 0) -> dict[str, Any]:
        from .operations.audit import explain
        return explain(self, address, follow_supersedes, max_extensions, extensions_offset)

    def rollback(self, alias: str, path=None, *, dry_run: bool = False, revision: str | None = None) -> dict[str, Any]:
        from .operations.recovery import rollback
        return rollback(self, alias, path, dry_run=dry_run, revision=revision)

    def backup(self, output) -> dict[str, Any]:
        from .storage.snapshots import backup
        return backup(self, output)

    @classmethod
    def restore(cls, source, destination) -> dict[str, Any]:
        from .storage.snapshots import restore
        return restore(source, destination)

    def gc(self, dry_run: bool = False) -> dict[str, Any]:
        """Delete older versions of mounted slices in ``slices/`` and leftovers of interrupted writes."""
        from .operations.gc import gc
        return gc(self, dry_run)

    def mount(self, path: str | os.PathLike[str], alias: str | None = None, precedence: int = 50,
              role: str = "baseline", retire_overlay: bool = True) -> dict[str, Any]:
        """Mount a read-only slice directory.

        Relative paths are resolved against the current directory, falling back to the
        workspace root. ``mounts.toml`` stores ``./relative`` paths for slices inside the workspace.

        Any directory of Markdown works as is: notes without frontmatter, or with legacy ``---`` YAML,
        are indexed without conversion, and without ``alias`` or a ``slice.toml`` alias the directory
        name becomes one (``My Notes`` -> ``@My-Notes``).

        ``retire_overlay`` (default): overlay cards this slice holds unchanged after reference
        rewriting are removed so they don't shadow it. References from the overlay cards that stay
        are rewritten to the slice (``slice_transfer.retire_copies``).
        """
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = target.absolute() if target.is_dir() else self.root / target
        target = Path(os.path.abspath(target))
        if not target.is_dir():
            raise MountError(f"{target} is not a directory", path=str(target))
        if isinstance(precedence, bool) or not isinstance(precedence, int):
            raise MountError("precedence must be an integer")
        if not isinstance(role, str) or not role.strip():
            raise MountError("role must be a non-empty string")
        sm = load_slice_manifest(target)
        if alias or sm.alias:
            alias = normalize_alias(alias or sm.alias)
        else:  # a plain folder: its name, made a valid alias
            alias = alias_from_name(target.name.removesuffix(".slice"))
        with self._writing() as table:
            if alias == table.overlay.alias or table.get(alias) is not None:
                raise MountError(f"alias {alias} is already mounted", alias=alias, next_steps=[
                    f"Mount under another name with `--alias NAME`, or run `mindslice unmount {alias}` first to "
                    "replace that mount; `mindslice status` lists the mounts."])
            for m in table.all():
                if m.root == target:
                    raise MountError(f"{target} is already mounted as {m.alias}", alias=m.alias, next_steps=[
                        f"Nothing to do: its cards are available as {m.alias}. To change its alias or precedence, "
                        f"run `mindslice unmount {m.alias}` and mount it again."])
            if target in (self.staging.root, self.cache_dir, self.history.root) or any(
                    root in target.parents for root in (self.cache_dir, self.history.root)):
                raise MountError("cannot mount MindSlice internal directories")
            new = Mount(alias, portable_path(self.root, target), precedence, role.strip(), "slice", target)
            new_table = MountTable(table.overlay, [*table.mounts, new])
            save_mounts(self.root, new_table)
            table = self._reload_table()
            stats = self._sync(table)
            retired = slice_transfer.retire_copies(self, table, alias) if retire_overlay else {}
            if retired:
                self._sync(table)
            mounted = {m.alias for m in new_table.all()}
            missing = []
            for dep in sm.dependencies:
                try:
                    if normalize_alias(dep) not in mounted:
                        missing.append(dep)
                except ValueError:
                    missing.append(dep)
            rows = [r for r in self.index.all_cards(alias) if not r["is_overview"]]
            result: dict[str, Any] = {
                "alias": alias, "path": new.path, "precedence": precedence, "role": new.role,
                "cards": len(rows), "sync": stats.to_dict(),
            }
            plain = sum(1 for r in rows if r["has_frontmatter"] == FRONTMATTER_CODES[None])
            yaml = sum(1 for r in rows if r["has_frontmatter"] == FRONTMATTER_CODES["yaml"])
            if plain or yaml:  # indexed as is: title from the heading or file name, summary from the first paragraph
                result["formats"] = {"toml": len(rows) - plain - yaml, "yaml": yaml, "plain": plain}
            result.update(retired)
            if missing:
                result["missing_dependencies"] = missing
            if sm.errors:
                result["manifest_errors"] = sm.errors
            always = [c for c in boot_mod.snapshot(self, self.table())["cards"]
                      if c["mount"] == alias or c.get("redirected_from", "").startswith(alias + "/")]
            if always:
                result["always_loaded"] = always
            return result

    def unmount(self, alias: str) -> dict[str, Any]:
        alias = normalize_alias(alias)
        with self._writing() as table:
            if alias == table.overlay.alias:
                raise MountError(f"{alias} is the writable overlay and cannot be unmounted")
            if table.get(alias) is None:
                raise NotFoundError(f"{alias} is not mounted", alias=alias)
            new_table = MountTable(table.overlay, [m for m in table.mounts if m.alias != alias])
            save_mounts(self.root, new_table)
            stats = self._sync(self._reload_table())
            return {"alias": alias, "removed_cards": stats.removed, "sync": stats.to_dict()}

    def validate(self, slice_path: str | os.PathLike[str] | None = None, rebuild_index: bool = False) -> dict[str, Any]:
        return validation.validate(self, slice_path, rebuild_index)

    def bake(self, alias: str | None = None, output_path: str | os.PathLike[str] | None = None, prefix: str | None = None,
             tags: str | Sequence[str] | None = None, include_deps: bool = False, dry_run: bool = False,
             *, name: str | None = None, description: str | None = None, version: str | None = None,
             plan: dict[str, Any] | None = None, drop: Sequence[str] = ()) -> dict[str, Any]:
        """Bake one alias, or a reviewed workspace plan when ``alias`` is omitted.

        Named new slices require ``prefix``; batch plans explicitly assign individual cards. ``drop`` (named
        bake only) leaves cards of the mounted version out of the new one.
        ``bake(dry_run=True)`` returns the batch plan; ``bake(plan=reviewed)`` verifies and executes it.
        Previous directories remain untouched. Batch outputs use workspace ``slices/`` defaults.
        """
        if alias is None:
            from .baking import bake_batch
            from .errors import InvalidArgumentsError
            if any(x is not None for x in (output_path, prefix, tags, name, description, version)) or include_deps or drop:
                raise InvalidArgumentsError("single-slice options require an alias")
            reviewed = self.plan_bake() if plan is None else plan
            if dry_run:
                return reviewed if plan is None else bake_batch.inspect_plan(self, reviewed)
            return bake_batch.execute(self, reviewed)
        if plan is not None:
            from .errors import InvalidArgumentsError
            raise InvalidArgumentsError("a workspace bake plan cannot be combined with an alias")
        return bake_mod.bake(self, alias, output_path, prefix, tags, include_deps, dry_run,
                             name=name, description=description, version=version, drop=drop)

    def plan_bake(self, assignments: dict[str, str | None] | None = None, *, resume: bool = True) -> dict[str, Any]:
        """Review all overlay cards; null destinations explicitly defer cards. No content writes."""
        from .baking.bake_batch import plan_bake
        return plan_bake(self, assignments, resume=resume)

    # ------------------------------------------------------------------
    # Group C: transactional sandbox
    # ------------------------------------------------------------------
    def diff(self, scope: str = "staging") -> dict[str, Any]:
        return staging_mod.diff(self, scope)

    def apply(self, ids: list[str] | None = None) -> dict[str, Any]:
        """Accept all pending changes, or only the specified staging card IDs."""
        return staging_mod.apply(self, ids)

    def discard(self, ids: list[str] | None = None) -> dict[str, Any]:
        """Reject all pending changes, or only the specified staging card IDs."""
        return staging_mod.discard(self, ids)

    def review(self, accept: list[str], reject: list[str], *, revision: str, dry_run: bool = False) -> dict[str, Any]:
        """Execute reviewed choices in one recoverable batch; other cards stay pending."""
        return staging_mod.apply(self, accept, reject=reject, revision=revision, dry_run=dry_run)
