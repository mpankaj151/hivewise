# Hivewise M5b-2b Remotes Implementation Plan (the git store's remote: clone, push with pins, pull, rebase, erasure at the remote)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A git store can name a remote, `[store] remote = "<a directory>"`: one bare repository for the root and one for each scope. Every batch is pushed all-or-nothing through the root's pins, a second directory clones it, clones pull each other's batches, a diverged clone is rebased under the store's own rules or refused, and every rewrite is pruned at the remote and in every clone that pulls it. This closes M5b.

**Architecture:** One plan, 16 tasks, no split.
- **Pins (U2-1).** The root repository's tree holds one git link (mode 160000) at `scopes/<kind>/<n>` for each scope repository, so the root's `main` names the whole store. Every batch that commits in a scope also commits in the root.
- **The remote.** `<remote>/root` and `<remote>/scopes/<kind>/<n>` are bare repositories, each held to an allowlist of its own. `<remote>/lock` is the remote's `flock`, `<remote>/push.json` its journal, `<remote>/check` a keyed check of the KB secret, `<remote>/id` its identity. The adapter never runs `git push`: it runs `git fetch` and `git update-ref` inside the remote, with `GIT_OPTIONS`.
- **Push.** Under the remote's lock: journal, fetch each scope's commit into a staging ref of its remote, fetch the root's, move the root's `main` by compare-and-swap (the commit point), advance each scope's `main` to its pin, prune each rewritten repository, remove the journal. Whoever next takes the lock finishes or undoes a push that died.
- **Pull and clone.** `RepoSet.commit(onto=...)` fetches each pinned tip into `refs/hivewise/staged` and lands it through the journal M5b-2a built, so a clone, a pull and a re-clone recover as a batch does. The journal also carries the clone's new `local/sync.json` record, so the record lands with the commit, never after it (ruling M5b2b-R15-1).
- **Sync.** A write takes the remote's lock, pulls, runs, commits and pushes before it lets go, so clones that can reach the remote never diverge. A clone that wrote while the remote was out of reach is rebased: a file-level three-way merge, loaded and checked against the store's rules (erased persons, tombstones, revoked keys, approvers, ids). A conflict, a rule it breaks, or a remote rewritten under it makes the clone read-only until `kb store reclone`.

**Tech Stack:** Python 3.12 (uv-managed), the uv workspace, pydantic 2, typer, pytest, ruff, mypy, as M5b-2a leaves them. **No new dependency:** git through the `git` executable by `subprocess`; `uv.lock` does not change.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Store adapter interface", last paragraph: "the git adapter keeps one repo per scope".
- "Privacy pipeline > Where text leaves the machine": "`kb status` lists every path by which text leaves the machine".
- "Identity and scopes > Harvester keys": "Ingest rejects revoked keys. Items from that key with an ingested_at after the compromise time are set to held".
- "Ingest" steps 1 and 2 (the approver reads the scope; the tombstone check).
- "Error handling": "Fail closed on privacy, fail soft on availability"; "Writes are transactional per batch. The git adapter rebases and retries on non-fast-forward pushes"; "Git history rewrite after a forget invalidates every clone. The adapter detects rewritten history and refuses to push from a stale clone until it re-clones".
- "Security" and "Security > Erasure": "Git store | History rewrite; every clone must re-clone".
- "Milestones > M5" and its exit.

It builds on M1 to M5b-2a, all merged (main is d3357fe). The settled inputs: M5b-2a's plan (`docs/superpowers/plans/2026-11-24-hivewise-m5b2-git-adapter.md`, "Later part" and its Global Constraints), M5b-2a's record (`docs/superpowers/followups/2026-11-24-m5b2a-deferred.md`), M5b-1's record, the rulings files, and the user's decisions U-1, U-2 and U2-1 to U2-4. A deviation found during the build is a fix to this plan, made by the controller.

## Decisions for the user

Six choices are the user's. Each has a recommendation, and the plan below is written to the recommendation. The controller asks before the build; a different answer changes the tasks named.

### Decision 1: two clones changed the same record

A clone that wrote while it could not reach the remote holds commits the remote lacks. If another clone changed the same file meanwhile (one item's state, one item's `votes` file, one cursor), a rebase must choose.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Refuse, and keep both (recommended)** | The rebase stops. The clone keeps its commits, becomes read-only (`kb status` says `diverged (conflict)`), and the operator runs `kb export`, `kb store reclone --discard-unpushed`, then `kb import`, which queues the local claims for review again. | An operator step. Nothing is dropped silently. Rare, since a clone that reaches the remote never diverges (Decision 6). |
| B. The remote wins | The local change to that file is dropped and counted. | A vote, a state change or a merged source can vanish with only a count to show for it. |
| C. Merge each record kind by its own rule | Votes are united, states compared, cursors take the later. | A rule and tests for every record kind, about three more tasks, and each rule is a place to be wrong. |

Changes: Task 10.

### Decision 2: what a stale clone may do

