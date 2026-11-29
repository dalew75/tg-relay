Telegram Message Relay
======================

Watches Telegram chats (channels, groups, and private DMs) as a normal user
account and publishes message metadata to NATS. Sources can be seeded from
`RELAY_MAP` at startup or added at runtime with `/allow`.

This is **not** a Telegram bot. It authenticates like Telegram Desktop and
runs as your user account.

Configuration
-------------

1. Register a Telegram App at [my.telegram.org](https://my.telegram.org/).
2. Set `API_ID` and `API_HASH` in a `.env` file or your environment.
3. Set `RELAY_MAP` and `NATS_SERVER` (see below).
4. Optionally set `SESSION_NAME` for session file location. Full paths are
   accepted; use a persistent path in Docker/Dokku.
5. Optionally set `ALLOWLIST_PATH` (default `data/allowlist.json`) for
   runtime allowlist storage.

Required environment variables:

| Variable | Description |
|----------|-------------|
| `API_ID` | Telegram API ID |
| `API_HASH` | Telegram API hash |
| `RELAY_MAP` | Comma-separated `source_id:label` pairs that seed the allowlist at startup |
| `NATS_SERVER` | NATS server URL |

Common optional variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `SESSION_NAME` | `session` | Telethon session file path |
| `NATS_SUBJECT` | `telegram-messages` | NATS subject for published messages |
| `NATS_USER` | *(empty)* | NATS username |
| `NATS_PASS` | *(empty)* | NATS password |
| `ALLOWLIST_PATH` | `data/allowlist.json` | Persisted runtime allowlist |
| `MGMT_GROUP` | *(empty)* | `source_id:label` for the management group used when `MGMT_NOTIFY=True` |
| `MGMT_NOTIFY` | `False` | Post pending-approval notifications to `MGMT_GROUP` (off by default) |
| `RELAY_OUTGOING` | `False` | Also publish messages sent by the relay account itself in allowed sources (commands are never published) |
| `DEBUG` | unset | `1` also logs each relayed message's text. Without it the log holds only the message id, source, destination and length |
| `FORWARD` | `True` | Legacy forwarding for unmapped messages via `default` destinations |
| `SOURCES_SUBJECT` | `tg-relay.sources` | NATS request/reply subject of the [Sources API](#sources-api) |
| `SOURCES_EVENT_SUBJECT` | `tg-relay.sources.event` | Where every allowlist change is announced |
| `SEND_SUBJECT` | `tg-relay.send` | NATS request/reply subject of the [Send API](#send-api) |
| `REACT_SUBJECT` | `tg-relay.react` | NATS request/reply subject of the [React API](#react-api) |
| `REACTIONS_SUBJECT` | `telegram-reactions` | Where reaction counts on messages in allowed sources are published |
| `HISTORY_API_SUBJECT` | `tg-relay.history` | Request/reply: a page of an allowed source's older messages ([History API](#history-api)) |
| `IMPORT_SUBJECT` | `tg-relay.import` | Request/reply: import older messages into the store ([History API](#history-api)) |
| `HISTORY_SUBJECT` | `telegram-history` | Where imported history batches are published |
| `IMPORT_LIMIT` | `200` | Messages imported by default (and when a source is allowed) |
| `IMPORT_ON_ALLOW` | `true` | Import a source's recent history when it becomes allowed |

Why do I have to register an App?
---------------------------------

This relay acts like a normal Telegram user. To make that work, it must be
registered as a Telegram client, like Telegram Desktop. Registering an app is
quick — see [Telegram's API ID guide](https://core.telegram.org/api/obtaining_api_id).

Setting up RELAY_MAP
--------------------

`RELAY_MAP` seeds the allowlist when the relay starts. Each entry is
`source_id:destination_label`, and multiple entries are separated by commas.

Use numeric chat/user IDs. Run [listchannels](#listchannels) to discover IDs.

Example (one label per source):

```
RELAY_MAP=-1001234567890:MyChannel,-1009876543210:OtherChannel
```

Each seeded source is published to NATS with `channelName` set to its
destination label. Entries seeded from `RELAY_MAP` cannot be removed with
`/remove` until you delete them from `RELAY_MAP` and restart.

**Note:** Because entries are comma-separated, a single `RELAY_MAP` entry
cannot safely contain multiple comma-separated destination labels. Use `/allow`
or edit `ALLOWLIST_PATH` for multi-destination sources.

Runtime allowlist (`/allow`, `/remove`, `/disallow`, `/reset`, `/list`)
------------------------------------------------------------------------

After startup, the relay keeps an allowlist in memory and persists runtime
changes to `ALLOWLIST_PATH`. Each entry has a `status`:

- `allowed` — relay messages to NATS
- `pending` — seen but not approved; no relay
- `denied` — explicitly ignored; no relay

Commands are sent **as the relay account** (outgoing messages from the logged-in
user). They are not bot commands and are not sent by people DMing the account.

By default, other outgoing messages from the relay account are not published.
Set `RELAY_OUTGOING=true` to publish them for `allowed` sources too (useful for
summarizing whole conversations). Outgoing messages never mark a source `pending`,
but the first one in an unknown chat logs the `New source ... /allow` hint.
Avoid running commands inside an allowed chat with this enabled, since the
relay's command replies may be published as well; use Saved Messages instead.

When `MGMT_NOTIFY=True` and `MGMT_GROUP` is set (for example
`1888203970:BotDevGroup`), the **first** message from a new source is posted once
to that group with source metadata and a message preview. By default
`MGMT_NOTIFY=False`; new sources are marked `pending` in `ALLOWLIST_PATH`
silently so you can edit `data/allowlist.json` manually (`allowed`, `denied`, or
`pending`).

`MGMT_GROUP` is separate from `RELAY_MAP`: listing a group in `RELAY_MAP` only
allowlists it as a relay *source*. To receive pending-approval notifications
*in* BotDevGroup, set both `MGMT_GROUP=1888203970:BotDevGroup` and
`MGMT_NOTIFY=True`.

Messages in `MGMT_GROUP` are never relayed, even if the group is also in
`RELAY_MAP`; use a different chat as a relay source.

### `/allow` — start relaying a source

Allow a channel, group, or **private DM** and publish its messages to NATS.

**Reply to a message** from the source:

```
/allow
/allow My Label
/allow Label One,Label Two
```
When the command is a Telegram reply, the relay reads the source ID from the
replied message automatically. `/allow` derives the label from that source's
username, title, or name; `/allow My Label` overrides only the label. Keep the
reply context attached when sending either form.

**Or send with an explicit ID** (from logs or `listchannels.py`):

```
/allow 123456789
/allow 123456789 @someuser
```

- With no label, the relay derives one from the source username, title, or name.
- With a label argument, that text becomes the NATS `channelName` (comma-separated
  values publish duplicate NATS messages, one per label).

On success the relay replies, for example:

```
Relaying 123456789 (@someuser) -> @someuser
```

### `/remove` — stop relaying a runtime source

```
/remove          (as a reply to a message from the source)
/remove 123456789
```

Sources seeded from `RELAY_MAP` must be removed from env and the relay restarted.

### `/disallow` — permanently ignore a source

```
/disallow        (reply to a pending notification or source message)
/disallow 123456789
```

Marks the source `denied` in `ALLOWLIST_PATH`. No relay and no further mgmt
notifications.

### `/reset` — clear a source from the allowlist

```
/reset           (reply to a pending notification or source message)
/reset 123456789
```

Removes the entry from `ALLOWLIST_PATH` entirely. The next message from that
source is treated as new (one new mgmt notification, if configured).

### `/list` — show the current allowlist

```
/list
```

Accepting private DMs with `/allow`
-----------------------------------

When someone DMs the relay account for the first time, their messages are **not**
published until you allow them. The relay logs something like:

```
New source (private) id=123456789 chat_id=123456789 name='Alice' NOT allowlisted — to relay, reply /allow  (or send: /allow <id> [label])
```

To accept DMs from that person:

1. Open the **private chat** with them in Telegram (logged in as the relay account).
2. **Reply** to any message they sent with `/allow`,  
   **or** send `/allow 123456789` using the `id` from the log.
3. Optionally add a label: `/allow Alice` or `/allow alice-dms`.
4. Confirm the relay's reply (`Relaying ... -> ...`).
5. Their **next messages** are published to NATS on `NATS_SUBJECT`.

The allowlist is saved to `ALLOWLIST_PATH`, so allowed DMs survive restarts.

NATS payload
------------

For each allowlisted source, each message is published as JSON to `NATS_SUBJECT`
(default `telegram-messages`). On this machine it is set to **`telegram-chat-data`**, the subject the
`telegram-chat-data` service in `../subscriptions` reads: it stores the message, replies when asked, and republishes it
as `message.received` (platform `telegram`) for notification-triage and the portal. Reaction counts on
`REACTIONS_SUBJECT` (`telegram-reactions`) go to the same subscriptions service. Core fields:

- `chatId`, `realChatId`, `channelName`, `messageId`, `message`, `messageLink`
- `userId`, `username`, `displayName` — the sender is resolved via Telegram if not cached, so `username` is filled for first-time senders; it is `null` only when the account has no public @handle. `displayName` is first + last name (or channel title) and is always set when the sender resolves
- `isOutgoing` (always present; `true` only for relay-account messages, which are published only when `RELAY_OUTGOING=true`)
- `contractAddress` (if the message contains `CA: ...`)
- `isTradeable` (if the message mentions `pump.fun`)

Sources API <a name="sources-api"></a>
-------------------------------------

The relay answers NATS requests on `SOURCES_SUBJECT` (default
`tg-relay.sources`), so other apps (the portal's **Telegram** page, through the
nats-bridge) can see and change the allowlist without Telegram commands. Each
request is a JSON object with an `op`:

| Request | Does |
|---------|------|
| `{"op": "list", "status": "all"}` | Every source the relay has seen; `status` may be `allowed`, `pending`, `denied` or `all` (default) |
| `{"op": "allow", "id": 123, "label": "..."}` | Same as `/allow`: relay to `NATS_SUBJECT`; no `label` = derived from the source |
| `{"op": "deny", "id": 123}` | Same as `/disallow`: silence the source (`denied`) |
| `{"op": "reset", "id": 123}` | Same as `/reset`: forget it; its next message makes it `pending` again |

Replies are `{"success": true, ...}` or `{"success": false, "error": "..."}`.
`list` answers `{"success": true, "subject": NATS_SUBJECT, "sources": [...]}`,
newest activity first; the others answer `{"success": true, "id", "source"}`
(`source` is `null` after a reset). Each source is:

```json
{"id": 123, "label": "@someuser", "kind": "user", "status": "pending",
 "destinations": [], "env": false, "lastMessageAt": 1760000000000,
 "messageCount": 4, "lastPreview": "hi"}
```

`env` is true for `RELAY_MAP` seeds (they can be silenced but not reset).
`lastMessageAt` (epoch ms), `messageCount` and `lastPreview` cover only messages
seen since the relay started. `MGMT_GROUP` is refused.

Every change (from the API, a Telegram command or a new pending source) is
published on `SOURCES_EVENT_SUBJECT` as `{"op": "changed", "id", "source"}` or
`{"op": "removed", "id"}`.

```sh
nats req tg-relay.sources '{"op":"list","status":"pending"}'
```

Send API <a name="send-api"></a>
-------------------------------

The relay also answers NATS requests on `SEND_SUBJECT` (default `tg-relay.send`)
by sending a message **as the relay account** (you), so other apps (the portal's
Chats tab, for chats imported from Telegram) can reply in the real chat:

```sh
nats req tg-relay.send '{"chatId": "-1001234567890", "text": "hi from the portal"}'
```

- `chatId` is the `realChatId` the relay publishes (a number or a numeric string).
  Instead of `chatId` you can pass `sourceId`, the allowlist id (as `sources` lists it);
  the relay finds that chat in its dialogs and answers with its real `chatId`.
- `text` is required, up to 4096 characters. `replyTo` (a message id) is optional.
- Only `allowed` sources can be written to; `MGMT_GROUP` is refused.
- Reply: `{"ok": true, "messageId": 42, "chatId": ...}` or `{"ok": false, "error": "..."}`
  (Telegram errors such as flood waits come back as the error text).

Messages sent this way are **not** published again when `RELAY_OUTGOING=true`
echoes them: the app that sent them stores its own copy.

History API <a name="history-api"></a>
-------------------------------------

Older messages of an **allowed** source, so the portal can show a chat's past
and not only what arrived after it was approved. Both subjects take
`{chatId | sourceId, before?, limit?}`:
- `before` is a Telegram message id; only messages older than it come back. Leave it out to start from the newest.
- Service lines (joins, pins) and media without text are skipped. The live relay publishes those with empty text, and subscriptions drops them.
- Non-allowed sources and `MGMT_GROUP` are refused.

- `HISTORY_API_SUBJECT` (default `tg-relay.history`) **reads** a page and stores nothing:
  - `limit` defaults to 50, at most 100. A reply over 512 KB drops its oldest messages (`more: true`, `oldestId` = the oldest it kept).
  - Reply: `{"ok": true, "messages": [...], "oldestId": 120, "more": true}`.
  - `messages` are oldest first, in the `NATS_SUBJECT` payload shape.
- `IMPORT_SUBJECT` (default `tg-relay.import`) **imports**:
  - `limit` defaults to `IMPORT_LIMIT` (200), at most 1000.
  - The messages are published on `HISTORY_SUBJECT` (default `telegram-history`) in batches of up to 50 and under 512 KB, oldest first, once per destination: `{"sourceId", "realChatId", "channelName", "messages": [...], "final": bool}`.
  - The subscriptions bridge stores them in conversations. Only messages older than the chat's oldest line go in, in front of it, and nothing is doubled. In a chat approved long ago, the first imports therefore mostly re-read what is already stored. Unlike `telegram-chat-data`, nothing is notified or spoken.
  - Reply: `{"ok": true, "count": 180, "oldestId": 120, "more": true}`.
- When a source becomes allowed (Sources API `allow` or `/allow`), its last `IMPORT_LIMIT` messages are imported by themselves. Set `IMPORT_ON_ALLOW=false` to turn that off.

```sh
nats req tg-relay.history '{"sourceId": 1234567890, "limit": 20}'
nats req tg-relay.import '{"sourceId": 1234567890, "before": 120}'
```

Every payload (live and history) also carries `date` (ISO 8601, UTC). When the
message answers another one, it also carries `replyToMessageId`.

React API and reactions <a name="react-api"></a>
-----------------------------------------------

`REACT_SUBJECT` (default `tg-relay.react`) sets **your** (the relay account's)
emoji reactions on one message in an allowed source:

```sh
nats req tg-relay.react '{"chatId": "-1001234567890", "messageId": 42, "emojis": ["👍"]}'
```

- `emojis` replaces your reactions on that message; `[]` removes them.
- Without Telegram Premium only one reaction per message is allowed: when
  Telegram refuses the set, the relay retries with only the last emoji.
- Reply: `{"ok": true, "applied": ["👍"]}` or `{"ok": false, "error": "..."}`
  (e.g. a reaction the chat doesn't allow).

Whenever Telegram reports a reaction change on a message in an allowed source
(anyone's, yours included), the relay publishes on `REACTIONS_SUBJECT`
(default `telegram-reactions`):

```json
{"chatId": 1234567890, "realChatId": -1001234567890, "messageId": 42,
 "reactions": [{"emoji": "👍", "count": 3, "mine": true}]}
```

`mine` marks a reaction that includes yours. Custom-emoji and paid reactions
are left out. Telegram only pushes these updates for chats the account gets
updates for: private chats and your own messages reliably, busy groups may not.

List Channels <a name="listchannels"></a>
-----------------------------------------

List dialogs and numeric IDs to build `RELAY_MAP` or `/allow` targets:

```sh
./listchannels.py
```

Legacy forwarding
-----------------

The primary path is NATS publishing for `allowed` sources. Unapproved sources
are held as `pending` or `denied` in the allowlist instead of being forwarded.

YouTube transcripts (separate worker)
-------------------------------------

`youtube-transcripts.py` is not started by the Docker image. Run it manually if
needed; it consumes `youtube-transcript` on NATS and publishes summaries to
`youtube-summaries`.

Docker
------

```sh
docker build -t tg-relay .
docker run \
  -e API_ID=XXXX \
  -e API_HASH=XXXX \
  -e RELAY_MAP=-1001234567890:MyChannel \
  -e NATS_SERVER=nats://nats:4222 \
  -e SESSION_NAME="/data/session" \
  -e ALLOWLIST_PATH="/data/allowlist.json" \
  -v "$PWD/data:/data" \
  tg-relay
```

Dokku
-----

1. Set up persistent storage for the session and allowlist (`data/`).
2. Configure environment variables (`API_ID`, `API_HASH`, `RELAY_MAP`, `NATS_SERVER`, etc.).
3. Git push to Dokku.
4. Scale web to 0 and cmd to 1: `dokku ps:scale tg-relay web=0 cmd=1`
