# bot/common/settings.py
from __future__ import annotations
import asyncio
from typing import Optional

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from core.database import async_session
from core.models import SessionsTable, Settings

# from bot.services.autoreply import (
#     is_running as ar_is_running,
#     start_autoreply,
#     stop_autoreply,
# )

router = Router()

class EditSetting(StatesGroup):
    waiting_value = State()

class EditAnswer(StatesGroup):
    waiting_text = State()   # запрашиваем answer перед включением AR

def _kb(session_id: int, desired_enabled: bool):
    kb = InlineKeyboardBuilder()
    kb.button(text="⏱ min", callback_data=f"sessset_edit:{session_id}:delay")
    kb.button(text="± max", callback_data=f"sessset_edit:{session_id}:delay_spread")
    kb.button(text="🗨 delay_in_chat", callback_data=f"sessset_edit:{session_id}:delay_in_chat")
    kb.button(text="📦 maximum_in_chat", callback_data=f"sessset_edit:{session_id}:maximum_in_chat")
    # kb.adjust(2, 2)

    kb.button(text="⏳ delay_cycle", callback_data=f"sessset_edit:{session_id}:delay_cycle")
    kb.button(text="🔁 Цикл: вкл/выкл", callback_data=f"sessset_toggle_cycle:{session_id}")

    kb.adjust(2, 2, 2)
    # if desired_enabled:
    #     kb.button(text="💬 Автоответ: выключить", callback_data=f"sessset_toggle_ar:{session_id}")
    # else:
    #     kb.button(text="💬 Автоответ: включить", callback_data=f"sessset_toggle_ar:{session_id}")

    kb.button(text="⬅️ Назад", callback_data=f"show_sessions_view:{session_id}")
    kb.adjust(2, 1)
    return kb.as_markup()

async def _load_session(sid: int) -> Optional[SessionsTable]:
    async with async_session() as s:
        res = await s.execute(select(SessionsTable).where(SessionsTable.id == sid))
        return res.scalar_one_or_none()

async def _load_or_create_settings(sid: int) -> Settings:
    async with async_session() as s:
        res = await s.execute(
            select(Settings).where(Settings.session_id == sid).order_by(Settings.id.desc()).limit(1)
        )
        row = res.scalar_one_or_none()
        if row is None:
            row = Settings(session_id=sid)  # server_default'ы применятся
            s.add(row)
            await s.commit()
            await s.refresh(row)
        return row

def _fmt_settings(rec: SessionsTable, st: Settings) -> str:
    desired_enabled = bool(getattr(st, "autoreply_enabled", False))
    # running = ar_is_running(rec.id)

    # if running and desired_enabled:
    #     ar_line = "🔊 Автоответ: включён (работает)"
    # elif desired_enabled and not running:
    #     ar_line = "⚠️ Автоответ: включён в БД, но сервис не запущен (перезапускните снизу)"
    # elif (rec.answer or "").strip():
    #     ar_line = "⏸ Автоответ: выключен (текст задан)"
    # else:
    #     ar_line = "— Автоответ: выключен (текст не задан)"

    delay           = getattr(st, "delay", 3)
    delay_spread    = getattr(st, "delay_spread", 1)
    delay_in_chat   = getattr(st, "delay_in_chat", 5)
    maximum_in_chat = getattr(st, "maximum_in_chat", 1)
    delay_cycle     = getattr(st, "delay_cycle", 800)
    cycle_enabled   = bool(getattr(st, "cycle_enabled", True))
    cycle_line = "включён" if cycle_enabled else "выключен"

    return (
        f"<b>Настройки для сессии:</b> {rec.session_name} (ID {rec.id})\n\n"
        f"⏱ <b>min</b>: {delay}\n"
        f"± <b>max</b>: {delay_spread}\n"
        f"🔁 <b>Цикл рассылки</b>: {cycle_line}\n"
        f"⏳ <b>delay_cycle</b>: {delay_cycle} c\n"
        # f"🗨 <b>delay_in_chat</b>: {delay_in_chat}\n"
        # f"📦 <b>maximum_in_chat</b>: {maximum_in_chat}\n"
        # f"💬 {ar_line}\n"
    )

async def open_settings_ui(cb_or_msg: CallbackQuery | Message, session_id: int):
    rec = await _load_session(session_id)
    if not rec:
        msg = "Сессия не найдена"
        if isinstance(cb_or_msg, CallbackQuery):
            await cb_or_msg.answer(msg, show_alert=True); return
        else:
            await cb_or_msg.answer(msg); return

    st = await _load_or_create_settings(session_id)
    text = _fmt_settings(rec, st)
    kb = _kb(session_id, bool(getattr(st, "autoreply_enabled", False)))

    if isinstance(cb_or_msg, CallbackQuery):
        try:
            await cb_or_msg.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception:
            await cb_or_msg.message.answer(text, parse_mode="HTML", reply_markup=kb)
        await cb_or_msg.answer()
    else:
        await cb_or_msg.answer(text, parse_mode="HTML", reply_markup=kb)

@router.callback_query(F.data.startswith("sessset_edit:"))
async def on_edit_click(q: CallbackQuery, state: FSMContext):
    try:
        _, sid_str, field = q.data.split(":")
        sid = int(sid_str)
    except Exception:
        await q.answer("Некорректный запрос", show_alert=True); return

    if field not in {"delay", "delay_spread", "delay_in_chat", "maximum_in_chat", "delay_cycle"}:
        await q.answer("Неизвестное поле", show_alert=True); return

    await state.set_state(EditSetting.waiting_value)
    await state.update_data(_sid=sid, _field=field)
    await q.message.edit_text(f"Введите новое целое значение для <b>{field}</b>:", parse_mode="HTML")
    await q.answer()

