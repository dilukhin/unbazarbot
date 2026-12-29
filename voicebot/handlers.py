from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from types import SimpleNamespace
import contextlib
import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ChatMemberStatus
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    LinkPreviewOptions,
    ReplyParameters,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .access_ui import (admin_callback, decision_keyboard, entry_keyboard, home_keyboard,
                        keyboard, notify_access_result, notify_request, remove_decision_buttons,
                        request_keyboard, request_text, show_page)
from .config import AppConfig, ModelConfig
from .db import Database, AccessRequest
from .media import MediaRef, download_media_to_temp, extract_media, guess_audio_format
from .stt_routerai import RouterAITranscriber
from .stt_routerai import ProviderCallError
from .provider_costs import GenerationCost, generation_id
from .money import to_atoms, MoneyError
from .stats import stats_text
from .formatter import RouterAIFormatter
from .tariffs import PriceCatalog, Estimate
from .diagnostics import about_text, system_text
from .textfmt import chunks, user_label
from .money_text import amount as money_amount_text, date as money_date, tariff_status
from .audio_validation import prepare_audio, AudioError


PayerKey = tuple[bool, int | None, bool, bool]


@dataclass(frozen=True)
class VoiceRequest:
    message: Message
    media: MediaRef
    model: ModelConfig
    auto: bool
    extended: bool
    cache_only: bool
    raw: bool

    @property
    def payer_key(self) -> PayerKey:
        user = self.message.from_user
        payer = self.message.chat.id if self.auto else (user.id if user else None)
        return self.auto, payer, self.extended, self.cache_only


@dataclass
class VoiceReply:
    """One delivery owner. Each independently requested payer gets a turn in arrival order."""
    pending: deque[VoiceRequest] = field(default_factory=deque)
    seen: set[tuple[PayerKey, bool]] = field(default_factory=set)
    variants: list[VoiceRequest] = field(default_factory=list)
    reserved: bool = False
    deferred: dict[tuple[PayerKey, bool], VoiceRequest] | None = None
    report_error: bool = False
    transcript: str | None = None
    formatted: str | None = None

    def join(self, request: VoiceRequest) -> None:
        key = request.payer_key
        variant = (key, request.raw)
        if self.deferred is not None:
            # Keep raw and formatted requests separate until access is rechecked.
            self.deferred.setdefault(variant, request)
            return
        if variant in self.seen:
            return
        self.seen.add(variant)
        self.variants.append(request)
        if not request.auto:
            # Even a late manual join needs an answer if preparation fails.
            self.report_error = True
        if self.reserved or self.transcript is not None:
            return

        # A second text variant never creates another payment attempt for this payer.
        if (key, not request.raw) not in self.seen:
            self.pending.append(request)


@dataclass
class AppContext:
    config: AppConfig
    db: Database
    transcriber: RouterAITranscriber
    formatter: RouterAIFormatter | None = None
    prices: PriceCatalog | None = None
    audio_preparer: Any = prepare_audio
    audio_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    voice_replies: dict[tuple[int, int, str], VoiceReply] = field(default_factory=dict)


router = Router()


def admin_buttons(request_id: str) -> InlineKeyboardMarkup:
    # Совместимость со старыми сообщениями; новые уведомления используют единое меню.
    return keyboard([[('Разрешить 1 раз', f'ap1:{request_id}'),
                      ('Разрешить постоянно', f'apf:{request_id}')],
                     [('Отклонить', f'rej:{request_id}')]])


async def notify_admins(bot: Bot, ctx: AppContext, req: AccessRequest | None) -> None:
    await notify_request(bot, ctx, req)


async def create_request_for_message(
    message: Message,
    ctx: AppContext,
    reason: str,
    bot: Bot,
) -> AccessRequest | None:
    await ctx.db.ensure_group(
        chat_id=message.chat.id,
        title=message.chat.title or message.chat.full_name,
        username=message.chat.username,
        default_model=ctx.config.default_model,
    )
    from_user = message.from_user
    req = await ctx.db.create_or_get_pending_request(
        chat_id=message.chat.id,
        chat_title=message.chat.title or message.chat.full_name,
        requester_user_id=from_user.id if from_user else None,
        requester_username=from_user.username if from_user else None,
        reason=reason,
        cooldown=ctx.config.admin_notify_cooldown_seconds,
    )
    await notify_admins(bot, ctx, req)
    return req


async def require_admin(message: Message, ctx: AppContext) -> bool:
    user_id = message.from_user.id if message.from_user else None
    if is_private_chat(message) and await ctx.db.is_admin(user_id):
        return True
    await message.answer("Эта команда доступна администратору в личном чате с ботом.")
    return False


def is_group_chat(message: Message) -> bool:
    return message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}


def is_private_chat(message: Message) -> bool:
    return message.chat.type == ChatType.PRIVATE


