# MindSlice: Layered Pluggable LLM Memory Engine

## 1. Positioning & Core Principles
A **lightweight, zero-dependency, 100% human-readable** module for modeling and organizing long-term LLM memory. Rather than competing with monolithic agent runtimes or full-stack memory platforms, MindSlice acts as the filesystem layer for agent memory—exposing clean state primitives that any agent or upper-layer memory framework can embed.

#### Four Guiding Principles
1. **Mechanism Separated from Policy**: MindSlice contains no internal LLM API calls, no external database daemons, and no hardcoded "truth authority" heuristics. It handles layered storage, namespaced addressing, lineage resolution, lexical indexing, and transactional staging. High-level memory policies plug in cleanly through plain files, skills, and caller-supplied trust rules.
2. **Plain Markdown & TOML as the Single Source of Truth**: All memories and configurations live in human-readable `.md` and `.toml` files on disk. The local SQLite database (`.cache/index.sqlite`) is a disposable acceleration cache: its search index and link graphs are 100% reconstructible from disk at any time (whereas access telemetry such as `read_count` is intentionally best-effort ephemeral state).
3. **Immutable Baseline & Dynamic Growth**: Mounted base slices (`.slice/`) are strictly read-only. All runtime learnings, local exceptions, and overrides are written exclusively to a writable `overlay/` directory (or isolated in `staging/` prior to commit).
4. **Zero-Dependency Python 3.12+ Standard Library Only (POSIX v1)**: Built exclusively with the Python 3.12+ standard library (`sqlite3`, `tomllib`, `pathlib`, `hashlib`, `fcntl`, `unicodedata`). v1 targets POSIX systems (Linux/macOS) via `fcntl.flock` (with `msvcrt` lockfile byte-range locking as an optional Windows adapter). Using TOML (`+++`) for card frontmatter alongside `.toml` manifests eliminates third-party parser dependencies and allows direct use via `import`, CLI, or a thin 4-tool MCP server.

---

## 2. Directory Model & Filesystem Layout
**A Directory is a Slice**. There is no proprietary binary container format—a slice is simply a standard directory that can be versioned and shared directly as a Git repository or packaged as a `.zip`/`.tar.gz` archive. Furthermore, `overlay/` and `staging/` share the exact same internal layout as a `.slice/` directory.

### 2.1 Inside a Single Slice
A slice is a self-contained directory holding Markdown memory cards, organized flatly or grouped into topic subdirectories, alongside optional metadata and entry-point files:

```text
python-backend.slice/
├── slice.toml                  # (Optional) Slice manifest & dependency metadata
├── overview.md                 # (Optional) High-level domain map & entry point
├── coding-conventions.md       # Root-level memory card
├── architecture/               # Topic subdirectory
│   ├── async-patterns.md
│   └── http-middleware.md
└── observability/
    └── structured-logging.md
```

* **`slice.toml` *(Optional)***: Package manifest defining `name`, `version`, `description` (≤160 chars), recommended `alias`, and external slice `dependencies` (e.g., `["@persona"]`).
* **`overview.md` *(Optional)***: Human- and LLM-readable executive summary of the slice, inspectable on demand via `read("@alias/overview")` or `manifest(include_overview=True)`.
* **Memory Cards (`*.md`)**: Plain Markdown files with TOML frontmatter storing discrete units of long-term knowledge (addressed by relative path without `.md`, e.g., `architecture/async-patterns`).
* **Topic Subdirectories**: Nested folders used to categorize and scope memory cards by domain, module, or topic.

### 2.2 Full Workspace Layout
A complete MindSlice workspace coordinates multiple read-only base slices, a writable `overlay/`, an isolated `staging/` buffer, and a disposable SQLite index:

```text
workspace/
├── mounts.toml                 # Mount table: slice paths, @aliases, precedence, role tags, optional projects
├── slices/                     # Local directory of mounted read-only base slices
│   ├── core-persona.slice/     # Precedence: 10  | Alias: @persona | Role: baseline
│   │   ├── slice.toml
│   │   ├── overview.md
│   │   └── tone-and-style.md
│   └── project-kb.slice/       # Precedence: 50  | Alias: @project | Role: curated
│       ├── slice.toml
│       ├── overview.md
│       └── api/
│           └── auth-flow.md
├── overlay/                    # Writable layer (Precedence: 100 | Alias: @overlay | Role: runtime)
│   ├── overview.md
│   ├── user-preferences/
│   │   └── tooling.md
│   └── api/                    # Extends or supersedes cards in @project/api/
│       └── auth-edge-cases.md
├── staging/                    # Prospective final-state buffer (excluded from live index)
│   ├── .manifest.json          # Original base_sha256 preconditions & delete tombstones
│   ├── .apply_journal.json     # Present only during an in-flight apply() batch
│   └── api/
│       └── rate-limit-draft.md
├── .history/                   # Durable, engine-owned change metadata (not exported)
│   ├── changes.jsonl           # proposed/applied/discarded/baked events and reasons
│   ├── .pending.json           # In-flight file + history transaction recovery
│   └── .batch.json             # Previous file contents of an in-flight multi-write batch (undo)
└── .cache/                     # Disposable local state
    ├── index.sqlite            # Stdlib sqlite3 index, graph & best-effort telemetry
    └── workspace.lock          # Reader/writer lockfile (fcntl.flock LOCK_SH / LOCK_EX)
```

#### Workspace Components, Locking & Freshness Model
1. **`mounts.toml` (Mount Table & Separation of Concerns)**:
   Binds each slice's filesystem path to a namespace alias (`@alias`), a path-resolution `precedence` integer, an opaque caller-defined `role` string, and optionally `projects`, the directories whose sessions load the slice's always-loaded cards (Section 4.3).
   * **Decoupling Precedence from Authority**: `precedence` controls **only** which slice wins when a caller passes an *unqualified* relative path to the API (e.g., `read("api/auth-flow")`) and breaks exact BM25 score ties. It does **not** boost search relevance or dictate which conflicting statement the agent must believe. Instead, `role` (e.g., `"curated"`, `"runtime"`, `"baseline"`) is returned as provenance metadata—and can be passed to `follow_supersedes`—so the caller's policy decides whether runtime inferences may override curated knowledge.
   ```toml
   [overlay]
   path = "./overlay"
   alias = "@overlay"
   precedence = 100
   role = "runtime"

   [[mounts]]
   path = "./slices/project-kb.slice"
   alias = "@project"
   precedence = 50
   role = "curated"

   [[mounts]]
   path = "./slices/core-persona.slice"
   alias = "@persona"
   precedence = 10
   role = "baseline"
   ```
