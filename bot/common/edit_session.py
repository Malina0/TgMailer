# bot/handlers/edit_session.py
from __future__ import annotations

import os
import re
import shutil
import stat
from typing import Optional, Tuple
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

import httpx
import socks
from sqlalchemy import select, update
from telethon.errors import ApiIdInvalidError

from core.database import async_session
from core.models import SessionsTable, SessionProfile, Pairs
from bot.services.client_pool import clients_pool, slugify
from core.client_profile import gen_profile
from core.utils.proxy import PROXY_RE

router = Router()

SESSIONS_ROOT = os.getenv("SESSIONS_DIR", "sessions")
os.makedirs(SESSIONS_ROOT, exist_ok=True)

# ========== utils / paths ==========
def user_dir(owner_id: int) -> str:
    path = os.path.join(SESSIONS_ROOT, str(owner_id))
    os.makedirs(path, exist_ok=True)
    return path

def session_file_path(rec: SessionsTable) -> str:
    return os.path.join(user_dir(rec.owner_user_id), f"{rec.id}_{slugify(rec.session_name)}.session")

# ========== proxy helpers ==========
# PROXY_RE = re.compile(
#     r"^(?P<login>[^:@]+):(?P<password>[^:@]+)@(?P<host>(?:\d{1,3}\.){3}\d{1,3}):(?P<port>\d{2,5})$"
# )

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

async def check_proxy_socks5(proxy_str: str, timeout: float = 6.0) -> Tuple[bool, str]:
    """
    Проверяем SOCKS5 через HTTP-запрос к ip-api.com.
    Возвращает (ok, country_or_reason).
    """
    d = parse_proxy(proxy_str)
    if not d:
        return False, "Неверный формат. Используйте login:pass@ip:port"

    proxy_url = f"socks5://{d['login']}:{d['password']}@{d['host']}:{d['port']}"
    try:
        async with httpx.AsyncClient(proxy=proxy_url, timeout=timeout) as client:
            r = await client.get("http://ip-api.com/json")
        r.raise_for_status()
        j = r.json()
        if j.get("status") != "success":
            return False, f"Прокси отклонил запрос: {j.get('message', 'unknown error')}"
        country = j.get("country", "Unknown")
        return True, country
    except Exception as e:
        return False, f"Ошибка HTTP-подключения через прокси: {e}"

# ========== FSM ==========
class EditSession(StatesGroup):
    menu = State()
    rename = State()
    proxy = State()
    answer = State()
    api_pair_choose = State()
    api_manual_id = State()
    api_manual_hash = State()

# ========== keyboards ==========
def edit_menu_kb(sid: int) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Переименовать", callback_data=f"edit_session_rename:{sid}")
    kb.button(text="🌐 Proxy", callback_data=f"edit_session_proxy:{sid}")
    kb.button(text="💬 Answer", callback_data=f"edit_session_answer:{sid}")
    kb.button(text="🔑 API-пара", callback_data=f"edit_session_api:{sid}")
    kb.button(text="📱 Сменить устройство (fingerprint)", callback_data=f"edit_session_fp:{sid}")
    kb.button(text="⬅️ Назад", callback_data=f"show_sessions_view:{sid}")
    kb.adjust(2, 2, 2)
    return kb

def pairs_keyboard(rows) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    for r in rows:
        title = f"{r.id} · {r.app_name or 'Без названия'}"
        kb.button(text=title[:64], callback_data=f"edit_session_pair_pick:{r.id}")
    kb.adjust(1)
    kb.button(text="🔢 Указать вручную", callback_data="edit_session_pair_manual")
    kb.button(text="⬅️ Отмена", callback_data="edit_session_pair_cancel")
    kb.adjust(1)
    return kb

# ========== helpers ==========
async def _load_session_owned(session_id: int, owner_id: int) -> Optional[SessionsTable]:
    async with async_session() as s:
        res = await s.execute(
            select(SessionsTable).where(
                SessionsTable.id == session_id,
                SessionsTable.owner_user_id == owner_id
            )
        )
        return res.scalar_one_or_none()

