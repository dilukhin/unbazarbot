from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import pwd
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import time
from unittest.mock import patch

import pytest

from scripts import update_bot
from scripts.update_controller import (
    Controller, Server, Settings, SocketHandler, guard, service_snapshot,
)
from voicebot.update_protocol import UpdateError, request


OLD, NEW, OTHER = 'a' * 40, 'b' * 40, 'c' * 40
CLI = Path(__file__).resolve().parents[1] / 'scripts/unbazarbotctl'


class Rig:
    def __init__(self, root):
        self.state = root / 'state'
        self.runtime = root / 'run'
        self.state.mkdir()
        self.runtime.mkdir()
        self.settings = Settings(root/'source', root/'current', root/'releases', root/'config',
                                 root/'env', root/'bot.sqlite3', root/'backups', frozenset({10}),
                                 root/'telegram-token')
        self.notifications = []
        self.controller = Controller(self.settings, self.state, self.runtime,
                                     notify=lambda *args: self.notifications.append(args[1:]))
        self.controller.fetch_main = lambda: NEW
        self.controller.snapshot = self.snapshot
        self.selected = OLD
        self.running = OLD

    def snapshot(self):
        return {'state': 'active' if self.running else 'inactive', 'pid': 42 if self.running else 0,
                'running': self.running, 'selected': self.selected}

    def offer(self, identity=(None, None, None)):
        with patch('scripts.update_bot.run', return_value='VERSION = "2.0.0"'):
            return self.controller.proposal(identity)

    def call(self, action, **fields):
        return self.controller.dispatch({'protocol': 1, 'action': action, **fields})

    def approve(self):
        return self.call('confirm', id=self.offer()['offer'])


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_already_running_and_refusal_on_link_mismatch(rig):
    rig.running = rig.selected = NEW
    assert rig.offer()['operation']['phase'] == 'already'
    assert rig.call('history') == []
    rig.running = OLD
    with pytest.raises(UpdateError, match='расходится с current'):
        rig.offer()


def test_confirmation_binds_identity_expiry_and_deduplicates_both_sources(rig):
    terminal = rig.offer()['offer']
    telegram = rig.offer((10, 10, 123))['offer']
    other = rig.offer((10, 10, 124))['offer']
    with pytest.raises(UpdateError, match='личном чате'):
        rig.call('confirm', id=telegram, owner=10, chat=-10, message=123)
    with pytest.raises(UpdateError, match='недоступно'):
        rig.call('confirm', id=telegram, owner=10, chat=10, message=124)
    with pytest.raises(UpdateError, match='личном чате'):
        rig.call('confirm', id=telegram, owner=11, chat=11, message=123)
    with pytest.raises(UpdateError, match='неизвестные поля'):
        rig.call('confirm', id=terminal, service='unrelated.service')
    with rig.controller.journal.transaction() as db:
        db.execute('UPDATE offers SET expires=? WHERE id=?', (time.time() - 1, other))
    assert rig.call('confirm', id=other, owner=10, chat=10, message=124)['phase'] == 'expired'

    with ThreadPoolExecutor(2) as pool:
        cli = pool.submit(rig.call, 'confirm', id=terminal)
        chat = pool.submit(rig.call, 'confirm', id=telegram, owner=10, chat=10, message=123)
        operation = cli.result()
        assert chat.result()['id'] == operation['id']
    assert rig.call('confirm', id=terminal)['id'] == operation['id']
    assert len(rig.call('history')) == 1


def test_cancel_conflict_and_stale_main_never_apply(rig):
    cancelled = rig.offer()['offer']
    assert rig.call('cancel', id=cancelled)['phase'] == 'cancelled'
    assert rig.call('confirm', id=cancelled)['phase'] == 'cancelled'
    first = rig.offer()['offer']
    rig.controller.fetch_main = lambda: OTHER
    second = rig.offer()['offer']
    accepted = rig.call('confirm', id=first)
    with pytest.raises(UpdateError, match='другой ревизии'):
        rig.call('confirm', id=second)
    with patch('scripts.update_bot.prepare') as prepare:
        result = rig.controller.execute(accepted)
    prepare.assert_not_called()
    assert result['phase'] == 'stale'
    assert rig.running == OLD