2. **`slices/` (Read-Only Base Slices)**:
   Default directory housing mounted `.slice/` folders, treated as immutable baselines at runtime.
3. **`overlay/` (Writable Memory Layer)**:
   The sole runtime write target for committed agent memories (`@overlay`).
4. **`staging/` (Prospective Final-State Buffer & Tombstones)**:
   Holds uncommitted mutations produced by `write(..., stage=True)`. **Staged files are strictly excluded from `.cache/index.sqlite` and never affect live `manifest()`, `search()`, or `read()` calls** until promoted via `apply()`.
   * **Prospective Final State**: Each file `staging/<id>.md` represents the complete prospective content of `overlay/<id>.md` after `apply()`. When `write(id, op="append" | "replace", stage=True)` targets an existing `overlay/<id>.md` that is not yet in `staging/`, MindSlice records the committed file's current `sha256` as `base_sha256` in `staging/.manifest.json` and (for `append`) copies `overlay/<id>.md` into `staging/<id>.md` before appending. Subsequent staged edits to `<id>` before `apply()` update `staging/<id>.md` while **preserving the original `base_sha256`** against `overlay/<id>.md`.
   * **Deletion Tombstones**: Calling `write(id, op="delete", stage=True)` on a card that exists in `overlay/<id>.md` removes `staging/<id>.md` (if present) and records an explicit tombstone entry in `staging/.manifest.json` (`{"op": "delete", "base_sha256": "<hash_of_overlay_file>"}`). If `<id>` existed only in `staging/`, both `staging/<id>.md` and its manifest entry are removed immediately.
5. **`.cache/workspace.lock` & `.cache/index.sqlite` (Reader/Writer Isolation & IDE Freshness)**:
   * **Shared/Exclusive Locking & Pending Journal Recovery**: All operations participate in `fcntl.flock` on `.cache/workspace.lock`. Read operations (`manifest`, `search`, `read`, `diff`) acquire a shared lock (`LOCK_SH`); write operations (`write`, `apply`, `discard`, `mount`, `unmount`) and index syncs acquire an exclusive lock (`LOCK_EX`). Before executing **any** operation, the engine checks whether `staging/.apply_journal.json` exists; if present (from an interrupted `apply()` in any process), it upgrades to `LOCK_EX`, finishes replaying the journal into `overlay/`, updates `.cache/index.sqlite`, and removes the journal before serving the request. Readers therefore never observe a partially applied batch.
   * **Automatic Detection of Normal Editor Changes**: While holding the lock before a query, MindSlice compares `(mtime_ns, size)` of mounted `.md`/`.toml` files against `.cache/index.sqlite`. If any normal editor save, file creation, rename, or deletion is detected, MindSlice upgrades to `LOCK_EX` and incrementally re-indexes the changed files in one SQLite transaction. For full cryptographic verification against edits that preserve both timestamp and byte size, callers can run `validate(rebuild_index=True)`.
   * **Ephemeral Telemetry**: Unlike FTS5 tables and link graphs, `read_count` and `last_read_at` in `.cache/index.sqlite` are best-effort ephemeral telemetry that cannot be reconstructed from Markdown if the cache is deleted.

---

## 3. Card Anatomy
Each `.md` file acts as a **Memory Card**. The target granularity is **one focused sub-topic per card** (5–15 atomic statements, ~10–50 lines), balancing context-window efficiency with semantic completeness.

### 3.1 Standard Card Example (TOML Frontmatter)
To uphold the zero-dependency Python 3.12+ standard library constraint (`tomllib`), cards use **`+++`-fenced TOML v1.0 frontmatter** restricted to a flat schema (`str` and `list[str]` fields):

```markdown
+++
title = "Python Backend Error Handling Conventions"
aliases = ["error-handling", "exception-policy"]
tags = ["python", "backend", "reliability"]
extends = []                    # Optional: @alias/path or slice-relative path
supersedes = []                 # Optional: @alias/path or slice-relative path
+++

All backend services must raise typed domain exceptions inherited from `AppError` and translate them into RFC 7807 Problem Details only at the HTTP boundary.

- Define domain-specific exceptions in `core/errors.py` inheriting from `AppError` rather than raising raw `ValueError` or `RuntimeError`.
- Never catch bare `Exception` inside service or repository layers unless wrapping a third-party SDK call with explicit context (`raise ExternalServiceError(...) from exc`).
- Map `AppError` subclasses to HTTP status codes exclusively inside the FastAPI exception middleware (see [[architecture/http-middleware]]).
- Log unexpected `5xx` unhandled exceptions with structured tracebacks and correlation IDs before returning a sanitized error payload (see [[observability/structured-logging]]).
- For retryable transient failures in async background workers, defer to the backoff rules in [[architecture/async-patterns]].
```

### 3.2 Purpose of Each Section & Address Scope Rules
1. **TOML Frontmatter (`+++ ... +++`) & Round-Trip Serialization**:
   * **Parsing & Serialization**: Parsed via `tomllib.loads()`. Because `json.dumps()` default escaping emits UTF-16 surrogates (`\ud83d...`) that TOML v1.0 rejects, MindSlice's serializer emits valid UTF-8 characters directly, escapes `\\`, `\"`, `\b`, `\t`, `\n`, `\f`, `\r`, and formats any remaining control characters (`U+0000`–`U+001F`, `U+007F`) as 4-digit `\uXXXX` scalars—verifying every generated frontmatter block with `tomllib.loads()` before writing to disk.
   * **`title`**: Canonical human-readable heading, indexed with highest weight in FTS5 BM25.
   * **`aliases`**: Synonyms or shorthand names used for lexical matching and `[[wikilink]]` resolution.
   * **`tags`**: Categorical labels for faceted filtering across slices.
   * **`extends` / `supersedes` *(Optional)***: Explicit lineage pointers to target cards.
   * **`load` *(Optional)***: `"as-needed"` (default; the line is omitted) or `"always"`. An always-loaded card holds session-level context (agent persona, reply language, standing instructions) and is read into every session at start without a query (Section 4.3). Any other value is a `validate()` error and counts as the default.
