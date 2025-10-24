# bot/handlers/show_sessions.py
from __future__ import annotations

import uuid
import os
import html
import asyncio
import sqlite3
from typing import Dict, Tuple, Optional, List

import socks
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select, delete
from telethon import TelegramClient
from telethon.errors import (
    ApiIdInvalidError,
    AuthKeyUnregisteredError,
    SessionRevokedError,
    PhoneNumberInvalidError,
    PhoneNumberBannedError,
    FloodWaitError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

from bot.handlers.logs import open_logs_ui
from bot.services.logs_repo import add_log
from bot.common.settings import open_settings_ui
from bot.services.broadcast import run_broadcast
from bot.services.client_pool import clients_pool, slugify

from core.database import async_session
from core.models import SessionsTable, Settings, SessionProfile
from core.utils.proxy import PROXY_RE
from core.utils.session_repair import _force_unlock_sqlite, _soft_unlock_sqlite
from core.utils.sessions import load_session

router = Router()

SESSIONS_ROOT = os.getenv("SESSIONS_DIR", "sessions")

MAX_LEN = 3800
PANEL_MSG: Dict[int, Message] = {}
PBUF: Dict[int, Tuple[str, dict]] = {}
PFLUSH: Dict[int, asyncio.Task] = {}

def _cut(txt: str, limit: int = MAX_LEN) -> str:
    txt = txt or ""
    if len(txt) <= limit:
        return txt
    cut = txt.rfind("\n\n", 0, limit)
    if cut == -1:
        cut = txt.rfind("\n", 0, limit)
    if cut == -1:
        cut = limit
    return txt[:cut]

async def _panel_edit(session_id: int, msg: Message, text: str, **kwargs):
    text = _cut(text)
    try:
        await msg.edit_text(text, **kwargs)
        PANEL_MSG[session_id] = msg
        return
    except TelegramBadRequest as e:
        s = str(e).upper()
        if "MESSAGE_NOT_MODIFIED" in s:
            return
        if "MESSAGE_TO_EDIT_NOT_FOUND" in s or "MESSAGE_ID_INVALID" in s or "MESSAGE_IDENTIFIER_NOT_SPECIFIED" in s:
            try:
                newm = await msg.answer(text, **kwargs)
                PANEL_MSG[session_id] = newm
                try:
                    await msg.delete()
                except Exception:
                    pass
                return
            except Exception:
                return
        if "MESSAGE_TOO_LONG" in s:
            try:
                await msg.edit_text(_cut(text), **kwargs)
            except Exception:
                pass
            return
    except Exception:
        try:
            newm = await msg.answer(text, **kwargs)
            PANEL_MSG[session_id] = newm
        except Exception:
            pass

async def panel_update(session_id: int, msg: Message, text: str, **kwargs):
    base = PANEL_MSG.get(session_id) or msg
    await _panel_edit(session_id, base, text, **kwargs)

async def _flush_once(session_id: int):
    await asyncio.sleep(0.6)
    text, kw = PBUF.pop(session_id, ("", {}))
    base = kw.pop("_message", None)
    msg = PANEL_MSG.get(session_id) or base
    if not msg:
        return
    await panel_update(session_id, msg, text, **kw)

async def panel_update_throttled(session_id: int, msg: Message, text: str, **kwargs):
    kwargs["_message"] = msg
    PBUF[session_id] = (text, kwargs)
    t = PFLUSH.get(session_id)
    if t and not t.done():
        return
    PFLUSH[session_id] = asyncio.create_task(_flush_once(session_id))

def session_file_path(rec: SessionsTable) -> str:
    owner_id = getattr(rec, "owner_user_id", None)
    base = os.path.join(SESSIONS_ROOT, str(owner_id or "unknown"))
    return os.path.join(base, f"{rec.id}_{slugify(rec.session_name)}.session")

def _unlink_session_file(rec: SessionsTable):
    try:
        path = session_file_path(rec)
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass

def parse_proxy(proxy_str: str) -> Optional[dict]:
    proxy_str = (proxy_str or "").strip()
    if not proxy_str:
        return None
    m = PROXY_RE.match(proxy_str)
    if not m:
        return None
    d = m.groupdict()
    d["port"] = int(d["port"])
    return d

def telethon_proxy_tuple(proxy_str: Optional[str]):
    d = parse_proxy(proxy_str or "")
    if not d:
        return None
    return (socks.SOCKS5, d["host"], d["port"], True, d["login"], d["password"])

RUNNING: Dict[int, Tuple[asyncio.Task, asyncio.Event]] = {}

def _is_running(session_id: int) -> bool:
    pair = RUNNING.get(session_id)
    return bool(pair and not pair[0].done() and not pair[0].cancelled())

LOGS: Dict[int, List[str]] = {}

def _push_log(session_id: int, line: str, keep: int = 40) -> str:
    buf = LOGS.setdefault(session_id, [])
    safe = html.escape(line)
    buf.append(safe)
    if len(buf) > keep:
        del buf[:-keep]
    return "\n".join(buf)

def _render_logs(session_id: int) -> str:
    if not LOGS.get(session_id):
        return ""
    return "\n\n<pre>" + "\n".join(LOGS[session_id]) + "</pre>"

RECONNECT: Dict[int, Dict[str, str]] = {}

def session_list_kb(rows):
    kb = InlineKeyboardBuilder()
    for r in rows:
        title = f"{r.id} · {r.session_name} (@{r.username or '-'})"
        kb.button(text=title[:64], callback_data=f"show_sessions_view:{r.id}")
    kb.adjust(1)
    return kb.as_markup()

def session_delete_confirm_kb(session_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, удалить", callback_data=f"show_sessions_del:{session_id}")
    kb.button(text="⬅️ Отмена", callback_data=f"show_sessions_view:{session_id}")
    kb.adjust(2)
    return kb.as_markup()

def session_detail_kb(session_id: int, show_reconnect: bool = True):
    kb = InlineKeyboardBuilder()
    if _is_running(session_id):
        kb.button(text="⛔️ Стоп", callback_data=f"show_sessions_stop:{session_id}")
    else:
        kb.button(text="▶️ Запустить", callback_data=f"show_sessions_run:{session_id}")
    if show_reconnect:
        kb.button(text="🔁 Реконнект", callback_data=f"show_sessions_reconnect:{session_id}")
    kb.button(text="🧾 Логи", callback_data=f"show_sessions_logs:{session_id}")
    kb.button(text="✏️ Редактировать", callback_data=f"edit_session_open:{session_id}")
    kb.button(text="⚙️ Настройки", callback_data=f"show_sessions_settings:{session_id}")
    kb.button(text="🗑 Удалить", callback_data=f"show_sessions_delask:{session_id}")
    kb.button(text="⬅️ Назад", callback_data="show_sessions_back")
    kb.adjust(2, 2, 2)
    return kb.as_markup()

def format_session(rec, status: Optional[str] = None, alive_line: str = "", settings: Optional[Settings] = None) -> str:
    st = status or ("🔄 Работает" if _is_running(rec.id) else "⏸ Остановлена")
    counters_line = ""
    if settings is not None:
        cycles_total = int(getattr(settings, "cycles_total", 0))
        messages_total = int(getattr(settings, "messages_total", 0))
        counters_line = f"<b>Счётчики:</b> циклов={cycles_total}, сообщений={messages_total}\n"
    return (
        f"<b>Сессия:</b> {rec.session_name}\n"
        f"<b>ID:</b> {rec.id}\n"
        f"<b>Статус:</b> {st}\n"
        f"{alive_line}"
        f"<b>Телефон:</b> {getattr(rec, 'phone', '—')}\n"
        f"<b>Имя аккаунта:</b> {rec.account_name} {rec.account_lastname}\n"
        f"<b>Username:</b> @{rec.username or '-'}\n"
        f"<b>Proxy:</b> {rec.proxy or '—'}\n"
        f"<b>GEO:</b> {rec.geo or '—'}\n"
        f"<b>Answer:</b> {rec.answer or '—'}\n"
        f"<b>Создана:</b> {rec.created_at}\n"
        f"{counters_line}"
    )

async def _load_user_sessions(user_id: int):
    async with async_session() as s:
        if hasattr(SessionsTable, "owner_user_id"):
            res = await s.execute(select(SessionsTable).where(SessionsTable.owner_user_id == user_id))
        else:
            res = await s.execute(select(SessionsTable))
        return res.scalars().all()

async def _load_profile(session_id: int) -> Optional[SessionProfile]:
    async with async_session() as s:
        res = await s.execute(select(SessionProfile).where(SessionProfile.session_id == session_id))
        return res.scalar_one_or_none()

def _is_desktop_profile(sp: Optional[SessionProfile]) -> bool:
    if not sp:
        return False
    tokens = "windows mac linux desktop tdesktop".split()
    text = f"{sp.device_model} {sp.system_version} {sp.app_version}".lower()
    return any(t in text for t in tokens)

def _make_temp_client_for_rec(rec: SessionsTable, sp: Optional[SessionProfile]):
    proxy_tuple = telethon_proxy_tuple(rec.proxy or "")
    path = session_file_path(rec)
    if _is_desktop_profile(sp):
        from opentele.tl import TelegramClient as OTClient
        return OTClient(
            path,
            rec.api_id,
            rec.api_hash,
            proxy=proxy_tuple,
            device_model=getattr(sp, "device_model", "") or "Desktop",
            system_version=getattr(sp, "system_version", "") or "Windows 10",
            app_version=getattr(sp, "app_version", "") or "4.16",
            lang_code=getattr(sp, "lang_code", "ru"),
            system_lang_code=getattr(sp, "system_lang_code", "ru"),
            lang_pack="tdesktop",
        )
    return TelegramClient(
        path,
        rec.api_id,
        rec.api_hash,
        proxy=proxy_tuple,
    )

async def check_session_alive(rec: SessionsTable) -> Tuple[bool, str]:
    try:
        await clients_pool.get_client(rec, rec.owner_user_id)
        return True, "✅ Соединение активно"
    except Exception as e:
        msg = f"{e}"
        is_locked = isinstance(e, sqlite3.OperationalError) and ("locked" in msg.lower() or "busy" in msg.lower())
        if not is_locked and "database is locked" not in msg.lower():
            if isinstance(e, ApiIdInvalidError):
                return False, "❌ ApiIdInvalid — api_id/api_hash не подходят к сессии"
            if isinstance(e, (AuthKeyUnregisteredError, SessionRevokedError)):
                return False, "❌ Сессия сброшена или ключ не зарегистрирован"
            if isinstance(e, FileNotFoundError):
                return False, "❌ Файл сессии не найден"
            return False, f"⚠️ Ошибка при проверке: {e.__class__.__name__}: {e}"
    path = session_file_path(rec)
    soft_ok = _soft_unlock_sqlite(path)
    try:
        await clients_pool.close_client(rec.id)
    except Exception:
        pass
    if soft_ok:
        try:
            await clients_pool.get_client(rec, rec.owner_user_id)
            return True, "✅ Соединение активно (после мягкой разблокировки)"
        except Exception as e2:
            if "database is locked" not in f"{e2}".lower():
                return False, f"⚠️ После мягкой разблокировки ошибка: {e2.__class__.__name__}: {e2}"
    hard_ok = _force_unlock_sqlite(path)
    try:
        await clients_pool.close_client(rec.id)
    except Exception:
        pass
    if not hard_ok:
        return False, "❌ Файл сессии заблокирован, авторазблокировка не удалась"
    try:
        await clients_pool.get_client(rec, rec.owner_user_id)
        return True, "✅ Соединение активно (после жёсткой разблокировки)"
    except Exception as e3:
        return False, f"⚠️ После жёсткой разблокировки не удалось подключиться: {e3.__class__.__name__}: {e3}"

async def _send_reconnect_code(rec: SessionsTable) -> Tuple[bool, str]:
    path = session_file_path(rec)
    if not os.path.exists(path):
        return False, "❌ Файл сессии не найден"
    if not (getattr(rec, "api_id", None) and getattr(rec, "api_hash", None)):
        return False, "⚠️ В БД нет api_id/api_hash для этой сессии"
    if not getattr(rec, "phone", None):
        return False, "⚠️ В БД не сохранён номер телефона для этой сессии"
    sp = await _load_profile(rec.id)
    client = _make_temp_client_for_rec(rec, sp)
    try:
        await client.connect()
        if await client.is_user_authorized():
            return True, "✅ Сессия уже авторизована — реконнект не нужен"
        try:
            sent = await client.send_code_request(rec.phone)
            code_hash = getattr(sent, "phone_code_hash", None)
            RECONNECT[rec.id] = {
                "api_id": rec.api_id,
                "api_hash": rec.api_hash,
                "phone": rec.phone,
                "path": path,
                "proxy": rec.proxy or "",
                "code_hash": code_hash or "",
            }
            tname = type(getattr(sent, "type", None)).__name__
            return True, f"📨 Код отправлен. Тип: {tname}. Введите: /code {rec.id} 12345"
        except PhoneNumberInvalidError:
            return False, "❌ Неверный номер телефона, сохранённый в БД"
        except PhoneNumberBannedError:
            return False, "🚫 Этот номер заблокирован Telegram"
        except ApiIdInvalidError:
            return False, "❌ ApiIdInvalidError — проверьте api_id/api_hash в БД"
        except FloodWaitError as e:
            return False, f"⏳ Слишком много попыток. Подождите {e.seconds} сек"
        except Exception as e:
            return False, f"⚠️ Ошибка при отправке кода: {e.__class__.__name__}: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

@router.message(Command("show_sessions"))
async def show_sessions_cmd(m: Message):
    rows = await _load_user_sessions(m.from_user.id)
    if not rows:
        await m.answer("У вас пока нет сессий. Создайте через /create_session")
        return
    await m.answer("Ваши сессии:", reply_markup=session_list_kb(rows))

@router.callback_query(F.data.startswith("show_sessions_"))
async def on_cb(q: CallbackQuery):
    parts = q.data.split(":")
    action = parts[0].replace("show_sessions_", "")
    sid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None

    if action == "back":
        rows = await _load_user_sessions(q.from_user.id)
        await panel_update_throttled(
            0,
            q.message,
            "Сессии:" if rows else "Сессий нет.",
            reply_markup=session_list_kb(rows) if rows else None,
            disable_web_page_preview=True,
        )
        await q.answer()
        return

    if action == "view" and sid:
        rec = await load_session(sid)
        if not rec:
            await q.answer("Сессия не найдена", show_alert=True)
            return
        alive, msg = await check_session_alive(rec)
        alive_line = f"<b>Соединение:</b> {msg}\n"
        tail = _render_logs(sid)
        st_row = await _load_settings_for_session(rec.id)
        await panel_update_throttled(
            rec.id,
            q.message,
            format_session(rec, alive_line=alive_line, settings=st_row) + tail,
            reply_markup=session_detail_kb(rec.id, show_reconnect=not alive),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        PANEL_MSG[rec.id] = q.message
        await q.answer()
        return

    if action == "logs" and sid:
        await open_logs_ui(q, sid, run_only_latest=False)
        return

    if action == "reconnect" and sid:
        rec = await load_session(sid)
        if not rec:
            await q.answer("Сессия не найдена", show_alert=True)
            return
        ok, msg = await _send_reconnect_code(rec)
        alive_line = f"<b>Соединение:</b> {'Ожидание кода' if ok else 'Нет'}\n"
        await panel_update_throttled(
            rec.id,
            q.message,
            format_session(rec, alive_line=alive_line) + ("\n\n" + msg),
            reply_markup=session_detail_kb(rec.id, show_reconnect=not ok),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await q.answer()
        return

    if action == "run" and sid:
        if _is_running(sid):
            await q.answer("Уже работает", show_alert=True)
            return
        rec = await load_session(sid)
        if not rec:
            await q.answer("Сессия не найдена", show_alert=True)
            return

        run_id = str(uuid.uuid4())

        async def progress_cb(text: str):
            tail = _push_log(sid, text)
            try:
                await add_log(sid, run_id, text, level="info")
            except Exception:
                pass
            fresh = await load_session(sid)
            if not fresh:
                return
            status_now = "🔄 Работает" if _is_running(sid) else "⏹ Завершена"
            st_row = await _load_settings_for_session(sid)
            await panel_update_throttled(
                sid,
                q.message,
                format_session(fresh, status=status_now, settings=st_row) + "\n\n<pre>" + tail + "</pre>",
                reply_markup=session_detail_kb(fresh.id, False),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

        stop_event = asyncio.Event()
        task = asyncio.create_task(run_broadcast(rec, q.from_user.id, progress_cb, stop_event))
        RUNNING[sid] = (task, stop_event)
        LOGS.pop(sid, None)
        await progress_cb("Старт рассылки…")
        await q.answer()
        return

    if action == "stop" and sid:
        pair = RUNNING.get(sid)
        if not pair:
            await q.answer("Не запущено", show_alert=True)
            return
        task, ev = pair
        ev.set()

        async def _wait_and_update():
            try:
                await asyncio.wait_for(task, timeout=5)
            except asyncio.TimeoutError:
                task.cancel()
            finally:
                RUNNING.pop(sid, None)
                try:
                    await clients_pool.close_client(sid)
                except Exception:
                    pass
                fresh = await load_session(sid)
                if fresh:
                    tail = _render_logs(sid)
                    await panel_update_throttled(
                        sid,
                        q.message,
                        format_session(fresh, status="⏸ Остановлена") + tail,
                        reply_markup=session_detail_kb(fresh.id, True),
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )

        asyncio.create_task(_wait_and_update())
        await q.answer("Останавливаю…")
        return

    if action == "settings" and sid:
        await open_settings_ui(q, sid)
        return

    if action == "delask" and sid:
        if _is_running(sid):
            await q.answer("Сначала остановите рассылку", show_alert=True)
            return
        rec = await load_session(sid)
        if not rec:
            await q.answer("Сессия не найдена", show_alert=True)
            return
        await panel_update_throttled(
            rec.id,
            q.message,
            f"Удалить сессию <b>{rec.id} · {rec.session_name}</b>?",
            reply_markup=session_delete_confirm_kb(sid),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await q.answer()
        return

    if action == "del" and sid:
        if _is_running(sid):
            await q.answer("Сначала остановите рассылку", show_alert=True)
            return
        try:
            pair = RUNNING.pop(sid, None)
            if pair:
                task, ev = pair
                ev.set()
                try:
                    await asyncio.wait_for(task, timeout=2)
                except Exception:
                    task.cancel()
        except Exception:
            pass
        rec = await load_session(sid)
        if rec:
            try:
                await clients_pool.close_client(sid)
            except Exception:
                pass
        async with async_session() as s:
            try:
                await s.execute(delete(Settings).where(Settings.session_id == sid))
                await s.execute(delete(SessionProfile).where(SessionProfile.session_id == sid))
                await s.execute(delete(SessionsTable).where(SessionsTable.id == sid))
                await s.commit()
            except Exception:
                await s.rollback()
                raise
        if rec:
            _unlink_session_file(rec)
        rows = await _load_user_sessions(q.from_user.id)
        if not rows:
            await panel_update_throttled(sid, q.message, "Сессия удалена. Больше сессий нет.")
        else:
            await panel_update_throttled(
                sid,
                q.message,
                "Сессия удалена. Ваши сессии:",
                reply_markup=session_list_kb(rows),
                disable_web_page_preview=True,
            )
        await q.answer("Удалено")
        return

    await q.answer()

async def _load_settings_for_session(session_id: int):
    async with async_session() as s:
        res = await s.execute(
            select(Settings).where(Settings.session_id == session_id).order_by(Settings.id.desc()).limit(1)
        )
        return res.scalar_one_or_none()

@router.message(F.text.startswith("/code"))
async def enter_code_cmd(m: Message):
    parts = m.text.strip().split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdigit():
        await m.answer("Использование: /code <session_id> <код>")
        return
    sid = int(parts[1])
    code = parts[2].strip()
    cfg = RECONNECT.get(sid)
    if not cfg:
        await m.answer("Нет активной попытки реконнекта для этой сессии. Нажмите «🔁 Реконнект» в /show_sessions.")
        return
    rec = await load_session(sid)
    if not rec:
        await m.answer("Сессия не найдена")
        return
    sp = await _load_profile(sid)
    client = _make_temp_client_for_rec(rec, sp)
    try:
        await client.connect()
        try:
            await client.sign_in(phone=cfg["phone"], code=code, phone_code_hash=cfg.get("code_hash") or None)
        except PhoneCodeInvalidError:
            await m.answer("❌ Неверный код. Попробуйте ещё раз или отправьте «🔁 Реконнект» заново.")
            return
        except SessionPasswordNeededError:
            await m.answer(f"🔐 Включена двухфакторная защита. Введите пароль: /code2fa {sid} <пароль>")
            return
        RECONNECT.pop(sid, None)
        await m.answer("✅ Сессия восстановлена. Откройте карточку в /show_sessions → «Проверить».")
    except Exception as e:
        await m.answer(f"⚠️ Ошибка при входе: {e.__class__.__name__}: {e}")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

@router.message(F.text.startswith("/code2fa"))
async def enter_code2fa_cmd(m: Message):
    parts = m.text.strip().split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdigit():
        await m.answer("Использование: /code2fa <session_id> <пароль>")
        return
    sid = int(parts[1])
    password = parts[2]
    cfg = RECONNECT.get(sid)
    if not cfg:
        await m.answer("Нет активной попытки реконнекта для этой сессии. Нажмите «🔁 Реконнект» в /show_sessions.")
        return
    rec = await load_session(sid)
    if not rec:
        await m.answer("Сессия не найдена")
        return
    sp = await _load_profile(sid)
    client = _make_temp_client_for_rec(rec, sp)
    try:
        await client.connect()
        try:
            await client.sign_in(phone=cfg["phone"], password=password)
        except Exception as e:
            await m.answer(f"❌ Пароль 2FA не подошёл: {e}\nПопробуйте ещё раз: /code2fa {sid} <пароль>")
            return
        RECONNECT.pop(sid, None)
        await m.answer("✅ Сессия восстановлена по 2FA. Проверьте в /show_sessions → «Проверить».")
    except Exception as e:
        await m.answer(f"⚠️ Ошибка при входе (2FA): {e.__class__.__name__}: {e}")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass