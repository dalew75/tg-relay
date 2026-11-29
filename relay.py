#!/usr/bin/env python
import asyncio
import logging
import os
import json
from pprint import pformat
import re
import time
from collections import deque
from pathlib import Path

from allowlist import (
    STATUS_ALLOWED,
    add_source,
    disallow_source,
    format_listing,
    format_pending_notification,
    is_allowed,
    is_denied,
    is_pending,
    load_store,
    mark_pending,
    parse_command,
    parse_pending_notification,
    remove_source,
    save_store,
    source_id_from_chat_id,
    source_record,
)

from telethon import TelegramClient, events, functions, types
from telethon.errors import RPCError
from telethon.utils import get_peer_id
import nats
import config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# Message text stays out of the logs (pm2 keeps them on disk); DEBUG=1 logs it
DEBUG = os.environ.get('DEBUG', '').strip() not in ('', '0', 'false')

client = TelegramClient(config.SESSION_NAME, config.API_ID, config.API_HASH)
client.start()

RELAY_MAP = {}
allowlist = {}
env_ids = set()
seen_sources = set()
# source_id -> {lastMessageAt (epoch ms), messageCount, lastPreview}; in memory only
activity = {}
PREVIEW_CHARS = 120
nats_client = None
my_id = None
mgmt_group_id = None
mgmt_group_entity = None
# (source_id, message id) of messages sent through the Send API; their outgoing echo is not published again
SENT_KEEP = 500
sent_via_api = deque(maxlen=SENT_KEEP)
MAX_SEND_CHARS = 4096
# (source_id, text) while a Send API message is in flight: its echo can arrive before send_message returns
sending_now = []


async def resolve_mgmt_group(raw: str):
    from telethon.utils import get_peer_id

    key = int(raw.split(':', 1)[0].strip())
    candidates = [key]
    if key > 0:
        candidates.append(int(f"-100{key}"))
    for candidate in candidates:
        try:
            entity = await client.get_entity(candidate)
            return entity, source_id_from_chat_id(get_peer_id(entity))
        except Exception:
            continue
    raise ValueError(f"Unable to resolve MGMT_GROUP from {raw!r}")


async def setup():
    global nats_client, mgmt_group_id, mgmt_group_entity, env_ids, my_id
    nats_client = await nats.connect(
        config.NATS_SERVER,
        user=config.NATS_USER or None,
        password=config.NATS_PASS or None,
    )

    user = await client.get_me()
    my_id = user.id
    logger.info('Started serving as {}'.format(user.first_name))
    await client.get_dialogs()

    allowlist.update(load_store(Path(config.ALLOWLIST_PATH)))
    await nats_client.subscribe(config.SOURCES_SUBJECT, cb=handle_sources_request)
    await nats_client.subscribe(config.SEND_SUBJECT, cb=handle_send_request)
    await nats_client.subscribe(config.REACT_SUBJECT, cb=handle_react_request)
    await nats_client.subscribe(config.HISTORY_API_SUBJECT, cb=json_handler(history_api, "History"))
    await nats_client.subscribe(config.IMPORT_SUBJECT, cb=json_handler(import_api, "Import"))

    for x in config.RELAY_MAP.split(','):
        if not x:
            continue

        key, value = x.split(':', 1)
        kid = int(key)
        env_ids.add(kid)
        RELAY_MAP[kid] = [v.strip() for v in value.split(',')]
        if kid not in allowlist:
            add_source(
                allowlist,
                kid,
                RELAY_MAP[kid],
                value.strip(),
                "env",
                status=STATUS_ALLOWED,
            )

    if config.MGMT_GROUP:
        mgmt_group_entity, mgmt_group_id = await resolve_mgmt_group(
            config.MGMT_GROUP
        )
        logger.info(
            "MGMT_GROUP: source_id=%s title=%r notify=%s",
            mgmt_group_id,
            getattr(mgmt_group_entity, 'title', None),
            config.MGMT_NOTIFY,
        )
    elif config.MGMT_NOTIFY:
        logger.warning("MGMT_NOTIFY is enabled but MGMT_GROUP is not set")

    logger.info(f"RELAY_MAP: {RELAY_MAP}")
    logger.info(f"Allowlist ({len(allowlist)} sources): {format_listing(allowlist)}")


def get_real_chat_id(chat):
    """
    Get the real chat ID that Telegram uses internally.
    Uses Telethon's get_peer_id utility to get the correct ID.
    """
    from telethon.utils import get_peer_id
    
    # get_peer_id returns the actual ID that Telegram uses
    # For supergroups/channels: negative with -100 prefix
    # For regular groups: negative
    # For users: positive
    return get_peer_id(chat)

