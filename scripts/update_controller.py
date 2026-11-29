"""Служба обновления: сохраняет заявки и управляет одним экземпляром бота."""
import argparse
import ast
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import socketserver
import sqlite3
import sys
from threading import Event, Lock, Thread
import time
import urllib.request
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts import update_bot
from scripts.maintenance import private_file
from voicebot.runtime import InstanceLock
from voicebot.update_protocol import (
    ACTIVE, MAX_REQUEST, OP_ID, PROTOCOL, SHA, UpdateError, describe_operation,
)

SERVICE = 'unbazarbot.service'
SETTINGS = '/etc/unbazarbot/update.json'
STATE = Path('/var/lib/unbazarbot-update')
RUNTIME = Path('/run/unbazarbot-update')
OFFER_TTL = 300
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    repo: Path
    current: Path
    releases: Path
    config: Path
    env_file: Path
    database: Path
    backups: Path
    owners: frozenset
    notification_token_file: Path | None

    @classmethod
    def load(cls, filename):
        data = json.loads(Path(filename).read_text(encoding='utf-8'))
        paths = ['repo', 'current', 'releases', 'config', 'env_file', 'database', 'backups']
        if set(data) != {*paths, 'owners', 'notification_token_file'}:
            raise ValueError('Проверьте поля конфигурации контроллера')
        values = {key: Path(data[key]) for key in paths}
        owners = data['owners']
        if (not isinstance(owners, list)
                or any(type(owner) is not int or not 0 < owner < 2**52 for owner in owners)):
            raise ValueError('Нужен явный список числовых Telegram ID владельцев')
        token_file = Path(data['notification_token_file']) if data['notification_token_file'] else None
        if any(not p.is_absolute() for p in values.values()) or (token_file and not token_file.is_absolute()):
            raise ValueError('Пути контроллера должны быть абсолютными')
        return cls(**values, owners=frozenset(owners), notification_token_file=token_file)


def bot_ctl(*args):
    command = ['/usr/bin/systemctl', *args, SERVICE]
    if args[0] in {'start', 'stop'}:
        command[:0] = ['/usr/bin/sudo', '-n']
    return update_bot.run(command, timeout=15 if args[0] == 'show' else 300).strip()


def release_revision(path, releases):
    try:
        if path.parent == releases and SHA.fullmatch(path.name):
            if (path / 'REVISION').read_text(encoding='utf-8').strip() == path.name:
                return path.name
    except (OSError, UnicodeError):
        pass
    return None


def service_snapshot(settings):
    properties = dict(line.split('=', 1) for line in bot_ctl(
        'show', '--property=ActiveState,SubState,MainPID,InvocationID,NRestarts').splitlines())
    releases = settings.releases.resolve()
    current = settings.current
    selected = release_revision(current.resolve(), releases) if current.is_symlink() else None
    pid = int(properties['MainPID'])
    running = None
    if pid and (properties['ActiveState'], properties['SubState']) == ('active', 'running'):
        try:
            running = release_revision(Path(os.readlink(f'/proc/{pid}/cwd')), releases)
        except OSError:
            pass
    return {'state': properties['ActiveState'], 'substate': properties['SubState'], 'pid': pid,
            'invocation': properties.get('InvocationID'), 'restarts': properties.get('NRestarts'),
            'running': running, 'selected': selected}


def version_from_source(source):
    try:
        tree = ast.parse(source)
        for statement in tree.body:
            if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                    and isinstance(statement.targets[0], ast.Name) and statement.targets[0].id == 'VERSION'
                    and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str)
                    and re.fullmatch(r'[0-9A-Za-z.+-]{1,32}', statement.value.value)):
                return statement.value.value
    except SyntaxError:
        pass
    return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY, revision TEXT NOT NULL, previous TEXT NOT NULL,
    expires REAL NOT NULL, owner INTEGER, chat INTEGER, message INTEGER,
    decision TEXT, operation_id TEXT
);
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY, revision TEXT NOT NULL, previous TEXT NOT NULL,
    accepted REAL NOT NULL, phase TEXT NOT NULL, updated REAL NOT NULL, detail TEXT,
    backup TEXT, database_backup INTEGER NOT NULL DEFAULT 0,
    start_attempted INTEGER NOT NULL DEFAULT 0, start_observed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS single_unresolved ON operations ((1))
    WHERE phase IN ('queued', 'preparing', 'switching', 'recovery');