@router.callback_query(F.data.startswith("sessset_toggle_cycle:"))
async def on_toggle_cycle(q: CallbackQuery):
    try:
        sid = int(q.data.split(":")[1])
    except Exception:
        await q.answer("Некорректный запрос", show_alert=True); return

    async with async_session() as s:
        res = await s.execute(select(Settings).where(Settings.session_id == sid).order_by(Settings.id.desc()).limit(1))
        st = res.scalar_one_or_none()
        if st is None:
            st = Settings(session_id=sid)
            s.add(st)
            await s.flush()
        st.cycle_enabled = not bool(getattr(st, "cycle_enabled", False))
        await s.commit()

    await open_settings_ui(q, sid)

@router.message(EditSetting.waiting_value, F.text)
async def on_edit_value(m: Message, state: FSMContext):
    data = await state.get_data()
    sid = data.get("_sid")
    field = data.get("_field")

    txt = (m.text or "").strip()
    if not (txt.lstrip("-").isdigit()):
        await m.answer("Значение должно быть целым числом. Попробуйте снова:")
        return
    new_val = int(txt)
    if new_val < 0:
        await m.answer("Значение не может быть отрицательным. Попробуйте снова:")
        return

    async with async_session() as s:
        res = await s.execute(
            select(Settings).where(Settings.session_id == sid).order_by(Settings.id.desc()).limit(1)
        )
        row = res.scalar_one_or_none()
        if row is None:
            row = Settings(session_id=sid)
            s.add(row)
            await s.flush()

        setattr(row, field, new_val)
        await s.commit()
        await s.refresh(row)

    await state.clear()
    await open_settings_ui(m, sid)

@router.callback_query(F.data.startswith("sessset_toggle_ar:"))
async def on_toggle_autoreply(q: CallbackQuery, state: FSMContext):
    try:
        sid = int(q.data.split(":")[1])
    except Exception:
        await q.answer("Некорректный запрос", show_alert=True); return

    rec = await _load_session(sid)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return

    st = await _load_or_create_settings(sid)
    desired = bool(getattr(st, "autoreply_enabled", False))
    # running = ar_is_running(sid)

    # Выкл → Вкл
    if not desired:
        # если answer пуст — запросим
        if not (rec.answer or "").strip():
            await state.set_state(EditAnswer.waiting_text)
            await state.update_data(_sid=sid)
            await q.message.edit_text(
                "Введите текст автоответа (будет отправляться в ЛС на входящие сообщения):",
                parse_mode="HTML"
            )
            await q.answer()
            return

        # включаем флаг и запускаем сервис
        async with async_session() as s:
            res = await s.execute(select(Settings).where(Settings.session_id == sid))
            st = res.scalar_one_or_none()
            st.autoreply_enabled = True
            await s.commit()

        # if not running:
        #     async def _progress(_): pass
        #     try:
        #         await start_autoreply(rec, rec.owner_user_id, _progress)
        #     except Exception as e:
        #         await q.answer(f"Не удалось запустить: {e}", show_alert=True)

        await open_settings_ui(q, sid)
        return

    # Вкл → Выкл
    async with async_session() as s:
        res = await s.execute(select(Settings).where(Settings.session_id == sid))
        st = res.scalar_one_or_none()
        st.autoreply_enabled = False
        await s.commit()

    # if running:
    #     async def _progress(_): pass
    #     try:
    #         await stop_autoreply(sid, _progress)
    #     except Exception as e:
    #         await q.answer(f"Не удалось остановить: {e}", show_alert=True)

    await open_settings_ui(q, sid)

@router.message(EditAnswer.waiting_text, F.text)
async def on_answer_text(m: Message, state: FSMContext):
    data = await state.get_data()
    sid = data.get("_sid")
    text = (m.text or "").strip()
    if not text:
        await m.answer("Текст не может быть пустым. Введите ещё раз:")
        return

    # сохранить answer и включить флаг
    async with async_session() as s:
        res = await s.execute(select(SessionsTable).where(SessionsTable.id == sid))
        rec = res.scalar_one_or_none()
        if not rec:
            await state.clear()
            await m.answer("Сессия не найдена.")
            return
        rec.answer = text

        res2 = await s.execute(select(Settings).where(Settings.session_id == sid))
        st = res2.scalar_one_or_none()
        if st is None:
            st = Settings(session_id=sid)
            s.add(st)
            await s.flush()
        st.autoreply_enabled = True
        await s.commit()
        owner_id = getattr(rec, "owner_user_id", m.from_user.id)

    # запуск сервиса
    async def _progress(line: str):
        try:
            await m.answer(f"[AR {sid}] {line}")
        except Exception:
            pass

    try:
        # перечитать сессию с сохранённым answer
        rec2 = await _load_session(sid)
        # await start_autoreply(rec2, owner_id, _progress)
        await m.answer("✅ Автоответчик запущен.")
    except Exception as e:
        await m.answer(f"⚠️ Не удалось запустить автоответчик: {e}")

    await state.clear()
    await open_settings_ui(m, sid)