def get_chat_link(event):
    if event.chat is None:
        return None
    username = getattr(event.chat, 'username', None)
    if username:
        return f"https://t.me/{username}"
    if event.is_channel or event.is_group:
        chat_id = str(event.chat.id).replace('-100', '')
        return f"https://t.me/c/{chat_id}"
    if event.is_private:
        return f"tg://user?id={event.chat_id}"
    return None


def get_message_link(holder, message_id):
    """Link to message `message_id`; `holder` is a NewMessage event or a Message (both have chat / is_channel / is_group)."""
    if holder.chat is None:
        return None
    username = getattr(holder.chat, 'username', None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    if holder.is_channel or holder.is_group:
        chat_id = str(holder.chat.id).replace('-100', '')
        return f"https://t.me/c/{chat_id}/{message_id}"
    return None
    
def extract_ca(text):
    # Regex pattern to match the alphanumeric string after "CA:"
    pattern = r"CA:\s*([A-Za-z0-9]+)"
    
    # Search for the pattern in the given text
    match = re.search(pattern, text)
    
    # If a match is found, return the matched group (the alphanumeric string)
    if match:
        return match.group(1)
    else:
        return None

async def safe_name(event):
    source_id = source_id_from_chat_id(event.chat_id)
    try:
        entity = await event.get_chat()
        return (
            getattr(entity, 'title', None)
            or getattr(entity, 'username', None)
            or getattr(entity, 'first_name', None)
            or str(source_id)
        )
    except Exception:
        return str(source_id)


async def resolve_sender(event):
    try:
        # get_sender() falls back to an API fetch when the entity isn't cached
        sender = await event.get_sender()
    except Exception as e:
        logger.warning(f"Could not resolve sender {event.sender_id}: {e}")
        return None, None
    if sender is None:
        return None, None
    username = getattr(sender, 'username', None)
    if not username:
        for entry in getattr(sender, 'usernames', None) or []:
            if getattr(entry, 'active', False):
                username = entry.username
                break
    display_name = (
        " ".join(
            filter(None, [getattr(sender, 'first_name', None), getattr(sender, 'last_name', None)])
        )
        or getattr(sender, 'title', None)
        or None
    )
    return username, display_name


async def log_unseen_source(event, source_id):
    if source_id is None or source_id in seen_sources:
        return
    seen_sources.add(source_id)
    name = await safe_name(event)
    kind = (
        "private"
        if event.is_private
        else ("group" if event.is_group else "channel")
    )
    status = "ALLOWED" if is_allowed(allowlist.get(source_id)) else (
        "DENIED" if is_denied(allowlist.get(source_id)) else (
            "PENDING" if is_pending(allowlist.get(source_id)) else "NOT allowlisted"
        )
    )
    hint = ""
    if source_id not in allowlist:
        hint = (
            f" — to relay, reply /allow  (or send: /allow {source_id} {name!r})"
        )
    logger.info(
        f"New source ({kind}) id={source_id} chat_id={event.chat_id} "
        f"name={name!r} {status}{hint}"
    )


async def derive_label(source_id):
    try:
        entity = await client.get_entity(source_id)
        username = getattr(entity, 'username', None)
        if username:
            return f"@{username}"
        return (
            getattr(entity, 'first_name', None)
            or getattr(entity, 'title', None)
            or str(source_id)
        )
    except Exception:
        return str(source_id)


def source_kind(event):
    if event.is_private:
        return "user"
    if event.is_group:
        return "chat"
    return "channel"


def message_preview(event):
    text = event.message.message
    if text:
        return text
    if event.message.media:
        return f"[{type(event.message.media).__name__}]"
    return "[empty]"


async def mark_pending_source(event, source_id):
    name = await safe_name(event)
    kind = (
        "user"
        if event.is_private
        else ("chat" if event.is_group else "channel")
    )
    mark_pending(allowlist, source_id, name, kind)
    await save_allowlist()
    await publish_source_event(source_id)
    logger.info("Marked source %s (%s) as pending", source_id, name)
    return name, kind


async def notify_mgmt_group(event, source_id):
    # TODO(low): Reduce MGMT_GROUP flooding risk — rate-limit/digest notifications,
    # backoff on Telegram send failures, and cap pending posts per time window.
    if mgmt_group_entity is None or not config.MGMT_NOTIFY:
        return False
    if source_id == mgmt_group_id:
        return False

    name = await safe_name(event)
    kind = (
        "user"
        if event.is_private
        else ("chat" if event.is_group else "channel")
    )
    text = format_pending_notification(
        kind=kind,
        name=name,
        source_id=source_id,
        chat_id=event.chat_id,
        message_preview=message_preview(event),
        chat_link=get_chat_link(event),
        message_link=get_message_link(event, event.message.id),
    )
    try:
        await client.send_message(
            mgmt_group_entity,
            text,
            link_preview=False,
            parse_mode='html',
        )
        logger.info(
            "Posted pending notification for %s (%s) to MGMT_GROUP",
            source_id,
            name,
        )
        return True
    except Exception as error:
        logger.error(
            "Unable to notify MGMT_GROUP %s: %s",
            mgmt_group_id,
            error,
        )
        return False


async def handle_new_pending_source(event, source_id):
    entry = allowlist.get(source_id)
    if entry is not None:
        return

    notified = await notify_mgmt_group(event, source_id)
    if not notified and config.MGMT_NOTIFY:
        logger.warning(
            "MGMT_GROUP notify failed for %s; marking pending anyway to avoid retries",
            source_id,
        )
    await mark_pending_source(event, source_id)


def sources_to_persist():
    persisted = {}
    for source_id, entry in allowlist.items():
        if source_id not in env_ids:
            persisted[source_id] = entry
        elif not is_allowed(entry):
            persisted[source_id] = entry
    return persisted


async def save_allowlist(event=None):
    try:
        save_store(Path(config.ALLOWLIST_PATH), sources_to_persist())
        return True
    except OSError as error:
        logger.error("Unable to save allowlist: %s", error)
        if event is not None:
            await event.reply(
                f"Allowlist changed in memory but could not be saved: {error}"
            )
        return False


def record(source_id):
    entry = allowlist.get(source_id)
    if entry is None:
        return None
    return source_record(
        source_id,
        entry,
        env=source_id in env_ids,
        activity=activity.get(source_id),
    )


async def publish_source_event(source_id):
    entry = allowlist.get(source_id)
    payload = (
        {"op": "changed", "id": source_id, "source": record(source_id)}
        if entry is not None
        else {"op": "removed", "id": source_id}
    )
    try:
        await nats_client.publish(
            config.SOURCES_EVENT_SUBJECT, json.dumps(payload).encode()
        )
    except Exception as error:
        logger.error("Unable to publish source event for %s: %s", source_id, error)


def note_activity(event, source_id):
    seen = activity.setdefault(source_id, {"messageCount": 0})
    seen["lastMessageAt"] = int(time.time() * 1000)
    seen["messageCount"] += 1
    seen["lastPreview"] = message_preview(event)[:PREVIEW_CHARS]


async def allow_source_id(target, label, kind, event=None):
    """Allow `target`; `label` may list comma-separated destinations. Returns (entry, destinations).
    A source that wasn't allowed before gets its recent history imported (IMPORT_ON_ALLOW)."""
    was_allowed = is_allowed(allowlist.get(target))
    derived = label or await derive_label(target)
    destinations = (
        [destination.strip() for destination in label.split(",") if destination.strip()]
        if label
        else [derived]
    )
    entry = add_source(
        allowlist,
        target,
        destinations,
        label or derived,
        kind,
        status=STATUS_ALLOWED,
    )
    await save_allowlist(event)
    await publish_source_event(target)
    if config.IMPORT_ON_ALLOW and not was_allowed:
        task = asyncio.create_task(import_after_allow(target))
        import_tasks.add(task)
        task.add_done_callback(import_tasks.discard)
    return entry, destinations


async def deny_source_id(target, label, kind, event=None):
    entry = disallow_source(allowlist, target, label or await derive_label(target), kind)
    await save_allowlist(event)
    await publish_source_event(target)
    return entry


async def reset_source_id(target, event=None):
    """Forget `target`. Returns an error text, or None once it is gone."""
    if target in env_ids and target not in sources_to_persist():
        return f"{target} is seeded by RELAY_MAP — remove it from RELAY_MAP and restart."
    if not remove_source(allowlist, target):
        return f"{target} is not in the allowlist."
    await save_allowlist(event)
    await publish_source_event(target)
    return None


def list_records(status="all"):
    records = [
        record(source_id)
        for source_id, entry in allowlist.items()
        if status == "all" or entry.get("status", STATUS_ALLOWED) == status
    ]
    records.sort(key=lambda r: (r["lastMessageAt"] or 0, r["label"].lower()), reverse=True)
    return records


async def sources_api(request):
    op = request.get("op")
    if op == "list":
        status = request.get("status") or "all"
        if status not in {"all", "allowed", "pending", "denied"}:
            return {"success": False, "error": f"unknown status {status!r}"}
        return {
            "success": True,
            "subject": config.NATS_SUBJECT,
            "sources": list_records(status),
        }
    if op not in {"allow", "deny", "reset"}:
        return {"success": False, "error": f"unknown op {op!r}"}
    try:
        target = int(request.get("id"))
    except (TypeError, ValueError):
        return {"success": False, "error": "id must be a numeric source id"}
    if mgmt_group_id is not None and target == mgmt_group_id:
        return {"success": False, "error": "MGMT_GROUP is never relayed"}
    existing = allowlist.get(target) or {}
    kind = existing.get("kind", "source")
    if op == "reset":
        error = await reset_source_id(target)
        if error:
            return {"success": False, "error": error}
        return {"success": True, "id": target, "source": None}
    if op == "deny":
        await deny_source_id(target, existing.get("label"), kind)
        return {"success": True, "id": target, "source": record(target)}
    label = str(request.get("label") or "").strip()
    await allow_source_id(target, label, kind)
    return {"success": True, "id": target, "source": record(target)}


async def handle_sources_request(msg):
    try:
        request = json.loads(msg.data.decode() or "{}")
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        response = await sources_api(request)
    except Exception as error:
        logger.error("Sources request failed: %s", error)
        response = {"success": False, "error": str(error)}
    if msg.reply:
        try:
            await msg.respond(json.dumps(response).encode())
        except Exception as error:
            logger.error("Unable to answer sources request: %s", error)


# source id -> dialog entity, so a sender that only knows the allowlist id can be answered
dialog_entities = {}


async def load_dialog_entities():
    dialog_entities.clear()
    async for dialog in client.iter_dialogs():
        source_id = source_id_from_chat_id(get_peer_id(dialog.entity))
        if source_id is not None:
            dialog_entities[source_id] = dialog.entity


async def dialog_entity(source_id):
    """The chat behind an allowlist `source_id` (bare id, no sign or -100), from the dialogs; refreshed once on a miss."""
    if source_id not in dialog_entities:
        await load_dialog_entities()
    return dialog_entities.get(source_id)


async def send_api(request):
    """Sends `text` as the relay account to an allowed source: `chatId` (the realChatId the relay publishes)
    or `sourceId` (the allowlist id, resolved through the dialogs). The reply's `chatId` is the real chat id."""
    target = None
    if request.get("chatId") is not None:
        try:
            chat_id = int(str(request.get("chatId")).strip())
        except (TypeError, ValueError):
            return {"ok": False, "error": "chatId must be a numeric Telegram chat id"}
        target = chat_id
    elif request.get("sourceId") is not None:
        try:
            wanted = int(str(request.get("sourceId")).strip())
        except (TypeError, ValueError):
            return {"ok": False, "error": "sourceId must be a numeric source id"}
        if not is_allowed(allowlist.get(wanted)):
            return {"ok": False, "error": f"{wanted} is not an allowed source"}
        target = await dialog_entity(wanted)
        if target is None:
            return {"ok": False, "error": f"no open Telegram chat for source {wanted}"}
        chat_id = get_peer_id(target)
    else:
        return {"ok": False, "error": "chatId or sourceId is required"}
    text = request.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "text must be a non-empty string"}
    if len(text) > MAX_SEND_CHARS:
        return {"ok": False, "error": f"text is longer than {MAX_SEND_CHARS} characters"}
    reply_to = request.get("replyTo")
    if reply_to is not None and not isinstance(reply_to, int):
        return {"ok": False, "error": "replyTo must be a message id"}
    source_id = source_id_from_chat_id(chat_id)
    if mgmt_group_id is not None and source_id == mgmt_group_id:
        return {"ok": False, "error": "MGMT_GROUP is never written to through the Send API"}
    if not is_allowed(allowlist.get(source_id)):
        return {"ok": False, "error": f"{source_id} is not an allowed source"}
    key = (source_id, text)
    sending_now.append(key)
    try:
        sent = await client.send_message(target, text, reply_to=reply_to)
    except Exception as error:
        logger.error("Send to %s failed: %s", source_id, error)
        return {"ok": False, "error": f"Telegram refused the message: {error}"}
    finally:
        sending_now.remove(key)
    sent_via_api.append((source_id, sent.id))
    logger.info("Sent message %s to %s via the Send API", sent.id, source_id)
    return {"ok": True, "messageId": sent.id, "chatId": chat_id}


