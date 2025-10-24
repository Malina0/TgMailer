# bot/handlers/api_pairs.py
from __future__ import annotations

from typing import Optional, List

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

from sqlalchemy import select, delete, update, and_

from core.database import async_session
from core.models import Pairs

router = Router()


# =========================
# FSM
# =========================
class AddPair(StatesGroup):
    app_name = State()
    api_id = State()
    api_hash = State()


class EditPair(StatesGroup):
    app_name = State()
    api_id = State()
    api_hash = State()


# =========================
# DB helpers
# =========================
async def _load_pairs() -> List[Pairs]:
    async with async_session() as s:
        res = await s.execute(select(Pairs).order_by(Pairs.id.asc()))
        return res.scalars().all()


async def _load_pair(pair_id: int) -> Optional[Pairs]:
    async with async_session() as s:
        res = await s.execute(select(Pairs).where(Pairs.id == pair_id))
        return res.scalar_one_or_none()


async def _exists_duplicate(api_id: int, api_hash: str, exclude_id: Optional[int] = None) -> bool:
    async with async_session() as s:
        stmt = select(Pairs).where(
            and_(
                Pairs.api_id == api_id,
                Pairs.api_hash == api_hash
            )
        )
        if exclude_id is not None:
            stmt = stmt.where(Pairs.id != exclude_id)
        res = await s.execute(stmt.limit(1))
        return res.scalar_one_or_none() is not None


# =========================
# UI helpers
# =========================
def _list_kb(rows: List[Pairs]):
    kb = InlineKeyboardBuilder()
    for r in rows:
        # в списке показываем название приложения (если пусто — подстрахуемся)
        title = f"{r.id} · {r.app_name or 'Без названия'}"
        kb.button(text=title[:64], callback_data=f"api_pairs_view:{r.id}")
    kb.adjust(1)
    kb.button(text="➕ Добавить пару", callback_data="api_pairs_add")
    kb.adjust(1)
    return kb.as_markup()


