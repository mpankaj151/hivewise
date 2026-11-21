# Hivewise M4c-2 Slack App and Pilot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A teammate asks in Slack and gets a cited answer as the person their Slack account is linked to: by mention or slash command, privately unless the channel maps to a scope every member can read; a member links their own Slack account with a code; a proposal is confirmed by its button; and D18 is met end to end offline through the fake workspace, with a manifest, a runbook and a measure for the live pilot.

**Architecture:** Three layers over what M4c-1 built.
- **Core (`hivewise_core`).** `request_signature` (Slack's `v0` HMAC), `SlackClient.strings` (a paged list of ids), `[slack]` gaining the app's settings, and the fake workspace gaining members, ephemeral messages and builders of signed requests. The notifier gains a `ruled` message, so a ruling reaches a dispute's members when its thread no longer can.
- **The Slack app (`hivewise_server.slack`, `hivewise_server.routes.slack`).** Three routes, each verified by signature and timestamp over the raw body before anything is parsed, acknowledged at once, and acted on in a background task that awaits nothing. Every request acts through `person_caller`, a `Caller` for the person the Slack id is linked to, and the same `handlers.answer`, `handlers.ask` and `notifier.apply_action` the HTTP routes and MCP tools use.
- **The pilot (`hivewise_server.pilot`, `deploy/slack`, `docs/pilot`).** Each cited Slack answer writes ids-only audit rows; `kb pilot` reads them and prints whether D18 was observed.

**Tech Stack:** Python 3.12 (uv-managed), the uv workspace, pydantic 2, httpx 0.28.1, httpx2, typer, `mcp>=2.3,<3`, starlette 1.10.0, uvicorn, PyJWT, psycopg 3 + pgvector, pytest, ruff, mypy, all as M4c-1 leaves them. **No new dependency of any kind, and `uv.lock` does not change.** No Slack SDK (M4c-1's ruling). What this plan names was verified 2026-11-21:
- verified 2026-11-21, `docs.slack.dev/authentication/verifying-requests-from-slack`: the headers are `X-Slack-Signature` and `X-Slack-Request-Timestamp`; the basestring is `'v0:' + timestamp + ':' + request_body`, over "the raw request body, without headers, before it has been deserialized from JSON or other forms"; the signature is `v0=` and the hex HMAC-SHA256 of the basestring under the signing secret; a request whose timestamp is more than five minutes from local time is ignored as a possible replay; signatures are compared with an HMAC compare function, never `==`. Events API requests and slash commands are signed this way.
- verified 2026-11-21, by computation in a scratch directory: the page's own example (secret `8f742231b10e8888abcd99yyyzzz85a5`, timestamp `1531420618`, its form body) gives `v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503`, the signature the page shows. Task 2 pins it.
- verified 2026-11-21, `docs.slack.dev/reference/interaction-payloads/block_actions-payload`: the payload's `token` is deprecated: "Validate requests with your app's signing secret instead". So interactions are verified as the other two are.
- verified 2026-11-21, `docs.slack.dev/reference/events/url_verification`: the body is `{"token", "challenge", "type": "url_verification"}`; the answer is HTTP 200 with the challenge as `text/plain`, as `challenge=<value>` form-encoded, or as JSON `{"challenge": "<value>"}`; the request's authenticity is verified before answering.
- verified 2026-11-21, `docs.slack.dev/apis/events-api/`: the envelope holds `type` (`event_callback`), `team_id`, `api_app_id`, `event`, `event_id` ("globally unique across all workspaces") and `event_time`; the app answers 2xx within three seconds; a failed delivery is retried up to 3 times (at once, after 1 minute, after 5 minutes) with `x-slack-retry-num` (1 to 3) and `x-slack-retry-reason` (`http_timeout`, `too_many_redirects`, `connection_failed`, `ssl_error`, `http_error`, `unknown_error`); the page gives no rule for duplicates beyond `event_id` being unique.
- verified 2026-11-21, `docs.slack.dev/reference/events/app_mention`: scope `app_mentions:read`; the event holds `type`, `user`, `text`, `ts`, `channel` and `event_ts`; "If your app is mentioned but not part of a conversation (and not invited to join), you won't receive an event"; a direct message never dispatches it.
- verified 2026-11-21, `docs.slack.dev/interactivity/implementing-slash-commands`: the request is `application/x-www-form-urlencoded` with `team_id`, `channel_id`, `user_id`, `command`, `text`, `response_url`, `trigger_id` and `api_app_id` among its fields; it must be acknowledged within 3000 milliseconds or the user sees `operation_timeout`; a JSON answer's `response_type` defaults to `ephemeral`; with "escape channels, users, and links" off (`should_escape: false`) "the payload repeats the plain text"; a developer's slash command "cannot … be invoked in message threads". The scope is `commands`.
- verified 2026-11-21, `docs.slack.dev/interactivity/handling-user-interaction`: an interaction is an HTTP POST, `application/x-www-form-urlencoded`, whose `payload` field is JSON; it must be answered HTTP 200 within 3 seconds; a `response_url` takes "up to 5 times within 30 minutes".
- verified 2026-11-21, `block_actions-payload` (as above): `type`, `user` (`id`, `team_id`), `team`, `container` (`type`, `message_ts`, `channel_id`, `is_ephemeral`), `channel`, `message`, `response_url`, and `actions[]` with `action_id`, `block_id`, `value` and `type`.
- verified 2026-11-21, `docs.slack.dev/reference/methods/chat.postEphemeral`: bot scope `chat:write`; `channel` and `user` required; `text`, `blocks`, `thread_ts`, `parse` (and no `mrkdwn`, `unfurl_links` or `unfurl_media`); the answer holds `message_ts`; delivery is not guaranteed, and the user must be in the channel (`user_not_in_channel`); errors include `channel_not_found`, `not_in_channel`, `is_archived`, `no_permission`, `messages_tab_disabled`, `ratelimited`; tier 4.
- verified 2026-11-21, `docs.slack.dev/reference/methods/conversations.members`: bot scopes `channels:read` (public) and `groups:read` (private); `channel`, `cursor`, `limit` (default 100, under 1000); the answer holds `members`, a list of user ids, and `response_metadata.next_cursor`; errors `channel_not_found`, `invalid_cursor`, `invalid_limit`, `fetch_members_failed`, `ratelimited`; tier 4.
- verified 2026-11-21, `docs.slack.dev/reference/methods/conversations.info` and `reference/objects/conversation-object`: bot scopes `channels:read` and `groups:read` (among others); argument `channel`; the answer's `channel` is a conversation object, whose `is_shared` ("shared between multiple workspaces"), `is_ext_shared` ("a Shared Channel with a remote organization"), `is_org_shared` and `is_pending_ext_shared` are shown in the method's example; neither page says they are always present. The object's `is_private` "Means the conversation is privileged between two or more members", and the page says "Use `is_private` to determine whether a channel is private or public" (re-checked 2026-11-21).
- verified 2026-11-21, `docs.slack.dev/messaging/sending-and-scheduling-messages`: a thread reply passes the parent's `ts` as `thread_ts`, and "Make sure the message you want to reply to isn't a reply itself".
- verified 2026-11-21, Block Kit's text object and section block pages: a text object's `type` is `plain_text` or `mrkdwn`, 1 to 3,000 characters; `emoji` applies to `plain_text` only and `verbatim` to `mrkdwn` only; with `verbatim` Slack "still processes markdown". A section's `text` is a text object.
- verified 2026-11-21, `docs.slack.dev/reference/app-manifest`: YAML or JSON; `display_information.name` (35 characters), `features.bot_user.display_name`, `features.slash_commands[]` (`command`, `description`, `usage_hint`, `url`, `should_escape`), `oauth_config.scopes.bot`, `settings.event_subscriptions` (`request_url`, `bot_events`), `settings.interactivity` (`is_enabled`, `request_url`), `settings.org_deploy_enabled`, `settings.socket_mode_enabled`, `settings.token_rotation_enabled`; every URL is `https`. `features.app_home` (`home_tab_enabled`, `messages_tab_enabled`, `messages_tab_read_only_enabled`) is optional, with no default stated.
- verified 2026-11-21, `docs.slack.dev/reference/methods/chat.postMessage`: the error `messages_tab_disabled`, "Messages tab for the app is disabled." So the manifest enables the Messages tab, read-only (Task 13).
- verified 2026-11-21 (Python 3.12, starlette 1.10.0, httpx 0.28.1, the `mcp` app, in a scratch directory, no network): a route registered with `MCPServer.custom_route` reads the raw body with `await request.body()`; a `Response(background=BackgroundTask(f))` runs `f` after the response and before `TestClient.post` returns; `TestClient(app, base_url="https://testserver")` gives the app `request.url.scheme == "https"`.
- From the tree at fa4f360, read from the code: every signature in the Interfaces blocks below.

**Could not be verified, each decided fail closed** (the runbook's first checks, Task 14):
- whether a `plain_text` text object shows `&lt;` as `<`. Text is still escaped (Tasks 3, 5 and 7). Cost if it does not: every reply and button message shows `&lt;` for `<`.
- whether a slash command's `text` arrives with `&`, `<` and `>` as entities when `should_escape` is false. It is read as typed. Cost if it does: a question holding `&` is asked holding `&amp;`.
- whether `conversations.members` lists bots, guests and Slack Connect members. Every listed id but the app's own must be linked, and a channel `conversations.info` does not show as private and unshared (`is_private` present and true, all four sharing flags present and false) is never answered in a thread (Task 8). Cost: a channel with any of them, or one whose flags Slack leaves out, never gets a thread reply.
- whether an `app_mention` inside a thread carries `thread_ts` (the page's example has none). It is used when present. Cost if absent: the reply is threaded under the mention itself.
- how long a slash command's `response_url` lives. It is never used.
- whether the app's direct messages (a button's reply, the private fallback, the notifier's proposals and `ruled` messages) and the interactivity request URL work in a live workspace. The manifest enables the Messages tab (Task 13). Cost if they do not: no button acts and no proposal reaches its asker.

**Spec:** `docs/superpowers/specs/2026-10-10-hivewise-design.md`. The sections this plan argues from:
- "Decisions": D18 ("A teammate's question in Slack gets a cited answer harvested from someone else's session within one day of that session"), D25, D27 and D28.
- "Identity and scopes > People" (a linked Slack user id) and "Principals".
- "Serving > Slack app (M4)", every sentence: the linked person; the refusal of an unlinked user; ephemeral unless config maps the channel to a scope; the check "at every reply that each current channel member is linked to a person who can read that scope"; the thread reply from "a separate `kb_answer` call whose scope is the mapped scope"; "The scope-leak suite covers the thread path"; "On unknown, an 'Ask the team' button calls `kb_ask`".
- "Open questions > Confirmation" ("The asker confirms through a notifier button or `kb questions`").
- "Architecture > Notifier" ("carries confirm buttons"; "A dispute thread is a group direct message among the topic owner and the disputed items' linked authors").
- "Privacy pipeline" (text entering through tools passes steps 3 and 4), "Error handling" ("Fail closed on privacy, fail soft on availability"), "Security", "Evaluation and testing > End to end", and "Milestones > M4" ("Exit: D18 met end to end on the golden corpus and observed in a live pilot team").

The plan builds on `docs/superpowers/plans/2026-11-20-hivewise-m4c-slack-meetings.md` (M4c-1), whose "Scope split" fixes what M4c-2 builds and whose "Decided here for M4c-2" this plan keeps. **M4a, M4b and M4c-1 are merged** (PRs #8, #9 and #10; main is fa4f360). Every name below from them was read from that committed code. A deviation found during the build is a fix to this plan, made by the controller.

## The M4 exit

M4's exit is "D18 met end to end on the golden corpus and observed in a live pilot team". This plan meets the first half and equips the second.

| Part of the exit | Where it is shown | Offline or pilot |
| --- | --- | --- |
| A question asked before its answer exists is proposed and confirmed within a day of the answering session | `--suite corpus`, `d18_within_one_day` (M4a, unchanged) | Offline, CI |
| A corpus session harvested on a member machine, pushed, proposed, announced through `SlackTransport`, confirmed by its button, and cited in a Slack answer within a day of the session | `server/tests/test_e2e_d18.py` (Task 12), on memory and Postgres | Offline, CI |
| A Slack reply shows only what its audience can read | `server/tests/test_server_leaks_slack.py` (Task 10) | Offline, CI |
| Every Slack request is verified before it is acted on | `server/tests/test_slack_requests.py` (Task 5) | Offline, CI |
| Slack reaches the server, the manifest's scopes suffice, and the messages render as intended | The runbook's checks (Task 14) | **Pilot only** |
| A real classify model proposes the match and a real answer model writes a grounded, cited answer | `kb pilot`'s line; the offline run scripts the classifier and uses the offline answer rule | **Pilot only** |
| A real teammate's question in Slack is answered from someone else's real session within a day | `kb pilot` prints `"observed": true` (Task 11), recorded in the M4c-2 deferral record | **Pilot only** |

The live pilot is a human step for the user. No task claims it.

## Global Constraints

### Inherited

Everything in the M1 to M4c-1 plans' Global Constraints still binds, and so does every ruling in the deferral records under `docs/superpowers/followups/`, in the M4 standing rulings and in the M4c-1 loop rulings. None is reopened here. That includes: secrets never in logs, exceptions, output, responses, audit rows or test assertions, with every leak check a bare boolean computed before any equality over the same text; synthetic fixtures; credentials only from the env var the config names; error messages naming types, status codes or fixed words only; the scope filter inside every retrieval query, with RLS second; approval always human, and `HIVEWISE_TEST=1` enabling nothing new; no network and no socket in any test, and no real `~` path; `NotAuthorised` answering exactly as `NotFound`; the one acting block per request, which no `await` interrupts; the U+0000 refusal on every route that takes caller text; server text printed through `one_line_safe`; a message row holding ids only; every mutating store call audit-logged; batches that do not nest, and a refusal audit that precedes a raise written outside any batch; no completion-role call, connector call or transport call inside a batch.

The constraints restated below are the ones this plan's tasks touch, or new ones.

### Slack requests

- **Verified before anything else.** Each of `/slack/events`, `/slack/commands` and `/slack/interactions` reads the raw body, then checks `X-Slack-Request-Timestamp` (1 to 12 ASCII digits, within 300 seconds of the server's clock either way) and `X-Slack-Signature` against `request_signature` with `hmac.compare_digest`. Until that passes nothing is parsed, no store row is read but the audit of the refusal, and no call is made. A refusal is 401 `{"error": "unauthenticated"}`, audited `refused_slack_request` as `anonymous`.
- **The signing secret** is read only from the variable `[slack] signing_secret_env` names, kept as bytes on `SlackApp` with `repr=False`, and never logged, audited, sent or compared with `==`. Every command that prints environment or rendered config is prefixed with `env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SMTP_PASSWORD -u ANTHROPIC_API_KEY`.
- **A link code is a secret.** It is shown only on the signed-in page that issued it. It is never logged, audited, echoed in an answer to Slack, passed to a model or put in a test assertion's message. A mention whose first word is `link` is never asked; a code in it is spent at once for the mentioner, as `/kb link` spends one (Task 8).
- **A `response_url` is never used, stored or logged.** It is a capability on another host, and every reply goes through `SlackClient.call` to the constant API host (M4c-1's "Raw HTTP").
- **A Slack request acts as the linked person or not at all.** The acting person is `person_for_slack_user(store.list_persons(), <the signed payload's user id>)`. No name, no claimed id and no other field chooses the person. An unlinked user gets `NOT_LINKED` and nothing else: no `kb_answer`, no `kb_ask`, no action, no item text.
- **A Slack caller is never an admin.** `person_caller` sets `admin=False` whatever the person is.
- **Text from Slack is caller text.** A question passes `one_line_safe`, the 500-character cap and the U+0000 refusal, then reaches `handlers.answer` or `handlers.ask`, which redact and screen it exactly as for any caller.
- **Text sent to Slack is literal.** Everything passes `slack_escape`, the HTTP answers to `/slack/commands` included (`ephemeral`), and every app reply and HTTP answer (Tasks 5 to 9) and every notifier message with buttons carries its text as a `plain_text` section block (Task 3's `text_section`), with the escaped `text` as its fallback; a notifier message without buttons is sent as M4c-1 sends it, as text alone; messages are sent with `mrkdwn=false` and `parse=none`, never unfurled. `chat.postEphemeral` takes no `mrkdwn` and no unfurl argument (verified 2026-11-21), so the block is what keeps an ephemeral reply literal. A fixed reply quotes no user text.
- **The channel rule is checked at every reply** (spec Serving). Nothing about a channel's members is cached. Any doubt (an unmapped channel, a public channel or one whose privacy Slack does not show, a channel shared with another workspace or organisation or whose sharing Slack does not show, a member not linked, a member who cannot read the scope, a list that cannot be read or is too long) makes the reply private.
- **A thread reply comes from its own `kb_answer` call** with `scope` the mapped scope and a reader of that scope alone, never from an answer computed for the asker.
- **Every pattern over Slack input is a pinned module constant,** linear, with no nested quantifier (M4c-1 ruling R7-1). A pattern that validates a whole value is used with `re.fullmatch` (a pydantic `pattern` lets a trailing newline through); `BOT_MENTION` is used with `.sub` (Task 8), and its hostile-input test is the one `test_the_mention_is_stripped_and_other_mentions_masked` names.
- **One workspace.** A signed request whose team id is not `SlackClient.identity().team_id` is acknowledged and ignored.

### Decided where the spec is silent

Each line is a decision, why, and its cost if wrong.

- **A private reply is `chat.postEphemeral`, and a direct message when that fails or the conversation is already a direct message.** Slack says ephemeral delivery "isn't guaranteed" and refuses it where the app or user is not in the channel; a direct message from the app is seen by that user alone, which is what the spec's "visible only to that user" asks. Cost: after an ephemeral that failed late, a reply can arrive twice, once in each place.
- **A slash command is always answered privately.** It has no message to thread under and cannot run in a thread. Cost: an answer is shared in a channel only through a mention.
- **`/kb link <code>` and the usage text are answered in the HTTP response; a question is acknowledged with `LOOKING` and answered afterwards.** Linking is one store batch; an answer calls a model. Cost: none.
- **The first word of the cleaned text (`one_line_safe`) `link` or `help`, compared casefolded (`words[0].casefold() in ("link", "help")`), is a command, never a question.** Cost: a question that starts with either word must be rephrased.
- **A Slack question is at most 500 characters** (`QUESTION_MAX`, the cap `kb_ask` already has), so the same text fits the "Ask the team" button. Cost: a longer question is refused in Slack and asked through an agent or the CLI.
- **"Ask the team" carries the question in the button's value** (`ask_value`), read back from Slack's signed payload and screened again by `kb_ask`. No server-side state. Cost: the presser, whoever it is, asks as themselves; a forged value gains nothing, since `handlers.ask` checks the scope and screens the text.
- **A question opened from Slack records `where` as `<workspace url> channel <channel id>`** (for example `https://acme-test.slack.com/ channel C0PLATFORM`), not as an `archives/` link: `kb_ask` stores `where` through `redact_line`, whose `high-entropy` rule masks a URL path holding a channel id (`com/archives/C0PLATFORM` is one run of more than 20 token characters). It opens in the channel's mapped scope when the reply was a scoped one, else in the presser's one team. Cost: a member of several teams in an unmapped channel is sent to `kb ask --scope`.
- **Unknown and unavailable answers are always private.** They carry nothing to share, and the button acts for one person. Cost: a channel does not see that a question went unanswered.
- **In a mapped channel that passes the check, only the scoped answer is given.** No second, wider answer is sent privately. Cost: an asker whose own person scope holds the answer learns it with `/kb`.
- **A public channel is never answered in a thread** (controller ruling R5-1). Any full member of the workspace can open a public channel, read its threads and find its messages through search without joining it, so `conversations.members` is not the reply's audience, and the spec answers in the thread only when everyone who can read the reply can read the scope. `thread_scope` requires `conversations.info` to show `is_private` exactly `True` beside the four sharing flags each exactly `False`. Cost: only a private channel is answered in a thread; a mention in a mapped public channel is answered privately.
- **A citation is shown as its claim, its first source's type and date, and its id; never a source link.** A link can be a local path. Cost: the reader opens the item with `kb search` to follow it.
- **A citation flagged `injection_suspect` or `key_compromised` is shown by id only,** as the notifier shows one (`UNSENDABLE_FLAGS`), and an answer citing one is replaced by `FLAGGED_ANSWER`, since the answer model may quote it. Cost: a reviewed, approved flagged item is not quoted in Slack.
- **Each cited answer is audited `slack_answer`, and each disputed reply `slack_disputed`,** one row per citation (item id, the asker as actor, and as `related_id` the `<channel>:<ts>` of a reply Slack keeps: a thread reply, or a direct message used as the private fallback; None for an ephemeral reply, which Slack keeps for no one else), after the reply was posted. `kb pilot` measures only `slack_answer`: a disputed reply cites conflicting claims, not an answer. Cost: up to five audit rows per answer.
- **Duplicate events are dropped by `event_id`, held in memory** (the last 2,048). The retry headers are not read. Cost: after a restart inside Slack's retry window, or with two server processes, a mention can be answered twice; a second answer leaks nothing.
- **Deleting or listing the app's kept replies when a cited item is withdrawn or forgotten is M5's** (controller ruling R2-2), with the erasure reports the spec's Erasure table names; it reads the `slack_answer` and `slack_disputed` rows' `related_id`. Cost: a withdrawn item's claim stays in a Slack thread until M5.
- **The app answers no bot.** An event with a `bot_id` or a `subtype`, or from the app's own user, is ignored. Cost: a workflow or another app cannot ask.
- **A link code is one sealed value, valid ten minutes, dead once the person's Slack link changes.** It seals the person, their stored Slack id and link time, and its issue time `iat`; redeeming it requires the id and link time to be unchanged and no `LINK_CHANGES` audit row on the person at or after `iat` (controller ruling R5-2), and every redemption writes `link_slack` and stores a new link time, so each code is used once, even after an unlink returns the person to the state the code sealed. No table and no stored code. Cost: a code is long (a copy and paste, as M4c-1 accepted); any PATCH of the person within the ten minutes (an `update_person` row names no field) spends an outstanding code, and the person opens `/slack/link` again; a code stolen and typed first by another Slack user links that user, which the person sees on `/slack/link` and an admin undoes.
- **A code typed in a mention is redeemed at once for the mentioner** (controller ruling R2-1). Slack's signature proves who typed it, as for `/kb link`; the private reply adds `CODE_SEEN`. Cost: a channel member who reads the code before the event arrives can still race the typist.
- **A code typed in a mention stays redeemable for the rest of its ten minutes only when the mentioner's Slack id is already linked to another person** (`taken`; controller ruling R2-3). The reply is LINKED_ELSEWHERE plus `CODE_SEEN`, and nothing is spent. A link code is stateless (sealed with the person's `sid` and `at`), so killing it would need a store field M4c-2 does not add, and moving the person's `slack_linked_at` would make a claimed id read as linked through `slack_address`. Cost: in that case, a channel reader can link their own Slack account to the code's person within the ten minutes. That person has already shared their code with an account linked to someone else, and the typist is told the code was seen.
- **A member's code replaces their own earlier link; it never takes an id another person holds linked.** `link_slack`'s rule, unchanged. Cost: an admin must unlink the other person first.
- **The buttons are on exactly when `[slack] app` is true** (`build_transport`). Cost: a team that turns the app off after sending buttons leaves buttons that answer 404.
- **A pressed button is not removed.** A second press answers that the question is not open. Cost: stale buttons stay visible.
- **With `[slack] app`, `[server] public_url` must be `https`.** Slack only calls `https`, and the link page shows a secret. Cost: none for a real deployment.
- **Only `kb server` opens the Slack app** (`main.run`); `ServerContext.open` leaves it unset. `kb worker` opens the same context, verifies nothing, and must hold neither the signing secret nor a second client. Cost: none.
- **The signing secret must only be set and not blank.** Slack fixes its form. Cost: a mistyped secret shows as 401s, which the runbook covers.
- **The offline D18 run moves the staged corpus session's timestamps to two hours before the run** (Task 12). The server runs on the wall clock, since a push signs the real time, and a session is captured when it ended. Cost: the session's words are the corpus's; its times are not.
- **A ruling that cannot be posted into its dispute's thread is sent to each participant alone** (Task 4, final review M-6). The thread's conversation holds a Slack account that is no longer proven, so it is not posted to; the old thread is left as it is. Cost: participants get the ruling as separate messages, and the member with no address gets none (it stays in `kb disputes`).
- **The CLI sends its session only over `https`, or to a loopback host** (`localhost`, `127.0.0.0/8`, `::1`). `kb login` and every remote command refuse otherwise. A signed push and `kb enrol` send no session and are unchanged. Cost: a team serving plain `http` on a private network must add TLS before members sign in.
- **The offline D18 run is a test, not an eval line.** It needs the server app, the member CLI and the fake workspace, which the test harness holds; `hivewise_evals` does not depend on the server. Cost: the evidence is a test name in the gate, not a JSON line.
- **The pilot measure counts an answer only when its cited item's first source is a session and its author names a person (`author.person_id`) other than the asker,** as M4a's corpus measure does. Cost: an answer resting on a merged session source, or on an item whose author names no person, is not counted.

### Decided carries

| Carry | Decision |
| --- | --- |
| M4c-2's scope (M4c-1 record; M4b record line 96) | **Done here,** Tasks 1 to 14. |
| The button-mode section text is `mrkdwn` with `verbatim` (M4c-1 Task 8 Minor 2) | **Done here** (Task 3), before Task 9 turns buttons on: a `plain_text` section. |
| A dispute thread whose member lost their link never gets its ruling (M4c-1 final review M-6) | **Done here** (Task 4). A member's own relink (Task 6) makes it likelier. |
| The failure written after a message's last retry has no test pinning its word (M4c-1 fix wave) | **Done here** (Task 4, the same file). |
| The CLI's session cookie over `http://` (M3b-2 record) | **Done here** (Task 1), first and alone. |
| The Task 5 leftovers: `usable_session`, the path guard, the `OSError` from `save_session` (M3b-2 record) | **Done here** (Task 1). |
| `slack_user_id` proof by the member (M3b-2 record, line 154) | **Done here** (Task 6). |
| Slack clients built before a later builder fails are not closed (M-7) | **Deferred to M5.** httpx opens no socket before a request. `open_slack_app` (Task 5) opens its client last. |
| `count_message_errors` scans the outbox; a continuation line starting with a `NOT_SPEAKERS` label | **Deferred to M5.** An admin-only read; no text lost. |
| A Slack day skipped whole shows only in counts (M-3) | **Deferred to M5.** The runbook tells the operator to read `kb status`'s ignored counts. |
| The meetings cursor's relative file names; the unsalted link hash (Task 6 M-4) | **Deferred to M5,** with erasure reports and `kb forget --person`. |
| A directory symlink at the depth limit counted on every fetch | **Deferred to M5.** Nothing is read. |
| A stale `notify_email`; MCP bearer sign-ins churning; `header_address` without a unit test | **Deferred to M5.** None is on a Slack path. |
| SQLite outbox filters scanning with `json_each` | **Deferred to M5.** The team tier is Postgres. |
| A render-raising message at `max_attempts` never reaching the guard | **Deferred to M5.** It is logged on every tick. |
| Email: encoded words in a Subject; persons read twice per send | **Deferred to M5.** |
| The live-screen tool's `api_key_env` refusal and its nulled `corpus_*` keys; the unmasked team path of the measure | **Deferred to M5.** A measuring tool. |
| The approver who lost review rights, a delete that keeps failing, an expired flagged question whose reviewer left, the M4b page minors | **Stay deferred to M5,** as their marks say. |

### Environment, tests and commits

- **Postgres in tests:** every Postgres test calls `hivewise_postgres.testing.require_dsn()`, which skips cleanly without `HIVEWISE_PG_DSN`. CI runs `pgvector/pgvector:0.8.7-pg17`.
- **No network and no socket in any test.** Slack is `FakeSlack` behind `httpx.MockTransport`; OIDC is `FakeIssuer`; models are the fake, offline or scripted completers.
- **Run steps:** every run step begins with `export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m4c2-venv` and runs each tool through `uv run --project .`. `pyproject.toml`'s `addopts` already holds `-q`, so no run step adds one. The baseline is the count the controller records on fa4f360; M4c-1's record measured 2922 passed, 4 skipped with Postgres. "Run → FAIL" means `uv run --project . pytest -p no:cacheprovider <the task's test files>`. The **PASS gate** of every task is the full gate:

  ```
  export UV_PROJECT_ENVIRONMENT=/Users/nehamodi/.cache/hivewise-m4c2-venv && uv run --project . pytest -p no:cacheprovider && uv run --project . mypy && uv run --project . ruff check . && uv run --project . ruff format --check . && uv lock --check
  ```

  When `HIVEWISE_PG_DSN` is set, the Postgres parameters run in it and must pass.
- **Test module basenames stay unique** across the workspace: no `tests/__init__.py`. The new modules are `server/tests/test_slack_requests.py`, `test_slack_link.py`, `test_slack_answers.py`, `test_slack_mentions.py`, `test_slack_actions.py`, `test_server_leaks_slack.py`, `test_pilot.py`, `test_e2e_d18.py` and `test_slack_manifest.py`; and `harvester/tests/test_pilot_cli.py`.
- **Shared test helpers:** `hivewise_core.testing.slack` (`FakeSlack`, `SIGNING_SECRET`, `signed`, `command_body`, `mention_body`, `action_body`) and `hivewise_server.testing` (`TEST_ORIGIN`, `with_slack`, `slack_post`). No test module defines its own copy.
- **Test persons and workspace.** `TEAM_PERSONS`: p1 Alice and p3 Carol in `team:platform`, p2 Bob in `team:finance`, all three in `org:acme`; p4 Dave in nothing; p0 Root, the admin. The fake workspace is team `T0TEST` at `https://acme-test.slack.com/`, its bot user `U0BOT`, its token the synthetic `xoxb-test-0000`, its signing secret the synthetic `SIGNING_SECRET`. Slack ids: `U1` Alice, `U2` Bob, `U3` Carol, `U4` Dave, `U9` nobody's. The mapped channel is `C0PLATFORM` → `team:platform`; `C0RANDOM` is unmapped.
- **Parallel lanes.** Tasks that share a file must not run in parallel.
  - **Task 1 runs first and alone:** it edits `server/hivewise_server/testing.py`, `server/tests/conftest.py` and most modules under `server/tests/`.
  - Then **Tasks 2, 3 and 4 may run side by side:** Task 2 owns `core/hivewise_core/slack.py`, `core/hivewise_core/testing/slack.py`, `core/hivewise_core/config.py`, `core/tests/test_slack_client.py` and `core/tests/test_config.py`; Task 3 owns `server/hivewise_server/transports/slack.py` and `server/tests/test_transport_slack.py`; Task 4 owns `core/hivewise_core/notifier.py`, `core/hivewise_core/records.py`, `core/tests/test_dispute_threads.py` and `core/tests/test_notifier_delivery.py`.
  - **Tasks 5, 6, 7, 8 and 9 run in that order, one at a time:** each edits `server/hivewise_server/routes/slack.py` and the `server/hivewise_server/slack/` package; Tasks 5, 6 and 7 also edit `server/hivewise_server/testing.py`, Task 5 `server/tests/conftest.py`, `context.py`, `main.py`, `principals.py` and `app.py`, and Task 9 `worker.py` and `server/tests/test_worker.py`.
  - **Task 11 may run beside Tasks 8 and 9** (after Task 7): it owns `server/hivewise_server/pilot.py`, `server/tests/test_pilot.py`, `harvester/tests/test_pilot_cli.py` and one command in `harvester/hivewise_harvester/cli/__init__.py`, which no other task after Task 1 edits.
  - **Task 13 may run beside any of Tasks 6 to 12, Tasks 10 and 12 included** (after Task 5; its files are disjoint from theirs): it owns `deploy/`, `server/tests/test_compose_files.py`, `server/tests/test_slack_manifest.py`, `harvester/hivewise_harvester/cli/_common.py` and its test in `harvester/tests/test_cli.py`.
  - **Task 10, then Task 12, then Task 14.** Task 10 and Task 12 each run beside no task but Task 13. Task 14 runs alone, after Task 13, and owns `README.md`, `CONTRIBUTING.md` and `docs/`.
- **Commits:** commit after every task, one `git` command per Bash call, with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push.

## Review Focus

1. **A request that is not Slack's, or is Slack's from before.** A body changed after signing, a signature under another secret, a timestamp five minutes and one second old or ahead, a timestamp of fullwidth digits, a superscript digit or thirteen digits, a signature that is not ASCII, and no headers at all must each be refused 401 on all three routes, with nothing parsed and no call made. Pinned in Task 5 (`test_a_request_that_does_not_verify_is_refused_on_every_route`, `test_the_window_is_five_minutes_either_way`).
2. **One event delivered twice, and the app hearing itself.** Slack's retry of a mention must be answered once, and a mention written by a bot, the app's own reply included, never. Pinned in Task 8 (`test_the_same_event_delivered_twice_is_answered_once`, `test_the_app_answers_no_bot_and_never_itself`).
3. **Text that acts in Slack.** A claim holding `<!channel>`, `*bold*` or `<https://evil.test|the wiki>`, in a private reply, a thread reply and a button message, and a question holding `<@U3>`, must arrive as literal characters and name no one. Pinned in Task 3 (`test_button_text_is_plain_text`), Task 7 (`test_item_text_is_literal_in_a_reply`) and Task 8 (`test_the_mention_is_stripped_and_other_mentions_masked`).
4. **A link that changed under a request.** A code typed twice, a code issued before an admin changed the person's Slack id, a used code after the person was unlinked again, a button pressed by a Slack account since linked to someone else, and a channel member unlinked since the last reply must each act for the person linked now, or for no one. Pinned in Task 6 (`test_a_code_links_once`, `test_a_code_that_is_not_one_is_refused_alike`), Task 9 (`test_a_button_acts_for_whoever_the_id_is_linked_to_now`) and Task 10 (`test_a_relinked_id_reads_as_its_new_person`).
5. **Slack or the model failing after the acknowledgement.** The reply may be lost; the server must keep serving, write no `slack_answer` row for a reply that was not posted, and log only a method and a word. A job that raises answers `FAILED` to the asker or presser, whichever route started it. Pinned in Task 7 (`test_a_slack_outage_after_the_acknowledgement_loses_only_the_reply`, `test_a_model_outage_is_reported_not_raised`, `test_a_job_that_raises_is_reported_as_failed`), Task 8 (`test_a_mention_job_that_raises_is_reported_as_failed`) and Task 9 (`test_a_press_job_that_raises_is_reported_as_failed`).

---

## File Structure

```
harvester/hivewise_harvester/remote.py            secure_server; usable_session; open_remote refuses insecure_server; Remote's path guard
harvester/hivewise_harvester/cli/__init__.py      kb login refuses plain http and reports an unsaved session; _signed_in uses usable_session; kb pilot
harvester/hivewise_harvester/cli/_common.py       _remote_failure's insecure_server line; _text_leaves_machine names the Slack app
server/hivewise_server/testing.py                 TEST_ORIGIN (https); with_slack; slack_post
server/tests/conftest.py and server/tests/*.py    the harness on https://testserver
core/hivewise_core/slack.py                       request_signature; SlackClient.strings
core/hivewise_core/config.py                      SLACK_CHANNEL_ID; SlackConfig.app, signing_secret_env, command, channels
core/hivewise_core/testing/slack.py               FakeSlack members, ephemeral, join, channel_info (conversations.info); PRIVATE_UNSHARED, SIGNING_SECRET, signed, command_body, mention_body, action_body
core/hivewise_core/records.py                     OutboxMessage.event gains "ruled"
core/hivewise_core/notifier.py                    a ruling that cannot be threaded is sent to each participant
server/hivewise_server/transports/slack.py        text_section (plain_text); slack_message uses it
server/hivewise_server/session.py                 Purpose gains "slack"
server/hivewise_server/principals.py              person_caller
server/hivewise_server/context.py                 ServerContext.slack (None until kb server sets it); close() closes it
server/hivewise_server/main.py                    kb server opens the Slack app
server/hivewise_server/app.py                     registers routes.slack
server/hivewise_server/slack/__init__.py          NEW (docstring only)
server/hivewise_server/slack/app.py               NEW: SlackApp, open_slack_app, verified, MAX_SKEW
server/hivewise_server/slack/payloads.py          NEW: Command, Mention, BlockAction, read_command, read_event, read_block_action
server/hivewise_server/slack/link.py              NEW: issue_code, redeem_code, SLACK_CODE_TTL, LINK_CHANGES
server/hivewise_server/slack/replies.py           NEW: the fixed texts; SlackMessage, Sent, answer_message, ask_value, read_ask, post_private, post_thread
server/hivewise_server/slack/answering.py         NEW: answer_privately, thread_scope, answer_mention, act
server/hivewise_server/routes/slack.py            NEW: /slack/events, /slack/commands, /slack/interactions, /slack/link
server/hivewise_server/worker.py                  build_transport: buttons follow [slack] app
server/hivewise_server/pilot.py                   NEW: d18_observed, run
deploy/slack/manifest.json                        NEW: the app manifest
deploy/compose/docker-compose.yml, docker-compose.e2e.yml, kb.toml, .env.example    the signing secret, the server's bot token, the example [slack]
docs/pilot/m4-pilot-runbook.md                    NEW: the operator's runbook
docs/superpowers/followups/2026-11-21-m4c2-deferred.md   NEW: measurements, the exit, carries
README.md, CONTRIBUTING.md, docs/superpowers/followups/*.md (marks)
```

---

### Task 1: The harness on https, and a session sent only over https

Runs first and alone. It closes the M3b-2 record's cookie line and its three Task 5 leftovers. The test harness moves to `https://testserver` before the refusal lands, because the refusal would otherwise stop every member-CLI test.

**Files:**
- Modify: `server/hivewise_server/testing.py` (`TEST_ORIGIN`; `mcp_call`; `member_directory`), `server/tests/conftest.py` (`server_config`, `client`, `signed_in`), and every module under `server/tests/` that names `http://testserver` or builds a `TestClient` (54 uses in 17 files at fa4f360); `CONTRIBUTING.md` (its one mention)
- Modify: `harvester/tests/test_remote.py` (`SERVER`, and every session, `origin` and expected URL built on it) and `harvester/tests/test_hook.py` (`test_hook_session_start_never_fails_in_remote_mode`), which open a remote on plain `http://kb.test`
- Modify: `harvester/hivewise_harvester/remote.py`, `harvester/hivewise_harvester/cli/__init__.py` (`login`, `_login_with_code`, `_signed_in`), `harvester/hivewise_harvester/cli/_common.py` (`_remote_failure`)
- Test: `harvester/tests/test_remote.py`, `server/tests/test_server_cli_auth.py`, `server/tests/test_server_app.py`

**Interfaces:**
- Consumes (as built): `remote.open_remote(solo: Solo, *, timeout: float = REMOTE_TIMEOUT) -> Iterator[Remote]`; `remote.RemoteError(code, *, status=None, detail=None)`; `remote.load_session(directory: Path) -> CliSession | None`; `remote.save_session(directory: Path, session: CliSession) -> None`; `Remote.get(path, *, params=None)`, `Remote.post(path, body)`; `_common._remote_failure(exc: RemoteError, server_url: str, *, not_found: str | None) -> tuple[str, int]`; `_common._host(url: str) -> str`; `cli._signed_in(solo: Solo) -> CliSession | None`; `hivewise_server.testing.MemberKb`, `member_directory`, `cli_login`, `mcp_call`.
- Produces:
  - `hivewise_server.testing.TEST_ORIGIN = "https://testserver"`: the conftest's `[server] public_url`, every `TestClient`'s `base_url` and `Origin`, `mcp_call`'s base URL, and `member_directory`'s `[team] server_url`.
  - `remote.secure_server(server_url: str) -> bool`: true for an `https` URL with a host; true for an `http` URL whose host is `localhost` or an address `ipaddress.ip_address(host).is_loopback` accepts; false for anything else, a URL `urlsplit` refuses included.
  - `remote.usable_session(solo: Solo) -> CliSession`: the saved session for `[team] server_url` (trailing `/` stripped) and the `[solo]` person; `RemoteError("not_signed_in")`, `("other_server")` or `("other_person")` otherwise, in that order. `open_remote` and `cli._signed_in` both call it (`_signed_in` returns None on a `RemoteError`).
  - `open_remote` calls `usable_session(solo)` first, then raises `RemoteError("insecure_server")` when `secure_server(server_url)` is false, before any client is built. With no session.json it still answers `not_signed_in`, so `_server_status`, `_remote_sections`, `_sync_tombstones` and the hook stay silent on a plain-`http` install that never signed in.
  - `Remote.get` and `Remote.post` raise `ValueError("a remote path starts with /")` for any other path, before any request.
  - `_remote_failure` answers `("{host} is not https: kb signs in only over https, or to this machine", 1)` for the code `insecure_server`.
  - `kb login`, with or without `--code`, prints that line on stderr and exits 1 for an insecure `[team] server_url`, before `login.json` is written or any request sent.
  - `_login_with_code`: an `OSError` from `save_session` prints `session.json not written (<its type name>)` on stderr and returns 1; `login.json` is kept.

- [ ] **Step 1: Move the harness, with no behaviour change yet**

Add `TEST_ORIGIN` to `hivewise_server.testing`. Replace every `http://testserver` in `server/hivewise_server/testing.py`, `server/tests/` and `CONTRIBUTING.md` with it (the literal `https://testserver` in prose and in expected output). Every `TestClient(` a test or fixture builds passes `base_url=TEST_ORIGIN`, except in a test that names another origin of its own. In `test_cookies_are_secure_and_testserver_is_no_host_on_an_https_public_url` the replaced line becomes `'public_url = "https://testserver"'`. In `harvester/tests/test_remote.py` and `test_hook_session_start_never_fails_in_remote_mode`, every `http://kb.test` becomes `https://kb.test` (`SERVER`, each saved session's `server_url` and `origin`, the `[team] server_url` set, and the expected request URLs such as `https://kb.test/me`), and every assertion is kept; the hand-edited `http://kb.test:abc` becomes `https://kb.test:abc` and still answers `InvalidURL`. In `test_login_redirects_to_the_issuer_with_pkce_and_callback_signs_in` (`server/tests/test_server_app.py`), the cookies now carry `Secure` (`routes/auth.py` sets it for an `https` `public_url`), so its two assertions flip: `assert "Secure" in oidc_cookie  # public_url is https` and `assert "Secure" in session_cookie`.

- [ ] **Step 2: Run the full gate**

Run: the PASS gate. Expected: the baseline's counts; only those two assertions flipped. This proves the move alone changes no other behaviour.

- [ ] **Step 3: Write the failing tests**

```python
# harvester/tests/test_remote.py
@pytest.mark.parametrize(("url", "secure"), [
    ("https://kb.example.test", True), ("https://kb.example.test:8443/", True),
    ("http://127.0.0.1:8787", True), ("http://127.9.9.9", True), ("http://localhost:8787", True),
    ("http://[::1]:8787", True),
    ("http://kb.example.test", False), ("http://127.0.0.1.evil.test", False),
    ("http://localhost.evil.test", False), ("http://10.0.0.5:8787", False),
    ("ftp://kb.example.test", False), ("https://", False), ("http://[::1", False), ("", False),
])
def test_a_server_is_secure_over_https_or_on_this_machine(url, secure):
    assert secure_server(url) is secure

def test_open_remote_refuses_a_plain_http_server_before_any_request(tmp_path, monkeypatch):
    # a member install whose [team] server_url is http://kb.example.test, with a saved session for it;
    # httpx.Client is patched to raise AssertionError when built
    # with pytest.raises(RemoteError) as refused: open_remote(solo).__enter__()
    # refused.value.code == "insecure_server"
    # with session.json removed: refused.value.code == "not_signed_in" (checked before the scheme)

def test_usable_session_is_the_one_rule(tmp_path):
    # no session.json -> "not_signed_in"; one for another server -> "other_server";
    # one for another person -> "other_person"; the right one -> that CliSession

def test_a_remote_path_starts_with_a_slash(server):
    # Remote(...).get("@evil.test/v1/x") and .post("v1/x", {}) each raise ValueError("a remote path starts with /");
    # the fixture's handler saw no request

# server/tests/test_server_cli_auth.py
INSECURE = "kb.example.test is not https: kb signs in only over https, or to this machine"

def test_kb_login_refuses_a_plain_http_server(client, recorded, tmp_path, monkeypatch):
    # member install with [team] server_url = "http://kb.example.test"
    # kb("login", code=1).stderr.splitlines() == [INSECURE]; load_pending(directory) is None
    # kb("login", "--code", "x", code=1).stderr.splitlines() == [INSECURE]; kb.requests == []

def test_a_remote_command_refuses_a_plain_http_server(client, recorded, tmp_path, monkeypatch):
    # a session.json saved for http://kb.example.test, its `session` a synthetic value
    # kb("questions", "list", code=1).stderr.splitlines() == [INSECURE]; kb.requests == []
    # leaked = any(value in text for text in kb.printed); assert not leaked

def test_kb_login_reports_a_session_it_cannot_save(client, signed_in, recorded, tmp_path, monkeypatch):
    # hivewise_harvester.cli.save_session patched to raise PermissionError
    # cli_login(kb, client, signed_in, "sub-alice", code=1)
    # kb.printed[-1].splitlines()[-1] == "session.json not written (PermissionError)"
    # "Traceback" not in "".join(kb.printed); load_pending(directory) is not None

# server/tests/test_server_app.py
def test_the_harness_runs_on_https(client, ctx, issuer):
    # str(client.base_url) == TEST_ORIGIN == ctx.public_url == "https://testserver"
    # callback = _callback(client, issuer, "sub-1") (the module's helper, not the signed_in fixture, which returns
    #   only the Person): "Secure" in _cookie(callback, "hw_session"), and GET /me is then 200
```

- [ ] **Step 4: Run → FAIL**

Expected: FAIL with `ImportError` for `secure_server` and `usable_session`, and the CLI tests failing on the line they expect.

- [ ] **Step 5: Implement**

`secure_server` uses `urlsplit` and `ipaddress`, with every `ValueError` answered False; `localhost` is compared after `.lower()`. It reads the scheme and `hostname` only, never `port`, so a port httpx cannot parse is left to httpx's `InvalidURL`. `usable_session` holds the three checks `open_remote` has today, and `open_remote` runs it before `secure_server`. `kb login` checks `secure_server(server_url)` right after it reads the URL.

- [ ] **Step 6: Run the PASS gate**

Expected: PASS, the baseline plus this task's tests.

- [ ] **Step 7: Commit**

```bash
git add harvester server CONTRIBUTING.md
git commit -m "feat(cli): the session goes only over https or to this machine; the harness runs on https"
```

### Task 2: Core: the request signature, a paged list of ids, `[slack]` for the app, and the fake workspace

**Files:**
- Modify: `core/hivewise_core/slack.py`, `core/hivewise_core/config.py`, `core/hivewise_core/testing/slack.py`
- Test: `core/tests/test_slack_client.py`, `core/tests/test_config.py`

**Interfaces:**
- Consumes (as built): `SlackClient.call(method: str, **params: Param) -> dict[str, Any]`; `SlackClient.pages(method, key, *, max_pages=50, **params) -> Iterator[dict[str, Any]]`; `SlackError(method, error, *, status=None, retry_after=None)`; `next_cursor(answer) -> str | None`; `FakeSlack` (`users`, `channels`, `conversations`, `posted`, `deleted`, `calls`, `fail`, `add_user`, `say`, `client`, `http`, the class values `token`, `team_id`, `bot_user_id`, `url`); `Posted(channel, ts, params)`; `config.SlackConfig(bot_token_env)`; `SourceConfig._a_team_or_org_scope`.
- Produces:
  - `hivewise_core.slack.request_signature(secret: bytes, timestamp: str, body: bytes) -> str`: `"v0="` and the hex HMAC-SHA256 of `b"v0:" + timestamp.encode("ascii") + b":" + body` under `secret`. A timestamp that is not ASCII raises `ValueError("timestamp is not ASCII")`.
  - `SlackClient.strings(method: str, key: str, *, max_pages: int = 50, **params: Param) -> Iterator[str]`: as `pages`, for an answer whose `key` is a list of strings; any other element is `SlackError(method, "bad_response")`; the same `too_many_pages` and `bad_response` rules. `pages` keeps its behaviour and its tests.
  - `hivewise_core.config.SLACK_CHANNEL_ID = r"^[CG][A-Z0-9]{1,20}$"`.
  - `SlackConfig` gains `app: bool = False`, `signing_secret_env: str = "HIVEWISE_SLACK_SIGNING_SECRET"`, `command: str = "/kb"` and `channels: dict[str, str]` (default empty, at most 64). Validators, each message naming no value: `command` must fully match `^/[a-z0-9_-]{1,31}$` (`"[slack] command is not a slash command name"`); each key of `channels` must fully match `SLACK_CHANNEL_ID` (`"[slack.channels] names something that is not a channel id"`); each value must be one team or org scope of at most 96 characters (`"[slack.channels] maps a channel to something that is not a team or org scope"`).
  - `FakeSlack.members: dict[str, list[str]]` and `FakeSlack.ephemeral: list[Posted]`; `FakeSlack.join(channel: str, *users: str) -> None` (creates the channel when new, appends each user once).
  - `conversations.members`: `channel_not_found` for a channel not in `channels`; else that channel's `members` (empty when none set), paged by `limit` and `cursor` as `_page` pages, with `response_metadata.next_cursor`.
  - `chat.postEphemeral`: `channel_not_found` unless the channel is in `channels` or `conversations`; `user_not_in_channel` when the channel has `members` set and `user` is not among them, or the channel is a conversation that does not list `user`; `no_text` without `text`; else it appends `Posted(channel, ts, params)` to `ephemeral` and answers `{"message_ts": ts}`, `ts` being `1800000001.<count, six digits>`.
  - `chat.postMessage` answers `not_in_channel` when the channel has `members` set and `bot_user_id` is not among them. A channel with no `members` set behaves as before.
  - `FakeSlack.channel_info: dict[str, dict[str, Any]]` and `hivewise_core.testing.slack.PRIVATE_UNSHARED = {"is_private": True, "is_shared": False, "is_ext_shared": False, "is_org_shared": False, "is_pending_ext_shared": False}`, so the fake's default channel is private and unshared. `conversations.info`: `channel_not_found` for a channel in neither `channels` nor `conversations`; else `{"channel": {"id": channel, **channel_info.get(channel, PRIVATE_UNSHARED)}}`, so a test sets a channel's flags, or leaves one out, by replacing its entry.
  - `hivewise_core.testing.slack.SIGNING_SECRET = "slack-signing-secret-0000"` (synthetic).
  - `signed(body: bytes, *, at: datetime, secret: str = SIGNING_SECRET) -> dict[str, str]`: `{"X-Slack-Request-Timestamp": str(int(at.timestamp())), "X-Slack-Signature": request_signature(...)}`.
  - `command_body(text: str, *, user: str, channel: str = "C0PLATFORM", team: str = FakeSlack.team_id, command: str = "/kb") -> bytes`: the URL-encoded form Slack posts, with a synthetic `response_url` (`https://hooks.slack.example/commands/T0TEST/1/synthetic`) and `trigger_id`.
  - `mention_body(text: str, *, user: str, channel: str, ts: str, thread_ts: str | None = None, event_id: str = "Ev0001", team: str = FakeSlack.team_id, **event: Any) -> bytes`: an `event_callback` JSON body whose `event` is an `app_mention` with those fields and `event`'s extras laid over it.
  - `action_body(value: str, *, user: str, channel: str, team: str = FakeSlack.team_id, action_id: str = "hw_0") -> bytes`: the form whose `payload` is a `block_actions` JSON with `user: {id, team_id}`, `team: {id}`, `container: {type: "message", channel_id, message_ts}`, `channel: {id}`, a synthetic `response_url`, and one action `{type: "button", action_id, block_id, value}`.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_slack_client.py
SLACK_EXAMPLE_SECRET = b"8f742231b10e8888abcd99yyyzzz85a5"  # the public example on Slack's page, no secret
SLACK_EXAMPLE_BODY = (
    b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id=G8PSS9T3V"
    b"&channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-collect&text="
    b"&response_url=https%3A%2F%2Fhooks.slack.com%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN"
    b"&trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
)

def test_the_request_signature_is_slacks_own():
    assert request_signature(SLACK_EXAMPLE_SECRET, "1531420618", SLACK_EXAMPLE_BODY) == (
        "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503")
    # one byte of the body, of the timestamp or of the secret changed gives another signature
    # with pytest.raises(ValueError, match="timestamp is not ASCII"): request_signature(b"k", "１", b"")

def test_signed_gives_the_two_headers():
    # signed(b"a=1", at=T0) == {"X-Slack-Request-Timestamp": str(int(T0.timestamp())),
    #   "X-Slack-Signature": request_signature(SIGNING_SECRET.encode(), str(int(T0.timestamp())), b"a=1")}

def test_strings_pages_a_list_of_ids():
    # fake.join("C0PLATFORM", *[f"U{n}" for n in range(1, 6)])
    # list(client.strings("conversations.members", "members", channel="C0PLATFORM", limit=2)) == ["U1", ..., "U5"], in 3 calls
    # max_pages=2 over the same channel raises SlackError whose error == "too_many_pages", after yielding U1..U4
    # an answer whose members holds a dict, or is no list: error == "bad_response"
    # channel="C0NONE": error == "channel_not_found"

def test_the_fake_posts_ephemeral_messages_only_to_a_member():
    # fake.join("C0PLATFORM", "U1", FakeSlack.bot_user_id)
    # client.call("chat.postEphemeral", channel="C0PLATFORM", user="U1", text="hi")["message_ts"] == "1800000001.000001"
    # fake.ephemeral == [Posted(channel="C0PLATFORM", ts="1800000001.000001", params={...user U1, text hi})]; fake.posted == []
    # user="U3": error == "user_not_in_channel"; channel="C0NONE": "channel_not_found"; no text: "no_text"

def test_the_fake_refuses_a_post_to_a_channel_the_bot_is_not_in():
    # fake.join("C0PLATFORM", "U1"); chat.postMessage there: error == "not_in_channel"
    # after fake.join("C0PLATFORM", FakeSlack.bot_user_id) it posts; a channel with no members set posts as before

def test_the_fake_answers_conversation_info():
    # fake.join("C0PLATFORM", "U1"): client.call("conversations.info", channel="C0PLATFORM")["channel"] ==
    #   {"id": "C0PLATFORM", **PRIVATE_UNSHARED}
    # fake.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_ext_shared": True}: the answer's is_ext_shared is True
    # fake.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_private": False}: the answer's is_private is False
    # fake.channel_info["C0PLATFORM"] = {}: the answer's channel == {"id": "C0PLATFORM"}
    # channel="C0NONE": error == "channel_not_found"

def test_the_request_builders_make_what_slack_sends():
    # dict(parse_qsl(command_body("link abc", user="U3").decode())) holds team_id T0TEST, user_id U3,
    #   channel_id C0PLATFORM, command /kb, text "link abc", and a response_url
    # json.loads(mention_body("<@U0BOT> hi", user="U1", channel="C0PLATFORM", ts="1700000000.000001")) ==
    #   {"type": "event_callback", "team_id": "T0TEST", "event_id": "Ev0001", ..., "event": {"type": "app_mention",
    #    "user": "U1", "text": "<@U0BOT> hi", "ts": "1700000000.000001", "channel": "C0PLATFORM", ...}}
    # json.loads(dict(parse_qsl(action_body("v", user="U3", channel="D0A1").decode()))["payload"]) has
    #   type "block_actions", user.id "U3", container.channel_id "D0A1", actions[0].value "v"

# core/tests/test_config.py
def test_slack_takes_the_apps_settings(tmp_path):
    # a kb.toml with [slack] app = true and [slack.channels] C0PLATFORM = "team:platform" loads:
    #   config.slack == SlackConfig(app=True, channels={"C0PLATFORM": "team:platform"}); signing_secret_env and command default
    # a [slack] with no app key: app is False and channels == {}

@pytest.mark.parametrize(("table", "message"), [
    ('command = "kb"', "[slack] command is not a slash command name"),
    ('command = "/kb\\n"', "[slack] command is not a slash command name"),
    ('[slack.channels]\nD0A1 = "team:platform"', "[slack.channels] names something that is not a channel id"),
    ('[slack.channels]\nC0PLATFORM = "person:p1"', "[slack.channels] maps a channel to something that is not a team or org scope"),
    ('[slack.channels]\nC0PLATFORM = "platform"', "[slack.channels] maps a channel to something that is not a team or org scope"),
    ('[slack.channels]\nC0PLATFORM = "team:' + "x" * 92 + '"', "[slack.channels] maps a channel to something that is not a team or org scope"),
])
def test_a_malformed_slack_table_is_refused_naming_no_value(tmp_path, table, message):
    # kb.toml is "[slack]\n" + table; load_config raises ConfigError
    # told = str(exc).removeprefix(str(tmp_path / CONFIG_FILENAME)): computed first; `message` in told,
    #   and named = any(value in told for value in <the table's values>), a bare boolean; assert not named
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `ImportError: cannot import name 'request_signature'`.

- [ ] **Step 3: Implement**

`pages` and `strings` share one private generator that takes the element check; `_page` in the fake takes any list. The validators use `re.fullmatch`.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "feat(slack): the request signature, a paged id list, [slack] for the app, and the fake's members and ephemeral messages"
```

### Task 3: A button message's text is literal

M4c-1's `slack_message` puts the text of a message with buttons in a `mrkdwn` section with `verbatim`, where Slack still renders `*bold*` and `_italic_` from item text. This lands before Task 9 turns the buttons on.

**Files:**
- Modify: `server/hivewise_server/transports/slack.py`
- Test: `server/tests/test_transport_slack.py`

**Interfaces:**
- Consumes (as built): `slack_message(rendered: Rendered, *, key: str, buttons: bool) -> dict[str, str]`; `slack_escape(text: str, *, limit: int = 3000) -> str`; `TEXT_LIMIT = 3000`.
- Produces:
  - `text_section(block_id: str, text: str) -> dict[str, Any]`: `{"type": "section", "block_id": block_id, "text": {"type": "plain_text", "text": text, "emoji": False}}`. `text` is already escaped by its caller.
  - `slack_message` builds its section with `text_section(f"hw:{key}:text", text)`. Nothing else in its output changes.

- [ ] **Step 1: Write the failing test**

```python
# server/tests/test_transport_slack.py
def test_button_text_is_plain_text():
    question, answer = new_item_id(), new_item_id()
    rendered = Rendered(title="A proposed answer to your question",
                        lines=["Answer 01J: *deploy* on _Tuesday_ <!channel> ~now~ `x` & more"],
                        actions=[Action(kind="confirm_answer", question_id=question, answer_id=answer, label="Confirm")])
    message = slack_message(rendered, key=KEY, buttons=True)
    [section, actions] = json.loads(message["blocks"])
    assert section == text_section(f"hw:{KEY}:text", message["text"])
    assert section["text"]["type"] == "plain_text" and section["text"]["emoji"] is False
    assert "verbatim" not in section["text"]
    assert "&lt;!channel&gt;" in section["text"]["text"] and "&amp;" in section["text"]["text"]
    assert "*deploy*" in section["text"]["text"]  # literal: a plain_text object renders no markup
    assert (message["mrkdwn"], message["parse"]) == ("false", "none")
```

In `test_buttons_are_built_only_when_enabled`, the one existing assertion that pins the `mrkdwn` section (`blocks[0]["text"] == {"type": "mrkdwn", "text": message["text"], "verbatim": True}`) becomes `blocks[0] == text_section(f"hw:{<its key>}:text", message["text"])`.

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `ImportError: cannot import name 'text_section'`.

- [ ] **Step 3: Implement `text_section` and use it in `slack_message`**

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "fix(slack): a button message's text is a plain_text section, so item text renders no markup"
```

### Task 4: A ruling reaches a dispute's members when its thread cannot take it

M4c-1 final review M-6. A dispute's ruling is a `closed` message posted into the thread's stored conversation. When a member has since lost or changed their Slack link, the transport refuses it (`RecipientUnreachable:slack:no_address` or `slack:conversation_changed`), the message is `failed`, and no one is told. From here the ruling is then sent once to each current participant alone.

**Files:**
- Modify: `core/hivewise_core/records.py` (`OutboxMessage.event`), `core/hivewise_core/notifier.py`
- Test: `core/tests/test_dispute_threads.py`, `core/tests/test_notifier_delivery.py`

**Interfaces:**
- Consumes (as built): `OutboxMessage.build(...)`; `OutboxMessage.event: Literal["opened", "closed"] | None`; `notifier._close_action(store, opened, *, graph) -> Literal["close", "retire"] | None`; `notifier._close_thread(store, opened_id, *, graph, now, actor) -> OutboxMessage | None`; `notifier._thread_closed(store, message, dispute, readers) -> Rendered | None`; `notifier._render_thread(store, message, graph) -> Rendered | None`; `enqueue_dispute_threads(store, *, graph, now, actor) -> list[OutboxMessage]`; `disputes.dispute_participants(dispute, *, store, graph) -> list[str]`; `errors.failure_type(reason: str | None) -> str | None`; `MessageState`, `MessageKind.DISPUTE_THREAD`.
- Produces:
  - `OutboxMessage.event: Literal["opened", "closed", "ruled"] | None`. A `ruled` message is a `DISPUTE_THREAD` message to exactly one recipient, with `conversation=None`.
  - `_close_action` returns `Literal["close", "retire", "resend"] | None`. After its existing checks (a `closed` message SENT: None; members changed: `"retire"`; no `closed` message: `"close"`), it returns `"resend"` when some `closed` message of the dispute is `FAILED` with `failure_type(error) == "RecipientUnreachable"` and the dispute has no `ruled` message in any state; else None.
  - `_close_thread(store, opened_id, *, graph, now, actor) -> list[OutboxMessage]` (was `OutboxMessage | None`): empty (no action, or `"retire"`, which retires the thread as today), the one `closed` message (on `"close"`), or, on `"resend"`, one `ruled` message per member of `dispute_participants(dispute, ...)`, each `recipients=[member]`, `not_before=now`. `enqueue_dispute_threads` extends `created` with that list, in the same batch; all are returned. The `opened` thread is not retired.
  - `_render_thread`: a `ruled` message renders None unless its dispute is closed and its one recipient is a participant now; else the ruling's text as `_thread_closed` writes it (the same title `Dispute <id> is ruled`, the same four cases: no ruling, withdrawn ruling → None, unreadable → id only, flagged → id only, else the claim), without `_thread_closed`'s check for a sent `opened` message.
  - Every list in `notifier.py` that selects `event == "opened"` or `event == "closed"` is unchanged, so a `ruled` message is never taken for a thread or its close.

- [ ] **Step 1: Write the failing tests**

```python
# core/tests/test_dispute_threads.py
# ruled_thread(store, dispute, transport, clock) -> Item: as test_a_ruling_closes_the_thread_in_its_conversation sets up:
#   the thread enqueued and delivered among p1 and p3 through `transport`, then r = ruling(store) and
#   store.close_dispute(dispute.id, closed_at=clock.tick(hours=1), ruling_id=r.core.id, actor="t"), then
#   threads(store, clock.now) creating its `closed` message; returns r

def test_a_ruling_the_thread_cannot_take_goes_to_each_participant(store, dispute, clock):
    transport = FakeTransport()
    r = ruled_thread(store, dispute, transport, clock)
    transport.failures.append(RecipientUnreachable("slack:no_address"))
    assert deliver(store, transport, clock.tick(minutes=1)).failed  # the closed message
    made = threads(store, clock.tick(minutes=1))
    assert sorted(m.recipients[0] for m in made) == ["p1", "p3"]
    assert all((m.event, m.conversation, m.kind) == ("ruled", None, MessageKind.DISPUTE_THREAD) for m in made)
    deliver(store, transport, clock.tick(minutes=1))
    ruled = transport.sent[-2:]
    assert sorted(s.recipients[0] for s in ruled) == ["p1", "p3"]
    assert all(s.conversation is None and s.rendered.title == f"Dispute {dispute.id} is ruled" for s in ruled)
    assert all(s.rendered.lines == [f"Ruling {r.core.id}: {r.core.claim}"] for s in ruled)
    assert threads(store, clock.tick(minutes=1)) == []  # once: no second ruled message, whatever happens to these

def test_a_ruling_that_only_failed_for_now_is_not_resent(store, dispute, clock):
    # the closed message's send raises plain TransportError("slack:ratelimited"): it stays PENDING for its retry,
    # and threads(...) creates nothing

def test_a_ruled_message_goes_only_to_a_reader_of_the_ruling(store, dispute, clock):
    # after the resend is enqueued, set_teams(store, "p3", []): p3's ruled message renders None and is cancelled at
    # delivery; p1's is sent
    # a flagged ruling is named by id only; a retracted ruling's ruled messages render None

def test_a_single_member_thread_is_resent_once(store, clock, context):
    # a dispute whose only participant is p1: its closed message fails RecipientUnreachable("slack:no_address");
    # threads(...) creates one ruled message for p1 (the rule is the same); a second call creates none

# core/tests/test_notifier_delivery.py   (M4c-1 fix-wave Minor: the word stored after the last retry)
def test_the_failure_after_the_last_retry_keeps_its_word(store, clock):
    # settings = NotifierConfig(max_attempts=2); every send raises TransportError("slack:missing_scope")
    # after the second attempt the message is FAILED with error == "TransportError:slack:missing_scope"
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `threads(...)` returns `[]` where two `ruled` messages are expected.

- [ ] **Step 3: Implement**

Factor the ruling's text out of `_thread_closed` into `_ruling_rendered(store, dispute, readers) -> Rendered | None`, which both events call.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS, with every existing dispute-thread test unchanged.

- [ ] **Step 5: Commit**

```bash
git add core
git commit -m "fix(notifier): a ruling its thread cannot take is sent to each participant"
```

### Task 5: The Slack app's three routes, verified

After this task the three routes exist, refuse everything that is not Slack's, answer Slack's URL check and the usage text, and acknowledge the rest without acting. Tasks 6 to 9 add what each request does.

**Files:**
- Create: `server/hivewise_server/slack/__init__.py` (docstring only), `server/hivewise_server/slack/app.py`, `server/hivewise_server/slack/payloads.py`, `server/hivewise_server/slack/replies.py`, `server/hivewise_server/routes/slack.py`
- Modify: `server/hivewise_server/context.py`, `server/hivewise_server/main.py`, `server/hivewise_server/principals.py`, `server/hivewise_server/app.py` (import `slack` from `routes` and add `*slack.ROUTES`), `server/hivewise_server/testing.py`, `server/tests/conftest.py`
- Test: `server/tests/test_slack_requests.py`, `server/tests/test_server_app.py`

**Interfaces:**
- Consumes: Task 2's `request_signature`, `SlackConfig`, `FakeSlack`, `SIGNING_SECRET`, `signed`, `command_body`, `mention_body`, `action_body`; Task 3's `text_section`. As built: `transports.slack.slack_escape`; `open_slack(config: SlackConfig, *, client: httpx.Client | None = None, token_env: str | None = None) -> SlackClient`; `SlackClient.identity() -> SlackIdentity` (`team_id`, `user_id`, `url`); `SlackClient.close()`; `routes.read_body(request) -> bytes` (`BodyTooLarge` past `routes.MAX_BODY_BYTES`, 4 MiB); `routes.json_shape(value) -> tuple[int, int]`, `MAX_JSON_DEPTH`, `MAX_JSON_NODES`; `routes.ctx_of(request)`; `routes.RouteSpec`; `identities.SLACK_USER_ID`; `ingest_context.audit(store, *, action, item_id, actor, now, related_id=None, on_behalf_of=None)`; `principals.resolve_caller`, `Caller`, `Unauthenticated`, `Forbidden`; `ServerContext.open(directory, *, http=None, clock=None, store=None)`, `ServerContext.close()`.
- Produces:
  - `slack.app.MAX_SKEW = timedelta(minutes=5)`; `SEEN_EVENTS = 2048`.
  - `slack.app.SlackApp`, a dataclass: `client: SlackClient`, `config: SlackConfig`, `signing_secret: bytes` (`repr=False`); `first_delivery(event_id: str) -> bool` (true the first time an id is seen, false after; it keeps the last `SEEN_EVENTS` ids); `close() -> None` (closes `client`).
  - `slack.app.verified(secret: bytes, *, timestamp: str | None, signature: str | None, body: bytes, now: datetime) -> bool`: false unless `timestamp` is 1 to 12 ASCII digits, `abs(now.timestamp() - int(timestamp)) <= 300`, `signature` is ASCII, and `hmac.compare_digest(signature.encode("ascii"), request_signature(secret, timestamp, body).encode("ascii"))`.
  - `slack.app.open_slack_app(config: Config, *, client: httpx.Client | None = None) -> SlackApp | None`: None when `config.slack` is None or `config.slack.app` is false. Else, in this order: `ConfigError("[server] public_url must be https for the Slack app")` unless `[server] public_url` starts with `https://`; `ConfigError("<signing_secret_env> is not set")` for a variable unset or blank; then `open_slack(config.slack, client=client)`, last.
  - `slack.app.same_workspace(app: SlackApp, team_id: str) -> bool`: `team_id == app.client.identity().team_id`; a `SlackError` is logged `slack auth.test: <its word>` at WARNING and answers False.
  - `slack.app.BOT_SCOPES: tuple[str, ...] = ("app_mentions:read", "channels:history", "channels:read", "chat:write", "commands", "groups:history", "groups:read", "im:write", "mpim:write", "users:read")`: every bot scope the code uses, sorted (Task 13 pins the manifest to it).
  - `ServerContext.slack: SlackApp | None` (`default=None`, `repr=False`), which `ServerContext.open` leaves None: `kb worker` opens the same context and must hold neither the signing secret nor a second client. `ServerContext.close()` closes it when set.
  - `main.run` (`kb server`) sets `ctx.slack = open_slack_app(ctx.config)` right after `ServerContext.open`, inside its `try`, so a `ConfigError` closes the context and `kb server` prints it and exits 1.
  - `principals.person_caller(ctx: ServerContext, person_id: str, *, only_scope: str | None = None) -> Caller`: runs the preamble `resolve_caller` runs (`refresh_owners`; the two sweeps unless `[worker] enabled`), then a human `Caller` for the stored person with `admin=False`, `token=None`, `on_behalf_of=None`, `actor=person_id`. `Unauthenticated` when the person is not stored. With `only_scope`, the reader is `Reader(person_id=person_id, scopes=frozenset({only_scope}))`, and `Forbidden("forbidden_scope")` when the person cannot read that scope. `resolve_caller` and `person_caller` share the preamble as one private function.
  - `slack.payloads`: the patterns `SLACK_CONVERSATION_ID = r"^[CDG][A-Z0-9]{1,20}$"`, `SLACK_TEAM_ID = r"^[TE][A-Z0-9]{1,20}$"`, `SLACK_TS = r"^[0-9]{1,12}\.[0-9]{1,6}$"`, `SLACK_EVENT_ID = r"^[A-Za-z0-9]{1,64}$"`; the frozen models `Command(team_id, user_id, channel_id, text)`, `UrlVerification(challenge)`, `Mention(event_id, team_id, user, channel, ts, thread_ts: str | None, text)` and `BlockAction(team_id, user, channel, value)`; and three readers that never raise and answer None for anything that is not exactly what they read:
    - `read_command(body: bytes) -> Command | None`: a UTF-8 URL-encoded form (each field's last value) whose `team_id`, `user_id` and `channel_id` fully match their patterns; `text` defaults to `""`.
    - `read_event(body: bytes) -> UrlVerification | Mention | None`: JSON within `MAX_JSON_DEPTH` and `MAX_JSON_NODES`, an object. `type == "url_verification"` with a `challenge` string of 1 to 256 characters is a `UrlVerification`. `type == "event_callback"` whose `event` is an object with `type == "app_mention"`, no `bot_id` key and no `subtype` key, string `user`, `channel`, `ts` and `text` matching their patterns (`channel` must start with `C` or `G`), an absent or matching `thread_ts`, and a matching `event_id` and `team_id`, is a `Mention`.
    - `read_block_action(body: bytes) -> BlockAction | None`: a form whose `payload` is JSON within the limits, an object with `type == "block_actions"`, `user.id`, `user.team_id` (or `team.id`) and `container.channel_id` matching their patterns, and `actions[0].value` a string of 1 to 2,000 characters.
  - `slack.replies`, the fixed texts (each a module constant; `{command}` is `[slack] command`, `{url}` is `ctx.public_url`):

    | Name | Text |
    | --- | --- |
    | `USAGE` | `Ask a question: {command} <your question>. Link your account: {command} link <code>, with the code from {url}/slack/link.` |
    | `NOT_LINKED` | `Your Slack account is not linked to Hivewise. Open {url}/slack/link signed in, then type {command} link <code> here.` |
    | `LOOKING` | `Looking in the knowledge base…` |
    | `TOO_LONG` | `Ask in at most 500 characters.` |
    | `UNUSABLE` | `That text cannot be used.` |
    | `LINKED` | `Linked. Hivewise now answers this Slack account as person {person_id}.` |
    | `CODE_REFUSED` | `That code was not accepted. Open {url}/slack/link for a new one.` |
    | `LINKED_ELSEWHERE` | `This Slack account is linked to another person; an admin can change that.` |
    | `UNKNOWN` | `Nothing in the knowledge base answers this.` |
    | `FLAGGED_ANSWER` | `The answer rests on a flagged item; read it with kb search.` |
    | `ASK_LABEL` | `Ask the team` |
    | `FAILED` | `Something went wrong; nothing was changed.` |
    | `NOT_FOUND` | `That question or answer was not found.` |
    | `REFUSED` | `That could not be done ({type}).` |
    | `CONFIRMED` | `Confirmed: question {question_id} is answered by {answer_id}.` |
    | `REJECTED` | `Rejected: {answer_id} does not answer question {question_id}.` |
    | `ASKED` | `Asked the team: question {id} is open.` |
    | `ASK_DUPLICATE` | `Already asked: see question {duplicate_of}.` |
    | `ASK_QUEUED` | `Your question waits for a reviewer.` |
    | `ASK_BLOCKED` | `That question cannot be asked.` |
    | `ASK_SCOPE` | `You belong to no team or to several; ask from your terminal with kb ask --scope.` |
    | `ASK_FORBIDDEN` | `You cannot ask in that scope.` |
    | `MENTION_LINK` | `Link your account: type {command} link <code>, with the code from {url}/slack/link. A code typed in a mention is seen by everyone in the channel.` |
    | `CODE_SEEN` | `That code was visible to everyone in this channel; next time, type {command} link <code> instead.` |

    and `usage(ctx: ServerContext, app: SlackApp) -> str`, `not_linked(ctx, app) -> str`, `mention_link(ctx, app) -> str`, `code_seen(ctx, app) -> str` (the four texts formatted), and `ephemeral(text: str) -> JSONResponse`: status 200, `{"response_type": "ephemeral", "text": slack_escape(text), "blocks": [text_section("hw:reply:text", slack_escape(text))]}` (Task 3's `text_section`).
  - `routes.slack.ROUTES`: `POST /slack/events`, `POST /slack/commands`, `POST /slack/interactions`. Each handler, in this order: `ctx.slack` None → 404 `{"error": "not found"}`, nothing read; `body = await read_body(request)` (the only `await`), its `BodyTooLarge` → audit `refused_slack_request` (actor `anonymous`, no ids, outside any batch) and 401 `{"error": "unauthenticated"}`, nothing parsed and no call made; not `verified(...)` with `ctx.clock()` → audit `refused_slack_request` (actor `anonymous`, no ids) and 401 `{"error": "unauthenticated"}`; then its reader. In this task:
    - events: a `UrlVerification` → 200 JSON `{"challenge": <it>}`; anything else → 200 with an empty body.
    - commands: a `Command` from the same workspace → `ephemeral(usage(...))`; anything else → 200 with an empty body.
    - interactions: 200 with an empty body.
  - `routes.slack.background(job: Callable[[], None]) -> BackgroundTask`: a task whose function is `async def`, awaits nothing, calls `job()` and catches every `Exception`, logging `slack job failed: <its type name>` at ERROR. Tasks 7 to 9 attach it to their acknowledgements.
  - `hivewise_server.testing.with_slack(ctx: ServerContext, fake: FakeSlack, *, channels: Mapping[str, str] | None = None) -> SlackApp`: sets and returns `ctx.slack = SlackApp(client=fake.client(), config=SlackConfig(app=True, channels=dict(channels or {"C0PLATFORM": "team:platform"})), signing_secret=SIGNING_SECRET.encode())`, after calling `app.client.identity()` once and then clearing `fake.calls`, so the identity is warm and `slack.calls == []` in a test means no call.
  - `hivewise_server.testing.slack_post(client: TestClient, path: str, body: bytes, *, at: datetime, secret: str = SIGNING_SECRET, headers: Mapping[str, str | bytes] | None = None, signed_headers: bool = True) -> httpx.Response`: POSTs `content=body` with `signed(body, at=at, secret=secret)` (left out when `signed_headers` is false), `Content-Type` `application/json` when the body starts with `{` and `application/x-www-form-urlencoded` otherwise, and `headers` laid over them. The headers are sent as a list of `(bytes, bytes)` pairs (a `str` value encoded ASCII, a `bytes` value as it is), which httpx's `HeaderTypes` accepts; Starlette decodes each as latin-1.
  - `server/tests/conftest.py`: the fixture `slack() -> FakeSlack`, a workspace with users `U1` to `U4` and `U9` (synthetic names) and the channels `C0PLATFORM` and `C0RANDOM` created empty.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_requests.py
PATHS = ("/slack/events", "/slack/commands", "/slack/interactions")
BODIES = {"/slack/events": mention_body("<@U0BOT> hi", user="U1", channel="C0PLATFORM", ts="1700000000.000001"),
          "/slack/commands": command_body("help", user="U1"),
          "/slack/interactions": action_body("v", user="U1", channel="D0A1")}
UNAUTHENTICATED = (401, {"error": "unauthenticated"})

def test_the_documented_example_verifies_inside_its_window():
    at = datetime.fromtimestamp(1531420618, tz=UTC)
    args = dict(timestamp="1531420618", signature="v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503",
                body=SLACK_EXAMPLE_BODY)   # the constants of core/tests/test_slack_client.py, copied here
    assert verified(SLACK_EXAMPLE_SECRET, now=at, **args) is True
    assert verified(SLACK_EXAMPLE_SECRET, now=at + timedelta(seconds=301), **args) is False
    for digits in ("１５３１４２０６１８", "153142061²"):   # fullwidth, and a latin-1 superscript: neither raises
        assert verified(SLACK_EXAMPLE_SECRET, now=at, **{**args, "timestamp": digits}) is False

@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("spoil", ["no_headers", "body_changed", "other_secret", "no_version", "not_ascii",
                                   "stale", "ahead", "fullwidth_digits", "superscript_digit", "thirteen_digits", "negative",
                                   "empty_timestamp", "too_large"])
def test_a_request_that_does_not_verify_is_refused_on_every_route(client, ctx, store, slack, clock, path, spoil):
    with_slack(ctx, slack); before = len(store.query_audit())
    # spoil builds the request: slack_post(..., signed_headers=False); one byte appended to the body after signing;
    # signed with "another-secret-0000"; the signature without "v0="; the signature header "v0=é".encode() (UTF-8
    # bytes); signed 301 s before clock.now; signed 301 s after; the timestamp header "１７".encode() (fullwidth, UTF-8
    # bytes); the timestamp header b"170000000\xb2" (latin-1 "170000000²"); "1700000000000"; "-1"; ""; a body of MAX_BODY_BYTES + 1 bytes, signed
    # (response.status_code, response.json()) == UNAUTHENTICATED
    # the audit rows added == one, action "refused_slack_request", actor "anonymous", item_id and related_id None
    # slack.calls == []

@pytest.mark.parametrize("seconds", [-300, 0, 300])
def test_the_window_is_five_minutes_either_way(client, ctx, slack, clock, seconds):
    # a help command signed at clock.now + seconds is 200; at -301 and +301 it is UNAUTHENTICATED

@pytest.mark.parametrize("path", PATHS)
def test_with_the_app_off_every_route_is_not_found(client, ctx, store, slack, clock, path):
    # ctx.slack is None: a correctly signed request is (404, {"error": "not found"}); no audit row is added

def test_url_verification_echoes_the_challenge_only_when_signed(client, ctx, slack, clock):
    body = json.dumps({"token": "t", "challenge": "c-3eZbrw1aBm2rZgRNFdxV2595E9CY3gmdALWMmHkvFXO7tYXAYM8P",
                       "type": "url_verification"}).encode()
    # signed: 200, JSON {"challenge": "c-3eZ…"}; the same body signed with another secret: UNAUTHENTICATED

def test_a_command_with_no_question_shows_how_to_use_it(client, ctx, slack, clock):
    # USAGE_SENT = ("Ask a question: /kb &lt;your question&gt;. Link your account: /kb link &lt;code&gt;, with the code "
    #   "from https://testserver/slack/link.")
    # for text in ("", "help", "  help  "): 200 and JSON == {"response_type": "ephemeral", "text": USAGE_SENT,
    #   "blocks": [text_section("hw:reply:text", USAGE_SENT)]}
    # the same command with team="T0OTHER": 200 with an empty body

@pytest.mark.parametrize("path", PATHS)
def test_a_signed_body_that_is_not_what_slack_sends_is_acknowledged_and_ignored(client, ctx, store, slack, clock, path):
    # for body in (b"", b"\xff\xfe", b"[]", b'{"type": "event_callback"}', b"payload=%7B", b"payload=[]",
    #              a JSON body nested 40 deep, b"user_id=U1"): 200; no audit row; slack.calls == []

def test_the_readers_take_only_what_slack_sends():
    # read_command(command_body("a b", user="U1")) == Command(team_id="T0TEST", user_id="U1", channel_id="C0PLATFORM", text="a b")
    # read_command of the same form with user_id "U1\n", "u1", "U1,U2" or channel_id "X1" is None
    # read_event(mention_body("<@U0BOT> hi", user="U1", channel="C0PLATFORM", ts="1700000000.000001", thread_ts="1700000000.000000"))
    #   == Mention(event_id="Ev0001", team_id="T0TEST", user="U1", channel="C0PLATFORM", ts="1700000000.000001",
    #              thread_ts="1700000000.000000", text="<@U0BOT> hi")
    # read_event is None for the same event with bot_id="B1", with subtype="bot_message", with channel="D0A1",
    #   with ts="1700000000", with event_id="Ev 1", and with event type "message"
    # read_block_action(action_body("v", user="U3", channel="D0A1")) == BlockAction(team_id="T0TEST", user="U3", channel="D0A1", value="v")
    # read_block_action is None for a value of 2,001 characters, an empty actions list, and type "view_submission"
    # hostile (ruling R7-1): re.fullmatch(pattern, text) is None for SLACK_CONVERSATION_ID and "C" + "A" * 100_000,
    #   SLACK_TEAM_ID and "T" + "A" * 100_000, SLACK_TS and "1" * 100_000 + ".", SLACK_EVENT_ID and "A" * 100_000 + "-";
    #   read_command of a form whose channel_id is "C" + "A" * 100_000, and read_event of a mention whose ts is
    #   "1" * 100_000 + ".", are None

def test_open_slack_app_reads_its_secrets_from_the_named_variables(tmp_path, monkeypatch):
    # config with no [slack], and with [slack] app = false: open_slack_app(config) is None, with neither variable set
    # app = true and [server] public_url "http://kb.example.test": ConfigError("[server] public_url must be https for the Slack app")
    # app = true, https, HIVEWISE_SLACK_SIGNING_SECRET unset or "  ": ConfigError("HIVEWISE_SLACK_SIGNING_SECRET is not set")
    # both variables set to synthetic values (monkeypatch.setenv), client=FakeSlack().http(): a SlackApp;
    #   leaked = any(value in repr(app) for value in (the two synthetic values)); assert not leaked

# server/tests/test_server_app.py   (beside the existing test of main.run, with its monkeypatching of uvicorn.run)
def test_kb_server_opens_the_slack_app_and_the_worker_never_does(kb_dir, issuer, clock, store, monkeypatch):
    # no `ctx` fixture: it would read kb.toml before the rewrite. First monkeypatch.setenv("HIVEWISE_SESSION_SECRET",
    #   SESSION_SECRET) and monkeypatch.delenv("HIVEWISE_OIDC_CLIENT_SECRET", raising=False), as the conftest's `ctx`
    #   does; kb_dir's kb.toml gains [slack] app = true and an https public_url
    # the worker side first, before anything is patched, with HIVEWISE_SLACK_SIGNING_SECRET unset:
    #   ServerContext.open(kb_dir, http=httpx.Client(transport=issuer.transport()), clock=clock, store=store) opens, and
    #   its slack is None; it is not closed (the store fixture closes the store)
    # then both variables set to synthetic values; opened = ServerContext.open(kb_dir, http=..., clock=clock, store=store),
    #   and ServerContext.open patched (classmethod) to return it, as
    #   test_run_binds_the_resolved_address_once_and_closes_the_store does
    # hivewise_server.slack.app.open_slack patched to return FakeSlack().client(); SlackApp.close patched to record its call
    # main.run(kb_dir): the app it served has app.state.ctx.slack a SlackApp; after main.run returns, the record holds one call
    # with HIVEWISE_SLACK_SIGNING_SECRET unset: main.run raises ConfigError("HIVEWISE_SLACK_SIGNING_SECRET is not set"),
    #   uvicorn.run was not called, and the context was closed

# server/tests/test_slack_requests.py   (continued)
def test_a_person_caller_is_the_person_and_never_an_admin(ctx, seeded):
    # person_caller(ctx, "p0"): is_human, person_id "p0", admin False, reader.scopes == team_graph().reader("p0").scopes
    # person_caller(ctx, "p1", only_scope="team:platform").reader.scopes == frozenset({"team:platform"})
    # person_caller(ctx, "p2", only_scope="team:platform") raises Forbidden; person_caller(ctx, "nobody") raises Unauthenticated

def test_no_secret_reaches_a_log_or_an_answer(client, ctx, slack, clock, recorded, caplog):
    # after one refused and one accepted request on each route, with caplog at DEBUG:
    # leaked = any(secret in text for secret in (SIGNING_SECRET, FakeSlack.token) for text in (caplog.text, *bodies as text))
    # assert not leaked
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `ModuleNotFoundError: No module named 'hivewise_server.slack'`.

- [ ] **Step 3: Implement**

`first_delivery` keeps an `OrderedDict` and drops its oldest entry past `SEEN_EVENTS`. Each reader validates with `re.fullmatch` and returns None on any `ValueError`, `RecursionError` or wrong type. The three handlers share one private `async def _slack_body(request) -> tuple[ServerContext, SlackApp, bytes] | Response`.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "feat(slack): the app's three routes, verified by signature and timestamp before anything is read"
```

### Task 6: A member links their own Slack account

M4c-1's decision stands: the proof is a short-lived code shown on a signed-in page and typed into Slack. The page proves the person, and Slack's signature proves the Slack user who typed it.

**Files:**
- Create: `server/hivewise_server/slack/link.py`
- Modify: `server/hivewise_server/session.py` (`Purpose` gains `"slack"`), `server/hivewise_server/routes/slack.py`, `server/hivewise_server/testing.py`
- Test: `server/tests/test_slack_link.py`

**Interfaces:**
- Consumes: Task 5's `SlackApp`, `read_command`, `Command`, `same_workspace`, `ephemeral`, the texts `LINKED`, `CODE_REFUSED`, `LINKED_ELSEWHERE`, `with_slack`, `slack_post`. As built: `session.seal(payload, *, secret, now, ttl, purpose) -> str`; `session.unseal(text, *, secret, now, purpose) -> dict[str, Any] | None`; `identities.link_slack(person: Person, others: Sequence[Person], slack_user_id: str, *, now: datetime) -> tuple[Person, list[Person]]` (`ValueError("slack_user_id is linked to another person")`); `identities.slack_address(person) -> str | None`; `principals.session_person(request, ctx) -> Person | None`; `Store.query_audit(*, item_id: str | None = None, since: datetime | None = None) -> list[AuditEvent]` (every row whose `time >= since`; `AuditEvent.action`, `.related_id`); `routes.PAGE_CSP_HEADERS`; `routes.enrol._escape`; the page pattern of `routes.cli.cli_page`.
- Produces:
  - `slack.link.SLACK_CODE_TTL = timedelta(minutes=10)`.
  - `slack.link.issue_code(ctx: ServerContext, person: Person) -> str`: `seal({"person_id": person.person_id, "sid": person.identities.slack_user_id or "", "at": <slack_linked_at.isoformat() or "">, "iat": now.isoformat()}, ..., now=now, ttl=SLACK_CODE_TTL, purpose="slack")`, `now` one `ctx.clock()` read. `iat` is the issue time, sealed; it is never derived from `exp`.
  - `slack.link.LINK_CHANGES = frozenset({"link_slack", "unlink_slack", "update_person"})`: the audit actions that can change a person's Slack link, each with `related_id` the changed person. `link_slack` is `redeem_code`'s own; `unlink_slack` is written by `redeem_code` and by `routes.persons._update` on a person whose claim a link cleared; `update_person` is every PATCH /v1/persons/{id} (`routes.persons._put`), an admin's link or clear and the person's own claim or clear included. An `update_person` row names no field, so every one counts. `hivewise_core.identities.link_slack` is pure and writes no row.
  - `slack.link.Redeemed`, a frozen model: `outcome: Literal["linked", "refused", "taken"]`, `person_id: str | None = None`.
  - `slack.link.redeem_code(ctx: ServerContext, code: str, slack_user: str) -> Redeemed`: `refused` for a code that is not ASCII, does not unseal for the purpose `slack`, names fields of another type (an `iat` that `datetime.fromisoformat` does not read as an aware time included), names a person no longer stored, whose `sid` and `at` are not that person's stored Slack id and link time now, or whose `at` is not empty and equals `ctx.clock()`'s ISO time (a code redeemed at the instant of the link it seals could be redeemed again). Otherwise, in one `store.batch()` that reads every person again: the `sid` and `at` comparison is made again on the re-read person, and a mismatch is `refused` with nothing written; then `ctx.store.query_audit(since=<iat>)` is read, and any row whose `action` is in `LINK_CHANGES` and whose `related_id` is the code's person is `refused` with nothing written (the person's link changed at or after the code was issued, even if it has since returned to the state the code seals; ruling R5-2); then `link_slack(person, others, slack_user, now=now)`; its `ValueError` is `taken`, nothing written; else the linked person is stored with `slack_linked_at = now` whatever `link_slack` kept (a redemption always moves the link time, even when the id is unchanged, so the code is dead after one use), and audited `link_slack` (actor and `related_id` the person), and each person it cleared is stored and audited `unlink_slack` (actor the linking person, `related_id` the cleared one). `now` is one `ctx.clock()` read at the start. A `refused` is audited `refused_link_slack` as `anonymous` and a `taken` as the code's person, each outside any batch, with no part of the code or the Slack id.
  - `GET /slack/link` (`routes.slack.link_page`): 404 when `ctx.slack` is None; 400 `{"error": "session_only"}` for a request carrying an `Authorization` header, the cookie unread; a 302 to `/auth/login?next=%2Fslack%2Flink` without a session; else an HTML page, with `PAGE_CSP_HEADERS` and `Cache-Control: no-store`, audited `issue_slack_code` for the person. Every value is escaped. The page holds exactly these lines of text: `Link your Slack account`; `signed in as {name} ({person_id})`; `linked Slack account: {slack_address(person)} since {slack_linked_at, ISO}` or, when `slack_address(person)` is None (no id, or an id only claimed), `linked Slack account: none`; `Your link code, valid for 10 minutes: <code id="slack-code">{code}</code>`; `in Slack, type: {command} link {code}`; `if you did not open this page to link Slack, close it`.
  - `slack.link.redeemed_text(ctx: ServerContext, redeemed: Redeemed) -> str`: `linked` → `LINKED.format(person_id=...)`; `taken` → `LINKED_ELSEWHERE`; `refused` → `CODE_REFUSED.format(url=ctx.public_url)`.
  - `/slack/commands`: a command from the same workspace whose cleaned text's (`one_line_safe(command.text)`) first word, casefolded, is `link` answers in the response. With exactly one more word of the cleaned text, `ephemeral(redeemed_text(ctx, redeem_code(ctx, <it>, command.user_id)))`. Any other number of words: the route itself audits `refused_link_slack` (actor `anonymous`, no ids), outside any batch, and answers `ephemeral(CODE_REFUSED.format(url=...))`; `redeem_code` is not called.
  - `hivewise_server.testing.SLACK_CODE = re.compile(r'id="slack-code">([^<]+)<')` and `slack_code(client: TestClient) -> str`: GET `/slack/link` with the client's session, asserting 200 by a bare boolean, and the code it shows.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_link.py
# linked_text(person_id) = f"Linked. Hivewise now answers this Slack account as person {person_id}."
# REFUSED_TEXT = "That code was not accepted. Open https://testserver/slack/link for a new one."
# link(client, clock, code, user) = slack_post(client, "/slack/commands", command_body(f"link {code}", user=user), at=clock.now).json()["text"]

def test_the_link_page_shows_a_code_to_the_signed_in_person_only(client, ctx, store, slack, signed_in):
    with_slack(ctx, slack)
    # no session: 302, Location "/auth/login?next=%2Fslack%2Flink"
    # with an Authorization header: (400, {"error": "session_only"})
    # signed in: 200, Content-Security-Policy == PAGE_CSP, Cache-Control == "no-store", SLACK_CODE finds one code,
    #   the page holds "linked Slack account: none" and "in Slack, type: /kb link "
    # the last audit row: action "issue_slack_code", actor the person
    # ctx.slack = None: 404

def test_typing_the_code_in_slack_links_the_typist(client, ctx, store, slack, signed_in, clock):
    with_slack(ctx, slack); carol = signed_in("sub-carol", name="Carol")
    code = slack_code(client)
    assert link(client, clock, code, "U3") == linked_text(carol.person_id)
    stored = store.get_person(carol.person_id)
    assert slack_address(stored) == "U3" and stored.identities.slack_linked_at == clock.now
    # the last audit row: action "link_slack", actor and related_id carol's id
    # GET /slack/link now holds "linked Slack account: U3 since "
    # after clock.tick(minutes=1), a new code from carol's page: slack_post(client, "/slack/commands",
    #   command_body("Link " + code, user="U3"), at=clock.now).json()["text"] == linked_text(carol.person_id)
    #   (redeemed, not asked: a question would answer LOOKING)
    # after another clock.tick(minutes=1), a new code: command_body(chr(0x200B) + "link " + code, user="U3") answers
    #   linked_text(carol.person_id), not LOOKING (the first word is taken from the cleaned text)

def test_a_code_links_once(client, ctx, store, slack, signed_in, clock):
    # after carol's code linked U3: the same code typed by U9 is REFUSED_TEXT, and typed again by U3 is REFUSED_TEXT;
    # carol's stored Slack id is still U3, and no stored person holds U9
    # carol already holding U3 linked (addressed(store, carol.person_id, slack="U3"), at T0): after
    #   clock.tick(minutes=1), a new code from her page typed as U3 is linked_text(carol.person_id) and her stored
    #   slack_linked_at == clock.now; the same code then typed by U9 is REFUSED_TEXT, and carol still holds U3
    # a code issued and typed at the instant of the link it seals (no tick after carol's link) is REFUSED_TEXT
    # carol, with no Slack id, redeems her code as U3; root then PATCHes her slack_user_id to null: the same code
    #   typed by U9 is REFUSED_TEXT, carol's slack_user_id is None, no stored person holds U9, and the last audit row is
    #   "refused_link_slack" as "anonymous"
    # carol, with no Slack id, has a code issued; root PATCHes her slack_user_id to "U5" (an admin's link), then to null:
    #   the code typed by U9 is REFUSED_TEXT, carol's slack_user_id is None, and no stored person holds U9

def test_a_code_that_is_not_one_is_refused_alike(client, ctx, store, slack, signed_in, clock):
    # each is REFUSED_TEXT, writes no person, and audits "refused_link_slack" as "anonymous":
    #   a code typed after clock.tick(minutes=11); a CLI code (GET /auth/cli's); a session cookie's value; "abc";
    #   "é"; a code whose person an admin gave another Slack id since (PATCH /v1/persons/{id}); a code sealed by
    #   session.seal({"person_id": "p-none", "sid": "", "at": "", "iat": clock.now.isoformat()}, secret=SESSION_SECRET.encode(), now=clock.now,
    #   ttl=SLACK_CODE_TTL, purpose="slack"), naming no stored person; "link" alone; "link a b"

def test_a_slack_account_linked_to_another_person_is_refused(client, ctx, store, slack, signed_in, clock):
    # alice linked U1 with her own code; carol's code typed by U1 ==
    #   "This Slack account is linked to another person; an admin can change that."
    # alice still holds U1 linked, carol holds no Slack id; the last audit row is "refused_link_slack", actor carol

def test_linking_clears_the_id_where_others_only_claim_it(client, ctx, store, slack, signed_in, clock):
    # bob PATCHed his own slack_user_id to "U3" (a claim); carol's code typed by U3 links carol;
    # bob's slack_user_id is None; the audit holds "unlink_slack" with actor carol and related_id bob

def test_a_person_links_again_from_another_account(client, ctx, store, slack, signed_in, clock):
    # carol linked U3; after clock.tick(minutes=1), a new code from her page typed by U9 links U9: slack_address(carol) == "U9"

def test_the_code_reaches_no_log_audit_row_or_slack_answer(client, ctx, store, slack, signed_in, clock, caplog):
    # after a linking, a refused use and a taken use, with caplog at DEBUG, keeping the httpx.Response of each
    #   slack_post to /slack/commands (never GET /slack/link's page, which shows the code, nor any request body):
    # texts = [caplog.text] + each audit row as JSON + each kept response.content.decode() + json.dumps(form) for each form in slack.calls
    leaked = any(code in text for code in codes for text in texts)   # codes: every code used
    assert not leaked
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: `GET /slack/link` is 404 where 200 is expected.

- [ ] **Step 3: Implement**

`redeem_code` reads the persons and the audit rows since `iat` inside its batch, as `routes.persons._fresh` reads the persons. A test that PATCHes a person and then issues their code on the frozen clock ticks between the two, since a row at `iat` itself spends the code.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "feat(slack): a member links their own Slack account with a code from the signed-in page"
```

### Task 7: A slash command is answered, privately, as the linked person

**Files:**
- Create: `server/hivewise_server/slack/answering.py`
- Modify: `server/hivewise_server/slack/replies.py`, `server/hivewise_server/routes/slack.py`, `server/hivewise_server/testing.py` (`slack_facts`, `link_team` and the three fact texts)
- Test: `server/tests/test_slack_answers.py`

**Interfaces:**
- Consumes: Task 3's `text_section`; Task 5's `SlackApp`, `person_caller`, `background`, `ephemeral`, `usage`, `not_linked`, the fixed texts. As built: `identities.person_for_slack_user(persons: Sequence[Person], slack_user_id: str) -> Person | None`; `handlers.answer(ctx: ServerContext, caller: Caller, args: AnswerArgs) -> Answer`; `AnswerArgs(question: str, scope: str | None = None, as_of=None, k: int = 5)`; `serving.Answer(status: Literal["answered", "unknown", "disputed", "unavailable"], answer: str | None, confidence, suggestion: str | None, citations: list[Citation])`; `Citation(id, claim, kind, status, scope, project, topics, flags, valid_from, sources: list[CitationSource], answers)`; `CitationSource(type, link, excerpt, captured_at)`; `notifier.UNSENDABLE_FLAGS`; `questions.QUESTION_MAX = 500`; `slack_escape`; `transports.slack.TEXT_LIMIT`; `sanitize.one_line_safe`; `SlackClient.call`; `SlackError.method`, `.error`.
- Produces:
  - `slack.replies.SlackMessage`, a frozen model: `text: str` (already escaped, the fallback Slack shows in notifications), `blocks: list[dict[str, Any]]` (always at least the text's `plain_text` section). `chat.postEphemeral` takes no `mrkdwn` and no unfurl argument, so the block is what keeps every reply literal.
  - `slack.replies.plain(text: str) -> SlackMessage`: `escaped = slack_escape(text, limit=TEXT_LIMIT)`; `SlackMessage(text=escaped, blocks=[text_section("hw:reply:text", escaped)])`.
  - `slack.replies.params(message: SlackMessage) -> dict[str, str]`: `text`, `mrkdwn="false"`, `parse="none"`, `unfurl_links="false"`, `unfurl_media="false"`, and `blocks` as JSON.
  - `slack.replies.ask_value(question: str, scope: str | None) -> str`: compact JSON `{"k": "ask", "t": question, "s": scope or ""}` (`ensure_ascii=False`).
  - `slack.replies.AskButton`, a frozen model (`question: str`, `scope: str | None`), and `read_ask(value: str) -> AskButton | None`: None unless the value is a JSON object of exactly the keys `k`, `t` and `s`, each a string, `k == "ask"`, `t` of 1 to `QUESTION_MAX` characters and `s` of at most 96 (a team or org id holds up to 80, `routes/persons.py` `TEXT_LIMIT`, and `[slack.channels]` takes no longer value); an empty `s` is `scope=None`.
  - `slack.replies.answer_message(answer: Answer, *, question: str, ask_scope: str | None) -> SlackMessage`. Its lines: first `FLAGGED_ANSWER` when any of the first five citations has flags meeting `UNSENDABLE_FLAGS`; else `answer.answer` when answered; `UNKNOWN` when the status is `unknown` and there is no citation; else `answer.suggestion`. Then, with citations, the line `Sources:` and, for each of the first five, `[n] {claim} ({first source's type}, {its captured_at date, YYYY-MM-DD}, {id})`, or `[n] flagged; find it with kb search. ({id})` for one whose flags meet `UNSENDABLE_FLAGS`. The text is the lines joined by `\n` through `slack_escape(..., limit=TEXT_LIMIT)`. The blocks are always `text_section("hw:reply:text", text)`; when the status is `unknown`, it is followed by an `actions` block `hw:ask:a0` with one button, `action_id` `hw_ask`, `text` a `plain_text` `ASK_LABEL`, `value` `ask_value(question, ask_scope)`.
  - `slack.replies.Sent`, a frozen model: `post: str | None`, the `"<channel>:<ts>"` of a message Slack keeps (from `chat.postMessage`'s answer, its `channel` and `ts`), None for an ephemeral.
  - `slack.replies.post_private(app: SlackApp, *, user: str, channel: str, message: SlackMessage) -> Sent | None`: None when Slack took nothing. A channel id starting with `D` goes straight to the direct message. Otherwise `chat.postEphemeral(channel=channel, user=user, **params(message))`, answering `Sent(post=None)`; on any `SlackError`, the direct message: `conversations.open(users=user)`, then `chat.postMessage(channel=<its channel.id>, **params(message))`, answering `Sent(post=f"{answer['channel']}:{answer['ts']}")` from that `chat.postMessage` answer: the direct message's id, never the `channel` argument. A failed direct message is logged `slack <method>: <word>` at WARNING and answers None. It never raises.
  - `slack.answering.SLACK_ANSWER = "slack_answer"`, `SLACK_DISPUTED = "slack_disputed"`; `record_answer(ctx: ServerContext, answer: Answer, *, person_id: str, sent: Sent) -> None`: for an `answered` or `disputed` answer, one audit row per citation shown (the first five): `action` `SLACK_ANSWER` for `answered` and `SLACK_DISPUTED` for `disputed`, `item_id` the citation's id, `actor` the person, `related_id=sent.post`.
  - `slack.answering.answer_privately(ctx: ServerContext, app: SlackApp, *, person_id: str, slack_user: str, channel: str, question: str) -> None`: `caller = person_caller(ctx, person_id)`; `handlers.answer(ctx, caller, AnswerArgs(question=question))` inside `caller.acting(ctx.store)`; `post_private(...)` of `answer_message(answer, question=question, ask_scope=None)` outside it; `record_answer(..., sent=<it>)` only when `post_private` answered a `Sent`.
  - `/slack/commands`, for a command from the same workspace, in this order: text holding U+0000 → `ephemeral(UNUSABLE)`; `question = one_line_safe(command.text)`, from which every later decision is taken; its first word, casefolded, `link` → Task 6's branch; `question` empty or its first word, casefolded, `help` → `ephemeral(usage(...))`; `person_for_slack_user(ctx.store.list_persons(), command.user_id)` None → `ephemeral(not_linked(...))`; `question` more than `QUESTION_MAX` characters → `ephemeral(TOO_LONG)`; else `ephemeral(LOOKING)` with `background(reporting(app, user=command.user_id, channel=command.channel_id, job=lambda: answer_privately(...)))`.
  - `routes.slack.reporting(app: SlackApp, *, user: str, channel: str, job: Callable[[], None]) -> Callable[[], None]`: a job that runs `job`, and on any `Exception` sends `post_private(app, user=user, channel=channel, message=plain(FAILED))` and raises it again, so `background` logs its type. Every job Tasks 7 to 9 hand to `background` is wrapped in it.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_answers.py
# hivewise_server.testing (added by this task), shared with Tasks 8 to 10:
#   PLATFORM_FACT = "The cache TTL is 60 seconds."                    team:platform, by alice
#   ALICE_FACT = "The scratch bucket holds runbook drafts."           person:p1, by alice
#   HOSTILE_FACT = "The pager rota <!channel> is *bold* <https://evil.test|the wiki> & more."   team:platform
#   slack_facts(store) -> dict[str, Item]: the three, each active, made with make_item and inserted, under the keys
#     "platform", "alice" and "hostile". None shares a content word with a seeded claim, so no seeded dispute outranks one.
#   link_team(store) -> None: addressed(store, "p1", slack="U1"), ("p2", "U2") and ("p3", "U3")
# asked(client, clock, text, user, channel="C0PLATFORM") = slack_post(client, "/slack/commands",
#   command_body(text, user=user, channel=channel), at=clock.now)

def test_a_slash_command_is_answered_privately_as_the_linked_person(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack); link_team(store); platform_fact = slack_facts(store)["platform"]
    slack.join("C0PLATFORM", "U1", "U3", "U0BOT")
    response = asked(client, clock, "What is the cache TTL?", "U3")
    looking = "Looking in the knowledge base…"
    assert response.json() == {"response_type": "ephemeral", "text": looking,
                               "blocks": [text_section("hw:reply:text", looking)]}
    [reply] = slack.ephemeral
    assert (reply.channel, reply.params["user"]) == ("C0PLATFORM", "U3")
    assert (reply.params["mrkdwn"], reply.params["parse"]) == ("false", "none")
    assert json.loads(reply.params["blocks"]) == [text_section("hw:reply:text", reply.params["text"])]
    lines = reply.params["text"].split("\n")
    assert lines[0] == PLATFORM_FACT and lines[1] == "Sources:"
    assert lines[2] == f"[1] {PLATFORM_FACT} (session, {T0:%Y-%m-%d}, {platform_fact.core.id})"   # make_item's source
    assert slack.posted == []                      # nothing in the channel
    rows = [r for r in store.query_audit() if r.action == "slack_answer"]
    assert [(r.item_id, r.actor, r.related_id) for r in rows] == [(platform_fact.core.id, "p3", None)]   # ephemeral: not kept

def test_the_answer_is_what_the_asker_alone_can_read(client, ctx, store, seeded, slack, clock):
    # alice (U1) asking "What does the scratch bucket hold?" is answered ALICE_FACT;
    # carol (U3) asking the same gets "Nothing in the knowledge base answers this." and no line holding ALICE_FACT

def test_an_unlinked_slack_user_is_told_how_to_link_and_nothing_else(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack); spy = RecordingCompleter(ctx.answerer); ctx.answerer = spy
    # U9 (linked to no one), and U4 after dave PATCHed his own slack_user_id to "U4" (a claim), each asking the
    # platform question: NOT_LINKED_SENT = ("Your Slack account is not linked to Hivewise. Open "
    #   "https://testserver/slack/link signed in, then type /kb link &lt;code&gt; here."), and JSON ==
    #   {"response_type": "ephemeral", "text": NOT_LINKED_SENT, "blocks": [text_section("hw:reply:text", NOT_LINKED_SENT)]}
    # slack.calls == [] (with_slack warmed the identity) and spy.prompts == [] and no audit row was added

def test_unknown_offers_ask_the_team(client, ctx, store, seeded, slack, clock):
    # carol asks "Who owns the billing dashboards?": the one ephemeral's text is "Nothing in the knowledge base answers this."
    # blocks = json.loads(reply.params["blocks"]); blocks[0] == text_section("hw:reply:text", reply.params["text"])
    # [button] = blocks[1]["elements"]; button["action_id"] == "hw_ask"; button["text"] == {"type": "plain_text", "text": "Ask the team"}
    # read_ask(button["value"]) == AskButton(question="Who owns the billing dashboards?", scope=None)
    # no "slack_answer" audit row

def test_item_text_is_literal_in_a_reply(client, ctx, store, seeded, slack, clock):
    # carol asks "Who is on the pager rota?": the reply's text holds "&lt;!channel&gt;", "*bold*",
    # "&lt;https://evil.test|the wiki&gt;" and "&amp;", and holds no "<"; mrkdwn is "false" and parse "none"
    # json.loads(reply.params["blocks"])[0]["text"]["type"] == "plain_text", for the ephemeral reply and, with
    # slack.fail["chat.postEphemeral"] = [an answer {"ok": false, "error": "user_not_in_channel"}], for the direct message

@pytest.mark.parametrize("flag", [INJECTION_SUSPECT, "key_compromised"])
def test_an_answer_resting_on_a_flagged_item_never_quotes_it(client, ctx, store, seeded, slack, clock, flag):
    # an active team:platform item, claim "The deploy freeze starts at 16:00.", made with
    #   make_item(claim="The deploy freeze starts at 16:00.").replace(flags=[flag]) and inserted; carol asks "When does the deploy freeze start?" (OfflineCompleter quotes the first citation)
    # quoted = "deploy freeze starts" in reply.params["text"] or "deploy freeze starts" in reply.params["blocks"]; assert not quoted
    # lines[0] == "The answer rests on a flagged item; read it with kb search."
    # lines[2] == f"[1] flagged; find it with kb search. ({item.core.id})"

def test_a_question_too_long_or_holding_nul_is_refused_at_once(client, ctx, store, seeded, slack, clock):
    # each response is ephemeral(<its text>)'s JSON: the text and its one plain_text block
    # 501 characters: text "Ask in at most 500 characters."; 500 characters: "Looking in the knowledge base…"
    # "a\x00b": "That text cannot be used."; in both refusals slack.calls == [] (with_slack warmed the identity)
    # the text chr(0x200B) answers the usage text, with slack.calls == []

def test_ephemeral_falls_back_to_a_direct_message(client, ctx, store, seeded, slack, clock):
    # slack.fail["chat.postEphemeral"] = [an answer {"ok": false, "error": "user_not_in_channel"}]
    # the calls are chat.postEphemeral, conversations.open with users "U3", chat.postMessage; slack.posted[-1].channel
    # is the conversation of ["U3"]; its text's first line is PLATFORM_FACT; the "slack_answer" row is written with
    #   related_id f"{slack.posted[-1].channel}:{slack.posted[-1].ts}"
    # a command from channel "D0A1" makes no chat.postEphemeral call at all

def test_a_slack_outage_after_the_acknowledgement_loses_only_the_reply(client, ctx, store, seeded, slack, clock, caplog):
    # slack.fail: exactly one httpx.ConnectTimeout each for chat.postEphemeral and conversations.open
    # the command still answered 200 "Looking…"; slack.ephemeral == slack.posted == []; no "slack_answer" row
    # caplog holds "slack conversations.open: ConnectTimeout"; FAILED was not sent (post_private never raises, and
    #   FAILED is sent only when the job raises); the next command, with nothing failing, is answered
    # leaked = FakeSlack.token in caplog.text or SIGNING_SECRET in caplog.text; assert not leaked

def test_a_job_that_raises_is_reported_as_failed(client, ctx, store, seeded, slack, clock, caplog, monkeypatch):
    # handlers.answer patched to raise RuntimeError: the command still answered 200 "Looking…";
    # the one ephemeral to U3 is plain(FAILED)'s text, "Something went wrong; nothing was changed.";
    # caplog holds "slack job failed: RuntimeError" at ERROR; no "slack_answer" row

def test_a_model_outage_is_reported_not_raised(client, ctx, store, seeded, slack, clock):
    # ctx.answerer = a completer whose complete_json raises HivewiseError("down")
    # the reply's first line is serving's "Synthesised answers are unavailable: the answer model could not be reached. "
    #   "The citations are the search results for the question."; its "Sources:" list holds PLATFORM_FACT; no "slack_answer" row

def test_ask_values_round_trip_and_nothing_else_reads(question="Who owns it?"):
    # read_ask(ask_value(question, "team:platform")) == AskButton(question=question, scope="team:platform")
    # read_ask(ask_value(question, "team:" + "x" * 91)).scope == "team:" + "x" * 91   # 96 characters
    # read_ask is None for "", "[]", '{"k":"ask","t":""}', a "t" of 501 characters, an "s" of 97 characters, an extra key,
    #   and action_value(<an Action>)
    # len(ask_value('"' * 500, "team:" + "x" * 91)) <= 2000   # Slack's limit on a button's value
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `ModuleNotFoundError: No module named 'hivewise_server.slack.answering'`.

- [ ] **Step 3: Implement**

The audit rows are written with `ingest_context.audit`, outside the acting block and outside any batch.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "feat(slack): a slash command is answered privately as the linked person, with Ask the team on unknown"
```

### Task 8: A mention, and the channel rule

**Files:**
- Modify: `server/hivewise_server/slack/answering.py`, `server/hivewise_server/slack/replies.py`, `server/hivewise_server/routes/slack.py`
- Test: `server/tests/test_slack_mentions.py`

**Interfaces:**
- Consumes: Task 2's `SlackClient.strings`, `FakeSlack.channel_info`, `PRIVATE_UNSHARED`; Task 5's `Mention`, `read_event`, `SlackApp.first_delivery`, `same_workspace`, `person_caller`, `background`, `usage`, `not_linked`, `mention_link`, `code_seen`, `FAILED`; Task 6's `slack_code`, `redeem_code`, `redeemed_text`; Task 7's `answer_privately`, `answer_message`, `post_private`, `record_answer`, `Sent`, `plain`, `params`, `reporting`. As built: `hivewise_connectors.slack_channel.slack_plain(text: str) -> str` (a user mention becomes `[REDACTED:name]`, entities are unescaped); `ScopeGraph.can_read(person_id: str, scope: str) -> bool`; `ctx.graph()`; `handlers.answer`.
- Produces:
  - `slack.answering.MEMBER_PAGES = 5` and `MEMBERS_PER_PAGE = 200`: a channel of more than 1,000 members is never answered in a thread.
  - `slack.answering.BOT_MENTION = re.compile(r"<@([UW][A-Z0-9]{1,20})(?:\|[^<>|]*)?>")`.
  - `slack.answering.mention_question(text: str, *, bot_user: str) -> str`: `text` with every `BOT_MENTION` match whose id is `bot_user` removed, then `slack_plain`, then `one_line_safe`.
  - `slack.answering.thread_scope(ctx: ServerContext, app: SlackApp, *, channel: str, asker: str) -> str | None`: None unless `app.config.channels` maps `channel`. Then `app.client.call("conversations.info", channel=channel)`: None unless its `channel` is an object in which `is_private` is present and exactly `True` (a public channel is read by the whole workspace; ruling R5-1), and `is_shared`, `is_ext_shared`, `is_org_shared` and `is_pending_ext_shared` are each present and exactly `False`; a `SlackError` is None. Then it lists `app.client.strings("conversations.members", "members", channel=channel, limit=MEMBERS_PER_PAGE, max_pages=MEMBER_PAGES)`; a `SlackError` (`too_many_pages` included) is None. Reading the persons and the graph once, now: every listed id other than `app.client.identity().user_id` must be `person_for_slack_user`'s person who `can_read` the mapped scope, and so must `asker` (a person id); else None. Otherwise the mapped scope.
  - `slack.replies.post_thread(app: SlackApp, *, channel: str, thread_ts: str, message: SlackMessage) -> Sent | None`: `chat.postMessage(channel=channel, thread_ts=thread_ts, **params(message))`, answering `Sent(post=f"{channel}:{ts}")` from its answer; a `SlackError` is logged `slack chat.postMessage: <word>` at WARNING and answers None.
  - `slack.answering.answer_mention(ctx: ServerContext, app: SlackApp, mention: Mention) -> None`, in this order:
    1. `mention.user == app.client.identity().user_id` → return.
    2. Text holding U+0000 → `plain(UNUSABLE)`, private, return. `question = mention_question(...)`. Its first word, casefolded, `link`, before any check of the link: with exactly one more word, `redeem_code(ctx, <it>, mention.user)` and `plain(redeemed_text(ctx, <its Redeemed>) + " " + code_seen(ctx, app))`; with any other number of words, `plain(mention_link(...))`, no redemption and no audit row. Either is private, `handlers.answer` is not called, and the code reaches no log, prompt or audit row; return.
    3. No linked person → `post_private(..., plain(not_linked(...)))`, return.
    4. Empty, or its first word, casefolded, `help` → `plain(usage(...))`; over `QUESTION_MAX` → `plain(TOO_LONG)`; each private, then return.
    5. `scope = thread_scope(...)`. None → `answer_privately(...)`, return. This check only spares the scoped `kb_answer` call when the channel already fails; step 7's decides.
    6. `caller = person_caller(ctx, person_id, only_scope=scope)`; `answer = handlers.answer(ctx, caller, AnswerArgs(question=question, scope=scope))` in its acting block.
    7. `answered` or `disputed` → `message = answer_message(answer, question=question, ask_scope=scope)`; right before sending, `thread_scope(ctx, app, channel=mention.channel, asker=person_id)` again. Only when it returns `scope` again: `post_thread(channel=mention.channel, thread_ts=mention.thread_ts or mention.ts, message=message)`, then `record_answer(..., sent=<its Sent>)` when it answered one. When the second check returns anything else, or `post_thread` answered None, the same message through `post_private`, and `record_answer` with that `Sent` when there is one.
    8. Any other status → `post_private` of `answer_message(answer, question=question, ask_scope=scope)`.
  - `/slack/events`: a `Mention` from the same workspace whose `app.first_delivery(mention.event_id)` is true is acknowledged 200 with `background(reporting(app, user=mention.user, channel=mention.channel, job=lambda: answer_mention(ctx, app, mention)))`; a repeat, or another workspace's, is acknowledged and nothing runs. The retry headers are not read.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_mentions.py   (PLATFORM_FACT, slack_facts and link_team are Task 7's, in hivewise_server.testing)
# mentioned(client, clock, text, user, channel="C0PLATFORM", ts="1700000000.000001", event_id=None, **kw) =
#   slack_post(client, "/slack/events", mention_body(text, user=user, channel=channel, ts=ts,
#   event_id=event_id or f"EvM{next(EVENT_IDS):04d}", **kw), at=clock.now)
#   EVENT_IDS = itertools.count(1), local to the module: every mention is a fresh event unless the test names its id
# everyone(slack): slack.join("C0PLATFORM", "U1", "U3", "U0BOT")   # alice and carol, both readers of team:platform

def test_a_mention_where_every_member_reads_the_scope_is_answered_in_the_thread(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack); link_team(store); facts = slack_facts(store); everyone(slack)
    response = mentioned(client, clock, "<@U0BOT> What is the cache TTL?", "U3")
    assert (response.status_code, response.content) == (200, b"")
    [reply] = slack.posted
    assert (reply.channel, reply.params["thread_ts"]) == ("C0PLATFORM", "1700000000.000001")
    assert reply.params["text"].split("\n")[0] == PLATFORM_FACT and slack.ephemeral == []
    assert (reply.params["mrkdwn"], reply.params["parse"]) == ("false", "none")
    assert json.loads(reply.params["blocks"])[0]["text"]["type"] == "plain_text"
    # a mention with thread_ts="1700000000.000000" is answered with that thread_ts
    # the "slack_answer" rows name facts["platform"] with actor "p3" and related_id f"C0PLATFORM:{reply.ts}"

def test_the_thread_answer_comes_from_a_call_scoped_to_the_channel(client, ctx, store, seeded, slack, clock, monkeypatch):
    # handlers.answer wrapped to record (caller.reader.scopes, args.scope):
    # in the mapped channel with everyone a reader: [(frozenset({"team:platform"}), "team:platform")]
    # in C0RANDOM: [(team_graph().reader("p3").scopes, None)]

def test_a_mention_in_an_unmapped_channel_is_answered_privately(client, ctx, store, seeded, slack, clock):
    # channel C0RANDOM with U3 and U0BOT joined: one ephemeral to U3 there, slack.posted == []

@pytest.mark.parametrize("member", ["unlinked", "claimed_only", "reader_of_another_team", "in_no_team", "another_bot"])
def test_one_member_who_may_not_read_the_scope_makes_the_reply_private(client, ctx, store, seeded, slack, clock, member):
    # everyone(slack), then one more member joins: U9 (linked to no one); U4 after dave only claimed it; U2 (bob,
    # team:finance, linked); U4 linked to dave (no team); a bot user "U8" added with is_bot=True
    # the reply is one ephemeral to U3 and slack.posted == []; with that member gone again, the next mention
    # is answered in the thread: the rule is checked at every reply

def test_members_that_cannot_be_listed_make_the_reply_private(client, ctx, store, seeded, slack, clock):
    # slack.fail["conversations.members"] = [{"ok": false, "error": "fetch_members_failed"}]: private
    # slack.members["C0PLATFORM"] = ["U1", "U3"] * 500 + ["U0BOT"] (1,001 ids, each a linked reader of team:platform
    #   or the bot), after slack.calls.clear(): private (too_many_pages); [m for m, _ in slack.calls].count("conversations.members") == MEMBER_PAGES,
    #   each of those calls with form["limit"] == "200"
    # slack.members["C0PLATFORM"] = ["U1", "U3"] * 499 + ["U3", "U0BOT"] (exactly 1,000): the next mention
    #   is answered in the thread

@pytest.mark.parametrize("sharing", ["is_shared", "is_ext_shared", "is_org_shared", "is_pending_ext_shared",
                                     "flags_absent", "info_fails", "public", "private_absent"])
def test_a_shared_channel_is_never_answered_in_the_thread(client, ctx, store, seeded, slack, clock, sharing):
    # everyone(slack); slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, sharing: True} (for a flag name),
    #   {} ("flags_absent"), {**PRIVATE_UNSHARED, "is_private": False} ("public"), PRIVATE_UNSHARED without its
    #   "is_private" key ("private_absent"), or slack.fail["conversations.info"] = [{"ok": false, "error": "channel_not_found"}]
    # carol's mention: one ephemeral to U3, slack.posted == []; with PRIVATE_UNSHARED again, the next mention
    #   is answered in the thread

def test_an_unknown_scoped_answer_is_private_and_asks_in_that_scope(client, ctx, store, seeded, slack, clock):
    # everyone(slack); "<@U0BOT> Who owns the billing dashboards?": one ephemeral, UNKNOWN, slack.posted == []
    # read_ask(<its button's value>) == AskButton(question="Who owns the billing dashboards?", scope="team:platform")

def test_a_member_who_joins_while_the_answer_is_written_makes_it_private(client, ctx, store, seeded, slack, clock, monkeypatch):
    # everyone(slack); handlers.answer wrapped so that, before it returns, slack.join("C0PLATFORM", "U9") runs
    # after slack.calls.clear(), carol's mention: the reply is one ephemeral to U3, slack.posted == [],
    #   and [m for m, _ in slack.calls].count("conversations.members") == 2

def test_a_thread_reply_slack_refuses_is_sent_privately(client, ctx, store, seeded, slack, clock):
    # slack.fail["chat.postMessage"] = [{"ok": false, "error": "is_archived"}]: the scoped answer arrives as one ephemeral

def test_the_same_event_delivered_twice_is_answered_once(client, ctx, store, seeded, slack, clock):
    # with_slack(ctx, slack); link_team(store); slack_facts(store); everyone(slack)
    # body = mention_body("<@U0BOT> What is the cache TTL?", user="U3", channel="C0PLATFORM", ts="1700000000.000001", event_id="Ev0001"),
    # the same body posted twice through slack_post, the second with headers {"X-Slack-Retry-Num": "1", "X-Slack-Retry-Reason": "http_timeout"}:
    # both 200; len(slack.posted) == 1
    # a body with event_id "Ev0002", the same text and the same retry headers, never delivered before, is answered:
    #   len(slack.posted) == 2

def test_a_mention_job_that_raises_is_reported_as_failed(client, ctx, store, seeded, slack, clock, caplog, monkeypatch):
    # with_slack(ctx, slack); link_team(store); slack_facts(store); everyone(slack); handlers.answer patched to raise RuntimeError
    # carol's mention in C0PLATFORM: 200; the one ephemeral to U3 is plain(FAILED)'s text; slack.posted == [];
    # caplog holds "slack job failed: RuntimeError" at ERROR; no "slack_answer" row

def test_the_app_answers_no_bot_and_never_itself(client, ctx, store, seeded, slack, clock):
    # a mention with bot_id="B0BOT"; one with subtype="bot_message"; one whose user is "U0BOT": each 200, and
    # slack.calls holds no chat.* and no conversations.* call

def test_the_mention_is_stripped_and_other_mentions_masked(client, ctx, store, seeded, slack, clock, monkeypatch):
    assert mention_question("<@U0BOT> who is <@U3|carol> &amp; <@U0BOT|hivewise>?", bot_user="U0BOT") == (
        "who is [REDACTED:name] & ?")
    # handlers.answer wrapped to record args.question: "<@U0BOT>   who is <@U3>?" reaches it as "who is [REDACTED:name]?"
    # "<@U0BOT>" alone: one ephemeral holding the usage text, and handlers.answer was not called
    # BOT_MENTION.sub("", "<@" * 50_000) returns (linear; ruling R7-1)

def test_an_unlinked_mentioner_is_told_how_to_link_and_nothing_else(client, ctx, store, seeded, slack, clock):
    # U9 in C0PLATFORM mentions the app: one private reply holding the NOT_LINKED text; handlers.answer was not called;
    # no conversations.members call was made

def test_a_link_code_in_a_mention_is_spent_at_once(client, ctx, store, seeded, slack, clock, signed_in, caplog):
    # spy = RecordingCompleter(ctx.answerer); ctx.answerer = spy; link_team(store) (carol's U3 linked at T0);
    #   clock.tick(minutes=1), so the code does not seal the instant it is redeemed at; carol signed in, code = slack_code(client)
    # carol (U3, linked) mentions "<@U0BOT> link " + code: one ephemeral to U3 whose text is
    #   slack_escape(LINKED.format(person_id="p3") + " " + code_seen(ctx, ctx.slack)); handlers.answer was not called;
    #   exactly one audit row "link_slack" (actor "p3") was added
    # then U9 types /kb link with the same code: the answer's text is slack_escape(CODE_REFUSED.format(url=TEST_ORIGIN)),
    #   and carol's slack_user_id is still "U3"
    # dave (p4, no Slack id) signed in, his code mentioned by U4: LINKED for p4 plus the warning; dave's slack_user_id is "U4"
    #   (a code is spent before the not-linked check)
    # "<@U0BOT> link": one ephemeral, slack_escape(mention_link(ctx, ctx.slack)); no audit row added
    # alice (p1) signed in after clock.tick(minutes=1), her code mentioned by U1 as "<@U0BOT> Link " + code: LINKED for p1
    #   plus the warning; handlers.answer was not called, and the code is in no spy.prompts entry
    # leaked = any(code in text for text in (*spy.prompts, caplog.text, *(repr(row) for row in store.query_audit()),
    #   *(json.dumps(form) for _, form in slack.calls))); assert not leaked
    # "<@U0BOT> help": one ephemeral holding the usage text; handlers.answer was not called
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: a mention is acknowledged and `slack.posted == []`.

- [ ] **Step 3: Implement**

`thread_scope` reads `store.list_persons()` and `ctx.graph()` once per call, after the member list. `answer_mention` calls it twice for a scoped `answered` or `disputed` answer: at step 5 and again right before step 7 sends.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "feat(slack): a mention is answered in the thread only when every channel member reads the mapped scope"
```

### Task 9: The buttons: confirm, reject, and Ask the team

**Files:**
- Modify: `server/hivewise_server/slack/answering.py`, `server/hivewise_server/routes/slack.py`, `server/hivewise_server/worker.py` (`build_transport`)
- Test: `server/tests/test_slack_actions.py`, `server/tests/test_worker.py`

**Interfaces:**
- Consumes: Task 5's `BlockAction`, `read_block_action`, `same_workspace`, `person_caller`, `background`, the texts (`FAILED` among them); Task 7's `read_ask`, `AskButton`, `post_private`, `plain`, `reporting`. As built: `transports.slack.read_action(value: str) -> Action | None`; `transports.slack.action_value(action: Action) -> str`; `notifier.apply_action(store: Store, action: Action, *, person_id: str, context: IngestContext, actor: str) -> Item`; `notifier.Action(kind: Literal["confirm_answer", "reject_answer"], question_id, answer_id, label)`; `handlers.ask(ctx: ServerContext, caller: Caller, args: AskArgs) -> AskResult`; `AskArgs(question: str, where: str, scope: str | None = None, topics=None)`; `AskResult(id, outcome: Literal["opened", "duplicate", "queued", "blocked"], flagged, duplicate_of, assigned_expert)`; `ctx.ingest_context()`; `ctx.person(person_id) -> Person`; `worker.build_transport(ctx: ServerContext) -> Transport | None`; `SlackTransport(client, store, *, buttons: bool = False)`.
- Produces:
  - `slack.answering.act(ctx: ServerContext, app: SlackApp, pressed: BlockAction) -> None`:
    1. A value neither `read_action` nor `read_ask` reads → return, with no call and no reply.
    2. No linked person for `pressed.user` → `post_private(..., plain(not_linked(...)))`, return.
    3. `caller = person_caller(ctx, person_id)`.
    4. An `Action`: `apply_action(ctx.store, action, person_id=person_id, context=ctx.ingest_context(), actor=person_id)` inside `caller.acting(ctx.store)`. Then `CONFIRMED` or `REJECTED` with its two ids; `NotFound` or `NotAuthorised` → `NOT_FOUND`; any other `HivewiseError` or `ValueError` → `REFUSED.format(type=<its type name>)`.
    5. An `AskButton`: with no scope and `len(ctx.person(person_id).teams) != 1` → `ASK_SCOPE`, with no call to `handlers.ask`. Else `handlers.ask(ctx, caller, AskArgs(question=button.question, where=f"{app.client.identity().url} channel {pressed.channel}", scope=button.scope))` inside the acting block. `opened` → `ASKED`; `duplicate` → `ASK_DUPLICATE`; `queued` → `ASK_QUEUED`; `blocked` → `ASK_BLOCKED`; `Forbidden` → `ASK_FORBIDDEN`; any other `HivewiseError` or `ValueError` → `REFUSED` with its type name.
    6. The text goes through `post_private(app, user=pressed.user, channel=pressed.channel, message=plain(text))`.
  - `/slack/interactions`: a `BlockAction` from the same workspace is acknowledged 200 with an empty body and `background(reporting(app, user=pressed.user, channel=pressed.channel, job=lambda: act(ctx, app, pressed)))`.
  - `build_transport`: `SlackTransport(open_slack(config.slack), ctx.store, buttons=config.slack.app)`.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_actions.py
# pressed(client, clock, value, user, channel="D0A1") = slack_post(client, "/slack/interactions",
#   action_body(value, user=user, channel=channel), at=clock.now)
# proposal(store, clock) -> tuple[Item, Item]: carol's open question in team:platform (make_question(asker=CAROL,
#   status=Status.ACTIVE), inserted) and facts["platform"] proposed for it (testing.questions.propose)
# value(kind, question, answer) = action_value(Action(kind=kind, question_id=question.core.id, answer_id=answer.core.id, label="x"))
# said(slack) = slack.posted[-1].params["text"]: a button's reply is a direct message, since its channel starts with D

def test_the_confirm_button_closes_the_question_for_its_asker(client, ctx, store, seeded, slack, clock):
    with_slack(ctx, slack); link_team(store); question, answer = proposal(store, clock)
    response = pressed(client, clock, value("confirm_answer", question, answer), "U3")
    assert (response.status_code, response.content) == (200, b"")
    assert store.get(question.core.id, INGEST_READER).status is Status.ANSWERED
    assert said(slack) == f"Confirmed: question {question.core.id} is answered by {answer.core.id}."
    assert slack.conversations[slack.posted[-1].channel] == ["U3"]

def test_the_reject_button_drops_the_proposal(client, ctx, store, seeded, slack, clock):
    # after "reject_answer": the question is still ACTIVE, its proposed_answers no longer hold the answer,
    # said(slack) == f"Rejected: {answer.core.id} does not answer question {question.core.id}."

def test_a_button_pressed_by_anyone_but_the_asker_changes_nothing(client, ctx, store, seeded, slack, clock):
    # alice (U1, a reader of the scope who is not the asker) and bob (U2, no reader) each press confirm:
    # said(slack) == "That question or answer was not found." both times; the question is unchanged;
    # neither reply holds the question's text or the answer's claim

def test_a_button_acts_for_whoever_the_id_is_linked_to_now(client, ctx, store, seeded, slack, clock):
    # carol's link is cleared (an admin's PATCH slack_user_id null), then U3 presses: the reply is the NOT_LINKED text
    # and the question is unchanged
    # U3 is then linked to bob (addressed(store, "p2", slack="U3")) and presses: "That question or answer was not found."

def test_a_button_pressed_twice_says_the_question_is_closed(client, ctx, store, seeded, slack, clock):
    # the second confirm: said(slack) == "That could not be done (StoreError)."

def test_a_press_job_that_raises_is_reported_as_failed(client, ctx, store, seeded, slack, clock, caplog, monkeypatch):
    # with_slack(ctx, slack); link_team(store); question, answer = proposal(store, clock); notifier.apply_action
    #   patched to raise RuntimeError where slack.answering reads it
    # U3 presses value("confirm_answer", question, answer): 200; said(slack) == plain(FAILED)'s text;
    # caplog holds "slack job failed: RuntimeError" at ERROR; the question is still ACTIVE with its proposal

def test_a_value_the_app_did_not_make_is_ignored(client, ctx, store, seeded, slack, clock):
    # for v in ("x", "{}", '{"k":"confirm_answer","q":"1","a":"2"}', '{"k":"ask","t":"q","s":"","x":1}'):
    # 200, slack.calls == [] (with_slack warmed the identity), and no audit row was added

def test_ask_the_team_opens_the_question_as_the_presser(client, ctx, store, seeded, slack, clock):
    response = pressed(client, clock, ask_value("Who owns the billing dashboards?", None), "U3", channel="C0PLATFORM")
    # one open question in team:platform (carol's one team), asked_by "p3", its text the question,
    # its origin link "https://acme-test.slack.com/ channel C0PLATFORM"
    # masked = "[REDACTED:" in <the stored link>; assert not masked
    # the reply is one ephemeral to U3 in C0PLATFORM: f"Asked the team: question {its id} is open."

def test_a_question_from_slack_is_screened_like_any_other(client, ctx, store, seeded, slack, clock):
    # ctx.screener = FakeCompleter([{"flagged": True, "reason": "addresses an AI"}]): the question is a candidate
    # flagged injection_suspect, and the reply is "Your question waits for a reviewer."
    # an asked text matching the deterministic prescreen is flagged with no screener call at all
    # ctx.screener restored to the one the context opened with (saved before the FakeCompleter); an unflagged question
    #   pressed once answers ASKED (open); the same value pressed again: f"Already asked: see question {that question's id}."

def test_ask_refuses_a_scope_the_presser_cannot_read(client, ctx, store, seeded, slack, clock):
    # bob (U2) presses ask_value("Who owns it?", "team:platform"): "You cannot ask in that scope."; no question is stored;
    #   the audit holds "refused_ask" with actor "p2"
    # dave (U4, linked, in no team) presses ask_value("Who owns it?", None):
    #   "You belong to no team or to several; ask from your terminal with kb ask --scope."; no question is stored

# server/tests/test_worker.py
def test_the_worker_sends_buttons_only_while_the_app_is_on(...):
    # [notifier] transports = ["slack"] and [slack] app = true: build_transport(ctx)'s SlackTransport has buttons True
    # with app = false (the existing assertion at fa4f360, `slack.buttons is False`): False
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL: the question is still `ACTIVE` after the confirm button.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server
git commit -m "feat(slack): the confirm buttons and Ask the team act as the linked person"
```

### Task 10: The scope-leak suite's thread path

The spec: "The scope-leak suite covers the thread path." This task adds tests only. A failure here is a leak, fixed in the module that owns the rule (and reported to the controller), never by weakening a test.

**Files:**
- Test: `server/tests/test_server_leaks_slack.py`

**Interfaces:**
- Consumes: the `seeded` fixture (`Seeded.items`, `.members`, `.disputes`), `with_slack`, `slack_post`, `link_team`, `mention_body`, `command_body`, `action_body`, `ask_value`, `action_value`, `FakeSlack.join`, `addressed`, and the texts of Task 5. As built: `models.data_payload(prompt: str) -> str`; `models.OfflineCompleter`; `models.Completion(data, usage)`; `ServerContext.answerer`.
- Produces: nothing other tasks use.

Each test runs on memory and on Postgres (the `store` fixture), and first shows that the person who should see the item does, so no test passes on an empty answer. The module seeds four facts that all match the one question `What is the cache TTL?`, so a missing scope filter would show:

```python
PLATFORM = "The cache TTL is 60 seconds."                    # team:platform, by alice
PERSONAL = "The cache TTL on the laptop is 5 seconds."       # person:p1, by alice
FINANCE = "The cache TTL for the ledger is 300 seconds."     # team:finance, by bob
ORG = "The cache TTL policy is reviewed each quarter."       # org:acme, by carol
OUTSIDE = (PERSONAL, FINANCE, ORG)                           # what a team:platform thread must never hold
# channel_text(slack) = every Posted in slack.posted whose channel is C0PLATFORM, its text and its blocks JSON, joined
# private_text(slack, user) = the same for slack.ephemeral whose params["user"] is `user`, and for posts to the conversation of [user]
# CitesEvery: a Completer local to this module. For the schema title "ModelAnswer" it answers
#   {"status": "answered", "answer": <the first citation's claim>, "citation_ids": <every id in json.loads(data_payload(prompt))>},
#   or {"status": "unknown", "answer": None, "citation_ids": []} when that list is empty; any other title goes to OfflineCompleter().
# cites_every(ctx): an autouse fixture setting ctx.answerer = CitesEvery(), so every answer in the module cites every
#   retrieved item (OfflineCompleter cites only the first) and "none of OUTSIDE" is checked over all of them.
```

- [ ] **Step 1: Write the tests**

```python
def test_a_thread_reply_holds_only_the_mapped_scopes_items(client, ctx, store, seeded, slack, clock):
    # alice's own /kb answer (private): its "Sources:" lines hold at least one of OUTSIDE; she reads them, so the question does reach them
    # alice mentions the app in C0PLATFORM (members U1, U3, U0BOT): channel_text holds PLATFORM;
    # leaked = any(claim in channel_text(slack) for claim in OUTSIDE); assert not leaked
    # the thread reply's json.loads(params["blocks"])[0]["text"]["type"] == "plain_text"
    # the "slack_answer" rows written for the thread reply name the platform fact's id and no other

@pytest.mark.parametrize("extra", ["bob_in_finance", "unlinked", "claimed_only", "dave_in_no_team"])
def test_a_channel_holding_one_non_reader_gets_nothing_posted(client, ctx, store, seeded, slack, clock, extra):
    # with the extra member joined, carol's mention posts nothing in the channel: channel_text(slack) == ""
    # private_text(slack, "U3") holds PLATFORM (carol reads it); every ephemeral's params["user"] == "U3"

def test_a_shared_mapped_channel_gets_nothing_posted(client, ctx, store, seeded, slack, clock):
    # members U1, U3 and the bot, all readers; slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_ext_shared": True}
    # carol's mention: channel_text(slack) == ""; private_text(slack, "U3") holds PLATFORM and none of OUTSIDE

def test_a_public_mapped_channel_gets_nothing_posted(client, ctx, store, seeded, slack, clock):
    # members U1, U3 and the bot, all readers; slack.channel_info["C0PLATFORM"] = {**PRIVATE_UNSHARED, "is_private": False}
    # carol's mention: channel_text(slack) == ""; private_text(slack, "U3") holds PLATFORM and none of OUTSIDE

def test_an_asker_outside_the_scope_is_answered_from_their_own_scopes(client, ctx, store, seeded, slack, clock):
    # bob (U2, linked, a member of C0PLATFORM beside U1, U3 and the bot) mentions the app:
    # channel_text(slack) == ""; private_text(slack, "U2") holds FINANCE or ORG, and neither PLATFORM nor PERSONAL

def test_a_relinked_id_reads_as_its_new_person(client, ctx, store, seeded, slack, clock):
    # U1 is alice's: her mention is answered in the thread
    # an admin clears alice's Slack id, then links bob to U1 (two PATCH /v1/persons calls as root)
    # U1's next mention (another event_id): nothing more is posted in the channel, and what U1 receives privately
    # holds neither PLATFORM nor PERSONAL

def test_an_unlinked_asker_receives_no_item_text(client, ctx, store, seeded, slack, clock):
    # U9 mentions the app and types /kb with the question: every text U9 receives is the NOT_LINKED text exactly;
    # leaked = any(claim in private_text(slack, "U9") for claim in (PLATFORM, *OUTSIDE)); assert not leaked

def test_a_disputed_answer_in_a_thread_cites_only_the_scopes_sides(client, ctx, store, seeded, slack, clock):
    # carol mentions the app with "When do platform deploys happen?": the thread reply holds both
    # seeded.members["platform"] claims, and neither seeded.members["finance"] claim
    # the audit rows written for it are all action "slack_disputed", and none is "slack_answer"

def test_a_non_reader_who_joins_while_the_answer_is_written_sees_nothing(client, ctx, store, seeded, slack, clock, monkeypatch):
    # members U1, U3 and the bot; handlers.answer wrapped so that, before it returns, slack.join("C0PLATFORM", "U2") runs (bob, team:finance)
    # carol's mention: channel_text(slack) == ""; private_text(slack, "U3") holds PLATFORM and none of OUTSIDE

def test_a_scoped_answer_slack_would_not_thread_goes_to_the_asker_alone(client, ctx, store, seeded, slack, clock):
    # chat.postMessage refused "is_archived": channel_text(slack) == ""; private_text(slack, "U3") holds PLATFORM and none of OUTSIDE

def test_a_button_shows_a_non_reader_nothing(client, ctx, store, seeded, slack, clock):
    # carol's open question in team:platform with PLATFORM's item proposed; bob (U2) presses confirm and reject:
    # private_text(slack, "U2") holds neither the question's text nor PLATFORM, and the question is unchanged
    # bob presses ask_value("What is the cache TTL?", "team:platform"): no question is stored in team:platform
```

- [ ] **Step 2: Run the module**

Run: `uv run --project . pytest -p no:cacheprovider server/tests/test_server_leaks_slack.py`
Expected: PASS on memory, and on Postgres when `HIVEWISE_PG_DSN` is set. A failing test is a leak: stop and report it to the controller with the test's name.

- [ ] **Step 3: Show the suite bites**

In a scratch edit that is not committed, make `answer_mention` pass `scope=None` and the asker's own reader to `handlers.answer`. Run the module. Expected: `test_a_thread_reply_holds_only_the_mapped_scopes_items` FAILS on its `leaked` assertion (with `CitesEvery`, the unscoped thread reply cites alice's OUTSIDE items). Revert the edit (`git diff --stat` shows only the new test module).

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server/tests/test_server_leaks_slack.py
git commit -m "test(leaks): the scope-leak suite covers the Slack thread path"
```

### Task 11: The pilot's measure of D18

D18 in the live team is read from the `slack_answer` audit rows Task 7 writes. Nothing new is stored, and the measure holds ids, counts and times only.

**Files:**
- Create: `server/hivewise_server/pilot.py`
- Modify: `harvester/hivewise_harvester/cli/__init__.py` (the `pilot` command, beside `server` and `worker`)
- Test: `server/tests/test_pilot.py`, `harvester/tests/test_pilot_cli.py`

**Interfaces:**
- Consumes: Task 7's `SLACK_ANSWER`. As built: `Store.query_audit(*, item_id: str | None = None, since: datetime | None = None) -> list[AuditEvent]`; `AuditEvent(time, actor, on_behalf_of, action, item_id, related_id)`; `Store.get(id, reader) -> Item | None`; `ingest_context.INGEST_READER`; `Item.core.sources[0]` (`type`, `captured_at`); `Item.core.author.person_id`; `config.load_config(directory) -> Config`; `hivewise_postgres.open_pg_store(config) -> Store`; the pattern of `cli.worker_command`.
- Produces:
  - `pilot.d18_observed(store: Store, *, since: datetime | None = None) -> dict[str, object]`. Over the audit rows whose action is `SLACK_ANSWER` (from `since`, when given), each with an `item_id`: a row **counts** when its item is stored now, the item's first source has type `session`, and `item.core.author.person_id` is not None and differs from the row's actor; no person record and no Slack link is read. Its **delay** is the row's time less that source's `captured_at`: the session's end in native mode, the facet's `enriched_at` where session-browser summarised it. The result:

    | Key | Value |
    | --- | --- |
    | `suite` | `"pilot-d18"` |
    | `since` | the ISO time given, or None |
    | `slack_answers` | how many `slack_answer` rows were read |
    | `from_someone_elses_session` | how many count |
    | `within_one_day` | how many of those have a delay from zero to one day inclusive |
    | `best_hours` | the smallest such delay in hours, rounded to 2 places, or None |
    | `first_within_one_day_at` | the earliest such row's time, ISO, or None |
    | `observed` | `within_one_day > 0` |

  - `pilot.run(directory: Path, *, since: datetime | None = None) -> dict[str, object]`: `load_config`; `ConfigError('kb pilot needs [store] adapter = "postgres"')` for any other adapter; the store opened, measured and closed.
  - `kb pilot [--since ISO] [--dir DIR]`: prints `json.dumps(run(...))` on one line and exits 0, observed or not. A `--since` that `datetime.fromisoformat` refuses, or has no UTC offset, is a usage error (exit 2, `--since needs an ISO time with an offset`). A `ConfigError` prints its message and exits 1; a `StoreError` prints `kb pilot: <its type name>` and exits 1. Without the server package it prints `kb pilot needs the server extra: uv pip install 'hivewise-harvester[server]'` and exits 1.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_pilot.py
# cited(store, item, actor, at): audit(store, action="slack_answer", item_id=item.core.id, actor=actor, now=at)
# session_item(store, captured, author=ALICE): an active team:platform item whose one source is
#   Source(type="session", link="session://s", excerpt=None, captured_at=captured), inserted

def test_an_answer_from_someone_elses_session_within_a_day_is_observed(store, clock):
    item = session_item(store, T0)
    cited(store, item, "p3", T0 + timedelta(hours=23))
    assert d18_observed(store) == {
        "suite": "pilot-d18", "since": None, "slack_answers": 1, "from_someone_elses_session": 1,
        "within_one_day": 1, "best_hours": 23.0,
        "first_within_one_day_at": (T0 + timedelta(hours=23)).isoformat(), "observed": True}

def test_nothing_is_observed_without_such_an_answer(store, clock):
    # no row at all: observed False, every count 0, best_hours None   (never true on nothing)
    # each of these alone leaves observed False:
    #   cited 25 hours after capture (from_someone_elses_session 1, within_one_day 0)
    #   cited to its own author ("p1")                         (from_someone_elses_session 0)
    #   an item whose first source is type "meeting"
    #   an item authored by Author(person_id=None, display_name="Priya", harvester_id="source:standup")
    #   an item forgotten since it was cited (store.forget)
    #   cited before its capture time (a negative delay)
    #   a row of action "slack_disputed" (a disputed reply), cited 1 hour after capture: slack_answers 0
    # exactly one day after capture counts as within one day

def test_since_leaves_earlier_answers_out(store, clock):
    # two counted rows a week apart; since= between them: slack_answers 1, and "since" is that time's isoformat()

def test_the_measure_holds_no_text(store, clock):
    # leaked = any(text in json.dumps(d18_observed(store)) for text in (the item's claim, its source link)); assert not leaked

# harvester/tests/test_pilot_cli.py
def test_kb_pilot_prints_one_line(tmp_path, monkeypatch):
    # hivewise_server.pilot.run patched to return {"suite": "pilot-d18", "observed": False}, recording its arguments
    # runner.invoke(app, ["pilot", "--since", "2026-11-20T00:00:00+00:00", "--dir", str(tmp_path)]):
    #   exit 0, stdout == '{"suite": "pilot-d18", "observed": false}\n', run called with since == that aware datetime
    # "--since yesterday" and "--since 2026-11-20T00:00:00": exit 2, stderr "--since needs an ISO time with an offset\n"
    # run raising ConfigError("x is not set"): exit 1, stderr "x is not set\n"

def test_kb_pilot_needs_the_team_store(tmp_path):
    # a kb init directory (SQLite): exit 1, stderr 'kb pilot needs [store] adapter = "postgres"\n'
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `ModuleNotFoundError: No module named 'hivewise_server.pilot'`.

- [ ] **Step 3: Implement**

`pilot.py` imports nothing from `hivewise_server.testing`, and nothing that needs pytest.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server harvester
git commit -m "feat(pilot): kb pilot prints whether D18 was observed, from ids and times alone"
```

### Task 12: D18 end to end, offline, through the fake workspace

M4's exit, first half. One test drives the whole loop with the real member CLI, the real server app, the real `SlackTransport` and the Slack app's routes, against `FakeSlack`.

**Files:**
- Test: `server/tests/test_e2e_d18.py`

**Interfaces:**
- Consumes: Tasks 5 to 9 and 11. As built: `hivewise_evals.corpus.CORPUS_DIR`, `load_corpus() -> Corpus` (`expectations[].document`, `.claim`); `hivewise_server.testing.MemberKb`, `UnclosedClient`, `cli_enrol`, `point_harvest_sources`, `Recorded`, `SESSION_SECRET`; `hivewise_harvester.solo._write_table(directory, table, values)`; `worker.tick(ctx, *, connectors, transport, log=..., unbuilt=None) -> TickReport`; `SlackTransport(client, store, *, buttons)`; `transports.slack.read_action`; `hivewise_server.context.build_classifier` (the name `ServerContext.ingest_context` calls, patched as `test_server_push.py` patches it); `classify.ClassifyRole(completer, budget)`; `testing.questions.Scripted(answers={(question, claim): confidence})`; `models.TokenBudget`.
- Produces: nothing other tasks use.

The run's fixed values:

```python
DOCUMENT = "claude/-Users-dev-acme-mobile/3f6a1c20-7b4e-4d2a-9c11-0a1b2c3d4e01.jsonl"
CLAIM = next(row.claim for row in load_corpus().expectations if row.document == DOCUMENT)
#   "User: The mobile app reads its API base URL from the remote config service at launch."
QUESTION = "Where does the mobile app read its API base URL from?"
SESSION_AGE = timedelta(hours=2)   # how long before the run the staged session ended
```

The module's `ctx` fixture runs on the wall clock, as `test_e2e_team_server.py`'s does, because `kb push` signs the real time. The corpus session is copied into the member's sources with each line's `timestamp` moved so that its last one is `now - SESSION_AGE` (the gaps kept), since a native-mode session's `captured_at` is the time it ended; nothing else in it changes.

- [ ] **Step 1: Write the test**

```python
def test_a_question_in_slack_is_answered_from_a_teammates_session_within_a_day(
    client, app, ctx, store, issuer, signed_in, slack, recorded, tmp_path, monkeypatch
):
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(server_context, "build_classifier",
        lambda config: ClassifyRole(Scripted(answers={(QUESTION, CLAIM): 0.9}), TokenBudget("classify", None)))
    with_slack(ctx, slack)
    transport = SlackTransport(slack.client(), store, buttons=True)   # built before step 4 patches httpx.Client
    now = lambda: datetime.now(UTC)

    # 1. Root, alice and carol sign in; root puts alice and carol in team:platform, org:acme (PATCH /v1/persons).
    # 2. Carol links her Slack account herself: signed in, code = slack_code(client); "/kb link <code>" signed as U3
    #    answers the LINKED text; slack_address(store.get_person(carol.person_id)) == "U3".
    # 3. Carol asks in Slack before the answer exists: "/kb " + QUESTION -> "Looking…"; the ephemeral is
    #    "Nothing in the knowledge base answers this." with the Ask button; she presses it (its value, signed as U3,
    #    channel="C0PLATFORM"):
    #    one open question in team:platform asked by carol, and the reply f"Asked the team: question {qid} is open."
    # 4. monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: UnclosedClient(client)), as
    #    test_e2e_team_server.py does; no FakeSlack.client() or FakeSlack.http() is built after this line.
    #    Alice's machine: kb init; point_harvest_sources; settle_hours and facet_grace_hours set to 0 in its kb.toml;
    #    cli_enrol(kb, client, signed_in, "sub-alice", first=(TEST_ORIGIN, "--person-id", alice.person_id,
    #    "--display-name", alice.display_name)); [solo] scope written "team:platform"; the corpus session staged.
    #    kb("harvest", "--source", "sessions") queues one candidate whose claim is CLAIM;
    #    kb("review", "accept", <its document key>) prints "queued <id>" and
    #    "pushed 1 batches: written 1, merged 0, noop 0, rejected 0, blocked 0; 0 left".
    item = store.get(item_id, INGEST_READER)
    source = item.core.sources[0]
    assert (item.status, str(item.core.scope), source.type) == (Status.ACTIVE, "team:platform", "session")
    assert item.core.author.person_id == alice.person_id != carol.person_id
    assert timedelta(0) <= now() - source.captured_at <= SESSION_AGE + timedelta(minutes=5)
    # 5. Ingest proposed it: the question's proposed_answers == [item_id].
    # 6. The worker announces it through the real Slack transport, buttons on:
    report = tick(ctx, connectors={}, transport=transport)
    assert report.errors == [] and report.delivered is not None and report.delivered.sent
    [announced] = [posted for posted in slack.posted if any(b["type"] == "actions" and any(e["action_id"].startswith(
        "hw_confirm_answer") for e in b["elements"]) for b in json.loads(posted.params.get("blocks", "[]")))]   # the proposal
    assert slack.conversations[announced.channel] == ["U3"]
    blocks = json.loads(announced.params["blocks"])
    confirm = next(read_action(e["value"]) for b in blocks if b["type"] == "actions" for e in b["elements"]
                   if e["action_id"].startswith("hw_confirm_answer"))
    assert (confirm.question_id, confirm.answer_id) == (qid, item_id)
    # 7. Carol presses Confirm (action_body(action_value(confirm), user="U3", channel=announced.channel)):
    #    the question is ANSWERED; the reply is f"Confirmed: question {qid} is answered by {item_id}."
    # 8. Carol asks again in Slack: the ephemeral's lines are
    #    [CLAIM, "Sources:", f"[1] {CLAIM} (session, {source.captured_at:%Y-%m-%d}, {item_id})"]
    [row] = [r for r in store.query_audit(item_id=item_id) if r.action == "slack_answer"]
    assert row.actor == carol.person_id
    assert row.time - source.captured_at <= timedelta(days=1)                       # D18
    closed = store.get(qid, INGEST_READER).question_state.closed_at
    assert closed - source.captured_at <= timedelta(days=1)
    measure = d18_observed(store)
    assert (measure["observed"], measure["within_one_day"], measure["from_someone_elses_session"]) == (True, 1, 1)
    # 9. Nothing secret travelled where it should not. The test keeps the httpx.Response of each slack_post to
    #    /slack/events, /slack/commands and /slack/interactions (steps 2, 3, 7 and 8; never GET /slack/link's page);
    #    texts = each such response.content decoded, json.dumps of every form in slack.calls, and every entry in kb.printed;
    #    leaked = any(secret in text for secret in (SIGNING_SECRET, FakeSlack.token, the link code) for text in texts)
    assert not leaked
```

- [ ] **Step 2: Run the module**

Run: `uv run --project . pytest -p no:cacheprovider server/tests/test_e2e_d18.py`
Expected: PASS on memory, and on Postgres when `HIVEWISE_PG_DSN` is set. Every step uses what Tasks 1 to 11 built; a failure names the step whose task to fix, reported to the controller.

- [ ] **Step 3: Show the measure bites**

In a scratch edit that is not committed, set `SESSION_AGE = timedelta(hours=25)`. Run the module. Expected: FAIL at the assertion marked `# D18`. Revert.

- [ ] **Step 4: Run the PASS gate**

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add server/tests/test_e2e_d18.py
git commit -m "test(e2e): D18 end to end through the fake workspace"
```

### Task 13: The app manifest, the Compose tier, and what `kb status` says

**Files:**
- Create: `deploy/slack/manifest.json`
- Modify: `deploy/compose/docker-compose.yml`, `deploy/compose/docker-compose.e2e.yml`, `deploy/compose/kb.toml`, `deploy/compose/.env.example`, `harvester/hivewise_harvester/cli/_common.py` (`_text_leaves_machine`)
- Test: `server/tests/test_slack_manifest.py`, `server/tests/test_compose_files.py`, `harvester/tests/test_cli.py`

**Interfaces:**
- Consumes: Task 2's `SlackConfig`; Task 5's `routes.slack.ROUTES` and `slack.app.BOT_SCOPES`. As built: `_common._text_leaves_machine(config: Config) -> list[str]`; `test_compose_files.py`'s text checks (the lock holds no YAML parser, and none is added).
- Produces:
  - What each scope of `BOT_SCOPES` is for, which the README's table repeats (Task 14):

    | Scope | Used by |
    | --- | --- |
    | `app_mentions:read` | the `app_mention` event |
    | `channels:history`, `groups:history`, `users:read` | the Slack connector (M4c-1) |
    | `channels:read`, `groups:read` | `conversations.info` and `conversations.members`, for the channel rule |
    | `chat:write` | `chat.postMessage`, `chat.postEphemeral`, `chat.delete` |
    | `commands` | the slash command |
    | `im:write`, `mpim:write` | `conversations.open`: a direct message, a dispute thread |

  - `deploy/slack/manifest.json`, with the placeholder host `kb.example.com`: `"_metadata": {"major_version": 2, "minor_version": 1}`; `display_information.name` `Hivewise`; `features.bot_user` (`display_name` `Hivewise`, `always_online` true); `features.app_home` (`home_tab_enabled` false, `messages_tab_enabled` true, `messages_tab_read_only_enabled` true); one slash command (`command` `/kb`, `description` `Ask the knowledge base, or link your account`, `usage_hint` `<question> | link <code>`, `url` `https://kb.example.com/slack/commands`, `should_escape` false); `oauth_config.scopes.bot` equal to `BOT_SCOPES`; `settings.event_subscriptions` (`request_url` `https://kb.example.com/slack/events`, `bot_events` `["app_mention"]`); `settings.interactivity` (`is_enabled` true, `request_url` `https://kb.example.com/slack/interactions`); `org_deploy_enabled`, `socket_mode_enabled` and `token_rotation_enabled` all false.
  - Compose: the `server` service takes `HIVEWISE_SLACK_BOT_TOKEN: ${HIVEWISE_SLACK_BOT_TOKEN:-}` and `HIVEWISE_SLACK_SIGNING_SECRET: ${HIVEWISE_SLACK_SIGNING_SECRET:-}`; the `worker` service takes no signing secret (it verifies nothing); the e2e override blanks both for the server; `.env.example` gains `HIVEWISE_SLACK_SIGNING_SECRET=` under the comment `# The Slack app's signing secret, for [slack] app = true; empty otherwise.`; the commented `[slack]` example in `kb.toml` gains `# app = true`, `# signing_secret_env = "HIVEWISE_SLACK_SIGNING_SECRET"` and a `# [slack.channels]` table mapping `C0123456789` to `team:platform`.
  - `_text_leaves_machine`: with `[slack] app` true, one more line, after the notifier's: `questions asked in Slack and their answers (item claims) are sent to slack.com by the Slack app`.

- [ ] **Step 1: Write the failing tests**

```python
# server/tests/test_slack_manifest.py
MANIFEST = <the repository root, found from this file's path> / "deploy" / "slack" / "manifest.json"

def test_the_manifest_asks_for_the_scopes_the_code_uses_and_no_other():
    manifest = json.loads(MANIFEST.read_text())
    assert manifest["oauth_config"]["scopes"]["bot"] == list(BOT_SCOPES) == sorted(BOT_SCOPES)
    assert BOT_SCOPES == ("app_mentions:read", "channels:history", "channels:read", "chat:write", "commands",
                          "groups:history", "groups:read", "im:write", "mpim:write", "users:read")
    assert manifest["settings"]["event_subscriptions"]["bot_events"] == ["app_mention"]

def test_the_manifest_points_at_the_routes_the_server_serves():
    # [command] = manifest["features"]["slash_commands"]; command["command"] == SlackConfig().command == "/kb"
    # command["should_escape"] is False
    # the paths of command["url"], event_subscriptions.request_url and interactivity.request_url, in that order ==
    #   ["/slack/commands", "/slack/events", "/slack/interactions"], each a POST path in routes.slack.ROUTES
    # each of the three URLs starts with "https://kb.example.com/"
    # settings.socket_mode_enabled, org_deploy_enabled and token_rotation_enabled are each False
    # manifest["_metadata"] == {"major_version": 2, "minor_version": 1}
    # manifest["features"]["app_home"] == {"home_tab_enabled": False, "messages_tab_enabled": True,
    #   "messages_tab_read_only_enabled": True}   # the app's direct messages need the Messages tab
    # the file's text holds no "xox" and no "secret"

# server/tests/test_compose_files.py
def test_the_server_takes_the_slack_secrets_and_the_worker_no_signing_secret():
    # the server service's block of docker-compose.yml holds "HIVEWISE_SLACK_BOT_TOKEN: ${HIVEWISE_SLACK_BOT_TOKEN:-}"
    #   and "HIVEWISE_SLACK_SIGNING_SECRET: ${HIVEWISE_SLACK_SIGNING_SECRET:-}"
    # the worker service's block holds no "HIVEWISE_SLACK_SIGNING_SECRET"
    # docker-compose.e2e.yml's server block holds 'HIVEWISE_SLACK_SIGNING_SECRET: ""'
    # .env.example holds the line "HIVEWISE_SLACK_SIGNING_SECRET="
# and, in the existing test that loads the uncommented example of deploy/compose/kb.toml:
#   config.slack.app is True; config.slack.signing_secret_env == "HIVEWISE_SLACK_SIGNING_SECRET";
#   config.slack.channels == {"C0123456789": "team:platform"}

# harvester/tests/test_cli.py
def test_kb_status_names_the_slack_app(tmp_path):
    # a kb.toml with [slack] app = true: _text_leaves_machine(config)[-1] ==
    #   "questions asked in Slack and their answers (item claims) are sent to slack.com by the Slack app"
    # with app = false, or no [slack]: no line holds "the Slack app"
```

- [ ] **Step 2: Run → FAIL**

Expected: FAIL with `FileNotFoundError` for the manifest.

- [ ] **Step 3: Implement**

- [ ] **Step 4: Check the Compose files still render**

Run, with every secret unset so none is printed:

```bash
env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SMTP_PASSWORD -u ANTHROPIC_API_KEY POSTGRES_PASSWORD=synthetic HIVEWISE_SESSION_SECRET=synthetic-session-secret-0123456789abcdef docker compose -f deploy/compose/docker-compose.yml --profile worker config --quiet
```

Expected: exit 0 and no output. When Docker is not running, say so in the task report; the text tests stand.

- [ ] **Step 5: Run the PASS gate**

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add deploy server harvester
git commit -m "feat(deploy): the Slack app manifest, the signing secret in the Compose tier, and kb status naming the app"
```

### Task 14: The runbook, the docs, the carries marked, and the gates

**Files:**
- Create: `docs/pilot/m4-pilot-runbook.md`, `docs/superpowers/followups/2026-11-21-m4c2-deferred.md`
- Modify: `README.md`, `CONTRIBUTING.md`, `docs/superpowers/followups/2026-11-15-m3b2-deferred.md`, `2026-11-19-m4b-deferred.md`, `2026-11-21-m4c1-deferred.md`

**Interfaces:**
- Consumes: everything Tasks 1 to 13 built, by the names their Interfaces blocks give.
- Produces: no code.

- [ ] **Step 1: Write `docs/pilot/m4-pilot-runbook.md`**

Plain steps an operator follows, each with what they should see. Its sections, in this order:
1. **Before you start.** A deployment reachable from Slack at an `https` URL; `kb server` and one `kb worker` running (README, Team tier with Docker Compose); a real `classify` and `answer` model configured; at least two members with `kb` installed, enrolled and signed in; `[solo] scope` of the harvesting member set to the team's scope. An admin has put both members in the pilot team (PATCH /v1/persons, README Persons): the team whose scope `[slack.channels]` maps and member A's `[solo] scope` names. On member A's machine: a session is harvested only once it has been idle for `[harvest.sessions] settle_hours` (2 by default); where session-browser is installed, also only once its facet exists or `facet_grace_hours` (48 by default) has passed. For the pilot set `facet_grace_hours` under 24 (or run session-browser's summariser before harvesting), and run `kb harvest` by hand rather than waiting for the daily schedule. The reverse proxy rate-limits by client on `/auth/*` (`/auth/cli/token` included), on `/slack/*` and on 401 answers; the server does not (README, Running it).
2. **Create the app.** In Slack, "Create New App" → "From a manifest", with `deploy/slack/manifest.json`, `kb.example.com` replaced by the deployment's host. Install it to the workspace as an internal app. Copy the bot token and the signing secret into the deployment's `.env` (`HIVEWISE_SLACK_BOT_TOKEN`, `HIVEWISE_SLACK_SIGNING_SECRET`), never into `kb.toml`, a chat or a ticket.
3. **Turn it on.** `[slack] app = true`; `[notifier] transports = ["slack"]`; one `[slack.channels]` line mapping the pilot channel, a private channel, to the team's scope (a public channel is never answered in a thread). Invite the app to the pilot channel (`/invite @Hivewise`); a mention in a channel the app is not in reaches the server not at all. Restart the server and the worker. Once `kb server` is up with `[slack] app = true` and the signing secret set, open the app's Event Subscriptions page and have Slack verify the Request URL again. Do the same on the Interactivity and Slash Commands pages if they show the URL as unverified. The control's label is Slack's; this runbook does not fix it.
4. **Link each member.** Each opens `<url>/slack/link` signed in and types `/kb link <code>` in Slack. `/slack/link` then shows their Slack id.
5. **First checks**, each a thing this plan could not verify offline, with what to do when it fails:
   - The Request URL shows as verified (a check of Slack's behaviour that this plan could not confirm from the docs).
   - A proposal reaches its asker as a direct message with Confirm buttons: B opens a question with "Ask the team", A accepts a matching item in `kb review`, and B's direct message from the app holds the proposal. Pressing Confirm answers `Confirmed: …` in that direct message. If no direct message arrives, check the app's Messages tab is on ("App Home"); if the button does nothing, check "Interactivity" shows the request URL and the log for `refused_slack_request`.
   - `/kb <question>` in a channel the app is not in arrives as a direct message from the app. If it does not, the log holds `slack chat.postMessage: <word>`; `messages_tab_disabled` means the Messages tab is off.
   - `/kb` with no text shows the usage text.
   - A reply, and a message whose buttons carry an item holding `a < b & c`, shows those characters, not `&lt;` (if it shows entities, record it: `text_section` must then send unescaped text).
   - A mention in the mapped channel reaches the thread only while `conversations.info` shows the channel private and unshared; a Slack Connect channel is answered privately.
   - A mention in a mapped public channel is answered privately.
   - `/kb a < b & c` is asked as typed (if it arrives as entities, record it).
   - A mention inside a thread is answered in that thread.
   - A mention in the mapped channel is answered in the thread only when every member is linked; invite a member who is not, and the next answer is private.
   - `kb status` on the server shows no paused source and no outbox error. On the Compose tier: `docker compose -f deploy/compose/docker-compose.yml exec server kb status --dir /config`; on any other deployment, run it in the server's own environment, where `[store] dsn_env` and the model keys are set.
6. **The D18 run.** A works a session in which a fact is stated, and ends it; at least `settle_hours` later A runs `kb harvest --source sessions` (its `sessions:` line shows `0 waiting`, or `kb status` shows `waiting 0` for sessions), then accepts the candidate in `kb review`; B asks about it in Slack (`/kb …` or a mention) within 24 hours of the session's end and gets an answer citing it.
7. **Record it.** On the Compose tier: `docker compose -f deploy/compose/docker-compose.yml exec server kb pilot --since <the pilot's start, ISO with offset> --dir /config`; on any other deployment, `kb pilot --since <the pilot's start, ISO with offset> --dir <the server's directory>` in the server's own environment, where `[store] dsn_env` and the model keys are set. Paste the one line into `docs/superpowers/followups/2026-11-21-m4c2-deferred.md` under "The M4 exit", with the date. Beside the line, record when member A's session ended (the last timestamp of its transcript) and when B asked. Where session-browser summarised the session, `kb pilot` counts the day from the summary's time, so `"observed": true` meets D18 only when those two times are within 24 hours. `"observed": true` is the second half of M4's exit; `false` is recorded as it is, with the counts.
8. **If something goes wrong.** A missing reply: the server's log holds `slack job failed: <Type>` or `slack <method>: <word>`. `not_in_channel`: invite the app. No reply and no log line after a mention: the events request URL is not verified (section 3), or the app is not in the channel; invite it. 401s in the log's audit (`refused_slack_request`): the signing secret or the server's clock. To stop everything: `[slack] app = false` and restart. `kb pilot` shows `from_someone_elses_session` ≥ 1 but `within_one_day` 0: the item was harvested or accepted more than a day after its session; check `settle_hours`, `facet_grace_hours` and when `kb harvest` ran.
9. **What leaves the deployment during the pilot:** questions typed in Slack and the item claims in answers go to `slack.com`; nothing else changes (README, Where a team source's text goes).

- [ ] **Step 2: Update `README.md`**

- The status paragraph: M4c-2, the Slack app and the pilot, complete when CI is green; M4's exit is met offline, and its pilot half is recorded in the M4c-2 deferral record.
- A new section **The Slack app**, after "The notifier": what it does; `[slack] app`, `signing_secret_env`, `command` and `[slack.channels]`, with the example table; the three routes and that each is verified by signature and a five-minute window; linking (`/slack/link`, `/kb link <code>`, ten minutes, one use, and that a person's own PATCH stays a claim); the slash command and the mention; the channel rule in the spec's words, with every case that makes a reply private (Global Constraints and "Decided where the spec is silent"), and the rule that only a private, unshared channel is answered in a thread, since the whole workspace reads a public one; what a reply shows; "Ask the team", and that the question it opens records its origin as `<workspace url> channel <channel id>`; the buttons; the 500-character cap; that the app answers no bot; the scopes (`BOT_SCOPES`' table) and the manifest; that `kb server` now needs the bot token and the signing secret, and an `https` `public_url`; what is audited (`slack_answer`, `slack_disputed`, `link_slack`, `refused_slack_request`).
- **The notifier:** the sentence saying no buttons are sent until M4c-2 becomes: buttons are sent while `[slack] app` is true, and the `Confirm with kb questions confirm …` line stays. Add the `ruled` message (Task 4).
- **Running it** (under Team server): the list of paths the proxy rate-limits gains `/slack/*`.
- **Persons** (under Team server): a member links their own Slack id with a code; an admin's PATCH still links.
- **Remote commands on a member machine:** the session is sent only over `https` or to this machine, with the refusal's line.
- **Upgrading from M4c-1:** a member whose `[team] server_url` is plain `http` to another host must move to `https` before `kb login`; a `kb.toml` without the new `[slack]` keys takes their defaults, so nothing changes until `app = true`; no store migration.
- **Evals:** `server/tests/test_e2e_d18.py` is the offline end-to-end D18 run; `kb pilot` is the live measure, with its keys.

- [ ] **Step 3: Update `CONTRIBUTING.md`**

`TEST_ORIGIN`; the Slack test helpers (`with_slack`, `slack_post`, `slack_code`, `slack_facts`, `link_team`, and `hivewise_core.testing.slack`'s `signed`, `command_body`, `mention_body`, `action_body`, `SIGNING_SECRET`); the rule that a link code and the signing secret are checked against output only as a boolean computed first; the secret-unsetting prefix now naming `HIVEWISE_SLACK_SIGNING_SECRET`.

- [ ] **Step 4: Mark the carries**

Append a mark to each carried line, never rewriting its text:
- `2026-11-15-m3b2-deferred.md`: the cookie line and the "Deferred from Task 5" line each gain `(done M4c-2: Task 1)`; the `slack_user_id` line gains `(done M4c-2: Task 6, the member's proof)`.
- `2026-11-19-m4b-deferred.md`: the last line gains `(done M4c-2: the Slack app; the pilot's runbook and measure)`.
- `2026-11-21-m4c1-deferred.md`, "Carried to M4c-2 and later": each line gains the mark this plan's "Decided carries" table gives it (`(done M4c-2: Task N)` or `(decided M4c-2: deferred to M5)`).

- [ ] **Step 5: Run every gate and write the record**

Run the PASS gate with `HIVEWISE_PG_DSN` set (no Postgres test may skip), then, with every secret unset:

```bash
env -u HIVEWISE_MODEL_API_KEY -u HIVEWISE_EMBED_API_KEY -u HIVEWISE_SLACK_BOT_TOKEN -u HIVEWISE_SLACK_SIGNING_SECRET -u HIVEWISE_SMTP_PASSWORD -u ANTHROPIC_API_KEY uv run --project . python -m hivewise_evals --threshold 1.0
```

and the same prefix with `--suite corpus`, `--suite team` and `--suite sources`. Expected: each exits 0; the `corpus-questions` line holds `"d18_within_one_day": true`.

Write `docs/superpowers/followups/2026-11-21-m4c2-deferred.md` from what was measured, with these sections: "Measurements at the end of the build" (the gate's counts, the four eval lines, the names of the D18 and leak modules and that they passed on Postgres); "The M4 exit" (this plan's table, each offline row with its evidence, and the pilot rows marked **not yet run** with the line `kb pilot` will be pasted into and a place beside it for when member A's session ended and when B asked, and the six unverified Slack facts as the runbook's first checks); "Rulings during the build"; "Carried to M5" (every line this plan defers, the line "Deleting or listing the app's kept Slack replies (`slack_answer` and `slack_disputed` rows' `related_id`) when a cited item is withdrawn or forgotten, with the erasure reports (ruling R2-2)" among them, and any Minor a task review records).

- [ ] **Step 6: Commit**

```bash
git add README.md CONTRIBUTING.md docs
git commit -m "docs: the Slack app, the pilot runbook, the M4c-2 record and the carries marked"
```

---

## Self-Review

**1. Spec coverage.** Each sentence of "Serving > Slack app (M4)" has its task: a mention or slash command calling `kb_answer` as the linked person (Tasks 7 and 8, through `person_caller` and `handlers.answer`); refusing users with no linked person (Tasks 7, 8 and 9, `NOT_LINKED` and nothing else); ephemeral unless config maps the channel (Tasks 7 and 8, `[slack.channels]` from Task 2); the check at every reply that each current member is linked to a reader (Task 8, `thread_scope`, uncached); the thread reply from a separate call scoped to the mapped scope (Task 8, `only_scope` and `scope`); "Otherwise it is ephemeral" (Task 8); the leak suite's thread path (Task 10); "Ask the team" calling `kb_ask` (Tasks 7 and 9). "Open questions > Confirmation", the notifier button: Tasks 3 and 9. "Identity and scopes": a linked Slack user id, now provable by the member (Task 6). "Architecture > Notifier", dispute threads among linked authors: Task 4 closes the case a changed link left. "Privacy pipeline", tool text through steps 3 and 4: `handlers.answer` and `handlers.ask`, unchanged, with the U+0000 refusal and the cap before them (Tasks 7 to 9). "Security": signature verification (Task 5), secrets (Global Constraints, Tasks 5, 6, 12), audit of every mutation (`link_slack`, `unlink_slack`, core's own for ask and confirm). "Error handling", fail soft on availability: an outage after the acknowledgement (Task 7), a model outage (Task 7), the app off (Task 5). "Evaluation and testing > End to end" and D18: Task 12. "Milestones > M4" exit: "The M4 exit" table, with the pilot half equipped by Tasks 11, 13 and 14 and claimed by none. The brief's carries: the "Decided carries" table decides every line.

**2. Step scan.** Every test step names its test and its assertions; every code step names a signature, a file and the values the spec or Slack pins. The fixed texts are given once, in Task 5's table. No step says "handle errors" without naming the error and its answer.

**3. Type consistency.** `SlackApp(client, config, signing_secret)`, `person_caller(ctx, person_id, *, only_scope=None)`, `SlackMessage(text, blocks)`, `post_private(app, *, user, channel, message) -> Sent | None`, `post_thread(app, *, channel, thread_ts, message) -> Sent | None`, `answer_message(answer, *, question, ask_scope)`, `ask_value(question, scope)` / `read_ask(value) -> AskButton | None`, `Mention`, `Command`, `BlockAction`, `redeem_code(ctx, code, slack_user) -> Redeemed`, `record_answer(ctx, answer, *, person_id, sent)`, `SLACK_ANSWER`, `SLACK_DISPUTED`, `d18_observed(store, *, since=None)`, `text_section(block_id, text)`, `request_signature(secret, timestamp, body)`, `signed(body, *, at, secret=SIGNING_SECRET)` and `slack_post(client, path, body, *, at, ...)` are spelled the same in every task that names them. The event value `ruled` is spelled the same in Task 4's record, enqueue and render.

**4. Review Focus.** Each of the five lines names its tests, and each named test is in its owning task's test step.

**5. Proportion.** Fourteen tasks, inside the brief's sixteen, so no split is proposed. Code blocks are test names with their assertions; no implementation body is written out. The fixed copy (reply texts, the page's lines, the manifest's values) is given because the tests pin it.

## Revision log

- **2026-11-21, planner (Fable 5.2).** First draft, from the spec, the M4c-1 plan's "Scope split", the three deferral records and the tree at fa4f360.
- Round 1: 14 findings; applied 14, declined 0, rejected 0. A link code is now one-use (every redemption moves the link time, rechecked inside the batch), and a thread reply also needs `conversations.info` to show the mapped channel unshared.

- Round 2: 7 findings; applied 7, declined 0, rejected 0. A link code typed in a mention is now spent at once for the mentioner (ruling R2-1), before the not-linked check, and every reply Slack keeps records its `<channel>:<ts>` as the `slack_answer` row's `related_id` for M5's erasure (ruling R2-2). (R2-3 applied)
- Round 3: 9 findings; applied 9, declined 0, rejected 0. `open_remote` now checks the saved session before the scheme, so a plain-`http` install that never signed in stays silent on the soft paths; the manifest also enables the Messages tab, and the runbook checks a proposal DM, a Confirm press and the DM fallback.
- Round 4: 5 findings; applied 5, declined 0, rejected 0. Task 8's `mentioned` helper now gives every mention a fresh `event_id`, so no test's second mention is dropped as a repeat, and the duplicate test names its one body twice.
- Round 5: 4 findings; applied 4, declined 0, rejected 0. `thread_scope` now answers in a thread only for a channel `conversations.info` shows private (`is_private` exactly `True`) and unshared (ruling R5-1), and `redeem_code` refuses a code once any `link_slack`, `unlink_slack` or `update_person` row on its person is at or after its sealed `iat` (ruling R5-2).
- Round 6: 4 findings; applied 4, declined 0, rejected 0. The duplicate-event test now asks a question the platform fact answers, with the team linked and in the channel, so its one thread reply is countable, and D18's leak check reads only the kept `/slack/*` POST responses, never the link page that shows the code.
- Round 7: 2 findings; applied 2, declined 0, rejected 0. Task 6's code-leak test now reads only the kept `/slack/commands` responses, never the recorded link page or request bodies, and the runbook gives the Compose tier's `docker compose exec server` form of `kb status` and `kb pilot`.
- Round 8: 3 findings; applied 3, declined 0, rejected 0. A disputed reply's citations are now audited `slack_disputed`, so `kb pilot` counts only answered replies toward D18, and the main.run test checks the worker side first with the session secret set.
- Round 9: 2 findings; applied 2, declined 0, rejected 0. `answer_mention` now runs `thread_scope` again right before a scoped answer is sent and posts it in the thread only when the mapped scope still holds, otherwise privately, so a member who joins during the model call sees nothing.
- Round Fable 1: 6 findings; applied 6, declined 0, rejected 0. Every Slack job (command, mention and press) is now handed to `background` through `reporting`, so a job that raises answers `FAILED` on all three routes, each pinned by a test; the runbook names `settle_hours`, `facet_grace_hours` and a hand-run `kb harvest` for the D18 run.
- Round Fable 2: 5 findings; applied 5, declined 0, rejected 0. A question opened from Slack now records `where` as `<workspace url> channel <channel id>`, since `kb_ask` redacts `where` and its high-entropy rule masked the `archives/` path; the test asserts the unmasked link by a bare boolean. (controller wording applied)
