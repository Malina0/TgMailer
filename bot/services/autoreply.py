# bot/services/autoreply.py
from __future__ import annotations

import asyncio
import random
from typing import Dict, Tuple, Optional, List, Set

from sqlalchemy import select

from telethon import events
from telethon.tl.types import Message, PeerUser, Dialog
from telethon.errors import (
    ChatWriteForbiddenError,
    UserIsBlockedError,
    UserPrivacyRestrictedError,
    FloodWaitError,
    SlowModeWaitError,
    RPCError,
)
from telethon.tl.functions.messages import GetPeerDialogsRequest

from core.database import async_session
from core.models import SessionsTable
from bot.services.client_pool import clients_pool

# ---- интервалы опроса (fallback) ----
SCAN_MIN_SECONDS = 60      # 1 мин
SCAN_MAX_SECONDS = 300     # 5 мин

# ---- задержки ответа ----
# по событию: 1–3 минуты
EVENT_DELAY_MIN = 60
EVENT_DELAY_MAX = 180

# в резервном сканере: 1–3 минуты (одно поведение)
SCAN_DELAY_MIN = 60
SCAN_DELAY_MAX = 180

# ограничение на количество диалогов за проход
MAX_DIALOGS_PER_SCAN = 50

# (session_id, peer_id) -> last_replied_msg_id
_LAST_REPLIED: Dict[Tuple[int, int], int] = {}

# уже запланированные ответы (антидубли по (session, peer, msg))
_INFLIGHT: Set[Tuple[int, int, int]] = set()

# навешанные эвент-хендлеры по session_id
_HANDLERS_ATTACHED: Set[int] = set()

_STOP_EVENT = asyncio.Event()
_TASK: Optional[asyncio.Task] = None


# --------- утилиты ---------
def _peer_id_from_msg(msg: Message) -> Optional[int]:
    p = msg.peer_id
    if isinstance(p, PeerUser):
        return p.user_id
    return None


async def _get_read_inbox_max_id(client, entity) -> int:
    """
    read_inbox_max_id через GetPeerDialogsRequest.
    """
    try:
        input_peer = await client.get_input_entity(entity)
        res = await client(GetPeerDialogsRequest(peers=[input_peer]))
        if res.dialogs and isinstance(res.dialogs[0], Dialog):
            return int(res.dialogs[0].read_inbox_max_id or 0)
        if res.dialogs:
            dlg = res.dialogs[0]
            return int(getattr(dlg, "read_inbox_max_id", 0) or 0)
    except Exception:
        pass
    return 0


def _is_private_user_dialog(d) -> bool:
    """Только лички (не группы/каналы), не боты, не self."""
    try:
        if not getattr(d, "is_user", False):
            return False
        ent = d.entity
        if ent is None:
            return False
        if getattr(ent, "bot", False):
            return False
        if getattr(ent, "is_self", False):
            return False
        return True
    except Exception:
        return False


async def _mark_dialog_read(client, entity) -> None:
    """
    После успешной отправки: пометить диалог полностью прочитанным.
    Берём последний msg_id и ack до него.
    """
    try:
        last = await client.get_messages(entity, limit=1)
        if last and last[0]:
            await client.send_read_acknowledge(entity, max_id=last[0].id)
        else:
            # на всякий — без max_id тоже сработает как «по последнему»
            await client.send_read_acknowledge(entity)
    except Exception:
        # пометку чтения никогда не даём упасть наружу
        pass


# --------- БД ---------
async def _load_sessions_with_answer() -> List[SessionsTable]:
    """
    Берём ВСЕ сессии, где answer не пустой.
    """
    async with async_session() as s:
        res = await s.execute(
            select(SessionsTable).where(
                (SessionsTable.answer.is_not(None)) & (SessionsTable.answer != "")
            )
        )
        return res.scalars().all()


# --------- core: ответ с задержкой с защитой от дублей ---------
async def _schedule_reply(
    client,
    session_id: int,
    peer_entity,
    peer_id: int,
    msg_id: int,
    text: str,
    delay_min: int,
    delay_max: int,
):
    key = (session_id, peer_id, msg_id)

    # антидубли
    if _LAST_REPLIED.get((session_id, peer_id), 0) >= msg_id:
        return
    if key in _INFLIGHT:
        return

    _INFLIGHT.add(key)
    delay = random.randint(delay_min, delay_max)

    async def _worker():
        try:
            await asyncio.sleep(delay)

            # повторная защита
            if _LAST_REPLIED.get((session_id, peer_id), 0) >= msg_id:
                return

            # отправка ответа
            await client.send_message(peer_entity, text)
            _LAST_REPLIED[(session_id, peer_id)] = msg_id

            # ПОМЕТИТЬ ДИАЛОГ ПРОЧИТАННЫМ (после успешной отправки)
            await _mark_dialog_read(client, peer_entity)

        except ChatWriteForbiddenError:
            pass
        except (UserIsBlockedError, UserPrivacyRestrictedError):
            pass
        except SlowModeWaitError as e:
            try:
                await asyncio.sleep(e.seconds)
                await client.send_message(peer_entity, text)
                _LAST_REPLIED[(session_id, peer_id)] = msg_id
                await _mark_dialog_read(client, peer_entity)
            except Exception:
                pass
        except FloodWaitError as e:
            try:
                await asyncio.sleep(e.seconds)
                await client.send_message(peer_entity, text)
                _LAST_REPLIED[(session_id, peer_id)] = msg_id
                await _mark_dialog_read(client, peer_entity)
            except Exception:
                pass
        except RPCError:
            pass
        except Exception:
            pass
        finally:
            _INFLIGHT.discard(key)

    asyncio.create_task(_worker())


