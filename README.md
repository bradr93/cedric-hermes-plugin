# Cedric plugin for Hermes

The Hermes side of the Cedric iPhone app. This repo is published from the app's own repo: open
issues and changes there, not here.

```
hermes plugins install bradr93/cedric-hermes-plugin --enable
hermes cedric enable-all
hermes gateway restart
```

Update with `hermes plugins update cedric`, then `hermes cedric enable-all` and a restart.
There's nothing to configure.

## Every bot needs its own copy

Hermes turns plugins on per bot (each bot is a profile, `hermes -p <bot>`), so an install covers
only the profile it ran in. A bot without the plugin logs nothing for the Made tab, and Hermes
answers the app's calls for that bot with "unknown method".

- `hermes cedric status` lists every bot once (`default` is the root) and whether it has it.
- `hermes cedric enable-all` turns it on for every bot that lacks it, from this same copy. It's
  safe to run again: bots that have it are left alone. Then `hermes gateway restart`.
- The app does the same from a bot's Made tab ("Turn on for all bots"), then restarts Hermes.
  Bots made in the app get it straight away.

How it copies itself (`bots.py`): it publishes its own folder into the bot through Hermes's
install transaction (`plugins_transaction.publish_plugin`) with its own install record (source
and exact commit), then turns it on with Hermes's own toggle (what `hermes plugins enable` and
the dashboard use). It never takes a source from anyone, only a bot name Hermes lists.

If that fails, `enable-all` prints one command that installs the same commit with Hermes's own
installer instead:

```
for b in scout pip; do hermes -p "$b" plugins install https://github.com/bradr93/cedric-hermes-plugin.git --ref <commit> --force --enable; done && hermes gateway restart
```

`--ref` matters: without it Hermes clones the default branch, which may not have this version.

## What it adds

`plugin.cedric.status` lists these in `features`, and the app checks for one before it uses it.

