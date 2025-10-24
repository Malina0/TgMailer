# bot/handlers/create_session_json.py
from __future__ import annotations

import os
import json
import asyncio
import stat
import shutil
from typing import Optional, Dict, Any

from aiogram import Router, F
from aiogram.types import Message, Document
from aiogram.filters import Command
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext

from telethon.errors import SessionPasswordNeededError

from bot.handlers.create_session import (
    slugify, user_dir, _ensure_profile_in_state, _make_client,
    check_proxy_socks5, finalize_and_store, telethon_proxy_tuple
)

router = Router()


class AddSessionFromJSON(StatesGroup):
    wait_files = State()
    need_api_id = State()
    need_api_hash = State()
    need_phone = State()
    need_proxy = State()
    need_twofa = State()
    answer = State()


RECOGNIZED_PROFILE_KEYS = {
    "device": "device_model",
    "sdk": "system_version",
    "app_version": "app_version",
    "lang_code": "lang_code",
    "system_lang_code": "system_lang_code",
}


def _normalize_json_keys(j: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(j or {})
    if "api_id" not in out and "app_id" in out:
        out["api_id"] = out.get("app_id")
    if "api_hash" not in out and "app_hash" in out:
        out["api_hash"] = out.get("app_hash")
    if "phone" in out and out["phone"]:
        out["phone"] = str(out["phone"]).strip()
    return out


async def _save_document_to(owner_id: int, msg: Message, subname: str) -> str:
    doc: Document = msg.document
    base = f"__upload_{subname}_{doc.file_unique_id}"
    ext = ""
    if doc.file_name and "." in doc.file_name:
        ext = "." + doc.file_name.split(".")[-1].lower()
    filename = base + ext
    dest = os.path.join(user_dir(owner_id), filename)
    await msg.bot.download(file=doc, destination=dest)
    try:
        os.chmod(dest, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        pass
    return dest


def _collect_profile_overrides(j: Dict[str, Any]) -> Dict[str, str]:
    prof = {}
    for k_src, k_dst in RECOGNIZED_PROFILE_KEYS.items():
        v = j.get(k_src)
        if v:
            prof[k_dst] = str(v)
    if "lang_code" not in prof and j.get("lang_code"):
        prof["lang_code"] = str(j["lang_code"])
    if "system_lang_code" not in prof and j.get("system_lang_code"):
        prof["system_lang_code"] = str(j["system_lang_code"])
    return prof


def _is_desktop_profile(profile: Dict[str, Any]) -> bool:
    dm = (profile.get("device_model") or "").lower()
    sv = (profile.get("system_version") or "").lower()
    av = (profile.get("app_version") or "").lower()
    keys = ("windows", "mac", "linux", "desktop", "tdesktop")
    return any(k in dm or k in sv or k in av for k in keys)


async def _make_client_json(
    *,
    state: FSMContext,
    path: str,
    api_id: int,
    api_hash: str,
    proxy_str: Optional[str],
    prefer_platform: Optional[str] = None,
):
    profile = await _ensure_profile_in_state(state, prefer_platform=prefer_platform)
    if _is_desktop_profile(profile):
        try:
            from opentele.tl import TelegramClient as OTClient
            proxy_tuple = telethon_proxy_tuple(proxy_str or "")
            return OTClient(
                path,
                api_id,
                api_hash,
                proxy=proxy_tuple,
                device_model=profile["device_model"],
                system_version=profile["system_version"],
                app_version=profile["app_version"],
                lang_code=profile["lang_code"],
                system_lang_code=profile["system_lang_code"],
                lang_pack="tdesktop",
                timeout=20,
                request_retries=2,
                connection_retries=2,
                use_ipv6=False,
            )
        except Exception:
            pass
    return await _make_client(
        state=state,
        path=path,
        api_id=api_id,
        api_hash=api_hash,
        proxy_str=proxy_str,
        prefer_platform=prefer_platform,
    )


async def _ensure_required_and_proxy(message: Message, state: FSMContext) -> Optional[str]:
    data = await state.get_data()
    api_id = data.get("api_id")
    api_hash = data.get("api_hash")
    if not api_id or not str(api_id).isdigit():
        await state.set_state(AddSessionFromJSON.need_api_id)
        await message.answer("Введите *api_id* (число):", parse_mode="Markdown")
        return "wait"
    if not api_hash or not str(api_hash).strip():
        await state.set_state(AddSessionFromJSON.need_api_hash)
        await message.answer("Введите *api_hash*:", parse_mode="Markdown")
        return "wait"
    proxy_str = (data.get("proxy") or "").strip()
    if not proxy_str:
        await state.set_state(AddSessionFromJSON.need_proxy)
        await message.answer("Введите *SOCKS5 proxy* в формате `login:pass@ip:port` или отправьте /skip для работы без прокси.", parse_mode="Markdown")
        return "wait"
    ok, info = await check_proxy_socks5(proxy_str)
    if not ok:
        await state.set_state(AddSessionFromJSON.need_proxy)
        await message.answer(f"Прокси не работает: {info}\nВведите прокси ещё раз или /skip.", parse_mode="Markdown")
        return "wait"
    await state.update_data(proxy_country=info)
    return None


@router.message(Command("create_session_json"))
async def csj_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AddSessionFromJSON.wait_files)
    await message.answer("Пришлите два файла:\n1) JSON (api_id/api_hash/[phone]/[proxy])\n2) .session (Telethon)\nФайлы можно отправлять в любом порядке.")


@router.message(AddSessionFromJSON.wait_files, F.document)
async def csj_collect_files(message: Message, state: FSMContext):
    owner_id = message.from_user.id
    doc: Document = message.document
    fname = (doc.file_name or "").lower()

    if fname.endswith(".json"):
        path = await _save_document_to(owner_id, message, "json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                j = json.load(f)
        except Exception as e:
            await message.answer(f"Не удалось прочитать JSON: {e}\nПришлите корректный файл ещё раз.")
            return
        j = _normalize_json_keys(j)
        updates: Dict[str, Any] = {}
        if j.get("api_id"):
            try:
                updates["api_id"] = int(j["api_id"])
            except Exception:
                pass
        if j.get("api_hash"):
            updates["api_hash"] = str(j["api_hash"]).strip()
        if "phone" in j:
            updates["phone"] = str(j.get("phone") or "").strip() or None
        if j.get("proxy"):
            updates["proxy"] = str(j["proxy"]).strip()
        prof_over = _collect_profile_overrides(j)
        if prof_over:
            data = await state.get_data()
            base_prof = (data.get("_profile") or {})
            base_prof.update(prof_over)
            updates["_profile"] = base_prof
        session_name = j.get("session_name") or j.get("username") or j.get("phone") or "session"
        updates["session_name"] = slugify(session_name)
        await state.update_data(json_path=path, **updates)
        await message.answer("JSON принят ✅")
    elif fname.endswith(".session"):
        path = await _save_document_to(owner_id, message, "session")
        await state.update_data(session_upload_path=path)
        await message.answer(".session принят ✅")
    else:
        await message.answer("Ожидаю JSON и .session. Пришлите один из этих файлов.")
        return

    data = await state.get_data()
    if data.get("json_path") and data.get("session_upload_path"):
        await _csj_flow_after_inputs(message, state)


async def _csj_flow_after_inputs(message: Message, state: FSMContext):
    wait = await _ensure_required_and_proxy(message, state)
    if wait:
        return
    data = await state.get_data()
    api_id = int(data["api_id"])
    api_hash = str(data["api_hash"])
    proxy_str = str(data.get("proxy") or "")
    tmp_path = data["session_upload_path"]
    if not data.get("proxy_country"):
        await state.update_data(proxy_country="no-proxy")
    await _ensure_profile_in_state(state, prefer_platform=None)
    client = await _make_client_json(
        state=state,
        path=tmp_path,
        api_id=api_id,
        api_hash=api_hash,
        proxy_str=proxy_str,
        prefer_platform=None,
    )
    await client.connect()
    try:
        if not await client.is_user_authorized():
            if not data.get("phone"):
                await state.set_state(AddSessionFromJSON.need_phone)
                await message.answer("Введите *phone* в международном формате (пример: +79990000000) или пришлите `skip`.", parse_mode="Markdown")
                return
            await message.answer("Сессия требует подтверждения. Пришлите пароль 2FA или код (например, 12345).")
            await state.set_state(AddSessionFromJSON.need_twofa)
            return
        await state.set_state(AddSessionFromJSON.answer)
        await message.answer("Введите *answer* (автоответ) или отправьте `skip`.", parse_mode="Markdown")
    finally:
        await client.disconnect()


@router.message(AddSessionFromJSON.need_api_id, F.text)
async def csj_need_api_id(message: Message, state: FSMContext):
    t = message.text.strip()
    if not t.isdigit():
        await message.answer("api_id должен быть числом. Попробуйте снова:")
        return
    await state.update_data(api_id=int(t))
    await _csj_flow_after_inputs(message, state)


@router.message(AddSessionFromJSON.need_api_hash, F.text)
async def csj_need_api_hash(message: Message, state: FSMContext):
    await state.update_data(api_hash=message.text.strip())
    await _csj_flow_after_inputs(message, state)


@router.message(AddSessionFromJSON.need_proxy, F.text)
async def csj_need_proxy(message: Message, state: FSMContext):
    text = message.text.strip()
    if text.lower() in ("/skip", "skip"):
        await state.update_data(proxy="", proxy_country="no-proxy")
        await _csj_flow_after_inputs(message, state)
        return
    ok, info = await check_proxy_socks5(text)
    if not ok:
        await message.answer(f"Прокси не работает: {info}\nВведите ещё раз или /skip:")
        return
    await state.update_data(proxy=text, proxy_country=info)
    await _csj_flow_after_inputs(message, state)


@router.message(AddSessionFromJSON.need_phone, F.text)
async def csj_need_phone(message: Message, state: FSMContext):
    text = message.text.strip()
    if text.lower() in ("skip", "/skip"):
        await state.update_data(phone=None)
        await _csj_flow_after_inputs(message, state)
        return
    if not text.startswith("+") or not text[1:].isdigit():
        await message.answer("Неверный формат номера. Пример: +79990000000. Введите снова или пришлите `skip`:")
        return
    await state.update_data(phone=text)
    await _csj_flow_after_inputs(message, state)


@router.message(AddSessionFromJSON.need_twofa, F.text)
async def csj_need_twofa_or_code(message: Message, state: FSMContext):
    data = await state.get_data()
    api_id = int(data["api_id"])
    api_hash = str(data["api_hash"])
    proxy_str = str(data.get("proxy") or "")
    tmp_path = data["session_upload_path"]
    code_or_pass = message.text.strip()
    phone = data.get("phone")
    if not phone:
        await message.answer("Нужен номер для подтверждения. Пришлите номер или `skip` для отмены подтверждения.")
        return
    client = await _make_client_json(
        state=state,
        path=tmp_path,
        api_id=api_id,
        api_hash=api_hash,
        proxy_str=proxy_str,
    )
    await client.connect()
    try:
        try:
            await client.sign_in(phone=phone, password=code_or_pass)
        except SessionPasswordNeededError:
            await message.answer("Требуется пароль 2FA. Введите пароль:")
            return
        except Exception:
            try:
                await client.sign_in(phone=phone, code=code_or_pass)
            except Exception as e:
                await message.answer(f"Не удалось подтвердить сессию: {e}\nПопробуйте ещё раз:")
                return
        await state.set_state(AddSessionFromJSON.answer)
        await message.answer("Сессия подтверждена. Введите *answer* (автоответ) или отправьте `skip`.", parse_mode="Markdown")
    finally:
        await client.disconnect()


@router.message(AddSessionFromJSON.answer, F.text)
async def csj_finish(message: Message, state: FSMContext):
    ans = message.text.strip()
    if ans.lower() == "skip":
        ans = ""
    await state.update_data(answer=ans)
    data = await state.get_data()
    owner_id = message.from_user.id
    tmp_path = data["session_upload_path"]
    if "phone" not in data:
        await state.update_data(phone=None)
    await state.update_data(_owner_id=owner_id, _tmp_path=tmp_path)
    client = await _make_client_json(
        state=state,
        path=tmp_path,
        api_id=int(data["api_id"]),
        api_hash=str(data["api_hash"]),
        proxy_str=str(data.get("proxy") or ""),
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
    await message.answer(
        "✅ Сессия (из JSON + .session) добавлена и сохранена в БД.\n"
        f"Owner: {result['owner_id']}\n"
        f"ID в таблице: {result['row'].id}\n"
        f"Файл: {os.path.basename(final_path)}\n"
        f"Аккаунт: {result['account_name']} {result['account_lastname']} (@{result['username']})\n"
        f"Proxy: {result['proxy'] or '—'} | GEO: {result['geo'] or '—'}\n"
        f"Answer: {result['answer'] or '—'}"
    )
    await state.clear()