async def check_access_for_transcription(
    message: Message, ctx: AppContext, bot: Bot, *, request_access: bool = True, conn=None,
) -> bool:
    user_id = message.from_user.id if message.from_user else None
    if is_private_chat(message):
        if await ctx.db.is_admin(user_id, conn=conn):
            return ctx.config.allow_private_transcription_for_admins
        if user_id and await ctx.db.private_user_allowed(user_id, conn=conn):
            return True
        if request_access:
            await message.answer("Для личного распознавания нужно разрешение администратора.",
                                 reply_markup=request_keyboard())
        return False

    if not is_group_chat(message):
        return False

    if request_access:
        await ctx.db.ensure_group(
            chat_id=message.chat.id,
            title=message.chat.title,
            username=message.chat.username,
            default_model=ctx.config.default_model,
        )
    group = await ctx.db.get_group(message.chat.id, conn=conn)
    if group and group.status == "approved":
        return True
    if group and group.status == "approved_once" and group.remaining_jobs > 0:
        return True

    if request_access:
        await create_request_for_message(message, ctx, "Запрос распознавания в группе", bot)
        await message.answer("Доступ группы пока закрыт. Заявка может уже ожидать решения; после недавнего отказа действует пауза.")
    return False


async def resolve_model_alias(message: Message, command: CommandObject | None, ctx: AppContext) -> str | None:
    explicit = (command.args or "").strip() if command else ""
    if explicit:
        return explicit if explicit in ctx.config.models else None
    if is_group_chat(message):
        group = await ctx.db.get_group(message.chat.id)
        if group and group.default_model:
            return group.default_model if group.default_model in ctx.config.models else None
    return ctx.config.default_model


def voice_rejection(stage: str, reason: str) -> None:
    # Only internal codes belong in the operator log. No media or external strings.
    logging.warning("voice_rejected stage=%s reason=%s", stage, reason)


def quote_rejection(estimate: Estimate) -> str:
    if estimate.reason == "paid-requests-paused":
        return "paused"
    if estimate.reason == "catalog-service-missing":
        return "catalog_missing"
    if estimate.status in {"stale", "unavailable", "unsafe", "unpriced", "incompatible"}:
        return estimate.status
    return "no_route"


def validate_media(media: MediaRef, ctx: AppContext) -> tuple[str, str] | None:
    if media.duration is not None and media.duration > ctx.config.max_audio_seconds:
        return "duration_limit", f"Аудио слишком длинное: {media.duration} сек. Лимит: {ctx.config.max_audio_seconds} сек."
    if media.file_size is not None:
        max_bytes = min(ctx.config.max_file_mb,20) * 1024 * 1024
        if media.file_size > max_bytes:
            return "size_limit", f"Файл слишком большой: {media.file_size // 1024 // 1024} МБ. Лимит: {max_bytes // 1024 // 1024} МБ."
    return None


async def send_voice_reply(message: Message, target_id: int, text: str) -> None:
    """One Telegram request, even on an ambiguous delivery failure."""
    reply = ReplyParameters(message_id=target_id, allow_sending_without_reply=False)
    try:
        if not text.strip():
            text = "Не удалось разобрать речь."
        if len(text) <= 4096:
            await message.answer(text, reply_parameters=reply, parse_mode=None,
                                 link_preview_options=LinkPreviewOptions(is_disabled=True))
        else:
            document = BufferedInputFile(text.encode("utf-8"), filename="transcript.txt")
            await message.answer_document(document, reply_parameters=reply)
    except Exception as exc:
        # A timeout can follow successful delivery. Never send a fallback or
        # expose Telegram's error payload. The saved transcript stays usable.
        logging.error("Не удалось доставить ответ на голосовое (%s)", type(exc).__name__)


async def transcribe_message_media(
    message: Message,
    target_message: Message,
    ctx: AppContext,
    bot: Bot,
    model_alias: str,
    require_auto: bool = False,
    raw: bool = False,
    extended: bool = False,
    media_ref: MediaRef | None = None,
    cache_only: bool = False,
) -> None:
    media = media_ref if extended and media_ref else extract_media(target_message,extended=extended)
    if extended and not await ctx.db.extended_audio_allowed(message.from_user.id if message.from_user else None):
        if media and media.kind == "voice":
            voice_rejection("access", "extended_denied")
        await message.answer('Для /trf требуется отдельное личное разрешение администратора.')
        return
    if not media:
        await message.answer("В сообщении нет голосового сообщения Telegram. Используйте /tr в ответ на голосовое.")
        return

    if model_alias not in ctx.config.models:
        voice_rejection("model", "stale_group_alias" if require_auto else "unknown_alias")
        if not require_auto:
            await message.answer("Неизвестная модель. Уточните её имя перед повторным запросом.")
        return

    model_cfg = ctx.config.model(model_alias)
    request = VoiceRequest(message, media, model_cfg, require_auto, extended, cache_only, raw)
    if media.kind != "voice":
        await _process_media(request, target_message, ctx, bot, claim=None)
        return

    key = (message.chat.id, target_message.message_id, model_cfg.provider_model)
    active = ctx.voice_replies.get(key)
    if active is not None:
        active.join(request)
        return

    claim = ctx.voice_replies[key] = VoiceReply()
    claim.join(request)
    try:
        while True:
            first = await _process_voice_queue(claim, target_message, ctx, bot)
            if first is not None and claim.transcript is not None:
                # A second variant can be requested while the first send is in flight.
                plain = claim.transcript
                formatted = claim.formatted or plain
                await send_voice_reply(first.message, target_message.message_id, plain if first.raw else formatted)
                if formatted != plain and await _variant_allowed(claim, not first.raw, ctx, bot):
                    await send_voice_reply(first.message, target_message.message_id, formatted if first.raw else plain)
                return
            if not claim.report_error:
                return

            # Close admission before yielding to Telegram. Only a refusal without
            # a reservation can be followed by a new, independently funded request.
            if not claim.reserved:
                claim.deferred = {}
            await send_voice_reply(message, target_message.message_id,
                                   "Не удалось распознать голосовое сообщение.")
            if not claim.deferred:
                return
            claim = await _next_voice_reply(claim, ctx, bot)
            ctx.voice_replies[key] = claim
    finally:
        del ctx.voice_replies[key]


