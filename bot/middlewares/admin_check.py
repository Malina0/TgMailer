# bot/middlewares/admin_check.py
from typing import Callable, Awaitable, Dict, Any, Union

from aiogram import BaseMiddleware
from aiogram.types import Message, CallbackQuery

class AdminMiddleware(BaseMiddleware):
    def __init__(self, admin_ids: list[int]):
        super().__init__()
        self.admin_ids = set(admin_ids or [])

    async def __call__(
        self,
        handler: Callable[[Any, Dict[str, Any]], Awaitable[Any]],
        event: Union[Message, CallbackQuery],
        data: Dict[str, Any]
    ) -> Any:
        user_id = None
        if isinstance(event, Message):
            user_id = event.from_user.id if event.from_user else None
        elif isinstance(event, CallbackQuery):
            user_id = event.from_user.id if event.from_user else None

        if user_id is None or user_id not in self.admin_ids:
            if isinstance(event, Message):
                await event.answer("Вы не админ")
            elif isinstance(event, CallbackQuery):
                await event.answer("Вы не админ", show_alert=True)
            return

        return await handler(event, data)
    
# # bot/middlewares/admin_check.py
# from typing import Callable, Awaitable, Dict, Any

# from aiogram import BaseMiddleware
# from aiogram.types import Message, CallbackQuery

# class AdminMiddleware(BaseMiddleware):
#     def __init__(self, admin_ids: list[int]):
#         super().__init__()
#         self.admin_ids = admin_ids

#     async def __call__(
#         self,
#         handler: Callable[[Any, Dict[str, Any]], Awaitable[Any]],
#         event: Message | CallbackQuery,
#         data: Dict[str, Any]
#     ) -> Any:
#         user_id = None
#         if isinstance(event, Message):
#             user_id = event.from_user.id
#         elif isinstance(event, CallbackQuery):
#             user_id = event.from_user.id

#         if user_id is None or user_id not in self.admin_ids:
#             if isinstance(event, Message):
#                 await event.answer("Этот бот не для пидоров, уйди отсюда")
#             elif isinstance(event, CallbackQuery):
#                 await event.answer("Этот бот не для пидоров, уйди отсюда", show_alert=True)
#             return

#         return await handler(event, data)