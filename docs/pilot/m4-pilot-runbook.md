# The M4 pilot runbook

M4's exit is "D18 met end to end on the golden corpus and observed in a live pilot team". The first half is met offline, in CI. This runbook is the second half: a real teammate asks in Slack and gets a cited answer harvested from someone else's real session within one day of that session. It is a human step. Follow the sections in order; each step says what you should see. Record what you measure in `docs/superpowers/followups/2026-11-21-m4c2-deferred.md`, under "The M4 exit".

Never paste a secret (the bot token, the signing secret, a link code, a session) into `kb.toml`, a chat, a ticket or this repository. No command below prints one.

## 1. Before you start

You need all of these. Check each one off.

- **A deployment Slack can reach at an `https` URL.** `[server] public_url` is that URL. Slack calls only `https`, and `kb server` refuses to start the Slack app without it. You should see `/healthz` answer `{"ok": true}` at `<public_url>/healthz` from outside the host.
- **`kb server` and exactly one `kb worker` running** (docs/reference.md, Team tier with Docker Compose; the worker is the `worker` profile there). You should see both services healthy in `docker compose -f deploy/compose/docker-compose.yml --profile worker ps`.
- **A real `classify` and `answer` model configured** in the server's `kb.toml` (`[models.classify]` and `[models.answer]`, neither `provider = "fake"`), with their keys in the deployment's `.env`. The offline run in CI scripts the classifier and uses the offline answer rule; the pilot measures the real ones.
- **At least two members, A and B, each with `kb` installed, enrolled and signed in** (docs/reference.md, Team mode on a member machine, then Remote commands on a member machine). You should see `signed in: HOST as PERSON_ID until TIME` in each one's `kb status`.
- **Member A's `[solo] scope` set to the team's scope** (for example `team:platform`), so what A harvests and accepts is written where B can read it.
- **Both members in the pilot team.** An admin has put A and B in the team with `PATCH /v1/persons/{id}` `{"teams": [...]}` (docs/reference.md, Persons, under Team server): the team whose scope the `[slack.channels]` line in section 3 maps, and the team A's `[solo] scope` names. You should see the team in each one's `GET /me` scopes.
- **Member A's harvest settings.** On A's machine a session is harvested only once it has been idle for `[harvest.sessions] settle_hours` (2 by default). Where session-browser is installed it is harvested only once its summary (facet) exists, or once `facet_grace_hours` (48 by default) has passed. For the pilot, set `facet_grace_hours` under 24 in A's `kb.toml` (or run session-browser's summariser before harvesting), and run `kb harvest` by hand rather than waiting for the daily schedule.
- **The reverse proxy rate-limits by client** on `/auth/*` (`/auth/cli/token` included), on `/slack/*` and on 401 answers. The server does not rate-limit (docs/reference.md, Running it, under Team server). Every unsigned request to `/slack/*` writes an audit row, so an unlimited flood grows the audit table.

## 2. Create the app

1. In Slack, open "Create New App", then "From a manifest". Paste `deploy/slack/manifest.json`, with every `kb.example.com` replaced by the deployment's host (three request URLs). You should see the app's summary list the bot scopes `app_mentions:read`, `channels:history`, `channels:read`, `chat:write`, `commands`, `groups:history`, `groups:read`, `im:write`, `mpim:write` and `users:read`, the slash command `/kb`, the `app_mention` event and interactivity on.
2. Install it to the workspace as an internal app (not a distributed one). You should see the app under the workspace's installed apps.
3. Copy the bot token (OAuth & Permissions, "Bot User OAuth Token", starting `xoxb-`) and the signing secret (Basic Information, "App Credentials") into the deployment's `.env`, as `HIVEWISE_SLACK_BOT_TOKEN` and `HIVEWISE_SLACK_SIGNING_SECRET`. Never put either into `kb.toml`, a chat or a ticket. You should see both lines set in `deploy/compose/.env`, which git ignores.

## 3. Turn it on

