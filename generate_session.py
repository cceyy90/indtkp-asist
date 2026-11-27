"""Telegram StringSession üret; sunucu kurulumunda istenirse doğrudan secret env dosyasına yaz."""
from __future__ import annotations

import argparse
import asyncio
import os
import tempfile
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession


def write_session_to_env(path: Path, session_string: str) -> None:
    """SESSION_STRING'ı env dosyasına atomik ve yalnız sahibinin okuyacağı şekilde kaydet."""
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = [line for line in existing.splitlines() if not line.startswith("SESSION_STRING=")]
    lines.append(f"SESSION_STRING={session_string}")
    payload = "\n".join(lines) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o640)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o640)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-env", metavar="PATH", type=Path,
        help="SESSION_STRING'ı ekrana basmak yerine bu env dosyasına güvenli biçimde yaz",
    )
    args = parser.parse_args()

    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    phone = os.environ.get("PHONE") or input("Telefon (+90...): ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    try:
        await client.start(phone=phone)
        session_string = client.session.save()
        if args.write_env:
            write_session_to_env(args.write_env, session_string)
            print(f"Telegram oturumu doğrulandı ve güvenli env dosyasına kaydedildi: {args.write_env}")
        else:
            print("\nSESSION_STRING (bunu gizli tut):\n")
            print(session_string)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