async def handle_send_request(msg):
    try:
        request = json.loads(msg.data.decode() or "{}")
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        response = await send_api(request)
    except Exception as error:
        logger.error("Send request failed: %s", error)
        response = {"ok": False, "error": str(error)}
    if msg.reply:
        try:
            await msg.respond(json.dumps(response).encode())
        except Exception as error:
            logger.error("Unable to answer send request: %s", error)


def build_payload(msg, holder, source_id, real_chat_id, channel_name, user_id, username, display_name):
    """The `telegram-chat-data` payload for Telegram message `msg`. Live messages and history share it, so both
    land in the same conversation. `holder` is the NewMessage event or the Message itself (for the link)."""
    text = msg.message or ""
    payload = {
        "chatId": source_id,
        "realChatId": real_chat_id,
        "channelName": channel_name,
        "messageId": msg.id,
        "message": text,
        "messageLink": get_message_link(holder, msg.id),
        "userId": user_id,
        "username": username,
        "displayName": display_name,
        "isOutgoing": bool(msg.out),
        "date": msg.date.isoformat() if msg.date else None,
    }
    reply_to_id = getattr(msg.reply_to, "reply_to_msg_id", None) if msg.reply_to else None
    if reply_to_id:
        payload["replyToMessageId"] = reply_to_id
    contract_address = extract_ca(text)
    if contract_address:
        payload["contractAddress"] = contract_address
    if re.search(r"pump\.fun", text, re.IGNORECASE):
        payload["isTradeable"] = True
    return payload


