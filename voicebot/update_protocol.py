"""Общий локальный протокол служебного сокета. Только стандартная библиотека."""
import json
import re
import socket

PROTOCOL = 1
SOCKET = '/run/unbazarbot-update/control.sock'
MAX_REQUEST = 2048
MAX_RESPONSE = 128 * 1024
ACTIVE = ('queued', 'preparing', 'switching')
OUTCOMES = {
    'queued': 'Заявка принята',
    'preparing': 'Проверяю выпуск, бот продолжает работать',
    'switching': 'Переключаю',
    'succeeded': 'Выпуск запущен, служба и SQLite проверены. Проверьте ответ бота в Telegram.',
    'already': 'Этот выпуск уже работает. Перезапуска не было.',
    'cancelled': 'Обновление отменено.',
    'expired': 'Предложение устарело. Запросите новое.',
    'stale': 'Основная ветка изменилась. Проверьте новое предложение.',
    'failed': 'Новый выпуск не запущен. Прежний выпуск работает.',
    'recovery': 'Требуется ручное восстановление по инструкции. Рабочая база сохранена.',
    'recovered': 'Оператор подтвердил восстановление после сбоя.',
}
SHA = re.compile(r'[0-9a-f]{40}')
OP_ID = re.compile(r'[0-9a-f]{32}')


class UpdateError(Exception):
    pass


def request(path, action, **fields):
    payload = json.dumps({'protocol': PROTOCOL, 'action': action, **fields}).encode() + b'\n'
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(30)
            connection.connect(path)
            connection.sendall(payload)
            with connection.makefile('rb') as stream:
                response = stream.readline(MAX_RESPONSE + 1)
        if len(response) > MAX_RESPONSE or not response.endswith(b'\n'):
            raise ValueError()
        reply = json.loads(response)
        if reply['protocol'] != PROTOCOL:
            raise UpdateError('Несовместимый протокол. Проверьте установленный контроллер.')
        if reply.get('error'):
            raise UpdateError(reply['error'])
        return reply['result']
    except (OSError, ValueError, TypeError, KeyError):
        raise UpdateError('Контроллер обновления недоступен. Проверьте unbazarbot-update.service.') from None


def describe_operation(operation, *, private=False):
    lines = [OUTCOMES[operation['phase']], f"Заявка {operation['id']} · {operation['revision']}"]
    if operation.get('detail'):
        lines.append(operation['detail'])
    if private and operation.get('start_attempted'):
        lines.append('Запуск нового процесса: '
                     + ('подтверждён' if operation['start_observed'] else 'начат, результат не подтверждён'))
    if private and operation.get('backup'):
        suffix = ' (согласованная копия SQLite)' if operation['database_backup'] else ' (без подтверждённой копии SQLite)'
        lines.append('Копии: ' + operation['backup'] + suffix)
    return '\n'.join(lines)


def describe_status(status, *, private=False):
    service = status['service']
    lines = [f"Служба: {service['state']}",
             f"Работает: {service['running'] or 'ревизия не подтверждена'}"]
    if service.get('version'):
        lines.append('Версия: ' + service['version'])
    if service['selected'] != service['running'] or not service['running']:
        lines.append(f"Выбрано ссылкой current: {service['selected'] or 'ревизия не подтверждена'}")
    if status['operation']:
        lines.append(describe_operation(status['operation'], private=private))
    return '\n'.join(lines)


def describe_offer(offer):
    previous = offer['previous_version'] or 'версия неизвестна'
    version = offer['version'] or 'версия неизвестна'
    return (f"Работает: {previous} · {offer['previous']}\n"
            f"Предлагается: {version} · {offer['revision']}\n"
            f"{offer['summary']}\nМиграция БД: для выпуска нет подтверждённых сведений.")