2. **Address Scope Rules Inside Cards (`@alias/path` vs. Slice-Relative `path`)**:
   * References in `extends`, `supersedes`, and inline `[[wikilinks]]` support two forms:
     * **Namespace-Qualified (`@project/api/auth-flow`)**: Binds explicitly to the card in mount `@project`.
     * **Slice-Relative (`architecture/http-middleware`)**: When written inside a card without an `@alias` prefix, the reference resolves **strictly within the same containing slice** as the card itself—**never** via global workspace `precedence`. This guarantees that self-contained slices and `bake()` outputs cannot have their internal links or lineage hijacked by unrelated cards with the same relative path in `@overlay` or other mounts.
3. **Summary Paragraph (1–2 Sentences, ≤240 chars recommended)**:
   * Placed immediately below the closing `+++` fence as a high-signal abstract returned in `search()` and neighbor previews.
4. **Body (Bulleted Atomic Statements + `[[Wikilinks]]`)**:
   * Discrete bullet points (`- ...`) that are easy to scan, diff in Git, and idempotently append or replace.
5. **Zero-Conversion Fallback (Plain Markdown & Legacy YAML)**:
   * Any Markdown file is indexed as is. Without frontmatter, the title is the first `# heading` (else the file name) and the summary is the first prose paragraph. A leading, closed `---` block whose every line is a flat `key: value` entry, list item or continuation is read as legacy YAML frontmatter (scalars, `[a, b]` and `- item` lists, `|`/`>` blocks, all kept as strings; nested mappings are skipped with a warning); anything else starting with `---` is a thematic break. `validate()` warns `missing_frontmatter` / `yaml_frontmatter` instead of reporting errors.
   * Existing files of any name are addressable (`@notes/2024-01-01 (draft) & notes`); new card ids created by `write()` stay link-safe (letters, digits, `_`, `-`, `.`, spaces). `write()` keeps a YAML block verbatim on body edits and writes `+++` TOML when it changes the card's fields.

---

## 4. Multi-Slice Query Routing & Conflict Resolution

### 4.1 Three Read Modes & Per-Field Output Bounds
MindSlice structures retrieval as a three-stage funnel with **enforceable per-item field bounds, collection pagination, and explicit truncation flags** (`truncated: bool`, `total_*: int`, `next_offset: int | None`):

1. **Boot Context (`manifest`) — Paginated Mount & Folder Map**:
   * **Bounds**: Paginates mounts (`limit=20, offset=0`), truncates each mount's `description` to `160` chars, and caps top-level directory names at `max_folders_per_mount=10` (reporting `total_folders` and `truncated: bool`). Full `overview.md` files are omitted unless `include_overview=True` or read individually via `read("@alias/overview")`.
2. **Associative Search (`search`) — Paginated Card Previews**:
   * **Bounds**: Returns at most `k=10` cards (`offset=0` for pagination, plus `total_matches`). Each preview caps `summary` at `240` chars and 1-hop `[[wikilink]]` neighbors at `max_neighbors=3` (reporting `total_neighbors` and `truncated: bool`).
   * **Normalized BM25 Score**: Because SQLite's raw `bm25(fts, ...)` returns negative values where more negative is better, MindSlice defines `score = -bm25(fts, 10.0, 5.0, 3.0, 2.0, 1.0) > 0` (weighted across `title, aliases, tags, summary, body`) so higher scores always mean stronger matches.
   * **Lexical Analysis (Stdlib-Only, Script-Aware)**: Index and query text are NFKC-normalized. Spaced scripts use FTS5 `porter unicode61`. Scripts written without word spaces (Chinese, Japanese, Korean, Thai, Khmer, Myanmar, Tibetan) are rewritten by MindSlice before reaching FTS5: each run is indexed as grapheme unigrams plus overlapping bigrams, and each query run becomes OR-ed bigrams, so any substring matches without a dictionary or tokenizer extension. The analyzer version and Unicode database version are recorded in the index; a change triggers re-indexing.
   * **Coverage (Reported, Not Ranked)**: Each preview also reports `coverage`, the IDF-weighted share of the query it matches. Results stay ordered by `score`, then `precedence`: coverage-first ordering was evaluated and lost (`evals/retrieval/PLAN.md`).
   * **Query Feedback (Reported, Not Ranked)**: Every response also lists `unmatched_terms` (query words, or whole unspaced runs, that no card in scope contains). It tells an agent *why* a search came back empty or weak so it can rephrase; it never changes or reorders results. Spelling suggestions were evaluated and removed: they were mostly noise in small corpora, and the agent can correct a named word itself (`evals/retrieval/PLAN.md`).
3. **Exact Resolution (`read`) — Card Body + Paginated Lineage/Backlinks**:
   * **Bounds**: Returns the full card body (soft-linted by `validate()` at ≤50 lines, never hard-truncated mid-sentence), outbound `[[wikilinks]]`, up to `max_backlinks=10` (`backlinks_offset=0`, `total_backlinks`), and up to `max_extensions=5` (`extensions_offset=0`, `total_extensions`).

### 4.2 Unified Resolution Algorithm & Lineage Semantics
What does it mean to accept a `supersedes` edge? By default, writing a card to `overlay/` or mounting a slice authorizes its lineage edges (`follow_supersedes=True`). However, callers that do not trust lower-tier mounts (e.g., `role="runtime"`) to override curated mounts (`role="curated"`) can pass `follow_supersedes=["curated"]` (or `follow_supersedes=False`) to `search()` and `read()`, restricting automatic supersession forwarding to replacements whose mount `role` or `@alias` is in the trusted allowlist while still surfacing untrusted overrides in metadata: `superseded_by_untrusted` lists the untrusted replacements of the card returned, and `bypassed_replacements` (`{"address", "supersedes"}` items) those of every card the redirect passed through. Neither changes `status`: under the caller's policy, the card returned is the answer.

#### Step-by-Step `read(address, follow_supersedes=True)` Resolution Algorithm
1. **Initial Node Selection**:
   * If `address` is namespace-qualified (`@project/api/auth-flow`), select that exact node.
   * If `address` is an unqualified API argument (`api/auth-flow`), select the card at `api/auth-flow.md` from the mount with the highest `precedence`. (If other mounts also contain `api/auth-flow.md` without lineage links, record them in `shadows: ["@project/api/auth-flow"]`).