# --- History API (tg-relay.history / tg-relay.import) -------------------------------------------------------

MAX_HISTORY_PAGE = 100
MAX_IMPORT = 1000
HISTORY_BATCH = 50
# NATS refuses messages over max_payload (1 MB by default): batches and history replies stay under this many bytes
HISTORY_BYTES = 512 * 1024
# Imports started on allow, kept referenced so asyncio doesn't drop them half-way
import_tasks = set()


def encoded(obj):
    """JSON bytes, UTF-8 as is (escaped non-ASCII would triple the size of Cyrillic, CJK and emoji)."""
    return json.dumps(obj, ensure_ascii=False).encode()


def byte_batches(payloads, envelope):
    """Split `payloads` into batches of at most HISTORY_BATCH whose encoded `envelope(batch)` stays under
    HISTORY_BYTES (one oversized message still goes alone)."""
    batches, batch = [], []
    for payload in payloads:
        trial = batch + [payload]
        if batch and (len(trial) > HISTORY_BATCH or len(encoded(envelope(trial))) > HISTORY_BYTES):
            batches.append(batch)
            batch = [payload]
        else:
            batch = trial
    if batch or not batches:
        batches.append(batch)
    return batches


async def history_source(request):
    """(entry, entity, source_id) for an allowed source named by `sourceId` or `chatId`; raises ValueError."""
    if request.get("sourceId") is not None:
        raw, what = request.get("sourceId"), "sourceId"
    elif request.get("chatId") is not None:
        raw, what = request.get("chatId"), "chatId"
    else:
        raise ValueError("chatId or sourceId is required")
    try:
        number = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a numeric id")
    source_id = number if what == "sourceId" else source_id_from_chat_id(number)
    if mgmt_group_id is not None and source_id == mgmt_group_id:
        raise ValueError("MGMT_GROUP is never relayed")
    entry = allowlist.get(source_id)
    if not is_allowed(entry):
        raise ValueError(f"{source_id} is not an allowed source")
    entity = await dialog_entity(source_id)
    if entity is None:
        raise ValueError(f"no open Telegram chat for source {source_id}")
    return entry, entity, source_id