def _detail_kb(pair_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Изменить", callback_data=f"api_pairs_edit:{pair_id}")
    kb.button(text="🗑 Удалить", callback_data=f"api_pairs_delask:{pair_id}")
    kb.button(text="⬅️ Назад", callback_data="api_pairs_back")
    kb.adjust(2, 1)
    return kb.as_markup()


def _delete_confirm_kb(pair_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, удалить", callback_data=f"api_pairs_del:{pair_id}")
    kb.button(text="✖️ Отмена", callback_data=f"api_pairs_view:{pair_id}")
    kb.adjust(2)
    return kb.as_markup()


def _format_pair(rec: Pairs) -> str:
    return (
        f"<b>Пара API</b>\n"
        f"<b>ID:</b> {rec.id}\n"
        f"<b>Название пары:</b> {rec.app_name or '—'}\n"
        f"<b>api_id:</b> {rec.api_id}\n"
        f"<b>api_hash:</b> <code>{rec.api_hash}</code>\n"
    )


# =========================
# Handlers
# =========================
@router.message(Command("api_pairs"))
async def api_pairs_root(m: Message, state: FSMContext):
    await state.clear()
    rows = await _load_pairs()
    if not rows:
        await m.answer("Пока нет сохранённых пар API.", reply_markup=_list_kb(rows))
        return
    await m.answer("Сохранённые пары API:", reply_markup=_list_kb(rows))


@router.callback_query(F.data.startswith("api_pairs_"))
async def pairs_cb(q: CallbackQuery, state: FSMContext):
    parts = q.data.split(":")
    action = parts[0].replace("api_pairs_", "")
    pid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None

    # Назад в список
    if action == "back":
        rows = await _load_pairs()
        text = "Сохранённые пары API:" if rows else "Пока нет сохранённых пар API."
        await q.message.edit_text(text, reply_markup=_list_kb(rows))
        await q.answer()
        return

    # Просмотр
    if action == "view" and pid:
        rec = await _load_pair(pid)
        if not rec:
            await q.answer("Пара не найдена", show_alert=True)
            return
        await q.message.edit_text(
            _format_pair(rec),
            reply_markup=_detail_kb(rec.id),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await q.answer()
        return

    # Добавить
    if action == "add":
        await state.clear()
        await state.set_state(AddPair.app_name)
        await q.message.edit_text("Введите <b>название пары</b>:", parse_mode="HTML")
        await q.answer()
        return

    # Изменить
    if action == "edit" and pid:
        rec = await _load_pair(pid)
        if not rec:
            await q.answer("Пара не найдена", show_alert=True)
            return
        await state.clear()
        await state.update_data(edit_id=pid)
        await state.set_state(EditPair.app_name)
        await q.message.edit_text(
            f"Изменение пары <b>{pid}</b>\n"
            f"Текущее название: <b>{rec.app_name or '—'}</b>\n\n"
            f"Введите новое <b>название пары</b>:",
            parse_mode="HTML",
        )
        await q.answer()
        return

    # Подтверждение удаления
    if action == "delask" and pid:
        rec = await _load_pair(pid)
        if not rec:
            await q.answer("Пара не найдена", show_alert=True)
            return
        await q.message.edit_text(
            f"Удалить пару <b>{pid}</b> (<b>{rec.app_name or 'без названия'}</b>)?",
            reply_markup=_delete_confirm_kb(pid),
            parse_mode="HTML",
        )
        await q.answer()
        return

    # Удалить
    if action == "del" and pid:
        async with async_session() as s:
            await s.execute(delete(Pairs).where(Pairs.id == pid))
            await s.commit()
        rows = await _load_pairs()
        text = "Пара удалена. Сохранённые пары API:" if rows else "Пара удалена. Пары отсутствуют."
        await q.message.edit_text(text, reply_markup=_list_kb(rows))
        await q.answer("Удалено")
        return

    await q.answer()


# =========================
# FSM: Add
# =========================
@router.message(AddPair.app_name, F.text)
async def add_app_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name:
        await m.answer("Название не может быть пустым. Введите ещё раз:")
        return
    if len(name) > 100:
        await m.answer("Название слишком длинное (макс. 100 символов). Введите ещё раз:")
        return
    await state.update_data(app_name=name)
    await state.set_state(AddPair.api_id)
    await m.answer("Введите <b>api_id</b> (число):", parse_mode="HTML")


@router.message(AddPair.api_id, F.text)
async def add_api_id(m: Message, state: FSMContext):
    val = m.text.strip()
    if not val.isdigit():
        await m.answer("api_id должен быть числом. Введите ещё раз:")
        return
    await state.update_data(api_id=int(val))
    await state.set_state(AddPair.api_hash)
    await m.answer("Теперь введите <b>api_hash</b>:", parse_mode="HTML")


@router.message(AddPair.api_hash, F.text)
async def add_api_hash(m: Message, state: FSMContext):
    val = m.text.strip()
    if not val:
        await m.answer("api_hash не может быть пустым. Введите ещё раз:")
        return

    data = await state.get_data()
    app_name = data["app_name"]
    api_id = int(data["api_id"])

    # проверка дубля
    if await _exists_duplicate(api_id, val):
        await state.clear()
        await m.answer("❌ Такая пара уже существует (совпадает api_id+api_hash). Добавление отменено.")
        return

    async with async_session() as s:
        rec = Pairs(app_name=app_name, api_id=api_id, api_hash=val)
        s.add(rec)
        await s.commit()
        await s.refresh(rec)

    await state.clear()
    await m.answer("✅ Пара добавлена:\n" + _format_pair(rec), parse_mode="HTML")

    rows = await _load_pairs()
    await m.answer("Сохранённые пары API:", reply_markup=_list_kb(rows))


# =========================
# FSM: Edit
# =========================
@router.message(EditPair.app_name, F.text)
async def edit_app_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name:
        await m.answer("Название не может быть пустым. Введите ещё раз:")
        return
    if len(name) > 100:
        await m.answer("Название слишком длинное (макс. 100 символов). Введите ещё раз:")
        return
    await state.update_data(new_app_name=name)
    await state.set_state(EditPair.api_id)

    data = await state.get_data()
    pid = int(data.get("edit_id", 0))
    rec = await _load_pair(pid)
    cur_api_id = rec.api_id if rec else "—"
    await m.answer(
        f"Текущий <b>api_id</b>: <code>{cur_api_id}</code>\nВведите новый <b>api_id</b> (число):",
        parse_mode="HTML",
    )


@router.message(EditPair.api_id, F.text)
async def edit_api_id(m: Message, state: FSMContext):
    val = m.text.strip()
    if not val.isdigit():
        await m.answer("api_id должен быть числом. Введите ещё раз:")
        return
    await state.update_data(new_api_id=int(val))
    await state.set_state(EditPair.api_hash)

    data = await state.get_data()
    pid = int(data.get("edit_id", 0))
    rec = await _load_pair(pid)
    cur_hash = rec.api_hash if rec else "—"
    await m.answer(
        f"Текущий <b>api_hash</b>: <code>{cur_hash}</code>\nВведите новый <b>api_hash</b>:",
        parse_mode="HTML",
    )


@router.message(EditPair.api_hash, F.text)
async def edit_api_hash(m: Message, state: FSMContext):
    val = m.text.strip()
    if not val:
        await m.answer("api_hash не может быть пустым. Введите ещё раз:")
        return

    data = await state.get_data()
    pid = int(data.get("edit_id", 0))
    new_api_id = int(data.get("new_api_id"))
    new_app_name = data.get("new_app_name", "").strip()

    rec = await _load_pair(pid)
    if not rec:
        await state.clear()
        await m.answer("❌ Пара не найдена.")
        return

    # проверка дубля при обновлении
    if await _exists_duplicate(new_api_id, val, exclude_id=pid):
        await state.clear()
        await m.answer("❌ Такая пара уже существует (совпадает api_id+api_hash). Обновление отменено.")
        return

    async with async_session() as s:
        await s.execute(
            update(Pairs)
            .where(Pairs.id == pid)
            .values(app_name=new_app_name, api_id=new_api_id, api_hash=val)
        )
        await s.commit()

    await state.clear()
    rec = await _load_pair(pid)
    await m.answer("✅ Пара обновлена:\n" + _format_pair(rec), parse_mode="HTML")

    rows = await _load_pairs()
    await m.answer("Сохранённые пары API:", reply_markup=_list_kb(rows))