"""


class Journal:
    def __init__(self, state):
        self.path = state / 'operations.sqlite3'
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            with db:
                yield db

    @staticmethod
    def operation(db, operation_id):
        row = db.execute('SELECT * FROM operations WHERE id=?', (operation_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def unresolved(db):
        row = db.execute("""SELECT * FROM operations
                            WHERE phase IN ('queued','preparing','switching','recovery')""").fetchone()
        return dict(row) if row else None

    def update(self, operation_id, **fields):
        fields['updated'] = time.time()
        with self.transaction() as db:
            db.execute('UPDATE operations SET ' + ','.join(f'{key}=?' for key in fields) + ' WHERE id=?',
                       (*fields.values(), operation_id))
            return self.operation(db, operation_id)


def telegram_edit(token_file, chat, message, text):
    private_file(token_file)
    token = token_file.read_text(encoding='utf-8').strip()
    if not re.fullmatch(r'[0-9]+:[a-zA-Z0-9_-]+', token):
        raise ValueError('Некорректный формат токена')
    body = json.dumps({'chat_id': chat, 'message_id': message, 'text': text,
                       'reply_markup': {'inline_keyboard': []}}).encode()
    request = urllib.request.Request(
        'https://api.telegram.org/bot' + token + '/editMessageText', data=body,
        headers={'Content-Type': 'application/json'})
    # Do not use proxy environment or follow redirects that could expose the token.
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(
            request, timeout=4) as response:
        if not json.load(response).get('ok'):
            raise ValueError('Telegram отклонил уведомление')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Controller:
    def __init__(self, settings, state, runtime, notify=telegram_edit):
        self.settings = settings
        self.journal = Journal(state)
        self.permit = runtime / 'start-permit'
        self.permit.unlink(missing_ok=True)
        self.ready = Event()
        self.fetch_lock = Lock()
        self.notify = notify

    def snapshot(self):
        return service_snapshot(self.settings)

    def fetch_main(self):
        return update_bot.main_revision(self.settings.repo, managed=True)

    def installed_version(self, revision):
        if revision is None:
            return None
        source = self.settings.releases / revision / 'voicebot/version.py'
        try:
            return version_from_source(source.read_text(encoding='utf-8'))
        except (OSError, UnicodeError):
            return None

    def proposal(self, identity):
        with self.fetch_lock:
            with self.journal.transaction() as db:
                existing = self.journal.unresolved(db)
            if existing:
                return {'operation': existing}
            snapshot = self.snapshot()
            previous = snapshot['running']
            if not previous or previous != snapshot['selected']:
                raise UpdateError('Запущенный выпуск не подтверждён или расходится с current. Проверьте status.')
            revision = self.fetch_main()
            if revision == previous:
                return {'operation': {'phase': 'already', 'revision': revision, 'id': '—'}}
            repo = self.settings.repo
            summary = update_bot.run(['git', '-C', repo, 'show', '-s', '--format=%s', revision], timeout=5)
            summary = ''.join(c for c in summary if c.isprintable()).strip()[:200]
            try:
                candidate_version = version_from_source(update_bot.run(
                    ['git', '-C', repo, 'show', revision + ':voicebot/version.py'], timeout=5))
            except RuntimeError:
                candidate_version = None
            offer = uuid4().hex
            now = time.time()
            with self.journal.transaction() as db:
                existing = self.journal.unresolved(db)
                if existing:
                    return {'operation': existing}
                db.execute('DELETE FROM offers WHERE decision IS NULL AND expires<=?', (now,))
                db.execute('INSERT INTO offers VALUES (?,?,?,?,?,?,?,NULL,NULL)',
                           (offer, revision, previous, now + OFFER_TTL, *identity))
            return {'offer': offer, 'previous': previous, 'revision': revision, 'summary': summary,
                    'previous_version': self.installed_version(previous), 'version': candidate_version}

    def decide(self, action, offer, identity):
        with self.journal.transaction() as db:
            row = db.execute('SELECT * FROM offers WHERE id=?', (offer,)).fetchone()
            if not row or tuple(row[key] for key in ('owner', 'chat', 'message')) != identity:
                raise UpdateError('Предложение недоступно. Запросите новое.')
            if row['operation_id']:
                return self.journal.operation(db, row['operation_id'])
            if row['decision'] or row['expires'] <= time.time() or action == 'cancel':
                outcome = row['decision'] or ('expired' if row['expires'] <= time.time() else 'cancelled')
                db.execute('UPDATE offers SET decision=? WHERE id=?', (outcome, offer))
                return {'id': offer, 'revision': row['revision'], 'phase': outcome}
            existing = self.journal.unresolved(db)
            if existing:
                if existing['phase'] == 'recovery':
                    raise UpdateError('Предыдущая заявка требует ручного восстановления.')
                if existing['revision'] != row['revision']:
                    raise UpdateError('Идёт обновление до другой ревизии. Проверьте status.')
                operation_id = existing['id']
            else:
                operation_id = offer
                now = time.time()
                db.execute("""INSERT INTO operations(id,revision,previous,accepted,phase,updated)
                              VALUES (?,?,?,?,'queued',?)""",
                           (operation_id, row['revision'], row['previous'], now, now))
            db.execute('UPDATE offers SET operation_id=? WHERE id=?', (operation_id, offer))
            operation = self.journal.operation(db, operation_id)
        self.ready.set()
        return operation

    def deliver(self, operation):
        token_file = self.settings.notification_token_file
        if not token_file:
            return
        with self.journal.transaction() as db:
            recipients = db.execute('SELECT DISTINCT owner,chat,message FROM offers WHERE operation_id=?',
                                    (operation['id'],)).fetchall()
        for owner, chat, message in recipients:
            if owner not in self.settings.owners or owner != chat:
                continue
            try:
                self.notify(token_file, chat, message, describe_operation(operation))
            except Exception:
                LOG.warning('Не удалось обновить сообщение Telegram для заявки %s', operation['id'])

    @contextmanager
    def permit_start(self, operation_id):
        self.permit.write_text(operation_id, encoding='ascii')
        try:
            yield
        finally:
            self.permit.unlink(missing_ok=True)

    def execute(self, operation):
        op_id = operation['id']
        args = argparse.Namespace(**vars(self.settings), revision=operation['revision'],
                                  service=SERVICE, sudo=True, managed=True)
        outcome, detail = 'succeeded', None

        def journal(**fields):
            updated = self.journal.update(op_id, **fields)
            if fields.get('phase') == 'switching':
                self.deliver(updated)

        try:
            args.releases.mkdir(parents=True, mode=0o700, exist_ok=True)
            with InstanceLock(args.releases.resolve() / '.update.lock'):
                with self.fetch_lock:
                    revision = self.fetch_main()
                if revision != args.revision:
                    raise update_bot.MainMoved()
                observed = self.snapshot()
                if observed['running'] == observed['selected'] == args.revision:
                    return self.journal.update(op_id, phase='already')
                if observed['running'] != observed['selected'] or observed['running'] != operation['previous']:
                    raise UpdateError('Исходный работающий выпуск изменился. Запросите новое предложение.')
                self.deliver(self.journal.update(op_id, phase='preparing'))
                release = update_bot.prepare(args, revision)
                update_bot.apply(args, release, journal=journal, inspect=self.snapshot,
                                 start_permit=lambda: self.permit_start(op_id))
                # The legacy procedure treats a selected link as a no-op.
                # Success requires a completed, observed start through this operation.
                with self.journal.transaction() as db:
                    if not self.journal.operation(db, op_id)['start_observed']:
                        raise UpdateError('Запуск кандидата этой заявкой не подтверждён.')
        except update_bot.MainMoved:
            outcome = 'stale'
        except Exception as exc:
            LOG.warning('Сбой выполнения заявки %s (%s)', op_id, type(exc).__name__)
            with self.journal.transaction() as db:
                attempt = self.journal.operation(db, op_id)
            outcome = self.failed_outcome(attempt)
            if isinstance(exc, UpdateError):
                detail = str(exc)
            elif attempt['phase'] == 'queued':
                detail = 'Проверьте связь с GitHub, рабочую копию и запущенный выпуск.'
            elif attempt['phase'] == 'preparing':
                detail = ('Проверьте подготовку выпуска, рабочие пути и совместимость SQLite. '
                          if outcome == 'failed' else 'Проверьте подготовку выпуска и фактическое состояние службы. ')
                detail += 'Сведения о сбое — в журнале контроллера.'
            else:
                detail = 'Сбой переключения. Проверьте status, history и журнал контроллера.'
        return self.journal.update(op_id, phase=outcome, detail=detail)

    def failed_outcome(self, operation):
        try:
            observed = self.snapshot()
            if not operation['start_attempted'] and observed['running'] == observed['selected'] == operation['previous']:
                return 'failed'
        except Exception:
            pass
        return 'recovery'

    def reconcile(self):
        with self.journal.transaction() as db:
            operation = self.journal.unresolved(db)
        if not operation or operation['phase'] not in ('preparing', 'switching'):
            return
        # No replay: the previous worker may have been killed between a systemd
        # action and recording its result. A pending start must be settled.
        if operation['start_attempted']:
            try:
                bot_ctl('stop')
            except Exception:
                LOG.error('Не удалось остановить службу после прерывания заявки %s', operation['id'])
        outcome = self.failed_outcome(operation)
        updated = self.journal.update(operation['id'], phase=outcome,
                                      detail='Исполнитель был прерван. Проверьте фактическое состояние службы.')
        return updated

    def work(self):
        recovered = self.reconcile()
        if recovered:
            self.deliver(recovered)
        while True:
            self.ready.clear()
            with self.journal.transaction() as db:
                operation = self.journal.unresolved(db)
            if operation and operation['phase'] == 'queued':
                self.deliver(self.execute(operation))
            else:
                self.ready.wait()

    def dispatch(self, data):
        if not isinstance(data, dict) or data.get('protocol') != PROTOCOL:
            raise UpdateError('Несовместимый протокол. Сверьте версию установленного контроллера.')
        action = data.get('action')
        if action not in ('propose', 'confirm', 'cancel', 'status', 'history', 'operation'):
            raise UpdateError('Неизвестное действие')
        fields = {'protocol', 'action'}
        identity = (None, None, None)
        if 'owner' in data or 'chat' in data or 'message' in data:
            fields.update(('owner', 'chat', 'message'))
            identity = tuple(data.get(key) for key in ('owner', 'chat', 'message'))
            owner, chat, message = identity
            if (any(type(value) is not int or not 0 < value < 2**52 for value in identity)
                    or owner != chat or owner not in self.settings.owners
                    or action not in ('propose','confirm','cancel','status')):
                raise UpdateError('Доступ только владельцу в личном чате')
        if action in ('confirm', 'cancel', 'operation'):
            fields.add('id')
            if not isinstance(data.get('id'), str) or not OP_ID.fullmatch(data['id']):
                raise UpdateError('Неверный идентификатор заявки')
        if set(data) != fields:
            raise UpdateError('Запрос содержит неизвестные поля')
        if action == 'propose':
            return self.proposal(identity)
        if action in ('confirm', 'cancel'):
            return self.decide(action, data['id'], identity)
        with self.journal.transaction() as db:
            if action == 'operation':
                return self.journal.operation(db, data['id'])
            if action == 'history':
                return [dict(row) for row in db.execute('SELECT * FROM operations ORDER BY accepted DESC LIMIT 20')]
            latest = self.journal.unresolved(db) or db.execute(
                'SELECT * FROM operations ORDER BY accepted DESC LIMIT 1').fetchone()
        service = self.snapshot()
        service['version'] = self.installed_version(service['running'])
        return {'service': service, 'operation': dict(latest) if latest else None}


class SocketHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            line = self.rfile.readline(MAX_REQUEST + 1)
            if len(line) > MAX_REQUEST or not line.endswith(b'\n'):
                return
            result = self.server.controller.dispatch(json.loads(line))
            payload = {'result': result}
        except UpdateError as exc:
            payload = {'error': str(exc)}
        except Exception as exc:
            LOG.warning('Ошибка локального запроса (%s)', type(exc).__name__)
            payload = {'error': 'Запрос не выполнен. Проверьте журнал службы обновления и status.'}
        try:
            self.wfile.write(json.dumps({'protocol': PROTOCOL, **payload}).encode() + b'\n')
        except OSError:
            pass  # The accepted operation is already committed.


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def guard(state, runtime):
    path = state / 'operations.sqlite3'
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        operation = Journal.unresolved(db)
    if not operation or operation['phase'] in ('queued', 'preparing'):
        return 0
    permit = runtime / 'start-permit'
    if operation['phase'] == 'switching':
        consumed = permit.with_name('start-permit-consumed')
        try:
            os.replace(permit, consumed)
            return int(consumed.read_text(encoding='ascii') != operation['id'])
        except FileNotFoundError:
            pass
        finally:
            consumed.unlink(missing_ok=True)
    return 1


def serve(settings, state, runtime):
    os.umask(0o077)
    with InstanceLock(state / 'executor.lock'):
        controller = Controller(settings, state, runtime)
        socket_path = runtime / 'control.sock'
        socket_path.unlink(missing_ok=True)
        with Server(str(socket_path), SocketHandler) as server:
            server.controller = controller
            Thread(target=server.serve_forever, daemon=True).start()
            controller.work()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('serve', 'guard'))
    parser.add_argument('--settings', default=SETTINGS)
    parser.add_argument('--state', type=Path, default=STATE)
    parser.add_argument('--runtime', type=Path, default=RUNTIME)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        if args.action == 'guard':
            return guard(args.state, args.runtime)
        serve(Settings.load(args.settings), args.state, args.runtime)
    except Exception as exc:
        LOG.error('Контроллер обновления остановлен (%s). Проверьте настройки и права.', type(exc).__name__)
        return 255 if args.action == 'guard' else 1


if __name__ == '__main__':
    raise SystemExit(main())
