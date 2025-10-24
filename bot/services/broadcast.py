# bot/services/broadcast.py
from __future__ import annotations

import os
import asyncio
import random
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional, Tuple, List
from zoneinfo import ZoneInfo

from sqlalchemy import select
from telethon import TelegramClient
from telethon.tl.types import Chat, Channel, Message
from telethon.errors import (
    FloodWaitError,
    ChatWriteForbiddenError,
    PeerFloodError,
    UserIsBlockedError,
    UserPrivacyRestrictedError,
    SlowModeWaitError,
)

from core.database import async_session
from core.models import SessionsTable, Settings
from bot.services.client_pool import clients_pool, slugify

SESSIONS_ROOT = os.getenv("SESSIONS_DIR", "sessions")


def session_file(owner_id: int, rec: SessionsTable) -> str:
    base = os.path.join(SESSIONS_ROOT, str(owner_id))
    Path(base).mkdir(parents=True, exist_ok=True)
    return os.path.join(base, f"{rec.id}_{slugify(rec.session_name)}.session")


def is_group_dialog(entity) -> bool:
    return isinstance(entity, Chat) or (isinstance(entity, Channel) and bool(getattr(entity, "megagroup", False)))


async def load_session(session_id: int) -> Optional[SessionsTable]:
    async with async_session() as s:
        res = await s.execute(select(SessionsTable).where(SessionsTable.id == session_id))
        return res.scalar_one_or_none()


async def _increment_counters(session_id: int, add_messages: int, add_cycles: int) -> None:
    async with async_session() as s:
        res = await s.execute(
            select(Settings).where(Settings.session_id == session_id).order_by(Settings.id.desc()).limit(1)
        )
        row = res.scalar_one_or_none()
        if row is None:
            row = Settings(session_id=session_id)
            s.add(row)
            await s.flush()
        row.messages_total = int(getattr(row, "messages_total", 0)) + int(add_messages or 0)
        row.cycles_total = int(getattr(row, "cycles_total", 0)) + int(add_cycles or 0)
        await s.commit()


async def load_or_create_settings(session_id: int) -> dict:
    async with async_session() as s:
        res = await s.execute(
            select(Settings).where(Settings.session_id == session_id).order_by(Settings.id.desc()).limit(1)
        )
        row = res.scalar_one_or_none()
        if row is None:
            row = Settings(session_id=session_id)
            s.add(row)
            await s.commit()
            await s.refresh(row)
        return dict(
            change_letters=row.change_letters,
            delay=row.delay,
            delay_spread=row.delay_spread,
            delay_in_chat=row.delay_in_chat,
            maximum_in_chat=row.maximum_in_chat,
            delay_cycle=row.delay_cycle,
            cycle_enabled=bool(row.cycle_enabled),
        )


async def open_client(rec: SessionsTable, owner_id: int) -> TelegramClient:
    return await clients_pool.get_client(rec, owner_id)


async def get_last_saved_message_payload(client: TelegramClient) -> Tuple[str, dict]:
    msgs: List[Message] = await client.get_messages("me", limit=1)
    if not msgs:
        raise RuntimeError("В «Избранном» нет сообщений.")
    msg = msgs[0]
    if msg.media is None:
        text = msg.message or ""
        entities = msg.entities or None
        if not text:
            raise RuntimeError("Последнее сообщение в «Избранном» пустое.")
        return "text", {"text": text, "entities": entities}
    bio = await client.download_media(msg, file=BytesIO())
    if not isinstance(bio, BytesIO):
        _bio = BytesIO()
        if isinstance(bio, (bytes, bytearray)):
            _bio.write(bio)
            _bio.seek(0)
            bio = _bio
        else:
            raise RuntimeError("Не удалось скачать медиа из «Избранного».")
    file_name = "media.bin"
    caption = msg.message or ""
    caption_entities = msg.entities or None
    return "media", {
        "bytes_io": bio,
        "file_name": file_name,
        "caption": caption,
        "caption_entities": caption_entities,
    }