async def _close_pool_client(session_id: int):
    """Корректно закрыть клиента для этой сессии (чтобы пересобрался с новыми настройками)."""
    try:
        await clients_pool.close_client(session_id)
    except Exception:
        pass

# ========== entry points ==========
@router.callback_query(F.data.startswith("edit_session_open:"))
async def open_edit_from_show(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True)
        return

    await state.set_state(EditSession.menu)
    await state.update_data(_sid=sid)
    await q.message.edit_text(
        f"⚙️ Редактирование сессии <b>{rec.session_name}</b> (id={rec.id})",
        parse_mode="HTML",
        reply_markup=edit_menu_kb(sid).as_markup(),
        disable_web_page_preview=True,
    )
    await q.answer()

@router.message(Command("edit_session"))
async def cmd_edit_session(m: Message, state: FSMContext):
    """
    /edit_session <id>
    """
    parts = (m.text or "").strip().split()
    if len(parts) != 2 or not parts[1].isdigit():
        await m.answer("Использование: /edit_session <session_id>")
        return
    sid = int(parts[1])
    rec = await _load_session_owned(sid, m.from_user.id)
    if not rec:
        await m.answer("Сессия не найдена или вам не принадлежит.")
        return

    await state.set_state(EditSession.menu)
    await state.update_data(_sid=sid)
    await m.answer(
        f"⚙️ Редактирование сессии <b>{rec.session_name}</b> (id={rec.id})",
        parse_mode="HTML",
        reply_markup=edit_menu_kb(sid).as_markup(),
    )

