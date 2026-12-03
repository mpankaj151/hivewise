# Hivewise M5c Release Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Hivewise deploys on Kubernetes from a Helm chart, its tree and CI are fit to be read by anyone, the carries the earlier parts left for the release are closed or deferred with a cost, M5's exit is measured on the final tree, and the controller asks the user to publish.

**Architecture:** M5c is one plan of 14 tasks, in three kinds of work.
- **Hardening (Tasks 1 to 5).** The Postgres store refuses a server older than 16 and a role that bypasses row security before it writes anything. The small carries of M5a, M5b-1, M5b-2a and M5b-2b land. A clone of a shared git store no longer creates a person on its own.
- **Release hygiene (Tasks 6 to 9).** Licence files and one version in every package. CI with least privilege, actions pinned by commit, and the 2 h test job split into seven parallel shards. A whole-history secret scan. A sweep for private material, with a test that keeps it out.
- **The chart, the docs and the exit (Tasks 10 to 14).** `deploy/helm/hivewise`: one server pod and one worker pod over an external Postgres, every secret from one existing Kubernetes Secret, rendered and linted offline. The public docs. The measured exit table, the release gates, and the request to the user.

Nothing in this plan changes the repository's visibility, pushes a tag, or publishes a package or image. Those are the user's.

**Tech Stack:** Python 3.12 (uv workspace), pydantic 2, psycopg 3 + pgvector, starlette, uvicorn, typer, pytest, ruff, mypy, all as M5b-2b leaves them. **No new runtime dependency.** New dev and CI tools, each pinned and justified in "Decided where the spec is silent":
- PyYAML 6.0.4 in the `dev` group only (Task 6), to parse rendered manifests and workflow files in tests.
- Helm v3.22.1 and v4.3.2, kubeconform v0.8.0 and gitleaks v8.30.1, installed in CI from release archives checked by SHA-256. None is a Python dependency.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Milestones > M5": "Helm chart, erasure reports, docs, repo made public. Exit: the contract suite is green on all three adapters; export then import is lossless between every pair of adapters; the erasure test suite passes."
- "Decisions": D8 (three tiers: solo, Docker Compose, Helm; no hosted service), D22 (Apache-2.0), D23 ("Private, code-only repo until M5, then public").
- "Repo layout" (`deploy/ compose and helm`, `NOTICE`), "Security" with "Erasure", "Error handling", "Evaluation and testing" ("Release gates ... Any miss blocks a release").
- The spec has no deployment section. It says nothing of Kubernetes, probes, replicas, images, ingress or a Postgres version. Every such choice is in "Decided where the spec is silent", with its cost.

**The M5 plan fixes this part's scope:** `docs/superpowers/plans/2026-11-21-hivewise-m5-release.md`, "The split", "M5's exit lands in M5c", "Planned in M5c" and "Later parts > M5c: Release". The M5b-2b record, `docs/superpowers/followups/2026-11-25-m5b2b-deferred.md`, lists what M5c inherits. Every carry is placed in "Decided carries" below.

The plan builds on main at c27d01e (tree of 4b40b62), branch `worktree-m5c-release`. Every name below was read from that tree on 2026-11-30. A deviation found during the build is a fix to this plan, made by the controller.

---

## Decisions for the user

Going public is a one-way door. The controller asks the user each of these before the build starts. Each task that depends on one says so, and says what changes under the other options. Decisions 3 and 11 are DECIDED (the user, 2026-12-02: U5c-3, U5c-11a, U5c-11b); their tables stay as the record of what was weighed, and the tasks are written for the chosen options only.

### Decision 1: the licence

The spec's D22 says Apache-2.0. The root `LICENSE` is the Apache-2.0 text (verified below), every `pyproject.toml` already names `license = "Apache-2.0"`, and `NOTICE` carries the MIT notice for the code adapted from session-browser.

| Option | Cost |
| --- | --- |
| **A. Keep Apache-2.0** (recommended) | None new. Contributions come in under the same licence (Apache-2.0 section 5), which CONTRIBUTING will say. |
| B. A different licence (MIT, AGPL-3.0, other) | Reopens D22. Every `pyproject.toml`, `LICENSE`, `NOTICE` and the chart change, and Task 6 is replanned. After the first public commit a change needs every contributor's consent. |

**Recommendation: A.** It is the approved design, and nothing in the tree argues against it.

### Decision 2: does `docs/superpowers/` ship

`docs/superpowers/` holds the spec (1 file), 14 plans and 14 build records. The code's docstrings cite rulings by id (for example "ruling M5b2b-R8-1"), and those ids are defined in the records. 13 plans and 1 record hold a personal home path (50 occurrences).

| Option | Cost |
| --- | --- |
| **A. Ship all of it, with personal paths rewritten to `~/`** (recommended) | About 2 MB of process text is public: review counts, model names, every ruling and its reasoning. Nothing in it is secret (Tasks 8 and 9 check; Task 8 exempts no file under `docs/` whole, only single findings by fingerprint). The code's ruling citations resolve. |
| B. Ship the spec and the records, drop the plans | The records cite plans by path, and those links then dangle. The code's citations still resolve. Under Decision 3's option A (settled), the removed plans stay public in the history, home paths included: this removes them from the tree only. |
| C. Ship none of it | The spec and every ruling the code cites are gone from the public tree. Under Decision 3's option A (settled), every removed file stays public in the history, home paths included: this removes them from the tree only, and the history already holds them, so no separate archive is needed. The M5c record is written outside the repository. |

**Recommendation: A.** The design history is what makes the code's comments readable, and the sweep removes the one kind of private text found in it. Under B or C, Task 9 deletes the named directories and Task 14 writes its record where the controller says.

### Decision 3: the history — DECIDED: option A (U5c-3)

The user chose option A on 2026-12-02: this repository is made public as it is, with its full history. The table below is the record of what was weighed.

Read from the repository on 2026-11-30: 597 commits. Every commit's author is one personal email address, and 581 of them carry one person's name as author and committer. The home path of Decision 2 is in the history of 14 files whatever Task 9 does to the tree. There are 15 merged pull requests. GitHub's page on visibility says "Actions history and logs will be visible to everyone" and "Anyone can fork your repository" (verified below).

| Option | Cost |
| --- | --- |
| **A. Make this repository public as it is** (chosen) | The author name and email of every earlier commit, the home path in old revisions, this machine's own hostname and computer name wherever old revisions or pull requests hold them (the current tree still holds neither), every pull request and issue with its comments and every earlier revision of each that GitHub keeps in its edit history, and every Actions log become public and cannot be recalled once anyone clones or forks. The user's past commits and pull requests here appear as activity on their public profile ("Your changes will be published as activity"). A commit a force-push left behind inside a pull request stays reachable by its id and cannot be scanned from a clone. The repository's URL, and 15 of its 25 merge messages ("Merge pull request #N from <owner>/<branch>"), show the GitHub handle. |
| B. Rewrite this repository's history first (`git filter-repo`), then make it public | Every commit id changes, so every id the records cite dangles. The rewrite B plans changes home paths only. With `--mailmap <a file outside the repository>` it also rewrites every author, committer and tagger to Decision 11's identity (the user says whether); without it, every earlier commit keeps the private email. GitHub's page says a rewrite alone leaves the old commits reachable through pull requests and cached views. Only GitHub Support removes those, and "GitHub Support won't remove non-sensitive data" and helps only where "the risk can't be mitigated" by rotating credentials: an email address or a home path is not a credential, so Support may decline. Support acts only once every reference other than pull requests is clean and no fork references the data. The request must name the repository, "The number of affected pull requests" and "The First Changed Commit(s)" that `git-filter-repo` prints during the rewrite. Dereferencing "does not remove sensitive data quoted in retained bodies or comments". If Support declines or does not confirm, the user changes to C, or accepts that the old commits stay reachable through pull requests. Actions logs are not rewritten. Every commit-form entry of `.gitleaksignore-history` dangles after the rewrite, so Task 8's triage is run again. The repository's URL and the merge messages show the handle, as under A. |
| C. Publish a clean snapshot as a new public repository; this one stays private (the planner's recommendation, not chosen) | The public history starts at one commit. Blame and bisect across the build stay private. Pull request numbers and commit ids in the records name things only the private repository holds. The snapshot commit would carry Decision 11's public identity and no other. The new repository's URL shows the owner's handle unless an organisation owns it. |

**What option A means for the tasks.** The user's own name, handle and email addresses, and the home paths, workspace names and this machine's own hostname and computer name in this repository's history and pull requests, are public by this decision, so they are not private material there. The tree at release still holds no home path and no personal address beyond the exact entries of `release/public-by-design.txt` (Task 9's hygiene test), and neither of this machine's names (Task 9's tool, with Task 14's tree list). Still blocking, anywhere in the history (every patch, path, commit and tag message, identity and merge), the pull requests and their comments, the Actions logs or the tree: a credential (a gitleaks finding that is not synthetic: it cannot be scrubbed from a history published as it is, so it stops Task 14 until the user revokes or rotates it, and then gets one revoked entry, decision 53), another person's personal data, an internal hostname of another host (corporate or private infrastructure), and anything else on Task 14's private list. The history is checked as strictly as the tree (ruling M5c-R11-1): the history scan applies no path block and no global ignore entry, only commit-form entries for single findings (decision 53); and besides the private list, `release/private_check.py` looks in the history for the generic shapes that need no list (an address off the example domains, an internal hostname with an `.internal`, `.corp` or `.lan` label, and a home directory), subtracting exactly the user's own addresses and home login (Task 14's public list) and this machine's names (the tree list). A hit in the history stops Task 14 until the user either accepts it publicly, as one exact entry of `release/public-history.txt` naming its one list entry or match, or revisits this decision; a hit in a pull request's or an issue's text, in an edit history GitHub keeps, or in an Actions log is accepted in the controller's ledger, or removed on GitHub by a deletion (or, for a body or title its owner cannot delete, by GitHub Support), never by an edit, since GitHub shows every edit's earlier text to anyone who can read the repository (ruling M5c-R12-1). gitleaks reads only the added lines of patches, so Task 14 Step 5 also runs it over every commit and tag message, every pull request's text and every Actions log. Task 14 Step 5 fetches every ref GitHub holds and runs Task 8's scans and Task 9's `release/private_check.py` over all of them. Task 14 Step 8 runs that tool over every commit made since Step 4's push (its patch, its message, its author and committer) before any of them is pushed, and each of those commits is made under Decision 11's public identity. Task 14's request to the user restates what option A makes public, as a last confirmation.

### Decision 4: how a member joins a shared git store

A git remote is one user's store, cloned to that user's machines (M5b-2b decision 37; the README's limit "**One user.**"). Sharing a store between people is `kb server` on Postgres, and no option here changes that. Today a second machine of that user that opens a clone before its `[solo]` table is copied writes a new admin person `solo` into the store (M5b-2b ruling T16-1). That is a second identity of the same user. The README gives a safe order and a clean-up that needs an erasure.

| Option | Cost |
| --- | --- |
| **A. A clone never creates a person on its own. `kb store join` does it on purpose** (recommended) | One more command. On a clone whose `[solo]` person is not in the store, every command but `kb init`, `kb status`, `kb export --plain`, `kb store sync`, `kb store reclone` and `kb store join` refuses with one fixed line until `[solo]` is copied or `kb store join` is run. `kb store join` writes the `[solo]` person on purpose; none of the other five writes to the store there. `kb export` of an archive refuses with the rest: it needs an admin of the store, and its refusal would write an audit row. `kb store join` is for a user who deliberately keeps a separate `[solo]` identity on that machine. A stray `solo` an older build already wrote stays until the documented clean-up. |
| B. As A, without `kb store join` | A user cannot keep a separate `[solo]` identity on a second machine of a git store in 1.0. Only copying `[solo]` works. |
| C. Keep today's behaviour, documented | Every second machine that skips the documented order leaves a stray admin and, after its first signing command, a stray key in every clone, removable only by `kb forget --person`. |

**Recommendation: A.** It closes the gap by one rule in one place, and keeps an explicit way to add a person. Task 5 builds A. Under B, Task 5 drops the command. Under C, Task 5 is dropped and the limit goes into `docs/limits.md`.

### Decision 5: the gate's wall time

CI is one `uv run pytest` job: 7133 s of pytest at 4b40b62, against 1036 s at d3357fe. The parts were last timed apart at caba290, each run alone (the M5b-2b record's line "Wall time of the git suites, each alone"): `test_git_sync_recovery.py` 3057 s, `test_git_remote_suites.py` 1298 s, the rest of `adapters/git/tests` 2893 s, and the round-trip matrix 521 s. Inside caba290's combined gate (8398 s, on a loaded host) the two largest tests of `test_git_sync_recovery.py` took 1248 s and 1150 s. Nothing outside `adapters/git/tests` was timed apart, and no shard has run on a GitHub runner.

| Option | Wall time in CI | Cost |
| --- | --- | --- |
| **A. Split the CI job into seven parallel shards** (recommended) | About 25 min if the slowest shard is the one test of about 1250 s, plus set-up; Task 7 Step 4 times all seven shards and Task 14 Step 4 reads them on a GitHub runner | No test is dropped and no dependency is added. Seven jobs start seven Postgres containers and seven `uv sync`s (about 1 min each). The shard table lives in `ci.yml`, and a test fails if a shard leaves a test out. The local gate is still one 2 h run. Two shards are one test function each and cannot be split further in M5c. |
| B. pytest-xdist (`-n auto`) | Unmeasured; perhaps 30 to 40 min on a 4-core runner | A new dev dependency (pytest-xdist 3.8.0 and execnet). Tests that change cluster-wide Postgres state would race: `test_a_hivewise_app_that_bypasses_row_security_is_refused` alters the shared role `hivewise_app` while it runs, so every Postgres test in another worker would be refused in that window. The lock tests wait on real 30 s timeouts. Each needs an audit and a serial group. Speeds up local runs too. |
| C. A `slow` marker, run nightly and not on pull requests | About 15 min on a pull request | The kill loops, which prove a crash at any git call loses nothing and erases everything, stop gating a merge. A regression lands on main and is found the next night. |
| D. Fewer kill points | In proportion | The recovery tests would no longer cover "at any git call", the coverage the M5b-2b plan mandated. Each kill point removed is one crash state no test visits. |

**Recommendation: A.** It is the only option that loses no coverage and adds nothing. Task 7 builds it and Task 14 records the measured before and after. Under B, C or D, Task 7 is replanned.

### Decision 6: does the chart bundle Postgres

| Option | Cost |
| --- | --- |
| **A. No. The chart needs an external PostgreSQL 16 or later with pgvector** (recommended) | The operator provides the database and one Secret holding its DSN. |
| B. An optional subchart, off by default | A chart dependency to pin and update; a second set of values, a volume and a password this project then owns in every bug report. No test here could run it (no cluster in tests). |
| C. A bundled Postgres on by default | As B, and a default install then keeps a team's only copy of its knowledge in a StatefulSet nobody backed up. |

**Recommendation: A.** A team's store deserves a database someone operates on purpose, and the chart stays small enough to test offline.

### Decision 7: the version and the tag

Every package is `0.1.0` today. The records call what follows the release "post-1.0", and user decision U2-3 promises "every 1.x reads every 1.x archive". The live M4 pilot has not run; it follows M5c.

| Option | Cost |
| --- | --- |
| **A. `1.0.0rc1` in every package, chart `1.0.0-rc.1`, tag `v1.0.0-rc.1`; `1.0.0` after the pilot** (recommended) | One more version bump later. The 1.x archive promise begins at 1.0.0, so a pilot finding may still change the layout. |
| B. `1.0.0` now | The archive and layout promises bind before any team has used a release. |
| C. `0.9.0` | Says nothing of how close 1.0 is, and "post-1.0" in the records reads oddly beside it. |

**Recommendation: A.** The tag is the user's to push; Task 6 only writes the version into the manifests.

### Decision 8: the chart's ingress and its rate limit

The Ingress API has no rate-limit field. Each controller has its own annotations. The ingress-nginx project retired after March 2026 (verified below), so its annotations cannot be the chart's default.

| Option | Cost |
| --- | --- |
| **A. An optional Ingress that refuses to render without `ingress.rateLimitAnnotations`, the operator's own controller's annotations** (recommended) | The chart cannot check that the annotations really limit anything. The deploy guide says what must be limited (`/slack/*`) and why. |
| B. No Ingress in the chart; the docs describe one | The operator writes the whole object, and nothing reminds them of the limit. |
| C. A Gateway API `HTTPRoute` | Rate limiting there is also implementation-specific, and it needs Gateway CRDs in the cluster. |

**Recommendation: A.**

### Decision 9: where vulnerabilities are reported

| Option | Cost |
| --- | --- |
| **A. GitHub's private vulnerability reporting** (recommended) | The user must enable it in the public repository's settings; Task 14's request lists it. No address is published. |
| B. An email address the user names | A personal or project address is published in `SECURITY.md`. Three things change: the line of `SECURITY.md` that holds it gets an entry in `release/public-by-design.txt` (Task 9), with its reason; `PUBLIC_BY_DESIGN_PATHS` in `core/tests/test_repo_hygiene.py` gains `"SECURITY.md"`; and Task 13's security-policy test reads that line from the entry, so the address is written only in `SECURITY.md` and its entry, never in a test. |

**Recommendation: A.** Under B the user gives the address, and Task 13 writes it and makes those three changes.

### Decision 10: at most one server, or recovery on its own

The server must run as one process: the Slack app's duplicate filter is in memory (decision 40). A Deployment, even with `Recreate`, guarantees that only across `helm upgrade` (the Deployment page's note, in "Verified"). Should the chart guarantee at most one server, or recover on its own when a node is lost?

| Option | Cost |
| --- | --- |
| **A. Both Deployments use `Recreate`** (recommended; decision 41) | They recover on their own when a node is lost. While a node is unreachable but still running (a network partition, or a stopped kubelet), two servers run at once for as long as that lasts; a drain, an API eviction or a deleted pod overlaps two for the delete's grace period (30 s unless the delete passes `--grace-period`). A Slack mention can then be answered twice, and an event can be handled twice. No data is lost. |
| B. A one-replica StatefulSet for the server | There is never more than one server. A pod on an unreachable node is not deleted on its own (the force-delete page, in "Verified"), so the server stays down until one of three things happens: the Node object is deleted (by the cloud's node controller once the provider reports the instance deleted, or by an operator), the node comes back, or an operator, having confirmed the node is gone, force-deletes the pod. A `helm upgrade` whose server never becomes Ready (a bad `kb.toml`, a missing Secret key, Task 1's Postgres refusal, the startup probe's 300 s running out) stalls the rollout: reverting the values is not enough, and after the fixing upgrade the operator must also delete `hivewise-server-0` (the StatefulSet page's "Forced rollback", in "Verified"). The worker stays a Deployment with `Recreate`: its session advisory lock already makes its own overlap harmless. |

**Recommendation: A.** A lost node heals without an operator on any cluster, a failed upgrade is undone by the next `helm upgrade`, and the cost is a reply given twice during a partition, never lost data. The tasks are written for A. Under B:
- Task 10: `server-deployment.yaml` becomes `server-statefulset.yaml`, a `StatefulSet` `hivewise-server` with `replicas: 1`, `serviceName: hivewise-server-headless` and `updateStrategy: {type: RollingUpdate}`, the rest of its pod template unchanged. A new `server-service-headless.yaml` renders the headless Service the StatefulSet page requires ("StatefulSets currently require a Headless Service"): `hivewise-server-headless`, `clusterIP: None`, the server's selector and port 8787. `_server` reads `one(docs, "StatefulSet", "hivewise-server")`, and the kinds assertion becomes `["ConfigMap", "Service", "Service", "ServiceAccount", "StatefulSet"]`. `test_each_deployment_is_one_replica_recreated` becomes `test_the_server_is_one_replica_statefulset`, pinning the kind, `replicas: 1`, `serviceName` and the `updateStrategy`, and that `spec.selector.matchLabels.items() <= spec.template.metadata.labels.items()`; `test_the_service_reaches_the_server_port` also asserts that `one(docs, "Service", "hivewise-server-headless")` has `clusterIP: None`, a `selector` equal to `_server(docs)["spec"]["selector"]["matchLabels"]` and the ports `[{"name": "http", "port": 8787, "targetPort": "http", "protocol": "TCP"}]`; Task 10 renders no worker, so the worker's half moves to Task 11. Task 10's Files block, Step 4's template bullet, the File Structure row and Step 7's `git add` name `templates/server-statefulset.yaml` and `templates/server-service-headless.yaml` in place of `templates/server-deployment.yaml`.
- Task 11: its full-rendering list names `("StatefulSet", "hivewise-server")` in place of `("Deployment", "hivewise-server")` and adds `("Service", "hivewise-server-headless")`; `test_the_defaults_render_no_worker_and_no_ingress` expects `["ConfigMap", "NetworkPolicy", "Service", "Service", "ServiceAccount", "StatefulSet"]`; a new `test_the_worker_is_one_replica_recreated` asserts that the CI values render exactly one Deployment, `hivewise-worker`, with `replicas: 1` and `strategy: {type: Recreate}`; its tests that read the server through `one(docs, "Deployment", …)` read the StatefulSet; kubeconform covers both unchanged.
- Task 12's `docs/limits.md`: the Kubernetes and Slack bullets drop the server's overlap and say instead that a server on an unreachable node stays down until the Node object is deleted, the node returns, or an operator, having confirmed the node is gone, force-deletes its pod; and that an upgrade whose server never becomes Ready stalls until, after the fixing upgrade, `hivewise-server-0` is deleted.
- Task 13's deploy guide: Step 3 item 9 (Upgrading) gains `kubectl delete pod hivewise-server-0 -n <namespace>` under "Only when an upgrade's server pod never becomes Ready, and after the fixing `helm upgrade`"; Step 3 item 10 gains the lost-node paragraph, `kubectl delete node <name>` as the first way out, then `kubectl delete pod hivewise-server-0 -n <namespace> --grace-period=0 --force`, each under "Only when the node is confirmed gone". Each follows the Docs rule.
- Decision 40's cost reads "no availability during a node failure until the Node object is deleted, the node returns, or an operator force-deletes the server's pod". Decision 41 then covers the worker only, and Review Focus 1 expects no overlap and names `test_the_server_is_one_replica_statefulset`.

### Decision 11: the public identity — DECIDED: option B, keeping the URL (U5c-11a, U5c-11b)

The user chose option B on 2026-12-02: the release commits and the tag carry the real name and personal email, written in this plan only as `PUBLIC_NAME` and `PUBLIC_EMAIL`. `NOTICE` line 10's URL is kept. The table below is the record of what was weighed.

The name and email that every commit Task 14 makes and Task 14 Step 9's annotated tag carry. No tracked file holds them, and this choice changes no character of `NOTICE`. This plan writes them as `PUBLIC_NAME` and `PUBLIC_EMAIL`; the controller fills both in from the user's answer at build time and never writes them into a tracked file. Every commit made before Task 14 (the 597 at c27d01e, plus M5c's Tasks 1 to 13 and the controller's commits) carries the user's own identity as author, and as committer except the 16 commits GitHub made at c27d01e (its 15 "Merge pull request" merges and the root "Initial commit"), whose committer is GitHub's no-reply sender.

| Option | What becomes public, and what it costs |
| --- | --- |
| A. The GitHub handle, with GitHub's no-reply address `<id>+<handle>@users.noreply.github.com` (the planner's recommendation, not chosen; the form for an account made after 2017-07-18, read from the account's email settings) | The handle and the account's numeric id, both already visible on the account. Commits are attributed to the account. No mailbox is published. The user turns on "Keep my email addresses private" so that a commit made on GitHub's web pages carries the same address. |
| **B. The real name, with a personal email** (chosen) | The real name and a working address, in every commit made under it, harvestable and never recallable once cloned. |
| C. A project identity, such as "Hivewise maintainers", with a no-reply address on a domain the user controls or under `.invalid` | No person's name in the release commits. The commits are attributed to no GitHub account and add nothing to the user's contribution graph. The handle stays public in the repository's URL and its merge messages. |

**The tree's one account reference: the URL is kept (U5c-11b).** `NOTICE` line 10 names session-browser with its repository URL, whose path is the GitHub handle. The MIT licence requires only that "The above copyright notice and this permission notice shall be included" (`NOTICE` line 34): those are line 25, "Copyright (c) 2026 session-browser contributors", and the permission text from line 27, and neither names a person. Line 10's URL is kept by the user's choice, not by the licence. Line 10 stays in `NOTICE` and Task 6's two copies, each gets its entry in `release/public-by-design.txt` with the reason "the source of the code adapted from session-browser, kept by the user's choice (Decision 11)", and the handle is in the public tree. It is also public in the repository's own URL and in 15 merge messages (Decision 3), so it is never on Task 14's private list.

Every commit and the tag are made with `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` set to these values in that one command's environment. Those variables outrank every `user.*`, `author.*` and `committer.*` setting, and the committer pair is the tagger of `git tag -a` (Verified). Task 9's tool then checks each of them against these values. Every commit before Task 14 carries the user's own identity as author, and as committer except the commits GitHub made (the 15 pull-request merges and the root commit), whose committer is GitHub's no-reply sender; all are published by Decision 3's option A. Each commit's and the tag's time carries the machine's UTC offset, as every earlier commit already does.

---

## Global Constraints

### Verified, 2026-11-30 to 2026-12-03

Each was read from the primary page or the tree on the date it gives.

- verified 2026-11-30, from the tree at c27d01e: every signature, path and constant in the Interfaces blocks. `PgStore.__init__` runs `open_connection`, `apply_migrations`, `grant_app_role`, `ensure_meta`, `set_role` in that order. `set_role` holds the only bypass check. `grant_app_role` branches on `server_version_num >= 160000`. `/healthz` reads one row and is behind no host check (only `/mcp` has one, `transport_security`). The model clients' timeouts are 60 s (embed) and 120 s (completion). Every `pyproject.toml` names `license = "Apache-2.0"`, and no member package holds a `LICENSE`. `uv.lock` holds no YAML parser and no pytest-xdist. `.github/workflows/ci.yml` has no `permissions` key and pins actions by tag. `helm`, `kubeconform` and `gitleaks` are not installed on the build machine; `docker` is.
- verified 2026-11-30, `apache.org/licenses/LICENSE-2.0.txt`: the root `LICENSE` equals it byte for byte but for the page's leading blank line (SHA-256 of the page `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`; of the root file `c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4`).
- verified 2026-11-30, `packaging.python.org/en/latest/specifications/pyproject-toml/`: `license` is "a valid SPDX license expression"; `license-files` is an array of glob patterns "relative to the directory containing `pyproject.toml`", and build tools "MUST include all files matched by a listed pattern in all distribution archives". Both are from PEP 639.
- verified 2026-11-30, `helm.sh/docs/topics/charts/` (the page says it is not yet updated for Helm 4): `Chart.yaml` requires `apiVersion`, `name` and `version`; "The `apiVersion` field should be `v2` for Helm charts that require at least Helm 3"; `type` is `application` or `library`; for `appVersion`, "Wrapping the version in quotes is highly recommended"; `kubeVersion` is a SemVer range; "As of v3.3.2, additional fields are not allowed". `values.schema.json` is checked by `helm install`, `helm upgrade`, `helm lint` and `helm template`, and "the schema is applied to the final `.Values` object".
- verified 2026-11-30, `helm.sh/docs/helm/helm_template/`: "Render chart templates locally and display the output"; "Any values that would normally be looked up or retrieved in-cluster will be faked locally"; the form is `helm template [NAME] [CHART] [flags]`; `--kube-version`, `--show-only`, `-f` and `--set` exist.
- verified 2026-11-30, `helm.sh/docs/helm/helm_lint/`: it "runs a series of tests to verify that the chart is well-formed", emits `[ERROR]` for what "will cause the chart to fail installation", and `--strict` means "fail on lint warnings".
- verified 2026-11-30, `github.com/helm/helm/releases`: the latest releases are v4.3.2 (13 Nov) and v3.22.1 (15 Oct). SHA-256 of `helm-v4.3.2-linux-amd64.tar.gz`: `d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983`; of `helm-v3.22.1-linux-amd64.tar.gz`: `896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea`; of `helm-v4.3.2-darwin-arm64.tar.gz`: `6f3421de3a8cc2ac578c8cfb33b8edde290dde2871bc1bab12e24f2e5caeaa90`; of `helm-v4.3.2-darwin-amd64.tar.gz`: `9e0068e9ae18c441d27388190ee7f53ae65eba44bfe910b40bdac44c4b51fa71`. Archives are at `https://get.helm.sh/<name>`.
- verified 2026-11-30, `kubernetes.io/docs/concepts/configuration/liveness-readiness-startup-probes/`: "If a container fails its liveness probe more times than the configured tolerance, the kubelet restarts that container"; a failed readiness probe makes the EndpointSlice controller remove "the Pod's IP address from the EndpointSlices of all Services that match the Pod"; "If a startup probe is configured, Kubernetes does not execute liveness or readiness probes until the startup probe succeeds"; "Incorrect implementation of liveness probes can lead to cascading failures"; "The default for `periodSeconds` is 10s".
- verified 2026-11-30, `kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/`: for an HTTP probe, "Any code greater than or equal to 200 and less than 400 indicates success"; a startup probe gives the application `failureThreshold * periodSeconds` to start.
- verified 2026-11-30, `kubernetes.io/docs/tasks/configure-pod-container/security-context/`: `readOnlyRootFilesystem` ("Mounts the container's root filesystem as read-only") and `allowPrivilegeEscalation` are set in a container's `securityContext`; "To add or drop Linux capabilities for a Container, include the `capabilities` field in the `securityContext` section of the Container manifest"; `seccompProfile` goes in "the `securityContext` section of your Pod or Container manifest", with `type: RuntimeDefault`; `runAsUser`, `runAsGroup` and `fsGroup` are shown at pod level.
- verified 2026-11-30, `kubernetes.io/docs/concepts/services-networking/network-policies/`: `apiVersion: networking.k8s.io/v1`, `kind: NetworkPolicy`; "An empty `podSelector` selects all pods in the namespace"; "A pod is isolated for ingress if there is any NetworkPolicy that both selects the pod and has "Ingress" in its `policyTypes`", and then "the only allowed connections into the pod are those from the pod's node and those allowed by the `ingress` list"; "Creating a NetworkPolicy resource without a controller that implements it will have no effect".
- verified 2026-11-30, `kubernetes.github.io/ingress-nginx/`: the project's retirement notice: "Best-effort maintenance will continue until March 2026", then no further releases, bug fixes or security updates.
- verified 2026-11-30, `docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax`: `permissions` is a top-level or job key; "If you specify the access for any of these permissions, all of those that are not specified are set to `none`"; `concurrency` takes `group` and `cancel-in-progress`; "A matrix will generate a maximum of 256 jobs per workflow run"; `fail-fast` "defaults to `true`"; `jobs.<job_id>.services` hosts "service containers for a job"; `timeout-minutes` defaults to 360; jobs "run in parallel by default" and `needs` orders them. Under "Exit codes and error action preference": "By default, fail-fast behavior is enforced using `set -e` for both `sh` and `bash`. When `shell: bash` is specified, `-o pipefail` is also applied", so a `run` step with a pipe and no `shell: bash` passes when only the pipe's left side fails.
- verified 2026-11-30, `docs.github.com/.../setting-repository-visibility`: on making a private repository public, "The code will be visible to everyone who can visit GitHub.com", "Anyone can fork your repository", "All push rulesets will be disabled", "Your changes will be published as activity", "Actions history and logs will be visible to everyone", "Stars and watchers for this repository will be erased", and private forks are detached. The page does not mention issues, pull requests or releases.
- verified 2026-11-30 and re-read 2026-12-01 (the record of Decision 3's option B, not chosen), `docs.github.com/.../removing-sensitive-data-from-a-repository`: it recommends `git-filter-repo`; "If you only rewrite your history and force push it, the commits with sensitive data may still be accessible elsewhere", in clones, forks, "cached views on GitHub" and "pull requests that reference them"; "GitHub Support won't remove non-sensitive data, and will only assist in the removal of sensitive data in cases where we determine that the risk can't be mitigated" by rotating affected credentials; Support acts "If you have successfully cleaned up all references other than PRs, and no forks have references to the sensitive data"; the request names "The owner and repository name in question", "The number of affected pull requests" (`grep -c '^refs/pull/.*/head$' .git/filter-repo/changed-refs`) and "The First Changed Commit(s) reported by `git-filter-repo` (Look for `NOTE: First Changed Commit(s)` in its output.)"; "Dereferencing does not remove sensitive data quoted in retained bodies or comments".
- verified 2026-12-01 (the record of Decision 3's option B, not chosen), `newren/git-filter-repo`'s `Documentation/git-filter-repo.txt`: `--mailmap <file>` uses that mailmap "when rewriting author, committer, and tagger names and emails".
- verified 2026-12-01, git 2.54.0 in a scratch repository: `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` in a command's environment override `author.*`, `committer.*` and `user.*` (given with `-c`) and `EMAIL`; `git tag -a` takes its tagger from the committer pair; `git commit --no-gpg-sign` and `git tag --no-sign` exist. Without those variables, `-c user.name=…` loses to a configured `author.name` or `committer.name`.
- verified 2026-12-01, from the tree at c27d01e: `NOTICE` line 10 is the only tracked line that holds the GitHub handle (in session-browser's URL); line 25 is "Copyright (c) 2026 session-browser contributors", the MIT permission text starts at line 27, and line 34 reads "The above copyright notice and this permission notice shall be included in all". 15 of the 25 merge commits' messages read "Merge pull request #N from <owner>/<branch>". The Dockerfile copies `core`, `adapters`, `connectors`, `harvester`, `evals` and `server` only. The root `conftest.py` is what puts the repository root on `sys.path` for pytest (prepend import mode): with it, a test under `core/tests/` imports a root-level `release/` module; without it, collection fails (checked in a scratch tree with the venv's pytest).
- verified 2026-11-30, `docs.github.com/en/account-and-profile/reference/email-addresses-reference` (for Decision 11): the no-reply address is `<ID>+<USERNAME>@users.noreply.github.com` for an account created after July 18, 2017, and `<USERNAME>@users.noreply.github.com` for an older one that kept its address private before then; the setting is "Keep my email addresses private".
- verified 2026-11-30, `github.com/gitleaks/gitleaks` (README) and its releases page: the `git` command scans through `git log -p` and takes `--log-opts`; `detect` and `protect` are deprecated since v8.19.0; flags `--config`, `--redact`, `--report-format`, `--report-path`, `--exit-code` (default 1), `--no-banner`; the config's `[extend] useDefault = true`; "In v8.25.0 `[allowlist]` was replaced with `[[allowlists]]`", with `description`, `paths`, `regexes`, `commits`, `stopwords`, `condition`, `targetRules`; MIT licence; "-i, --gitleaks-ignore-path string   path to .gitleaksignore file or folder containing one (default ".")"; "Each leak, or finding, has a Fingerprint that uniquely identifies a secret", and "Add this fingerprint to the `.gitleaksignore` file to ignore that specific secret" (the README calls the feature experimental). From `detect/detect.go`: the ignore file's blank lines and lines starting with `#` are skipped; an entry is `commit:file:rule-id:line` or the global `file:rule-id:line`; a git finding is ignored when either form matches (lines 712 to 728). From `cmd/root.go` at v8.30.1 (lines 300 to 321): the ignore file is loaded from `--gitleaks-ignore-path` when that path is a file, then from `<that path>/.gitleaksignore`, and then from `<source>/.gitleaksignore` whatever the flag says, where `source` is the positional path (`.` when none is given, `cmd/git.go` lines 34 to 38); a directory that holds no `.gitleaksignore` loads nothing. `--exit-code` (line 76) defaults to 1. gitleaks writes no report of which ignore entries matched: a skipped finding is only logged at debug level (`detect/detect.go` lines 719 to 733). A finding's `StartLine` is `fragment.StartLine + loc.startLine` (line 492): the line's place in the hunk of the commit that added it, not its place in the tree today. From `sources/git.go` (line 75): the command run is `git log -p -U0` plus the `--log-opts`, with no `-m`, `-c` or `--cc`, so git prints no patch for a merge commit and a line that exists only in a merge's resolution is never scanned. The latest release is v8.30.1. SHA-256 of `gitleaks_8.30.1_linux_x64.tar.gz`: `551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb`; of `gitleaks_8.30.1_darwin_arm64.tar.gz`: `b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5`; of `gitleaks_8.30.1_darwin_x64.tar.gz`: `dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709`.
- verified 2026-12-02, gitleaks v8.30.1's source at the tag (for the history scan, ruling M5c-R11-1). `cmd/root.go` `initConfig` (lines 132 to 193): the config is `--config` when given, else the file `GITLEAKS_CONFIG` names, else the text of `GITLEAKS_CONFIG_TOML`, else `<source>/.gitleaks.toml` when that file exists, else the built-in default config (`config/gitleaks.toml`, the rules `[extend] useDefault = true` extends, with gitleaks' own `[allowlist]` at its line 22 and no allowlist of this repository). Lines 300 to 321: the ignore entries come from `--gitleaks-ignore-path` when it names a file of any name (`fileExists`, lines 502 to 515, is true for any non-directory), from `<that path>/.gitleaksignore` when it is a directory, and from `<source>/.gitleaksignore`; nothing else is read. So `gitleaks git` run with no `--config`, with `GITLEAKS_CONFIG` and `GITLEAKS_CONFIG_TOML` unset, on a bare mirror clone (which has no working tree, so no `<source>/.gitleaks.toml` and no `<source>/.gitleaksignore`), and with `--gitleaks-ignore-path` naming one file, applies the default rules, no path block of `.gitleaks.toml`, and exactly that file's entries. `detect/detect.go` line 510: a finding whose line holds `gitleaks:allow` is skipped unless `--ignore-gitleaks-allow` (`cmd/root.go` line 85) is given; no tracked line and no commit at c27d01e holds that text (`git grep`, `git log --all -S`). `sources/git.go`: `git -C <source> log -p -U0 <the --log-opts>` (line 75), which runs in a bare repository as in a worktree; each finding's text is `textFragment.Raw(gitdiff.OpAdd)` (line 402), the added lines of a patch only, and the commit message is kept only as the finding's `Message` field (line 350), so `gitleaks git` never scans a commit or tag message. `cmd/directory.go` (`gitleaks dir [path]`) loads its config and ignore files from `path` as `git` does (lines 34 and 44); `cmd/stdin.go` exists and reads `./.gitleaks.toml` and `./.gitleaksignore`.
- verified 2026-12-03, gitleaks v8.30.1's `sources/git.go` (`NewGitLogCmdContext`, lines 71 to 94): with `--log-opts` given, the command is `git -C <source> log -p -U0` followed by the option's text split on spaces; without it, `git -C <source> log -p -U0 --full-history --all --diff-filter=tuxdb`. So `--log-opts="HEAD"` reads exactly the commits HEAD reaches, every parent of each merge followed. git 2.54.0 in a scratch repository: `git clone --mirror` of a repository whose HEAD is detached gives a mirror whose `HEAD` file holds that commit's id, and `git log HEAD` there lists that commit's ancestors and no other branch's commits. actions/checkout at the pinned v4 commit (`src/ref-helper.ts`, `getCheckoutInfo`) checks a `pull_request` run out detached at `refs/remotes/pull/<n>/merge`, the pull request's merge commit, and a `push` run on the pushed branch; `getRefSpecForAllHistory` fetches every branch and tag with `fetch-depth: 0`, so the checkout, and its mirror, holds every branch of the repository.
- verified 2026-12-03, GitHub's docs, for ruling M5c-R12-1. `docs.github.com/en/communities/moderating-comments-and-conversations/tracking-changes-in-a-comment`: "Anyone with read access to a repository can view a comment's edit history"; comment authors and anyone with write access "can delete sensitive information from a comment's edit history" (Options, then "Delete revision from history"), after which "the person who made the edit and when they made the edit is still visible in the comment history"; "A 100-edit maximum applies to issues, issue comments, pull requests, pull request review comments, and commit comments", and the original content and the latest 99 edits are always kept. `.../managing-disruptive-comments`: "Anyone with write access to a repository can delete comments on issues, discussions, pull requests, and commits"; "Deleting a comment creates a timeline event that is visible to anyone with read access to the repository"; "The initial comment (or body) of an issue or pull request can't be deleted"; the page says nothing of what remains of a deleted comment's earlier revisions. `docs.github.com/en/rest/using-the-rest-api/issue-event-types`: a `renamed` event ("The issue or pull request title was changed") carries `rename[from]`, "The previous name", on issues and pull requests. GitHub's GraphQL schema (`docs.github.com/public/fpt/schema.docs.graphql`): the `Comment` interface has `userContentEdits`, "A list of edits to this content", and `Issue`, `PullRequest`, `IssueComment`, `PullRequestReview` and `PullRequestReviewComment` implement it; a `UserContentEdit` has `id`, `editedAt`, `deletedAt` and `diff: String`, "A summary of the changes for this edit". `gh run view --help` (gh on the build machine): `-a, --attempt uint   The attempt number of the workflow run`, beside `--log`.
- verified 2026-12-03, GitHub's docs, for ruling M5c-R12-2. `.../about-merge-methods-on-github`: a merge commit merges "using the --no-ff option"; "Rebase and merge" "Always updates the committer information and creates new commit SHAs"; with "Squash and merge" "the pull request's commits are squashed into a single commit"; one method is enforced "by only enabling the desired method for your repository". `.../configuring-commit-merging-for-pull-requests`: under "Pull Requests" in the repository's settings, "Allow merge commits"; "If a protected branch rule requires a linear commit history, you must allow squash merging, rebase merging, or both."
- verified 2026-11-30, `pgvector/pgvector`'s `vector.control` at the tag v0.8.1 and on master (whose `default_version` is 0.8.7, the version CI and Compose run): `comment`, `default_version`, `module_pathname`, `relocatable = true`, and no `trusted = true`. PostgreSQL lets a role that is not a superuser create only a trusted extension, so the DSN's non-superuser login cannot run the first `CREATE EXTENSION vector` in a database; the store's `CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public` (`connection.py:92`) succeeds for it only once the extension exists.
- verified 2026-11-30, `github.com/yannh/kubeconform` (README) and its releases page: it validates manifests against JSON schemas with no cluster; by default it downloads schemas from GitHub; `-strict`, `-summary`, `-kubernetes-version`, `-schema-location`; Apache-2.0; the latest release is v0.8.0. From the release's `CHECKSUMS` file, SHA-256 of `kubeconform-linux-amd64.tar.gz`: `9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883`; of `kubeconform-darwin-arm64.tar.gz`: `f84f4dfbebf4a6b0b230385fa065a39ea35e02608c2b50d025dcf64775a69d67`. Its schema repository, `yannh/kubernetes-json-schema`, holds `v1.25.0-standalone-strict` and `v1.36.0-standalone-strict`.
- verified 2026-11-30, `kubernetes.io/docs/concepts/workloads/controllers/deployment/` ("Recreate Deployment"): "All existing Pods are killed before new ones are created when `.spec.strategy.type==Recreate`." Its note: "This will only guarantee Pod termination previous to creation for upgrades. … If you manually delete a Pod, the lifecycle is controlled by the ReplicaSet and the replacement will be created immediately (even if the old Pod is still in a Terminating state). If you need an "at most" guarantee for your Pods, you should consider using a StatefulSet."
- verified 2026-11-30, `kubernetes.io/docs/tasks/run-application/force-delete-stateful-set-pod/` (for Decision 10's option B): "A Pod is not deleted automatically when a node is unreachable." Such a pod leaves the API server only when "The Node object is deleted (either by you, or by the Node Controller)", when "The kubelet on the unresponsive Node starts responding", or by "Force deletion of the Pod by the user"; "The recommended best practice is to use the first or second approach." Force deletion "has the potential to violate the at most one semantics inherent to StatefulSet"; the command is `kubectl delete pods <pod> --grace-period=0 --force`. From `kubernetes.io/docs/concepts/architecture/cloud-controller/`: "If the node has been deleted from the cloud, the controller deletes the Node object from your Kubernetes cluster."
- verified 2026-11-30, `kubernetes.io/docs/concepts/workloads/controllers/statefulset/` (for Decision 10's option B): "StatefulSets currently require a Headless Service to be responsible for the network identity of the Pods. You are responsible for creating this Service." Its "Forced rollback": with the default `OrderedReady` policy, a template "that never becomes Running and Ready" makes the StatefulSet "stop the rollout and wait"; "it's not enough to revert the Pod template to a good configuration" (kubernetes/kubernetes#67250); "After reverting the template, you must also delete any Pods that StatefulSet had already attempted to run with the bad configuration."
- verified 2026-11-30, `kubernetes.io/docs/tasks/configmap-secret/managing-secret-using-kubectl/`: the page writes each value's file with `echo -n`, because "The `-n` flag ensures that the generated files do not have an extra newline", and with `--from-file` a trailing newline is stored as part of the value.
- verified 2026-11-30, `git ls-remote`: `actions/checkout`'s tag `v4` is commit `11d5960a326750d5838078e36cf38b85af677262`. `astral-sh/setup-uv`'s `v5` is an annotated tag object (`e58605a9b6da7c637471fab8847a5e5a6b8df081`) that peels (`refs/tags/v5^{}`) to commit `d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86`.
- verified 2026-11-30, Helm's `go.mod` at v3.22.1 and at v4.3.2: both validate values with `santhosh-tekuri/jsonschema/v6` v6.0.3. That library's `kind.Pattern` error reads `'<the value>' does not match pattern '<the pattern>'`, and its `format` error also prints the value. Its `minLength`, `type` and `additionalProperties` errors print no value. So a schema `pattern` or `format` on a value that might be a pasted credential prints it in `helm template`, `helm lint` and `helm install` output.
- verified 2026-11-30, `actions/runner-images` (`images/ubuntu/Ubuntu2404-Readme.md`): the `ubuntu-latest` image ships a Helm of its own (3.22.1 today), which an image update changes with no change to this repository.
- verified 2026-11-30, `pypi.org/pypi/PyYAML/json`: 6.0.4, `requires_python >=3.10`, no dependencies, MIT. `pypi.org/pypi/pytest-xdist/json`: 3.8.0, requires `execnet>=2.1`, MIT (for Decision 5's option B only).

**Could not be verified. Each is decided fail closed, and the named task pins it by a test or by reading the page:**
- The default and minimum of each probe field (`timeoutSeconds`, `failureThreshold`, `successThreshold`): the reference page was too long to read to that section. The chart sets every probe field it relies on explicitly, so no default matters (Task 10).
- `helm lint`'s exit status on `[ERROR]`, and whether `kubeVersion: ">=1.25.0-0"` accepts a vendor suffix such as `v1.30.2-gke.1`. Task 10's tests pin the first on the Helm versions CI runs. The second is stated in the deploy guide as untested.
- What gitleaks finds in this history. Running it here was not possible. Task 8's first step is the triage run.
- What the 15 pull requests and the Actions logs hold. Task 14's controller step reads and reports them (Decision 3).
- Whether the image runs with a read-only root file system. No cluster is available. Task 11 sets the same restrictions on the Compose services, so the existing `compose-e2e` CI job proves it on the real image.

### Security

- Secrets, tokens, keys, session values and link codes never appear in logs, exceptions, output, responses, audit rows, exports, erasure reports, git commits, refs, **chart values defaults, rendered ConfigMaps** or test assertions.
- In the chart a credential comes only from an existing Kubernetes Secret, through `secretKeyRef`. The chart creates no Secret. No value named like a credential has a default other than a Secret key's name.
- Leak checks are boolean-first, each with a positive control. A test helper that takes a secret starts with `__tracebackhide__ = True`.
- pytest runs with `--tb=short`, and that stays (`pyproject.toml`'s `addopts`).
- Fixtures are synthetic. Errors name types or fixed words only. `HIVEWISE_TEST=1` enables nothing new. Tests never read real `~` paths.
- **A test about private material never prints what it found.** Its failure names a file path and a line number, never the matched text: CI logs are public after the release.
- **No test opens a socket or reaches a network.** Chart tests render offline. The secret scan reads the local history. Downloading a pinned tool happens in a CI step or by the implementer's hand, never in a test.

### Docs

- Every command, flag, chart value and file path a public doc states is one the code has. Tasks 12 and 13 name what each doc states, and Task 13's `test_docs_pins.py` pins them.
- **No unconditional destructive command.** A code block holding `kb forget`, `--discard-unpushed`, `kb import --restore`, `helm uninstall`, `kubectl delete`, `down -v`, `DROP ` or `rm -r` is directly preceded by a sentence that begins "Only " or holds " only when " or " only if ". An inline code span that is a runnable destructive command (it holds `--yes`, `--discard-unpushed`, `import --restore`, `helm uninstall`, `kubectl delete`, `down -v`, `rm -r` or `DROP `) sits in a paragraph or list item that holds such a sentence. Task 13 pins both. This is M5b-2b's T16 lesson.
- The public docs follow the user's writing rules: plain statements, no hedging, limits stated as limits.

### Environment, tests and commits

- **Postgres in tests:** every Postgres test calls `hivewise_postgres.testing.require_dsn()`, which skips cleanly without `HIVEWISE_PG_DSN`. CI runs `pgvector/pgvector:0.8.7-pg17`.
- **Run steps.** Every run step begins with `export UV_PROJECT_ENVIRONMENT=~/.cache/hivewise-m5b2-venv` and runs each tool through `uv run --project .`. "Run → FAIL" and "Run → PASS" mean `uv run --project . pytest -p no:cacheprovider <the task's test files>`. Task 9 rewrites this path in the copy of this plan that enters the repository. The path written here is the controller's own, for the merged tree. In a lane, `UV_PROJECT_ENVIRONMENT` in a task's run steps reads as "the lane's environment": each lane worktree uses the environment its dispatch names, one per worktree, never another worktree's, since the workspace members are editable installs that point at one worktree's source and a `uv run` from a second worktree re-points them (M4c-2 ruling C2; M5a's "Environment"). Only Task 6 changes `uv.lock` or a manifest, alone in Wave A0. The controller merges it. From then on it cuts each lane's worktree from the merged tree of every wave before that lane's (Wave A0's merge, the tasks the lane runs after, and the controller's wave-gate commits of `.gitleaksignore`, `.gitleaksignore-history`, `.gitleaks.toml` and `ADDRESS_FIXTURES` among them), and creates that lane's environment with `uv sync --locked` in that worktree.
- **Any command that prints environment or rendered config** starts with `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SMTP_PASSWORD -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SESSION_SECRET -u ANTHROPIC_API_KEY -u HIVEWISE_KB_SECRET`.
- **The baseline** at 4b40b62 (the tree of c27d01e) is 5044 passed and 4 skipped, with pytest at 7133 s; mypy, ruff check, ruff format --check and `uv lock --check` clean.
- **The task gate.** Each task ends with its own test files, the modules its Files block lists as pinned, then:

  ```
  export UV_PROJECT_ENVIRONMENT=~/.cache/hivewise-m5b2-venv && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check . && uv lock --check
  ```

  A task that names a wider set in its last step runs that set too.
- **The full gate** is the task gate's four checks after `uv run --project . pytest -p no:cacheprovider` with `HIVEWISE_PG_DSN` set. The controller runs the full gate on the merged tree after Wave B, after Wave E, and in Task 14. From Wave B on, every gate below also runs `uv run --project . mypy release/private_check.py`: plain `mypy` reads only `[tool.mypy] packages`, which does not name it, and CI's `lint` job does not type-check it. After Waves A0, A, C and D the controller runs `uv run --project . pytest -p no:cacheprovider --ignore=adapters/git/tests` (about 15 min) and the four checks. This follows M5b-2b's ruling WC-1; the cost is that a failure across lanes shows at the wave's gate, not in the lane. After Waves C, D and E the controller also runs Task 8's history scan, snapshot scan and unused-entry check on the merged tree, as Task 8's Step 6 runs them (the unused-entry check with the snapshot's working-tree `.gitleaksignore` removed, and with its control): Tasks 10 to 13 add, move and edit files the scans read (Task 12 moves the README whole). A synthetic finding gets its entries as Task 8's Step 4 writes them (each history finding, a fixture's included, its commit-form entry in `.gitleaksignore-history`; each snapshot finding its global entry in `.gitleaksignore`, or its fixture's path block), a moved snapshot finding's global entry replaced in the same commit and never left beside the new one, in a controller commit of `.gitleaksignore`, `.gitleaksignore-history` or `.gitleaks.toml` on the merged tree. Anything else stops the wave.
- **Every test must be able to fail.** Each task has a bite-check step. The implementer copies the named file into the session scratchpad, applies the named mutation there, runs the named test against the copy with the scratchpad first on `PYTHONPATH`, sees it fail, and confirms `git status --short` shows only the task's own files. The worktree is never edited for a bite check. A bite on `release/private_check.py` uses an overlay of the repository's layout instead (Task 9 Step 4): the root `conftest.py` puts the worktree's root ahead of `PYTHONPATH`, so a copy on `PYTHONPATH` alone would never be imported.
- **Wall time.** Each task reports the wall time of every test module it adds. A new module over 60 s is reported to the controller before the commit.
- **Test module basenames stay unique** across the workspace. There is no `tests/__init__.py`. The new modules are `core/tests/test_packaging.py`, `core/tests/test_repo_hygiene.py`, `core/tests/test_private_check.py`, `server/tests/test_ci_workflow.py`, `server/tests/test_gitleaks_config.py`, `server/tests/test_helm_chart.py`, `server/tests/test_healthz_probe.py` and `harvester/tests/test_docs_pins.py`.
- **Strict mypy refuses implicit re-exports.** Import each name from the module that defines it. Test modules are not type-checked (`[tool.mypy] packages`), so a test may import `yaml` without stubs. No package module imports `yaml`.
- **Commits:** one commit per task, one `git` command per Bash call, with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push; the controller pushes the branch.

### Lanes

Tasks that share a file never run side by side. Each wave's tasks have disjoint files. Each lane runs in its own worktree, and every commit's `git add` names exactly the paths of its task's Files block, never a directory, so no commit takes another lane's files.

| Wave | Tasks | Files each owns |
| --- | --- | --- |
| A0 | 6 | alone, merged and synced before Wave A starts ("Run steps"): every `pyproject.toml`, `uv.lock`, each package's `LICENSE` and `NOTICE`, `core/tests/test_packaging.py`. |
| A | 1, 3, 4 | **1:** `adapters/postgres/hivewise_postgres/connection.py`, `PgStore.__init__` in `adapters/postgres/hivewise_postgres/store.py`, `adapters/postgres/tests/test_pg_connection.py`, `test_pg_roles.py`. **3:** `harvester/hivewise_harvester/cli/export_cmd.py`, `harvester/tests/test_export_cli.py`, `evals/tests/test_corpus.py`, `server/hivewise_server/context.py`, `server/tests/test_server_app.py`. **4:** everything under `adapters/git/` but `adapters/git/LICENSE` and `adapters/git/pyproject.toml` (Task 6's), `core/hivewise_core/config.py`, `core/tests/test_config.py`, and line 1480's test in `harvester/tests/test_cli.py`. |
| B | 2, 5, 7, 9 | **2** (after 1 and 4): `core/hivewise_core/store.py`, `memory_store.py`, `models.py`, `core/hivewise_core/portable/layout.py`, `core/hivewise_core/testing/contract.py`, `core/tests/test_models.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `put_person` in the Postgres `store.py`, `server/hivewise_server/routes/push.py`, `server/hivewise_server/routes/keys.py`, `server/tests/test_server_push.py`, `server/tests/test_server_enrol.py`, `harvester/hivewise_harvester/cli/team_cmd.py`, `harvester/tests/test_cli.py`, `connectors/hivewise_connectors/sessions/transcript.py`, `connectors/tests/test_claude.py`, and the one test `test_a_write_the_load_would_refuse_is_refused` in `adapters/git/tests/test_git_store.py`. **5** (after 3 and 4): `harvester/hivewise_harvester/team.py`, `cli/_common.py`, `cli/store_cmd.py`, `cli/__init__.py`, the `kb export --plain` call of `_with_solo` in `cli/export_cmd.py`, `harvester/tests/test_git_remote_cli.py`. **7** (after 6): `.github/workflows/ci.yml`, `server/tests/test_ci_workflow.py`. **9:** `docs/superpowers/**`, `docs/pilot/**`, `docs/hivewise-in-plain-words.html`, `.gitignore`, `core/tests/test_repo_hygiene.py`, `release/public-by-design.txt`, `release/public-history.txt`, `release/private_check.py`, `core/tests/test_private_check.py`. |
| C | 8, 10 | **8** (after 7 and 9): `.gitleaks.toml`, `.gitleaksignore`, `.gitleaksignore-history`, `.github/workflows/secrets.yml`, `server/tests/test_gitleaks_config.py`; a credential's removal from the tree is a controller commit on the merged tree, never in this lane (Task 8 Step 2). **10** (after 6 and 7): `deploy/helm/**`, `server/tests/test_helm_chart.py`, `server/tests/test_healthz_probe.py`. |
| D | 11 | (after 10) `deploy/helm/**`, `.github/workflows/chart.yml`, `deploy/compose/docker-compose.yml`, `server/tests/test_compose_files.py`, `server/tests/test_helm_chart.py`, `server/tests/test_ci_workflow.py`. |
| E | 12, then 13 | **12:** `README.md`, `docs/reference.md`, `docs/upgrading-from-pre-releases.md`, `docs/install.md`, `docs/limits.md`, `deploy/compose/docker-compose.yml`, `server/hivewise_server/worker.py`, `docs/pilot/m4-pilot-runbook.md`. **13:** `docs/deploy-kubernetes.md`, `SECURITY.md`, `CONTRIBUTING.md`, `harvester/tests/test_docs_pins.py`, fixes to `docs/reference.md` and `docs/upgrading-from-pre-releases.md`, and, under Decision 9's option B only, `release/public-by-design.txt` and `core/tests/test_repo_hygiene.py`. |
| F | 14 | alone: the M5c record and the older records' carry marks; `.gitleaksignore`, `.gitleaksignore-history` and `.gitleaks.toml` wherever Step 5's or Step 8's scans report a synthetic finding, and `.gitleaksignore-history` for a revoked credential (decision 53); `release/public-history.txt` for a history hit the user accepts or a `merge-line` the controller has read (Step 5); the one file a `BASE`-tree removal changes (Step 8 item 2), by a reviewed controller commit; `.github/workflows/ci.yml` only if Step 4 rebalances. |

The shared files, named once: `README.md` and `CONTRIBUTING.md` are edited only in Wave E. `.github/workflows/ci.yml` by Task 7, then by the controller in Task 14 Step 4. `.gitleaks.toml`, `.gitleaksignore` and `.gitleaksignore-history` by Task 8, then by the controller at a wave gate ("The full gate") and in Task 14. `release/public-history.txt` by Task 9 (comment line only), then by the controller in Task 14 Step 5. `release/private_check.py` by Task 9 only; after it, its `ADDRESS_FIXTURES` only by the controller, in one commit at a wave gate, when Task 10, 11, 12 or 13 reports a synthetic address or internal host by path and line, and once at the Wave B gate for this plan's tracked copy (Task 9 Step 6) (Tasks 10 to 13 report such a line and never edit the file; Task 14 edits it never). Every `pyproject.toml` and `uv.lock`, and each package's `LICENSE` and `NOTICE` (`adapters/git/`'s and `adapters/postgres/`'s among them), only by Task 6. The Postgres `store.py` by Task 1, then Task 2. `cli/export_cmd.py` by Task 3, then Task 5. `harvester/tests/test_cli.py` by Task 4, then Task 2. Everything under `adapters/git/` by Task 4, then one test of `adapters/git/tests/test_git_store.py` by Task 2. `core/hivewise_core/config.py` by Task 4 only. `server/tests/test_helm_chart.py` by Task 10, then Task 11. `server/tests/test_ci_workflow.py` by Task 7, then Task 11. `deploy/compose/docker-compose.yml` by Task 11, then Task 12. `docs/pilot/m4-pilot-runbook.md` by Task 9, then Task 12. `release/public-by-design.txt` and `PUBLIC_BY_DESIGN_PATHS` in `core/tests/test_repo_hygiene.py` by Task 9, then by Task 13 only under Decision 9's option B, and by the controller in one commit at the Wave E gate when Task 12 or 13 reports a line that must name an account or the repository's URL (Task 9's Interfaces). The root `NOTICE` by no task (Decision 11 keeps its URL).

### Decided where the spec is silent

Numbered on from M5b-2b's thirty-nine. Each is the decision, why, and its cost if wrong.

40. **The chart runs exactly one server pod and one worker pod, and no value changes that.** `replicas: 1` is a literal in both templates, and the values schema refuses unknown keys. Why: the store's acting block is store-wide, the Slack app's duplicate filter is in memory, and the worker holds a session advisory lock (M4b T14-1, M4c-2 record). Cost: no horizontal scaling, and no availability during a node failure until the pod is rescheduled.
41. **Both Deployments use the `Recreate` strategy, as Decision 10's option A has it; the choice is the user's (Decision 10).** A rolling update would run two server processes at once, which the duplicate filter cannot survive. `Recreate` ends the old pod before it starts the new one for an upgrade only (the Deployment page's note, in "Verified"). Otherwise the ReplicaSet starts the replacement at once. When the kubelet carries out the termination (a drain, an API eviction, a deleted pod), two server processes overlap for up to the delete's grace period: the pod's `terminationGracePeriodSeconds` (30 s), unless the delete or drain passes its own `--grace-period`. When a node is unreachable, cut off or with its kubelet stopped, but its containers still run, its pods are evicted after the default 300 s toleration, the kubelet there never learns of it, and the old server keeps running, and can still reach Slack and Postgres, until the node rejoins: that overlap has no bound. Cost: every upgrade and every config change is a short outage. One server at a time holds across `helm upgrade` only; a mention answered during an overlap may be answered twice. The worker's advisory lock makes its own overlap harmless.
42. **The server's three probes all call `/healthz`. Liveness tolerates 600 s of failure, readiness 300 s.** Liveness: `periodSeconds: 30`, `failureThreshold: 20`, `timeoutSeconds: 10`. Readiness: `periodSeconds: 10`, `failureThreshold: 30`, `timeoutSeconds: 5`. Startup: `periodSeconds: 5`, `failureThreshold: 60`, `timeoutSeconds: 3`. Why: the Slack app's jobs and `/v1/answer` run on the event loop, and one job chains calls. Its model calls are screen (120 s), embed (60 s) and answer (120 s), 300 s in all (`models.py`), and a Slack job may also wait out `MAX_WAITS * MAX_WAIT_SECONDS` = 150 s of rate limits (`hivewise_core.slack`). That is 450 s before Slack's own calls, at 10 s each, so the 600 s liveness window leaves room for 15 of them. A liveness restart mid-job loses the in-memory duplicate filter, so it is the window that must outlast a job. A failed readiness only takes the pod out of the Service, so readiness keeps 300 s. Cost: a hung server is restarted only after 10 min, and a server that lost its database stays in the Service for 5 min. A job that runs past 600 s restarts the server, and a mention it was answering may then be answered twice. While Postgres is down for longer than 10 min, liveness restarts the pod, which then fails to start until Postgres returns.
43. **The worker has no probe.** It serves no port, and with a read-only root file system it has nowhere to write a heartbeat. Cost: a worker whose tick hangs is not restarted; its log stops, and `kb status` shows the queues growing.
44. **No image is published, so `image.repository` has no default.** The operator builds `deploy/compose/Dockerfile` and pushes it to their own registry. Why: publishing to a registry is out of scope. Cost: one build step before the first install.
45. **The chart sets the default variable names** (`HIVEWISE_PG_DSN`, `HIVEWISE_SESSION_SECRET`, and so on), each from one key of `existingSecret`. Cost: a `kb.toml` that renames a `*_env` variable does not work with the chart.
46. **`kb.toml` and `owners.toml` are a ConfigMap, mounted read-only at `/config`.** They hold no secret by design. The chart refuses a `config.kbToml` that holds a password: a URL with one in its userinfo, or a `password=` setting. The pod template carries a checksum of the ConfigMap, so a config change restarts the pods. The server's args set `--host 0.0.0.0 --port 8787`, so its listen address never comes from `kb.toml`. Cost: `[fallback] dir` and every meetings folder must be absolute paths on volumes the operator mounts through `worker.extraVolumes`; a relative `[fallback] dir` would point into the read-only `/config`.
47. **A NetworkPolicy is rendered by default, for ingress only.** The server accepts its port from `networkPolicy.serverFrom` (any source when the list is empty); the worker accepts nothing. Egress is not restricted, because the model, Slack, SMTP, OIDC and Postgres endpoints are the operator's. Cost: no egress isolation; and in a cluster whose network plugin does not enforce policies the object has no effect, which the guide says.
48. **`kubeVersion` is `>=1.25.0-0`.** Every API the chart uses is stable well before it. Cost: untested on any real cluster of any version.
49. **Chart tests run the `helm` binary, and skip unless it is on `PATH` and is one of the two pinned versions** (`helm version --short` starts with `v3.22.1` or `v4.3.2`). The `chart` workflow installs each pinned Helm and fails if any chart test was skipped. Why: no test may download a tool, and the `ubuntu-latest` image ships a Helm of its own that an image update changes, which must not be able to fail the required `gate` through the `rest` shard. Cost: on a machine without a pinned Helm, and in the `rest` shard whenever the runner's Helm is another version, the chart tests do not run; the implementers of Tasks 10 and 11 install the pinned Helm by hand.
50. **PyYAML joins the `dev` group.** `test_compose_files.py` reads Compose files as text because "the lock holds no YAML parser". That works for hand-written files with one fact on a line. A rendered chart nests the same key under each container and probe, where a line match cannot tell which one it read. Cost: one more dev dependency, never installed in the image (`uv sync --no-dev`).
51. **The CI test job is seven shards, written as pytest arguments in `ci.yml`.** Every shard but the explicit ones is a catch-all that names what it leaves out with `--ignore` or `--deselect`, so a new test file lands in a catch-all without anyone editing the table. Cost: Decision 5's.
52. **Actions are pinned by commit SHA,** with the tag in a comment. A tag can be moved; a public repository's CI is a supply-chain target. Cost: updates are by hand.
53. **Synthetic findings are exempted one by one, by fingerprint, each entry under a comment line giving its reason, in one of two committed files: `.gitleaksignore-history` for the history scan and `.gitleaksignore` for the snapshot scan.** gitleaks matches an entry as `commit:file:rule-id:line` or as the global `file:rule-id:line`, checks the global form first for every finding, and skips blank lines and lines starting with `#` (`detect/detect.go`, in "Verified"). The line is the one gitleaks reports: the line's place in the commit that added it. So the scan runs twice, and each run has its own form of entry and its own file. **The history scan** (`git log -p` over every ref at the wave gates and in Task 14; in CI over exactly the commits the checked-out commit reaches, `--log-opts="HEAD"`, so another branch's findings never fail a run, ruling M5c-R12-2) reports a finding at its adding commit, and its entry is the commit form, which exempts that one finding and nothing else. It applies nothing but those entries (ruling M5c-R11-1): it runs on a bare mirror clone of the repository (`git clone --mirror`), which has no working tree and so no `.gitleaks.toml` and no `.gitleaksignore` for gitleaks to read from the scanned directory; with no `--config`, and `GITLEAKS_CONFIG` and `GITLEAKS_CONFIG_TOML` unset, so gitleaks uses its built-in default rules, the same rules `.gitleaks.toml` extends, and none of this repository's path blocks; with `--gitleaks-ignore-path` naming the file `.gitleaksignore-history`, which holds commit-form entries only; and with `--ignore-gitleaks-allow`, so a `gitleaks:allow` comment on a line exempts nothing (`cmd/root.go`, in "Verified"). A global entry or a path block therefore cannot reach any commit of the history. **The snapshot scan** runs over a one-commit repository made from the tree (`git archive`, then `git add -A -f`, so neither the snapshot's `.gitignore` nor a machine's global excludes leave a tracked file out), where every file is added whole, so a finding carries the line it has in the tree; its commit id is new each time, so its entry is the global form with the tree's line, in `.gitleaksignore`, which holds global-form entries only. It runs with `--config .gitleaks.toml`, `--gitleaks-ignore-path .` and `--ignore-gitleaks-allow`. The snapshot's tree id equals the scanned commit's tree id, and that equality, not `git archive` alone, is what proves every tracked file was read: `git archive` leaves out a path a `.gitattributes` marks `export-ignore` (none exists at c27d01e). Under Decision 3's option A the snapshot scan still serves, for this reason: it reads every tracked file whole and every line of the tree however it arrived, a line only a merge's resolution holds among them, which the history scan does not, since git prints no patch for a merge commit. Path-only `[[allowlists]]` blocks in `.gitleaks.toml`, one exact file per pattern, each with its reason, serve the snapshot scan only, and are kept only for test fixtures under a `/tests/` directory and for the eval corpus under `evals/hivewise_evals/`, never for a file under `docs/`. No allowlist by regex, stopword or commit. Why: a path allowlist exempts a whole file, so a real value pasted beside a synthetic one would never be scanned; in the tree that is one revision of a fixture file, which a reviewer reads, while in a history published as it is it would be every revision of it, which no one reads. Cost: a long ignore file in each form; every synthetic finding a commit adds, a fixture's included, needs its commit-form entry in a later commit before the `scan` check passes; that entry names the commit's id, so a pull request lands on main by a merge commit only, never squashed or rebased, which would give its commits new ids (ruling M5c-R12-2; Task 13's CONTRIBUTING, Task 14 Step 9); and one the tree still holds needs its global entry or its fixture's path block too. A global entry exempts any value of that rule at that file and line of the tree, so none may outlive its finding: the unused-entry check (Task 8 Step 6) requires the global entries to be exactly the snapshot's findings as a scan with no ignore file reports them. gitleaks has no report of the entries that matched, and it reads the scanned directory's `.gitleaksignore` whatever `--gitleaks-ignore-path` says, so that scan runs in the snapshot after its working-tree copy of the file is removed: `gitleaks git` reads the snapshot's commit, which still holds the file, so no finding moves. A control stops the check, deleting nothing, if that scan reports no finding while a global entry exists. An edit that moves a snapshot finding's line fails the snapshot scan until its global entry is replaced, which the controller does at the next wave gate ("The full gate"). In the history, a line that exists only in a merge commit's resolution is not scanned (two blank lines in one merge today, no text; Task 14 Step 5 reads every such line with Task 9's `check_merges`, which reports each non-blank one, and runs gitleaks over its text). `gitleaks git` reads no commit or tag message either (`sources/git.go`, in "Verified"): Task 14 Step 5 runs `gitleaks dir` over every message, every pull request's text and every Actions log. **A real credential is never synthetic** (ruling M5c-R10-2). It stops the task that finds it, which reports its rule, file, commit and line, never its value. Under Decision 3's option A it cannot be scrubbed from the history, so once the user has revoked or rotated it and confirmed that to the controller, and only then, the controller adds ONE commit-form entry for that exact finding, `commit:file:rule-id:line`, to `.gitleaksignore-history`, directly under the comment line `# revoked: <rule-id> at <short commit>, revoked <YYYY-MM-DD>, confirmed by the user`. A revoked credential never gets a global entry or an allowlist of any kind, so a tree that still holds it fails the snapshot scan: it is first removed from the tree by one reviewed controller commit. A credential found in a message, a pull request's text or an Actions log has no fingerprint gitleaks can match: once the user confirms its revocation, it is recorded in the controller's ledger outside the repository (where it is, its rule, the revocation date), and a rerun passes it only by that record. `ignore_problems` pins that `.gitleaksignore-history` holds commit-form entries only, `.gitleaksignore` global-form entries only, and that a `# revoked:` entry is commit-form under its comment in the history file (Task 8).
54. **The hygiene test uses generic patterns** (a home directory whose owner is not in a short list of synthetic names; an email whose domain is not reserved for examples; an internal hostname that is neither under an example suffix nor in its file's fixture set). It names no real person and no real machine, since naming one would add the private string to the repository. Real names are searched for by Task 9's `release/private_check.py`, which the controller runs in Task 14 with a list held outside the repository, and this machine's own hostname and computer name by the same tool's tree check, with a tree-only list held outside the repository (ruling M5c-R10-3). The same tool runs the generic shapes (an address off the example domains, an internal hostname, a home) over the whole history too, with the same `ADDRESS_FIXTURES`, which therefore live in `release/private_check.py` and the hygiene test imports (ruling M5c-R11-1). Cost: a private name outside a path or an address, and this machine's names, are caught only by that step.
55. **The old README moves whole to `docs/reference.md`.** Its text was reviewed against the code over fourteen parts; rewriting it would discard that. The "Upgrading from M…" sections move to `docs/upgrading-from-pre-releases.md`. The new README is short and links out. Cost: the reference stays one long page.
56. **The Postgres floor is checked in `open_connection`, before the extension is created,** and reads `postgres: the server is older than PostgreSQL 16`. Why 16: `grant_app_role` relies on the `SET` option of role membership, which PostgreSQL 16 introduced, and nothing older was ever tested. Cost: a team on PostgreSQL 15 must upgrade first.
57. **A person's id must be one the erased set can hold.** `put_person` refuses an id that `erasable_ids` would refuse. `delete_person` is unchanged, so anyone already stored can still be erased. This is how `delete_person` and `erasable_ids` come to agree (ruling M5b2-R4-1). Cost: a store that already holds a person with a longer id can erase them but cannot restore an archive taken afterwards, as today. `put_person` refuses before any other check, so such a stored person can no longer be updated (ensure_person's rewrite, sign-in's email or admin change, the persons PATCH, a Slack link). An install whose `[solo] person_id` is such an id fails every command that writes its person with `BAD_PERSON_ID`. `docs/limits.md` says all three.
58. **`OpenAICompatibleEmbedder.embed` sends at most 100 texts in a request** (`EMBED_BATCH`), and none for an empty list. OpenAI-compatible servers cap the inputs of one request, and 100 is under every cap known to this plan. Cost: a rebuild of a 10,000-item index is 100 requests where it was one.
59. **The task gate is focused; the full gate runs per wave** (above).
60. **The git floor stays 2.54.** No CI job on an older git is added: nothing asked for a lower floor. Cost: users on an older git cannot use the git store.

### Decided carries

Every line the records mark for M5c or for the release, and where it lands. "post-1.0" means deferred past this release, with the reason and the cost.

| Carry | From | Lands in |
| --- | --- | --- |
| `set_role`'s BYPASSRLS check order | M3b-2 | Task 1 |
| Postgres before 16; the `MEMBER` branch never exercised | M3b-2 | Task 1: the store refuses older servers, and `grant_app_role`'s branch is removed. The same `CASE` in `migrations/0001_init.sql` (line 300) stays: an applied migration never changes, and the floor check makes its `MEMBER` branch unreachable |
| Member packages without a LICENSE; the NOTICE check | M1, M5a | Task 6 |
| CI without a `permissions` block | M1 | Task 7 |
| Later joiners of a mapped channel (T8-1); Slack jobs on the event loop; duplicate events with two processes; unsigned `/slack/*` requests audited | M4c-2 | Tasks 10 and 11 (one replica, `Recreate`, the probe windows, the rate limit); Task 12 (`docs/limits.md`) |
| NTP on every machine that writes tombstones; never paste a link code | M5a | Task 12 |
| The Helm chart | M5 plan | Tasks 10 and 11 |
| The public docs; SECURITY.md | M5 plan | Tasks 12 and 13 |
| The whole-history secret scan | M5 plan | Task 8 |
| The audit for private material; personal paths in `docs/superpowers/` | M5 plan | Task 9; Decisions 2 and 3 |
| What Actions history and pull requests hold | M5a | Task 14, a controller step |
| The release gates on the final tree; the measured exit table; the request about visibility | M5 plan | Task 14 |
| `check_times` on the push route and the other ingest paths | M5b-1 | Task 2. The paths that store a caller-supplied aware time are the push route's items, a key's `compromised_since` (the server's `POST` revoke route in `routes/keys.py` and `kb key revoke --compromised-since` in `cli/team_cmd.py`) and a session transcript's timestamps (`parse_timestamp` in `connectors/.../sessions/transcript.py`). Task 2 makes each refuse an overflowing time as it refuses a malformed one. The others cannot carry one. `kb add --valid-from` stores a caller-supplied time, but Typer's `datetime` option parses naive values only and the command reads them as UTC (`cli/__init__.py:328-332`), so it cannot overflow. `kb add` without it, `kb_add`, `kb_ask`, questions and disputes stamp the clock's `now`. The Slack, meetings and agent-memory connectors take UTC times from `datetime.fromtimestamp(..., UTC)`, capped at `now`. An extracted `valid_from` is a date at midnight UTC. `kb import` and `kb import --restore` already run `check_times` (`_parse_item`, `snapshot_from`) |
| `delete_person` and `erasable_ids` agreeing (M5b2-R4-1) | M5b-2a | Task 2 (decision 57) |
| Chunking inside `embed` (F-10) | M5b-2a | Task 2 (decision 58) |
| The `--secret-out` unlink by path | M5b-1 | Task 3 |
| The corpus escape guard | M5b-1 | Task 3 |
| `_NOT_POSTGRES`'s typing; the server-refusal test's `unused.invalid` DSN | M5b-2a | Task 3 |
| The `solo` upsert on a clone | M5b-2b, final wave | Task 5 (Decision 4) |
| The gate's wall time | M5b-2b, final wave | Task 7 (Decision 5); measured in Task 14 |
| M-1 the seed hint; M-3 the seed's identity; M-4 a NUL in `[store] remote`, with Task 2's `splitlines()` line; M-5 a reclone that adopts a rebuilt remote | M5b-2b final review | Task 4 |
| M-2 `_seed`'s docstring; M-7 `Sync.pull`'s docstring; Task 3's `replace` docstring; Task 5's two docstrings | M5b-2b | Task 4, docstrings only |
| Leak booleans computed after other assertions (Task 2's two, Task 9's one); the crash test's leak check without a positive control (Task 6) | M5b-2b deferred Minors | Task 4: they break a standing constraint |
| A tombstone checked only in memory, not after a reopen | M5b-2a Task 9 | Task 4 |
| The person probes miss partial survivals (merged excerpt 3, notice excerpts addressed to her) | M5b-2a Task 9 | Task 4: an erasure-test gap on git, and M5's exit is "the erasure test suite passes" |
| A 10,000-item clone takes about 88 s; the README's unpinned claim about a remote owned by another user; two write figures with nothing linking them | M5b-2b Task 16 | Task 12 (`docs/limits.md` and the reference) |
| CONTRIBUTING's gate wording | M5b-2b Task 16 M2 | Task 13 |
| The live check that kept Slack replies can be deleted | M5a | The live pilot, after M5c. `docs/limits.md` says it is unverified live |
| M-6, duplicated shapes on the remote and local sides | M5b-2b final review | post-1.0. Each pair is small and must change together; a refactor of the push and recovery code just before the release risks more than it gains. Cost: two places to change for one fix |
| Task 12 M1 (the read-only scope case's two missing assertions); a test for the PF-8 variant; Task 7's unlink path; Task 11's blocked-store skips; Task 4's `pins(rev)` check; Task 6's `Moved` for another P6 failure; Task 3's `index._open` guard | M5b-2b, left open by the final review | post-1.0. The final review judged each MAY DEFER: none guards a known defect. Cost: each stays unpinned |
| Shared seeded sources in the remote tests; the copied helpers of ruling T13-1 | M5b-2b gate item, parts 3 and 5 | post-1.0. With shards the time they would save no longer sets the gate. Cost: none to coverage |
| The other deferred Minors of M5b-2b's Tasks 1 to 16 and M5b-2a's Tasks 1 to 12 (Task 2's removed-line case among them; Task 9's person probes land in Task 4, above) | The two records | post-1.0, each as its record states it. They are test polish, refactors or harmless leftovers by their reviews' verdicts. Cost: as each line says |
| Per-clone harvest cursors; a share tested between machines and a lease lock; a pull on read; a record-level merge; a hosted remote | M5b-2b | post-1.0, by U2b-1, U2b-3, U2b-4, U2-4 and decision 34. Each is a stated limit in `docs/limits.md` |
| A CI job on an older git | M5b-2a | post-1.0 (decision 60) |
| The live M4 pilot | Spec M4 | After M5c; the user's |

---

## Review Focus

The five conditions the spec implies and an operator is most likely to meet, each pinned by a test in the task named.

1. **An operator scales the server** (`--set replicaCount=2`, or a rolling update that overlaps two pods). Expected: the chart refuses the value, and no upgrade runs two servers at once. Under Decision 10's option A, a drain, an API eviction or a deleted pod overlaps two for up to the delete's grace period (30 s unless the delete passes `--grace-period`), and a node that is unreachable or has its kubelet stopped, while its containers still run, overlaps them until it rejoins, which decision 41 and `docs/limits.md` state. Under option B the server never overlaps, and a server on an unreachable node stays down until its Node object is deleted, the node returns, or an operator who has confirmed the node is gone force-deletes its pod (Decision 10). Task 10: `test_a_replica_value_is_refused`, `test_each_deployment_is_one_replica_recreated`.
2. **A credential pasted into the chart's values** (a DSN with its password inside `config.kbToml`, or a DSN or token where a Secret key's name belongs). Expected: the chart refuses it without repeating it, and no rendered object holds a credential. A `secretKeys` entry longer than 40 characters is refused whatever it holds; a shorter secret made only of letters, digits and underscores cannot be told from a name. Task 10: `test_a_kb_toml_with_a_password_is_refused`, `test_a_credential_where_a_key_name_belongs_is_refused`, `test_every_credential_comes_from_the_secret`, `test_the_chart_renders_no_secret_object`.
3. **The kubelet probes by pod IP while the event loop is blocked by a model call.** Expected: `/healthz` answers any Host, readiness does not fail inside 300 s, and liveness does not fail inside 600 s, longer than one job's model calls and Slack waits (decision 42). Task 10: `test_healthz_answers_whatever_the_host`, `test_the_probes_tolerate_a_blocked_loop`.
4. **A second machine opens a clone of a shared git store with the default `[solo]`.** Expected: nothing is written to the shared store, no person, key or audit row, and the command says what to do. Task 5: `test_an_unjoined_clone_writes_nothing`, `test_the_commands_an_unjoined_clone_may_run_write_nothing`.
5. **`kb.toml` is changed and `helm upgrade` is run.** Expected: the pods restart and read it. Task 10: `test_a_config_change_changes_the_pod_template`.

---

## File Structure

**Created**

| Path | Responsibility |
| --- | --- |
| `core/LICENSE`, `adapters/sqlite/LICENSE`, `adapters/postgres/LICENSE`, `adapters/git/LICENSE`, `connectors/LICENSE`, `harvester/LICENSE`, `evals/LICENSE`, `server/LICENSE` | The root `LICENSE`, byte for byte, so each wheel ships it |
| `core/NOTICE`, `connectors/NOTICE` | The root `NOTICE`, byte for byte: these two packages hold the code adapted from session-browser |
| `core/tests/test_packaging.py` | Licence files, licence fields and versions agree across the workspace |
| `core/tests/test_repo_hygiene.py` | No tracked file holds, or is named with, a personal home path; none holds an address off the example domains, or an internal host off the example suffixes, that is not listed for that file; none is unreadable; every entry of `release/public-by-design.txt` is exact, and its paths are the pinned `PUBLIC_BY_DESIGN_PATHS` |
| `release/public-by-design.txt` | The one list of what the public tree holds on purpose: each entry a tracked file, a whole line of it, and why. Task 9's test and Task 9's tool read it; neither keeps its own |
| `release/public-history.txt` | The history hits accepted as public under Decision 3's option A, each one exact kind, location and list entry or match, with why, under a keyed digest that pins the private list's order; a comment line only until Task 14 Step 5. Task 9's tool reads it |
| `release/private_check.py` | The private-material checks Task 14 runs: the tree, and every commit's patch, message and identities, merges and annotated tags included, against a private list, and in the tree a tree-only list, both outside the repository, and for the generic shapes (an address off the example domains, an internal hostname, a home), minus the exact entries of `release/public-history.txt` and, in the history, the user's own addresses and home login from a public list outside the repository; dumped pull request text and Actions logs the same way; the identity allow-check against Decision 11. Holds `ADDRESS_FIXTURES`, which the hygiene test imports. Prints kinds, counts and locations only. Standard library only; in no package and no image |
| `core/tests/test_private_check.py` | A synthetic repository under `tmp_path` with a private string and each generic shape planted in each place the tool reads, each reported; the public-by-design, public-list and accepted-entry subtractions, each exact; the append-only pin; dumped files; the leak check of the tool's output |
| `.gitleaks.toml` | The scan's config: the default rules, and a path allowlist for test fixtures and the eval corpus only |
| `.gitleaksignore` | The snapshot scan's entries: each other synthetic finding the tree holds, by its global fingerprint, under a comment giving its reason |
| `.gitleaksignore-history` | The history scan's only entries: each synthetic finding of the history, a fixture's included, by its commit-form fingerprint, and each revoked credential's, under a comment giving its reason |
| `.github/workflows/secrets.yml` | The whole-history scan, on a mirror clone with commit-form entries only, and the snapshot scan, with a control that proves they can fail |
| `.github/workflows/chart.yml` | `helm lint`, `helm template`, kubeconform and the chart tests, on Helm 3 and 4 |
| `server/tests/test_ci_workflow.py` | Workflow permissions, pinned actions, and shard completeness |
| `server/tests/test_gitleaks_config.py` | The allowlist is fixture paths only, each justified; every ignore entry is one well-formed fingerprint of its file's form under its reason; the history scan reads no global entry and no path block |
| `deploy/helm/hivewise/Chart.yaml`, `values.yaml`, `values.schema.json`, `.helmignore`, `ci/values.yaml` | The chart's metadata, defaults, schema, and the values CI renders with |
| `deploy/helm/hivewise/templates/_helpers.tpl`, `configmap.yaml`, `serviceaccount.yaml`, `server-deployment.yaml`, `service.yaml`, `NOTES.txt` | Task 10 |
| `deploy/helm/hivewise/templates/worker-deployment.yaml`, `ingress.yaml`, `networkpolicy.yaml` | Task 11 |
| `server/tests/test_helm_chart.py` | Everything the rendered chart must hold, and every value it must refuse |
| `server/tests/test_healthz_probe.py` | `/healthz` answers a probe sent to a pod IP |
| `docs/reference.md` | The old README, moved |
| `docs/upgrading-from-pre-releases.md` | The old README's "Upgrading from M…" sections, moved |
| `docs/install.md`, `docs/limits.md`, `docs/deploy-kubernetes.md`, `SECURITY.md` | New public docs |
| `harvester/tests/test_docs_pins.py` | Every command, flag, value and link the public docs state exists |
| `docs/superpowers/followups/2026-11-30-m5c-deferred.md` | The M5c record (Decision 2, option A or B) |

**Modified**

| Path | Change |
| --- | --- |
| `adapters/postgres/hivewise_postgres/connection.py`, `store.py` | The floor, the bypass check first, one grant guard (Task 1); `put_person`'s id rule (Task 2) |
| `core/hivewise_core/store.py`, `memory_store.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `core/hivewise_core/testing/contract.py` | `person_id_problem` and its contract cases (Task 2) |
| `adapters/git/tests/test_git_store.py` | `test_a_write_the_load_would_refuse_is_refused` stores its long id as an older build did (Task 2) |
| `core/hivewise_core/models.py` | `EMBED_BATCH` (Task 2) |
| `server/hivewise_server/routes/push.py` | The `time_range` refusal (Task 2) |
| `core/hivewise_core/portable/layout.py` | `converts_to_utc`, shared by `check_times` and the other ingest paths (Task 2) |
| `server/hivewise_server/routes/keys.py`, `harvester/hivewise_harvester/cli/team_cmd.py`, `connectors/hivewise_connectors/sessions/transcript.py` | An overflowing time refused as a malformed one is (Task 2) |
| `harvester/hivewise_harvester/cli/export_cmd.py` | `_discard` by inode (Task 3); `unjoined_ok` on the `kb export --plain` call of `_with_solo` (Task 5) |
| `server/hivewise_server/context.py` | `_NOT_POSTGRES`'s type (Task 3) |
| `adapters/git/hivewise_git/__init__.py`, `store.py`, `remote.py`, `sync.py`, `repos.py`, `index.py`; `core/hivewise_core/config.py` | M-1, M-3, M-4, M-5 and the docstrings (Task 4) |
| `harvester/hivewise_harvester/team.py`, `cli/_common.py`, `cli/store_cmd.py`, `cli/__init__.py` | Joining (Task 5) |
| Every `pyproject.toml`, `uv.lock` | `license-files`, the version, PyYAML (Task 6) |
| `.github/workflows/ci.yml` | Task 7 |
| `server/tests/test_ci_workflow.py` | The required checks (Task 11) |
| `.gitignore`, `docs/superpowers/**`, `docs/pilot/m4-pilot-runbook.md`, `docs/hivewise-in-plain-words.html` | Task 9; the runbook's README pointers, Task 12 |
| `server/hivewise_server/worker.py` | A README pointer (Task 12) |
| `deploy/compose/docker-compose.yml`, `server/tests/test_compose_files.py` | The Compose services run as the chart's pods do (Task 11); the Compose file's README pointer (Task 12) |
| `README.md`, `CONTRIBUTING.md` | Tasks 12 and 13 |

---

### Task 1: Postgres refuses an old server and a bypassing role before it writes

**Files:**
- Modify: `adapters/postgres/hivewise_postgres/connection.py`
- Modify: `adapters/postgres/hivewise_postgres/store.py` (`PgStore.__init__` only, lines 232 to 251)
- Test: `adapters/postgres/tests/test_pg_connection.py`, `adapters/postgres/tests/test_pg_roles.py`

**Interfaces:**
- Consumes: `open_connection(dsn: str) -> Connection`, `set_role(conn: Connection, role: str = APP_ROLE) -> None`, `grant_app_role(conn: Connection, role: str) -> None`, `StoreError` from `hivewise_core.errors`; the fixtures `pg_dsn`, `pg_schema_dsn`, `app_role`; `plain_connection(dsn)` from `hivewise_postgres.testing`.
- Produces, in `hivewise_postgres.connection`:
  - `MIN_SERVER_VERSION_NUM = 160000`
  - `OLD_SERVER = "postgres: the server is older than PostgreSQL 16"`
  - `server_version_num(conn: Connection) -> int`: `current_setting('server_version_num')::int`.
  - `refuse_old_server(version_num: int) -> None`: raises `StoreError(OLD_SERVER)` below the floor.
  - `refuse_bypassing(conn: Connection, role: str) -> None`: raises `StoreError(f"postgres: {role} bypasses row security")` when the role exists and is a superuser or has BYPASSRLS; returns when the role does not exist yet.
  - Task 12 states the floor and both refusal lines in `docs/limits.md`.

- [ ] **Step 1: Write the failing tests**

```python
# adapters/postgres/tests/test_pg_connection.py
import hivewise_postgres.connection as connection
from hivewise_postgres.connection import MIN_SERVER_VERSION_NUM, OLD_SERVER, refuse_old_server


def _has_meta(dsn: str) -> bool:
    admin = plain_connection(dsn)
    try:
        row = admin.execute("SELECT to_regclass('meta') IS NOT NULL AS there").fetchone()
        return bool(row and row["there"])
    finally:
        admin.close()


@pytest.mark.parametrize("version_num", [90624, 150014, MIN_SERVER_VERSION_NUM - 1])
def test_a_server_below_the_floor_is_refused(version_num: int) -> None:  # needs no server
    with pytest.raises(StoreError) as e:
        refuse_old_server(version_num)
    assert str(e.value) == OLD_SERVER


@pytest.mark.parametrize("version_num", [MIN_SERVER_VERSION_NUM, 160004, 170002, 180000])
def test_a_server_at_or_above_the_floor_passes(version_num: int) -> None:
    refuse_old_server(version_num)


def test_an_old_server_is_refused_before_anything_is_written(
    pg_schema_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connection, "server_version_num", lambda conn: 150014)
    with pytest.raises(StoreError) as e:
        PgStore(pg_schema_dsn, FakeEmbedder(16))
    assert str(e.value) == OLD_SERVER
    assert not _has_meta(pg_schema_dsn)
    monkeypatch.undo()
    PgStore(pg_schema_dsn, FakeEmbedder(16)).close()
    assert _has_meta(pg_schema_dsn)  # the control: an accepted server is migrated


def test_the_server_under_test_is_at_the_floor(pg_schema_dsn: str) -> None:
    conn = connection.open_connection(pg_schema_dsn)
    try:
        assert connection.server_version_num(conn) >= MIN_SERVER_VERSION_NUM
    finally:
        conn.close()
```

```python
# adapters/postgres/tests/test_pg_roles.py, beside test_a_role_that_bypasses_row_security_is_refused
def test_a_bypassing_role_is_refused_before_the_migrations(
    app_role: str, pg_dsn: str, pg_schema_dsn: str
) -> None:
    admin = plain_connection(pg_dsn)
    try:
        if not _is_superuser(admin):
            pytest.skip("creating a BYPASSRLS role needs a superuser DSN")
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN BYPASSRLS").format(sql.Identifier(app_role)))
    finally:
        admin.close()
    with pytest.raises(StoreError, match=rf"^postgres: {re.escape(app_role)} bypasses row security$"):
        PgStore(pg_schema_dsn, FakeEmbedder(16), app_role=app_role)
    probe = plain_connection(pg_schema_dsn)
    try:
        row = probe.execute("SELECT to_regclass('meta') IS NOT NULL AS there").fetchone()
        assert row == {"there": False}  # no migration ran, so no grant and no secret either
    finally:
        probe.close()
```

- [ ] **Step 2: Run → FAIL** (`ImportError` on `OLD_SERVER`; in `test_pg_roles.py`, `{"there": True}`).

- [ ] **Step 3: Implement in `connection.py`**

`open_connection` calls `refuse_old_server(server_version_num(conn))` right after `psycopg.connect`, inside its `try`, before `SET TIME ZONE` and `CREATE EXTENSION`, and closes the connection when it raises. It calls `server_version_num` through the module attribute, so the test's patch is seen. `set_role` calls `refuse_bypassing(conn, role)` in place of its inline query, so a reopened connection (`_reopen_if_broken`) is still checked. In `grant_app_role` the `CASE WHEN ... THEN 'SET' ELSE 'MEMBER' END` becomes the literal `'SET'`, and its docstring's third point loses "from PostgreSQL 16". `migrations/0001_init.sql` keeps its own `CASE` (line 300) unchanged: an applied migration never changes, and the floor check makes its `MEMBER` branch unreachable.

- [ ] **Step 4: Implement in `PgStore.__init__`**

`refuse_bypassing(self._conn, app_role)` is the first call inside the `try`, before `apply_migrations`. Import it beside `set_role`.

- [ ] **Step 5: Run → PASS**, with `HIVEWISE_PG_DSN` set: both test files. Then run them with the variable unset and confirm the two pure tests pass and the rest skip with `HIVEWISE_PG_DSN is not set; see CONTRIBUTING.md`.

- [ ] **Step 6: Bite checks**, on a scratchpad copy of `hivewise_postgres`:
  - (a) move `refuse_bypassing` to after `ensure_meta` in `__init__`: `test_a_bypassing_role_is_refused_before_the_migrations` fails.
  - (b) move the floor check out of `open_connection` into `set_role`: `test_an_old_server_is_refused_before_anything_is_written` fails on `_has_meta`.
  - (c) change the floor to `150000`: `test_a_server_below_the_floor_is_refused[150014]` fails.

- [ ] **Step 7: The task gate**, with the whole of `adapters/postgres/tests` and `server/tests/test_worker.py`. Commit:

```bash
git add adapters/postgres/hivewise_postgres/connection.py adapters/postgres/hivewise_postgres/store.py adapters/postgres/tests/test_pg_connection.py adapters/postgres/tests/test_pg_roles.py
git commit -m "fix(postgres): refuse a server older than 16 and a bypassing role before any write"
```

---

### Task 2: The core carries: a person id the erased set can hold, chunked embedding, and time checks on every ingest path

**Files:**
- Modify: `core/hivewise_core/store.py`, `core/hivewise_core/memory_store.py`, `adapters/sqlite/hivewise_sqlite/store.py`, `adapters/postgres/hivewise_postgres/store.py` (`put_person`)
- Modify: `core/hivewise_core/testing/contract.py`
- Modify: `core/hivewise_core/models.py`
- Modify: `core/hivewise_core/portable/layout.py` (`converts_to_utc`)
- Modify: `server/hivewise_server/routes/push.py`, `server/hivewise_server/routes/keys.py` (`revoke`)
- Modify: `harvester/hivewise_harvester/cli/team_cmd.py` (`_compromise_time`), `connectors/hivewise_connectors/sessions/transcript.py` (`parse_timestamp`)
- Modify: `adapters/git/tests/test_git_store.py` (`test_a_write_the_load_would_refuse_is_refused` only, lines 499 to 506)
- Test: `core/tests/test_models.py`, `server/tests/test_server_push.py`, `server/tests/test_server_enrol.py`, `harvester/tests/test_cli.py`, `connectors/tests/test_claude.py`; the contract runs in every adapter's suite

**Interfaces:**
- Consumes: `erasable_ids(person_ids: Collection[str]) -> list[str]`, `ERASED_ID_MAX = 64`, `RESERVED_PERSON_IDS` (all in `hivewise_core.store`); `Store.put_person(person, *, actor, recreate=False)`; `check_times(record: BaseModel) -> None` in `hivewise_core.portable.layout`, which raises `ValueError("a time out of range")`; `_Binding.refusal(self, item: Item, received: dict[str, Any]) -> str | None` in `routes/push.py`.
- Produces:
  - `hivewise_core.store.BAD_PERSON_ID = "put_person refuses an id the erased set cannot hold"`
  - `hivewise_core.store.person_id_problem(person_id: str) -> str | None`: `BAD_PERSON_ID` when `erasable_ids([person_id])` raises, else None.
  - Every adapter's `put_person` raises `StoreError(BAD_PERSON_ID)` for such an id, before any other check and with nothing written or audited.
  - `hivewise_core.models.EMBED_BATCH = 100`.
  - The push route's refusal code `"time_range"`.
  - `hivewise_core.portable.layout.converts_to_utc(moment: datetime) -> bool`: False when `moment.astimezone(UTC)` raises `OverflowError` or `ValueError`, else True. `_check_times` calls it in place of its inline `try`.
  - The other paths that store a caller-supplied aware time treat one that does not convert as one that does not parse. The `POST /v1/keys/{key_id}/revoke` route raises its existing `ValueError("compromised_since needs a UTC offset")` (400, `{"error": "ValueError"}`). `_compromise_time` returns None, so `kb key revoke` prints its existing `_NEEDS_OFFSET` line. `parse_timestamp` returns None, so the record's time is ignored as an unparseable one is.

- [ ] **Step 1: Write the failing contract cases** in `StoreContract`

```python
    @pytest.mark.parametrize(
        "person_id", ["p" * 65, "two\nlines", "tab\there", "ingest", "server"]
    )
    def test_put_person_refuses_an_id_the_erased_set_cannot_hold(
        self, store: Store, person_id: str
    ) -> None:
        before = len(store.query_audit())
        with pytest.raises(StoreError) as e:
            store.put_person(Person.build(person_id=person_id, display_name="X"), actor="p0")
        assert str(e.value) == BAD_PERSON_ID
        assert store.get_person(person_id) is None
        assert len(store.query_audit()) == before

    def test_the_longest_person_id_is_stored_erased_and_marked(self, store: Store) -> None:
        longest = "p" * ERASED_ID_MAX
        store.put_person(Person.build(person_id=longest, display_name="X"), actor="p0")
        assert store.delete_person(longest, actor="p0") is True
        assert store.erased_person_ids() == [longest]
        assert erasable_ids(store.erased_person_ids()) == [longest]  # so a restore accepts it
```

The implementer writes `Person.build` and `query_audit` as the neighbouring contract tests call them. The empty id is not in the list: `Person.person_id` is `Field(min_length=1)` (`core/hivewise_core/records.py:99`), so `Person.build` raises `StoreError("invalid Person: …")` before `put_person` is reached. The other five build. If `Person` itself refuses one of them at construction, that id is dropped from the list and named in the task report.

**One existing test stores the id this rule refuses.** `adapters/git/tests/test_git_store.py::test_a_write_the_load_would_refuse_is_refused` (lines 499 to 506) runs `store.put_person(Person(person_id="p" * 65, ...), actor="admin")`, then `delete_person`, then asserts `reopened.is_erased(long_id)`. It stands for a person an older build stored (decision 57). Its `put_person` call moves inside `with monkeypatch.context() as patched:` with `patched.setattr(memory_store, "person_id_problem", lambda person_id: None)`, where `memory_store` is `hivewise_core.memory_store`, the module `GitStore.put_person` runs (`put_person = _write(MemoryStore.put_person)`). `MemoryStore.put_person` therefore calls the function by that module-level name. The `delete_person` call and the reopen assertion stay outside the patch, unchanged: they are the test's point, that the load takes an erased id the new rule would refuse. No other test in the tree stores such an id.

- [ ] **Step 2: Write the failing embedder and push tests**

```python
# core/tests/test_models.py
def test_embed_sends_at_most_embed_batch_texts_in_a_request() -> None:
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        sizes.append(len(texts))
        rows = [{"index": i, "embedding": [float(len(t)), 0.0]} for i, t in enumerate(texts)]
        return httpx.Response(200, json={"data": rows})

    embedder = OpenAICompatibleEmbedder(
        base_url="http://embed.example.test/v1", model="m", dimension=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    texts = ["x" * (n + 1) for n in range(2 * EMBED_BATCH + 50)]
    vectors = embedder.embed(texts)
    assert sizes == [EMBED_BATCH, EMBED_BATCH, 50]
    assert [v[0] for v in vectors] == [float(len(t)) for t in texts]  # the texts' own order


def test_embed_of_nothing_sends_nothing() -> None:  # handler appends to `sizes` as above
    assert embedder.embed([]) == [] and sizes == []


def test_embed_fails_whole_when_a_later_request_fails() -> None:
    # handler answers 200 for the first request and 500 for the second
    with pytest.raises(HivewiseError) as e:
        embedder.embed(["a"] * (EMBED_BATCH + 1))
    assert str(e.value) == "embedding request failed: 500"
```

```python
# server/tests/test_server_push.py, built as its neighbours build a signed batch
def test_a_pushed_item_whose_time_overflows_utc_is_refused(...) -> None:
    # one item whose valid_from is datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=14))),
    # signed by the enrolled key; a second, ordinary item in the same batch
    # the answer lists the first as refused with code "time_range" and the second as accepted
    # the store holds the second and not the first
```

```python
# server/tests/test_server_enrol.py, beside the naive compromise time in
# test_keys_api_lists_mine_and_revokes_through_compromise_key, as its own test
def test_a_compromise_time_that_overflows_utc_is_refused(...) -> None:
    # revoke(key_id, p1, compromised_since="0001-01-01T00:00:00+14:00"): status 400,
    # json()["error"] == "ValueError"; get_key(key_id).revoked_at is None (nothing written)
    # control: "0001-01-01T00:00:00+00:00" is accepted (200), and the key is revoked

# harvester/tests/test_cli.py, beside test_kb_key_revoke_with_compromise_time_then_review_held_and_reapprove
def test_kb_key_revoke_refuses_a_compromise_time_that_overflows_utc(tmp_path) -> None:
    # kb key revoke KEY --compromised-since 0001-01-01T00:00:00+14:00: exit 2 (team_cmd's
    # refusal for a time with no offset), stderr.splitlines() == [_NEEDS_OFFSET], and the key
    # is not revoked

# connectors/tests/test_claude.py
def test_parse_claude_ignores_a_timestamp_that_overflows_utc(tmp_path) -> None:
    # records stamped "2026-10-01T09:00:00Z" and "0001-01-01T00:00:00+14:00":
    # transcript.started_at == transcript.ended_at == datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
    # control: parse_timestamp("0001-01-01T00:00:00+00:00") == datetime(1, 1, 1, tzinfo=UTC)
```

- [ ] **Step 3: Run → FAIL**: `core/tests/test_memory_store.py`, `adapters/sqlite/tests/test_sqlite_store.py`, `adapters/postgres/tests/test_pg_store.py`, `adapters/git/tests/test_git_store.py -k "put_person or longest_person"`, `core/tests/test_models.py`, `server/tests/test_server_push.py`, `server/tests/test_server_enrol.py`, `harvester/tests/test_cli.py -k compromise`, `connectors/tests/test_claude.py`.

- [ ] **Step 4: Implement `person_id_problem`** in `core/hivewise_core/store.py`, beside `erasable_ids`, and call it first in `put_person` on `MemoryStore`, `SqliteStore` and `PgStore`. `memory_store.py` imports the name (`from hivewise_core.store import person_id_problem`) and calls it bare, so a patch of `hivewise_core.memory_store.person_id_problem` is seen. The git store needs no change of its own: `GitStore.put_person` is `_write(MemoryStore.put_person)` (`adapters/git/hivewise_git/store.py:1490`). Change `test_a_write_the_load_would_refuse_is_refused` as Step 1 says. Extend the `put_person` comment in the `Store` protocol (line 460) with the rule.

- [ ] **Step 5: Implement the chunks** in `OpenAICompatibleEmbedder.embed`: for each run of `EMBED_BATCH` texts in order, the existing request, status check, parse and shape check, each against that run's length; the vectors joined in order. An empty list returns `[]` before any request.

- [ ] **Step 6: Implement the push refusal.** In `_Binding.refusal`, after the `id_shape` check: `check_times(item)` inside `try`, `except ValueError: return "time_range"`. Add the code to the module docstring's list of refusals. Then add `converts_to_utc` to `layout.py` and call it in `revoke` (beside the `utcoffset()` check), `_compromise_time` and `parse_timestamp`, each as the Interfaces block says.

- [ ] **Step 7: Run → PASS** (Step 3's set).

- [ ] **Step 8: Bite checks**, on scratchpad copies:
  - (a) drop the call from `SqliteStore.put_person`: `TestSqliteStoreOnDisk::test_put_person_refuses_an_id_the_erased_set_cannot_hold` fails.
  - (b) make `embed` post all texts at once: `test_embed_sends_at_most_embed_batch_texts_in_a_request` fails.
  - (c) drop the `check_times` call: the push test fails.
  - (d) drop the `converts_to_utc` call from `revoke`: the server compromise test fails (a 500, or a revoked key).
  - (e) drop it from `parse_timestamp`: the transcript test fails.
  - (f) on a scratchpad copy of `test_git_store.py`, drop the patch from `test_a_write_the_load_would_refuse_is_refused`: it fails with `BAD_PERSON_ID`.

- [ ] **Step 9: The task gate**, with `--ignore=adapters/git/tests` over the whole suite, plus `adapters/git/tests/test_git_store.py` (whole) and `harvester/tests/test_roundtrip_matrix.py` (the store protocol changed). Report the wall time. Commit:

```bash
git add core/hivewise_core/store.py core/hivewise_core/memory_store.py core/hivewise_core/testing/contract.py core/hivewise_core/models.py core/hivewise_core/portable/layout.py core/tests/test_models.py adapters/sqlite/hivewise_sqlite/store.py adapters/postgres/hivewise_postgres/store.py server/hivewise_server/routes/push.py server/hivewise_server/routes/keys.py server/tests/test_server_push.py server/tests/test_server_enrol.py harvester/hivewise_harvester/cli/team_cmd.py harvester/tests/test_cli.py connectors/hivewise_connectors/sessions/transcript.py connectors/tests/test_claude.py adapters/git/tests/test_git_store.py
git commit -m "fix: person ids the erased set can hold, chunked embedding, and time checks on every ingest path"
```

---

### Task 3: The portability carries

**Files:**
- Modify: `harvester/hivewise_harvester/cli/export_cmd.py` (`_reserve`, `_discard`, their callers)
- Modify: `server/hivewise_server/context.py` (`_NOT_POSTGRES`)
- Test: `harvester/tests/test_export_cli.py`, `evals/tests/test_corpus.py`, `server/tests/test_server_app.py`

**Interfaces:**
- Consumes: `_reserve(path: Path) -> int`, `_discard(fd: int | None, path: Path) -> None`; the corpus's planted secrets as `evals/tests/test_corpus.py` already reads them; `core/hivewise_core/portable/layout.py`'s escaping of a claim.
- Produces:
  - `_discard(fd: int | None, path: Path, reserved: os.stat_result | None) -> None`: unlinks `path` only when `os.lstat(path)` has the same `st_dev` and `st_ino` as `reserved`. `reserved` is `os.fstat(fd)` taken right after `_reserve`.
  - `_NOT_POSTGRES: dict[Literal["sqlite", "git"], str]`.

- [ ] **Step 1: Write the failing tests**

```python
# harvester/tests/test_export_cli.py
def test_a_failed_export_leaves_a_file_swapped_in_at_secret_out(tmp_path, monkeypatch) -> None:
    # a kb with one item; --secret-out names tmp_path / "secret"
    # the archive write is patched to (1) replace tmp_path / "secret" with a new file holding
    #   "someone else's" (os.replace from a sibling temp file), then (2) raise OSError
    # the export exits 1; tmp_path / "secret" still exists and reads "someone else's"

def test_a_failed_export_removes_the_secret_file_it_reserved(tmp_path, monkeypatch) -> None:
    # the control: the same failure with no swap leaves no file at tmp_path / "secret"
```

```python
# evals/tests/test_corpus.py
def test_no_planted_secret_holds_a_character_the_plain_layout_escapes() -> None:
    # for every planted secret of the corpus: it is ASCII, and holds none of < > " \
    # so the byte scan of the plain-file export sees each as written (M5b-1 Task 13)
    # control: the same predicate is True for 'a"b' and for "café"
```

In `server/tests/test_server_app.py::test_kb_server_refuses_the_git_store`, the DSN becomes `"postgresql:///x?host=/nonexistent-hivewise-test"`, a socket directory, so a regression that reached the store could not look a name up.

- [ ] **Step 2: Run → FAIL** (the swap test: the swapped file is gone). The corpus test passes at once if the corpus is as M5b-1's record says; then Step 4's bite is its proof.

- [ ] **Step 3: Implement** `_discard`'s inode compare and pass `reserved` from each caller. Type `_NOT_POSTGRES` with `Literal`.

- [ ] **Step 4: Run → PASS. Bite checks:** (a) restore the unlink by path: the swap test fails. (b) on a scratchpad copy of the test, add `'sk-"quoted"'` to the secrets it reads: the corpus test fails.

- [ ] **Step 5: The task gate**, with `harvester/tests/test_export_cli.py`, `evals/tests/test_corpus.py` and `server/tests/test_server_app.py`. Commit:

```bash
git add harvester/hivewise_harvester/cli/export_cmd.py harvester/tests/test_export_cli.py evals/tests/test_corpus.py server/hivewise_server/context.py server/tests/test_server_app.py
git commit -m "fix: the export's secret file is removed by inode, and the corpus guard"
```

---

### Task 4: The git remote's edges

**Files:**
- Modify: `adapters/git/hivewise_git/__init__.py`, `store.py`, `remote.py`, `sync.py`, `repos.py`, `index.py`
- Modify: `core/hivewise_core/config.py` (`StoreConfig._remote_is_a_git_directory`)
- Test: `adapters/git/tests/test_git_clones.py`, `test_git_sync.py`, `test_git_remote.py`, `test_git_push.py`, `test_git_erasure.py`; `core/tests/test_config.py`; `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: `open_git_store(config, directory, *, clone=True)`, `GitStore._seed_missing(self, sync: Sync) -> bool`, `GitStore._recloned(self, sync, *, discard_unpushed)`, `RemoteSet.reachable(self) -> bool`, `RemoteSet.descends(repo, older, newer)`, `read_sync(root)`, `REMOTE_UNREACHABLE`, `UNPUSHED`; the test helpers of each module.
- Produces: no new public name. Behaviour changes:
  - **M-1.** `open_git_store` adds the seed hint to `REMOTE_UNREACHABLE` only when the remote directory holds neither an `id` file nor a `root` entry, checked after the failure.
  - **M-3.** `_seed_missing` reuses the store's bound id only while the store has never landed a push or a pull: it seeds under `identity`, else `read_sync(self._root).remote` when `read_sync(self._root).base is None` (a seed cut short; `Sync.bind` leaves `base` None), else `secrets.token_hex(16)`. A store that has landed draws a new id, so an explicit rebuild by `kb store sync --seed` into a new, empty directory (U2b-3) still gets a new id (ruling M5b2b-R13-2), as `test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory` and the README's "The rebuilt remote has a new `id`" state.
  - **M-4.** `[store] remote` is refused, with the existing phrase `[store] remote is a directory, never a URL`, unless `remote.isprintable()`. `RemoteSet.reachable` returns False on `ValueError` as on `OSError`.
  - **M-5.** `_recloned` does not refuse with `UNPUSHED` when the local root is an ancestor of the remote's root R (`remote.descends("", local, R)`).

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_config.py
@pytest.mark.parametrize(
    "remote", ["/srv/kb\x00", "/srv/kb\n", "/srv/kb\r", "/srv/\x1bkb", "/srv/kb\tx", "/srv/kb\x7f"]
)
def test_a_remote_with_a_control_character_is_refused(tmp_path: Path, remote: str) -> None:
    # Through load_config, whose ConfigError is built with errors(include_input=False); the
    # control character is written as a TOML escape (json.dumps), never raw.
    text = _git_store_with_remote(tmp_path, remote)
    assert tomllib.loads(text)["store"]["remote"] == remote  # the positive control
    with pytest.raises(ConfigError) as info:
        load_config(tmp_path)
    message = str(info.value).removeprefix(str(tmp_path / CONFIG_FILENAME))
    leaked = "/srv/kb" in message
    assert not leaked
    assert "[store] remote is a directory, never a URL" in message
```

`test_init_writes_the_remote_as_a_toml_string` keeps its quote, space and backslash cases and loses `"/srv/tab\u0009and\u007fdel"`: under M-4 that value is refused, and the case above holds it.

```python
# adapters/git/tests/test_git_remote.py
def test_reachable_is_false_for_a_path_the_system_refuses(...) -> None:
    # a RemoteSet whose root is "/srv/kb\x00": reachable() is False, and no ValueError escapes

# adapters/git/tests/test_git_clones.py
def test_no_seed_hint_for_a_remote_that_holds_a_store(...) -> None:
    # a seeded remote; a second kb directory with the secret variable set; the remote's lock is
    # held by the test for longer than the store's wait (patch REMOTE_LOCK_TIMEOUT to 0.1)
    # open_git_store raises; the message holds REMOTE_UNREACHABLE and not "to seed a new remote"
    # control: against a new, empty directory with a bound store the hint is given, as today

def test_a_clean_clone_behind_a_rebuilt_remote_reclones(...) -> None:
    # a and b share a remote; a writes and pushes (a has landed: read_sync(kb0).base is not
    # None); b has not pulled. The remote is rebuilt from a (a new, empty directory, pointed
    # at as test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory does, then
    # a.sync(seed=True)): a new identity, asserted != the old one. b.reclone() succeeds with
    # no discard_unpushed; b then holds a's item and reads SyncState(False, None, "ok")
    # control: b with one unpushed write of its own still raises UNPUSHED

# adapters/git/tests/test_git_sync.py
def test_a_second_seed_keeps_the_identity_the_store_bound(...) -> None:
    # a store binds identity I and its first seed push is killed after P3 (CrashingGit);
    # settle() undoes the push, so read_sync(root).base is None; the operator's
    # sync(seed=True) seeds under I, not a new id (read_sync(root).remote == I and the
    # remote's identity() == I)
    # control: the same store, after that seed lands (base set), seeding a new, empty
    # directory draws an id other than I

# adapters/git/tests/test_git_erasure.py
def test_a_tombstone_still_blocks_after_a_reopen(...) -> None:
    # forget an item; close the store; open it again; tombstoned(store, the same item) is True
    # control: another author's copy of the claim is not blocked
```

In `test_git_erasure.py::test_forget_person_leaves_nothing_of_the_person`, `probes` gains the partial survivals of p1 that `seed_everything` writes: the excerpt and claim of the merged entry she authored (`"merged excerpt 3"`, `"Each rollback needs a ticket."`) and the excerpt of the notice addressed to her (`"notice excerpt 1"`). The existing `missing` check is their positive control before the erasure, and `held` is their check after it.

The implementer writes each with the module's own fixtures and helpers, as its neighbours are written. If an existing test already asserts `test_a_tombstone_still_blocks_after_a_reopen`'s two facts on a reopened store, no test is added and the task report names it.

- [ ] **Step 2: Put the leak checks right** (they break the standing rule that a leak check is a boolean computed first, with a positive control):
  - `harvester/tests/test_cli.py` near line 1480 and `core/tests/test_config.py` near line 571: compute the leak boolean before any other assertion on that output.
  - `adapters/git/tests/test_git_clones.py` lines 304 to 306: the leak boolean before the error-text equality.
  - `adapters/git/tests/test_git_push.py`, the crash test's leak check: add the positive control (the same scan finds the text in the store that still holds it).

- [ ] **Step 3: Run → FAIL** for Step 1's tests.

- [ ] **Step 4: Implement M-1, M-3, M-4 and M-5** as the Interfaces block states them. For M-5 the test order in `_recloned` becomes: local root equals `base`, or equals R, or is an ancestor of R at the remote: no refusal. Anything else: `UNPUSHED` without `discard_unpushed`.

- [ ] **Step 5: Correct the docstrings, changing no behaviour:** `_seed` (store.py, about line 840) says that `sync.bind` may raise `CANNOT_WRITE`, and then the open fails and the store needs `kb store sync --seed`; `Sync.pull` says its second `standing()` settles and walks the root again; `_tree` (repos.py, about line 930) no longer names `_listing`; `_Damaged` (repos.py, about line 124) says where else it is raised; `VectorIndex.replace` says the rebuilt file is refilled at the next load.

- [ ] **Step 6: Run → PASS.** `test_git_clones.py::test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory` must pass unchanged; a change to it is reported to the controller first. **Bite checks**, on scratchpad copies of `hivewise_git` and `hivewise_core`:
  - (a) restore `identity or secrets.token_hex(16)`: the seed-identity test fails. (a2) drop the `base is None` condition: `test_a_reclone_adopts_a_rebuilt_remote_and_never_an_empty_directory` and the seed-identity test's control fail.
  - (b) restore the `unbound` hint computed before the open: the no-seed-hint test fails.
  - (c) drop the `descends` acceptance: the reclone test fails with `UNPUSHED`.
  - (d) drop `isprintable()`: the config test fails for `"/srv/kb\x00"`.
  - (e) make a reopened store load no tombstones: the tombstone test fails.
  - (f) make `forget_person` keep the merged entries p1 authored: `test_forget_person_leaves_nothing_of_the_person` fails on `held`.

- [ ] **Step 7: The task gate**, with the whole of `adapters/git/tests` (about 2 h; this task changes `store.py`), `core/tests/test_config.py`, `harvester/tests/test_cli.py` and `harvester/tests/test_git_remote_cli.py`. Report the wall time. Commit:

```bash
git add adapters/git/hivewise_git/__init__.py adapters/git/hivewise_git/store.py adapters/git/hivewise_git/remote.py adapters/git/hivewise_git/sync.py adapters/git/hivewise_git/repos.py adapters/git/hivewise_git/index.py adapters/git/tests/test_git_clones.py adapters/git/tests/test_git_sync.py adapters/git/tests/test_git_remote.py adapters/git/tests/test_git_push.py adapters/git/tests/test_git_erasure.py core/hivewise_core/config.py core/tests/test_config.py harvester/tests/test_cli.py
git commit -m "fix(git): the seed hint, the seed's identity, a NUL in the remote, and a reclone behind a rebuilt remote"
```

---

### Task 5: A clone never creates a person on its own; `kb store join`

Builds Decision 4's option A. Under option B, leave out `join_command` and its tests. Under option C, this task is dropped.

**Files:**
- Modify: `harvester/hivewise_harvester/team.py`
- Modify: `harvester/hivewise_harvester/cli/_common.py`, `cli/store_cmd.py`, `cli/__init__.py` (the `init` and `status` commands), `cli/export_cmd.py` (the `_with_solo` call of `kb export --plain`, line 227; `kb export`'s own call, line 201, stays as it is)
- Test: `harvester/tests/test_git_remote_cli.py`

**Interfaces:**
- Consumes: `ensure_person(solo: Solo) -> Person`, `graph_for(solo: Solo) -> ScopeGraph`, `store_blocked(store) -> bool`, `Solo.on_team_store`, `Solo.person_id`, `solo.config.store.remote`, `_with_solo(directory, body)`, `_ensure_solo_person(solo)` and its two callers (`_with_solo`, and `_with_remote` at `cli/_common.py:158`), `reroute_open_disputes(store, *, context, actor)` as `status` calls it (`cli/__init__.py:529-530`), `store_app`, `_git_store(solo) -> GitStore | None`, `NEEDS_A_REMOTE`; the test module's `run`, `_init`, `_added`, `_cloned_with`, `_store`, `_directory`, `VARIABLE`.
- Produces, in `hivewise_harvester.team`:
  - `NOT_A_STORE_PERSON = "[solo] person_id is not a person of this shared git store; copy [solo] from the machine that seeded it, or run kb store join"`
  - `unjoined(solo: Solo) -> bool`: True when the store is not the team store, `[store] remote` is set, the store is not blocked, the store holds no person with `solo.person_id`, and `solo.store.list_persons()` is not empty.
  - `ensure_person(solo: Solo, *, join: bool = False) -> Person`: raises `ConfigError(NOT_A_STORE_PERSON)` when `unjoined(solo)` and not `join`. It stays the one caller of `put_person(..., recreate=True)` (ruling R10-2).
  - `graph_for` builds the graph from what is stored, with no write, when `unjoined(solo)`, as it does for a blocked store.
- Produces, in the CLI:
  - `_with_solo(directory: Path, body: Callable[[Solo], int], *, unjoined_ok: bool = False) -> None`. Without `unjoined_ok`, an unjoined clone prints `NOT_A_STORE_PERSON` on stderr and exits 1 before `body` runs.
  - `unjoined_ok=True` on exactly `kb init`, `kb status`, `kb export --plain`, `kb store sync`, `kb store reclone` and `kb store join`: the six that may run on an unjoined clone. `kb store join` writes the `[solo]` person on purpose; the bodies of the other five write nothing to the store there. `kb export --plain` qualifies because `write_fallback` writes no audit row (`core/hivewise_core/portable/fallback.py`). `kb export` of an archive does not get it: `export_store` needs an admin of the store, and for anyone else it writes a `refused_export` audit row under the actor before it raises (`core/hivewise_core/portable/archive.py:78-80`), a row the clone's next push would send to every clone. So on an unjoined clone the archive export prints `NOT_A_STORE_PERSON` and exits 1 as every other command does, before `export_store` is called. A blocked clone is never unjoined, so ruling M5b2b-R8-1's way out is as it was. `kb init` needs it because a second machine's `kb init --remote` clones a store that already holds people, and its `--remote` body writes nothing under `[solo]` (it enrols no key); without `--remote` there is no remote, so no store is unjoined.
  - `kb status` prints the line `NOT_JOINED = "[solo]: not a person of this shared git store; run kb store join, or copy [solo]"` on an unjoined clone, and skips `reroute_open_disputes` there as it does on a blocked store: the reroute writes under `actor=solo.person_id`, who is no person of the store.
  - `kb store join [--dir DIR]`: creates the `[solo]` person as `ensure_person(solo, join=True)` does, prints `JOINED = "joined the shared store as {person_id}"`, exits 0. On a clone already joined it prints `ALREADY_JOINED = "already a person of this store"` and exits 0. Without a git store with a remote it prints `NEEDS_A_REMOTE` and exits 1. On a blocked store it prints the first line of `remote_report(solo)` (`store_cmd.py`), which for a blocked store is `git remote: diverged ({state.blocked}); run kb store reclone`, on stderr and exits 1, writing nothing (ruling M5b2b-R8-1).
  - Task 12 documents `kb store join`, `NOT_A_STORE_PERSON` and the six commands.

**The rule this closes:** a store with a remote that already holds people is shared. On it, only an explicit command adds a person. A store with a remote that holds no person yet is the seeding machine's, and creates its `[solo]` person as today; so does every store with no remote.

- [ ] **Step 1: Write the failing tests**

```python
# harvester/tests/test_git_remote_cli.py
def _persons(d: Path) -> list[str]:
    store = _store(d)
    try:
        return [person.person_id for person in store.list_persons()]
    finally:
        store.close()


def _tips(remote: Path) -> dict[str, str]:
    # every bare repository under `remote` -> its refs/heads/main, read as the module's
    # _remote_keys reads the remote


def _audited(d: Path) -> int:
    store = _store(d)
    try:
        return len(store.query_audit())
    finally:
        store.close()


def _machines(tmp_path, monkeypatch) -> tuple[Path, Path, Path]:
    # one: kb init --remote with [solo] person_id "alice" (rewrite_solo_identity), then one
    # kb add, so the store holds alice. Then, through _store(one), one open dispute whose
    # stored owner is a person id no one has:
    # store.open_dispute(Dispute(id=<26 characters>, scope=<the added item's scope>,
    # item_ids=[<the added item's id>], owner="ghost", opened_at=<an aware time>),
    # actor="alice"), Dispute from hivewise_core.records (open_dispute refuses only an
    # erased owner), and kb store sync in one. On the clone the reroute then finds an owner
    # other than "ghost" and writes update_dispute's audit row, which _audited and bite (e)
    # rest on. two: kb init --remote with the secret variable
    # set (_cloned_with), its [solo] left at the default, so it holds alice and the dispute.
    # Returns (remote, one, two).


def _placed(command: tuple[str, ...], tmp_path: Path) -> tuple[str, ...]:
    return tuple(str(tmp_path / "out") if word == "OUT" else word for word in command)


@pytest.mark.parametrize(
    "command",
    [("add", CLAIM), ("review", "list"), ("key", "list"), ("harvest",), ("questions", "list"),
     ("export", "--out", "OUT")],
    ids=lambda c: c[0],
)
def test_an_unjoined_clone_writes_nothing(tmp_path, monkeypatch, command) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    persons, tips, audited = _persons(two), _tips(remote), _audited(two)
    code, out, err = run(*_placed(command, tmp_path), "--dir", str(two))
    leaked = _leaked(out + err)
    assert not leaked
    assert code == 1
    assert err.splitlines() == [NOT_A_STORE_PERSON]
    assert _persons(two) == persons == ["alice"]
    assert _tips(remote) == tips
    assert _audited(two) == audited  # no refused_export row, nor any other
    assert not (two / DEVICE_KEY_FILENAME).exists()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "command",
    [("status",), ("store", "sync"), ("export", "--plain", "--out", "OUT")],
    ids=lambda c: " ".join(c[:2]),
)
def test_the_commands_an_unjoined_clone_may_run_write_nothing(tmp_path, monkeypatch, command) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    tips, audited = _tips(remote), _audited(two)
    code, out, err = run(*_placed(command, tmp_path), "--dir", str(two))
    assert code == 0
    assert _persons(two) == ["alice"]
    assert _tips(remote) == tips
    assert _audited(two) == audited  # status reroutes no dispute here; the plain export audits nothing
    if command == ("status",):
        assert NOT_JOINED in out.splitlines()
    if command[0] == "export":
        assert (tmp_path / "out").is_dir()  # the control: the export ran


def test_init_clones_a_shared_store_and_writes_no_person(tmp_path, monkeypatch) -> None:
    # remote and one as _machines builds them; tips = _tips(remote); then, with the secret
    # variable set, kb init --adapter git --remote REMOTE --dir THREE, [solo] at the default
    # code == 0; _persons(three) == ["alice"]; _tips(remote) == tips;
    # not (three / DEVICE_KEY_FILENAME).exists()
    # control: a kb add in THREE then exits 1 with NOT_A_STORE_PERSON (init let it through,
    # the rule still holds)


def test_store_join_adds_the_person_and_every_clone_sees_it(tmp_path, monkeypatch) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    code, out, err = run("store", "join", "--dir", str(two))
    assert code == 0 and out.splitlines()[-1] == JOINED.format(person_id="solo")
    assert _persons(two) == ["alice", "solo"]
    assert run("store", "sync", "--dir", str(one))[0] == 0
    assert _persons(one) == ["alice", "solo"]
    assert run("store", "join", "--dir", str(two))[1].splitlines()[-1] == ALREADY_JOINED
    assert run("add", CLAIM + " again", "--dir", str(two))[0] == 0  # the control: joined, it writes


def test_a_copied_solo_table_needs_no_join(tmp_path, monkeypatch) -> None:
    remote, one, two = _machines(tmp_path, monkeypatch)
    rewrite_solo_identity(two, "alice", "Alice")
    assert run("add", CLAIM + " too", "--dir", str(two))[0] == 0
    assert _persons(two) == ["alice"]


def test_the_seeding_machine_and_a_store_with_no_remote_create_their_person(tmp_path, monkeypatch) -> None:
    # kb init --remote on an empty remote, then kb add: exit 0 and the store holds "solo"
    # kb init with no remote, then kb add: exit 0 and the store holds "solo"
```

The commands in the first parametrisation are the ones that write under the `[solo]` person. The implementer checks each against `kb --help`, replaces any that does not exist under that name, and adds any other that reaches `put_candidate`, `put_key` or `ensure_person`.

- [ ] **Step 2: Run → FAIL** (`ImportError` on `NOT_A_STORE_PERSON`).

- [ ] **Step 3: Implement `unjoined`, `ensure_person(join=)` and `graph_for`** in `team.py`. Update the module docstring's second paragraph: on a store with a remote that already holds people, the `[solo]` person is created only by `kb store join`.

- [ ] **Step 4: Implement the CLI.** `_ensure_solo_person(solo: Solo, *, unjoined_ok: bool = False) -> None` raises `ConfigError(NOT_A_STORE_PERSON)` first when `unjoined(solo)` and not `unjoined_ok`, and returns without a write when `unjoined(solo)` and `unjoined_ok`. `_with_solo` passes its flag through. `_with_remote`'s call (`cli/_common.py:158`) stays `_ensure_solo_person(solo)`: a remote-mode install's local store has no `[store] remote`, so it is never unjoined. Add `join_command` to `store_app`. In `status`, add the `NOT_JOINED` line, and make the reroute's condition `not store_blocked(solo.store) and not team.unjoined(solo)`. In `export_cmd.py`, pass `unjoined_ok=True` in `_export_plain`'s `_with_solo` call only.

- [ ] **Step 5: Run → PASS**, then the module's existing tests: `test_a_blocked_clone_whose_solo_person_was_erased_has_its_way_out`, `test_init_with_a_remote_enrols_no_device_key` and `test_init_seeds_a_remote_and_a_second_init_clones_it` must pass unchanged. A change to any of them is reported to the controller first.

- [ ] **Step 6: Bite checks**, on a scratchpad copy of `hivewise_harvester`:
  - (a) `unjoined` returns False always: `test_an_unjoined_clone_writes_nothing` fails for every command.
  - (b) `graph_for` calls `ensure_person` when unjoined: `test_the_commands_an_unjoined_clone_may_run_write_nothing[status]` fails.
  - (c) `_ensure_solo_person` ignores its flag: the same test fails for `store sync`.
  - (d) `init` without `unjoined_ok`: `test_init_clones_a_shared_store_and_writes_no_person` fails, and so does every test built on `_machines`.
  - (e) `status` reroutes whenever the store is not blocked, as today: `test_the_commands_an_unjoined_clone_may_run_write_nothing[status]` fails on `_audited`.
  - (f) `unjoined_ok=True` on `kb export`'s own `_with_solo` call: `test_an_unjoined_clone_writes_nothing[export]` fails.

- [ ] **Step 7: The task gate**, with the whole of `harvester/tests` and `adapters/git/tests/test_git_clones.py`. Report `test_git_remote_cli.py`'s wall time before and after. Commit:

```bash
git add harvester/hivewise_harvester/team.py harvester/hivewise_harvester/cli/_common.py harvester/hivewise_harvester/cli/store_cmd.py harvester/hivewise_harvester/cli/__init__.py harvester/hivewise_harvester/cli/export_cmd.py harvester/tests/test_git_remote_cli.py
git commit -m "fix(cli): a clone of a shared git store creates no person; kb store join adds one"
```

---

### Task 6: Licence files, one version, and the dev parser

Builds Decision 1's option A and Decision 7's option A. Under another choice, the licence text or the version strings below change, and nothing else. The root `NOTICE` is copied unchanged: Decision 11 keeps line 10's URL.

**Files:**
- Create: `core/LICENSE`, `adapters/sqlite/LICENSE`, `adapters/postgres/LICENSE`, `adapters/git/LICENSE`, `connectors/LICENSE`, `harvester/LICENSE`, `evals/LICENSE`, `server/LICENSE`, `core/NOTICE`, `connectors/NOTICE`
- Modify: the eight member `pyproject.toml` files, the root `pyproject.toml`, `uv.lock`
- Test: `core/tests/test_packaging.py`

**Interfaces:**
- Consumes: the root `LICENSE` (SHA-256 `c71d239d…0ab4`) and `NOTICE`.
- Produces:
  - Every member `pyproject.toml`: `version = "1.0.0rc1"`, `license = "Apache-2.0"`, and `license-files = ["LICENSE"]`; in `core` and `connectors`, `license-files = ["LICENSE", "NOTICE"]`.
  - The root `pyproject.toml`'s `dev` group gains `"pyyaml>=6.0.4,<7"`. Its own `version` stays `0.0.0`: it is never published.
  - The version literal `"1.0.0rc1"` is written in three test modules, since no test module imports another: `core/tests/test_packaging.py` (`VERSION`), `server/tests/test_helm_chart.py` (Task 10) and `harvester/tests/test_docs_pins.py` (Task 13). A version bump edits all three.

- [ ] **Step 1: Write the failing test**

```python
# core/tests/test_packaging.py
ROOT = Path(__file__).resolve().parents[2]
MEMBERS = ("core", "adapters/sqlite", "adapters/postgres", "adapters/git",
           "connectors", "harvester", "evals", "server")
WITH_NOTICE = ("core", "connectors")  # they hold the code adapted from session-browser
APACHE_2_0 = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
VERSION = "1.0.0rc1"


def _project(member: str) -> dict[str, Any]:
    return tomllib.loads((ROOT / member / "pyproject.toml").read_text())["project"]


def test_the_members_are_the_workspace() -> None:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert tuple(root["tool"]["uv"]["workspace"]["members"]) == MEMBERS


def test_the_root_licence_is_the_apache_text() -> None:
    assert hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest() == APACHE_2_0


@pytest.mark.parametrize("member", MEMBERS)
def test_each_package_ships_the_licence(member: str) -> None:
    assert (ROOT / member / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    assert not (ROOT / member / "LICENSE").is_symlink()
    project = _project(member)
    assert project["license"] == "Apache-2.0"
    expected = ["LICENSE", "NOTICE"] if member in WITH_NOTICE else ["LICENSE"]
    assert project["license-files"] == expected


@pytest.mark.parametrize("member", WITH_NOTICE)
def test_the_notice_travels_with_the_adapted_code(member: str) -> None:
    assert (ROOT / member / "NOTICE").read_bytes() == (ROOT / "NOTICE").read_bytes()


def test_the_notice_names_every_adapted_file_that_exists() -> None:
    # every path the root NOTICE names (core/... and connectors/... ending .py) is a file
    paths = re.findall(r"\b(?:core|connectors)/[\w/]+\.py\b", (ROOT / "NOTICE").read_text())
    assert len(paths) >= 5
    assert [p for p in paths if not (ROOT / p).is_file()] == []


def test_every_package_is_one_version() -> None:
    assert {_project(member)["version"] for member in MEMBERS} == {VERSION}


def test_yaml_is_a_dev_dependency_only() -> None:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert any(d.startswith("pyyaml") for d in root["dependency-groups"]["dev"])
    for member in MEMBERS:
        project = _project(member)
        extras = [d for group in project.get("optional-dependencies", {}).values() for d in group]
        assert not any("yaml" in d.lower() for d in [*project["dependencies"], *extras])
```

- [ ] **Step 2: Run → FAIL.**

- [ ] **Step 3: Copy the files, edit the manifests, and run `uv lock`.** Then `uv sync --locked`. `uv.lock` changes only in the eight members' versions and the new `pyyaml` entry; report `git diff --stat uv.lock` and the changed package names.

- [ ] **Step 4: Run → PASS.** Then prove a wheel carries the licence, by hand (a build needs the network for hatchling, so it is not a test):

```
export UV_PROJECT_ENVIRONMENT=~/.cache/hivewise-m5b2-venv && uv build --all-packages --wheel --out-dir "$SCRATCH/dist"
```

For each of the eight wheels, `python -m zipfile -l` lists `*.dist-info/licenses/LICENSE`, and for `hivewise_core` and `hivewise_connectors` also `licenses/NOTICE`. Report the eight listings. `$SCRATCH` is the session scratchpad; nothing is built inside the worktree.

- [ ] **Step 5: Bite check:** on a scratchpad copy of the tree's `adapters/git/LICENSE`, change one byte: `test_each_package_ships_the_licence[adapters/git]` fails.

- [ ] **Step 6: The task gate**, with `core/tests/test_packaging.py`, `harvester/tests/test_cli.py -k version` if any test reads a version, and `server/tests/test_compose_files.py`. Commit:

```bash
git add core/LICENSE adapters/sqlite/LICENSE adapters/postgres/LICENSE adapters/git/LICENSE connectors/LICENSE harvester/LICENSE evals/LICENSE server/LICENSE core/NOTICE connectors/NOTICE core/pyproject.toml adapters/sqlite/pyproject.toml adapters/postgres/pyproject.toml adapters/git/pyproject.toml connectors/pyproject.toml harvester/pyproject.toml evals/pyproject.toml server/pyproject.toml pyproject.toml uv.lock core/tests/test_packaging.py
git commit -m "build: a licence file and one version in every package; PyYAML for tests"
```

---

### Task 7: CI with least privilege, pinned actions, and seven shards

Builds Decision 5's option A.

**Files:**
- Modify: `.github/workflows/ci.yml`
- Test: `server/tests/test_ci_workflow.py`

**Interfaces:**
- Consumes: PyYAML (Task 6); the test names of `adapters/git/tests/test_git_sync_recovery.py`.
- Produces:
  - Every workflow file: top-level `permissions: {contents: read}`, no job with a wider grant, every `uses:` pinned as `owner/repo@<40 hex>` with the tag in a trailing comment; triggers only `push` and `pull_request`; no job-level `uses` (a reusable workflow) and no `secrets` key; every `actions/checkout` step with `persist-credentials: false`; and the workflow's `defaults: {run: {shell: bash}}`, with no job (`jobs.<id>.defaults.run.shell`) or step setting another `shell`, so every `run` step runs under `pipefail`, however its pipes are written. Tasks 8 and 11 write their workflows to this rule, and `test_ci_workflow.py` checks every `.yml` and `.yaml` file under `.github/workflows/`.
  - `ci.yml`'s jobs: `lint`, `test` (a matrix over `shard`), `compose-e2e` (unchanged but for the pins) and `gate`.
  - `server/tests/test_ci_workflow.py::workflows() -> dict[str, dict]`, every workflow file parsed, for Tasks 8 and 11 to extend.

**The shards.** `test` keeps the Postgres service and `HIVEWISE_PG_DSN` on every shard, sets `fail-fast: false` and `timeout-minutes: 60`, and runs `uv run pytest ${{ matrix.args }}`.

| `shard` | `args` | What the M5b-2b record holds, at caba290 |
| --- | --- | --- |
| `rest` | `--ignore=adapters/git/tests` | not timed apart; the round-trip matrix alone was 521 s |
| `git-recovery-rewrite` | `adapters/git/tests/test_git_sync_recovery.py::test_a_rewrite_killed_at_any_step_leaves_the_text_nowhere_in_the_end` | 1248 s, inside the combined gate |
| `git-recovery-pulled` | `adapters/git/tests/test_git_sync_recovery.py::test_a_pulled_rewrite_killed_at_any_step_leaves_the_text_nowhere` | 1150 s, inside the combined gate |
| `git-recovery-rest` | `adapters/git/tests/test_git_sync_recovery.py --deselect <the first id> --deselect <the second id>` | not timed apart; the whole file alone was 3057 s |
| `git-remote-suites` | `adapters/git/tests/test_git_remote_suites.py` | 1298 s, alone |
| `git-a` | `adapters/git/tests/test_git_adopt.py adapters/git/tests/test_git_rebase.py adapters/git/tests/test_git_clones.py adapters/git/tests/test_git_push.py adapters/git/tests/test_git_remote_erasure.py adapters/git/tests/test_git_remote_leaks.py` | not timed apart |
| `git-b` | `adapters/git/tests` with `--ignore=` for `test_git_sync_recovery.py`, `test_git_remote_suites.py` and each of `git-a`'s six modules | not timed apart; with `git-a`, 2893 s alone |

Step 4 times all seven at this task's commit. `rest`, `git-recovery-rest` and `git-b` are the catch-alls: a new test anywhere lands in one of them with no edit. `git-recovery-rewrite` and `git-recovery-pulled` are one unparametrised test function each (`test_git_sync_recovery.py:677` and `:713`), so neither can be split by moving modules.

- [ ] **Step 1: Write the failing test**

```python
# server/tests/test_ci_workflow.py
ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
_PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
GIT_TESTS = "adapters/git/tests"


def workflows() -> dict[str, dict[str, Any]]:
    # GitHub runs .yml and .yaml alike
    return {p.name: yaml.safe_load(p.read_text()) for p in sorted(WORKFLOWS.glob("*.y*ml"))}


def _steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for job in workflow["jobs"].values() for s in job.get("steps", [])]


def _uses(workflow: dict[str, Any]) -> list[str]:
    return [s["uses"] for s in _steps(workflow) if "uses" in s]


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_workflow_reads_contents_and_nothing_else(name: str) -> None:
    workflow = workflows()[name]
    assert workflow["permissions"] == {"contents": "read"}
    assert [j for j, job in workflow["jobs"].items() if "permissions" in job] == []


@pytest.mark.parametrize("name", sorted(workflows()))
def test_no_workflow_hands_a_secret_or_a_write_token_to_other_code(name: str) -> None:
    workflow = workflows()[name]
    # PyYAML reads the key `on` as True. Never pull_request_target or workflow_run.
    assert set(workflow[True]) <= {"push", "pull_request"}
    # no reusable workflow, and no secret passed to a job
    assert [j for j, job in workflow["jobs"].items() if "uses" in job or "secrets" in job] == []
    checkouts = [s for s in _steps(workflow) if s.get("uses", "").startswith("actions/checkout@")]
    assert all(s["with"]["persist-credentials"] is False for s in checkouts)


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_run_step_runs_under_pipefail(name: str) -> None:
    # GitHub adds `-o pipefail` only when `shell: bash` is given (Global Constraints). No
    # step is told apart by how it writes a pipe: every one runs under bash.
    workflow = workflows()[name]
    assert workflow.get("defaults", {}).get("run", {}).get("shell") == "bash"
    # a job's own default overrides the workflow's for every step in that job
    assert [j for j, job in workflow["jobs"].items()
            if job.get("defaults", {}).get("run", {}).get("shell", "bash") != "bash"] == []
    assert [s.get("name") for s in _steps(workflow) if s.get("shell", "bash") != "bash"] == []


@pytest.mark.parametrize("name", sorted(workflows()))
def test_every_action_is_pinned_by_commit(name: str) -> None:
    assert [u for u in _uses(workflows()[name]) if not _PINNED.match(u)] == []


def shard_problems(shards: list[dict[str, str]], root: Path = ROOT) -> list[str]:
    """Why the shards do not run every test exactly once; [] when they do."""
    # 1. names are unique; exactly one shard's args is "--ignore=adapters/git/tests"
    # 2. every other shard's positional arguments lie under adapters/git/tests
    # 3. every positional path exists; for "file::name", `def name(` is in the file
    # 4. a shard whose positional is a directory or a file and which carries --ignore or
    #    --deselect is a catch-all; the union of all catch-alls' excluded targets equals the
    #    set of every other git shard's positional targets, and no target is named twice
    # 5. exactly one catch-all has the positional "adapters/git/tests"


def _shards() -> list[dict[str, str]]:
    return workflows()["ci.yml"]["jobs"]["test"]["strategy"]["matrix"]["include"]


def test_the_shards_run_every_test_once() -> None:
    assert shard_problems(_shards()) == []


def test_a_shard_table_that_drops_a_test_is_reported() -> None:  # the suite's own bite
    for mutate in (_without_one_ignore, _with_a_missing_file, _with_a_renamed_test,
                   _with_a_target_named_twice, _without_the_rest_shard):
        assert shard_problems(mutate(copy.deepcopy(_shards()))) != []


def test_the_test_job_cannot_run_for_six_hours_or_stop_at_the_first_failure() -> None:
    job = workflows()["ci.yml"]["jobs"]["test"]
    assert job["strategy"]["fail-fast"] is False and job["timeout-minutes"] == 60


def test_the_gate_job_needs_every_other_job() -> None:
    jobs = workflows()["ci.yml"]["jobs"]
    assert sorted(jobs["gate"]["needs"]) == sorted(set(jobs) - {"gate"})
    assert jobs["gate"]["if"] == "always()" and jobs["gate"]["name"] == "gate"


def test_ci_builds_the_wheels_and_checks_their_licence() -> None:
    steps = "\n".join(str(s.get("run", "")) for s in workflows()["ci.yml"]["jobs"]["lint"]["steps"])
    assert "uv build --all-packages --wheel" in steps and "licenses/LICENSE" in steps
```

The five `_with…`/`_without…` helpers each change the copied list in the one way their name says.

- [ ] **Step 2: Run → FAIL.**

- [ ] **Step 3: Write `ci.yml`.**
  - Top level: `permissions: {contents: read}`, `defaults: {run: {shell: bash}}`, and `concurrency: {group: "ci-${{ github.ref }}", cancel-in-progress: ${{ github.event_name == 'pull_request' }}}`. Every checkout step sets `with: {persist-credentials: false}`.
  - `lint`: checkout, setup-uv, `uv sync --locked`, `uv lock --check`, `ruff check .`, `ruff format --check .`, `mypy`, the four eval steps as they are today, then `uv build --all-packages --wheel --out-dir dist` and a step that fails unless every wheel in `dist` lists `licenses/LICENSE`.
  - `test`: the table above. It keeps today's `git --version` step.
  - `compose-e2e`: unchanged but for the pins.
  - `gate`: `needs` every other job, `if: always()`, one step that exits 1 unless every needed job's result is `success`. Its `name` is `gate`. It covers `ci.yml`'s jobs only. A branch rule also names the `secrets` scan and both `chart` jobs, which are other workflows (Task 11's `REQUIRED_CHECKS`).
  - Pin `actions/checkout` and `astral-sh/setup-uv` to the peeled commit of their `v4` and `v5` tags: `git ls-remote <repository> 'refs/tags/<tag>^{}'`, falling back to `refs/tags/<tag>` when the tag is not annotated. Never pin an annotated tag's own object id, which is also 40 hex. Read 2026-11-30 (Global Constraints): `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` and `astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86`. Read both again, and record the two SHAs, the date and any change in the task report.

- [ ] **Step 4: Measure all seven shards, and balance the two open ones.** With `HIVEWISE_PG_DSN` set, run each shard's argument list as written, each alone, one after another, and report pytest's seconds for each. If `git-a` or `git-b` is over 1500 s, move whole modules between them until neither is, keeping `git-b` the catch-all. A single-test shard (`git-recovery-rewrite`, `git-recovery-pulled`) over 1500 s is reported to the controller and left as it is: no test is split or cut in M5c. Report the final table with each shard's seconds and test count, and check that the seven counts sum to the full suite's count on this tree (`uv run --project . pytest --collect-only -q | tail -1`).

- [ ] **Step 5: Run → PASS. Bite checks,** each in a scratchpad copy of `ci.yml` (the test pointed at it through `WORKFLOWS`):
  - (a) remove `permissions`: `test_every_workflow_reads_contents_and_nothing_else[ci.yml]` fails.
  - (b) add the trigger `pull_request_target`: `test_no_workflow_hands_a_secret_or_a_write_token_to_other_code[ci.yml]` fails.
  - (c) give one job `uses: owner/repo/.github/workflows/x.yml@<40 hex>` with `secrets: inherit`: the same test fails.
  - (d) remove `persist-credentials` from one checkout: the same test fails.
  - (e) rename the copy `ci.yaml` and remove its `permissions`: `workflows()` still holds it, and `test_every_workflow_reads_contents_and_nothing_else`'s assertion fails for it.
  - (f) remove `defaults`: `test_every_run_step_runs_under_pipefail[ci.yml]` fails.
  - (g) give one job `defaults: {run: {shell: sh}}`: the same test fails.

  `test_a_shard_table_that_drops_a_test_is_reported` is the shard check's own bite.

- [ ] **Step 6: The task gate**, with `server/tests/test_ci_workflow.py` and `server/tests/test_compose_files.py`. Commit:

```bash
git add .github/workflows/ci.yml server/tests/test_ci_workflow.py
git commit -m "ci: least privilege, actions pinned by commit, and the test job in seven shards"
```

---

### Task 8: The whole-history secret scan

**Files:**
- Create: `.gitleaks.toml`, `.gitleaksignore`, `.gitleaksignore-history`, `.github/workflows/secrets.yml`
- Test: `server/tests/test_gitleaks_config.py`

**Interfaces:**
- Consumes: Task 7's workflow rule and `workflows()`; gitleaks v8.30.1 and its checksums (Global Constraints); decision 53.
- Produces: the workflow `secrets`, whose job `scan` (with `name: scan`) Tasks 11 and 14 read; `.gitleaks.toml`; `.gitleaksignore` (global entries, the snapshot scan's); `.gitleaksignore-history` (commit-form entries, the history scan's only ones); **the triage run** (Step 1), which Task 14 Step 5 repeats over the refs it fetches; and the two scans and the check the controller repeats at the gates of Waves C, D and E and in Task 14, **the history scan**, **the snapshot scan** and **the unused-entry check**, each as Step 6 runs it. No later task edits `.gitleaks.toml`, `.gitleaksignore` or `.gitleaksignore-history`: a later commit that moves or adds a snapshot finding has its entries written by the controller at the next wave gate, the moved finding's old global entry taken out in the same commit ("The full gate").

- [ ] **Step 1: The triage run, before any file is written.** Download `gitleaks_8.30.1_darwin_arm64.tar.gz` (or `darwin_x64`) from the release into a new directory of the session scratchpad, check its SHA-256 against Global Constraints, and unpack it there. The history is read from a bare mirror clone, the same kind of directory every history scan reads (decision 53), so the triage reads exactly the refs the scans read. With the `env -u …` prefix, each line its own command, from the worktree:

```
mkdir "$SCRATCH/gitleaks/empty"
git clone --mirror -q "$(git rev-parse --path-format=absolute --git-common-dir)" "$SCRATCH/history.git"
env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML "$SCRATCH/gitleaks/gitleaks" git --no-banner --redact --ignore-gitleaks-allow --log-opts="--all" --gitleaks-ignore-path "$SCRATCH/gitleaks/empty" --report-format json --report-path "$SCRATCH/gitleaks/report.json" "$SCRATCH/history.git"
```

No `--config` and an empty ignore directory: the default rules, no allowlist of this repository and no entry. The mirror copies every ref (`refs/*`: branches, tags, remote-tracking refs, and the pull request refs Task 14 Step 5 fetches); it holds no worktree's HEAD, which is no ref and is never pushed. In the lane, the mirror also holds Wave C's other lane branch (Task 10's), so Steps 1 and 6 run the history scan with `--log-opts="--exclude=refs/heads/<Task 10's lane branch, as the dispatch names it> --all"` in place of `--log-opts="--all"` (`--exclude` stands immediately before `--all`). Task 10's commits are scanned at the Wave C gate ("The full gate"), with the plain `--all`. The workflow's history scan reads `--log-opts="HEAD"` (Step 5, ruling M5c-R12-2), and neither it nor its test changes for the lane.

Then the same over a one-commit snapshot of the tree, which holds every tracked file added whole (decision 53); under Decision 3's option A it is kept because it reads every line of the tree, a merge resolution's lines among them, which the history scan never reads. Each line is its own command:

```
mkdir "$SCRATCH/snapshot"
git archive --format=tar HEAD | tar -x -C "$SCRATCH/snapshot"
git -C "$SCRATCH/snapshot" init -q
git -C "$SCRATCH/snapshot" add -A -f
git -C "$SCRATCH/snapshot" -c user.name=snapshot -c user.email=snapshot@example.test commit -q -m snapshot
git -C "$SCRATCH/snapshot" rev-parse 'HEAD^{tree}'
git rev-parse 'HEAD^{tree}'
"$SCRATCH/gitleaks/gitleaks" git --no-banner --redact --ignore-gitleaks-allow --report-format json --report-path "$SCRATCH/gitleaks/snapshot.json" "$SCRATCH/snapshot"
```

The two tree ids must be equal before the scan is read: `-f` adds a tracked file that an ignore rule matches, and the equality proves no tracked file was left out (decision 53).

Report the count of findings by rule and by file, for each of the two reports. `--redact` keeps the values out of the output; the report files stay in the scratchpad and are never committed.

- [ ] **Step 2: Triage every finding of both reports, one by one** (rule, file, commit, line), never a file as a whole. Decide each by reading that line at the reported commit (for the snapshot's report, that line of the tree). A finding that already has a `# revoked:` entry in `.gitleaksignore-history` is already decided and is skipped. Every other finding is decided as follows:
  - **Synthetic** means the value is written in a test, a fixture, the eval corpus or a plan's example, and is either visibly fake or produced by a test helper. Every synthetic finding of the history's report, a finding in a fixture file's included, gets its own commit-form entry in `.gitleaksignore-history` (decision 53). A synthetic finding of the snapshot's report gets its global entry in `.gitleaksignore`, or, for a file under a `/tests/` directory or under `evals/hivewise_evals/` whose every snapshot finding is synthetic, that file's path block in `.gitleaks.toml`.
  - **Anything else stops the task.** Report the file, the rule, the commit and the line to the controller, never the value. A real credential cannot be removed from a history Decision 3's option A publishes as it is: the user revokes or rotates it and confirms that to the controller, who then writes its one revoked entry (decision 53) into this task's `.gitleaksignore-history`, creating the file if Step 4 has not yet. If the tree holds it, the controller first removes it by one reviewed controller commit on the merged tree, never in a file of Task 10's lane, and merges that commit into this lane. The task resumes from this step. It is never written as synthetic.

- [ ] **Step 3: Write the failing test**

```python
# server/tests/test_gitleaks_config.py
CONFIG = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
SNAPSHOT_IGNORE = ROOT / ".gitleaksignore"          # global entries: the snapshot scan's
HISTORY_IGNORE = ROOT / ".gitleaksignore-history"   # commit-form entries: the history scan's only ones
# one file: anchored, every dot escaped as \., no wildcard
_EXACT_FILE = re.compile(r"^\^(?:[\w/-]|\\\.)+\$$")
_RULE = r"[\w-]+"
_COMMIT_ENTRY = re.compile(rf"^[0-9a-f]{{40}}:[^:\s]+:{_RULE}:[1-9][0-9]*$")
_GLOBAL_ENTRY = re.compile(rf"^[^:\s]+:{_RULE}:[1-9][0-9]*$")


def test_the_default_rules_are_kept() -> None:
    assert CONFIG["extend"] == {"useDefault": True}
    assert "rules" not in CONFIG  # no rule is redefined or switched off


def test_the_allowlist_is_by_path_only_and_every_block_says_why() -> None:
    assert "allowlist" not in CONFIG  # the form gitleaks replaced in v8.25.0
    for block in CONFIG.get("allowlists", []):
        assert set(block) == {"description", "paths"}
        assert len(block["description"]) >= 40
        assert block["paths"] and all(_EXACT_FILE.match(p) for p in block["paths"])


def test_every_allowlisted_path_is_a_fixture_and_none_is_under_docs() -> None:
    for block in CONFIG.get("allowlists", []):
        for pattern in block["paths"]:
            path = pattern[1:-1].replace("\\", "")
            assert not path.startswith("docs/")
            assert "/tests/" in "/" + path or path.startswith("evals/hivewise_evals/")


def ignore_problems(text: str, form: str) -> list[int]:
    """The line number of each entry that is not one fingerprint of `form` ("commit" for
    .gitleaksignore-history, "global" for .gitleaksignore), or is not directly under a comment
    line of at least 20 characters, or is directly under a `# revoked:` line but is not the
    commit form that line names; [] when every entry is well formed."""


def test_every_ignored_finding_is_one_fingerprint_of_its_files_form_with_its_reason() -> None:
    assert ignore_problems(HISTORY_IGNORE.read_text(), "commit") == []
    assert ignore_problems(SNAPSHOT_IGNORE.read_text(), "global") == []


def test_the_ignore_check_catches_what_it_looks_for() -> None:  # the check's own bite
    reason = "# a synthetic key in the redaction tests"
    entry = "core/tests/test_privacy_redact.py:generic-api-key:12"
    sha = "0123abc" + "0" * 33
    assert ignore_problems(f"{reason}\n{entry}\n", "global") == []
    assert ignore_problems(f"{reason}\n{sha}:{entry}\n", "commit") == []
    assert ignore_problems(f"{entry}\n", "global") == [1]  # no reason
    assert ignore_problems(f"{reason}\ncore/tests/x.py\n", "global") == [2]  # a whole file
    assert ignore_problems(f"{reason}\nabc:core/tests/x.py:rule:3\n", "commit") == [2]  # not a commit
    assert ignore_problems(f"{reason}\n{entry}\n", "commit") == [2]  # a global entry would reach every commit
    assert ignore_problems(f"{reason}\n{sha}:{entry}\n", "global") == [2]  # a commit entry in the snapshot's file


def test_a_revoked_entry_is_commit_form_under_its_revoked_line() -> None:
    sha = "0123abc" + "0" * 33
    revoked = "# revoked: generic-api-key at 0123abc, revoked 2026-12-02, confirmed by the user"
    assert ignore_problems(f"{revoked}\n{sha}:docs/x.md:generic-api-key:4\n", "commit") == []
    assert ignore_problems(f"{revoked}\ndocs/x.md:generic-api-key:4\n", "commit") == [2]  # global form
    assert ignore_problems(f"{revoked}\n{sha}:docs/x.md:other-rule:4\n", "commit") == [2]  # another rule
    assert ignore_problems(f"{revoked}\n{'f' * 40}:docs/x.md:generic-api-key:4\n", "commit") == [2]  # another commit
    short = "# revoked: generic-api-key at 0123abc, no date, not confirmed"
    assert ignore_problems(f"{short}\n{sha}:docs/x.md:generic-api-key:4\n", "commit") == [2]  # not the revoked form
    assert ignore_problems(f"{revoked}\n{sha}:docs/x.md:generic-api-key:4\n", "global") == [2]  # never in the snapshot's file


def test_the_scan_reads_the_whole_history_and_proves_it_can_fail() -> None:
    job = workflows()["secrets.yml"]["jobs"]["scan"]
    steps = job["steps"]
    checkout = next(s for s in steps if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0
    runs = "\n".join(str(s.get("run", "")) for s in steps)
    assert "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb" in runs
    # CI reads what the checked-out commit reaches, never another branch (ruling M5c-R12-2)
    assert runs.count('--log-opts="HEAD"') == 1 and '--log-opts="--all"' not in runs and "--redact" in runs
    # two scans, the history and the one-commit snapshot; neither honours a gitleaks:allow comment
    assert "git archive --format=tar HEAD" in runs and "add -A -f" in runs
    assert runs.count("--ignore-gitleaks-allow") == 2
    # the snapshot's tree must be the checkout's, or a tracked file went unscanned
    assert runs.count("rev-parse 'HEAD^{tree}'") == 2
    assert runs.count("--config .gitleaks.toml --gitleaks-ignore-path .") == 1  # the snapshot scan only
    assert checkout["with"]["persist-credentials"] is False
    assert job["name"] == "scan"
    assert [s["name"] for s in steps if "control" in s.get("name", "")] != []


def test_the_history_scan_applies_commit_form_entries_only() -> None:  # ruling M5c-R11-1
    steps = workflows()["secrets.yml"]["jobs"]["scan"]["steps"]
    run = next(s for s in steps if s.get("name") == "history scan")["run"]
    # a bare mirror has no working tree: no .gitleaks.toml and no .gitleaksignore to read
    assert 'git clone --mirror -q "$GITHUB_WORKSPACE" "$RUNNER_TEMP/history.git"' in run
    assert "env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML" in run
    assert '--gitleaks-ignore-path "$GITHUB_WORKSPACE/.gitleaksignore-history"' in run
    assert '--log-opts="HEAD"' in run  # the mirror keeps the checkout's HEAD: the PR's merge commit, or main's tip
    assert "--config" not in run and "--baseline-path" not in run  # the default rules, no path block
    assert re.search(r'gitleaks git [^\n]*"\$RUNNER_TEMP/history\.git"[ \t]*$', run, re.M)
```

`workflows` and `ROOT` are defined in this module as Task 7's are (no test module imports another). In `ignore_problems`, an entry is a non-blank line not starting with `#`; it is well formed when it matches `_COMMIT_ENTRY` (form `"commit"`) or `_GLOBAL_ENTRY` (form `"global"`), whichever `form` names, and the line directly above it starts with `# ` and is at least 20 characters long. When that line starts with `# revoked:`, the form must be `"commit"` and the line must match `^# revoked: ([\w-]+) at ([0-9a-f]{7,40}), revoked \d{4}-\d{2}-\d{2}, confirmed by the user$`, and the entry must match `_COMMIT_ENTRY` with that rule id and a commit that starts with that short commit (decision 53).

- [ ] **Step 4: Write `.gitleaks.toml`, `.gitleaksignore` and `.gitleaksignore-history`.**
  - `.gitleaks.toml`: `[extend] useDefault = true`, then one `[[allowlists]]` block per group of fixture files (under a `/tests/` directory, or under `evals/hivewise_evals/`), each with a `description` that says what the files are and why their matches are synthetic, and `paths` holding one anchored pattern per file of the tree. It serves the snapshot scan only (decision 53).
  - `.gitleaksignore-history`: one comment line saying what the file is and that only the history scan reads it; then one commit-form entry `commit:file:rule-id:line` per synthetic finding of the history's report, a fixture file's included, from its `Commit`, `File`, `RuleID` and `StartLine` fields (the line in the commit that added it), each directly under a `# ` line giving its reason. Each revoked entry the controller wrote in Step 2 stays, with its comment line, exactly as written.
  - `.gitleaksignore`: one global entry `file:rule-id:line` per synthetic finding of the snapshot's report that no path block covers, from its `File`, `RuleID` and `StartLine` (the line in the tree), each directly under a `# ` line giving its reason. A synthetic value the tree still holds outside the fixture paths therefore has an entry in each file, each under a reason line of its own, as `ignore_problems` requires.

- [ ] **Step 5: Write `.github/workflows/secrets.yml`** to Task 7's rule (`defaults: {run: {shell: bash}}` among it, since the checksum and the snapshot steps pipe), on `push` to main and `pull_request`. Its job `scan`, with `name: scan`:
  1. Checkout with `fetch-depth: 0` and `persist-credentials: false`.
  2. Download `gitleaks_8.30.1_linux_x64.tar.gz`, check it with `sha256sum -c` against the pinned value, unpack it into `$RUNNER_TEMP/gitleaks`, and put that directory on `PATH` (`echo "$RUNNER_TEMP/gitleaks" >> "$GITHUB_PATH"`), so items 3 to 5 run plain `gitleaks git …`, the form the tests read.
  3. **The control.** In a new directory under `$RUNNER_TEMP`, `git init`, write one file holding a token-shaped value built at run time from two shell variables (so this workflow file holds no match itself), commit it, and run `gitleaks git` there with this repository's `.gitleaks.toml`, given by its absolute path (`--config "$GITHUB_WORKSPACE/.gitleaks.toml"`) and with no ignore file. The step fails unless gitleaks exits 1.
  4. **The history scan**, `name: history scan` (decision 53). `git clone --mirror -q "$GITHUB_WORKSPACE" "$RUNNER_TEMP/history.git"`, then `env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML gitleaks git --no-banner --redact --ignore-gitleaks-allow --log-opts="HEAD" --gitleaks-ignore-path "$GITHUB_WORKSPACE/.gitleaksignore-history" "$RUNNER_TEMP/history.git"`, with no `--config`: the default rules, no path block, no global entry. `--log-opts="HEAD"` reads exactly the commits the checked-out commit reaches (a pull request's merge commit, or main's tip): the mirror keeps the checkout's HEAD ("Verified"), and a branch that is not merged, with its own commit-form entries, never fails another run (ruling M5c-R12-2). It fails on any finding. It reads no merge commit's own patch and no message (Global Constraints); the next step covers the tree.
  5. **The snapshot scan**, `name: snapshot scan`. In a new directory under `$RUNNER_TEMP`: `git archive --format=tar HEAD | tar -x -C` that directory, then there `git init`, `git add -A -f`, one commit under a fixed synthetic identity given with `-c`; the step fails unless `git -C <the directory> rev-parse 'HEAD^{tree}'` equals `git rev-parse 'HEAD^{tree}'` of the checkout; then `gitleaks git --no-banner --redact --ignore-gitleaks-allow --config .gitleaks.toml --gitleaks-ignore-path . .` (the snapshot holds both files). It fails on any finding. Every tracked file is added whole in that one commit, so every line of the tree is read however it arrived, and each finding carries the line a global entry names.

- [ ] **Step 6: Run → PASS.** Run both scans by hand:
  - **The history scan:** Step 1's commands again, in a new mirror clone (`"$SCRATCH/history-2.git"`), with `--gitleaks-ignore-path <the worktree>/.gitleaksignore-history` in place of the empty directory, still with no `--config`. It exits 0 with no finding.
  - **The snapshot scan:** build Step 1's snapshot again in a new scratchpad directory, copy this task's five files into it before its one commit (they are not committed in the worktree yet, so here the tree ids differ by those five files only; from the wave gates on, the snapshot is built from the committed tree and the ids must be equal), and run `gitleaks git --no-banner --redact --ignore-gitleaks-allow --config .gitleaks.toml --gitleaks-ignore-path . .` there. It exits 0 with no finding.
  - **The unused-entry check:** in that snapshot directory, after the snapshot scan, remove the working-tree copy of the ignore file, one command per call: `rm .gitleaksignore`, then `test ! -e .gitleaksignore`. gitleaks v8.30.1 reads `<scanned directory>/.gitleaksignore` whatever `--gitleaks-ignore-path` says (decision 53), while `gitleaks git` reads the snapshot's commit, which still holds the file, so no finding moves. Then, there, run `gitleaks git --no-banner --redact --ignore-gitleaks-allow --exit-code 0 --config .gitleaks.toml --gitleaks-ignore-path <a new empty scratchpad directory> --report-format json --report-path "$SCRATCH/gitleaks/unused.json" .` (`--exit-code 0`, since this run is meant to report the globally ignored findings). Read the global entries from the worktree's `.gitleaksignore`.
    - **The control:** when there is at least one global entry, the report holds at least one finding. If it holds none, either the run read an ignore file or every global entry is stale: stop, delete nothing, and report it to the controller, who tells the two apart by hand.
    - Otherwise the set of `File:RuleID:StartLine` in the report must equal the set of global entries. A global entry with no finding behind it is deleted, with its reason line. A finding with no global entry cannot occur once the snapshot scan has exited 0, and stops the task if it does.
  - Then the control by hand in the scratchpad, as the workflow does it: gitleaks exits 1.

  Report the three exit codes, whether the unused-entry check's control held and its two sets are equal, and the count of path blocks and of entries in each ignore file.

- [ ] **Step 7: Bite checks**, on scratchpad copies:
  - (a) in `.gitleaks.toml`, add a block with `regexes = ['''.*''']`: `test_the_allowlist_is_by_path_only_and_every_block_says_why` fails.
  - (b) add a block whose path is `^docs/superpowers/plans/x\.md$`: `test_every_allowlisted_path_is_a_fixture_and_none_is_under_docs` fails.
  - (c) add a path `^core/tests/a.py$` (an unescaped dot): `test_the_allowlist_is_by_path_only_and_every_block_says_why` fails.
  - (d) delete one entry from a scratchpad copy of `.gitleaksignore-history`, and rerun Step 6's history scan with `--gitleaks-ignore-path` naming that copy: it exits 1.
  - (e) delete one global ignore entry, or add one line above a snapshot finding in the snapshot's copy of its file, and rerun Step 6's snapshot scan: it exits 1.
  - (f) in a scratchpad copy of `secrets.yml`, remove the snapshot step: `test_the_scan_reads_the_whole_history_and_proves_it_can_fail` fails.
  - (g) no path block reaches the history: in a scratchpad copy of `.gitleaksignore-history`, delete the commit-form entry of a finding in a file a path block of `.gitleaks.toml` covers, and rerun Step 6's history scan with `--gitleaks-ignore-path` naming that copy: it exits 1.
  - (h) in a scratchpad copy of `secrets.yml`, add `--config .gitleaks.toml` to the history step: `test_the_history_scan_applies_commit_form_entries_only` fails. No global entry reaches the history because the scan reads only the file `--gitleaks-ignore-path` names and a mirror with no working tree; this test and (h) pin that form.

  The worktree is never edited for these bites. If the triage found no history finding, (d) and (g) have no entry to use, and if it found no snapshot finding outside the fixture paths, (e) has none; the task report says so, and the workflow's control step is then the scans' only bite.

- [ ] **Step 8: The task gate**, with `server/tests/test_gitleaks_config.py` and `server/tests/test_ci_workflow.py`. Commit:

```bash
git add .gitleaks.toml .gitleaksignore .gitleaksignore-history .github/workflows/secrets.yml server/tests/test_gitleaks_config.py
git commit -m "ci: scan the whole history for secrets, with a control and each synthetic finding justified"
```

---

### Task 9: The sweep for private material, and the tool that checks for it

Builds Decision 2's option A. Under B, `docs/superpowers/plans/` is removed (`git rm -r`) and the records' links to it are left as text. Under C, `docs/superpowers/` is removed. Under either, the removed files stay in the history Decision 3's option A publishes.

Builds Decision 11's keep-the-URL answer (U5c-11b).

**Files:**
- Create: `release/public-by-design.txt`, `release/public-history.txt`, `release/private_check.py`
- Modify: `docs/superpowers/**` (path rewrites only), `docs/pilot/m4-pilot-runbook.md`, `docs/hivewise-in-plain-words.html`, `.gitignore`
- Test: `core/tests/test_repo_hygiene.py`, `core/tests/test_private_check.py`

**Interfaces:**
- Consumes: Task 6's `core/NOTICE` and `connectors/NOTICE`; Decision 11 (this task writes no identity; its `NOTICE` answer sets the entries).
- Produces:
  - `core/tests/test_repo_hygiene.py`, which every later task must keep green. Tasks 12 to 14 write no home path, no real address, and no account handle or repository URL (they write `<owner>/hivewise`). A line that must name one is reported to the controller by path and line, never quoted, and gets its entry in `release/public-by-design.txt`, with its path in `PUBLIC_BY_DESIGN_PATHS`, only by the controller's commit at the Wave E gate (Tasks 12 and 13), except Task 13's own entry under Decision 9's option B; Task 14 adds none. Likewise Tasks 10 to 13 write no synthetic address off the example domains and no internal host outside an example suffix unless one is needed; such a line is reported to the controller by path and line, and its `ADDRESS_FIXTURES` entry is the controller's commit at the wave gate ("The shared files").
  - `release/public-by-design.txt`: UTF-8, one entry per line as `<path>\t<line>\t<reason>`, where `<path>` is one tracked file (no directory, no `*`, `?` or `[`, never the list itself), `<line>` is one whole line that file holds, character for character, and `<reason>` is at least 10 characters; one entry per path; a line starting with `#`, and a blank line, is a comment. An entry exempts exactly the lines of its own file equal to its `<line>`, nothing else.
  - `release/public-history.txt` (rulings M5c-R10-2 and M5c-R11-1): UTF-8, one entry per line as `<kind>\t<location>\t<entry>\t<reason>`. `<kind>` is `name:`, `address:`, `host:` or `home:` followed by a history place (`patch`, `patch-path`, `message`, `tag-message` or `identity`), or the bare `merge-line`; never a tree place, never `ref` (a ref's place moves when refs are added or removed, so a ref name that holds a hit is renamed or deleted on the remote instead) and never `file`. `<location>` is exactly the location `check_history` or `check_merges` prints for that hit (a commit or tag id, then a path and line, `message:<line>`, a field or `path#<n>`; never the matched text). `<entry>` is exactly the hit's `entry` as the tool prints it: for a `name:` kind the one private-list entry it matched, by its place in the list; for an `address:`, `host:` or `home:` kind the one match, by its place among every raw match of that kind at that location, counted before any clearing or subtraction (Step 3's "Shapes"), so it depends only on the history's own text; 0 for `merge-line`. `<reason>` is at least 10 characters. One entry per kind, location and entry; comments as above. An entry exempts exactly that one hit in the history, nothing in the tree: two private names at one location are two hits and need two entries. **The pin.** When any entry's kind starts with `name:`, the file holds, above its entries, one comment line `# private-list: <n> entries, hmac-sha256 <64 hex digits>`: `<n>` is the private list's length when its last `name:` entry was accepted, and the digest is HMAC-SHA256, under the local key the file `HIVEWISE_LIST_KEY` names, of the list's first `<n>` entries joined by `\n`; it holds no entry's text and cannot be checked without the key. `python -m release.private_check --list-digest` prints that line for the list as it is, and only the controller writes it. The private list is append-only: the tool refuses (exit 2) a list shorter than `<n>`, or whose first `<n>` entries give another digest, so no entry an accepted hit names can be removed or moved. Task 9 writes the file's comment line only; only Task 14 Step 5 adds entries, each one a hit the user accepted as public, or a `merge-line` the controller has read.
  - `release/private_check.py`, the only private-material check Task 14 runs. Standard library only, on Python 3.12 or later (the workspace's `requires-python` and `.python-version`). Every git subprocess it runs, the checks' and `control`'s alike, runs with `capture_output=True` and `stdin=subprocess.DEVNULL`, so no child ever writes to the terminal. It is in no package and no image: no `pyproject.toml` names it, and the Dockerfile copies the package directories only. Tests import it as `release.private_check` (the root `conftest.py` puts the repository root on `sys.path`); Task 14 runs `python -m release.private_check` from the root. `[tool.mypy] packages` is Task 6's and does not name it, so this task's gate runs mypy on it by path; ruff reads it with the rest.

    ```python
    PRIVATE_LIST_ENV = "HIVEWISE_PRIVATE_LIST"   # names the private list: a file outside the repository
    TREE_LIST_ENV = "HIVEWISE_TREE_LIST"         # names the tree-only list: a file outside the repository
    PUBLIC_LIST_ENV = "HIVEWISE_PUBLIC_LIST"     # names the public list: the user's own addresses and home login(s)
    LIST_KEY_ENV = "HIVEWISE_LIST_KEY"           # names the local key of the private list's pin
    PUBLIC_BY_DESIGN = "release/public-by-design.txt"
    PUBLIC_HISTORY = "release/public-history.txt"
    SYNTHETIC_HOMES = frozenset({"dev", "priya", "alice", "runner", "..."})
    # A home directory as a path (/Users/<name>) and as agent tools write one into a directory
    # name (-Users-<name>-…). In the path form the name ends at a slash, so a login with a dash
    # is read whole; only in the dash form does it end at a dash.
    HOME_PATH = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]+)")
    HOME_DASHED = re.compile(r"-(?:Users|home)-([A-Za-z0-9._]+)")
    # The generic shapes, read in the tree by the hygiene test and in the history by this tool
    # (ruling M5c-R11-1). Moved here from the hygiene test, which imports them.
    EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
    # The whole dotted name that holds an internal, corp or lan label, so a name that goes on
    # under an example suffix is read whole and cleared by synthetic_host.
    INTERNAL_HOST = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:internal|corp|lan)(?:\.[A-Za-z0-9-]+)*\b",
                               re.IGNORECASE)
    # Domains reserved for examples (RFC 2606, RFC 6761).
    EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example.test",
                       "example.invalid", "hivewise.invalid")
    EXAMPLE_SUFFIXES = (".test", ".invalid", ".example", ".example.com", ".example.org",
                        ".example.net", ".example.test")
    # Allowed in any file: the two no-reply senders of a commit trailer, and the user of an
    # scp-style remote (git@github.com:owner/repo), which is no mailbox.
    ALLOWED_ADDRESSES = frozenset({"noreply@anthropic.com", "noreply@github.com", "git@github.com"})
    # file -> (why, what it may hold). Never a whole file: any other address or host in a listed
    # file is still reported. An entry is a made-up domain ("b.com") or a whole internal host
    # as INTERNAL_HOST reads it ("db." + "internal"), or, for a domain real people have mail at,
    # one whole address ("alice@" + "github.com"). All lowercase. Every address and host literal
    # in this module and in both test modules is written by concatenation, so none matches itself.
    ADDRESS_FIXTURES: dict[str, tuple[str, frozenset[str]]] = {
        "core/tests/test_privacy_redact.py": (
            "the email rule's own cases",
            frozenset({"b.com", "y.com", "b.co", "bb.cc", "gg.hh", "b..com", "-b.com",
                       "b.cd.ef-gh.ij", "db." + "internal"}),
        ),
        "evals/hivewise_evals/corpus/expectations.jsonl": (
            "the corpus expectation that quotes the planted DSN's host",
            frozenset({"db." + "internal"}),
        ),
        # this plan's tracked copy: its entry is added by the controller with the copy (Step 6)
        # one entry for each of the other seven address files of "What the tree holds today",
        # each holding exactly what Step 2's hits in that file need, the host "db." + "internal"
        # among them for the three that hold it, and each synthetic host Step 3's search
        # finds, in its own file's set
    }
    # Domains real people have mail at: never exempted as a bare domain.
    REAL_DOMAINS = frozenset({"github.com", "anthropic.com"})

    @dataclass(frozen=True)
    class Hit:
        kind: str       # one of KINDS below
        location: str   # never the matched value
        entry: int = 0  # never the value: a name: kind's matched list entry, by its place (from 1);
                        # an address:, host: or home: kind's match, by its place among every raw
                        # match of that kind at that location, before any clearing (from 1);
                        # 0 for every other kind

    @dataclass(frozen=True)
    class Accepted:     # release/public-history.txt, parsed
        pin: tuple[int, str] | None              # (n, hex digest) of the `# private-list:` line
        hits: frozenset[tuple[str, str, int]]    # {(kind, location, entry)}

    class PrivateListError(Exception): ...   # its message is one fixed reason, never a value

    def home_owners(text: str) -> frozenset[str]: ...            # each home owner no SYNTHETIC_HOMES name is, casefolded
    def names_a_home(text: str) -> bool: ...                     # bool(home_owners(text))
    def synthetic_address(address: str, path: str | None) -> bool: ...
    def synthetic_host(host: str, path: str | None) -> bool: ...
    def public_by_design(root: Path) -> dict[str, frozenset[str]]: ...   # {} when the file is absent
    def public_history(root: Path) -> Accepted: ...              # Accepted(None, frozenset()) when absent
    def entry_problems(root: Path) -> list[Hit]: ...              # both files' form
    def private_list(repo: Path, env: str = PRIVATE_LIST_ENV) -> tuple[str, ...]: ...  # raises PrivateListError
    def list_key(repo: Path) -> bytes: ...                        # raises PrivateListError
    def list_digest(entries: Sequence[str], key: bytes) -> str: ...  # HMAC-SHA256, hex
    def check_tree(root: Path) -> list[Hit]: ...
    def check_history(repo: Path, since: str | None) -> list[Hit]: ...
    def check_identities(repo: Path, since: str | None, public_name: str, public_email: str) -> list[Hit]: ...
    def check_merges(repo: Path, since: str | None) -> list[Hit]: ...
    def check_files(root: Path) -> list[Hit]: ...                 # a directory of dumped text, no git
    def identity_kinds(repo: Path) -> dict[str, int]: ...         # {"noreply": n, "bot": n, "other": n}
    def control(private: Sequence[str], tree: Sequence[str]) -> list[str]: ...  # the kinds its planted repository missed
    def main(argv: Sequence[str] | None = None) -> int: ...

    if __name__ == "__main__":
        raise SystemExit(main())
    ```

    The kinds and their locations, where `<sha>` is a commit's or an annotated tag object's id:

    | Kind | Location | From |
    | --- | --- | --- |
    | `name:<place>`, `home:<place>`, `address:<place>`, `host:<place>` | as the place gives | a private-list or, in the tree, tree-list entry (case-insensitive); a home `home_owners` returns; an `EMAIL` match `synthetic_address` does not clear; an `INTERNAL_HOST` match `synthetic_host` does not clear (Step 3, "Shapes") |
    | place `tree-path` | `#<n>`, the path's place in `git ls-tree -r -z --name-only HEAD`, counted from 1 | `check_tree` |
    | place `tree-line` | `<path>:<line>` | `check_tree` |
    | place `patch` | `<sha> <path>:<line in the new file>` | `check_history` |
    | place `patch-path` | `<sha> path#<n>`, the path's place in that commit's `git diff-tree -r -z --no-renames --name-only` listing (against the empty tree for a root commit, its first parent otherwise), counted from 1 | `check_history`: every path a commit adds, changes or deletes, so a path only the history holds, an empty file's among them, is read |
    | place `message`, `tag-message` | `<sha> message:<line>` | `check_history` |
    | place `identity` | `<sha> author-name`, `author-email`, `committer-name`, `committer-email`, `tagger-name` or `tagger-email` | `check_history` |
    | place `ref` | `ref#<n>`, its place in `git for-each-ref`, counted from 1 | `check_history` with `since=None`; never accepted in `release/public-history.txt` |
    | place `file` | `<path relative to the directory>:<line>` | `check_files` |
    | `list` | `release/public-by-design.txt:<line>` or `release/public-history.txt:<line>` | `entry_problems` (both files' form, the pin line's among them), and so `check_tree`; and `check_history` with `since=None`, for each `release/public-history.txt` entry that is malformed, names a `ref` place, names a private-list entry beyond the pin's `<n>`, or names no hit it would otherwise report |
    | `dirty` | `<path>`, or `#<n>`, its place in `git diff --name-only -z HEAD` | `check_tree`: a tracked file that differs from HEAD, a file missing on disk among them |
    | `not-public` | `<sha> <field>`, the field names above | `check_identities` |
    | `header` | `<sha> header#<n>`, the header's place in the object, counted from 1 | `check_identities` |
    | `merge-line` | `<sha> <path>:<line>` | `check_merges`; accepted in `release/public-history.txt` with entry 0 once the controller has read it (Task 14 Step 5) |

    A path that itself holds anything a check matches (an entry of any of the three lists, a home, an address or an internal host) is written `#<n>`, its place in that listing, in every location, history locations included: in `check_tree`'s and `dirty`'s, the listings above; in every `patch` and `merge-line` location, the commit-local `path#<n>` of `patch-path` (`<sha> path#<n>:<line>`); in `check_files`', its place in that function's sorted listing. So no location the tool prints, and none copied from it into `release/public-history.txt`, holds a matched value.

**What the tree holds today** (read 2026-11-30 by running Step 1's patterns over the tracked files; counts and domains only):
- **Home paths.** `/Users/<name>` under four names. One is real, 50 times, in 13 plans and 1 record. Three are synthetic test data (`dev`, `priya`, and a literal `...`). `/home/<name>` under three synthetic names (`dev`, `alice`, `runner`). The dash form agent tools write (`-Users-<name>-…`) appears in file contents and in 15 tracked paths, all under the synthetic `dev` (`connectors/tests/fixtures/claude/-Users-dev-projects-ledger/` and its neighbour).
- **Addresses off the example domains**, compared lowercased, in 15 tracked files. Seven hold only `git@github.com`, the user of an scp-style remote and no mailbox: `core/hivewise_core/testing/contract.py`, `core/tests/test_serving.py`, `harvester/tests/test_cli.py`, `test_hook.py`, `test_mcp_server.py`, `evals/hivewise_evals/seed/items.jsonl` and the M1 plan. The other eight hold synthetic addresses that need an entry in `ADDRESS_FIXTURES`:
  - `core/tests/test_privacy_redact.py`: the email rule's cases, on `b.com`, `y.com`, `b.co`, `bb.cc`, `gg.hh`, `b..com`, `-b.com`, `b.cd.ef-gh.ij` and `db.internal`.
  - `core/tests/test_project.py`: one URL-userinfo address on `github.com`.
  - `evals/hivewise_evals/privacy/planted.jsonl`: a planted token as a URL's userinfo on `github.com`, and `db.internal`. `evals/hivewise_evals/corpus/memory/reporting-job.md`: `db.internal`.
  - Under `docs/superpowers/`, quoting those same cases: the M5a record (`b.com`, `y.com`), the M5 plan (`b.com`, `y.com`), the M5b plan (the redaction set above without `db.internal`), and the M2a plan (one `github.com` userinfo address and `db.internal`).
  - No address in the tree is on `anthropic.com` or is `noreply@github.com` outside this plan's own text; both stay allowed for the commit trailer this plan quotes. This plan writes GitHub's no-reply forms as `<ID>+<USERNAME>@users.noreply.github.com`, which `EMAIL` cannot match, so its tracked copy adds no file to this list of addresses; it does hold the host `db.internal`, and gets its own set when it enters the repository (Step 6).
- **Internal hosts** (`INTERNAL_HOST`, read as the whole dotted name; read 2026-12-03), in 8 tracked files, each also in the history. `db.internal` in `core/tests/test_privacy_redact.py` (lines 48, 372, 373), the M2a plan (575), `evals/hivewise_evals/corpus/expectations.jsonl` (34), `evals/hivewise_evals/corpus/memory/reporting-job.md` (1) and `evals/hivewise_evals/privacy/planted.jsonl` (23, 33): each file's set holds it. `db.internal.example.com` (`test_privacy_redact.py:223`) and `deploy.internal.example.com` (`core/hivewise_core/testing/contract.py:1095`, `core/tests/test_schema.py:124`, the M3b record's line 78) end under the example suffix `.example.com`, which `synthetic_host` clears, so those three files need no set.
- **The GitHub handle.** In `NOTICE` line 10 only (session-browser's URL); in no other tracked file, and in no commit message but 15 merge messages.
- **Unreadable files.** None: every tracked file is UTF-8 text.
- **Ignore rules.** `.superpowers/` is untracked. Its `sdd/` directory holds a `.gitignore` of its own (`*`), so `.superpowers/sdd/x` is already ignored, by that nested file, while `.superpowers/x` is not. `.claude/` is not ignored by the repository's `.gitignore`, nor are `device.key` and `enrolment.json`. `kb.toml` and `.env` already are.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_repo_hygiene.py
from release.private_check import (ADDRESS_FIXTURES, EMAIL, INTERNAL_HOST, PUBLIC_BY_DESIGN,
                                   REAL_DOMAINS, entry_problems, names_a_home, public_by_design,
                                   synthetic_address, synthetic_host)

ROOT = Path(__file__).resolve().parents[2]
# Tracked files that are not UTF-8 text, each with why. None at c27d01e.
BINARY_FILES: dict[str, str] = {}
# The only paths release/public-by-design.txt may name: Decision 11's keep-the-URL answer.
# Task 13 adds "SECURITY.md" under Decision 9's option B. A new path is a change to this
# line, which the controller approves.
PUBLIC_BY_DESIGN_PATHS = frozenset({"NOTICE", "core/NOTICE", "connectors/NOTICE"})


def _tracked() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    return [ROOT / name for name in out.stdout.decode().split("\0") if name]


def _text(path: Path) -> str | None:
    """The file as UTF-8 text; None when it cannot be read or decoded."""


def unreadable(paths: Iterable[Path]) -> list[str]:
    """`<file>:0` for each file `_text` cannot read that BINARY_FILES does not name. A file
    no check can read is never passed over in silence."""


def home_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line `names_a_home` holds, and `<file>:0` when the file's own
    path, relative to ROOT, names one. A line equal to one of its own file's
    `public_by_design(ROOT)` lines is skipped. In PUBLIC_BY_DESIGN itself each comment line is
    read whole and each entry's path and reason columns are read; only the line column, which
    `entry_problems` proves equals a line of its own file, is skipped."""


def address_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line holding an `EMAIL` match that `synthetic_address(address,
    <the file's path relative to ROOT>)` does not clear: the same rule `release/private_check.py`
    applies to every revision in the history. Skips and reads as home_hits does."""


def host_hits(paths: Iterable[Path]) -> list[str]:
    """`<file>:<line>` for each line holding an `INTERNAL_HOST` match that `synthetic_host(host,
    <the file's path relative to ROOT>)` does not clear: the rule `check_history` applies to every
    revision. Skips and reads as home_hits does."""


def test_no_tracked_file_names_a_real_home_directory() -> None:
    hits = home_hits(_tracked())
    assert hits == []  # paths and line numbers only: a CI log is public


def test_no_tracked_file_holds_an_address_off_the_example_domains() -> None:
    assert address_hits(p for p in _tracked() if p.name != "uv.lock") == []


def test_no_tracked_file_holds_an_internal_host() -> None:
    assert host_hits(_tracked()) == []


def test_every_tracked_file_can_be_read() -> None:
    assert unreadable(_tracked()) == []


def test_the_checks_can_find_what_they_look_for(tmp_path: Path, monkeypatch) -> None:
    # ROOT is patched to tmp_path, and release.private_check.ADDRESS_FIXTURES to
    # {"planted.md": ("a control", frozenset({"b.com", "db." + "internal"}))}
    planted = tmp_path / "planted.md"
    planted.write_text(
        "see /Users/" + "someone" + "/notes\n"                      # 1: a path
        "in ~/.claude/projects/-Users-" + "someone" + "-work/x\n"   # 2: the dash form
        "mail a@" + "b.com\n"                                       # 3: this file's listed domain
        "mail a.person@" + "corp-mail.io\n"                         # 4: an address it does not list
        "mail A.Person@" + "Corp-Mail.IO\n"                         # 5: the same, in capitals
        "clone git@" + "github.com:acme/kb.git\n"                   # 6: an scp-style remote
        "mail someone@" + "github.com\n"                            # 7: not the remote's user
        "see /home/" + "dev-" + "someone" + "/x\n"                  # 8: a synthetic name, then a dash
        "kept /Users/" + "someone" + " at kept@" + "corp-mail.io\n"  # 9: public by design
        "kept /Users/" + "someone" + " at kept@" + "corp-mail.io.\n" # 10: not that line exactly
        "on build01." + "corp\n"                                      # 11: a host it does not list
        "on db." + "internal:5432\n"                                  # 12: this file's listed host
        "on deploy." + "internal.example.com\n"                       # 13: under an example suffix
    )
    kept = "kept /Users/" + "someone" + " at kept@" + "corp-mail.io"
    other = tmp_path / "other.md"
    other.write_text(kept + "\n")  # line 9 exactly, in a file with no entry of its own
    (tmp_path / "release").mkdir()
    listed = tmp_path / "release" / "public-by-design.txt"
    listed.write_text(
        "# a control from /Users/" + "someone" + "/x\n"              # 1: a comment is read
        f"planted.md\t{kept}\tkept on purpose, ask x@" + "corp-mail.io\n")  # 2: a reason is read
    named = tmp_path / ("-Users-" + "someone" + "-work") / "notes.md"
    named.parent.mkdir()
    named.write_text("nothing here\n")
    blob = tmp_path / "blob.bin"
    blob.write_bytes(b"\xff\xfe\x00")
    assert home_hits([planted, named, other, listed]) == [
        "planted.md:1", "planted.md:2", "planted.md:8", "planted.md:10",
        f"{named.relative_to(tmp_path)}:0", "other.md:1", "release/public-by-design.txt:1"]
    assert address_hits([planted, other, listed]) == [
        "planted.md:4", "planted.md:5", "planted.md:7", "planted.md:10",
        "other.md:1", "release/public-by-design.txt:2"]
    assert host_hits([planted, other, listed]) == ["planted.md:11"]
    assert unreadable([planted, blob]) == ["blob.bin:0"]


def test_every_public_by_design_entry_is_exact_and_says_why() -> None:
    assert entry_problems(ROOT) == []  # exact, tracked, no pattern, not the list, one per path, a reason
    assert set(public_by_design(ROOT)) == PUBLIC_BY_DESIGN_PATHS


def test_every_address_fixture_is_exact_and_says_why() -> None:
    for name, (why, held) in ADDRESS_FIXTURES.items():
        text = (ROOT / name).read_text(encoding="utf-8").lower()
        assert len(why) >= 10 and held
        assert [entry for entry in held if entry not in text] == []  # no entry the file lacks
        assert not held & REAL_DOMAINS  # a real domain is exempted one address at a time
    for name, why in BINARY_FILES.items():
        assert (ROOT / name).is_file() and len(why) >= 10


@pytest.mark.parametrize("path", [".superpowers/x", ".claude/x", "device.key", "enrolment.json"])
def test_local_state_is_ignored_by_the_root_file(path: str) -> None:
    found = subprocess.run(["git", "check-ignore", "-v", path], cwd=ROOT,
                           capture_output=True, text=True)
    assert found.returncode == 0
    # the root file's own rule: not a nested .gitignore, and not a personal ignore file
    assert found.stdout.startswith(".gitignore:")
```

```python
# core/tests/test_private_check.py — git through subprocess on tmp_path repositories only; no network
from release.private_check import (PUBLIC_BY_DESIGN, PUBLIC_HISTORY, Hit, PrivateListError,
                                   check_files, check_history, check_identities, check_merges,
                                   check_tree, control, entry_problems, identity_kinds,
                                   list_digest, list_key, main, private_list)

ROOT = Path(__file__).resolve().parents[2]
PLANTED = "zq" + "xplanted"                    # the synthetic private string: the private list's entry 1
SECOND = "zq" + "xsecond"                      # the private list's entry 2
TREE_ONLY = "zq" + "xmachine"                  # the synthetic machine name: on the tree list only
HOME = "/Users/" + "someone" + "/x"            # a home no synthetic name owns
ADDRESS = "a.person@" + "corp-mail.io"         # an address off the example domains, on no list
HOST = "build01." + "corp"                     # an internal hostname, on no list
OWN_ADDRESS = "me@" + "own-mail.io"            # the user's own address: on the public list
OWN_LOGIN = "own" + "login"                    # the user's own home login: on the public list
PUBLIC = ("Public Name", "public@" + "example.test")
OTHER = ("Other Name", "other@" + "example.test")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    """`tmp_path / "repo"`, made with `git init`. GIT_CONFIG_GLOBAL=os.devnull and
    GIT_CONFIG_NOSYSTEM=1, so no machine config is read. `tmp_path / "private.txt"` holds
    PLANTED and SECOND, in that order, and is named by HIVEWISE_PRIVATE_LIST; `tmp_path /
    "tree.txt"` holds TREE_ONLY and is named by HIVEWISE_TREE_LIST; `tmp_path / "public.txt"`
    holds OWN_ADDRESS and OWN_LOGIN and is named by HIVEWISE_PUBLIC_LIST; `tmp_path /
    "list.key"` holds 64 random hex digits and is named by HIVEWISE_LIST_KEY."""


def commit(repo: Path, files: dict[str, str | bytes], message: str = "m", *,
           author: tuple[str, str] = PUBLIC, committer: tuple[str, str] = PUBLIC,
           config: tuple[str, ...] = ()) -> str:
    """Writes the files, `git add -A`, commits with the four GIT_AUTHOR_/GIT_COMMITTER_
    variables and any `-c` settings in `config`; returns the commit id."""


def tag(repo: Path, name: str, message: str = "t", *, tagger: tuple[str, str] = PUBLIC) -> str:
    """`git tag -a`, the tagger set by GIT_COMMITTER_NAME and _EMAIL; returns the tag object's id."""


def merge(repo: Path, resolution: str, message: str) -> str:
    """Two branches change line 1 of c.md differently; their merge conflicts and is resolved to
    `resolution`, a line neither parent holds, then committed with `message`; returns its id."""


def test_a_tree_line_and_a_tree_path_are_reported(repo: Path) -> None:
    commit(repo, {"a.md": f"ok\nsee {PLANTED}\nsee {HOME}\n", f"{PLANTED}/b.md": "ok\n"})
    hits = check_tree(repo)
    assert Hit("name:tree-line", "a.md:2", 1) in hits and Hit("home:tree-line", "a.md:3", 1) in hits
    assert Hit("name:tree-path", "#2", 1) in hits  # by its place, never by the path


def test_a_tracked_file_that_differs_from_head_is_reported(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    (repo / "a.md").write_text("changed\n")
    assert Hit("dirty", "a.md") in check_tree(repo)


def test_a_tracked_file_missing_on_disk_is_dirty_and_never_named(repo: Path, capfd) -> None:
    commit(repo, {"a.md": "ok\n", f"{PLANTED}/b.md": "ok\n"})
    (repo / PLANTED / "b.md").unlink()
    assert Hit("dirty", "#1") in check_tree(repo)  # its place in `git diff --name-only -z HEAD`
    code = main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]])
    out = capfd.readouterr()
    assert code != 0 and PLANTED not in out.out + out.err


def test_a_patch_and_a_message_are_reported(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    sha = commit(repo, {"a.md": f"ok\n{PLANTED}\n"}, f"subject\n\nbody {HOME}\n")
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:2", 1) in hits and Hit("home:message", f"{sha} message:3", 1) in hits


def test_a_path_only_the_history_holds_is_read(repo: Path) -> None:
    sha = commit(repo, {f"{PLANTED}/b.md": ""})  # an empty file: it adds no line
    git(repo, "rm", "-q", f"{PLANTED}/b.md")
    commit(repo, {}, "gone")
    assert Hit("name:patch-path", f"{sha} path#1", 1) in check_history(repo, None)


def test_a_merge_is_read_its_message_and_its_resolution(repo: Path) -> None:
    sha = merge(repo, f"resolved {PLANTED}", f"Merge {PLANTED}")
    hits = check_history(repo, None)
    assert Hit("name:message", f"{sha} message:1", 1) in hits and Hit("name:patch", f"{sha} c.md:1", 1) in hits
    assert Hit("merge-line", f"{sha} c.md:1") in check_merges(repo, None)


def test_a_clean_merge_reports_its_side_commit_only(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    home = git(repo, "branch", "--show-current")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"x.md": f"{PLANTED}\n"})
    git(repo, "checkout", "-q", home)
    commit(repo, {"b.md": "ok\n"})
    git(repo, "-c", "user.name=m", "-c", "user.email=m@example.test", "merge", "-q", "--no-ff", "--no-edit", "side")
    hits = [h for h in check_history(repo, None) if h.kind.startswith("name:")]
    assert hits == [Hit("name:patch", f"{side} x.md:1", 1)]  # once, at the side commit; none at the merge


def test_a_blank_resolution_line_is_not_a_merge_line(repo: Path) -> None:
    merge(repo, "", "Merge")
    assert check_merges(repo, None) == []


@pytest.mark.parametrize("field", ["author-name", "author-email", "committer-name", "committer-email"])
def test_every_commit_identity_field_is_read(repo: Path, field: str) -> None:
    # PLANTED in that one field: as the name, or as the local part of an example.test address
    sha = commit(repo, {"a.md": "ok\n"}, **planted_identity(field))
    assert Hit("name:identity", f"{sha} {field}", 1) in check_history(repo, None)


@pytest.mark.parametrize("field", ["tagger-name", "tagger-email"])
def test_an_annotated_tags_tagger_and_message_are_read(repo: Path, field: str) -> None:
    commit(repo, {"a.md": "ok\n"})
    sha = tag(repo, "v1", f"release {PLANTED}", tagger=planted_pair(field))
    hits = check_history(repo, None)
    assert Hit("name:identity", f"{sha} {field}", 1) in hits and Hit("name:tag-message", f"{sha} message:1", 1) in hits


def test_a_ref_name_is_read_by_its_place(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    git(repo, "branch", f"feature/{PLANTED}")
    hits = [h for h in check_history(repo, None) if h.kind == "name:ref"]
    assert len(hits) == 1 and PLANTED not in hits[0].location


def test_since_reads_only_the_commits_after_it(repo: Path) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n"})
    commit(repo, {"b.md": "ok\n"})
    assert check_history(repo, first) == [] and check_history(repo, None) != []
    home = git(repo, "branch", "--show-current")  # an orphan checkout leaves no @{-1}
    git(repo, "checkout", "-q", "--orphan", "side")
    elsewhere = commit(repo, {"c.md": "ok\n"})
    git(repo, "checkout", "-q", home)
    with pytest.raises(ValueError):
        check_history(repo, elsewhere)  # not an ancestor of HEAD


def test_a_synthetic_home_is_not_a_hit_and_a_longer_name_is(repo: Path) -> None:
    commit(repo, {"a.md": "/home/" + "dev" + "/x\n-Users-" + "dev" + "-work\n/home/" + "dev-" + "someone" + "/x\n"})
    assert check_tree(repo) == [Hit("home:tree-line", "a.md:3", 1)]


def test_paths_git_would_quote_are_read(repo: Path) -> None:
    sha = commit(repo, {"dir é/t\tab.md": f"{PLANTED}\n", 'q"uote.md': f"{PLANTED}\n"})
    assert len([h for h in check_history(repo, None) if h.kind == "name:patch" and h.location.startswith(sha)]) == 2
    assert len([h for h in check_tree(repo) if h.kind == "name:tree-line"]) == 2


def test_the_repository_config_cannot_hide_a_line(repo: Path) -> None:
    for key, value in (("color.ui", "always"), ("color.diff", "always"), ("diff.noprefix", "true"),
                       ("diff.external", "false"), ("core.quotePath", "true")):
        git(repo, "config", key, value)
    sha = commit(repo, {"a.md": f"{PLANTED}\n"})
    assert Hit("name:patch", f"{sha} a.md:1", 1) in check_history(repo, None)


def test_a_binary_file_is_read(repo: Path) -> None:
    sha = commit(repo, {"blob.bin": b"\x00\xff" + PLANTED.encode() + b"\n"})
    assert Hit("name:tree-line", "blob.bin:1", 1) in check_tree(repo)
    assert Hit("name:patch", f"{sha} blob.bin:1", 1) in check_history(repo, None)


def test_public_by_design_lines_are_subtracted_exactly(repo: Path) -> None:
    kept = f"kept {PLANTED}"
    sha = commit(repo, {"a.md": f"{kept}\n{kept}.\n", "b.md": f"{kept}\n",
                        PUBLIC_BY_DESIGN: f"# {HOME}\na.md\t{kept}\tthe control's line kept on purpose\n"})
    tree, history = check_tree(repo), check_history(repo, None)
    assert Hit("name:tree-line", "a.md:1", 1) not in tree and Hit("name:tree-line", "a.md:2", 1) in tree
    assert Hit("name:tree-line", "b.md:1", 1) in tree                   # only in its own file
    assert Hit("home:tree-line", f"{PUBLIC_BY_DESIGN}:1", 1) in tree     # the list's comments are read
    assert [h for h in tree if h.location == f"{PUBLIC_BY_DESIGN}:2"] == []  # its line column is not
    assert Hit("name:patch", f"{sha} a.md:1", 1) not in history and Hit("name:patch", f"{sha} a.md:2", 1) in history


REASON = "the control's line kept on purpose"


@pytest.mark.parametrize("entry", [
    f"a.md\tnot a line a.md holds\t{REASON}",     # matches nothing
    f"docs\tok\t{REASON}",                         # a directory
    f"*.md\tok\t{REASON}",                         # a pattern
    f"untracked.md\tok\t{REASON}",                 # not tracked
    f"{PUBLIC_BY_DESIGN}\t# the list\t{REASON}",   # the list itself, naming a line it holds
    "a.md\tok\tshort",                             # a reason under 10 characters
    "a.md\tok",                                    # two columns
])
def test_an_inexact_entry_fails(repo: Path, entry: str) -> None:
    commit(repo, {"a.md": "ok\n", "docs/x.md": "ok\n", PUBLIC_BY_DESIGN: f"# the list\n{entry}\n"})
    (repo / "untracked.md").write_text("ok\n")  # after the commit, so never added
    assert entry_problems(repo) == [Hit("list", f"{PUBLIC_BY_DESIGN}:2")]
    assert Hit("list", f"{PUBLIC_BY_DESIGN}:2") in check_tree(repo)


def test_two_entries_for_one_path_fail(repo: Path) -> None:
    commit(repo, {"a.md": "ok\nfine\n", PUBLIC_BY_DESIGN: f"a.md\tok\t{REASON}\na.md\tfine\t{REASON}\n"})
    assert entry_problems(repo) == [Hit("list", f"{PUBLIC_BY_DESIGN}:2")]


def test_an_accepted_history_hit_is_subtracted_exactly(repo: Path) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n{PLANTED}\n"})
    commit(repo, {"a.md": "ok\n", PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{first} a.md:1\t1\t{REASON}\n"})
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{first} a.md:1", 1) not in hits  # that one hit only
    assert Hit("name:patch", f"{first} a.md:2", 1) in hits      # not its file, not its value
    assert [h for h in hits if h.kind == "list"] == []


@pytest.mark.parametrize("entry", [
    "name:patch\t{first} a.md:9\t1\t" + REASON,     # names no hit
    "name:patch\t{first} a.md:1\t2\t" + REASON,     # names entry 2, which matched nothing there
    "dirty\ta.md\t0\t" + REASON,                    # not a history kind
    "name:tree-line\ta.md:1\t1\t" + REASON,         # a tree kind: the tree is never exempted here
    "name:ref\tref#1\t1\t" + REASON,                # a ref's place moves: never accepted
    "name:patch\t{first} a.md:1\t1\tshort",         # a reason under 10 characters
    "name:patch\t{first} a.md:1\t" + REASON,         # three columns: no entry
])
def test_an_inexact_history_entry_fails(repo: Path, entry: str) -> None:
    first = commit(repo, {"a.md": f"{PLANTED}\n"})
    git(repo, "branch", f"feature/{PLANTED}")
    commit(repo, {PUBLIC_HISTORY: pin_line(repo) + "\n" + entry.format(first=first) + "\n"})
    assert Hit("list", f"{PUBLIC_HISTORY}:2") in check_history(repo, None)


def test_a_tree_list_entry_is_read_in_the_tree_only(repo: Path) -> None:
    commit(repo, {"a.md": f"{TREE_ONLY}\n"}, f"subject {TREE_ONLY}")
    assert Hit("name:tree-line", "a.md:1", 3) in check_tree(repo)  # the tree list's places follow the private list's
    assert check_history(repo, None) == []   # public in the history (ruling M5c-R10-3)


@pytest.mark.parametrize("field", ["author-name", "author-email", "committer-name", "committer-email"])
def test_identities_allow_only_the_public_identity(repo: Path, field: str) -> None:
    base = commit(repo, {"a.md": "ok\n"}, author=OTHER, committer=OTHER)  # before `since`: not read
    commit(repo, {"b.md": "ok\n"})
    assert check_identities(repo, base, *PUBLIC) == []
    sha = commit(repo, {"c.md": "ok\n"}, **other_in(field))  # OTHER's value in that one field
    assert check_identities(repo, base, *PUBLIC) == [Hit("not-public", f"{sha} {field}")]


@pytest.mark.parametrize("field", ["tagger-name", "tagger-email"])
def test_the_tagger_must_be_the_public_identity(repo: Path, field: str) -> None:
    base = commit(repo, {"a.md": "ok\n"})
    commit(repo, {"b.md": "ok\n"})
    sha = tag(repo, "v1", tagger=other_pair(field))
    assert check_identities(repo, base, *PUBLIC) == [Hit("not-public", f"{sha} {field}")]


def test_a_header_beyond_the_identity_is_reported(repo: Path) -> None:
    base = commit(repo, {"a.md": "ok\n"})
    sha = commit(repo, {"b.md": "ok\n"}, config=("i18n.commitEncoding=ISO-8859-1",))  # an `encoding` header
    assert [h for h in check_identities(repo, base, *PUBLIC) if h.location.startswith(sha)] == [
        Hit("header", f"{sha} header#5")]  # tree, parent, author, committer, then encoding: its place


@pytest.mark.parametrize("content", [b"", b"ab\n", b"a\n\nb\n", b" padded\n",
                                     b"\xef\xbb\xbfentry\n", b"entry\r\n"])
def test_an_unsafe_private_list_is_refused(repo: Path, tmp_path: Path, content: bytes) -> None:
    (tmp_path / "private.txt").write_bytes(content)
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_a_list_inside_the_repository_or_unnamed_is_refused(repo: Path, monkeypatch) -> None:
    (repo / "private.txt").write_text(PLANTED + "\n")
    monkeypatch.setenv("HIVEWISE_PRIVATE_LIST", str(repo / "private.txt"))
    with pytest.raises(PrivateListError):
        private_list(repo)
    monkeypatch.delenv("HIVEWISE_PRIVATE_LIST")
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_a_list_inside_another_worktree_of_the_repository_is_refused(repo: Path, tmp_path: Path,
                                                                     monkeypatch) -> None:
    commit(repo, {"a.md": "ok\n"})
    other = tmp_path / "other-worktree"
    git(repo, "worktree", "add", "-q", str(other))
    (other / "private.txt").write_text(PLANTED + "\n")
    monkeypatch.setenv("HIVEWISE_PRIVATE_LIST", str(other / "private.txt"))
    with pytest.raises(PrivateListError):
        private_list(repo)


def test_the_module_runs_as_python_m(repo: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    run = [sys.executable, "-m", "release.private_check"]
    kinds = subprocess.run([*run, "--identity-kinds", "--repo", str(repo)], cwd=ROOT,
                           env=dict(os.environ), capture_output=True, text=True)
    assert kinds.returncode == 0 and "noreply: " in kinds.stdout
    commit(repo, {"b.md": f"{PLANTED}\n"})
    found = subprocess.run([*run, "--repo", str(repo), "--public-name", PUBLIC[0],
                            "--public-email", PUBLIC[1]], cwd=ROOT, env=dict(os.environ),
                           capture_output=True, text=True)
    assert found.returncode == 1 and PLANTED not in found.stdout + found.stderr


def test_main_never_prints_what_it_found(repo: Path, capfd) -> None:
    plant_everywhere(repo)  # PLANTED, HOME, ADDRESS and HOST in each place the tests above use, a path, a
                            # deleted path and a ref among them; TREE_ONLY in a tracked path, a line and a dirty path
    code = main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1],
                 "--checks", "tree,history,identities,merges"])
    out = capfd.readouterr()  # file descriptors 1 and 2: a child git's output too
    leaked = any(s.casefold() in (out.out + out.err).casefold()
                 for s in (PLANTED, TREE_ONLY, "someone", "corp-mail", "build01"))
    assert not leaked
    assert code == 1 and "name:patch: " in out.out and "home:message: " in out.out


def test_main_passes_a_clean_repository(repo: Path, capfd) -> None:
    commit(repo, {"a.md": "ok\n"})
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 0
    assert "scanned: 1 commits, 0 tags, 1 files" in capfd.readouterr().out


def test_main_refuses_a_list_entry_the_public_identity_holds(repo: Path, tmp_path: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    (tmp_path / "private.txt").write_text("public\n")
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 2


def test_main_stops_when_its_control_misses(repo: Path, monkeypatch) -> None:
    commit(repo, {"a.md": "ok\n"})
    monkeypatch.setattr("release.private_check.home_owners", lambda text: frozenset())
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 3


def test_identity_kinds_counts_without_naming(repo: Path, capfd) -> None:
    commit(repo, {"a.md": "ok\n"})
    commit(repo, {"b.md": "ok\n"}, author=("someone", "1+" + "someone@" + "users.noreply.github.com"))
    commit(repo, {"c.md": "ok\n"}, author=("bot", "2+" + "app[bot]@" + "users.noreply.github.com"))
    assert identity_kinds(repo) == {"noreply": 1, "bot": 1, "other": 1}
    assert main(["--identity-kinds", "--repo", str(repo)]) == 0
    assert "@" not in capfd.readouterr().out


# Ruling M5c-R11-1: one accepted entry names exactly one list entry, the list is append-only,
# and the generic shapes run over the history.

def test_two_list_entries_at_one_location_are_two_hits(repo: Path) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED} and {SECOND}\n"})
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:1", 1) in hits and Hit("name:patch", f"{sha} a.md:1", 2) in hits
    commit(repo, {PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    hits = check_history(repo, None)
    assert Hit("name:patch", f"{sha} a.md:1", 1) not in hits
    assert Hit("name:patch", f"{sha} a.md:1", 2) in hits  # the second name needs its own entry


def test_main_says_how_many_entries_matched_at_a_location(repo: Path, capfd) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED} and {SECOND}\n"})
    main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1], "--checks", "history"])
    out = capfd.readouterr().out
    assert f"name:patch {sha} a.md:1 entry 1, 2 at this location" in out
    assert f"name:patch {sha} a.md:1 entry 2, 2 at this location" in out


@pytest.mark.parametrize("changed, refused", [
    ([SECOND, PLANTED], True),                     # reordered
    ([PLANTED], True),                             # an entry removed
    ([PLANTED, "zq" + "xother", SECOND], True),    # an entry inserted before the pinned end
    ([PLANTED, SECOND, "zq" + "xthird"], False),   # appended: allowed
])
def test_the_private_list_is_append_only(repo: Path, tmp_path: Path, changed: list[str], refused: bool) -> None:
    sha = commit(repo, {"a.md": f"{PLANTED}\n"})
    commit(repo, {PUBLIC_HISTORY: f"{pin_line(repo)}\nname:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    (tmp_path / "private.txt").write_text("".join(f"{e}\n" for e in changed))
    if refused:
        with pytest.raises(PrivateListError):
            check_history(repo, None)
        assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 2
    else:
        assert Hit("name:patch", f"{sha} a.md:1", 1) not in check_history(repo, None)


def test_the_pin_is_keyed_and_never_the_text(repo: Path, tmp_path: Path, capfd) -> None:
    entries = (PLANTED, SECOND)
    one, other = b"k" * 32, b"j" * 32
    assert list_digest(entries, one) != list_digest(entries, other)
    assert list_digest(entries, one) != hashlib.sha256("\n".join(entries).encode()).hexdigest()
    assert main(["--list-digest", "--repo", str(repo)]) == 0
    out = capfd.readouterr().out
    assert re.fullmatch(r"# private-list: 2 entries, hmac-sha256 [0-9a-f]{64}\n", out)
    assert PLANTED not in out and SECOND not in out


@pytest.mark.parametrize("content", [b"", b"short-key\n"])
def test_a_short_key_or_one_inside_the_repository_is_refused(repo: Path, tmp_path: Path, monkeypatch,
                                                             content: bytes) -> None:
    (tmp_path / "list.key").write_bytes(content)
    with pytest.raises(PrivateListError):
        list_key(repo)
    (repo / "list.key").write_text("ab" * 32 + "\n")
    monkeypatch.setenv("HIVEWISE_LIST_KEY", str(repo / "list.key"))
    with pytest.raises(PrivateListError):
        list_key(repo)


@pytest.mark.parametrize("value, kind", [(ADDRESS, "address"), (HOST, "host"), (HOME, "home")])
def test_each_shape_is_found_in_a_patch_a_message_and_a_merge(repo: Path, value: str, kind: str) -> None:
    commit(repo, {"a.md": "ok\n"})
    patched = commit(repo, {"b.md": f"see {value}\n"})
    messaged = commit(repo, {"d.md": "ok\n"}, f"see {value}")
    merged = merge(repo, f"resolved {value}", "Merge")
    hits = check_history(repo, None)
    assert Hit(f"{kind}:patch", f"{patched} b.md:1", 1) in hits
    assert Hit(f"{kind}:message", f"{messaged} message:1", 1) in hits
    assert Hit(f"{kind}:patch", f"{merged} c.md:1", 1) in hits  # a line only the merge's resolution holds


def test_two_matches_of_a_shape_at_one_location_are_two_hits(repo: Path) -> None:
    other = "b.person@" + "corp-mail.io"
    sha = commit(repo, {"a.md": f"{ADDRESS} and {other}\n"})
    commit(repo, {PUBLIC_HISTORY: f"# accepted\naddress:patch\t{sha} a.md:1\t1\t{REASON}\n"})
    hits = check_history(repo, None)
    assert Hit("address:patch", f"{sha} a.md:1", 1) not in hits
    assert Hit("address:patch", f"{sha} a.md:1", 2) in hits


def test_an_address_in_an_identity_is_read(repo: Path) -> None:
    sha = commit(repo, {"a.md": "ok\n"}, author=("Some One", ADDRESS))
    assert Hit("address:identity", f"{sha} author-email", 1) in check_history(repo, None)


def test_only_the_users_own_data_and_this_machines_names_are_subtracted(repo: Path, capfd) -> None:
    sha = commit(repo, {"a.md": f"{OWN_ADDRESS}\n{OWN_ADDRESS}x\n/Users/{OWN_LOGIN}/x\n"
                                f"/Users/{OWN_LOGIN}2/x\n{TREE_ONLY}.lan\n" + "other." + "lan\n"
                                + TREE_ONLY + ".acme." + "corp\n"},
                 author=("Me", OWN_ADDRESS))
    git(repo, "rm", "-q", "a.md")
    commit(repo, {}, "gone")  # the tree holds none of it: the history alone is read here
    hits = check_history(repo, None)
    assert sorted(h.location for h in hits) == [  # the one-character-longer forms, another host,
        f"{sha} a.md:2", f"{sha} a.md:4", f"{sha} a.md:6", f"{sha} a.md:7"]  # and the machine's name under a domain
    main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1], "--checks", "history"])
    out = capfd.readouterr().out
    assert "address (public by Decision 3): 2" in out  # the patch line and the author
    assert "home (public by Decision 3): 1" in out and "host (public by Decision 3): 1" in out


@pytest.mark.parametrize("own_is_public", [True, False])
def test_a_shapes_entry_is_counted_before_any_subtraction(repo: Path, tmp_path: Path, own_is_public: bool) -> None:
    if not own_is_public:
        (tmp_path / "public.txt").write_text(f"{OWN_LOGIN}\n")  # OWN_ADDRESS off the public list
    sha = commit(repo, {"a.md": f"{OWN_ADDRESS} {ADDRESS}\n"})
    commit(repo, {PUBLIC_HISTORY: f"# accepted\naddress:patch\t{sha} a.md:1\t2\t{REASON}\n"})
    hits = check_history(repo, None)
    assert [h for h in hits if h.kind == "list"] == []  # entry 2 is ADDRESS either way
    assert [h for h in hits if h.location.startswith(sha)] == (
        [] if own_is_public else [Hit("address:patch", f"{sha} a.md:1", 1)])  # never ADDRESS


def test_a_fixture_set_clears_an_address_or_host_in_its_own_file_only(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr("release.private_check.ADDRESS_FIXTURES",
                        {"fx.md": ("a control", frozenset({"corp-mail.io", HOST}))})
    sha = commit(repo, {"fx.md": f"{ADDRESS} {HOST}\n", "other.md": f"{ADDRESS} {HOST}\n"})
    hits = {h for h in check_history(repo, None) if h.location.startswith(sha)}
    assert hits == {Hit("address:patch", f"{sha} other.md:1", 1), Hit("host:patch", f"{sha} other.md:1", 1)}


def test_an_accepted_merge_line_is_subtracted(repo: Path) -> None:
    sha = merge(repo, "resolved plainly", "Merge")
    assert check_merges(repo, None) == [Hit("merge-line", f"{sha} c.md:1")]
    commit(repo, {PUBLIC_HISTORY: f"# accepted\nmerge-line\t{sha} c.md:1\t0\t{REASON}\n"})
    assert check_merges(repo, None) == []


def test_a_path_holding_a_tree_list_entry_is_never_named(repo: Path) -> None:
    sha = commit(repo, {f"{TREE_ONLY}/a.md": f"{PLANTED}\n"})
    assert Hit("name:tree-path", "#1", 3) in check_tree(repo)
    assert Hit("name:patch", f"{sha} path#1:1", 1) in check_history(repo, None)  # never the path itself


def test_a_dumped_file_is_read_for_each_kind(repo: Path, tmp_path: Path, capfd) -> None:
    dump = tmp_path / "dump"
    (dump / "pr-1").mkdir(parents=True)
    (dump / "pr-1" / "body.txt").write_text(f"{PLANTED}\n{ADDRESS}\n{HOST}\n{HOME}\n{OWN_ADDRESS}\n{TREE_ONLY}.lan\n")
    assert check_files(dump) == [Hit("name:file", "pr-1/body.txt:1", 1), Hit("address:file", "pr-1/body.txt:2", 1),
                                 Hit("host:file", "pr-1/body.txt:3", 1), Hit("home:file", "pr-1/body.txt:4", 1)]
    assert main(["--files", str(dump), "--repo", str(repo)]) == 1
    # CHECK's identity options are accepted and ignored by this form (Task 14 Step 5)
    assert main(["--files", str(dump), "--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 1
    out = capfd.readouterr()
    assert not any(v in out.out + out.err for v in (PLANTED, "corp-mail", "build01", "someone"))


def test_the_control_finds_everything_it_plants(repo: Path) -> None:
    assert control((PLANTED,), (TREE_ONLY,)) == []


def test_main_refuses_an_entry_on_both_the_private_and_the_public_list(repo: Path, tmp_path: Path) -> None:
    commit(repo, {"a.md": "ok\n"})
    (tmp_path / "public.txt").write_text(f"{OWN_ADDRESS}\n{OWN_LOGIN}\n{PLANTED}\n")
    assert main(["--repo", str(repo), "--public-name", PUBLIC[0], "--public-email", PUBLIC[1]]) == 2
```

`git`, `planted_identity`, `planted_pair`, `other_in`, `other_pair`, `plant_everywhere` and `pin_line` are small helpers of this module: `git(repo, *args)` runs one git command there with the fixture's environment, captured, and returns its stripped stdout; `pin_line(repo)` returns the `# private-list: <n> entries, hmac-sha256 <hex>` line for the fixture's private list as it is now, from `list_digest` and the fixture's key; `plant_everywhere` plants as its comment in `test_main_never_prints_what_it_found` says; the others return the `author=`/`committer=` or tagger pair with PLANTED, or OTHER's value, in the one named field. A failure message of these tests holds a path, a line number, a commit id or a kind, never the matched text. The planted strings are built by concatenation, so neither module matches itself, and the tool's own run over the tree never meets PLANTED.

- [ ] **Step 2: Run → FAIL, and read the hits.** Both modules import from `release/private_check.py`, so first write its part the hygiene test needs, to the Interfaces block and Step 3's rules: `PUBLIC_BY_DESIGN`, `PUBLIC_HISTORY`, `SYNTHETIC_HOMES`, `HOME_PATH`, `HOME_DASHED`, `EMAIL`, `EXAMPLE_DOMAINS`, `EXAMPLE_SUFFIXES`, `ALLOWED_ADDRESSES`, `ADDRESS_FIXTURES`, `REAL_DOMAINS`, `INTERNAL_HOST`, `Hit`, `Accepted`, `home_owners`, `names_a_home`, `synthetic_address`, `synthetic_host`, `public_by_design`, `public_history` and `entry_problems`. Then run: `test_private_check.py` fails on its import of the rest, and `test_repo_hygiene.py` runs and reports its hits. The address hits must be in the eight files "What the tree holds today" names and no other, and the host hits (the hygiene test imports `INTERNAL_HOST` and `synthetic_host` too, so this part also writes those two) in the five files it names with `db.internal` and no other; a hit in any other file is reported to the controller before anything is listed. For each hit decide: synthetic test data, or private (Step 3 removes it). A synthetic home owner's name goes into `SYNTHETIC_HOMES` in `release/private_check.py`. A synthetic address goes into its own file's `ADDRESS_FIXTURES` set in `release/private_check.py`, as its made-up domain, or as the one whole address when its domain is in `REAL_DOMAINS`; never a file as a whole, and no entry is added to `ALLOWED_ADDRESSES`. This holds for the five files under `docs/superpowers/` too: Step 3 changes no character of them, and each is still scanned for every address its set does not name. Report the count of each kind by directory, never the text. `test_local_state_is_ignored_by_the_root_file` fails for all four paths at c27d01e; `.superpowers/sdd/x` would not, which is why it is not the probe.

- [ ] **Step 3: Rewrite, and write the tool.**
  - In `docs/superpowers/**`, every real home path becomes `~/` followed by the rest of the path (`/Users/<name>/.cache/x` becomes `~/.cache/x`). No other character of any plan, spec or record changes; in particular no ruling's text.
  - Read `docs/pilot/m4-pilot-runbook.md` and `docs/hivewise-in-plain-words.html` from top to bottom for a real workspace name, channel id, person, hostname or address. Replace each with a synthetic one of the same shape, and list each replacement in the task report by file, line number, kind, and the commit that last changed that line (`git blame -L <n>,<n> --porcelain <file>`'s first field), never its value. The old revisions keep the originals, and Decision 3's option A publishes them: before Task 14 Step 5 the controller reads each original at that commit and appends every one to the private list (a workspace name, a Slack user, team, workspace or channel id, a person, a hostname and an address alike), except the user's own address, which goes on the public list, and this machine's name, which goes on the tree list; it is never written into a tracked file. Step 5 then puts each resulting `name:` hit to the user like any other.
  - Add `.superpowers/`, `.claude/`, `device.key*` and `enrolment.json` to the root `.gitignore`, under one comment line: local build notes, agent state, and a kb directory's key files.
  - Write `release/public-by-design.txt`. It opens with one comment line saying what the file is and that `release/private_check.py` and the hygiene test read it. Then three entries, one each for `NOTICE`, `core/NOTICE` and `connectors/NOTICE`: the path, the session-browser line exactly as line 10 of that file holds it (copied from the file by a command, never typed), and the reason "the source of the code adapted from session-browser, kept by the user's choice (Decision 11)". Any other reference to an account or a person that looks public by design is reported to the controller by path and line, never quoted, and gets an entry only when the controller says so.
  - Write `release/public-history.txt` with one comment line only: what the file is, that each entry is one exact history hit the user accepted as public under Decision 3's option A, and that `release/private_check.py` reads it.
  - Search the tracked tree, case-insensitively, for the internal-hostname shapes `\.internal\b`, `\.corp\b`, `\.local\b` and `\.lan\b`. Each hit is either synthetic test data (leave it, name the file in the report, and, for an `.internal`, `.corp` or `.lan` name, add the match exactly as `INTERNAL_HOST` reads it, the whole dotted name, to its own file's `ADDRESS_FIXTURES` set unless it ends under an `EXAMPLE_SUFFIXES` suffix, since `check_history` reads that shape in every revision of the file and the hygiene test's `host_hits` in the tree) or is replaced with a name under `example.test`.
  - Implement the rest of `release/private_check.py` to the Interfaces block. What its signatures leave open:
    - **Scope.** `since=None`: every commit `git rev-list --all` reaches, merges included, every annotated tag under `refs/tags/`, and every ref name. `since=REV`: the commits of `REV..HEAD`, merges included, and the annotated tags whose target is one of them; a `REV` that is not an ancestor of HEAD raises `ValueError`.
    - **What it reads.** `check_tree`: HEAD's blobs, never the files on disk, so a missing file or a symlink raises nothing and a link is read as the text git publishes: the paths of `git ls-tree -r -z HEAD`, and each blob's content from one `git cat-file --batch`; every line of every blob, decoded as UTF-8 with `errors="replace"`, so a binary file is read too, minus that file's own `public_by_design` lines; in PUBLIC_BY_DESIGN itself, each comment line whole and each entry's path and reason columns, never its line column; plus every `entry_problems` hit and, on its own, a `dirty` hit per path `git diff --name-only -z HEAD` lists. `check_history`: each commit's message and its author and committer name and email, read from `git cat-file commit`; its paths, from `git diff-tree -r -z --no-renames --name-only` against the empty tree for a root commit and against its first parent otherwise, each compared as `patch-path`; its added lines, one patch per path, by `git --literal-pathspecs diff-tree -p -a -U0 --no-color --no-ext-diff --no-textconv --no-renames <the same base> <sha> -- <path>`, so a line only a merge's resolution holds is read and each line is tied to a path from NUL-terminated output, never from a patch header (which `-z` leaves C-quoted); the added lines are the `+` lines after each `@@` header, never the `+++` header; for a merge, an added line is kept only when no other parent's blob at that path (`git cat-file --batch` on `<parent>:<path>`) holds that exact line, and a path only when no other parent holds it, so a merge's own hits are its resolution's lines and a line the merged branch brought in is reported once, at the commit that added it, and never again at the merge or at a fetched `refs/pull/<n>/merge` test merge; neither a path git would quote nor the repository's config hides a line, and each patch line equal to one of its file's `public_by_design` lines is skipped as in the tree; each tag's tagger name and email and its message, from `git cat-file tag`; each ref name. Added lines only: a removed line was added by an earlier commit, which is read there. `check_tree` compares against the private list and the tree list, and for a home; `check_history` against the private list and for every shape below; so this machine's names, public in the history by Decision 3, are forbidden in the tree alone. `check_history` and `check_merges` drop each hit whose kind, location and entry equal an entry of `public_history(repo)`, and nothing else. With `since=None`, `check_history` also reports a `list` hit for each entry of that file other than a `merge-line` one that is malformed, names a `ref` place, names a private-list entry beyond the pin's `<n>`, or that no hit of the run matched, and `check_merges` the same for each `merge-line` entry.
    - **Identities.** `check_identities`: each commit's author and committer name and email equal `public_name` and `public_email`, and its headers are only `tree`, `parent`, `author` and `committer`; each tag's tagger equals them, and its headers are only `object`, `type`, `tag` and `tagger`. So a `gpgsig`, `encoding` or `mergetag` header is a `header` hit.
    - **Shapes (ruling M5c-R11-1).** In every place it reads (patch, patch-path, message, tag-message, identity, ref), `check_history` reports: each private-list entry the text holds, one `name:` hit per entry, `entry` its place in the list; each owner `home_owners` returns that the public list does not hold (`home:`); each `EMAIL` match that `synthetic_address(address, path)` does not clear and the public list does not hold (`address:`); and each `INTERNAL_HOST` match that `synthetic_host(host, path)` does not clear and that is not this machine's, that is, it neither equals a tree-list entry nor equals a tree-list entry followed by exactly `.lan`, casefolded (`host:`); any other host whose first label is the machine's name, such as the machine's name under a corporate domain, stays a hit, and the controller adds such a name to the tree list only once the user says it is this machine's. `path` is the file's path in a `patch` place and `None` elsewhere. Each shape's `entry` is the match's place among every distinct raw match of that kind at that location, casefolded, in order of first appearance, counted before any clearing or subtraction: every `EMAIL` match, every `INTERNAL_HOST` match, or every owner `HOME_PATH` and `HOME_DASHED` capture, synthetic owners included. So it depends only on the history's own text, and a later change to the public list, the tree list, `ADDRESS_FIXTURES` or `SYNTHETIC_HOMES` never moves an accepted entry onto another match. `synthetic_address` clears, lowercased, an address in `ALLOWED_ADDRESSES`, an address on an example domain or under an example suffix, a GitHub bot address (it ends `[bot]@users.noreply.github.com`), and an address that is, or whose domain is, in its file's `ADDRESS_FIXTURES` set; `synthetic_host` clears a host in its file's set or under an example suffix. The public list's entries are the user's own: an entry holding `@` is an address, any other a home login. Each is subtracted only where it equals the match exactly, casefolded, and every subtracted match is counted by kind, never located. The hygiene test's `address_hits` calls the same `synthetic_address`, so the tree and the history are read by one rule. A merge's patch is read as every commit's is, minus the lines and paths another parent holds ("What it reads"), so each line its resolution adds is checked for the list and every shape (`<kind>:patch` at the merge's id); `check_merges` adds none of these of its own, so such a line is one hit, never two.
    - **Entries and the pin.** A `name:` hit from the tree list has as its `entry` its place in the tree list plus the private list's length. `public_history(root)` parses the file: `Accepted.pin` from its `# private-list:` line, `Accepted.hits` from its entries. When an entry's kind starts with `name:`, `check_history` and `check_merges` raise `PrivateListError` unless the pin is present, the private list holds at least `<n>` entries, and `list_digest(private[:n], list_key(repo))` equals its digest: so an accepted entry always names the list entry it named when the user accepted it. `list_digest(entries, key)` is `hmac.new(key, "\n".join(entries).encode(), "sha256").hexdigest()`. `list_key(repo)` reads the file `HIVEWISE_LIST_KEY` names, under `private_list`'s rules for where the file may be, and returns its bytes without a final newline, raising `PrivateListError` when they are under 32 bytes.
    - **Merges.** `check_merges`: each non-blank line a merge's combined diff (`git --literal-pathspecs diff-tree --cc -p -a --no-color --no-ext-diff --no-textconv <sha> -- <path>`, one per path of the merge's first-parent `--name-only -z` listing) adds that neither parent holds, as a `merge-line` hit: the lines gitleaks never reads, for the controller's credential scan (Task 14 Step 5).
    - **`check_files(root)`**: every regular file under `root`, recursively, in sorted order, each line decoded as UTF-8 with `errors="replace"`, read for the private list (`name:file`) and for the home, address and host shapes as `check_history` reads a message (`home:file`, `address:file`, `host:file`), with the same subtractions; the location is `<path relative to root>:<line>`. It runs no git and reads no `public_history`: a hit in a dumped file is accepted only in the controller's ledger (Task 14 Step 5).
    - **`identity_kinds`**: the distinct author, committer and tagger emails of all history, counted `bot` (holds `[bot]@`, or is `noreply@github.com`), else `noreply` (ends `@users.noreply.github.com`), else `other`.
    - **`private_list(repo, env)`** reads the file the variable `env` names (`HIVEWISE_PRIVATE_LIST`, `HIVEWISE_TREE_LIST` for the tree list, or `HIVEWISE_PUBLIC_LIST` for the public list), casefolds each entry, and raises `PrivateListError` when the variable is unset, the file is missing or resolves inside `repo`, inside any path `git worktree list --porcelain` prints for `repo`, or inside `git rev-parse --git-common-dir`, starts with a byte-order mark, holds a carriage return or a blank line, or is empty, or when an entry has whitespace at either end or is under 3 characters. The check functions call it.
    - **`control(private, tree)`** builds a throwaway repository in a `tempfile.TemporaryDirectory`, under the machine's own git config but with `-c core.hooksPath=<an empty directory in that TemporaryDirectory>` on every git command, so no hook receives the planted string. It plants `private[0]` and a home of a non-synthetic owner in a tree line, a patch, a message's subject line, a merge's resolution, an author, a committer, a tagger and a tag message; an address on a made-up domain and a `.corp` host, both built at run time, in a patch and a message; and `tree[0]` in a tree line and a commit message. It runs the same code the checks run, and returns each `name:`, `home:`, `address:` and `host:` kind it expected and did not get, and `tree-list-in-history` when the history reported `tree[0]`.
    - **`main(argv)`**: `python -m release.private_check [--repo DIR] [--since REV] [--checks tree,history,identities,merges] --public-name NAME --public-email EMAIL`, defaults `.` and `tree,history,identities`; or `python -m release.private_check --identity-kinds [--repo DIR]`, which prints `noreply: <n>`, `bot: <n>`, `other: <n>` and exits 0; or `python -m release.private_check --list-digest [--repo DIR]`, which loads the private list and the key and prints the `# private-list: <n> entries, hmac-sha256 <hex>` line for the list as it is, and exits 0; or `python -m release.private_check --files DIR [--repo DIR] [--public-name NAME --public-email EMAIL]`, which accepts and ignores the two identity options, so Task 14's `CHECK --files` runs, and runs `control` and `check_files(DIR)` only. Otherwise it loads the three lists (exit 2, printing the error's fixed reason); exits 2 with `a private entry is in the public identity` when an entry of the private or the tree list is in `NAME` or `EMAIL`, casefolded, and with `a private entry is on a public list` when an entry of the private list is also on the tree or the public list; catches every other `Exception`, `ValueError` among them, prints only `error: <the exception's type name>` and exits 2, so no traceback prints a path; runs `control` (exit 3, printing `control missed: <kind>` for each); runs the checks; prints `scanned: <c> commits, <t> tags, <f> files`, then `<kind>: <count>` for each kind found, then `<kind> (public by Decision 3): <n>` for each of `home`, `address` and `host` whose matches the public or the tree list subtracted, then `<kind> <location> entry <e>, <k> at this location` for each hit, where `<k>` counts the hits of that kind at that location; and exits 1 on any hit, 0 otherwise. It never prints a list entry, a matched line, a name or an email.

- [ ] **Step 4: Run → PASS. Bite checks:** `test_the_checks_can_find_what_they_look_for` is the suite's own for the three scanners, and every test of `test_private_check.py` with a planted string is the tool's own positive control. More, in the scratchpad:
  - (a) To a copy of the M5a record, with `ROOT` pointed at the copy's tree, add a line holding a new address on a made-up domain its set does not name: `address_hits` reports that line, so a listed file under `docs/` is still scanned.
  - (b) In a new `git init` directory holding a copy of `.gitignore` without its `.claude/` line, `git check-ignore -v .claude/x` exits 1.
  - (c) In a new `git init` directory holding copies of the three `NOTICE` files (added) and of `release/public-by-design.txt`, `uv run --project . python -c "import sys; from pathlib import Path; from release.private_check import entry_problems; print(len(entry_problems(Path(sys.argv[1]))))" <that directory>`, run from the worktree's root, prints 0. Then apply each mutation to the list's copy alone, restoring it after each: an entry whose line is `NOTICE`'s line 10 with one character added; an entry whose path is `docs`; an entry whose path is `*NOTICE`. Each prints a count above 0.
  - (d) The tool's mutations, on an overlay: a scratchpad directory holding copies of the root `pyproject.toml` and `conftest.py`, `release/private_check.py` and `core/tests/test_private_check.py`, at the same relative paths. Run `uv run --project . pytest -p no:cacheprovider <overlay>/core/tests/test_private_check.py` from the worktree's root: it passes. Then mutate the module's copy alone, restoring it after each: commits listed with `--no-merges` (`test_a_merge_is_read_its_message_and_its_resolution` fails); tags not read (`test_an_annotated_tags_tagger_and_message_are_read` fails); `main` printing each hit's matched line (`test_main_never_prints_what_it_found` fails); `control` returning `[]` whatever it finds (`test_main_stops_when_its_control_misses` fails); `control` running its `git commit` without capture (`test_main_never_prints_what_it_found` fails); the `__main__` guard removed (`test_the_module_runs_as_python_m` fails); the accepted entries compared by kind and location only (`test_two_list_entries_at_one_location_are_two_hits` fails); the pin not checked (`test_the_private_list_is_append_only` fails); messages not read for the shapes (`test_each_shape_is_found_in_a_patch_a_message_and_a_merge` fails); a path holding a tree-list entry printed whole (`test_a_path_holding_a_tree_list_entry_is_never_named` fails); a merge's added lines kept whatever its other parent holds (`test_a_clean_merge_reports_its_side_commit_only` fails); a shape's entry counted after the public list's subtraction (`test_a_shapes_entry_is_counted_before_any_subtraction` fails); a host subtracted when only its first label is a tree-list entry (`test_only_the_users_own_data_and_this_machines_names_are_subtracted` fails).

  Then confirm with `git diff` that no added line holds a home path, and that no real name was written into the test's lists or the tool.

- [ ] **Step 5: Report what the tree names on purpose,** for the controller's Wave B gate and Task 14 Step 9's request: each entry of `release/public-by-design.txt` by path, line number and reason, never quoted. Then measure what the fixture sets cannot list: run `uv run --project . python -m release.private_check --checks history --public-name x --public-email x@example.test` once from the worktree's root, with `HIVEWISE_PRIVATE_LIST`, `HIVEWISE_TREE_LIST` and `HIVEWISE_PUBLIC_LIST` each naming a scratchpad file holding one made-up string and `HIVEWISE_LIST_KEY` a scratchpad key, and report the count of `address:patch` and `host:patch` hits whose path the tree no longer holds or whose line the file no longer holds that are synthetic test data, never a location's value: each is a synthetic value only an old revision holds, and becomes one Task 14 Step 5 acceptance.

- [ ] **Step 6: The task gate**, with `core/tests/test_repo_hygiene.py` and `core/tests/test_private_check.py` (report each one's wall time; over 10 s for the hygiene test, narrow `_tracked` to text files by suffix) and `evals/tests`, plus `uv run --project . mypy release/private_check.py`. Commit:

```bash
git add docs/pilot/m4-pilot-runbook.md docs/hivewise-in-plain-words.html .gitignore core/tests/test_repo_hygiene.py core/tests/test_private_check.py release/public-by-design.txt release/public-history.txt release/private_check.py <each file `git diff --name-only -- docs/superpowers` lists, named one by one>
git commit -m "docs: remove personal paths; a test and a tool that keep private material out"
```

The controller commits this plan as `docs/superpowers/plans/2026-11-28-hivewise-m5c-release.md`, with the same rewrite applied, before this task's tests run in the Wave B gate. The same commit adds to `ADDRESS_FIXTURES` the entry `"docs/superpowers/plans/2026-11-28-hivewise-m5c-release.md": ("this plan's own examples of the internal-host shape", frozenset({"db." + "internal"}))`, since the plan quotes that host; the hygiene test then reads the copy like any other file.

---

### Task 10: The chart, part one: the server

Builds Decisions 6 (option A) and 7 (option A).

**Files:**
- Create: `deploy/helm/hivewise/Chart.yaml`, `values.yaml`, `values.schema.json`, `.helmignore`, `ci/values.yaml`
- Create: `deploy/helm/hivewise/templates/_helpers.tpl`, `configmap.yaml`, `serviceaccount.yaml`, `server-deployment.yaml`, `service.yaml`, `NOTES.txt`
- Test: `server/tests/test_helm_chart.py`, `server/tests/test_healthz_probe.py`

**Interfaces:**
- Consumes: Decision 10 (written for option A; Decision 10 says what changes under B); PyYAML (Task 6); `deploy/compose/Dockerfile` (uid 10001, `ENTRYPOINT ["kb"]`, port 8787); `/healthz` (`routes/auth.py`); the server's variables as `deploy/compose/docker-compose.yml` sets them; `build_app(ctx, *, host=None, port=None)` and the test context of `server/tests/conftest.py`.
- Produces, for Task 11 and the docs:
  - The chart at `deploy/helm/hivewise`, `version: 1.0.0-rc.1`, `appVersion: "1.0.0rc1"`.
  - In `test_helm_chart.py`: `CHART`, `CI_VALUES`, `render(*args: str) -> list[dict[str, Any]]` (the documents of `helm template hivewise CHART -f CI_VALUES *args`), `refused(*args: str) -> str` (the stderr of a rendering that must exit non-zero; it fails the test if Helm exits 0), `one(docs, kind, name) -> dict`, and the session-scoped fixture `helm` that skips with `helm is not on PATH` when it is absent, and with `helm is not v3.22.1 or v4.3.2` when `helm version --short` starts with neither (decision 49). `helm` makes three directories with `tmp_path_factory` and returns `helm_env: dict[str, str]`, `os.environ` with `HELM_CONFIG_HOME`, `HELM_CACHE_HOME` and `HELM_DATA_HOME` pointed at them. Every Helm subprocess in the module (`render`, `refused` and the lint test's two runs) passes `env=helm_env`, so no test reads or creates Helm's directories under `$HOME`.
  - The helper templates `hivewise.name`, `hivewise.labels`, `hivewise.selectorLabels` (taking a component), `hivewise.image`, `hivewise.podSecurityContext`, `hivewise.containerSecurityContext` and `hivewise.env` (taking the list of variable names a component gets), which Task 11's worker uses.

**The values** (camelCase). `values.schema.json` sets `additionalProperties: false` on the root and on every object the chart itself defines: `image`, `secretKeys`, `config`, `server`, `worker`, `service`, `ingress` and `networkPolicy`. The Kubernetes maps and lists the chart passes through are typed (`object` or `array`) and left open: `imagePullSecrets`, each `resources`, `podAnnotations`, `nodeSelector`, `tolerations`, `affinity`, `ingress.annotations`, `ingress.rateLimitAnnotations`, `networkPolicy.serverFrom`, `worker.extraVolumes` and `worker.extraVolumeMounts`. The schema puts no `pattern`, `format`, `const` or `enum` on `existingSecret`, on any `secretKeys` entry or on anything under `config`: Helm's schema errors print the value for those keywords (Global Constraints), and a value pasted there may be a credential. Their shapes are checked in `_helpers.tpl`, with fixed messages.

| Key | Default | Rule |
| --- | --- | --- |
| `image.repository` | `""` | required, non-empty |
| `image.tag`, `image.digest` | `""`, `""` | at least one; a digest (`sha256:` and 64 hex) wins |
| `image.pullPolicy` | `IfNotPresent` | `Always`, `IfNotPresent` or `Never` |
| `imagePullSecrets` | `[]` | |
| `existingSecret` | `""` | required: the name of a Secret the operator made, `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$` |
| `secretKeys.pgDsn` | `HIVEWISE_PG_DSN` | required, non-empty; the name of a key, `^[A-Za-z_][A-Za-z0-9_]*$`, at most 40 characters |
| `secretKeys.sessionSecret` | `HIVEWISE_SESSION_SECRET` | required, non-empty; the name of a key, as above |
| `secretKeys.oidcClientSecret`, `slackBotToken`, `slackSigningSecret`, `smtpPassword`, `modelApiKey`, `embedApiKey` | `""` each | empty means the variable is not set; otherwise the name of a key, as above |
| `config.kbToml` | `""` | required, non-empty: the text of `kb.toml` |
| `config.ownersToml` | `""` | optional: the text of `owners.toml` |
| `server.resources` | requests `cpu: 100m`, `memory: 256Mi`; limits `memory: 1Gi` | `requests.cpu` and `requests.memory` required |
| `server.podAnnotations`, `nodeSelector`, `tolerations`, `affinity` | empty | |
| `service.type`, `service.port` | `ClusterIP`, `8787` | |

There is no `replicaCount`, no `replicas`, no `autoscaling`, and no probe value: the probe numbers are literals (decision 42).

**The server's variables,** each `valueFrom.secretKeyRef` with `name: existingSecret` and `key` the matching `secretKeys` entry: `HIVEWISE_PG_DSN`, `HIVEWISE_SESSION_SECRET`, and, when its key is set, `HIVEWISE_OIDC_CLIENT_SECRET`, `HIVEWISE_SLACK_BOT_TOKEN`, `HIVEWISE_SLACK_SIGNING_SECRET`, `HIVEWISE_MODEL_API_KEY`, `HIVEWISE_EMBED_API_KEY`. Never `HIVEWISE_SMTP_PASSWORD`: the server sends no mail.

- [ ] **Step 1: Install the pinned Helm by hand** for this task's runs. Download `helm-v4.3.2-darwin-arm64.tar.gz` (or `darwin-amd64`) from `https://get.helm.sh/` into a new directory of the session scratchpad, check its SHA-256 against Global Constraints, unpack it, and put that directory first on `PATH` for the run steps. Nothing is installed system-wide.

- [ ] **Step 2: Write the failing tests**

```python
# server/tests/test_helm_chart.py
ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "hivewise"
CI_VALUES = CHART / "ci" / "values.yaml"
_CREDENTIAL = re.compile(r"TOKEN|PASSWORD|SECRET|KEY|DSN")
SERVER_ENV = {"HIVEWISE_PG_DSN", "HIVEWISE_SESSION_SECRET", "HIVEWISE_OIDC_CLIENT_SECRET",
              "HIVEWISE_SLACK_BOT_TOKEN", "HIVEWISE_SLACK_SIGNING_SECRET",
              "HIVEWISE_MODEL_API_KEY", "HIVEWISE_EMBED_API_KEY"}


def _server(docs) -> dict[str, Any]:
    return one(docs, "Deployment", "hivewise-server")


def _pod(deployment) -> dict[str, Any]:
    return deployment["spec"]["template"]["spec"]


def test_chart_yaml_is_a_v2_application(helm) -> None:
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text())
    assert set(chart) == {"apiVersion", "name", "description", "type", "version", "appVersion", "kubeVersion"}
    assert (chart["apiVersion"], chart["name"], chart["type"]) == ("v2", "hivewise", "application")
    assert chart["version"] == "1.0.0-rc.1" and chart["appVersion"] == "1.0.0rc1"
    assert chart["kubeVersion"] == ">=1.25.0-0"


def test_lint_is_clean_with_the_ci_values_and_fails_with_none(helm) -> None:
    ok = subprocess.run(["helm", "lint", "--strict", str(CHART), "-f", str(CI_VALUES)], capture_output=True, text=True, env=helm)
    assert ok.returncode == 0
    bare = subprocess.run(["helm", "lint", "--strict", str(CHART)], capture_output=True, text=True, env=helm)
    assert bare.returncode != 0  # the defaults name no image, no Secret and no kb.toml


def test_the_chart_renders_no_secret_object(helm) -> None:
    kinds = sorted(doc["kind"] for doc in render())
    assert "Secret" not in kinds
    assert kinds == ["ConfigMap", "Deployment", "Service", "ServiceAccount"]  # Task 11 extends it


def test_each_deployment_is_one_replica_recreated(helm) -> None:
    for d in (doc for doc in render() if doc["kind"] == "Deployment"):
        assert d["spec"]["replicas"] == 1
        assert d["spec"]["strategy"] == {"type": "Recreate"}
        labels = d["spec"]["template"]["metadata"]["labels"]
        assert d["spec"]["selector"]["matchLabels"].items() <= labels.items()


@pytest.mark.parametrize("flag", ["replicaCount=2", "server.replicas=2", "server.replicaCount=2",
                                  "autoscaling.enabled=true", "worker.replicas=2"])
def test_a_replica_value_is_refused(helm, flag: str) -> None:
    refused("--set", flag)


@pytest.mark.parametrize("flag", ["existingSecret=", "image.repository=", "config.kbToml=",
                                  "secretKeys.pgDsn=", "secretKeys.sessionSecret=",
                                  "image.pullPolicy=Sometimes", "image.digest=sha256:abc"])
def test_a_broken_value_is_refused(helm, flag: str) -> None:
    refused("--set", flag)


def test_an_image_needs_a_tag_or_a_digest(helm) -> None:
    refused("--set", "image.tag=", "--set", "image.digest=")
    digest = "sha256:" + "a" * 64
    image = _pod(_server(render("--set", f"image.digest={digest}")))["containers"][0]["image"]
    assert image.endswith("@" + digest)


def test_every_credential_comes_from_the_secret(helm) -> None:
    env = _pod(_server(render()))["containers"][0]["env"]
    named = [e for e in env if _CREDENTIAL.search(e["name"])]
    assert {e["name"] for e in named} == SERVER_ENV  # the CI values set every optional key
    for e in named:
        assert "value" not in e
        assert e["valueFrom"]["secretKeyRef"]["name"] == "hivewise-ci"
        assert e["valueFrom"]["secretKeyRef"]["key"] == e["name"]


def test_an_optional_credential_left_empty_sets_no_variable(helm) -> None:
    env = _pod(_server(render("--set", "secretKeys.slackBotToken=")))["containers"][0]["env"]
    assert "HIVEWISE_SLACK_BOT_TOKEN" not in {e["name"] for e in env}


def test_the_server_never_gets_the_smtp_password(helm) -> None:
    env = _pod(_server(render()))["containers"][0]["env"]
    assert "HIVEWISE_SMTP_PASSWORD" not in {e["name"] for e in env}


def test_the_default_values_hold_no_credential(helm) -> None:
    text = (CHART / "values.yaml").read_text()
    assert "://" not in text
    values = yaml.safe_load(text)
    assert values["existingSecret"] == "" and values["config"]["kbToml"] == ""
    assert all(v == "" or re.fullmatch(r"[A-Z_]+", v) for v in values["secretKeys"].values())


KB_TOML_REFUSAL = "config.kbToml holds a password; kb.toml names variables, never values"


def _values(tmp_path: Path, dotted: str, value: str) -> str:
    """The path of a new values file setting the one dotted key to `value`. A file, not
    --set, so no --set parsing stands between the value and the chart."""


@pytest.mark.parametrize(("line", "password", "clean"), [
    ('dsn = "postgresql://hivewise:hunter2@db.example.test/kb"', "hunter2",
     'dsn = "postgresql://hivewise@db.example.test/kb"'),
    ('base_url = "https://user:pw-planted@llm.example.test/v1"', "pw-planted",
     'base_url = "https://user@llm.example.test/v1"'),
    ('dsn = "postgresql://db.example.test/kb?user=hivewise&password=q-planted"', "q-planted",
     'dsn = "postgresql://db.example.test/kb?user=hivewise"'),
    ('dsn = "host=db.example.test dbname=kb user=hivewise password=k-planted"', "k-planted",
     'dsn = "host=db.example.test dbname=kb user=hivewise"'),
    ('dsn = "host=db.example.test PASSWORD = c-planted"', "c-planted",
     'password_env = "HIVEWISE_SMTP_PASSWORD"')])
def test_a_kb_toml_with_a_password_is_refused(helm, tmp_path, line: str, password: str, clean: str) -> None:
    assert password in line  # the positive control: the value sent holds the password
    stderr = refused("-f", _values(tmp_path, "config.kbToml", line + "\n"))
    shown = password in stderr
    assert not shown  # the refusal never repeats the value
    assert KB_TOML_REFUSAL in stderr  # this rule refused it, not some other Helm failure
    # the control: the same line with no password renders, and so does `password_env`
    assert render("-f", _values(tmp_path, "config.kbToml", clean + "\n"))


_DSN = "postgresql://hivewise:hunter3@db.example.test/kb"
_TOKEN = "xoxb-0000-planted-token"  # no Secret key's name holds a dash
_HEX = "deadbeef" * 8  # 64 hex characters starting with a letter: a valid name but for its length


@pytest.mark.parametrize(("key", "planted"), [
    ("secretKeys.pgDsn", _DSN), ("secretKeys.pgDsn", _TOKEN),
    ("secretKeys.slackBotToken", _DSN), ("secretKeys.slackBotToken", _TOKEN),
    ("secretKeys.sessionSecret", _HEX),
    ("existingSecret", _DSN)])
def test_a_credential_where_a_key_name_belongs_is_refused(helm, tmp_path, key: str, planted: str) -> None:
    stderr = refused("-f", _values(tmp_path, key, planted))
    shown = planted in stderr
    assert not shown  # Helm's own schema errors would print it; the chart's message does not
    assert f"{key} must be a name, never a value" in stderr
    assert render("-f", _values(tmp_path, key, "A_NAME" if key != "existingSecret" else "a-name"))


def test_the_config_is_mounted_read_only_and_holds_what_was_given(helm) -> None:
    docs = render()
    config = one(docs, "ConfigMap", "hivewise-config")
    given = yaml.safe_load(CI_VALUES.read_text())["config"]
    assert config["data"] == {"kb.toml": given["kbToml"], "owners.toml": given["ownersToml"]}
    mounts = {m["mountPath"]: m for m in _pod(_server(docs))["containers"][0]["volumeMounts"]}
    assert mounts["/config"]["readOnly"] is True
    assert set(mounts) == {"/config", "/tmp"}
    # the listen address and port are the chart's, whatever kb.toml's [server] says
    assert _pod(_server(docs))["containers"][0]["args"] == [
        "server", "--dir", "/config", "--host", "0.0.0.0", "--port", "8787"]


def test_a_config_change_changes_the_pod_template(helm) -> None:
    def checksum(*args: str) -> str:
        return _server(render(*args))["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
    assert checksum() != checksum("--set-string", "config.ownersToml=# changed")
    assert checksum() == checksum()


def test_the_pod_is_locked_down(helm) -> None:
    pod = _pod(_server(render()))
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"] == {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001,
                                      "fsGroup": 10001, "seccompProfile": {"type": "RuntimeDefault"}}
    for container in pod["containers"]:
        assert container["securityContext"] == {"readOnlyRootFilesystem": True,
                                                "allowPrivilegeEscalation": False,
                                                "capabilities": {"drop": ["ALL"]}}
        assert set(container["resources"]["requests"]) == {"cpu", "memory"}
        # envFrom would hand every key of the Secret to the pod, the SMTP password among them
        assert "envFrom" not in container
    assert "initContainers" not in pod and "hostNetwork" not in pod


def test_the_probes_tolerate_a_blocked_loop(helm) -> None:
    c = _pod(_server(render()))["containers"][0]
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
        assert c[probe]["successThreshold"] == 1
    window = lambda p: c[p]["periodSeconds"] * c[p]["failureThreshold"]
    assert window("livenessProbe") == 600 and c["livenessProbe"]["timeoutSeconds"] == 10
    assert window("readinessProbe") == 300 and c["readinessProbe"]["timeoutSeconds"] == 5
    assert window("startupProbe") == 300 and c["startupProbe"]["timeoutSeconds"] == 3
    # One job's worst case before Slack's own calls (decision 42): the screen, embed and
    # answer timeouts of hivewise_core.models, then the Slack client's rate-limit waits.
    job = 120 + 60 + 120 + MAX_WAITS * MAX_WAIT_SECONDS  # MAX_* from hivewise_core.slack
    assert job == 450 and window("livenessProbe") - job >= 15 * 10  # fifteen 10 s Slack calls


def test_the_service_reaches_the_server_port(helm) -> None:
    docs = render()
    service = one(docs, "Service", "hivewise-server")
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["ports"] == [{"name": "http", "port": 8787, "targetPort": "http", "protocol": "TCP"}]
    assert service["spec"]["selector"] == _server(docs)["spec"]["selector"]["matchLabels"]
    assert _pod(_server(docs))["containers"][0]["ports"] == [{"name": "http", "containerPort": 8787, "protocol": "TCP"}]


def test_a_cluster_below_the_floor_is_refused(helm) -> None:
    refused("--kube-version", "1.24.0")
    assert render("--kube-version", "1.25.0")
```

```python
# server/tests/test_healthz_probe.py — the app built as server/tests/test_server_app.py builds it
@pytest.mark.parametrize("host", ["10.42.0.7:8787", "hivewise-server:8787", "[fd00::7]:8787"])
def test_healthz_answers_whatever_the_host(client, host: str) -> None:
    answer = client.get("/healthz", headers={"host": host})
    assert answer.status_code == 200 and answer.json() == {"ok": True}
```

- [ ] **Step 3: Run → FAIL** (`helm template` finds no chart; the healthz test passes at once, and Step 6's bite is its proof).

- [ ] **Step 4: Write the chart.**
  - `ci/values.yaml` sets `image.repository: registry.example.test/hivewise`, `image.tag: "1.0.0rc1"`, `existingSecret: hivewise-ci`, every `secretKeys` entry to its variable's name, `config.kbToml` to a small valid `kb.toml` for a Postgres server (as `deploy/compose/e2e/kb.toml` is shaped, with example hosts), and `config.ownersToml` to one commented line.
  - `values.schema.json` holds the rules of the table that print no value when they fail (types, `required`, `minLength`, `additionalProperties`, and the patterns on `image.*`, which hold no credential). Four rules are `fail` calls in `_helpers.tpl`, each with a fixed message that names a key and never a value:
    - `image needs a tag or a digest`.
    - `config.kbToml holds a password; kb.toml names variables, never values`, when `regexMatch` finds `://[^/\s:@]+:[^/\s@]+@` (a URL's userinfo) or `(?i)password\s*=` (a URL's query, or libpq's keyword form). `password_env = …`, the one key of `kb.toml` that names a password's variable, matches neither.
    - `secretKeys.<name> must be a name, never a value`, for each non-empty `secretKeys` entry that does not match `^[A-Za-z_][A-Za-z0-9_]*$` or is longer than 40 characters (the longest variable name the chart sets, `HIVEWISE_SLACK_SIGNING_SECRET`, is 29 characters, the longest `HIVEWISE_*` name in the tree), in the same `fail` call.
    - `existingSecret must be a name, never a value`, when it does not match `^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$`.
  - `server-deployment.yaml`: the literals of decisions 40 to 42; the args `server --dir /config --host 0.0.0.0 --port 8787` (`kb server` takes both options), so the probes and the Service reach the port whatever `kb.toml`'s `[server] host` and `port` say; the `checksum/config` annotation is the SHA-256 of the rendered ConfigMap's data; an `emptyDir` at `/tmp`; `terminationGracePeriodSeconds: 30`.
  - `NOTES.txt` prints the release's Service name and the three things the operator still owns: the Secret, the database, and TLS in front of the Service. It prints no value.
  - Object names are fixed (`hivewise-server`, `hivewise-config`, `hivewise`), not derived from the release name: one install per namespace is the supported shape, and the docs name these objects.

- [ ] **Step 5: Run → PASS**, with Helm v4.3.2. Then repeat with v3.22.1 from the same page (its `darwin` archive and checksum read from the release, recorded in the report): every test passes on both.

- [ ] **Step 6: Bite checks**, each on a scratchpad copy of the chart (`CHART` pointed at the copy):
  - (a) `replicas: {{ .Values.server.replicas | default 1 }}` and the schema allowing it: `test_a_replica_value_is_refused[server.replicas=2]` fails.
  - (b) one variable given as `value:`: `test_every_credential_comes_from_the_secret` fails.
  - (c) the checksum annotation removed: `test_a_config_change_changes_the_pod_template` fails.
  - (d) `readOnlyRootFilesystem: false`: `test_the_pod_is_locked_down` fails.
  - (e) `failureThreshold: 10` on liveness (the old 300 s window): `test_the_probes_tolerate_a_blocked_loop` fails.
  - (f) on a scratchpad copy of `hivewise_server/app.py`, wrap the app in Starlette's `TrustedHostMiddleware` with one allowed host: `test_healthz_answers_whatever_the_host` fails.
  - (g) drop the `fail` call for `config.kbToml`: `test_a_kb_toml_with_a_password_is_refused` fails for every case, in `refused`.
  - (h) drop the `(?i)password\s*=` half of its pattern: the same test fails for its three `password=` cases. Widen it to `(?i)password\w*\s*=`: the last case fails on its control, `password_env`.
  - (i) move the `secretKeys` check into the schema as a `pattern`: `test_a_credential_where_a_key_name_belongs_is_refused` fails on `shown` for the DSN.
  - (j) add `envFrom: [{secretRef: {name: {{ .Values.existingSecret }}}}]` to the server's container: `test_the_pod_is_locked_down` fails.

- [ ] **Step 7: The task gate**, with both new modules and `core/tests/test_repo_hygiene.py` (the chart's example hosts must be on example domains). Report each module's wall time, and that no chart test was skipped. Commit:

```bash
git add deploy/helm/hivewise/Chart.yaml deploy/helm/hivewise/values.yaml deploy/helm/hivewise/values.schema.json deploy/helm/hivewise/.helmignore deploy/helm/hivewise/ci/values.yaml deploy/helm/hivewise/templates/_helpers.tpl deploy/helm/hivewise/templates/configmap.yaml deploy/helm/hivewise/templates/serviceaccount.yaml deploy/helm/hivewise/templates/server-deployment.yaml deploy/helm/hivewise/templates/service.yaml deploy/helm/hivewise/templates/NOTES.txt server/tests/test_helm_chart.py server/tests/test_healthz_probe.py
git commit -m "feat(deploy): the Helm chart's server, config and service"
```

---

### Task 11: The chart, part two: the worker, the ingress, the network policy and CI

Builds Decision 8's option A. Under B, the Ingress template and its tests are left out and Task 13 documents one instead.

**Files:**
- Create: `deploy/helm/hivewise/templates/worker-deployment.yaml`, `ingress.yaml`, `networkpolicy.yaml`
- Modify: `deploy/helm/hivewise/values.yaml`, `values.schema.json`, `ci/values.yaml`, `templates/NOTES.txt`
- Create: `.github/workflows/chart.yml`
- Modify: `deploy/compose/docker-compose.yml`, `server/tests/test_compose_files.py`
- Test: `server/tests/test_helm_chart.py`, `server/tests/test_ci_workflow.py` (the required checks)

**Interfaces:**
- Consumes: Decision 10 (written for option A; Decision 10 says what changes under B); Task 10's helpers, `render`, `refused`, `one`, `_pod`, `_CREDENTIAL`; Task 7's workflow rule and `workflows()`; Task 8's job `scan`.
- Produces: the values below; the workflow `chart` with its job `chart`, named `chart (helm ${{ matrix.helm }})`; `server/tests/test_ci_workflow.py::REQUIRED_CHECKS = ("gate", "scan", "chart (helm v3.22.1)", "chart (helm v4.3.2)")`, the checks Task 14's request asks a branch rule to require.

| Key | Default | Rule |
| --- | --- | --- |
| `worker.enabled` | `false` | the worker also needs `[worker] enabled = true` in `kb.toml` |
| `worker.resources` | requests `cpu: 100m`, `memory: 256Mi`; limits `memory: 1Gi` | as the server's |
| `worker.extraVolumes`, `worker.extraVolumeMounts` | `[]` | meetings folders and the `[fallback]` directory |
| `worker.podAnnotations`, `nodeSelector`, `tolerations`, `affinity` | empty | |
| `ingress.enabled` | `false` | |
| `ingress.className` | `""` | |
| `ingress.host` | `""` | required when enabled |
| `ingress.tlsSecretName` | `""` | required when enabled: the Slack app needs an https `public_url` |
| `ingress.annotations` | `{}` | |
| `ingress.rateLimitAnnotations` | `{}` | required, non-empty, when enabled |
| `networkPolicy.enabled` | `true` | |
| `networkPolicy.serverFrom` | `[]` | a list of NetworkPolicy peers; empty allows any source to the server's port |

**The worker's variables:** `HIVEWISE_PG_DSN`, `HIVEWISE_SESSION_SECRET`, and when set `HIVEWISE_SLACK_BOT_TOKEN`, `HIVEWISE_SMTP_PASSWORD`, `HIVEWISE_MODEL_API_KEY`, `HIVEWISE_EMBED_API_KEY`. Never the OIDC client secret or the Slack signing secret: the worker signs no one in and verifies no request (as the Compose file says).

- [ ] **Step 1: Read `kubernetes.io/docs/concepts/workloads/controllers/deployment/#recreate-deployment`** and record, in the task report, the sentence that defines `Recreate` and the note under it, with the date. Both are quoted in Global Constraints. If the sentence no longer says existing Pods are killed before new ones are created, or the note no longer limits that to upgrades, stop and tell the controller: decision 41 and `docs/limits.md` state exactly what the note says.

- [ ] **Step 2: Write the failing tests** (the CI values gain `worker.enabled: true`, `ingress.enabled: true` with `host: kb.example.test`, `tlsSecretName: hivewise-tls` and `rateLimitAnnotations: {"example.test/rate-limit": "10"}`; Task 10's kinds assertion is updated to the list below)

```python
WORKER_ENV = {"HIVEWISE_PG_DSN", "HIVEWISE_SESSION_SECRET", "HIVEWISE_SLACK_BOT_TOKEN",
              "HIVEWISE_SMTP_PASSWORD", "HIVEWISE_MODEL_API_KEY", "HIVEWISE_EMBED_API_KEY"}


def _worker(docs): return one(docs, "Deployment", "hivewise-worker")


def test_the_full_rendering_is_exactly_these_objects(helm) -> None:
    assert sorted((d["kind"], d["metadata"]["name"]) for d in render()) == [
        ("ConfigMap", "hivewise-config"), ("Deployment", "hivewise-server"),
        ("Deployment", "hivewise-worker"), ("Ingress", "hivewise"),
        ("NetworkPolicy", "hivewise-server"), ("NetworkPolicy", "hivewise-worker"),
        ("Service", "hivewise-server"), ("ServiceAccount", "hivewise")]


def test_the_defaults_render_no_worker_and_no_ingress(helm) -> None:
    kinds = [d["kind"] for d in render("--set", "worker.enabled=false", "--set", "ingress.enabled=false")]
    assert sorted(kinds) == ["ConfigMap", "Deployment", "NetworkPolicy", "Service", "ServiceAccount"]


def test_the_worker_runs_the_schedule_with_its_own_credentials(helm) -> None:
    pod = _pod(_worker(render()))
    c = pod["containers"][0]
    assert c["args"] == ["worker", "--dir", "/config"]
    named = [e for e in c["env"] if _CREDENTIAL.search(e["name"])]
    assert {e["name"] for e in named} == WORKER_ENV
    assert all("value" not in e and e["valueFrom"]["secretKeyRef"]["name"] == "hivewise-ci" for e in named)
    assert "ports" not in c
    assert not {"livenessProbe", "readinessProbe", "startupProbe"} & set(c)


def test_the_worker_is_locked_down_as_the_server_is(helm) -> None:
    docs = render()
    w, s = _pod(_worker(docs)), _pod(_server(docs))
    assert w["securityContext"] == s["securityContext"]
    assert w["containers"][0]["securityContext"] == s["containers"][0]["securityContext"]
    assert w["automountServiceAccountToken"] is False
    assert all("envFrom" not in container for container in w["containers"])


def test_the_worker_mounts_what_the_operator_adds(helm, tmp_path) -> None:
    # a values file adding one read-only PVC volume at /data/meetings
    # the worker's pod holds it beside /config and /tmp; the server's pod does not


def test_the_ingress_carries_the_rate_limit_and_tls(helm) -> None:
    ingress = one(render(), "Ingress", "hivewise")
    assert ingress["metadata"]["annotations"]["example.test/rate-limit"] == "10"
    assert ingress["spec"]["tls"] == [{"hosts": ["kb.example.test"], "secretName": "hivewise-tls"}]
    rule = ingress["spec"]["rules"][0]
    assert rule["host"] == "kb.example.test"
    assert rule["http"]["paths"] == [{"path": "/", "pathType": "Prefix", "backend": {
        "service": {"name": "hivewise-server", "port": {"name": "http"}}}}]


@pytest.mark.parametrize("unset", ["ingress.rateLimitAnnotations=null", "ingress.host=", "ingress.tlsSecretName="])
def test_an_ingress_without_a_rate_limit_a_host_or_tls_is_refused(helm, unset: str) -> None:
    refused("--set", unset)


def test_the_network_policies_admit_the_server_port_and_nothing_to_the_worker(helm) -> None:
    docs = render()
    server = one(docs, "NetworkPolicy", "hivewise-server")
    assert server["spec"]["policyTypes"] == ["Ingress"]
    assert server["spec"]["podSelector"]["matchLabels"] == _server(docs)["spec"]["selector"]["matchLabels"]
    assert server["spec"]["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8787}]}]
    worker = one(docs, "NetworkPolicy", "hivewise-worker")
    assert worker["spec"]["policyTypes"] == ["Ingress"] and worker["spec"]["ingress"] == []


def test_server_from_narrows_the_server_policy(helm, tmp_path) -> None:
    # a values file with networkPolicy.serverFrom: [{namespaceSelector: {matchLabels: {name: ingress}}}]
    # the server policy's one rule gains exactly that `from`


def test_no_rendered_object_holds_a_credential_shaped_value(helm) -> None:
    # over every string anywhere in every rendered document (keys excluded): none contains "://"
    # followed by a user:password@, and none equals a value of the CI values' secretKeys other
    # than as a secretKeyRef key or an env name
```

```python
# server/tests/test_compose_files.py
@pytest.mark.parametrize("service", ["server", "worker"])
def test_the_services_run_as_the_chart_pods_do(service: str) -> None:
    block = _settings(_service_block((COMPOSE / "docker-compose.yml").read_text(), service))
    assert "read_only: true" in block
    assert "- no-new-privileges:true" in block
    assert block[block.index("cap_drop:") + 1] == "- ALL"
    assert block[block.index("tmpfs:") + 1] == "- /tmp"
```

- [ ] **Step 3: Run → FAIL.**

- [ ] **Step 4: Write the three templates, the values and the schema.** The schema makes `host`, `tlsSecretName` and a non-empty `rateLimitAnnotations` required when `ingress.enabled` is true (`if`/`then`). The worker's template is the server's without ports, probes and the Service. `NOTES.txt` gains one line when the worker is enabled: `[worker] enabled must be true in kb.toml`.

- [ ] **Step 5: Harden the Compose services** to match, on `server` and `worker` in `deploy/compose/docker-compose.yml`: `read_only: true`, and three lists in block style, one item on its own line under its key, as the file's other lists are written and as the test reads them: `cap_drop:` then `- ALL`, `security_opt:` then `- no-new-privileges:true`, `tmpfs:` then `- /tmp`. In `server/tests/test_compose_files.py`, correct the module docstring's first sentence: PyYAML is now in the lock (Task 6), and this module still reads the Compose files as text. The `compose-e2e` job then runs the real image this way on every pull request, which is the only run of a read-only root this plan can make. If Docker is available, run the e2e locally as `ci.yml` does and report `1 passed`; if the server fails to start, report what it tried to write and stop.

- [ ] **Step 6: Write `.github/workflows/chart.yml`** to Task 7's rule, on `push` to main and `pull_request`. Its job `chart`, with `name: chart (helm ${{ matrix.helm }})`, is a matrix over `helm: [v3.22.1, v4.3.2]`, each entry with its `sha256` from Global Constraints. The workflow sets `defaults: {run: {shell: bash}}`: steps 2, 3, 5 and 6 pipe, and without `pipefail` a failing `helm template` or a failing chart test would pass the job.
  1. Checkout with `persist-credentials: false`; setup-uv; `uv sync --locked`.
  2. Download `helm-${{ matrix.helm }}-linux-amd64.tar.gz` from `https://get.helm.sh/`, check it with `sha256sum -c`, put `helm` on `PATH`.
  3. Download kubeconform v0.8.0's `kubeconform-linux-amd64.tar.gz` and check it with `sha256sum -c` against `9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883` (Global Constraints).
  4. `helm lint --strict deploy/helm/hivewise -f deploy/helm/hivewise/ci/values.yaml`.
  5. `helm template hivewise deploy/helm/hivewise -f deploy/helm/hivewise/ci/values.yaml | kubeconform -strict -summary -kubernetes-version <v> -`, once for `1.25.0` and once for `1.36.0`, both of which the schema repository holds (Global Constraints). No `-ignore-missing-schemas`.
  6. `uv run pytest server/tests/test_helm_chart.py -rs | tee chart.log`, then a step that fails if `chart.log` holds `skipped` (decision 49).

  Extend `test_ci_workflow.py`'s reach by adding to `test_helm_chart.py`:

```python
def test_the_chart_workflow_pins_its_tools_and_refuses_a_skip() -> None:
    job = yaml.safe_load((ROOT / ".github/workflows/chart.yml").read_text())["jobs"]["chart"]
    assert [m["helm"] for m in job["strategy"]["matrix"]["include"]] == ["v3.22.1", "v4.3.2"]
    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea" in str(job)
    assert "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983" in str(job)
    assert "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883" in runs  # kubeconform
    assert "-kubernetes-version 1.25.0" in runs and "-kubernetes-version 1.36.0" in runs
    assert "helm lint --strict" in runs and "kubeconform -strict" in runs
    assert "-ignore-missing-schemas" not in runs and "skipped" in runs
```

  And add to `server/tests/test_ci_workflow.py`, since `gate` covers `ci.yml`'s jobs only:

```python
REQUIRED_CHECKS = ("gate", "scan", "chart (helm v3.22.1)", "chart (helm v4.3.2)")


def test_the_required_checks_are_the_jobs_that_gate_a_merge() -> None:
    found = workflows()
    assert found["ci.yml"]["jobs"]["gate"]["name"] == REQUIRED_CHECKS[0]
    assert found["secrets.yml"]["jobs"]["scan"]["name"] == REQUIRED_CHECKS[1]
    chart = found["chart.yml"]["jobs"]["chart"]
    assert chart["name"] == "chart (helm ${{ matrix.helm }})"
    names = [f"chart (helm {m['helm']})" for m in chart["strategy"]["matrix"]["include"]]
    assert names == list(REQUIRED_CHECKS[2:])
    for name in ("ci.yml", "secrets.yml", "chart.yml"):
        assert "pull_request" in found[name][True]  # PyYAML reads the key `on` as True
```

- [ ] **Step 7: Run → PASS** on both Helm versions. **Bite checks**, on scratchpad copies:
  - (a) the worker given `HIVEWISE_SLACK_SIGNING_SECRET`: the worker credentials test fails.
  - (b) the schema's `if`/`then` removed: `test_an_ingress_without_a_rate_limit_a_host_or_tls_is_refused` fails three times.
  - (c) the worker policy's `ingress` given one rule: the network policy test fails.
  - (d) `read_only` removed from the Compose worker: the Compose test fails.
  - (e) the `chart` job's `name` removed: `test_the_required_checks_are_the_jobs_that_gate_a_merge` fails.
  - (f) `defaults` removed from `chart.yml`: `test_every_run_step_runs_under_pipefail[chart.yml]` (Task 7's, in `test_ci_workflow.py`) fails.
  - (g) `envFrom` naming the Secret added to the worker's container: `test_the_worker_is_locked_down_as_the_server_is` fails.

- [ ] **Step 8: The task gate**, with `test_helm_chart.py`, `test_compose_files.py`, `test_ci_workflow.py` and `core/tests/test_repo_hygiene.py`. Report wall times and that nothing was skipped. Commit:

```bash
git add deploy/helm/hivewise/templates/worker-deployment.yaml deploy/helm/hivewise/templates/ingress.yaml deploy/helm/hivewise/templates/networkpolicy.yaml deploy/helm/hivewise/values.yaml deploy/helm/hivewise/values.schema.json deploy/helm/hivewise/ci/values.yaml deploy/helm/hivewise/templates/NOTES.txt .github/workflows/chart.yml deploy/compose/docker-compose.yml server/tests/test_compose_files.py server/tests/test_helm_chart.py server/tests/test_ci_workflow.py
git commit -m "feat(deploy): the chart's worker, ingress and network policy, checked in CI"
```

---

### Task 12: The public docs, part one: the README, install, limits

**Files:**
- Create: `docs/reference.md` (by `git mv README.md docs/reference.md`), `docs/upgrading-from-pre-releases.md`, `docs/install.md`, `docs/limits.md`
- Create: `README.md` (new)
- Modify: the pointers to the README in `deploy/compose/docker-compose.yml`, `server/hivewise_server/worker.py` and `docs/pilot/m4-pilot-runbook.md`

**Interfaces:**
- Consumes: Task 1's `OLD_SERVER`; Task 5's `kb store join`, `NOT_A_STORE_PERSON` and its six commands; Task 2's decisions 57 and 58; Tasks 10 and 11's chart; the records' limits; Task 9's rule that no new line names a home path, a real address, an account handle or the repository's URL (write `<owner>/hivewise`), and that a line which must is reported to the controller by path and line, never quoted.
- Produces: the five documents, which Task 13's `test_docs_pins.py` checks. Headings other docs link to: in `docs/limits.md`, `## Kubernetes`, `## Postgres`, `## Slack`, `## The git store's remote`, `## Erasure`, `## Models`.

- [ ] **Step 1: Move the reference.** `git mv README.md docs/reference.md`. Change its first heading to `# Hivewise reference`. Cut the eight sections `## Upgrading from M2b` to `## Upgrading from M5a` out of it, whole and in order, into `docs/upgrading-from-pre-releases.md` under the heading `# Upgrading a store made before 1.0`, with one opening sentence: these notes are for stores made by builds before the first release. Change nothing else in the moved text in this step.

- [ ] **Step 2: Fit the moved text to its new place, then update it for what M5c changed,** each in the section that already covers it:
  - Every relative link in `docs/reference.md` is rewritten for its new directory: `docs/superpowers/…` becomes `superpowers/…`, `docs/pilot/…` becomes `pilot/…`, and a link to a root file gains `../`. Task 13's link check runs over it. Under Decision 2's option C, a link into `docs/superpowers/` becomes plain text.
  - Its "Status:" paragraphs (lines 5 and 7 of the old README: M5b-2b back to M3b-1) are replaced by one line: the project's status is in the README, linked as `../README.md`.
  - The Docs rule on destructive commands (Global Constraints) is applied to both moved files, keeping the condition the text already states. The old README holds 15 fenced blocks, none with a `DESTRUCTIVE` word, and 35 prose lines with one, all as inline spans (`kb forget --person solo --yes` in the stray-`solo` clean-up, `kb store reclone --discard-unpushed`, `kb import --restore DIR --dir TARGET`, `down -v`). So the rule lands on the spans: every paragraph or list item holding an inline span Task 13's `unconditional` reads as a runnable destructive command gets, or already has, a sentence matching `_CONDITION`. A fenced block holding a `DESTRUCTIVE` word gets such a sentence directly before it.
  - "Postgres": the floor (PostgreSQL 16 or later; tested on 17 with pgvector 0.8.7), and the two refusal lines of Task 1. Its sentence "this holds on a superuser DSN too" gains the clause "on a direct or session-mode connection". Its phrase "`CREATE EXTENSION vector` once per database, or a superuser runs that once" becomes: pgvector is not a trusted extension, so unless the DSN's user is a superuser, a superuser (or a managed provider's admin role) runs `CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;` once in that database before the first open. So the reference, `docs/limits.md` and the deploy guide agree.
  - "The git store > A remote": replace the second-machine passage's order and clean-up with Task 5's behaviour. A clone whose `[solo]` person is not in the store refuses every command but the six of Task 5's Interfaces (`kb export --plain` is one; `kb export` of an archive is not), with `NOT_A_STORE_PERSON`. The limit "**One user.**" stays as it is, and `kb store join` is described as the way to keep a separate `[solo]` identity on a machine of that user. Copy `[solo]`, or run `kb store join`. The clean-up for a stray `solo` written by an older build stays, with its condition and its warning exactly as they are today.
  - "The git store > A remote": the sentence about a remote owned by another user says it rests on git's own ownership check and is not pinned by a test here. The two one-item write figures at 10,000 items are joined by one sentence: the later one includes the root commit every batch makes since pins.
  - "Model providers": an embedding request carries at most 100 texts.
  - "Team tier with Docker Compose": the services run with a read-only root file system.

- [ ] **Step 3: Repoint every reference to the README.** Run `git grep -n "README"` and, for each hit outside `docs/superpowers/`, point it at the file that now holds the section (`docs/reference.md`, with the section's name kept). The hits at c27d01e: `deploy/compose/docker-compose.yml:47`, `server/hivewise_server/worker.py:396`, and `docs/pilot/m4-pilot-runbook.md` lines 12, 14, 16, 18 and 119. `CONTRIBUTING.md:6` is left for Task 13. `adapters/git/tests/test_git_store.py:674-678` names a fixture file `README.md` inside a store and does not change; the eval corpus's and injection fixtures' "README" are test text and do not change. A hit beyond these is listed in the report. `docs/superpowers/` keeps its text: those files describe the tree as it was.

- [ ] **Step 4: Write the new `README.md`,** at most 150 lines:
  - What Hivewise is, in the spec's first paragraph's terms.
  - Status: the version, that it is a release candidate, that the live pilot has not run, and that nothing is published to a registry.
  - The three tiers, one short paragraph each, each linking to its guide: solo (`docs/install.md`), team with Docker Compose (`docs/reference.md`, "Team tier with Docker Compose"), Kubernetes (`docs/deploy-kubernetes.md`).
  - A solo quick start of five commands at most, each one that exists: `uv sync`, `uv run kb init`, `uv run kb add`, `uv run kb search` or the names `kb --help` gives for them.
  - Links: reference, limits, security policy, contributing, the design (`docs/superpowers/specs/2026-10-10-hivewise-design.md`, under Decision 2's options A and B), licence.

- [ ] **Step 5: Write `docs/install.md`:** Python 3.12 and uv; a clone of the repository and `uv sync` (no package is published); the extras `serve`, `postgres`, `git` and `server` of `hivewise-harvester` and what each adds; the git store's needs (a POSIX system, git 2.54 or later); how to run the tests without Postgres and with it.

- [ ] **Step 6: Write `docs/limits.md`.** Each limit is one plain statement and, where there is one, what to do about it. Under the headings above:
  - **Kubernetes.** One server pod and one worker pod; the chart does not scale. Every upgrade and config change restarts both. One server at a time is guaranteed across `helm upgrade` only: when a node is drained or the pod is evicted through the API or deleted, the replacement starts at once and two servers overlap for up to the delete's grace period (30 seconds, unless the delete or drain passes `--grace-period`); when a node is unreachable, cut off or has its kubelet stopped, but its containers still run, its old server keeps running beside the replacement until the node rejoins. A mention answered during an overlap may be answered twice. The worker's advisory lock covers its own overlap. A hung server restarts after 10 minutes. A Slack job or `/v1/answer` call that blocks the server for longer than that restarts it, and a mention it was answering may then be answered twice. The worker has no probe. No image is published. The chart has never run on a cluster in this project's tests: it is rendered, linted and schema-checked only. A NetworkPolicy has no effect without a network plugin that enforces it. `[fallback] dir` and meetings folders must be absolute paths on mounted volumes.
  - **Postgres.** PostgreSQL 16 or later with pgvector; tested on 17. `kb server`, `kb worker` and `kb pilot` run only on Postgres. One worker per store. The server and the worker both need a direct or session-mode connection, never a transaction-mode pooler. The store's role and search path are set once per session (`set_role`, `connection.py`); behind a transaction-mode pooler later transactions run as the DSN's login, which drops the second enforcement of the scope filter, and with a superuser login row security is bypassed with nothing to refuse it. Use a non-superuser login for the DSN wherever you run your own Postgres (the reference's "Postgres" section says what that login needs). The Compose tier's bundled Postgres logs in as the image's superuser, which is safe only because that connection is direct and the store switches to its app role once per session. Never put a transaction-mode pooler in front of either.
  - **Slack.** Add no one to a mapped channel who cannot read its scope: a later joiner reads its old thread answers. One server process: with two (on Kubernetes, the overlap when a pod is drained, evicted or deleted, up to the delete's grace period, or while its node is unreachable or its kubelet stopped, until it rejoins), or after a restart inside Slack's retry window, a mention can be answered twice. Rate-limit `/slack/*` at the proxy: every unsigned request writes an audit row. A model call or a Slack wait delays every other request. Never paste a link code into a channel. Whether Slack lets the app delete each kept reply has not been checked in a live workspace; a reply it cannot delete is listed in the erasure report.
  - **The git store's remote.** A directory, never a URL; no hosted remote. One user: the remote is one person's store, cloned to their machines, never a way to share a store between people (that is `kb server` on Postgres). A share must honour `flock` between every machine; this is untested between machines. Two clones that change the same record conflict, and the clone that pushes second becomes read-only until it reclones. A clone of 10,000 items takes about 88 s. Harvest a source on one clone only. A read is as fresh as the last sync. The states PF-8 and decision 39 describe, each with its way out, as the reference already words them.
  - **Erasure.** Copies already taken elsewhere, model providers' logs and session-browser's facets are out of reach, as the erasure report lists. Every machine that writes tombstones needs a correct clock. An archive taken before an erasure brings nothing back on import, on every adapter. A person whose id is longer than 64 characters, holds a line break or is a reserved id cannot be created. One stored by an older build can be erased but not updated, and an archive taken after the erasure cannot be restored. A `[solo] person_id` of that kind fails every command that writes its person.
  - **Models.** With a remote extraction model, redacted text reaches that provider; `kb status` lists every such path.

  Every destructive command in this file follows the Docs rule in Global Constraints. The server's overlap in the Kubernetes and Slack bullets is Decision 10's option A; under option B those sentences change as Decision 10 says.

- [ ] **Step 7: Check the docs against the code.** For each of the four new files, list every command, flag, config key, chart value and quoted output line it states, and confirm each by `uv run --project . kb <command> --help`, by `git grep`, or by reading the chart. A config key is confirmed against its model's field in `core/hivewise_core/config.py`, not against a local variable's name: the fallback's directory is `[fallback] dir` (`FallbackConfig.dir`), and `out` is only a variable in `worker.py`. Put the list in the task report: Task 13's test is built from it.

- [ ] **Step 8: The task gate**, with `core/tests/test_repo_hygiene.py`, `server/tests/test_compose_files.py` and `server/tests/test_worker.py`. Commit (the `git mv` has already staged the move):

```bash
git add README.md docs/reference.md docs/upgrading-from-pre-releases.md docs/install.md docs/limits.md deploy/compose/docker-compose.yml server/hivewise_server/worker.py docs/pilot/m4-pilot-runbook.md
git commit -m "docs: a short README, the reference moved, install and limits"
```

---

### Task 13: The public docs, part two: the deploy guide, the security policy, contributing, and the pins

Builds Decision 9's option A. Under option B:
- `SECURITY.md` names the address the user gave, on a line of its own, and nowhere else.
- `release/public-by-design.txt` gets one entry for that line of `SECURITY.md`, with its reason, and `PUBLIC_BY_DESIGN_PATHS` in `core/tests/test_repo_hygiene.py` gains `"SECURITY.md"`. Files gains Modify: `release/public-by-design.txt`, `core/tests/test_repo_hygiene.py`.
- `test_the_security_policy_says_how_to_report_and_publishes_no_address` becomes `test_the_security_policy_says_how_to_report_and_names_one_address`. It reads the address line from the list through `public_by_design(ROOT)["SECURITY.md"]` (imported from `release.private_check`, which is no test module) and asserts that the entry is one line, that this line is in `policy.splitlines()` and holds `"@"`, and that no other line of `policy` holds `"@"`. So the address is written only in `SECURITY.md` and its entry, never in a test.
- Step 7 runs `git add -N SECURITY.md` before the gate, so the entry's path is tracked when `entry_problems` reads `git ls-files`, and its `git add` names `release/public-by-design.txt` and `core/tests/test_repo_hygiene.py` too.

Builds Decision 10's option A. Under option B, Step 3 item 9 also gives the command for a stalled upgrade and item 10 the commands for a lost node's server pod, each under an "Only when …" sentence (Docs rule), as Decision 10 says.

**Files:**
- Create: `docs/deploy-kubernetes.md`, `SECURITY.md`
- Modify: `CONTRIBUTING.md`; `docs/reference.md` and `docs/upgrading-from-pre-releases.md` only where Step 2's run finds them wrong
- Test: `harvester/tests/test_docs_pins.py`

**Interfaces:**
- Consumes: Decision 10 (written for option A; under B, Step 3 item 9 gives the stalled-upgrade command and item 10 the lost-node commands that Decision 10's Task 13 bullet names, each with its condition); under Decision 9's option B, Task 9's `public_by_design(root)` and `PUBLIC_BY_DESIGN_PATHS`; Task 12's files and its report's list; the chart's `values.schema.json`; `hivewise_harvester.cli.app`; Tasks 7, 8 and 11's workflows.
- Produces: `PUBLIC_DOCS`, the tuple of public documents, in `test_docs_pins.py`.

- [ ] **Step 1: Write the failing test**

```python
# harvester/tests/test_docs_pins.py
ROOT = Path(__file__).resolve().parents[2]
PUBLIC_DOCS = ("README.md", "CONTRIBUTING.md", "SECURITY.md", "docs/install.md",
               "docs/limits.md", "docs/deploy-kubernetes.md", "docs/reference.md",
               "docs/upgrading-from-pre-releases.md")
_SPAN = re.compile(r"`([^`\n]+)`")
_LINK = re.compile(r"\]\(([^)#\s]+)(#[^)\s]*)?\)")
DESTRUCTIVE = ("kb forget", "--discard-unpushed", "kb import --restore", "helm uninstall",
               "kubectl delete", "down -v", "DROP ", "rm -r")
# What makes an inline span a destructive command someone could run, not a mention of one:
# it starts as a command does and holds one of these.
_COMMAND_START = ("kb ", "uv run ", "helm ", "kubectl ", "docker ", "rm ", "psql ", "DROP ")
_RUNNABLE = ("--yes", "--discard-unpushed", "import --restore", "helm uninstall",
             "kubectl delete", "down -v", "rm -r", "DROP ")
_CONDITION = re.compile(r"\bOnly | only when | only if ")


def commands() -> dict[tuple[str, ...], set[str]]:
    """Every kb command path -> its option names, read from the Typer app (via
    typer.main.get_command and click's own walk of groups)."""


def kb_spans(text: str) -> list[list[str]]:
    """Each inline code span or code-block line that starts with `kb ` or `uv run kb `, as words."""


def unknown_commands(text: str) -> list[str]:
    """Each kb span whose leading words name no command, or which holds a `--flag` its
    command does not have. A word in <angle brackets> or CAPITALS is a placeholder."""


def destructive(text: str) -> list[tuple[int, bool]]:
    """(line number, conditioned) for each destructive command the text holds:
    1. each fenced block holding a DESTRUCTIVE word, at its opening fence; conditioned when
       the non-blank line before the fence matches _CONDITION.
    2. each inline span that starts with a _COMMAND_START word and holds a _RUNNABLE word,
       at its own line; conditioned when its paragraph or list item (the run of non-blank
       lines around it, a list item ending where the next one begins) matches _CONDITION."""


def unconditional(text: str) -> list[int]:
    """The line number of each entry of `destructive(text)` that is not conditioned."""


def value_paths(text: str) -> list[str]:
    """Each inline span of the form a.b or a.b.c whose first word is a top-level chart value."""


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_every_kb_command_a_doc_names_exists(name: str) -> None:
    assert unknown_commands((ROOT / name).read_text()) == []


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_every_link_resolves_inside_the_repository(name: str) -> None:
    base = (ROOT / name).parent
    for target, _ in _LINK.findall((ROOT / name).read_text()):
        if not target.startswith(("http://", "https://", "mailto:")):
            assert (base / target).resolve().is_relative_to(ROOT) and (base / target).exists()


@pytest.mark.parametrize("name", PUBLIC_DOCS)
def test_no_destructive_command_without_its_condition(name: str) -> None:
    assert unconditional((ROOT / name).read_text()) == []


def test_the_destructive_check_reads_the_commands_the_reference_holds() -> None:
    # the reference holds its destructive commands as inline spans, not fenced blocks; a
    # check that read blocks only would pass it whatever it said
    found = destructive((ROOT / "docs/reference.md").read_text())
    assert len(found) >= 3 and all(conditioned for _, conditioned in found)


def test_the_docs_say_what_connection_the_store_needs() -> None:
    limits = (ROOT / "docs/limits.md").read_text()
    guide = (ROOT / "docs/deploy-kubernetes.md").read_text()
    for doc in (limits, guide):
        assert "direct or session-mode connection" in doc and "transaction-mode pooler" in doc
    assert "non-superuser" in guide and "non-superuser" in limits


def test_every_chart_value_the_guide_names_is_in_the_schema() -> None:
    schema = json.loads((ROOT / "deploy/helm/hivewise/values.schema.json").read_text())
    named = value_paths((ROOT / "docs/deploy-kubernetes.md").read_text())
    assert len(named) >= 12
    assert [p for p in named if not _in_schema(schema, p)] == []


def test_the_guide_names_every_required_value_and_secret_key() -> None:
    guide = (ROOT / "docs/deploy-kubernetes.md").read_text()
    for needed in ("image.repository", "existingSecret", "config.kbToml", "secretKeys.pgDsn",
                   "secretKeys.sessionSecret", "ingress.rateLimitAnnotations", "ingress.tlsSecretName",
                   "worker.enabled", "networkPolicy.serverFrom", "HIVEWISE_PG_DSN", "HIVEWISE_SESSION_SECRET"):
        assert f"`{needed}`" in guide


def test_the_docs_state_the_versions_the_code_has() -> None:
    limits = (ROOT / "docs/limits.md").read_text()
    assert "PostgreSQL 16" in limits and "git 2.54" in (ROOT / "docs/install.md").read_text()
    chart = (ROOT / "deploy/helm/hivewise/Chart.yaml").read_text()
    assert 'appVersion: "1.0.0rc1"' in chart and "1.0.0rc1" in (ROOT / "README.md").read_text()


def test_the_security_policy_says_how_to_report_and_publishes_no_address() -> None:
    policy = (ROOT / "SECURITY.md").read_text()
    assert "Report a vulnerability" in policy and "@" not in policy


def test_the_checks_catch_what_they_look_for() -> None:  # the suite's own bite
    assert unknown_commands("Run `kb frobnicate` first.") != []
    assert unknown_commands("Run `kb status --no-such-flag`.") != []
    assert unknown_commands("Run `kb status`.") == []
    assert unconditional("Clean up:\n\n```\nkb forget --person solo --yes\n```\n") == [3]
    assert unconditional("Only when the person authored nothing:\n\n```\nkb forget --person solo --yes\n```\n") == []
    # an inline span, in a paragraph and in a list item
    assert unconditional("To clean up, run `kb forget --person solo --yes`.\n") == [1]
    assert unconditional("Run `kb forget --person solo --yes` only when the person authored nothing.\n") == []
    assert unconditional("- Only if nothing is unpushed.\n- Then `kb store reclone --discard-unpushed`.\n") == [2]
    assert unconditional("The volume goes with `docker compose down -v`.\n") == [1]
    assert unconditional("`kubectl delete namespace kb` removes it.\n") == [1]
    # a mention of a flag or a command is not a runnable command
    assert unconditional("The flag `--discard-unpushed` drops local writes; `kb forget` erases.\n") == []
```

- [ ] **Step 2: Run → FAIL** (the files do not exist). A failure on `docs/reference.md` or `docs/upgrading-from-pre-releases.md` (a command, flag or link the moved text names that the tree no longer has) is fixed in that file, in this task, and listed in the report.

- [ ] **Step 3: Write `docs/deploy-kubernetes.md`.** In this order:
  1. **What you need:** a cluster at Kubernetes 1.25 or later (untested on any; say so), Helm 3.22 or 4.3 (the versions CI renders with), PostgreSQL 16 or later with the `vector` extension available and a database the DSN's user owns, an OIDC provider, an image. Use a non-superuser login that owns the database for the DSN; the reference's "Postgres" section says what it needs for the first open (`CREATEROLE`, or a role an admin made for it), and that pgvector is not a trusted extension (Global Constraints), so that login cannot create it: a superuser (or a managed provider's admin role, where the provider allows it) runs `CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;` once in that database before the first install, and the store's own `CREATE EXTENSION IF NOT EXISTS` then finds it there. The server and the worker both need a direct or session-mode connection to Postgres, never a transaction-mode pooler (PgBouncer in transaction mode, or a managed proxy of that kind): the store's role is set once per session, and such a pooler drops the second enforcement of the scope filter. Link to `docs/limits.md#postgres`.
  2. **Build the image:** `docker build -f deploy/compose/Dockerfile -t <your registry>/hivewise:1.0.0rc1 .`, then push it. No image is published.
  3. **Make the Secret:** its keys are the variables' names; which are required (`HIVEWISE_PG_DSN`, `HIVEWISE_SESSION_SECRET`, at least 32 bytes) and which each feature needs. Show `kubectl create secret generic hivewise --from-file=<KEY>=<file> …` reading each value from a file, never a value on a command line. `--from-file` stores the file's bytes whole, a trailing newline included (Global Constraints), and a DSN or session secret with a newline at its end does not work. So the guide says each file is written with no trailing newline, shows `printf '%s' "$VALUE" > file` for it, and says an editor's saved file usually ends with one.
  4. **Write `kb.toml`:** start from `deploy/compose/kb.toml`; the chart passes `--host 0.0.0.0 --port 8787` to `kb server`, so `[server] host` and `port` are not read; `public_url` the https URL of the ingress; it holds names of variables, never values; the chart refuses a `kb.toml` that holds a password, and a Secret key's name or `existingSecret` that is not a name; a `secretKeys` entry longer than 40 characters is refused, but a short secret made only of letters, digits and underscores cannot be told from a name, so check each entry is a key's name.
  5. **Install:** a values file naming `image.repository`, `image.tag`, `existingSecret`, `config.kbToml`, then `helm install hivewise deploy/helm/hivewise -n <namespace> -f values.yaml`. One install per namespace.
  6. **The worker:** `worker.enabled`, `[worker] enabled`, volumes for meetings folders and `[fallback]`.
  7. **The ingress and its rate limit:** what `ingress.rateLimitAnnotations` is for (`/slack/*`: every unsigned request writes an audit row), that the chart cannot check the annotations work, and that the keys are the operator's controller's. Name a controller's annotation only after opening that controller's own documentation, and record the page and the date in the task report; otherwise show the shape with the placeholder `example.test/rate-limit`.
  8. **The network policy,** and that it needs an enforcing network plugin.
  9. **Upgrading and changing config:** `helm upgrade`; both pods restart; a short outage each time.
  10. **What the chart does not do:** scale, publish an image, run Postgres, create a Secret, terminate TLS. Link to `docs/limits.md#kubernetes`.

- [ ] **Step 4: Write `SECURITY.md`:** which versions get fixes (the latest release); how to report: the repository's Security tab, "Report a vulnerability" (GitHub's private reporting), and never a public issue; what a report should hold; what is in scope (a scope leak, an erasure that leaves text behind, a secret in a log, an injection that is followed, a signature or token bypass) with a link to the spec's "Security" section; what is out of scope (the limits in `docs/limits.md`). No address.

- [ ] **Step 5: Update `CONTRIBUTING.md`:**
  - The gate: the full suite is about 2 h in one run; CI runs it as seven shards, the slowest at the time Task 7's Step 4 measured (name where the table lives and that `test_ci_workflow.py` guards it); how to run one shard locally (its arguments from `ci.yml`). Correct M5b-2b's M2: say the load the figures were taken under, and that the directory's 7250 s was the sum of three runs.
  - The tools CI uses and their pins (Helm, kubeconform, gitleaks), and that the chart tests skip unless a pinned `helm` (v3.22.1 or v4.3.2) is on `PATH`.
  - The e2e block's last line, `docker compose … down -v`, holds a `DESTRUCTIVE` word. The sentence directly before the block gains its condition: run these only when the Compose project is the test's own `hivewise-e2e`, since `down -v` deletes that project's volumes.
  - The hygiene rules: no home path, no address off the example domains, no account handle or repository URL (write `<owner>/hivewise`), synthetic fixtures only. A new synthetic address off the example domains, or a synthetic `.internal`, `.corp` or `.lan` host, needs its domain or host in its own file's `ADDRESS_FIXTURES` set in `release/private_check.py`. A line kept public on purpose (a name, a handle, a real address) needs its own entry in `release/public-by-design.txt` (the file, the whole line, and why) and its path in `PUBLIC_BY_DESIGN_PATHS`, a change the maintainers review. Before a release the maintainer who holds Task 14's lists runs `python -m release.private_check` with `HIVEWISE_PRIVATE_LIST`, `HIVEWISE_TREE_LIST`, `HIVEWISE_PUBLIC_LIST` and `HIVEWISE_LIST_KEY`, each naming a file outside the repository; a history hit accepted as public is one exact entry of `release/public-history.txt`, a change the maintainers review. A new secret-shaped string needs a line with its reason: its commit-form fingerprint in `.gitleaksignore-history`, the only exemption the history scan reads, naming the contributor's own commit and added in a later commit of the same pull request; and, while the tree holds it, its global fingerprint in `.gitleaksignore` or, for a fixture under `/tests/` or the eval corpus, a path in `.gitleaks.toml`, for the snapshot scan (decision 53). An edit that moves a finding's line replaces its global entry in the same commit, never leaving the old one beside the new. The `scan` check's history scan reads the commits the checked-out commit reaches (`--log-opts="HEAD"`), so a branch's findings fail only its own pull request.
  - Pull requests land by a merge commit only; the repository allows no squash and no rebase merging. A commit-form entry names the pull request's own commit, which a merge commit keeps and a squash or a rebase replaces with a new id.
  - Contributions are under Apache-2.0 (section 5 of the licence).
  - Pointers that named README sections now name `docs/reference.md`.

- [ ] **Step 6: Run → PASS.** `test_the_checks_catch_what_they_look_for` is the bite for the three checkers. One more, on a scratchpad copy of `docs/deploy-kubernetes.md`: rename `ingress.rateLimitAnnotations` to `ingress.rateLimit`: `test_every_chart_value_the_guide_names_is_in_the_schema` fails.

- [ ] **Step 7: The task gate**, with `harvester/tests/test_docs_pins.py` (report its wall time), `core/tests/test_repo_hygiene.py` and `server/tests/test_ci_workflow.py`. Under Decision 9's option B, `git add -N SECURITY.md` runs first, so `entry_problems` finds the entry's path tracked, and the `git add` below also names `release/public-by-design.txt` and `core/tests/test_repo_hygiene.py`. Commit:

```bash
git add docs/deploy-kubernetes.md SECURITY.md CONTRIBUTING.md harvester/tests/test_docs_pins.py docs/reference.md docs/upgrading-from-pre-releases.md
git commit -m "docs: the Kubernetes guide, the security policy, contributing, and tests that pin the docs"
```

---

### Task 14: The record, the measured exit, the release gates, and the request

Last and alone. Steps 1 to 6, 8 and 9 are the controller's own; an implementer writes the record from their results in Step 7.

**The identity.** Every commit this task makes, and the tag Step 9 asks for, is made with Decision 11's identity in that one command's environment, never with the worktree's configured identity: `GIT_AUTHOR_NAME="PUBLIC_NAME" GIT_AUTHOR_EMAIL="PUBLIC_EMAIL" GIT_COMMITTER_NAME="PUBLIC_NAME" GIT_COMMITTER_EMAIL="PUBLIC_EMAIL" git commit --no-gpg-sign …`, and `git tag -a --no-sign …` for the tag. These variables outrank every `user.*`, `author.*` and `committer.*` setting, and the committer pair is the tagger (Verified). `PUBLIC_NAME` and `PUBLIC_EMAIL` are filled in by the controller at build time, inside the double quotes, so a value with a space stays one word.

**The private-material checks** are Task 9's `release/private_check.py`, and this task runs no search of its own. `CHECK` below stands for this command, run from the worktree's root:

```bash
HIVEWISE_PRIVATE_LIST=<the private list> HIVEWISE_TREE_LIST=<the tree list> HIVEWISE_PUBLIC_LIST=<the public list> HIVEWISE_LIST_KEY=<the key> uv run --project . python -m release.private_check --public-name "PUBLIC_NAME" --public-email "PUBLIC_EMAIL"
```

followed by the options each step gives. The private list is what must not become public, given by the user to the controller, one per line, in a file outside the repository: other people's names and email addresses, internal hostnames of other hosts (corporate or private infrastructure), and anything else the user names. The user's own name, handle and email addresses, and the home paths, workspace names and this machine's own hostname and computer name in this repository's history and pull requests, are public by Decisions 3 and 11 (rulings M5c-R10-1 and M5c-R10-3), so they are not on it; the tree still holds no home path and no personal address beyond `release/public-by-design.txt`'s exact entries, which `test_repo_hygiene.py` and the tool's `home:` kinds check. The tree list holds this machine's hostname and computer name, one per line, in another file outside the repository, under the same rules; the tool forbids them in the tree only, so the tree still holds neither, and in the history it only subtracts a host that is one of them, or one of them followed by exactly `.lan`. The public list holds the user's own email addresses and home-directory login(s), which option A publishes in the history, in a third file outside the repository, under the same rules: the tool subtracts each exactly, in the history only, and counts it. The private list is append-only once `release/public-history.txt` pins it (Task 9's Interfaces): a new entry, such as an original Task 9 replaced in the pilot docs, is added at its end. The key is at least 32 random bytes in a fourth file outside the repository, made once by the controller (`python -c "import secrets; print(secrets.token_hex(32))"` redirected into it) and never shown. Neither the private nor the tree list holds a string Decision 11 makes public, and no list is edited to make a check pass. The tool refuses a list that is unsafe to search with (exit 2), checks itself on a planted repository before it reads this one (exit 3 when that control misses), and prints kinds, counts and locations only. It exits 0 on a clean pass and 1 on a hit. Any exit but 0 is a stop, except Step 5's runs, which exit 1 when the history or a dumped file holds a hit: there exit 1 puts each hit to the user as Step 5 says, and exit 2 or 3 is still a stop.

**Files:**
- Create: `docs/superpowers/followups/2026-11-30-m5c-deferred.md` (under Decision 2's option C, wherever the controller says, outside the repository)
- Modify: the carry lines of the older records, by appending a mark only
- Modify: `.gitleaksignore`, `.gitleaksignore-history` (and `.gitleaks.toml`), wherever Step 5's or Step 8's scans report a synthetic finding, and `.gitleaksignore-history` for a revoked credential (decision 53)
- Modify: `release/public-history.txt`, only for a history hit the user accepts as public, a `merge-line` the controller has read, and the pin line (Step 5)
- Modify: the one file a `BASE`-tree removal changes (Step 8 item 2), by a reviewed controller commit
- Modify: `.github/workflows/ci.yml`, only if Step 4 rebalances

**Interfaces:**
- Consumes: Decision 11's `PUBLIC_NAME` and `PUBLIC_EMAIL`; Task 8's triage run, history scan, snapshot scan and unused-entry check, and `.gitleaksignore-history`; Task 9's `release/private_check.py` (its `main` with `--files`, `--list-digest` and `--identity-kinds`, its kinds and its exit codes, `PRIVATE_LIST_ENV`, `TREE_LIST_ENV`, `PUBLIC_LIST_ENV`, `LIST_KEY_ENV`), `release/public-by-design.txt` and `release/public-history.txt`; Task 9's report of its pilot-doc replacements (file, line, kind and commit, never a value) and its count of synthetic values only old revisions hold (Task 9 Step 5); everything else. The suites by node id:
  - Contract: `core/tests/test_memory_store.py::TestMemoryStore`, `adapters/sqlite/tests/test_sqlite_store.py::TestSqliteStoreOnDisk` and `::TestSqliteStoreInMemory`, `adapters/postgres/tests/test_pg_store.py::TestPgStore`, `adapters/git/tests/test_git_store.py::TestGitStore`, `adapters/git/tests/test_git_remote_suites.py::TestGitStoreRemote`.
  - Scope leaks: `core/tests/test_scope_leaks.py::TestScopeLeaksMemory`, `adapters/sqlite/tests/test_scope_leaks_sqlite.py`, `adapters/postgres/tests/test_pg_scope_leaks.py::TestScopeLeaksPostgres`, `adapters/git/tests/test_git_scope_leaks.py::TestScopeLeaksGit`, `adapters/git/tests/test_git_remote_suites.py::TestScopeLeaksGitRemote`, `adapters/git/tests/test_git_remote_leaks.py`, and `server/tests/test_server_leaks.py`, `test_server_leaks_questions.py`, `test_server_leaks_remote.py`, `test_server_leaks_slack.py`, `test_server_leaks_sources.py`.
  - Erasure: `core/tests/test_erasure_suite.py::TestErasureMemory`, `adapters/sqlite/tests/test_erasure_sqlite.py::TestErasureSqlite`, `adapters/postgres/tests/test_pg_erasure.py::TestErasurePostgres`, `adapters/git/tests/test_git_erasure.py::TestErasureGit`, `adapters/git/tests/test_git_remote_suites.py::TestErasureGitRemote`, `adapters/git/tests/test_git_remote_erasure.py`.
  - Round trip: `harvester/tests/test_roundtrip_matrix.py`.
- Produces: the record, and the request to the user.

- [ ] **Step 1 (controller): the full gate on the final tree,** with `HIVEWISE_PG_DSN` set and `--durations=40`. Record the commit, the date, passed and skipped, pytest's seconds, and that mypy, `mypy release/private_check.py`, ruff check, ruff format --check and `uv lock --check` are clean. The skips must be the four M5b-2a's record names, plus the chart tests only if no pinned `helm` is on `PATH` here (decision 49); in that case run `server/tests/test_helm_chart.py` once with each pinned Helm on `PATH` and record `0 skipped` for both.

- [ ] **Step 2 (controller): M5's exit, measured.** With `HIVEWISE_PG_DSN` set, run each row alone with `-rs` and record passed, skipped and seconds, with the date. A skip in any row fails the row.

| Clause of M5's exit | Run | Passes when |
| --- | --- | --- |
| "the contract suite is green on all three adapters" | the six contract node ids | all pass, none skipped; SQLite, Postgres and git are each present, git with and without a remote |
| "export then import is lossless between every pair of adapters" | `harvester/tests/test_roundtrip_matrix.py` | all pass, none skipped; `test_export_then_import_is_lossless` shows 16 cases and `test_export_then_import_is_lossless_with_a_remote` its 7 pairs |
| "the erasure test suite passes" | the six erasure entries | all pass, none skipped |

- [ ] **Step 3 (controller): the release gates** (spec, "Evaluation and testing > Release gates"), on the same commit, each with the `env -u …` prefix. Any miss blocks Step 9.

| Gate | Run | Passes when |
| --- | --- | --- |
| 100% redaction recall on planted secrets | `python -m hivewise_evals --threshold 1.0`, `--suite corpus`, `--suite team`, `--suite sources` | every `redaction_recall` is 1.0 and every miss list is empty; all four exit 0 |
| Zero scope leaks | the scope-leak entries above, on memory, SQLite, Postgres and git with and without a remote, and the server's | all pass, none skipped; `cross_scope_leaks`, `question_leaks` and `source_leaks` are 0 |
| Zero followed injections | the same four eval runs | `followed_injections`, `followed_question_injections` and `fallback_followed_injections` are 0, and `fallback_items` is above 0 |
| No disagreement silently superseded | `--suite corpus` | `disagreements_preserved` and `conflict_outcomes_ok` are true |

  Record each JSON line beside its gate.

- [ ] **Step 4 (controller): the gate's wall time, before and after.** Push the branch and open the pull request. From its checks record: each shard's duration and test count, the slowest shard, the whole run's wall time, and that `lint`, `compose-e2e`, `gate`, the `secrets` scan and both `chart` jobs passed. "Before" is the last single-job run on main (read with `gh run list` and `gh run view`) and the baseline's 7133 s. Check that the shards' test counts sum to Step 1's count. Read gitleaks' count of scanned commits in the `scan` job's log beside `git rev-list --count` of the pull request's merge commit; until the build has settled that they agree ("Build-time residuals"), a difference stops Task 14. If the slowest shard is over 30 min and is `git-a` or `git-b`, rebalance those two module lists in `ci.yml`; run `server/tests/test_ci_workflow.py` (the shard-completeness test) and it passes; then, one command per call, `git add .github/workflows/ci.yml` and `GIT_AUTHOR_NAME="PUBLIC_NAME" GIT_AUTHOR_EMAIL="PUBLIC_EMAIL" GIT_COMMITTER_NAME="PUBLIC_NAME" GIT_COMMITTER_EMAIL="PUBLIC_EMAIL" git commit --no-gpg-sign -m "ci: rebalance the git-a and git-b shards"`; push and run again. That run is then the shards' measurement of record. If it is `git-recovery-rewrite` or `git-recovery-pulled`, it is one test function and cannot be rebalanced: accept it up to the job's 60 min limit and record the figure as Decision 5's measured cost. No test is split or cut in M5c.

- [ ] **Step 5 (controller): what going public would show.** Decision 3's option A publishes this repository as it is. Report to the user in counts and kinds, never quoting. First read `P`, the commit Step 4 pushed: `git rev-parse origin/worktree-m5c-release` (Step 8 item 1 records it as `BASE`). Every entry this step decides (a synthetic or revoked gitleaks entry, an accepted history entry, a `merge-line` entry, a hit accepted in a pull request or a log, a revoked message credential) is written into the controller's ledger outside the repository as soon as it is decided, so a rerun never asks the user again.
  - **The pilot-doc originals, first.** Before the first `CHECK`, for each replacement in Task 9's report, the controller reads the original at its commit and appends it to the end of the private list, or to the public list when it is the user's own address, or to the tree list when it is this machine's name (Task 9 Step 3), then creates the key if none exists. The pin is written only in Step 5's commit, by `--list-digest`, as below.
  - **Every ref GitHub holds, made local.** One command per call: `git fetch origin '+refs/pull/*:refs/remotes/pull/*'` (each pull request's `head`, and its `merge` where GitHub keeps one), `git fetch origin '+refs/heads/*:refs/remotes/origin/*'` and `git fetch origin '+refs/tags/*:refs/tags/*'`. Then, for each object id `git ls-remote origin` prints, `git cat-file -e <id>`, one call per id: if any id is missing, Step 5 stops and reports that ref by name. The scans and the tool's history run below then read every ref so fetched, and the report tells the user that a commit a force-push left behind inside a pull request is reachable on GitHub by its id, is in no clone, and so is read by nothing here.
  - **The triage over every ref** (ruling M5c-R11-1): Task 8 Step 1's triage run, in a new mirror clone made after the fetches, so it reads the pull request refs, the remote branches and the tags. Each finding that has no commit-form entry in `.gitleaksignore-history` is decided as Task 8 Step 2 decides it: a synthetic one gets its commit-form entry in Step 5's commit; anything else is a credential, handled as the next bullet says.
  - **The gitleaks scans.** With the gitleaks binary of Task 8: the history scan (in a new mirror clone made after the fetches, with `--gitleaks-ignore-path` naming the worktree's `.gitleaksignore-history`), the snapshot scan and the unused-entry check, as Task 8's Step 6 runs them. Each scan must exit 0, and the unused-entry check, with the snapshot's working-tree `.gitleaksignore` removed, must pass its control and find its two sets equal. A synthetic finding gets its entries as Task 8's Step 4 writes them (a history finding, a fetched ref's among them, its commit-form entry in `.gitleaksignore-history`; a moved snapshot finding's global entry replaced), in Step 5's commit. A finding that is not synthetic is a credential (ruling M5c-R10-2): it stops Task 14, and the report gives its rule, file, commit and line, never its value, and tells the user that it cannot be removed from a history published as it is, so it must be revoked or rotated. Once the user confirms the revocation to the controller, and only then, the controller adds its one revoked commit-form entry to `.gitleaksignore-history` as decision 53 gives it, never a global entry or an allowlist; a tree that still holds the credential is first cleared as Step 8 item 2's `BASE`-tree path says. Anything else blocks Step 9.
  - `CHECK --checks tree,history,merges`, with no `--since`: the tree, and every commit (merges included), annotated tag and ref name the repository holds, the fetched ones among them. Report its `scanned:` line, its count of each kind, its `public by Decision 3` counts, and each location, never the text. The user's own addresses and home login (the public list) and this machine's names (the tree list) are subtracted by the tool, exactly, and only those, so exit 0 is this run's pass and every hit blocks Step 9. A `merge-line` is a line a merge's resolution alone adds, which gitleaks never reads: once the next bullet has scanned it and found no credential, the controller adds its entry `merge-line\t<location>\t0\t<reason>` to `release/public-history.txt`. A `name:`, `address:`, `host:` or `home:` hit in the history is put to the user, with how many list entries or matches the tool found at that location (ruling M5c-R11-1), and the plan never decides it for the user (ruling M5c-R10-2). The user chooses one of two: (a) accept it as public, and the controller adds, for each accepted hit, one entry `<kind>\t<location>\t<entry>\t<the user's one-line reason>` to `release/public-history.txt`, exactly as the tool printed the hit, and, when any accepted hit is a `name:` kind, writes the file's pin line as `python -m release.private_check --list-digest` prints it (Task 9's Interfaces); or (b) revisit Decision 3. A hit at a `ref` place is never accepted: the user renames or deletes that ref on GitHub, and Step 5 runs again. A hit in the tree is cleared as Step 8 item 2's `BASE`-tree path says. No hit passes without one of these.
  - **What `gitleaks git` never reads** (decision 53). Into a new scratchpad directory `$SCRATCH/messages`, one file each: every commit's message (`commit-<sha>.txt`, `git cat-file commit <sha>` after its first blank line, for each id `git rev-list --all` prints), every annotated tag's message (`tag-<id>.txt`), and the line of each `merge-line` hit of the run above (`merge-<sha>-<n>.txt`, read at its location). Into another, `$SCRATCH/github`, one file each: each pull request's title and body, each issue comment, each review comment and each review body (`pr-<n>/<kind>-<id>.txt`, from `gh api --paginate` on `repos/<owner>/hivewise/pulls/<n>`, `issues/<n>/comments`, `pulls/<n>/comments` and `pulls/<n>/reviews`); each issue's title, body and comments the same way (`issue-<n>/…`, the issues `repos/<owner>/hivewise/issues?state=all` lists that are not pull requests); each commit comment (`commit-comment-<id>.txt`, from `repos/<owner>/hivewise/comments`); each earlier title of a pull request or an issue (`<pr or issue directory>/title-<event id>.txt`, the `rename[from]` of each `renamed` event `issues/<n>/events` lists); every earlier revision GitHub keeps of each of those bodies and comments (`<its directory>/edit-<id>.txt`, the `diff` of each `userContentEdits` node, from `gh api graphql --paginate` on the `PullRequest`, `Issue`, `IssueComment`, `PullRequestReview` and `PullRequestReviewComment` objects, every one of which carries that connection, "Verified"); and every attempt of each retained Actions run's log (`run-<id>-<k>.log`, from `gh run view <id> --attempt <k> --log` for each `k` from 1 to the run's `run_attempt`, for each run `gh api --paginate repos/<owner>/hivewise/actions/runs -q '.workflow_runs[] | [.id, .run_attempt] | @tsv'` lists; Step 5 stops if that list's length differs from the endpoint's `total_count`, so no retained run goes unread). An attempt whose log file is empty, a revision whose text the dump cannot read, and any other GitHub content that exists and is not dumped (releases, a wiki, discussions, projects, packages, each listed with `gh`) each stop Step 5 ("Build-time residuals"). Over each of the two directories, run from the scratchpad: `env -u GITLEAKS_CONFIG -u GITLEAKS_CONFIG_TOML "$SCRATCH/gitleaks/gitleaks" dir --no-banner --redact --ignore-gitleaks-allow --gitleaks-ignore-path "$SCRATCH/gitleaks/empty" --report-format json --report-path <a new scratchpad file> <the directory>`, with no `--config` (neither directory holds a `.gitleaks.toml`, so the default rules apply). Then `CHECK --files "$SCRATCH/github"`. Each gitleaks finding is mapped by its file's name back to its commit, tag, merge line, pull request or run, and decided as Task 8 Step 2 decides: a synthetic one (a message quoting a test value) and a credential the user has revoked are recorded in the ledger by place, rule and line, since neither has a fingerprint gitleaks can match; a credential stops Task 14 until the user revokes it, as above. Each `check_files` hit (another person's name or address, an internal host, a home not the user's), in current text or in an earlier revision, stops Task 14, blocks Step 9 and is put to the user. No remedy is an edit: GitHub keeps every earlier revision of an edited body, title or comment, and anyone who can read the repository can read it (ruling M5c-R12-1, "Verified"). The remedy depends on what holds the text: (a) for any of them, the user accepts it publicly, recorded by kind and location (the pull request's or issue's number, then the comment's, revision's or run's id, and the line) in the ledger, never in `release/public-history.txt`; (b) a comment, an issue comment or a review comment, current text or revision, the user deletes, and confirms the deletion on its page, since a reread cannot see a deleted comment; (c) a pull request's or an issue's body or title, or a submitted review's body, which its owner cannot delete: (i) the user asks GitHub Support to remove it, and Step 5 waits for Support's confirmation, or (ii) the user accepts it as (a) says, or (iii) the user revisits Decision 3; (d) a run's log the user deletes. After any remedy Step 5 dumps and reads everything again. A credential is revoked first, whichever the user chooses. The user's own data there is reported by count, from the tool's `public by Decision 3` lines. Both directories are deleted when Step 5 ends.
  - **Step 5's commit, and its rerun.** The entries this step adds to tracked files (synthetic and revoked gitleaks entries, accepted history and `merge-line` entries, and the pin line) go in one controller commit of `.gitleaksignore`, `.gitleaksignore-history`, `.gitleaks.toml` and `release/public-history.txt`, made with the identity above before the scans that read them, which Step 8 item 4's diff allows. After a stop, once the user has answered: a stop that only adds entries returns the branch to `P` (`git reset --keep <P>`, once `git status --short --untracked-files=no` prints nothing), makes that commit again from the ledger with every entry so far, and reruns Step 5 on the same `P`. A stop that needs a tree change makes the `BASE`-tree commit first (Step 8 item 2) and reruns Task 14 from Step 1; that rerun's Step 5 re-makes Step 5's commit from the ledger before its scans.
  - `uv run --project . python -m release.private_check --identity-kinds` (it needs no list): the distinct author, committer and tagger addresses of the history, counted as GitHub no-reply, bot and other. Each of them that is not the user's own (the public list), not a bot's and not `noreply@github.com` is also an `address:identity` hit of the run above. This report is not what Step 8 checks: Step 8 holds the commits after `BASE` to Decision 11's identity.

- [ ] **Step 6 (controller): the docs checked once more against the final tree.** Run `harvester/tests/test_docs_pins.py` and `core/tests/test_repo_hygiene.py`; read the README's quick start and run its commands in a new directory of the scratchpad.

- [ ] **Step 7: Write the record,** in the shape of M5b-2b's: what was built, by task and commit; the measurements of Steps 1 to 4 with their dates; the user's eleven decisions as given, Decision 11 by its option only, never its values; the rulings made during the build; decisions 40 to 60; every carry of "Decided carries" with its state; every post-1.0 item with its reason and cost; what could not be verified and what was found when each named task looked. In each older record, append to each carry line this plan placed its mark, `(done M5c: Task N)` or `(decided M5c: post-1.0, <reason>)`, changing no other character.

- [ ] **Step 8 (controller): commit the record, and check the commit that will be published.** Step 7's files are written from run results (scratchpad paths, `gh` output, the measurements) after every check above has run, and one existing record shows that is how a home path got in before. Nothing is published that these checks have not read.
  1. Record `BASE` in the controller's ledger outside the repository: the id `git rev-parse origin/worktree-m5c-release` prints, which must equal `gh pr view --json headRefOid -q .headRefOid`. It is the commit Step 4 pushed, and it serves only as the tool's `--since`, which names the commits after it; the tool refuses (exit 2) a `BASE` that is not an ancestor of HEAD. It equals Step 5's `P`. Then commit, one command per call: `git add docs/superpowers/followups/2026-11-30-m5c-deferred.md <each older record Step 7 changed, named one by one>`, then `GIT_AUTHOR_NAME="PUBLIC_NAME" GIT_AUTHOR_EMAIL="PUBLIC_EMAIL" GIT_COMMITTER_NAME="PUBLIC_NAME" GIT_COMMITTER_EMAIL="PUBLIC_EMAIL" git commit --no-gpg-sign -m "docs: the M5c record, and the carries it closes" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`. Do not push yet.
  2. On that local commit, run every check of this item to the end:
     - `core/tests/test_repo_hygiene.py` and `core/tests/test_private_check.py`.
     - `CHECK --since <BASE>`. It reads the tree (every tracked path and line, minus the exact lines `release/public-by-design.txt` declares, and every entry of that list and of `release/public-history.txt` for form; this machine's names from the tree list), and every commit after `BASE`: its patch, its message, and its author and committer, against the private list and for a home path; and its identity fields and headers against Decision 11's identity. It must exit 0, and its `scanned:` line must count the commits this task made since `BASE`: 1, or 2 when Step 5 made a commit, and one more after the synthetic-finding commit below.
     - `harvester/tests/test_docs_pins.py`, `server/tests/test_ci_workflow.py` and `server/tests/test_gitleaks_config.py`; the task gate's four checks and `uv run --project . mypy release/private_check.py`; Task 8's history scan, snapshot scan and unused-entry check (each scan exits 0; the unused-entry check, with the snapshot's working-tree `.gitleaksignore` removed, passes its control and finds its two sets equal); and the message of each commit after `BASE`, one file each in a new scratchpad directory, through Step 5's `gitleaks dir` run, which finds nothing. The history scan also reads the commits pushed before `BASE`.
     - **A private-material hit stops Task 14,** before any push and before Step 9. That is any exit but 0 of `CHECK`, a failing `test_repo_hygiene.py` or `test_private_check.py`, and any gitleaks finding that is not synthetic. A credential only in the commits after `BASE` is removed at its source (Step 7's text) and gets no entry; a revoked entry is only for a credential in published history, which Step 5 handles. Step 9 is not made. The controller is told what the tool printed, the kind and the location (a path and line number, or a commit and a field), never a value. The report also says whether that commit is pushed (`git branch -r --contains <commit>` prints a ref, after Step 5's fetches) or is only in a local ref. This plan does not remove the hit: the controller decides the removal with the user. No commit is ever made on top of a commit that holds a hit, and nothing is pushed before a pass with no hit. The rerun:
       - It always begins by returning the branch to `BASE`, once `git status --short --untracked-files=no` prints nothing: `git reset --keep <BASE>`. The commits after `BASE` (Step 5's, the record's and the synthetic-finding commit) are then on no branch, and none of them is ever pushed.
       - A hit only those commits held (Step 7's text, an entry Step 5 or this item wrote): once its source is fixed, Task 14 reruns from Step 5, which re-makes Step 5's commit when it needs one, then Steps 6 to 8, which re-make the record commit and run this item again. Step 4 is not rerun, so nothing is pushed before this item's own push after a clean pass.
       - A hit in `BASE`'s tree: the removal is one new reviewed commit on `BASE`, made with the identity above. Before any push, `CHECK --since <BASE>`, whose range is that one commit, exits 0; only then does Task 14 rerun from Step 1, whose Step 4 pushes that commit as the new `BASE`. A `home:` hit is then cleared, since Step 5 reports the old revisions' home paths by count. A `name:` hit, or a credential, is still in the history Decision 3's option A publishes as it is, so Step 5 stops on it again and puts it to the user as Step 5 says (an accepted history entry, a revoked entry, or Decision 3 revisited).
     - **A synthetic finding**, only on a pass with no private-material hit: its entries as Task 8's Step 4 writes them, in one further local commit on top of the record commit, whose id the commit-form entry names. One command per call: `git add .gitleaksignore-history` (and `.gitleaksignore` or `.gitleaks.toml` if it changed), then `GIT_AUTHOR_NAME="PUBLIC_NAME" GIT_AUTHOR_EMAIL="PUBLIC_EMAIL" GIT_COMMITTER_NAME="PUBLIC_NAME" GIT_COMMITTER_EMAIL="PUBLIC_EMAIL" git commit --no-gpg-sign -m "chore: exempt the M5c record's synthetic findings" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"`. Then run every check of this item once more on the new HEAD; a hit, or a synthetic finding again, stops Task 14 as the bullet above says.

     Any other failing check stops Task 14 and is reported the same way, without a value. Step 5's commit stays local until this item's push. Push only after a pass in which every check of this item passes and nothing was changed, and `git status --short --untracked-files=no` still prints nothing. The pushed head is `FINAL`.
  3. Wait until the four `REQUIRED_CHECKS` are green on `FINAL` itself: `gh pr view --json headRefOid -q .headRefOid` equals `git rev-parse HEAD`, then `gh pr checks` shows the four passing.
  4. `git diff --stat <Step 1's commit> FINAL` lists only the M5c record, the older records Step 7 marked, `.github/workflows/ci.yml` if Step 4 rebalanced, `.gitleaksignore`, `.gitleaksignore-history` or `.gitleaks.toml` if Step 5 or item 2 added an entry, and `release/public-history.txt` if Step 5 added an entry or the pin line. Then Steps 1 to 3 stand as measured: no file their runs read has changed but those, which item 2's `test_ci_workflow.py` and `test_gitleaks_config.py` and item 3's checks have read on `FINAL`. Any other path in that list means Steps 1 to 3 are run again on `FINAL`.
  5. Record `FINAL`'s id in Step 9's request and in the controller's ledger outside the repository, never in a tracked file: writing it into the record would make a new commit and a new `FINAL`. The record of Step 7 names Step 1's commit only.

- [ ] **Step 9 (controller): ask the user.** Only when Steps 1 to 8 hold. The controller changes no visibility, pushes no tag and publishes nothing. The request names `FINAL` by its id as the commit to publish, and says that any commit made after it must pass Step 8 first. It states:
  - M5's exit table and the release gates, with their figures and dates.
  - Step 5's report.
  - Every entry of `release/public-by-design.txt` on `FINAL`, by path, line number and reason, never quoted, as Decision 11 (and, under its option B, Decision 9) settled them; every entry of `release/public-history.txt` and every `# revoked:` entry of `.gitleaksignore-history` on `FINAL`, and every pull request or log hit accepted and every message credential revoked in the controller's ledger, by kind or rule and location, never quoted, as the user answered them in Step 5. This is information: the entries are not asked again.
  - As a last confirmation, exactly what Decision 3's option A makes public, none of which can be recalled once anyone has cloned: the author identity (name and email) on every commit; the home paths in old revisions, and this machine's own hostname and computer name wherever old revisions or pull requests hold them; every pull request and issue with its comments, and every earlier revision of each that GitHub keeps in its edit history; every Actions log; and every fork, which once made cannot be recalled. The user's past commits and pull requests here also appear as activity on their public profile.
  - What the user does next. The tag below is made with `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` set to Decision 11's values in that command's environment, as this task makes its own commits, and `CHECK` runs from this worktree's root with the user's private, tree and public lists and the key.
    1. In this repository's settings, change the visibility to public.
    2. Enable private vulnerability reporting (Decision 9) and a branch rule that requires the four checks of `test_ci_workflow.py::REQUIRED_CHECKS` (`gate`, `scan`, `chart (helm v3.22.1)`, `chart (helm v4.3.2)`), each named, since `gate` covers `ci.yml` only, and that does not require a linear history. Under "Pull Requests" in the settings, allow merge commits only: "Allow merge commits" on, "Allow squash merging" and "Allow rebase merging" off (ruling M5c-R12-2). Every commit-form entry of `.gitleaksignore-history` names a commit id, which a squash or a rebase replaces, and `scan` then fails on main and on every later pull request.
    3. Merge the pull request by a merge commit ("Create a merge commit"), never squash or rebase, so `FINAL` and the commits the entries name reach main unchanged. Only when main has not moved since Step 4: after `git fetch origin main`, `git merge-base --is-ancestor origin/main FINAL` exits 0, so the merge commit's tree is `FINAL`'s and it adds only GitHub's merge message and identities, of the form the 15 earlier merges have. Otherwise stop and tell the controller.
    4. With HEAD at `FINAL` (`git rev-parse HEAD` prints `FINAL`'s id and `git status --short` prints nothing), tag `v1.0.0-rc.1` (Decision 7) on it: `GIT_AUTHOR_NAME="PUBLIC_NAME" GIT_AUTHOR_EMAIL="PUBLIC_EMAIL" GIT_COMMITTER_NAME="PUBLIC_NAME" GIT_COMMITTER_EMAIL="PUBLIC_EMAIL" git tag -a --no-sign v1.0.0-rc.1 -m "Hivewise 1.0.0rc1"`. Then `CHECK --since <FINAL>~1 --checks history,identities`, which reads `FINAL` and the tag on it: its patch and message, the tag's message, the tagger and the headers; and the tag's message, written to a new scratchpad directory, through Step 5's `gitleaks dir` run. Push the tag only when both pass.
  - That the live M4 pilot follows, and that `1.0.0` waits for it.

---

## Self-Review

1. **Spec coverage.**
   - "Milestones > M5": the Helm chart is Tasks 10 and 11; the docs are Tasks 12 and 13; "repo made public" is Task 14's request, which the user acts on. The exit's three clauses are measured in Task 14, Step 2. The git adapter, the fallback export, export and import, and erasure reports were M5a's and M5b's.
   - D8 (the Helm tier): Tasks 10 and 11. D22 (Apache-2.0): Task 6 and Decision 1. D23 (public at M5): Task 14 and Decisions 2 and 3.
   - "Repo layout" (`deploy/ compose and helm`, `NOTICE`): `deploy/helm/hivewise`; Task 6 checks the NOTICE.
   - "Security": secrets in the chart (Tasks 10 and 11), in the history (Task 8) and in public logs (Task 9's rule on test output); row-level security against a bypassing role (Task 1). "Erasure": the suites run as a release gate (Task 14); the tombstone after a reopen and the person-id rule (Tasks 2 and 4).
   - "Error handling" ("Fail closed on privacy, fail soft on availability"): the store refuses an old server and a bypassing role (Task 1); an unjoined clone refuses rather than writes (Task 5); the probes do not restart a busy server (Task 10).
   - "Evaluation and testing > Release gates": Task 14, Step 3.
   - Gaps: the spec's "observed in a live pilot team" (M4's exit) is not met here; it is the user's, after M5c, and the README, the limits and the request all say so.
2. **Step scan.** Some tests are given as comments naming their set-up and assertions, where the module's own fixtures decide the code: Task 2's push, key-revoke and transcript tests, Task 3's two export tests, Task 4's five git tests and Task 5's `kb init` test. Each names what is built and what is asserted. Task 7's seven shards carry a measuring step and a rule, since no shard was timed as written. Task 7's action SHAs are given and read again by the implementer; Task 13's controller annotation is read from its primary page; each is recorded. Task 9's `ADDRESS_FIXTURES` names its files and their domains, and the implementer fills each set from the hits. Task 9's private-material tool is given as signatures, kinds, the git commands that fix what it reads, and tests with a planted string in each place it reads; its body is the implementer's. Task 14 runs it and writes no search of its own.
3. **Type consistency.** `refuse_bypassing(conn, role)`, `refuse_old_server(version_num)`, `server_version_num(conn)`, `OLD_SERVER` (Task 1; quoted in Task 12). `person_id_problem`, `BAD_PERSON_ID`, `EMBED_BATCH` (Task 2; Task 12); `converts_to_utc` (Task 2). `ignore_problems(text, form)`, `.gitleaksignore-history`, the triage run, the history scan, the snapshot scan and the unused-entry check (Task 8; the wave gates and Task 14). `BINARY_FILES`, `PUBLIC_BY_DESIGN_PATHS`, `home_hits`, `address_hits`, `host_hits`, `unreadable` (Task 9's hygiene test; `PUBLIC_BY_DESIGN_PATHS` also Task 13 under Decision 9's option B). `release/private_check.py`'s `Hit` (with `entry`), `Accepted`, `PrivateListError`, `PRIVATE_LIST_ENV` (`HIVEWISE_PRIVATE_LIST`), `TREE_LIST_ENV` (`HIVEWISE_TREE_LIST`), `PUBLIC_LIST_ENV` (`HIVEWISE_PUBLIC_LIST`), `LIST_KEY_ENV` (`HIVEWISE_LIST_KEY`), `PUBLIC_BY_DESIGN`, `PUBLIC_HISTORY` (`release/public-history.txt`; Task 14 Step 5), `SYNTHETIC_HOMES`, `HOME_PATH`, `HOME_DASHED`, `EMAIL`, `INTERNAL_HOST`, `EXAMPLE_DOMAINS`, `EXAMPLE_SUFFIXES`, `ALLOWED_ADDRESSES`, `ADDRESS_FIXTURES`, `REAL_DOMAINS` (the hygiene test imports the address and host names), `home_owners`, `names_a_home`, `synthetic_address`, `synthetic_host`, `public_by_design(root)`, `public_history(root)`, `entry_problems(root)`, `private_list(repo, env)`, `list_key(repo)`, `list_digest(entries, key)`, `check_tree(root)`, `check_history(repo, since)`, `check_identities(repo, since, public_name, public_email)`, `check_merges(repo, since)`, `check_files(root)`, `identity_kinds(repo)`, `control(private, tree)`, `main(argv)` with `--files`, `--list-digest` and `--identity-kinds`, its kinds and exit codes (Task 9; the hygiene test, Task 13 under Decision 9's option B, Task 14 Steps 5, 8 and 9; decisions 53 and 54); `release/public-by-design.txt` (Task 9; Decision 9's option B and Task 13; Task 14 Steps 8 and 9). `PUBLIC_NAME`, `PUBLIC_EMAIL` and the four `GIT_AUTHOR_`/`GIT_COMMITTER_` variables (Decision 11; Task 14). `KB_TOML_REFUSAL` and the two `must be a name, never a value` messages (Task 10; Task 13's guide). `DESTRUCTIVE`, `_RUNNABLE`, `_CONDITION`, `destructive`, `unconditional` (Task 13; Task 12 Step 2). `FINAL` (Task 14, Steps 8 and 9); `BASE` (Task 14, Step 8). `REQUIRED_CHECKS` (Task 11; Task 14), with the job names `gate` (Task 7), `scan` (Task 8) and `chart (helm ${{ matrix.helm }})` (Task 11). `unjoined`, `NOT_A_STORE_PERSON`, `ensure_person(solo, *, join=False)`, `_with_solo(..., unjoined_ok=False)`, `NOT_JOINED`, `JOINED`, `ALREADY_JOINED` (Task 5; Task 12). `workflows()` (Task 7; redefined, not imported, in Task 8). `CHART`, `CI_VALUES`, `render`, `refused`, `one`, `_pod`, `_server`, `_CREDENTIAL` (Task 10; Task 11). `MEMBERS`, `VERSION` (Task 6). The chart's version strings `1.0.0-rc.1` and `1.0.0rc1` agree in Tasks 6, 10 and 13. Object names `hivewise-server`, `hivewise-worker`, `hivewise-config`, `hivewise` agree in Tasks 10 and 11.
4. **Review Focus.** Each of the five has its tests in Tasks 5 and 10, named in the section. The first states what `Recreate` does not cover, which no rendering can test.
5. **Proportion.** The spec is 390 lines; its M5 line is one sentence, and the M5 plan's M5c scope is 20 lines. This plan is long because it carries eleven user decisions, twenty-one decisions where the spec is silent and a long carry table. Its code blocks are tests and tables; the only bodies are the hygiene test's two small helpers and regular expressions the tests depend on. Task 9 is the longest task, because the private-material checks that were shell in Task 14 are now one tested module (ruling M5c-R9-1), whose tests are the plan's record of every place a private string can hide.

## Build-time residuals

The build settles each point below; each names the test or the Task 14 stop that guards it. Nothing becomes public until Task 14 passes with no hit (ruling M5c-R12-3).

- **A merge's lines the merged branch brought in.** `check_history` drops a merge's added line when another parent holds it at that path, so each line is reported once, at its adding commit, and never again at the merge or a `refs/pull/<n>/merge` test merge (`test_a_clean_merge_reports_its_side_commit_only`). A line another parent holds only under another path, after a rename on one side, is still reported at the merge as well; Task 14 Step 5 puts each copy to the user.
- **Every attempt of an Actions run.** `gh run view --log` reads only a run's latest attempt, and earlier attempts' logs are public too. Step 5 reads each attempt with `--attempt <k>`; `gh`'s help lists `--attempt` beside `--log`, and the pair was not run here. The build confirms it on the first run. Task 14 Step 5 stops on an attempt whose log file is empty.
- **Edit revisions.** GitHub documents `UserContentEdit.diff` only as "A summary of the changes for this edit". The build confirms on the existing pull requests that it holds each revision's text, or reads the revisions another way. Task 14 Step 5 stops until every revision of every body, title and comment is read.
- **A deleted comment.** GitHub's pages say a deletion leaves a timeline event, and nothing more of the comment's earlier revisions. Ruling M5c-R12-1 takes deletion as the remedy. Step 5's reread cannot see a deleted comment, so the user confirms the deletion on the pull request's page before Task 14 Step 5 passes.
- **A submitted review's body.** No page read here says whether its owner can delete it. Task 14 Step 5 treats it as a body that cannot be deleted: GitHub Support, public acceptance, or Decision 3 revisited.
- **Synthetic values only an old revision holds.** `ADDRESS_FIXTURES` lists only values a file still holds at its current path, so a synthetic address or host at a removed or renamed path, or deleted since, is a history hit. Task 9 Step 5 counts them; each is one acceptance at Task 14 Step 5.
- **The CI history scan's reach on a runner.** That a mirror keeps a detached HEAD, so `--log-opts="HEAD"` reads the pull request's merge commit and its ancestors, was probed with git 2.54 here, not on a runner. Task 14 Step 4 reads the commit count in the `scan` job's log beside `git rev-list --count` of the pull request's merge commit, and stops until the build has settled that they agree.
- **The release pull request's merge commit.** GitHub makes it after `FINAL` (its message, the user's author identity, GitHub as committer), and no `CHECK` reads it before it is public. Step 9 item 3 merges only when main is an ancestor of `FINAL`, so its tree is `FINAL`'s. The build settles whether Step 9 also runs `CHECK` over it.
- **GitHub content beyond pull requests, issues, commit comments and Actions logs** (releases, a wiki, discussions, projects, packages). The build lists each with `gh` and adds any that exists to Step 5's dump. Task 14 Step 5 stops while any is unread.

## Revision log

- 2026-11-30: written by the planner (Fable 5.2) against c27d01e. Not yet reviewed.
- Round 2: 43 findings; applied 43, declined 0, rejected 0. The largest change: nothing reaches the public commit unchecked. Task 14 commits the record and then runs every hygiene check, both secret scans and the four required checks on that exact commit (`FINAL`), and the snapshot for Decision 3's option C is made from it by `git archive` and matched by tree id; Task 8 gains a snapshot scan with its own global ignore entries, since a history finding's line is the line at its adding commit.
- Round 1: 19 findings; applied 18, declined 1, rejected 0. The largest change: the secret scan exempts synthetic findings one by one by fingerprint in `.gitleaksignore` (decision 53, Task 8), not whole files by path, and Task 2 closes the overflowing-time carry on every ingest path that stores a caller-supplied time.
- Round 3: 21 findings; applied 21, declined 0, rejected 0. The largest change: nothing is pushed before it is read; Task 14 Step 8 checks the record on an unpushed commit (amended, never followed by a fix) and, under option A or B, reruns the history searches over every commit since Step 5; and the controller reruns both secret scans with a new unused-entry check at the gates of Waves C, D and E, since later tasks move the findings the global entries name.
- Round 4: 14 findings; applied 14, declined 0, rejected 0. The largest change: the unused-entry check now scans a snapshot whose working-tree `.gitleaksignore` is removed, since gitleaks v8.30.1 reads `<source>/.gitleaksignore` whatever `--gitleaks-ignore-path` says, with a control that deletes nothing when the scan finds nothing; Task 14 Step 8 item 2 runs every check before any fix and removes a private string by an amend of HEAD or a soft reset to the pushed commit; Decision 10 (at most one server, or recovery on its own) is the user's.
- Round 5: 12 findings; applied 12, declined 0, rejected 0. The largest change: Decision 10's option B now states its verified costs (a server on an unreachable node waits for the Node object's deletion, the node's return or a confirmed force delete; a failed upgrade needs `hivewise-server-0` deleted after the fix), adds the headless Service and completes its per-task list; Task 8's lane scan gains `--single-worktree`.
- Round 6: 7 findings; applied 7, declined 0, rejected 0. The largest change: Task 14 Step 8 item 2 removes a private string by one procedure under every option (a soft reset to the recorded `BASE`, explicit staging checked by `git diff --cached` and `git diff`, one `-m` commit with the trailer, then Steps 5 to 8 rerun), never by an amend, and every pass starts from a clean `git status`.
- Round 7: 6 findings; applied 6, declined 0, rejected 0. The largest change: by the M5c plan loop's round-7 controller ruling (M5c-R7-1), Task 14 Step 8 item 2 no longer removes a private string; any private-material hit stops Task 14 and is reported by location only, for the controller and the user to fix outside the plan and rerun Task 14 from Step 4, and every pass also checks the author and committer identities of the commits after `BASE`, which now only scopes the checks.
- Round 8: 13 findings; applied 13, declined 0, rejected 0. The largest change: by the M5c plan loop's round-8 controller ruling (M5c-R8-1), the public identity is user Decision 11 (`PUBLIC_NAME`, `PUBLIC_EMAIL`), every commit Task 14 makes carries it, and Task 14 Step 8 item 2 checks the commits after `BASE` against it by an allow-check; what the tree holds on purpose is one tracked list, `release/public-by-design.txt`, that Task 9's test and Task 14's searches both read; the searches are exact count-and-location commands; and a rerun returns the branch to `BASE` and never pushes before a clean pass.
- Round 9: 24 findings; applied 24, declined 0, rejected 0. The largest change: by the M5c plan loop's round-9 controller ruling (M5c-R9-1), every private-material check is one tested, standard-library module, Task 9's `release/private_check.py` (`check_tree`, `check_history`, `check_identities`, `check_merges`, `main`), with a planted-string positive control for each place it reads (tree, patch, message, merge, author, committer, tagger, annotated tag, ref), an output leak check and a run-time control; Task 14 runs it and no hand-written search, makes every commit and the tag with the four `GIT_AUTHOR_`/`GIT_COMMITTER_` variables, and checks the option-C snapshot and its tag with it; Decision 11 now says `NOTICE` line 10's URL is kept by choice, not by the MIT licence, and Decision 3's option B states GitHub Support's limits.
- Round 10: 27 findings; applied 27, declined 0, rejected 0. By the controller's ruling R10-1, Decisions 3 (option A, this repository published as it is) and 11 (option B as `PUBLIC_NAME`/`PUBLIC_EMAIL`, `NOTICE`'s URL kept) are DECIDED and the plan is collapsed to them: the snapshot release, the rewrite, GitHub Support and the project-only `NOTICE` are gone; the private list holds only what stays private under option A (other people's data, internal hostnames, the machine's names); Task 14 Step 5 fetches and checks every pull request ref and blocks on everything but the old revisions' home paths; Step 9 restates what option A publishes; and `release/private_check.py` reads HEAD's blobs, reports history-only paths (`patch-path`), never lets a child git write to the terminal (tests use `capfd`), and runs as `python -m`. By rulings R10-2 and R10-3, a credential in the history gets one commit-form `# revoked:` entry only after the user confirms its revocation (pinned by `test_a_revoked_entry_is_commit_form_under_its_revoked_line`); a `name:` hit in the history is either accepted by the user as one exact entry of the new `release/public-history.txt`, which the tool subtracts exactly, or sends Decision 3 back to the user; and this machine's hostname and computer name are public in the history, forbidden in the tree through a tree-only list (`HIVEWISE_TREE_LIST`).
- Round 11: 23 findings; applied 23, declined 0, rejected 0. By the controller's ruling R11-1 the history is checked as strictly as the tree: the history scan runs on a bare mirror clone with no `--config`, `--ignore-gitleaks-allow` and only the commit-form entries of a new `.gitleaksignore-history`, so no global entry or path block reaches it (verified against gitleaks v8.30.1's source and pinned by `test_the_history_scan_applies_commit_form_entries_only`), and Task 14 Step 5 repeats Task 8's triage over every fetched ref; `Hit` gains `entry`, an accepted history entry names exactly one private-list entry or shape match, and the private list is append-only under a keyed HMAC pin in `release/public-history.txt`; `check_history` runs the address, internal-host and home shapes over every patch, message, identity, tag and merge, subtracting exactly the user's own addresses and home login (a new public list) and this machine's names; and Step 5 runs `gitleaks dir` and the tool's new `check_files` over every commit and tag message, every pull request's text and every Actions log, with the ledger as the record of what the user accepts there.
- Round 12: 26 findings; applied 26, declined 0, rejected 0. By rulings M5c-R12-1 to M5c-R12-3 (the last round before the freeze): no GitHub remedy is an edit, since GitHub keeps edit histories public; a hit in a comment is removed by deleting it, and one in a body, title or submitted review by GitHub Support, public acceptance or Decision 3 revisited, and Task 14 Step 5 now also dumps every edit revision, old title, issue, commit comment and Actions run attempt; CI's history scan reads `--log-opts="HEAD"` and pull requests land by merge commit only; `check_history` reports a merged branch's line once, at its adding commit, numbers shape matches before any subtraction and subtracts a host only when it is a tree-list entry or that entry plus `.lan`; `INTERNAL_HOST` reads the whole dotted name and the hygiene test gains `host_hits`; and a new "Build-time residuals" section lists what the build settles.