async def run_broadcast(
    rec: SessionsTable,
    owner_id: int,
    progress_cb: Callable[[str], "asyncio.Future | None"],
    cancel_event: asyncio.Event,
) -> None:
    async def do_one_broadcast() -> Tuple[int, int, int, int]:
        moscow_tz = ZoneInfo("Europe/Moscow")
        current_time = datetime.now(moscow_tz).strftime("%H:%M:%S")
        await progress_cb(
            f"▶️ Запуск рассылки для сессии {rec.session_name} (id={rec.id}) Время начала: {current_time}"
        )

        st = await load_or_create_settings(rec.id)
        await progress_cb(f" Настройки {st}")
        delay = max(0, int(st["delay"]))
        delay_spread = max(0, int(st["delay_spread"]))
        delay_in_chat = max(0, int(st["delay_in_chat"]))
        maximum_in_chat = max(1, int(st["maximum_in_chat"]))
        await progress_cb(f"⚙️ Настройки: min={delay}s, max={delay_spread}s, max_in_chat={maximum_in_chat}")

        def rand_delay() -> float:
            low = max(0, delay)
            high = delay + delay_spread
            return random.uniform(low, high)

        sf = session_file(owner_id, rec)
        await progress_cb(f"📂 Файл сессии: {sf}")
        await progress_cb(f"🌐 Прокси: {'да' if rec.proxy else 'нет'}")

        try:
            client = await open_client(rec, owner_id)
            me = await client.get_me()
            if not me:
                raise RuntimeError("get_me() вернул None — сессия не авторизована.")
            fn = (getattr(me, "first_name", "") or "")
            ln = (getattr(me, "last_name", "") or "")
            un = (getattr(me, "username", None) or getattr(me, "id", ""))
            await progress_cb(f"👤 Авторизован как {fn} {ln} (@{un})")
        except Exception as e:
            await progress_cb(f"❌ Не удалось открыть сессию: {e}")
            return (0, 0, 0, 0)

        try:
            payload_type, payload = await get_last_saved_message_payload(client)
            if payload_type == "text":
                await progress_cb(f"📝 Последнее сообщение в «Избранном»: {len(payload['text'])} символов")
            else:
                await progress_cb(
                    "🖼 Последнее сообщение в «Избранном»: медиа + подпись "
                    f"({len(payload.get('caption') or '')} символов)"
                )
        except Exception as e:
            await progress_cb(f"❗️ Не удалось получить сообщение из «Избранного»: {e}")
            return (0, 0, 0, 0)

        try:
            await progress_cb("📥 Загружаем список диалогов…")
            dialogs = [d async for d in client.iter_dialogs()]
            targets = [d for d in dialogs if is_group_dialog(d.entity)]
            await progress_cb(f"📊 Диалогов: {len(dialogs)}, пригодно для рассылки: {len(targets)}")
        except Exception as e:
            await progress_cb(f"❌ Не удалось получить список диалогов: {e}")
            return (0, 0, 0, 0)

        if not targets:
            await progress_cb("ℹ️ Нет подходящих чатов для рассылки.")
            return (0, 0, 0, 0)

        sent_total = 0
        skipped_forbidden = 0
        skipped_privacy = 0
        slow_mode = 0

        media_bio: Optional[BytesIO] = None
        if payload_type == "media":
            media_bio = payload["bytes_io"]

        for idx, d in enumerate(targets, 1):
            if cancel_event.is_set():
                await progress_cb("⛔️ Остановка по запросу пользователя")
                break

            sent_here = 0
            title = getattr(d.entity, "title", getattr(d.entity, "username", "DM"))
            await progress_cb(f"➡️ [{idx}/{len(targets)}] Отправляем в: {title}")

            try:
                if payload_type == "text":
                    await client.send_message(
                        d.entity,
                        payload["text"],
                        formatting_entities=payload.get("entities"),
                    )
                else:
                    assert media_bio is not None
                    media_bio.seek(0)
                    await client.send_file(
                        d.entity,
                        file=media_bio,
                        caption=payload.get("caption") or "",
                        caption_entities=payload.get("caption_entities"),
                        force_document=False,
                    )

                sent_total += 1
                sent_here += 1
                await progress_cb(f"✅ Успешно. Всего отправлено: {sent_total}")

            except ChatWriteForbiddenError:
                skipped_forbidden += 1
                await progress_cb(f"🚫 Нет права писать в {title}")
                continue
            except UserIsBlockedError:
                skipped_privacy += 1
                await progress_cb(f"🚫 Пользователь заблокировал: {title}")
                continue
            except UserPrivacyRestrictedError:
                skipped_privacy += 1
                await progress_cb(f"🚫 Приватность не позволяет писать {title}")
                continue
            except SlowModeWaitError as e:
                await progress_cb(f"🐢 SlowMode {e.seconds}s в {title}")
                slow_mode += 1
                continue
            except PeerFloodError:
                await progress_cb("⛔️ PeerFloodError — Telegram ограничил массовую рассылку. Останавливаемся.")
                break
            except FloodWaitError as e:
                await progress_cb(f"⏳ FloodWait {e.seconds}s — ждём…")
                slept = 0
                step = 1
                while slept < e.seconds and not cancel_event.is_set():
                    await asyncio.sleep(step)
                    slept += step
                continue
            except Exception as e:
                await progress_cb(f"⚠️ Ошибка при отправке в {title}: {e}")
                continue

            if sent_here >= maximum_in_chat:
                sleep_s = rand_delay()
                await progress_cb(f"⏸ Пауза {sleep_s:.1f}s (ограничение {maximum_in_chat} сообщений в чат)")
                slept = 0.0
                step = 0.5
                while slept < sleep_s and not cancel_event.is_set():
                    await asyncio.sleep(step)
                    slept += step

        current_time = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%H:%M:%S")
        await progress_cb(
            f"🏁 Готово. Отправлено: {sent_total} • "
            f"Нет прав: {skipped_forbidden} • "
            f"Приватность: {skipped_privacy} • "
            f"Слоумод: {slow_mode} • "
            f"Время завершения: {current_time}"
        )
        return (sent_total, skipped_forbidden, skipped_privacy, slow_mode)

    cycle_index = 1
    while not cancel_event.is_set():
        st = await load_or_create_settings(rec.id)
        delay_cycle = max(0, int(st.get("delay_cycle", 800)))
        cycle_enabled = bool(st.get("cycle_enabled", False))

        await progress_cb(f"♻️ Цикл #{cycle_index} — старт")
        sent_total, skipped_forbidden, skipped_privacy, slow_mode = await do_one_broadcast()

        try:
            await _increment_counters(rec.id, add_messages=sent_total, add_cycles=1)
        except Exception:
            pass

        await progress_cb(
            f"✅ Цикл #{cycle_index} завершён: отправлено {sent_total}, "
            f"нет прав {skipped_forbidden}, приватность {skipped_privacy}, слоумод {slow_mode}"
        )

        if cancel_event.is_set():
            break

        if not cycle_enabled:
            await progress_cb("🔁 Циклическая рассылка выключена — останавливаемся.")
            break

        if delay_cycle > 0:
            await progress_cb(f"⏳ Ждём {delay_cycle} c до следующего цикла…")
            slept = 0
            step = 1
            while slept < delay_cycle and not cancel_event.is_set():
                await asyncio.sleep(step)
                slept += step

        cycle_index += 1

    await progress_cb("🏁 Цикличная рассылка завершена.")