# ========== rename ==========
@router.callback_query(F.data.startswith("edit_session_rename:"))
async def cb_rename_ask(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return
    await state.set_state(EditSession.rename)
    await state.update_data(_sid=sid)
    await q.message.edit_text(
        f"📝 Новое имя для сессии <b>{rec.session_name}</b>?\n"
        f"(только имя файла/метки, без пробелов; допустимы буквы/цифры/._-)\n"
        f"Отправьте текст или /cancel",
        parse_mode="HTML"
    )
    await q.answer()

@router.message(EditSession.rename, F.text)
async def do_rename(m: Message, state: FSMContext):
    if m.text.strip().lower() == "/cancel":
        data = await state.get_data()
        sid = int(data["_sid"])
        await state.set_state(EditSession.menu)
        await m.answer("Отменено.", reply_markup=edit_menu_kb(sid).as_markup())
        return

    data = await state.get_data()
    sid = int(data["_sid"])
    rec = await _load_session_owned(sid, m.from_user.id)
    if not rec:
        await m.answer("Сессия не найдена"); return

    new_name = slugify(m.text)
    if not new_name:
        await m.answer("Имя пустое. Введите снова или /cancel")
        return

    old_path = session_file_path(rec)
    # обновим в БД имя — файл переименовываем после закрытия клиента
    async with async_session() as s:
        await s.execute(
            update(SessionsTable)
            .where(SessionsTable.id == rec.id)
            .values(session_name=new_name)
        )
        await s.commit()

    await _close_pool_client(rec.id)

    new_path = session_file_path(
        SessionsTable(
            id=rec.id,
            owner_user_id=rec.owner_user_id,
            session_name=new_name
        )
    )

    try:
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        if os.path.exists(old_path):
            shutil.move(old_path, new_path)
        try:
            os.chmod(new_path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            pass
    except Exception as e:
        await m.answer(f"⚠️ Переименовано в БД, но не удалось переместить файл: {e}")
    else:
        await m.answer(f"✅ Переименовано: <code>{new_name}</code>", parse_mode="HTML")

    await state.set_state(EditSession.menu)
    await m.answer("Что дальше?", reply_markup=edit_menu_kb(rec.id).as_markup())

# ========== proxy ==========
@router.callback_query(F.data.startswith("edit_session_proxy:"))
async def cb_proxy_ask(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return
    await state.set_state(EditSession.proxy)
    await state.update_data(_sid=sid)
    await q.message.edit_text(
        "🌐 Введите SOCKS5 в формате <code>login:pass@ip:port</code>\n"
        "или отправьте <b>/skip</b> — работать без прокси.\n"
        "Отправьте текст или /cancel.",
        parse_mode="HTML"
    )
    await q.answer()

@router.message(EditSession.proxy, F.text)
async def do_proxy(m: Message, state: FSMContext):
    txt = m.text.strip()
    if txt.lower() == "/cancel":
        data = await state.get_data(); sid = int(data["_sid"])
        await state.set_state(EditSession.menu)
        await m.answer("Отменено.", reply_markup=edit_menu_kb(sid).as_markup())
        return

    data = await state.get_data()
    sid = int(data["_sid"])
    rec = await _load_session_owned(sid, m.from_user.id)
    if not rec:
        await m.answer("Сессия не найдена"); return

    if txt.lower() in ("/skip", "skip", ""):
        proxy_val = ""
        geo = "no-proxy"
    else:
        ok, info = await check_proxy_socks5(txt)
        if not ok:
            await m.answer(f"❌ Прокси не работает: {info}\nВведите снова или /skip")
            return
        proxy_val = txt
        geo = info

    async with async_session() as s:
        await s.execute(
            update(SessionsTable)
            .where(SessionsTable.id == rec.id)
            .values(proxy=proxy_val, geo=geo)
        )
        await s.commit()

    await _close_pool_client(rec.id)
    await m.answer(f"✅ Прокси обновлён ({geo}). Клиент будет переподключён при следующем использовании.")
    await state.set_state(EditSession.menu)
    await m.answer("Что дальше?", reply_markup=edit_menu_kb(rec.id).as_markup())

# ========== answer ==========
@router.callback_query(F.data.startswith("edit_session_answer:"))
async def cb_answer_ask(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return
    await state.set_state(EditSession.answer)
    await state.update_data(_sid=sid)
    await q.message.edit_text(
        "💬 Введите новый <b>answer</b> (или /skip — очистить, /cancel — отмена):",
        parse_mode="HTML"
    )
    await q.answer()

@router.message(EditSession.answer, F.text)
async def do_answer(m: Message, state: FSMContext):
    txt = m.text.strip()
    data = await state.get_data()
    sid = int(data["_sid"])
    rec = await _load_session_owned(sid, m.from_user.id)
    if not rec:
        await m.answer("Сессия не найдена"); return

    if txt.lower() == "/cancel":
        await state.set_state(EditSession.menu)
        await m.answer("Отменено.", reply_markup=edit_menu_kb(sid).as_markup())
        return
    if txt.lower() in ("/skip", "skip"):
        txt = ""

    async with async_session() as s:
        await s.execute(
            update(SessionsTable)
            .where(SessionsTable.id == rec.id)
            .values(answer=txt)
        )
        await s.commit()

    await m.answer("✅ Answer обновлён.")
    await state.set_state(EditSession.menu)
    await m.answer("Что дальше?", reply_markup=edit_menu_kb(rec.id).as_markup())

# ========== API pair ==========
@router.callback_query(F.data.startswith("edit_session_api:"))
async def cb_api_choose(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return

    async with async_session() as s:
        res = await s.execute(select(Pairs).order_by(Pairs.id.asc()))
        pairs = res.scalars().all()

    await state.update_data(_sid=sid)
    await state.set_state(EditSession.api_pair_choose)

    if pairs:
        kb = pairs_keyboard(pairs).as_markup()
        await q.message.edit_text(
            "Выберите новую API-пару или укажите вручную:",
            reply_markup=kb
        )
    else:
        await q.message.edit_text("Пар в базе нет. Введите *api_id* (число):")
        await state.set_state(EditSession.api_manual_id)
    await q.answer()

@router.callback_query(F.data.startswith("edit_session_pair_pick:"))
async def cb_api_pick(q: CallbackQuery, state: FSMContext):
    pid = int(q.data.split(":")[1])
    data = await state.get_data(); sid = int(data["_sid"])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return

    async with async_session() as s:
        res = await s.execute(select(Pairs).where(Pairs.id == pid))
        pair = res.scalar_one_or_none()
    if not pair:
        await q.answer("Пара не найдена", show_alert=True); return

    # применяем пару
    async with async_session() as s:
        await s.execute(
            update(SessionsTable)
            .where(SessionsTable.id == rec.id)
            .values(api_id=int(pair.api_id), api_hash=str(pair.api_hash))
        )
        await s.commit()

    await _close_pool_client(rec.id)
    await q.message.edit_text(
        f"✅ API-пара обновлена (id={pair.id}). Клиент будет переподключён при следующем использовании.\n\n"
        "Что дальше?",
        reply_markup=edit_menu_kb(rec.id).as_markup()
    )
    await q.answer()

@router.callback_query(F.data == "edit_session_pair_manual")
async def cb_api_manual(q: CallbackQuery, state: FSMContext):
    await state.set_state(EditSession.api_manual_id)
    await q.message.edit_text("Введите *api_id* (число):")
    await q.answer()

@router.callback_query(F.data == "edit_session_pair_cancel")
async def cb_api_cancel(q: CallbackQuery, state: FSMContext):
    data = await state.get_data(); sid = int(data["_sid"])
    await state.set_state(EditSession.menu)
    await q.message.edit_text("Отменено.", reply_markup=edit_menu_kb(sid).as_markup())
    await q.answer()

@router.message(EditSession.api_manual_id, F.text)
async def h_api_manual_id(m: Message, state: FSMContext):
    txt = m.text.strip()
    if not txt.isdigit():
        await m.answer("api_id должен быть числом. Введите снова или /cancel")
        return
    await state.update_data(_api_id=int(txt))
    await state.set_state(EditSession.api_manual_hash)
    await m.answer("Теперь введите *api_hash*:")

@router.message(EditSession.api_manual_hash, F.text)
async def h_api_manual_hash(m: Message, state: FSMContext):
    data = await state.get_data()
    sid = int(data["_sid"])
    api_id = int(data["_api_id"])
    api_hash = m.text.strip()

    rec = await _load_session_owned(sid, m.from_user.id)
    if not rec:
        await m.answer("Сессия не найдена"); return

    async with async_session() as s:
        await s.execute(
            update(SessionsTable)
            .where(SessionsTable.id == rec.id)
            .values(api_id=api_id, api_hash=api_hash)
        )
        await s.commit()

    await _close_pool_client(rec.id)
    await m.answer("✅ API-пара обновлена. Клиент будет переподключён при следующем использовании.")
    await state.set_state(EditSession.menu)
    await m.answer("Что дальше?", reply_markup=edit_menu_kb(rec.id).as_markup())

# ========== regenerate device fingerprint ==========
@router.callback_query(F.data.startswith("edit_session_fp:"))
async def cb_fp_regen(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    rec = await _load_session_owned(sid, q.from_user.id)
    if not rec:
        await q.answer("Сессия не найдена", show_alert=True); return

    p = gen_profile(lang="ru")  # можно добавить prefer_platform=...
    async with async_session() as s:
        # upsert в SessionProfile
        res = await s.execute(select(SessionProfile).where(SessionProfile.session_id == rec.id))
        row = res.scalar_one_or_none()
        if row:
            row.device_model = p.device_model
            row.system_version = p.system_version
            row.app_version = p.app_version
            row.lang_code = p.lang_code
            row.system_lang_code = p.system_lang_code
        else:
            s.add(SessionProfile(
                session_id=rec.id,
                device_model=p.device_model,
                system_version=p.system_version,
                app_version=p.app_version,
                lang_code=p.lang_code,
                system_lang_code=p.system_lang_code,
            ))
        await s.commit()

    await _close_pool_client(rec.id)
    await q.message.edit_text(
        "✅ Отпечаток устройства обновлён.\n"
        "Клиент будет взят из пула уже с новыми полями при следующем использовании.\n\n"
        "Что дальше?",
        reply_markup=edit_menu_kb(rec.id).as_markup()
    )
    await q.answer()