"""Telegram-интерфейс локального контроллера обновлений."""
import asyncio
import os

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message,
)

from .update_protocol import (
    ACTIVE, OP_ID, SOCKET, UpdateError, describe_offer, describe_operation, describe_status, request,
)

router = Router(name='updates')
PREFIX = 'ubupd:'
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def private_identity(message, user):
    if (isinstance(message, Message) and user and not user.is_bot
            and message.chat.type == ChatType.PRIVATE and message.chat.id == user.id):
        return {'owner': user.id, 'chat': message.chat.id, 'message': message.message_id}
    return None


async def call(action, **fields):
    path = os.getenv('UNBAZARBOT_UPDATE_SOCKET') or SOCKET
    return await asyncio.to_thread(request, path, action, **fields)


@router.message(Command('update'))
async def cmd_update(message: Message):
    identity = private_identity(message, message.from_user)
    if not identity:
        return
    try:
        status = await call('status', **identity)
        operation = status['operation']
        if operation and operation['phase'] in (*ACTIVE, 'recovery'):
            await message.answer(describe_status(status))
            return
    except UpdateError as exc:
        await message.answer(str(exc))
        return
    panel = await message.answer('Проверяю доступный выпуск…')
    try:
        proposal = await call('propose', **{**identity, 'message': panel.message_id})
    except UpdateError as exc:
        await panel.edit_text(str(exc))
        return
    if 'operation' in proposal:
        await panel.edit_text(describe_operation(proposal['operation']))
        return
    offer_id = proposal['offer']
    buttons = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='Обновить', callback_data=PREFIX + 'y:' + offer_id),
        InlineKeyboardButton(text='Отмена', callback_data=PREFIX + 'n:' + offer_id),
    ]])
    await panel.edit_text(describe_offer(proposal), reply_markup=buttons, link_preview_options=NO_PREVIEW)


@router.message(Command('update_status'))
async def cmd_update_status(message: Message):
    identity = private_identity(message, message.from_user)
    if not identity:
        return
    try:
        status = await call('status', **identity)
        await message.answer(describe_status(status))
    except UpdateError as exc:
        await message.answer(str(exc))


@router.callback_query(F.data.startswith(PREFIX))
async def update_confirmation(callback: CallbackQuery):
    identity = private_identity(callback.message, callback.from_user)
    if not identity:
        await callback.answer('Обновление доступно владельцу в личном чате.', show_alert=True)
        return
    choice, _, offer_id = (callback.data or '')[len(PREFIX):].partition(':')
    if choice not in ('y', 'n') or not OP_ID.fullmatch(offer_id):
        await callback.answer('Запросите новое предложение.', show_alert=True)
        return
    try:
        operation = await call('confirm' if choice == 'y' else 'cancel', id=offer_id, **identity)
    except UpdateError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    phase = operation['phase']
    if phase in ('expired', 'cancelled'):
        await callback.answer('Предложение закрыто.')
        await callback.message.edit_text(describe_operation(operation), reply_markup=None)
    else:
        # The independent worker edits this message. A delayed callback reply
        # must never replace its newer progress or final result.
        await callback.answer('Состояние заявки доступно в /update_status.')
