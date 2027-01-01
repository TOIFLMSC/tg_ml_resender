"""Owner-only provisioning of the private Telegram media inbox."""

import asyncio
import time

from telethon import functions, utils
from telethon.errors import FloodWaitError, RPCError

from .store import Conflict

TITLE = "Edging Hub Inbox"
ABOUT = (
    "Перешлите сюда фото, видео или GIF. Медиа попадут в обучение как понравившиеся. "
    "Подтвердите публикацию в Resend. Текст исходного поста не переносится."
)


def visible(s, mapping):
    hidden = s.get("inbox", {}).get("source")
    return {k: v for k, v in mapping.items() if k != hidden}


def catalog(s):
    data = s.get("catalog", {"channels": [], "folders": []})
    hidden = s.get("inbox", {}).get("source")
    if not hidden:
        return data
    return {**data, "channels": [row for row in data["channels"] if row["id"] != hidden]}


def status(s, connection):
    info = s.get("inbox", {})
    source = info.get("source")
    ready = bool(source and connection.ready and source in connection.reader.allowed)
    return {
        "title": TITLE,
        "linked": bool(source),
        "ready": ready,
        "poll": getattr(connection.reader, "inbox_polled_at", None) if ready else None,
        "issue": bool(source and s.get("issue:" + source)),
        "collection": s.flow.mode,
        "blocked_albums": s.db.execute(
            """SELECT count(DISTINCT post) FROM parts WHERE source=?
               AND stage IN ('oversize','failed')""",
            (source,),
        ).fetchone()[0],
        "pending": bool(not source and s.get("inbox_creation")),
        "collected": s.db.execute(
            "SELECT count(*) FROM posts WHERE source=? AND invalid=0 AND history=0", (source,)
        ).fetchone()[0],
        "offers": dict(
            s.db.execute(
                """SELECT o.state,count(*) FROM offers o JOIN posts p ON p.id=o.post
               WHERE p.source=? GROUP BY o.state""",
                (source,),
            )
        ),
    }


def attach(s, reader, channel, started):
    if (
        not channel.broadcast
        or not channel.creator
        or channel.username
        or channel.title != TITLE
        or getattr(channel, "noforwards", False)
    ):
        raise Conflict("Не удалось проверить закрытый канал владельца")
    source = str(utils.get_peer_id(channel))
    sources = s.get("sources", {})
    if (
        not source.startswith("-100")
        or source in sources
        or source in s.get("training", {})
        or source in {str(peer) for peer in s.route}
    ):
        raise Conflict("Канал уже используется")
    rev = s.get("rev", 0) + 1
    since = min(started, int(channel.date.timestamp()))
    with s.db:
        # Votes sealed before the upgrade predate every possible Inbox post.
        s.db.execute(
            """UPDATE posts SET review=json_insert(review,'$.inbox_cutoff',
                   (SELECT max(rowid) FROM posts))
               WHERE invalid=0 AND round=? AND json_extract(review,'$.pending')=1""",
            (s.get("round", 1),),
        )
        s.put("inbox", {"source": source, "owner": reader.checked_owner})
        s.put("sources", {**sources, source: started})
        s.put(
            "source_starts",
            {
                **s.get("source_starts", {}),
                source: {
                    "mode": "connected",
                    "since": since,
                    "generation": rev,
                },
            },
        )
        s.put("cursor:" + source, 0)
        s.put("rev", rev)
        s.put("inbox_creation", None)
    reader.allowed.add(source)


async def create_once(client):
    """One channel RPC on the current connection, even if the reply is lost."""
    request = functions.channels.CreateChannelRequest(title=TITLE, about=ABOUT, broadcast=True)
    wrapped = functions.InvokeWithoutUpdatesRequest(request)
    # Telethon 1.46 appends a single request, then extends the packer with
    # pending states on reconnect. Only this exact RPC must never be replayed.
    sender = client._sender
    queue = sender._send_queue
    extend = queue.extend

    def resume(states):
        others = []
        for state in states:
            if state.request is not wrapped:
                others.append(state)
            elif not state.future.done():
                state.future.set_exception(ConnectionError("Channel creation interrupted"))
        if others:
            extend(others)

    def finished(future):
        if queue.extend is resume:
            queue.extend = extend
        if not future.cancelled():
            future.exception()  # A response can arrive after the HTTP timeout.

    # send() enqueues synchronously. Keep the guard until the transport settles,
    # including on handler cancellation. Normal reads retain their retry policy.
    future = asyncio.ensure_future(sender.send(wrapped))
    queue.extend = resume
    future.add_done_callback(finished)
    async with asyncio.timeout(30):
        result = await asyncio.shield(future)
    await utils.maybe_async(client.session.process_entities(result))
    return result


async def provision(s, connection, cfg, data):
    """A durable intent precedes the RPC. Never retry a possibly successful create."""
    if data == {"op": "status"}:
        return status(s, connection)
    if data != {"op": "create", "title": TITLE}:
        raise Conflict("Неизвестное действие с каналом")
    if s.get("inbox"):
        return status(s, connection)
    if not cfg.get("delivery_enabled") or not connection.ready:
        raise Conflict("Сначала подключите Telegram владельца")
    reader = connection.reader
    owner = cfg.get("owner")
    if not owner or reader.checked_owner != owner or s.route[0] != owner or reader.flood_delay():
        raise Conflict("Аккаунт владельца недоступен")
    if s.get("inbox_creation"):
        raise Conflict("Создание уже запрошено. Сначала проверьте результат в Telegram.")
    if any(row["name"].casefold() == TITLE.casefold() for row in catalog(s)["channels"]):
        raise Conflict("В Telegram уже есть канал с таким названием")
    started = int(time.time())
    with s.db:
        s.put("inbox_creation", {"started": started, "owner": owner})
    try:
        result = await create_once(reader.client)
    except FloodWaitError as exc:
        reader.note_flood(exc)
        with s.db:
            s.put("inbox_creation", None)
        raise Conflict("Telegram временно ограничил создание каналов") from exc
    except (OSError, RPCError) as exc:
        raise Conflict("Не удалось подтвердить создание канала. Проверьте Telegram.") from exc
    if connection.reader is not reader or len(result.chats) != 1:
        raise Conflict("Требуется проверка созданного канала")
    attach(s, reader, result.chats[0], started)
    return status(s, connection)