def optional_message_id(request, key):
    """A positive message id from `request[key]`, or 0 when absent (0 = start from the newest)."""
    value = request.get(key)
    if value is None:
        return 0
    try:
        value = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a message id")
    if value < 1:
        raise ValueError(f"{key} must be a message id")
    return value


def optional_limit(request, default, most):
    value = request.get("limit")
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("limit must be a positive whole number")
    return min(value, most)


async def fetch_history(entity, source_id, channel_name, before, limit):
    """Up to `limit` messages older than message id `before` (0 = from the newest), oldest first, text only.
    Returns (payloads, oldest_id, more); `more` = Telegram may have older ones."""
    real_chat_id = get_peer_id(entity)
    payloads = []
    seen = 0
    oldest_id = None
    async for msg in client.iter_messages(entity, limit=limit, offset_id=before):
        seen += 1
        oldest_id = msg.id if oldest_id is None else min(oldest_id, msg.id)
        if not isinstance(msg, types.Message) or not msg.message:
            # Service lines (joins, pins) and media without text are skipped, as the live relay does.
            continue
        username, display_name = await resolve_sender(msg)
        user_id = msg.sender_id
        if user_id is None and msg.out:
            user_id = my_id
        payloads.append(
            build_payload(msg, msg, source_id, real_chat_id, channel_name, user_id, username, display_name)
        )
    payloads.reverse()
    return payloads, oldest_id, seen >= limit


