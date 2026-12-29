"""Synthetic Telegram delivery with a real temporary financial journal."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.methods import SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User, Voice

from tests.tariff_fixtures import catalog, prepare_synthetic_audio
from tests.test_access import RecordingSession
from tests.test_budget import DatabaseCase
from voicebot.audio_validation import AudioError
from voicebot.config import load_config
from voicebot.formatter import FormatterConfig
from voicebot.handlers import (AppContext, cmd_stats, cmd_transcribe, cmd_trf,
                               media_auto_or_private, trf_model_choice)
from voicebot.money import MoneySettings, to_atoms
from voicebot.money_middleware import ExplicitMoneyInteraction
from voicebot.provider_costs import GenerationCost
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

    async def test_reported_overrun_blocks_while_metadata_is_pending(self):
        await self.db.register_admin_private_chat(1, 1, None, "Test")
        self.result.cost = Decimal("8")
        self.result.generation_id = "gen_test"
        started, release = asyncio.Event(), asyncio.Event()

        async def metadata(*args):
            started.set()
            await asyncio.wait_for(release.wait(), 5)
            return GenerationCost("verified", Decimal("9"))

        self.ctx.transcriber.generation_cost.side_effect = metadata
        first = self.message(-10)
        task = asyncio.create_task(self.request(first, "voice"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await self.request(self.message(-10, "new").model_copy(update={"message_id": 16}), "voice")
            self.ctx.transcriber.transcribe.assert_awaited_once()
            snapshot = await self.db.daily_statistics()
            self.assertEqual(snapshot.used_atoms, 8 * 10**11)
            self.assertEqual(snapshot.states, {"overrun": 1})
            self.assertEqual(snapshot.frozen, [self.ctx.config.model().provider_model])
            self.assertEqual([m.chat_id for m in self.session.calls], [1])
            self.assertNotIn(TEXT, self.session.calls[0].text)
            self.assertIsNotNone(await self.db.cached_transcript("file", self.ctx.config.default_model))
            await cmd_stats(self.message(text="/stats"), self.ctx)
            self.assertIn("Остаток с учётом резервов: 0 ₽", self.session.calls.pop().text)
        finally:
            release.set()
            await task
        self.assertEqual([m.chat_id for m in self.session.calls], [1, -10])
        self.assertEqual((await self.db.daily_statistics()).used_atoms, 9 * 10**11)

    async def test_reported_overrun_survives_failed_metadata_and_restart(self):
        await self.db.register_admin_private_chat(1, 1, None, "Test")
        self.result.cost = Decimal("8")
        self.result.generation_id = "gen_test"
        self.ctx.transcriber.generation_cost.side_effect = RuntimeError("PRIVATE")
        target = self.message(-10)
        await self.request(target, "tr")
        self.assertEqual([m.chat_id for m in self.session.calls], [1, -10])
        self.assertNotIn(TEXT, self.session.calls.pop(0).text)
        self.check_one(target)
        await self.db.close()
        await self.db.open()
        await self.db.recover_financial_calls()
        await self.request(target, "tr")
        self.check_one(target)
        await self.request(self.message(-10, "second"), "voice")
        self.ctx.transcriber.transcribe.assert_awaited_once()
        stats = await self.db.daily_statistics()
        self.assertEqual((stats.states, stats.used_atoms), ({"overrun": 1}, 8 * 10**11))
        await cmd_stats(self.message(text="/stats"), self.ctx)
        self.assertIn("Остаток с учётом резервов: 0 ₽", self.session.calls.pop().text)

    async def test_alias_rename_after_delivery_timeout_never_selects_default(self):
        cfg = self.ctx.config
        self.ctx.prices = catalog(self.path.parent / "prices.json",
                                  [m.provider_model for m in cfg.models.values()])
        target = self.message()
        msg = self.message(text="/tr whisper_large", reply=target)
        command = CommandObject(prefix="/", command="tr", args="whisper_large")
        with patch.object(self.session, "make_request", side_effect=TimeoutError()):
            await cmd_transcribe(msg, command, self.ctx, self.bot)
        models = dict(cfg.models)
        models["large"] = replace(models.pop("whisper_large"), alias="large")
        self.ctx.config = replace(cfg, models=models)
        for name in ("tr", "tr_raw"):
            for alias in ("whisper_large", "typo"):
                await cmd_transcribe(msg, CommandObject(prefix="/", command=name, args=alias),
                                     self.ctx, self.bot)
                self.assertIn("Неизвестная модель", self.session.calls.pop().text)
        await cmd_transcribe(msg, CommandObject(prefix="/", command="tr", args="large"),
                             self.ctx, self.bot)
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual(self.download_mock.await_count, 1)
        self.assertEqual((await self.db.daily_statistics()).states, {"settled": 1})

    async def test_overlapping_auto_manual_at_recognition_metadata_and_delivery(self):
        for stage in ("recognition", "metadata", "delivery"):
            with self.subTest(stage=stage):
                entered, proceed = asyncio.Event(), asyncio.Event()
                self.result.generation_id = "gen_test"
                original = self.session.make_request

                async def pause(here):
                    if here == stage and not entered.is_set():
                        entered.set()
                        await asyncio.wait_for(proceed.wait(), 5)

                async def recognize(*args, **kwargs):
                    await pause("recognition")
                    return self.result

                async def metadata(*args):
                    await pause("metadata")
                    return GenerationCost("verified", self.result.cost)

                async def deliver(*args, **kwargs):
                    await pause("delivery")
                    return await original(*args, **kwargs)

                self.ctx.transcriber.transcribe.side_effect = recognize
                self.ctx.transcriber.generation_cost.side_effect = metadata
                target = self.message(-10, stage)
                with patch.object(self.session, "make_request", side_effect=deliver):
                    task = asyncio.create_task(self.request(target, "voice"))
                    try:
                        await asyncio.wait_for(entered.wait(), 5)
                        await asyncio.wait_for(self.request(target, "tr"), 3)
                    finally:
                        proceed.set()
                        await task
                self.check_one(target)
                await self.request(target, "tr")
                self.check_one(target)
        self.assertEqual(self.ctx.transcriber.transcribe.await_count, 3)

    async def test_overlapping_cached_variants_targets_and_aliases(self):
        target = self.message(-10)
        await self.request(target, "tr")
        self.check_one(target)
        cfg = self.ctx.config
        self.ctx.config = replace(cfg, models={**cfg.models, "alias": replace(cfg.model(), alias="alias")})
        entered, proceed = asyncio.Event(), asyncio.Event()
        original = self.session.make_request

        async def hold_first(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(proceed.wait(), 5)
            return await original(*args, **kwargs)

        with patch.object(self.session, "make_request", side_effect=hold_first):
            first = asyncio.create_task(self.request(target, "voice"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                cmd = CommandObject(prefix="/", command="tr", args="alias")
                await cmd_transcribe(self.message(-10, text="/tr alias", reply=target), cmd, self.ctx, self.bot)
                self.assertEqual(self.session.calls, [])
                other = target.model_copy(update={"message_id": 25})
                await self.request(other, "tr")
                self.check_one(other)
                await self.request(target, "tr_raw")
                self.assertEqual(self.session.calls, [])
                private = self.message()
                await self.request(private, "tr")
                self.check_one(private)
            finally:
                proceed.set()
                await first
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def test_early_refusals_have_private_codes_and_identical_public_text(self):
        target = self.message(-10, "PRIVATE_FILE")
        long_voice = target.voice.model_copy(update={"duration": 901})
        self.ctx.prices = None
        with self.assertLogs(level="WARNING") as logs:
            for msg in (target.model_copy(update={"voice": long_voice}), target):
                await self.request(msg, "tr")
                self.check_one(msg, "Не удалось распознать голосовое сообщение.")
        output = " ".join(logs.output)
        self.assertIn("stage=validation reason=duration_limit", output)
        self.assertIn("stage=quote reason=catalog_missing", output)
        self.assertNotIn("PRIVATE_FILE", output)
        self.assertNotIn(TEXT, output)
        self.download_mock.assert_not_called()

    async def test_removed_group_alias_after_restart_skips_auto_until_fixed(self):
        await self.db.set_group_model(-10, "REMOVED_PRIVATE")
        await self.db.close()
        await self.db.open()
        dp = Dispatcher()
        self.addAsyncCleanup(dp.storage.close)
        dp.message.register(media_auto_or_private, F.voice)
        target = self.message(-10)
        with self.assertLogs(level="WARNING") as logs:
            await dp.feed_update(self.bot, Update(update_id=1, message=target), ctx=self.ctx)
        self.assertIn("stage=model reason=stale_group_alias", str(logs.output))
        self.assertNotIn("REMOVED_PRIVATE", str(logs.output))
        self.assertEqual(self.session.calls, [])
        self.download_mock.assert_not_called()
        self.assertEqual((await self.db.daily_statistics()).rows, [])
        self.assertTrue((await self.db.get_group(-10)).auto_enabled)
        await self.db.set_group_model(-10, self.ctx.config.default_model)
        await dp.feed_update(self.bot, Update(update_id=2, message=target), ctx=self.ctx)
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def trf_menu(self, target):
        msg = self.message(-10, reply=target, text="/trf ?")
        await cmd_trf(msg, CommandObject(prefix="/", command="trf", args="?"), self.ctx, self.bot)
        menu = self.session.calls.pop()
        self.assertNotIn("₽", str(menu))
        self.assertNotIn("кеш", str(menu).lower())
        self.assertIsNotNone(menu.reply_markup)
        button = menu.reply_markup.inline_keyboard[0][0]
        self.assertEqual(button.text, self.ctx.config.default_model)
        return CallbackQuery(id="choice", from_user=msg.from_user, chat_instance="chat",
                             data=button.callback_data,
                             message=msg.model_copy(update={"message_id": 1})).as_(self.bot)

    async def test_cached_choice_works_while_paused_and_stale(self):
        from datetime import timedelta
        from tests.tariff_fixtures import NOW
        target = self.message(-10)
        await self.request(target, "voice")
        self.check_one(target)
        self.ctx.prices.pause_path.touch()
        for state in ("unsafe", "stale"):
            self.assertEqual(self.ctx.prices.status(), state)
            callback = await self.trf_menu(target)
            await trf_model_choice(callback, self.ctx, self.bot)
            self.session.calls.pop(0)  # callback acknowledgement
            self.check_one(target)
            self.ctx.prices.pause_path.unlink(missing_ok=True)
            self.ctx.prices.clock = lambda: NOW + timedelta(days=4)
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def test_cache_only_choice_cannot_become_paid_or_follow_remapped_alias(self):
        target = self.message(-10)
        provider = self.ctx.config.model().provider_model
        job = await self.db.create_job(-10, 1, 15, "file", "file", self.ctx.config.default_model, provider)
        await self.db.complete_paid_job(job, TEXT, 0, 3)
        self.ctx.prices.pause_path.touch()
        callback = await self.trf_menu(target)
        self.ctx.prices.pause_path.unlink()
        await self.db.db.execute("DELETE FROM transcription_jobs WHERE id=?", (job,))
        await self.db.db.commit()
        await trf_model_choice(callback, self.ctx, self.bot)
        self.download_mock.assert_not_called()
        self.assertEqual((await self.db.daily_statistics()).rows, [])
        self.session.calls.clear()
        callback = await self.trf_menu(target)
        cfg = self.ctx.config
        changed = replace(cfg.model(), provider_model="synthetic/remapped")
        self.ctx.config = replace(cfg, models={cfg.default_model: changed})
        self.ctx.prices = catalog(self.path.parent / "remapped.json", [changed.provider_model])
        await trf_model_choice(callback, self.ctx, self.bot)
        self.download_mock.assert_not_called()
        self.ctx.transcriber.transcribe.assert_not_called()

    async def test_silent_auto_decline_does_not_consume_manual_request(self):
        target = self.message(-10)
        entered, release = asyncio.Event(), asyncio.Event()

        async def no_group_balance(*args):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return {"free_atoms": 0, "extra_atoms": 0}

        with patch.object(self.db, "money_balance", side_effect=no_group_balance):
            auto = asyncio.create_task(self.request(target, "voice"))
            await asyncio.wait_for(entered.wait(), 5)
            manual = asyncio.create_task(self.request(target, "tr"))
            release.set()
            await asyncio.gather(auto, manual)
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual(self.ctx.voice_replies, {})

    async def test_cached_choice_revocation_after_menu(self):
        target = self.message(-10)
        await self.request(target, "voice")
        self.check_one(target)
        self.ctx.prices.pause_path.touch()
        callback = await self.trf_menu(target)
        await self.db.set_extended_audio(1, False, 1)
        await trf_model_choice(callback, self.ctx, self.bot)
        self.assertFalse(any(isinstance(m, (SendMessage, SendDocument)) for m in self.session.calls))
        self.ctx.transcriber.transcribe.assert_awaited_once()

    def dispatcher(self):
        dp = Dispatcher()
        self.addAsyncCleanup(dp.storage.close)
        dp.message.register(cmd_transcribe, Command("tr", "tr_raw"))
        dp.message.register(media_auto_or_private, F.voice)
        return dp

    async def overlap(self, target, entered, release, first="voice", second="tr"):
        dp = self.dispatcher()

        async def send(index, name):
            msg = target if name == "voice" else self.message(-10, reply=target, text="/" + name)
            await dp.feed_update(self.bot, Update(update_id=index, message=msg), ctx=self.ctx)

        owner = asyncio.create_task(send(1, first))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(send(2, second), 3)
        finally:
            release.set()
            await owner
        self.assertEqual(self.ctx.voice_replies, {})

    async def test_raw_joins_fresh_auto_during_recognition_and_metadata(self):
        self.result.generation_id = "gen_synthetic"
        for stage in ("transcribe", "generation_cost"):
            with self.subTest(stage=stage):
                entered, release = asyncio.Event(), asyncio.Event()

                async def blocked(*args, **kwargs):
                    entered.set()
                    await asyncio.wait_for(release.wait(), 5)
                    return self.result if stage == "transcribe" else GenerationCost("verified", self.result.cost)

                target = self.message(-10, stage)
                with patch.object(self.ctx.transcriber, stage, side_effect=blocked,
                                  new_callable=AsyncMock) as call:
                    await self.overlap(target, entered, release, second="tr_raw")
                    call.assert_awaited_once()
                self.check_one(target)
        self.assertEqual(self.download_mock.await_count, 2)

    async def test_only_distinct_compatible_cached_text_gets_a_second_reply(self):
        target = self.message(-10)
        await self.request(target, "tr")
        self.check_one(target)
        cfg = FormatterConfig(True, "p", {"p": "test/model"})
        self.ctx.config = replace(self.ctx.config, formatter=cfg)
        original = self.session.make_request
        for signature, text, expected in (("old", "Old", [TEXT]), (cfg.signature, TEXT, [TEXT]),
                                           (cfg.signature, "Formatted", ["Formatted", TEXT])):
            for raw_first in (True, False):
                with self.subTest(text=text, raw_first=raw_first):
                    await self.db.db.execute("UPDATE transcription_jobs SET formatted_transcript=?, formatter_signature=?",
                                             (text, signature))
                    await self.db.db.commit()
                    entered, release = asyncio.Event(), asyncio.Event()

                    async def blocked(*args, **kwargs):
                        if not entered.is_set():
                            entered.set()
                            await asyncio.wait_for(release.wait(), 5)
                        return await original(*args, **kwargs)

                    commands = ("tr_raw", "voice") if raw_first else ("voice", "tr_raw")
                    with patch.object(self.session, "make_request", side_effect=blocked):
                        await self.overlap(target, entered, release, *commands)
                    self.assertCountEqual([c.text for c in self.session.calls], expected)
                    self.assertTrue(all(c.reply_parameters.message_id == target.message_id for c in self.session.calls))
                    self.session.calls.clear()
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def test_manual_join_after_auto_reservation_gets_one_neutral_failure(self):
        original = self.db.reserve_financial_call
        before = await self.db.money_balance("group", -10)
        for stage in ("preparation", "busy", "tariff"):
            with self.subTest(stage=stage):
                entered, release = asyncio.Event(), asyncio.Event()
                target = self.message(-10, stage)

                async def pause():
                    entered.set()
                    await asyncio.wait_for(release.wait(), 5)

                async def reserve(**kwargs):
                    reason = await original(**kwargs)
                    if stage == "busy" and not reason:
                        await pause()
                    return reason

                async def prepare(*args, **kwargs):
                    await pause()
                    if stage == "preparation":
                        raise AudioError("PRIVATE")
                    self.ctx.prices.pause_path.touch()
                    return await prepare_synthetic_audio(*args, **kwargs)

                if stage == "busy":
                    await self.ctx.audio_slots.acquire()
                try:
                    with patch.object(self.db, "reserve_financial_call", side_effect=reserve), \
                         patch.object(self.ctx, "audio_preparer", side_effect=prepare):
                        await self.overlap(target, entered, release)
                        self.check_one(target, "Не удалось распознать голосовое сообщение.")
                        self.ctx.prices.pause_path.unlink(missing_ok=True)
                        await self.request(self.message(-10, "alone-" + stage), "voice")
                        self.assertEqual(self.session.calls, [])
                finally:
                    self.ctx.prices.pause_path.unlink(missing_ok=True)
                    if stage == "busy":
                        self.ctx.audio_slots.release()
        self.ctx.transcriber.transcribe.assert_not_awaited()
        rows = await (await self.db.db.execute("SELECT kind, state FROM financial_calls")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("group", "not-sent")] * 6)
        after = await self.db.money_balance("group", -10)
        self.assertEqual((after["free_atoms"], after["held_atoms"]), (before["free_atoms"], 0))

    async def test_personal_refusal_never_suppresses_independent_funded_auto(self):
        await self.db.touch_money_user(1)
        await self.db.adjust_money("empty", "user", 1, "1000", admin_id=1, period_only=True, debit=True)
        before = await self.db.money_balance("group", -10)
        original = self.db.cached_transcript
        for i, commands in enumerate((("tr", "voice"), ("voice", "tr")), 1):
            with self.subTest(commands=commands):
                entered, release = asyncio.Event(), asyncio.Event()

                async def blocked(*args, **kwargs):
                    if not entered.is_set():
                        entered.set()
                        await asyncio.wait_for(release.wait(), 5)
                    return await original(*args, **kwargs)

                target = self.message(-10, "both-" + str(i))
                with patch.object(self.db, "cached_transcript", side_effect=blocked):
                    await self.overlap(target, entered, release, *commands)
                self.check_one(target)
                self.assertEqual(self.ctx.transcriber.transcribe.await_count, i)
                group = await self.db.money_balance("group", -10)
                user = await self.db.money_balance("user", 1)
                self.assertEqual((user["free_atoms"], user["held_atoms"], group["held_atoms"]), (0, 0, 0))
                self.assertEqual(before["free_atoms"] - group["free_atoms"], i * to_atoms(self.result.cost, rub=True))
        target = self.message(-10, "manual-only")
        await self.request(target, "tr")
        self.check_one(target, "Не удалось распознать голосовое сообщение.")
        rows = await (await self.db.db.execute("SELECT kind, state FROM financial_calls")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("group", "settled")] * 2)
        self.assertEqual(self.ctx.transcriber.transcribe.await_count, 2)

    async def test_join_never_retries_uncertain_payment_or_delivery(self):
        for stage in ("payment", "delivery"):
            with self.subTest(stage=stage):
                entered, release = asyncio.Event(), asyncio.Event()
                target = self.message(-10, stage)
                original = self.session.make_request

                async def uncertain(*args, **kwargs):
                    entered.set()
                    await asyncio.wait_for(release.wait(), 5)
                    if stage == "payment":
                        raise ProviderCallError("PRIVATE", sent=True)
                    await original(*args, **kwargs)
                    raise TimeoutError("PRIVATE")

                obj, method = ((self.ctx.transcriber, "transcribe") if stage == "payment"
                               else (self.session, "make_request"))
                with patch.object(obj, method, side_effect=uncertain, new_callable=AsyncMock) as call:
                    await self.overlap(target, entered, release, second="tr_raw")
                    call.assert_awaited_once()
                self.check_one(target, TEXT if stage == "delivery" else "Не удалось распознать голосовое сообщение.")
        rows = await (await self.db.db.execute("SELECT kind, state FROM financial_calls ORDER BY state")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("group", "settled"), ("group", "unknown")])
        self.assertEqual(self.download_mock.await_count, 2)

    async def test_prepared_cleanup_failure_still_removes_source_and_delivers_once(self):
        target = self.message(-10)
        source = self.path.parent / "synthetic.ogg"
        with patch("voicebot.audio_validation.PreparedAudio.close",
                   side_effect=OSError("PRIVATE", str(source))) as close, self.assertLogs(level="WARNING") as logs:
            await self.request(target, "tr")
        close.assert_called_once()
        self.assertFalse(source.exists())
        self.check_one(target)
        self.assertIn("audio_cleanup_failed object=prepared", str(logs.output))
        self.assertNotIn("PRIVATE", str(logs.output))
        self.assertNotIn(str(source), str(logs.output))
        await self.request(target, "tr")
        self.check_one(target)
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.download_mock.assert_awaited_once()
        rows = await (await self.db.db.execute("SELECT state,charged_atoms FROM money_reservations")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("settled", to_atoms(self.result.cost, rub=True))])

    async def test_source_cleanup_failure_is_private_and_does_not_cancel_delivery(self):
        target = self.message(-10)
        with patch("voicebot.audio_validation.PreparedAudio.close") as close, \
             patch.object(Path, "unlink", side_effect=PermissionError("PRIVATE_PATH")) as unlink, \
             self.assertLogs(level="WARNING") as logs:
            await self.request(target, "voice")
        close.assert_called_once()
        unlink.assert_called_once_with(missing_ok=True)
        self.check_one(target)
        self.assertIn("audio_cleanup_failed object=source", str(logs.output))
        self.assertNotIn("PRIVATE_PATH", str(logs.output))
        self.ctx.transcriber.transcribe.assert_awaited_once()

    async def concurrent_manual(self, target, users, *, pause_at="cached_transcript"):
        dp = self.dispatcher()
        dp.message.outer_middleware(ExplicitMoneyInteraction())
        entered, release = asyncio.Event(), asyncio.Event()
        original = getattr(self.db, pause_at)

        async def hold_first(*args, **kwargs):
            result = await original(*args, **kwargs)
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            return result

        async def send(index, user):
            command = self.message(-10, text="/tr", reply=target).model_copy(update={
                "from_user": User(id=user, is_bot=False, first_name="Synthetic"), "message_id": 40 + index})
            await dp.feed_update(self.bot, Update(update_id=index, message=command), ctx=self.ctx)

        with patch.object(self.db, pause_at, side_effect=hold_first):
            first = asyncio.create_task(send(1, users[0]))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                for index, user in enumerate(users[1:], 2):
                    await asyncio.wait_for(send(index, user), 3)
            finally:
                release.set()
                await first
        self.assertEqual(self.ctx.voice_replies, {})

    async def test_overlapping_personal_payers_in_both_orders(self):
        await self.db.touch_money_user(1)
        await self.db.adjust_money("empty", "user", 1, "1000", admin_id=1, period_only=True, debit=True)
        group_before = await self.db.money_balance("group", -10)
        for i, users in enumerate(((1, 1, 2), (2, 1)), 1):
            with self.subTest(users=users):
                target = self.message(-10, "personal-" + str(i))
                with patch.object(self.db, "reserve_financial_call", wraps=self.db.reserve_financial_call) as reserve:
                    await self.concurrent_manual(target, users)
                self.check_one(target)
                self.assertEqual([c.kwargs["user_id"] for c in reserve.await_args_list],
                                 [1, 2] if i == 1 else [2])
                self.assertEqual(self.ctx.transcriber.transcribe.await_count, i)
                self.assertEqual(self.download_mock.await_count, i)
                first = await self.db.money_balance("user", 1)
                second = await self.db.money_balance("user", 2)
                group = await self.db.money_balance("group", -10)
                self.assertEqual((first["free_atoms"], first["held_atoms"], second["held_atoms"]), (0, 0, 0))
                self.assertEqual(second["free_atoms"], to_atoms(1000) - i * to_atoms(self.result.cost, rub=True))
                self.assertEqual((group["free_atoms"], group["held_atoms"]), (group_before["free_atoms"], 0))
        rows = await (await self.db.db.execute("SELECT kind,subject_id,state FROM money_reservations")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("user", 2, "settled")] * 2)

    async def test_reserved_personal_request_never_retries_with_another_payer(self):
        target = self.message(-10)
        self.ctx.audio_preparer = AsyncMock(side_effect=AudioError("PRIVATE"))
        await self.concurrent_manual(target, (1, 2), pause_at="reserve_financial_call")
        self.check_one(target, "Не удалось распознать голосовое сообщение.")
        rows = await (await self.db.db.execute("SELECT kind,subject_id,state FROM money_reservations")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("user", 1, "released")])
        self.assertEqual((await self.db.money_balance("user", 2))["free_atoms"], to_atoms(1000))
        self.ctx.transcriber.transcribe.assert_not_awaited()

    async def test_each_manual_payer_must_pass_own_rate_and_balance_checks(self):
        self.ctx.config = replace(self.ctx.config, budget=replace(self.limits, requests_per_minute_user=1))
        first = self.message(-10, "earlier")
        await self.request(first, "tr")
        self.check_one(first)
        await self.db.touch_money_user(2)
        await self.db.adjust_money("empty", "user", 2, "1000", admin_id=1, period_only=True, debit=True)
        target = self.message(-10, "rate-and-balance")
        await self.concurrent_manual(target, (1, 2, 3))
        self.check_one(target)
        rows = await (await self.db.db.execute(
            "SELECT kind,subject_id,state FROM money_reservations ORDER BY rowid")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("user", 1, "settled"), ("user", 3, "settled")])
        denied = self.message(-10, "all-denied")
        await self.concurrent_manual(denied, (1, 2, 3))
        self.check_one(denied, "Не удалось распознать голосовое сообщение.")
        self.assertEqual(self.ctx.transcriber.transcribe.await_count, 2)
        self.assertEqual(self.download_mock.await_count, 2)

    @asynccontextmanager
    async def delayed_refusal(self, *, empty=True, timeout=False):
        """Hold only the outbound refusal, after the payer loop has finished."""
        if empty:
            await self.db.touch_money_user(1)
            await self.db.adjust_money("empty", "user", 1, "1000", admin_id=1, period_only=True, debit=True)
        dp = self.dispatcher()
        dp.message.outer_middleware(ExplicitMoneyInteraction())
        dp.message.register(cmd_trf, Command("trf"))
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.session.make_request
        target = self.message(-10)
        error = "Не удалось распознать голосовое сообщение."
        index = 0

        async def send(user, name="tr"):
            nonlocal index
            index += 1
            if name == "voice":
                msg = target
            else:
                msg = self.message(-10, text="/" + name, reply=target).model_copy(update={
                    "from_user": User(id=user, is_bot=False, first_name="Synthetic"), "message_id": 40 + index})
            await dp.feed_update(self.bot, Update(update_id=index, message=msg), ctx=self.ctx)

        async def delay(bot, method, **kwargs):
            if isinstance(method, SendMessage) and method.text == error and not entered.is_set():
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
                result = await original(bot, method, **kwargs)
                if timeout:
                    raise TimeoutError("synthetic delivery timeout")
                return result
            return await original(bot, method, **kwargs)

        with patch.object(self.session, "make_request", side_effect=delay):
            first = asyncio.create_task(send(1))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                yield send
                self.assertEqual(self.session.calls, [])
            finally:
                release.set()
                await asyncio.wait_for(first, 5)
        self.assertEqual(self.ctx.voice_replies, {})
        refusal = self.session.calls.pop(0)
        self.assertEqual((refusal.text, refusal.reply_parameters.message_id), (error, target.message_id))

    async def test_late_command_during_refusal_charges_only_the_new_payer(self):
        group = await self.db.money_balance("group", -10)
        async with self.delayed_refusal() as send:
            await send(2)
            self.download_mock.assert_not_called()
            self.assertEqual((await self.db.daily_statistics()).states, {})
        self.check_one(self.message(-10))
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.download_mock.assert_awaited_once()
        rows = await (await self.db.db.execute(
            "SELECT kind,subject_id,state,charged_atoms FROM money_reservations")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("user", 2, "settled", to_atoms(self.result.cost, rub=True))])
        self.assertEqual((await self.db.money_balance("user", 1))["free_atoms"], 0)
        after = await self.db.money_balance("group", -10)
        self.assertEqual((after["free_atoms"], after["held_atoms"]), (group["free_atoms"], 0))

    async def test_late_commands_share_one_result_after_refusal_timeout(self):
        async with self.delayed_refusal(timeout=True) as send:
            await send(2, "tr_raw")
            await send(2)
            await send(3)
            self.ctx.transcriber.transcribe.assert_not_awaited()
        self.check_one(self.message(-10))
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual((await self.db.money_balance("user", 3))["free_atoms"], to_atoms(1000))

    async def save_during_refusal(self):
        model = self.ctx.config.model()
        job = await self.db.create_job(-10, 1, 15, "file", "file", model.alias, model.provider_model)
        await self.db.complete_paid_job(job, TEXT, 0, 3)
        await self.db.db.execute("UPDATE transcription_jobs SET formatted_transcript=?,formatter_signature=? WHERE id=?",
                                 ("Formatted", self.ctx.config.formatter.signature, job))
        await self.db.db.commit()

    async def test_late_raw_uses_new_cache_without_inheriting_first_variant(self):
        self.ctx.config = replace(self.ctx.config, formatter=FormatterConfig(True, "p", {"p": "test/model"}))
        async with self.delayed_refusal() as send:
            await send(2, "tr_raw")
            await self.save_during_refusal()
        self.check_one(self.message(-10))
        self.download_mock.assert_not_called()
        self.ctx.transcriber.transcribe.assert_not_awaited()

    async def test_late_request_rechecks_access_before_reading_new_cache(self):
        async with self.delayed_refusal() as send:
            await send(2)
            await self.save_during_refusal()
            self.assertTrue(await self.db.revoke_group(-10, 1))
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        self.ctx.transcriber.transcribe.assert_not_awaited()

    async def test_late_request_rechecks_balance_after_refusal(self):
        async with self.delayed_refusal() as send:
            await send(2)
            await self.db.adjust_money("empty-2", "user", 2, "1000", admin_id=1, period_only=True, debit=True)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        self.download_mock.assert_not_called()
        self.assertEqual((await self.db.daily_statistics()).states, {})

    async def test_late_request_cannot_retry_after_reservation_or_uncertain_payment(self):
        self.ctx.audio_preparer = AsyncMock(side_effect=AudioError("PRIVATE"))
        async with self.delayed_refusal(empty=False) as send:
            await send(2)
        self.assertEqual(self.session.calls, [])
        self.ctx.transcriber.transcribe.assert_not_awaited()
        self.ctx.audio_preparer = prepare_synthetic_audio
        self.ctx.transcriber.transcribe.side_effect = ProviderCallError("PRIVATE", sent=True)
        async with self.delayed_refusal(empty=False) as send:
            await send(2)
        self.assertEqual(self.session.calls, [])
        self.ctx.transcriber.transcribe.assert_awaited_once()
        rows = await (await self.db.db.execute(
            "SELECT subject_id,state FROM financial_calls ORDER BY rowid")).fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1, "not-sent"), (1, "unknown")])

    async def test_revoked_late_extended_request_cannot_add_a_formatted_reply(self):
        self.ctx.config = replace(self.ctx.config, formatter=FormatterConfig(True, "p", {"p": "test/model"}))
        await self.db.set_extended_audio(2, True, 1)
        async with self.delayed_refusal() as send:
            await send(2, "trf")
            await send(3, "tr_raw")
            await self.save_during_refusal()
            await self.db.set_extended_audio(2, False, 1)
        self.check_one(self.message(-10))
        self.ctx.transcriber.transcribe.assert_not_awaited()

    async def test_late_auto_rechecks_group_setting_before_new_cache(self):
        async with self.delayed_refusal() as send:
            await send(1, "voice")
            await self.save_during_refusal()
            await self.db.set_group_auto(-10, False)
        self.assertEqual(self.session.calls, [])
        self.ctx.transcriber.transcribe.assert_not_awaited()

    async def test_late_request_obeys_own_rate_limit(self):
        self.ctx.config = replace(self.ctx.config, budget=replace(self.limits, requests_per_minute_user=1))
        earlier = self.message(-10, "earlier")
        await self.concurrent_manual(earlier, (2,))
        self.check_one(earlier)
        async with self.delayed_refusal() as send:
            await send(2)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        self.ctx.transcriber.transcribe.assert_awaited_once()
        self.assertEqual((await self.db.daily_statistics()).states, {"settled": 1})

    @asynccontextmanager
    async def interrupt_recheck(self, index, change):
        """Pause the selected group lookup after the first refusal, before reading its row."""
        original = self.db.get_group
        remaining = None

        async def lookup(*args, **kwargs):
            nonlocal remaining
            if remaining:
                remaining -= 1
                if remaining == 0:
                    await change(send)
            return await original(*args, **kwargs)

        with patch.object(self.db, "get_group", side_effect=lookup):
            async with self.delayed_refusal() as send:
                yield send
                remaining = index
        self.assertEqual(remaining, 0)

    async def check_no_spending(self):
        self.download_mock.assert_not_called()
        self.ctx.transcriber.transcribe.assert_not_awaited()
        self.assertEqual((await self.db.daily_statistics()).states, {})
        self.assertEqual((await (await self.db.db.execute("SELECT COUNT(*) FROM money_reservations")).fetchone())[0], 0)

    async def test_revoke_after_first_recheck_blocks_new_cache(self):
        async def change(send):
            self.assertTrue(await self.db.revoke_group(-10, 1))
            await self.save_during_refusal()

        async with self.interrupt_recheck(2, change) as send:
            await send(2)
            await send(3)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        await self.check_no_spending()

    async def test_arrival_during_recheck_cannot_read_cache_after_revoke(self):
        async def change(send):
            await send(3)
            self.assertTrue(await self.db.revoke_group(-10, 1))
            await self.save_during_refusal()

        async with self.interrupt_recheck(1, change) as send:
            await send(2)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        await self.check_no_spending()

    async def test_access_and_cache_share_one_snapshot(self):
        original = self.db.cached_transcript
        armed = False

        async def lookup(*args, **kwargs):
            nonlocal armed
            if armed:
                armed = False
                self.assertTrue(await self.db.revoke_group(-10, 1))
                await self.save_during_refusal()
            return await original(*args, **kwargs)

        with patch.object(self.db, "cached_transcript", side_effect=lookup):
            async with self.delayed_refusal() as send:
                await send(2)
                armed = True
        self.assertFalse(armed)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        await self.check_no_spending()

    async def test_extended_revoked_between_rechecks_leaves_only_raw(self):
        self.ctx.config = replace(self.ctx.config, formatter=FormatterConfig(True, "p", {"p": "test/model"}))
        await self.db.set_extended_audio(2, True, 1)

        async def change(send):
            self.assertTrue(await self.db.set_extended_audio(2, False, 1))
            await self.save_during_refusal()

        async with self.interrupt_recheck(2, change) as send:
            await send(2, "trf")
            await send(3, "tr_raw")
        self.check_one(self.message(-10))
        await self.check_no_spending()

    async def check_changed_auto_model(self, commands):
        async def change(send):
            await self.db.set_group_model(-10, "whisper_large")
            await self.db.adjust_money("empty-2", "user", 2, "1000", admin_id=1, period_only=True, debit=True)

        async with self.interrupt_recheck(2, change) as send:
            for command in commands:
                await send(2, command)
        self.check_one(self.message(-10), "Не удалось распознать голосовое сообщение.")
        await self.check_no_spending()

    async def test_model_changed_between_rechecks_auto_first(self):
        await self.check_changed_auto_model(("voice", "tr"))

    async def test_model_changed_between_rechecks_manual_first(self):
        await self.check_changed_auto_model(("tr", "voice"))

    async def test_model_changed_at_auto_reservation(self):
        original = self.db.reserve_financial_call

        async def reserve(**kwargs):
            if kwargs["require_auto"]:
                await self.db.set_group_model(-10, "whisper_large")
            return await original(**kwargs)

        with patch.object(self.db, "reserve_financial_call", side_effect=reserve):
            async with self.delayed_refusal() as send:
                await send(1, "voice")
        self.assertEqual((await self.db.get_group(-10)).default_model, "whisper_large")
        self.assertEqual(self.session.calls, [])
        await self.check_no_spending()

    async def test_revocation_during_raw_delivery_blocks_joined_formatted_copy(self):
        self.ctx.config = replace(self.ctx.config, formatter=FormatterConfig(True, "p", {"p": "test/model"}))
        await self.db.set_extended_audio(2, True, 1)
        original = self.session.make_request

        async def revoke(bot, method, **kwargs):
            if isinstance(method, SendMessage) and method.text == TEXT:
                await send(2, "trf")
                self.assertTrue(await self.db.set_extended_audio(2, False, 1))
            return await original(bot, method, **kwargs)

        with patch.object(self.session, "make_request", side_effect=revoke):
            async with self.delayed_refusal() as send:
                await send(3, "tr_raw")
                await self.save_during_refusal()
        self.check_one(self.message(-10))
        await self.check_no_spending()

    async def test_authorized_join_during_variant_check_can_request_formatted_copy(self):
        self.ctx.config = replace(self.ctx.config, formatter=FormatterConfig(True, "p", {"p": "test/model"}))
        await self.db.set_extended_audio(2, True, 1)
        original = self.db.extended_audio_allowed
        joined = False

        async def lookup(*args, **kwargs):
            nonlocal joined
            if self.session.calls and self.session.calls[-1].text == TEXT and not joined:
                joined = True
                self.assertTrue(await self.db.set_extended_audio(2, False, 1))
                await send(3)
            return await original(*args, **kwargs)

        with patch.object(self.db, "extended_audio_allowed", side_effect=lookup):
            async with self.delayed_refusal() as send:
                await send(3, "tr_raw")
                await send(2, "trf")
                await self.save_during_refusal()
        self.assertTrue(joined)
        self.assertEqual([call.text for call in self.session.calls], [TEXT, "Formatted"])
        await self.check_no_spending()