def test_preparation_failure_and_executor_restart_are_not_replayed(rig):
    accepted = rig.approve()
    with patch('scripts.update_bot.prepare', side_effect=OSError), patch('scripts.update_bot.apply') as apply:
        assert rig.controller.execute(accepted)['phase'] == 'failed'
    apply.assert_not_called()
    rig.running = rig.selected = OLD
    next_attempt = rig.approve()
    rig.controller.journal.update(next_attempt['id'], phase='switching', start_attempted=True)
    rig.running = rig.selected = NEW
    assert guard(rig.state, rig.runtime) == 1
    restarted = Controller(rig.settings, rig.state, rig.runtime)
    restarted.snapshot = rig.snapshot
    with patch('scripts.update_controller.bot_ctl') as ctl:
        result = restarted.reconcile()
    ctl.assert_called_once_with('stop')
    assert result['phase'] == 'recovery'
    assert restarted.dispatch({'protocol': 1, 'action': 'status'})['operation']['id'] == next_attempt['id']
    assert guard(rig.state, rig.runtime) == 1


def test_real_cli_uses_socket_and_accepted_job_outlives_disconnected_client(rig):
    # Keep the path below the Linux sockaddr_un limit on long CI checkout paths.
    try:
        with socket.socket(socket.AF_UNIX):
            pass
    except PermissionError:
        if os.getenv('GITHUB_ACTIONS') == 'true':
            raise
        pytest.skip('This environment denies AF_UNIX sockets')
    with tempfile.TemporaryDirectory(prefix='ub-socket-') as folder:
        path = str(Path(folder) / 'update.sock')
        with Server(path, SocketHandler) as server:
            server.controller = rig.controller
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            env = {**os.environ, 'UNBAZARBOT_UPDATE_SOCKET': path}
            try:
                def cli(action, answer=None):
                    return subprocess.run([sys.executable, CLI, action], input=answer,
                                          capture_output=True, text=True, timeout=10, env=env)
                with patch('scripts.update_bot.run', return_value='Выпуск для стенда'):
                    cancelled = cli('update', 'нет\n')
                    assert cancelled.returncode == 0
                    assert cancelled.stdout.count('Обновить?') == 1
                    assert 'Обновление отменено' in cancelled.stdout
                    assert request(path, 'history') == []
                    offer = request(path, 'propose')
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(path)
                    client.sendall(f'{{"protocol":1,"action":"confirm","id":"{offer["offer"]}"}}\n'.encode())
                assert rig.controller.ready.wait(timeout=5)
                operation = request(path, 'operation', id=offer['offer'])
                assert operation['phase'] == 'queued'
                assert 'Заявка принята' in cli('status').stdout
                rig.controller.journal.update(operation['id'], phase='failed')
                assert NEW in cli('history').stdout
            finally:
                server.shutdown()
                worker.join()