async def _still_allowed(request: VoiceRequest, ctx: AppContext, bot: Bot, *, conn=None) -> bool:
    """Revalidate delayed requests without creating access requests or changing models."""
    message = request.message
    if ctx.config.models.get(request.model.alias) != request.model:
        return False
    if request.auto:
        group = await ctx.db.get_group(message.chat.id, conn=conn)
        return bool(group and group.status == "approved" and group.auto_enabled
                    and (group.default_model or ctx.config.default_model) == request.model.alias)
    if request.extended and not await ctx.db.extended_audio_allowed(message.from_user.id, conn=conn):
        return False
    return await check_access_for_transcription(message, ctx, bot, request_access=False, conn=conn)


async def _variant_allowed(claim: VoiceReply, raw: bool, ctx: AppContext, bot: Bot) -> bool:
    # Recheck the other variant after the first send, including requests that joined during delivery.
    while claim.variants:
        candidates = [r for r in claim.variants if r.raw == raw]
        claim.variants.clear()
        if not candidates:
            return False
        # A join during these reads needs a fresh snapshot if nobody in this batch qualifies.
        async with ctx.db.read_snapshot() as conn:
            for candidate in candidates:
                if await _still_allowed(candidate, ctx, bot, conn=conn):
                    return True
    return False


async def _next_voice_reply(previous: VoiceReply, ctx: AppContext, bot: Bot) -> VoiceReply:
    """Only independent requests received during a pre-reservation refusal can start over."""
    current = VoiceReply()
    # New arrivals must neither jump the queue nor prolong this preliminary pass.
    # All candidates, including those arrivals, are checked again at cache lookup.
    waiting, previous.deferred = previous.deferred, {}
    if waiting:
        for candidate in waiting.values():
            if await _still_allowed(candidate, ctx, bot):
                current.join(candidate)
            else:
                voice_rejection("access", "request_changed")
                if not candidate.auto:
                    current.report_error = True
    for arrival in previous.deferred.values():
        current.join(arrival)
    return current


async def _process_voice_queue(
    claim: VoiceReply, target_message: Message, ctx: AppContext, bot: Bot,
) -> VoiceRequest | None:
    while claim.pending:
        candidate = claim.pending.popleft()
        await _process_media(candidate, target_message, ctx, bot, claim=claim)
        if claim.transcript is not None or claim.reserved:
            return candidate
    return None