async def history_api(request):
    """`{chatId | sourceId, before?, limit?}` -> `{ok, messages (oldest first), oldestId, more}`. Reads only."""
    try:
        entry, entity, source_id = await history_source(request)
        before = optional_message_id(request, "before")
        limit = optional_limit(request, 50, MAX_HISTORY_PAGE)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    try:
        payloads, oldest_id, more = await fetch_history(
            entity, source_id, entry["destinations"][0], before, limit
        )
    except RPCError as error:
        return {"ok": False, "error": f"Telegram refused the history request: {error}"}
    # Keep the reply under NATS's size limit: drop the oldest ones (the caller asks again from oldestId).
    reply = {"ok": True, "messages": payloads, "oldestId": oldest_id, "more": more}
    while len(payloads) > 1 and len(encoded(reply)) > HISTORY_BYTES:
        payloads = payloads[1:]
        reply = {"ok": True, "messages": payloads, "oldestId": payloads[0]["messageId"], "more": True}
    return reply


async def import_history(entry, entity, source_id, before, limit):
    """Publish up to `limit` older messages on HISTORY_SUBJECT for each destination, in batches (oldest first),
    so the store can put them before what it has. Returns (count, oldest_id, more)."""
    fetched = None
    for channel_name in entry["destinations"]:
        if fetched is None:
            fetched = await fetch_history(entity, source_id, channel_name, before, limit)
            payloads, oldest_id, more = fetched
        else:
            payloads = [{**p, "channelName": channel_name} for p in fetched[0]]
        def envelope(batch, final=False):
            return {
                "sourceId": source_id,
                "realChatId": get_peer_id(entity),
                "channelName": channel_name,
                "messages": batch,
                "final": final,
            }

        batches = byte_batches(payloads, envelope)
        for n, batch in enumerate(batches):
            await nats_client.publish(config.HISTORY_SUBJECT, encoded(envelope(batch, n == len(batches) - 1)))
    payloads, oldest_id, more = fetched
    logger.info("Imported %d history messages from %s (more: %s)", len(payloads), source_id, more)
    return len(payloads), oldest_id, more


async def import_api(request):
    """`{chatId | sourceId, before?, limit?}` -> publishes the history, replies `{ok, count, oldestId, more}`."""
    try:
        entry, entity, source_id = await history_source(request)
        before = optional_message_id(request, "before")
        limit = optional_limit(request, config.IMPORT_LIMIT, MAX_IMPORT)
    except ValueError as error:
        return {"ok": False, "error": str(error)}
    try:
        count, oldest_id, more = await import_history(entry, entity, source_id, before, limit)
    except RPCError as error:
        return {"ok": False, "error": f"Telegram refused the history request: {error}"}
    except Exception as error:
        logger.error("History import for %s failed: %s", source_id, type(error).__name__)
        return {"ok": False, "error": f"the history import failed part-way ({type(error).__name__}); try again"}
    return {"ok": True, "count": count, "oldestId": oldest_id, "more": more}


async def import_after_allow(source_id):
    """A newly allowed chat starts with its recent past (IMPORT_ON_ALLOW)."""
    try:
        result = await import_api({"sourceId": source_id})
        if not result.get("ok"):
            logger.warning("History import for %s failed: %s", source_id, result.get("error"))
    except Exception as error:
        logger.error("History import for %s failed: %s", source_id, error)