@pytest.mark.parametrize('failure', [None, 'before_start', 'after_start'])
def test_apply_keeps_wal_and_distinguishes_start_failures(rig, failure):
    settings = rig.settings
    settings.releases.mkdir(mode=0o700)
    for revision in (OLD, NEW):
        release = settings.releases / revision
        release.mkdir()
        (release/'REVISION').write_text(revision)
    candidate = settings.releases / NEW
    (candidate/'.ready').write_text(json.dumps({'revision': NEW, 'files': update_bot.code_hashes(candidate)}))
    settings.current.symlink_to(settings.releases / OLD)
    settings.config.touch(mode=0o600)
    settings.env_file.write_text(f'CONFIG_PATH={settings.config}\nDB_PATH={settings.database}\n')
    settings.env_file.chmod(0o600)

    def snapshot():
        rig.selected = settings.current.resolve().name
        return rig.snapshot()

    rig.controller.snapshot = snapshot
    starts = []
    with closing(sqlite3.connect(settings.database)) as writer:
        settings.database.chmod(0o600)
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE updates (value)')
        writer.execute('INSERT INTO updates VALUES (1)')
        writer.commit()

        def command(args, **kwargs):
            if 'stop' in args:
                rig.running = None
            elif 'start' in args:
                assert guard(rig.state, rig.runtime) == 0
                assert guard(rig.state, rig.runtime) == 1
                rig.running = settings.current.resolve().name
                starts.append(rig.running)
                if failure == 'after_start':
                    writer.execute('INSERT INTO updates VALUES (2)')
                    writer.commit()
                    raise RuntimeError('service failure')
            for prop, value in {
                'WorkingDirectory': str(settings.current),
                'ExecStart': (f'path={settings.current}/.venv/bin/python ; argv[]={settings.current}/.venv/bin/python '
                              f'{settings.current}/bot.py ;'),
                'EnvironmentFiles': str(settings.env_file) + ' (ignore_errors=no)',
                'KillMode': 'control-group', 'ActiveState': 'active' if rig.running else 'inactive',
                'User': pwd.getpwuid(os.geteuid()).pw_name, 'NoNewPrivileges': 'yes',
                'ExecCondition': '/opt/unbazarbot-controller/scripts/update_controller.py guard ; ignore_errors=no',
                'NRestarts': '0',
            }.items():
                if '--property=' + prop in args:
                    return value
            return 'active' if 'is-active' in args else ''

        accepted = rig.approve()
        original_tariff_backup = update_bot.backup_tariffs

        def tariff_backup(*args):
            if failure == 'before_start':
                raise OSError('simulated backup failure')
            original_tariff_backup(*args)

        with patch('scripts.update_bot.prepare', return_value=candidate), \
             patch('scripts.update_bot.main_revision', return_value=NEW), \
             patch('scripts.update_bot.run', side_effect=command), \
             patch('scripts.update_bot.backup_tariffs', side_effect=tariff_backup), \
             patch('scripts.update_bot.time.sleep'):
            result = rig.controller.execute(accepted)
        assert result['phase'] == {None: 'succeeded', 'before_start': 'failed', 'after_start': 'recovery'}[failure]
        assert result['database_backup']
        assert bool(result['start_attempted']) == (failure != 'before_start')
        with closing(sqlite3.connect(Path(result['backup'])/'bot.sqlite3')) as backup:
            assert backup.execute('PRAGMA quick_check').fetchone() == ('ok',)
            assert backup.execute('SELECT value FROM updates').fetchall() == [(1,)]
        assert writer.execute('SELECT count(*) FROM updates').fetchone()[0] == (2 if failure == 'after_start' else 1)
        assert settings.current.resolve().name == (OLD if failure else NEW)
        assert starts == ([OLD] if failure == 'before_start' else [NEW])
        assert rig.running == {None: NEW, 'before_start': OLD, 'after_start': None}[failure]


def test_snapshot_uses_process_cwd_when_current_points_elsewhere(rig):
    settings = rig.settings
    settings.releases.mkdir()
    for revision in (OLD, NEW):
        release = settings.releases / revision
        release.mkdir()
        (release/'REVISION').write_text(revision)
    settings.current.symlink_to(settings.releases / NEW)
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'],
                          cwd=settings.releases / OLD) as process:
        try:
            with patch('scripts.update_controller.bot_ctl', return_value=(
                f'ActiveState=active\nSubState=running\nMainPID={process.pid}\nNRestarts=0\n'
            )):
                result = service_snapshot(settings)
        finally:
            process.terminate()
    assert (result['running'], result['selected']) == (OLD, NEW)
