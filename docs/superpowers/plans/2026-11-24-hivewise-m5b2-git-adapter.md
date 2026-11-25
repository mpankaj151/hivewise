# Hivewise M5b-2 Git Adapter Implementation Plan (part M5b-2a: the git store on one machine, with the M5b-2 split)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A knowledge base can live in git: `[store] adapter = "git"` opens a store whose working tree is M5b-1's file layout, one repository per scope, that passes the store contract, the scope-leak contract and the erasure suite, commits every batch all-or-nothing, and rewrites and prunes history whenever a batch removes something. Remotes (push, rebase-and-retry, the stale-clone refusal) are the second part.

**Architecture:** M5b-2 is split in two; this file plans the first part in full and scopes the second ("The split", "Later part (scoped, not planned)").
- **Adapter.** A new workspace member, `adapters/git` (`hivewise_git`). `GitStore` keeps the memory store's logic: it holds a `MemoryStore`, loads it from the working tree at open, and after each batch writes the files whose rendering changed and commits them.
- **Repositories.** The store's root directory is a git repository that holds `records/`. Each scope's directory, `scopes/<kind>/<name>/`, is its own repository nested inside it. A `local/` directory beside them, never committed, holds the KB secret, the lock, the journal, a generation counter and the vector index.
- **Transactions.** A batch stages one commit in every repository whose files it changes (`git fast-import` to a staging ref), journals the set, then moves each branch (`git update-ref --stdin`, compare-and-swap). An interrupted batch is rolled back or forward at the next open.
- **Core.** `layout.py` gains layout 2 (audit rows one file per batch, merge order and erased ids one file per entry, `records/meta.json`), still reading layout 1. `MemoryStore` gains `load_state`.

**Tech Stack:** Python 3.12 (uv-managed), the uv workspace, pydantic 2, `rfc8785`, typer, pytest, ruff, mypy, as M5b-1 leaves them. **No new Python dependency:** git is reached through the `git` executable by `subprocess` with an argument list, and the vector index is a stdlib `sqlite3` file. `uv.lock` changes only by the new workspace member.

What this plan names was verified on 2026-11-24:
- verified 2026-11-24, from the tree at e0dc526, read from the code: every signature in the Interfaces blocks; that `Store` is the protocol of `core/hivewise_core/store.py` with `snapshot`, `list_items` and `restore`; that `MemoryStore.batch` deep-copies every state attribute and that its `restore` refuses a call inside a batch; that `layout.tree_files` and `snapshot_from` are path-driven and that `Manifest.layout` is `Literal[1]`; that `StoreConfig.adapter` is `Literal["sqlite", "postgres"]`; that `ServerContext.open` refuses only `adapter == "sqlite"` and otherwise calls `open_pg_store`, so a `git` adapter would reach Postgres; that `Solo.on_team_store` is `adapter == "postgres"`; that `ERASURE_SURFACES` is read by tests only through the dict itself.
- verified 2026-11-24, `git-scm.com/docs/git-fast-import` (page fetched; last updated in 2.56.1): the `commit` command takes `mark`, `committer`, `data`, an optional `from` and `M`/`D` lines; "If author is omitted then fast-import will automatically use the committer's information"; "Omitting the from command in the first commit of a new branch will cause fast-import to create that commit with no ancestor"; a path that "does not start with a double quote" is "parsed as literal bytes" and must be quoted only if it "contains LF or starts with double quote"; the raw date format is `<time> SP <offutc>`; `--export-marks` writes "`:markid SHA-1`" lines; `--done` fails a stream with no `done`; on invalid input it will "create a crash report in the top level of the Git repository", holding "the most recent commands" with "raw file data and commit messages ... excluded".
- verified 2026-11-24, `git-scm.com/docs/git-update-ref` (page fetched; last updated in 2.53.0): three arguments store the new value "after verifying that the current value of the `<ref>` matches `<old-oid>`"; 40 "0" or an empty string requires that the ref does not exist; with `--stdin`, `start`, `update`, `delete`, `prepare` and `commit`, and "If all `<ref>`s can be locked with matching `<old-oid>`s simultaneously, all modifications are performed. Otherwise, no modifications are performed"; `prepare` "will create lock files for all queued reference updates".
- verified 2026-11-24, `git-scm.com/docs/git-commit-tree` (page fetched; last updated in 2.55.0): "Each `-p` indicates the id of a parent commit object"; "Initial (root) commits have no parents"; `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE` take `<unix-timestamp> <time-zone-offset>`, and "It is safer to prepend the `<unix-timestamp>` with `@`".
- verified 2026-11-24, `git-scm.com/docs/git-reflog` (page fetched; last updated in 2.51.1): "`--expire=all` prunes entries regardless of their age", and likewise `--expire-unreachable=all`; the page names `all` and `never`, not `now`.
- verified 2026-11-24, `git-scm.com/docs/git-gc` (page fetched; last updated in 2.52.0): "`--prune=now` prunes loose objects regardless of their age and increases the risk of corruption if another process is writing to the repository concurrently"; gc keeps "objects referenced by the index, remote-tracking branches, reflogs ... and anything else in the refs/* namespace"; the page does not mention `ORIG_HEAD` or `FETCH_HEAD`.
- verified 2026-11-24, `git-scm.com/docs/git-cat-file` (page fetched; last updated in 2.56.0): `--batch-all-objects` works "on all objects in the repository and any alternate object stores (not just reachable objects)".
- verified 2026-11-24, `git-scm.com/docs/git` (page fetched; last updated in 2.56.0): with `GIT_CONFIG_GLOBAL` set "neither `$HOME/.gitconfig` nor `$XDG_CONFIG_HOME/git/config` will be read", with `GIT_CONFIG_SYSTEM` set the system file "will not be read", and both "Can be set to `/dev/null`"; `GIT_TERMINAL_PROMPT` false means git "will not prompt on the terminal"; `--git-dir` sets `GIT_DIR`; `-c <name>=<value>` "will override values from configuration files".
- verified 2026-11-24, `git-scm.com/docs/git-config` (page fetched; last updated in 2.56.1): "You can also disable all hooks entirely by setting `core.hooksPath` to `/dev/null`"; `core.logAllRefUpdates` "is true by default in a repository that has a working directory associated with it"; with `protocol.allow` unset, `file` has the policy `user`, and `never` means the "protocol is never able to be used"; `safe.bareRepository` "`explicit` ... will be the default in Git 3.0" (for M5b-2b). Also: `repack.updateServerInfo` "If set to false, git-repack will not run git-update-server-info. Defaults to true"; `gc.writeCommitGraph` "If true, then gc will rewrite the commit-graph file ... Default is true"; `gc.cruftPacks` "Store unreachable objects in a cruft pack ... The default is `true`"; `gc.recentObjectsHook` output is treated as object IDs "kept regardless of their true age", so a repository's own `config` can pin objects; `repack.writeBitmaps` "Defaults to true on bare repos, false otherwise".
- verified 2026-11-24, `git-scm.com/docs/git-update-server-info` (last updated in 2.43.0): it writes `objects/info/packs` and `info/refs`. `git-scm.com/docs/gitrepository-layout` (last updated in 2.49.0): `commondir` "If this file exists, $GIT_COMMON_DIR ... will be set to the path specified in this file"; `objects/info/alternates` "records paths to alternate object stores that this object store borrows objects from".
- verified 2026-11-24, `git-scm.com/docs/git-init` (page fetched; last updated in 2.54.0): `--initial-branch`; the default branch name "will change to `main` when Git 3.0 is released"; `--object-format`, "`sha1` is the default".
- verified 2026-11-24, for M5b-2b: `git-scm.com/docs/git-push` (last updated in 2.55.0): `--force-with-lease=<refname>:<expect>` protects the ref "by requiring its current value to be the same as the specified value", an empty `<expect>` means the ref "must not already exist", and every other form is "still experimental"; `--atomic`: "Either all refs are updated, or on error, no refs are updated"; `--porcelain` prints `!` "for a ref that was rejected or failed to push". `git-scm.com/docs/git-merge-base` (last updated in 2.43.0): `--is-ancestor` exits 0, 1, or "a non-zero status that is not 1" for an error; the page still does not say what two unrelated commits give. `git-scm.com/docs/git-merge-tree` (last updated in 2.52.0): `--write-tree --merge-base=<tree-ish>`, exit 0 clean, 1 conflicted, and it "does not read from or write to either the working tree or index".
- verified 2026-11-24, `github.com/actions/runner-images` (pages fetched): the README's table gives `ubuntu-latest` to the Ubuntu 26.04 image; `Ubuntu2604-Readme.md` (image 20261116.202.1) and `Ubuntu2404-Readme.md` (image 20261116.376.1) both list Git 2.56.1. This machine has `git version 2.54.0 (Apple Git-157)`, the only git on its `PATH`.
- verified 2026-11-24, measured in the scratchpad on this machine's git 2.54.0, in throwaway repositories (`probe.py`, `probe2.py`, `probe4.py`; nothing in the repo was touched):
  - One git process costs about 17.5 ms here. A batch through the index (`add -A`, `write-tree`, `commit-tree`, `update-ref`) costs 98.7 ms a repository; through `fast-import` and one `update-ref --stdin` it costs 51.2 ms. fast-import with the staging ref leaves no index, and with `core.logAllRefUpdates=false` no reflog.
  - `update-ref` with a wrong old value exits 128 and moves nothing; a `--stdin` transaction with one wrong old value moves neither ref.
  - After a root commit of the same tree, `reflog expire --expire=all --expire-unreachable=all --all` and `gc --prune=now`, no object `cat-file --batch-all-objects --batch` prints holds the removed file's text, loose or packed (73 ms for the gc). **A planted `ORIG_HEAD` and `FETCH_HEAD` naming the old history pin nothing. A stale index entry does pin the blob.**
  - `merge-base --is-ancestor` exits 1 for two commits with unrelated roots, both ways, and 128 for a missing object (for M5b-2b).
  - A bad fast-import stream exits 128 and writes `.git/fast_import_crash_<pid>`, **which quotes the stream's command lines**.
  - With `--git-dir=<dir>/.git` given, `init`, `fast-import`, `update-ref`, `gc` and `ls-tree` work with no working-tree discovery; a directory whose `.git` is gone fails with 128, where discovery from the same directory finds the enclosing repository.
  - A git error's stderr can quote a path or a ref.