def json_handler(api, name):
    """A NATS callback that answers a JSON request with `await api(request)`."""
    async def handle(msg):
        try:
            request = json.loads(msg.data.decode() or "{}")
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            response = await api(request)
        except Exception as error:
            logger.error("%s request failed: %s", name, error)
            response = {"ok": False, "error": str(error)}
        if msg.reply:
            try:
                await msg.respond(encoded(response))
            except Exception as error:
                logger.error("Unable to answer %s request: %s", name, error)
    return handle


MAX_REACTION_CHARS = 16
# Telegram refuses more than one reaction per message without Premium: fall back to the newest one
TOO_MANY_REACTIONS = ("REACTIONS_TOO_MANY", "PREMIUM_ACCOUNT_REQUIRED", "REACTIONS_COUNT")


async def react_target(chat_id):
    """The allowed chat behind a real chat id, or an error string."""
    source_id = source_id_from_chat_id(chat_id)
    if mgmt_group_id is not None and source_id == mgmt_group_id:
        return None, "MGMT_GROUP is never written to through the React API"
    if not is_allowed(allowlist.get(source_id)):
        return None, f"{source_id} is not an allowed source"
    return source_id, None


async def react_api(request):
    """Sets the relay account's reactions on one message: `{chatId, messageId, emojis}` (replaces them; `[]` clears).
    Without Premium Telegram takes one reaction per message, so a refused set is retried with only the newest."""
    try:
        chat_id = int(str(request.get("chatId")).strip())
    except (TypeError, ValueError):
        return {"ok": False, "error": "chatId must be a numeric Telegram chat id"}
    message_id = request.get("messageId")
    if isinstance(message_id, str) and message_id.isdigit():
        message_id = int(message_id)
    if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
        return {"ok": False, "error": "messageId must be a Telegram message id"}
    emojis = request.get("emojis")
    if not isinstance(emojis, list) or not all(isinstance(e, str) and 0 < len(e) <= MAX_REACTION_CHARS for e in emojis):
        return {"ok": False, "error": "emojis must be a list of emoji"}
    emojis = list(dict.fromkeys(emojis))
    _, error = await react_target(chat_id)
    if error:
        return {"ok": False, "error": error}

    async def send(chosen):
        await client(functions.messages.SendReactionRequest(
            peer=chat_id, msg_id=message_id, reaction=[types.ReactionEmoji(emoticon=e) for e in chosen],
        ))

    try:
        await send(emojis)
        applied = emojis
    except RPCError as error:
        if len(emojis) > 1 and any(code in str(error) for code in TOO_MANY_REACTIONS):
            try:
                await send(emojis[-1:])
                applied = emojis[-1:]
            except Exception as retry_error:
                return {"ok": False, "error": f"Telegram refused the reaction: {retry_error}"}
        else:
            return {"ok": False, "error": f"Telegram refused the reaction: {error}"}
    except Exception as error:
        logger.error("React on %s/%s failed: %s", chat_id, message_id, error)
        return {"ok": False, "error": f"Telegram refused the reaction: {error}"}
    logger.info("Reacted %s on message %s in %s via the React API", applied, message_id, chat_id)
    return {"ok": True, "applied": applied}


async def handle_react_request(msg):
    try:
        request = json.loads(msg.data.decode() or "{}")
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        response = await react_api(request)
    except Exception as error:
        logger.error("React request failed: %s", error)
        response = {"ok": False, "error": str(error)}
    if msg.reply:
        try:
            await msg.respond(json.dumps(response).encode())
        except Exception as error:
            logger.error("Unable to answer react request: %s", error)


def reaction_counts(reactions):
    """Telegram's `MessageReactions` as `[{emoji, count, mine}]` (plain emoji only; custom / paid ones skipped)."""
    out = []
    for result in getattr(reactions, "results", None) or []:
        reaction = getattr(result, "reaction", None)
        if not isinstance(reaction, types.ReactionEmoji):
            continue
        out.append({
            "emoji": reaction.emoticon,
            "count": int(result.count or 0),
            "mine": getattr(result, "chosen_order", None) is not None,
        })
    return out


@client.on(events.Raw(types.UpdateMessageReactions))
async def reactions_handler(update):
    """Someone (or you, elsewhere) reacted in an allowed chat: publish the message's reaction counts."""
    try:
        real_chat_id = get_peer_id(update.peer)
        source_id = source_id_from_chat_id(real_chat_id)
        if mgmt_group_id is not None and source_id == mgmt_group_id:
            return
        if not is_allowed(allowlist.get(source_id)):
            return
        payload = {
            "chatId": source_id,
            "realChatId": real_chat_id,
            "messageId": update.msg_id,
            "reactions": reaction_counts(update.reactions),
        }
        await nats_client.publish(config.REACTIONS_SUBJECT, json.dumps(payload).encode())
    except Exception as error:
        logger.error("Unable to publish reactions: %s", error)