Every removing batch rewrites history (M5b-2a's decision 8), and with pins it rewrites the root too. So after any `kb forget`, discarded candidate or deleted vote on one clone, every other clone holds pre-rewrite history: the spec's stale clone.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Re-clone in place when nothing is unpushed; otherwise read-only (recommended)** | A stale clone with no unpushed commit adopts the rewritten history at its next pull and prunes its own objects, with no operator. One with unpushed commits refuses to push and to write (`diverged (stale)`), still reads and exports, and waits for `kb store reclone --discard-unpushed`. | A stale clone with unpushed work needs the operator, and its unpushed writes, a forget among them, must be made again after the re-clone. The command's output says so. |
| B. Always refuse until the operator re-clones | As the spec's sentence reads at its strictest. | Every discarded candidate on one machine stops every other machine until someone runs a command there. |
| C. Rebase unpushed work over the rewritten history too | No operator. | The merge base is the erased history, fetched back to do it. Departs from "refuses to push from a stale clone". |

Changes: Tasks 8 to 11.

### Decision 3: a remote shared between machines through a mounted share

U2-4 allows any path. The remote's lock is `flock` on `<remote>/lock`. It keeps one clone's prune from deleting what another clone's push just fetched. No test can show `flock` holding between two machines over NFS or SMB (no network in tests), and on some mounts it is local to each machine.

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Allowed, with the requirement stated (recommended)** | The README says a shared remote needs a file system on which `flock` is honoured between every machine that uses it and files owned by the same user, that this is not tested, and how to rebuild a remote from a clone (`kb store sync --seed` into a new directory). Tested: clones on one machine. | On a mount that ignores `flock`, a prune can race a push and corrupt the remote's repositories. Every clone is a full copy, so the remote is rebuilt, but someone must notice. |
| B. A lease lock that needs no `flock` | A lock directory with an owner file, broken by hand (`kb store unlock`) when its owner died on another machine. | One more task; a crash on another machine blocks every clone until someone unlocks. |
| C. One machine only in 1.0 | The README says the remote is a second disk, never a share. | The main use of a remote, two machines, waits. |

Changes: Task 16 (A); a new task after Task 5 (B).

### Decision 4: when a clone pulls

| Option | What it does | Cost |
| --- | --- | --- |
| **A. At open, before every write, and on `kb store sync` (recommended)** | Every `kb` command opens the store, so it pulls. A long-running `kb serve` that only reads sees new batches when another local process pulls (a scheduled `kb store sync`), through the generation counter. | A read-only `kb serve` is as stale as its last local pull. Each open costs about two git calls in the remote (about 35 ms here). |
| B. A, and a read pulls when its last pull is older than an interval | Fresher reads. | A read then takes both locks and can reload the whole store (3.3 s at 10,000 items). |
| C. Only on `kb store sync` | Cheapest opens. | Every write on a clone that has not synced diverges, and under Decision 1 that needs an operator. |

Changes: Task 9.

### Decision 5: a write while the remote cannot be reached

| Option | What it does | Cost |
| --- | --- | --- |
| **A. The write stands locally and is pushed later (recommended)** | The batch commits, `kb status` says `git remote: unpushed (unreachable)`, and the next open, write or `kb store sync` pushes it. The spec: "fail soft on availability". | The clone can diverge while offline, which is where Decisions 1 and 2 apply. |
| B. The write fails | No clone ever diverges; no rebase is ever needed. | An unmounted share stops `kb harvest`, review and `kb forget`. The spec's rebase sentence would have nothing to do. |

Changes: Tasks 9 and 10.

### Decision 6: the remote's lock is held for the whole write

| Option | What it does | Cost |
| --- | --- | --- |
| **A. Lock, pull, write, push, unlock (recommended)** | Two clones that reach the remote take turns, each on the other's result. No rebase runs while the remote is reachable. | One clone's slow write (its embedding runs inside the store's lock, M5b-2a's decision 6) holds every other clone's writes. A write that waits 30 s for the lock fails with a fixed line and writes nothing. |
| B. Commit first, then lock and push; rebase when the remote moved | Shorter lock. | Any removing batch on one clone strands a concurrent batch on another (Decision 2), so two busy clones need an operator often. |

Changes: Tasks 9 and 10.

## Verified facts

- verified 2026-11-25, from the tree at d3357fe, read from the code: every signature in the Interfaces blocks that is marked "(exists)"; `Git.run` builds `[executable, "--git-dir=<repo>/.git", *GIT_OPTIONS, *args]` and reads `GIT_OPTIONS` from the module at each call; `RepoSet._tree` refuses every entry that is not `100644 blob`; `RepoSet.commit` stages `sorted(groups)`, and `_roll_forward` moves each branch with `_move(new, old)`, matches each working tree to its tip and ends in `_finish_batch`; `_parse_journal` already accepts a null `new`; `GitStore._load` calls `index.replace` only when it embedded something; `StoreLock._release` swallows a failed `LOCK_UN` and keeps the descriptor; `VectorIndex` keeps one connection for its life; `StoreConfig` has no `remote`; `_text_leaves_machine` names `dsn_env` for Postgres; `ingest_context.tombstoned` and its private `_blocks`; `persons_named`, `restore_checks`, `author_keys`, `keyed_hash`; `ScopeGraph.from_persons(...).can_read(person_id, scope)`; `Person.teams`; `KeyRecord.revoked_at` and `compromised_since`; `Item.signer_key_id`, `ingested_at`; `MergedSource` (`item_id`, `author`, `content_hash`, `signer_key_id`, `ingested_at`).
- verified 2026-11-25, `git-scm.com/docs/git-fetch` (page fetched; last updated in 2.56.0): `--no-write-fetch-head` "tells Git not to write the file"; `--auto-maintenance` "Run `git maintenance run --auto` at the end ... This is enabled by default"; `--upload-pack`: "`--exec=<upload-pack>` is passed to the command to specify non-default path for the command run on the other end"; `--update-head-ok`: "By default `git fetch` refuses to update the head which corresponds to the current branch"; `--no-recurse-submodules`; `--no-tags`; a refspec's leading `+` overrides "what's not allowed as an update".
- verified 2026-11-25, `git-scm.com/docs/git-config` (page fetched; last updated in 2.56.1), SCOPES: "Protected configuration refers to the system, global, and command scopes", and the command scope is "`GIT_CONFIG_{COUNT,KEY,VALUE}` environment variables and the `-c` option". The page is too long to fetch whole, so the variables below were read from git-config(1) of the local git 2.54.0 (`man git-config`): `safe.bareRepository` "`explicit`: Git only works with bare repositories specified via the top-level `--git-dir` command-line option, or the `GIT_DIR` environment variable", respected only in protected configuration; `safe.directory` "By default, Git will refuse to even parse a Git config of a repository owned by someone else", respected only in protected configuration; `fetch.unpackLimit` "If the number of objects fetched over the Git native transfer is below this limit, then the objects will be unpacked into loose object files. However if the number of received objects equals or exceeds this limit then the received pack will be stored as a pack ... If not set, the value of `transfer.unpackLimit` is used instead"; `transfer.unpackLimit` "The default value is 100"; `repack.writeBitmaps` "Defaults to true on bare repos, false otherwise"; `protocol.allow`: `file` has the policy `user` by default, `never` "protocol is never able to be used"; `fetch.recurseSubmodules` "Defaults to on-demand".
- verified 2026-11-25, `git-scm.com/docs/git-fast-import` (page fetched; last updated in 2.56.1): "`160000`: A gitlink, SHA-1 of the object refers to a commit in another repository. Git links can only be specified either by SHA or through a commit mark."
- verified 2026-11-25, `git-scm.com/docs/git-merge-base` (page fetched; last updated in 2.43.0): `--is-ancestor` "exit with status 0 if true, or with status 1 if not. Errors are signaled by a non-zero status that is not 1."
- verified 2026-11-25, git's source at tag v2.54.0 (`raw.githubusercontent.com/git/git/v2.54.0`): `environment.c` defines `local_repo_env` with `CONFIG_DATA_ENVIRONMENT` (`GIT_CONFIG_PARAMETERS`) and `CONFIG_COUNT_ENVIRONMENT` among its entries; `connect.c`'s `git_connect`, in the branch that spawns the remote command through the shell, has "remove repo-local variables from the environment" and pushes every entry of `local_repo_env` into the child's environment list. So a `-c` given to `git push` never reaches `receive-pack`.
- verified 2026-11-25, measured in the session scratchpad on git 2.54.0 (Apple Git-157) with M5b-2a's `git_environment` and `GIT_OPTIONS`, in throwaway repositories (`m5b2b-plan/probe1.py`, `probe2.py`, `probe3.py`; nothing in the repo was touched):
  - **A git link.** `M 160000 <sha> scopes/team/platform` in a fast-import stream gives `160000 commit <sha>\tscopes/team/platform` in `ls-tree -r -z`. A link to a commit the repository does not hold passes `fsck --strict` (0) and `gc --prune=now` (0), and a fetch of that root into a bare repository succeeds.
  - **A bare repository.** `init --bare --template= --ref-format=files --initial-branch=main --object-format=sha1` makes `HEAD`, `config`, `objects/info/`, `objects/pack/`, `refs/heads/`, `refs/tags/` and nothing else; its `config` is `[core]`, `repositoryformatversion = 0`, `filemode = true`, `bare = true`, `ignorecase = true`, `precomposeunicode = true`.
  - **A fetch run inside a bare repository,** from a non-bare one, with `--no-write-fetch-head --no-auto-maintenance --no-tags --no-recurse-submodules`, `--upload-pack='git <GIT_OPTIONS> upload-pack'` and `+refs/heads/main:refs/hivewise/staged/<oid>`: exit 0, the ref made, no `FETCH_HEAD`, no other entry. Without `-c protocol.file.allow=always` it exits 128. No git process is alive after it returns.
  - **A fetch into a non-bare repository's `refs/hivewise/staged`:** exit 0, no `FETCH_HEAD` (with the flag left out, `FETCH_HEAD` is written). Into `refs/heads/main`: exit 128.
  - **`transfer.unpackLimit`.** With `=0`, and with the default, a 4-object fetch leaves 4 loose objects; **with `=1` it leaves one `pack-<id>.pack`, `.idx` and `.rev` and no loose object.** `fetch.unpackLimit=1` does the same. So M5b-2a's proposed `transfer.unpackLimit=0` is wrong, and this plan pins `=1`.
  - **Compare-and-swap in a bare repository.** An `update-ref --stdin` transaction whose `update` names a wrong old value exits 128, moves nothing and leaves the staging ref. After a transaction that deletes the last ref under `refs/hivewise/staged/`, git removes that directory.
  - **Ancestry.** `merge-base --is-ancestor` exits 0 for an ancestor, 0 for a commit and itself, 1 the other way, 1 both ways for unrelated roots, and 128 when the first commit's object is gone (after a rewrite and prune).
  - **A rewrite at a bare remote.** After the move to an unrelated root commit, the removed file's text is still in an object; after `reflog expire --expire=all --expire-unreachable=all --all` and `gc --prune=now --quiet` it is in none (137 ms), and `fsck --strict` is 0. That gc writes a `pack-<id>.bitmap`; with `-c repack.writeBitmaps=false` it writes only `.pack`, `.idx`, `.rev` and `packed-refs`.
  - **A clone that pulls a rewrite:** fetch into `refs/hivewise/staged`, move `main` by compare-and-swap to the unrelated root, expire, `gc --prune=now`: the removed text is in no object of the clone.
  - **`safe.bareRepository=explicit`:** with `--git-dir=<bare>` exit 0; by discovery from inside the bare directory, exit 128.
  - **Hooks.** With five executable hooks planted in a bare remote's `hooks/` (`reference-transaction`, `pre-receive`, `update`, `post-receive`, `post-update`), a fetch run in the remote, an `update-ref --stdin`, a fetch from the remote and a gc, all with `GIT_OPTIONS`, run none of them. **A `git push` to the same remote with the same `GIT_OPTIONS` runs one** (the positive control, and the reason `git push` is forbidden).
  - **Cost.** Per repository: a fetch run in the remote 94 to 105 ms and an `update-ref --stdin` 29 to 31 ms with `core.fsync=all`; 56 and 23 ms with `core.fsync=none`; a `rev-parse` in a bare repository 16 ms. Ten pushes leave ten packs in the remote's repository.
- carried, verified 2026-11-24 in M5b-2a's plan and not fetched again: the git-update-ref, git-gc, git-reflog, git-commit-tree and git-init pages. The probes above re-measure their behaviour in a bare repository.

**Could not be verified, each decided fail closed:**
- **`flock` between two machines on a mounted share,** and git's ownership check (`safe.directory`) for a remote owned by another user. No test may reach a network or another user. Decision 3; the adapter sets no `safe.directory`, so a remote owned by someone else fails with a fixed error.
- **The same probes on CI's git 2.56.1.** Task 1's tests pin each one on the git the suite runs on.
- **The wall time of the three suites and the matrix with a remote.** From the costs above a batch that touches a scope costs about 0.2 s more with `core.fsync=none` and 0.35 s with it; the estimate is 400 to 700 s more on a gate of about 1100 s. Tasks 14 and 15 measure it; decision 30 is the mitigation.
- **`git merge-tree`.** Not used (decision 25), so not probed.

## Global Constraints

### Inherited

Everything in the M1 to M5b-2a plans' Global Constraints still binds, and so does every ruling in the records under `docs/superpowers/followups/`, the M4 standing rulings, the M4c-1, M4c-2, M5, M5b and M5b-2 loop rulings (among them R3-1, R4-1, R10-1, R10-2, M5b-R4-1b, M5b-R7-1, M5b-R7-2, M5b2-R10-1, M5b2-R12-1, M5b2-R18-1), the user's decisions U-1, U-2 and U2-1 to U2-4, and M5b-2a's build rulings (PF-1 to PF-15, T1-1 to T12-1, FW-1 to FW-3). None is reopened. That includes:
- Secrets, tokens, keys, session values and link codes never appear in logs, exceptions, output, responses, audit rows, exports, erasure reports, git commits, commit messages, author fields, refs or branch names, or test assertions. **The KB secret never reaches a remote.**
- Every leak check is a bare boolean computed before any equality over the same text, has a positive control, and looks for text the fixture holds. A test helper that takes a secret starts with `__tracebackhide__ = True`. Fixtures are synthetic.
- Error messages name types or fixed words only. Git's stderr is never read.
- The scope filter runs inside every query; the per-scope repositories are its second enforcement, at the remote too.
- `HIVEWISE_TEST=1` enables nothing new. No test reads a real `~` path.
- Every Global Constraint of M5b-2a's "Git" section holds for a local repository as written there: the environment built from nothing, `GIT_OPTIONS`, `--git-dir` named, the walk, the `.git` allowlist, one durability helper, one identity, the commit message, every ref deletion `--no-deref`.

### Remotes

- **No network.** No test opens a socket or reaches a remote over a network. Every remote a test makes is a directory under `tmp_path`.
- **File-system remotes only (U2-4).** `[store] remote` is a path. Every git call carries `protocol.allow=never`; a fetch alone adds `protocol.file.allow=always` (`FETCH_OPTIONS`). `Git.fetch` refuses a source that is not an absolute path before git starts. No credential is ever read.
- **No `git push`, no `receive-pack`.** The adapter moves a remote only by running `git fetch` and `git update-ref` in the remote's own repository, `--git-dir=<bare directory>`, with `GIT_OPTIONS` on every call. Every fetch names `--upload-pack` as the same git with `GIT_OPTIONS` and `upload-pack`.
- **Every fetch** passes `--no-write-fetch-head`, `--no-auto-maintenance`, `--no-tags`, `--no-recurse-submodules` and `transfer.unpackLimit=1`, into a local repository or in a remote. No `.git` and no bare repository ever holds a `FETCH_HEAD`. No fetch names `refs/heads/main` as its destination: a local one lands in `refs/hivewise/staged`, a remote one in `refs/hivewise/staged/<40 hex>`.
- **A bare remote holds only what the adapter makes** (ruling M5b2-R10-1): `HEAD` (exactly `ref: refs/heads/main`), `config` (the `[core]` lines `init --bare` writes, `bare = true`), `objects/` (as a local `.git`'s), `refs/` (only `refs/heads/main` and `refs/hivewise/staged/<40 hex>`) and `packed-refs` (only those). `GIT_OPTIONS` gains `repack.writeBitmaps=false`, so a bare gc writes no `.bitmap`. The check runs before an operation's first git call in that repository, and again after every prune. Anything else is `StoreError(REMOTE_DAMAGED)`: a `hooks/`, an `info/`, a `description`, another ref, `objects/info/alternates`, any other config line. The adapter never deletes what it did not make.
- **The remote's lock.** Every read and write of a remote runs under an exclusive `flock` on `<remote>/lock`, taken after the store's own lock and never before it. Every git run in the remote, and every local git run while the remote's lock is held (a local fetch's `upload-pack` is its child), inherits both locks' descriptors.
- **The root is the commit point (U2-1).** Nothing moves a scope's `main` at the remote before the root's `main` names that commit. No clone reads a remote whose push journal is unsettled.
- **Durability (ruling M5b2-R12-1) at the remote.** The push journal is durable before the first git call of its push that writes in the remote (P4's first `init --bare` or `fetch`); P0's `settle()` of an earlier journal and the reads of P1 and P2 come before it; every fetched object before the root moves; every ref and every pruned repository before the journal is removed. Only `hivewise_git.repos.durable` syncs.
- **The sync record is part of the commit (ruling M5b2b-R15-1).** Every commit that lands remote state carries its new `local/sync.json` record in its journal: a pull, a first clone (a pull), a reclone and a rebase's commit, through `RepoSet.commit(..., sync_record=)` (Task 7). The record is durable with the `moving` journal (R12-1). The commit, or `recover()` when it rolls that journal forward, writes the record durably before it removes the journal. So no state is reachable where such a commit stood and its `base` was not recorded. No caller writes `base` with `write_sync` after a commit that has landed. A push is not a local commit, so a push killed after its root moved at the remote is decision 39's.
- **Erasure at the remote.** After a push whose commit does not descend from the remote's old one, the adapter deletes every ref but `main` there, expires the reflogs and runs `gc --prune=now --quiet`, under the remote's lock. A removed record's text is then in no object of any remote repository, and in none of a clone's once it pulls.
- **A sync failure never fails a write that stands,** and never loses one. It is recorded in `local/sync.json` as one fixed word and shown by `kb status`.
- **The binding rule (ruling M5b2b-R13-1): never write to a remote you are not bound to, unless you are explicitly seeding.** The store's binding is `local/sync.json`'s `remote`. The directory's identity is `RemoteSet.identity()`: `<remote>/id`, or the `id` of an unsettled `push.json`. A store writes into a remote directory (`settle()`, `receive()`, a seed) only when:
  - **(a)** the directory's identity equals the store's binding; or
  - **(b)** the directory is empty (no identity and no `<remote>/root`) and the store has bound no remote: no `local/sync.json` with a `remote`, no `local/secret`, no commit and no `clone_secret`. This is the open's seed, and the only implicit one.
  - The operator's two explicit commands bind afresh, each through `Sync.bind`: `kb store sync --seed` into a directory with no root (U2b-3's rebuild), and `kb store reclone` from a directory that has an identity (the way out of U2b-1 and U2b-2).
  - **Every binding is durable (R12-1) before the first git call that touches the remote:** a first clone binds after its secret pre-check and before its `settle()`; a seed binds after its first commit and before its push, whose `Push.id` is the bound identity.
  - **Every other case refuses and writes nothing to the directory** but the `lock` file `held()` opens: `missing` (`last = "unreachable"`; `REMOTE_UNREACHABLE` for a store with no commit) when the directory has no identity, an empty directory facing a bound store among them, and `stale` when the identities differ. `standing()` decides this before `settle()`, and `Sync.push` and `Sync.pull` check it again before their first git call.
  - Cost: a store bound by a clone that never landed is cloned again into a fresh directory, or has `local/` removed by hand; a store whose seed push never landed, and a store with commits that never had a remote, are seeded with `kb store sync --seed`. The README says so.

### Decided where the spec is silent

Numbered on from M5b-2a's twenty-two. Each is a decision, why, and its cost if wrong.

23. **A remote is `<remote>/root` and `<remote>/scopes/<kind>/<n>`, bare, beside `lock`, `push.json`, `check` and `id`.** `id` is 32 random hex digits that the seeding store draws and binds before its push (`Push.id`), written by that push; a clone records it in `local/sync.json`, so a store pointed at another remote never takes that remote's history for its own. It mirrors the store's tree, so a path maps both ways with no table. Any other entry at the top of `<remote>` is ignored, as at a store's root. Cost: the layout is fixed with layout 2; a change is a layout change (U2-3).
24. **A clone is a batch.** It uses M5b-2a's `staging` and `moving` journal with every repository marked `made`, not a new `cloning` phase: a clone killed before its refs move is undone by `recover()`, and the next open clones again; one killed at or after its `moving` journal is finished by `recover()`, which writes the journal's sync record, `base` among it (ruling M5b2b-R15-1). Cost: none found; it is one recovery path fewer than M5b-2a's sketch.
25. **A rebase merges whole files and never a file's lines.** `git merge-tree` is not used. A path changed on both sides is a conflict even when the lines differ, because a line-merged record is text neither clone wrote. Cost: two clones that each add a vote to one item conflict.
26. **A rebased state is checked by six rules before it is committed** (Task 10): no record one side contributed names a person the other side erased; no item one side added or promoted from a shared candidate, and no merged entry it added, is blocked by a tombstone the other side wrote; none, and no corroboration it added, is signed by a key the other side revoked, at or after its revocation or after its compromise time; none is approved by a person the other side removed from its scope; no id is both a row and a merged entry; and, the general rule (ruling M5b2b-R4-1), no record one side contributed other than an item's own row carries a reference to an item the other side forgot or tombstoned: a vote, dispute, notice or outbox message naming its id, or a link, merged entry or proposed answer the side added to an item. It matches by item id against the `item_id` of each tombstone the other side holds and this side lacks (by `keyed_hash`, as the store keys them); its person half is the first rule, matched against the erased set, which reaches a merged entry's and a corroboration's person (a corroboration names no item id). Audit rows are outside it: they never carry text (spec, "AuditEvent ... never claim text or hashes"), and the spec keeps them through an erasure ("Audit log | Holds item ids only, so it is kept"). A needs-review chunk names no item id and no person id, so there is nothing to match. A breach refuses the rebase (`diverged (rules)`). Cost: the adapter cannot apply the spec's own remedy (hold the item, withdraw it), which lives above the store, so an operator re-queues the claims through `kb import`; a rebase is refused where a smarter merge could have dropped the record, and the user then reclones. Two clones that each ingest the same claim under two ids both stay active; the spec says `content_hash` is not unique.
27. **`<remote>/check` holds `HMAC-SHA256(KB secret, "hivewise-remote-v1\n")`.** A clone whose secret gives another value is refused, since with the wrong secret no tombstone matches and a forgotten claim would come back. It is no secret: a 256-bit key cannot be found from one tag, and tombstones at the remote are the same kind of value. Cost: a restore with a new secret (`kb import --restore`) changes it, and every other clone is refused (`git remote: secret`) for good: it is cloned again into a new directory with the new secret in `secret_env`'s variable, and its unpushed work, if any, goes over by `kb export` and `kb import`.
28. **The rebase's unit is the whole backlog,** not each commit: the base is the last root both sides held, ours is the working tree, theirs the remote's tip. A local rewrite leaves no single commits to replay. The rebase's commit is a rewrite whenever the backlog holds a removing batch, read from what the backlog recorded (`RepoSet.rewrote_since(base)`: a removing batch's root commit is `rewrite <name>` with no parent, decision 35) or from a path ours deleted since the base, so its push prunes the remote; an offline `delete_vote` that leaves another vote, or an offline `edit_candidate`, changes a file and deletes none, so ruling T5-3 never fires for it. Cost: the rebased backlog is one commit. Audit rows keep their order by batch name, so two clones' rows interleave by sequence and nonce, not by wall time.
29. **`transfer.unpackLimit=1` on every fetch** (M5b-2a's carry, corrected by measurement): every fetch lands one pack, which `PACK_LIMIT` bounds, at the remote too.
30. **The contract and matrix fixtures with a remote stub `durable` and run git with `core.fsync=none`** (`hivewise_git.testing._fast`, extending ruling PF-3; a monkeypatch of `GIT_OPTIONS`, no product switch). Cost: those suites do not exercise git's own syncs; Tasks 6, 7 and 12 keep the real ones.
31. **An existing directory with no remote identity, where the clone's `local/sync.json` records a `remote` (it is bound), is "unreachable",** not an empty remote to seed: a share that is not mounted leaves its mount point. It is one case of the binding rule (ruling M5b2b-R13-1, Global Constraints), which also covers a clone killed at any step after its binding. `kb store sync --seed` seeds it on purpose. Cost: an operator who really emptied the remote must pass `--seed`.
32. **The remote's directory must exist; the adapter never makes it.** A store with no commit yet needs its remote reachable, or the open fails with a fixed line. Cost: `mkdir` by hand before the first `kb init --remote`.
33. **A clone reads the KB secret once, from the variable `[store] secret_env` names,** and writes `local/secret`. After that the file is the secret (M5b-2a's decision 20). The first clone's operator gets it with `kb export --secret-out`. Cost: none beyond U-1's.
34. **Harvest cursors and source states are records of the store, so two clones share them.** Two machines that harvest the same source into one remote each move one cursor. Cost: the README says to harvest a source on one clone; fixing it means per-clone cursors, a layout change, post-1.0.
35. **Every removing batch rewrites the root as well as the scopes it touched,** so no old pin survives. Cost: every other clone fetches those repositories whole at its next pull (a local copy of a few megabytes) and prunes.
36. **The lock wait at the remote is 30 s** (`REMOTE_LOCK_TIMEOUT`), then `the git store's remote is locked`: a write is refused and writes nothing; an open or a `kb store sync` goes on without the remote.
37. **A remote is pushed to by the user who owns it.** The adapter sets no `safe.directory`. Cost: Decision 3.
38. **Reads never touch the remote.** Cost: Decision 4.
39. **A push killed after its root moved at the remote, and pruned there before this clone reopens, reads `stale` (ruling M5b2b-R15-1).** The case: a push killed after P6 and before its `write_sync`, finished by another clone's `settle()`, then followed by any removing batch on another clone before this clone reopens. That batch rewrites the root (decision 35), and P8's prune removes both this clone's root L and its `base`. So `descends` cannot reach either one, and no marker written before `receive` can tell a push that landed from one that was undone. The clone reads `stale`, and Task 9 sets `blocked = "stale"`. `kb status` says `git remote: diverged (stale); run kb store reclone`, a plain `kb store reclone` refuses with `UNPUSHED`, and `kb store reclone --discard-unpushed` is the way out. Nothing is lost, since the batch is already at the remote. The same kill followed by a non-removing batch, or by none, is still `behind` or `synced` (Task 8's `remote.descends("", L, R)` row, and the `L == R` row). Why: a push is not a local commit, so ruling R15-1's journal cannot carry its base. Cost: a rare kill followed by another clone's removing batch costs the user one reclone, with no data loss. The README's limits say so, and Task 11's `test_a_killed_push_pruned_elsewhere_is_recloned_with_nothing_lost` expects that state.

### Decided carries

Every line carried to M5b-2b, with its task. `grep -rn -i "M5b-2b" docs/superpowers/followups/` on d3357fe names only M5b-2a's record; M5b-1's open lines are the ones that record lists.

| Carry | From | Lands in |
| --- | --- | --- |
| `_match_tip` refuses non-`100644` entries; the root's tree must skip `160000` | M5b-2a record, "Carried from the build" | Task 4 |
| `RepoSet.commit` stages scopes before the root and writes its git links; every batch that commits in a scope commits in the root; the four changed tests | M5b-2a plan, "Forced" | Task 4 |
| The lock excludes no other clone; a prune at a remote needs its own | M5b-2a record, multi-process notes | Task 5 (`<remote>/lock`), Task 6 |
| A pull or rebase that holds the exclusive lock past 30 s fails stale readers (PF-15) | same | Accepted; README, Task 16 |
| Two first opens race on `mkdir`; a clone must not widen it | same | Task 9: a clone runs after `_make_root`, under the lock |
| The lock's fairness gap (T8-2) | same | Task 5: the remote's lock is a `StoreLock`, opened for each block, and `RemoteSet` keeps the yield across them |
| One `Git` serves one open store (T8-3) | same | Task 9: the remote's runner is its own `Git` |
| Only a load under the exclusive lock writes the vector index (T8-1) | same | Task 9: a pull reloads under it, and drops the rows of items that left |
| A pull or rebase raises `local/generation` (PF-12) | same | Task 7 (`_finish_batch`), Task 9's test |
| A batch costs more than planned; a push adds to it | M5b-2a record | Measured above; Task 16 measures the finished store |
| Every removing batch rewrites, so each is a rewrite at the remote | M5b-2a record | Task 6 |
| `_no_sync` for suites with a remote | M5b-2a record | Decision 30; Tasks 14 and 15 |
| `VectorIndex.load` reopens when the file's inode changed | Final review, parked | Task 3 |
| A failed `LOCK_UN` keeps the flock | Final review, parked | Task 3 |
| `transfer.unpackLimit=0` on fetches | Task 13 of M5b-2a, proposed | Decision 29: `=1`; Task 1 |
| Bare remotes, `--git-dir` named, `safe.bareRepository` | "Forced" | Tasks 1 and 5 |
| `protocol.file.allow=always` only | "Forced", U2-4 | Task 1 |
| No git in a remote without `GIT_OPTIONS`; no `git push`; the hook test | "Forced" | Tasks 1, 5 and 13 |
| `--no-auto-maintenance`, no child outlives `Git.run`; `--no-write-fetch-head` | "Forced" | Task 1; Tasks 9 and 12 look for `FETCH_HEAD` |
| Rebase and retry on a non-fast-forward (M5b-1 lines 187, 218) | Spec; "Forced" | Tasks 8 and 10 |
| The required two-clone test, each clone running a `merge` | M5b plan | Task 10 |
| A replayed batch checked against the store's rules; the compromised-key test | "Forced" | Task 10 |
| The rewrite at the remote and its prune (M5b-1 lines 219, 220, 235) | "Forced", U2-4 | Task 6; Task 13 |
| The stale clone and `merge-base --is-ancestor`, pinned by a test (lines 222, 238) | "Forced" | Tasks 1 and 8 |
| A re-clone needs the secret (U-1) | "Forced" | Task 9 (decision 33) |
| `kb status` lists `[store] remote` | "Forced" | Task 2 (the line), Task 11 (the command) |
| The clone path: `local/` and the secret first, `init`, fetch into the staging ref, `update-ref`, durable, a journal, a killed clone | "Forced" | Tasks 7 and 9; decision 24 |
| The git-only scope-leak test with bare remotes (line 221) | "Forced" | Task 13 |
| A remote-tracking ref pins objects; new ref namespaces join the allowlist | "Forced" | None is written locally; the remote's are `BARE_RULES`, Task 5 |
| R10-1 for bare remotes | "Forced" | Task 5 |
| A re-clone with another embedder raises `EmbedderMismatch` (line 213) | "Forced" | Task 9 |
| All-or-nothing at the remote (lines 202, 234) | U2-1 | Tasks 6 and 12 |
| When a store pulls; a push that fails; a removing batch refused; a re-clone command; the reload | "Open questions" | Decisions 4 to 6; Tasks 9 to 11 |
| The three suites and the matrix with a remote (lines 53, 207, 210) | M5b's exit | Tasks 14 and 15 |
| Task 12's `_no_sync` docstring; Task 10's duplicated fixture | M5b-2a Final-wave lines left deferred | Task 6 (the docstring); Task 9 (`testing._contract_store`, which Task 14 uses; M5b-2a's three fixtures stay as they are) |
| M5b-2a's other deferred Final-wave lines (Task 2's removed-line case, Task 9's person probes and its tombstone after a reopen, Task 11's `_NOT_POSTGRES` typing and DNS-dependent test) and its deferred Minors | M5b-2a record | Not M5b-2b's; Task 16's record lists them for M5c or post-1.0 |
| `git_email` uniqueness | M3b-2 | post-1.0 |
| The Helm chart, public docs, licences, history scan, measured exit, `check_times` on the push route, the `--secret-out` unlink, the corpus escape guard, `delete_person` against `erasable_ids`, chunking in `embed`, a CI job on an older git | M5 plan and records | M5c |

### Environment, tests and commits

- **Postgres in tests:** as before; they skip cleanly without `HIVEWISE_PG_DSN`. CI runs `pgvector/pgvector:0.8.7-pg17`.
- **Strict mypy refuses implicit re-exports.** Import each name from the module that defines it.
- **A test writes every format or separator character as a `\u` escape.** The Edit tool writes a `\u` escape as the raw character, so check after editing.
- **Every test must be able to fail.** Each task has a bite-check step: copy the named module into a private subdirectory of the session scratchpad, apply the named mutation there, run the named test with the copy first on `PYTHONPATH`, see it fail, and confirm `git status --short` is empty. The worktree is never edited for a bite check.
- **A leak probe looks in the working tree as well as the objects,** and in a remote in every object of every bare repository: `git cat-file --batch-all-objects --batch`, plus the bytes of every file under the remote and what inflates from them (`testing._remote_held`). The repositories it probes come from a walker of its own (`testing._repositories`, `testing._bare_repositories`), asserted equal to the code's list.
- **A crash is simulated** by `CrashingGit` raising a `BaseException` at a chosen call, never by killing a process. A failure is the same with a `GitError`.
- **The sketches' shorthand.** Each test module defines what it needs itself; no test module imports another. In every task's sketches:
  - **"a recording Git"** is a `Git` subclass defined in the test module, as `test_git_repos.py`'s `RecordingGit` is: `run(self, repo: Path, *args: str, **kwargs: Any)` appends `(repo, args)` to `self.calls` and returns `super().run(repo, *args, **kwargs)`. "Ran no command" is `calls == []`; "ran no fetch" is no entry whose `args[0]` is `"fetch"`.
  - **"`CrashingGit(<error>)` at call i"** of a recorded list `calls` is `CrashingGit(<home>, <error>, testing._crash_on(cmd, k), after=<after>)`, with `cmd = calls[i][1][0]` and `k` the number of entries of `calls[: i + 1]` (the calls of that runner only) whose subcommand is `cmd`. A `CrashingGit` counts every call it runs from the moment it is made (`counts`), so `calls` is the recording Git's whole list from the moment it was made, and the `CrashingGit` takes its place at that same moment: for a `GitStore`, each is the `git=` (or `remote_git=`) of the same open, so the open's own calls (`recover()`'s and `unborn("")`'s `rev-parse`, the synchronise's reads in the remote) are in `calls`; for a `RepoSet`, `RemoteSet` or `Sync`, each is the runner the set is built with, and the set is built for the operation. `i` ranges over the entries the sketch names (an operation's calls, "step 5's calls", "each local git call" of a command), never over an open's, and `k` is still counted over the whole of `calls[: i + 1]`. A helper that returns only an operation's calls (Task 12's `_calls`) also returns, for each runner, how many calls of each subcommand that runner made before the operation, and `k` adds that number. "Before and after" runs each `i` with `after=False` and with `after=True`. "At its n-th `<subcommand>`" is `testing._crash_on("<subcommand>", n)`, with `n` counted the same way, from the runner's making (an open's calls included). `_Crash` stands for `_Crash()`, and `<home>` is the replaced runner's own `home`.
  - **"The killed commit stood"** means, read after the kill and before any reopen: `local/journal.json`'s phase is `"moving"`, or there is no journal and the root's tip differs from its tip before the operation (Task 12's `_stood`). A commit's step 9 compaction runs git after its journal is gone, so "no journal" alone does not say the commit was undone. "Did not stand" is the negation: a `"staging"` journal, or no journal and the root's tip unchanged.
  - **Items.** `x`, `y`, `z`, `F`, `T` and the other one-letter items are `make_item(claim=<a claim of its own>)` (`hivewise_core.testing.factories`: author `ALICE`, scope `team:platform`, one source captured at `T0`) unless the sketch says more. An item's `.id` is `item.core.id` (`Item` has no `id`). A store call written without its keyword `actor` passes `actor="ingest"` for `insert` and `actor="p0"` for any other call; `get(i)` written without a reader is `get(i, SOLO)`; `forget(item)` is `forget(item.core.id, actor="p1")`.
  - **`_held(<root>)` and `_remote_held(<remote>)`** written without `git` or a text are `testing._held(<root>, git, <text>)` and `testing._remote_held(<remote>, git, <text>)`, with the module's `git` fixture. `<text>` is the module's `MARK`, except where the sentence names its own text ("for each text", "the marker text", "the batch's text", "batch 2's text"; a batch's text is the claim of the item it writes): then that text is passed in place of `MARK`. A sketch that names no remote means the remote it is about: the module's `REMOTE`, or in Task 6 the `root` of the `RemoteSet` that sentence pushes to (a fresh remote's, where the test makes one).
  - **`<x> root`.** For stores from `testing._clones(top, ...)`, `a root` is `top / "kb-0"`, `b root` is `top / "kb-1"`, and so on (`GitStore` keeps its root private).
- **A test that could wait on a lock** runs under `testing._within`.
- **`durable` is stubbed only in contract and matrix fixtures** (`testing._fast`, decision 30). Every test of a crash, of ordering or of erasure runs the real helper.
- **Run steps:** every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5b2-venv` and runs each tool through `uv run --project .`. `pyproject.toml`'s `addopts` holds `-q`; no run step adds one. The baseline at d3357fe is about 4594 passed, 4 skipped, with Postgres (the controller confirms it). "Run → FAIL" means `uv run --project . pytest -p no:cacheprovider <the task's test files>`. The **PASS gate** of every task is the full gate, with `HIVEWISE_PG_DSN` set:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m5b2-venv && uv run --project . pytest -p no:cacheprovider && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check . && uv lock --check
  ```

- **Any command that prints environment or rendered config** starts with `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SMTP_PASSWORD -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SESSION_SECRET -u ANTHROPIC_API_KEY -u HIVEWISE_KB_SECRET`.
- **Test module basenames stay unique;** no `tests/__init__.py`. The new modules: `adapters/git/tests/test_git_remote.py`, `test_git_push.py`, `test_git_adopt.py`, `test_git_sync.py`, `test_git_clones.py`, `test_git_replay.py`, `test_git_rebase.py`, `test_git_sync_recovery.py`, `test_git_remote_erasure.py`, `test_git_remote_leaks.py`, `test_git_remote_suites.py`, and `harvester/tests/test_git_remote_cli.py`. (`harvester/tests/test_remote.py` and `test_remote_reads.py` exist and are the team server's.)
- **Shared test helpers:** `hivewise_git.testing` (ruling PF-4). Tasks 1, 5, 6 and 9 extend it; every other task only imports it.
- **Test persons** as M5b-2a: p1 Alice and p3 Carol in `team:platform`, p2 Bob in `team:finance`, all three in `org:acme`.
- **Parallel lanes.** Tasks that share a file never run in parallel. Each lane has its own venv and Postgres container, at most two full gates run at once, and a full gate runs on the merged tree after every parallel merge.
  - **Wave A, three lanes: Tasks 1, 2 and 3.** Task 1 owns `hivewise_git/git.py`, `test_git_runner.py` and `CrashingGit` in `hivewise_git/testing.py`. Task 2 owns `core/hivewise_core/config.py`, `core/tests/test_config.py`, `harvester/hivewise_harvester/cli/_common.py` and `harvester/tests/test_cli.py` (which already holds the `text_leaves_machine` tests). Task 3 owns `hivewise_git/index.py`, `lock.py`, `store.py`'s `close`, `test_git_index.py` and `test_git_two_stores.py`.
  - **Task 4 after Task 3, beside Tasks 1 and 2.** It owns `hivewise_git/repos.py`, `test_git_repos.py`, `test_git_rewrite.py` and `test_git_store.py`, and may change a commit count in any other test under `adapters/git/tests/` but `test_git_runner.py` and `test_git_index.py` (`test_git_two_stores.py` among them, which is why it follows Task 3).
  - **Task 5 after Tasks 1 and 4.** It edits `repos.py` (the rules refactor) and `lock.py` (`follow_parent`, after Task 3's change there), creates `remote.py` and `test_git_remote.py`, and extends `testing.py`.
  - **Wave B, two lanes: Tasks 6 and 7, after Task 5.** Task 6 owns `remote.py`, `test_git_push.py` and `testing.py`. Task 7 owns `repos.py` and `test_git_adopt.py`, and does not touch `testing.py`.
  - **Tasks 8, 9, 10 and 11 in that order, after Tasks 3, 6 and 7.** Task 8 creates `sync.py`. Tasks 9, 10 and 11 all edit `store.py`; Task 9 also `testing.py`; Task 10 creates `replay.py`, edits `core/hivewise_core/ingest_context.py`, and adds `RepoSet.rewrote_since` to `repos.py` with its test in `test_git_repos.py`; Task 11 owns `hivewise_git/__init__.py`, the CLI files and, after Task 2, `config.py`'s `default_config_toml`.
  - **Wave C, four lanes: Tasks 12, 13, 14 and 15, after Task 11.** Each creates or edits only test files of its own (Task 15: `harvester/tests/test_roundtrip_matrix.py`). A failure one of them finds in a source file goes to the controller.
  - **Task 16 last and alone:** `README.md`, `CONTRIBUTING.md`, `docs/`.
- **Commits:** commit after every task, one `git` command per Bash call, with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push.

## Review Focus

1. **A share that is not mounted, or an empty directory where the remote was.** A write must stand locally and say `unpushed`; nothing may treat the empty directory as a new remote, and nothing may tell the operator to re-clone from it. The binding rule (ruling M5b2b-R13-1) closes it. Pinned in Task 5 (`test_each_held_block_locks_the_directory_there_now`), Task 8 (`test_an_empty_directory_where_the_remote_was_is_missing`, `test_push_and_pull_refuse_a_directory_they_are_not_bound_to`) and Task 9 (`test_an_empty_directory_where_the_remote_was_is_not_seeded`; for a first clone, `test_a_store_with_no_commit_and_a_clone_secret_never_seeds`; for a first clone that failed or was killed at any step and is reopened with no variable set, `test_a_first_clone_cut_short_never_writes_an_empty_directory`; for a store with commits that never had a remote, `test_adding_a_remote_to_a_store_seeds_it`).
2. **A remote someone ran git in, cloned from with plain git, or planted a hook in.** No hook runs, the remote is refused with a fixed line before any git call, and the local store keeps working. Pinned in Task 1 (`test_a_remote_hook_never_runs`), Task 5 (`test_a_remote_the_adapter_did_not_make_is_refused_hand_left`) and Task 13 (`test_no_hook_runs_through_a_push_a_rewrite_and_a_pull`).
3. **A clone made with the wrong KB secret, or none.** It writes nothing, not even `local/secret`, and says which variable to set, never a value. Pinned in Task 9 (`test_a_clone_without_the_right_secret_writes_nothing`).
4. **A `[store] remote` that is a URL, an scp-style `host:path`, or a path with a space or a quote in it.** The first two are refused at config load with a fixed line; the last two work. Pinned in Task 2 (`test_a_remote_is_a_path_never_a_url`), Task 11 for `kb init --remote` (`test_init_refuses_a_remote_without_the_git_adapter_or_as_a_url`) and Task 1 (`test_a_fetch_reaches_a_path_with_a_space_and_a_quote`).
5. **A remote that fills up or goes read-only in the middle of a push.** The write stands, the next sync finishes or undoes the push, and no clone ever loads half of it. Pinned in Task 6 (`test_a_failure_before_the_root_moves_is_undone`) and Task 12 (`test_a_push_that_fails_at_any_step_is_whole_after_the_next_sync`).

---

## File Structure

```
adapters/git/hivewise_git/git.py        Task 1: bare and options on Git.run, Git.fetch, Git.upload_pack, also_hold, FETCH_OPTIONS, FETCH_FLAGS, repack.writeBitmaps=false
adapters/git/hivewise_git/index.py      Task 3: VectorIndex reopens when the file's inode changed
adapters/git/hivewise_git/lock.py       Task 3: a failed LOCK_UN closes the descriptor; Task 5: StoreLock(follow_parent=)
adapters/git/hivewise_git/repos.py      Task 4: pins (git links, RepoSet.pins, tip, descends); Task 5: Rules, LOCAL_RULES, BARE_RULES, module-level allowed, sync_git_dir, clear_leftovers, remove_ref_dirs, REMOTE_DAMAGED; Task 7: Fetched, commit(onto=, drop=, sync_record=), the journal's sync record, SYNC, write_sync_record; Task 10: rewrote_since
adapters/git/hivewise_git/remote.py     NEW (Task 5): RemoteSet (the walk, the lock, tips, pins, files); Task 6: Push (with id), Moved, secret_check, same_check, identity (a pending journal's too), settle, receive
adapters/git/hivewise_git/sync.py       NEW (Task 8): SyncFile, read_sync, write_sync, Sync (bind, the binding rule, classify, pull, push)
adapters/git/hivewise_git/replay.py     NEW (Task 10): Merged, Conflict, merge_files, violations
adapters/git/hivewise_git/store.py      Task 3: close clears Git.hold; Task 9: remote, remote_git, clone_secret, sync, sync_state, SyncState; Task 10: the rebase and the read-only clone; Task 11: reclone
adapters/git/hivewise_git/__init__.py   Task 11: open_git_store passes the remote and the clone secret
adapters/git/hivewise_git/testing.py    Tasks 1, 5, 6, 9: CrashingGit's new keywords, bare helpers, _remote_held, _fast, _clones
core/hivewise_core/config.py            Task 2: StoreConfig.remote; Task 11: default_config_toml(adapter, remote)
core/hivewise_core/ingest_context.py    Task 10: _blocks becomes the public blocks
harvester/hivewise_harvester/cli/_common.py     Task 2: the remote's line in _text_leaves_machine; Task 11: _ensure_solo_person skips while blocked
harvester/hivewise_harvester/cli/store_cmd.py   NEW (Task 11): kb store sync, kb store reclone
harvester/hivewise_harvester/cli/__init__.py    Task 11: kb init --remote, the store group, kb status's git remote line, no reroute while blocked
harvester/hivewise_harvester/cli/export_cmd.py  Task 11: BLOCKED_EXPORT, the admin check while blocked
harvester/hivewise_harvester/solo.py            Task 11: store_blocked
harvester/hivewise_harvester/team.py            Task 11: graph_for and adopt_legacy_pairs write nothing while blocked
harvester/tests/test_roundtrip_matrix.py        Task 15: the git rows with a remote
docs/superpowers/followups/2026-11-25-m5b2b-deferred.md   NEW (Task 16)
README.md, CONTRIBUTING.md, docs/superpowers/followups/*.md (marks)   Task 16
```

**A remote on disk** (`<remote>` is `[store] remote`):

```
<remote>/lock                      what every clone flocks, 0600
<remote>/push.json                 present only while a push is under way
<remote>/check                     HMAC of the KB secret over a fixed text, 64 hex digits and a newline
<remote>/id                        the remote's identity: 32 random hex digits and a newline, written once
<remote>/root/                     bare: the root repository (records/** and one git link a scope)
<remote>/scopes/<kind>/<n>/        bare: one repository for each scope
```

**A clone gains** `<root>/local/sync.json`: `{"base": <the root commit both sides last held> | null, "check": <64 hex> | null, "remote": <the remote's id, 32 hex> | null, "blocked": null | "stale" | "conflict" | "rules", "last": "ok" | "unreachable" | "locked" | "damaged" | "secret" | "failed"}`.

---
### Task 1: The git runner reaches a bare repository and fetches

**Files:**
- Modify: `adapters/git/hivewise_git/git.py`
- Modify: `adapters/git/hivewise_git/testing.py` (`CrashingGit.run` only)
- Test: `adapters/git/tests/test_git_runner.py`

**Interfaces:**
- Consumes (exists): `Git.run(repo, *args, stdin, ok, at)`, `GIT_OPTIONS`, `git_environment`, `GitError`, `Done`.
- Produces:

```python
# hivewise_git.git
GIT_OPTIONS            # gains, last: "-c", "repack.writeBitmaps=false"
FETCH_OPTIONS: tuple[str, ...] = (
    "-c", "protocol.file.allow=always", "-c", "transfer.unpackLimit=1",
    "-c", "fetch.recurseSubmodules=false",
)
FETCH_FLAGS: tuple[str, ...] = (
    "--quiet", "--no-write-fetch-head", "--no-auto-maintenance", "--no-tags",
    "--no-recurse-submodules",
)
LOCAL_STAGED = "+refs/heads/main:refs/hivewise/staged"   # a fetch into a local repository
REMOTE_STAGED = "refs/hivewise/staged/"                  # + 40 hex: a fetch run in a remote

class Git:
    def __init__(self, home: Path, *, executable: str = "git", timeout: float = GIT_TIMEOUT,
                 hold: int | None = None, also_hold: int | None = None) -> None
    also_hold: int | None      # a second descriptor every git inherits
    def run(self, repo: Path, *args: str, stdin: bytes | None = None,
            ok: Collection[int] = (0,), at: datetime | None = None,
            bare: bool = False, options: Sequence[str] = ()) -> Done
    def upload_pack(self) -> str
    def fetch(self, repo: Path, source: Path, refspec: str, *, bare: bool = False) -> None
```

`CrashingGit.run` takes and passes on `bare` and `options`; its `when(count, repo, args)` is unchanged.

- [ ] **Step 1: Write the failing tests** in `test_git_runner.py`.

```python
# Fixtures as the module has them: git (Git(tmp_path / "home")); repo (a non-bare repository the
# module's helper made). New helpers, defined here:
# _bare(git, path) -> Path: path made 0700, then git.run(path, "init", "-q", "--bare",
#   "--template=", "--ref-format=files", "--initial-branch=main", "--object-format=sha1", bare=True)
# _tip(git, repo, *, bare=False) -> str | None: rev-parse -q --verify refs/heads/main, ok=(0, 1)
# _land(git, bare, new, old) -> None: update-ref --stdin in the bare repository: start; update
#   refs/heads/main <new> <old or ZERO>; option no-deref; delete refs/hivewise/staged/<new>;
#   prepare; commit
# _entries(top) -> list[str]: every file under top, and every empty directory with a trailing "/"
# _other(git, path) -> Path: path made, then git.run(path, "init", "-q", "--template=",
#   "--ref-format=files", "--initial-branch=main", "--object-format=sha1"), as RepoSet._init makes
#   a repository (the repo fixture's plain init writes git's hooks/, info/ and description, which
#   the allowlist refuses). Every `other` below is _other(git, tmp_path / "other")

def test_a_bare_repository_is_reached_by_its_own_directory(tmp_path, git):
    # _bare(git, tmp_path / "r"): _entries == ["HEAD", "config", "objects/info/", "objects/pack/",
    #   "refs/heads/", "refs/tags/"]; lines = its config's lines: "\tbare = true" in lines, and
    #   all(repos.CONFIG_LINE.fullmatch(line.replace("bare = true", "bare = false")) for line in lines)
    #   (the pattern Task 5's BARE_RULES takes). Not an exact text: macOS's git adds ignorecase and
    #   precomposeunicode lines, CI's Linux git (ubuntu-latest) does not
    # git.run(bare, "rev-parse", "--is-bare-repository", bare=True).stdout == b"true\n"
    # with options=("-c", "safe.bareRepository=explicit") the same call still exits 0
    # a relative bare path raises ValueError

def test_a_fetch_run_in_a_bare_repository_lands_one_pack_and_one_ref(tmp_path, git, repo):
    # one commit in repo (the module's _empty_commit plus one file); tip = _tip(git, repo)
    # git.fetch(bare, repo, "+refs/heads/main:" + REMOTE_STAGED + tip, bare=True)
    # for-each-ref in the bare lists exactly REMOTE_STAGED + tip, at tip
    # no "FETCH_HEAD", no "refs/remotes" and no loose-object directory in _entries(bare);
    # exactly one pack-*.pack, one .idx and one .rev
    # control: the same fetch through git.run with options=("-c", "protocol.file.allow=always")
    #   only (no transfer.unpackLimit) into a second bare repository leaves loose objects

def test_a_fetch_into_a_local_repository_lands_in_the_staging_ref(tmp_path, git, repo):
    # other = _other(git, tmp_path / "other"); git.fetch(other, repo, LOCAL_STAGED)
    # refs: exactly refs/hivewise/staged; no .git/FETCH_HEAD, .git/index, .git/logs, refs/remotes
    # RepoSet(other, git)._check_git(other) returns None
    # control: git.run(other, "fetch", "--quiet", "--no-tags", str(repo), LOCAL_STAGED,
    #   options=FETCH_OPTIONS) does write .git/FETCH_HEAD

def test_no_fetch_may_name_main_or_another_ref(tmp_path, git, repo):
    # git.fetch(other, repo, "+refs/heads/main:refs/heads/main") raises ValueError, as does
    #   "refs/heads/main:refs/hivewise/staged" (no plus) and "+refs/heads/main:refs/tags/t"
    # pinned on this git: git.run(other, "fetch", *FETCH_FLAGS, str(repo),
    #   "+refs/heads/main:refs/heads/main", options=FETCH_OPTIONS, ok=range(256)).returncode == 128

def test_a_fetch_reaches_only_the_file_protocol(tmp_path, git, repo):
    # git.fetch(other, Path("relative/repo"), LOCAL_STAGED) raises ValueError before any process
    # git.run(other, "fetch", *FETCH_FLAGS, str(repo), LOCAL_STAGED) (no FETCH_OPTIONS) raises
    #   GitError("fetch", 128): protocol.allow=never
    # for url in ("https://example.invalid/x.git", "ssh://example.invalid/x", "example.invalid:x"):
    #   git.run(other, "fetch", *FETCH_FLAGS, url, LOCAL_STAGED, options=FETCH_OPTIONS) raises
    #   GitError within 5 s, under testing._within(5) (refused by policy, no socket)

def test_a_fetch_reaches_a_path_with_a_space_and_a_quote(tmp_path, git):   # Review Focus 4
    # a source repository at tmp_path / "a dir's \"store\"" with one commit; git.fetch from it
    # into a bare repository succeeds and the ref is at its tip

def test_no_git_outlives_a_fetch(tmp_path, git, repo, monkeypatch):
    # hivewise_git.git.subprocess.Popen replaced by a subclass recording each pid
    # after git.fetch(...) returns: for each recorded pid, os.killpg(pid, 0) raises
    #   ProcessLookupError or PermissionError (ruling T1-3): its process group is empty
    # every recorded fetch's argv holds "--no-auto-maintenance": that flag, not the group check,
    #   is the guard against a maintenance child that detaches into its own session

def test_a_remote_hook_never_runs(tmp_path, git, repo):                     # Review Focus 2
    # a bare repository with hooks/{reference-transaction,pre-receive,update,post-receive,
    #   post-update}, each an executable script touching tmp_path / "hook-ran"
    # git.fetch in it, _land, a second commit fetched and landed, git.fetch(other, bare, LOCAL_STAGED),
    #   git.run(bare, "gc", "--prune=now", "--quiet", bare=True): the marker does not exist
    # control: a third commit made in repo, which the bare repository lacks (a push of a ref
    #   already up to date sends receive-pack no command and runs no hook); then
    #   git.run(repo, "push", "-q", str(bare), "refs/heads/main:refs/heads/main",
    #   options=("-c", "protocol.file.allow=always")) makes the marker

def test_ancestry_tells_a_rewrite_from_a_fast_forward(tmp_path, git, repo):
    # commits a then b on a; c an unrelated root (commit-tree of b's tree with no -p)
    # is(x, y) = git.run(repo, "merge-base", "--is-ancestor", x, y, ok=range(256)).returncode
    # is(a, b) == 0; is(a, a) == 0; is(b, a) == 1; is(a, c) == 1; is(c, a) == 1; is("3" * 40, b) == 128

def test_a_bare_gc_writes_no_bitmap(tmp_path, git, repo):
    # after a fetch and _land, gc --prune=now --quiet in the bare repository: objects/pack holds
    #   only names PACK_FILE matches
    # control: the same gc with options=("-c", "repack.writeBitmaps=true") writes a .bitmap

def test_every_git_inherits_both_held_descriptors(tmp_path):
    # as test_every_git_inherits_the_held_descriptor, with hold and also_hold set to two files'
    #   descriptors: a child git (the module's fake executable) finds both open
    # with also_hold None, only `hold` is passed

def test_upload_pack_is_this_git_with_its_options(tmp_path):
    # Git(home, executable="/opt/a dir/git").upload_pack() ==
    #   shlex.join(["/opt/a dir/git", *GIT_OPTIONS, "upload-pack"])
```

- [ ] **Step 2: Run → FAIL** (`Git.fetch` is not defined).

- [ ] **Step 3: Implement** in `git.py`.
  - `run`: `--git-dir=<repo>` when `bare`, else `<repo>/.git`; the argument list is `[executable, git-dir, *GIT_OPTIONS, *options, *args]`. Everything else as it is.
  - `_pass_fds`: `hold` and `also_hold`, whichever are set.
  - `upload_pack()`: `shlex.join([self._executable, *GIT_OPTIONS, "upload-pack"])`.
  - `fetch`: `ValueError`, before any process, unless `source.is_absolute()` and `re.fullmatch(r"\+refs/heads/main:refs/hivewise/staged(/[0-9a-f]{40})?", refspec)`. Then `self.run(repo, "fetch", *FETCH_FLAGS, f"--upload-pack={self.upload_pack()}", str(source), refspec, bare=bare, options=FETCH_OPTIONS)`.
  - `GIT_OPTIONS` gains `repack.writeBitmaps=false`. No other option changes.

- [ ] **Step 4: Bite checks** (scratchpad copy of `git.py`): (a) drop `--no-write-fetch-head` from `FETCH_FLAGS`: `test_a_fetch_into_a_local_repository_lands_in_the_staging_ref` fails; (b) `transfer.unpackLimit=0`: `test_a_fetch_run_in_a_bare_repository_lands_one_pack_and_one_ref` fails; (c) drop the refspec check: `test_no_fetch_may_name_main_or_another_ref` fails; (d) `upload_pack()` returns `"git upload-pack"`: `test_upload_pack_is_this_git_with_its_options` fails; (e) drop `repack.writeBitmaps=false`: `test_a_bare_gc_writes_no_bitmap` fails; (f) `_pass_fds` ignores `also_hold`: the descriptor test fails; (g) drop `--no-auto-maintenance` from `FETCH_FLAGS`: `test_no_git_outlives_a_fetch` fails on the argv.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/git.py adapters/git/hivewise_git/testing.py adapters/git/tests/test_git_runner.py
git commit -m "feat(git): the runner reaches a bare repository and fetches without FETCH_HEAD, hooks or a network"
```

---

### Task 2: `[store] remote`, and the line `kb status` says for it

**Files:**
- Modify: `core/hivewise_core/config.py`, `harvester/hivewise_harvester/cli/_common.py`
- Test: `core/tests/test_config.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes (exists): `StoreConfig`, `_text_leaves_machine(config: Config) -> list[str]`.
- Produces:

```python
# hivewise_core.config
class StoreConfig(_Section):
    remote: str | None = None      # a directory: absolute, or relative to the kb directory

# hivewise_harvester.cli._common
REMOTE_LEAVES = (
    "the store's records (claims, excerpts, source links, supporting records) are pushed to "
    "the git remote [store] remote names"
)
```

- [ ] **Step 1: Write the failing tests.**

```python
# core/tests/test_config.py
def test_a_remote_is_a_path_never_a_url(tmp_path):                           # Review Focus 4
    # each value written into a kb.toml (adapter "git") and loaded with load_config(tmp_path)
    # accepted: "/srv/kb-remote", "../kb-remote", "remote dir/it's \"here\""
    # refused with ConfigError (load_config's, built from errors(include_input=False)) whose text
    #   holds the fixed phrase "[store] remote is a directory, never a URL" and never the value:
    #   "https://example.invalid/kb.git", "ssh://example.invalid/kb", "file:///srv/kb",
    #   "example.invalid:kb", "git@example.invalid:kb.git", "", " ", "a\nb"
    # the leak check is a boolean first: `"example.invalid" not in str(error)`; control: the value
    #   is in the kb.toml text being loaded

def test_a_remote_needs_the_git_adapter(tmp_path):
    # StoreConfig validated directly (the only test that does; it checks no value):
    # adapter "sqlite" or "postgres" with remote = "/srv/x": ValidationError holding
    #   '[store] remote needs adapter = "git"'
    # remote unset: every adapter loads as before; StoreConfig().remote is None

# harvester/tests/test_cli.py
def test_the_remote_is_a_way_text_leaves_the_machine(tmp_path):
    # config with adapter "git", remote str(tmp_path / "remote-secret-name"):
    #   REMOTE_LEAVES in _text_leaves_machine(config); it is the first line
    #   named = any("remote-secret-name" in line for line in leaves); assert not named
    #   control: "remote-secret-name" in config.store.remote
    # with remote None: REMOTE_LEAVES not in the lines
```

- [ ] **Step 2: Run → FAIL.**

- [ ] **Step 3: Implement.** `StoreConfig` gains `remote` and one `model_validator(mode="after")`: with `remote` set, the adapter must be `"git"`, and the value must be one line with a character that is not a space, hold no `://`, and have no `:` before its first `/` (a value with no `/` and a `:` is refused too). Each refusal is a `ValueError` with one of the two fixed phrases above. `_text_leaves_machine` puts `REMOTE_LEAVES` first when `config.store.adapter == "git"` and `config.store.remote` is set. `default_config_toml` is Task 11's.

- [ ] **Step 4: Bite checks:** (a) drop the `://` rule: the URL cases fail; (b) drop the scp rule: `example.invalid:kb` fails; (c) put the path in the line: the status test fails.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add core/hivewise_core/config.py core/tests/test_config.py harvester/hivewise_harvester/cli/_common.py harvester/tests/test_cli.py
git commit -m "feat(config): [store] remote is a directory for the git store, and a way text leaves the machine"
```

---

### Task 3: The two parked carries: a reader sees a rebuilt index, and a failed unlock keeps no lock

**Files:**
- Modify: `adapters/git/hivewise_git/index.py`, `adapters/git/hivewise_git/lock.py`, `adapters/git/hivewise_git/store.py` (`close` only)
- Test: `adapters/git/tests/test_git_index.py`, `adapters/git/tests/test_git_two_stores.py`

**Interfaces:**
- Consumes (exists): `VectorIndex(path, *, model_id, dimension)`, `.load(tags, *, rebuild=True)`, `.replace(rows, *, keep)`, `.rebuild()`; `StoreLock`; `testing._corrupt_page`.
- Produces: no new name. `VectorIndex.load` and `.replace` use the file now at the path. `StoreLock`, after a failed `LOCK_UN`, holds no flock and refuses every later take with `StoreError(CANNOT_WRITE)`. `GitStore.close()` always clears `Git.hold`.

- [ ] **Step 1: Write the failing tests.**

```python
# test_git_index.py
def test_a_reader_sees_another_connections_rebuild(tmp_path):
    # tag1, tag2 = _tag("claim one"), _tag("claim two") (the module's helper); v1, v2 two
    #   different vectors of DIMENSION (4) floats
    # a, b: two VectorIndex on one path; rows = {"i1": (tag1, v1)}; a.replace(rows, keep={"i1"})
    # b.load({"i1": tag1}) == {"i1": v1}                       (control)
    # testing._corrupt_page(path); a.rebuild(); a.replace(rows, keep={"i1"})
    # b.load({"i1": tag1}, rebuild=False) == {"i1": v1}: b reopened the new file
    # b.replace({"i2": (tag2, v2)}, keep={"i1", "i2"}); a.load(...) holds both ids
    # with the path unlinked: b.load(tags, rebuild=False) == {} and no file is made;
    #   b.load(tags) == {} and the file exists again

# test_git_two_stores.py
def test_a_reader_stops_embedding_after_a_writers_rebuild(tmp_path, clock):
    # _Counting: defined in this module as test_git_store.py defines it (a FakeEmbedder subclass
    #   recording the texts of each embed call in .texts); no test module imports another
    # two stores on one root, the second with a _Counting embedder; an item; the index corrupted
    #   (_corrupt_page); the first store forgets another item (ruling FW-2 rebuilds and refills)
    # the second store's next read loads again; second.search(...) finds the item
    # after one more write by the first and one more read by the second, the second's embedder
    #   was asked to embed nothing new since its first reload (texts unchanged in length)

def test_a_failed_unlock_does_not_keep_the_lock(tmp_path, monkeypatch):
    # a = StoreLock(path); hivewise_git.lock.fcntl.flock patched to raise OSError(EIO) for the
    #   first LOCK_UN call only and to call the real flock for every other call (never keyed by
    #   descriptor number: a's closed descriptor is reused, so b's has the same number)
    # `with a.exclusive(): pass` raises StoreError(CANNOT_WRITE)
    # b = StoreLock(path, timeout=0): `with b.exclusive(): pass` succeeds at once, under _within(5)
    # a.exclusive() and a.shared() each raise StoreError(CANNOT_WRITE); str quotes no path
    # a GitStore whose lock broke this way: close() does not raise, and its Git's hold is None
```

- [ ] **Step 2: Run → FAIL** (the reader's `load` answers `{}`; `b.exclusive()` is `LOCKED`).

- [ ] **Step 3: Implement.**
  - `index.py`: the index records `(st_dev, st_ino)` of its file when it opens, creates or rebuilds it. `load` and `replace` first `os.stat` the path: when the pair differs, they close the connection and open the file there (`_open`). When the path is missing, `load(rebuild=False)` answers `{}` and makes nothing; every other call makes the file as an open does. An `OSError` or `sqlite3.Error` of the reopen is `INDEX_FAILED`, raised outside the handler.
  - `lock.py`: `_release`, when `LOCK_UN` fails, closes the descriptor (which gives the flock up) and sets `self._fd = None`. `_take` on a lock with no descriptor raises `StoreError(repos.CANNOT_WRITE)`; `fileno()` keeps its `ValueError`. `_holding` raises `CANNOT_WRITE` on a clean exit, as now.
  - `store.py`: `close()` sets `self._git.hold = None` whenever the store has a lock, without reading the lock's descriptor.
  - `test_git_two_stores.py`: `_HookedGit.run` takes `(self, repo: Path, *args: str, **kwargs: Any)` and passes them on as `super().run(repo, *args, **kwargs)`, as the other test subclasses of `Git` do, so it accepts the `bare` and `options` keywords Task 1 adds (Task 5's `tree_of` and `blobs_of` pass `bare=` to the store's own `Git`).
  - If `test_a_flock_error_is_a_fixed_phrase` takes the same lock again after a failed release, change that part to a new `StoreLock`: the lock is now broken by design.

- [ ] **Step 4: Bite checks:** (a) drop the inode comparison: both index tests fail; (b) keep the descriptor on a failed `LOCK_UN`: `b.exclusive()` raises `LOCKED`; (c) `close()` reads `fileno()`: the last assertion raises `ValueError`.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/index.py adapters/git/hivewise_git/lock.py adapters/git/hivewise_git/store.py adapters/git/tests/test_git_index.py adapters/git/tests/test_git_two_stores.py
git commit -m "fix(git): a reader reopens a rebuilt vector index, and a failed unlock gives the lock up"
```

---

### Task 4: Pins: the root records each scope's commit

**Files:**
- Modify: `adapters/git/hivewise_git/repos.py`
- Test: `adapters/git/tests/test_git_repos.py`, `test_git_rewrite.py`, `test_git_store.py`; any other test under `adapters/git/tests/` whose count of the root's commits changes (the count only), and the two listings of the root's tree named in Step 5

**Interfaces:**
- Consumes (exists): `RepoSet.commit(name, writes, deletes, *, at, secret=None, rewrite=False) -> bool`, `_stream(name, at, old, writes, deletes, prefix)`, `RepoSet._tree(repo, name)`, `_match_tip`, `_roll_forward`, `_unstage`, `repo_of`.
- Produces:

```python
LINK_MODE = "160000"
def _stream(name, at, old, writes, deletes, prefix, links: Mapping[str, str] | None = None) -> bytes
class RepoSet:
    def pins(self, rev: str = MAIN) -> dict[str, str]     # the root's git links at rev: scopes/<kind>/<n> -> commit
    def tip(self, repo: str) -> str | None                # a repository's main; None with no .git or unborn
    def descends(self, repo: str, old: str, new: str) -> bool   # old is new, or an ancestor of it
```

The invariant every later task relies on: **after every batch, and after every recovery, `repos.pins() == {repo: repos.tip(repo) for every scope repository}`.**

- [ ] **Step 1: Write the failing tests.**

```python
# test_git_repos.py
def test_the_root_pins_every_scope_after_every_batch(repos, git):
    # batch 1: ITEM in scopes/team/platform. batch 2: an item in scopes/team/finance and KEY.
    # batch 3: ITEM deleted (a rewrite). After each:
    #   repos.pins() == {name: repos.tip(name) for name in the scope repositories}
    #   every scope entry of git.run(root, "ls-tree", "-r", "-z", MAIN) starts b"160000 commit "
    #   repos._files_of("") holds only records/** paths, and repos._match_tip(root) is False
    #   git.run(root, "fsck", "--strict") exits 0
    # the root gained one commit in batch 1 too, which wrote no records/ file

def test_a_batch_commits_once_in_every_repository_it_touches(repos, git):   # changed
    # as now, but the batch that touches only the scope adds one commit to the root as well,
    # whose tree differs from its parent's only in the scope's link

def test_a_crash_at_any_call_keeps_the_pins_true(tmp_path, git):
    # calls = the git calls of batch 2 above, listed by a run under a recording Git
    # for i in range(len(calls)), before and after: the batch under CrashingGit(_Crash) at call i;
    #   RepoSet(root, Git(home)).recover(); then pins() == the tips, each repository's files equal
    #   its tip's tree, and the store is whole: batch 2's two files are both there or both absent
    # across all i both outcomes occur

def test_a_store_made_before_pins_gains_its_links_at_its_next_batch(repos, git):
    # an M5b-2a root: after batches 1 and 2, the root's main replaced, in the test itself, by a commit
    #   holding no link (the top level only, ls-tree -z MAIN with no -r, minus the one entry whose
    #   path is scopes, which holds every link; then mktree -z, commit-tree <that tree> -p <the old
    #   main>, update-ref; mktree takes one level and refuses a path with a slash); its tree holds
    #   only records; repos.pins() == {} (control)
    # one batch writing one file in scopes/team/platform: repos.pins() == the tips of both scope
    #   repositories, finance's among them, which the batch did not touch
    # the root's main unlinked again the same way: repos.commit(N, {}, (), at=T0), N =
    #   batch_name(9, "0000abcd"), returns True, adds
    #   exactly one commit to the root and none to a scope, and repos.pins() == the tips of both
    #   scope repositories (the links alone, as Task 9's open commits them)
    # a batch with no writes and no deletes on the linked store returns False and adds no commit

def test_a_link_anywhere_else_is_damage(tmp_path, git):
    # a root whose tip holds a 160000 entry at records/x (a stream from repos._stream(...,
    #   links={"records/x": <oid>}) run through fast-import in the test, then update-ref; testing.py
    #   is not changed):
    #   repos._match_tip(root) and repos.pins() raise StoreError(DAMAGED)
    # a scope repository whose tip holds a 160000 entry: _match_tip raises StoreError(DAMAGED)
    # a 120000 entry in the root is refused as before

def test_descends_is_true_only_for_an_ancestor(repos, git):
    # a then b in one scope: descends(repo, a, b) and descends(repo, a, a); not descends(repo, b, a)
    # after a rewrite to c: not descends(repo, a, c) (a's object is gone: exit 128), not descends(repo, c, a)
    # tip(repo) == c; tip of a repository with no .git is None

# test_git_rewrite.py
def test_a_rewrite_leaves_one_root_commit_and_no_old_object(repos, git):    # changed
    # the root is rewritten with the scope: one commit, "rewrite <name>", whose link is the scope's
    #   root commit
    # old = the scope's tip before; found = bytes.fromhex(old) in _objects(git, root) before the
    #   rewrite (control) and not after: no object of the root still pins the old commit

# test_git_store.py
def test_the_working_tree_is_the_layout(...):                                # changed
    # the root's tree: its entries under scopes/ are exactly `homes`, each mode 160000 and equal to
    #   that repository's main; every other entry is a records/ file
```

- [ ] **Step 2: Run → FAIL** (`RepoSet.pins` is not defined; the root gains no commit).

- [ ] **Step 3: Implement** in `repos.py`.
  - `_stream`: after the `M 100644` lines, one `M 160000 <commit> <path>` for each of `links`, sorted by path.
  - `commit`: the root is touched when any scope is, and also when any scope repository's tip differs from its pin in the root's tip (a store M5b-2a made has no links), with no write of its own if it has none. So the early `return False` (`if not groups and secret is None`) now holds only when, besides, every scope repository's tip equals its pin; otherwise a batch with no writes, no deletes and no secret commits the root's links alone and returns True. Step 2 stages every scope first, sorted, then the root, whose stream carries a link for every scope repository whose tip after the batch differs from its pin in the root's parent tree: each touched scope at its `new` (with `rewrite`, its root commit), and each untouched one at its tip. Steps 5 to 9 are unchanged: the root is one more entry of the journal.
  - `_tree`: in the root only, an entry `160000 commit <oid>` at a path of the shape `scopes/<kind>/<n>` (each segment by `_SEGMENT`) is a link and is left out of the files. Any other mode, and a link anywhere else, is `_Damaged`.
  - `pins(rev)`: the links of `ls-tree -r -z <rev>` in the root; `{}` when the root has no `.git`, or `rev` is `MAIN` and unborn.
  - `tip(repo)`: the walk, then `_branch`. `descends`: `merge-base --is-ancestor old new` with `ok=(0, 1, 128)`; True for 0 only.

- [ ] **Step 4: Bite checks:** (a) no links in the root's stream: the pins test fails; (b) the root staged before the scopes: the pins test fails (the link is the old tip); (c) `_tree` reads a link as damage: every test with a scope fails; (d) `_tree` allows a link in a scope repository: `test_a_link_anywhere_else_is_damage` fails; (e) `descends` true for exit 128: its test fails; (f) the root left out of a scope-only batch: `test_a_batch_commits_once_in_every_repository_it_touches` fails; (g) links only for touched scopes: `test_a_store_made_before_pins_gains_its_links_at_its_next_batch` fails on finance's pin; (h) the early return kept as it is today: the same test's `repos.commit(N, {}, (), at=T0)` case returns False.

- [ ] **Step 5: PASS gate.** Every existing test under `adapters/git/tests/` passes; where one counted the root's commits, the count is the only change. A listing of the root's tree now holds the links too: `test_git_store.py`'s helper `_branches_are_trees` compares the root's branch with its `records/` files after leaving out the mode-160000 entries (it reads the root with `RepoSet._tree(root, "")`, which leaves the links out, and keeps `ls-tree -r --name-only` for a scope), and `test_git_repos.py`'s `test_a_batch_commits_once_in_every_repository_it_touches` expects `_names(git, root) == ["records/keys/k1.json", "scopes/team/platform"]`. An assertion that the root is untouched by a scope batch changes likewise: `test_git_rewrite.py`'s two `assert _commits(git, root) == root_commits` (in the rewrite test and in `test_packed_history_is_pruned_too`) become "the root holds one commit, `rewrite <name>`" (decision 35).

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/repos.py adapters/git/tests
git commit -m "feat(git): the root repository pins each scope's commit as a git link (U2-1)"
```

---

### Task 5: The remote's repositories: the walk, the allowlist, the lock

**Files:**
- Create: `adapters/git/hivewise_git/remote.py`, `adapters/git/tests/test_git_remote.py`
- Modify: `adapters/git/hivewise_git/repos.py` (rules as a value; four helpers made module functions; `durable`'s docstring), `adapters/git/hivewise_git/lock.py` (`follow_parent`), `adapters/git/hivewise_git/testing.py`

**Interfaces:**
- Consumes: Task 1's `Git.run(..., bare=)`, `Git.fetch`, `Git.also_hold`; Task 4's `pins`, `tip`; `StoreLock(path, *, timeout)`, `LOCKED` and `_YIELD` (exist); `CONFIG_LINE`, `REF_DIRS`, `_allowed`, `RepoSet._sync_git`, `_clear_leftovers`, `_remove_ref_dirs`, `_tree`, `_blobs` (exist).
- Produces:

```python
# hivewise_git.repos
REMOTE_DAMAGED = "the git store's remote is damaged"
@dataclass(frozen=True)
class Rules:
    config_line: re.Pattern[str]     # each line of config, fullmatch
    ref_dirs: frozenset[str]
    ref_file: re.Pattern[str]        # each ref's name, loose or packed, fullmatch
LOCAL_RULES: Rules     # CONFIG_LINE, REF_DIRS, "refs/heads/main|refs/hivewise/staged"
BARE_RULES: Rules      # CONFIG_LINE with "bare = true", REF_DIRS | {"refs/hivewise/staged"},
                       # "refs/heads/main|refs/hivewise/staged/[0-9a-f]{40}"
def allowed(git: Path, rules: Rules = LOCAL_RULES) -> None            # was _allowed; raises _Damaged
def sync_git_dir(git: Path) -> None                                    # RepoSet._sync_git's body
def clear_leftovers(git: Path, rules: Rules = LOCAL_RULES) -> None     # RepoSet._clear_leftovers' body
def remove_ref_dirs(git: Path, rules: Rules = LOCAL_RULES) -> None     # RepoSet._remove_ref_dirs' body
def tree_of(git: Git, directory: Path, name: str, rev: str, *, bare: bool = False
            ) -> tuple[dict[str, str], dict[str, str]]                 # (tree path -> blob id, link path -> commit)
def blobs_of(git: Git, directory: Path, oids: Sequence[str], *, bare: bool = False) -> dict[str, str]
def durable(target: int | Path, *, follow: bool = False) -> None      # exists; `follow=True` now also
                                                                       # for a remote's root

# hivewise_git.lock
class StoreLock:
    def __init__(self, path: Path, *, timeout: float = LOCK_TIMEOUT, follow_parent: bool = False) -> None
    # a new lock file's directory is synced with durable(path.parent, follow=follow_parent)

# hivewise_git.remote
REMOTE_UNREACHABLE = "the git store's remote cannot be reached"
REMOTE_LOCKED = "the git store's remote is locked"
REMOTE_LOCK_TIMEOUT = 30.0
ROOT, LOCK, PUSH, CHECK, ID = "root", "lock", "push.json", "check", "id"
class RemoteSet:
    def __init__(self, root: Path, git: Git, *, lock_timeout: float | None = None) -> None
    # lock_timeout None: REMOTE_LOCK_TIMEOUT, read from the module at each held()
    root: Path                      # os.path.abspath(root); it may be a link, nothing below it may
    git: Git                        # the remote's own runner; inside held(), its `hold` is the lock's descriptor
    def reachable(self) -> bool                             # root is a directory
    def held(self) -> AbstractContextManager[None]          # the exclusive flock on <root>/lock, opened afresh
    def lock_fd(self) -> int | None                         # the descriptor inside held(), else None
    def directory(self, repo: str) -> Path                  # "" -> root/"root"; scopes/<kind>/<n> -> root/that
    def repositories(self) -> list[str]                     # "" when root/"root" exists, then each scope, sorted
    def tip(self, repo: str) -> str | None                  # None with no directory, or unborn
    def pins(self, commit: str) -> dict[str, str]           # the links of the root's commit
    def descends(self, repo: str, old: str, new: str) -> bool
    def tree_ids(self, repo: str, commit: str) -> dict[str, str]   # tree path -> blob id: tree_of's first map, after the walk
    def texts(self, repo: str, oids: Sequence[str]) -> dict[str, str]

# hivewise_git.testing
def _bare(git: Git, path: Path) -> Path                    # a bare repository as the adapter makes one
def _bare_repositories(remote: Path) -> list[Path]         # every directory under remote holding HEAD and objects/
def _bare_main_of(path: Path) -> str | None                # main read from the files, loose or packed
def _bare_hook(git: Git, repo: Path, old: str) -> Path     # <repo>/hooks/reference-transaction in a bare
                                                           # repository, executable, touching
                                                           # git.home.parent / "hook-ran"
_BARE_HAND_LEFT: list[tuple[str, Plant]]                   # what a hand-run git leaves in a bare repository;
                                                           # its first entry is ("hook", _bare_hook)
```

`testing._hook` (exists) plants under `<repo>/.git/hooks` and is for a local repository only; every hook plant in a bare repository, in this task and in Tasks 8, 9, 11 and 13, is `testing._bare_hook`.

`RepoSet._check_git`, `_sync_git`, `_clear_leftovers`, `_remove_ref_dirs`, `_tree` and `_blobs` keep their names and call the module functions with `repo / ".git"` and `LOCAL_RULES`. Their behaviour does not change.

- [ ] **Step 1: Write the failing tests** in `test_git_remote.py`.

```python
# Fixtures: git (Git(tmp_path / "home")); remote_git (Git(tmp_path / "remote-home"));
# remote (RemoteSet(tmp_path / "remote", remote_git), its directory made 0700)
# KEY = "records/keys/k1.json"; ITEM = "scopes/team/platform/items/01ARZ3NDEKTSV4RRFFQ69G5FAV.md"
#   (test_git_repos.py's values, repeated); FINANCE_ITEM =
#   "scopes/team/finance/items/01ARZ3NDEKTSV4RRFFQ69G5FB1.md"; each written with a text of its own
# _seeded(tmp_path, git, remote) -> RepoSet: a store with two batches (ITEM and KEY; FINANCE_ITEM),
#   then each repository mirrored into the remote by hand:
#   testing._bare, git.fetch(bare, local, "+refs/heads/main:" + REMOTE_STAGED + tip, bare=True), and
#   one update-ref --stdin (main to tip from ZERO; the staging ref deleted). Run with remote.git.
# _BARE_HAND_LEFT: hooks/reference-transaction (testing._bare_hook, called with remote_git, so its
#   marker is tmp_path / "hook-ran");
#   "[core]\n\thooksPath = <a directory holding the same hook>\n" appended to config; info/exclude;
#   description; FETCH_HEAD and ORIG_HEAD holding the tip; refs/tags/t and refs/heads/master
#   (update-ref); refs/remotes/origin/main; a "<tip> refs/tags/p" line appended to packed-refs
#   (pack-refs --all first); objects/info/alternates naming another repository's objects;
#   a pack-<id>.bitmap in objects/pack; "bare = false" in place of "bare = true"; HEAD holding the tip

def test_a_remote_maps_the_tree_both_ways(remote):
    # directory("") == root / "root"; directory("scopes/team/platform") == root / "scopes/team/platform"
    # ValueError for "records", "scopes/team", "scopes/team/a/b", "scopes/../x" and "root"

def test_an_unreachable_remote_is_a_fixed_phrase(tmp_path, remote_git):
    # for a missing directory, a regular file and a dangling link as the root:
    #   reachable() is False; `with held(): pass` raises StoreError(REMOTE_UNREACHABLE)
    #   quoted = str(tmp_path) in str(error); assert not quoted
    # a root that is a link to a directory, with no lock file there yet and the real durable:
    #   reachable() is True, and the first `with held(): pass` and a second one both succeed
    # hivewise_git.lock.fcntl.flock patched to raise OSError(ENOLCK) for every call:
    #   `with held(): pass` raises StoreError(REMOTE_UNREACHABLE)

def test_the_remotes_lock_excludes_another_clone(tmp_path, remote, git):
    # other = RemoteSet(remote.root, Git(...), lock_timeout=0); under testing._within(10):
    #   inside remote.held(): `with other.held()` raises StoreError(REMOTE_LOCKED)
    #   after it: other.held() is entered at once; held() inside its own held() passes through
    # <remote>/lock is a regular file, mode 0600
    # outside held(): remote.lock_fd() is None and remote.git.hold is None

def test_each_held_block_locks_the_directory_there_now(tmp_path, remote):   # Review Focus 1
    # `with remote.held(): pass` once; the root renamed to tmp_path / "gone" and an empty directory
    #   made at the root's path
    # old = StoreLock(tmp_path / "gone" / LOCK, timeout=0) held exclusive; under testing._within(10):
    #   `with remote.held(): pass` succeeds (the old directory's holder does not block it), and the
    #   new directory then holds exactly ["lock"]
    # the root removed: `with remote.held()` raises StoreError(REMOTE_UNREACHABLE)

def test_a_lock_timeout_is_read_when_the_lock_is_taken(tmp_path, remote, monkeypatch):
    # hivewise_git.remote.REMOTE_LOCK_TIMEOUT patched to 0 after the RemoteSet was made; another
    #   RemoteSet holds the lock: under testing._within(5), `with remote.held()` raises REMOTE_LOCKED

def test_every_git_in_the_remote_holds_the_remotes_lock(tmp_path, remote, monkeypatch):
    # the remote's root made first (testing._bare(remote.git, remote.directory(""))), so tip("")
    #   runs rev-parse; inside held(): remote.git.hold is the lock file's descriptor; with also_hold
    #   set to a second descriptor, a recorded Popen of remote.tip("") received both in pass_fds

def test_tips_pins_and_files_read_the_remote(tmp_path, git, remote):
    # store = _seeded(...): remote.repositories() == ["", "scopes/team/finance", "scopes/team/platform"]
    # for each: remote.tip(r) == store.tip(r); remote.pins(remote.tip("")) == store.pins()
    # remote.tree_ids(r, remote.tip(r)) == the paths and blob ids of store's files in r
    # remote.texts("scopes/team/platform", [id of ITEM]) gives ITEM's text
    # remote.descends as RepoSet.descends; tip of a scope the remote lacks is None
    # the independent walker agrees: {remote.directory(r) for r in repositories()} ==
    #   set(testing._bare_repositories(remote.root))

@pytest.mark.parametrize(("case", "plant"), _BARE_HAND_LEFT, ids=...)
def test_a_remote_the_adapter_did_not_make_is_refused_hand_left(...):         # Review Focus 2
    # the entry planted in the remote's platform repository; remote.git a recording Git
    # each of tip, descends, tree_ids and texts on that repository, and repositories(), raises
    #   StoreError(REMOTE_DAMAGED); the recording Git ran no command; no "hook-ran" exists
    # the root's repository still answers tip("")

def test_a_bare_repository_keeps_its_own_rules(tmp_path, git):
    # allowed(bare, BARE_RULES) returns None for testing._bare's, and for one after a fetch (a ref at
    #   refs/hivewise/staged/<tip>), a landing, and gc --prune=now
    # allowed(bare, LOCAL_RULES) raises; allowed(local / ".git", BARE_RULES) raises, local being
    #   _seeded(tmp_path, git, remote).root

def test_a_link_inside_the_remote_is_refused(tmp_path, git, remote):
    # scopes/team replaced by a link to another directory holding a bare repository:
    #   remote.tip("scopes/team/platform") raises StoreError(REMOTE_DAMAGED), no git run
```

- [ ] **Step 2: Run → FAIL** (no module `hivewise_git.remote`).

- [ ] **Step 3: Implement.**
  - `repos.py`: the refactor in the Interfaces block. `_check_packed` and `_check_refs` take the rules. Nothing else changes; run `test_git_repos.py`, `test_git_rewrite.py` and `test_git_store.py` untouched to prove it.
  - `RemoteSet`: every method that reads a repository first walks to it: `<root>` a directory (`os.stat`, so a link to one passes), then `root`, or `scopes`, `scopes/<kind>`, `scopes/<kind>/<n>`, each an `lstat`-checked real directory with a segment `_SEGMENT` matches, then `allowed(directory, BARE_RULES)`. Any refusal, an `OSError` or a text that does not parse is `StoreError(REMOTE_DAMAGED)`, raised outside every handler. A missing repository directory is not damage: `tip` answers None.
  - `held()`: at its outermost entry, the root must be a directory (`os.stat`), else `REMOTE_UNREACHABLE`; then a new `StoreLock(root / LOCK, timeout=<lock_timeout, or remote.REMOTE_LOCK_TIMEOUT read now>, follow_parent=True)` is opened and taken exclusive, and `self.git.hold` set to its descriptor. On exit the lock is closed and `git.hold` cleared, so a remote renamed, unmounted or relinked is found at the next block, and a failed `LOCK_UN` breaks only that block's lock. Inside its own block `held()` passes straight through. A failure to open the lock (`CANNOT_WRITE`, `DAMAGED`) is `REMOTE_UNREACHABLE`, and so is `CANNOT_WRITE` from taking the flock (ENOLCK on a mount without lock support); `LOCKED` is `REMOTE_LOCKED`. A failed release at a clean exit raises `StoreError(CANNOT_WRITE)` from `held()`, as `StoreLock` does; Task 9 rule 8 says what its caller does with it. The `RemoteSet` keeps the `time.monotonic()` of its last release and waits out `lock._YIELD` from it before its next outermost take, as `StoreLock` does (ruling T8-2).
  - `lock.py`: `StoreLock(..., follow_parent=False)`; `_open` syncs a new lock file's directory with `repos.durable(path.parent, follow=follow_parent)`. Only `RemoteSet` passes True. `durable`'s docstring names a remote's root beside the store's root and its parent; every sync of `<remote>` itself (Task 6's P3, P4, P9, P10 and the undo) is `durable(remote.root, follow=True)`, and every directory below it is synced without `follow`.
  - `remote.py`, and Task 8's `sync.py`, reach `durable`, `allowed` and `PACK_LIMIT` as `repos.durable`, `repos.allowed` and `repos.PACK_LIMIT` at each call, never by `from hivewise_git.repos import`, so a test's monkeypatch of `hivewise_git.repos` reaches them.
  - Every git call passes `bare=True`.

- [ ] **Step 4: Bite checks:** (a) `BARE_RULES.ref_file` matches any ref: the `tag` and `master` cases fail; (b) `tip` skips the walk: every hand-left case fails; (c) `held()` lets `LOCKED` through: the lock test fails on the phrase; (d) `git.hold` not set: the descriptor test fails; (e) the walk follows a link below the root: `test_a_link_inside_the_remote_is_refused` fails; (f) `BARE_RULES.config_line` is `CONFIG_LINE`: `test_a_bare_repository_keeps_its_own_rules` fails; (g) `RemoteSet` passes `follow_parent=False`: the link case of `test_an_unreachable_remote_is_a_fixed_phrase` fails on its first `held()`; (h) the lock kept open across blocks: `test_each_held_block_locks_the_directory_there_now` fails; (i) `lock_timeout` defaulting to `REMOTE_LOCK_TIMEOUT` at definition: `test_a_lock_timeout_is_read_when_the_lock_is_taken` waits 30 s and fails `_within(5)`.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/remote.py adapters/git/hivewise_git/repos.py adapters/git/hivewise_git/lock.py adapters/git/hivewise_git/testing.py adapters/git/tests/test_git_remote.py
git commit -m "feat(git): the remote's bare repositories, each held to its own allowlist, under the remote's lock"
```

---

### Task 6: The push: staged in every repository, committed at the root, pruned when it rewrites

**Files:**
- Modify: `adapters/git/hivewise_git/remote.py`, `adapters/git/hivewise_git/testing.py`
- Create: `adapters/git/tests/test_git_push.py`

**Interfaces:**
- Consumes: Task 5's `RemoteSet`, `BARE_RULES`, `allowed`, `sync_git_dir`, `clear_leftovers`, `remove_ref_dirs`, `REMOTE_DAMAGED`; Task 4's `RepoSet.pins`, `tip`, `descends`; `RepoSet._dir(repo) -> Path`, `durable`, `_write_new`, `_read_file`, `PACK_LIMIT`, `PACK_FILE`, `ZERO` (exist).
- Produces:

```python
# hivewise_git.remote
MOVED = "the git store's remote moved"
class Moved(StoreError): ...           # the remote's root is not at the push's base; nothing moved
@dataclass(frozen=True)
class Push:
    root: str                          # the local root's main
    base: str | None                   # the remote root's main this push expects; None for an empty remote
    tips: Mapping[str, str]            # every local repository's main: "" and each scope
    check: str                         # the secret check to stand at the remote
    id: str                            # the identity the caller has bound (Task 8's bind), 32 hex
def secret_check(secret: str) -> str   # HMAC-SHA256(secret, b"hivewise-remote-v1\n"), 64 hex digits
def same_check(a: str, b: str) -> bool # hmac.compare_digest(a.encode("ascii"), b.encode("ascii")),
                                       # called through the hmac module (ruling M5b2b-R0-2)
class RemoteSet:
    def check(self) -> str | None      # <root>/check; None when there is none
    def identity(self) -> str | None   # <root>/id: 32 hex digits; else the "id" of an unsettled
                                       # push.json (parsed as settle() parses it); None when neither
    def settle(self) -> bool           # finish or undo a push a journal names; whether there was one
    def receive(self, local: RepoSet, push: Push) -> bool    # whether anything moved

# hivewise_git.testing
def _remote_held(remote: Path, git: Git, text: str) -> bool   # as _held, over a remote's bare repositories and files
def _fast(monkeypatch: pytest.MonkeyPatch) -> None            # durable a no-op and core.fsync=none (decision 30)
```

`_no_sync`'s docstring is corrected to "the contract suites' and the matrix's store fixtures".

Every comparison of a remote check with a computed or recorded one, here (P9) and in Tasks 9 and 11, is `same_check`, never `==` or `!=`; a mismatch is refused or recorded with a fixed phrase or word and the value is never shown.

**The push, in order** (the caller holds `remote.held()`; "the root" is the remote's `root` repository):

```
P0  settle()
P1  tip("") != push.base                      -> raise Moved(MOVED)   (the only read of the root's tip before P6)
P2  entries: for each repo of push.tips whose tip differs from the remote's:
      old = for "": push.base, the value P1 checked; for a scope: its remote tip (None when missing
      or unborn), new = push.tips[repo],
      made = the bare directory is missing,
      rewrite = old is not None and not local.descends(repo, old, new)
    no entry -> return False.  local.pins(push.root) != the scope tips of push.tips, or
    push.tips[""] != push.root -> StoreError(DAMAGED), nothing written
P3  write push.json {"root": new root, "base": old root, "check": ..., "id": identity(), or push.id
    when there is none, "repos": {repo: {old, new, made, rewrite}}}:
    a temporary beside it, durable, renamed in, then <remote> durable (follow=True, as every sync of <remote>)
P4  each scope entry, sorted, then the root: a missing directory and its parents made 0700 and
    init --bare (HEAD, config, the directory and each parent made, durable); then
    git.fetch(directory, local._dir(repo), "+refs/heads/main:" + REMOTE_STAGED + new, bare=True);
    the ref must be at new, else StoreError(REMOTE_DAMAGED)
P5  sync_git_dir(each entry's directory)
P6  the root: update-ref --stdin: start; update refs/heads/main <new> <old or ZERO>;
    option no-deref; delete refs/hivewise/staged/<new>; prepare; commit        <- the commit point
P7  sync_git_dir(root); each scope entry the same transaction for its own refs; sync_git_dir
P8  each entry with rewrite: the walk and allowlist, clear_leftovers, every ref but main deleted
    (update-ref --no-deref -d), remove_ref_dirs, reflog expire --expire=all --expire-unreachable=all
    --all, gc --prune=now --quiet, sync_git_dir, the allowlist again
P9  <remote>/check written (temporary, durable, renamed, <remote> durable) when there is none or
    not same_check(check(), push.check);
    <remote>/id written the same way from the journal's "id" when there is none
P10 push.json removed; <remote> durable
P11 each entry whose objects/pack holds more than PACK_LIMIT packs: clear_leftovers,
    repack -a -d -q, sync_git_dir; any StoreError here is ignored (ruling FW-3)
```

An `Exception` in P3 to P6 is followed by `settle()`'s own test of the journal (below; with no journal, P3 having failed before its rename, the error is raised and nothing moved). When the root has moved (P6's `update-ref` committed and then failed: a timeout after its commit, or `CrashingGit(..., after=True)`), `settle()`'s roll-forward runs, P7 to P10, and `receive` goes on to P11 and returns True; an `Exception` in that roll-forward leaves the journal and is raised, as for P7 to P10. Only when the root has not moved is the push undone (below) and the error raised, a `GitError` of P6's transaction as `Moved`. A `BaseException` leaves the journal. An `Exception` in P7 to P10 leaves the journal and is raised: the push stands.

**`settle()`:** no journal: False. With one, the root has moved when its directory passes the walk and its `main` is the journal's `root`. A `made` root that does not pass the walk (cut short before or inside its `init --bare`) has not moved; a root that is not `made` and fails the walk is `REMOTE_DAMAGED`.
- Moved: each listed repository is walked (each is whole, since P4 ends before P6), then P7 to P10 again (a scope already at `new` only loses its staging ref).
- Not moved, undo: each `made` repository is removed as M5b-2a's `_remove_made` removes one, with no walk and no allowlist check: each path segment below `<remote>` is `lstat`-checked as a real directory (the removal stops at one that is not, and nothing is followed through a link), the bare directory is removed whole, then each parent this leaves empty, each change synced. Every other listed repository is walked (`REMOTE_DAMAGED` when it fails), then `clear_leftovers`, every `refs/hivewise/staged/*` ref deleted, the reflogs expired, `gc --prune=now --quiet`, `sync_git_dir`; then P10.

- [ ] **Step 1: Write the failing tests** in `test_git_push.py`.

```python
# Fixtures: git; remote_git and remote (as Task 5's); KEY, ITEM and FINANCE_ITEM as test_git_remote.py
# defines them (repeated here); store (a RepoSet at tmp_path / "kb" with local/, two batches as
# Task 5's _seeded makes, not mirrored)
# CHECK1 = secret_check(SYNTHETIC_SECRET); CHECK2 = secret_check("cd" * 32) (another secret's check:
#   64 hex digits, not CHECK1)
# _push_of(store, base, check=CHECK1, id=ID1) -> Push from store.tip of every repository;
#   ID1 = "a1" * 16, ID2 = "b2" * 16
# _state(remote) -> {repo: (testing._bare_main_of(dir), sorted refs)} over testing._bare_repositories
# MARK = "FORGOTTEN zebrafish claim"; DOOMED: an item path in scopes/team/platform holding MARK

def test_a_push_lands_every_repository(store, remote):
    # with remote.held(): remote.receive(store, _push_of(store, None)) is True
    # every remote tip == the store's; remote.pins(remote.tip("")) == store.pins(); each repository's
    #   only ref is refs/heads/main; no push.json; remote.check() == CHECK1; every bare repository
    #   passes allowed(BARE_RULES); no FETCH_HEAD anywhere under the remote
    # remote.identity() == ID1; a later push with one more batch and id=ID2 leaves it ID1
    # a second receive with base=remote.tip("") (the push Sync makes once it recorded base) is False
    #   and runs no fetch (recording Git)

def test_the_root_moves_after_every_fetch_and_before_any_scope(store, remote):
    # remote.git a recording Git: every "fetch" precedes the root's "update-ref"; the root's
    #   "update-ref" precedes each scope's

def test_a_push_whose_base_moved_is_refused(tmp_path, store, remote):
    # another store pushed first; receive(store, _push_of(store, None)) raises Moved
    # _state(remote) is as before; testing._remote_held(remote.root, git, <a text only this store
    #   holds>) is False; control: after a push with the right base it is True

def test_the_compare_and_swap_is_the_last_guard(tmp_path, store, remote, monkeypatch):
    # RemoteSet.tip patched to answer the stale base for "" once (a lock that was not honoured):
    #   receive raises Moved from P6, whose old value is push.base; afterwards as the test above,
    #   and no push.json

def test_a_crash_at_any_call_is_all_or_nothing(tmp_path, store, git):
    # calls = remote.git's calls during a good push of batch 2 to a fresh remote already holding
    #   batch 1 (the operation each iteration kills), from a recording Git
    # for i in range(len(calls)), before and after: a fresh remote, already holding batch 1; batch 2
    #   pushed under CrashingGit(_Crash) at call i; then RemoteSet(root, Git(...)).settle() under held()
    #   old = every tip is batch 1's and no ref but main exists and batch 2's text is not _remote_held
    #   new = every tip is batch 2's and pins(tip("")) is the scope tips and no ref but main exists
    #   assert old or new; no push.json; every bare repository passes allowed(BARE_RULES)
    # across all i, both outcomes occur

def test_a_failure_before_the_root_moves_is_undone(tmp_path, store, remote):   # Review Focus 5
    # CrashingGit(GitError("fetch", 128)) at the second fetch of a first push: receive raises GitError
    # the remote holds no repository directory (each made one removed), no push.json, no check

def test_a_root_that_moved_before_its_update_ref_failed_is_rolled_forward(tmp_path, store, remote):
    # remote.git = CrashingGit(GitError("update-ref", 1), <the first update-ref call, the root's P6>,
    #   after=True): receive(store, _push_of(store, None)) is True
    # remote.tip("") == store.tip(""); every remote scope's main == remote.pins(remote.tip(""))[scope];
    #   no refs/hivewise/staged ref in any bare repository; no push.json; fsck --strict exits 0 in
    #   each; the batch's text is _remote_held
    # control: CrashingGit(GitError("update-ref", 1), <the same call>) (before it): receive raises
    #   Moved, and the remote holds no repository directory and no push.json

def test_a_push_cut_short_inside_a_made_repository_is_undone(tmp_path, store, git):
    # a remote holding batch 1; batch 2 (which makes scopes/team/finance there) pushed under
    #   CrashingGit(_Crash) before that repository's init --bare: settle() under held() is True,
    #   <remote>/scopes/team/finance is gone, no push.json, every bare repository passes
    #   allowed(BARE_RULES), and every tip is batch 1's
    # the same with the made directory then given only a HEAD file by the test (an init cut short
    #   inside it): the same outcome
    # a made root cut short the same way on a first push: settle() leaves <remote> holding no
    #   repository directory and no push.json

def test_a_rewrite_is_pruned_at_the_remote(store, remote, git):
    # DOOMED pushed; held = testing._remote_held(remote.root, git, MARK); assert held   (control)
    # a batch deleting DOOMED (a rewrite); pushed with base = the old root
    # held = testing._remote_held(...); assert not held
    # the remote's platform and root repositories hold one commit each; fsck --strict exits 0 in each
    # the finance repository, untouched, keeps its commits

def test_a_rewrite_that_dies_is_pruned_by_the_next_settle(tmp_path, store, git):
    # the rewrite's push under CrashingGit(_Crash) at the root's update-ref with after=True, and at
    #   each later call before and after: after another RemoteSet's settle() under held(), MARK is not
    #   _remote_held
    # control: the same kill before the root's update-ref (after=False): settle() undoes the push,
    #   every tip is as before it, and MARK is still _remote_held (the deletion has not reached the remote)

def test_a_staging_ref_a_dead_writer_left_goes_with_its_objects(tmp_path, store, git):
    # the store's two batches pushed first (the remote holds root, scopes/team/finance and
    #   scopes/team/platform, none of them made by the next push); then one more batch writing a new
    #   item in scopes/team/platform, its text T, pushed under CrashingGit(_Crash) at the root's
    #   update-ref (before it: after every fetch, before P6). Control: testing._remote_held(remote.root,
    #   git, T) is True, and the platform and root repositories each hold a refs/hivewise/staged/<40 hex>
    #   ref. After settle() under held(): no refs/hivewise/staged ref in any repository, T is not
    #   _remote_held, and every tip is as before the push

def test_the_push_is_synced_before_its_journal_goes(store, remote, monkeypatch):
    # hivewise_git.repos.durable and remote.git recorded into one ordered log
    # push.json and <remote> are durable before the first "fetch"; each entry's objects/pack before
    #   the root's "update-ref"; every refs directory before push.json is unlinked; <remote> after it

def test_many_pushes_keep_few_packs_at_the_remote(store, remote, monkeypatch):
    # hivewise_git.repos.PACK_LIMIT = 3; eight one-file batches each pushed: the platform repository
    #   holds at most 4 packs after each push, and fsck --strict exits 0
    # a repack that raises GitError (CrashingGit) leaves receive returning True

def test_the_check_stands_until_a_push_changes_it(store, remote):
    # after the first push check() == CHECK1; a push with check=CHECK2 and one more batch: CHECK2
    # a <remote>/check of other bytes, a link or 66 bytes: check() raises StoreError(REMOTE_DAMAGED);
    #   the same for <remote>/id and identity()
    # same_check(CHECK1, CHECK1) and not same_check(CHECK1, CHECK2); with hmac.compare_digest
    #   wrapped (monkeypatch on hivewise_git.remote.hmac) to record its arguments, same_check and
    #   the CHECK2 push's P9 each recorded one call with two 64-byte bytes values

def test_an_unsettled_journal_names_the_identity(tmp_path, store, git):
    # a first push under CrashingGit(_Crash) at the remote runner's first call (P4's init --bare,
    #   after P3): <remote>/id does not exist, and identity() == ID1 (the journal's)
    # settle() under held() (undone): identity() is None, and the remote holds no push.json
    # control: a remote directory holding neither: identity() is None

def test_a_push_names_the_tips_its_root_pins(store, remote):
    # a Push whose tips name an older platform commit than store.pins(): StoreError(DAMAGED);
    #   the remote holds nothing
```

- [ ] **Step 2: Run → FAIL** (`RemoteSet.receive` is not defined).

- [ ] **Step 3: Implement** `Push`, `Moved`, `secret_check`, `check`, `identity`, `settle` and `receive` as ordered above, and the two helpers in `testing.py`. `_fast` sets `hivewise_git.repos.durable` to `_no_sync` and `hivewise_git.git.GIT_OPTIONS` to the same tuple with `core.fsync=all` replaced by `core.fsync=none`, both through `monkeypatch`. The journal is parsed as M5b-2a's is: every key required, each commit id 40 hex or null, `"id"` 32 hex, each repository name `""` or `scopes/<kind>/<n>`; anything else is `REMOTE_DAMAGED`.

- [ ] **Step 4: Bite checks:** (a) P6 before P4's last fetch: the order test fails; (b) no P8: `test_a_rewrite_is_pruned_at_the_remote` fails; (c) the undo leaves the staging refs: the dead-writer test fails; (d) the undo skips its gc: the same test's second half fails; (e) P3 after P4: the sync-order test and the crash test (an unlisted staging ref survives) fail; (f) `settle` rolls forward when the root did not move: the crash test fails; (g) P1 dropped: `test_a_push_whose_base_moved_is_refused` fails only if P6's old value is also dropped, so drop both, and it fails; with P1 alone dropped, `test_the_compare_and_swap_is_the_last_guard` still passes, which is the point; (h) `rewrite` always False in P2: the prune tests fail; (i) the root entry's `old` read again in P2: `test_the_compare_and_swap_is_the_last_guard` fails (P6 succeeds over the other push); (j) `settle` walks a `made` repository before removing it: `test_a_push_cut_short_inside_a_made_repository_is_undone` raises `REMOTE_DAMAGED`; (k) `same_check` written with `==`: the recorded-call assertion fails; (l) the handler of P3 to P6 undoing without `settle()`'s test: `test_a_root_that_moved_before_its_update_ref_failed_is_rolled_forward` fails (a scope's main is not at its pin, and its pinned commit is pruned); (m) `identity()` reading `<remote>/id` only: `test_an_unsettled_journal_names_the_identity` reads None.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/remote.py adapters/git/hivewise_git/testing.py adapters/git/tests/test_git_push.py
git commit -m "feat(git): a push is journalled at the remote, commits at the root's compare-and-swap and prunes a rewrite"
```

---

### Task 7: A fetched tip lands as a batch: `RepoSet.commit(onto=...)`

**Files:**
- Modify: `adapters/git/hivewise_git/repos.py`
- Create: `adapters/git/tests/test_git_adopt.py`

**Interfaces:**
- Consumes: Task 1's `Git.fetch`, `LOCAL_STAGED`; Task 4's pins; Task 5's `REMOTE_DAMAGED`, `testing._bare`; `RepoSet._stage`, `_roll_forward`, `_unstage`, `_remove_made`, `_delete_file`, `_files_of`, `_Entry`, `_Journal`, `_journal`, `_parse_journal`, `_write_journal`, `_finish_batch`, `_recover`, `_write_new`, `durable` (exist).
- Produces:

```python
SYNC = "local/sync.json"   # moved here from Task 8's sketch: the journal writes it, and sync.py imports it
@dataclass(frozen=True)
class Fetched:
    source: Path        # the bare repository the tip is fetched from
    tip: str            # the commit its main must be at
class RepoSet:
    def commit(self, name: str, writes: Mapping[str, str], deletes: Collection[str], *,
               at: datetime, secret: str | None = None, rewrite: bool = False,
               onto: Mapping[str, Fetched] | None = None, drop: Collection[str] = (),
               sync_record: Mapping[str, object] | None = None) -> bool
def blob_id(data: bytes) -> str        # was _blob_id: git's id of a blob holding `data`
def write_sync_record(root: Path, record: Mapping[str, object]) -> None
    # json.dumps(record, sort_keys=True) to local/sync.json.tmp-<8 hex> with _write_new, os.replace over
    # SYNC, then local/ durable: the one writer of local/sync.json (Task 8's write_sync calls it)
```

**With `onto`** (a mapping, possibly empty), the commit differs from M5b-2a's in these ways and no other:
1. Step 2 first fetches, for every repository in `onto`, `fetched.source` with `LOCAL_STAGED` (after `_make_dirs` and `_init` when it has no `.git`). `refs/hivewise/staged` must then be at `fetched.tip`, else `StoreError(REMOTE_DAMAGED)`. A repository whose local `main` already equals `fetched.tip` is skipped before any fetch, so it gains no staging ref.
2. For a repository in `onto`, `writes` and `deletes` are relative to the fetched tip's tree, and its commit is made `from` that tip. One with nothing to write, delete or link takes `new = fetched.tip` as it is: no `fast-import`, and with `rewrite` no root commit.
3. The root's stream links every scope repository of the set (not only the touched ones) whose tip after the batch differs from the pin in the root's parent tree. The parent is the fetched root tip when `""` is in `onto`.
4. Each entry's `old` is the repository's own `main` before the batch (None when it had none). A repository whose `new` equals its `old` is left out of the journal.
5. After the `moving` journal is durable, the batch is finished by `_roll_forward`: each branch moved by `_move(new, old)`, each working tree made equal to its tip, then `_finish_batch` (with `rewrite`, the clean-up in every listed repository). Step 6's own writes do not run.
6. `drop` names repositories to remove. Each is a journal entry with `new` null. `_roll_forward` handles the dropped entries after every other entry's git calls: for each, it deletes its files, removes its `.git` and every directory that leaves empty, and syncs the parents. A dropped entry whose `.git` an earlier, killed roll-forward already removed is not damage: its remaining files and empty directories are removed and it counts as done. `_unstage` leaves it alone. `ValueError`, before anything is written, for `drop` without `onto`, or a dropped repository that is `""`, in `onto`, or written to.
7. With no entry and no secret it returns False.
8. Step 9's compaction runs in every repository the journal lists with a `new` (fetched, written or both), not only those in `groups`, so a repository a clone only pulls into stays within `PACK_LIMIT` (ruling M5b2-R18-1, decision 29).
9. **The sync record (ruling M5b2b-R15-1).** `sync_record` is the caller's whole new `local/sync.json` (Task 8's `SyncFile.model_dump()`). `repos.py` treats it as an opaque JSON object; `read_sync` is what checks its fields. Both journals carry it under a fifth key, `"sync"`, which is null without it. `_finish_batch` takes it: after step 7 and the rewrite clean-up, and before step 8, it calls `write_sync_record(self.root, record)`. `_recover` passes the `moving` journal's record to `_roll_forward`, so a roll-forward writes it before the journal goes. An undone `staging` journal never writes it. With `sync_record` and no entry, the commit writes the record and returns False. `_parse_journal` accepts `"sync"` as null or a JSON object (anything else is `DAMAGED`), and reads M5b-2a's four-key journal as `sync` null, so a journal left by M5b-2a's code still recovers. `ValueError`, before anything is written, for `sync_record` without `onto`.

A `staging` journal of such a batch is undone by `_unstage` as any other is: a `made` repository removed, the staging ref and every fetched object pruned.

- [ ] **Step 1: Write the failing tests** in `test_git_adopt.py`.

```python
# Fixtures: git; source (a RepoSet at tmp_path / "a" with local/, three batches: ITEM and KEY;
# FINANCE_ITEM; OTHER)
# KEY, ITEM and FINANCE_ITEM as test_git_remote.py (Task 5) defines them, repeated here; OTHER =
#   "scopes/team/platform/items/01ARZ3NDEKTSV4RRFFQ69G5FB0.md" (test_git_rewrite.py's); OURS and
#   THEIRS two more item paths in scopes/team/platform; each path written with a text of its own
# REC = {"base": <source's root tip>, "check": None, "remote": "a1" * 16, "blocked": None, "last": "ok"}
#   (built once source exists); REC2 = {**REC, "last": "failed"} (a record that differs from REC)
# _mirror(git, source, remote_root) -> dict[str, Fetched]: each repository of source fetched into a bare
#   one under remote_root (testing._bare, Git.fetch with bare=True, one update-ref --stdin), at its tip
# _clone(tmp_path, name) -> RepoSet with only local/ (0700)
# N1..N4 = batch_name(11..14, "0000abcd"); MARK = "FORGOTTEN zebrafish claim"; DOOMED: an item path
#   in scopes/team/platform whose text holds MARK (the same values Task 6's module uses; no test
#   module imports another)

def test_a_clone_is_a_batch(tmp_path, git, source):
    # clone.commit(N1, {}, (), at=T0, onto=_mirror(...)) is True
    # clone.read() == source.read(); clone.tip(r) == source.tip(r) for every r; clone.pins() as source's
    # each clone repository passes _check_git: no FETCH_HEAD, index, logs or refs/remotes; its only ref
    #   is refs/heads/main; no journal; clone.generation() == 1
    # the same call again is False and fetches nothing

def test_a_pull_moves_only_what_changed(tmp_path, git, source):
    # after the clone, source commits a batch in scopes/team/finance; onto = the root and finance only
    # a recording Git: two fetches, both with LOCAL_STAGED; the platform repository's commits unchanged
    # clone.read() == source.read()

def test_no_fetch_names_main(tmp_path, source):
    # across the clone and the pull above, every fetch's refspec is LOCAL_STAGED

def test_a_fetched_tip_that_is_not_the_pin_is_refused(tmp_path, git, source):
    # one Fetched given the tip of an older commit: StoreError(REMOTE_DAMAGED)
    # the clone's tips, files and _objects of each repository are as before; no journal, no staging ref

def test_a_pulled_rewrite_prunes_the_clone(tmp_path, git, source):
    # DOOMED in source, mirrored, cloned; held = testing._held(clone.root, git, MARK); assert held
    # source deletes DOOMED (a rewrite) and is mirrored again
    # clone.commit(N2, {}, (), at=T0, rewrite=True, onto=<root and platform>)
    # held = testing._held(clone.root, git, MARK); assert not held    (objects, files, .git bytes)
    # the clone's root and platform repositories hold one commit each

def test_a_commit_onto_a_fetched_tip_carries_ours(tmp_path, git, source):
    # clone commits OURS locally; source commits THEIRS and deletes ITEM (OTHER's sibling in
    #   scopes/team/platform), then is mirrored
    # clone.commit(N3, {OURS: text}, (), at=T0, onto=<root and platform>), text OURS's text
    # clone.read() == source.read() | {OURS: text}; on disk THEIRS exists and ITEM is gone
    # the clone's platform tip has one parent, source's platform tip; its root tip's parent is
    #   source's root tip; clone.pins() == its scope tips
    # a second case, on a fresh clone: the clone commits one file in scopes/team/finance locally (N2;
    #   its finance tip F1, which the mirror lacks); source commits one more file in
    #   scopes/team/platform and is mirrored;
    #   clone.commit(N3, {}, (), at=T0, onto=<the root and platform>) is True; clone.pins() == its
    #   scope tips (finance at F1, which no write and no fetch touched); the root tip has one parent,
    #   source's root tip

def test_a_rewrite_onto_a_fetched_tip_roots_only_what_it_writes(tmp_path, git, source):
    # as above with rewrite=True: the platform and root tips have no parent; the finance repository,
    #   fetched and not written, is at source's tip with its history

def test_a_dropped_repository_goes_with_its_files(tmp_path, git, source):
    # the clone holds scopes/team/extra, which source lacks; commit(N4, {}, (), at=T0, rewrite=True,
    #   onto=<every repository>, drop=["scopes/team/extra"])
    # its directory is gone, clone.read() == source.read(), clone.pins() == source.pins()
    # ValueError for drop without onto, for drop=[""], and for a dropped repository that is written to

def test_many_pulls_keep_few_packs_in_the_clone(tmp_path, git, source, monkeypatch):
    # hivewise_git.repos.PACK_LIMIT = 3; the clone made; eight one-file batches committed in
    #   source's scopes/team/platform, each mirrored and pulled into the clone by
    #   commit(..., {}, (), at=T0, onto=<root and platform>): after every pull the clone's root and
    #   platform repositories each hold at most 3 packs, and fsck --strict exits 0 in each

def test_a_crash_at_any_call_of_an_adoption_is_whole(tmp_path, source):
    # for each of: the clone, the pull, the rewrite pull, the commit onto a tip, the drop:
    #   calls listed by a recording Git; for each i, before and after, the same commit under
    #   CrashingGit(_Crash) at call i; then RepoSet(root, Git(home)).recover()
    #   the store is as before the commit (for the clone: no .git and no file under the root but
    #   local/) or as after it; pins() == the tips; no staging ref; every .git passes _check_git
    # both outcomes occur for each of the five

def test_an_adoption_is_synced_before_its_journal_goes(tmp_path, source, monkeypatch):
    # one ordered log of durable calls and git calls for the clone: the staging journal durable before
    #   the first init; each init's HEAD, config and directory durable before its fetch; each .git's
    #   objects/pack durable before the moving journal; every working-tree file and directory durable
    #   before the journal is unlinked; with sync_record=REC, local/sync.json renamed in and local/
    #   durable before the journal is unlinked

def test_a_commit_carries_its_sync_record_through_recovery(tmp_path, source):   # ruling M5b2b-R15-1
    # REC as the module header defines it
    # the clone: clone.commit(N1, {}, (), at=T0, onto=_mirror(...), sync_record=REC) is True;
    #   json.loads of local/sync.json == REC; both journals the commit wrote held REC under "sync"
    # for each i, before and after, over the calls a recording Git lists for that clone: the same
    #   commit under CrashingGit(_Crash) at call i, then RepoSet(root, Git(home)).recover(). When the
    #   killed commit stood (Global Constraints: a "moving" journal, or none and the root's tip
    #   moved, as after a kill in step 9's compaction): local/sync.json == REC afterwards. When it
    #   did not: no local/sync.json. Both occur
    # the same with hivewise_git.repos.write_sync_record wrapped (monkeypatch) to raise _Crash once:
    #   the journal is still "moving", and after recover() local/sync.json == REC
    # with nothing to land (onto's tips equal the clone's): REC2 (the header's: it differs from REC,
    #   which the first commit left on disk); commit(..., sync_record=REC2) is False and
    #   local/sync.json == REC2
    # a moving journal in M5b-2a's four-key form: recover() finishes it and writes no local/sync.json;
    #   one whose "sync" is a list: StoreError(DAMAGED); sync_record without onto: ValueError
```

- [ ] **Step 2: Run → FAIL** (`commit` takes no `onto`).

- [ ] **Step 3: Implement** the nine differences. Nothing changes for a commit without `onto`: run `test_git_repos.py` and `test_git_rewrite.py` untouched.

- [ ] **Step 4: Bite checks:** (a) no check of the staging ref against `fetched.tip`: the wrong-pin test fails; (b) step 6's own writes in place of `_roll_forward`: `test_a_commit_onto_a_fetched_tip_carries_ours` fails (theirs' files are not on disk); (c) the links only for touched scopes: the second case of `test_a_commit_onto_a_fetched_tip_carries_ours` fails (the root is left at the fetched tip, which pins finance at source's commit, not F1); (d) `_root_commit` for a repository with nothing to write: `test_a_rewrite_onto_a_fetched_tip_roots_only_what_it_writes` fails; (e) a dropped repository's files left: the drop test fails; (f) the clean-up skipped for a fetched rewrite: the prune test fails; (g) the fetch into `refs/heads/main` with `--update-head-ok`: `test_no_fetch_names_main` fails; (h) step 9 over `groups` only: `test_many_pulls_keep_few_packs_in_the_clone` fails (9 packs in the platform repository); (i) `_recover` not passing the journal's record to `_roll_forward`: `test_a_commit_carries_its_sync_record_through_recovery` finds no `local/sync.json` after a kill at phase "moving".

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/repos.py adapters/git/tests/test_git_adopt.py
git commit -m "feat(git): a clone, a pull and a commit onto a fetched tip land through the batch journal"
```

---

### Task 8: Where a clone stands, and its pull and push

**Files:**
- Create: `adapters/git/hivewise_git/sync.py`, `adapters/git/tests/test_git_sync.py`

**Interfaces:**
- Consumes: Task 6's `RemoteSet.settle`, `receive`, `check`, `identity`, `Push` (with `id`), `Moved`; Task 5's `tip`, `pins`, `descends`, `directory`; Task 7's `Fetched`, `commit(onto=, sync_record=)`, `SYNC`, `write_sync_record`; Task 4's `RepoSet.tip`, `pins`; `durable`, `_read_file`, `LOCAL`, `DAMAGED` (exist).
- Produces:

```python
# hivewise_git.sync (the file's path is hivewise_git.repos.SYNC, Task 7)
PUSH_TRIES = 3
Blocked = Literal["stale", "conflict", "rules"]
Last = Literal["ok", "unreachable", "locked", "damaged", "secret", "failed"]
Standing = Literal["seed", "clone", "missing", "synced", "ahead", "behind", "diverged", "stale"]
class SyncFile(BaseModel):             # frozen, extra="forbid"
    base: str | None = None            # the root commit this clone and the remote last both held
    check: str | None = None           # the remote's check at that time
    remote: str | None = None          # the remote's identity() at that time
    blocked: Blocked | None = None
    last: Last = "ok"
def read_sync(root: Path) -> SyncFile              # the default when the file is missing
def write_sync(root: Path, state: SyncFile) -> None
class Sync:
    def __init__(self, repos: RepoSet, remote: RemoteSet) -> None
    repos: RepoSet                   # the two it was made with, kept as public attributes
    remote: RemoteSet
    def current(self) -> SyncFile    # read_sync(root), base and check None when its remote and
                                     # remote.identity() are both set and differ; writes nothing
    def bind(self, remote_id: str) -> None    # write_sync(SyncFile(remote=remote_id, blocked=<kept>,
                                              # last=<kept>)): base and check None; durable
    def standing(self) -> Standing
    def pull(self, name: str, *, at: datetime) -> None
    def push(self, check: str, *, seed: bool = False) -> None
```

Every method of `Sync` is called with `remote.held()` entered and the store's exclusive lock held.

**`standing()`** applies the binding rule (ruling M5b2b-R13-1, Global Constraints) first, before `settle()` or any other call that could write into the remote. With `bound = read_sync().remote`, `i = remote.identity()` and L (the local root's `main`), first match wins, and none of these rows settles, fetches or writes anything:

| Condition | Standing |
| --- | --- |
| `bound` and `i` both set, and they differ | `stale` (another remote) |
| `bound` set, `i` None | `missing` (an empty directory where the bound remote was) |
| `bound` None, `i` None, `remote.directory("")` exists | `StoreError(REMOTE_DAMAGED)`: the adapter writes `id` before it removes a journal (P9, P10) |
| `bound` None, `i` None, L None | `seed` (Task 9's seed row checks the rest of case (b)) |
| `bound` None, `i` None | `missing` (a store with commits that never had a remote: only `sync(seed=True)` seeds it) |
| `bound` None, L None | `clone` (Task 9 rule 6 binds, then asks again) |
| `bound` None | `stale` |

Otherwise `bound == i` (case (a)): it settles the remote (`remote.settle()`) and compares L, R (the remote root's `main`) and `base` (from `current()`), first match wins:

| Condition | Standing |
| --- | --- |
| R is None | `missing` |
| L is None | `clone` |
| L == R | `synced` |
| R == `base` | `ahead` |
| L == `base` | `behind` |
| `remote.descends("", L, R)` | `behind` (L is in the remote's history, so nothing is unpushed: a push killed after P6, finished by another clone's `settle()`, with a non-removing batch pushed on top since; a local commit's object is not at the remote, so `descends` exits 128 and is False. A pull, first clone, reclone or rebase killed after its moving journal never needs this row: `recover()` writes its journal's record, so L == `base`, ruling M5b2b-R15-1) |
| `base` is not None and `remote.descends("", base, R)` | `diverged` |
| otherwise | `stale` |

When `read_sync().remote` and `remote.identity()` are both set and differ, the remote is another remote: `current()` gives `base` and `check` as None, so all the local history counts as unpushed to it and nothing of it is fetched, and nothing is written, so this clone's base for its own remote survives an open against a wrong one. Every read of the sync file's `base` or `check` in `Sync` (`standing`, `pull`, `push`), in Task 9's rule 4 and in Task 11's `reclone` goes through `current()`; `pull` (through its commit's sync record) and `push` (with `write_sync`) record `base` and `remote=remote.identity()` when they land.

**`pull`** (for `clone` and `behind`): `pins = remote.pins(R)`; `onto` holds a `Fetched(remote.directory(repo), tip)` for `""` at R and each pinned scope whose local tip differs. Before the commit, `remote.tip(repo)` (which walks the repository and checks `BARE_RULES`) is asked of every scope in `onto` and must equal its pin, else `StoreError(REMOTE_DAMAGED)`: no fetch starts `upload-pack` in an unchecked repository. `rewrite` is True when `base` is not None and not `remote.descends("", base, R)`. Then `repos.commit(name, {}, (), at=at, rewrite=rewrite, onto=onto, sync_record=<read_sync() with base=R and remote=remote.identity(), the other fields kept>.model_dump())`. The record rides in the journal and is written by the commit, or by `recover()` after a kill at or after the moving journal (ruling M5b2b-R15-1). `pull` makes no `write_sync` call of its own after the commit. Any other standing is a `ValueError`, and so is a call where `read_sync().remote` is None or differs from `remote.identity()` (the binding rule, checked before the first git call).

**`push`** (for `ahead`, and after a seed's `bind`): the binding rule is checked first, else `ValueError` before `receive`: without `seed`, `read_sync().remote` is set and equals `remote.identity()`; with `seed=True` (only the open's seed and `sync(seed=True)`, Task 9), `read_sync().remote` is set, `remote.tip("")` is None and `remote.identity()` is None or equals it. Then `remote.receive(repos, Push(root=L, base=current().base, tips=<every local repository's tip>, check=check, id=read_sync().remote))`, then `write_sync(base=L, check=check, remote=remote.identity(), last="ok")`, `blocked` kept. `Moved` passes to the caller. The `synced` row's recording of `base` writes `remote=remote.identity()` too.

- [ ] **Step 1: Write the failing tests** in `test_git_sync.py`.

```python
# Fixtures: git; remote_root (tmp_path / "remote", made 0700);
# _clone(name) -> Sync: Sync(RepoSet(tmp_path / name, Git(tmp_path / f"{name}-home")) with local/ made,
#   RemoteSet(remote_root, Git(tmp_path / f"{name}-remote-home")))
# a and b are two such Syncs. a.bind, a.standing, a.pull and a.push are the Sync's; a.root, a.read(),
#   a.tip(...) and a's batches are its RepoSet's (a.repos); `remote` alone is a.remote
# _batch(sync, n, writes, deletes=()) -> sync.repos.commit(batch_name(n, "0000abcd"), writes, deletes,
#   at=T0)
# every Sync call inside `with sync.remote.held():`; CHECK1, ID1, ID2, MARK and DOOMED as test_git_push.py
#   (Task 6) defines them, repeated here

def test_a_push_then_a_pull_carries_a_batch(tmp_path):
    # a: standing "seed"; a batch; a.bind(ID1); a.push(CHECK1, seed=True); a: "synced";
    #   read_sync(a.root).base == a's root tip; remote.identity() == ID1
    # b: standing "clone" (settle() not called: patched to count); b.bind(ID1); b: "clone";
    #   b.pull(...); b.read() == a.read(); b: "synced"
    # a commits; a: "ahead"; a.push; b: "behind"; b.pull; b.read() == a.read()

def test_standing_names_every_case(tmp_path):
    # built one by one and asserted: seed, clone, synced, ahead, behind as above;
    # diverged: b commits without pushing while a commits and pushes
    # stale: b commits without pushing while a pushes a rewrite (a delete)
    # stale: a store with commits of its own and no sync.json, against a remote that holds another's
    # stale: a synced store against another remote (its own identity()) holding another store:
    #   read_sync(...) is unchanged (base, check and remote still its own remote's), current().base
    #   and current().check are None, and the store's tips did not move
    # behind after a rewrite elsewhere (nothing unpushed): "behind"
    # the binding rule's rows, each with RemoteSet.settle patched to count and asserted uncalled:
    #   stale for a store bound to ID1 against a remote whose identity is ID2 and which holds a
    #   push.json (left as it was); missing for an unbound store with a commit against an empty
    #   directory; REMOTE_DAMAGED for an unbound store against a directory holding root/ and no id

def test_a_pull_walks_every_repository_it_fetches_from(tmp_path):
    # b behind a batch of a's in scopes/team/platform; testing._bare_hook(git, <the remote's platform
    #   repository>, <its main>) (Task 5; not testing._hook, which plants under <repo>/.git);
    #   b's git a recording Git: b.pull raises StoreError(REMOTE_DAMAGED), b ran no
    #   fetch, and b's tips are unchanged

def test_an_empty_directory_where_the_remote_was_is_missing(tmp_path):        # Review Focus 1
    # a synced; the remote's directory renamed away and an empty one made in its place
    # a.standing() == "missing"; a.pull raises ValueError; a's files and tips are untouched;
    #   the empty directory holds only "lock"
    # b: a store with a batch whose sync.json is SyncFile(remote=<the remote's identity>) only (base
    #   None: a seed bound before a first push that never landed), against the empty directory:
    #   b.standing() == "missing"; the empty directory holds only "lock"

def test_push_and_pull_refuse_a_directory_they_are_not_bound_to(tmp_path):   # Review Focus 1
    # an empty directory E: a store with a batch and no sync.json: push(CHECK1) and
    #   push(CHECK1, seed=True) raise ValueError; bound by bind(ID1): push(CHECK1) raises ValueError
    # a seeded remote (identity ID1): a store bound to ID2: push(CHECK1) and pull(...) raise ValueError
    # a remote holding root/: a store bound to ID1 with push(CHECK1, seed=True): ValueError
    # after each: E holds only "lock", and the seeded remote's tips are unchanged

def test_a_pulled_rewrite_is_a_re_clone_in_place(tmp_path, git):
    # DOOMED pushed by a and pulled by b; held = testing._held(b.root, git, MARK); assert held
    # a deletes DOOMED and pushes; b: "behind"; b.pull
    # held = testing._held(b.root, git, MARK); assert not held; b.read() == a.read()

def test_ancestry_is_asked_of_the_remote(tmp_path):
    # b rewrote locally (its base's object is pruned from b) and a pushed one ordinary batch:
    #   b.standing() == "diverged" (the remote still holds the base), with no fetch into b

def test_a_push_whose_base_moved_is_refused_by_the_compare_and_swap(tmp_path, monkeypatch):
    # b is diverged; Sync.standing bypassed: b.push(CHECK1) raises Moved; the remote's tips are a's;
    #   read_sync(b.root).base is unchanged

def test_standing_settles_a_dead_push_first(tmp_path):
    # a's push under CrashingGit(_Crash) just after the root's update-ref; b.standing() == "behind";
    #   every remote scope's main is at the root's pin; b.pull gives a's files
    # then b pushes a _batch on top (non-removing); a (a fresh Sync on a's directory; its base is
    #   still the one before the killed push): a.standing() == "behind" (L, a's own pushed root, is
    #   an ancestor of R); a.pull(...); a.read() == b.read()
    # the same kill on a fresh pair, then b pushes a removing _batch (deletes DOOMED: a rewrite, pruned
    #   at the remote): a.standing() == "stale" (decision 39: L and base are both pruned there)
    # the same with CrashingGit(GitError("update-ref", 1), <that call>, after=True): a.push returns,
    #   a.standing() == "synced", and b.pull gives a's files

def test_a_killed_pull_is_whole_at_the_next_standing(tmp_path, git):    # ruling M5b2b-R15-1
    # a's batch that b's pull fetches holds DOOMED. b's pull killed three ways: CrashingGit(_Crash) at
    #   its second fetch; just after its first update-ref; and hivewise_git.repos.write_sync_record
    #   wrapped (monkeypatch) to raise _Crash once, at its first call inside b.pull (the commit's own
  #   record write, after every update-ref)
    # RepoSet(b.root, ...).recover(); standing is "behind" or "synced"; after a pull when "behind",
    #   b.read() == a.read()
    # for the two kills after the moving journal: after recover(), read_sync(b.root).base == the
    #   root b's pull fetched (R0); then, before b's next standing, a pushes a removing _batch that
    #   deletes DOOMED (a rewrite: the remote prunes R0 and b's older base):
    #   b.standing() == "behind" (L == base); b.pull(...); b.read() == a.read();
    #   held = testing._held(b.root, git, MARK); assert not held (control: held after the recover());
    #   read_sync(b.root).base == the remote root's main

def test_the_sync_file_is_durable_and_strict(tmp_path, monkeypatch):
    # write_sync then read_sync round-trips each field; durable was called on the temporary file's
    #   descriptor and on local/
    # a file with another key, a base of 39 hex digits, a blocked or last outside its words, or bytes
    #   that are not JSON: read_sync raises StoreError(DAMAGED), quoting nothing
    # a missing file reads as SyncFile()
```

- [ ] **Step 2: Run → FAIL** (no module `hivewise_git.sync`).

- [ ] **Step 3: Implement** as specified. `write_sync(root, state)` is `write_sync_record(root, state.model_dump())` (Task 7), the one writer of `local/sync.json`.

- [ ] **Step 4: Bite checks:** (a) the bound-and-empty refusal dropped (the `bound` set, `i` None row, and the settled table's `R is None` row read as `R is None and base is not None`): the Review Focus test's base-None case reads `ahead`; (b) `descends` asked of the local repository: `test_ancestry_is_asked_of_the_remote` reads `stale`; (c) `standing` without `settle`: the dead-push test fails; (d) `pull` with `rewrite=False` always: the re-clone test fails; (e) `push` writing `base` before `receive` returns: the compare-and-swap test fails; (f) `read_sync` with `extra="ignore"`: the strict test fails; (g) no identity check in `standing`: the other-remote case reads `behind`; (h) `pull` without its `remote.tip` walk: `test_a_pull_walks_every_repository_it_fetches_from` records a fetch; (i) `settle()` called before the binding rule's rows: the other-identity case finds its `push.json` settled; (j) `push`'s binding check dropped: `test_push_and_pull_refuse_a_directory_they_are_not_bound_to` finds `root/` in E; (k) the `remote.descends("", L, R)` row dropped: `test_standing_settles_a_dead_push_first`'s push-on-top case reads `diverged`; (l) the journal's record dropped (`pull` passing no `sync_record` and calling `write_sync(base=R)` after its commit): `test_a_killed_pull_is_whole_at_the_next_standing`'s removing case reads `stale`.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/sync.py adapters/git/tests/test_git_sync.py
git commit -m "feat(git): where a clone stands against its remote, and its pull and push"
```

---
### Task 9: `GitStore` with a remote: seed, clone, pull before a write, push after it

**Files:**
- Modify: `adapters/git/hivewise_git/store.py`, `adapters/git/hivewise_git/testing.py`
- Create: `adapters/git/tests/test_git_clones.py`

**Interfaces:**
- Consumes: Task 8's `Sync` (`bind`, `standing`, `pull`, `push(check, seed=)`), `SyncFile`, `read_sync`, `write_sync`, `Blocked`, `Last`, `PUSH_TRIES`; Task 6's `secret_check`, `same_check`, `Moved`, `RemoteSet.check`; Task 5's `RemoteSet.tree_ids`, `texts`; `hivewise_core.portable.layout.meta_from`, `META` (exist); Task 4's `RepoSet.pins`, `tip` and its linking rule; Task 5's `RemoteSet`, `RemoteSet.lock_fd`, `REMOTE_UNREACHABLE`, `REMOTE_LOCKED`, `REMOTE_DAMAGED`; `GitStore.__init__`, `_first_commit`, `_load`, `_reload`, `_refresh_write`, `batch`, `restore`, `close`, `_read_secret` (exist).
- Produces:

```python
# hivewise_git.store
DIVERGED = "the git store has diverged from its remote; run kb store reclone"
SECRET_NEEDED = "the git remote holds a store; cloning it needs its KB secret"
SECRET_MISMATCH = "the KB secret does not match the git remote's"
@dataclass(frozen=True)
class SyncState:
    unpushed: bool                 # the local root is not the one the remote last held
    blocked: Blocked | None
    last: Last
class GitStore:
    def __init__(self, root: Path, embedder: Embedder, *, clock: Clock | None = None,
                 git: Git | None = None, lock_timeout: float = LOCK_TIMEOUT,
                 remote: Path | None = None, remote_git: Git | None = None,
                 clone_secret: str | None = None) -> None
    def sync(self, *, seed: bool = False) -> SyncState | None    # None with no remote
    def sync_state(self) -> SyncState | None                     # no lock, no remote call

# hivewise_git.testing
def _secret_of(root: Path) -> str                  # local/secret's text; starts with __tracebackhide__ = True
def _clones(tmp_path: Path, embedder: Embedder, clock: Clock, count: int = 2, **kw: Any) -> list[GitStore]
def _offline(tmp_path: Path, index: int) -> AbstractContextManager[None]
def _contract_store(tmp_path: Path, embedder: Embedder, clock: Clock,
                    monkeypatch: pytest.MonkeyPatch, *, remote: bool) -> Iterator[GitStore]
```

`GitStore` builds its `RemoteSet` with no `lock_timeout`, so `hivewise_git.remote.REMOTE_LOCK_TIMEOUT` is read at each `held()` and a test's monkeypatch of it reaches a store already open.

`_clones` makes `tmp_path / "remote"` (0700) and, for clone `i`, the relative link `os.symlink("remote", tmp_path / f"remote-{i}")` to it (so a copy made with `symlinks=True` points at its own remote) and the store `tmp_path / f"kb-{i}"` opened with that link as its remote. The first seeds; each later one is opened with `clone_secret=_secret_of(tmp_path / "kb-0")`. `_offline(tmp_path, i)` removes clone `i`'s link for the block and makes it again after, relative as before, so one clone loses the remote while the others keep it. `_contract_store` calls `_fast(monkeypatch)` and yields a store (with its remote at `tmp_path / "remote"`, made 0700, when `remote`), closed afterwards.

**What a store with a remote does.** "Synchronise" runs under the store's exclusive lock, at three moments: the open, before a write (`batch` and `restore`, after `_refresh_write`), and `sync()`.

**The open's order:** `__init__` runs `recover()`; then, for a store with no commit, seeds or clones (rules 5 to 7); then `_load()`; then, for a store with commits whose `pins()` differ from its scope tips (one M5b-2a made), one batch with no writes and no deletes, which only links (Task 4); and only then synchronises an existing store. So a rebase at the open (Task 10) merges the loaded `self._files` and `self._state`, never empty ones.

**Inside `remote.held()`** the store's own `Git.also_hold` is `remote.lock_fd()`, set when the block is entered and cleared when it ends, so a local fetch's `upload-pack` inherits the remote's lock as well as the store's.

**The binding rule** (ruling M5b2b-R13-1, Global Constraints) holds through every rule below. A store writes into its remote's directory only under case (a), at the open's seed (case (b): rule 5's `seed` row), or through the operator's `sync(seed=True)` (rule 5's `missing` row) or `reclone` (Task 11). Each binding is made with `Sync.bind` before the first git call that touches the remote: rule 6 for a clone, rule 5 for a seed. Every other case is Task 8's `missing` or `stale` and writes nothing there; for a store with no commit it is rule 7's refusal.

1. `read_sync().blocked` is set: nothing is synchronised. Before a write, `StoreError(DIVERGED)` is raised and nothing is written, but for the export's own audit row (Task 10, ruling M5b2b-R3-1).
2. The remote's lock is taken (`remote.held()`). `REMOTE_UNREACHABLE`: `last = "unreachable"`, and the store goes on without the remote. `REMOTE_LOCKED`: before a write it is raised and nothing is written; otherwise `last = "locked"`.
3. `standing()`. Any `StoreError` it raises (`settle()` rolling a journal forward on a full or read-only remote among them) is recorded, `last = "damaged"` for `REMOTE_DAMAGED` and `"failed"` for any other, and the store goes on without the remote. `REMOTE_DAMAGED` later, from rule 4's `remote.check()`, a pull (before a write too) or a push, is the same: `last = "damaged"`, and the store goes on without the remote.
4. The check, for a store with a commit only (a store with no commit goes from step 3 to step 5's `seed` or `clone` row, and rule 6 makes its check): when `remote.check()` is not None and `same_check` is False against `secret_check(<local secret>)` and against `current().check` (when that is set), `last = "secret"`, and the store goes on without the remote. Once steps 2 to 4 pass, `last = "ok"`; a later row or error (`missing`, a failed pull or push) overwrites it, and a blocked outcome (`stale`, `conflict`, `rules`) keeps it.
5. By standing:

| Standing | What happens |
| --- | --- |
| `synced` | `base` is recorded when it differs |
| `ahead` | push, up to `PUSH_TRIES` times, taking the standing again after a `Moved` |
| `behind` | pull, then `_reload()` |
| `diverged` | `blocked = "conflict"` (Task 10 replaces this row with the rebase) |
| `stale` | `blocked = "stale"` |
| `missing` | `last = "unreachable"`, and nothing is written to the directory. With `sync(seed=True)` and `remote.tip("")` None (the operator's explicit seed, U2b-3): `sync.bind(remote.identity() or secrets.token_hex(16))`, then `push(check, seed=True)` |
| `seed` | case (b): only at the open of a store with no commit, no `clone_secret` and no `local/secret` (Task 8's `seed` row already means no binding and an empty directory): `_first_commit()`, then `sync.bind(secrets.token_hex(16))`, then `push(check, seed=True)`. With `clone_secret` set the operator meant to clone, and a `local/secret` in a store with no commit is left only by rule 6, so that directory was cloning: rule 7 |
| `clone` | only at the open of a store with no commit: below |

6. **A clone.** The secret is `local/secret` when that file exists, else `clone_secret`. With neither: `StoreError(SECRET_NEEDED)`. **The binding:** when the store is not yet bound (the `clone` row came from Task 8's unbound rows, before any `settle()`), a `remote.check()` that is set and not `same_check` against `secret_check(secret)` is `StoreError(SECRET_MISMATCH)`, raised before anything is written; then `sync.bind(remote.identity())` (durable), and `standing()` is taken again, now settled under case (a), where a row other than `clone` is rule 7's. Then, when `remote.check()` is None or not `same_check(remote.check(), secret_check(secret))`: `StoreError(SECRET_MISMATCH)`. Then `records/meta.json` is read at the remote (`remote.tree_ids("", R)` and `remote.texts` for `layout.META`) and parsed with `meta_from`: a model or dimension that is not the embedder's is `EmbedderMismatch(EMBEDDER_MISMATCH)`, and a missing or unparsable meta is `StoreError(REMOTE_DAMAGED)` (`OtherLayout` is `OTHER_LAYOUT`, as `_load` raises it). All of these are raised before anything but the binding is written. Then `local/secret` is written (0600, durable, `local/` durable) and the pull runs, whose commit carries the new record, `base` among it, in its journal (Task 8's `pull`, ruling M5b2b-R15-1), so a first clone killed at or after its moving journal is finished by `recover()` with `base` recorded.
7. **A store with no commit whose seed or clone did not land** fails its open before `_load()` and makes no commit (decision 32): with `StoreError(REMOTE_UNREACHABLE)` when its remote is unreachable, locked or damaged (rules 2 and 3), or its standing is `missing` or `stale` (the binding rule: a bound store facing a directory with no identity, or another one), and otherwise with the `StoreError` its standing or pull raised (a `GitError` from a local fetch or `update-ref`, `settle()` failing on a full remote), never recorded as `last` and never `DAMAGED`. It leaves nothing outside `local/`, where rule 6's binding and `local/secret` may stand, so the next open against the remote it is bound to clones with them. So does one with no commit, `clone_secret` set or `local/secret` standing, and the `seed` standing: it writes nothing (a `local/secret` already there is kept), and seeding a new remote needs the variable unset in a directory that has bound no remote (Task 11's line says so).
8. **Errors.** A `StoreError` of a push is recorded (`last = "failed"`, or `"damaged"`) and not raised. A `StoreError` of a pull other than `REMOTE_DAMAGED` is raised before a write (nothing is written), and at the open of a store with a commit or in `sync()` is recorded as `last = "failed"` after `recover()` (a store with no commit is rule 7's); `REMOTE_DAMAGED` is rule 3's. A `StoreError` that `held()` raises at its clean exit (a failed release, the block's work done) is recorded as `last = "failed"` and never raised, from a write that stands, the open or `sync()`; the next block opens a fresh lock. A `BaseException` always passes.
9. **A write** keeps the remote's lock from step 2 until it ends. After its commit stands, it pushes (step 5's `ahead` row), still inside both locks. A write whose step 2, 3 or 4 went on without the remote commits locally and pushes nothing.
10. After a pull or a push that succeeds, `last = "ok"`.

Also:
- `_load`, when it may write the index, always ends with `index.replace(rows, keep=tags)`, with `rows` empty when nothing was embedded, so the row of an item a pull removed goes.
- The remote's runner is `remote_git`, or a `Git(root / LOCAL / "home")` of its own; its `also_hold` is the store's lock's descriptor. `__init__` raises `StoreError(CANNOT_WRITE)` before anything is made when `remote_git is git`, or when `remote_git.hold` or `remote_git.also_hold` is set (ruling T8-3), and `close()` sets `remote_git.also_hold = None`. The `RemoteSet` holds no descriptor outside a `held()` block, so `close()` has nothing of it to close.
- A read never synchronises.
- With `remote=None` nothing above runs and no `local/sync.json` is written.

- [ ] **Step 1: Write the failing tests** in `test_git_clones.py`.

```python
# Fixtures: git (Git(tmp_path / "home")); embedder (FakeEmbedder(16)); clock (FakeClock())
# REMOTE = tmp_path / "remote"; _tips(root) -> {name: RepoSet(root, g).tip(name)}, g =
#   Git(root.parent / "tips-home"), for each directory of RepoSet(root, g).repositories() (a list of
#   Paths), its name "" for root itself, else directory.relative_to(root).as_posix()
# unless a test says otherwise, a, b = testing._clones(tmp_path, embedder, clock), each opened with
#   the plain Git it makes; `a root` and `b root` as the Global Constraints' shorthand says
# _remote_tips(remote) -> {name: testing._bare_main_of(path)} for each path of
#   testing._bare_repositories(remote), its name "" for remote / "root", else
#   path.relative_to(remote).as_posix()
# MARK = "FORGOTTEN zebrafish claim"

def test_a_new_store_seeds_an_empty_remote(tmp_path, git, embedder, clock):
    # (a,) = _clones(..., count=1): a.sync_state() == SyncState(False, None, "ok")
    # _remote_tips(REMOTE) == _tips(a root); REMOTE / "check" holds secret_check(_secret_of(a root)) and
    #   a newline
    # control first: found = testing._remote_held(REMOTE, git, <the embedder model id in the seed's
    #   records/meta.json>); assert found
    # in_remote = testing._remote_held(REMOTE, git, _secret_of(a root)); assert not in_remote

def test_a_second_directory_clones_the_remote(tmp_path, git, embedder, clock):
    # (a,) = _clones(..., count=1); seed_everything(a, clock); os.symlink("remote", tmp_path / "remote-1");
    #   control: not (tmp_path / "kb-1").exists(), so b's open clones and does not pull
    #   b = GitStore(tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path / "remote-1",
    #   clone_secret=_secret_of(tmp_path / "kb-0"))
    # b.snapshot() == a.snapshot(); _tips equal; b.search finds an item by its claim's vector
    # b's working tree passes RepoSet.read(); no FETCH_HEAD under either store or the remote
    # _secret_of(b root) == _secret_of(a root), compared as a boolean

def test_a_clone_without_the_right_secret_writes_nothing(tmp_path, git, embedder, clock):  # Review Focus 3
    # a seeded. GitStore(tmp_path / "kb-x", embedder, clock=clock, remote=REMOTE) raises
    #   StoreError(SECRET_NEEDED); with clone_secret="0" * 64: StoreError(SECRET_MISMATCH)
    # after each: tmp_path / "kb-x" holds no local/secret, no local/sync.json, no .git, no records/
    #   and no scopes/;
    #   the remote's tips are unchanged; the error's text holds no hex run of 64
    # with hivewise_git.remote.hmac.compare_digest wrapped (monkeypatch) to record its calls, the
    #   SECRET_MISMATCH open recorded at least one call

def test_a_clone_with_another_embedder_is_refused(tmp_path, git, clock):
    # a seeded with FakeEmbedder(16); a clone with FakeEmbedder(8) and the right clone_secret raises
    #   EmbedderMismatch(EMBEDDER_MISMATCH); the clone's directory then holds no .git, no
    #   local/secret, no records/ and no scopes/; the remote's tips are unchanged, and the clone's
    #   directory pushes nothing at a second open either

def test_every_write_reaches_the_remote_and_the_other_clone(tmp_path, git, embedder, clock):
    # a.insert([x]); _remote_tips(REMOTE) == _tips(a root); b.sync(); b.get(x.id, SOLO) == a.get(...)
    # b.insert([y]) with no sync() call first (the write pulls and pushes): a.sync(); a.get(y.id)
    # a.snapshot() == b.snapshot()

def test_two_clones_writing_at_once_lose_nothing(tmp_path, git, embedder, clock):
    # two threads, ten inserts each, one clone a thread, under testing._within(120)
    # then a.sync(); b.sync(): both hold all twenty items; a.snapshot() == b.snapshot();
    #   _remote_tips(REMOTE) == _tips(a root) == _tips(b root); neither state is blocked or unpushed

def test_no_clone_writes_between_anothers_pull_and_push(tmp_path, git, embedder, clock):
    # waiting = threading.Event(); hivewise_git.lock.fcntl.flock wrapped (monkeypatch) to call the
    #   real one and, when it raises BlockingIOError in b's thread, set `waiting` and re-raise (b's
    #   own store lock is uncontended, so only the remote's lock can make b wait)
    # a, b = _clones(...) with plain gits; a closed and reopened as GitStore(tmp_path / "kb-0",
    #   embedder, clock=clock, remote=tmp_path / "remote-0", git=<a CrashingGit with no error whose
    #   `when`, at its first fast-import, starts a thread running b.insert([y])>); that open (synced)
    #   runs no fast-import, so `when` fires at a.insert([x])'s
    # assert waiting.wait(10); thread.join(5); assert thread.is_alive()
    #   (b is still waiting on the remote's lock, whose 30 s wait outlasts the join); after
    #   a.insert([x]) returns, the thread ends within testing._within(30)
    # neither clone is blocked or unpushed; both hold x and y after a.sync()

def test_adding_a_remote_to_a_store_seeds_it(tmp_path, git, embedder, clock):   # Review Focus 1
    # a store with items and no remote, closed; opened again with remote=<an empty directory>:
    #   sync_state() == SyncState(True, None, "unreachable") and the directory holds only "lock"
    #   (a store with a commit is never the open's seed); then sync(seed=True): the remote holds
    #   its repositories at its tips, its identity() == read_sync().remote, and
    #   sync_state() == SyncState(False, None, "ok")
    # the same store opened against a remote that holds another store (another secret, another
    #   identity()): SyncState(False, None, "secret") (unpushed from the unchanged base: Task 8's
    #   other-remote rule writes nothing); read_sync() == <the file before this open>.model_copy(
    #   update={"last": "secret"}) (rule 4 records only the word), and neither side's tips move;
    #   given that store's secret by hand (local/secret replaced), it is
    #   SyncState(False, "stale", "ok"), and still nothing moves; its records are its own
    #   (snapshot() as before)

def test_one_open_against_another_remote_keeps_the_base(tmp_path, git, embedder, clock):
    # (a,) = _clones(..., count=1); with _offline(tmp_path, 0): a.insert([y]) (one unpushed batch);
    #   a closed; before = read_sync(a root)
    # remote-0 pointed at another remote holding another store (one seeded by
    #   _clones(tmp_path / "other", ..., count=1): another secret, another identity());
    #   a opened: sync_state().last == "secret"; read_sync(a root) == before.model_copy(update=
    #   {"last": "secret"}) (base, check, remote and blocked are before's); neither remote moved
    # remote-0 pointed back; a opened: the standing it took (a patched Sync.standing records it) is
    #   "ahead"; sync_state() == SyncState(False, None, "ok"); _remote_tips(REMOTE) == _tips(a root)

def test_a_store_made_before_pins_is_linked_and_pushed(tmp_path, git, embedder, clock):
    # a store with items and no remote, closed; its root's main replaced by a commit with no link
    #   (Task 4's recipe: ls-tree -z MAIN with no -r, minus the scopes entry, mktree -z,
    #   commit-tree <tree> -p <the old main>, update-ref); opened with remote=<an empty directory>: pins() == its scope
    #   tips; then sync(seed=True): the remote holds its repositories at its tips,
    #   sync_state() == SyncState(False, None, "ok")

def test_a_forget_on_one_clone_leaves_the_text_nowhere_once_the_other_pulls(tmp_path, git, embedder, clock):
    # an item whose claim is MARK, on both clones and the remote; the three controls first, each a
    #   boolean: testing._held(a root), testing._held(b root), testing._remote_held(REMOTE)
    # a.forget(item.id, actor="p1"): not _held(a root), not _remote_held(REMOTE)
    # b.sync(): not _held(b root) (objects, working tree, .git bytes, local/vectors.sqlite's bytes)
    # the item's id is in no row of b's vectors.sqlite (control: it was before the pull)
    # b.sync_state() is neither blocked nor unpushed: a stale clone with nothing unpushed re-cloned itself

def test_a_write_with_the_remote_gone_stands_and_is_pushed_later(tmp_path, git, embedder, clock):
    # with _offline(tmp_path, 1): b.insert([y]); b.get(y.id) is the item;
    #   b.sync_state() == SyncState(True, None, "unreachable"); the remote's tips unchanged
    # afterwards b.sync() == SyncState(False, None, "ok"); _remote_tips(REMOTE) == _tips(b root)

def test_an_empty_directory_where_the_remote_was_is_not_seeded(tmp_path, git, embedder, clock):  # Review Focus 1
    # b synced; b's link pointed at a new empty directory; b.insert([y]) stands;
    #   b.sync() == SyncState(True, None, "unreachable"); the empty directory holds only "lock"
    # b.sync(seed=True): the directory now holds b's repositories at b's tips, a check, and an id
    #   equal to read_sync(b root).remote

def test_a_locked_remote_refuses_the_write_and_not_the_open(tmp_path, git, embedder, clock, monkeypatch):
    # another RemoteSet holds the lock; hivewise_git.remote.REMOTE_LOCK_TIMEOUT monkeypatched to 0
    #   (read at each held(), so it reaches b, opened before): under testing._within(10), b.insert raises
    #   StoreError(REMOTE_LOCKED) and _tips(b root) is unchanged; b.get works;
    #   a third store opens on b's directory with last == "locked"

def test_a_damaged_remote_is_left_alone(tmp_path, git, embedder, clock):
    # a hook in the remote's platform repository: testing._bare_hook(git, REMOTE / "scopes/team/platform",
    #   <its main>) (Task 5; not testing._hook, which plants under <repo>/.git), marker tmp_path / "hook-ran"
    # b.insert stands; b.sync().last == "damaged"; no "hook-ran"; the remote's tips unchanged
    # the pull case: b behind a batch of a's in scopes/team/platform, then the hook planted there;
    #   b's git a recording Git: b.sync().last == "damaged", b ran no fetch, no "hook-ran"; then
    #   b.insert([z]) stands (rule 3: the pull's REMOTE_DAMAGED before a write), the remote's tips
    #   are unchanged, and b.sync_state() == SyncState(True, None, "damaged")
    # the check case, a fresh pair (_clones(tmp_path / "check", ...)): <remote>/check replaced by
    #   66 bytes: b.insert stands, b.sync().last == "damaged", the remote's tips unchanged

def test_a_pull_raises_the_generation_for_another_process(tmp_path, git, embedder, clock):
    # c: a second GitStore on b's directory; a.insert([x]); b.sync(); c.get(x.id) is the item, with
    #   no sync by c (it reloaded on the generation)

def test_a_failed_push_leaves_the_write_standing(tmp_path, embedder, clock):
    # b closed and reopened as GitStore(tmp_path / "kb-1", embedder, clock=clock, remote=tmp_path /
    #   "remote-1", remote_git=CrashingGit(<home>, GitError("fetch", 128), testing._crash_on("fetch", 1)))
    #   (the synced reopen pushes nothing, so the remote runner's first fetch is the insert's push):
    #   b.insert returns;
    #   b.sync_state() == SyncState(True, None, "failed"); b.sync() then pushes it
    # after b is open, the StoreLock that remote.py's held() makes (monkeypatched where remote.py
    #   names it) replaced by a subclass whose first _release returns False (after the real one): b.insert returns and b.get finds the item; b.sync_state().last == "failed"

def test_a_store_with_no_commit_needs_its_remote(tmp_path, embedder, clock):
    # GitStore(new root, ..., remote=<a missing directory>) raises StoreError(REMOTE_UNREACHABLE);
    #   the new root holds no .git and no records/

def test_a_clone_whose_first_fetch_fails_is_not_damage(tmp_path, embedder, clock):
    # (a,) = _clones(..., count=1); os.symlink("remote", tmp_path / "remote-1"); tmp_path / "kb-1"
    #   opened with remote=tmp_path / "remote-1", clone_secret=_secret_of(a root) and its git a
    #   CrashingGit(GitError("fetch", 128)) at its first fetch: the open raises that GitError, not
    #   StoreError(DAMAGED); the directory holds no .git, no records/ and no scopes/;
    #   read_sync(kb-1).remote == the remote's identity() (bound before the fetch)
    # a second open with a plain Git and no clone_secret (local/secret is there) clones it whole:
    #   its snapshot() == a.snapshot()

@pytest.mark.parametrize("cut", ["fetch_fails", "before_the_pull", "after_the_moving_journal",
                                 "after_the_last_update_ref", "before_the_sync_write"])
def test_a_first_clone_cut_short_never_writes_an_empty_directory(tmp_path, git, embedder, clock, monkeypatch, cut):
    # Review Focus 1; rulings M5b2b-R13-1 and M5b2b-R15-1. (a,) = _clones(..., count=1); a.insert([x])
    #   (claim MARK, set up as test_a_forget_on_one_clone_leaves_the_text_nowhere_once_the_other_pulls
    #   sets up its item); os.symlink("remote", tmp_path / "remote-1"); tmp_path / "kb-1" opened with remote=tmp_path / "remote-1" and
    #   clone_secret=_secret_of(a root), cut short by:
    #   fetch_fails: its git a CrashingGit(GitError("fetch", 128)) at its first fetch;
    #   before_the_pull: a CrashingGit(_Crash) at its first fetch (before it);
    #   after_the_moving_journal: a CrashingGit(_Crash) before its first update-ref made while
    #     kb-1's local/journal.json reads phase "moving" (the `when` reads the file);
    #   after_the_last_update_ref: a CrashingGit(_Crash, after=True) at its last update-ref (the
    #     index from a recording Git's run of the same clone on a copy);
    #   before_the_sync_write: hivewise_git.repos.write_sync_record and hivewise_git.sync's name for
    #     it wrapped (monkeypatch) by one wrapper that raises _Crash once, at its first call whose
    #     record's base is not None (the pull's commit writing its record, after every update-ref),
    #     and calls the real one at every later call
    #   the open raises that error; read_sync(kb-1).remote == the remote's identity()
    # remote-1 pointed at a new empty directory E (the unmounted share); kb-1 opened with a plain
    #   Git and no clone_secret: for fetch_fails and before_the_pull it raises
    #   StoreError(REMOTE_UNREACHABLE) and kb-1 holds no .git and no records/; for the other three
    #   it stands (recover() finished the clone and wrote its journal's record:
    #   read_sync(kb-1).base == the remote root kb-1 fetched) and sync_state().last == "unreachable"
    # in every case E holds only "lock": no root/, no check and no id
    # remote-1 pointed back at "remote"; a.forget(x.id, actor="p1") (a removing batch, pushed: the
    #   remote rewrites its root and prunes the root kb-1 landed); kb-1 opened again with a plain Git
    #   and no clone_secret: its snapshot() == a.snapshot(), sync() == SyncState(False, None, "ok"),
    #   and for the three cuts after the moving journal held = testing._held(kb-1 root, git, MARK);
    #   assert not held (control: held before the forget)

def test_a_store_with_no_commit_and_a_clone_secret_never_seeds(tmp_path, embedder, clock):  # Review Focus 1
    # GitStore(new root, ..., remote=<an empty directory>, clone_secret="0" * 64) raises
    #   StoreError(REMOTE_UNREACHABLE); the new root holds no .git, no records/ and no local/secret;
    #   the empty directory holds no root/, no check and no id
    # control: the same open with clone_secret=None seeds it (root/ is there)

def test_a_restore_carries_its_secret_check_to_the_remote(tmp_path, git, embedder, clock):
    # NEW = "cd" * 32; snap = the snapshot() of a MemoryStore(embedder) after seed_everything(it, clock)
    # (a,) = _clones(..., count=1); a.restore(snap, actor="p0", secret=NEW): REMOTE / "check" is
    #   secret_check(NEW); a clone with clone_secret=NEW loads the snapshot; one with the old secret
    #   raises SECRET_MISMATCH

def test_a_clone_whose_secret_was_replaced_elsewhere_stops_syncing(tmp_path, git, embedder, clock):
    # after the restore above on a, an older clone b: b.sync().last == "secret"; b pushes nothing

def test_a_remote_runner_is_never_the_stores_own(tmp_path, embedder, clock):
    # g = Git(tmp_path / "home"): GitStore(new root, ..., git=g, remote_git=g, remote=<an empty
    #   directory>) raises StoreError(CANNOT_WRITE); the new root does not exist and the empty
    #   directory is still empty
    # a remote_git whose also_hold is set (another open store's): StoreError(CANNOT_WRITE)
    # control: a store opened with its own remote_git r, then closed: r.also_hold is None

def test_reads_never_touch_the_remote(tmp_path, embedder, clock):
    # b's remote_git a recording Git: b.get, b.search and b.snapshot() run no command and enter no
    #   RemoteSet.held (patched to count)

def test_a_store_without_a_remote_is_as_before(tmp_path, embedder, clock):
    # GitStore(root, embedder): sync() is None, sync_state() is None, no local/sync.json after a write
```

- [ ] **Step 2: Run → FAIL** (`GitStore` takes no `remote`).

- [ ] **Step 3: Implement** the ten rules in `store.py` and the four helpers in `testing.py`. `sync_state()` is `SyncState(self._repos.tip("") != file.base, file.blocked, file.last)` from `read_sync`; it takes no lock and does not check that the store is open, so it works on a closed store (Task 14's fixture reads it after `StoreContract.test_close_and_counts_by_status` closes the store). `sync()` takes the store's mutex and exclusive lock, runs `_refresh_write()`, synchronises, and returns `sync_state()`.

- [ ] **Step 4: Bite checks:** (a) `_load` replaces the index only when it embedded: the forget test's index assertion fails; (b) the push after a write dropped: `test_every_write_reaches_the_remote_and_the_other_clone` fails; (c) the pull before a write dropped: `test_two_clones_writing_at_once_lose_nothing` ends with a blocked clone; (d) `local/secret` written before the check: the wrong-secret test finds the file; (e) `missing` treated as `ahead`: the empty-directory test fails (its write raises the push's binding check, or, with that check dropped too, finds repositories in the directory); (f) a push error raised: `test_a_failed_push_leaves_the_write_standing` fails; (g) a read that synchronises: `test_reads_never_touch_the_remote` fails; (h) the remote's lock released between the pull and the commit: `test_no_clone_writes_between_anothers_pull_and_push` fails (b takes the free lock without waiting, so `waiting.wait(10)` is False, and the thread has ended within the join); (i) rule 4's check dropped: `test_adding_a_remote_to_a_store_seeds_it` reads `stale` where it expects `secret`, and `test_a_clone_whose_secret_was_replaced_elsewhere_stops_syncing` fails; (j) no linking batch at the open: `test_a_store_made_before_pins_is_linked_and_pushed` fails (P2 refuses the push, and the remote holds nothing); (k) rule 6's meta check dropped: `test_a_clone_with_another_embedder_is_refused` finds `local/secret` and a `.git`; (l) rule 4's `last = "ok"` dropped: `test_adding_a_remote_to_a_store_seeds_it` reads `"secret"` where it expects `SyncState(False, "stale", "ok")`; (m) the `seed` row ignoring `clone_secret`: `test_a_store_with_no_commit_and_a_clone_secret_never_seeds` finds `root/` in the empty directory; (n) rule 7 applied only to an unreachable remote: `test_a_clone_whose_first_fetch_fails_is_not_damage` reads `DAMAGED`; (o) `standing()` writing the reset for another remote: `test_one_open_against_another_remote_keeps_the_base` reads `stale`; (p) no `remote_git is git` check: `test_a_remote_runner_is_never_the_stores_own` opens; (q) the bound-and-empty refusal dropped (Task 8's `bound` set, `i` None row, with the settled `R is None` row read as `R is None and base is not None`): in `test_a_first_clone_cut_short_never_writes_an_empty_directory`, for the `fetch_fails` and `before_the_pull` cuts the open against E raises `StoreError(SECRET_MISMATCH)` (the standing is `clone`, and E has no check), not `REMOTE_UNREACHABLE`; the three cuts after the moving journal still pass, since their `base` is recorded (ruling M5b2b-R15-1), and Task 8's bite (a) pins the base-None case; (r) rule 6's binding written after the pull instead of before `settle()`: the same test's `after_the_moving_journal` case, pointed back, reads `SyncState(True, "stale", "ok")` (an unbound store with a commit against a remote), not `SyncState(False, None, "ok")`; (s) the journal's record dropped (Task 8's `pull` passing no `sync_record` and calling `write_sync(base=R)` after its commit): the same test's last open reads `SyncState(True, "stale", "ok")` for the three cuts after the moving journal (ruling M5b2b-R15-1).

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/store.py adapters/git/hivewise_git/testing.py adapters/git/tests/test_git_clones.py
git commit -m "feat(git): a store with a remote seeds or clones it, pulls before each write and pushes after it"
```

---

### Task 10: The rebase: a diverged clone is merged, checked against the store's rules, or made read-only

**Files:**
- Create: `adapters/git/hivewise_git/replay.py`, `adapters/git/tests/test_git_replay.py`, `adapters/git/tests/test_git_rebase.py`
- Modify: `adapters/git/hivewise_git/store.py`, `core/hivewise_core/ingest_context.py` (`_blocks` renamed `blocks`), `adapters/git/hivewise_git/repos.py` (`rewrote_since`)
- Test: `adapters/git/tests/test_git_repos.py` (one test added)

**Interfaces:**
- Consumes: Task 9's synchronise rules and `DIVERGED`; Task 8's `Sync`, `read_sync`, `write_sync`; Task 7's `commit(onto=, sync_record=)`, `Fetched`, `blob_id`; Task 5's `RemoteSet.pins`, `tree_ids`, `texts`, `directory`, `tip`; Task 4's `descends`; `_parsed(files) -> (TreeMeta, StoreSnapshot, TreeNames)`, `GitStore._files` (exist); `persons_named`, `keyed_hash`, `author_keys`, `ScopeGraph.from_persons(persons).can_read(person_id, scope)`, `MemoryStore.load_state`, `batch_name`, `next_sequence`, `names_from`, `Status`, `TombstoneKind`, `AuditEvent`, `hivewise_core.portable.archive.export_store(store, out, *, runner, graph, now)`, `hivewise_core.portable.layout.tree_files(snapshot, *, names, meta)`, `scope_dir`, `hivewise_core.schema.new_item_id` (exist).
- Produces:

```python
# hivewise_core.ingest_context
def blocks(stone: Tombstone, item: Item) -> bool        # was _blocks; behaviour unchanged

# hivewise_git.repos
class RepoSet:
    def rewrote_since(self, base: str) -> bool
        # whether the root's history since base holds a removing batch: one call,
        # rev-list --first-parent --parents --format=%s MAIN in the root, read from L back.
        # False on reaching base first; True at a commit whose subject is "rewrite <batch name>"
        # (a removing batch's root commit, which has no parent: decision 35, M5b-2a's
        # _root_commit); True at any other commit with no parent (the history never held base)

# hivewise_git.replay
class Conflict(Exception): ...                          # both sides changed one path; it carries nothing
@dataclass(frozen=True)
class Merged:
    files: dict[str, str]                               # tree path -> text, after the merge
    ours: frozenset[str]                                # the paths ours changed since the base
    theirs: frozenset[str]
def merge_files(base: Mapping[str, str], ours: Mapping[str, str], theirs: Mapping[str, str]) -> Merged
    # base: tree path -> blob id. ours, theirs: tree path -> text.
Breach = Literal["approver", "duplicate_id", "erased_person", "forgotten_item", "revoked_key", "tombstone"]
def violations(merged: StoreSnapshot, ours: StoreSnapshot, theirs: StoreSnapshot, *, secret: str) -> list[Breach]
    # sorted, each word once; [] when the merged state breaks none of the six rules
```

**`merge_files`.** For each path of the three, with b, o and t its blob id on each side (None when absent; `blob_id` of the UTF-8 text): o == t keeps it; o == b takes theirs; t == b takes ours; anything else raises `Conflict`. A path whose result is absent is left out. `ours` is every path with o != b, `theirs` every path with t != b.

**`violations`.** For (A, B) in ((ours, theirs), (theirs, ours)), with these words:
- *contributed by A*: a record of `merged` (item, key, token, dispute, vote, notice, message, source state) that B does not hold equal under the same key;
- *a new item of A*: a contributed item whose id B holds no item for;
- *an item A brought in*: a new item of A, or a contributed item that is live on A (its status is not `CANDIDATE`, `EXPIRED` or `HELD`) while B holds it as a `CANDIDATE` or `HELD` item, or with another `ingested_at` or `core.approval` (ingest's promotion of a candidate both sides held keeps its id);
- *a new entry of A*: a `MergedSource` of a contributed item whose `entry_id` B's item of that id lacks;
- *a new corroboration of A*: a `Corroboration` of a contributed item whose `entry_id` B's item of that id lacks;
- *a new link of A*: a `Link` of a contributed item that B's item of that id lacks (every link, when B holds no item of that id);
- *a new proposed answer of A*: an id in a contributed item's `question_state.proposed_answers` that B's item of that id does not list.

| Word | The rule it breaks |
| --- | --- |
| `erased_person` | a record contributed by A names (`persons_named`) an id in `set(B.erased) - set(A.erased)` |
| `tombstone` | with S the tombstones of B whose `keyed_hash` A lacks: an item `i` A brought in for which some `keyed_hash(secret, i.content_hash, key)`, key in `[*author_keys(i.core.author), None]`, is in S and `blocks(stone, i)`; or a new entry `e` of A, hashed the same way from `e.content_hash` and `e.author`, in S, where the stone is a `FORGET`, or a `RETRACTION` with `e.source.captured_at < stone.time` |
| `revoked_key` | with K the keys B holds revoked that A does not hold revoked: an item A brought in, not `Status.HELD`, or a new entry or a new corroboration of A, whose `signer_key_id` is in K and whose `ingested_at` is at or after that key's `revoked_at`, or after its `compromised_since` when that is set |
| `approver` | with P the person ids whose `Person` differs between B and A, or that B lacks: an item A brought in whose approver is in P and for whom `ScopeGraph.from_persons(merged.persons).can_read(approver, str(item.core.scope))` is False. The graph is built once, first; a `ConfigError` from it (the merged persons put one team in two orgs) is this breach, whatever the items |
| `duplicate_id` | a new item of A whose id is the `item_id` of a new entry of B |
| `forgotten_item` | the general rule (ruling M5b2b-R4-1). With F the `item_id`s of S, the tombstones of B whose `keyed_hash` A lacks (as for `tombstone`): a vote, dispute, notice or message contributed by A that names an id in F (a vote's `item_id`, a dispute's `item_ids` and its `ruling_id`, a notice's `item_id`, a message's `item_id` and `included`); a new entry of A whose `item_id` is in F; a new link of A whose `to_id` is in F; or a new proposed answer of A in F. An item's own row is the `tombstone` rule's, and the rule's person half is `erased_person` (whose `persons_named` reaches every merged entry's and corroboration's person through its item). Audit rows and needs-review chunks are never read (decision 26) |

**The rebase** replaces Task 9's `diverged` row. Under both locks, with R the remote root's tip, `base` from `read_sync`, and L the local root's tip:
1. `theirs_pins = remote.pins(R)`, `base_pins = remote.pins(base)`. For each repository `r` of `{""} | theirs_pins`, at its tip `t` (R for `""`): `remote.tip(r)` must equal `t` (else `StoreError(REMOTE_DAMAGED)`, as in Task 8's pull: each repository step 5 fetches from is walked and checked first); `ids = remote.tree_ids(r, t)`; a path whose id is `blob_id` of this store's own text for it takes that text, and the others are read with `remote.texts(r, ...)`. The base's ids come the same way from `base_pins` and `base`. **Nothing is fetched into the clone before step 5.**
2. `merged = merge_files(base_ids, self._files, theirs_files)`. `Conflict`: `blocked = "conflict"`, stop.
3. `_parsed(merged.files)` and `_parsed(theirs_files)`, and a scratch `MemoryStore(self._embedder).load_state(snapshot, meta=KBMeta(embedding_model=, embedding_dimension=, schema_version= <the merged TreeMeta's three fields>, secret=<the local secret>), vectors=...)` of the merged snapshot with every vector given as a zero vector of the right length (so nothing is embedded). Any refusal: `blocked = "rules"`, stop.
4. `violations(merged snapshot, self._state.snapshot(), theirs snapshot, secret=<local secret>)` not empty: `blocked = "rules"`, stop.
5. The commit: the tree is `tree_files(<the merged snapshot>, names=<the merged TreeNames>, meta=<the merged TreeMeta>)`, the three from step 3's `_parsed(merged.files)`, so every record sits in its home (an audit row naming an item ours forgot is filed under `person:<on_behalf_of or actor>`, ruling M5b-R7-2); `writes` are its files whose text differs from theirs'; `deletes` the paths theirs holds and it does not; `onto` a `Fetched(remote.directory(r), t)` for each `r` of step 1 whose local tip is not `t`; `rewrite = self._repos.rewrote_since(base) or <a path of base_ids that self._files lacks>`. This is the rule that makes a rebase erase, not a belt: the rebase rewrites whenever any batch of the local backlog was a removing batch (any of decision 8's twelve `REMOVERS`, or any deleted path, ruling T5-3), each of which committed the root as a parentless `rewrite <name>` commit (decision 35), which is what `rewrote_since` reads. An offline `delete_vote` that leaves another vote, or an offline `edit_candidate`, changes a file and deletes none, so ruling T5-3 never fires on this commit's `deletes`, and only this flag makes the commit, and so the push's P2, a rewrite; the name `batch_name(next_sequence(names_from(merged.files)), secrets.token_hex(4))`. Then `self._repos.commit(name, writes, deletes, at=self._clock(), rewrite=rewrite, onto=onto, sync_record=<read_sync() with base=R>.model_dump())` and `_reload()`. The commit records `base = R` through its journal (ruling M5b2b-R15-1), so a rebase killed at or after its moving journal reopens `ahead`, not `diverged`.
6. The synchronise takes `standing()` again and follows its row, which is now `ahead`: the push (Task 9's row).

**A rebase that fails** with a `StoreError` in step 1, 2 or 5 (`REMOTE_DAMAGED` from step 1's `remote.tip`, `tree_ids` or `texts`; a `GitError` from step 5's fetch or commit; `CANNOT_WRITE`), never a refusal by step 3's `_parsed` or `load_state` (`DAMAGED`, `OTHER_LAYOUT`, "restore refuses ..."), which is `blocked = "rules"` as step 3 says, is handled as Task 9 rules 3 and 8 handle a pull's: `REMOTE_DAMAGED` is `last = "damaged"`, and the store goes on without the remote; any other is raised before a write, with nothing written, and at the open of a store with a commit or in `sync()` is recorded as `last = "failed"`. It never sets `blocked`, and it writes `base` only through a commit that stood (step 5's record), so after a failure before the moving journal the next synchronise rebases again. A `BaseException` passes (the killed-rebase test).

`blocked` is written with `write_sync` and kept until Task 11's `reclone`. While it is set: every write and `restore` raises `StoreError(DIVERGED)` before anything is written, before a batch's body runs, a write whose own synchronise has just set it among them (Task 9 rule 1's check is made again once the synchronise ends); reads, `snapshot()` and `sync_state()` work; `sync()` returns the state and touches nothing. Stopping at step 2, 3 or 4 changes no ref, file or object of the clone or the remote.

**The one write a blocked clone takes (ruling M5b2b-R3-1)**, so `kb export`, the first step of the way out (U2b-1, U2b-2), works: `append_audit` called outside an open batch with an `AuditEvent` whose `action` is `"export"` (as `export_store` calls it, through `ingest_context.audit`). It runs as a batch of its own whose plan must write exactly one new path, a `records/audit/<batch>.jsonl`, and delete none, else `StoreError(DIVERGED)` and nothing is committed. It commits locally and is never pushed while `blocked` is set (nothing synchronises), `blocked` and `last` stay as they were, and `sync_state().unpushed` is True. Any other audit row (`refused_export` among them), and `append_audit` inside an open batch, raises `DIVERGED` as every other write does. `reclone(discard_unpushed=True)` drops the row with the other unpushed batches.

- [ ] **Step 1: Write the failing tests.**

```python
# test_git_repos.py (added; its existing fixtures repos and git, and Task 4's ITEM)
def test_rewrote_since_reads_the_backlog(repos, git):
    # t1, t2: the root's tip after batch 1 (ITEM) and after batch 2 (an item in scopes/team/finance):
    #   not repos.rewrote_since(t1); not repos.rewrote_since(t2); repos.rewrote_since("ab" * 20) (a
    #   base the walk never reaches: it ends at batch 1's parentless "batch <name>" commit)
    # batch 3 writes one scopes/team/platform file with rewrite=True and deletes nothing (the shape of
    #   delete_vote's and edit_candidate's batch): repos.rewrote_since(t2); t3 = the root's tip
    # batch 4, a plain write on top: not repos.rewrote_since(t3); repos.rewrote_since(t2)
    # under a recording Git each call runs exactly one git command, a rev-list in the root

# test_git_replay.py: pure functions, no git
def test_merge_files_takes_each_sides_changes():
    # base {a, b, c, d}; ours changes a, deletes c, adds e; theirs changes b, deletes d, adds f:
    #   files == {a: ours, b: theirs, e, f}; ours == {a, c, e}; theirs == {b, d, f}
    # both add g with one text: kept once, in both sets
@pytest.mark.parametrize("case", ["both_change", "change_and_delete", "delete_and_change", "both_add_differently"])
def test_merge_files_refuses_one_path_changed_twice(case):   # raises Conflict
def test_merge_files_never_merges_lines():
    # ours changes line 1 of a, theirs line 9: Conflict (decision 25)

# One test for each word, each built from two snapshots that differ from a common seed
# (seed_everything on a MemoryStore, then one store call a side), and each with its negative
# control: the same pair without B's change gives [].
@pytest.mark.parametrize("kind", ["notice", "vote", "dispute", "message", "merged_entry", "corroboration"])
def test_a_record_naming_a_person_the_other_side_erased_is_a_breach(kind):   # both directions
    # B: delete_person("p3", actor="p0"). A: one record of `kind` naming p3 (a notice to p3; a vote by p3; a
    #   dispute owned by p3; a NOTICE message to p3; a merge into a seeded target whose entry's
    #   author is p3; one whose corroborator is p3): "erased_person" in violations(...)

# The general rule (ruling M5b2b-R4-1). The seed: seed_everything; F one of its active items, T
# another, Q its open question. B: forget(F.id, actor="p1"), so B holds F's FORGET stones and A does not.
# A: one record of `kind` naming F, added to the seed's snapshot with model_copy; merged is B's
# snapshot with that record added the same way, as merge_files gives it. Both directions.
@pytest.mark.parametrize("kind", ["vote", "dispute", "dispute_ruling", "notice", "message_item_id",
                                  "message_included", "merged_entry", "link", "proposed_answer"])
def test_a_record_naming_an_item_the_other_side_forgot_is_a_breach(kind):
    # a Vote with item_id F; a Dispute with item_ids [F]; a closed Dispute with item_ids [T] and
    #   ruling_id F; a Notice (CONTESTED) with item_id F; an
    #   OutboxMessage (NOTICE, a seeded notice's id) with item_id F; one with included [F]; a
    #   MergedSource on T whose item_id is F, its content_hash `content_hash(<a fresh claim>, T's scope)` and its author
    #   T's (so no stone of B names it and `tombstone` cannot fire); a Link from T to F; F appended to Q's
    #   question_state.proposed_answers: violations(...) == ["forgotten_item"]
    # controls, each giving []: the same pair without B's forget; the same record naming T in place
    #   of F; the same record with F's stones in A's snapshot too (A holds every stone B holds)
def test_what_the_general_rule_never_reads():
    # B: forget(F.id, actor="p1"). A: an AuditEvent (action "refused_forget", item_id F), as the spec keeps
    #   audit rows naming a forgotten id; a new NeedsReviewChunk, which names no item or person:
    #   violations(...) == [] for each; control: the same A with a Dispute naming F gives
    #   ["forgotten_item"]
def test_an_item_the_other_sides_tombstone_blocks_is_a_breach():
    # a FORGET stone under the author's person key, under the name key, and the author-free one;
    # a RETRACTION stone against an item whose sources were all captured before it (a breach) and
    #   one with a source captured after it (none); a merged entry the same three ways
    # a candidate both sides hold (put_candidate in the seed), which A approves and inserts
    #   (InsertOutcome.PROMOTED) while B writes the FORGET stone: a breach
def test_an_item_signed_by_a_key_the_other_side_revoked_is_a_breach():
    # ingested after compromised_since (a breach); before it and before revoked_at (none); at
    #   revoked_at with no compromise time (a breach); the same item already HELD (none); a merged
    #   entry signed by the key after the time (a breach); a corroboration (merge with
    #   signer_key_id=the key) recorded after the time (a breach), and before it (none)
    # a candidate both sides hold, signed by the key, which A promotes after the time: a breach
def test_an_item_approved_by_a_person_the_other_side_removed_from_its_scope_is_a_breach():
    # a candidate both sides hold, which A approves as that person and promotes: a breach
def test_an_id_that_is_a_row_on_one_side_and_a_merged_entry_on_the_other_is_a_breach():
def test_one_team_put_in_two_orgs_by_the_two_sides_is_an_approver_breach():
    # A moves p1 and p3 (all of team:platform) to org "beta"; B puts p2 in team:platform too,
    #   still in org "acme": violations(...) == ["approver"], and it raises nothing; control:
    #   without B's change, []
def test_two_clean_sides_break_nothing():
    # each side inserts an item, records a vote on a different item and merges into a different
    #   target: violations(...) == []

# test_git_rebase.py: two clones from testing._clones, one made to diverge with testing._offline
# Fixtures git (Git(tmp_path / "home")), embedder (FakeEmbedder(16)), clock (FakeClock()), defined here;
#   REMOTE, _tips, _remote_tips and MARK as test_git_clones.py (Task 9) defines them, repeated here;
#   a, b = testing._clones(tmp_path, embedder, clock) unless a test says otherwise
# HAL = Person(person_id="p8", display_name="Hal") (test_git_two_stores.py's); IVY =
#   Person(person_id="p7", display_name="Ivy"), the "another" person; CAROL = Person(person_id="p3",
#   display_name="Carol", teams=["platform"], org="acme") (factories.TEAM_PERSONS's p3, which
#   _clones does not put); CLAIM = "Zebrafish key 7731
#   signs the deploy notes." (a claim no other record holds)
# _diverge(a, b, ours, theirs): with _offline(tmp_path, 1): ours(b); then theirs(a) (which pushes)
def test_two_clones_that_each_merged_offline_both_land(tmp_path, git, embedder, clock):
    # the required test. Before: two targets T1, T2 on both clones.
    # b, offline: one batch with insert([y]) and put_person(HAL) (a scope's repository and records/),
    #   then merge(T2.id, "b-merged", ...). a: one batch with insert([x]) and put_person(IVY),
    #   then merge(T1.id, "a-merged", ...), each pushed.
    # b.sync() == SyncState(False, None, "ok"); the standings b took, recorded by a patched
    #   Sync.standing, are ["diverged", "ahead"]: the push was refused as a non-fast-forward, rebased
    #   and retried
    # a.sync(); a.snapshot() == b.snapshot(); both hold x, y, both persons and both merged entries
    # _remote_tips(REMOTE) == _tips(a root) == _tips(b root); in the remote's root, b's commit's
    #   parent is a's last commit
def test_one_record_changed_on_both_sides_blocks_and_drops_nothing(...):
    # both update_state(item.id, trust=...) with different values
    # b.sync() == SyncState(True, "conflict", "ok"); the remote's tips are a's; b.get(item.id).trust is
    #   b's value; b.insert raises StoreError(DIVERGED) and _tips(b root) is unchanged; b.get and
    #   b.snapshot() work; a second b.sync() runs no git in the remote
    # the write's own synchronise, on a fresh pair (_clones(tmp_path / "w", ...)) split the same way:
    #   before = _tips(b root); with no b.sync() first, b.insert([z]) raises StoreError(DIVERGED);
    #   read_sync(b root).blocked == "conflict"; _tips(b root) == before
def test_a_blocked_clone_takes_only_its_export_row(...):                      # ruling M5b2b-R3-1
    # b blocked as the test above; before = _tips(b root); at_remote = _remote_tips(REMOTE)
    # export_store(b, tmp_path / "A", runner=ADMIN.person_id,
    #   graph=ScopeGraph.from_persons(b.list_persons()), now=clock()) returns (ADMIN =
    #   Person(person_id="p0", display_name="Ada", admin=True), put on both clones with put_person
    #   before the split; `runner` is a person id, a str, as export_store checks graph.is_admin(runner));
    #   tmp_path / "A" exists
    # b's root tip moved; RepoSet(b root, git).read() differs from before only by one new
    #   records/audit/<batch>.jsonl whose one row's action is "export"; every scope's tip is as in
    #   before; _remote_tips(REMOTE) == at_remote; b.sync_state() == SyncState(True, "conflict", "ok")
    # b.sync() runs no git in the remote; each of these raises StoreError(DIVERGED) and leaves
    #   _tips(b root) as it was: b.append_audit(<an event with action "refused_export">);
    #   `with b.batch(): b.append_audit(<an event with action "export">)`; b.insert([z])
def test_a_vote_on_one_item_from_each_clone_conflicts(...):                   # decision 25's cost, pinned
def test_an_item_signed_by_a_key_compromised_elsewhere_never_reaches_the_remote(...):
    # K enrolled and on both clones. b offline. a: revoke_key(K.key_id, revoked_at=T0 + 2h,
    #   compromised_since=T0 + 1h, actor=...), pushed. b, its clock past T0 + 1h: insert([z]) with
    #   signer_key_id=K.key_id and claim CLAIM; b.get(z.id).status is Status.ACTIVE
    # b.sync() == SyncState(True, "rules", "ok")
    # at_remote = testing._remote_held(REMOTE, git, CLAIM); assert not at_remote
    # control: testing._held(b root, git, CLAIM)
    # a.sync(); a.get(z.id, SOLO) is None; a third clone made now holds no z
def test_a_record_for_a_person_erased_offline_is_refused(...):
    # before the split: a.put_person(CAROL, actor="p0") (pushed), then b.sync(); control: b.get_person("p3")
    #   is CAROL. b, offline: delete_person("p3", actor="p0") returns True (control: b.is_erased("p3")).
    #   a: put_notice(Notice(id=new_item_id(), recipient="p3", kind=NoticeKind.HELD, item_id=None,
    #   source_link=None, captured_at=None, created_at=clock()), actor="p0"), pushed;
    #   at_remote = _remote_tips(REMOTE)
    # b.sync() == SyncState(True, "rules", "ok"); b.list_notices("p3") == []; _remote_tips(REMOTE) ==
    #   at_remote
def test_a_dispute_about_an_item_forgotten_offline_is_refused(...):          # ruling M5b2b-R4-1
    # F and T on both clones and the remote. b, offline: forget(F.id, actor="p1"). a: open_dispute(Dispute(
    #   id=new_item_id(), scope=str(F.core.scope), item_ids=[F.id], owner="p1", opened_at=clock()), actor="p1"), pushed;
    #   at_remote = _remote_tips(REMOTE)
    # b.sync() == SyncState(True, "rules", "ok"); _remote_tips(REMOTE) == at_remote; b.get(F.id) is None
    # control, on a fresh pair: a's dispute names T in place of F; b.sync() == SyncState(False, None,
    #   "ok") (step 3 accepts a dispute naming an id the merged state lacks, so only the rule refuses)
def test_a_vote_on_an_item_forgotten_offline_is_refused(...):               # step 3's refusal
    # F (no vote on it) and T on both clones and the remote. b, offline: forget(F.id, actor="p1").
    #   a: record_vote(F.id, Principal(id="p2", person_id="p2", kind="human"), "helpful",
    #   actor="p2"), pushed; at_remote = _remote_tips(REMOTE)
    # b.sync() == SyncState(True, "rules", "ok") (merge_files keeps a's new votes file for F, and
    #   step 3's load_state refuses "a vote for an item it does not hold"); _remote_tips(REMOTE) ==
    #   at_remote; read_sync(b root).blocked == "rules"; b.insert([z]) raises StoreError(DIVERGED)
def test_a_claim_retracted_elsewhere_is_refused(...):
    # C = make_item(claim=<a claim of its own>) (author ALICE, one source captured at T0); secret =
    #   testing._secret_of(a root). a, its clock set to T0 + 1h (Tombstone.time is the store's clock):
    #   a.put_tombstone(C.core.id, keyed_hash(secret, C.content_hash, "person:p1"),
    #   TombstoneKind.RETRACTION), pushed. b, offline: insert of C by Alice with a source captured
    #   at T0. b.sync(): "rules"; C is not at the remote
def test_an_approver_removed_elsewhere_is_refused(...):
def test_an_offline_forget_is_rebased_as_a_rewrite_and_pruned_everywhere(...):
    # F (claim MARK) on both clones and the remote: three controls. b, offline: forget(F.id, actor="p1").
    #   a: insert([x]), pushed. b.sync() == SyncState(False, None, "ok")
    # held = testing._held(b root, git, MARK); assert not held   (step 5's fetch of a's tip brought
    #   MARK's blob back into b; only the rewrite clean-up removes it again)
    # not testing._remote_held(REMOTE, git, MARK); a.sync(); not testing._held(a root, git, MARK);
    #   F's id is in no row of a's vectors.sqlite; a and b both hold x and F's tombstone; the remote's
    #   root has one commit
@pytest.mark.parametrize("call", ["delete_vote", "edit_candidate"])
def test_an_offline_removal_that_deletes_no_file_is_rebased_as_a_rewrite(tmp_path, git, embedder, clock,
                                                                         monkeypatch, call):
    # the two of decision 8's twelve REMOVERS whose batch changes a file and deletes none (probed at
    #   d3357fe: each of the other ten deletes a path), so only step 5's rule makes this rebase a rewrite
    # before the split, on a (pushed) and b (b.sync()): for delete_vote an item V inserted, then
    #   record_vote(V.id, Principal(id="p1", person_id="p1", kind="human"), "wrong", note=MARK,
    #   actor="p1") and record_vote(V.id, Principal(id="p2", person_id="p2", kind="human"), "helpful",
    #   note=KEPT, actor="p2"); for edit_candidate C = make_item(Status.CANDIDATE, claim=MARK), put with
    #   put_candidate. KEPT = "The kept text stays." Positive controls, each case:
    #   testing._held(a root, git, MARK), testing._held(b root, git, MARK) and
    #   testing._remote_held(REMOTE, git, MARK)
    # hivewise_git.repos.RepoSet.commit wrapped (monkeypatch) to record each call's deletes and rewrite
    # b, offline: delete_vote(V.id, "p1", actor="p1") is True, or edit_candidate(C.id,
    #   C.core.model_copy(update={"claim": KEPT})); its recorded commit has deletes empty (control:
    #   ruling T5-3 cannot fire). a: insert([x]), pushed
    # b.sync() == SyncState(False, None, "ok"); the rebase's recorded commit (the one with onto) has
    #   deletes empty and rewrite True
    # held = testing._held(b root, git, MARK); assert not held
    # at_remote = testing._remote_held(REMOTE, git, MARK); assert not at_remote
    # a.sync(); held = testing._held(a root, git, MARK); assert not held
    # controls that the rebase landed: testing._remote_held(REMOTE, git, KEPT) and
    #   testing._held(a root, git, KEPT); a and b both hold x; _remote_tips(REMOTE) == _tips(a root) ==
    #   _tips(b root)
def test_a_rebase_files_each_record_in_its_home(...):                        # ruling M5b-R7-2
    # F on both clones and the remote. b, offline: forget(F.id, actor="p1"). a: append_audit(
    #   AuditEvent(time=clock(), actor="p2", on_behalf_of=None, action="refused_forget",
    #   item_id=F.id)) alone, pushed (it is filed in F's scope directory, where a still holds F)
    # b.sync() == SyncState(False, None, "ok"); in RepoSet(b root, git).read(), the row's file is
    #   under scopes/person/p2/audit/, and no file under scopes/<scope_dir(F's scope)>/audit/ holds
    #   a row naming F; _remote_tips(REMOTE) == _tips(b root)

def test_a_remote_rewritten_under_unpushed_work_is_stale(...):
    # b, offline: insert([y]). a: forget(an item), pushed. b.sync() == SyncState(True, "stale", "ok")
    # every object of every repository of b is as before the sync (testing._objects compared)
def test_a_refused_rebase_fetches_nothing(...):
    # for the conflict and the rules cases above: b's objects, refs and files are identical before
    #   and after b.sync(), and a recording Git on b ran no fetch
def test_a_rebase_that_fails_is_tried_again(tmp_path, git, embedder, clock):
    # b diverged as in test 1, then closed and reopened at tmp_path / "kb-1" under _offline(tmp_path, 1)
    #   (so the open does not rebase) with git= a CrashingGit(GitError("fetch", 128)) whose `when`
    #   picks a fetch while a flag `armed` is set, and clears the flag
    # armed: before = _tips(b root) and testing._objects of each of b's repositories;
    #   b.sync() == SyncState(True, None, "failed"); _tips and objects equal before;
    #   read_sync(b root).blocked is None and its base is unchanged
    # armed again: b.insert([z]) raises GitError("fetch", 128) and _tips(b root) equals before
    # b.sync() (not armed) == SyncState(False, None, "ok"); _remote_tips(REMOTE) == _tips(b root)
def test_a_killed_rebase_is_whole_at_the_next_open(...):                      # ruling M5b2b-R15-1
    # on a fresh pair for the recording and for each kill: b diverged as in test 1, then closed and
    #   reopened at tmp_path / "kb-1" under _offline(tmp_path, 1) (so the open does not rebase) with
    #   git= a recording Git, or for a kill the CrashingGit; the operation is b.sync() after the
    #   `with`. Step 5's calls are the recording's entries made while RepoSet.commit ran (a
    #   monkeypatch wrapper of hivewise_git.repos.RepoSet.commit sets a flag the recording Git
    #   copies into each entry); i ranges over them, k counted over the whole list from the reopen
    #   (Global Constraints' shorthand). For each i, before and after: b.sync() raises _Crash; a new
    #   GitStore on b's directory opens; after its sync() the end state is test 1's
    # the first standing that new GitStore takes (a patched Sync.standing records it) is "ahead" when
    #   the killed commit stood (Global Constraints: recover() or the commit wrote the journal's base =
    #   R), and "diverged" when it did not; both occur across the loop
def test_audit_rows_of_two_clones_keep_one_order(...):
    # after test 1: [row for row in a.query_audit()] == [row for row in b.query_audit()], and a third
    #   clone's is the same
```

- [ ] **Step 2: Run → FAIL** (no module `hivewise_git.replay`; `b.sync()` answers `conflict` for every divergence).

- [ ] **Step 3: Implement** `replay.py`, the rename in `ingest_context.py` (its one caller, `tombstoned`, updated), `RepoSet.rewrote_since` in `repos.py`, and the rebase and the read-only clone in `store.py`.

- [ ] **Step 4: Bite checks:** one for each rule: drop it from `violations`, and its `test_git_replay.py` test fails; drop `revoked_key`, and `test_an_item_signed_by_a_key_compromised_elsewhere_never_reaches_the_remote` fails at `assert not at_remote`. (f) `merge_files` taking ours on a double change: the conflict tests fail; (g) step 5 fetching before step 2: `test_a_refused_rebase_fetches_nothing` fails; (h) the rewrite clean-up skipped for a commit with `onto` (`commit` passes `rewrite=False` to `_roll_forward`): the offline-forget test finds MARK in b's root while `not _remote_held` still holds; (i) a write allowed while blocked: `test_one_record_changed_on_both_sides_blocks_and_drops_nothing` fails; (j) the `stale` row rebasing: `test_a_remote_rewritten_under_unpushed_work_is_stale` fails; (k) the three rules over new items only: each promotion case of `test_git_replay.py` fails; (l) `revoked_key` without corroborations: the corroboration case fails; (m) step 6 pushing without taking the standing again: `test_two_clones_that_each_merged_offline_both_land` records `["diverged"]`; (n) the export row refused while blocked: `test_a_blocked_clone_takes_only_its_export_row` raises `DIVERGED` at `export_store`; (o) every audit row allowed while blocked: the `refused_export` case raises nothing; (p) the graph's `ConfigError` not caught: `test_one_team_put_in_two_orgs_by_the_two_sides_is_an_approver_breach` raises it; (q) `forgotten_item` dropped from `violations`: every case of `test_a_record_naming_an_item_the_other_side_forgot_is_a_breach` fails, and `test_a_dispute_about_an_item_forgotten_offline_is_refused` ends at `SyncState(False, None, "ok")` with the dispute at the remote; (r) F taken from every tombstone of B, not only those A lacks: the control in which A holds F's stones too fails; (s) the rule reading audit rows: `test_what_the_general_rule_never_reads` fails on its audit case; (t) step 5 committing `merged.files` as they are: `test_a_rebase_files_each_record_in_its_home` finds the row in F's scope directory; (u) a failed rebase setting `blocked = "conflict"`: `test_a_rebase_that_fails_is_tried_again` reads `SyncState(True, "conflict", "ok")`, and one raised from `sync()`: it raises `GitError`; (v) step 3's `StoreError` caught as a failed rebase: `test_a_vote_on_an_item_forgotten_offline_is_refused` reads `SyncState(True, None, "failed")`; (w) `blocked` checked only before the synchronise: the write's-own-synchronise case of `test_one_record_changed_on_both_sides_blocks_and_drops_nothing` commits z, and `_tips(b root)` moves; (x) step 5's record dropped (no `sync_record`, and `write_sync(base=R)` after the commit): `test_a_killed_rebase_is_whole_at_the_next_open` records "diverged" first after a kill at phase "moving"; (y) step 5 passing `rewrite=False`: both cases of `test_an_offline_removal_that_deletes_no_file_is_rebased_as_a_rewrite` find MARK at the remote and in b, while `test_an_offline_forget_is_rebased_as_a_rewrite_and_pruned_everywhere` still passes (ruling T5-3); (z) `rewrote_since` answering False at a parentless commit whose subject is not `rewrite <name>`: `test_rewrote_since_reads_the_backlog` fails at the base it never reaches.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/replay.py adapters/git/hivewise_git/store.py adapters/git/hivewise_git/repos.py core/hivewise_core/ingest_context.py adapters/git/tests/test_git_replay.py adapters/git/tests/test_git_rebase.py adapters/git/tests/test_git_repos.py
git commit -m "feat(git): a diverged clone is rebased under the store's rules, or made read-only"
```

---

### Task 11: `kb store reclone`, `kb store sync`, `kb init --remote` and the status line

**Files:**
- Modify: `adapters/git/hivewise_git/store.py`, `adapters/git/hivewise_git/__init__.py`, `core/hivewise_core/config.py`, `harvester/hivewise_harvester/cli/__init__.py`, `harvester/hivewise_harvester/cli/_common.py` (`_ensure_solo_person`), `harvester/hivewise_harvester/cli/export_cmd.py`, `harvester/hivewise_harvester/solo.py`, `harvester/hivewise_harvester/team.py` (`graph_for`, `adopt_legacy_pairs`)
- Create: `harvester/hivewise_harvester/cli/store_cmd.py`, `harvester/tests/test_git_remote_cli.py`
- Test: also `adapters/git/tests/test_git_clones.py`, `core/tests/test_config.py`

**Interfaces:**
- Consumes: Tasks 9 and 10's `GitStore.sync`, `sync_state`, `SyncState`, the read-only clone; Task 8's `Sync.current`, `Sync.bind`; Task 6's `secret_check`, `same_check`; Task 7's `commit(onto=, drop=, sync_record=)`; Task 2's `StoreConfig.remote`, `REMOTE_LEAVES`; `open_git_store(config, directory)`, `default_config_toml(adapter)`, `_with_solo`, `_ensure_solo_person`, `team.graph_for`, `team.adopt_legacy_pairs`, `reroute_open_disputes`, `export_store`, `kb init`, `kb status`, `kb export` (exist).
- Produces:

```python
# hivewise_git.store
UNPUSHED = "the git store holds changes its remote lacks; pass --discard-unpushed to drop them"
class GitStore:
    def reclone(self, *, discard_unpushed: bool = False) -> None

# hivewise_git
def remote_of(config: Config, directory: Path) -> Path | None    # [store] remote, against `directory` when relative
def open_git_store(config: Config, directory: Path) -> GitStore   # now passes remote= and clone_secret=

# hivewise_core.config
def default_config_toml(adapter: Literal["sqlite", "git"] = "sqlite", *, remote: str | None = None) -> str

# hivewise_harvester.solo
def store_blocked(store: Store) -> bool    # a GitStore whose sync_state().blocked is set; False for any other store

# hivewise_harvester.cli.export_cmd
BLOCKED_EXPORT = "kb export: this read-only clone holds no admin [solo] person to export as; run kb store reclone --discard-unpushed, then make the forget again"
```

The commands:
- `kb init --adapter git --remote PATH`: writes `remote = <the path as a TOML basic string>` under `[store]`. After the `--adapter git` check below and before anything else touches it, the raw `--remote`, exactly as typed, is checked with Task 2's rule: `StoreConfig(adapter="git", remote=<raw>)` is validated, and a `ValidationError` exits 1 with its problems built as `load_config` builds them (`errors(include_input=False)`, never a value), writing nothing; `os.path.abspath` would join a URL to the current directory and collapse its `//`, so Task 2's rule could not see it afterwards. Only then, in this order, come `os.path.abspath`, the `isdir` check below and the validation of the full text. The path is made absolute against the current directory (`os.path.abspath`, never `resolve()`, so a link stays a link): a relative `--remote` is typed relative to the shell, while a relative value in `kb.toml` is read against the kb directory (Task 2), and a value written by hand stays as written. `--remote` without `--adapter git` exits 1 with `--remote needs --adapter git`, writing nothing. A `--remote` that is not an existing directory (`os.path.isdir` of the absolute path, so a link to one passes) exits 1 with `--remote must be an existing directory; make it first` (no path, decision 32), before `kb.toml` is written.
- `kb store sync [--seed]`: prints the status line below; exits 1 when the clone is blocked or `last` is not `ok`.
- `kb store reclone [--discard-unpushed]`: prints `re-cloned from the git remote`, and when it discarded, also `unpushed local changes were discarded; make them again, a forget among them`.
- Both exit 1 with `kb store needs [store] adapter = "git" and a [store] remote` on any other store.
- `kb status`, with a remote: one line, the first that applies: `git remote: diverged (<blocked>); run kb store reclone`; `git remote: secret; the remote's KB secret is not this clone's: clone the remote again into a new directory with its secret` when `last` is `secret`; `git remote: unpushed (<last>)`, which, when `last` is `unreachable` and `hivewise_git.sync.read_sync(solo.directory / solo.config.store.path).base` is None (the store has never landed a push or a pull with any remote: ruling M5b2b-R13-2's stores), reads `git remote: unpushed (unreachable); if [store] remote is a new, empty directory, run kb store sync --seed` (with `base` set, a synced store whose share may only be unmounted, it stays as it is, Review Focus 1; `SyncState` is unchanged); `git remote: <last>` when nothing is unpushed and `last` is not `ok` (`unreachable`, `locked`, `damaged` or `failed`); else `git remote: synced`; and in `--json` the key `git_remote`: `{"unpushed": <bool>, "blocked": <word or null>, "last": <word>, "seed_hint": <bool>}`, `seed_hint` true exactly when the line carries the hint. With no remote there is no line and no key.

**`reclone`**, under the store's exclusive lock and the remote's, follows the binding rule (ruling M5b2b-R13-1): it is the operator's explicit adoption of the remote at the path, U2b-3's rebuilt remote among them. First the remote must have an identity (`remote.identity()`; `StoreError(REMOTE_UNREACHABLE)` otherwise, writing nothing: an empty directory where the remote was is never recloned from). When that identity is not `read_sync().remote`, a `remote.check()` that is None or not `same_check` against `secret_check(<local secret>)` is `SECRET_MISMATCH`, writing nothing; otherwise `Sync.bind(remote.identity())`, `blocked` and `last` kept, before any git call in the remote. Then `remote.settle()`, as `standing()` does; then the remote must have a root (`StoreError(REMOTE_UNREACHABLE)` otherwise) and pass the secret check, `same_check(remote.check(), secret_check(<local secret>))` (`SECRET_MISMATCH` otherwise, or when the remote has no check). When the local root is neither `base` (from `Sync.current()`) nor R and `discard_unpushed` is False: `StoreError(UNPUSHED)`, nothing changed but that binding. A local root equal to R has nothing unpushed, flag or not: a clone adopting a rebuilt remote seeded from its own root is exactly that, since `bind` cleared its `base`. A reclone killed at or after its moving journal needs neither case: `recover()` writes the journal's record, so its local root is `base` and it is no longer blocked (ruling M5b2b-R15-1). Otherwise `remote.tip(repo)` is asked of every pinned scope and must equal its pin (else `REMOTE_DAMAGED`, as in Task 8's pull), then one `commit(name, {}, (), at=..., rewrite=True, onto=<every pinned repository and the root whose local tip differs>, drop=<every local scope repository the remote's root does not pin>, sync_record=SyncFile(base=R, check=<the remote's>, remote=remote.identity()).model_dump())`, whose journal carries that record and which clears `blocked` (ruling M5b2b-R15-1). The commit is made only when `onto` or `drop` is not empty; with both empty there is nothing to commit, and `write_sync` writes the same record. Then `_reload()`.

**A blocked clone's way out writes nothing first (ruling M5b2b-R8-1).** The way-out commands are `kb status`, `kb store reclone` (with or without `--discard-unpushed`), `kb store sync` and `kb export`. While `store_blocked(solo.store)`, every preparatory write on their path is skipped, so each reaches its own work:
  - `store_blocked` imports `hivewise_git.store.GitStore` inside a `try` (False on `ImportError`, so the `git` extra stays optional), then answers `isinstance` and `sync_state()` not None with `blocked` set. It takes no lock.
  - `_ensure_solo_person` re-creates nothing.
  - `team.graph_for` does not call `ensure_person`: it builds `ScopeGraph.from_persons(solo.store.list_persons(), extra={solo.person_id: [str(solo.scope)]})` from what is stored. `ingest_context` reaches it, so `kb status` and `kb export` upsert no person.
  - `team.adopt_legacy_pairs` (run by `open_solo` for every command) returns `[]` before it reads any pair.
  - `kb status` does not call `reroute_open_disputes`.
  - `kb export` checks `graph.is_admin(solo.person_id)` before `export_store` and before `--secret-out` is reserved. When it is False, it prints `BLOCKED_EXPORT` on stderr and exits 1. The archive and the secret file are not made, and no `refused_export` row is tried. A `[solo]` person erased on the clone is missing from the graph, so it lands here. The one write the export then makes is R3-1's `export` audit row.
  - `kb store sync` and `kb store reclone` need no such write. Reclone's own work is Task 11's `reclone`, which clears `blocked`. After it, the next command's `_ensure_solo_person` runs as before.

`open_git_store` reads `clone_secret = (os.environ.get(config.store.secret_env) or "").strip() or None`, as `import_cmd._restore` reads the secret (empty or blank is not set; a trailing newline is dropped), which `GitStore` uses only when it must clone. When the open raises `SECRET_NEEDED`, `open_git_store` raises `ConfigError` with that phrase and `; set <the variable's name> and run kb status in this directory`: the name of the variable, never a value (`kb init` has already written `kb.toml`, and any command's open clones). When the open of a store with no commit raises `REMOTE_UNREACHABLE`, `clone_secret` was set and the store had bound no remote before the open (no `local/sync.json` with a `remote` and no `local/secret`: Task 9 rule 7), it adds `; to seed a new remote, unset <the variable's name> and run kb status in this directory`.

`kb init` validates the text it would write, `Config.model_validate(tomllib.loads(text))`, before it writes `kb.toml`; a `ValidationError` exits 1 with its problems built as `load_config` builds them (`errors(include_input=False)`, never a value), and nothing is written.

- [ ] **Step 1: Write the failing tests.**

```python
# adapters/git/tests/test_git_clones.py
def test_a_reclone_drops_unpushed_work_only_when_told(tmp_path, git, embedder, clock):
    # b blocked by Task 10's conflict case, holding y (claim MARK) unpushed
    # b.reclone() raises StoreError(UNPUSHED); _tips(b root) unchanged
    # b.reclone(discard_unpushed=True): b.sync_state() == SyncState(False, None, "ok");
    #   b.snapshot() == a.snapshot(); held = testing._held(b root, git, MARK); assert not held
    #   (control: it was held before); y's id is in no row of b's vectors.sqlite; b.insert works
def test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory(...):   # ruling M5b2b-R13-1
    # a and b synced at one root; b's link pointed at an empty directory E: b.reclone(discard_unpushed=True) raises
    #   StoreError(REMOTE_UNREACHABLE); E holds only "lock"; read_sync(b root) unchanged
    # a's store seeded into a new directory N with sync(seed=True) (U2b-3's rebuild: a new
    #   identity()); b's link pointed at N: b.sync().blocked == "stale"; b.reclone() with no flag
    #   (b's root is N's R, so nothing is unpushed): read_sync(b root).remote == N's identity(),
    #   b.snapshot() == a.snapshot(), b.sync_state() == SyncState(False, None, "ok")
def test_a_reclone_removes_a_scope_the_remote_lacks(...):
    # b's unpushed work made scopes/team/extra: after the reclone its directory is gone
def test_a_killed_reclone_is_whole_at_the_next_open(...):                      # ruling M5b2b-R15-1
    # b.reclone(discard_unpushed=True) under CrashingGit(_Crash) at each local git call of the reclone
    #   (on a fresh blocked pair for the recording and for each kill, b closed and reopened with the
    #   recording Git, or the CrashingGit, as its git=: k counted over the whole list from that
    #   reopen, Global Constraints' shorthand), and once with
    #   hivewise_git.repos.write_sync_record wrapped (monkeypatch) to raise _Crash at its first call
    #   inside the reclone (the commit's record write): a new GitStore on b's directory opens in one
    #   of two states: still blocked with y there (the killed commit did not stand, Global
    #   Constraints, and recover() undid it); or re-cloned without it, SyncState(False, None, "ok"),
    #   which every kill whose commit stood gives (recover() or the commit wrote the journal's
    #   record: base = R, blocked cleared). Both occur across the loop.
    # for each kill whose commit stood, on a fresh pair: before b reopens, a forgets an item
    #   (a rewrite, pushed: the remote prunes the root b's reclone landed); b opens with
    #   SyncState(False, None, "ok"), b.snapshot() == a.snapshot(), and b.reclone() with no flag
    #   raises nothing

def test_a_killed_push_pruned_elsewhere_is_recloned_with_nothing_lost(tmp_path, git, embedder, clock):  # decision 39
    # a, b = _clones(...); an item F (claim MARK) on both and the remote; a reopened with remote_git a
    #   CrashingGit(_Crash, after=True) whose `when` picks P6 (the push's first update-ref run with
    #   repo == <remote>/root, the one that moves its main): a.insert([x]) raises _Crash
    # b.sync() (its standing settles a's push, so b holds x); b.forget(F.id, actor="p1") (a removing
    #   batch, pushed; the remote prunes a's root and a's base)
    # a reopened with plain gits: a.sync_state() == SyncState(True, "stale", "ok")
    # a.reclone() raises StoreError(UNPUSHED); a.reclone(discard_unpushed=True): a.get(x.id, SOLO) is
    #   the item (nothing was lost: x is at the remote); a.get(F.id, SOLO) is None;
    #   held = testing._held(a root, git, MARK); assert not held (control: held before the reclone);
    #   a.sync_state() == SyncState(False, None, "ok")

# core/tests/test_config.py
def test_init_writes_the_remote_as_a_toml_string(tmp_path):
    # load of default_config_toml("git", remote='/srv/a dir/it\'s "here"') gives that remote back;
    # default_config_toml("git") has no remote line

# harvester/tests/test_git_remote_cli.py: run(*args) -> (exit code, stdout, stderr) as
# test_git_store_cli.py; the autouse _empty_home fixture applies; _secret_of from hivewise_git.testing
# a kb directory d's store is d / "kb-store" (default_config_toml("git")'s path), so `_secret_of(one's
#   store)` is _secret_of(tmp_path / "one" / "kb-store"); git = Git(tmp_path / "home") where a test
#   needs a runner of its own
# an autouse fixture of this module runs monkeypatch.delenv("HIVEWISE_KB_SECRET", raising=False)
#   before every test; a test that clones sets the variable itself with monkeypatch.setenv
def test_init_seeds_a_remote_and_a_second_init_clones_it(tmp_path, monkeypatch):
    # mkdir remote; kb init --adapter git --remote <remote> --dir one: exit 0; kb add in one
    # HIVEWISE_KB_SECRET set (monkeypatch.setenv) to _secret_of(one's store);
    #   kb init --adapter git --remote <remote> --dir two: exit 0; kb search in two finds the claim
    # kb add in two; kb search in one finds it
    # relative: monkeypatch.chdir(tmp_path); the variable unset; kb init --adapter git --remote
    #   remote3 --dir three (remote3 made, empty): exit 0; tomllib.loads of three's kb.toml gives
    #   ["store"]["remote"] == str(tmp_path / "remote3"); (tmp_path / "remote3" / "root") exists
def test_a_clone_without_the_secret_names_the_variable(tmp_path, monkeypatch):
    # with the variable unset: exit 1; stderr holds SECRET_NEEDED, "HIVEWISE_KB_SECRET" and
    #   "run kb status in this directory"; two's store directory holds no .git
    # then, as the line says, the variable set to one's secret and kb status --dir two: exit 0,
    #   and kb search in two finds one's claim
    # a third directory, the variable still set, kb init --adapter git --remote <a new empty
    #   directory>: exit 1; stderr holds REMOTE_UNREACHABLE, "unset HIVEWISE_KB_SECRET" and
    #   "run kb status in this directory"; the empty directory holds no root/; then, as the line
    #   says, the variable unset and kb status --dir <third>: exit 0, and the directory's root/ exists
    # a fourth directory, the variable set to "": kb init --adapter git --remote <another empty
    #   directory>: exit 0, and that directory's root/ exists (empty is not set)
    # a fifth directory, the variable set to one's secret and "\n": kb init --adapter git --remote
    #   <one's remote>: exit 0, and kb search there finds one's claim (the newline is stripped)
def test_status_names_the_remote_and_its_state(tmp_path, monkeypatch):
    # text: "text leaves this machine: " holds REMOTE_LEAVES, and "git remote: synced" is a line
    # shown = str(remote) in stdout; assert not shown; control: str(remote) in kb.toml's text
    # --json: REMOTE_LEAVES in data["text_leaves_machine"];
    #   data["git_remote"] == {"unpushed": False, "blocked": None, "last": "ok", "seed_hint": False}
    # with the remote's directory renamed away and one kb add: "git remote: unpushed (unreachable)"
    #   is a line, and "kb store sync --seed" is not in stdout (base is set)
    # a git kb with items and no remote, given [store] remote naming an empty directory: kb status
    #   prints "git remote: unpushed (unreachable); if [store] remote is a new, empty directory, run
    #   kb store sync --seed" and --json gives data["git_remote"]["seed_hint"] is True; then
    #   kb store sync --seed exits 0 and kb status prints "git remote: synced"
    # the directory renamed back and synced, then testing._bare_hook(git, <remote>/root, <its main>)
    #   (Task 5; not testing._hook, which plants under <repo>/.git) in the remote's root repository
    #   (which every standing() walks through tip("")): kb store sync
    #   exits 1 and prints "git remote: damaged"; kb status says the same line, never
    #   "git remote: synced"
    # the plant removed whole (shutil.rmtree(<remote>/root/hooks): an empty hooks/ still fails
    #   BARE_RULES): kb status prints "git remote: synced" (the control); then <remote>/check
    #   replaced by secret_check("1" * 64) and a newline (as a restore elsewhere leaves it): kb status prints "git remote: secret; the remote's KB secret
    #   is not this clone's: clone the remote again into a new directory with its secret"
    # a git store with no remote: no "git remote" line, no "git_remote" key, REMOTE_LEAVES absent
def test_store_sync_and_reclone(tmp_path, monkeypatch):
    # two blocked as Task 10's conflict case, through the CLI's own stores
    # kb store sync --dir two: exit 1, "git remote: diverged (conflict); run kb store reclone"
    # kb store reclone --dir two: exit 1, stderr UNPUSHED
    # kb store reclone --discard-unpushed --dir two: exit 0, both lines; then kb store sync: exit 0,
    #   "git remote: synced"
def test_the_way_out_of_a_blocked_clone_keeps_its_claims(tmp_path, monkeypatch):  # ruling M5b2b-R3-1
    # two blocked as test_store_sync_and_reclone's conflict case, also holding a claim Y added by
    #   kb add in two while it was offline (unpushed)
    # kb export --out A --secret-out S --dir two: exit 0; A and S exist; S's text is two's secret
    #   and a newline (compared as a boolean)
    # kb status --dir two: still "git remote: diverged (conflict); run kb store reclone"
    # kb store reclone --discard-unpushed --dir two: exit 0; two's store holds no item or candidate
    #   whose claim is Y
    # kb import A --dir two: exit 0; two's store holds an unapproved candidate of the [solo]
    #   person whose claim is Y; kb store sync --dir one, and one's store holds it too
    # A and S still exist
def test_a_blocked_clone_whose_solo_person_was_erased_has_its_way_out(tmp_path, monkeypatch):  # ruling M5b2b-R8-1
    # one: kb init --adapter git --remote <remote> --dir one; kb add P in one
    # os.symlink(<remote>, tmp_path / "remote-two"); the variable set to one's secret;
    #   kb init --adapter git --remote <tmp_path / "remote-two"> --dir two (both [solo] person_id "solo")
    # the link removed (two offline); kb forget --person solo --yes --dir two: exit 0
    # kb add Q in one (pushed; Q's author is solo); the link made again
    # kb status --dir two: exit 0; "git remote: diverged (rules); run kb store reclone" is a line;
    #   DIVERGED not in stderr; control: open_solo(two)'s store.is_erased("solo") is True afterwards
    # kb export --out A --secret-out S --dir two: exit 1; BLOCKED_EXPORT in stderr, DIVERGED not;
    #   neither A nor S exists
    # kb store sync --dir two: exit 1; stdout holds the diverged (rules) line, DIVERGED not in stderr
    # kb store reclone --dir two: exit 1, stderr holds UNPUSHED and not DIVERGED
    # kb store reclone --discard-unpushed --dir two: exit 0, both lines; kb status --dir two:
    #   "git remote: synced"; kb search Q --dir two finds Q
def test_store_commands_need_a_git_store_with_a_remote(tmp_path):
    # on a SQLite kb and on a git kb with no remote: each command exits 1 with the fixed line
def test_init_refuses_a_remote_without_the_git_adapter_or_as_a_url(tmp_path):
    # kb init --remote /x: exit 1, "--remote needs --adapter git", no kb.toml
    # kb init --adapter git --remote V, for V in "https://example.invalid/kb.git" and
    #   "git@example.invalid:kb.git", run from a directory holding a directory at
    #   os.path.abspath(V) (made first, so the missing-directory check cannot answer): exit 1,
    #   "[store] remote is a directory, never a URL" in stderr, "--remote must be an existing
    #   directory" not in it, "example.invalid" not in it, no kb.toml and no store directory
    # kb init --adapter git --remote <a missing directory>: exit 1, "--remote must be an existing
    #   directory; make it first", the missing path not in stderr, no kb.toml
```

- [ ] **Step 2: Run → FAIL.**

- [ ] **Step 3: Implement.** `store_cmd.py` holds a `typer.Typer` named `store_app` with the two commands; `cli/__init__.py` adds it as `store`. Each command loads the kb as `_with_solo` does and reaches the `GitStore` through `solo.store` after `isinstance`, importing `hivewise_git.store` inside the command so the `git` extra stays optional. `kb status` reads `sync_state()` the same way.

- [ ] **Step 4: Bite checks:** (a) `reclone` without `drop`: the extra-scope test fails; (b) `reclone` with `rewrite=False`: MARK is still held; (c) `UNPUSHED` not checked: the first reclone succeeds; (d) the path printed by `kb status`: `assert not shown` fails; (e) `open_git_store` passing no `clone_secret`: the two-init test fails; (f) the remote written unescaped into `kb.toml`: the TOML test fails; (g) the status line ignoring `last` when nothing is unpushed: the damaged case reads `synced`; (h) `UNPUSHED` raised when the local root is R: the adoption test's no-flag reclone from N raises it; (i) the raw `--remote` not checked before `abspath`: the URL and scp cases are accepted as the existing directories and write `kb.toml`; (j) the open's `SECRET_NEEDED` line without its `kb status` step: the clone test's stderr assertion fails; (k) `--remote` written as typed: the two-init test's relative case finds `remote3` in `kb.toml`; (l) the variable read without `.strip() or None`: the clone test's empty-variable case exits 1; (m) the missing-directory check made after `kb.toml` is written: the init-refusal test finds `kb.toml`; (n) `_ensure_solo_person` re-creating while blocked: the erased-solo test's `kb status` exits 1 with `DIVERGED`; (o) `graph_for` calling `ensure_person` while blocked: the same `kb status` exits 1 with `DIVERGED`; (p) `kb export` without its admin check: it exits 1 with `DIVERGED` (the `refused_export` row), not `BLOCKED_EXPORT`; (q) `reclone` without its identity check: the adoption test's empty-directory case raises `SECRET_MISMATCH` (E has no check), not `REMOTE_UNREACHABLE`; (r) the seed hint dropped: the status test's no-remote-yet case lacks it; (s) the reclone's record dropped (no `sync_record`, and `write_sync` after the commit): the killed-reclone test's kills at phase "moving" reopen still blocked, `SyncState(True, "conflict", "ok")`.

- [ ] **Step 5: PASS gate.**

- [ ] **Step 6: Commit**

```bash
git add adapters/git/hivewise_git/store.py adapters/git/hivewise_git/__init__.py core/hivewise_core/config.py core/tests/test_config.py harvester/hivewise_harvester/cli harvester/hivewise_harvester/solo.py harvester/hivewise_harvester/team.py harvester/tests/test_git_remote_cli.py adapters/git/tests/test_git_clones.py
git commit -m "feat(cli): kb init --remote, kb store sync and reclone, and the remote in kb status"
```

---

### Task 12: Recovery: a clone killed at any step of a clone, a push, a pull or a rewrite is whole at its next open

**Files:**
- Create: `adapters/git/tests/test_git_sync_recovery.py` (no source file; a failure it finds in one goes to the controller)

**Interfaces:**
- Consumes: `GitStore(..., git=, remote_git=)`, `sync`, `reclone`; `testing.CrashingGit`, `_Crash`, `_clones`, `_offline`, `_held`, `_remote_held`, `_bare_repositories`, `_bare_main_of`, `_repositories`; `RepoSet.read`, `pins`, `tip`.
- Produces: nothing.

Every store here runs the real `durable`.

- [ ] **Step 1: Write the tests.**

```python
# Fixtures git (Git(tmp_path / "home")), embedder (FakeEmbedder(16)), clock (FakeClock()), defined here;
#   MARK = "FORGOTTEN zebrafish claim"; the fixture's stores are testing._clones(<fixture dir>, embedder,
#   clock), `a` the first and `b` the second; a reopen of a store that has no commit yet passes
#   clone_secret=testing._secret_of(a root)
# _calls(operation) -> tuple[list[tuple[str, tuple[str, ...]]], dict[str, Counter[str]]]: the (which
#   runner, args) of every git call the operation makes, and for each runner ("git", "remote_git")
#   the Counter of subcommands it ran before the operation (the reopen's calls: recover()'s and
#   unborn("")'s rev-parse, the synchronise's reads in the remote; empty when the operation is the
#   open itself, as in the clone test), from a run with recording Gits
#   as both git and remote_git of the reopen, on a fresh copy of the fixture. The fixture is built
#   once with every store closed; a fresh copy is
#   shutil.copytree(<fixture dir>, <new dir>, symlinks=True), so each clone's relative link names
#   the copy's own remote, and every store is reopened at its copied path
# _killed(operation, runner, index, after): the same operation on a fresh copy with a CrashingGit(_Crash)
#   as that runner, given as the reopen's git= or remote_git=, firing at the call of that runner
#   that _calls lists at `index` (before it, or after it), counted as the Global Constraints'
#   shorthand says: k = that runner's calls of the same subcommand in the list up to `index`, plus
#   the Counter's count for it (the reopen's calls of the same subcommand included)
# _whole(tmp_path, git) -> None, asserted after every kill, once every clone has been opened again and
#   has run sync():
#     every clone's RepoSet.read() parses, and its pins() == its tips
#     the remote's root pins every scope at that scope's main; no ref but main in any bare repository;
#       no push.json; no journal in any clone; no FETCH_HEAD under any clone or the remote
#     a new clone of the remote opens, and its snapshot() equals the first clone's
# _stood(root, git, before) -> bool, read from the killed clone's directory after the kill and before
#   any reopen: local/journal.json's phase is "moving", or there is no journal and
#   RepoSet(root, git).tip("") != before (the root's tip before the operation). A kill before the
#   batch's journal reached "moving" (a local read of the pre-write standing, the batch's own
#   fast-import or commit-tree, ...) leaves the batch undone by the reopen's recover(); a kill at or
#   after it leaves the batch standing.
# Each test loops over every (runner, index, after) of _calls and asserts that both end states it
# names occur across the loop.

def test_a_clone_killed_at_any_step_is_a_whole_clone_or_none(tmp_path, git, embedder, clock):
    # the operation: opening a second directory on a seeded remote. After the kill, before any reopen:
    #   either a journal is present, or RepoSet.read() is {} (nothing landed) or equals the remote's
    #   whole tree (a whole clone)
    #   (no assertion on the files: a staging clone already holds scopes/<kind>/<n>/.git, and a
    #   moving one matches each repository's working tree in turn)
    # the reopen (with the secret) is the whole clone, or clones again; then _whole

def test_a_push_killed_at_any_step_is_whole_after_the_next_sync(...):
    # the operation: one insert that touches a scope and records/ (its push included). After the
    #   kill, stood = _stood(...); then a second clone's sync() comes first: it holds the batch whole
    #   or not at all, never one of its two files. Then the killed clone reopens, and each clone
    #   syncs: when stood, both clones and the remote hold the batch; when not, neither clone and
    #   not the remote holds it; then _whole. Both values of stood occur across the loop

def test_a_push_that_fails_at_any_step_is_whole_after_the_next_sync(...):      # Review Focus 5
    # the same loop over the remote's calls with GitError in place of _Crash: the insert returns, the
    #   state is unpushed with last "failed" or the push stood; after sync() both clones hold it

def test_a_pull_killed_at_any_step_is_whole(...):
    # the operation: the second clone's sync() after the first's insert

def test_a_rewrite_killed_at_any_step_leaves_the_text_nowhere_in_the_end(...):
    # an item with claim MARK on both clones and the remote (three controls). The operation: the
    #   first clone's forget, its push and the remote's prune included. After the kill, stood =
    #   _stood(...); every clone reopened and synced. When stood: not _held for either clone, not
    #   _remote_held for the remote; then _whole. When not: _held for both clones and _remote_held,
    #   then _whole; the forget repeated on the killed clone and the other synced, and then not
    #   _held for either clone and not _remote_held. Both values of stood occur across the loop

def test_a_pulled_rewrite_killed_at_any_step_leaves_the_text_nowhere(...):
    # the operation: the second clone's sync() after the forget above
```

- [ ] **Step 2: Run.** They pass on the tree Tasks 1 to 11 leave. A case that fails is a defect of an earlier task: report it with its `(runner, index, after)`.

- [ ] **Step 3: Bite checks** (scratchpad copies): (a) `remote.py`'s `settle` undoing a push whose root moved: the push test fails; (b) `repos.py`'s `_unstage` leaving a `made` repository: the clone test fails; (c) `remote.py`'s P8 dropped from `settle`'s roll-forward: the rewrite test fails; (d) `store.py`'s open not calling `recover()` before it synchronises: the pull test fails; (e) `repos.py`'s `recover()` undoing a `moving` journal as it undoes a `staging` one: the push test's stood cases find the batch nowhere.

- [ ] **Step 4: PASS gate.** Report the module's wall time.

- [ ] **Step 5: Commit**

```bash
git add adapters/git/tests/test_git_sync_recovery.py
git commit -m "test(git): a clone, a push, a pull and a rewrite killed at any git call end whole"
```

---

### Task 13: Erasure and scope leaks at the remote

**Files:**
- Create: `adapters/git/tests/test_git_remote_erasure.py`, `adapters/git/tests/test_git_remote_leaks.py` (no source file)

**Interfaces:**
- Consumes: `testing._clones`, `_held`, `_remote_held`, `_secret_of`, `_forms`, `_objects`, `_files`, `_inflated`, `_bare_repositories`, `_repositories`, `_bare_hook(git, repo, old)` (Task 5; `testing._hook` plants under `<repo>/.git` and is never used on a bare repository); `RepoSet.repositories() -> list[Path]`; `RemoteSet(root, git)`, `repositories() -> list[str]`, `directory(repo) -> Path` (Task 5); `seed_everything`; `forget_person` as `test_git_erasure.py` calls it; the pinned homes of `test_git_scope_leaks.py` (copied here: no test module imports another).
- Produces: nothing.

- [ ] **Step 1: Write the tests.**

```python
# Both modules: fixtures git (Git(tmp_path / "home")), embedder (FakeEmbedder(16)), clock (FakeClock()),
#   defined in each; REMOTE = tmp_path / "remote"; MARK = "FORGOTTEN zebrafish claim";
#   a, b = testing._clones(tmp_path, embedder, clock)

# test_git_remote_erasure.py
def test_forget_person_leaves_nothing_of_the_person_at_the_remote_or_in_another_clone(...):
    # a, b clones, seed_everything on a, b synced. The probes test_git_erasure.py's
    #   test_forget_person_leaves_nothing_of_the_person uses (her claims, her keys' public_key,
    #   record_json(<her Person>); not her key's id or person id, which audit rows keep by design),
    #   plus the excerpt of a merged entry she authored: for each text three controls (a, b, the
    #   remote), each a boolean first.
    # forget_person on a: for each text t: not testing._held(a root, git, t) and not
    #   testing._remote_held(REMOTE, git, t)
    # b.sync(): for each text t: not testing._held(b root, git, t); the person's item ids are in no
    #   row of b's index
    # the probe sets are testing._repositories and testing._bare_repositories, asserted equal to the
    #   code's: testing._repositories(root) == RepoSet(root, git).repositories() for a and b (both
    #   lists of Paths), and set(testing._bare_repositories(REMOTE)) ==
    #   {remote.directory(r) for r in remote.repositories()}, remote = RemoteSet(REMOTE, git) (as Task 5's
    #   test_tips_pins_and_files_read_the_remote)

@pytest.mark.parametrize("call", sorted(REMOVERS))
def test_every_removing_call_is_pruned_at_the_remote(call, ...):
    # as test_git_erasure.py's test_every_removing_call_rewrites builds each call (its _case, copied
    #   here, run on a): testing._remote_held(REMOTE, git, marker) before the call (control) and not
    #   after it, `marker` being the text _case returns

def test_a_dead_writers_staging_ref_keeps_no_forgotten_text(...):
    # a's push of an item with claim MARK killed after its fetches: a closed and reopened with
    #   remote_git= a CrashingGit(_Crash) at its first update-ref (P6, which follows every fetch; the
    #   synced reopen runs none), so a.insert([item]) raises _Crash (the text is in the remote's
    #   objects under a staging ref: control, testing._remote_held(REMOTE, git, MARK)); a reopened
    #   with plain gits; a.forget(item); not testing._remote_held(REMOTE, git, MARK)

def test_no_hook_runs_through_a_push_a_rewrite_and_a_pull(..., monkeypatch):   # Review Focus 2
    # the five hooks planted in each of the remote's repositories (testing._bare_hook's script, at
    #   hooks/<name> for each of the five names), and a hooks directory named by
    #   core.hooksPath in each config; hivewise_git.repos.allowed patched to accept them, so only
    #   GIT_OPTIONS stands between git and the hooks
    # a.insert, a.forget, b.sync(), b.insert: no "hook-ran" file exists
    # control: with the patch undone, a.sync().last == "damaged", and still no "hook-ran"

def test_the_kb_secret_is_in_no_object_of_the_remote(...):
    # in_remote = _remote_held(REMOTE, git, _secret_of(a root)); assert not in_remote
    # control: the probe finds a known claim there

# test_git_remote_leaks.py
def test_one_scopes_remote_holds_no_other_scopes_text(...):
    # a clone with seed_everything and the pinned homes; for each scope's bare repository alone, and
    #   the root's: each text of its own home is in its objects (control), and no text of another
    #   home is, in any object or any byte under it. One assertion a home, naming the home and the
    #   repository it leaked into, never the text
    # the repositories are testing._bare_repositories(REMOTE); the objects of one bare repository
    #   `path` are git.run(path, "cat-file", "--batch-all-objects", "--batch", bare=True).stdout,
    #   and its bytes are those of each testing._files(path) and what testing._inflated gives from
    #   them, each searched for every testing._forms(text); testing._objects is for the clone's
    #   repositories only (it reads <repo>/.git and fails on a bare one)

def test_a_clone_of_two_repositories_holds_no_third_scopes_text(...):
    # a directory holding only the remote's root and scopes/team/platform, copied; nothing in it
    #   holds a team:finance or person-scope text; control: the full remote does

def test_a_second_clone_keeps_each_scope_in_its_own_repository(...):
    # b, cloned: test_git_scope_leaks.py's _alone over b's repositories and working trees
```

- [ ] **Step 2: Run.** They pass on the tree Tasks 1 to 11 leave; a failure goes to the controller.

- [ ] **Step 3: Bite checks:** (a) `remote.py`'s P8 without its `gc`: the person test and the removing-call test fail; (b) `git.py`'s `core.hooksPath=/dev/null` dropped from `GIT_OPTIONS`: the hook test finds the marker; (c) `store.py`'s `_load` not dropping index rows: the person test's index assertion fails; (d) `layout.py`'s `Homes` filing a notice in `records/` (M5b-2a's Task 10 bite): the leak test fails. No bite drops P8's ref deletions: in the staging-ref test the reopen's `settle()` undo, and P6's own deletion of `refs/hivewise/staged/<new>`, remove the dead writer's ref first (Task 6's bite (c) bites the undo).

- [ ] **Step 4: PASS gate.**

- [ ] **Step 5: Commit**

```bash
git add adapters/git/tests/test_git_remote_erasure.py adapters/git/tests/test_git_remote_leaks.py
git commit -m "test(git): nothing erased survives at the remote or in another clone, and no scope leaks into another's remote"
```

---

### Task 14: The three contract suites over a store with a remote (M5b's first exit item)

**Files:**
- Create: `adapters/git/tests/test_git_remote_suites.py` (no source file)

**Interfaces:**
- Consumes: `StoreContract`, `ScopeLeakContract`, `ErasureContract` (`hivewise_core.testing`); `testing._contract_store`, `_bare_repositories`, `_bare_main_of`, `_repositories`; `GitStore.sync_state`.
- Produces: `TestGitStoreRemote`, `TestScopeLeaksGitRemote`, `TestErasureGitRemote`.

- [ ] **Step 1: Write the classes.**

```python
# fixtures git, embedder (FakeEmbedder(16)), clock (FakeClock()), defined here
def _pushed(store, tmp_path) -> None:
    # store.sync_state() == SyncState(False, None, "ok"); every bare repository's main under
    #   tmp_path / "remote" equals its local repository's, and there is one for each local one

class TestGitStoreRemote(StoreContract):
    @pytest.fixture
    def store(self, embedder, clock, tmp_path, monkeypatch):
        # for store in _contract_store(tmp_path, embedder, clock, monkeypatch, remote=True):
        #     yield store; _pushed(store, tmp_path)        (before the store closes)
class TestScopeLeaksGitRemote(ScopeLeakContract): ...     # the same fixture
class TestErasureGitRemote(ErasureContract): ...          # the same fixture

def test_the_fixture_fails_a_store_that_does_not_push(tmp_path, embedder, clock, monkeypatch):
    # a store from _contract_store(remote=True) whose remote is then renamed away, one insert:
    #   _pushed raises AssertionError
```

- [ ] **Step 2: Run.** Every case passes. A contract case that fails only with a remote is a defect of Tasks 9 to 11: report it by name.

- [ ] **Step 3: Bite check:** `store.py`'s push after a write dropped: every case with a write fails in the fixture's `_pushed`.

- [ ] **Step 4: PASS gate.** Report the module's wall time and the case counts of the three classes (M5b-2a's were 146, 27 and 19). If the module takes more than 600 s, say so to the controller before committing.

- [ ] **Step 5: Commit**

```bash
git add adapters/git/tests/test_git_remote_suites.py
git commit -m "test(git): the store, scope-leak and erasure contracts on a git store that pushes every batch"
```

---

### Task 15: The round-trip matrix's git rows with a remote (M5b's second exit item)

**Files:**
- Modify: `harvester/tests/test_roundtrip_matrix.py`

**Interfaces:**
- Consumes: the module's `ADAPTERS`, `_opened`, `_git`, `_no_syncs`, `_everything`, `_exported`, `_Source` and the comparison `test_export_then_import_is_lossless` makes; `GitStore(..., remote=, clone_secret=)`; `testing._fast`, `_secret_of`.
- Produces: `REMOTE_PAIRS`, the seven ordered pairs of `ADAPTERS` that name `"git"`.

- [ ] **Step 1: Write the tests.**

```python
REMOTE_PAIRS = [(s, t) for s in ADAPTERS for t in ADAPTERS if "git" in (s, t)]

@pytest.mark.parametrize(("source_name", "target_name"), REMOTE_PAIRS)
def test_export_then_import_is_lossless_with_a_remote(source_name, target_name, tmp_path, monkeypatch):
    # testing._fast(monkeypatch) first (durable a no-op and core.fsync=none in GIT_OPTIONS); every
    #   git store of the pair is opened with a remote of its own under tmp_path from its first open
    #   (the open's seed, case (b) of the binding rule)
    # clock = FakeClock(), made in the test as _source makes its own (the module has no clock fixture)
    # the source is made in the test, not taken from the module-scoped fixtures. One that is not
    #   git as _source makes one: `with _opened(source_name, tmp_path, FakeEmbedder(64), clock) as store:`,
    #   seed = _everything(store, clock), then _exported(store, seed, tmp_path / "archive", clock)
    # a git source: a GitStore with its remote, seeded with _everything, then exported with
    #   _exported(<the second clone>, seed, ...): the export is taken from a second
    #   clone of its remote, not from the store that was seeded
    # a git target: restored into, then closed; the comparison the existing test makes is made
    #   twice. First on a new clone of the target's remote (clone_secret the archive's secret),
    #   without its final block (the ErasedPerson guard and the put_key of the re-created person's
    #   "M" key), which writes and would push. Then on the target reopened, in full.
    # for every git store: sync_state() == SyncState(False, None, "ok") before it closes

def test_a_restore_reaches_a_clone_made_before_it_only_with_the_new_secret(tmp_path):
    # a git target with a remote and an older clone of it; the restore; the older clone's
    #   sync().last == "secret"
```

- [ ] **Step 2: Run.** The seven pairs pass (the Postgres ones skip cleanly without `HIVEWISE_PG_DSN`).

- [ ] **Step 3: Bite check:** `store.py`'s `restore` not pushing: the new clone of the target's remote holds nothing and the comparison fails.

- [ ] **Step 4: PASS gate.** Report the module's wall time against M5b-2a's 86 s.

- [ ] **Step 5: Commit**

```bash
git add harvester/tests/test_roundtrip_matrix.py
git commit -m "test: the round-trip matrix's git rows again with a remote, through a second clone"
```

---

### Task 16: The docs and the record that closes M5b

**Files:**
- Modify: `README.md`, `CONTRIBUTING.md`, `docs/superpowers/followups/2026-11-24-m5b2a-deferred.md` and `2026-11-22-m5b1-deferred.md` (marks only)
- Create: `docs/superpowers/followups/2026-11-25-m5b2b-deferred.md`

**Interfaces:** consumes every phrase and command the tasks above define; produces no code.

- [ ] **Step 1: Measure,** on the build machine, with the real `durable`, and write each figure with its date:
  - the full gate (passed, skipped, seconds), and the wall time of `adapters/git/tests` and of `test_git_remote_suites.py`, `test_git_sync_recovery.py` and the matrix alone;
  - a one-item write on a store with a remote against one without, on small repositories and at 10,000 items (`FakeEmbedder(64)`), and a removing write the same way;
  - an open that pulls nothing, a pull of one batch, and a pull of a rewrite at 10,000 items;
  - a clone of a 10,000-item remote;
  - the four eval gates, offline, with every secret unset (the brief's `env -u` prefix): each exits 0.

- [ ] **Step 2: Write the README's "A remote" part** of "The git store", in place of "Remotes are not built yet". It says, in this order:
  - what `[store] remote` is (a directory that exists; never a URL), `kb init --adapter git --remote`, and what is on disk there;
  - that a second machine or directory clones it with the KB secret in the variable `secret_env` names, got from the first with `kb export --secret-out`, and that the `[solo]` and `[team]` tables and `owners.toml` are copied by hand as for a restore;
  - when it pulls and pushes (the answer to Decisions 4 to 6), and that a read-only `kb serve` is refreshed by a scheduled `kb store sync`;
  - `kb status`'s line and each of its words;
  - what `diverged` means for each of `stale`, `conflict` and `rules`, that the clone is then read-only, and the way out: `kb export`, `kb store reclone --discard-unpushed`, `kb import`, and any forget made again; that the export's own audit row is the one write a blocked clone takes, kept locally, and that `reclone --discard-unpushed` drops it with the other unpushed batches (ruling M5b2b-R3-1); that a blocked clone whose `[solo]` person was erased on it cannot export (`kb export` says so), so it goes straight to `kb store reclone --discard-unpushed` and the forget is made again after it, and that while a clone is blocked `kb status` may count the `[solo]` person as missing (ruling M5b2b-R8-1);
  - what `secret` means (the remote's KB secret was replaced, by a restore on another clone) and its way out: `kb export` of any unpushed work, a new directory cloned with the new secret in the variable, `kb import` of the archive there;
  - erasure: every removing batch rewrites and prunes the remote and every clone that pulls; a clone that never pulls again still holds the text, as a backup does;
  - the limits: one user; a share only where `flock` is honoured between the machines, untested (the answer to Decision 3), and `kb store sync --seed` to rebuild a remote from a clone: the rebuilt remote has a new `id`, so every other clone then reads `git remote: diverged (stale)`; one that was not ahead of the clone that seeded runs `kb store reclone --discard-unpushed`, and one that may hold work of its own takes the way out first (`kb export`, `kb store reclone --discard-unpushed`, `kb import`); harvest a source on one clone (decision 34); an empty directory where the remote was reads as unreachable, and nothing is ever written into it (the binding rule, ruling M5b2b-R13-1): a store with commits that never had a remote, and a store whose first push never landed, are seeded with `kb store sync --seed`, and a directory whose first clone was cut short is bound to that remote, so it is opened again once the remote is there, or cloned again into a fresh directory (or its `local/` removed by hand); a clone whose push was cut short after the remote took it, and whose remote was then rewritten by a forget or another removing batch on another clone before it reopened, reads `git remote: diverged (stale); run kb store reclone`, and `kb store reclone --discard-unpushed` is its way out, which loses nothing, since that push is already at the remote (decision 39); never run git in the remote by hand; the lock waits (30 s) and the fixed lines;
  - the measured costs of Step 1.
  It also rewrites the first sentence of "**One machine, one person.**": the git store serves one person's `kb` and `kb serve`, on one machine or on several clones of one `[store] remote`; `kb server`, `kb worker` and `kb pilot` still need Postgres (U2-2). It also updates the Status line at the top, "Where text leaves this machine" if the README lists the paths, the Erasure surfaces' `git_history` line, and the "Git" paragraph's last sentence, "No git call reaches a remote.", which becomes: no git call reaches a network; the only remote is the `[store] remote` directory.

- [ ] **Step 3: Write CONTRIBUTING's lines:** the new test modules, `testing._fast` and where it may be used (decision 30), that every remote in a test is a directory under `tmp_path`, and the gate's new wall time.

- [ ] **Step 4: Write the record,** `2026-11-25-m5b2b-deferred.md`, in the form of M5b-2a's: what was built, by task; the measurements; the six decisions as the user settled them; each ruling of the plan loop, the pre-flight and the build as `<id>: <decision> — <why> — <cost if wrong>`; decisions 23 to 39; the carries table with each line's state; the deferred Minors by task; and:
  - **M5b's exit items, claimed:** the three contract classes on git with a remote (Task 14, with their counts), and the matrix's seven git pairs with a remote, each through a second clone (Task 15). M5b is closed.
  - **What M5c inherits:** everything M5b-2a's record lists under "What stays M5c's"; M5b-2a's deferred Final-wave lines and Minors that no task here took (Task 2's removed-line case, Task 9's person probes and its tombstone after a reopen, Task 11's `_NOT_POSTGRES` typing and DNS-dependent test); per-clone harvest cursors (decision 34, post-1.0); a remote on a share (Decision 3) and a lease lock if the user wants one; a pull on read (Decision 4); a record-level merge (Decision 1); a hosted remote (U2-4, post-1.0); and the release gates run on the final tree, the scope-leak and erasure suites on git with a remote among them.

- [ ] **Step 5: Mark the older records.** In M5b-2a's record, each open line of "Decided carries" and "What M5b-2b inherits" ends with `(done M5b-2b: Task <n>)` or `(decided M5b-2b: <where>)`. In M5b-1's record, lines 53, 187, 202, 203, 207, 210, 213, 216, 218 to 222, 234, 235, 237 and 238 end with their mark. No other change to either.

- [ ] **Step 6: PASS gate** (docs change no test), then the four eval gates.

- [ ] **Step 7: Commit**

```bash
git add README.md CONTRIBUTING.md docs/superpowers/followups
git commit -m "docs: the git store's remote in the README, and the M5b-2b record that closes M5b"
```

---

## Self-Review

1. **Spec coverage.**
   - "the git adapter keeps one repo per scope": at the remote too (Task 5's layout; Task 13's leak tests).
   - "`kb status` lists every path by which text leaves the machine": Tasks 2 and 11.
   - "Writes are transactional per batch": at the remote, the root's compare-and-swap and the push journal (Task 6); in a clone, the batch journal (Task 7); Task 12 kills each.
   - "The git adapter rebases and retries on non-fast-forward pushes": Task 8 (`diverged`, `Moved`), Task 10 (the rebase, then the push again).
   - "Git history rewrite after a forget invalidates every clone. The adapter detects rewritten history and refuses to push from a stale clone until it re-clones": Task 8 (`stale`, by ancestry at the remote), Task 10 (the refusal), Task 11 (`kb store reclone`); Decision 2 for the clone with nothing unpushed.
   - "Ingest rejects revoked keys ... set to held", ingest steps 1 and 2: Task 10's six rules, as a refusal (decision 26).
   - Erasure across two clones, for the records that name a forgotten item: Task 10's general rule (`forgotten_item`, ruling M5b2b-R4-1), so nothing the other clone posted brings a reference to a forgotten item back.
   - Erasure, "Git store | History rewrite; every clone must re-clone": Task 6 (the prune at the remote), Tasks 8 and 9 (a pull prunes the clone and its index), Task 13.
   - Security: no hook, no user configuration, no network (Tasks 1, 5, 13); the KB secret never at the remote (Tasks 9 and 13).
   - "Fail closed on privacy, fail soft on availability": a blocked clone is read-only; an unreachable remote does not stop a write (Task 9).
   - M5's exit, the parts M5b owns: Tasks 14 and 15. M5c measures the whole exit.
   - Gaps: none found. The spec's remedy for a compromised key (hold, withdraw) is not applied by the rebase, which refuses instead; decision 26 records it.
2. **Step scan.** Tests whose bodies are comments name every assertion. Four steps carry an order no signature fixes: Task 6's push (P0 to P11) and `settle`, Task 7's nine differences, Task 9's ten rules, and Task 10's rebase. Tasks 12 to 15 have no implementation step: they are tests of what Tasks 1 to 11 built, and each has bites in the source modules.
3. **Type consistency.** `Git.run(..., bare, options)` and `Git.fetch(repo, source, refspec, *, bare)` in Tasks 1, 5, 6 and 7. `RepoSet.pins(rev)`, `tip(repo)`, `descends(repo, old, new)` (Task 4) in Tasks 6 to 11; `RemoteSet`'s of the same names (Task 5) in Tasks 6, 8 and 10. `Rules`, `LOCAL_RULES`, `BARE_RULES`, `allowed`, `sync_git_dir`, `clear_leftovers`, `remove_ref_dirs`, `tree_of`, `blobs_of`, `REMOTE_DAMAGED` are `hivewise_git.repos`'s (Task 5). `Push(root, base, tips, check, id)`, `Moved`, `secret_check`, `same_check` (every comparison of a check), `RemoteSet.check`, `identity`, `settle`, `receive(local, push)` (Task 6) in Tasks 8, 9 and 11. `RemoteSet(root, git, *, lock_timeout=None)`, `held()`, `lock_fd()` (Task 5) and `StoreLock(..., follow_parent=)` (Task 5) in Tasks 6 to 9. `Fetched(source, tip)`, `commit(..., onto, drop, sync_record)`, `blob_id`, `SYNC`, `write_sync_record` (Task 7) in Tasks 8, 10 and 11. `SyncFile(base, check, remote, blocked, last)`, `read_sync`, `write_sync`, `Sync.repos`, `Sync.remote`, `Sync.bind/standing/pull/push(check, seed=)`, `Blocked`, `Last`, `Standing` (Task 8) in Tasks 9 to 11. `SyncState(unpushed, blocked, last)`, `GitStore(..., remote, remote_git, clone_secret)`, `sync(seed=)`, `sync_state()` (Task 9) in Tasks 10 to 15; `reclone(discard_unpushed=)` (Task 11) in Task 12. `merge_files(base, ours, theirs)`, `violations(merged, ours, theirs, *, secret)` (Task 10). The testing helpers: `_bare`, `_bare_repositories`, `_bare_main_of`, `_bare_hook`, `_BARE_HAND_LEFT` (Task 5); `_remote_held`, `_fast` (Task 6); `_secret_of`, `_clones`, `_offline`, `_contract_store` (Task 9).
4. **Review Focus.** 1 in Tasks 5, 8 and 9; 2 in Tasks 1, 5 and 13; 3 in Task 9; 4 in Tasks 1, 2 and 11; 5 in Tasks 6 and 12.
5. **Proportion.** The plan carries signatures, rule tables, four ordered procedures and test names. Its length comes from the six decisions, the verified facts and the carries table.

## Revision log

- **2026-11-25, first draft** (Fable 5.2 planner). M5b-2b planned in 16 tasks, no split; six decisions for the user; every M5b-2b carry given a task; `transfer.unpackLimit=0` corrected to `=1` by measurement; `git merge-tree` and a `cloning` journal phase, both sketched in M5b-2a's plan, replaced (decisions 24 and 25).
- Round 1: 22 findings; applied 22, declined 0, rejected 0. The remote gained an identity (`<remote>/id`, `SyncFile.remote`), so a store pointed at another remote is `stale` and never pulls that remote's history over its own; `held()` now opens the lock afresh in each block, through a linked root (`StoreLock(follow_parent=True)`).
- Round 2: 19 findings; applied 19, declined 0, rejected 0. `settle()` now removes a `made` repository at the remote without walking it (as M5b-2a's `_remove_made`), so a push killed before or inside its `init --bare` is undone instead of leaving the remote damaged for ever; `last` becomes `"ok"` once the remote is reached, locked, undamaged and its check matches.
- Round 3: 7 findings; applied 7, declined 0, rejected 0. A blocked clone takes exactly one write, the export's own audit row, committed locally and never pushed (ruling M5b2b-R3-1), so `kb export`, `kb store reclone --discard-unpushed`, `kb import` works end to end and is tested through the CLI.
- Round 4: 3 findings; applied 3, declined 0, rejected 0. Ruling M5b2b-R4-1 adds the general rebase rule `forgotten_item` (decision 26 now has six rules): nothing the other side contributed but an item's own row (a vote, dispute, notice, message, or a new merged entry, link or proposed answer) may name an item whose tombstone this side holds and the other lacks, with per-kind tests, controls for audit rows and needs-review chunks, an end-to-end dispute case and bites (q) to (s).
- Round 5: 4 findings; applied 4, declined 0, rejected 0. A push whose root moved before P6's `update-ref` failed is now rolled forward by `settle()`'s own test instead of undone (which pruned the scope commits the moved root pins); also a pull compacts every repository it fetches into, a dispute's `ruling_id` falls under `forgotten_item`, and the `merged_entry` case cannot trip `tombstone`.
- Round 6: 8 findings; applied 8, declined 0, rejected 0. An open against another remote no longer erases the clone's base: `Sync.current()` reads base and check as None there and writes nothing, so a wrong share mounted once no longer leaves a clone with unpushed work `stale`.
- Round 7: 5 findings; applied 5, declined 0, rejected 0. A rebase that fails with a `StoreError` is now handled as a failed pull (`damaged` or `failed`, raised before a write, never `blocked`), so the next synchronise rebases again, pinned by `test_a_rebase_that_fails_is_tried_again`; the two other-remote tests now expect `last == "secret"` in `local/sync.json`.
- Round 8: 3 findings; applied 3, declined 0, rejected 0. A blocked clone's way out (`kb status`, `kb store sync`, `kb store reclone`, `kb export`) now writes nothing before its own work (ruling M5b2b-R8-1): `_ensure_solo_person`, `graph_for`'s upsert, legacy-pair adoption and dispute rerouting are skipped while `store_blocked`, and `kb export` refuses with `BLOCKED_EXPORT` when no admin `[solo]` person is stored, pinned by a CLI test on a clone whose `[solo]` person was erased.
- Round 9: 2 findings; applied 2, declined 0, rejected 0. The offline-forget rebase test now asserts MARK is gone from the rebasing clone b (step 5's fetch brings it back until the rewrite clean-up), and bite (h) skips that clean-up for an `onto` commit instead of passing `rewrite=False`, which ruling T5-3 overrode.
- Round 10: 3 findings; applied 3, declined 0, rejected 0. `kb init --remote` now checks the raw value with Task 2's rule before `os.path.abspath` (which turns a URL into an accepted path), so its URL and scp cases print the config's fixed phrase; a step-3 refusal of the rebase is `rules`, never a failed rebase, pinned by a vote on an item forgotten offline; the lock test waits on an event, not 0.5 s.
- Round 11: 3 findings; applied 3, declined 0, rejected 0. Task 9 rule 8 now records a failed release at `held()`'s clean exit as `last = "failed"` instead of raising it from a write that stands, and Task 5 maps a flock take's `CANNOT_WRITE` to `REMOTE_UNREACHABLE`.
- Round 12: 4 findings; applied 4, declined 0, rejected 0. The `seed` standing now seeds only a store with no commit, no `clone_secret` and no `local/secret`: a directory whose first clone failed keeps its `local/secret` and, opened again while the share is unmounted, raises `REMOTE_UNREACHABLE` instead of seeding the empty mount point (pinned in `test_a_clone_whose_first_fetch_fails_is_not_damage`, bite q).
- Round 13: 1 findings; applied 1, declined 0, rejected 0. Ruling M5b2b-R13-1 is now one binding rule (Global Constraints, Task 9's rules): a store writes into a remote directory only when its identity (`<remote>/id`, or a pending journal's) equals the store's `local/sync.json` `remote`, or the directory is empty and the store has bound nothing (the open's seed), with `kb store sync --seed` and `kb store reclone` as the operator's explicit rebinds; `Sync.standing()` decides it before `settle()`, `push` and `pull` check it again, a first clone binds before its `settle()` and a seed before its push (`Push.id`), so a clone killed after its refs moved and reopened on an unmounted share reads `unreachable` and writes nothing there (pinned by `test_a_first_clone_cut_short_never_writes_an_empty_directory`, which absorbs round 12's case; bites q and r); a store with commits that never had a remote is now seeded by `kb store sync --seed`.
- Round 14: 3 findings; applied 3, declined 0, rejected 0. Task 8's settled `standing()` table gains `remote.descends("", L, R)` → `behind` after `L == base`, so a pull or first clone killed after its moving journal and reopened after another clone's push pulls instead of reading `diverged` or `stale` (U2b-2).
- Round 15: 1 findings; applied 1, declined 0, rejected 0. Ruling M5b2b-R15-1 makes the sync record part of the commit: `RepoSet.commit(..., sync_record=)` carries the new `local/sync.json` in its journal and the commit, or `recover()` rolling it forward, writes it before the journal goes, for a pull, a first clone, a reclone and a rebase's commit, so a kill after the moving journal followed by another clone's removing batch reads `behind`, never `stale` (Tasks 7 to 11, bites Task 7 i, Task 8 l, Task 9 s, Task 10 x, Task 11 s); round 14's `descends(L, R)` row now covers only a push killed after P6, and that push pruned elsewhere is decision 39's accepted `stale`, recloned with nothing lost.
- Round F1: 5 findings; applied 5, declined 0, rejected 0. `RepoSet.tree_ids` and `RepoSet.texts`, which no task called or tested, are dropped from Task 7 (Task 10 reads its own side through `_files` and `blob_id`, the remote side through Task 5's `RemoteSet`); also the remote durability constraint names P4 as the first writing call, the crash test records batch 2's push, Task 3 defines `_Counting` in its module and Task 15 makes its sources in the test.
- Round F2: 2 findings; applied 2, declined 0, rejected 0. Task 3 opens `_HookedGit.run` in `test_git_two_stores.py` to `**kwargs`, so Task 5's `bare=` calls through the store's own `Git` do not raise `TypeError`; also Task 11's CLI test module unsets `HIVEWISE_KB_SECRET` in an autouse fixture.
- Round F3: 2 findings; applied 2, declined 0, rejected 0. Task 13's leak test now reads one bare repository's objects with `git.run(..., bare=True)` and its bytes through `testing._files` and `_inflated` (not `testing._objects`, which fails on a bare repository); also Task 7's fixture comment defines MARK and DOOMED itself.
- Round F4: 4 findings; applied 4, declined 0, rejected 0. Task 5 gains `testing._bare_hook`, the one hook plant for a bare repository, and Tasks 8, 9, 11 and 13 name it (not `testing._hook`, which plants under `<repo>/.git`); a sweep of every sketch then defined each name that resolved nowhere or to the wrong shape: a new "sketches' shorthand" constraint (a recording Git, a crash at call i, items and `item.core.id`, a store call's default `actor` and reader, `a root`), the constants each new test module repeats (KEY, ITEM, FINANCE_ITEM, OTHER, CHECK2, ID1, ID2, REC, REC2, MARK, HAL, IVY, CLAIM, NEW, ADMIN), Task 8's `_clone` as one `Sync` with public `repos` and `remote`, and Task 9's one-argument `_tips`.
- Round F5: 3 findings; applied 3, declined 0, rejected 0. The shorthand now counts a `CrashingGit`'s `k` from the runner's making (an open's calls included; Task 12's `_calls` returns the pre-operation counts), names the text a bare `_held`/`_remote_held` probes, and defines "the killed commit stood" (a kill in step 9's compaction leaves no journal); Tasks 7, 9, 10, 11 and 13 patched to match, and Task 10's erased-person test puts CAROL first.
- Round F6: 5 findings; applied 5, declined 0, rejected 0. The rebase's rewrite flag is now the primary erasure rule, not a belt: `rewrite = RepoSet.rewrote_since(base) or <a path ours deleted since the base>`, read from the backlog's parentless `rewrite <name>` root commits (decision 35), pinned by `test_rewrote_since_reads_the_backlog` and by `test_an_offline_removal_that_deletes_no_file_is_rebased_as_a_rewrite` over `delete_vote` (another vote left) and `edit_candidate`, the two removers that delete no path, with bites (y) `rewrite=False` and (z).
