# bot/services/client_pool.py
from __future__ import annotations

import os
import re
import asyncio
from pathlib import Path
from typing import Dict, Optional

import glob
import sqlite3
import tempfile
import shutil

import socks
from sqlalchemy import select
from telethon import TelegramClient

from core.client_profile import gen_profile
from core.database import async_session
from core.models import SessionsTable, SessionProfile
from core.utils.proxy import PROXY_RE

SESSIONS_ROOT = os.getenv("SESSIONS_DIR", "sessions")


def slugify(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:64] or "session"


def _session_file(owner_id: int, rec: SessionsTable) -> str:
    base = os.path.join(SESSIONS_ROOT, str(owner_id))
    Path(base).mkdir(parents=True, exist_ok=True)
    return os.path.join(base, f"{rec.id}_{slugify(rec.session_name)}.session")


def _parse_proxy(proxy_str: str):
    proxy_str = (proxy_str or "").strip()
    if not proxy_str:
        return None
    m = PROXY_RE.match(proxy_str)
    if not m:
        return None
    d = m.groupdict()
    d["port"] = int(d["port"])
    return (socks.SOCKS5, d["host"], d["port"], True, d["login"], d["password"])


def _kill_sidecars(path: str):
    for suf in ("-wal", "-shm", "-journal"):
        p = path + suf
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    for p in glob.glob(path + "*-wal"):
        try:
            os.remove(p)
        except Exception:
            pass
    for p in glob.glob(path + "*-shm"):
        try:
            os.remove(p)
        except Exception:
            pass
    for p in glob.glob(path + "*-journal"):
        try:
            os.remove(p)
        except Exception:
            pass


def _soft_sqlite_fix(path: str) -> bool:
    try:
        con = sqlite3.connect(path, timeout=1.0, isolation_level=None, check_same_thread=False)
        cur = con.cursor()
        try:
            cur.execute("PRAGMA busy_timeout=30000;")
            cur.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            cur.execute("PRAGMA journal_mode=DELETE;")
            cur.execute("VACUUM;")
        finally:
            cur.close()
            con.close()
        return True
    except Exception:
        return False


def _force_sqlite_rebuild(path: str) -> bool:
    try:
        if not os.path.exists(path):
            return False

        _kill_sidecars(path)

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".session_fix")
        tmp.close()
        shutil.copyfile(path, tmp.name)

        try:
            con = sqlite3.connect(tmp.name, timeout=1.0, isolation_level=None)
            cur = con.cursor()
            try:
                cur.execute("PRAGMA journal_mode=DELETE;")
                cur.execute("VACUUM;")
            finally:
                cur.close()
                con.close()
        except Exception:
            pass

        _kill_sidecars(path)
        os.replace(tmp.name, path)
        _kill_sidecars(path)
        return True
    except Exception:
        return False


def _prepare_session_sqlite(path: str):
    _kill_sidecars(path)
    if not _soft_sqlite_fix(path):
        _force_sqlite_rebuild(path)


def _apply_busy_timeout_to_open_session(client: TelegramClient):
    try:
        sess = getattr(client, "session", None)
        conn = getattr(sess, "_conn", None)
        if conn:
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass


def _make_telethon_client_with_tdesktop(
    sess_file: str,
    api_id: int,
    api_hash: str,
    proxy,
    profile_kwargs: dict,
) -> TelegramClient:
    try:
        return TelegramClient(
            sess_file,
            api_id,
            api_hash,
            proxy=proxy,
            lang_pack="tdesktop",
            **profile_kwargs,
        )
    except TypeError:
        client = TelegramClient(
            sess_file,
            api_id,
            api_hash,
            proxy=proxy,
            **profile_kwargs,
        )
        try:
            sender = getattr(client, "_sender", None)
            if sender is not None:
                setattr(sender, "_lang_pack", "tdesktop")
        except Exception:
            pass
        return client


class _ClientsPool:
    def __init__(self) -> None:
        self._clients: Dict[int, TelegramClient] = {}
        self._locks: Dict[int, asyncio.Lock] = {}
        self._global_lock = asyncio.Lock()

    def _lock_for(self, session_id: int) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if not lock:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    async def get_client(self, rec: SessionsTable, owner_id: int) -> TelegramClient:
        sid = int(rec.id)
        lock = self._lock_for(sid)
        async with lock:
            cli = self._clients.get(sid)
            if cli:
                if not cli.is_connected():
                    await cli.connect()
                return cli

            api_id = int(getattr(rec, "api_id", 0) or 0)
            api_hash = getattr(rec, "api_hash", "") or ""
            if not api_id or not api_hash:
                raise RuntimeError("В БД для этой сессии нет api_id/api_hash")

            sess_file = _session_file(owner_id, rec)
            if not os.path.exists(sess_file):
                raise RuntimeError(f"Файл сессии не найден: {sess_file}")

            _prepare_session_sqlite(sess_file)

            async with async_session() as s:
                res = await s.execute(select(SessionProfile).where(SessionProfile.session_id == sid))
                prof = res.scalar_one_or_none()
                if prof is None:
                    p = gen_profile()
                    prof = SessionProfile(
                        session_id=sid,
                        device_model=p.device_model,
                        system_version=p.system_version,
                        app_version=p.app_version,
                        lang_code=p.lang_code,
                        system_lang_code=p.system_lang_code,
                    )
                    s.add(prof)
                    await s.commit()
                    await s.refresh(prof)

                profile_kwargs = dict(
                    device_model=prof.device_model,
                    system_version=prof.system_version,
                    app_version=prof.app_version,
                    lang_code=prof.lang_code,
                    system_lang_code=prof.system_lang_code,
                )

            proxy = _parse_proxy(rec.proxy or "")

            client = _make_telethon_client_with_tdesktop(
                sess_file=sess_file,
                api_id=api_id,
                api_hash=api_hash,
                proxy=proxy,
                profile_kwargs=profile_kwargs,
            )

            for attempt in (1, 2):
                try:
                    await client.connect()
                    _apply_busy_timeout_to_open_session(client)
                    if not await client.is_user_authorized():
                        raise RuntimeError("Сессия не авторизована. Перелогиньтесь /create_session.")
                    break
                except Exception as e:
                    msg = f"{e}".lower()
                    if ("database is locked" in msg) and attempt == 1:
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                        _prepare_session_sqlite(sess_file)
                        await asyncio.sleep(0.2)
                        continue
                    raise

            self._clients[sid] = client
            return client

    async def close_client(self, session_id: int) -> None:
        lock = self._lock_for(int(session_id))
        async with lock:
            cli = self._clients.pop(int(session_id), None)
            if cli:
                try:
                    await cli.disconnect()
                except Exception:
                    pass

    async def close_all(self) -> None:
        async with self._global_lock:
            to_close = list(self._clients.items())
            self._clients.clear()
        for _, cli in to_close:
            try:
                await cli.disconnect()
            except Exception:
                pass


clients_pool = _ClientsPool()