async def command_target(event, args):
    if event.message.is_reply:
        reply = await event.message.get_reply_message()
        if reply is not None:
            pending = parse_pending_notification(reply.message or "")
            if pending:
                return pending["source_id"], reply, args, pending["kind"]
            return (
                source_id_from_chat_id(reply.chat_id),
                reply,
                args,
                None,
            )
    if args and args[0].isdigit():
        return int(args[0]), None, args[1:], None
    return None, None, [], None


async def handle_command(event, parsed):
    cmd, args = parsed

    if cmd == "/list":
        await event.reply(format_listing(allowlist) or "(empty)")
        return True

    if cmd not in {"/allow", "/remove", "/disallow", "/reset"}:
        return False

    target, reply, label_args, pending_kind = await command_target(event, args)
    if target is None:
        if cmd == "/reset":
            await event.reply("Usage: reply /reset  — or —  /reset <id>")
            return True
        action = "allow" if cmd == "/allow" else "remove" if cmd == "/remove" else "disallow"
        await event.reply(
            f"Usage: reply /{action}"
            + (" [label]" if cmd == "/allow" else "")
            + f"  — or —  /{action} <id>"
            + (" [label]" if cmd == "/allow" else "")
        )
        return True

    if cmd == "/reset":
        error = await reset_source_id(target, event)
        await event.reply(
            error or f"Reset {target}; it will be treated as new on the next message."
        )
        return True

    if cmd == "/disallow":
        pending = (
            parse_pending_notification((reply.message or "") if reply else "")
            if reply is not None
            else None
        )
        label = (pending or {}).get("name")
        kind = pending_kind or (source_kind(event) if reply is not None else "source")
        entry = await deny_source_id(target, label, kind, event)
        await event.reply(f"Ignoring {target} ({entry['label']})")
        return True

    if cmd == "/remove":
        if target in env_ids:
            await event.reply(
                f"{target} is seeded by RELAY_MAP — remove it from RELAY_MAP and restart."
            )
        elif is_allowed(allowlist.get(target)):
            remove_source(allowlist, target)
            await save_allowlist(event)
            await publish_source_event(target)
            await event.reply(f"Stopped relaying {target}")
        else:
            await event.reply(f"{target} is not allowlisted.")
        return True

    label = " ".join(label_args)
    kind = pending_kind or (source_kind(event) if reply is not None else "source")
    entry, destinations = await allow_source_id(target, label, kind, event)
    await event.reply(
        f"Relaying {target} ({entry['label']}) -> {', '.join(destinations)}"
    )
    return True


@client.on(events.NewMessage)
async def my_event_handler(event):
    if event.out:
        parsed = parse_command(event.message.message or "")
        if parsed and await handle_command(event, parsed):
            return
        if not config.RELAY_OUTGOING:
            return

    source_id = source_id_from_chat_id(event.chat_id)
    if mgmt_group_id is not None and source_id == mgmt_group_id:
        return
    if event.out and (
        (source_id, event.message.id) in sent_via_api
        or (source_id, event.message.message) in sending_now
    ):
        # Sent through the Send API: the sender (e.g. the portal) already stored its own copy.
        return

    await log_unseen_source(event, source_id)
    note_activity(event, source_id)
    real_chat_id = event.chat_id
    entry = allowlist.get(source_id)

    if is_denied(entry):
        return

    if is_allowed(entry):
        username, display_name = await resolve_sender(event)
        user_id = event.sender_id
        if user_id is None and event.out:
            user_id = my_id
        for channelName in entry["destinations"]:
            message = build_payload(
                event.message, event, source_id, real_chat_id, channelName, user_id, username, display_name
            )
            await nats_client.publish(
                config.NATS_SUBJECT, json.dumps(message).encode()
            )
            logger.info(
                "Relayed message %s from %s to %s (%d chars%s)",
                event.message.id,
                source_id,
                channelName,
                len(event.message.message or ''),
                f", CA {message['contractAddress']}" if message.get("contractAddress") else "",
            )
            if DEBUG:
                logger.info("Message text: %s", event.message.message)
        return

    if is_pending(entry) or event.out:
        return

    await handle_new_pending_source(event, source_id)

loop = asyncio.get_event_loop()
loop.run_until_complete(setup())
client.run_until_disconnected()
