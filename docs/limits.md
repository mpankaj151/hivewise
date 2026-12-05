# Limits

What Hivewise `1.0.0rc1` does not do, and, where there is one, what to do about it. The [reference](reference.md) has the detail behind each.

## Kubernetes

- The chart runs one server pod and, when `worker.enabled` is set (it is off by default), one worker pod, and does not scale: no value runs a second server or a second worker.
- A config change restarts every pod the chart runs (the server's, and the worker's when it is enabled), and an upgrade restarts each pod whose template it changes: a short outage each time.
- One server at a time is guaranteed across `helm upgrade` only. When a node is drained, or the pod is evicted through the API or deleted, the replacement starts at once, and two servers overlap for up to the delete's grace period: 30 seconds, unless the delete or drain passes `--grace-period`. When a node is unreachable, cut off or has its kubelet stopped, but its containers still run, its old server keeps running beside the replacement until the node rejoins.
- A mention answered during an overlap may be answered twice. The worker's advisory lock covers its own overlap.
- A hung server restarts after 10 minutes. A Slack job or `/v1/answer` call that blocks the server for longer than that restarts it, and a mention it was answering may then be answered twice.
- The worker has no probe. A worker whose tick hangs is not restarted: its log stops, and `kb status` shows the queues growing.
- No image is published. Build `deploy/compose/Dockerfile` and push it to your own registry.
- The chart has never run on a cluster in this project's tests: it is rendered, linted and schema-checked only.
- A NetworkPolicy has no effect without a network plugin that enforces it.
- `[fallback] dir` and meetings folders must be absolute paths on mounted volumes (`worker.extraVolumes`). The root file system is read-only, and `kb.toml` is mounted read-only at `/config`.

## Postgres

- PostgreSQL 16 or later with pgvector; tested on 17. An older server is refused with `postgres: the server is older than PostgreSQL 16`.
- pgvector is not a trusted extension. Unless the DSN's user is a superuser, a superuser (or a managed provider's admin role) runs `CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;` once in that database before the first open.
- `kb server`, `kb worker` and `kb pilot` run only on Postgres.
- One worker per store.
- The server and the worker both need a direct or session-mode connection, never a transaction-mode pooler. The store's role and search path are set once per session (`set_role`, `connection.py`). Behind a transaction-mode pooler, later transactions run as the DSN's login, which drops the second enforcement of the scope filter, and with a superuser login row security is bypassed with nothing to refuse it.
- Use a non-superuser login for the DSN wherever you run your own Postgres. The reference's [Postgres](reference.md#postgres) section says what that login needs.
- The Compose tier's bundled Postgres logs in as the image's superuser. That is safe only because that connection is direct and the store switches to its app role once per session.
- Never put a transaction-mode pooler in front of either the server or the worker.

## Slack

- Add no one to a mapped channel who cannot read its scope: a later joiner reads its old thread answers.
- Run one server process. With two (on Kubernetes, the overlap when a pod is drained, evicted or deleted, up to the delete's grace period, or while its node is unreachable or its kubelet stopped, until it rejoins), or after a restart inside Slack's retry window, a mention can be answered twice.
- Rate-limit `/slack/*` at the proxy: every unsigned request writes an audit row.
- A model call or a Slack wait delays every other request.
- Never paste a link code into a channel.
- Whether Slack lets the app delete each kept reply has not been checked in a live workspace. A reply it cannot delete is listed in the erasure report.

## The git store's remote

- A directory, never a URL. There is no hosted remote.
- One user. The remote is one person's store, cloned to their machines, never a way to share a store between people: that is `kb server` on Postgres.
- A share between machines must honour `flock` between every machine that uses it. This is untested between machines.
- Two clones that change the same record, one of them while it cannot reach the remote, conflict, and the clone that pushes second becomes read-only until it reclones (`git remote: diverged (conflict); run kb store reclone`). Its way out keeps its work: `kb export --out ARCHIVE`, then, only when that export has succeeded or the clone cannot export, `kb store reclone --discard-unpushed`, then `kb import ARCHIVE` (see [A remote](reference.md#a-remote) in the reference).
- A clone of 10,000 items takes about 88 s.
- Harvest a source on one clone only. Two clones that harvest one source move one cursor, and the second may harvest a document again.
- A read is as fresh as the last sync. Schedule `kb store sync` beside a long-running `kb serve` that only reads.
- A push cut short after the remote took it, on a clone whose remote was then rewritten by a removing batch on another clone before it reopened, reads `git remote: diverged (stale); run kb store reclone`. Only when the clone wrote nothing after that push is `kb store reclone --discard-unpushed` its way out, which loses nothing, since that push is already at the remote. When the push cut short was the clone's own removing batch and it then wrote while it could not reach the remote, it reads `diverged (stale)` when it reaches the remote again: take the way out above, export first.
- A clone of a store that already holds people never creates a person on its own. Until `kb store join` runs, or `[solo]` is copied from the machine that seeded the store, most commands refuse with `[solo] person_id is not a person of this shared git store; copy [solo] from the machine that seeded it, or run kb store join`. [A remote](reference.md#a-remote) in the reference lists the six that run there and the commands that never reach the check.

## Erasure

- Copies already taken elsewhere, model providers' logs and session-browser's facets are out of reach, as the erasure report lists.
- Every machine that writes tombstones needs a correct clock, kept by NTP or the like: an operator CLI whose clock runs more than 5 minutes behind the server's can write a tombstone that members never sync.
- An archive taken before an erasure brings nothing back on import, on every adapter. A restore of such an archive brings the erased data back: delete every older archive after an erasure.
- A person whose id is empty or longer than 64 characters, holds a control or format character (a line break, a tab, a zero-width character) or any white space other than single spaces between other characters, or is a reserved id cannot be created.
- A person with such an id stored by an older build can be erased but not updated, and an archive taken after the erasure cannot be restored.
- A `[solo] person_id` of that kind fails every command that writes its person, with `put_person refuses an id the erased set cannot hold`.

## Models

- With a remote extraction model, redacted text reaches that provider. `kb status` lists every such path.
- An embedding request carries at most 100 texts, so a restore or a rebuilt index sends one request for each 100.
