# bot/handlers/logs.py
from __future__ import annotations

import html
from typing import Optional

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select

from core.database import async_session
from core.models import SessionsTable
from bot.services.logs_repo import fetch_logs, latest_run_id, clear_session_logs

router = Router()

MAX_LOG_TEXT = 3800

def _kb_logs(session_id: int, before_id: Optional[int], run_id: Optional[str]):
    kb = InlineKeyboardBuilder()
    if before_id:
        kb.button(text="⬇️ Ещё (старее)", callback_data=f"logs_more:{session_id}:{before_id}:{run_id or ''}")
    kb.button(text="🔄 Обновить", callback_data=f"logs_refresh:{session_id}:{run_id or ''}")
    kb.button(text="🧹 Очистить", callback_data=f"logs_clear:{session_id}")
    kb.button(text="⬅️ Назад", callback_data=f"show_sessions_view:{session_id}")
    kb.adjust(2, 2)
    return kb.as_markup()

def _format_log_row(r) -> str:
    ts = (r.created_at.strftime("%H:%M:%S") if getattr(r, "created_at", None) else "--:--:--")
    msg = html.escape(r.message or "")
    lvl = (r.level or "info").upper()
    return f"[{ts}] [{lvl}] {msg}"

def _render(rec, rows, run_id: Optional[str]) -> str:
    title = f"<b>Логи</b> — {html.escape(rec.session_name)} (id={rec.id})"
    scope = f"\nФильтр по запуску: <code>{run_id}</code>" if run_id else "\nФильтр: <i>все запуски</i>"
    if not rows:
        return f"{title}{scope}\n\n<i>Пока пусто.</i>"
    body = "\n".join(_format_log_row(r) for r in rows)
    return f"{title}{scope}\n\n<pre>{body}</pre>"

def _cut(t: str, n: int = MAX_LOG_TEXT) -> str:
    t = t or ""
    if len(t) <= n:
        return t
    i = t.rfind("\n\n", 0, n)
    if i == -1:
        i = t.rfind("\n", 0, n)
    if i == -1:
        i = n
    return t[:i] + "\n\n…обрезано…"

async def _safe_edit_text(msg, text: str, **kwargs):
    text = _cut(text)
    try:
        await msg.edit_text(text, **kwargs)
    except TelegramBadRequest as e:
        s = str(e).upper()
        if "MESSAGE_TOO_LONG" in s:
            await msg.edit_text(_cut(text), **kwargs)
        elif "MESSAGE_NOT_MODIFIED" in s:
            return
        else:
            await msg.answer(text, **kwargs)
    except Exception:
        await msg.answer(text, **kwargs)

async def _safe_answer(m: Message, text: str, **kwargs):
    await m.answer(_cut(text), **kwargs)

async def _load_session(session_id: int) -> Optional[SessionsTable]:
    async with async_session() as s:
        res = await s.execute(select(SessionsTable).where(SessionsTable.id == session_id))
        return res.scalar_one_or_none()

async def open_logs_ui(q_or_m, session_id: int, run_only_latest: bool = False):
    rec = await _load_session(session_id)
    if not rec:
        if isinstance(q_or_m, CallbackQuery):
            await q_or_m.answer("Сессия не найдена", show_alert=True)
        else:
            await _safe_answer(q_or_m, "Сессия не найдена")
        return
    run_id = None
    if run_only_latest:
        run_id = await latest_run_id(session_id)
    rows, next_before = await fetch_logs(session_id=session_id, limit=50, before_id=None, run_id=run_id)
    text = _render(rec, rows, run_id)
    kb = _kb_logs(session_id, next_before, run_id)
    if isinstance(q_or_m, CallbackQuery):
        await _safe_edit_text(q_or_m.message, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        await q_or_m.answer()
    else:
        await _safe_answer(q_or_m, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

@router.message(Command("logs"))
async def logs_cmd(m: Message):
    parts = (m.text or "").split()
    sid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    if not sid:
        await _safe_answer(m, "Использование: <code>/logs &lt;session_id&gt;</code>", parse_mode="HTML")
        return
    await open_logs_ui(m, sid, run_only_latest=False)

@router.callback_query(F.data.startswith("logs_"))
async def on_logs_cb(q: CallbackQuery):
    parts = q.data.split(":")
    action = parts[0].replace("logs_", "")
    sid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None

    if action == "open" and sid:
        await open_logs_ui(q, sid, run_only_latest=False)
        return

    if action == "refresh" and sid:
        run_id = parts[2] if len(parts) > 2 and parts[2] else None
        await open_logs_ui(q, sid, run_only_latest=bool(run_id))
        return

    if action == "more" and sid:
        before_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
        run_id = parts[3] if len(parts) > 3 and parts[3] else None
        rec = await _load_session(sid)
        if not rec:
            await q.answer("Сессия не найдена", show_alert=True)
            return
        rows, next_before = await fetch_logs(session_id=sid, limit=50, before_id=before_id, run_id=run_id)
        text = _render(rec, rows, run_id)
        kb = _kb_logs(sid, next_before, run_id)
        await _safe_edit_text(q.message, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        await q.answer()
        return

    if action == "clear" and sid:
        deleted = await clear_session_logs(sid)
        await q.answer(f"Удалено строк: {deleted}")
        await open_logs_ui(q, sid, run_only_latest=False)
        return

    await q.answer()