1. In the server's `kb.toml`, set:

   ```toml
   [slack]
   app = true

   [slack.channels]
   C0123456789 = "team:platform"   # the pilot channel's id, and the team's scope

   [notifier]
   transports = ["slack"]
   ```

   The pilot channel must be a **private** channel: a public channel is never answered in a thread, since the whole workspace can read its threads. Add no one to the mapped channel who cannot read its scope: Slack shows a private channel's history, threads included, to members added later.
2. Invite the app to the pilot channel: type `/invite @Hivewise` in it. A mention in a channel the app is not in never reaches the server. You should see Slack say the app joined.
3. Restart the server and the worker, so they read the new `kb.toml` and `.env`: `docker compose -f deploy/compose/docker-compose.yml --profile worker up -d --force-recreate --wait`. You should see both healthy again. If `kb server` exits, its one line names the setting or variable at fault (`[server] public_url must be https for the Slack app`, or `HIVEWISE_SLACK_SIGNING_SECRET is not set`), never a value.
4. Once `kb server` is up with `[slack] app = true` and the signing secret set, open the app's Event Subscriptions page and have Slack verify the Request URL again. Do the same on the Interactivity and Slash Commands pages if they show the URL as unverified. The control's label is Slack's; this runbook does not fix it. You should see the Request URL marked verified.

## 4. Link each member

Each member, A and B:

1. Opens `<public_url>/slack/link` in the browser they signed in with. You should see the page show their name and person id, `linked Slack account: none`, and a link code valid for 10 minutes.
2. Types `/kb link <code>` in Slack, with that code, in any channel the app can see (not in a direct message to the app: the manifest makes its Messages tab read-only, which may hide the composer there). You should see `Linked. Hivewise now answers this Slack account as person <id>.`
3. Reloads `/slack/link`. You should see `linked Slack account: <their Slack id> since <time>`.

A code works once, for ten minutes, and dies when the person's Slack link changes in any other way (an admin's PATCH of that person included). A refused code answers `That code was not accepted. Open <url>/slack/link for a new one.`: open the page again for a new one. Any text typed to the app that holds a code, wherever the code is and whatever words or characters are around or glued to it (Slack's `_italics_`, a hyphen, an earlier dead code), is a link attempt and is never asked as a question: every code in it is redeemed. A code typed in a mention (`@Hivewise link <code>`, or `@Hivewise here is my code <code>`) is used at once, but the whole channel saw it, and the reply says so. Use `/kb link` instead. Never type someone else's code: if your account is linked to another person it is not spent, and stays live for anyone who saw it for its ten minutes.

## 5. First checks

Each check is a thing the build could not verify offline. Do each, and record any that fails, with what you saw, in the deferral record.

- **The Request URL shows as verified** on the Event Subscriptions page (section 3). The build could not confirm Slack's behaviour here from the docs. If it stays unverified: check the URL is `https://<host>/slack/events`, the server is up with `[slack] app = true`, and the server's log (`docker compose -f deploy/compose/docker-compose.yml logs server` on the Compose tier) holds no `slack request refused (/slack/events)` line. Each refused request writes that one WARNING line, naming the route and no value, beside its `refused_slack_request` audit row.
- **A proposal reaches its asker as a direct message with Confirm buttons.** B asks something no one has answered yet: `/kb <question>`, then presses "Ask the team" on the reply. You should see `Asked the team: question <id> is open.` A then adds a matching item and accepts it in `kb review`. You should see a direct message from the app to B holding the proposal and the buttons `Confirm` and `Not an answer`. Pressing Confirm answers `Confirmed: question <id> is answered by <id>.` in that direct message, and pressing it again answers `That question is no longer open.` If no direct message arrives, check the app's Messages tab is on ("App Home"). If the button does nothing, check "Interactivity" shows the request URL, and look in the server's log for `slack request refused (/slack/interactions)`.
- **A private answer where the app is not.** `/kb <question>` in a channel the app is not in arrives as a direct message from the app; the server's log first holds `slack chat.postEphemeral: <word>`, Slack's reason for refusing the private reply in the channel. If no direct message arrives, the log holds `slack chat.postMessage: <word>`; `messages_tab_disabled` means the Messages tab is off.
- **`/kb` with no text shows the usage:** `Ask a question: /kb <your question>. Link your account: /kb link <code>, with the code from <url>/slack/link.`
- **Literal characters in a reply.** Add an item holding `a < b & c` (and one holding `*bold*`), then ask about it. You should see a reply, and a message whose buttons carry the item, show `<`, `&` and `*bold*` as typed: not `&lt;`, not `&amp;`, and not bold. If it shows entities, record it: `text_section` must then send unescaped text.
- **The pilot channel's flags.** `conversations.info` on the real private pilot channel must show `is_private` true and all four sharing flags, `is_shared`, `is_ext_shared`, `is_org_shared` and `is_pending_ext_shared`, each false. If any flag is missing, every reply in that channel goes private. Look where the bot token is set, never typing it, and print only the flags:

  - On the Compose tier, the token is set inside the `server` container, not in your host shell, and the image has no `curl`. Run the server's own Python there; it reads the token from the container's environment and prints only `ok`, Slack's error word and the five flags:

    ```sh
    docker compose -f deploy/compose/docker-compose.yml exec -T server python -c 'import json, os, sys, urllib.request; r = urllib.request.Request("https://slack.com/api/conversations.info?channel=" + sys.argv[1], headers={"Authorization": "Bearer " + os.environ["HIVEWISE_SLACK_BOT_TOKEN"]}); a = json.load(urllib.request.urlopen(r, timeout=10)); c = a.get("channel") or {}; print(json.dumps({"ok": a.get("ok"), "error": a.get("error"), **{k: c.get(k) for k in ("is_private", "is_shared", "is_ext_shared", "is_org_shared", "is_pending_ext_shared")}}))' <channel id>
    ```

  - On any other deployment, in the server's own environment, where `HIVEWISE_SLACK_BOT_TOKEN` is set: `printf` is a shell builtin, so the token is on no command line, and `curl` reads the header from stdin. The answer holds no token:

    ```sh
    printf 'Authorization: Bearer %s\n' "$HIVEWISE_SLACK_BOT_TOKEN" | curl -s -H @- "https://slack.com/api/conversations.info?channel=<channel id>"
    ```

  Never run `env`, `printenv` or `docker compose config` to check the token is set: they print it. Record the five fields you saw.
- **A mention in the mapped channel reaches the thread only while `conversations.info` shows the channel private and unshared.** `@Hivewise <question>` in the pilot channel should be answered in the thread under the mention. A Slack Connect channel (shared with another organisation) is answered privately.
- **A mention in a mapped public channel is answered privately.** Map a public test channel for a moment, mention the app there, and you should see an answer only you can see. Remove the line afterwards.
- **`/kb a < b & c` is asked as typed.** If the question arrives holding `&amp;` or `&lt;` (the answer or an "Ask the team" question shows them), record it.
- **A mention inside a thread is answered in that thread.** Reply in a thread with `@Hivewise <question>`. You should see the answer in the same thread. If it gets no answer at all, record it: a threaded mention whose `thread_ts` is present but null is dropped, failing closed.
- **Every member linked.** A mention in the mapped channel is answered in the thread only when every member of the channel is linked to a person who can read the scope. Invite a member who is not linked, and you should see the next answer arrive privately. Remove them again.
- **A kept reply is deleted when its item is forgotten.** Ask about a test item in the mapped channel so it is answered in the thread, then `kb forget` that item. Within one worker tick (`[worker] tick_seconds`) the thread reply disappears, or `kb erasure ITEM_ID` lists it `undeletable`. The build could not verify that Slack lets the bot delete its own kept replies (fails closed: a reply it cannot delete is listed, never lost); record which you saw in the M5a record.
- **`kb status` on the server** shows no paused source and no outbox error. On the Compose tier: `docker compose -f deploy/compose/docker-compose.yml exec server kb status --dir /config`. On any other deployment, run `kb status --dir <the server's directory>` in the server's own environment, where `[store] dsn_env` and the model keys are set. Read the ignored counts too: a Slack day skipped whole shows only there and in one warning line.

## 6. The D18 run

1. A works a session (Claude Code, Codex, Copilot CLI or OpenCode) in which a fact is stated, and ends it. `[harvest.sessions] clis` defaults to `["claude", "codex"]`: for Copilot CLI or OpenCode, add it to `clis` in A's `kb.toml` first. Write down when it ended.
2. At least `settle_hours` later, A runs `kb harvest --source sessions`. You should see its `sessions:` line show `0 waiting`, or `kb status` show `waiting 0` for sessions. If the session still waits, check `settle_hours` and `facet_grace_hours` (section 1).
3. A accepts the candidate holding the fact in `kb review` (`kb review list`, then `kb review accept TARGET`). You should see it queued and pushed.
4. Within 24 hours of the session's end, B asks about the fact in Slack: `/kb <question>`, or `@Hivewise <question>` in the pilot channel. Write down when B asked. You should see an answer citing the item: its claim, `(session, <date>, <item id>)`.

## 7. Record it

1. Run `kb pilot` with `--since` the pilot's start, an ISO time with its offset. Always pass `--since`: without it the whole audit table is read.
   - On the Compose tier: `docker compose -f deploy/compose/docker-compose.yml exec server kb pilot --since <the pilot's start, ISO with offset> --dir /config`.
   - On any other deployment: `kb pilot --since <the pilot's start, ISO with offset> --dir <the server's directory>`, in the server's own environment, where `[store] dsn_env` and the model keys are set.

   You should see one JSON line: `{"suite": "pilot-d18", "since": ..., "slack_answers": N, "from_someone_elses_session": N, "within_one_day": N, "best_hours": ..., "first_within_one_day_at": ..., "observed": true}`.
2. Paste the line into `docs/superpowers/followups/2026-11-21-m4c2-deferred.md` under "The M4 exit", with the date.
3. Beside it, record when member A's session ended (the last timestamp of its transcript) and when B asked. Where session-browser summarised the session, `kb pilot` counts the day from the summary's time, so `"observed": true` meets D18 only when those two times are within 24 hours.

`"observed": true` is the second half of M4's exit. `false` is recorded as it is, with the counts.

## 8. If something goes wrong

- **A missing reply.** The server's log holds `slack job failed: <Type>` or `slack <method>: <word>`.
- **`not_in_channel`:** invite the app to the channel (`/invite @Hivewise`).
- **No reply and no log line after a mention:** the events Request URL is not verified (section 3), or the app is not in the channel; invite it.
- **`slack request refused (<route>)` lines in the server's log** (each a 401, audited `refused_slack_request`): the signing secret is wrong, or the server's clock is more than five minutes off. Copy the signing secret from the app's Basic Information page into `.env` again and restart (section 3), and check the host's clock is kept by NTP.
- **Slow acknowledgements.** The Slack app's background jobs run on the server's event loop, so a slow model call or a Slack rate-limit wait delays every other Slack acknowledgement. Slack retries an event it did not get an answer to within 3 seconds; the server drops a repeat by its event id, so a retried mention is answered once. A slash command not acknowledged in 3 seconds shows `operation_timeout` to its typist; ask again.
- **`kb pilot` shows `from_someone_elses_session` 1 or more but `within_one_day` 0:** the item was harvested or accepted more than a day after its session. Check `settle_hours`, `facet_grace_hours` and when `kb harvest` ran, and run section 6 again.
- **To stop everything:** set `[slack] app = false` and restart the server and the worker. The routes answer 404 and the notifier sends no buttons.

## 9. What leaves the deployment during the pilot

Questions typed in Slack and the item claims in the answers go to `slack.com`. Nothing else changes (docs/reference.md, Where a team source's text goes).