async def _process_media(
    request: VoiceRequest, target_message: Message, ctx: AppContext, bot: Bot, *, claim: VoiceReply | None,
) -> None:
    message, media, model_cfg = request.message, request.media, request.model
    model_alias = model_cfg.alias
    require_auto, extended = request.auto, request.extended
    voice = media.kind == "voice"

    async def report_failure(other_message: str) -> None:
        if claim is not None:
            claim.report_error = True
        else:
            await message.answer(other_message)

    validation_error = validate_media(media, ctx)
    if validation_error:
        code, explanation = validation_error
        if voice:
            voice_rejection("validation", code)
        if not require_auto:
            await report_failure(explanation)
        return

    if voice:
        async with ctx.db.read_snapshot() as conn:
            if not await _still_allowed(request, ctx, bot, conn=conn):
                voice_rejection("access", "request_changed")
                return
            cached = await ctx.db.cached_transcript(media.file_unique_id, model_alias, model_cfg.provider_model,
                                                    conn=conn)
    else:
        cached = await ctx.db.cached_transcript(media.file_unique_id, model_alias, model_cfg.provider_model)
    if cached:
        text = str(cached["transcript"])
        formatted = None
        if ctx.config.formatter.enabled and cached.get('formatter_signature') == ctx.config.formatter.signature:
            formatted = cached.get('formatted_transcript')
        if claim is not None:
            claim.transcript = text
            claim.formatted = formatted
            return
        if not request.raw and formatted:
            text = formatted
        prefix = f"Расшифровка из кеша · модель: {model_alias}\n\n"
        first = True
        for part in chunks(text):
            await message.answer((prefix if first else "") + part, reply_to_message_id=target_message.message_id)
            first = False
        return

    if request.cache_only:
        if voice:
            voice_rejection("selection", "saved_result_missing")
        await report_failure("Результат недоступен. Откройте меню заново.")
        return

    def quote():
        return (ctx.prices.estimate_audio(model_cfg.provider_model, ctx.config.max_audio_seconds + 1)
                if ctx.prices else Estimate("unavailable", "catalog-service-missing"))

    if not require_auto and (message.from_user is None or getattr(message.from_user,'is_bot',False) or getattr(message,'sender_chat',None) is not None):
        if voice:
            voice_rejection("access", "sender_unknown")
        await report_failure('Для личного списания требуется достоверный пользователь Telegram.')
        return

    estimate = quote()
    if not estimate.available:
        if voice:
            voice_rejection("quote", quote_rejection(estimate))
        if not require_auto:
            await report_failure("Новый платный запрос недоступен: нет безопасной проверенной оценки стоимости (" + tariff_status(estimate.status) + "). Кеш остаётся доступен.")
        return

    if require_auto:
        try:
            balance = await ctx.db.money_balance('group', message.chat.id)
            if balance['free_atoms'] + balance['extra_atoms'] < to_atoms(estimate.max_rub, rub=True):
                voice_rejection("budget", "insufficient_group_balance")
                return
        except MoneyError:
            voice_rejection("budget", "group_balance_unavailable")
            return
    elif not voice:
        await message.answer(f"Распознаю аудио моделью {model_alias}…", reply_to_message_id=target_message.message_id)

    job_id = await ctx.db.create_job(
        chat_id=message.chat.id,
        user_id=message.from_user.id if message.from_user else None,
        message_id=target_message.message_id,
        file_id=media.file_id,
        file_unique_id=media.file_unique_id,
        model_alias=model_alias,
        provider_model=model_cfg.provider_model,
    )

    tmp_path: Path | None = None
    prepared = None
    slot_owned = False
    paid_started = False
    completed = False
    try:
        reason = await ctx.db.reserve_financial_call(
            quote=quote, provider_model=model_cfg.provider_model,
            job_id=job_id, chat_id=message.chat.id,
            user_id=message.from_user.id if message.from_user else None,
            private=is_private_chat(message), file_unique_id=media.file_unique_id,
            model_alias=model_alias, seconds=media.duration or ctx.config.max_audio_seconds,
            limits=ctx.config.budget,
            allow_private_admins=ctx.config.allow_private_transcription_for_admins,
            require_auto=require_auto,
            auto_default_model=ctx.config.default_model,
            require_extended=extended,
        )
        if reason:
            if voice:
                voice_rejection("reservation", "denied")
            await ctx.db.fail_job(job_id, reason)
            if not require_auto:
                await report_failure(reason)
            return
        if claim is not None:
            claim.reserved = True
        if ctx.audio_slots.locked():
            raise MoneyError('Бот занят подготовкой аудио. Повторите позже.')
        await ctx.audio_slots.acquire()
        slot_owned = True
        max_bytes=min(ctx.config.max_file_mb*1024*1024,20*1024*1024)
        tmp_path, telegram_file_path = await download_media_to_temp(bot, media, max_bytes=max_bytes)
        prepared = await ctx.audio_preparer(tmp_path,max_seconds=ctx.config.max_audio_seconds,
                                            max_bytes=max_bytes,audio_format=model_cfg.audio_format or 'ogg')
        await ctx.db.adjust_reserved_seconds(job_id,prepared.seconds,ctx.config.budget)
        ctx.audio_slots.release()
        slot_owned = False
        estimate = quote()
        if not estimate.available or not estimate.providers:
            if voice:
                voice_rejection("before_send", quote_rejection(estimate))
            await ctx.db.fail_job(job_id, "TariffUnavailable")
            await ctx.db.release_financial_not_sent(job_id)
            if not require_auto:
                await report_failure("Проверенная стоимость стала недоступна; платный запрос остановлен.")
            return
        providers = estimate.providers

        def quote_for_request():
            current = quote()
            if current.providers != providers:
                return Estimate("unsafe", "approved-routes-changed")
            return current

        async def before_send():
            await ctx.db.mark_financial_sending(job_id, quote_for_request, ctx.config.allow_private_transcription_for_admins)
        await before_send()
        paid_started = True
        result = await ctx.transcriber.transcribe(
            prepared.path,
            model=model_cfg.provider_model,
            audio_format=prepared.audio_format,
            language=ctx.config.language,
            temperature=ctx.config.temperature,
            providers=providers,
            before_send=before_send,
        )
        output_text = result.text
        # Additional paid formatting requires its own atomic monetary reserve (#20).
        # Until then persist and return STT directly, including when legacy config
        # still enables formatter. Existing formatted cache remains free to read.
        async def notify_overrun():
            for destination in await ctx.db.admin_private_chats():
                if destination > 0:
                    with contextlib.suppress(Exception):
                        await bot.send_message(destination, 'Расход превысил резерв. Модель приостановлена: '
                                               + model_cfg.provider_model + '. Задание: ' + job_id)

        early_overrun = await ctx.db.record_financial_response(job_id, result)
        completed = True
        if early_overrun:
            await notify_overrun()
        details = GenerationCost('unavailable')
        identity = generation_id(getattr(result, 'generation_id', None))
        if identity:
            details = await ctx.transcriber.generation_cost(identity, model_cfg.provider_model)
        await ctx.db.finalize_financial_response(job_id, details)
        financial = await ctx.db.financial_call(job_id)
        if not early_overrun and financial and financial['state'] == 'overrun':
            await notify_overrun()

        if claim is not None:
            claim.transcript = output_text
            return
        meta = f"Расшифровка · модель: {model_alias}"
        if result.duration_seconds is not None:
            meta += f" · {result.duration_seconds:.1f} сек"
        if result.cost is not None:
            meta += f" · расход RouterAI по ответу: {result.cost:g} ₽"
        if financial and financial['state']!='settled':
            meta += ' · стоимость ожидает сверки'
        meta += "\n\n"

        first = True
        for part in chunks(output_text):
            await message.answer((meta if first else "") + part, reply_to_message_id=target_message.message_id)
            first = False
    except asyncio.CancelledError:
        if paid_started and not completed:
            # Commit may have succeeded immediately before cancellation was delivered.
            completed = bool(await asyncio.shield(ctx.db.cached_transcript(media.file_unique_id, model_alias, model_cfg.provider_model)))
        released = await asyncio.shield(ctx.db.release_financial_not_sent(job_id))
        if not released:
            await asyncio.shield(ctx.db.finish_paid_call(job_id, 'interrupted'))
            await asyncio.shield(ctx.db.interrupt_financial_call(job_id))
        if not completed:
            await asyncio.shield(ctx.db.fail_job(job_id, 'Отменено до отправки' if released else 'Процесс прерван; исход оплаты неизвестен'))
        raise
    except Exception as exc:
        if not completed:
            await ctx.db.fail_job(job_id, type(exc).__name__)
        if paid_started:
            await ctx.db.finish_paid_call(job_id, 'error')
        released = await ctx.db.release_financial_not_sent(job_id, proven_not_sent=isinstance(exc,ProviderCallError) and not exc.sent)
        if not released:
            await ctx.db.interrupt_financial_call(job_id,getattr(exc,'generation_id',None))
        logging.error('Ошибка задания распознавания: %s', type(exc).__name__)
        if claim is not None and completed:
            # The transcript was saved before the separate cost reconciliation.
            claim.transcript = output_text
        elif not require_auto or (not released and not isinstance(exc,(MoneyError,AudioError))):
            await report_failure(str(exc) if isinstance(exc,(MoneyError,AudioError)) else 'Не удалось завершить распознавание. Администратор может проверить состояние задания; платный вызов автоматически не повторяется.')
    finally:
        if slot_owned:
            ctx.audio_slots.release()
        # Neither cleanup may hide the result or prevent the other cleanup.
        if prepared is not None:
            try:
                prepared.close()
            except Exception:
                logging.warning("audio_cleanup_failed object=prepared")
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                logging.warning("audio_cleanup_failed object=source")