2. **Transitive Supersession Forwarding (`supersedes`)**:
   * Starting from the selected node `X`, follow active inbound `supersedes` edges (`X <- Y <- Z`, filtered by `follow_supersedes`) to the terminal replacement `Z`.
   * **Intra-Slice & Equal-Precedence Supersession**: Directed `supersedes` edges resolve within the same slice or `@overlay` (`@overlay/api/v2` supersedes `@overlay/api/v1`) by graph topology. Cycles are rejected at `write()` / `validate()` time.
   * **Competing Replacements**: If two active cards `Y1` and `Y2` both supersede `X` without one superseding the other, `read("X")` returns both previews under `competing_replacements` rather than guessing.
   * **Unrebased Extensions on a Superseded Baseline (`E extends B` + `R supersedes B`)**:
     * Extensions bind strictly to their **named target card (`B`)** and are **never silently rebased** onto `B`'s replacement `R` (since an exception written for `B` may be invalid or redundant under `R`).
     * When `read("B")` forwards to `R`, the response attaches `unrebased_extensions: ["@overlay/api/auth-edge-cases (extends @project/api/auth-flow)"]` so the caller knows `B` had an extension that has not been rebased onto `R`.
     * Conversely, if the caller explicitly calls `read("E")` (where `E` extends `B`, and `B` is superseded by `R`), `read("E")` composes `E` with its named baseline `B` and flags `baseline_superseded_by: ["@overlay/api/jwt-ttl"]` so the agent can inspect the original context and decide whether to rebase `E` onto `R` (`write(E, op="replace", extends=["@overlay/api/jwt-ttl"])`) or delete `E`.
     * The notice covers the whole `extends` closure: if `F extends E` and `E extends B`, `read("F")` also flags `baseline_superseded_by: ["@overlay/api/jwt-ttl"]`, and reports `missing_baselines` when a reference on the chain no longer resolves (a deleted baseline). `search()` previews carry the same two notices, so a dependent never looks plainly active on the results page while `read()` would flag it.
3. **Extension Composition (`extends` Closure on Active Baselines)**:
   * **Reading an Extending Card (`E extends B`)**: Whether `E` was reached via `read("@overlay/api/auth")` or via an unqualified `read("api/auth")` that selected `@overlay/api/auth`, `read()` fetches its named baseline `B` (`@project/api/auth`) and returns a **composed response** (`baseline: B` + `extension: E`) so a same-path extension never shadows away its own baseline.
   * **Reading a Base Card (`B`)**: If `B` has active inbound extensions (`E1, E2`), `read(B)` attaches up to `max_extensions` in its `extensions` list (ordered by `precedence` then `mtime_ns`, with `total_extensions` and `next_offset` if truncated).

#### Search Behavior: Match-Through Supersession & Implicit Contradictions
1. **Match-Through Redirection for `supersedes`**:
   * Superseded cards remain in FTS5 as retrieval routes. If `search("token expiration")` matches superseded card `A` (`@project/api/auth-flow`), and `A`'s trusted replacement `B` (`@overlay/api/jwt-ttl`) uses `"JWT TTL"`, `search()` redirects the hit to return `B` with `matched_via_superseded: "@project/api/auth-flow"`. If both `A` and `B` match the query directly, they are deduplicated into `B` using `max(score(A), score(B))` (where `score = -bm25(...) > 0`).
   * **Interaction with `source` Filtering**: When `search(query, source="@project")` matches `A` inside `@project` while its replacement `B` lives in `@overlay`, `search()` returns `A` (honoring the `source` filter) stamped with `status: "superseded_by: @overlay/api/jwt-ttl"`.
2. **Implicit Cross-Slice Contradictions (Co-Hits Without Lineage)**:
   * Co-matching cards without `extends` or `supersedes` links are **never silently filtered**. All matches are returned in `score` order stamped with `(@alias, role, precedence, mtime)`.

### 4.3 Always-Loaded Cards (`load = "always"`)
Some memory is not retrieved but always in effect. A card with `load = "always"` belongs to the **boot set**, which every session receives at start whatever its first query is. In every other respect it is an ordinary card: indexed, searchable, readable, subject to lineage, and baked like any other.

