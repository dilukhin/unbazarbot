from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User
import pytest

from scripts.update_controller import Controller
from tests.test_access import RecordingSession
from tests.test_update_controller import NEW, Rig
from voicebot.update_ui import cmd_update, cmd_update_status, update_confirmation


def telegram_message(user_id=10, chat_id=10, chat_type='private', message_id=123):
    return Message(message_id=message_id, date=datetime.now(timezone.utc),
                   chat=Chat(id=chat_id, type=chat_type),
                   from_user=User(id=user_id, is_bot=False, first_name='Test'))


@pytest.fixture
def anyio_backend():
    return 'asyncio'


async def local_call(rig, action, **fields):
    if action == 'propose':
        with patch('scripts.update_bot.run', return_value='VERSION = "2.0.0"'):
            return rig.call(action, **fields)
    return rig.call(action, **fields)


@pytest.mark.anyio
async def test_owner_proposal_and_callback_reject_group_other_owner_and_wrong_message(tmp_path):
    rig = Rig(tmp_path)
    panel = telegram_message()
    edit = AsyncMock()
    replies = AsyncMock(return_value=panel)
    async with Bot('123456:TEST_ONLY', session=RecordingSession()) as bot:
        message = telegram_message(message_id=25).as_(bot)
        async def dispatch(*args, **kwargs):
            return await local_call(rig, *args, **kwargs)

        with patch.object(Message, 'answer', replies), patch.object(Message, 'edit_text', edit), \
             patch('voicebot.update_ui.call', side_effect=dispatch):
            await cmd_update(message)
            text = edit.call_args.args[0]
            assert NEW in text and 'нет подтверждённых сведений' in text
            buttons = edit.call_args.kwargs['reply_markup'].inline_keyboard[0]
            assert [b.text for b in buttons] == ['Обновить', 'Отмена']

            def callback(source, actor=10, data=buttons[0].callback_data):
                return CallbackQuery(id='callback', from_user=User(id=actor, is_bot=False, first_name='Test'),
                                     chat_instance='synthetic', message=source, data=data).as_(bot)

            with patch.object(CallbackQuery, 'answer', AsyncMock()) as answer:
                await update_confirmation(callback(telegram_message(chat_id=-3, chat_type='group')))
                assert answer.call_args.kwargs['show_alert']
                await update_confirmation(callback(panel, actor=11))
                assert answer.call_args.kwargs['show_alert']
                await update_confirmation(callback(telegram_message(message_id=124)))
                assert answer.call_args.kwargs['show_alert']
                assert not rig.call('history')
                await update_confirmation(callback(panel))
                await update_confirmation(callback(panel))
                assert answer.call_args.args[0].endswith('/update_status.')
            assert len(rig.call('history')) == 1
            operation = rig.call('history')[0]
            assert operation['revision'] == NEW
            await cmd_update_status(message)
            assert operation['id'] in replies.call_args.args[0]


@pytest.mark.anyio
async def test_owner_reads_durable_result_after_notification_failure(tmp_path):
    rig = Rig(tmp_path)
    offer = rig.offer((10, 10, 123))
    operation = rig.call('confirm', id=offer['offer'], owner=10, chat=10, message=123)
    operation = rig.controller.journal.update(operation['id'], phase='succeeded')
    def send(*args):
        raise OSError('test transport offline')
    rig.controller.notify = send
    rig.controller.deliver(operation)
    assert rig.call('history')[0]['phase'] == 'succeeded'

    restarted = Controller(rig.settings, rig.state, rig.runtime)
    restarted.snapshot = rig.snapshot

    async def dispatch(action, **fields):
        return restarted.dispatch({'protocol': 1, 'action': action, **fields})

    replies = AsyncMock()
    with patch.object(Message, 'answer', replies), patch('voicebot.update_ui.call', side_effect=dispatch):
        await cmd_update_status(telegram_message())
        assert 'Выпуск запущен' in replies.call_args.args[0]
        await cmd_update_status(telegram_message(user_id=11, chat_id=11))
        assert 'Доступ только владельцу' in replies.call_args.args[0]
        await cmd_update_status(telegram_message(chat_id=-3, chat_type='group'))
        assert replies.await_count == 2


def test_worker_edits_only_bound_owner_and_does_not_expose_local_paths(tmp_path):
    rig = Rig(tmp_path)
    offer = rig.offer((10, 10, 123))
    operation = rig.call('confirm', id=offer['offer'], owner=10, chat=10, message=123)
    for phase in ('preparing', 'switching', 'recovery'):
        operation = rig.controller.journal.update(operation['id'], phase=phase, backup='/private/backup')
        rig.controller.deliver(operation)
    assert all((chat, message) == (10, 123) for chat, message, _text in rig.notifications)
    assert [text.splitlines()[0] for _chat, _message, text in rig.notifications] == [
        'Проверяю выпуск, бот продолжает работать',
        'Переключаю',
        'Требуется ручное восстановление по инструкции. Рабочая база сохранена.',
    ]
    assert all('/private/' not in text for _, _, text in rig.notifications)