@router.message(Command("start"))
async def cmd_start(message: Message, ctx: AppContext, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    if is_private_chat(message) and user:
        if await ctx.db.is_admin(user.id):
            await ctx.db.register_admin_private_chat(user.id, message.chat.id, user.username, user.first_name)
            await message.answer("Здесь будут приходить заявки людей и групп. Управление: /access.",
                                 reply_markup=entry_keyboard())
        else:
            await ctx.db.ensure_private_user(user.id, user.full_name, user.username)
            allowed = await ctx.db.private_user_allowed(user.id)
            await message.answer("Личный доступ разрешён. Отправьте голосовое сообщение." if allowed else
                                 "Для распознавания в личном чате запросите разрешение администратора.",
                                 reply_markup=None if allowed else request_keyboard())
        return
    await message.answer("Для групп требуется разрешение администратора бота. "
                         "Используйте /tr в ответ на голосовое сообщение.")


@router.message(Command("help"))
async def cmd_help(message: Message, ctx: AppContext) -> None:
    await message.answer(
        "Голосовые сообщения в текст.\n"
        "/tr [модель] — ответ на голосовое\n"
        "/trf [модель] — аудиофайл, требуется отдельное разрешение\n"
        "/model — модели и стоимость\n"
        "/balance — личный баланс и история в личке\n"
        "/status — доступ и состояние группы\n"
        "/auto_on, /auto_off — автоматические voice в группе\n"
        "/helphelp — подробная справка\n\n"
        "Авто расходует бюджет группы, ручные команды — личные базарики.\n"
        "Администратору в личке: /access, /stats."
    )


@router.message(Command('about'))
async def cmd_about(message: Message) -> None:
    await message.answer(about_text())


@router.message(Command('system'))
async def cmd_system(message: Message, ctx: AppContext) -> None:
    if await require_admin(message,ctx):
        for part in chunks(system_text(ctx)):
            await message.answer(part)


@router.message(Command("stats"))
async def cmd_stats(message: Message, ctx: AppContext, command: CommandObject | None = None) -> None:
    if not await require_admin(message, ctx):
        return
    args = (command.args or "").strip().casefold() if command else ""
    if args not in {"", "details"}:
        await message.answer("Используйте /stats или /stats details.")
        return
    report = await ctx.db.daily_statistics()
    for part in chunks(stats_text(report, ctx.config, ctx.prices, details=bool(args))):
        await message.answer(part, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.message(Command("status"))
async def cmd_status(message: Message, ctx: AppContext) -> None:
    if is_private_chat(message):
        user_id = message.from_user.id if message.from_user else None
        is_admin = await ctx.db.is_admin(user_id)
        allowed = ctx.config.allow_private_transcription_for_admins if is_admin else await ctx.db.private_user_allowed(user_id)
        short=''
        if user_id and not getattr(message.from_user,'is_bot',False):
            try:
                await ctx.db.touch_money_user(user_id)
                balance=await ctx.db.money_balance('user',user_id)
                short=f"\nДоступно: {money_amount_text(balance['free_atoms']+balance['extra_atoms'])}; в резерве: {money_amount_text(balance['held_atoms'])}. /balance — история."
            except MoneyError:
                short='\nБаланс временно недоступен.'
        await message.answer(f"Личный чат. Администратор: {'да' if is_admin else 'нет'}. "
                             f"Распознавание: {'разрешено' if allowed else 'запрещено'}."+short)
        return
    await ctx.db.ensure_group(message.chat.id, message.chat.title, message.chat.username, ctx.config.default_model)
    group = await ctx.db.get_group(message.chat.id)
    budget_text='Групповой месячный бюджет ещё не открыт.'
    if group:
        try:
            balance=await ctx.db.money_balance('group',message.chat.id)
            available=balance['free_atoms']+balance['extra_atoms']
            budget_text=f"Бюджет авто: {money_amount_text(available)}; в резерве: {money_amount_text(balance['held_atoms'])}.\nСледующее начисление: {money_date(balance['period_end'])}."
            if group.auto_enabled:
                model=ctx.config.model(group.default_model if group.default_model in ctx.config.models else None)
                estimate=ctx.prices.estimate_audio(model.provider_model,ctx.config.max_audio_seconds+1) if ctx.prices else None
                if available==0:budget_text+='\nАвто приостановлено бюджетом; настройка остаётся включённой.'
                elif not estimate or not estimate.available:budget_text+='\nАвто ожидает проверенную стоимость модели.'
                elif available<to_atoms(estimate.max_rub,rub=True):budget_text+='\nНедостаточно групповых средств для предварительного резерва.'
                elif await (await ctx.db.db.execute('SELECT 1 FROM frozen_models WHERE provider_model=?',(model.provider_model,))).fetchone():budget_text+='\nАвто ожидает проверки стоимости модели.'
                elif to_atoms(ctx.config.money.global_daily_rub,rub=True)==0:budget_text+='\nАвто ожидает открытия общего денежного лимита бота.'
        except MoneyError:
            pass
    await message.answer(
        f"Статус группы: {group.status if group else 'unknown'}\n"
        f"Авто-режим: {'включён' if group and group.auto_enabled else 'выключен'}\n"
        f"Модель: {(group.default_model if group and group.default_model else ctx.config.default_model)}\n"
        f"Одноразовых распознаваний осталось: {group.remaining_jobs if group else 0}\n"+budget_text
    )


@router.message(Command("model"))
async def cmd_model(message: Message, command: CommandObject, ctx: AppContext, bot: Bot) -> None:
    args = (command.args or "").strip().split()
    if args and args[0] == "set":
        if len(args) < 2:
            await message.answer("Использование: /model set <alias>")
            return
        alias = args[1]
        if alias not in ctx.config.models:
            await message.answer(f"Неизвестная модель: {alias}. Напишите /model для списка.")
            return
        if is_private_chat(message):
            if not await require_admin(message, ctx):
                return
            # For private chat this only validates; there is no per-user setting in MVP.
            await message.answer(f"Модель {alias} существует. В личке используйте /tr {alias} как разовый выбор.")
            return
        if not await check_access_for_transcription(message, ctx, bot):
            return
        await ctx.db.set_group_model(message.chat.id, alias)
        await message.answer(f"Модель для группы: {alias}")
        return

    if is_group_chat(message):
        group = await ctx.db.get_group(message.chat.id)
        current = group.default_model if group and group.default_model else ctx.config.default_model
    else:
        current = ctx.config.default_model
    lines = [f"Текущая модель: {current}", "", "Доступные модели:"]
    for alias, model in ctx.config.models.items():
        estimate = (ctx.prices.estimate_audio(model.provider_model, ctx.config.max_audio_seconds + 1)
                    if ctx.prices else Estimate("unavailable"))
        tariff = (f"предварительно до {estimate.max_rub} ₽ / {estimate.bazariki} Б за предел {ctx.config.max_audio_seconds + 1} с"
                  if estimate.available else f"цена/ограничение недоступны: {estimate.status}")
        details = ctx.prices.model_summary(model.provider_model) if ctx.prices else "каталог недоступен"
        lines.append(f"- {alias}: {model.provider_model} — {model.description}; {tariff}; {details}")
    await message.answer("\n".join(lines))


@router.message(Command("requests"))
async def cmd_requests(message: Message, ctx: AppContext, state: FSMContext) -> None:
    if await require_admin(message, ctx):
        await state.clear()
        await show_page(message, ctx, "requests", 0)


@router.message(Command("groups"))
async def cmd_groups(message: Message, ctx: AppContext, state: FSMContext) -> None:
    if await require_admin(message, ctx):
        await state.clear()
        await show_page(message, ctx, "group", 0)


@router.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject, ctx: AppContext) -> None:
    if not await require_admin(message, ctx):
        return
    try:
        chat_id = int((command.args or "").strip())
    except ValueError:
        await message.answer("Откройте /access → Группы → карточка → Отозвать доступ.")
        return
    row = await ctx.db.access_subject("group", chat_id)
    if not row:
        await message.answer("Группа не найдена.")
        return
    await message.answer(f"Отозвать доступ группы {(row['title'] or 'Без названия')[:200]}?",
        reply_markup=keyboard([[('Подтвердить', f"acc:apply:group:{chat_id}:{row['revision']}:revoke")],
                               [('Отмена', f'acc:card:group:{chat_id}')]]))


@router.message(Command("auto_on"))
async def cmd_auto_on(message: Message, ctx: AppContext, bot: Bot) -> None:
    if not is_group_chat(message):
        await message.answer("/auto_on имеет смысл только в группе.")
        return
    if not await check_access_for_transcription(message, ctx, bot):
        return
    if not await ctx.db.set_group_auto(message.chat.id, True):
        await message.answer("Автоматический режим требует постоянного разрешения группы.")
        return
    await message.answer("Авто-распознавание новых голосовых сообщений включено.")


@router.message(Command("auto_off"))
async def cmd_auto_off(message: Message, ctx: AppContext, bot: Bot) -> None:
    if not is_group_chat(message):
        await message.answer("/auto_off имеет смысл только в группе.")
        return
    if not await check_access_for_transcription(message, ctx, bot):
        return
    await ctx.db.set_group_auto(message.chat.id, False)
    await message.answer("Авто-распознавание выключено.")


@router.message(Command("tr", "tr_raw"))
async def cmd_transcribe(message: Message, command: CommandObject, ctx: AppContext, bot: Bot) -> None:
    target = message.reply_to_message
    if not target or not target.voice:
        await message.answer("Используйте /tr в ответ на голосовое сообщение Telegram. Для аудиофайлов предусмотрена отдельная команда /trf и отдельное разрешение.")
        return
    if not await check_access_for_transcription(message, ctx, bot):
        return
    model_alias = await resolve_model_alias(message, command, ctx)
    if model_alias is None:
        voice_rejection("model", "unknown_alias")
        await message.answer("Неизвестная модель. Уточните её имя перед повторным запросом.")
        return
    if command and command.command == 'tr_raw':
        await transcribe_message_media(message, target, ctx, bot, model_alias, raw=True)
    else:
        await transcribe_message_media(message, target, ctx, bot, model_alias)


@router.message(Command('trf'))
async def cmd_trf(message: Message, command: CommandObject, ctx: AppContext, bot: Bot) -> None:
    user=message.from_user
    if not user or user.is_bot or message.sender_chat is not None:
        await message.answer('Для /trf требуется достоверный пользователь Telegram.')
        return
    if not await ctx.db.extended_audio_allowed(user.id):
        await message.answer('Для /trf требуется отдельное личное разрешение администратора.')
        return
    if not await check_access_for_transcription(message,ctx,bot):return
    target=message.reply_to_message
    if target is None and is_private_chat(message) and extract_media(message,extended=True):target=message
    args=(command.args or '').strip()
    if args=='?':
        rows=[];buttons=[];tokens=[]
        media=extract_media(target,extended=True) if target else None
        voice_menu = media is not None and media.kind == 'voice'
        for alias,model in ctx.config.models.items():
            estimate=ctx.prices.estimate_audio(model.provider_model,ctx.config.max_audio_seconds+1) if ctx.prices else Estimate('unavailable')
            cached = voice_menu and await ctx.db.cached_transcript(media.file_unique_id, alias, model.provider_model)
            if voice_menu:
                label = alias if cached or estimate.available else f'{alias} (недоступна)'
            elif estimate.available:
                label = f'{alias}: до {estimate.max_rub:f} ₽'
            else:
                label = f'{alias}: стоимость недоступна ({estimate.status})'
            rows.append(label)
            if media is not None and (cached or estimate.available):
                token = await ctx.db.create_trf_choice(
                    user.id, message.chat.id, target.message_id, alias, media,
                    provider_model=model.provider_model, cache_only=bool(cached))
                tokens.append(token);buttons.append([(label,'trfm:'+token)])
        heading = ('Выбор модели для голосового сообщения' if voice_menu else
                   'Модели /trf. Предварительный резерв рассчитан на предельную длительность:')
        sent=await message.answer(heading+'\n'+'\n'.join(rows)+
                                  ('\nОтветьте командой /trf ? на аудио для выбора.' if target is None else ''),
                                  reply_markup=keyboard(buttons) if buttons else None)
        if tokens:await ctx.db.bind_trf_choice(tokens,sent.message_id)
        return
    if target is None or extract_media(target,extended=True) is None:
        await message.answer('Используйте /trf [модель] в ответ на voice, audio или документ с аудио. В личке можно добавить /trf в подпись файла.')
        return
    if args and args not in ctx.config.models:
        if target.voice:
            voice_rejection("model", "unknown_alias")
        await message.answer('Неизвестная модель. Доступные варианты: /trf ? в ответ на файл.')
        return
    alias=args or await resolve_model_alias(message,None,ctx)
    if alias is None:
        voice_rejection("model", "stale_group_alias")
        await message.answer("Неизвестная модель. Уточните её имя перед повторным запросом.")
        return
    await transcribe_message_media(message,target,ctx,bot,alias,extended=True)


@router.callback_query(F.data.startswith('trfm:'))
async def trf_model_choice(callback: CallbackQuery, ctx: AppContext, bot: Bot) -> None:
    if not isinstance(callback.message,Message) or callback.from_user.is_bot:
        await callback.answer('Кнопка недоступна.');return
    row=await ctx.db.consume_trf_choice(callback.data[5:],callback.from_user.id,
                                       callback.message.chat.id,callback.message.message_id)
    if row is None:
        await callback.answer('Это чужая, использованная или просроченная кнопка.');return
    alias, target_id, media, provider_model, cache_only = row
    if alias not in ctx.config.models or ctx.config.model(alias).provider_model != provider_model:
        await callback.answer('Модель недоступна. Откройте новое меню.');return
    caller=callback.message.model_copy(update={'from_user':callback.from_user,'sender_chat':None})
    if not await check_access_for_transcription(caller,ctx,bot):
        await callback.answer('Доступ недоступен.');return
    await callback.answer()
    await transcribe_message_media(caller, SimpleNamespace(message_id=target_id), ctx, bot, alias,
                                   extended=True, media_ref=media, cache_only=cache_only)


@router.message(F.voice)
async def media_auto_or_private(message: Message, ctx: AppContext, bot: Bot) -> None:
    if not message.voice:
        return
    if is_private_chat(message):
        if not await check_access_for_transcription(message, ctx, bot):
            return
        model_alias = ctx.config.default_model
        await transcribe_message_media(message, message, ctx, bot, model_alias)
        return

    if is_group_chat(message):
        group = await ctx.db.get_group(message.chat.id)
        if not group or not group.auto_enabled or group.status != "approved":
            return
        model_alias = group.default_model or ctx.config.default_model
        await transcribe_message_media(message, message, ctx, bot, model_alias, require_auto=True)


@router.my_chat_member()
async def my_chat_member_update(event: ChatMemberUpdated, ctx: AppContext, bot: Bot) -> None:
    chat = event.chat
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return
    new_status = event.new_chat_member.status
    if new_status not in {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}:
        return

    await ctx.db.ensure_group(chat.id, chat.title, chat.username, ctx.config.default_model)
    req = await ctx.db.create_or_get_pending_request(
        chat_id=chat.id,
        chat_title=chat.title,
        requester_user_id=event.from_user.id if event.from_user else None,
        requester_username=event.from_user.username if event.from_user else None,
        reason="Бот добавлен в группу",
        cooldown=ctx.config.admin_notify_cooldown_seconds,
    )
    await notify_admins(bot, ctx, req)
    if req:
        with contextlib.suppress(Exception):
            await bot.send_message(chat.id, "Бот добавлен. Группа ожидает разрешения администратора бота.")


async def legacy_decision(callback: CallbackQuery, ctx: AppContext, bot: Bot, decision: str):
    if not await admin_callback(callback, ctx):
        return
    request_id = (callback.data or "").split(":", 1)[1]
    req = await ctx.db.decide_request(request_id, decision, callback.from_user.id, ctx.config.one_time_approval_jobs)
    if not req:
        await callback.answer("Заявка уже обработана или устарела.", show_alert=True)
        return
    await callback.answer("Решение сохранено.")
    await notify_access_result(bot, req.chat_id, "Доступ группы отклонён." if decision == "reject" else
                               "Доступ группы разрешён однократно." if decision == "approve_once" else
                               "Доступ группы разрешён постоянно. Автоматический режим включается отдельно.")
    await remove_decision_buttons(callback.message)
    await callback.message.answer("Решение сохранено. Управление доступом: /access.")


@router.callback_query(F.data.startswith("ap1:"))
async def cb_approve_once(callback: CallbackQuery, ctx: AppContext, bot: Bot) -> None:
    await legacy_decision(callback, ctx, bot, "approve_once")


@router.callback_query(F.data.startswith("apf:"))
async def cb_approve_forever(callback: CallbackQuery, ctx: AppContext, bot: Bot) -> None:
    await legacy_decision(callback, ctx, bot, "approve_forever")


@router.callback_query(F.data.startswith("rej:"))
async def cb_reject(callback: CallbackQuery, ctx: AppContext, bot: Bot) -> None:
    await legacy_decision(callback, ctx, bot, "reject")
