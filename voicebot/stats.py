"""Private daily usage summary and optional operator details."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext

from .money import ATOMS_PER_RUB, to_atoms
from .money_text import tariff_status


@dataclass(frozen=True)
class DailyStatistics:
    at: datetime
    rows: list[dict]
    states: dict[str, int]
    frozen: list[str]
    used_atoms: int | None


def rub(value):
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",") + " ₽"


def duration(seconds):
    minutes, rest = divmod(seconds, 60)
    if not minutes:
        return f"{rest} с"
    return f"{minutes} мин {rest} с" if rest else f"{minutes} мин"


def stats_text(report, config, prices, *, details=False):
    rows, states = report.rows, report.states
    budget = config.budget
    calls = sum(r["calls"] for r in rows)
    seconds = sum(r["seconds"] for r in rows)
    with localcontext() as context:
        context.prec = 500
        exact = sum((r["known_cost_rub"] for r in rows), Decimal(0))
    limit = config.money.global_daily_rub
    lines = [
        f"За {report.at:%d.%m.%Y} UTC · сброс в 03:00 МСК",
        f"Попыток распознавания: {calls}",
        f"Учтено аудио: {duration(seconds)} из {budget.daily_minutes_total} мин",
        "",
        f"Подтверждённый расход: {rub(exact)}",
        f"Суточный лимит бота: {rub(limit)}",
    ]
    if report.used_atoms is None:
        lines.append("Расходы приостановлены до проверки перерасхода.")
    else:
        left = max(0, to_atoms(limit, rub=True) - report.used_atoms)
        lines.append(f"Остаток с учётом резервов: {rub(Decimal(left) / ATOMS_PER_RUB)}")

    pending = sum(states.get(key, 0) for key in ("reserved", "sending", "reported"))
    lines += ["", f"В обработке: {pending}",
              f"Стоимость неизвестна: {states.get('unknown', 0)}",
              f"Расхождения: {states.get('mismatch', 0)} · Перерасходы: {states.get('overrun', 0)}"]
    if report.frozen:
        lines.append("Приостановлены модели: " + ", ".join(report.frozen))

    status = prices.status() if prices else "unavailable"
    if status == "unsafe":
        lines.append("Новые запросы на паузе.")
    else:
        lines.append("Каталог тарифов: " + tariff_status(status))
    if prices and prices.last_error:
        lines.append("Ошибка чтения или обновления тарифов.")
    if prices and status == "available":
        estimate = prices.estimate_audio(config.model().provider_model, config.max_audio_seconds + 1)
        if not estimate.available:
            lines.append("Для основной модели нет безопасной оценки.")

    legacy = sum(r["legacy_calls"] for r in rows)
    if legacy:
        approximate = sum(r["known_cost"] for r in rows)
        missing = sum(r["legacy_unknown"] for r in rows)
        lines += ["", "Прежний учёт за эти сутки (отдельно)",
                  f"Попыток: {legacy}, без полной стоимости: {missing}",
                  f"Оценка известных расходов: {rub(format(approximate, '.15g'))}"]

    if not details:
        return "\n".join(lines + ["", "/stats details — лимиты, тарифы и чаты"])

    lines += ["", "Ограничения",
              f"Минут в сутки на чат: {budget.daily_minutes_chat}, на человека: {budget.daily_minutes_user}",
              f"Запросов в минуту на чат: {budget.requests_per_minute_chat}, на человека: {budget.requests_per_minute_user}",
              f"Одновременных заданий: {budget.max_inflight}",
              "", prices.summary() if prices else "Каталог не подключён."]
    if rows:
        lines += ["", "По чатам и моделям"]
        for row in rows:
            lines.append(f"Чат {row['chat_id']} · {row['model_alias']} · попыток: {row['calls']}"
                         f" · {duration(row['seconds'])} · подтверждено {rub(row['known_cost_rub'])}")
    return "\n".join(lines)