# --------- event-хендлер для новых входящих ---------
def _attach_event_handlers(client, session_id: int, answer_text: str):
    """
    Навешиваем NewMessage один раз на клиента.
    Отвечаем только если msg.id > read_inbox_max_id, с задержкой 1–3 минуты.
    """
    if session_id in _HANDLERS_ATTACHED:
        return

    @client.on(events.NewMessage(incoming=True))
    async def _on_new_message(event: events.NewMessage.Event):
        msg: Message = event.message

        # только приватные диалоги
        if not isinstance(msg.peer_id, PeerUser):
            return
        # не отвечаем ботам/self
        try:
            sender = await event.get_sender()
            if getattr(sender, "bot", False):
                return
            if getattr(sender, "is_self", False):
                return
        except Exception:
            return

        peer_id = msg.peer_id.user_id

        try:
            read_max = await _get_read_inbox_max_id(client, sender)
            if msg.id <= read_max:
                return

            await _schedule_reply(
                client=client,
                session_id=session_id,
                peer_entity=sender,
                peer_id=peer_id,
                msg_id=msg.id,
                text=answer_text,
                delay_min=EVENT_DELAY_MIN,
                delay_max=EVENT_DELAY_MAX,
            )
        except Exception:
            return

    _HANDLERS_ATTACHED.add(session_id)


# --------- fallback-сканер ---------
async def _scan_one_session(rec: SessionsTable) -> None:
    """
    Резервный обход диалогов: лички, берём ТОЛЬКО непрочитанные входящие
    (id > read_inbox_max_id), отвечаем с задержкой 1–3 минуты
    и после отправки помечаем диалог прочитанным.
    """
    owner_id = getattr(rec, "owner_user_id", None)
    if owner_id is None:
        return

    answer_text = (rec.answer or "").strip()
    if not answer_text:
        return

    try:
        client = await clients_pool.get_client(rec, owner_id)
    except Exception:
        return

    # навесим эвент-хендлер, если ещё не
    _attach_event_handlers(client, rec.id, answer_text)

    dialogs = []
    try:
        async for d in client.iter_dialogs():
            dialogs.append(d)
            if len(dialogs) >= MAX_DIALOGS_PER_SCAN:
                break
    except Exception:
        return

    for d in dialogs:
        if not _is_private_user_dialog(d):
            continue

        ent = d.entity
        try:
            read_max = await _get_read_inbox_max_id(client, ent)
        except Exception:
            read_max = 0

        # сообщения строго новее прочитанного
        try:
            msgs: List[Message] = await client.get_messages(ent, limit=10, min_id=read_max)
        except Exception:
            continue

        # найдём ближайшее входящее «обычное»
        target: Optional[Message] = None
        for m in msgs:
            if not m:
                continue
            if m.id <= read_max:
                continue
            if m.out:
                continue
            if m.service:
                continue
            if m.message is None and m.media is None:
                continue
            target = m
            break

        if not target:
            continue

        peer_id = _peer_id_from_msg(target)
        if peer_id is None:
            continue

        await _schedule_reply(
            client=client,
            session_id=rec.id,
            peer_entity=ent,
            peer_id=peer_id,
            msg_id=target.id,
            text=answer_text,
            delay_min=SCAN_DELAY_MIN,
            delay_max=SCAN_DELAY_MAX,
        )


# --------- главный цикл ---------
async def _loop():
    # стартовый джиттер
    await asyncio.sleep(random.randint(2, 7))

    while not _STOP_EVENT.is_set():
        try:
            rows = await _load_sessions_with_answer()
        except Exception:
            rows = []

        if rows:
            tasks = [asyncio.create_task(_scan_one_session(r)) for r in rows]
            for t in tasks:
                try:
                    await t
                except Exception:
                    pass

        # следующий круг
        sleep_for = random.randint(SCAN_MIN_SECONDS, SCAN_MAX_SECONDS)
        try:
            await asyncio.wait_for(_STOP_EVENT.wait(), timeout=sleep_for)
        except asyncio.TimeoutError:
            pass


def start_autoreply_service() -> asyncio.Task:
    """Запускает фоновую задачу (если ещё не запущена)."""
    global _TASK, _STOP_EVENT
    if _TASK and not _TASK.done():
        return _TASK
    _STOP_EVENT = asyncio.Event()
    _TASK = asyncio.create_task(_loop(), name="autoreply-service")
    return _TASK


async def stop_autoreply_service():
    """Останавливает фоновую задачу."""
    global _TASK
    _STOP_EVENT.set()
    if _TASK:
        try:
            await asyncio.wait_for(_TASK, timeout=5)
        except Exception:
            _TASK.cancel()
        _TASK = None