"""Synthetic Telegram delivery with a real temporary financial journal."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.methods import SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, User, Voice

from tests.tariff_fixtures import catalog, prepare_synthetic_audio
from tests.test_access import RecordingSession
from tests.test_budget import DatabaseCase
from voicebot.audio_validation import AudioError
from voicebot.config import load_config
from voicebot.formatter import FormatterConfig
from voicebot.handlers import (AppContext, cmd_stats, cmd_transcribe, cmd_trf,
                               media_auto_or_private, trf_model_choice)
from voicebot.money import MoneySettings
from voicebot.stt_routerai import ProviderCallError


TEXT = "Первая строка.\n\n<Вторая> & **третья**\nhttps://example.org/"


class VoiceReplies(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.session = RecordingSession()
        self.bot = Bot("123456:TEST_ONLY", session=self.session)
        self.addAsyncCleanup(self.session.close)
        self.db.money_settings = MoneySettings(global_daily_rub="5")
        cfg = replace(load_config("config.example.yaml"), money=self.db.money_settings,
                      budget=self.limits)
        self.ctx = AppContext(cfg, self.db, AsyncMock(), audio_preparer=prepare_synthetic_audio)
        self.ctx.prices = catalog(self.path.parent / "prices.json", [cfg.model().provider_model])
        self.result = SimpleNamespace(text=TEXT, duration_seconds=3, cost=Decimal("0.00123456789123"))
        self.ctx.transcriber.transcribe.return_value = self.result
        await self.group()
        await self.db.set_group_model(-10, cfg.default_model)
        await self.db.set_group_auto(-10, True)
        await self.db.set_extended_audio(1, True, 1)
        download = patch("voicebot.handlers.download_media_to_temp", side_effect=self.download)
        self.download_mock = download.start()
        self.addCleanup(download.stop)

    async def download(self, *args, **kwargs):
        path = self.path.parent / "synthetic.ogg"
        path.write_bytes(b"fixture")
        return path, "synthetic.ogg"

    def message(self, chat=1, key="file", *, reply=None, text=None):
        voice = Voice(file_id=key, file_unique_id=key, duration=3) if text is None else None
        return Message(message_id=15 if voice else 32, date=datetime.now(timezone.utc),
                       chat=Chat(id=chat, type="private" if chat > 0 else "supergroup", title="Test"),
                       from_user=User(id=1, is_bot=False, first_name="Test"), voice=voice,
                       text=text, reply_to_message=reply).as_(self.bot)

    async def request(self, target, name):
        if name == "voice":
            await media_auto_or_private(target, self.ctx, self.bot)
        else:
            msg = self.message(target.chat.id, reply=target, text="/" + name)
            handler = cmd_trf if name == "trf" else cmd_transcribe
            await handler(msg, CommandObject(prefix="/", command=name), self.ctx, self.bot)

    def check_one(self, target, expected=TEXT):
        self.assertEqual(len(self.session.calls), 1)
        call = self.session.calls.pop()
        self.assertEqual(call.chat_id, target.chat.id)
        self.assertEqual(call.reply_parameters.message_id, target.message_id)
        self.assertFalse(call.reply_parameters.allow_sending_without_reply)
        if len(expected) > 4096:
            self.assertIsInstance(call, SendDocument)
            self.assertIsNone(call.caption)
            self.assertTrue(call.document.filename.endswith(".txt"))
            self.assertEqual(call.document.data, expected.encode("utf-8"))
        else:
            self.assertIsInstance(call, SendMessage)
            self.assertEqual(call.text, expected)
            self.assertIsNone(call.parse_mode)
            self.assertTrue(call.link_preview_options.is_disabled)

    async def test_one_reply_per_request_for_new_and_cached_voice(self):
        for chat in (1, -10):
            for name in ("voice", "tr", "tr_raw", "trf"):
                with self.subTest(chat=chat, name=name):
                    target = self.message(chat, f"{chat}-{name}")
                    for _ in range(2):
                        await self.request(target, name)
                        self.check_one(target)
        self.assertEqual(self.ctx.transcriber.transcribe.await_count, 8)
        self.assertEqual(self.download_mock.await_count, 8)

    async def test_limit_and_document_delivery_failure_do_not_trigger_fallback_or_recharge(self):
        self.result.text = "я" * 4096
        target = self.message()
        await self.request(target, "tr")
        self.check_one(target, self.result.text)
        self.result.text += "\n🌐\nКонец"
        target = self.message(-10, "long")
        original = self.session.make_request

        async def timeout(*args, **kwargs):
            await original(*args, **kwargs)
            raise TimeoutError("PRIVATE")

        with patch.object(self.session, "make_request", side_effect=timeout), self.assertLogs() as log:
            await self.request(target, "voice")
        self.assertNotIn("PRIVATE", str(log.output))
        self.check_one(target, self.result.text)
        await self.request(target, "tr")
        self.check_one(target, self.result.text)
        self.assertEqual(self.ctx.transcriber.transcribe.await_count, 2)
        self.assertEqual((await self.db.daily_statistics()).states, {"settled": 2})

    async def test_formatter_signature_and_raw_selection(self):
        cfg = FormatterConfig(True, "p", {"p": "test/model"})
        self.ctx.config = replace(self.ctx.config, formatter=cfg)
        target = self.message()
        await self.request(target, "tr")
        self.check_one(target)
        await self.db.db.execute("UPDATE transcription_jobs SET formatted_transcript=?, formatter_signature=?",
                                 ("Оформлено.\n\nВторой абзац.", cfg.signature))
        await self.db.db.commit()
        await self.request(target, "tr")
        self.check_one(target, "Оформлено.\n\nВторой абзац.")
        await self.request(target, "tr_raw")
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def test_trf_menu_no_prices_and_selection_replies_to_original(self):
        target = self.message(-10)
        msg = self.message(-10, reply=target, text="/trf ?")
        await cmd_trf(msg, CommandObject(prefix="/", command="trf", args="?"), self.ctx, self.bot)
        menu = self.session.calls.pop()
        self.assertNotIn("₽", str(menu))
        self.assertNotIn("резерв", menu.text)
        button = menu.reply_markup.inline_keyboard[0][0]
        callback = CallbackQuery(id="choice", from_user=msg.from_user, chat_instance="chat",
                                 data=button.callback_data,
                                 message=msg.model_copy(update={"message_id": 1})).as_(self.bot)
        await trf_model_choice(callback, self.ctx, self.bot)
        self.session.calls[:] = [c for c in self.session.calls if isinstance(c, (SendMessage, SendDocument))]
        self.check_one(target)

    async def test_no_error_details_even_for_admin_in_group(self):
        target = self.message(-10)
        error = "Не удалось распознать голосовое сообщение."
        with patch.object(self.db, "reserve_financial_call", return_value="SECRET ₽ RouterAI"):
            await self.request(target, "tr")
        self.check_one(target, error)
        with patch.object(self.ctx, "audio_preparer", side_effect=AudioError("PRIVATE")):
            await self.request(target, "trf")
        self.check_one(target, error)
        self.ctx.transcriber.transcribe.side_effect = ProviderCallError("PRIVATE", sent=True)
        for _ in range(2):
            await self.request(target, "tr")
            self.check_one(target, error)
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual((await self.db.daily_statistics()).states["unknown"], 1)

    async def test_private_summary_separates_legacy_missing_and_current_costs(self):
        await self.reserve("legacy", at=datetime.now(timezone.utc))
        target = self.message(-10)
        await self.request(target, "tr")
        self.check_one(target)
        msg = self.message(text="/stats")
        await cmd_stats(msg, self.ctx)
        summary = self.session.calls.pop().text
        for expected in ("Попыток распознавания: 2", "13 с", "0,00123456789123 ₽",
                         "4,9987654321 ₽", "Стоимость неизвестна: 0", "Прежний учёт",
                         "без полной стоимости: 1", "/stats details"):
            self.assertIn(expected, summary)
        for hidden in ("Чат -10", "sha256:", TEXT):
            self.assertNotIn(hidden, summary)
        cmd = CommandObject(prefix="/", command="stats", args="details")
        await cmd_stats(msg, self.ctx, cmd)
        details = self.session.calls.pop().text
        self.assertIn("Чат -10", details)
        self.assertIn("sha256:", details)
        self.assertNotIn(TEXT, details)
        await cmd_stats(self.message(-10, text="/stats details"), self.ctx, cmd)
        self.assertNotIn("Чат -10", self.session.calls.pop().text)

    async def test_uncertain_cost_keeps_reserve_and_does_not_inflate_legacy_count(self):
        self.result.cost = None
        target = self.message()
        await self.request(target, "voice")
        self.check_one(target)
        self.ctx.prices.pause_path.touch()
        await cmd_stats(self.message(text="/stats"), self.ctx)
        text = self.session.calls.pop().text
        self.assertIn("Стоимость неизвестна: 1", text)
        self.assertIn("Подтверждённый расход: 0 ₽", text)
        self.assertIn("на паузе", text)
        self.assertNotIn("Прежний учёт", text)
        self.assertGreater((await self.db.daily_statistics()).used_atoms, 0)

    async def test_saved_text_survives_reconciliation_failure(self):
        target = self.message(-10)
        with patch.object(self.db, "finalize_financial_response", side_effect=RuntimeError("PRIVATE")):
            await self.request(target, "tr")
        self.check_one(target)
        await self.request(target, "tr")
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual((await self.db.daily_statistics()).states, {"unknown": 1})

    async def test_overrun_alert_is_private_and_never_forwards_transcript(self):
        await self.db.register_admin_private_chat(1, 1, None, "Test")
        self.result.cost = Decimal("8")
        target = self.message(-10)
        await self.request(target, "voice")
        alert = self.session.calls.pop(0)
        self.assertEqual(alert.chat_id, 1)
        self.assertIn("приостановлена", alert.text)
        self.assertNotIn(TEXT, alert.text)
        self.check_one(target)
        await cmd_stats(self.message(text="/stats"), self.ctx)
        stats = self.session.calls.pop().text
        self.assertIn("Перерасходы: 1", stats)
        self.assertIn("Остаток с учётом резервов: 0 ₽", stats)
        self.assertIn("Приостановлены модели", stats)

    async def test_snapshot_stays_consistent_during_a_new_call(self):
        original = self.db.usage_today

        async def submit_after_read(*args, **kwargs):
            rows = await original(*args, **kwargs)
            target = self.message()
            await self.request(target, "voice")
            self.check_one(target)
            return rows

        with patch.object(self.db, "usage_today", side_effect=submit_after_read):
            before = await self.db.daily_statistics()
        self.assertEqual((before.rows, before.states, before.used_atoms), ([], {}, 0))
        after = await self.db.daily_statistics()
        self.assertEqual((after.rows[0]["calls"], after.states), (1, {"settled": 1}))
        self.assertGreater(after.used_atoms, 0)
