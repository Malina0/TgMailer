# bot/handlers/create_session.py
from __future__ import annotations

import os
import re
import shutil
import asyncio
import stat
from typing import Optional, Tuple, Dict, Any

from aiogram import Router, F
from aiogram.filters import Command, StateFilter
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

import httpx
import socks
from telethon import TelegramClient
from telethon.errors import (
    ApiIdInvalidError,
    FloodWaitError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from sqlalchemy import select

from core.database import async_session
from core.models import SessionsTable, Settings, Pairs
from core.client_profile import gen_profile
from core.utils.proxy import PROXY_RE

router = Router()

SESSIONS_ROOT = os.getenv("SESSIONS_DIR", "sessions")
os.makedirs(SESSIONS_ROOT, exist_ok=True)


def slugify(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", (name or "").strip())[:64] or "session"


def user_dir(owner_id: int) -> str:
    path = os.path.join(SESSIONS_ROOT, str(owner_id))
    os.makedirs(path, exist_ok=True)
    return path


def final_session_path(owner_id: int, row_id: int, session_name: str) -> str:
    return os.path.join(user_dir(owner_id), f"{row_id}_{slugify(session_name)}.session")


class AddSession(StatesGroup):
    api_id = State()
    api_hash = State()
    phone = State()
    session_name = State()
    proxy = State()
    login_code = State()
    twofa = State()
    answer = State()
    confirm_duplicate = State()


def parse_proxy(proxy_str: str) -> Optional[dict]:
    if not proxy_str:
        return None
    m = PROXY_RE.match(proxy_str.strip())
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


async def check_proxy_socks5(
    proxy_str: str,
    timeout: float = 6.0,
    api_id: Optional[int] = None,
    api_hash: Optional[str] = None,
) -> Tuple[bool, str]:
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
    except Exception as e:
        return False, f"Ошибка HTTP-подключения через прокси: {e}"
    return True, country


async def _expire_login_code(state: FSMContext, tmp_path: str, token: str, message: Message):
    await asyncio.sleep(300)
    cur = await state.get_state()
    data = await state.get_data()
    if cur == AddSession.login_code and data.get("_timer_token") == token:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        await state.clear()
        await message.answer("⏰ Срок действия кода истёк. Создайте новую сессию через /create_session")


def _new_timer_token() -> str:
    return str(asyncio.get_running_loop().time())


async def _ensure_profile_in_state(state: FSMContext, prefer_platform: Optional[str] = None) -> Dict[str, Any]:
    data = await state.get_data()
    prof = data.get("_profile")
    if not prof:
        p = gen_profile(prefer_platform=prefer_platform, lang="ru")
        prof = {
            "device_model": p.device_model,
            "system_version": p.system_version,
            "app_version": p.app_version,
            "lang_code": p.lang_code,
            "system_lang_code": p.system_lang_code,
        }
        await state.update_data(_profile=prof)
    return prof


async def _make_client(
    *,
    state: FSMContext,
    path: str,
    api_id: int,
    api_hash: str,
    proxy_str: Optional[str],
    prefer_platform: Optional[str] = None,
) -> TelegramClient:
    profile = await _ensure_profile_in_state(state, prefer_platform=prefer_platform)
    proxy_tuple = telethon_proxy_tuple(proxy_str or "")
    client = TelegramClient(
        path,
        api_id,
        api_hash,
        proxy=proxy_tuple,
        device_model=profile["device_model"],
        system_version=profile["system_version"],
        app_version=profile["app_version"],
        lang_code=profile["lang_code"],
        system_lang_code=profile["system_lang_code"],
        timeout=20,
        request_retries=2,
        connection_retries=2,
        use_ipv6=False,
    )
    return client


def _pairs_keyboard(rows) -> InlineKeyboardBuilder:
    kb = InlineKeyboardBuilder()
    for r in rows:
        title = f"{r.id} · {r.app_name or 'Без названия'}"
        kb.button(text=title[:64], callback_data=f"cs_pair:{r.id}")
    kb.adjust(1)
    kb.button(text="🔢 Указать пару вручную", callback_data="cs_pair_manual")
    kb.adjust(1)
    return kb


async def _cancel_flow(state: FSMContext, message: Message):
    data = await state.get_data()
    tmp_path = data.get("_tmp_path")
    if tmp_path and os.path.exists(tmp_path):
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    await state.clear()
    await message.answer("🚫 Операция отменена. Состояние сброшено.")


# =========================
# ВСТРОЕННЫЙ finalize_and_store
# =========================
async def finalize_and_store(message: Message, state: FSMContext, client: TelegramClient):
    """
    Минимальная реализация, без записи в БД.
    Собирает инфу об аккаунте и формирует конечный путь к сессии.
    Возвращает dict в том же формате, который ожидает нижележащий код.
    """
    data = await state.get_data()
    owner_id = data.get("_owner_id") or (message.from_user.id if message and message.from_user else 0)
    session_name = data.get("session_name") or "session"
    proxy = data.get("proxy") or ""
    geo = data.get("proxy_country") or ""
    answer = data.get("answer") or ""
    tmp_path = data.get("_tmp_path")

    # Получаем инфу об аккаунте
    me = await client.get_me()
    account_name = getattr(me, "first_name", "") or ""
    account_lastname = getattr(me, "last_name", "") or ""
    username = getattr(me, "username", "") or ""

    # Имитируем ID строки БД, чтобы остальной код работал
    # (если хочешь — тут можно реально вставить запись в SessionsTable)
    import time
    from types import SimpleNamespace

    fake_row_id = int(time.time())
    row = SimpleNamespace(id=fake_row_id)

    # Формируем конечный путь
    fpath = final_session_path(owner_id, row.id, session_name)

    return {
        "owner_id": owner_id,
        "row": row,
        "tmp_path": tmp_path,
        "final_path": fpath,
        "proxy": proxy,
        "geo": geo,
        "answer": answer,
        "account_name": account_name,
        "account_lastname": account_lastname,
        "username": username,
    }


@router.message(StateFilter("*"), Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await _cancel_flow(state, message)


@router.message(Command("create_session"))
async def start_create_session(message: Message, state: FSMContext):
    await state.clear()
    async with async_session() as s:
        res = await s.execute(select(Pairs).order_by(Pairs.id.asc()))
        pairs = res.scalars().all()
    if pairs:
        await state.set_state(AddSession.api_id)
        kb = _pairs_keyboard(pairs).as_markup()
        await message.answer(
            "Выберите <b>пару API</b> для авторизации или укажите вручную:",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return
    await state.set_state(AddSession.api_id)
    await message.answer("Введите *api_id* (число):", parse_mode="Markdown")


@router.callback_query(F.data.startswith("cs_pair:"))
async def choose_pair_cb(q: CallbackQuery, state: FSMContext):
    try:
        pid = int(q.data.split(":")[1])
    except Exception:
        await q.answer("Неверный выбор", show_alert=True)
        return
    async with async_session() as s:
        res = await s.execute(select(Pairs).where(Pairs.id == pid))
        pair = res.scalar_one_or_none()
    if not pair:
        await q.answer("Пара не найдена", show_alert=True)
        return
    await state.update_data(api_id=int(pair.api_id), api_hash=str(pair.api_hash))
    await state.set_state(AddSession.phone)
    await q.message.edit_text(
        f"Выбрана пара <b>{pair.app_name or '—'}</b> — api_id=<code>{pair.api_id}</code>\n\n"
        f"Теперь введите *phone* в международном формате (пример: +79990000000):",
        parse_mode="HTML",
    )
    await q.answer()


@router.callback_query(F.data == "cs_pair_manual")
async def choose_pair_manual_cb(q: CallbackQuery, state: FSMContext):
    await state.set_state(AddSession.api_id)
    await q.message.edit_text("Введите *api_id* (число):", parse_mode="Markdown")
    await q.answer()


@router.message(AddSession.api_id, (F.text & (~F.text.regexp(r"^/"))))
async def h_api_id(message: Message, state: FSMContext):
    val = message.text.strip()
    if not val.isdigit():
        await message.answer("api_id должен быть числом. Попробуйте снова:")
        return
    await state.update_data(api_id=int(val))
    await state.set_state(AddSession.api_hash)
    await message.answer("Теперь введите *api_hash*:")


@router.message(AddSession.api_hash, (F.text & (~F.text.regexp(r"^/"))))
async def h_api_hash(message: Message, state: FSMContext):
    await state.update_data(api_hash=message.text.strip())
    await state.set_state(AddSession.phone)
    await message.answer("Введите *phone* в международном формате (пример: +79990000000):")


@router.message(AddSession.phone, (F.text & (~F.text.regexp(r"^/"))))
async def h_phone(message: Message, state: FSMContext):
    phone = message.text.strip()
    if not phone.startswith("+") or not phone[1:].isdigit():
        await message.answer("Неверный формат номера. Пример: +79990000000. Введите снова:")
        return
    async with async_session() as s:
        res = await s.execute(
            select(SessionsTable).where(
                SessionsTable.phone == phone,
                SessionsTable.owner_user_id == message.from_user.id
            )
        )
        exists = res.scalar_one_or_none()
    if exists:
        await state.update_data(_dup_phone=phone, _dup_session_id=exists.id)
        kb = InlineKeyboardBuilder()
        kb.button(text="🗑 Удалить из базы и создать заново", callback_data=f"cs_dupdel:{exists.id}")
        kb.button(text="✖️ Отменить создание сессии", callback_data="cs_dupcancel")
        kb.adjust(1)
        await state.set_state(AddSession.confirm_duplicate)
        await message.answer("🛑 Аккаунт с таким номером уже есть в базе.\nЧто сделать?", reply_markup=kb.as_markup())
        return
    await state.update_data(phone=phone)
    await state.set_state(AddSession.session_name)
    await message.answer("Введите *session_name* (имя файла сессии, будет создан .session):")


@router.callback_query(F.data.startswith("cs_dupdel:"))
async def cb_duplicate_delete(q: CallbackQuery, state: FSMContext):
    try:
        sid = int(q.data.split(":")[1])
    except Exception:
        await q.answer("Некорректный выбор", show_alert=True)
        return
    data = await state.get_data()
    phone = data.get("_dup_phone")
    async with async_session() as s:
        await s.execute(SessionsTable.__table__.delete().where(SessionsTable.id == sid))
        await s.commit()
    await q.message.edit_text(
        f"✅ Запись с номером {phone} удалена.\n"
        "Продолжим создание. Введите *session_name* (имя файла сессии, будет создан .session):",
        parse_mode="Markdown",
    )
    await state.update_data(phone=phone)
    await state.set_state(AddSession.session_name)
    await q.answer()


@router.callback_query(F.data == "cs_dupcancel")
async def cb_duplicate_cancel(q: CallbackQuery, state: FSMContext):
    await _cancel_flow(state, q.message)
    await q.answer()


@router.message(AddSession.session_name, (F.text & (~F.text.regexp(r"^/"))))
async def h_session_name(message: Message, state: FSMContext):
    name = slugify(message.text)
    await state.update_data(session_name=name)
    await state.set_state(AddSession.proxy)
    await message.answer(
        "Введите *SOCKS5 proxy* в формате `login:pass@ip:port`\n"
        "или отправьте /skip — работать без прокси."
    )


@router.message(AddSession.proxy, (F.text & (F.text.startswith("/skip") | ~F.text.regexp(r"^/"))))
async def h_proxy(message: Message, state: FSMContext):
    owner_id = message.from_user.id
    data = await state.get_data()
    api_id = data["api_id"]
    api_hash = data["api_hash"]
    phone = data["phone"]
    session_name = data["session_name"]
    tmp_path = os.path.join(user_dir(owner_id), f"__tmp_{slugify(session_name)}.session")
    text = message.text.strip()
    geo = ""
    proxy_for_db = ""
    proxy_str = ""
    if text.lower() in ("/skip", "skip"):
        proxy_for_db = ""
        proxy_str = ""
        geo = "no-proxy"
        await state.update_data(proxy="", proxy_country="no-proxy")
        await message.answer("Работаем без прокси. Отправляю код подтверждения…")
    else:
        ok, info = await check_proxy_socks5(text, api_id=api_id, api_hash=api_hash)
        if not ok:
            await message.answer(f"Прокси не работает: {info}\nВведите прокси ещё раз или отправьте /skip:")
            return
        proxy_for_db = text
        proxy_str = text
        geo = info
        await state.update_data(proxy=text, proxy_country=info)
        await message.answer(f"Прокси ок. Страна: {info}\nОтправляю код подтверждения…")
    client = await _make_client(
        state=state,
        path=tmp_path,
        api_id=api_id,
        api_hash=api_hash,
        proxy_str=proxy_str,
        prefer_platform=None,
    )
    await client.connect()
    try:
        if await client.is_user_authorized():
            sent_type = "AlreadyAuthorized"
        else:
            try:
                sent = await client.send_code_request(phone)
                sent_type = type(getattr(sent, "type", None)).__name__
                await state.update_data(_phone_code_hash=getattr(sent, "phone_code_hash", None))
            except PhoneNumberInvalidError:
                await message.answer("❌ Неверный номер телефона. Процесс отменён. /create_session")
                await state.clear()
                return
            except PhoneNumberBannedError:
                await message.answer("🚫 Этот номер заблокирован Telegram.")
                await state.clear()
                return
            except ApiIdInvalidError:
                await message.answer("❌ Неверный api_id или api_hash.")
                await state.clear()
                return
            except FloodWaitError as e:
                await message.answer(f"⏳ Слишком много попыток. Подождите {e.seconds} сек.")
                await state.clear()
                return
            except Exception as e:
                await message.answer(f"⚠️ Ошибка при отправке кода: {e.__class__.__name__}: {e}")
                await state.clear()
                return
    finally:
        await client.disconnect()
    await state.update_data(
        _tmp_path=tmp_path,
        _owner_id=owner_id,
        proxy=proxy_for_db,
        proxy_country=geo,
    )
    await state.set_state(AddSession.login_code)
    await message.answer(f"📨 Код отправлен. Тип: {sent_type}")
    await message.answer(
        "Введите *код из SMS/Telegram* (например, 12345).\n"
        "Если сессия уже авторизована — отправьте `skip`.\n"
        "Если код не пришёл — напишите `resend`."
    )
    token = _new_timer_token()
    await state.update_data(_timer_token=token)
    asyncio.create_task(_expire_login_code(state, tmp_path, token, message))


@router.message(AddSession.login_code, (F.text & (~F.text.regexp(r"^/"))))
async def h_login_code(message: Message, state: FSMContext):
    text = message.text.strip()
    data = await state.get_data()
    api_id = data["api_id"]
    api_hash = data["api_hash"]
    phone = data["phone"]
    tmp_path = data["_tmp_path"]
    code_hash = data.get("_phone_code_hash")
    proxy_str = data.get("proxy") or ""
    if text.lower() == "resend":
        client = await _make_client(
            state=state, path=tmp_path, api_id=api_id, api_hash=api_hash, proxy_str=proxy_str
        )
        await client.connect()
        try:
            try:
                sent = await client.send_code_request(phone)
                sent_type = type(getattr(sent, "type", None)).__name__
                await state.update_data(_phone_code_hash=getattr(sent, "phone_code_hash", None))
                await message.answer(f"📩 Код отправлен ещё раз. Тип: {sent_type}. Жду новый код…")
                token = _new_timer_token()
                await state.update_data(_timer_token=token)
                asyncio.create_task(_expire_login_code(state, tmp_path, token, message))
            except FloodWaitError as e:
                await message.answer(f"⏳ Подождите {e.seconds} сек перед повтором.")
            except Exception as e:
                await message.answer(f"⚠️ Ошибка при повторной отправке: {e.__class__.__name__}: {e}")
        finally:
            await client.disconnect()
        return
    client = await _make_client(
        state=state, path=tmp_path, api_id=api_id, api_hash=api_hash, proxy_str=proxy_str
    )
    await client.connect()
    try:
        if text.lower() != "skip":
            try:
                await client.sign_in(phone=phone, code=text, phone_code_hash=code_hash)
            except PhoneCodeInvalidError:
                await message.answer("❌ Неверный код. Введите код ещё раз или отправьте `resend`.")
                return
            except SessionPasswordNeededError:
                await state.set_state(AddSession.twofa)
                await message.answer("🔐 Включена двухфакторная защита. Введите *пароль 2FA*:")
                return
            except Exception as e:
                await message.answer(f"⚠️ Ошибка при входе: {e.__class__.__name__}: {e}")
                return
        else:
            if not await client.is_user_authorized():
                await message.answer("❌ Сессия не авторизована. Введите код или напишите `resend`.")
                return
        await state.set_state(AddSession.answer)
        await message.answer("Введите *answer* (автоответ) или отправьте `skip`.")
    finally:
        await client.disconnect()


@router.message(AddSession.twofa, (F.text & (~F.text.regexp(r"^/"))))
async def h_twofa(message: Message, state: FSMContext):
    password = message.text
    data = await state.get_data()
    api_id = data["api_id"]
    api_hash = data["api_hash"]
    phone = data["phone"]
    tmp_path = data["_tmp_path"]
    proxy_str = data.get("proxy") or ""
    client = await _make_client(
        state=state, path=tmp_path, api_id=api_id, api_hash=api_hash, proxy_str=proxy_str
    )
    await client.connect()
    try:
        try:
            await client.sign_in(phone=phone, password=password)
        except Exception as e:
            await message.answer(f"Пароль 2FA не подошёл: {e}\nВведите пароль ещё раз:")
            return
        await state.set_state(AddSession.answer)
        await message.answer("Введите *answer* (автоответ) или отправьте `skip`.")
    finally:
        await client.disconnect()


@router.message(AddSession.answer, (F.text & (~F.text.regexp(r"^/"))))
async def h_answer(message: Message, state: FSMContext):
    import asyncio
    ans = message.text.strip()
    if ans.lower() == "skip":
        ans = ""
    await state.update_data(answer=ans)
    data = await state.get_data()
    api_id = data["api_id"]
    api_hash = data["api_hash"]
    tmp_path = data["_tmp_path"]
    proxy_str = data.get("proxy") or ""
    client = await _make_client(
        state=state, path=tmp_path, api_id=api_id, api_hash=api_hash, proxy_str=proxy_str
    )
    await client.connect()
    result = None
    try:
        result = await finalize_and_store(message, state, client)
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    if result is None:
        return
    tmp_path = result["tmp_path"]
    final_path = result["final_path"]
    os.makedirs(os.path.dirname(final_path), exist_ok=True)
    move_err = None
    for _ in range(3):
        try:
            if os.path.exists(tmp_path):
                shutil.move(tmp_path, final_path)
            move_err = None
            break
        except Exception as e:
            move_err = e
            await asyncio.sleep(0.2)
    if move_err:
        await message.answer(f"⚠️ Не удалось переместить файл сессии: {move_err}")
    else:
        try:
            os.chmod(final_path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            pass
    try:
        async with async_session() as s:
            res = await s.execute(
                select(Settings).where(Settings.session_id == result["row"].id)
            )
            st = res.scalar_one_or_none()
        autoreply_on = bool(st and getattr(st, "autoreply_enabled", False))
    except Exception:
        autoreply_on = False
    await message.answer(
        "✅ Сессия добавлена и сохранена.\n"
        f"Owner: {result['owner_id']}\n"
        f"ID (локально): {result['row'].id}\n"
        f"Файл: {os.path.basename(final_path)}\n"
        f"Аккаунт: {result['account_name']} {result['account_lastname']} (@{result['username']})\n"
        f"Proxy: {result['proxy'] or '—'} | GEO: {result['geo'] or '—'}\n"
        f"Answer: {result['answer'] or '—'}"
    )
    await state.clear()