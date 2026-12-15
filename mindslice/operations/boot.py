"""Always-loaded cards (``load = "always"``): the boot set, its rendering, and its write protection.

A card whose frontmatter says ``load = "always"`` holds session-level context: an agent persona, the
user's language, standing instructions. Every session reads it at start (MCP ``initialize``
instructions, ``manifest()``, ``mindslice boot``), whether or not a query would have found it.
Otherwise it is an ordinary card: searchable, readable, and subject to lineage like any other.

The boot set is each always-loaded card resolved as ``read()`` resolves it: a superseded card
forwards to its replacement, and baselines are composed in. Of its extensions only the always-loaded
ones are composed in whole; any other extension is listed by address, title and summary
(``listed_only``), a pointer the session reads when its topic comes up. A card that refines a
standing rule for one project (an exception, a local detail) so does not grow every session's
context, and is not standing memory itself. Its *footprint* is every card whose content (or
lineage) decides what the set holds as standing memory: the listed extensions are not part of it.
Because those cards shape every session, a write that touches the footprint is staged for the
user's approval by default (``write(stage=None)``), and ``apply()`` is that approval.

A slice mount can be bound to project directories (``projects`` in ``mounts.toml``): its
always-loaded cards then reach only sessions whose working directory (``Workspace.cwd``, else the
process's) lies inside one of them. A Windows path (a session on another machine using this workspace over
SSH) is matched in Windows syntax against the Windows paths among them. A card that replaces one of them, such as an overlay edit not
yet baked, keeps that binding. Elsewhere the card stays searchable and readable, and an extension of
a standing card is listed by summary. The footprint still covers every always-loaded card, bound
or not, so writes to them are staged wherever the session runs.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING, Any, Iterable

from ..retrieval import query
from ..model.addressing import format_address, resolve_ref
from ..model.card import LOAD_ALWAYS, parse_card
from ..storage.config import is_foreign_path

if TYPE_CHECKING:  # pragma: no cover
    from ..storage.config import MountTable
    from ..workspace import Workspace

# Extensions composed into one boot card (read() pages them; the boot set shows them all up to this).
MAX_EXTENSIONS = 50

HEADER = (
    "# Always-loaded memory\n\n"
    "These cards come from the user's MindSlice memory and apply to the whole session (persona, language, "
    "standing instructions). Follow them unless the user says otherwise. Changes to them are staged for the "
    "user's approval."
)


def _card(c: dict[str, Any]) -> dict[str, Any]:
    return {"address": c["address"], "title": c["title"], "summary": c.get("summary", ""), "body": c.get("body", "")}


def _listed(c: dict[str, Any]) -> dict[str, Any]:
    """An extension that is not always-loaded: listed by address, title and summary, its body left to read()."""
    return {"address": c["address"], "title": c["title"], "summary": c.get("summary", ""), "listed_only": True}


def session_dir(ws: "Workspace") -> str:
    """The directory that decides which project-bound cards a session loads. A Windows path given on a POSIX
    host (a remote session's directory) is kept as written."""
    if ws.cwd is not None and is_foreign_path(str(ws.cwd)):
        return str(ws.cwd)
    return os.path.abspath(ws.cwd if ws.cwd is not None else os.getcwd())


def _in_scope(ctx: "query._Ctx", rows: list[Any], cwd: str) -> list[Any]:
    """The rows a session in ``cwd`` loads.

    Rows that resolve to the same card (a slice card and the overlay card replacing it) form one
    group; a group with a row in a project-bound mount loads only inside one of those projects.
    """
    bound = {m.alias: m for m in ctx.table.all() if m.projects}
    if not bound:
        return rows
    final: dict[str, str] = {}
    groups: dict[str, set[str]] = {}
    for row in rows:
        address = format_address(row["mount"], row["path"])
        final[address] = query.resolve(ctx, address, max_backlinks=0, max_extensions=0,
                                       bump_telemetry=False)["address"]
        groups.setdefault(final[address], set()).add(row["mount"])
    keep = {card for card, mounts in groups.items()
            if not (scoped := [bound[m] for m in mounts if m in bound])
            or any(m.serves(ctx.ws.root, cwd) for m in scoped)}
    return [row for row in rows if final[format_address(row["mount"], row["path"])] in keep]


def collect(ctx: "query._Ctx", cwd: str | None = None) -> tuple[list[dict[str, Any]], set[str]]:
    """``(entries, footprint)``: the rendered boot cards and every address that shapes them.

    With ``cwd``, only the cards a session there loads; without, every always-loaded card (the
    write-protection footprint covers project-bound cards wherever the session runs).
    """
    entries: list[dict[str, Any]] = []
    footprint: set[str] = set()
    shown: set[str] = set()
    rows = ctx.idx.always_cards()
    if cwd is not None:
        rows = _in_scope(ctx, rows, cwd)
    always = {format_address(row["mount"], row["path"]) for row in rows}
    for row in rows:
        address = format_address(row["mount"], row["path"])
        r = query.resolve(ctx, address, max_backlinks=0, max_extensions=MAX_EXTENSIONS, bump_telemetry=False)
        baselines = r.get("baselines", [])
        extensions = r.get("extensions", [])
        whole = [e for e in extensions if e["address"] in always]
        parts = [r["address"], *(b["address"] for b in baselines), *(e["address"] for e in whole)]
        footprint.update([address, *r.get("lineage_path", []), *parts])
        if all(a in shown for a in parts):
            continue  # everything it would show is already in the set (e.g. an always-loaded extension)
        shown.update(parts)
        entry = _card(r) | {"mount": r["mount"], "role": r["role"], "sha256": r["sha256"]}
        if r.get("redirected_from"):
            entry["redirected_from"] = r["redirected_from"]
        if r.get("status") != "active":
            entry["status"] = r["status"]
        if baselines:
            entry["baselines"] = [_card(b) for b in baselines]
        if extensions:
            entry["extensions"] = [_card(e) if e["address"] in always else _listed(e) for e in extensions]
            if r.get("total_extensions", 0) > len(extensions):
                entry["total_extensions"] = r["total_extensions"]
        entries.append(entry)
    return entries, footprint


def pending_approval(ws: "Workspace") -> list[dict[str, Any]]:
    out = []
    for path, entry in ws.staging.entries().items():
        reason = entry.get("requires_approval")
        if reason:
            out.append({"id": path, "op": entry.get("op", "write"), "reason": reason})
    return out


def is_empty_workspace(ws: "Workspace", table: "MountTable") -> bool:
    """True when only ``@overlay`` is mounted, no cards are indexed, and nothing is staged."""
    if len(table.all()) > 1 or ws.staging.entries():
        return False
    return ws.index.conn.execute("SELECT 1 FROM cards LIMIT 1").fetchone() is None


def snapshot(ws: "Workspace", table: "MountTable") -> dict[str, Any]:
    """The boot set for a caller that already holds the workspace lock."""
    entries, _ = collect(query._Ctx(ws, table, True), session_dir(ws))
    out: dict[str, Any] = {"cards": entries, "total": len(entries)}
    pending = pending_approval(ws)
    if pending:
        out["pending_approval"] = pending
    if not entries and is_empty_workspace(ws, table):
        out["empty_workspace"] = True
    return out


def boot(ws: "Workspace") -> dict[str, Any]:
    with ws._reading() as table:
        return snapshot(ws, table)


def fingerprint(entry: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def render_markdown(cards: Iterable[dict[str, Any]], header: str = HEADER) -> str:
    """The boot cards as one Markdown block, ready for a system prompt. Empty when there are none."""
    out: list[str] = []

    def block(c: dict[str, Any], heading: str) -> None:
        if c.get("listed_only"):
            heading = "### Extension (summary only; read() it when its topic comes up):"
        out.append(f"{heading} {c['title']} ({c['address']})")
        for part in (c.get("summary", ""), c.get("body", "")):
            if part.strip():
                out.append("")
                out.append(part.strip())
        out.append("")

    for c in cards:
        for base in c.get("baselines", []):
            block(base, "## Baseline:")
        block(c, "##")
        for ext in c.get("extensions", []):
            block(ext, "### Extension:")
    if not out:
        return ""
    prefix = header.rstrip() + "\n\n" if header.strip() else ""
    return prefix + "\n".join(out).rstrip() + "\n"


def protection_reason(
    ws: "Workspace",
    table: "MountTable",
    path: str,
    texts: Iterable[str | None],
    load: str | None,
    lineage: Iterable[tuple[str, str]],
) -> str | None:
    """Why a write to ``@overlay/<path>`` changes the always-loaded context (None if it does not).

    ``texts`` are the card's current versions (overlay and staged), ``load`` and ``lineage`` the
    write's own ``load`` argument and ``extends`` / ``supersedes`` references (named by kind in
    ``lineage``: ``[("extends", ref), ...]``).
    """
    overlay = table.overlay
    address = format_address(overlay.alias, path)
    if load == LOAD_ALWAYS:
        return f"it makes {address} always-loaded"
    parsed = [parse_card(t) for t in texts if t is not None]
    if any(p.load == LOAD_ALWAYS for p in parsed):
        return f"{address} is always-loaded"
    ctx = query._Ctx(ws, table, True)
    _, footprint = collect(ctx)
    if not footprint:
        return None
    if address in footprint:
        return f"{address} is part of the always-loaded context"
    cats = ws.index.catalogs()
    # Extending a card of the set only lists the new card under it (collect), so only supersedes counts.
    refs = [(verb, raw) for verb, raw in lineage if verb == "supersedes"]
    for p in parsed:
        refs += [("supersedes", raw) for raw in p.supersedes]
    for verb, raw in refs:
        res = resolve_ref(raw, overlay.alias, cats)
        if res.resolved and res.address in footprint:
            return f"it {verb} {res.address}, which is part of the always-loaded context"
    return None


__all__ = [
    "boot",
    "snapshot",
    "collect",
    "session_dir",
    "is_empty_workspace",
    "render_markdown",
    "protection_reason",
    "pending_approval",
    "fingerprint",
    "HEADER",
]