| Feature    | Since | What it does |
|------------|-------|--------------|
| `pairing`  | 0.1.0 | `hermes cedric pair` shows a QR code; sign-in without a browser (`auth.py`) |
| `made`     | 0.2.0 | Logs the files, notes and links each bot makes, for the app's Made tab (`made.py`) |
| `push`     | 0.3.0 | Registers the app's push tokens with Cedric's push relay (`dashboard/`) |
| `handoffs` | 0.4.0 | Adds Hermes's `hermes-bots` marker to each bot so `message_agent` handoffs work (`handoffs.py`) |
| `handoff-review` | 0.5.0 | Asks you before a bot messages another bot, through Hermes's approval gate (`handoffs.py`, below) |
| `cards`    | 0.4.0 | The `cedric:cards` skill: bots write card blocks (below); `choice` cards since 0.5.5, `place` since 0.5.6 |
| `usage`    | 0.4.0 | `plugin.cedric.usage.windows`: each plan's usage windows as numbers (`usage.py`) |
| `bots`     | 0.4.1 | `plugin.cedric.bots.list` / `bots.enable {bot}`: turn this plugin on for other bots (`bots.py`) |
| `link-preview` | 0.5.1 | `plugin.cedric.link.preview {url}`: a link's title, description and picture, fetched here (`link_preview.py`) |
| `turn-context` | 0.5.2 | A short hidden note on each turn sent from Cedric: reply for a phone, use Cedric's cards (`turn_context.py`, below). 0.5.5: send an email card's draft only after the Send tap (#334); the note lists `choice` cards (#248). 0.5.6: and `place` cards (#302). 0.5.7: reads the turn's client through the plugin's own `ctx` (#364) |
| `inbox`    | 0.6.0 | `plugin.cedric.mail.*`: let bots work in your own inboxes through Hermes's `himalaya` skill, sends held for your Send tap (`mail.py`, below) |
| `inbox-adopt` | 0.6.1 | `plugin.cedric.mail.adopt`: use inboxes already set up in himalaya by hand (listed as `found` by `mail.status`); bots without Hermes's himalaya skill get it when chosen (#458). 0.6.2: the user's own himalaya 1.2 is used before Cedric's copy, which is installed only when there's none. 0.6.3: `himalaya … --help`/`--version`/`help` never spends the Send tap's one-turn grant. 0.11.0: a receipt on Cedric's own copy, so a plugin update can upgrade it; plain reasons for keychain and sign-in inboxes; a send cut off by a broken connection says it may already have been sent (#464) |
| `mail-draft` | 0.6.4 | `mail.draft.check` checks the connected IMAP account and bot. `mail.draft` exports the parent, appends one MIME reply to Drafts and marks it as a draft. No SMTP or Send grant. |
| `pins`     | 0.8.0 | `plugin.cedric.pins.list | add | remove {profile?, session_id, row_id?, snippet?}`: each chat's pinned messages, kept in the bot's `pins.db`; the bot is told about them on every turn of that chat when they change (`pins.py`, below) |
| `apple-reminders` | 0.8.1 | `plugin.cedric.reminders.skip_occurrence {bot, job_id, expected_next_run_at}`: a repeating reminder ticked in Apple Reminders before it's due skips that one run; later runs stay (`reminders.py`, #404) |
| `threads`  | 0.9.0 | `plugin.cedric.threads.link | list | get {profile?, session_id, thread_session_id?, row_id?, snippet?, boundary_row_id?}`: which Hermes branch is the thread of which message (one per message), with a copy of the message; `list` answers each thread's replies count and last reply time (`threads.py`, #508). 0.9.1: the count is messages only (yours and the bot's answers), not tool rows or the bot's lines before a tool (#508). 0.9.2: each thread carries its newest such message as `last_reply: {role, snippet}` (null before one) for the app's reply peek card |
| `apple-reminder-lists` | 0.10.0 | Selected Apple lists and queued ticks shared by this Hermes root (`apple_reminders.py`, #405) |
| `reactions` | 0.12.0 | Bots can react to your messages in the chats Cedric shows, and hear once about the reactions you left (`reactions.py`, below, #559). Event: `plugin.cedric.message.reaction {row_id, reactions, role}` |

**Shared Apple lists** start empty. The iPhone sends `plugin.cedric.reminders.sync` with
a per-server installation UUID (`phone_id`), `lists` (list_id, title) and open `items` (item_id, list_id, title, editable, optional due_at in
epoch seconds). Each sync replaces only that phone’s snapshot. Notes are never uploaded.
Removing a list erases its snapshot and past receipts on the next sync. A pending tick
leaves only a failed chat receipt for seven days, with no item, list or phone details.
The phone sends `access_lost: true` when iOS has withdrawn permission.
Two empty arrays stop sharing from that phone. Other phones keep their own choices. Hermes keeps the snapshot in
`<root>/plugin-data/cedric/apple_reminders.sqlite` (mode 0600). As with other bot tools,
anything already returned in a conversation may remain in its history.

While lists are shared, `apple_reminders` can list the last snapshot and queue a completion.
The tool returns `waiting_for_phone` and sends an empty `plugin.cedric.reminders.action_queued`
event. Sync returns pending actions and seven days of results in `actions`. The phone checks
the exact item, list, title and edit permission before ticking. It retries any saved
`plugin.cedric.reminders.ack_action {phone_id, action_id, status}` (done or failed) before sending
a fresh snapshot. A pending request expires after 24 hours. The originating bot learns the
result once on its next turn in that chat.

`plugin.cedric.reminders.receipts {}` lets a chat on another device show the change in place
without asking for Apple access. It returns the action ID, profile, session, list name, time and
status, plus the tool call ID and failure reason when available. The empty `plugin.cedric.reminders.receipts_changed` event signals a refresh.

Since 0.8.2, `plugin.cedric.strays.list` names copies of this plugin an earlier update left in
another folder of `plugins/` (Hermes's own install records: from Cedric's source, with no
manifest or a second `name: cedric`). The app removes them through Hermes after an update
(`strays.py`, #465). It isn't in `features`: the app just asks, and an older plugin doesn't answer.

Settings, all optional (`hermes config set plugins.entries.cedric.settings.<name> <value>`):

- `address`: the address in pairing QR codes. Filled by the app when empty.
- `relay_url`: the push relay. Default `http://127.0.0.1:8651`.
- `handoffs`: `off` stops the plugin adding the `hermes-bots` marker.
- `handoff_review`: `off` sends handoffs without asking.
- `turn_context`: `off` stops the hidden note on Cedric's turns (below).
- `reactions`: `off` stops bots reacting, and the note about your reactions (below).

## Your inboxes (#340)

Settings → Email → **Let bots work in my inbox** in the app. Different from Hermes's email
channel ("Give a bot its own email address"), where people email the bot.

```
plugin.cedric.mail.status      himalaya's state, the inboxes, every bot (plugin? skill?)
plugin.cedric.mail.add         {address, password, provider, imap_*?, smtp_*?, bots} → test, then keep
plugin.cedric.mail.test        {address}: list folders, read 1 envelope, SMTP sign-in (sends nothing)
plugin.cedric.mail.bots.set    {address, bots}: the himalaya skill on for them, off for the rest
plugin.cedric.mail.remove      {address}: for an adopted inbox, Cedric only forgets it
plugin.cedric.mail.adopt       {address, name?, bots}: use an account already in config.toml (#458)
```

- **himalaya 1.2.0** goes to `~/.local/bin` (on the Terminal tool's PATH), from the release
  pinned in `mail.py`, checked against its sha256. Not the latest: Hermes's skill is written for 1.2,
  and himalaya 2 and 3 changed the commands and refuse 1.2's config.
- **Their himalaya first (0.6.2).** Hermes appends `~/.local/bin` after the gateway's PATH, so a
  himalaya the user installed is the one the bots run, and Cedric uses that same one for tests
  and feature checks. `mail.status` says `himalaya.state: "ok"` with `source: "theirs"` (or
  `"cedric"`) and its `path`. Cedric installs its copy only when there's no himalaya at all. A
  himalaya that isn't 1.2 is `other_version` (with `other: {path, version}`): `mail.add` and
  `mail.adopt` refuse with that code and install nothing beside it.
- **Cedric's own build (#464).** Built from the same upstream tag, with two features the official
  download leaves out: `keyring` (passwords in the computer's keychain) and `oauth2` (Google or
  Microsoft sign-in). It's a modified himalaya, with two patches to email-lib, the mail library inside
  it: sending renews an expired sign-in, and an email is never sent again by itself when the
  connection breaks (upstream's own fix, not released yet). Each archive holds both patches, `MODIFIED.md` and the MIT
  licences, and `himalaya --version` names the release and the patches on its `git:` line. `HIMALAYA_RELEASE_TAG` in `mail.py` names its release in this
  repo; while that's empty, the official 1.2.0 archives are used. A daily GitHub Action proposes
  the next one. Cedric's copy has a receipt beside it (`~/.local/bin/.cedric-himalaya.json`), and a
  plugin update that changes the pins upgrades it in place when Hermes restarts. A himalaya with no
  receipt, or changed since, counts as yours and is never replaced.
- **Keychains.** A Linux server needs a Secret Service (GNOME Keyring, KWallet) on its session bus.
  Without one, a keychain inbox comes back `readable: false` with a `reason`, `mail.adopt` answers
  `keyring_unavailable`, and the other inboxes keep working. On a Mac, a password another program
  saved opens a dialog on the Mac's own screen the first time: choose Always Allow. macOS can ask
  again after himalaya itself is updated.
- **Google and Microsoft sign-ins** renew by themselves for reading and, in Cedric's build, for
  sending, with the new tokens kept in the keychain. The official himalaya 1.2.0, or one you built
  yourself, never renews the separate token it sends with, so sending fails once that expires (about
  an hour) until you sign in again. When a sign-in can't be renewed, the bot is told so in plain
  words, above himalaya's error. Tokens kept in `config.toml` or behind a command can't be saved
  back: they renew on every use, which stops working if your provider changes the refresh token each
  time (Microsoft does).
- **The app password is a Hermes secret**: `CEDRIC_MAIL_<ADDRESS>_PASSWORD` in the root `.env`.
  `~/.config/himalaya/config.toml` holds only `backend.auth.cmd`, which runs `mail_secret.py`
  to read it at sign-in. Cedric writes only its own blocks (between `# >>> cedric mail` lines)
  and leaves the rest of the file alone. A failed test keeps nothing.
- **Sending waits for you.** The `pre_tool_call` hook blocks a `himalaya` send (`message
  send|reply|forward|write`, `template send`) unless the turn is your Send tap in Cedric, and
  then lets one through. It also blocks every `himalaya` call from a bot you didn't choose.
  It can't see mail sent another way (a script talking SMTP itself).
- Every chosen bot needs this plugin (the gate runs in each bot): `hermes cedric enable-all`.
- **Already using himalaya (#458).** `mail.status` lists config.toml's hand-made accounts as
  `found` (address, toml name, backends, and how the password is found: `command`, `keyring`,
  `plain`, `oauth2`; never the secret, and never the command, which can hold one). `mail.adopt`
  records one in Cedric's manifest and turns the skill on for its bots; the file and its password
  setup are never written. Its Test runs himalaya against the user's own file (SMTP sign-in isn't
  checked: Cedric doesn't hold that password). Remove only forgets it. `mail.add` for an address
  set up by hand answers `{code: "exists_by_hand", address, name}` before anything is installed or
  saved, so the app can offer to adopt it; a config.toml that isn't TOML is `config_invalid`.
- **When this himalaya can't read them.** The official 1.2.0 archives are built without `keyring`
  and `oauth2` (`himalaya --version`), and one such account stops it reading the whole file. A
  himalaya of the user's own built with them reads those accounts (features come from the one in
  use). Each
  found row says what it `needs` and whether the himalaya here is `readable` for it; `status`
  lists the ones it can't read as `unreadable`. `mail.adopt` refuses such an account
  (`unsupported_auth`), `mail.add` refuses while one is in the file (`config_unreadable`), and a
  test names the reason.
- **The skill comes with the choice.** A chosen bot without Hermes's bundled himalaya skill gets it
  first (`tools.skills_sync_bundled_ops.ensure_bundled_skill`, what `hermes skills install
  himalaya` runs). `skills` says `added` for those; a bot it fails for is `failed`, with why in
  `skill_errors`, and the others still get it.
- **The gate is per bot, not per account.** A chosen bot may run himalaya against every account
  in config.toml, adopted or not, and sends from any of them still wait for the Send tap. With no
  inboxes in Cedric at all, every bot with this plugin is blocked from himalaya.

## Turn context

Each turn sent from the Cedric app gets a short note for the model only (`turn_context.CONTEXT`,
about 145 tokens): it's replying in an iPhone app, so keep it short, and which cards Cedric draws
(an email draft is an `email` card, sent only after the person taps Send on it or says so, #334), that other apps' cards don't show in Cedric, and to call
`message_agent` to message another bot (and, while handoff review is on, that Cedric shows its
own review card). The bot
then uses Cedric's cards even when another plugin's note asks for its own.

- **How:** Hermes's `pre_llm_call` hook returns `{"context": "..."}`. Hermes adds it to the user
  message the model sees, never to the system prompt. On a text turn it stays out of the stored
  message, so the bubble shows only what you typed. On a photo turn Hermes stores it with the
  message and marks the typed part (`display_metadata.typed_ask`); the app shows only that part
  from #312 (`fix/m4-hide-injected-context`) on. An app without #312 shows the note in your
  photo-turn bubbles, as it already does for other plugins' notes.
- **Which turns:** only turns whose connection said it is Cedric. The app announces
  `client.capabilities {client: {name: "cedric", kind: "mobile"}}` after connecting (on a Hermes
  that lists `client-identity-v1`), Hermes stamps that label on every turn the connection sends,
  and the hook reads it with `hermes_cli.plugin_session.turn_client()`. Telegram, Discord, cron,
  webhooks, the Desktop and the dashboard send no such label, so they never get the note. It's a
  label the client chose, not a sign-in, so it only decides whether to add a hint.
- **Group chats:** a room member's turn has no client label (Hermes's room driver sends it).
  Its session is Hermes's room plumbing: source `bot_room`, titled `Group: <room_id>`. Cedric
  makes every room as `cedric-<uuid>`, so a `bot_room` session titled `Group: cedric-…` gets a
  smaller note (`GROUP_CONTEXT`, about 100 tokens): keep it short, the same card rule as a chat
  (Cedric's group screen draws card blocks since #316), other apps' cards don't show. No
  `message_agent` line: a room has no handoff review card. The title is read once per
  session with Hermes's storage reader. Rooms made elsewhere (the Desktop) get nothing, even if
  you open them in Cedric.
- **Not covered:** turns no Cedric connection sent in a chat you use in Cedric: a bot's handoff
  reply, a background process or Kanban wake.
- **Cost:** about 145 tokens per Cedric chat turn, 100 in a group (tiktoken; other tokenizers
  differ a little). Hermes replays each turn's note in later requests
  (so the prompt cache stays stable) until the chat is compacted.
- **Order:** Hermes joins every plugin's note in the order the plugins loaded, so the note says
  outright that Cedric's cards win inside Cedric.

## Reactions

**Bots react (`cedric_react`).** Hermes's own `react_to_message` is offered only with
`display.message_reactions` on, which is off by default. This tool fills that gap. It saves through Hermes's own store, like any reaction, and tells the open app
with `plugin.cedric.message.reaction` (the same fields as Hermes's `message.reaction`).

- **Which chats:** ones that have had a turn from Cedric since the gateway started. The toolset is on for local
  chats only, `llm_request` middleware takes the tool off the list the model reads anywhere else, and
  the tool refuses there too. Not in groups (Hermes keeps no reactions in them) or for delegated children.
- **Hermes's own tool wins.** Where a chat offers `react_to_message`, `cedric_react` is hidden, so a bot
  has one or the other. Both save the same one reaction per message. The plugin never changes
  `display.message_reactions`. When you do, new chats get Hermes's tool within 30 seconds; a chat
  already going keeps the one it has until Hermes restarts.
- **How often:** the description asks for now and then, never two in a row, never instead of an answer.
  Hermes treats a turn with no words as failed, so a bot always writes a reply too: a reaction can't
  be the whole answer.

**The bot hears about yours, once.** The next turn of that chat, from any client, carries a short hidden
note: which emoji, on which message. Reacting never starts a turn.

- "Once" is Hermes's own `seen` flag, so Hermes and the plugin never both tell it.
- Taken off before the next turn: nothing is said. Changed after the bot heard: the new one is said once.
- If that turn fails before it's saved, or you Edit & resend or Retry it, the note goes with the next
  one, as long as the reaction is still there (`plugin-data/cedric/reactions.db` keeps track). A
  compaction doesn't repeat it.
- Reactions from before a New topic aren't said in the new one.

## Handoff review

Hermes's `message_agent` sends the moment a bot calls it; Hermes itself has no review step.
This plugin adds one with a `pre_tool_call` hook that answers `{"action": "approve"}`, so Hermes
asks through its normal approval gate. Every client shows it as an approval:

- `command`: `<message_agent> (plugin approval rule)`
- `description`: `Message for Scout (@scout):`, a blank line, then the message exactly as Scout
  will read it (plus `Constraints:` / `Reply needed:` lines when the bot set them)

Allow sends it; Deny or the gate's timeout (`approvals.timeout`, 300 s) sends nothing and tells
the bot. "Always" (allowlist rule `cedric:handoff`) stops the asking for every handoff.
`approvals.mode: off` skips the gate; `smart` lets Hermes's guardian model decide.

## Link previews

`plugin.cedric.link.preview` with `{"url": "https://www.lner.co.uk/"}` fetches the page on this
server, so the site sees the Hermes host, never the iPhone:

```json
{"ok": true, "url": "https://www.lner.co.uk/", "final_url": "https://www.lner.co.uk/",
 "title": "LNER | Book train tickets", "description": "Fares to Leeds, York and Edinburgh.",
 "site_name": "LNER", "image_url": "https://www.lner.co.uk/og.jpg",
 "image": {"mime": "image/jpeg", "data": "<base64>", "width": 600, "height": 315},
 "fetched_at": "2026-12-09T09:00:00Z"}
```

- `title`, `description` and `site_name` come from Open Graph tags, then Twitter tags, then
  `<title>` and `<meta name="description">`. Each is one line of plain text (at most 200, 500
  and 100 characters); any of them can be `null`.
- `image` is the page's `og:image`, shrunk here to at most 600 px and re-encoded as JPEG (PNG when
  it has transparency), at most 200 KB, or `null`. **Never load `image_url` or `final_url` from
  the phone:** that would show the site the iPhone's IP again. They're there to compare and copy.
- A failure is an answer, not an error: `{"ok": false, "url": "...", "reason": "...", "fetched_at": "..."}`.
  `reason` is one of `blocked` (not a public http(s) page on port 80 or 443), `unreachable`,
  `timeout`, `redirects` (more than 4), `http_error`, `not_html`, `no_preview` (nothing to show).
  The app then shows the link card as text. Only a missing `url` is an RPC error.
- Results are cached in memory: 6 hours, failures 10 minutes, 256 links or 16 MB at most. Two
  calls for the same link at once share one fetch.

What keeps it safe, since any signed-in client can ask it for any URL:

- Only `http` and `https`, ports 80 and 443, no `user:pass@`, 2,048 characters at most.
- The host is resolved once and every address must be public: no loopback, private (10/8,
  172.16/12, 192.168/16, fc00::/7), link-local (169.254/16 and cloud metadata, fe80::/10),
  shared or tailnet (100.64.0.0/10), multicast or reserved, including an IPv4 address inside an
  IPv6 one. It then connects to that checked address (the name goes only in `Host` and TLS),
  so DNS can't swap in a private address afterwards. Each redirect is checked again.
- One 8-second deadline for the page and its image, even for a server that sends a byte at a
  time, DNS included. At most 512 KB of HTML is read; an image over 3 MB, an SVG, or one over 12 megapixels is
  left out. Pages must be `text/html`; nothing compressed (`Accept-Encoding: identity`).
- No cookies, no credentials, and a generic User-Agent: `Mozilla/5.0 (compatible; link-preview)`.
- The answer never says which address a host resolved to.
- One switch for the end-to-end rig only: `CEDRIC_E2E_LINK_PREVIEW=<name>.test:<port>` in the
  gateway's environment makes that one `.test` name (never a real site) reach a page on this
  host's `<port>`, while the address check still runs and 127.0.0.1 stays refused. It's read
  from the environment, never from a plugin setting, so no client can turn it on. Don't set it
  on a real Hermes.

## Usage windows

`plugin.cedric.usage.windows` with `{"profile": "scout", "providers": ["anthropic"]}` (both
optional; providers default to `openai-codex` and `anthropic`) reads each plan's limits live,
with that bot's own logins, the way Hermes's `/usage` does:

```json
{"providers": [{"provider": "anthropic", "plan": "Max", "fetched_at": "2026-12-08T09:00:00Z",
                "unavailable_reason": null,
                "windows": [{"label": "Opus week", "used_percent": 81.0, "reset_at": "2026-12-11T16:00:00Z",
                             "scope": "model", "unavailable_reason": null}]}]}
```

- `scope` is `account` (running out stops the whole login) or `model` (one model family only).
- A window Hermes couldn't measure has `used_percent: null` and a reason. Never show it as 0%.
- A provider-level `unavailable_reason` means the login can't report limits (an API key). With
  `read_failed: true` the read itself failed: keep the last numbers. A provider with no login in
  that bot is left out.

## Card blocks (schema v2)

The `cedric:cards` skill (`skills/cards/SKILL.md`) teaches a bot to add a card block after
its normal sentence when a reply carries a structured result. The block is a fenced code
block with the info string `cedric-card`, holding one JSON object:

````
```cedric-card
{"type": "link", "v": 1, "title": "Leeds trains", "text": "LNER's Friday fares to Leeds start at £34.", "data": {"url": "https://www.lner.co.uk", "site": "LNER"}}
```
````

| Field   | Type    | Required | Meaning |
|---------|---------|----------|---------|
| `type`  | string  | yes      | The card type, `[a-z0-9_-]+` (types below) |
| `text`  | string  | yes      | The whole card as plain text. Shown whenever the app can't draw the card |
| `v`     | integer | no       | Schema version, `1` when missing. `3` for `place`; `2` for `choice`, and for weather that uses a v2 field; the other types stay `1` |
| `title` | string  | no       | A short label |
| `data`  | object  | no       | The type's fields |

Types, and their `data` (v2 adds `choice`, v3 adds `place`; skill 1.5.0, plugin 0.6.0):

| `type`      | `data` |
|-------------|--------|
| `weather`   | `place`, `date` (YYYY-MM-DD), `high_c`, `low_c`, `summary`; v2 (below): `now_c`, `feels_c`, `condition`, `is_night`, `rain_chance`, `hours` |
| `link`      | `url` (required, an `https://` page), `site` |
| `event`     | `start` (ISO 8601, required), `end`, `place` |
| `email`     | `to`, `subject`, `body` (required), `reply_to` (`{"thread", "account"}`), `can_send` (bool) |
| `checklist` | `items` (required): `[{"text": "…", "done": false}]` |
| `shipment`  | `carrier`, `tracking`, `status`, `eta` (YYYY-MM-DD) |
| `choice`    | `options` (required): 2–4 of `{"label", "detail", "reply"}`; `label` ≤ 40 characters and unique, `detail` ≤ 24 |
| `place`     | `name` (≤ 80), `address` (≤ 300, one line), `lat`, `lon` (an address, or both lat and lon, required) |

- `shipment` `status` is one of `ordered`, `shipped`, `in_transit`, `out_for_delivery`, `delivered`,
  `exception`. The app draws the first five as a 4-step bar (`shipped` and `in_transit` share a
  step); anything else shows as words.
- `choice` (`"v": 2`): `title` is the question. Only at the end of a reply, as next steps; a bot
  that needs an answer to carry on uses the clarify tool instead. A tap sends `reply`, else
  `label`, as the person's message, so `reply` must make sense alone. The card closes when it
  isn't the newest message or a turn is running; the app reads "You picked …" from the next
  message, never storing it.

```cedric-card
{"type": "choice", "v": 2, "title": "Which train should I book?", "text": "Which train should I book? The 10:03 (£12.40, 23 min) or the 11:15 (£9.80, 41 min).", "data": {"options": [{"label": "10:03 · £12.40", "detail": "23 min", "reply": "Book the 10:03 train"}, {"label": "11:15 · £9.80", "detail": "41 min", "reply": "Book the 11:15 train"}]}}
```

- `place` (`"v": 3`, #302): one real place. Give `lat`/`lon` only when a tool gave them (never
  guess; give the full address instead), and one place per card. Coordinates win when both are
  given; `0,0`, one coordinate alone or one out of range is bad data. The app geocodes an address
  on the phone with Apple Maps, draws a map, and opens Apple Maps (or Google Maps, when the person
  picks it) on tap.

```cedric-card
{"type": "place", "v": 3, "title": "Brew Lab", "text": "Brew Lab, 6–8 South College Street, Edinburgh EH8 9AA.", "data": {"name": "Brew Lab", "address": "6–8 South College Street, Edinburgh EH8 9AA"}}
```

Weather v2 (#335, plugin 0.5.5, skill 1.3.0) adds the weather now and the next hours. Every
field is optional; the card draws what arrived and needs one of `now_c`, `high_c`, `summary` or
one good hour. Temperatures are °C, −90 to 60; `rain_chance` is 0 to 100. `condition` is one of
`clear`, `partly_cloudy`, `cloudy`, `fog`, `drizzle`, `rain`, `heavy_rain`, `sleet`, `snow`,
`thunder`, `wind` (an unknown word just draws no glyph). `hours` holds up to six
`{"time": "HH:MM", "temp_c", "condition", "rain_chance", "is_night"}`, `time` local to the place;
a bad hour is dropped, not the card. The skill sends `"v": 2` only when it sets a v2 field, so a
v1-shaped card still draws on older apps.

````
```cedric-card
{"type": "weather", "v": 2, "title": "Whitby now", "text": "Now 9° and partly cloudy, feels like 6°.", "data": {"place": "Whitby", "now_c": 9, "feels_c": 6, "condition": "partly_cloudy"}}
```
````

How the app reads a block:

- A closed `cedric-card` fence whose JSON is an object with a string `type` and `text` is a card.
- The app draws the eight types natively (`event`, `link`, `email`, `weather`, `checklist`, `shipment`,
  `choice`, `place`). Any other
  type, a `v` newer than the app knows, or `data` that's missing or fails its checks shows its
  `title` and `text` with "Shown as text" (STATES-AUDIT C30, C30-2).
- A fence that's still streaming shows a loading card, never the JSON. A fence left open when the
  reply ends, or JSON that doesn't parse or lacks `type` or `text`, shows as an ordinary code
  block, so nothing is hidden.
- Any other client (the Webapp, Telegram) shows the block as a small code block, which is why the
  bot always writes its sentence too.

### Sending an email card (#334)

An `email` card may carry two optional fields. `can_send: true` says the bot has a mail tool
that can send this draft. `reply_to` names the email it answers: `thread` is the id the bot's
mail tool uses for that thread, `account` the address it sends from. In a Bot Chat (not a
group) Cedric then shows **Send**. The person taps it and confirms in "Send this email?", and
Cedric posts an ordinary message, `Send the email to <to> ("<subject>")`, plus `, as a reply in
its thread` when `reply_to` is set. That tap is the approval: the bot sends exactly that draft
with its own tool (in the thread when `reply_to` is set) and replies with one short line. The
app never sends mail itself. Without `can_send` the card offers Open in Mail and Copy only;
Apple's compose sheet can't set In-Reply-To, so Open in Mail always starts a new email.

```cedric-card
{"type": "email", "v": 1, "title": "Reply to Eufy", "text": "A reply to Eufy support about the camera warranty.", "data": {"to": "uk.support@eufy.com", "subject": "Re: Camera warranty claim", "body": "Hi, the camera is still under warranty. Could you send a replacement? Thanks, Brad", "reply_to": {"thread": "18c2f0a9e3b1d4a7", "account": "brad@example.com"}, "can_send": true}}
```

## Pinned messages (#398)

The app's pinned bar. Hermes can't pin one message, so each bot keeps its chats' pins in
`plugin-data/cedric/pins.db` (20 per chat, 500 characters each).

```
plugin.cedric.pins.list     {profile?, session_id}                  → {chat, pins: [{row_id, role, snippet, pinned_at}], max}
plugin.cedric.pins.add      {profile?, session_id, row_id, snippet} → {pin, count, chat}   or {error}
plugin.cedric.pins.remove   {profile?, session_id, row_id}          → {removed, count, chat}
event  plugin.cedric.pins.changed {chat, count}                     to the chat's other viewers
```

- A chat's pins are kept under its first session, so they survive a compaction that rotates
  segments and a New topic (`_reset_from`). A branch is its own chat.
- A pin whose message a rewind took back (Edit & resend, Retry, `/undo`) is dropped; one a
  compaction archived stays (the chat still shows it).
- `pre_llm_call` adds `[Pinned messages in this chat …]` to a turn when the pins changed or the
  copy the bot had left its context, on every turn of that chat, whoever sent it.