- verified 2026-11-24, measured in the scratchpad on this machine's git 2.54.0 with `GIT_OPTIONS` and `init --template= --ref-format=files` (`r17fix/probe_unpack.py`, `probe_pack_growth.py`, `probe_sync_cost.py`): without `fastimport.unpackLimit=0`, a 1-file first batch (4 objects) leaves 4 loose objects in 4 `objects/??/` directories and a 50-file one 53 in 50, and 400 two-file batches fill all 256; with it, each leaves none and one `pack-<id>.pack` and `.idx` (no `.rev`), and a delete-only batch is a pack too. The rewrite's `commit-tree` writes one loose object (the commit; its tree is packed); `gc --prune=now` packs it into one `.pack`/`.idx`/`.rev` and removes the fan-out directory (96 ms), `count-objects -v` gives `count: 0`, `objects/info` stays empty, `fsck --strict` is clean. 400 packs from 400 batches leave a batch at 124 ms against 112 ms for the first ten (loose: 147 against 127) and `ls-tree -r` at 26 ms. `_sync_git` after a batch, walking every directory of a loose store: 178 to 264 `F_FULLFSYNC` calls, 22 to 128 ms; the bounded set over packs: 7 calls, 14 to 17 ms.
- verified 2026-11-25, measured in the scratchpad on git 2.54.0 with `GIT_OPTIONS`, fresh `init --template= --ref-format=files` repositories and batches as step 2 sends them (`r18/probe_packs.py`, `r18fix/probe_repack.py`): with no compaction a batch's `fast-import` costs about 70 µs more for each pack in its repository (median 41.6 ms at 1 pack, 51.6 ms at 100, 106.9 ms at 1,000, 389.2 ms at 5,000; `ls-tree -r` 20.5, 25.6, 42.5 and 158.4 ms), and a 2-file batch's pack, `.idx` included, takes about 2.9 KB. `repack -a -d -q` in a non-bare repository writes only `pack-<id>.pack`, `.idx` and `.rev` (no `.bitmap`, `.mtimes`, `multi-pack-index` or `objects/info` entry; `repack.writeBitmaps` and `core.multiPackIndex` unset; the positive controls `repack.writeBitmaps=true` and `--write-midx` do write a `.bitmap` and a `multi-pack-index`), leaves one pack, `count-objects -v` `count: 0` and `fsck --strict` clean: 70 ms over 51 two-file packs, 243 ms over 51 packs holding 3,060 files (9.1 MB). A repack killed by SIGKILL at fifteen points of its run leaves only extra whole packs, `tmp_pack_*`, `tmp_idx_*` and `tmp_rev_*` files, a `.tmp-<pid>-pack-<id>.pack`, or old `.pack`/`.rev` files whose `.idx` it had unlinked: every entry within the allowlist, `fsck --strict` clean and the branch's tree intact each time.
- verified 2026-11-24, measured read-only against the tree (`python -B`, the venv's interpreter, nothing written; `probe3.py`): at 10,000 items `tree_files` takes 0.58 s, `snapshot_from` 1.34 s and an empty `MemoryStore.batch()` (its deep copy) 0.69 s; at 1,000 items 57 ms, 114 ms and 68 ms.
- verified 2026-11-24, measured in the scratchpad (`sidecar_probe.py`, `wrap_probe.py`): stdlib SQLite 3.50.4 keeps a deleted row's bytes in the file unless `PRAGMA secure_delete = ON`, and with it they are gone; `array("d")` round-trips a float exactly; `fcntl.flock` on two descriptors of one file excludes them within one process, and two shared locks coexist; a `ParamSpec` wrapper assigned as a class attribute (`f = _write(Inner.f)`) satisfies a `Protocol` under `mypy --strict` 2.4.0.

**Could not be verified, each decided fail closed:**
- The git version in which each feature this plan uses arrived. So the floor is the lowest git a test runs on, 2.54 (decision 10), not a number read from release notes.
- What CI's git is at build time: the image pages are the evidence. Task 1 prints `git --version` in CI and its test fails there if the runner's git is below the floor.
- How long one contract suite takes on the git store: no store exists to run it on. From 51 ms a repository-batch the three suites and the matrix should add a few minutes to the gate on this machine and far less on Linux. Task 7 measures it and the record states it. The 51 ms was measured before rounds 9 and 12 added the syncs (`F_FULLFSYNC` is about 4 ms a call here); Task 4 re-measures it and writes the measured value with its date.
- `flock` over a network file system, and `secure_delete` on another SQLite build. The README says the store sits on a local disk; the sidecar test fails wherever a deleted row lingers.
- What a hosted remote does with unreachable objects. That is M5b-2b's; Decision 4 (settled A: file-system remotes only) bounds it.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Decisions" D6 ("git markdown with a local vector index").
- "Store adapter interface", every sentence, and its last paragraph: "The scope filter runs inside each retrieval query ... the git adapter keeps one repo per scope".
- "Item schema": "Embeddings and indexes are derived and never the source of truth".
- "Serving > Plain-file fallback": "When the git adapter is the store, its repos hold everything, including supporting records, and only the server accesses them".
- "Error handling": "Writes are transactional per batch. The git adapter rebases and retries on non-fast-forward pushes"; "Git history rewrite after a forget invalidates every clone".
- "Security" and "Security > Erasure": the surfaces table ("Store rows, embeddings, indexes | Removed in the same transaction"; "Git store | History rewrite; every clone must re-clone"), keyed hashes.
- "Evaluation and testing" ("Contract tests every store adapter must pass"), "Milestones > M5" and its exit.

The plan builds on M1 to M5b-1, all merged (main is e0dc526). Every name below from them was read from that code. A deviation found during the build is a fix to this plan, made by the controller.

## Decisions (settled by the user)

**Decided by the user on 2026-11-24: option A for all four** (U2-1 to U2-4: pins as the commit point; Postgres only for `kb server`/`kb worker`/`kb pilot`; version-stamped layout with export as the bridge; file-system remotes only). Settled; the review loop does not reopen them. The tables below record the options that were weighed and their costs. **Decisions 1 and 4 shape only the second part.** Decision 2 is built in Task 11; Decision 3 in Tasks 2 and 7 (the layout stamp and the refusal of another layout) and Task 13 (the README's promise).

### Decision 1: a batch that spans several repositories, at the remote

A batch commits in every repository whose files it changes. On one machine this plan makes that all-or-nothing with a journal (Task 4). At a remote each repository is pushed on its own, and git has no push that is atomic across repositories. A clone that pulls between two pushes could see a scope's repository with a forgotten item gone and `records/` with no tombstone, and its next harvest would bring the claim back.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Pins: the `records` repository is the commit point (recommended)** | The root repository records, as a git link entry (mode 160000) at `scopes/<kind>/<name>`, the commit each scope repository is at. A push first sends every scope repository's new commit to a staging ref of its own, which conflicts with no one, then moves `records` by compare-and-swap, then advances each scope's `main` to its pinned commit, a step any clone can finish. A clone applies a `records` commit only when it can fetch every commit it pins, so no clone ever loads half a batch. One repository per scope stays true at the remote. | The most code: about three of M5b-2b's seven tasks. A writer that dies after staging leaves a staging ref, which the next erasure removes. |
| B. One remote repository, one branch per scope | Each scope keeps its own repository on disk, but all are pushed as branches of one remote repository with `git push --atomic`, which the docs give as all refs or none. | The remote can no longer grant access one scope at a time, so the spec's "one repo per scope" holds on the server's disk and not at the remote. That reverses part of ruling M5b-R7-1, which only the user can do. About two tasks fewer. |
| C. Ordered pushes, `records` first, and a loader that tolerates the gaps | No atomicity. A tombstone never trails its removal, and the loader accepts a row filed twice or a merge order naming a missing entry. | Every tolerated gap is a state the store can sit in for good if a writer dies between pushes. A moved audit row can be lost. Cheapest, and the weakest. |

### Decision 2: may `kb server` and `kb worker` run on the git store in 1.0?

The spec says "only the server accesses them" of the git store's repositories. Today `kb server` and `kb worker` need Postgres: the worker's one-per-deployment lock is a Postgres advisory lock, and the server refuses SQLite because it serves a single user.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Postgres only in 1.0 (recommended)** | The git store serves the local `kb` commands and `kb serve` (the local MCP server), as SQLite does. `kb server`, `kb worker` and `kb pilot` refuse it with a fixed line (Task 11). | A team that wants git as its server's store waits. Under this option the per-scope repositories guard a store one person runs, and the spec's server-on-git sentence is met only as "no client is given a repository". |
| B. Allow it | A file-lock worker lock beside the Postgres one, `ServerContext.open` taking the git store, and the server's event loop running git processes on every write (about 50 ms each). | About three more tasks, in M5b-2b or a third part. Every write blocks the event loop for the length of its git calls. Row-level security has no git equal, so the second enforcement is the repository split alone. |

### Decision 3: what the on-disk format promises

This part fixes layout 2: the files a git store commits and the files an archive holds. Changing it later means every existing store and archive needs a reader or a migration. It is the one-way door of this plan.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Version-stamped, and an export is the bridge (recommended)** | Every archive's manifest and every git store's `records/meta.json` carry `layout`. Hivewise promises that every 1.x reads every archive a 1.x wrote: this part keeps reading layout 1, which M5b-1 wrote. It does not promise to open an older git store in place: a store of another layout is refused with a fixed line, and the operator moves it with the older version's `kb export` and `kb import --restore`. | Upgrading a git store across a layout change is an export and a restore by hand. |
| B. Every 1.x opens every 1.x git store in place | As A, plus a migration on open for every layout change. | Every later layout change carries a migration, its tests, and a history rewrite of every repository. M5b-2b may need a layout change. |
| C. No promise in 1.0 | The docs call the git adapter experimental. | The weakest for adopters. It frees M5b-2b and 1.x entirely. |

### Decision 4: which remotes 1.0 accepts

The spec's erasure table says of the git store "History rewrite; every clone must re-clone". After a forced push the remote still holds the old commits as unreachable objects until it is pruned. The adapter can prune a remote it reaches on the file system (measured: `reflog expire` and `gc --prune=now` run in a bare repository drop them). It cannot prune a hosted one.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. File-system remotes only (recommended)** | A remote is a path: a second disk, a mounted share. The adapter prunes it after every rewrite, so erasure is provable end to end and the object-database test covers the remote. Every git call runs with `protocol.allow=never` and only `protocol.file.allow=always`, so no call can reach a network. No credential is ever read. | No GitHub or GitLab remote in 1.0. |
| B. Any git URL | ssh and https remotes too. | A hosted remote's copy of erased text is out of reach, on its own schedule, and the report can only say so. ssh reads the user's real `~/.ssh`. No test can cover it under the no-network rule. |

## The split

M5b-2 is the store itself, its transactions on disk, two processes on one directory, the history rewrite, the vector index, three suites, the matrix, the wiring and the docs, and then remotes: push, the commit point across repositories, rebase-and-retry, conflicts, the remote's own objects, the stale clone, and the commands an operator needs for them. That is about twenty honest tasks, so it is split in two.

| Part | Builds | Ends with |
| --- | --- | --- |
| **M5b-2a The git store on one machine** (this plan, 13 tasks) | `hivewise_git`: the git runner, layout 2, the repository set and its journal, the rewrite and prune, the vector index, `GitStore`, the lock, the three suites on git, the git-only leak and erasure tests, `adapter = "git"`, `"git"` in the matrix | A KB that lives in git on one machine, erases completely, and moves to and from every other store |
| **M5b-2b Remotes** (scoped below, about 7 tasks) | `[store] remote`, clone and push, the cross-repository commit point (Decision 1), rebase-and-retry, the conflict rule, the rewrite at the remote and its prune (Decision 4), the stale-clone refusal, the two-clone tests, the suites and the matrix run again with a remote configured | M5b's exit items, claimed |

**Why this seam.** Everything in the second part depends on Decisions 1 and 4, and nothing in the first does. A store that commits, recovers and erases correctly on one disk is working software on its own, and it is what the remote protocol is built over: a push sends the commits the first part makes.

**M5b's exit items are claimed in the last part,** as the brief asks. The suites and the matrix must be built here, since they are how the store is written test-first. They are complete only when they also pass on a store that pushes every batch.

| M5b exit item | Built in | Complete in |
| --- | --- | --- |
| `StoreContract`, `ScopeLeakContract`, `ErasureContract` green on git | M5b-2a (Tasks 7, 9, 10: a store with no remote) | M5b-2b (the same three classes again over a store with a remote configured) |
| Export then import lossless between every pair of memory, SQLite, Postgres, git | M5b-2a (Task 12: 16 ordered pairs, git with no remote) | M5b-2b (the git rows again with a remote configured) |

M5c measures M5's whole exit.

## Global Constraints

### Inherited

Everything in the M1 to M5b-1 plans' Global Constraints still binds, and so does every ruling in the deferral records under `docs/superpowers/followups/`, in the M4 standing rulings, the M4c-1, M4c-2, M5 and M5b loop rulings (R3-1, R4-1, R10-1, R10-2, M5b-R4-1b, M5b-R7-1, M5b-R7-2), the user's decisions U-1 and U-2, and M5b-1's build rulings. None is reopened here. That includes:
- Secrets, tokens, keys, session values and link codes never appear in logs, exceptions, output, responses, audit rows, exports, erasure reports, git commits, commit messages, author fields, refs or branch names, or test assertions.
- Every leak check is a bare boolean computed before any equality over the same text, and has a positive control: the probed text is found where it should be.
- A test helper that takes a secret starts with `__tracebackhide__ = True`. Fixtures are synthetic. Credentials come only from the env var the config names.
- Error messages name types, status codes or fixed words only.
- The scope filter runs inside every retrieval query; the per-scope repositories are its second enforcement.
- Approval is human, and `HIVEWISE_TEST=1` enables nothing new. No test reads a real `~` path.
- Every mutating store call is audit-logged; batches do not nest; a refusal audit that precedes a raise is written outside any batch; no model, connector or transport call runs inside a batch.
- The erased-person guard is a store invariant (R10-1); `put_person` re-creates an erased id only with `recreate=True` (R10-2).
- The KB secret never leaves a store but through `--secret-out`, and `StoreSnapshot` has no field for it.

### Git

- **No network.** No test opens a socket or reaches a git remote over a network. Every repository a test makes is under `tmp_path`. In this part no git call reaches any remote at all: every call carries `protocol.allow=never`.
- **Git's environment is built from nothing,** in tests and in production alike: `git_environment` (Task 1) returns the whole environment, and no variable of the process but `PATH` enters it. `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` are the null device, `HOME` is a directory inside the store, and every call carries `core.hooksPath=/dev/null`. Every `init` the adapter runs passes `--template=` (empty), so no template directory's `hooks/`, `info/`, `description` or `config` is copied into a `.git`, and `--ref-format=files`, so a git whose default is `reftable` (Git 3.0's, per git's `BreakingChanges`) never makes the `reftable/` directory and `extensions.refstorage` the allowlist refuses. So no user or system config, hook, signing key, credential helper or inherited `GIT_DIR` changes what the adapter does or leaks into a commit.
- **Git's writes are hardened before the store relies on them.** `GIT_OPTIONS` carries `core.fsync=all` and `core.fsyncMethod=fsync` (git's default leaves loose objects, refs and pack indexes unsynced; on macOS that method is `fcntl(F_FULLFSYNC)` in git's `git_fsync`), and `RepoSet._sync_git` (Task 4) makes a repository's `.git/objects/pack`, each two-hex loose-object directory then present, `.git/objects`, every directory under `.git/refs` (at most the four `REF_DIRS`), then `.git` itself, durable, since git syncs no directory: after the staging and before the journal says `moving`, after the refs move and before the working tree is written, and after every gc the adapter runs before the journal is removed, and after every compaction's repack (commit step 9). Every call also carries `maintenance.auto=false`, so no git starts a detached `git maintenance run --auto` that would outlive its `Git.run`, and `fastimport.unpackLimit=0`, so a batch's objects land in one new pack and a batch adds no loose-object directory (git's default of 100 left a 1-file batch's 4 objects in 4 fan-out directories, and 400 batches filled all 256; measured below), which keeps `_sync_git` at about seven syncs a repository however old the store.
- **One durability helper and one ordering** (ruling M5b2-R12-1). The adapter makes anything durable only through `hivewise_git.repos.durable` (Task 4): `fcntl.fcntl(fd, fcntl.F_FULLFSYNC)` where `fcntl` has `F_FULLFSYNC` (macOS, where `os.fsync` does not flush the drive's cache), else `os.fsync(fd)`. Every file the adapter creates or renames (each journal phase, `local/secret.next`, `local/generation`, every working-tree file) goes through it, and so does the directory that holds it; so does the parent of every directory the adapter makes or removes (`local/`, the store's root, every working-tree and repository directory), and `_sync_git`'s directories. Git hardens no `config` (git-config(1)'s `core.fsync` has no component for it) and the adapter must not rely on it for `HEAD`, so commit step 2 makes each `init`'s `.git/HEAD`, `.git/config`, `.git` and repository directory durable before that repository's `fast-import`. `durable` opens a path `O_NOFOLLOW`, except the store's root and the root's parent, which sit above the walk and may be links (`abspath` keeps them): those two are synced with `follow=True`. The invariant: each journal phase is durable, file and `local/` both, before the next git step that depends on it starts, and a repository `init` made is durable before the `moving` journal. The `staging` journal is durable before the batch's first git call after step 1, the `moving` journal (and `local/secret.next` with it) before step 5's first `update-ref`, the refs before step 6's first write, and every file of steps 6 to 8 before the journal is removed. Recovery from either phase ends by making each listed repository's working tree equal to its branch tip, deleting every file the tip does not hold. So after an unclean shutdown no branch is behind the working tree, names a lost object, comes back at a pre-rewrite commit, or sits ahead of a working tree that still holds a removed file.
- **Every git call names its repository:** `--git-dir=<directory>/.git`. Git never discovers a repository by walking up, so a scope directory that lost its `.git` fails, and a store kept inside someone's checkout never touches that checkout. At the start of each operation on a repository, before its first git call there and before any file under it is written or deleted, the path from the store's root to it is walked one segment at a time (`records`, `scopes`, `scopes/<kind>`, `scopes/<kind>/<n>`, then `.git`), each segment `lstat`-checked as a real directory, and the `.git` then held to the allowlist below, so a linked directory, a linked `.git`, a gitfile or a `commondir` never sends git, or a write, into another repository. A real `.git` the store did not make (an unborn `main` beside any ref or object) is refused before anything is written (Task 4's `unborn`, Task 7's open).
- **A `.git` holds only what the adapter makes** (ruling M5b2-R10-1). `RepoSet._check_git` (Task 4) holds every repository's `.git` to one exact allowlist, the constants `GIT_ENTRIES`, `HEAD_TEXT`, `CONFIG_LINE`, `REF_DIRS`, `REF_FILES`, `PACK_FILE`, `LEFTOVER` and `TOP_LEFTOVER` in `hivewise_git.repos`, derived from what `init --template= --ref-format=files`, `fast-import`, `update-ref`, `gc` and `repack -a -d` make under `GIT_OPTIONS` (measured: a repack in a non-bare repository writes no `.bitmap`, `.mtimes` or `multi-pack-index`, so `GIT_OPTIONS` pins neither `repack.writeBitmaps` nor `core.multiPackIndex`): `HEAD` (exactly `ref: refs/heads/main`), `config` (only the `[core]` lines `init` writes), `objects/` (loose-object directories, a `pack/` of `pack-<id>.pack`, `.idx` and `.rev`, an empty `info/`), `refs/` (only `refs/heads/main` and `refs/hivewise/staged`) and `packed-refs` (only those two refs). The adapter's own transient files (`*.lock`, `gc.pid`, `hivewise-marks`, `fast_import_crash_<pid>`, `packed-refs.new` at the top of `.git`, a pack's `.keep`, `tmp_*` and `.tmp-*` in `objects/pack`, and a `pack-<id>.pack` or `.rev` with no `pack-<id>.idx` beside it, which a repack or fast-import killed between its unlinks or renames leaves and no gc removes) are allowed, and `RepoSet._clear_leftovers` deletes them, under the exclusive lock, before the first git call of every clean-up and recovery. Anything else is `StoreError(DAMAGED)`, raised before any git call: a `commondir`, `worktrees/`, `rebase-merge/`, `rebase-apply/`, `hooks/`, `info/`, `description`, `index`, `logs/`, `ORIG_HEAD`, `FETCH_HEAD`, `MERGE_HEAD`, a detached `HEAD`, any other ref or ref namespace, `objects/info/alternates`, any other config line. The check runs on open, inside the walk, before any git call, and again at the start of every rewrite clean-up. "Before any git call" means before an operation's first git call on that repository: the walk and its check run once per operation and repository (Task 4 lists the operations), never again between that operation's own git calls, and the rewrite clean-up's own ref deletions cover anything written after its check. `GIT_OPTIONS` carries `repack.updateServerInfo=false`, `gc.writeCommitGraph=false` and `gc.cruftPacks=false`, so the adapter's own gc writes no `info/refs`, `objects/info/packs`, commit-graph or cruft pack. The store never deletes an entry it did not make: whoever added it removes it, and the README says so.
- **One fixed identity.** Author and committer are `Hivewise <store@hivewise.invalid>`, the dates the store's clock. The adapter never reads a person's `git_email`.
- **A commit message is `batch <name>` or `rewrite <name>`,** where `<name>` is twelve digits, a hyphen and eight hex digits. No ref, branch, message or author field holds a claim, a name, an email, an item id or a scope.
- **Git's stderr is never read.** `Git.run` sends it to the null device. A `GitError` says `git <subcommand> failed (<status>)` and nothing else, and is raised outside every handler.
- **`gc --prune=now` runs only under the store's exclusive lock,** since the docs warn of corruption when another process writes at once, and no git process (or child of one) outlives the `Git.run` call that started it while the calling process lives (Task 1). Every gc the adapter runs is `gc --prune=now --quiet`, after `_clear_leftovers` has deleted any `.git/gc.pid` and lock file a killed git left: the exclusive lock already excludes every other gc of the store, and a stale `gc.pid` would otherwise refuse every later gc. The compaction's `repack -a -d -q` (commit step 9) runs under the same lock, after `_clear_leftovers`. Every git inherits the store lock's descriptor (`pass_fds`, Tasks 1 and 8); the flock belongs to the open file description, so if the process dies outright the lock stays held until the last git it started exits, and no other writer runs beside an orphaned prune or fast-import.
- **The store's root is made absolute** (`Path(os.path.abspath(root))`, never `resolve()`, so the walk's `lstat` checks still see a linked segment) by `RepoSet` and `GitStore`, and `Git.run` refuses a relative repository with `ValueError`: git resolves a relative `--git-dir` against its `cwd`, which is the repository.
- **A file from the working tree is untrusted when read.** A link, a FIFO, a file over the layout's size cap, bytes that are not UTF-8 or text that is not a record makes the open fail with `the git store is damaged`, quoting nothing and writing nothing.
- **A removed record's text is in no object afterwards:** not in a commit, a tree, a blob, a pack, a reflog, a staging ref, an index, a detached `HEAD`, a linked worktree, the vector index or a crash report.
- **Every ref deletion is `update-ref --no-deref -d <ref>`,** and inside a `--stdin` transaction `option no-deref` comes before each `delete`: `update-ref -d` follows a symbolic ref (`git remote set-head`, `git symbolic-ref`, a clone's `refs/remotes/origin/HEAD`), so it would delete `refs/heads/main` itself.

### Decided where the spec is silent

Each is a decision, why, and its cost if wrong.

1. **The store's root directory is the repository that holds `records/`, and each scope's repository is nested at `scopes/<kind>/<name>/`.** A tree path is then a file path, the working tree is the layout exactly, and M5b-2b can pin each scope's commit as a git link in the root's tree with no layout change. Cost: a git command typed by hand in a scope directory whose `.git` was deleted finds the root repository; the adapter itself always names `--git-dir`.
2. **A commit is made by `git fast-import` to a staging ref and one `git update-ref --stdin` transaction; the adapter keeps no index and no reflog.** Measured: 51 ms a repository against 99 ms through the index, and a stale index pins an erased blob. The 51 ms predates the syncs of rounds 9 and 12; Task 4 re-measures it and writes the measured value with its date. Cost: `git status` in a store directory is meaningless, since nothing is ever staged.
3. **The working tree is what an open reads. The branch tip is the truth only when a journal says a batch was interrupted.** Reading files needs no git process. Cost: a file edited by hand and never committed is loaded as the store's state, and the next batch commits it. The README says never to edit the tree.
4. **The whole store is in memory, and each batch renders every file to find what changed.** It is the memory store's logic, which the contract already pins, over a layout M5b-1 already pins. Cost, measured: at 10,000 items an open takes about 1.4 s and a write about 1.3 s (0.69 s for the batch's copy, 0.58 s to render). The 1.3 s predates the syncs of rounds 9 and 12; Task 13 re-measures it for the README and writes the measured value with its date. The README says the git store is for knowledge bases up to about that size, and that SQLite or Postgres is the store past it.
5. **The vector index is `local/vectors.sqlite`, a stdlib SQLite file outside every repository:** one row an item, its vector as float64 bytes and a tag, the HMAC of the claim under the KB secret. It is opened with `secure_delete` on. A missing, unreadable or mismatched file is rebuilt by embedding the claims. Cost: losing the file costs one embedding of every claim at the next open.
6. **Embedding runs inside the store's lock,** because the memory store embeds inside its writes. Cost: a slow embedding endpoint holds every other process's write for that long. SQLite embeds outside its lock; doing so here means re-implementing `insert`.
7. **A reader takes no lock while the generation counter is unchanged.** It answers from the state it loaded. Cost: a read during another process's open batch sees the store as it was before that batch, never half of it.
8. **History is rewritten after every batch that ran `forget`, `delete_item`, `discard_candidate`, `unmerge`, `clear_votes`, `delete_vote`, `delete_notices_for`, `delete_notices_to`, `delete_person`, `delete_key`, `delete_needs_review` or `edit_candidate`, or that deleted any file,** in every repository that batch changed. `edit_candidate` is M5b's open question, decided yes: a reviewer cuts text because it must not be kept, and review is a step of the privacy pipeline. Cost: one rewrite and one gc for each such batch (about 110 ms a repository here, more on a large one), and git's history is never long. `git log` is not an audit trail; the audit files are.
9. **A commit message holds no action and no id,** stricter than the "audit action and ids only" M5b allowed. Cost: git's history does not describe itself.
10. **The floor is git 2.54, the lowest git any test runs on** (this machine's; CI has 2.56.1). The store refuses an older git, or none, with a fixed line. Cost: a machine with a distribution's older git must upgrade it to use the git store. Lowering the floor later needs only a CI job on an older git.
11. **The git store needs a POSIX system:** its lock is `fcntl.flock`. Elsewhere it is refused with a fixed line. Cost: no git store on Windows in 1.0.
12. **No periodic gc; packs are capped at `PACK_LIMIT` (50) a repository** (ruling M5b2-R18-1). Every rewrite packs its repository, and every other batch adds one pack to each repository it touches; a batch's `fast-import` costs about 70 µs more for each pack there (measured above), so a repository no rewrite reaches would slow without bound. After a batch's journal is removed, still under the store's lock, each touched repository holding more than `PACK_LIMIT` packs is repacked into one (`repack -a -d -q`, no prune, no cruft pack; commit step 9). Cost: one repack about every 50 batches in each repository, a pause of one pack of that repository's size (70 ms over 51 small packs, 243 ms over a 9.1 MB repository, here; Task 13 measures it on the finished store), and up to about 3.5 ms a batch from the packs below the cap.
13. **`capabilities.history_rewrite` is True on the git store, and no caller reads it.** The rewrite is the adapter's own duty inside its commit path; a caller that branched on the flag would be a second place to forget it. Cost: the flag is information only.
14. **Once the journal says a batch's branches are moving, the batch stands.** If a later step fails, recovery finishes it, at once or at the next open. Cost: a caller can see an error for a write that was applied. Ingest is idempotent by id, and every caller already treats a store error as "read again".
15. **Layout 2 is the layout of archives too,** not only of the git store, so there is one writer and one reader. `snapshot_from` still reads layout 1. An archive names its audit files as batches of 1,000 rows. Cost: an M5b-1 build cannot read an archive this build writes.
16. **A record that concerns two unrelated scopes goes to a person's repository** (M5b-1's carry): a message to `person:<least recipient>`, an audit row to `person:<on_behalf_of or actor>`. Such a record exists: an answer to someone in two teams cites items of both, and its kept-reply message records both scopes. Two scopes of the same kind are unrelated. Cost: that person's repository holds a Slack location that concerns both teams. They could read both.
17. **The git store is the local person's own store, as SQLite is:** `Solo.on_team_store` stays False and the reader is unrestricted. Cost: none while `kb server` and `kb worker` stay Postgres only (Decision 2, settled A).
18. **The lock wait is 30 s and a git process 120 s,** then a `StoreError` or `GitError`. A timed-out git's whole process group is stopped before the error is raised, and the next clean-up or recovery deletes any lock file and `gc.pid` it left before it runs its gc (Tasks 1, 4 and 5). A git orphaned by its process's death holds the store lock's descriptor until it exits (Tasks 1 and 8). Cost: a rewrite of a very large repository that takes longer fails, and recovery finishes it.
19. **A batch that changes no file commits nothing** and bumps no counter.
20. **The git store's KB secret is the file `local/secret` only,** mode 0600, never a variable. `[store] secret_env` stays what `kb import --restore` reads. Cost: a second way to supply it would be a second way to leak it.
21. **A tree rendered by another version is rewritten by the next batch,** not refused: the diff is against the files on disk. Cost: the first write after an upgrade that changes a rendering makes one large commit.
22. **Audit rows are one file for each batch in each directory, at most `AUDIT_FILE_EVENTS` (1,000) rows a file (a larger batch takes consecutive sequence numbers), with no compaction.** Cost: an open reads every one of them; a store with 100,000 batches has that many small files.

### Decided carries

Every line carried to M5b-2, each planned in a part of it. A ruling is settled; deciding its carry does not reopen it. `grep -rn -i "M5b-2\|git adapter\|git store" docs/superpowers/followups/` on e0dc526 names only these.

| Carry | From | Decided |
| --- | --- | --- |
| The git adapter joins the erased-persons set and the `ErasedPerson` guard | R10-1; M5a and M5b-1 records | M5b-2a, Task 7: the memory store's `refuse_erased` runs inside the batch the adapter commits, the set is `records/erased/`, and `StoreContract`'s parametrised guard test runs on git. Task 8: a second process sees the set |
| Rebase and retry on non-fast-forward | M5 plan; spec Error handling | M5b-2b |
| Unreachable objects after an erasure rewrite, with a prune test that can fail | M5 plan | M5b-2a, Task 5 (a repository) and Task 9 (after `forget_person`, every repository). The remote's objects: M5b-2b |
| `ERASURE_SURFACES` gains `git_history` | M5 plan | M5b-2a, Task 9 |
| `narrowest` between two unrelated teams picks by text | M5b-1 Task 5 review | M5b-2a, Task 2 (decision 16), pinned again on repositories in Task 10 |
| All-or-nothing across repositories | M5b plan, open question | On one machine: M5b-2a, Task 4 (the journal). At the remote: Decision 1, M5b-2b |
| The git-only leak test | M5b-R7-1 | M5b-2a, Task 10 (each scope's repository on disk). With bare remotes: M5b-2b |
| `"git"` in the round-trip matrix's `ADAPTERS`, 16 ordered pairs | M5b-1 Task 8 | M5b-2a, Task 12; complete in M5b-2b |
| The other KBMeta fields in the `records` repository; a store opened with another embedder raises `EmbedderMismatch` | M5b plan | M5b-2a, Task 2 (`records/meta.json`); a re-open: Task 7; a re-clone: M5b-2b |
| The KB secret in no repository, read at each use | M5b plan | M5b-2a, Task 7 (the file, no object holds it), Task 8 (a store opened before a restore) |
| Discard a candidate, put it back, reopen: each audit row in one repository | M5b plan | M5b-2a, Task 7 |
| Audit files one per batch; merge order and erased ids one file per entry; `LAYOUT` raised | M5b plan, proposed | M5b-2a, Task 2, confirmed |
| Two processes on one directory: a lock and a generation file | M5b plan, proposed | M5b-2a, Task 8, confirmed |
| Whether an `edit_candidate` that removes text triggers a rewrite | M5b plan, open question | Yes: decision 8, Task 9 |
| What pins an object | M5b plan, open question | Measured: the index does, `ORIG_HEAD` and `FETCH_HEAD` do not. Decided by the allowlist (ruling M5b2-R10-1): all three, and every other entry the adapter does not make, refuse the store (Task 4's `_check_git`; Tasks 4, 5 and 7's tests) |
| `history_rewrite` in `Capabilities` | M5b plan, open question | Decision 13, Task 9 |
| Speed: a batch's git calls | M5b plan, open question | Measured; decision 2 |
| Whether `kb server` may run on the git adapter | M5a record; M5b plan, proposed | Decision 2, settled A (U2-2): Task 11 builds the refusal |
| The remote's own objects after a forced push | M5 and M5b plans, open question | Decision 4, settled A (U2-4): M5b-2b |
| A rebase that conflicts; a stale clone against one merely behind; the two-clone test; the re-clone refusal | M5b plan | M5b-2b |
| `git_email` uniqueness | M3b-2 | post-1.0, as M5a decided |
| The Helm chart, public docs, licence files, history scan, the measured exit, `check_times` on the push route, the `--secret-out` unlink, the corpus escape guard | M5 plan; M5b-1 record | M5c; none is M5b-2's |
| An erased id over 64 characters or not one line: every adapter's `delete_person` holds it unchecked, and `restore_checks`' `erasable_ids` refuses its export on every target, git included | M5b-2 plan loop, ruling M5b2-R4-1 | M5c, a core change: `delete_person` and `erasable_ids` agree on every adapter. Git adds no lossy pair; nothing in M5b-2 |

### Environment, tests and commits

- **Postgres in tests:** every Postgres test calls `hivewise_postgres.testing.require_dsn()`, which skips cleanly without `HIVEWISE_PG_DSN`. CI runs `pgvector/pgvector:0.8.7-pg17`.
- **Strict mypy refuses implicit re-exports.** Import each name from the module that defines it. The Interfaces blocks name that module.
- **A test writes every format or separator character as a `\u` escape:** `core/tests/test_sanitize.py::test_no_python_source_holds_a_raw_invisible_character` pins it for every `.py` file. The Edit tool writes a `\u` escape as the raw character, so check after editing.
- **Every test must be able to fail.** Each task has a bite-check step: the implementer copies the named module into a private subdirectory of the session scratchpad, applies the named mutation there, runs the named test against the copy (the copy first on `PYTHONPATH`), sees it fail, and confirms `git status --short` is empty. The worktree is never edited for a bite check.
- **A leak probe over git objects** reads `git cat-file --batch-all-objects --batch` of every repository of the store (the root and every `scopes/<kind>/<name>` holding a `.git`), which prints loose and packed objects, reachable or not. It looks for the text as the file writes it (`json.dumps(text, ensure_ascii=True)` with `<` and `>` escaped, without the quotes) and as raw UTF-8.
- **A test that would hang** (a FIFO, a lock) runs under a stdlib timer guard (`signal.setitimer`), so a missing guard in the code fails the test instead of hanging it.
- **A crash is simulated** by a `Git` subclass whose `run` raises a `BaseException` subclass at a chosen call, never by killing a process.
- **Run steps:** every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5b2-venv` and runs each tool through `uv run --project .`. `pyproject.toml`'s `addopts` already holds `-q`, so no run step adds one. The baseline at e0dc526 is 4157 passed, 4 skipped, with Postgres. "Run → FAIL" means `uv run --project . pytest -p no:cacheprovider <the task's test files>`. The **PASS gate** of every task is the full gate, with `HIVEWISE_PG_DSN` set:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5b2-venv && uv run --project . pytest -p no:cacheprovider && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check . && uv lock --check
  ```

- **Any command that prints environment or rendered config** starts with `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SMTP_PASSWORD -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SESSION_SECRET -u ANTHROPIC_API_KEY -u HIVEWISE_KB_SECRET`. This part adds no secret variable.
- **Test module basenames stay unique** across the workspace: no `tests/__init__.py`. The new modules are `adapters/git/tests/test_git_runner.py`, `test_git_repos.py`, `test_git_rewrite.py`, `test_git_index.py`, `test_git_store.py`, `test_git_two_stores.py`, `test_git_erasure.py` and `test_git_scope_leaks.py`, and `harvester/tests/test_git_store_cli.py`.
- **Shared test helpers:** `hivewise_core.testing.factories`, `.contract`, `.scope_leaks`, `.erasure` and `.portability`. No task edits them. A helper two git test modules need is defined in each: no test module imports another.
- **Test persons.** `TEAM_PERSONS`: p1 Alice and p3 Carol in `team:platform`, p2 Bob in `team:finance`, all three in `org:acme`; p4 Dave in nothing; p0 Root, the admin, in nothing.
- **Parallel lanes.** Tasks that share a file must not run in parallel. Each lane gets its own venv (never reused across lane worktrees) and its own Postgres container, at most two full gates run at once, and a full gate runs on the merged tree after every parallel merge.
  - **Task 1 runs beside Tasks 2 and 3.** It alone edits the root `pyproject.toml`, `uv.lock`, `harvester/pyproject.toml` and `.github/workflows/ci.yml`, and it creates `adapters/git/`.
  - **Task 2 runs beside Tasks 1 and 3.** It owns `core/hivewise_core/portable/layout.py`, `archive.py`, `fallback.py` and `core/tests/test_layout.py`.
  - **Task 3 runs beside Tasks 1 and 2.** It owns `core/hivewise_core/memory_store.py` and `core/tests/test_memory_store.py`.
  - **Tasks 4 and 5 in that order, after Tasks 1 and 2** (their tests name batches with Task 2's `batch_name`). Both edit `adapters/git/hivewise_git/repos.py`. Task 4 owns `test_git_repos.py`, Task 5 `test_git_rewrite.py`.
  - **Task 6 after Task 1, beside Tasks 4 and 5.** It owns `hivewise_git/index.py` and `test_git_index.py`.
  - **Tasks 7, 8 and 9 in that order, after Tasks 2, 3, 5 and 6.** All three edit `hivewise_git/store.py`. Task 7 owns `test_git_store.py`; Task 8 `hivewise_git/lock.py` and `test_git_two_stores.py`; Task 9 `core/hivewise_core/wire.py` and `test_git_erasure.py`.
  - **Task 10 after Task 9** (its object probes need Task 9's rewrite: `seed_everything` forgets F, whose `slack_answer` row leaves team:platform's repository), **beside Task 11.** It owns `test_git_scope_leaks.py` and edits no source file; a failure it finds in a source file goes to the controller.
  - **Task 11 after Task 9** (its CLI forget test probes every object, which needs the rewrite), **beside Task 10.** It owns `hivewise_git/__init__.py` (which Task 1 created), `core/hivewise_core/config.py`, `core/tests/test_config.py`, `harvester/hivewise_harvester/solo.py`, `cli/__init__.py`, `server/hivewise_server/context.py`, `server/tests/test_server_app.py` and `harvester/tests/test_git_store_cli.py`.
  - **Task 12 after Tasks 9 and 11.** It owns `harvester/tests/test_roundtrip_matrix.py`.
  - **Task 13 last and alone:** it owns `README.md`, `CONTRIBUTING.md` and `docs/`.
- **Commits:** commit after every task, one `git` command per Bash call, with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push.

## Review Focus

1. **A store kept inside someone's git checkout, a store path that is itself a checkout (on `master`, say), or a scope directory whose `.git` was deleted.** No command may touch the enclosing repository, adopt a repository the store did not make, or touch one a `.git` link, a gitfile, a `commondir` or a linked scope directory points at; and a `.git` someone ran git in by hand (a rebase left unfinished, a linked worktree, a detached `HEAD`, another ref) pins nothing the store removes: it fails with a fixed error instead. Pinned in Task 1 (`test_git_never_looks_past_the_repository_it_is_given`), Task 4 (`test_a_repository_the_store_did_not_make_is_refused`, `test_a_damaged_tree_is_a_fixed_phrase`), Task 5 (`test_nothing_else_pins_a_removed_object`) and Task 7 (`test_a_damaged_tree_fails_closed`, its `.git`, `commondir`, linked-directory and `master` cases).
2. **A process killed in the middle of a batch,** after one repository's branch moved and before the next. The next open must find the whole batch or none of it, in every repository and in the files. Pinned in Task 4 (`test_a_crash_before_the_refs_move_is_rolled_back`, `test_a_crash_between_two_ref_moves_is_rolled_forward`, `test_recovery_makes_the_tree_equal_to_the_tip`) and Task 8 (`test_a_killed_writer_is_finished_by_the_next_open`).
3. **The user's own git set-up:** a `~/.gitconfig` with `commit.gpgsign`, a global `core.hooksPath`, a `user.name`, a hook left in the repository, `GIT_DIR` in the environment. None may run, sign, redirect or name a commit. Pinned in Task 1 (`test_the_environment_is_built_from_nothing`, `test_a_commit_ignores_the_users_configuration`).
4. **A git that is old, missing, or reports its version oddly** (`git version 2.54.0 (Apple Git-157)`). The store says one fixed line and writes nothing. Pinned in Task 1 (`test_an_old_missing_or_odd_git_is_refused`) and Task 7 (`test_an_old_git_writes_nothing`).
5. **A working tree someone damaged:** an item file of other text, a link, a FIFO, a stray file, bytes that are not UTF-8, a missing `meta.json`. The open fails with `the git store is damaged`, quotes nothing, moves no branch and changes no file. Pinned in Task 4 (`test_a_damaged_tree_is_a_fixed_phrase`) and Task 7 (`test_a_damaged_tree_fails_closed`).

---

## File Structure

```
pyproject.toml                                   Task 1: the adapters/git member, in every list
harvester/pyproject.toml                         Task 1: the `git` extra
uv.lock                                          Task 1: `uv lock`
.github/workflows/ci.yml                         Task 1: `git --version` before pytest
adapters/git/pyproject.toml                      NEW (Task 1)
adapters/git/hivewise_git/__init__.py            NEW (Task 1): the docstring; Task 11: _posix, open_git_store
adapters/git/hivewise_git/git.py                 NEW (Task 1): MIN_GIT, GitError, Done, git_environment, Git
adapters/git/hivewise_git/repos.py               NEW (Task 4): repo_of, durable, CANNOT_WRITE, the .git allowlist (GIT_ENTRIES ...), PACK_LIMIT, RepoSet (read, unborn, commit, recover, _compact); Task 5: the rewrite
adapters/git/hivewise_git/index.py               NEW (Task 6): claim_tag, VectorIndex
adapters/git/hivewise_git/store.py               NEW (Task 7): GitStore; Task 8: the lock and the refresh; Task 9: the rewrite trigger
adapters/git/hivewise_git/lock.py                NEW (Task 8): StoreLock
core/hivewise_core/portable/layout.py            Task 2: LAYOUT 2, MERGE_FILE_ENTRIES, TreeMeta, TreeNames, OtherLayout, export_names, extend_names, next_sequence, names_from, meta_from, check_files; Homes for unrelated scopes
core/hivewise_core/portable/archive.py           Task 2: the manifest's layout is LAYOUT
core/hivewise_core/portable/fallback.py          Task 2: the manifest's layout is LAYOUT
core/hivewise_core/memory_store.py               Task 3: MemoryStore.load_state, MemoryStore.vectors
core/hivewise_core/wire.py                       Task 9: ERASURE_SURFACES gains git_history
core/hivewise_core/config.py                     Task 11: StoreConfig.adapter takes "git"; default_config_toml(adapter)
harvester/hivewise_harvester/solo.py             Task 11: open_store opens the git store
harvester/hivewise_harvester/cli/__init__.py     Task 11: kb init --adapter
server/hivewise_server/context.py                Task 11: kb server refuses every adapter but postgres
harvester/tests/test_roundtrip_matrix.py         Task 12: "git" in ADAPTERS
docs/superpowers/followups/2026-11-24-m5b2a-deferred.md   NEW (Task 13)
README.md, CONTRIBUTING.md, docs/superpowers/followups/*.md (marks)   Task 13
```

**The store on disk** (`<root>` is `[store] path` under the kb directory; a tree path of the layout is the same path under `<root>`):

```
<root>/.git/                       the root repository: it commits records/** only
<root>/records/...                 persons, keys, tokens, tombstones, audit, merge-order, erased, meta.json
<root>/scopes/<kind>/<n>/.git/     one repository for each scope
<root>/scopes/<kind>/<n>/...       items, votes, disputes, needs-review, notices, outbox, source-states, cursors, audit
<root>/local/                      never committed, mode 0700
    secret                         the KB secret, 0600
    lock                           what flock is taken on
    generation                     an integer every committed batch raises
    journal.json                   present only while a batch is being committed
    vectors.sqlite                 the vector index
    home/                          git's HOME
```

---

### Task 1: The `hivewise-git` package and the git runner

**Files:**
- Create: `adapters/git/pyproject.toml`, `adapters/git/hivewise_git/__init__.py`, `adapters/git/hivewise_git/git.py`
- Modify: `pyproject.toml`, `harvester/pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`
- Test: `adapters/git/tests/test_git_runner.py`

**Interfaces:**
- Consumes: `hivewise_core.errors.StoreError`, `ConfigError`.
- Produces, in `hivewise_git.git`:

```python
MIN_GIT: tuple[int, int] = (2, 54)
GIT_TIMEOUT = 120.0
IDENTITY_NAME = "Hivewise"
IDENTITY_EMAIL = "store@hivewise.invalid"
ZERO = "0" * 40
GIT_OPTIONS: tuple[str, ...] = (
    "-c", "core.hooksPath=/dev/null", "-c", "core.logAllRefUpdates=false",
    "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
    "-c", "gc.auto=0", "-c", "protocol.allow=never",
    "-c", "core.fsync=all", "-c", "core.fsyncMethod=fsync", "-c", "maintenance.auto=false",
    "-c", "repack.updateServerInfo=false", "-c", "gc.writeCommitGraph=false", "-c", "gc.cruftPacks=false",
    "-c", "fastimport.unpackLimit=0",       # every fast-import writes one pack, never a loose object
)

class GitError(StoreError):
    def __init__(self, command: str, returncode: int | None) -> None
        # str: f"git {command} failed ({returncode})", or f"git {command} failed (timeout)" when None
    command: str
    returncode: int | None
class Done(NamedTuple):
    returncode: int
    stdout: bytes

def git_environment(home: Path) -> dict[str, str]
def git_date(at: datetime) -> str            # "@<max(0, int(at.timestamp()))> +0000"

class Git:
    def __init__(self, home: Path, *, executable: str = "git", timeout: float = GIT_TIMEOUT,
                 hold: int | None = None) -> None
    home: Path                               # git's HOME, as given
    hold: int | None                         # a descriptor every git inherits; GitStore sets it (Task 8)
    def run(self, repo: Path, *args: str, stdin: bytes | None = None,
            ok: Collection[int] = (0,), at: datetime | None = None) -> Done
    def version(self) -> tuple[int, int]     # ConfigError when there is no git, or no version in its answer
    def check_version(self) -> None          # ConfigError below MIN_GIT
```

`run` executes `[executable, f"--git-dir={repo}/.git", *GIT_OPTIONS, *args]` with `cwd=repo`, the environment built at each call by `git_environment(self.home)`, the module's function looked up at call time, with no copy kept on the `Git` (plus `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE` set to `git_date(at)` when `at` is given), stdout captured and stderr sent to `subprocess.DEVNULL`, and `pass_fds=(self.hold,)` when `hold` is set (else `()`). A relative `repo` is a `ValueError` before any process starts. `args[0]` is the `command` a `GitError` names. Each git starts by `subprocess.Popen(..., start_new_session=True)`, never `subprocess.run`, whose timeout kills only the one process and leaves its children (gc's `repack`, `prune`, `pack-refs`) writing. On a timeout, or before any other exception leaves the wait, `run` sends `os.killpg(pid, SIGTERM)` (git removes its lock files on SIGTERM), waits up to 5 s, sends `os.killpg(pid, SIGKILL)` (`ProcessLookupError` ignored) and waits; then it raises `GitError(args[0], None)` outside the handler, or re-raises the other exception.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_runner.py — fixtures: git (Git(tmp_path / "home")); repo (a directory
# under tmp_path that git.run(repo, "init", "-q", "--initial-branch=main", "--object-format=sha1") made)
# _empty_commit(git, repo, at) -> str: the empty tree by git.run(repo, "mktree", stdin=b""), then
#   commit-tree <tree> -m "batch 000000000001-0000abcd" with at=at, then update-ref refs/heads/main <new> ""
# _hostile_process(monkeypatch, tmp_path): HOME set to a directory whose .gitconfig holds
#   [user] name = Leaky, email = leaky@example.test, [commit] gpgsign = true and
#   [core] hooksPath = <a directory with an executable reference-transaction hook that
#   touches tmp_path / "ran">; GIT_CONFIG_GLOBAL set to that file, GIT_DIR to another
#   directory, GIT_AUTHOR_NAME and GIT_COMMITTER_NAME to "Leaky"

def test_the_environment_is_built_from_nothing(tmp_path, monkeypatch) -> None:   # Review Focus 3
    # _hostile_process first. env = git_environment(home)
    # set(env) == {"PATH", "HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    #   "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
    #   "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "LC_ALL", "TZ"}
    # env["HOME"] == str(home); env["XDG_CONFIG_HOME"] == str(home / "xdg")
    # env["GIT_CONFIG_GLOBAL"] == env["GIT_CONFIG_SYSTEM"] == os.devnull; env["GIT_CONFIG_NOSYSTEM"] == "1"
    # env["GIT_TERMINAL_PROMPT"] == "0"; env["LC_ALL"] == "C"; env["TZ"] == "UTC"
    # env["PATH"] == os.environ["PATH"]; leaked = any("Leaky" in value for value in env.values()); assert not leaked
    # git_date(T0) == f"@{int(T0.timestamp())} +0000"; git_date(datetime(1960, 1, 1, tzinfo=UTC)) == "@0 +0000"

def test_a_commit_ignores_the_users_configuration(tmp_path, monkeypatch) -> None:   # Review Focus 3
    # _hostile_process; a second executable reference-transaction hook inside repo/.git/hooks
    # that touches tmp_path / "ran-local"; _empty_commit(git, repo, T0)
    # git log -1 --format=%an <%ae>|%cn <%ce>|%at|%s on refs/heads/main ==
    #   f"Hivewise <store@hivewise.invalid>|Hivewise <store@hivewise.invalid>|{int(T0.timestamp())}|batch 000000000001-0000abcd"
    # neither marker file exists
    # every line of `config --list --show-origin` starts with f"file:{repo}/.git/config" or "command line:"
    # and among them are "command line:\tcore.fsync=all", "command line:\tcore.fsyncmethod=fsync" and
    #   "command line:\tmaintenance.auto=false", "command line:\trepack.updateserverinfo=false",
    #   "command line:\tgc.writecommitgraph=false", "command line:\tgc.cruftpacks=false" and
    #   "command line:\tfastimport.unpacklimit=0"
    #   (git prints the keys lowercased)

def test_git_never_looks_past_the_repository_it_is_given(tmp_path) -> None:   # Review Focus 1
    # outer = a repository with one commit (_empty_commit); scope = outer / "kb" / "scopes" / "team" / "x",
    # a plain directory with no .git; before = for-each-ref of outer
    # git.run(scope, "rev-parse", "-q", "--verify", "refs/heads/main", ok=(0, 1)) raises GitError
    #   whose returncode is 128
    # git.run(scope, "update-ref", "refs/heads/planted", <outer's head>) raises GitError
    # for-each-ref of outer == before
    # git.run(Path("kb"), "rev-parse", "--git-dir") raises ValueError

def test_every_git_inherits_the_held_descriptor(tmp_path) -> None:
    # fd = os.open(tmp_path / "held", os.O_RDWR | os.O_CREAT, 0o600); held = fcntl.fcntl(fd, fcntl.F_DUPFD, 100)
    # fake = tmp_path / "fake", an executable Python script, no shell (dash and macOS sh keep their own script
    #   open on a descriptor from 10 up): first line f"#!{sys.executable} -I", then os.fstat(<held>) writing
    #   "yes\n" to tmp_path / "seen" when it returns and "no\n" on OSError
    # Git(home, executable=str(fake), hold=held).run(tmp_path, "status"): "seen" reads "yes\n"
    # control: Git(home, executable=str(fake)).run(tmp_path, "status"): "seen" reads "no\n"

def test_an_error_quotes_nothing(git, repo, capfd) -> None:
    # git.run(repo, "show", "refs/heads/nope:zebrafish-path.md") raises GitError e
    # quoted = "zebrafish" in str(e) or "zebrafish" in repr(e); assert not quoted
    # str(e) == "git show failed (128)"; (e.command, e.returncode) == ("show", 128)
    # e.__cause__ is None and e.__context__ is None (raised outside every handler); capfd.readouterr().err == ""
    # git.run(repo, "rev-parse", "-q", "--verify", "refs/heads/nope", ok=(0, 1)).returncode == 1

def test_an_old_missing_or_odd_git_is_refused(tmp_path, git) -> None:   # Review Focus 4
    # _fake(tmp_path, line) writes an executable script that prints `line`
    # "git version 2.39.5 (Apple Git-154)": version() == (2, 39); check_version raises
    #   ConfigError whose str is "the git store needs git 2.54 or newer"
    # "git version 2.54.0 (Apple Git-157)" and "git version 3.0.0": check_version passes
    # "nonsense zebrafish": ConfigError "the git executable did not report a version", no "zebrafish"
    # executable=str(tmp_path / "absent"): ConfigError "the git store needs the git executable"
    # the real git: git.check_version() passes (CI fails here if its git is below the floor)

def test_a_hung_git_is_a_git_error(tmp_path) -> None:
    # a fake executable that starts a background child `(sleep 1; touch <tmp_path / "orphan">) &`
    # and then sleeps 5 s; Git(home, executable=fake, timeout=0.2).run(tmp_path, "gc")
    # raises GitError, str "git gc failed (timeout)", returncode None, __cause__ None, within 2 s
    # then, 2 s later: orphaned = (tmp_path / "orphan").exists(); assert not orphaned
```

- [ ] **Step 2: Run → FAIL** (`ModuleNotFoundError: hivewise_git`)

- [ ] **Step 3: Add the member, then implement `git.py`**

`adapters/git/pyproject.toml` is `adapters/sqlite/pyproject.toml` with the name `hivewise-git`, the description "Hivewise store adapter for git repositories", `dependencies = ["hivewise-core"]`, and `packages = ["hivewise_git"]` (no `include` line). In the root `pyproject.toml` add `"adapters/git"` to the workspace members, `hivewise-git = { workspace = true }` to the sources, `"hivewise-git"` to the dev group, `"adapters/git/tests"` to `testpaths`, `"hivewise_git"` to `known-first-party` and to mypy's `packages`, and `:adapters/git` to `mypy_path`. In `harvester/pyproject.toml` add the extra `git = ["hivewise-git"]`. Run `uv lock`. In `.github/workflows/ci.yml`, in the `test` job, add `- run: git --version` before `- run: uv run pytest`. `hivewise_git/__init__.py` is one docstring line.

`version` runs `[executable, "version"]` with the same environment and reads `rb"git version (\d+)\.(\d+)"` at the start of stdout. Every `GitError` and `ConfigError` is raised outside the handler that caught the `OSError`, `subprocess.TimeoutExpired` or status, so no cause holds an argument list.

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `git.py`: (a) `git_environment` returning the process environment laid over its own keys (`{**own_keys, **os.environ}`, so the hostile `HOME`, `GIT_CONFIG_GLOBAL` and `GIT_AUTHOR_NAME` win); `test_the_environment_is_built_from_nothing` and `test_a_commit_ignores_the_users_configuration` (on the author) fail. (b) `GIT_OPTIONS` without `core.hooksPath`; the second fails on the local hook's marker. (c) `run` without `--git-dir`; `test_git_never_looks_past_the_repository_it_is_given` fails. (d) `stderr=subprocess.PIPE` appended to the message; `test_an_error_quotes_nothing` fails. (e) `run` by `subprocess.run(..., timeout=)`; `test_a_hung_git_is_a_git_error` fails on the orphan's marker. (f) `pass_fds` dropped; `test_every_git_inherits_the_held_descriptor` fails. (g) `core.fsync`, `core.fsyncMethod`, `maintenance.auto`, `repack.updateServerInfo`, `gc.writeCommitGraph`, `gc.cruftPacks` and `fastimport.unpackLimit` dropped from `GIT_OPTIONS`; `test_a_commit_ignores_the_users_configuration` fails on the `command line:` lines.

- [ ] **Step 6: Commit**

```bash
git add adapters/git pyproject.toml harvester/pyproject.toml uv.lock .github/workflows/ci.yml
git commit -m "feat(git): the hivewise-git package and a git runner that reads no one's configuration"
```

---

### Task 2: Layout 2

**Files:**
- Modify: `core/hivewise_core/portable/layout.py`, `core/hivewise_core/portable/archive.py:87`, `core/hivewise_core/portable/fallback.py:179`
- Test: `core/tests/test_layout.py`

**Interfaces:**
- Consumes: `StoreSnapshot`; the module's own `safe_name`, `scope_dir`, `narrowest`, `record_json`, `_json`, `check_times`.
- Produces, in `hivewise_core.portable.layout` (everything else in the module keeps its signature):

```python
LAYOUT: Final = 2                          # typing.Final: mypy reads it as Literal[2], so Manifest(layout=LAYOUT)
                                           # and TreeMeta(layout=LAYOUT, ...) pass --strict (a plain LAYOUT = 2 is an int: [arg-type])
META = "records/meta.json"
BATCH_NAME = r"[0-9]{12}-[0-9a-f]{8}"
MERGE_FILE_ENTRIES = 1_000_000             # merge-order stems one sequence number takes; AUDIT_FILE_EVENTS (1000) is the rows of one audit file

class TreeMeta(BaseModel):                 # frozen, extra="forbid": records/meta.json
    layout: Literal[2]
    embedding_model: StrictStr
    embedding_dimension: StrictInt         # ge=1
    schema_version: StrictInt              # ge=1

class TreeNames(BaseModel):                # frozen: the file names whose order is the rows' order
    audit: list[tuple[str, int]]           # for each row of snapshot.audit, in order: (batch name, line number)
    merged: dict[str, str]                 # merged-source or corroboration entry id -> its merge-order file stem

def batch_name(sequence: int, nonce: str) -> str            # f"{sequence:012d}-{nonce}"; ValueError unless it matches BATCH_NAME
def export_names(snapshot: StoreSnapshot) -> TreeNames
def next_sequence(names: TreeNames) -> int                  # 1 + the greatest sequence in any name; 1 when there is none
def extend_names(names: TreeNames, snapshot: StoreSnapshot, batch: str) -> TreeNames
def tree_files(snapshot: StoreSnapshot, *, names: TreeNames | None = None,
               meta: TreeMeta | None = None) -> dict[str, str]
def snapshot_from(files: Mapping[str, str]) -> StoreSnapshot   # a layout 1 tree or a layout 2 tree
def names_from(files: Mapping[str, str]) -> TreeNames          # of a layout 2 tree, aligned with snapshot_from(files)
def meta_from(files: Mapping[str, str]) -> TreeMeta | None     # None when the tree has no records/meta.json
def check_files(files: Mapping[str, str]) -> None
    # ValueError unless each file is at most MAX_FILE_BYTES (read from the module at each call) of
    # UTF-8 and parses as snapshot_from parses it, every record's times passing check_times; it
    # runs the per-file rules of the private reader only, never a rule across files
class OtherLayout(ValueError)     # meta_from: records/meta.json is a JSON object whose "layout" is an int other than LAYOUT

class Manifest: layout: Literal[1, 2]      # every other field as it is
```

**What layout 2 changes** (every other path and file is layout 1's):

```
<directory>/audit/<batch name>.jsonl       that batch's rows filed in that directory, one a line:
                                           {"event": <the AuditEvent>, "n": <its line number in the batch>}
records/merge-order/<batch name>-<six digits>.json    {"entry_id": "...", "kind": "merged" | "corroboration"}
records/erased/<safe_name(id)>.json        {"person_id": "<id>"}
records/meta.json                          a TreeMeta; only when one is given
```

- Audit rows are ordered by `(batch name, n)` across every directory. `snapshot_from` raises `ValueError` unless, for each batch name, the `n` of its rows over all directories are exactly `0` to `k - 1`, each once.
- Merged-source entries are ordered by file stem among the files of kind `merged`, and corroborations among those of kind `corroboration`.
- `export_names` gives row `seq` the name `(batch_name(seq // AUDIT_FILE_EVENTS, "00000000"), seq % AUDIT_FILE_EVENTS)`, and the `k`-th entry of `merged_order + corroboration_order` the stem `f"{batch_name(k // MERGE_FILE_ENTRIES, '00000000')}-{k % MERGE_FILE_ENTRIES:06d}"`. `tree_files` with `names=None` uses it.
- `extend_names` keeps every name `names` holds for a row or entry the snapshot still has. With `seq` and `nonce` the two parts of `batch`, it gives the `k`-th audit row past `len(names.audit)` (`k` from 0) the name `(batch_name(seq + k // AUDIT_FILE_EVENTS, nonce), k % AUDIT_FILE_EVENTS)`, and the `k`-th entry with no stem (`k` counting from 0 through `merged_order` and then `corroboration_order`) the stem `f"{batch_name(seq + k // MERGE_FILE_ENTRIES, nonce)}-{k % MERGE_FILE_ENTRIES:06d}"`. So no audit file holds more than `AUDIT_FILE_EVENTS` rows, and a large batch (a restore) takes consecutive sequence numbers, which `next_sequence` then passes. `ValueError` when the snapshot holds fewer audit rows than `names`, or `batch` is not a batch name.
- `tree_files` raises `ValueError("the names do not fit the snapshot")` unless `names.audit` has one pair for each audit row, strictly increasing, and the stems of `merged_order`, and of `corroboration_order`, are each strictly increasing.
- A layout 1 tree (`audit/<six digits>.jsonl` with `seq`, `records/merge-order.json`, `records/erased.json`) is read as before. A tree that holds files of both forms is a `ValueError`.

**Unrelated scopes (decision 16).** Among the scopes a message or an audit row concerns, take the least kind (person, team, org, other). If exactly one scope has it, that is the home, as now. If two or more do, they are unrelated: a message goes to `person:<min(recipients)>` and an audit row to `person:<on_behalf_of or actor>`. `narrowest` itself is unchanged.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_layout.py — LAYOUT_PATHS takes the layout 2 paths: audit/[0-9]{12}-[0-9a-f]{8}\.jsonl
# under a scope directory or records/, records/merge-order/[0-9]{12}-[0-9a-f]{8}-[0-9]{6}\.json,
# records/erased/<_NAME>\.json and records/meta\.json, in place of the three layout 1 lines.
# _manifest's "layout" is LAYOUT. _audit_homes reads (batch, n) pairs and returns the row's
# index in snapshot order -> its file.
# _layout_one(snapshot) -> dict[str, str]: this module's own writer of a layout 1 tree: tree_files'
# output with its audit, merge-order, erased and meta files replaced by audit/<six digits>.jsonl
# lines of {"event", "seq"}, records/merge-order.json and records/erased.json.

# Existing tests, changed where they pin a layout 1 path:
#   test_a_tree_round_trips_a_snapshot: the 2,500-row snapshot gives exactly
#     records/audit/000000000000-00000000.jsonl, ...0001-00000000.jsonl and ...0002-00000000.jsonl,
#     of 1000, 1000 and 500 lines
#   test_scoped_records_sit_in_their_scope_directory: the slack_answer row citing A is a line of
#     scopes/team/platform/audit/000000000000-00000000.jsonl, the one citing F of
#     scopes/person/p1/audit/000000000000-00000000.jsonl, the put_key rows of
#     records/audit/000000000000-00000000.jsonl; every records/ path is under persons/, keys/,
#     tokens/, tombstones/, audit/, merge-order/ or erased/; a tree with one audit line removed,
#     or one line's n repeated, raises ValueError

def test_names_round_trip_with_the_snapshot() -> None:
    # snap = the seeded snapshot; names = extend_names(TreeNames(audit=[], merged={}), snap,
    #   batch_name(7, "0000abcd")); meta = TreeMeta(layout=2, embedding_model="fake-hash-v1",
    #   embedding_dimension=16, schema_version=SCHEMA_VERSION)
    # files = tree_files(snap, names=names, meta=meta)
    # snapshot_from(files) == snap; names_from(files) == names; meta_from(files) == meta
    # every audit file is named 000000000007-0000abcd.jsonl; next_sequence(names) == 8
    # next_sequence(TreeNames(audit=[], merged={})) == 1
    # every path matches LAYOUT_PATHS and every file is printable ASCII
    # tree_files(snap) == tree_files(snap, names=export_names(snap)); meta_from(tree_files(snap)) is None

def test_a_later_batch_keeps_every_earlier_name() -> None:
    # store seeded; names1 = extend_names(empty, snap1, batch_name(1, "aaaaaaaa"))
    # then one more merge and one unmerge of an earlier entry on the store; snap2
    # names2 = extend_names(names1, snap2, batch_name(2, "bbbbbbbb"))
    # names2.audit[: len(names1.audit)] == names1.audit; each new row is ("000000000002-bbbbbbbb", n)
    # the unmerged entry's id is not in names2.merged; every other earlier stem is unchanged;
    # the new entry's stem starts with "000000000002-bbbbbbbb-"
    # snapshot_from(tree_files(snap2, names=names2)) == snap2
    # extend_names(names2, snap1, ...) raises ValueError (fewer audit rows)

def test_a_large_batch_takes_consecutive_sequence_numbers(monkeypatch) -> None:
    # snap = a snapshot of 2,500 audit rows that name nothing
    # names = extend_names(TreeNames(audit=[], merged={}), snap, batch_name(5, "0000abcd"))
    # the audit names are 000000000005-0000abcd, ...0006-0000abcd and ...0007-0000abcd with 1000,
    #   1000 and 500 rows, n from 0 in each; next_sequence(names) == 8
    # snapshot_from(tree_files(snap, names=names)) == snap; no audit file has more than 1000 lines
    # with layout.MERGE_FILE_ENTRIES patched to 2: the seeded snapshot's new stems under
    #   batch_name(5, "0000abcd") are ...0005-0000abcd-000000, -000001, ...0006-0000abcd-000000, ...
    #   in order, and the tree round-trips

def test_names_that_do_not_fit_are_refused() -> None:
    # names with one audit pair missing, two pairs swapped, or two merged stems swapped:
    # each tree_files call raises ValueError("the names do not fit the snapshot")
    # batch_name(-1, "00000000"), batch_name(10**12, "00000000") and batch_name(1, "XYZ") raise ValueError

def test_a_layout_one_tree_still_reads() -> None:    # Decision 3
    # snap = the seeded snapshot; snapshot_from(_layout_one(snap)) == snap
    # a tree holding _layout_one's records/erased.json beside a records/erased/<n>.json raises
    # ValueError; so does one holding both audit forms
    # Manifest with "layout": 1 validates, and with "layout": 3 does not
    # meta_from of a tree whose records/meta.json has "layout": 3 raises OtherLayout; one whose
    #   meta.json is not JSON raises a ValueError that is not an OtherLayout

def test_check_files_refuses_what_a_load_refuses(monkeypatch) -> None:
    # files = tree_files(the seeded snapshot); check_files(files) passes, and so does
    #   check_files of any one of its files alone
    # an item file whose source captured_at is 0001-01-01T00:00:00+14:00 (tree_files of a snapshot
    #   holding it) raises ValueError; so does {"records/persons/x.json": "zebrafish"}
    # with layout.MAX_FILE_BYTES patched to 64, a file of 65 ASCII bytes raises ValueError

def test_a_record_of_two_unrelated_scopes_goes_to_a_person() -> None:   # decision 16
    # the seeded snapshot plus: a SENT message, recipients ["p2", "p1"], transport_ref
    #   "slack:D7:5", named_scopes ["team:finance", "team:platform"]; a second with
    #   named_scopes ["org:acme", "team:platform"]; an audit row, actor "p3", whose item_id is
    #   A (team:platform) and whose related_id is C (team:finance)
    # the first message is under scopes/person/p1/outbox/, the second under scopes/team/platform/outbox/
    # the audit row is a line of a file under scopes/person/p3/audit/
    # leaked = any("slack:D7:5" in text for path, text in files.items()
    #              if not path.startswith("scopes/person/p1/")); assert not leaked
    # found = any("slack:D7:5" in text for path, text in files.items()
    #             if path.startswith("scopes/person/p1/")); assert found
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement layout 2 in `layout.py`; set `layout=LAYOUT` in `archive.py` and `fallback.py`**

`LAYOUT` is declared `Final` (imported from `typing`) as the Interfaces block gives it; `archive.py`, `fallback.py` and Task 7's first `TreeMeta(layout=LAYOUT, ...)` then pass `mypy --strict` with no cast.

`names_from` and `snapshot_from` read the same files, so one private reader returns the records, the audit lines with their names, the merge-order entries with their stems, and the meta. A `RecursionError`, `KeyError` or `TypeError` from any new file becomes the same fixed `ValueError` as today, raised outside the handler. The module docstring's layout listing is updated.

- [ ] **Step 4: Run → PASS gate** (the archive, import, fallback, matrix and corpus tests pass unchanged)

- [ ] **Step 5: Bite check.** In a scratchpad copy of `layout.py`: (a) `extend_names` renaming every row to the new batch; `test_a_later_batch_keeps_every_earlier_name` fails. (b) the per-batch completeness check dropped; `test_scoped_records_sit_in_their_scope_directory` fails on the removed line. (c) the layout 1 branch dropped; `test_a_layout_one_tree_still_reads` fails. (d) `Homes._message` calling `narrowest` as before; `test_a_record_of_two_unrelated_scopes_goes_to_a_person` fails. (e) `check_files` without `check_times`; `test_check_files_refuses_what_a_load_refuses` fails on the item file.

- [ ] **Step 6: Commit**

```bash
git add core/hivewise_core/portable core/tests/test_layout.py
git commit -m "feat(portable): layout 2: audit rows a file per batch, merge order and erased ids a file per entry, records/meta.json"
```

---

### Task 3: The memory store loads a snapshot as its state

**Files:**
- Modify: `core/hivewise_core/memory_store.py`
- Test: `core/tests/test_memory_store.py`

**Interfaces:**
- Consumes: `StoreSnapshot`, `restore_checks`, `merged_in_order`, `KBMeta`; in the tests, `hivewise_core.store.SEARCH_MAX`.
- Produces, on `MemoryStore`:

```python
def load_state(self, snapshot: StoreSnapshot, *, meta: KBMeta,
               vectors: Mapping[str, Sequence[float]]) -> list[str]
    """Replace everything the store holds with `snapshot`'s records, as given, and its KBMeta
    with `meta`. It audits nothing and checks nothing but `restore_checks(snapshot, None)`
    with the erased ids left out (`snapshot.model_copy(update={"erased": []})`), then, for the
    erased ids, only restore_checks' own two rules on them: none listed twice ("restore refuses
    two records under one id") and none with a Person ("restore refuses an erased id that has a
    person record"). `erasable_ids` is not run: `delete_person` erases any id a Person had.
    An item's vector is `vectors[id]` when given; the claims of the others are embedded in
    one `embed` call, and their ids returned, sorted. The person an `acting_for` block acts
    for is kept. StoreError("load_state does not run inside a batch") inside one. A failure
    changes nothing."""
def vectors(self) -> dict[str, list[float]]     # every item's vector, by item id
```

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_memory_store.py — _seeded(clock) -> (MemoryStore, StoreSnapshot) by seed_everything
# class _Counting(FakeEmbedder): records every list of texts `embed` is given

def test_load_state_replaces_everything_and_audits_nothing() -> None:
    # source, snap = _seeded; target = a MemoryStore holding two inserted items and a person
    # embedded = target.load_state(snap, meta=source.get_meta(), vectors={})
    # target.snapshot() == snap  (so no audit row was added, and none of the target's is left)
    # embedded == sorted(item.core.id for item in snap.items)
    # same = target.get_meta() == source.get_meta(); assert same      (boolean first: it holds the secret)
    # target.merged_entries_by_key(<p1's key id>) == source.merged_entries_by_key(<the same>)
    # target.merged_sources_of_person("p2") == source.merged_sources_of_person("p2")
    # for each item: hits = target.search(SearchQuery(vector=source.vectors()[id], k=SEARCH_MAX,
    #   statuses=set(Status)), SOLO); next(h for h in hits if h.vector_rank == 1).item.core.id == id
    #   (statuses=set(Status): the default serves SERVABLE_STATUSES only; vector_rank, never
    #   hits[0], which trust and recency reorder)

def test_load_state_embeds_only_what_it_is_not_given() -> None:
    # embedder = _Counting(16); source seeded with it; known = source.vectors(); one id left out
    # target.load_state(snap, meta=..., vectors=<known without that id>) == [that id]
    # the target's embedder was called once, with exactly that item's claim
    # a vector given is used as it is: with vectors[x] = [1.0] + [0.0] * 15, the hit whose
    #   vector_rank == 1 in target.search(SearchQuery(vector=[1.0] + [0.0] * 15, k=SEARCH_MAX,
    #   statuses=set(Status)), SOLO) is x

def test_load_state_keeps_the_acting_person_and_refuses_a_batch() -> None:
    # with target.acting_for("p9"): target.load_state(...); target.append_audit(<a row with no
    #   on_behalf_of>); the row's on_behalf_of is "p9"
    # inside `with target.batch():` load_state raises StoreError("load_state does not run inside a batch")
    # a snapshot with one item twice: StoreError("restore refuses two records under one id"),
    #   and target.snapshot() is what it was
    # a snapshot whose erased ids hold "p" * 65 loads, and target.is_erased("p" * 65); one whose
    #   erased ids hold "p9" twice raises StoreError("restore refuses two records under one id");
    #   one whose erased "p1" has a Person raises StoreError("restore refuses an erased id that
    #   has a person record")
    # set(target.vectors()) == {item ids}; every vector has the embedder's dimension
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement `load_state` and `vectors`**

`load_state` builds the rows, votes, merge order and other containers as `restore` builds them (merged sources and corroborations through `merged_in_order`), in local variables, and assigns them at the end. It keeps no key, audit row or other record the store held, appends no audit row and does not read the clock.

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `memory_store.py`: (a) `load_state` appending a `restore` audit row; the first test fails. (b) `load_state` ignoring `vectors`; the second fails. (c) `load_state` assigning `_on_behalf_of = None`; the third fails. (d) `load_state` running `restore_checks(snapshot, None)` whole; the third fails on the 65-character id.

- [ ] **Step 6: Commit**

```bash
git add core/hivewise_core/memory_store.py core/tests/test_memory_store.py
git commit -m "feat(store): the memory store loads a snapshot as its state, auditing nothing"
```

---

### Task 4: The repository set: a batch is one staged commit in every repository it touches

**Files:**
- Create: `adapters/git/hivewise_git/repos.py`
- Test: `adapters/git/tests/test_git_repos.py`

**Interfaces:**
- Consumes: Task 1's `Git`, `GitError`, `ZERO`, `IDENTITY_NAME`, `IDENTITY_EMAIL`; Task 2's `hivewise_core.portable.layout.batch_name` (in the tests); the module `hivewise_core.portable.layout`, whose `MAX_FILE_BYTES` `read` reads from the module at each call (`layout.MAX_FILE_BYTES`, never imported by name); `StoreError`.
- Produces, in `hivewise_git.repos`:

```python
LOCAL = "local"
JOURNAL = "local/journal.json"
GENERATION = "local/generation"
SECRET = "local/secret"
SECRET_NEXT = "local/secret.next"
MAIN = "refs/heads/main"
STAGED = "refs/hivewise/staged"
DAMAGED = "the git store is damaged"
CANNOT_WRITE = "the git store could not write its files"
# The .git allowlist (ruling M5b2-R10-1); every pattern is matched with fullmatch
HEAD_TEXT = b"ref: refs/heads/main\n"
GIT_ENTRIES: Mapping[str, bool] = {"HEAD": False, "config": False, "packed-refs": False,
                                   "objects": True, "refs": True}       # name -> is a directory
REF_DIRS = frozenset({"refs", "refs/heads", "refs/tags", "refs/hivewise"})
REF_FILES = frozenset({MAIN, STAGED})
PACK_FILE = re.compile(r"pack-[0-9a-f]{40}\.(pack|idx|rev)")
CONFIG_LINE = re.compile(r"\[core\]|\t(repositoryformatversion = 0|bare = false"
                         r"|(filemode|logallrefupdates|ignorecase|precomposeunicode|symlinks) = (true|false))")
LEFTOVER = re.compile(r".+\.lock|gc\.pid|hivewise-marks|fast_import_crash_[0-9]+"
                      r"|pack-[0-9a-f]{40}\.keep|tmp_.+|\.tmp-.+")
TOP_LEFTOVER = re.compile(r"packed-refs\.new")   # a leftover at the top of .git only: git's packed-refs tempfile
PACK_LIMIT = 50   # packs a repository may hold after a batch (ruling M5b2-R18-1); _compact reads it from the module at each call

def repo_of(path: str) -> str        # "" for "records/..."; "scopes/<kind>/<n>" for a path under one; ValueError otherwise
def durable(target: int | Path, *, follow: bool = False) -> None   # the one sync (ruling M5b2-R12-1): an open
    # descriptor, or a path opened os.O_RDONLY | os.O_NOFOLLOW (os.O_RDONLY | os.O_DIRECTORY with follow=True)
    # and closed after; fcntl.fcntl(fd, fcntl.F_FULLFSYNC) when getattr(fcntl, "F_FULLFSYNC", None) is not
    # None at the call, else os.fsync(fd). follow=True is passed for the store's root and its parent only
class RepoSet:
    def __init__(self, root: Path, git: Git) -> None
    def repositories(self) -> list[Path]     # the root when it holds a .git, then every scopes/<kind>/<n> that does, sorted
    def read(self) -> dict[str, str]         # every file under records/ and scopes/, by tree path; StoreError(DAMAGED)
    def generation(self) -> int              # 0 when the file is missing
    def unborn(self, repo: str) -> bool      # repo as repo_of gives it; see "A repository the store did not make"
    def commit(self, name: str, writes: Mapping[str, str], deletes: Collection[str], *,
               at: datetime, secret: str | None = None) -> bool
    def recover(self) -> bool                # finish or undo an interrupted commit; whether there was one
    def _recover(self) -> Literal["staging", "moving"] | None   # recover's body: the phase of the journal it found
    def _write_file(self, path: str, text: str) -> None   # the one writer of a working-tree file: step 6 and recover call it
    def _write_journal(self, journal: Mapping[str, object]) -> None   # the one writer of the journal: steps 1 and 4 call it;
        # a temporary file in local/, durable, renamed over local/journal.json, then durable(local/), before it returns
    def _sync_git(self, repo: Path) -> None   # durable, in order, on repo/.git/objects/pack, every directory of repo/.git/objects
        # whose name fullmatches [0-9a-f]{2} at the call (lstat-checked real directories, sorted), repo/.git/objects,
        # every directory under repo/.git/refs (os.walk, links not followed), then repo/.git; objects/info is not synced (it stays empty)
    def _match_tip(self, repo: Path) -> bool  # make repo's files equal its branch tip's tree (empty when unborn); whether a file changed
    def _check_git(self, repo: Path) -> None  # StoreError(DAMAGED) unless repo/.git holds only the allowlist; no git call
    def _clear_leftovers(self, repo: Path) -> None   # delete every LEFTOVER and TOP_LEFTOVER file where the allowlist allows one, and every idx-less pack
    def _compact(self, repo: Path) -> bool   # commit step 9: the walk; when repo/.git/objects/pack holds more than PACK_LIMIT
        # names that fullmatch PACK_FILE and end in ".pack", _clear_leftovers, repack -a -d -q, _sync_git; whether it repacked
```

`__init__` makes `root` absolute with `Path(os.path.abspath(root))`, never `resolve()`. `recover()` is `self._recover() is not None`. `name` is a layout batch name. **The walk.** `_check_git` runs on open, inside the walk, before any git call, and again at the start of every rewrite clean-up (ruling M5b2-R10-1). The walk runs once per operation and repository, at the start of each operation that touches that repository (the root included): `unborn`, commit step 2 before that repository's first git call, step 6's writes and deletes, the staging clean-up, the rewrite clean-up (Task 5), `_compact`, `recover`, `read` and `repositories`. It does not run again between one operation's own git calls; the rewrite clean-up's own ref deletions cover anything written after its check. The path from `root` to the repository is walked one segment at a time: for the root repository `records` (when present), for a scope's `scopes`, `scopes/<kind>` and `scopes/<kind>/<n>`. Each segment must be a real directory by `lstat` (`S_ISDIR`, not a link); then its `.git` must be a real directory too (not a link, not a gitfile, not any other file), and pass `_check_git`. Anything else is `StoreError(DAMAGED)`. `_write_file` and a delete check every further segment of their path the same way (a missing one is made, 0700), so no write or delete follows a link. In `read()`, a link anywhere under `records/` or `scopes/`, a directory's included, is damage, never skipped. A repository directory with no `.git` is inited (step 2) only when it holds no file (no `read()` path whose `repo_of` names it); one that holds layout files and no `.git` is `StoreError(DAMAGED)`, in `read()` and in step 2. A clean-up runs git only in repositories that passed the walk. `read` and `recover` forget every branch tip the set remembered. `commit` returns False, doing nothing, when there is no write, no delete and no secret. A path of `writes` or `deletes` is a tree path whose every segment matches `[A-Za-z0-9_%~-][A-Za-z0-9_%~.-]*`; any other is a `ValueError` before anything is written.

**What a `.git` may hold** (`_check_git`; each entry by `lstat`, no link followed, the files read as `read` reads one, under `layout.MAX_FILE_BYTES`; an `OSError` is `StoreError(DAMAGED)` raised outside the handler). Every entry of `.git` is a `GIT_ENTRIES` name of its kind (a regular file, or a real directory) or a regular file whose name is a `LEFTOVER` or a `TOP_LEFTOVER`; `HEAD`, `config`, `objects` and `refs` are present. `HEAD`'s bytes are `HEAD_TEXT`. `config` ends in one LF and each of its lines is a `CONFIG_LINE`. `packed-refs`, when present, is a first line starting `# pack-refs with:` and then lines `<40 hex> <ref>` with `<ref>` in `REF_FILES`. Under `refs/`, every directory is in `REF_DIRS`, and every file is in `REF_FILES` and holds `[0-9a-f]{40}\n`, or is a `LEFTOVER`. Under `objects/`, every entry is a real directory: a two-hex-digit one (its loose objects are not listed), `pack` or `info`; `objects/info` holds nothing; `objects/pack` holds only regular files, each a `PACK_FILE` or a `LEFTOVER`; a `pack-<id>.pack` or `pack-<id>.rev` with no `pack-<id>.idx` beside it is allowed (git's `unlink_pack_path` unlinks the `.idx` first and fast-import renames the `.pack` first, so a git killed between the two leaves one). Anything else is `StoreError(DAMAGED)`. `_clear_leftovers` deletes every `LEFTOVER` file at the top of `.git`, in a `REF_DIRS` directory and in `objects/pack`; a `TOP_LEFTOVER` file at the top of `.git` (`packed-refs.new`, the file every gc and packed-ref deletion writes the new `packed-refs` into; git removes it on SIGTERM, not on SIGKILL); and in `objects/pack` every `pack-<id>.pack` and `pack-<id>.rev` with no `pack-<id>.idx` beside it (git cannot read such a pack, no gc removes it, and it may hold a removed text); no link is followed; the staging clean-up, `recover()`'s phase `moving`, Task 5's rewrite clean-up and `_compact` call it on each repository after its walk and before their first git call there, always under the exclusive lock. Nothing else the adapter runs deletes anything in a `.git` it did not make.

**A repository the store did not make.** `unborn(repo)` runs the walk, then: no `.git` (a missing directory has none), True; `refs/heads/main` born (`rev-parse -q --verify`), False; unborn, True only when `for-each-ref` prints nothing and `cat-file --batch-all-objects --batch-check` prints nothing, else `StoreError(DAMAGED)`. Git 2.54 still names a new repository's branch `master` when `init.defaultBranch` is unset, so a user's checkout has an unborn `main`; a ref or an object tells it from a repository a first batch inited, or one whose staging clean-up ran. `unborn` runs read-only git commands only.

**Errors from the file system.** Every `OSError` from `RepoSet`'s own file operations is raised as a `StoreError` outside the handler, so no `__cause__` or `__context__` holds a path: one while reading (`read`, the journal, `local/generation`) as `StoreError(DAMAGED)`; one while writing, renaming, deleting, making a directory or syncing (the journal, a working-tree file, `local/generation`, `local/secret.next`, `local/secret`, any `durable` call) as `StoreError(CANNOT_WRITE)`. The conversion is made where `commit` and `recover` call their file operations, so an `OSError` from `_write_file` itself is converted too.

**Durability** (ruling M5b2-R12-1; it replaces every separate fsync of rounds 6 and 9). `durable` is the only sync in `hivewise_git`: `_write_journal`, `_write_file`, `_sync_git`, steps 3, 6 and 8, `_match_tip` and Task 7's open call it, and nothing calls `os.fsync` directly. A file is made durable on its open descriptor before its rename, and then the directory it was renamed into. A directory made or removed makes its parent durable too. The store's root and its parent are synced with `follow=True`; every path below the root keeps `O_NOFOLLOW`. The ordering invariant, which the commit's step order below keeps: the `staging` journal is durable (file and `local/`) before the first git call after step 1; each repository step 2 inits has its `.git/HEAD`, `.git/config`, `.git` and its own directory durable before its `fast-import`; `local/secret.next` (file and `local/`) and then the `moving` journal (file and `local/`) are durable before step 5's first `update-ref`; `_sync_git` of every repository precedes step 6's first write; every file and directory of steps 6 to 8 is durable before the journal is removed; step 9's repack is followed by `_sync_git` of its repository; and `local/` is made durable once more after every removal of the journal, so a journal gone from disk means its batch was finished or undone. The journal, and every file `RepoSet` removes, is removed with `os.unlink` (or `Path.unlink`, which calls it), never `os.remove`.

**The commit, in order** (the caller holds the store's exclusive lock):

0. Before anything is written, for each touched repository whose tip is not remembered: `unborn(repo)`. Its `StoreError(DAMAGED)` leaves the disk as it was: no journal, no directory, no git command that writes.
1. Group the paths by `repo_of`. Write the journal through `_write_journal`: `{"phase": "staging", "batch": name, "repos": {<repo>: {"old": null, "new": null, "made": <bool>}}}`, durable with `local/` before step 2 starts. `made` is true for each repository that has no `.git` now (by `lstat`), so step 2 will init it; every later phase keeps it.
2. For each touched repository, sorted: create its directory and parents (mode 0700) when missing; if it has no `.git` and holds no file, `init -q --template= --ref-format=files --initial-branch=main --object-format=sha1` (the `.git` rules above), then `durable` its `.git/HEAD`, `.git/config`, `.git` and the repository's own directory (the root's with `follow=True`) before its `fast-import`. A staging failure removes what step 2 made (the clean-up below). Read `old`, its `refs/heads/main` (`rev-parse -q --verify`, status 1 means unborn), once, and remember it for later batches. Send this stream to `fast-import --quiet --done --force --export-marks=<repo>/.git/hivewise-marks`, then read the new commit from the marks file and delete the file:

   ```
   commit refs/hivewise/staged
   mark :1
   committer Hivewise <store@hivewise.invalid> <max(0, int(at.timestamp()))> +0000
   data <byte length of the message, its LF counted>
   batch <name>                     the message is "batch <name>\n": every commit message ends in one LF
   from <old>                       left out when the branch is unborn
   M 100644 inline <path>           one for each write, sorted; the path as the repository sees it
   data <byte length>
   <the file's UTF-8 bytes>
   D <path>                         one for each delete, sorted
   done
   ```

   A path in the root repository is the tree path (`records/...`); in a scope's repository it is the tree path without `scopes/<kind>/<n>/`.
3. If `secret` is given, write it to `local/secret.next` (0600, `O_EXCL`), `durable` on its descriptor, then `durable(local/)`. Then `_sync_git` each touched repository, and `durable` each directory step 2 made and its parent, so the batch's objects are durable before the journal names them.
4. Rewrite the journal through `_write_journal` with `"phase": "moving"` and each repository's `old` and `new`; it returns only once the journal and `local/` are durable. **From here the batch stands.**
5. For each repository: `update-ref --stdin` with `start`, `update refs/heads/main <new> <old or ZERO>`, `option no-deref`, `delete refs/hivewise/staged`, `prepare`, `commit`. Then `_sync_git` each repository, before any working-tree file is written.
6. Write each changed file under `<root>` (a temporary file named `<target name>.tmp-<8 hex>` in the target's own directory, so it is a valid segment that `read()` lists and `recover` deletes; `durable` on its descriptor, renamed in by `os.replace`, mode 0600, its directories 0700) and delete each removed one and every directory that leaves empty, never a `.git`; then `durable` each directory a file was renamed into or deleted from, and the parent of each directory made or removed (so `scopes/team/platform` when the batch made its `items/`, `records` and the root when it made `records/keys/`).
7. Rename `local/secret.next` over `local/secret` when it exists.
8. Raise `local/generation` by one (a temporary file, `durable`, renamed in), `durable(local/)` (which also makes step 7's rename durable), then remove the journal and `durable(local/)` again.
9. Compaction (ruling M5b2-R18-1): `_compact` each touched repository, sorted, still under the caller's lock. It adds no journal phase and changes no file, ref or generation: a repack killed at any point leaves extra or duplicate whole packs, `tmp_*` and `.tmp-*` files, or an idx-less old pack (measured), each within the allowlist and deleted by the next `_clear_leftovers`, and `core.fsync=all` makes the new pack durable before git deletes the old ones. A repack is plain (no prune flag, no `--cruft`), so it can only drop objects that are already unreachable.

**A failure.** In steps 1 to 4 (an `Exception`; no ref has moved): first, in every repository the journal marks `made`, remove its whole `.git` when one is there (the path's segments walked as real directories and `.git` itself `lstat`-checked as a real directory, but no `_check_git`, since an `init` cut short leaves a `.git` without `HEAD`, `config`, `objects` or `refs`; `shutil.rmtree`, which follows no link on POSIX), then its directory and each of its parents below the root that this leaves empty (never the root), then `durable` the parent of each directory removed; no gc and no `_match_tip` runs there, since it held no file and no commit before the batch. Then, in every other repository the journal lists that exists and passes the walk (the set `recover()` cleans: a fast-import that dies on a bad stream still ends its pack, so the repository it failed in holds the batch's blobs), `_clear_leftovers`, then delete the staging ref wherever it exists (`update-ref --no-deref -d refs/hivewise/staged`), run `reflog expire --expire=all --expire-unreachable=all --all` and `gc --prune=now --quiet`, then `_sync_git`; then remove `local/secret.next` and the journal, `durable(local/)`, and re-raise. `_clear_leftovers` removes a failed fast-import's `fast_import_crash_*` report (it quotes the stream) and `hivewise-marks`, every `objects/pack/*.keep` (a fast-import killed mid-run leaves one, gc never prunes a kept pack, and the adapter never keeps a pack), and every `*.lock`, `gc.pid`, `packed-refs.new`, temporary pack file and idx-less pack a killed git left: under the exclusive lock no git of the store runs, and a lock file would fail every later `update-ref` and `gc`, a `gc.pid` every later `gc`. In steps 5 to 8 (an `Exception`): call `_recover()` after the handler exits; the commit returns True only when the phase it returns is `"moving"`, and otherwise raises the step's error. In step 9 (an `Exception`; the journal is gone and the batch stands, decision 14): it propagates as raised, with no clean-up, and the next batch that touches that repository compacts it. A `BaseException` that is not an `Exception` (the tests' stand-in for a killed process) propagates untouched from every step and leaves the journal for the next open.

**`_match_tip(repo)`** makes the repository's files equal its branch tip's tree: read `ls-tree -r -z refs/heads/main` (an unborn branch, by `rev-parse -q --verify` status 1, is the empty tree), compare each file's git blob id (`hashlib.sha1(b"blob %d\0" % len(data) + data)`), fetch the blobs that differ through one `cat-file --batch`, write them through `_write_file` and delete every file the tree lacks and every directory that leaves empty, then `durable` each directory changed and the parent of each made or removed, as step 6 does. A repository's files are the `read()` paths whose `repo_of` names that repository (`records/**` for the root): it writes and deletes only among those, never under `scopes/` from the root, under `local/`, or under a `.git`. It returns whether it wrote or deleted a file.

**`recover`.** No journal: False. Phase `staging`: the clean-up of a failure in steps 1 to 3, for the repositories the journal lists that exist (each `made` one's `.git` removed, as there), except that before `local/secret.next` and the journal are removed it runs `_match_tip` on each of them that is not `made` and passed the walk and, when any returned True, raises `local/generation` as step 8 does. Under the ordering invariant no ref has moved in that phase and nothing changes; the match is the ruling's belt and braces, so a tip that moved under a `staging` journal never leaves a removed file on disk. Phase `moving`: first `_clear_leftovers` in each listed repository, after its walk; then for each repository, a branch at `new` is done, one at `old` is moved as in step 5, and any other value is `StoreError(DAMAGED)`; then `_sync_git` each listed repository; then `_match_tip` each listed repository; then steps 7 and 8. A journal that does not parse is `StoreError(DAMAGED)`, raised before any git call or delete. It parses only as a JSON object whose `phase` is `staging` or `moving`, whose `batch` fullmatches `layout.BATCH_NAME`, whose `repos` is an object each of whose keys is `""` or `scopes/<kind>/<n>` with each segment fullmatching the write-path segment rule `[A-Za-z0-9_%~-][A-Za-z0-9_%~.-]*` (so `.` and `..` are refused: every key is a value `repo_of` could return) and each of whose values holds `old` and `new`, each null or `[0-9a-f]{40}`, and `made`, a bool; and whose `rewrite`, when present (Task 5), is a bool.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_repos.py — fixtures: git; repos (RepoSet(tmp_path / "kb", git), its
# local/ directory made 0700); NAME1..NAME3 = batch_name(1..3, "0000abcd")
# _objects(git, repo) -> bytes: stdout of cat-file --batch-all-objects --batch
# _commits(git, repo) -> list[str]: rev-list refs/heads/main
# class _Crash(BaseException); class CrashingGit(Git): run raises `error` when when(count, repo, args) holds
# KEY = "records/keys/k1.json"; ITEM = "scopes/team/platform/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"
# _HAND_LEFT: (id, plant(git, repo, old)) pairs, one for each entry a hand-run git leaves, old being the
#   repository's head: commondir holding "../..\n"; worktrees/w1/HEAD, rebase-merge/orig-head,
#   rebase-apply/autostash, ORIG_HEAD, FETCH_HEAD and MERGE_HEAD, each holding old; HEAD holding old
#   (detached); hooks/reference-transaction, an executable script touching tmp_path / "hook-ran";
#   info/exclude; description; index (git.run(repo, "read-tree", old)); logs/refs/heads/main naming old;
#   refs/remotes/origin/HEAD (git.run(repo, "symbolic-ref", "refs/remotes/origin/HEAD", MAIN));
#   refs/tags/t and refs/heads/master at old (update-ref); f"{old} refs/tags/p\n" appended to packed-refs
#   (pack-refs --all first); objects/info/alternates naming another repository's objects directory;
#   config.worktree; "[gc]\n\trecentObjectsHook = echo <old>\n" appended to config
# _LEFTOVERS: (path under .git, bytes): gc.pid holding f"{os.getpid()} {socket.gethostname()}";
#   packed-refs.lock; refs/heads/main.lock; packed-refs.new holding
#   b"# pack-refs with: peeled fully-peeled sorted \n" + b"1" * 40 + b" refs/tags/x\n"; hivewise-marks;
#   fast_import_crash_4242 and objects/pack/tmp_pack_0000ab, each holding b"FORGOTTEN zebrafish claim\n"
# _save_pack(git, repo) -> dict[str, bytes]: git.run(repo, "gc", "--quiet"), then {name: bytes} of each
#   objects/pack/pack-<id>.pack and pack-<id>.rev it leaves
# _plant_orphan(repo, saved, pack_id=None) -> Path: writes each saved file back into objects/pack with no
#   .idx, under its own name or as pack-<pack_id>.pack/.rev; returns the .pack's path
# _idx_less(repo) -> list[str]: the names of every pack-<id>.pack or pack-<id>.rev under objects/pack
#   with no pack-<id>.idx beside it

def test_repo_of_maps_every_layout_path() -> None:
    # repo_of(KEY) == ""; repo_of(ITEM) == "scopes/team/platform"
    # "manifest.json", "scopes/team", "local/secret", "../x", "/abs", "" each raise ValueError

def test_a_batch_commits_once_in_every_repository_it_touches(repos, git) -> None:
    # repos.commit(NAME1, {KEY: "{}\n", ITEM: "claim one\n"}, [], at=T0) is True; repos.generation() == 1
    # repos.repositories() == [root, root / "scopes/team/platform"]; one commit in each
    # ls-tree -r --name-only main: root == ["records/keys/k1.json"];
    #   the scope's == ["items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"]
    # repos.read() == {KEY: "{}\n", ITEM: "claim one\n"}; each file is 0o600 and each directory 0o700
    # a second commit that writes only ITEM: the root still has one commit, the scope two, the
    #   second's parent the first; generation 2
    # repos.commit(NAME3, {}, [], at=T0) is False: generation 2, no journal, no new commit

def test_a_commit_holds_one_identity_and_no_text(repos, git) -> None:
    # after two batches, for every commit of every repository, by
    # log --format=%an <%ae>%x00%cn <%ce>%x00%at:
    #   author == committer == "Hivewise <store@hivewise.invalid>"; %at == int(at.timestamp())
    #   message = the text of `cat-file commit <id>` after its first blank line;
    #   re.fullmatch(r"batch [0-9]{12}-[0-9a-f]{8}\n", message)

def test_no_index_no_reflog_and_one_ref(repos, git, tmp_path, monkeypatch) -> None:
    # after three batches, in each repository: no .git/index, no .git/logs, no
    # .git/hivewise-marks; for-each-ref --format=%(refname) == ["refs/heads/main"]
    # no .git/hooks, .git/info or .git/description (no template was copied)
    # the allowlist is what git makes here: set(os.listdir(<repo>/.git)) == {"HEAD", "config", "objects", "refs"};
    #   .git/HEAD's bytes == HEAD_TEXT; every line of .git/config fullmatches CONFIG_LINE;
    #   .git/objects/info is absent or empty; repos._check_git(<repo>) returns None;
    #   git.run(<repo>, "rev-parse", "--show-ref-format").stdout == b"files\n"
    # git 3.0's default, which git 2.45 and later take from GIT_DEFAULT_REF_FORMAT: on a fresh root, with
    #   hivewise_git.git.git_environment patched to return the real one's dict plus
    #   GIT_DEFAULT_REF_FORMAT="reftable", commit(NAME1, {KEY: "{}\n", ITEM: "claim one\n"}, [], at=T0) is
    #   True; in each repository show-ref-format prints b"files\n", there is no .git/reftable, and
    #   _check_git returns None
    # positive control, under the same patch and the same git: scratch = tmp_path / "scratch" (made);
    #   git.run(scratch, "init", "-q", "--template=", "--initial-branch=main", "--object-format=sha1")
    #   (no --ref-format); git.run(scratch, "rev-parse", "--show-ref-format").stdout == b"reftable\n"

def test_a_delete_removes_the_file_and_its_empty_directory(repos, git) -> None:
    # write ITEM, then commit(NAME2, {}, [ITEM]): ITEM not in repos.read(); the items/ directory
    # is gone and the scope's .git is not; the branch's tree is empty; the scope still has 2 commits

def test_a_failure_while_staging_leaves_nothing(tmp_path, git) -> None:   # Review Focus 2
    # a first batch writing KEY and ITEM through a plain RepoSet (so the failing batch inits nothing);
    # before = (read(), each repository's commits, generation())
    # CrashingGit raising GitError("fast-import", 128) on the second fast-import of the batch:
    # commit(NAME2, {KEY: "zebrafish one\n", ITEM: "zebrafish two\n"}, []) raises GitError
    # (read(), commits, generation()) == before; no journal; no refs/hivewise/staged anywhere
    # held = any(b"zebrafish" in _objects(git, r) for r in repos.repositories()); assert not held
    # a failure in step 4, through a plain RepoSet whose _write_journal is patched to raise
    #   OSError on its second call (step 4's; the first is step 1's), the same batch:
    #   the commit raises StoreError whose str is CANNOT_WRITE; (read(), commits, generation())
    #   == before; no journal; no refs/hivewise/staged anywhere
    # positive control: the same batch through a plain RepoSet; then found is True

def test_a_crash_before_the_refs_move_is_rolled_back(tmp_path, git) -> None:   # Review Focus 2
    # CrashingGit raising _Crash on the second fast-import; pytest.raises(_Crash)
    # the journal exists with phase "staging"; RepoSet(root, git).recover() is True
    # state, objects and refs as in the test above; recover() again is False
    # an init cut short, on a fresh root whose first plain batch wrote only KEY: a CrashingGit raising
    #   _Crash on the init of scopes/team/platform, commit(NAME2, {KEY: "{}\n", ITEM: "claim\n"}, [], at=T0);
    #   the journal's phase is "staging", repos[""]["made"] is False and repos["scopes/team/platform"]["made"]
    #   is True; RepoSet(root, git).recover() is True; scopes/team/platform does not exist; the root's
    #   commits and read() are as before; a plain commit(NAME3, {ITEM: "claim\n"}, [], at=T0) is True and the
    #   scope has one commit
    # the same crash, then scopes/team/platform/.git/objects/ made by hand (0700), as an init killed
    #   part-way leaves it; positive control: repos._check_git(<the scope>) raises StoreError(DAMAGED);
    #   RepoSet(root, git).recover() is True; scopes/team/platform does not exist; the plain commit is True

def test_a_crash_between_two_ref_moves_is_rolled_forward(tmp_path, git) -> None:   # Review Focus 2
    # CrashingGit raising _Crash on the second update-ref: one branch moved, one not; the
    # journal's phase is "moving"; no file of the batch is written yet
    # RepoSet(root, git).recover() is True: both branches are at the batch's commits,
    # read() == the batch's result, generation rose by exactly one, no journal, no staging ref
    # a crash while the files are written instead (monkeypatch repos._write_file to raise
    # _Crash on its second call): recover() gives the same
    # a write cut short before its rename: os.replace in hivewise_git.repos patched to raise _Crash on
    #   its first call whose destination is under records/ or scopes/; the one file left beside its
    #   target, t, has re.fullmatch(r"(k1\.json|01ARZ3NDEKTSV4RRFFQ69G5FAV\.md)\.tmp-[0-9a-f]{8}", t.name);
    #   the patch removed, recover() is True, t is gone, and RepoSet(root, git).read() == the batch's result
    # the same after the crash on the second update-ref, with records/keys/k1.json.tmp-0000abcd planted
    #   holding '{"partial' (mode 0600): recover() is True, the file is gone, read() == the batch's result

def test_a_bad_stream_leaves_no_crash_report(tmp_path, git) -> None:
    # BAD = b"blob\nmark :1\ndata 15\nzebrafish blob\n\nnonsense\n" (a blob, then a bad command)
    # control, in a scratch repository: git.run(repo, "fast-import", "--quiet", "--done", stdin=BAD)
    #   raises GitError; found = any(p.name.startswith("fast_import_crash") for p in (repo / ".git").iterdir());
    #   assert found; in_objects = b"zebrafish" in _objects(git, repo); assert in_objects
    # first a plain RepoSet(root, git) (local/ made 0700): commit(NAME1, {ITEM: "claim\n"}, [], at=T0) is True,
    #   so the failing batch inits nothing and its journal marks no repository `made`
    # repos = RepoSet(root, <a CrashingGit that replaces the stdin of fast-import with BAD>):
    #   commit(NAME2, {ITEM: "zebrafish claim\n"}, [], at=T0) raises GitError
    # the scope's .git still exists, and len(_commits(git, root / "scopes/team/platform")) == 1
    # non_empty = repos.repositories() != []; assert non_empty
    # left = any(p.name.startswith("fast_import_crash") for p in root.rglob("*")); assert not left
    # held = any(b"zebrafish" in _objects(git, r) for r in repos.repositories()); assert not held
    # no .git/hivewise-marks in any repository

def test_a_repository_the_store_did_not_make_is_refused(tmp_path, git) -> None:   # Review Focus 1
    # scopes/team/platform holds only a .git: init -q --initial-branch=master, and one commit of the
    #   empty tree on refs/heads/master; before = (its for-each-ref, its cat-file
    #   --batch-all-objects --batch-check)
    # repos.commit(NAME1, {ITEM: "claim\n"}, [], at=T0) raises StoreError whose str is DAMAGED;
    #   before is unchanged; no journal; no root .git; repos.read() and repos.repositories() each raise
    #   StoreError whose str is DAMAGED (the walk's _check_git refuses that .git); generation() == 0
    # the same with a scope .git on an unborn main holding only refs/tags/t (to an empty-tree
    #   commit): the same refusal, and the same assertions
    # unborn main beside one object, in a .git the allowlist accepts: scopes/team/platform holds only a .git
    #   that `init -q --template= --ref-format=files --initial-branch=main --object-format=sha1` made, then one
    #   object by git.run(<scope>, "hash-object", "-w", "--stdin", stdin=b"planted\n"); before = its cat-file
    #   --batch-all-objects --batch-check (one line); control: repos._check_git(<scope>) returns None and its
    #   for-each-ref prints nothing; repos.commit(NAME1, {ITEM: "claim\n"}, [], at=T0) raises StoreError whose
    #   str is DAMAGED; its cat-file --batch-all-objects --batch-check == before; no journal
    # a scope .git that `init -q --template= --ref-format=files --initial-branch=main --object-format=sha1` made and nothing
    #   else: the commit is True
    # unborn("") is True on a root with no .git, and False after a batch that writes KEY

def test_a_relative_root_commits_where_it_is(tmp_path, git, monkeypatch) -> None:
    # monkeypatch.chdir(tmp_path); (tmp_path / "kb" / "local") made 0700
    # RepoSet(Path("kb"), git).commit(NAME1, {KEY: "{}\n"}, [], at=T0) is True
    # (tmp_path / "kb" / ".git").is_dir(); (tmp_path / "kb" / "kb").exists() is False

def test_a_batch_leaves_no_loose_object(repos, git) -> None:
    # three batches: NAME1 of KEY and ITEM, NAME2 of 50 files f"scopes/team/platform/items/{i:026d}.md" (i in range(50)), NAME3 deleting ITEM
    # in each repository: no entry of .git/objects fullmatches [0-9a-f]{2}; `count-objects -v` prints "count: 0";
    #   every .git/objects/pack file fullmatches PACK_FILE, and the scope's pack-*.pack files number 3
    #   (one a batch); fsck --strict --no-dangling exits 0

def test_many_batches_keep_few_packs(repos, git) -> None:   # ruling M5b2-R18-1
    # packs(repo) = the names in repo/.git/objects/pack that fullmatch PACK_FILE and end in ".pack"
    # 60 batches, batch i (1..60) commit(batch_name(i, "0000abcd"), {f"scopes/team/platform/items/{i:026d}.md":
    #   f"claim {i}\n"}, [], at=T0), each True; counts = len(packs(scope)) after each
    # max(counts) <= 50 (the literal, not PACK_LIMIT); counts[50] == 1 (batch 51, the first over the limit,
    #   repacked); counts[59] == 10
    # repos.read() == {each batch's path: its text}; len(_commits(git, scope)) == 60 and the tip is batch 60's
    #   commit; fsck --strict exits 0; `count-objects -v` prints "count: 0"
    # the allowlist holds: repos._check_git(scope) returns None; set(os.listdir(scope / ".git")) ==
    #   {"HEAD", "config", "objects", "refs"}; every name in .git/objects/pack fullmatches PACK_FILE;
    #   .git/objects/info is absent or empty
    # last, PACK_LIMIT == 50

def test_a_killed_compaction_reopens_whole(tmp_path, git, monkeypatch) -> None:   # ruling M5b2-R18-1
    # packs as above; monkeypatch.setattr(hivewise_git.repos, "PACK_LIMIT", 2); a fresh root each case
    # two plain batches writing one item file each (2 packs, no repack); expected = repos.read();
    #   tip = the scope's main; saved = the bytes of one pack-<id>.pack there
    # the third one-file batch, whose 3 packs start a repack, through RepoSet(root, <the case's Git>):
    # (a) before: a CrashingGit raising _Crash on its first "repack", before the real call; commit raises _Crash
    # (b) after: a CrashingGit whose run makes the real "repack" call and then raises _Crash (the new pack
    #   written, _sync_git not run); commit raises _Crash
    # (c) part-way: case (a)'s crash, then planted in the scope's objects/pack: tmp_pack_0000ab, tmp_idx_0000ab,
    #   tmp_rev_0000ab, f".tmp-4242-pack-{'cd' * 20}.pack" (each b"partial\n") and saved written back as
    #   f"pack-{'ab' * 20}.pack" with no .idx (an old pack whose .idx the repack had unlinked)
    # in each case, a fresh plain RepoSet(root, git): no journal; recover() is False; read() == expected plus
    #   the third batch's file; the scope's main is the third batch's commit, whose parent is tip;
    #   _check_git(scope) returns None; fsck --strict exits 0
    # then a plain fourth batch is True; len(packs(scope)) is 1 in (a) and (c), whose fourth batch repacks, and 2
    #   in (b); in (c) none of the planted names remains; every name in objects/pack fullmatches PACK_FILE;
    #   fsck --strict exits 0; read() holds all four files

def test_every_file_is_synced_before_the_journal_goes(tmp_path, git, monkeypatch) -> None:
    # events: one list. hivewise_git.repos.durable patched to append ("sync", ino) and then call the real
    #   one, ino being os.fstat(target).st_ino for a descriptor and os.lstat(target).st_ino for a path;
    #   os.unlink patched with the signature (path, *, dir_fd=None) to append ("unlink", str(path)) and then
    #   call the real os.unlink(path, dir_fd=dir_fd); _write_journal patched to append
    #   ("journal", journal["phase"]) before the real call; a Git subclass whose run appends
    #   ("git", args[0]) before the real run; repos = RepoSet(root, <that Git>), local/ made 0700
    # repos.commit(NAME1, {KEY: "{}\n", ITEM: "claim one\n"}, [], at=T0, secret=SYNTHETIC_SECRET)
    # ino(p) = os.lstat(root / p).st_ino after the commit ("" for the root; local/secret is the inode
    #   local/secret.next had, since step 7 renames it); ("sync", n) is written S(n) below
    # j = the index of ("unlink", str(root / JOURNAL)); synced = the inodes of the sync events before j
    # the inode of KEY, of ITEM, of each one's directory, of local/generation and of local/ are all in synced
    # in each repository: the inodes of .git/objects/pack and .git/objects are synced before
    #   ("journal", "moving"); the inode of .git/refs/heads and of .git is synced after that event and
    #   before the first sync of KEY's or ITEM's inode
    # a loose-object directory present at the batch is synced: after that commit, loose =
    #   git.run(<scope>, "hash-object", "-w", "--stdin", stdin=b"loose object\n").stdout.decode().strip();
    #   events cleared; repos.commit(NAME2, {"scopes/team/platform/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md": "claim two\n"}, [], at=T0): S(os.lstat(<scope>/.git/objects/
    #   <loose[:2]>).st_ino) is in events[:m2], m2 being the index of the one ("journal", "moving") in the
    #   cleared list (NAME2's)
    # in each repository (the root and scopes/team/platform, both inited by this batch): the inodes of
    #   .git/HEAD, .git/config and the repository's directory are synced before ("journal", "moving")
    # the same on a fresh root (local/ made 0700) whose batch writes only KEY, as a first open's batch does:
    #   S(ino(".git/HEAD")), S(ino(".git/config")) and S(ino("")) come before ("journal", "moving")
    # the ordering invariant (ruling M5b2-R12-1):
    #   s = the index of ("journal", "staging"); f = the index of the first ("git", _) after s;
    #     S(ino("local")) in events[s:f]
    #   m = the index of ("journal", "moving"); u = the index of the first ("git", "update-ref");
    #     m < u and S(ino("local")) in events[m:u]
    #   S(ino("local/secret")) in events[:m]
    #   last = the index of the last ("git", _); S(ino("scopes/team/platform")) (the parent of the items/
    #     the batch made), S(ino("records")) and S(ino("")) are in events[last:j]
    #   S(ino("local")) in events[j + 1:] (the journal's removal is durable)

def test_durable_flushes_the_drive_where_it_can(tmp_path, monkeypatch) -> None:
    # calls: one list; hivewise_git.repos.os.fsync and hivewise_git.repos.fcntl.fcntl patched to append
    #   ("fsync", os.fstat(fd).st_ino) and ("fcntl", os.fstat(fd).st_ino, cmd), returning None / 0
    # p = tmp_path / "f" (a file); with monkeypatch.context() as m: m.setattr(fcntl, "F_FULLFSYNC", 51,
    #   raising=False); durable(p); calls == [("fcntl", os.lstat(p).st_ino, 51)]; durable(tmp_path) the same
    #   for the directory
    # calls cleared; with monkeypatch.context() as m: m.delattr(fcntl, "F_FULLFSYNC", raising=False);
    #   durable(p); calls == [("fsync", os.lstat(p).st_ino)]
    # a descriptor: fd = os.open(p, os.O_RDONLY); durable(fd) syncs that inode and leaves fd open
    #   (os.fstat(fd) still succeeds)
    # a link: q = tmp_path / "q" a symlink to p; durable(q) raises OSError (O_NOFOLLOW)
    # a linked directory: d = tmp_path / "d" (made), l = tmp_path / "l" a symlink to d; durable(l) raises
    #   OSError; durable(l, follow=True) syncs os.lstat(d).st_ino

def test_recovery_makes_the_tree_equal_to_the_tip(tmp_path, git, monkeypatch) -> None:   # Review Focus 2
    # pytest.mark.parametrize("phase", ["staging", "moving"]); a fresh root each
    # batch 1 writes KEY and ITEM; journals = {}: _write_journal wrapped to store
    #   journals[journal["phase"]] = copy.deepcopy(dict(journal)) before the real call
    # batch 2: commit(NAME2, {}, [ITEM], at=T0) is True; tip = the scope's main
    # the state a lost journal rename leaves (refs moved, tree stale): ITEM's directory made 0700 and
    #   ITEM written back holding "FORGOTTEN zebrafish claim\n" (0600); RepoSet(root, git)._write_journal(
    #   journals[phase]); gen = generation()
    # positive control: stale = ITEM in RepoSet(root, git).read(); assert stale
    # fresh = RepoSet(root, git): fresh.recover() is True; ITEM not in fresh.read(); (root / ITEM).exists()
    #   is False and its items/ directory is gone; no journal; the scope's main == tip;
    #   fresh.generation() == gen + 1; fresh.recover() again is False

def test_a_file_error_quotes_no_path(tmp_path, git, monkeypatch) -> None:
    # repos._write_file patched to raise OSError(28, "x", "scopes/team/platform/items/zebrafish.md")
    # commit(NAME1, {ITEM: "claim\n"}, [], at=T0) raises StoreError e; str(e) == CANNOT_WRITE
    # quoted = "zebrafish" in str(e) or "zebrafish" in repr(e); assert not quoted
    # e.__cause__ is None and e.__context__ is None
    # the patch removed: RepoSet(root, git).recover() is True and read()[ITEM] == "claim\n"

def test_a_new_secret_lands_with_its_batch(tmp_path, git) -> None:
    # _secret_of(root) -> str starts with __tracebackhide__ = True
    # OTHER_SECRET = a second synthetic 64-hex module constant
    # every comparison is a bare boolean computed first, never an equality assert over a secret:
    #   same = hmac.compare_digest(_secret_of(root), SYNTHETIC_SECRET); assert same
    # commit(NAME1, {KEY: "{}\n"}, [], at=T0, secret=SYNTHETIC_SECRET): local/secret holds it (boolean),
    #   mode 0o600, no local/secret.next
    # a crash before the refs move, with OTHER_SECRET, after step 3: repos._write_journal patched to
    #   raise _Crash on its second call (step 4's); before recover(): local/secret.next exists and the
    #   journal's phase is "staging"; after RepoSet(root, git).recover(): local/secret.next is gone
    #   and local/secret still holds the first (boolean)
    # a crash after, then recover(): it holds OTHER_SECRET (boolean)
    # in_objects = any(SYNTHETIC_SECRET.encode() in _objects(git, r) for r in repositories); assert not in_objects
    # commit(NAME3, {}, [], at=T0, secret=SYNTHETIC_SECRET) is True (a secret alone is a batch)

def test_a_damaged_tree_is_a_fixed_phrase(tmp_path, git, monkeypatch) -> None:   # Review Focus 5
    # after one batch writing KEY and ITEM (so scopes/team exists), for each of: records/keys/x.json a symlink to a canary file holding
    # "zebrafish"; a FIFO there (under the timer guard); a file of b"\xff\xfe"; with
    # layout.MAX_FILE_BYTES patched to 64, a 65-byte file:
    #   read() raises StoreError e; str(e) == "the git store is damaged"; e.__cause__ is None
    #   quoted = "zebrafish" in str(e); assert not quoted
    # scopes/team/platform replaced by a symlink to a directory outside root holding a copy of
    #   its files and its .git: read() and repositories() raise the same StoreError
    # read() never returns a path under .git or local/
    # a journal.json holding "zebrafish nonsense": recover() raises the same StoreError
    # a journal.json {"phase": "staging", "batch": NAME1, "repos": {"scopes/team/../../../outside":
    #   {"old": null, "new": null, "made": true}}} (from root = tmp_path / "kb", three ".." reach tmp_path),
    #   outside being tmp_path / "outside", a repository
    #   git inited with one commit: recover() raises the same StoreError; every file under
    #   outside/.git has the bytes and the paths it had before
    # each of _HAND_LEFT (pytest.mark.parametrize over its ids, a fresh root each), planted in
    #   scopes/team/platform/.git after one batch writing KEY and ITEM; before = (each repository's head,
    #   read() before the plant): RepoSet(root, git).read() and repositories() raise StoreError(DAMAGED),
    #   e.__cause__ None; a commit writing ITEM through the RepoSet that made the first batch (its tips
    #   remembered) raises the same; heads unchanged; no journal; the planted entry is still there;
    #   (tmp_path / "hook-ran").exists() is False
    # _LEFTOVERS, planted in the repository whose ref did not move, after a two-repository batch killed by
    #   _Crash on its second update-ref, with _plant_orphan(r, saved, "ab" * 20) there too (saved =
    #   _save_pack(git, r) before the batch): RepoSet(root, git).read() returns; RepoSet(root, git).recover() is
    #   True; both branches are at the batch's commits; no _LEFTOVERS path and no orphan remains;
    #   _idx_less(r) == [] for every repository; in_git = any(b"zebrafish"
    #   in p.read_bytes() for r in repositories() for p in (r / ".git").rglob("*") if p.is_file());
    #   assert not in_git
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement `repos.py`** as the Interfaces block gives it. `read` opens each file as `layout._read_at` does, without following a link and without blocking, and refuses anything that is not a regular file.

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `repos.py`: (a) step 5 run for each repository straight after its own stage, before the others are staged; `test_a_failure_while_staging_leaves_nothing` fails. (b) the staging clean-up without the gc; the same test fails on the object probe. (c) `recover` treating phase `moving` as `staging`; `test_a_crash_between_two_ref_moves_is_rolled_forward` fails. (d) `fast_import_crash_[0-9]+` left out of the files `_clear_leftovers` deletes; `test_a_bad_stream_leaves_no_crash_report` fails. (e) `read` with plain `open`; `test_a_damaged_tree_is_a_fixed_phrase` fails on the link, and hangs on the FIFO until the timer fails it. (f) step 0 dropped; `test_a_repository_the_store_did_not_make_is_refused` fails on its case of an unborn `main` beside one object (the walk accepts that `.git`, and the commit returns True with the batch's objects in it). (g) the staging clean-up run only where a staging ref exists; `test_a_bad_stream_leaves_no_crash_report` fails on the object probe. (h) step 6's `recover()` called inside the handler; `test_a_file_error_quotes_no_path` fails on `__context__`. (i) the `abspath` in `__init__` dropped; `test_a_relative_root_commits_where_it_is` fails (`Git.run`'s `ValueError`). (j) a failure in step 4 handled as one in steps 5 to 8, and the commit returning True after any `_recover()`; `test_a_failure_while_staging_leaves_nothing` fails on its step-4 case (the commit returns True). (k) `_write_file` without its `durable` on the descriptor; `test_every_file_is_synced_before_the_journal_goes` fails. (l) the staging clean-up renaming `local/secret.next` over `local/secret` instead of removing it; `test_a_new_secret_lands_with_its_batch` fails on its crash before the refs move. (m) step 5's `_sync_git` dropped; `test_every_file_is_synced_before_the_journal_goes` fails on `.git/refs/heads`; step 3's dropped, the same test fails on `.git/objects`. (n) `--template=` dropped from step 2's `init`; `test_no_index_no_reflog_and_one_ref` fails on `.git/hooks`. (o) `_write_file`'s temporary file named with a leading dot (`.tmp-<8 hex>`); `test_a_crash_between_two_ref_moves_is_rolled_forward` fails on the left file's name. (p) `_check_git` cut down to the `GIT_ENTRIES` names alone (no `HEAD`, `config`, `refs/`, `packed-refs` or `objects/` rules); `test_a_damaged_tree_is_a_fixed_phrase` fails on its detached `HEAD`, `refs/tags/t`, `alternates` and `recentObjectsHook` cases. (q) `_clear_leftovers` dropped from `recover()`'s phase `moving`; the same test fails on its `_LEFTOVERS` case (`recover()` raises `GitError`: `update-ref` cannot take `refs/heads/main.lock`). (r) `--ref-format=files` dropped from step 2's `init`; `test_no_index_no_reflog_and_one_ref` fails on its `GIT_DEFAULT_REF_FORMAT` case (the commit's own `init` makes a `reftable` `.git`, which step 6's walk refuses: the commit raises `StoreError(DAMAGED)` instead of returning True). (s) the `durable(local/)` dropped from `_write_journal`; `test_every_file_is_synced_before_the_journal_goes` fails on its `staging` and `moving` assertions. (t) the parent of a made directory left out of step 6's `durable` calls; the same test fails on `scopes/team/platform`. (u) the moving journal's `durable(local/)` deferred until after step 5's `update-ref`s (the ruling's bite); the same test fails on `events[m:u]`. (v) step 3 without `durable` on `local/secret.next`; the same test fails on `local/secret`'s inode. (w) `durable` by `os.fsync` alone; `test_durable_flushes_the_drive_where_it_can` fails on its `F_FULLFSYNC` case. (x) `_match_tip` left out of `recover()`'s phase `staging`; `test_recovery_makes_the_tree_equal_to_the_tip` fails on its `staging` case (the forgotten file is still read). (y) `_match_tip` in phase `moving` without its deletes; the same test fails on its `moving` case. (z) step 2's `durable` of `.git/config` dropped; `test_every_file_is_synced_before_the_journal_goes` fails on the config inode, in the KEY-only case too. (aa) the staging clean-up treating a `made` repository as any other (its walk, `_clear_leftovers`, gc and `_match_tip`); `test_a_crash_before_the_refs_move_is_rolled_back` fails on its part-way `init` case (`recover()` raises `StoreError(DAMAGED)`). (ab) `follow` ignored by `durable`; `test_durable_flushes_the_drive_where_it_can` fails on its linked directory. (ac) the journal's key-shape check dropped; `test_a_damaged_tree_is_a_fixed_phrase` fails on its `scopes/team/../../../outside` case (the outside `.git` is removed). (ad) in a copy of `git.py`, `fastimport.unpackLimit=0` dropped from `GIT_OPTIONS`; `test_a_batch_leaves_no_loose_object` fails on the two-hex directories. (ae) `_sync_git` without the two-hex directories; `test_every_file_is_synced_before_the_journal_goes` fails on the hash-object directory. (af) `PACK_LIMIT` raised to `10**6` (the ruling's bite); `test_many_batches_keep_few_packs` fails on its count (60 packs). (ag) `_clear_leftovers` dropped from `_compact`; `test_a_killed_compaction_reopens_whole` fails on its case (c) (the planted `tmp_*` and `.tmp-*` files remain).

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/repos.py adapters/git/tests/test_git_repos.py
git commit -m "feat(git): a batch is one staged commit in every repository it touches, journalled"
```

---

### Task 5: The rewrite: one root commit, and nothing left of what was removed

**Files:**
- Modify: `adapters/git/hivewise_git/repos.py`
- Test: `adapters/git/tests/test_git_rewrite.py`

**Interfaces:**
- Consumes: Task 4's `RepoSet`.
- Produces: `RepoSet.commit(self, name, writes, deletes, *, at, secret=None, rewrite: bool = False) -> bool`. The journal gains `"rewrite": <bool>`.

**With `rewrite`,** in every repository the batch touches:
- In step 2, after the staged commit, make a root commit of its tree: `commit-tree <staged>^{tree} -m "rewrite <name>"` with `at=at` and no `-p`. That commit is the repository's `new`.
- After step 7 and before step 8 (so before the generation is raised and the journal removed), the rewrite clean-up, in each such repository: first the walk, whose `_check_git` refuses with `StoreError(DAMAGED)` a `.git` holding anything the allowlist does not name (so a detached `HEAD`, a linked worktree, a rebase's `orig-head` or `autostash`, an index, a reflog or another ref, each a reachability root for gc, never survives into a prune that would leave the removed text; the journal stays, and the rewrite finishes at the first `recover()` after that entry is removed); then `_clear_leftovers` (a `.keep` beside the pack that holds the removed blob goes, a `gc.pid` and a `packed-refs.new` a killed gc left, and an old pack whose `.idx` a killed repack had already unlinked: it holds the removed blob, and no gc sees it); then delete every ref but `refs/heads/main` (`for-each-ref --format=%(refname)`, then `update-ref --no-deref -d`), which covers a ref written between the check and the gc; then remove every directory under `.git/refs` that is empty and not in `REF_DIRS`, deepest first, each `lstat`-checked as a real directory and no link followed (git's `update-ref -d` removes a deleted loose ref's empty parents but spares every `refs/<x>/`, so deleting `refs/remotes/origin/HEAD` leaves an empty `refs/remotes/` that `_check_git` would refuse at every later open; measured on 2.54); then `reflog expire --expire=all --expire-unreachable=all --all` and `gc --prune=now --quiet`, then `_sync_git` (so the gc's unlinks, its `packed-refs` and the ref deletions are durable before the journal goes).
- `recover`, for a journal in phase `moving` with `rewrite` true, runs the same clean-up, gc and `_sync_git` in the same place: after the files are made equal to the branches' trees and after step 7, before step 8, so a crash in recovery's own gc leaves the journal for the next `recover()`.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_rewrite.py — the fixtures and helpers of test_git_repos.py (_HAND_LEFT,
# _LEFTOVERS, _save_pack, _plant_orphan and _idx_less among them), defined here
# _inflated(path) -> bytes: the concatenated output of zlib.decompressobj().decompress(data[i:]) at every
#   offset i of the file's bytes where it does not raise zlib.error (a pack's objects, read without its .idx)
# CLAIM = "scopes/team/platform/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"; OTHER = another item path
# in the same scope; KEY as before. The removed file's text is "FORGOTTEN zebrafish claim\n".

def test_a_rewrite_leaves_one_root_commit_and_no_old_object(repos, git) -> None:
    # batch 1 writes KEY, CLAIM and OTHER; batch 2 rewrites OTHER
    # control: found = b"zebrafish" in _objects(git, scope); assert found
    # batch 3: commit(NAME3, {}, [CLAIM], at=T0, rewrite=True)
    # held = b"zebrafish" in _objects(git, scope); assert not held
    # rev-list --count main == 1 in the scope; rev-list --parents -1 main is one id
    # the commit's message (the text of `cat-file commit <id>` after its first blank line)
    #   == f"rewrite {NAME3}\n", its identity and date as any batch's
    # read()[OTHER] is batch 2's text; the root repository, untouched by batch 3, still has its
    #   one commit and the same id
    # the allowlist is what the rewrite's gc makes: set(os.listdir(scope / ".git")) == {"HEAD", "config",
    #   "objects", "refs", "packed-refs"}; .git/objects/info is absent or empty; every name in
    #   .git/objects/pack fullmatches PACK_FILE; repos._check_git(scope) returns None; no entry of
    #   .git/objects fullmatches [0-9a-f]{2} (the gc packed the one loose object, commit-tree's root commit)

def test_packed_history_is_pruned_too(repos, git) -> None:
    # as above, with git.run(scope, "gc", "--quiet") between batch 2 and batch 3

def test_nothing_else_pins_a_removed_object(tmp_path, git) -> None:
    # batches 1 and 2 as in the first test, each part on a fresh root; old = the scope's head;
    # control in each part, before batch 3: found = b"zebrafish" in _objects(git, scope); assert found
    # refused: each of _HAND_LEFT (pytest.mark.parametrize over its ids) planted in the scope's .git:
    #   RepoSet(root, git).commit(NAME3, {}, [CLAIM], at=T0, rewrite=True) raises StoreError whose str is
    #   DAMAGED; the scope's main is still old; no journal; the planted entry is still there;
    #   (tmp_path / "hook-ran").exists() is False
    # cleaned: saved = _save_pack(git, scope) (so a pack and packed-refs exist); then every entry of
    #   _LEFTOVERS, a .keep beside the pack that holds the removed blob, and orphan =
    #   _plant_orphan(scope, saved, "ab" * 20); positive control: orphan exists and
    #   b"zebrafish" in _inflated(orphan); then
    #   commit(NAME3, {}, [CLAIM], at=T0, rewrite=True) is True; orphan does not exist; _idx_less(scope) == []; held = b"zebrafish" in _objects(git,
    #   scope); assert not held; in_git = any(b"zebrafish" in p.read_bytes() for p in
    #   (scope / ".git").rglob("*") if p.is_file()); assert not in_git; no .keep, tmp_ or .lock file and no
    #   gc.pid under the scope's .git
    # raced: a Git subclass whose run, on the rewrite clean-up's for-each-ref, first writes
    #   .git/refs/tags/t holding old and .git/refs/remotes/origin/HEAD holding "ref: refs/heads/main\n"
    #   (a hand-run git between the check and the gc), then makes the real call: the rewrite is True;
    #   held is False; RepoSet(root, git)._check_git(scope) returns None; set(os.listdir(scope / ".git" / "refs")) <=
    #   {"heads", "tags", "hivewise"}
    # after the cleaned and the raced parts: for-each-ref == ["refs/heads/main"]; rev-list --count
    # main == 1 and rev-list --parents -1 main is one id; read() == the files before batch 3 without CLAIM

def test_an_interrupted_rewrite_finishes_at_recovery(tmp_path, git) -> None:
    # control: found = b"zebrafish" in _objects(git, scope) before batch 3; assert found
    # CrashingGit raising _Crash on the gc of batch 3; RepoSet(root, git).recover() is True
    # held is False; one root commit; no journal
    # the same crash, then packed-refs.lock and refs/heads/main.lock planted in the scope's .git:
    # recover() is True; one root commit; no *.lock under the scope's .git
    # the same crash, then the scope's .git/gc.pid written as f"{os.getpid()} {socket.gethostname()}"
    #   (a live pid on this host, as a killed gc leaves it): recover() is True; one root commit;
    #   held is False
    # the same crash, then RepoSet(root, CrashingGit raising _Crash on its first gc).recover()
    #   raises _Crash; then RepoSet(root, git).recover() is True; held is False; no journal
    # the same crash, then packed-refs.new holding b"# pack-refs with: peeled fully-peeled sorted \n" +
    #   f"{old} refs/tags/x\n".encode() planted at the top of the scope's .git: recover() is True;
    #   held is False; packed-refs.new is gone
    # a repack killed between its unlinks: saved = _save_pack(git, scope) before batch 3 (its pack holds
    #   the claim); the same crash; then git.run(scope, "gc", "--quiet") (the new pack the killed repack
    #   wrote) and orphan = _plant_orphan(scope, saved) (the old .pack and .rev under their own names, the
    #   .idx gone); positive control: b"zebrafish" in _inflated(orphan); recover() is True; held is
    #   False; orphan does not exist; _idx_less(scope) == []
    # the same crash, then the scope's .git/rebase-merge/orig-head holding old: recover() raises
    #   StoreError whose str is DAMAGED; the journal and rebase-merge/ are still there; rebase-merge/
    #   removed by hand: recover() is True; held is False; no journal

def test_a_rewrite_is_synced_before_the_journal_goes(tmp_path, monkeypatch) -> None:
    # events: one list; a Git subclass whose run appends ("git", args[0]) and calls the real run;
    # hivewise_git.repos.durable and os.unlink patched as in test_every_file_is_synced_before_the_journal_goes
    # batches 1 and 2 as in the first test; batch 3 (commit(NAME3, {}, [CLAIM], at=T0, rewrite=True))
    #   through a RepoSet on that Git, with events cleared before it
    # g = the index of the last ("git", "gc"); j = the index of ("unlink", str(root / JOURNAL)); g < j
    # the inodes of the scope's .git, .git/refs/heads and .git/objects/pack are synced in events[g:j]

def test_a_rewrite_of_a_repository_left_empty(repos, git) -> None:
    # a scope with one file, removed with rewrite=True: one root commit whose tree is empty;
    # read() has no path of that scope; a later batch writing into it commits on top
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement the rewrite in `repos.py`**

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `repos.py`: (a) the gc skipped; the first test fails. (b) the root commit made with `-p <old>`; the first test fails on the count and the probe. (c) in a copy of `git.py`, `gc.writeCommitGraph=false` dropped from `GIT_OPTIONS`; the first test fails on `.git/objects/info` (the gc writes a commit-graph). (d) the rewrite clean-up's ref deletion dropped; `test_nothing_else_pins_a_removed_object` fails on its raced part's probe. (e) `recover` not finishing a rewrite; the fourth test fails. (f) `.lock` files left out of the files `_clear_leftovers` deletes; the fourth test fails on its planted locks (gc's `pack-refs` cannot take `packed-refs.lock`). (g) `gc.pid` left out of the files `_clear_leftovers` deletes; the fourth test fails on its planted `gc.pid` (gc refuses to run beside a live pid on this host: `recover()` raises `GitError`). (h) `GIT_ENTRIES` widened by one entry, `"rebase-merge": True`; `test_nothing_else_pins_a_removed_object` fails on its `rebase-merge` case (the rewrite runs, and the gc keeps the commit `orig-head` names). (i) `.keep` left out of `LEFTOVER`; the same test fails on its cleaned part (the `.keep` is refused as damage). (j) `--no-deref` dropped from the ref deletion; the same test fails on its raced part, because `main` is gone. (k) `recover`'s rewrite clean-up run after step 8; `test_an_interrupted_rewrite_finishes_at_recovery` fails on its crash in recovery's gc (the second `recover()` is False and the probe finds the text). (l) the `_sync_git` after the rewrite's gc dropped; `test_a_rewrite_is_synced_before_the_journal_goes` fails. (m) the idx-less rule dropped from `_clear_leftovers`; `test_nothing_else_pins_a_removed_object` fails on its cleaned part (the orphan survives the gc and still inflates to the claim). (n) `TOP_LEFTOVER` dropped from `_check_git`'s top-level names; `test_an_interrupted_rewrite_finishes_at_recovery` fails on its `packed-refs.new` case (`recover()` raises `StoreError(DAMAGED)`). (o) the removal of empty `refs/` directories dropped; `test_nothing_else_pins_a_removed_object` fails on its raced part (`read()` raises `StoreError(DAMAGED)` on the empty `refs/remotes/`).

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/repos.py adapters/git/tests/test_git_rewrite.py
git commit -m "feat(git): a removing batch rewrites history to one root commit and prunes the rest"
```

---

### Task 6: The vector index

**Files:**
- Create: `adapters/git/hivewise_git/index.py`
- Test: `adapters/git/tests/test_git_index.py`

**Interfaces:**
- Produces, in `hivewise_git.index`:

```python
INDEX_FAILED = "the git store's vector index could not be used"
def claim_tag(secret: str, claim: str) -> str
    # hmac.new(secret.encode(), b"hivewise-vector-v1\n" + claim.encode("utf-8", "surrogatepass"), sha256).hexdigest()
class VectorIndex:
    def __init__(self, path: Path, *, model_id: str, dimension: int) -> None
    def load(self, tags: Mapping[str, str]) -> dict[str, list[float]]
        # the stored vector of each id whose stored tag is tags[id]
    def replace(self, rows: Mapping[str, tuple[str, Sequence[float]]], *, keep: Collection[str]) -> None
        # store each id's (tag, vector), and delete every id not in `keep`; one transaction
    def close(self) -> None                  # idempotent: a second call does nothing
```

The file is created 0600. It is opened with `check_same_thread=False` (every use is under `GitStore`'s `RLock`, Task 8, and `VectorIndex` is never used without it) and `PRAGMA secure_delete = ON` and SQLite's default rollback journal, never WAL, which would keep deleted pages in a second file. A vector is `array("d", vector).tobytes()`. A file that SQLite cannot read, that lacks the tables, or that was written for another `model_id` or `dimension` is deleted and created empty. Every other `sqlite3.Error` or `OSError`, from that rebuild, `load` or `replace` (a file locked past SQLite's 5 s busy wait, a full disk), is `StoreError(INDEX_FAILED)`, raised outside the handler; a failed `replace` changes no row.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_index.py — SECRET = SYNTHETIC_SECRET; _tag(claim) starts with
# __tracebackhide__ = True and returns claim_tag(SECRET, claim)

def test_vectors_round_trip_exactly(tmp_path) -> None:
    # v = [0.1, 1 / 3, -2.5e-300, 1e300]; index.replace({"a": (_tag("x"), v)}, keep=["a"])
    # reopened: index.load({"a": _tag("x")}) == {"a": v}; load({"a": _tag("other")}) == {}
    # load({"b": _tag("x")}) == {}; the file's mode is 0o600

def test_replace_drops_what_is_not_kept(tmp_path) -> None:
    # a and b stored; replace({"c": ...}, keep=["a", "c"]); load of all three tags gives a and c only

def test_another_model_or_a_broken_file_starts_empty(tmp_path) -> None:
    # reopened with dimension + 1, or with another model_id: load gives {}; and it stores again
    # a file of 4096 random bytes, and a file that is a directory's worth of nothing (0 bytes): the same

def test_a_dropped_row_leaves_no_bytes(tmp_path) -> None:
    # v = a distinctive vector; replace({"a": (_tag("claim a"), v), "b": ...}, keep=["a", "b"]); close
    # control: found = _tag("claim a").encode() in file bytes and array("d", v).tobytes() in file bytes; assert found
    # reopen; replace({}, keep=["b"]); close
    # left = _tag("claim a").encode() in file bytes or array("d", v).tobytes() in file bytes; assert not left
    # held = SECRET.encode() in file bytes; assert not held

def test_a_locked_file_is_a_fixed_phrase(tmp_path) -> None:
    # a stored; a second sqlite3.connect(path) runs BEGIN EXCLUSIVE and holds it
    # index.replace({"b": ...}, keep=["a", "b"]) raises StoreError e; str(e) == INDEX_FAILED;
    #   e.__cause__ is None and e.__context__ is None
    # the second connection rolled back: load gives a only

def test_claim_tag_is_keyed() -> None:
    # 64 hex digits; differs for another secret and for another claim; is not
    # hashlib.sha256(b"claim a").hexdigest(); a claim holding a lone surrogate ("\ud800") gets a tag
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement `index.py`**

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `index.py`: (a) `secure_delete` left off; `test_a_dropped_row_leaves_no_bytes` fails (measured on SQLite 3.50.4). (b) `load` ignoring the tag; the first test fails. (c) vectors stored as `array("f")`; the first test fails on `1 / 3`. (d) `replace` letting `sqlite3.OperationalError` through; `test_a_locked_file_is_a_fixed_phrase` fails.

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/index.py adapters/git/tests/test_git_index.py
git commit -m "feat(git): a local vector index, keyed by a keyed tag, that forgets what it drops"
```

---

### Task 7: `GitStore`, in one process

**Files:**
- Create: `adapters/git/hivewise_git/store.py`
- Test: `adapters/git/tests/test_git_store.py`

**Interfaces:**
- Consumes: Task 1's `Git`; Task 2's `LAYOUT`, `TreeMeta`, `TreeNames`, `OtherLayout`, `batch_name`, `next_sequence`, `extend_names`, `tree_files`, `snapshot_from`, `names_from`, `meta_from`; Task 3's `MemoryStore.load_state` and `vectors`; Task 5's `RepoSet` (with Task 4's `unborn`, and `_check_git` in the tests) and `DAMAGED`, `CANNOT_WRITE`, `SECRET`, `durable`; Task 6's `VectorIndex`, `claim_tag` and `INDEX_FAILED`; the module `hivewise_core.portable.layout`, whose `check_files` and `MAX_FILE_BYTES` are read from the module at each call; `hivewise_core.store.Store`, `StoreSnapshot`, `Capabilities`, `Clock`, `SEARCH_MAX` (tests), `RESTORE_NEEDS_AN_EMPTY_STORE`, `KB_SECRET_PATTERN`; `records.KBMeta`; `errors.StoreError`, `EmbedderMismatch`; `models.Embedder`; `schema.SCHEMA_VERSION`.
- Produces, in `hivewise_git.store`:

```python
OTHER_LAYOUT = "the git store was written in another layout; move it with kb export and kb import --restore"
EMBEDDER_MISMATCH = "the git store was built with another embedder; re-embed before switching models"
CANNOT_HOLD = "the git store cannot hold this write"
class GitStore:
    def __init__(self, root: Path, embedder: Embedder, *, clock: Clock | None = None,
                 git: Git | None = None) -> None
    # every method and property of hivewise_core.store.Store, with its signature
if TYPE_CHECKING:
    def _is_a_store(store: GitStore) -> Store: return store
```

**How it works.**
- **State.** `self._state` is a `MemoryStore(embedder, clock=clock)`. `self._files` is the tree as the working tree holds it, `self._names` its `TreeNames`, `self._repos` a `RepoSet`, `self._index` a `VectorIndex`.
- **Open,** in order. (0) `root = Path(os.path.abspath(root))`, never `resolve()`. (1) `git` defaults to `Git(root / "local" / "home")`; `check_version()`, before anything is made (`git version` needs no home). (2) A `root` that exists and is not a directory is `StoreError("the git store's path is not a directory")`; make `root` (0700) when missing, then `durable(root.parent, follow=True)` (`hivewise_git.repos.durable`, the one sync; the root and its parent sit above the walk and may be links). (3) When `root/local` is missing, a root holding a `.git` is `StoreError(DAMAGED)`, raised before anything is written: the store makes `local/` before the root's `.git`, so such a `.git` is a checkout the store did not make. `.git` is looked for before `local/`, so a first open running at once in another process never trips this. (4) Make `root/local` (0700) when missing, then `durable(root, follow=True)`. (5) `recover()`. A root or scope directory that holds layout files and no `.git`, or whose `.git` is not a real directory or holds anything the allowlist does not name, is `StoreError(DAMAGED)` from `read()` (Task 4's `.git` rules and `_check_git`), so a root is made only when it holds no file. (6) If `repos.unborn("")` (after `recover()`, so a first open that died is accepted: its journal marks the root `made`, and its staging clean-up removes the root's `.git`; a root `.git` holding either, such as a checkout on `master` that has a `local/` directory of its own, is `StoreError(DAMAGED)`) and `read()` returns no file: commit `batch_name(0, <nonce>)` with one write, `records/meta.json`, a `TreeMeta` of this embedder and `SCHEMA_VERSION`, passing `secret=secrets.token_hex(32)` unless `local/secret` exists, so the commit's step 2 makes the root's `.git` before its step 3 writes the secret. (7) Load. An `OSError` from the open's own file operations is raised outside the handler, as `StoreError(DAMAGED)` when reading `local/secret` and `StoreError(CANNOT_WRITE)` when making `root` or `local/`.
- **Load.** `files = repos.read()`. `meta_from(files)` runs first: an `OtherLayout` is `StoreError(OTHER_LAYOUT)`, with `OTHER_LAYOUT = "the git store was written in another layout; move it with kb export and kb import --restore"` in `hivewise_git.store` (Decision 3). Then `meta_from(files)` None, or any other `ValueError` from `snapshot_from`, `names_from` or `meta_from`, is `StoreError(DAMAGED)`, raised outside the handler. A meta whose model or dimension is not the embedder's is `EmbedderMismatch(EMBEDDER_MISMATCH)`, with `EMBEDDER_MISMATCH = "the git store was built with another embedder; re-embed before switching models"` in `hivewise_git.store`: fixed words, quoting nothing `meta.json` holds. The secret is read from `local/secret` and must match `KB_SECRET_PATTERN`, else `StoreError(DAMAGED)`. Only then, at the first load, is `self._index = VectorIndex(root / "local" / "vectors.sqlite", model_id=embedder.model_id, dimension=embedder.dimension)` opened: it deletes a file written for another model or dimension, so an open refused by the meta check must never reach it. Then `state.load_state(snapshot, meta=KBMeta(...), vectors=index.load({id: claim_tag(secret, claim)}))`, and `index.replace` with the vectors of the ids it embedded, keeping every item id.
- **A read** calls the memory store's method of the same name.
- **A mutating call outside a batch is its own batch.** `batch()` enters `state.batch()`, yields, and on a clean exit commits: `snapshot = state.snapshot()`; `name = batch_name(next_sequence(names), secrets.token_hex(4))`; `names = extend_names(names, snapshot, name)`; `after = tree_files(snapshot, names=names, meta=<the tree meta>)`; the writes are every path whose text differs from `self._files`, the deletes every path `self._files` has and `after` lacks; `layout.check_files({path: after[path] for path in writes})` runs next, and its `ValueError` is `StoreError(CANNOT_HOLD)`, `CANNOT_HOLD = "the git store cannot hold this write"` in `hivewise_git.store`, raised outside the handler before anything on disk changes, so the memory store rolls back, the disk holds nothing of the batch and no reload follows (SQLite refuses such a write too); before the commit, `index.replace({}, keep=<the item ids of snapshot, less those whose item file is among the writes>)` drops the rows of every item the batch removed or changed, an edited claim's included (a row dropped for a batch that then fails is only re-embedded at a later load); then `repos.commit(name, writes, deletes, at=clock())`. If that returns True, `self._files = after`, `self._names = names`, and the index takes the vectors of the items whose file was written and keeps every item id. Nothing after that True may raise into `state.batch()`, which would roll the memory store back behind a committed disk: a `StoreError(INDEX_FAILED)` from that index update is caught and dropped, since a row it did not write was dropped before the commit and is re-embedded at the next load. A failure of the drop before the commit is that `StoreError`, raised before anything on disk changes. A batch that changes no file commits nothing (decision 19).
- **A failed commit** leaves the block as an exception, so the memory store rolls back; then the store loads again from disk (after `recover()`), since the batch may stand (decision 14). The reload runs on an `Exception` only: a `BaseException` propagates untouched after the memory store's own rollback and leaves the journal for the next open.
- **`restore`** refuses inside a batch as the memory store does, calls `state.restore(...)`, and commits with `secret=secret`; on an `Exception` it loads again from disk.
- **Delegation.** Each protocol method is one class attribute, `put_candidate = _write(MemoryStore.put_candidate)` or `get = _read(MemoryStore.get)`, where `_write` and `_read` are `ParamSpec` wrappers typed `Callable[Concatenate[MemoryStore, P], R] -> Callable[Concatenate[GitStore, P], R]` (verified under strict mypy). Each wrapper carries `mutates`, True from `_write` and False from `_read`, set with `setattr`. A `_write` inside the store's own open batch passes straight through. `batch`, `acting_for` (the memory store's), `restore`, `close` and `capabilities` are written out. `capabilities` is `Capabilities(vector_search=True, row_level_security=False, history_rewrite=False)` until Task 9.
- **The mutating methods** (`_write`): `put_candidate`, `edit_candidate`, `discard_candidate`, `approve`, `insert`, `merge`, `unmerge`, `update_state`, `link`, `unlink`, `update_question`, `forget`, `delete_vote`, `delete_notices_to`, `delete_person`, `mark_erased`, `delete_key`, `set_cursor`, `append_audit`, `put_tombstone`, `put_person`, `put_key`, `revoke_key`, `put_token`, `revoke_token`, `open_dispute`, `update_dispute`, `close_dispute`, `record_vote`, `clear_votes`, `put_notice`, `dismiss_notice`, `delete_notices_for`, `put_source_state`, `put_message`, `put_needs_review`, `delete_needs_review`, `delete_item`. Every other protocol method is a `_read`.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_store.py
# _opened(tmp_path, embedder, clock, **kw) -> GitStore(tmp_path / "kb", embedder, clock=clock, **kw)
# _objects, _commits, _Crash, CrashingGit, _HAND_LEFT, _LEFTOVERS, _save_pack, _plant_orphan and _idx_less
# as in test_git_repos.py, defined here
# module-level fixtures, defined here (StoreContract's serve only its own class): git (Git(tmp_path / "home")),
#   embedder (FakeEmbedder(16)), clock (FakeClock())
# _every_object(store_root, git) -> bytes: _objects of every repository of RepoSet(root, git)
# _adapter_repo(git, path, files) -> None: a repository made as the adapter makes one, and nothing else: path
#   made 0700; git.run(path, "init", "-q", "--template=", "--ref-format=files", "--initial-branch=main",
#   "--object-format=sha1"); one commit on main holding files ({repository path: text}), by Task 4's step 2
#   fast-import stream and its step 5 update-ref --stdin; control: RepoSet(root, git)._check_git(path) returns None

class TestGitStore(StoreContract):
    @pytest.fixture
    def store(self, embedder: FakeEmbedder, clock: FakeClock, tmp_path: Path) -> Iterator[Store]:
        store = GitStore(tmp_path / "kb", embedder, clock=clock)
        yield store
        store.close()

def test_every_store_method_is_served() -> None:
    # every public name of hivewise_core.store.Store (its functions and its property) is an
    # attribute of GitStore; and the names whose wrapper has `mutates` True are exactly the
    # 38 listed above, every other wrapped name having `mutates` False

def test_reopen_sees_the_same_store(tmp_path) -> None:
    # embedder = a counting FakeEmbedder(16); store seeded by seed_everything; snap = snapshot();
    # same_meta read before close; close; calls reset; reopened = _opened(...)
    # reopened.snapshot() == snap; the meta is the same (boolean first)
    # the embedder was not called at the reopen (the vector index answered)
    # for three items: hits = reopened.search(SearchQuery(vector=<its vector>, k=SEARCH_MAX,
    #   statuses=set(Status)), SOLO); next(h for h in hits if h.vector_rank == 1).item.core.id == id
    # with local/vectors.sqlite deleted: a reopen embeds every claim, once each, and searches alike

def test_the_working_tree_is_the_layout(tmp_path, git) -> None:
    # after seed_everything: files = RepoSet(root, git).read()
    # snapshot_from(files) == store.snapshot()
    # files == tree_files(store.snapshot(), names=names_from(files), meta=meta_from(files))
    # meta_from(files) == TreeMeta(layout=2, embedding_model="fake-hash-v1", embedding_dimension=16,
    #   schema_version=SCHEMA_VERSION)
    # every scopes/<kind>/<n> directory that holds a file holds a .git, and the root holds one
    # no path of the root repository's tree starts with "scopes/", and no scope's tree holds "records/"

def test_a_batch_is_one_commit_in_each_repository_it_touches(tmp_path, git) -> None:
    # before = commits of the root and of scopes/team/platform
    # with store.batch(): insert an item in team:platform; put_person(BOB_PERSON, actor="admin")
    # each of the two has exactly one more commit; no other repository changed
    # a batch that raises RuntimeError after an insert: no head moved, RepoSet.read() is what it
    # was, the item is not in the store
    # `with store.batch(): pass`: no commit, and RepoSet.generation() unchanged

def test_a_discarded_candidate_put_back_reopens(tmp_path, git) -> None:   # M5b's required test
    # put_candidate(c) by ALICE in team:platform; discard_candidate(c.core.id, actor="p1");
    # put_candidate(c) again; close; reopen: it opens, and get(c.core.id, SOLO) is the candidate
    # keys = every (batch name, n) of every audit file of every repository; len(keys) == len(set(keys))
    #   == len(reopened.query_audit())

def test_a_large_restore_keeps_every_audit_file_small(tmp_path) -> None:
    # a snapshot of 2,500 audit rows that name nothing, restored into a fresh GitStore; snap = its
    # snapshot(); closed and reopened: reopened.snapshot() == snap, and every audit file of every
    # repository holds at most 1000 lines

def test_an_embedder_of_another_model_is_refused(tmp_path) -> None:
    # a store made with FakeEmbedder(16), closed; before = the bytes of local/vectors.sqlite
    # GitStore(root, FakeEmbedder(32)) raises EmbedderMismatch whose str is EMBEDDER_MISMATCH;
    #   the bytes of local/vectors.sqlite == before
    # records/meta.json rewritten with embedding_model "zebrafish\u0007model": the open raises
    #   EmbedderMismatch; quoted = "zebrafish" in str(e); assert not quoted

def test_a_write_the_load_would_refuse_is_refused(tmp_path, monkeypatch) -> None:
    # each case is refused before the commit, or the store reopens:
    # put_candidate of a candidate whose source captured_at is 0001-01-01T00:00:00+14:00 raises
    #   StoreError whose str is CANNOT_HOLD; get(<its id>, SOLO) is None; (heads, file hash)
    #   unchanged; a reopen opens
    # with layout.MAX_FILE_BYTES patched to 512 on a fresh store: insert of an item whose file is
    #   over 512 bytes raises StoreError(CANNOT_HOLD), nothing committed; a reopen opens
    # put_person of a Person whose person_id is "p" * 65, then delete_person of it (actor "admin"):
    #   both succeed; close; the reopen opens and is_erased("p" * 65)

def test_the_secret_is_a_file_beside_the_repositories(tmp_path, git) -> None:
    # _secret(root) -> str starts with __tracebackhide__ = True
    # local/secret is 0o600 and matches KB_SECRET_PATTERN (boolean); it is the store's get_meta().secret (boolean)
    # after seed_everything: held = _secret(root).encode() in _every_object(root, git); assert not held
    # in_tree = any(_secret(root) in text for text in RepoSet(root, git).read().values()); assert not in_tree
    # control: a tombstone's keyed_hash, from snapshot().tombstones, is in _every_object

def test_a_damaged_tree_fails_closed(tmp_path, git) -> None:   # Review Focus 5
    # a seeded store, closed; before = (each repository's head, a hash of every file under root but local/)
    # for each of: an item file replaced by "zebrafish nonsense\n"; a records/persons file
    # replaced by a symlink; an extra records/persons/x.txt; records/meta.json removed;
    # local/secret replaced by "zebrafish":
    #   GitStore(root, embedder) raises StoreError e; str(e) == "the git store is damaged"
    #   quoted = "zebrafish" in str(e); assert not quoted; e.__cause__ is None
    #   (heads, file hash) == before
    # also, each with (heads of the repositories left, file hash) == before; every outside repository below
    #   is made by _adapter_repo under tmp_path (so only the link, gitfile or commondir is what the walk refuses):
    #   scopes/team/platform/.git removed; the root's .git removed;
    #   scopes/team/platform/.git replaced by a symlink to an outside repository's .git, and by a
    #   file "gitdir: <outside>/.git\n" (outside = _adapter_repo(git, tmp_path / "outside", {"a.md": "a\n"})):
    #   the open, and a write to that scope through a GitStore opened before the change, raise
    #   StoreError("the git store is damaged"); the outside repository's for-each-ref and
    #   cat-file --batch-all-objects --batch-check are unchanged
    #   scopes/team/platform itself replaced by a symlink to an outside repository's working
    #   directory (made by _adapter_repo, its working directory holding the one file its commit holds: a valid
    #   layout file, a copy of one of the seeded scope's item files at the same items/ path): the open; a write to that scope through a GitStore opened
    #   before the change; and RepoSet(root, git).recover() over a hand-written journal in phase
    #   "moving" that lists scopes/team/platform: each raises StoreError("the git store is
    #   damaged"), and the outside repository's for-each-ref, cat-file --batch-all-objects
    #   --batch-check and files are unchanged
    #   scopes/team/platform/.git/commondir written to name an outside repository's .git (one commit on
    #   main): the open, and a write to that scope through a GitStore opened before the change, each raise
    #   StoreError("the git store is damaged"); the outside repository's for-each-ref, cat-file
    #   --batch-all-objects --batch-check and files are unchanged
    # each of _HAND_LEFT (pytest.mark.parametrize over its ids) in scopes/team/platform/.git, with
    #   (heads, file hash) taken after the plant: GitStore(root, embedder) raises StoreError whose str is
    #   "the git store is damaged"; (heads, file hash) unchanged; the planted entry is still there
    # a two-repository batch killed by _Crash on its second update-ref, then _LEFTOVERS and
    #   _plant_orphan(r, saved, "ab" * 20) (saved = _save_pack(git, r) before the batch) planted in the
    #   repository r whose ref did not move: GitStore(root, embedder) opens and holds both of the batch's
    #   writes; no _LEFTOVERS path and no orphan remains; _idx_less(r) == []; every repository passes
    #   RepoSet(root, git)._check_git
    # records/meta.json with "layout": 3: StoreError whose str is OTHER_LAYOUT, __cause__ None,
    #   (heads, file hash) unchanged
    # a root that is a regular file: StoreError("the git store's path is not a directory")
    # a root that is a repository the store did not make (Review Focus 1): init -q
    #   --initial-branch=master, README.md holding "readme zebrafish\n" in its working tree and in
    #   one commit on refs/heads/master (hash-object -w --stdin, mktree, commit-tree, update-ref);
    #   before = (for-each-ref, cat-file --batch-all-objects --batch-check, a hash of every file
    #   under root): GitStore(root, embedder) raises StoreError whose str is "the git store is
    #   damaged", __cause__ None; the three are unchanged; (root / "local").exists() is False
    #   the same repository with an empty root/local directory made first: the same error, and the
    #   three unchanged for every path outside local/

def test_a_linked_root_or_parent_opens(tmp_path, embedder, clock) -> None:
    # pytest.mark.parametrize("linked", ["parent", "root"]); real = tmp_path / "real" (made 0700)
    # "parent": (tmp_path / "link") a symlink to real; root = tmp_path / "link" / "kb" (missing)
    # "root": real / "kb" made 0700; root = tmp_path / "kb-link", a symlink to real / "kb"
    # store = GitStore(root, embedder, clock=clock) opens; store.insert(<an item in team:platform>), a
    #   scope no batch made yet; close; GitStore(root, embedder, clock=clock).get(<its id>, SOLO) is the item
    # (real / "kb" / "scopes" / "team" / "platform" / ".git").is_dir()

def test_an_old_git_writes_nothing(tmp_path) -> None:   # Review Focus 4
    # fake = an executable printing "git version 2.39.5"
    # GitStore(tmp_path / "kb", embedder, git=Git(tmp_path / "home", executable=fake)) raises
    #   ConfigError whose str is "the git store needs git 2.54 or newer"; (tmp_path / "kb").exists() is False

def test_an_index_failure_after_the_commit_keeps_the_batch(tmp_path, monkeypatch) -> None:
    # an opened store; store._index.replace patched to raise StoreError(INDEX_FAILED) on its second
    #   call from here (the update after the commit; the first is the drop before it)
    # store.insert(<an item in team:platform>) returns; get(<its id>, SOLO) is the item
    # store.snapshot() == GitStore(root, embedder).snapshot() (a fresh open, which holds the item)
    # the patch removed: store.set_cursor(...) succeeds, and a fresh open still holds the item

def test_a_first_open_that_died_is_made_again(tmp_path, git) -> None:
    # GitStore(root, embedder, git=<a CrashingGit raising _Crash on its first fast-import>) raises _Crash
    # GitStore(root, embedder) opens; meta_from(RepoSet(root, git).read()) is the embedder's
    # TreeMeta; no journal
    # a second root, with a CrashingGit whose run makes the real call and then raises _Crash, on
    #   the first fast-import: the open raises _Crash; control: the root's for-each-ref prints
    #   refs/hivewise/staged, and its cat-file --batch-all-objects --batch-check prints a line
    #   GitStore(root, embedder) opens; the meta is the embedder's; local/secret matches
    #   KB_SECRET_PATTERN (boolean); no journal

def test_a_failed_commit_leaves_the_store_as_the_disk_is(tmp_path) -> None:
    # git = a CrashingGit raising GitError on the first fast-import after its switch is set
    # store.put_person(BOB_PERSON, actor="admin") raises StoreError; store.get_person("p2") is None
    # the switch off: the same call works; store.snapshot() == a second GitStore on the directory's
    # with a CrashingGit raising GitError on the second and the third update-ref of a
    # two-repository batch (the batch's own call, and the one recover() makes inside commit):
    # the batch raises StoreError; afterwards store.snapshot() == a fresh GitStore's, which holds
    # both of its writes (the reload's recover() makes the fourth call, which succeeds; decision 14)
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement `store.py`** as "How it works" gives it.

- [ ] **Step 4: Run → PASS gate.** Note the wall time of `uv run --project . pytest -p no:cacheprovider adapters/git/tests/test_git_store.py` for the record (Task 13).

- [ ] **Step 5: Bite check.** In a scratchpad copy of `store.py`: (a) the commit passing no deletes; `test_a_discarded_candidate_put_back_reopens` fails. (b) the load never asking the index; `test_reopen_sees_the_same_store` fails on the embedder count. (c) the load's `ValueError` re-raised with `from exc`; `test_a_damaged_tree_fails_closed` fails on the cause. (d) no reload after a failed commit; `test_a_failed_commit_leaves_the_store_as_the_disk_is` fails on its second case. In a copy of `repos.py`: (f) the `.git` `lstat` check dropped; `test_a_damaged_tree_fails_closed` fails on the symlinked-`.git` case (the walk lists the outside `.git` through the link and accepts it, and the stale store's write stages objects there). (g) the walk cut down to the `.git` check alone; the same test fails on the linked scope directory (the stale store's write reaches the outside repository). (n) `GIT_ENTRIES` widened by one entry, `"commondir": False`; the same test fails on its `commondir` case (the open succeeds, and the stale store's write stages a ref and objects in the outside repository). In the copy of `store.py`: (h) the `check_files` call dropped; `test_a_write_the_load_would_refuse_is_refused` fails (the reopen raises `the git store is damaged`). (e) `put_tombstone` made a `_read`; `test_every_store_method_is_served` fails. (i) `unborn("")` asked before `recover()`; `test_a_first_open_that_died_is_made_again` fails on its second root (the staging ref is still there). (j) open step (3) dropped; `test_a_damaged_tree_fails_closed` fails on the `master` repository (`local/` is made). (k) the index update after a True commit left uncaught; `test_an_index_failure_after_the_commit_keeps_the_batch` fails (the insert raises). (l) open steps (1) and (2) in the old order (`root` made before `check_version`); `test_an_old_git_writes_nothing` fails on `exists()`. (m) the `VectorIndex` opened before the meta check; `test_an_embedder_of_another_model_is_refused` fails on the file's bytes. (o) open steps (2) and (4) calling `durable` without `follow=True`; `test_a_linked_root_or_parent_opens` fails (`StoreError(CANNOT_WRITE)` at the first open).

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/store.py adapters/git/tests/test_git_store.py
git commit -m "feat(git): GitStore: the store contract over one repository per scope"
```

---

### Task 8: Two processes on one directory

**Files:**
- Create: `adapters/git/hivewise_git/lock.py`
- Modify: `adapters/git/hivewise_git/store.py`
- Test: `adapters/git/tests/test_git_two_stores.py`

**Interfaces:**
- Consumes: Task 7's `GitStore`; Task 4's `RepoSet.generation`, `recover`, `_write_file` (patched in a test), `JOURNAL`; Task 1's `Git.hold`.
- Produces, in `hivewise_git.lock`:

```python
LOCK = "local/lock"
LOCK_TIMEOUT = 30.0
LOCKED = "the git store is locked"
class StoreLock:
    def __init__(self, path: Path, *, timeout: float = LOCK_TIMEOUT) -> None
    def shared(self) -> AbstractContextManager[None]
    def exclusive(self, *, timeout: float | None = None) -> AbstractContextManager[None]
    def close(self) -> None      # idempotent: a second call does nothing (no second os.close)
    def fileno(self) -> int      # the descriptor flock is taken on
```

`GitStore.close()` is idempotent too: the contract's `test_close_and_counts_by_status` closes the store and its fixture closes it again.

A `StoreLock` holds one descriptor of the file (created 0600) and takes `fcntl.flock` on it without blocking, trying again until its timeout (the lock's own, or the one `exclusive` is given; 0 means one try), then `StoreError(LOCKED)`. Inside its own `exclusive` block, `exclusive` and `shared` pass straight through; inside its own `shared` block, `shared` passes through and `exclusive` is a `StoreError`.

- Produces: `GitStore.__init__(..., lock_timeout: float = LOCK_TIMEOUT)`. In `store.py`:
  - One `threading.RLock` is held for the length of every public call.
  - **The open** runs under the exclusive lock from Task 7's open step (4) on, since the lock file is in `local/`; steps (1) to (3) write nothing and take no lock. As soon as the `StoreLock` is made, `self._git.hold = self._lock.fileno()` (the store's own `Git` or the caller's), so every git call from then on inherits the lock's descriptor.
  - **A write** (a batch, a mutating call outside one, `restore`) holds the exclusive lock from before its first read to after its commit, and refreshes first.
  - **A read** refreshes first and then answers from memory with no lock.
  - **Refresh.** If `local/journal.json` exists, a writer is at work or died. A write already holds the exclusive lock, so the writer died: `recover()`, load. A read tries the exclusive lock once (`timeout=0`): if it gets it, `recover()` and load; if not, a writer is at work, and the read answers from the state it has. Otherwise, if `generation()` is not the one last seen: take the shared lock, then look for the journal again; if it is there (a writer died between the two looks), release the shared lock and follow the journal branch above; else load. Else nothing. A load under the shared lock does not write the vector index.
  - Inside the store's own open batch nothing refreshes.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_two_stores.py — _pair(tmp_path, embedder, clock) -> two GitStores on one root,
# opened on the test thread; every test that writes or reads from another thread uses stores _pair opened
# _Crash and CrashingGit as in test_git_repos.py, defined here
# Every test that could wait runs under the timer guard.

def test_a_second_store_sees_the_firsts_writes(tmp_path) -> None:
    # a.insert([item]); b.get(item.core.id, SOLO) is not None; b's search finds it
    # b.put_person(BOB_PERSON, actor="admin"); a.get_person("p2") == BOB_PERSON
    # a.delete_person("p2", actor="admin"); b.is_erased("p2") is True, and
    # b.put_person(BOB_PERSON, actor="admin") raises ErasedPerson       (R10-1 across processes)
    # a.snapshot() == b.snapshot()

def test_two_stores_writing_at_once_lose_nothing(tmp_path) -> None:
    # a and b from _pair (opened on the test thread); two other threads, one a store, each putting
    # 25 candidates of its own ids
    # a third store on the directory lists all 50; its audit holds 50 put_candidate rows
    # every (batch name, n) of every audit file is distinct; each repository's history is one line
    #   (rev-list --count main == rev-list --count --first-parent main)

def test_a_read_during_another_stores_batch_sees_the_store_before_it(tmp_path) -> None:
    # with a.batch(): a.insert([x]); (in another thread, joined) b.get(x.core.id, SOLO) is None,
    #   and returned within 1 s
    #   GitStore(root, embedder, lock_timeout=0.2).put_person(...) in another thread raises
    #   StoreError whose str is "the git store is locked"
    # after the block: b.get(x.core.id, SOLO) is not None

def test_no_reader_loads_half_a_batch(tmp_path) -> None:
    # a hook runs twice in a's two-repository batch: after the first of its two update-ref calls
    # (a's Git calls it), and after the first file the batch writes into the working tree
    # (a._repos._write_file patched to call it after its first call); each time it asks b for
    # the batch's person and its item: both are absent, never one of them, and b answers
    # within 1 s (it does not wait for the writer)
    # after the batch both are present

def test_a_killed_writer_is_finished_by_the_next_open(tmp_path) -> None:   # Review Focus 2
    # a (a CrashingGit raising _Crash on the second update-ref) dies in a two-repository batch;
    # its lock is released as a dead process's is (a.close())
    # b, opened before the crash: its next read holds both of the batch's writes
    # c = a fresh GitStore: the same; b.snapshot() == c.snapshot(); no journal
    # with _Crash on the second fast-import instead: neither write is present, in b or in c

def test_a_store_opened_before_a_restore_keys_by_the_restored_secret(tmp_path) -> None:
    # as adapters/sqlite/tests/test_sqlite_store.py's test of that name, over two GitStores on
    # one root: early opened first; target restores under the source's secret
    # (restore_under_secret_of); tombstoned(early, forgotten_claim()) is True;
    # early.forget(<A's id>, actor="p1"); target.has_tombstone(keyed_under_secret_of(source, a,
    # "person:p1")) is not None; same_secret(early, source) is True

def test_the_lock_excludes_and_shares(tmp_path) -> None:
    # two StoreLocks on one path: both shared at once; exclusive in one while the other holds
    # shared raises StoreError(LOCKED) after its timeout of 0.2 s; exclusive inside exclusive and
    # shared inside exclusive of one lock pass; exclusive inside its own shared is a StoreError
    # the file's mode is 0o600
    # an opened GitStore: store._git.hold == store._lock.fileno()
    # close() twice on a StoreLock, and on a GitStore, raises nothing; after the GitStore's second
    # close, a descriptor opened in between (os.open of another file) is still open
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement `lock.py` and the refresh in `store.py`**

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `store.py`: (a) no refresh before a read; `test_a_second_store_sees_the_firsts_writes` fails. (b) no refresh before a write; `test_two_stores_writing_at_once_lose_nothing` fails (a `GitError` on the stale old value, or lost candidates). (c) a read that finds the journal and fails its one try at the exclusive lock loads from disk anyway, without a lock; `test_no_reader_loads_half_a_batch` fails at the second hook point, where one of the two files is written. (d) the journal not looked for on refresh; the store opened before the crash fails `test_a_killed_writer_is_finished_by_the_next_open`. In a copy of `lock.py`: (e) `exclusive` taking `LOCK_SH`; `test_the_lock_excludes_and_shares` fails. In the copy of `store.py`: (f) `hold` never set; the same test fails.

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/lock.py adapters/git/hivewise_git/store.py adapters/git/tests/test_git_two_stores.py
git commit -m "feat(git): two processes on one git store: a lock for writers, a generation for readers"
```

---

### Task 9: Erasure on git

**Files:**
- Modify: `adapters/git/hivewise_git/store.py`, `core/hivewise_core/wire.py`
- Test: `adapters/git/tests/test_git_erasure.py`

**Interfaces:**
- Consumes: Task 5's `RepoSet.commit(..., rewrite=)`; Task 8's `GitStore`; `hivewise_core.erasure.forget_person(store, person_id, *, runner, context, actor)`; `hivewise_core.testing.erasure.context(store, clock, owners=None)`; `hivewise_core.testing.portability.seed_everything`.
- Produces:
  - `hivewise_git.store.REMOVERS: frozenset[str]`, the twelve names of decision 8. A batch in which any of them ran, or whose commit deletes any path, is committed with `rewrite=True`.
  - `GitStore.capabilities.history_rewrite` is True.
  - `hivewise_core.wire.ERASURE_SURFACES["git_history"] = "rewritten_every_clone_must_reclone"`, the last key, under the comment "The git store: history is rewritten after every batch that removes something."

- [ ] **Step 1: Write the failing tests**

```python
# adapters/git/tests/test_git_erasure.py
# _forms(text) -> list[bytes]: the text as a file writes it (json.dumps(text, ensure_ascii=True)
#   without its quotes, "<" and ">" escaped) and as raw UTF-8
# _held(root, git, text) -> bool: any form in any object of any repository of the store
# git (Git(tmp_path / "home")), a module-level fixture; _Crash and CrashingGit as in test_git_repos.py; all defined here

class TestErasureGit(ErasureContract):
    # the `store` fixture of TestGitStore

def test_forget_leaves_the_claim_in_no_object(tmp_path, git) -> None:
    # seed_everything; a = the item "Deploys are tagged on Monday."
    # control: found = _held(root, git, a.core.claim); assert found
    # store.forget(a.core.id, actor="p1")
    # held = _held(root, git, a.core.claim); assert not held
    # scopes/team/platform has exactly one commit, with no parent; "Rollbacks need a ticket."
    # is still served; a FORGET tombstone naming a's id is in snapshot().tombstones

def test_a_forget_cut_short_after_its_refs_move_leaves_no_vector(tmp_path) -> None:
    # seed_everything on a store whose Git is a CrashingGit; control: the vector index file's
    # bytes hold claim_tag(secret, a's claim)
    # switch on _Crash for the first git call after the batch's last update-ref --stdin;
    # store.forget(a.core.id, actor="p1") raises _Crash
    # left = claim_tag(secret, a's claim).encode() in the index file's bytes; assert not left
    # the same for edit_candidate: a candidate c put, control: the index bytes hold
    #   claim_tag(secret, c's claim); _Crash at the same point of edit_candidate(c's id, <a core
    #   with another claim>); left = claim_tag(secret, c's pre-edit claim).encode() in the index
    #   file's bytes; assert not left

def test_forget_person_leaves_nothing_of_the_person(tmp_path, git) -> None:   # M5b's required test
    # seed_everything; probes = each claim of an item Alice (p1) authored that the snapshot
    # holds, the public_key of her key, and her Person record's file text (record_json of
    # it). Her key's id and her person id are not probed: audit rows keep ids by design
    # control: every probe is _held before
    # forget_person(store, "p1", runner="p0", context=context(store, clock), actor="p0")
    # held = [probe for probe in probes if _held(root, git, probe)]; assert not held
    # the vector index's bytes hold none of claim_tag(secret, claim) for her claims (control: before, each)
    # the store reopens, and store.is_erased("p1")

def test_every_removing_call_rewrites(tmp_path, git, call) -> None:
    # @pytest.mark.parametrize("call", sorted(REMOVERS))
    # arrange a record whose text is a marker only that record holds, and remove it by `call`:
    #   forget, delete_item: an item's claim; discard_candidate: a candidate's claim;
    #   edit_candidate: the claim before the edit; unmerge: a merged source's excerpt;
    #   clear_votes: a vote's note; delete_vote: one vote's note on an item with a second vote
    #   that stays; delete_notices_for, delete_notices_to: a notice's excerpt;
    #   delete_person: a display name; delete_key: a public key; delete_needs_review: a chunk's text
    # control: _held(marker) before; after the call, not held
    # len(REMOVERS) == 12

def test_a_removal_inside_a_batch_rewrites_at_its_end(tmp_path, git) -> None:
    # control: found = _held(root, git, y's claim) before the batch; assert found
    # with store.batch(): insert x; discard_candidate(y)
    # y's claim is held in no object; x is served; each touched repository has one commit

def test_a_batch_that_removes_nothing_keeps_its_history(tmp_path, git) -> None:
    # first a candidate put in team:finance and discarded (a removing call, its own batch);
    # then three inserts into team:platform: its repository has at least three commits, each
    # but the first with one parent

def test_the_git_store_reports_its_rewrite() -> None:
    # GitStore(...).capabilities == Capabilities(vector_search=True, row_level_security=False,
    #   history_rewrite=True)
    # ERASURE_SURFACES["git_history"] == "rewritten_every_clone_must_reclone"
    # list(ERASURE_SURFACES)[-1] == "git_history"
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement the trigger, the capability and the surface**

Each `_write` wrapper of a name in `REMOVERS` marks the batch it runs in; the mark is cleared when the batch ends, whatever its outcome.

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `store.py`: (a) the commit always passing `rewrite=False`; the first two tests and every case of the third fail. (b) `delete_vote` taken out of `REMOVERS`; its case fails (its file is changed, not deleted). (c) `edit_candidate` taken out; its case fails. (d) the mark not cleared; `test_a_batch_that_removes_nothing_keeps_its_history` fails, since its first, removing call leaves the mark set and the inserts rewrite. (e) the index's `keep` before the commit left as every item id of the snapshot; `test_a_forget_cut_short_after_its_refs_move_leaves_no_vector` fails on its `edit_candidate` case.

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/store.py adapters/git/tests/test_git_erasure.py core/hivewise_core/wire.py
git commit -m "feat(git): every batch that removes something rewrites and prunes the repositories it touched"
```

---

### Task 10: The scope-leak suite on git, and one scope's repository alone

**Files:**
- Test: `adapters/git/tests/test_git_scope_leaks.py`

**Interfaces:**
- Consumes: Task 8's `GitStore`; Task 4's `RepoSet.repositories`; `hivewise_core.portable.layout.Homes`, `scope_dir`; `hivewise_core.testing.scope_leaks.ScopeLeakContract`; `seed_everything`; `ingest_context.audit`.
- Produces: nothing a later task uses.

- [ ] **Step 1: Write the tests**

```python
# adapters/git/tests/test_git_scope_leaks.py — _forms and _objects as in test_git_erasure.py, defined here
# _repo(root, scope) -> root / "scopes" / scope_dir(scope)
# git (Git(tmp_path / "home")), a module-level fixture defined here

class TestScopeLeaksGit(ScopeLeakContract):
    # the `store` fixture of TestGitStore

def test_one_scopes_repository_holds_no_other_scopes_text(tmp_path, git) -> None:   # ruling M5b-R7-1
    # seed_everything, then, in team:finance: a notice naming C with source_link
    # "notice://finance-1" and its own excerpt; a SENT message, recipients ["p2"], transport_ref
    # "slack:F7:9", named_scopes ["team:finance"]; a slack_answer audit row citing C with
    # related_id "F7:1" (ingest_context.audit(store, action="slack_answer", item_id=<C's id>,
    # actor="p2", now=clock(), related_id="F7:1"))
    # snap = store.snapshot(); homes = Homes(snap)
    # held[h] = the texts of the records whose home is h: each item's claim and each of its
    #   source links; each notice's source_link and excerpt; each message's transport_ref; each
    #   slack_answer row's related_id; less every text a record of another home also holds
    # for each of team:platform, team:finance and org:acme: held[h] holds a claim, and for the two
    #   teams a notice link, a transport_ref and a related_id (so no probe set is empty)
    # for every home h and every text of held[h]:
    #   found = any form in _objects(git, _repo(root, h)); assert found          (control)
    #   for every other repository of the store, the root included:
    #     leaked = any form in its objects; assert not leaked
    # then store.forget(<A's id>, actor="p1"); snap, homes and held recomputed; the control-and-leak
    #   loop again over the new held[h], its non-empty check now over team:finance and org:acme only
    #   (A's contested notice and its slack_answer row, "C9:1", now live in person:p1)
    # the contested notice's source_link and "C9:1" are found in scopes/person/p1's objects and in
    #   no team's

def test_a_message_of_two_unrelated_teams_is_in_the_recipients_repository(tmp_path, git) -> None:
    # decision 16: a SENT message, recipients ["p1"], transport_ref "slack:D1:5",
    # named_scopes ["team:finance", "team:platform"]
    # found in the objects of scopes/person/p1; in neither team's, nor the root's
```

- [ ] **Step 2: Run → PASS** (`uv run --project . pytest -p no:cacheprovider adapters/git/tests/test_git_scope_leaks.py`), then the PASS gate. A failure here is a defect in `layout.py` or `store.py`: stop and report it to the controller; this task edits neither.

- [ ] **Step 3: Bite check.** In a scratchpad copy of `layout.py`: (a) `Homes._message` returning `"org:acme"` for every message; the first test fails on the control and on the leak. (b) `tree_files` filing every audit row under `records/`; the first test fails on the related ids. (c) decision 16's rule dropped; the second test fails.

- [ ] **Step 4: Commit**

```bash
git add adapters/git/tests/test_git_scope_leaks.py
git commit -m "test(git): the scope-leak suite on git, and one scope's repository holds no other scope's text"
```

---

### Task 11: `adapter = "git"`

**Files:**
- Modify: `adapters/git/hivewise_git/__init__.py`, `core/hivewise_core/config.py`, `harvester/hivewise_harvester/solo.py`, `harvester/hivewise_harvester/cli/__init__.py`, `server/hivewise_server/context.py`
- Test: `core/tests/test_config.py`, `harvester/tests/test_git_store_cli.py`, `server/tests/test_server_app.py`

**Interfaces:**
- Consumes: Task 7's `GitStore`; `config.Config`, `build_embedder`, `default_config_toml`; `solo.open_store`.
- Produces:
  - `hivewise_core.config`: `StoreConfig.adapter: Literal["sqlite", "postgres", "git"]`; `default_config_toml(adapter: Literal["sqlite", "git"] = "sqlite") -> str`, which for `"git"` writes `adapter = "git"` and `path = "kb-store"` and is otherwise the same text. `default_config_toml()` is byte for byte what it is today.
  - `hivewise_git.open_git_store(config: Config, directory: Path) -> GitStore`: `ConfigError("the git store needs a POSIX system")` unless the module-level seam `def _posix() -> bool: return os.name == "posix"` returns True, checked before `hivewise_git.store` is imported; `ConfigError(f"{path}: [store] path is not a directory")` when `directory / config.store.path` exists and is not one; else `GitStore(path, build_embedder(config.models.embed))`. `__all__ = ["open_git_store"]`.
  - `solo.open_store`: for `"git"`, `open_git_store(config, directory)`, imported inside the function; an `ImportError` is `ConfigError('[store] adapter = "git" needs the git extra: uv pip install \'hivewise-harvester[git]\'')`. `Solo.on_team_store` is unchanged, so the git store reads as SQLite does (decision 17).
  - `kb init --adapter [sqlite|git]`, default `sqlite`; its docstring says "an empty store" where it said "an empty SQLite store".
  - `ServerContext.open`: with no injected store, any adapter but `postgres` is refused before the session secret is read. SQLite's line is unchanged. Git's is `f'{path}: kb server needs [store] adapter = "postgres"; the git store serves the kb on one machine'`. `kb worker` opens the same context, and `kb pilot` already refuses every adapter but Postgres.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_config.py
def test_git_is_a_store_adapter(tmp_path) -> None:
    # kb.toml = default_config_toml("git"): load_config gives store.adapter == "git" and store.path == "kb-store"
    # default_config_toml("git") differs from default_config_toml() only in those two lines
    # adapter = "hg": ConfigError, naming no value

# harvester/tests/test_git_store_cli.py — run(*args) -> (exit code, stdout, stderr) over a
# module-level CliRunner; the autouse _empty_home fixture of harvester/tests/conftest.py applies
CLAIM = "Deploys are tagged on Monday."

def test_init_add_search_and_forget_on_the_git_store(tmp_path) -> None:
    # kb init --adapter git --dir d: exit 0; d/kb-store/.git is a directory; d/kb.sqlite does not exist
    # kb add CLAIM --dir d: exit 0; kb search deploys --dir d prints CLAIM
    # kb status --dir d prints f"store: {d / 'kb-store'}"
    # probe: CLAIM as a file writes it, or raw, in any object of any repository under d/kb-store
    #   (a Git runner, cat-file --batch-all-objects --batch)
    # control: found = probe, before the forget; assert found
    # kb forget <the id kb add printed> --dir d: exit 0; kb search deploys prints no CLAIM
    # held = probe; assert not held
    # a second kb init --adapter git --dir d: exit 1, "already exists"

def test_the_git_store_works_from_its_own_directory_with_no_dir(tmp_path, monkeypatch) -> None:
    # d = tmp_path / "kb", made; monkeypatch.chdir(d)
    # kb init --adapter git: exit 0; kb add CLAIM: exit 0; kb search deploys prints CLAIM
    # (d / "kb-store" / ".git").is_dir(); (d / "kb-store" / "kb-store").exists() is False

def test_a_kb_moves_between_git_and_sqlite_by_the_cli(tmp_path, monkeypatch) -> None:
    # a git kb with CLAIM added; kb export --out a1 --secret-out s1; a fresh sqlite kb with the
    # [solo] table copied; HIVEWISE_KB_SECRET set from s1 (a __tracebackhide__ helper);
    # kb import --restore a1: exit 0; kb search prints CLAIM
    # the sqlite kb exported the same way into a fresh git kb: exit 0; kb search prints CLAIM

def test_the_git_extra_is_named_when_it_is_missing(tmp_path, monkeypatch) -> None:
    # kb init --adapter git; monkeypatch.setitem(sys.modules, "hivewise_git", None)
    # kb status: (1, '[store] adapter = "git" needs the git extra: '
    #                "uv pip install 'hivewise-harvester[git]'\n")

def test_a_store_path_that_is_a_file_or_a_system_without_flock_is_refused(tmp_path, monkeypatch) -> None:
    # kb.toml of adapter git whose path names an existing file: kb status exits 1 with
    #   f"{that path}: [store] path is not a directory\n"
    # monkeypatch.setattr("hivewise_git._posix", lambda: False) (never os.name: a patched
    #   os.name makes typer build a WindowsPath, which cannot be made here): kb status exits 1 with
    #   "the git store needs a POSIX system\n"

# server/tests/test_server_app.py
def test_kb_server_refuses_the_git_store(tmp_path, monkeypatch) -> None:
    # kb.toml = default_config_toml("git") plus the [server] and [oidc] tables of the SQLite case
    # HIVEWISE_SESSION_SECRET unset; HIVEWISE_PG_DSN set to "postgresql://unused.invalid/x"
    # ServerContext.open(tmp_path) raises ConfigError whose str is
    #   f'{path}: kb server needs [store] adapter = "postgres"; the git store serves the kb on one machine'
    # (tmp_path / "kb-store") does not exist
```

- [ ] **Step 2: Run → FAIL**

- [ ] **Step 3: Implement the five edits**

- [ ] **Step 4: Run → PASS gate**

- [ ] **Step 5: Bite check.** In a scratchpad copy of `context.py`: (a) the check left as `== "sqlite"`; `test_kb_server_refuses_the_git_store` fails (it reaches `open_pg_store`). In a copy of `hivewise_git/__init__.py`: (b) `open_git_store` no longer calling `_posix()`; the last CLI test fails. In a copy of `solo.py`: (c) the `ImportError` not caught; `test_the_git_extra_is_named_when_it_is_missing` fails. In copies of `hivewise_git/repos.py` and `hivewise_git/store.py`: (d) both `abspath` calls dropped; `test_the_git_store_works_from_its_own_directory_with_no_dir` fails.

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/__init__.py core harvester server
git commit -m "feat(cli): [store] adapter = \"git\", kb init --adapter git, and kb server's refusal of it"
```

---

### Task 12: The round-trip matrix takes git

**Files:**
- Test: `harvester/tests/test_roundtrip_matrix.py`

**Interfaces:**
- Consumes: Task 9's `GitStore`; the module's `ADAPTERS` and `_opened`.
- Produces: `ADAPTERS = ("memory", "sqlite", "postgres", "git")`.

- [ ] **Step 1: Change the tests**

```python
# harvester/tests/test_roundtrip_matrix.py
ADAPTERS = ("memory", "sqlite", "postgres", "git")       # and its "M5b-2 adds git" comment goes
# _opened: for "git", GitStore(tmp_path / f"{uuid.uuid4().hex}.kb", embedder, clock=clock), closed afterwards

@pytest.mark.parametrize("source_name", ADAPTERS)
def test_a_restore_into_git_survives_a_reopen(source_name, tmp_path) -> None:
    # the source seeded (seed_everything); its archive restored into a git store at a known
    # path under the source's secret; assert_restored; the store closed and opened again;
    # assert_restored again, with the same `before`; its secret is the source's (boolean)

def test_an_archive_is_the_same_from_every_adapter(tmp_path) -> None:
    # one MemoryStore seeded; its snapshot restored into a store of each adapter; each exported
    # with the same `now`: every archive lists the same paths, and every file but
    # manifest.json has the same bytes in all four, apart from the trailing rows each restore
    # and export wrote to the audit files
```

- [ ] **Step 2: Run → PASS** (`uv run --project . pytest -p no:cacheprovider harvester/tests/test_roundtrip_matrix.py`): every pair-parametrised test now runs 16 pairs, and no Postgres case skips with `HIVEWISE_PG_DSN` set. Then the PASS gate. Note the module's wall time for the record. A failure on a git pair is a defect in `hivewise_git`: stop and report it to the controller.

- [ ] **Step 3: Bite check.** In a scratchpad copy of `hivewise_git/store.py`: (a) `restore` committing without the secret; `test_a_restore_into_git_survives_a_reopen` fails on all four sources (the reopened store holds another secret). (b) the commit dropping `records/merge-order/` files from its writes; `test_a_restore_into_git_survives_a_reopen` fails on all four sources after the reopen.

- [ ] **Step 4: Commit**

```bash
git add harvester/tests/test_roundtrip_matrix.py
git commit -m "test(matrix): git joins the round-trip matrix: 16 ordered pairs"
```

---

### Task 13: The docs and the record

**Files:**
- Create: `docs/superpowers/followups/2026-11-24-m5b2a-deferred.md`
- Modify: `README.md`, `CONTRIBUTING.md`, `docs/superpowers/followups/2026-11-22-m5b1-deferred.md` (marks only)

- [ ] **Step 1: README.**
  - The Status line leads with M5b-2a: the git store on one machine is built; M5b-2b, remotes, is next; it names the new section and the record.
  - A new section, `## The git store`, after "Plain files for agents". It says, each in a sentence or two:
    - What it is, and `kb init --adapter git` (`[store] adapter = "git"`, `path = "kb-store"`).
    - What is on disk: the tree under "The store on disk" above, and that `local/` is never committed.
    - That it serves one person's `kb` on one machine, as SQLite does; `kb server`, `kb worker` and `kb pilot` need Postgres.
    - That it needs git 2.54 or newer and a POSIX system, and reads no git configuration of the user's.
    - **Never edit, commit or run git in the store's directories by hand:** an edit is loaded as the store's state, and a `.git` holding anything the adapter does not make (a ref, a hook, an index, a rebase or a worktree a hand-run git left) makes the store refuse to open with `the git store is damaged` until that is removed. `kb export` is the way to inspect a store, and `kb export` then `kb import --restore` the way to move it.
    - **Erasure:** every batch that removes something rewrites the history of the repositories it touched to one commit and prunes the rest, so `git log` is not an audit trail (the `audit/` files are), and a copy of the directory taken earlier still holds what was removed.
    - **The KB secret** is `local/secret`. A copy of the directory without it cannot block a forgotten claim; `kb export --secret-out` is how a KB is backed up and moved.
    - **Size:** measured on the build machine, at 10,000 items an open takes about 1.4 s and a write about 1.3 s; past that size use SQLite or Postgres. Keep the store on a local disk. The 1.3 s predates the syncs of rounds 9 and 12: re-measure the write at 10,000 items on the finished store and write the measured value with its date. Each batch adds one pack to each repository it changes, and each pack costs a write about 70 µs (measured on git 2.54); a repository holding more than 50 packs after a batch is repacked into one at the end of that batch, so about every 50th batch in a repository pauses for one repack of it (measure the repack at 10,000 items on the finished store and write the measured value with its date).
    - What 1.0 promises of the format (Decision 3, settled A): every 1.x reads every archive a 1.x wrote; a git store of another layout is refused with `the git store was written in another layout; move it with kb export and kb import --restore`, and is moved by the older version's `kb export` and this one's `kb import --restore`.
    - Remotes are not built yet.
  - "Moving a knowledge base" gains one sentence: an archive is layout 2, and this build still restores a layout 1 archive.
  - "The erasure report"'s list of surfaces ends with `git_history: rewritten_every_clone_must_reclone`, with a few words saying it is the git store's.
- [ ] **Step 2: CONTRIBUTING.** The test suite needs `git` 2.54 or newer on `PATH`; the git tests make repositories only under pytest's temporary directories and read no configuration of yours.
- [ ] **Step 3: The record.** `2026-11-24-m5b2a-deferred.md`, in the shape of M5b-1's: what was built, by task; the measurements at the end of the build (the gate's counts, the wall time of `adapters/git/tests` and of the matrix module, the four eval lines with the `env -u ...` prefix, `git --version` here and in CI); the user's four decisions as answered; every ruling made during the build as `<id>: <decision> — <why> — <cost if wrong>`; this plan's twenty-two decisions; the carries table with each row's state; "What M5b-2b inherits", from "Later part" below as the build left it. In M5b-1's record, each carry line this part closed ends with its mark, `(done M5b-2a: Task N)`, and no other change.
- [ ] **Step 4: Run the gate and the evals.** The PASS gate with `HIVEWISE_PG_DSN` set, then, each prefixed with the `env -u ...` line: `python -m hivewise_evals --threshold 1.0`, `--suite corpus`, `--suite team`, `--suite sources`. Each exits 0 with the lines M5b-1's record gives. Record the counts.
- [ ] **Step 5: Commit**

```bash
git add README.md CONTRIBUTING.md docs
git commit -m "docs: the git store in README, CONTRIBUTING and the M5b-2a record"
```

---

## Later part (scoped, not planned)

M5b-2b gets its own plan, written against the tree M5b-2a leaves and Decisions 1 and 4 as settled (A). What follows fixes scope, what this plan and the rulings force, and the questions its planner must settle. It is not a task list.

### M5b-2b: Remotes

**Builds:** `[store] remote` in `StoreConfig`; `hivewise_git/sync.py`; a push after every committed batch; the cross-repository commit point; rebase-and-retry; the rewrite at the remote; the stale-clone refusal and a re-clone command; the two-clone tests; the three suites and the matrix over a store with a remote; the docs and the record.

**Forced by this plan, M5b's plan and the rulings:**
- A remote of a store is one bare repository for the root and one for each scope (Decision 1, settled A), reached with `--git-dir` named, since `safe.bareRepository` becomes `explicit` in Git 3.0.
- Under Decision 4 (settled A) every git call keeps `protocol.allow=never` and adds only `protocol.file.allow=always`. No test reaches a network.
- **No git runs in a remote without `GIT_OPTIONS`.** Git's local transport starts `git-receive-pack` and `git-upload-pack` in the remote with the repo-local variables removed from their environment (connect.c, `local_repo_env`), `GIT_CONFIG_PARAMETERS` among them, so `-c core.hooksPath=/dev/null` never reaches them, and a `pre-receive`, `update`, `reference-transaction`, `post-receive` or `post-update` hook in the remote's `hooks/`, or a `core.hooksPath` in the remote's own `config`, would run as the user on every push. So the adapter never writes a remote through `git push` or receive-pack. It moves a remote by running git in the remote itself: `--git-dir=<remote>` (`Git.run` gains that form for a bare repository), the path to it walked and `lstat`-checked as a local repository's is, `GIT_OPTIONS` on every call. A push is `git --git-dir=<remote> fetch <local repository> refs/heads/main:refs/hivewise/staged/<batch name>` (a ref, not a bare commit id, which upload-pack may refuse as a want), then `update-ref --stdin` in the remote with each ref's expected old value (compare-and-swap; a non-fast-forward is that check failing), which also replaces `--force-with-lease`. A fetch from a remote names `--upload-pack` as `git` with `GIT_OPTIONS` and `upload-pack`. Since every git run there reads the remote's own `config`, the adapter refuses, as damaged, a remote whose `config` holds a key its own `init --bare --template= --ref-format=files` did not write or that has `objects/info/alternates`. A test plants an executable hook in a bare remote's `hooks/` and another under a `core.hooksPath` set in the remote's `config`, then pushes, rewrites and pulls, and finds neither hook's marker. Every fetch, in a remote or a local repository, keeps `GIT_OPTIONS`' `maintenance.auto=false` and also passes `--no-auto-maintenance`, since from git 2.47 a fetch's auto-maintenance detaches into its own session, escapes `Git.run`'s process-group kill and keeps the lock's descriptor. A test runs a fetch under a `Git` that records its children and finds no git process alive after `Git.run` returns. Every fetch the adapter runs, into a local repository or in a bare remote (the push's), also passes `--no-write-fetch-head` (git 2.29 and later): a fetch writes `$GIT_DIR/FETCH_HEAD` by default, and `_check_git` refuses a `.git` holding one, so without the flag the first open after a re-clone or a pull is `StoreError(DAMAGED)`. Neither `GIT_ENTRIES` nor the remote's allowlist gains `FETCH_HEAD`, and a test finds no `FETCH_HEAD` in any `.git` or bare remote after a push and a pull.
- A push refused as non-fast-forward is rebased and retried (spec Error handling). The rebase replays each unpushed local commit on the fetched tip with `git merge-tree --write-tree --merge-base=<its parent>`, which the docs say touches neither working tree nor index and exits 0 clean, 1 conflicted. Layout 2 was shaped so that two clones' batches change different files: audit rows, merge-order entries and erased ids are one file each.
- The required two-clone test (M5b's plan): two clones of one remote set each commit a batch that spans a scope's repository and `records/`, and each runs a `merge`; the second push is refused, rebased and retried, and every remote holds both batches.
- A tree-level replay runs none of the store's or ingest's checks against the fetched state. Every erasure rewrites history (a remover runs), so it reaches another clone as the stale-clone case; a key revocation does not: `revoke_key`, as `kb key revoke` and `withdrawal.compromise_key`'s first step call it, runs no remover and deletes no file, so it reaches another clone as a rebase, and a clean merge of a batch signed by that key after `compromised_since` leaves an active item the spec's ingest rejects ("Ingest rejections cover ... revoked keys"). The same holds for two clones' ingests never compared: an id conflict across different files, a duplicate, an approver the other clone just removed from the scope's team. The required two-clone tests include: clone A revokes key K as compromised and pushes; clone B, not yet pulled, ingests an item signed by K after `compromised_since` and pushes; the remote never holds that item active.
- After a rewrite the remote's `main` is moved by the compare-and-swap above, with the expected old value named. Under Decision 4 (settled A) the adapter then runs `reflog expire --expire=all --expire-unreachable=all --all` and `gc --prune=now` in each remote it rewrote (measured: that drops the old commits from a bare repository), and the object-database tests of Tasks 9 and 10 run again over the bare remotes.
- A clone whose remote history was rewritten refuses to push until it re-clones (spec Error handling); a remote tip that merely moved ahead is the rebase case. `git merge-base --is-ancestor` tells them apart: measured on 2.54, it exits 1 both ways for unrelated roots. A test pins that on the git the suite runs on, since the docs do not.
- A re-clone needs the KB secret carried as an archive's is (U-1): the secret is in no repository.
- **`kb status` lists the remote** (spec Privacy pipeline, "Where text leaves the machine": "`kb status` lists every path by which text leaves the machine"; M4c-1 ruling RF1-3). When `[store] remote` is set, `harvester/hivewise_harvester/cli/_common.py:_text_leaves_machine` gains one line saying that the store's records (claims, excerpts, source links, supporting records) are pushed to the git remote `[store] remote` names. The line names the setting, never its path, as the Postgres line names `dsn_env`. A `kb status` test, text and `--json`, shows the line with a remote set and its absence with none.
- M5b-2a's open refuses what `git clone` makes: Task 7's open step (3) raises `StoreError(DAMAGED)` for a root holding a `.git` and no `local/`, and a clone also writes `.git/index`, `.git/logs/` and `refs/remotes/origin/*`, which Task 4's `_check_git` refuses (an index pins blobs through a prune). So the clone and re-clone path makes `local/` (0700) and writes `local/secret` from the operator's secret first, then makes each repository's `.git` by `init` and a `fetch` of the remote's tip into `refs/hivewise/staged` (no checkout, no index, no reflog, no remote-tracking ref), then moves `refs/heads/main` by one `update-ref --stdin` transaction as commit step 5 does (`start`, `update refs/heads/main <tip> ZERO`, `option no-deref`, `delete refs/hivewise/staged`, `prepare`, `commit`), and writes the working tree from each branch's tree as `recover()` does. Every `init` there makes its `.git/HEAD`, `.git/config`, `.git` and directory durable as Task 4's step 2 does. A clone or re-clone writes a journal phase (`"cloning"`, listing every repository) before its first `init`, makes every `.git`, ref and file durable under ruling M5b2-R12-1 before it removes that journal, and an open that finds the phase either finishes the clone or removes every listed `.git` and file; a test kills a clone after its first repository and asserts that the next open is a whole clone or refused, never a partial load. If M5b-2b clones by `git clone` instead, it changes step (3) and its tests, and removes the index, the logs and the remote-tracking refs before the first load. No fetch names `refs/heads/main` as its destination: every local repository is non-bare with `HEAD` at `HEAD_TEXT`, and git refuses a fetch into the branch `HEAD` names unless `--update-head-ok` is passed (git-fetch(1); measured on 2.54: exit 128, "refusing to fetch into branch 'refs/heads/main' checked out at ...", for an unborn `main` and a born one alike). The same holds for every later fetch into a local repository, a pull's or a rebase's: it fetches into `refs/hivewise/staged` and moves `main` by `update-ref` with the expected old value.
- The git-only scope-leak test runs again with bare remotes: a clone given one scope's repository and the root, with their remotes, holds no other scope's text in any object.
- A remote-tracking ref pins objects (the gc docs). The rewrite must move or delete every one, and each ref namespace M5b-2b writes joins `REF_DIRS` and `REF_FILES`.
- Ruling M5b2-R10-1 holds for every bare remote too: its directory is held to an exact allowlist of what `init --bare --template= --ref-format=files`, the adapter's fetches and `update-ref` and its gc make there, as `_check_git` holds a local `.git`. That list is the remote's own: a bare repository's gc writes a `.bitmap`, since `repack.writeBitmaps` defaults to true there.
- With pins, four parts of M5b-2a change: `RepoSet._match_tip` skips the root's mode-160000 entries of `ls-tree -r -z` (they are not files of the root's working tree, and their objects are not in the root repository); Task 7's `test_the_working_tree_is_the_layout` allows exactly one git link for each scope repository, and nothing else, under `scopes/` in the root's tree; `RepoSet.commit` stages every scope repository before the root and writes the root's git links from their new commits (a rewrite's are the `commit-tree` root commits); and every batch that commits in a scope also commits in the root, so Task 4's `test_a_batch_commits_once_in_every_repository_it_touches` ("the root still has one commit") and Task 5's `test_a_rewrite_leaves_one_root_commit_and_no_old_object` ("the root repository, untouched by batch 3") change accordingly.
- A store re-cloned from its remotes and opened with another embedder raises `EmbedderMismatch(EMBEDDER_MISMATCH)` and writes nothing (the M5b-1 record's KBMeta test; M5b-2a covers the re-open only).
- M5b's two exit items are claimed here: `StoreContract`, `ScopeLeakContract` and `ErasureContract` over a `GitStore` with a remote configured, and the matrix's git rows with one.

**Proposed under Decision 1 (settled A), for the M5b-2b planner to confirm or refine:**
- The root repository's tree holds a git link (`M 160000 <commit> scopes/<kind>/<n>` in the fast-import stream) for each scope repository. No layout file changes (the four M5b-2a changes it forces are listed above).
- A push fetches each scope's new commit, run in that scope's remote, into `refs/hivewise/staged/<batch name>` there, then moves the root's `main` by compare-and-swap, then moves each scope's `main` to its pinned commit and deletes the staging refs.
- A fetch applies a root commit only when every commit it pins can be fetched, from `main` or a staging ref.
- A staging ref left by a dead writer pins objects. Every rewrite deletes every staging ref in the remotes it touches.

**Open questions the M5b-2b planner must settle, each with its cost:**
- **When a store pulls.** At open, before every write, or on a command. Cost: a pull at every write is a fetch for each repository at about 20 ms each; a rarer one means more rebases.
- **A rebase that conflicts** (two clones changed one item's file, or one item's `votes` file). Whether the push is refused with the local commits kept, or one side wins by a stated rule. Cost: a refused push needs an operator; a rule can drop a write.
- **How a store reloads after a rebase or a pull that succeeds** (the M5b-1 record's open question): each repository's remembered branch tip forgotten, a full load, the vector index updated for the items that changed, and `local/generation` raised so other local processes reload, all under the exclusive lock; and what a batch whose replayed names (sequence and nonce) interleave with the other clone's does to audit order. Cost: a full load at every pull is an open's time (about 1.4 s at 10,000 items); a step left out serves a stale state, or commits on a forgotten tip.
- **A push that fails for another reason** (the remote is gone). The batch is committed locally. Whether the write succeeds and the push is retried later, and what tells the operator. Cost: a silent backlog against a failing write.
- **A removing batch that is refused at the remote.** The local history is already rewritten. The planner states the order: rewrite, then push with the compare-and-swap, and what a clone does when it fails because another clone pushed first.
- **How a replayed batch is checked against the fetched tip.** For example: reload the fetched state and re-run the batch's writes through the code that made them (ingest's checks, the memory store's guards), or refuse the push and re-queue the local writes through ingest. The same question for a stale clone's unpushed batches at re-clone. Cost: re-running needs each batch's calls recorded, not only its files; a refused push re-queues every local write for review; a tree-level replay alone can publish what ingest rejects.
- **Whether a re-clone is a command** (`kb store reclone`) or a refusal that tells the operator to delete the directory and clone again.
- **How a prune at a remote is excluded from every other clone's push and prune.** The store's `flock` covers one machine's processes on one store directory; the gc docs warn that `--prune=now` risks corruption while another process writes, and `--force` runs past another gc's `gc.pid`. For example, a lock file beside the bare repositories that every push and every prune `flock`s, with no `--force` on a remote's gc. Cost if wrong: a pruned object that a concurrent push needed, which corrupts the remote.

### What stays M5c's

The Helm chart, the public docs, licence files in every package (`adapters/git` among them), the whole-history secret scan, the audit for private material, the release gates run on the final tree (the four evals, the scope-leak suites on memory, SQLite, Postgres and git, the plain-file gate), the measured exit table, a CI job on an older git if the floor is to come down, the core change that makes `delete_person` and `erasable_ids` agree on an erased id (ruling M5b2-R4-1), and the request to the user about visibility.

---

## Self-Review

1. **Spec coverage (M5b-2a).**
   - D6, "git markdown with a local vector index": Tasks 6 and 7.
   - "Store adapter interface", every call: Task 7 (`TestGitStore`); "Every mutating call is audit-logged": the memory store's rows, committed with their batch; "The scope filter runs inside each retrieval query ... the git adapter keeps one repo per scope": the memory store's search filters before it ranks (Task 7), and Tasks 2 and 10 pin the repositories.
   - "Embeddings and indexes are derived": Task 6; never committed (Task 7's secret and layout tests).
   - "its repos hold everything, including supporting records": Task 7 (`test_the_working_tree_is_the_layout`); "only the server accesses them": Decision 2 (settled A; Task 11's refusal).
   - "Writes are transactional per batch": Tasks 4, 7 and 8.
   - "The git adapter rebases and retries on non-fast-forward pushes"; "refuses to push from a stale clone": M5b-2b.
   - Erasure surfaces: "Store rows, embeddings, indexes | Removed in the same transaction": Tasks 6 and 9; "Git store | History rewrite": Tasks 5 and 9; "every clone must re-clone": M5b-2b.
   - Security: Tasks 1 and 4 (nothing of the user's configuration, no stderr, no crash report).
   - "Contract tests every store adapter must pass": Tasks 7, 9 and 10.
   - M5's exit: the table under "The split".
   - Gaps: remotes, by design the second part.
2. **Step scan.** Tests whose bodies are comments name every assertion. Three steps carry an algorithm: Task 2's naming rules (a format contract), Task 4's commit and recovery order (step 9's compaction included), and Task 5's rewrite (the order is what makes them correct, and no signature determines it).
3. **Type consistency.** `Git.run(repo, *args, stdin, ok, at)` in Tasks 1, 4 and 5; `Git.hold` (Task 1) set from `StoreLock.fileno()` in Task 8. `RepoSet._recover`, `_write_file` and `_write_journal` in Tasks 4 and 8; `RepoSet._sync_git(repo)` and `RepoSet._match_tip(repo)` in Tasks 4 and 5; `RepoSet._compact(repo)` and `PACK_LIMIT`, Task 4's, read from the module at each call; `hivewise_git.repos.durable(target, *, follow=False)`, the one sync, in Tasks 4, 5 and 7 (`follow=True` for the store's root and its parent only). `RepoSet._check_git(repo)`, `RepoSet._clear_leftovers(repo)` and the allowlist constants (`GIT_ENTRIES`, `HEAD_TEXT`, `CONFIG_LINE`, `REF_DIRS`, `REF_FILES`, `PACK_FILE`, `LEFTOVER`, `TOP_LEFTOVER`) are `hivewise_git.repos`'s, in Tasks 4, 5 and 7; `_HAND_LEFT`, `_LEFTOVERS`, `_save_pack`, `_plant_orphan` and `_idx_less` are defined alike in `test_git_repos.py`, `test_git_rewrite.py` and `test_git_store.py`. `RepoSet.commit(name, writes, deletes, *, at, secret, rewrite)` in Tasks 4, 5, 7 and 9. `TreeNames`, `TreeMeta`, `batch_name`, `next_sequence` and `extend_names` in Tasks 2 and 7. `MemoryStore.load_state(snapshot, *, meta, vectors)` in Tasks 3 and 7. `VectorIndex.load(tags)` and `replace(rows, *, keep)` in Tasks 6 and 7. `layout.check_files(files)` in Tasks 2 and 7. `GitStore(root, embedder, *, clock, git, lock_timeout)` in Tasks 7 to 12. `DAMAGED` and `CANNOT_WRITE` are `repos.DAMAGED` and `repos.CANNOT_WRITE`, and `RepoSet.unborn(repo)` is Task 4's, in Tasks 4 and 7.
4. **Review Focus.** 1 in Tasks 1 and 7; 3 in Task 1; 4 in Tasks 1 and 7; 2 in Tasks 4 and 8; 5 in Tasks 4 and 7.
5. **Proportion.** The plan carries signatures, rules, the three ordered algorithms and test names. Its length comes from the four decisions, the verified facts, the carries table and the scoped second part.

## Revision log

- **2026-11-24, first draft** (Fable 5.2 planner). M5b-2 split in two; M5b-2a planned in 13 tasks; four decisions for the user; every M5b-2 carry decided.
- Round 1: 17 findings; applied 17, declined 0, rejected 0. Largest change: audit files capped at 1,000 rows and merge-order stems rolled over by letting a large batch take consecutive sequence numbers (Task 2's `extend_names`, tested in Tasks 2 and 7); Tasks 10 and 11 now run after Task 9.
- Round 2: 12 findings; applied 12, declined 0, rejected 0. Largest change: every repository's `.git` is `lstat`-checked as a real directory before any git call, and a directory holding layout files with no `.git` is damaged rather than re-inited (Tasks 4 and 7, four new damaged-tree cases).
- Round 3: 6 findings; applied 6, declined 0, rejected 0. Largest change: every path from the root to a repository is walked segment by segment as real directories before any git call, write or delete (a linked scope directory is damage), and a batch whose files the load would refuse is refused before its commit (Task 2's `check_files`, Task 3's erased-id rule, Task 7's `CANNOT_HOLD`).
- Round 4: 4 findings; applied 4, declined 0, rejected 0. Largest change: a real `.git` the store did not make (a checkout on `master`, an unborn `main` beside any ref or object) is refused before anything is written (Task 4's `RepoSet.unborn` and commit step 0; Task 7's open reordered so `local/` and the secret follow the check and the root's `.git`); the erased-id length gap carried to M5c (ruling M5b2-R4-1).
- Round 5: 4 findings; applied 4, declined 0, rejected 0. Largest change: a timed-out git is stopped with its whole process group (SIGTERM, then SIGKILL; Task 1) and every clean-up and recovery first deletes the lock files a killed git left (Tasks 4 and 5); an index failure after a committed batch is dropped rather than rolling the memory store back behind the disk (Tasks 6 and 7).
- Round 6: 7 findings; applied 7, declined 0, rejected 0. Largest change: the store's root is made absolute by `RepoSet` and `GitStore` and `Git.run` refuses a relative repository, so `kb` run in its own directory with no `--dir` works (Tasks 1, 4, 7, 11); step 4's failure is a clean-up, every gc runs with `--force`, every git inherits the lock descriptor, and the working tree is fsynced before the journal goes.
- Round 7: 6 findings; applied 6, declined 0, rejected 0. Largest change: the rewrite clean-up resets `.git/HEAD` to `ref: refs/heads/main`, removes `.git/worktrees/`, and every ref deletion is `update-ref --no-deref -d` (a symbolic ref no longer takes `main` with it), pinned by three new plants and three bites in Task 5.
- Round 8: 5 findings; applied 5, declined 0, rejected 0. Largest change: M5b-2b never writes a remote through `git push` (local transport strips `-c core.hooksPath` from receive-pack); it runs git in the remote with `GIT_OPTIONS` and moves refs by compare-and-swap, and a tree-level replay is named as bypassing ingest's checks, with a revoked-key two-clone test and an open question.
- Round 9: 4 findings; applied 4, declined 0, rejected 0. Largest change: git's own writes are hardened (`core.fsync=all`, `core.fsyncMethod=fsync` in `GIT_OPTIONS`) and a new `RepoSet._sync_git` fsyncs each repository's `.git/objects`, `.git/refs` and `.git` before the journal says `moving`, after the refs move and after every gc, so an unclean shutdown cannot leave a branch behind the working tree or resurrect forgotten text (Tasks 1, 4, 5); every `init` passes `--template=`, the working-tree temporary file is `<target>.tmp-<8 hex>`, and `maintenance.auto=false` joins `GIT_OPTIONS`.
- Round 10: 2 findings; applied 2, declined 0, rejected 0. Largest change: under ruling M5b2-R10-1 every repository's `.git` is held to one exact allowlist of what the adapter makes (`RepoSet._check_git`, part of the walk: `HEAD` exactly `ref: refs/heads/main`, `config` of `init`'s `[core]` lines only, `objects/`, `refs/heads/main` and `refs/hivewise/staged` only, `packed-refs`), with the adapter's own leftovers deleted by `_clear_leftovers` before every clean-up's and recovery's git calls; a `commondir`, a rebase's state, a worktree, a detached `HEAD`, an index, a reflog, another ref, `alternates` or another config key refuses the store as damaged, which replaces the rewrite's per-entry `HEAD` reset, worktree, index, `ORIG_HEAD`/`FETCH_HEAD` and `logs` removals and gc's `--force`; `GIT_OPTIONS` gains `repack.updateServerInfo=false`, `gc.writeCommitGraph=false` and `gc.cruftPacks=false` (Tasks 1, 4, 5, 7, 13).
- Round 11: 3 findings; applied 3, declined 0, rejected 0. Largest change: `_clear_leftovers` now deletes, under the exclusive lock and before every clean-up's and recovery's gc, a `pack-<id>.pack`/`.rev` with no `.idx` (left by a repack or fast-import killed between its unlinks or renames; it holds removed text no gc sees) and git's `packed-refs.new` tempfile (new constant `TOP_LEFTOVER`), with orphan-pack and `packed-refs.new` cases in Tasks 4, 5 and 7; every `init` passes `--ref-format=files`, pinned by a `GIT_DEFAULT_REF_FORMAT=reftable` case so its bite is provable on 2.54.
- Round 12: 3 findings; applied 3, declined 0, rejected 0. Largest change: under ruling M5b2-R12-1 every sync goes through one helper, `hivewise_git.repos.durable` (`F_FULLFSYNC` where `fcntl` has it), on every created or renamed file, its directory and the parent of every directory made or removed; each journal phase is durable with `local/` before the next git step that depends on it (the `moving` journal before step 5's first `update-ref`), recovery from either phase ends with the new `RepoSet._match_tip`, and one ordered log of syncs, journal phases and git calls pins it with five new bites (Tasks 1, 4, 5, 7); `Git.run` builds its environment at each call and the `reftable` case has a positive control; M5b-2b's fetches pass `--no-write-fetch-head`.
- Round 13: 5 findings; applied 5, declined 0, rejected 0. Largest change: each `init`'s `.git/HEAD`, `.git/config`, `.git` and repository directory are made durable before its `fast-import` (git hardens no config), the journal marks `made` repositories and every staging clean-up removes their whole `.git` instead of running the walk on an `init` cut short (Task 4); `durable` gains `follow` for the store's root and its parent (Tasks 4, 7); the rewrite clean-up removes the empty `refs/<x>/` its own ref deletion leaves (Task 5); M5b-2b's clone is journalled.
- Round 14: 3 findings; applied 3, declined 0, rejected 0. Largest change: `test_a_bad_stream_leaves_no_crash_report` first commits through a plain `RepoSet`, so its failing batch inits nothing and the staging clean-up, not the `made` removal, must clear the crash report, marks and blobs, which gives bites (d) and (g) a test that fails (Task 4); the journal is removed with `os.unlink` and the sync-order tests patch it as `(path, *, dir_fd=None)` (Tasks 4, 5); the Task 7 to 10 test modules define their own `git`, `embedder`, `clock`, `_Crash` and `CrashingGit`.
- Round 15: 1 findings; applied 1, declined 0, rejected 0. Largest change: M5b-2b's clone and re-clone fetch each tip into `refs/hivewise/staged` and move `main` by one `update-ref --stdin` transaction, since git refuses a fetch into the branch `HEAD` names in a non-bare repository (exit 128, unborn or born); every later local fetch does the same; and the 51 ms batch and 1.3 s write figures, measured before the syncs, are re-measured and dated by Tasks 4 and 13.
- Round 16: 2 findings; applied 2, declined 0, rejected 0. Largest change: M5b-2b's scope forces `kb status` to list `[store] remote` as a path by which text leaves the machine (`_text_leaves_machine`, named by setting, with a text and `--json` test); Task 4's `recover` refuses a journal whose `repos` keys are not values `repo_of` could return, before any git call or delete, with a `..` case and bite (ac).
- Round 17: 1 findings; applied 1, declined 0, rejected 0. Largest change: on the controller's instruction `GIT_OPTIONS` gains `fastimport.unpackLimit=0` (probed on 2.54: every batch writes one pack and no loose object; the rewrite's one loose commit is packed by its gc) and `_sync_git` syncs `objects/pack`, the loose directories present, `objects`, `refs` and `.git` (about seven calls, not up to 260), with `test_a_batch_leaves_no_loose_object` and two bites; the finding made `LAYOUT` `Final` so `mypy --strict` passes.
- Round 18: 2 findings; applied 2, declined 0, rejected 0. Largest change: under ruling M5b2-R18-1 packs are capped at `PACK_LIMIT = 50` a repository: a new commit step 9 (`RepoSet._compact`, after the journal is removed, under the lock, no journal phase) runs `_clear_leftovers`, `repack -a -d -q` and `_sync_git` in each touched repository over the cap (probed on 2.54: the repack writes no `.bitmap`, `.mtimes` or `multi-pack-index`, so `GIT_OPTIONS` is unchanged, and a repack killed at any point leaves only allowlisted entries), with `test_many_batches_keep_few_packs`, `test_a_killed_compaction_reopens_whole` and two bites; decision 12 and the README Size bullet state the measured 70 µs a pack and the cap.
- Round F1: 6 findings; applied 6, declined 0, rejected 0. Largest change: the `.git` check runs, in the words of ruling M5b2-R10-1, on open, inside the walk, before any git call, and again at the start of every rewrite clean-up, with the walk run once per operation and repository (Task 4 lists the operations), never between one operation's own git calls; Task 4's refused-repository test gains an unborn `main` beside one object in an allowlisted `.git` (bite (f)), Task 7's outside repositories are made as the adapter makes one (`_adapter_repo`), and Task 1's descriptor fake is a Python script on a descriptor from 100 up.
