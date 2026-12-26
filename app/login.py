"""One-time interactive session setup. Run on the VPS as the service account."""

import asyncio
import getpass
import os
from pathlib import Path

from telethon import TelegramClient, utils


async def login():
    if os.name == "posix":
        os.umask(0o077)
    session = Path(os.environ.get("RESENDER_SESSION", ".local/telegram/reader.session"))
    session.parent.mkdir(parents=True, exist_ok=True)
    api_id = int(input("API ID: "))
    api_hash = getpass.getpass("API hash: ")
    client = TelegramClient(str(session), api_id, api_hash, receive_updates=False)
    try:
        await client.start(
            phone=lambda: getpass.getpass("Phone with country code: "),
            code_callback=lambda: getpass.getpass("Telegram code: "),
            password=lambda: getpass.getpass("2FA: "),
        )
        me = await client.get_me()
        print("Owner ID", me.id)
        channels = [d async for d in client.iter_dialogs() if getattr(d.entity, "broadcast", False)]
        for name in ("target", "review"):
            query = input(f"{name} channel username or exact name: ").strip()
            matches = [
                d
                for d in channels
                if d.name == query
                or (
                    query
                    and d.entity.username
                    and d.entity.username.lower() == query.lstrip("@").lower()
                )
            ]
            if len(matches) != 1:
                print("No unique match")
                continue
            print(name, utils.get_peer_id(matches[0].entity))
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(login())