1. **Resolution**: The boot set is each always-loaded card resolved as `read()` resolves it with the default trust policy: a superseded card forwards to its terminal replacement (`redirected_from`), and its `extends` baselines and always-loaded extensions are composed in; any other extension is listed by address, title and summary (`listed_only`), a pointer the session reads when its topic comes up, so a refinement for one project (an exception to a standing rule, a local detail) neither grows every session's context nor becomes standing memory. Cards are ordered by mount `precedence` ascending (base layers first, overlay refinements last); an entry whose every card is already shown (e.g. an always-loaded extension of an always-loaded baseline) is not repeated. Its **footprint** is every card the resolution visited, except the listed extensions.
   * **Project-bound slices**: a slice mount with `projects` contributes its always-loaded cards only to sessions whose working directory (`Workspace(cwd=...)`, else the process's) is one of those directories or below one. Rows that resolve to the same card are judged together, so an overlay card replacing a bound card (an edit not yet baked) is bound like it; a new overlay card is unbound until baked. A bound always-loaded extension of an unbound standing card is listed by summary outside the project. The binding lives in the workspace's `mounts.toml`, not in cards, because directories are machine-local and slices are shared. A session on another machine reaches the workspace through its host (`-w ssh://host/path`: the CLI relays the command over SSH and adds the session's directory as `--cwd`), so the workspace is still opened on one machine only; a Windows directory from such a session is matched in Windows syntax against the Windows paths in `projects`. The footprint (approval gating) still covers every always-loaded card, bound or not.
2. **Delivery**: Python `boot()` returns the set. CLI `mindslice boot` emits the full session startup payload (usage instructions, standing cards, and the empty-workspace hint when applicable); `--cards-only` emits only composed card content, while `--json` independently selects structured output. Approval reminders go to stderr; `manifest()` includes it as `always_loaded` on its first page; `mount()` reports the always-loaded cards the new slice brings. The MCP server appends the rendered set to its `initialize` instructions and remembers what it delivered: when the set changes mid-session (a mount, an approved change), the next tool result carries `always_loaded_update` (`cards` added or changed, `removed` addresses), once. The engine cannot observe a client compacting its context, which drops payloads delivered as messages or tool results; the set is re-supplied afterwards by the client running `mindslice boot` from a post-compaction hook, or by the model calling `manifest()` again, which the server instructions ask it to do. Nor can it observe whether a client hands the `initialize` instructions to the model at all (clients keep them in a file, or cut them at a length), so no delivery relies on them alone: setup always adds a standing rule to the client's always-on instructions that has the model call `manifest()` when the payload is not in its context, and `manifest()` over MCP returns the usage text with the set. What the server can observe it records in `.cache/mcp-clients.json` (client name, time, first tool call, tools used) for `doctor`.
3. **Approval-Gated Writes**: Because the boot set shapes every session, `write(stage=None)` (the default) stages a change for the user's approval when the card is or would become always-loaded, belongs to the footprint, or supersedes a footprint card (a card that only extends one is listed under it, not composed in, so it is written directly). The staged entry and the result carry `requires_approval` (the reason); `diff()` shows it, and `boot()` / `manifest()` list `awaiting_approval`. `apply()` is the approval. Writes outside the boot context keep going straight to `overlay/`. `stage=True` / `stage=False` force either path at the Python API and CLI, where the caller is the approver; over MCP an agent's `stage=false` is ignored, and `apply()` is not an agent tool.

---

## 5. External Interface (9 Orthogonal Primitives)
MindSlice exposes **9 orthogonal primitives** across three groups. All 9 are available via Python and CLI; **Group A** forms the **4-tool MCP Server** exposed to runtime agents.

### Group A: Online Read/Write (Exposed to Agents / MCP)
1. **`manifest(limit=20, offset=0, max_folders_per_mount=10, include_overview=False, include_always=True)`**:
   * Acquires `LOCK_SH` (replaying any interrupted journal and syncing `(mtime_ns, size)` changes under `LOCK_EX` if needed) and returns the paginated mount table, `role` tags, card counts, 160-char descriptions, and bounded top-level folder lists, plus (first page only) the always-loaded cards (`always_loaded`, Section 4.3; also available alone as `boot()`). The MCP server puts its usage text in front as `instructions`, so that one `manifest` call is the whole startup payload for a client that kept the `initialize` instructions from the model.
2. **`search(query, source=None, tags=None, k=10, offset=0, max_neighbors=3, follow_supersedes=True)`**:
   * Runs an FTS5 query and returns up to `k` Card Previews (`address`, `role`, `precedence`, `coverage`, `score`, `title`, `tags`, 240-char `summary`, up to `max_neighbors` 1-hop `[[wikilinks]]`, `matched_via_superseded` / `superseded_by` status, `bypassed_replacements` for redirected hits, and the same `baseline_superseded_by` / `missing_baselines` notices as `read()`), plus `total_matches`, `truncated`, `next_offset` and `unmatched_terms`.
3. **`read(address, follow_supersedes=True, max_backlinks=10, backlinks_offset=0, max_extensions=5, extensions_offset=0)`**:
   * Resolves `address` via Section 4.2, returns the full card (plus composed baseline/extensions, `sha256` revision token, outbound `[[wikilinks]]`, paginated `backlinks`, and any `unrebased_extensions` / `bypassed_replacements` / `baseline_superseded_by` / `missing_baselines` notices), and updates ephemeral `read_count` / `last_read_at` in `.cache/index.sqlite`.
   * A list of addresses is read under one lock and returns `{"cards": [...], "total": n}`: each card in the order asked, or, for an address that cannot be read, `requested` with the error's fields in its place.
4. **`write(id, op="create" | "replace" | "patch" | "append" | "delete", content=None, summary=None, title=None, tags=None, aliases=None, extends=None, supersedes=None, stage=None, if_match=None, load=None, reason=None, edits=None, also=None)`**:
   * `reason` explains the change; optional for compatibility, nonempty when supplied. Agents are instructed to provide it. The engine owns `.history/changes.jsonl`; callers never write the log or choose its IDs/timestamps. Effective writes record `proposed` (staging) or `applied` (direct), including change ID, operation, reason and before/after hashes. No-op retries add nothing. Apply/discard link back to proposal IDs; bake records included IDs, hashes, alias, version and absolute output paths. Reasons survive staging cleanup, bake and index rebuild, appear in `status`/`diff`, and never enter card metadata, search or slice exports. External edits break reason ancestry when hashes no longer match. This JSONL metadata history is not a content rollback store or a SQLite database.
   * `load="always"` / `"as-needed"` sets or clears the card's `load` field. `stage=None` stages changes to the always-loaded context for approval and writes everything else to `overlay/` (Section 4.3).
   * Acquires `LOCK_EX` on `.cache/workspace.lock`, validates that no lineage cycle is introduced, verifies TOML frontmatter round-trip parsing, and mutates `<id>.md` in `overlay/` (or in `staging/` when `stage=True`):
     * **`op="create"`**: Creates a new card. Fails with `AlreadyExistsError` if the target already exists with different content; succeeds idempotently if byte-identical.
     * **`op="replace"`**: Replaces frontmatter, summary, and/or body. Accepts `if_match="<sha256>"` to reject updates if the target card changed since it was read.
     * **`op="patch"`**: A `replace` whose summary and body come from `edits` instead of `content`: a list of `{"old", "new"}` applied in order to the text after the frontmatter. Each `old` must occur exactly once when its turn comes; otherwise the write fails with `PreconditionFailedError` (`edit`, `occurrences`) and nothing changes. The text no edit names stays byte for byte, so a statement cannot be lost by leaving it out, which `replace` allows. Fields (`title`, `tags`, ...) behave as in `replace`.
     * **Copy-on-write for mounted cards**: `replace` / `patch` / `append` of a path that has no card in `overlay/` or `staging/` but one in a mounted slice (the card `read(path)` selects; after a bake, the card's only home) edit a copy instead of failing with `NotFoundError`: the mounted text with its slice-relative references qualified, the operation applied, and the original's address added to `supersedes`. The copy goes to `overlay/` (or `staging/`); the slice is not touched; the result carries `forked_from`. `if_match` is compared with the original's `sha256`. An operation that changes nothing writes no copy. Superseding, not shadowing, is deliberate: two same-path cards without lineage are both returned by `search()` (Section 6, case 1), while a superseded card forwards its hits and exact-address reads. `bake` writes a card that supersedes the slice card at its own path over that card.
     * **`op="append"`**: Appends bullet statement(s) (`- ...`) to an existing card (initializing `staging/<id>.md` from `overlay/<id>.md` first when `stage=True` and not yet staged), deduplicating identical bullet lines for idempotent retries.
     * **`op="delete"`**: Deletes `overlay/<id>.md` (or writes a deletion tombstone to `staging/.manifest.json` when `stage=True`).
   * **`also`: several writes, one transaction**: `also` lists further writes (objects of the same arguments, without `stage` and `also`) run in order after the call's own under the same `LOCK_EX`. Each behaves exactly like a separate `write()` and sees the ones before it, including which of them is staged for approval. All are saved or none: the previous content of every file a member changes is first saved in `.history/.batch.json`; a failing member (or a crash, on the next open) puts the files back and records no event, and the error names the member (`failed_write`). A clean end turns the batch into one ordinary pending journal. Results come back under `also`; a member without a `reason` takes the call's. The members' impact reports are read from the state the whole batch leaves, so a reference a later member repaired is not listed.
   * **Inbound Impact Report**: When the write supersedes cards (the resolved `supersedes` targets of the card as written) or deletes one, the response lists, still under `LOCK_EX`, the cards that point at what it retired: `affected_backlinks` (`{"address", "links_to"}`, resolved `[[wikilinks]]`) and `affected_extensions` (`{"address", "extends"}`), ordered by precedence then address, capped at 25 each with `total_affected_backlinks` / `total_affected_extensions`, items outside `@overlay` marked `read_only`. A delete is read before the file goes (and from dangling references on a retry); a supersede from the state the write leaves (prospective staging state for `stage=True`), so a retry reports the same. Pure mechanism: the engine edits none of them; updating or rebasing them is the caller's policy.

### Group B: Slice Management, Linting & Packaging
5. **`mount(path, alias, precedence, role="baseline", retire_overlay=True)` / `unmount(alias)`**:
   * CLI alias arguments accept names with or without `@`, normalizing to `@alias`. Unmount removes the registration and index entries while retaining the directory. `status()` / CLI `status` lists all mounts, pending review (including conflicts), unbaked overlay changes by slice, and unassigned cards. `clean` means no pending review and no dirty slice; unassigned cards are saved memory, not unfinished work. Dirty means overlay extends/supersedes/shadows; it does not track external edits to mounted files. CLI `status --json` returns structured data.
   * Acquires `LOCK_EX`, updates `mounts.toml`, and incrementally syncs `.cache/index.sqlite`. Without an `alias` argument or `slice.toml` alias, the directory name becomes one (`My Notes` -> `@My-Notes`).
   * **Retiring Imported Overlay Copies**: An `@overlay` card at the same path as a card of the new slice is removed when the export reference transform of it equals the slice's card (it was exported unchanged), so the higher-precedence copy neither shadows the slice nor duplicates its `supersedes` edges into competing replacements. References to retired cards from overlay cards that stay are rewritten to the slice's qualified address (`[[db/pool]]` -> `[[@db/db/pool]]`). Copies edited since the export, with a staged change, or referenced by a staged card are kept (`shadowing_overlay_cards`); references from read-only mounts are reported (`broken_references`). `retire_overlay=False` keeps every copy.
6. **`validate(slice_path=None, rebuild_index=False)`**:
   * When `rebuild_index=True`, acquires `LOCK_EX` and rebuilds `.cache/index.sqlite` from scratch using full `sha256` verification. Lints `+++` TOML frontmatter, summary presence, card length (>50 lines warning), broken `[[wikilinks]]`, and circular `extends`/`supersedes` chains.
7. **`bake(alias=None, output_path=None, prefix=None, tags=None, include_deps=False, dry_run=False, plan=None)`**:
   * **Workspace review (omitted alias)**: `plan_bake(assignments=None, resume=True)` accounts for every applied overlay card, proposes uniquely related existing slices, and leaves ambiguous/unrelated cards for assignment. CLI `bake` groups unresolved cards for existing/new destination selection, inspection, splitting or deferral, then asks for one final confirmation. New destinations are explicit card selections and require no prefix. Pending edits default to deferred, and staging is never auto-applied.
   * **Saved review and automation**: `.bake-plan.json` retains choices for unchanged cards; `--fresh` ignores them. `--dry-run --json` returns the complete plan without saving/publishing. `--assign`/`--defer` support exact IDs, folder prefixes or `*`; noninteractive execution requires `--yes` and a fully resolved plan. `--plan` consumes a reviewed JSON plan bound to workspace, content hashes and output paths. No locks are held during user input.
   * **Batch transaction**: validate projected references/lineage and dependencies, prepare all output trees, then switch the mount table and retire/rebase overlay content in one recoverable history transaction. Old directories remain untouched. Staged/read-only references retain required overlay copies, reported alongside deferred cards. Return a `baked` list with each alias, version, absolute path, previous path and history event ID. Batch output paths use default workspace versioned directories; named bake retains custom output/archive options.
   * The following rules describe a **named target alias**:
   * Creates or updates a slice and mounts it under `alias`. A new alias requires an explicit `prefix`
     selecting overlay paths; `prefix=""` selects all paths. `tags` adds a filter. For an existing alias,
     omitting both filters selects cards that extend, supersede or share a path with the slice's cards.
   * New slices contain the selected overlay cards. Updates copy the mounted folder (`.git` excluded)
     and add those cards. `output_path` chooses the new directory; the default is
     `<workspace>/slices/<name>.slice`, using `-2`, `-3`, etc. to avoid existing paths. The completed
     directory takes over the mount atomically; the previous directory is preserved and unmounted.
     Existing aliases keep their precedence and role; new ones use `50` and `baseline`.
   * `drop` names cards of the mounted version to leave out of the new one, the only way to remove a
     card from a slice (slices stay read-only at runtime, so there are no tombstones). Cards of the new
     version that supersede a dropped card lose that entry; an `extends` edge to it, or a `supersedes`
     edge from outside the new version, raises `BakeConflictError`; links to it are reported as
     `dangling_links`.
   * Every reference is resolved against `@overlay` first. Included overlay targets become
     slice-relative. On updates, targets in the old slice also become slice-relative. Other mounts
     stay qualified and join `slice.toml` dependencies. References to excluded overlay cards raise
     `UnresolvedExportDependencyError`; `include_deps=True` pulls in transitive dependencies.
   * A same-path supersession or shadow replaces the old file, dropping the resulting self-reference.
     A same-path extension requires consolidation first (`BakeConflictError`); selected cards with
     staged changes are also refused before writing. Overlay copies are retired and references from
     remaining cards rebased, retaining copies needed by staged cards and reporting read-only references.
   * New slices start at `0.1.0`; updates bump semver patch versions. Manifest name, description and
     version can be overridden. `dry_run` only reports the plan. A `.zip`, `.tar.gz` or `.tgz` output
     additionally exports a deterministic archive; a directory under the workspace's `slices/` is
     mounted. Results distinguish the requested `output` from the mounted `path`.
   * This is a curation operation for the owner (CLI/Python), not an MCP tool. The separate `pack`
     command and Python method are removed.

### Group C: Transactional Sandbox Operations (`staging/`)
8. **`diff(scope="staging" | "overlay")`**:
   * CLI `diff` renders the unified patch by default, with change reasons and conflicts on stderr; `diff --json` retains the structured report, including `change_ids` and `changes`. There is no `--patch` flag.
   * Acquires `LOCK_SH` and returns a structured summary and unified diff of pending changes in `staging/` (checking `staging/.manifest.json` `base_sha256` preconditions against current `overlay/` files) or active overrides in `overlay/`.
9. **`apply()` / `discard()`**:
   * **`apply()`**: Acquires `LOCK_EX` on `.cache/workspace.lock`:
     1. **Precondition & Graph Verification**: Verifies every entry in `staging/.manifest.json` against `overlay/` (`current_sha256 == base_sha256`, or file must be absent when `base_sha256 is null`) and checks the combined graph for cycles. Aborts cleanly with a conflict report before touching `overlay/` if any check fails.
     2. **Ordered Journaled Promotion**:
        a. Writes and `fsync`s `staging/.apply_journal.json`.
        b. Moves staged `.md` files into `overlay/` and unlinks tombstoned `overlay/` files (tolerating already-moved or already-unlinked files during crash replay), then appends/fsyncs each successful action's journaled history events, deduplicating by event ID. During replay, an action whose unrecorded `overlay/` target changed since it was journaled is skipped, never forced: its staged file or tombstone stays in `staging/`.
        c. Synchronizes `.cache/index.sqlite` in a single SQLite transaction.
        d. Removes `staging/.manifest.json` (and any empty `staging/` subdirectories), keeping only the entries of skipped actions with their original `base_sha256`, so `diff()` reports the conflict against the version the change was based on.
        e. **Removes `staging/.apply_journal.json` strictly last.**
        Because `.apply_journal.json` is removed only after `.manifest.json` and SQLite are finalized, any crash prior to step (e) leaves the recovery marker intact for the next reader or writer to finish idempotently under `LOCK_EX`.
   * **`discard()`**: Acquires `LOCK_EX` and clears `staging/` and `staging/.manifest.json`, retaining proposal reasons in history and appending linked `discarded` events.
   * Direct writes, staging edits, discard and bake's mount/overlay updates use `.history/.pending.json` to durably record intended file mutations and events before execution. Recovery checks hashes, replays file actions, deduplicates appended events and removes the journal last. Changed files or missing/changed baked output stop recovery with `history_error` and preserve both files and journal. A multi-write batch (`write(..., also=[...])`) changes files as its members run, so it keeps their previous contents in `.history/.batch.json` until it is decided: recovery of a batch that never completed restores them (refusing, like the journal, at a file changed since) and records nothing, and a completed batch is written as one `.pending.json` before `.batch.json` is removed. Only a torn final JSONL line is repaired; malformed complete records fail closed. History survives cache deletion and is backed up with workspace data.

---

## 6. Worked Examples (Deterministic Behavior Matrix)
Assuming `@overlay` (`precedence=100, role="runtime"`) and `@project` (`precedence=50, role="curated"`):

| Scenario | State on Disk | `search()` Behavior | `read()` / `apply()` Behavior |
| :--- | :--- | :--- | :--- |
| **1. Unqualified Path Collision (No Lineage)** | `@project/api/auth` and `@overlay/api/auth` both exist; neither declares `extends` or `supersedes`. | `search("auth")` returns **both** cards ranked by `score = -bm25(...)`, tagged with `(@project, role="curated")` and `(@overlay, role="runtime")`. | `read("api/auth")` selects `@overlay/api/auth` (`precedence=100`) and lists `shadows: ["@project/api/auth"]`. Both remain addressable via `@alias/api/auth`. |
| **2. Same-Path Extension (`extends`)** | `@overlay/api/auth` declares `extends = ["@project/api/auth"]`. | `search("auth")` returns both cards with their `extends` link metadata. | Both `read("api/auth")` and `read("@project/api/auth")` return the **composed view**: `@project/api/auth` baseline + `@overlay/api/auth` delta statements. |
| **3. Supersession with Terminology Shift** | `@project/api/auth` has `"token expiration"`. `@overlay/api/jwt` has `supersedes = ["@project/api/auth"]` and `"JWT TTL"`. | `search("token expiration")` matches `@project/api/auth` and **redirects** to `@overlay/api/jwt` with `matched_via_superseded: "@project/api/auth"`. | `read("api/auth")` or `read("@project/api/auth")` returns `@overlay/api/jwt` (`redirected_from: "@project/api/auth"`). Passing `follow_supersedes=["curated"]` or `False` returns `@project/api/auth` with `superseded_by_untrusted`. |
| **4. Source-Scoped Search on Superseded Card** | Same as #3, but caller runs `search("token expiration", source="@project")`. | Returns `@project/api/auth` (honoring `source="@project"`) stamped with `status: "superseded_by: @overlay/api/jwt"`. | `read("@project/api/auth", follow_supersedes=False)` returns the `@project` card with the `superseded_by` header. |
| **5. Intra-Overlay Replacement Chain** | `@overlay/api/v2` supersedes `@overlay/api/v1`, which supersedes `@project/api/auth`. | `search()` redirects matches on `auth` or `v1` to the terminal leaf `@overlay/api/v2` using `max(score)`. | `read("@project/api/auth")` and `read("@overlay/api/v1")` transitively resolve to `@overlay/api/v2`. |
| **6. Replaced Baseline with Unrebased Extension (`E extends B`, `R supersedes B`)** | `E` (`@overlay/api/auth-edge`) has `extends = ["@project/api/auth"]`. Later, `R` (`@overlay/api/jwt`) has `supersedes = ["@project/api/auth"]`. | `search()` redirects hits on `B` to `R`; `E` remains searchable with `baseline_superseded_by: ["@overlay/api/jwt"]`. | `read("@project/api/auth")` returns `R` + `unrebased_extensions: ["@overlay/api/auth-edge"]` (**never silently applying `E` to `R`**). `read("@overlay/api/auth-edge")` composes `E` with its named target `B` and flags `baseline_superseded_by: ["@overlay/api/jwt"]`. |
| **7. Staged Op Transition (`append -> IDE edit -> delete`)** | `overlay/api/a.md` (`hash=h1`) is staged via `write("api/a", op="append", stage=True)` (recording `base_sha256=h1`), then edited in IDE (`hash=h2`), then deleted via `write("api/a", op="delete", stage=True)`. | Live `search()` is unaffected by `staging/`; lazy `(mtime_ns, size)` check immediately indexes `h2` for `overlay/api/a.md`. | The staged `delete` transitions `a.md` to a tombstone while **retaining `base_sha256=h1`**. `apply()` detects `h1 != h2` and aborts under `LOCK_EX` without deleting `overlay/api/a.md`. |
| **8. Staged Create (`base_sha256=null`) vs. External Creation** | `write("api/new", op="create", stage=True)` stages a new card (`base_sha256=null`, "must remain absent"). Before `apply()`, `overlay/api/new.md` is created externally (`hash=h2`). | Live `search()` indexes the externally created `overlay/api/new.md` (`h2`) on the next query. | `diff("staging")` flags an existence conflict (`expected absent, found h2`). `apply()` aborts without overwriting `overlay/api/new.md`. |
| **9. Filtered `bake()` with Excluded Relative Reference** | `overlay/team/profile.md` contains `extends = ["shared/prefs"]` (or `[[shared/prefs]]`). Caller runs `bake("@team", "team.slice", prefix="team/")`. | N/A (packaging operation). | `bake()` resolves `"shared/prefs"` against `@overlay` to `("@overlay", "shared/prefs")`, sees it is excluded by `prefix="team/"`, and **rejects the export** with `UnresolvedExportDependencyError` (unless `include_deps=True`, which pulls `shared/prefs.md` into `team.slice`). |
| **10. `bake` -> `validate` -> `read` (Slice-Relative Scope)** | `@overlay/db/pool` extends `@overlay/db/conn`. `bake("@db", "db.slice", prefix="db/")` creates and mounts the slice; a new overlay `db/conn` is written later. | Bake writes slice-relative `db/conn` in `db.slice/db/pool.md`, retires the overlay copies, and validates the output. | `read("@db/db/pool")` resolves `extends = ["db/conn"]` strictly inside `@db`, never binding to the later overlay card despite its higher precedence. |
| **11. Crash During `apply()` Before Journal Removal** | Process crashes during `apply()` after moving files and removing `staging/.manifest.json`, but before removing `staging/.apply_journal.json`. | Next `search()` sees `.apply_journal.json` while acquiring `LOCK_SH`, upgrades to `LOCK_EX`, idempotently finishes index sync, removes `.apply_journal.json` last, and serves the search. | Next `read()` or `write()` performs the exact same journal recovery under `LOCK_EX` before executing, ensuring no reader or writer sees partial state or stale staging files. |

---

## 7. End-to-End Slice Lifecycle
This repository ships `mindslice-setup` for onboarding, `slice-builder` as the integration skill for
optional [MindSlice-forge](https://github.com/pancerZH/MindSlice-forge), and `slice-maintainer` for
existing-memory maintenance. The engine has no Forge dependency or LLM calls.

1. **Cold Start**:
   * Initialize an empty workspace and learn through conversation, connect an existing workspace,
     or mount Markdown notes and `.slice` directories directly. These paths need only MindSlice.
   * To distill documents, `slice-builder` establishes scope, conversion instructions and the
     destination, then runs Forge. Forge owns planning, chunking, recorded lookups, agent sessions,
     validation, repairs and checkpoints; semantic extraction remains the model's work.
   * Forge creates a new workspace and mounts its generated slices. Do not initialize that path
     beforehand. To add knowledge to an existing workspace, build separately, then integrate the
     individual slices and dependencies. Keep mounted baselines stable across subsequent rebuilds.
   * Source and slice boundaries are independent. Forge's sibling work directory contains source
     mappings and progress outside memory. Check representative facts and retrieval separately from
     structural validation; full input processing does not establish lossless extraction.
2. **Organic Daily Refining (Runtime Growth in `overlay/` & `staging/`)**:
   * During everyday tasks, base slices remain read-only while the agent navigates memory progressively via `manifest() -> search() -> read()`.
   * New insights, debugging lessons, and user corrections are recorded via `write(op="create" | "replace" | "append" | "delete")` into `overlay/` (or isolated in `staging/` for review via `diff()` and `apply()`).
3. **Consolidate, Scrub & Share (Distill via `slice-maintainer` + `bake`)**:
   * When `overlay/` accumulates valuable domain knowledge, the user or agent runs a consolidation pass using `diff("overlay")`, the `slice-maintainer` skill, and `bake()`:
     * **Semantic Consolidation (via Agent Skill)**: Where `overlay/` contains `extends`, `supersedes`, or unrebased extensions, the `slice-maintainer` agent reads the cards and rewrites them into clean, self-contained cards—keeping semantic synthesis in the policy/skill layer rather than inside the storage engine.
     * **Scrub & Package**: Strip machine-specific paths, secrets, and ephemeral session noise, export with `bake("@topic", output_path, prefix="topic/")`, verify with `validate()`, and publish the `.slice/` directory as a Git repository or `.tar.gz`/`.zip` archive. Baking automatically mounts the slice and retires its overlay copies (Section 5, `bake()`).
