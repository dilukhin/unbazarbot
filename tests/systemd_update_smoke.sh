#!/usr/bin/env bash
# Intended for a disposable GitHub-hosted Linux runner. Uses synthetic releases.
set -euo pipefail

checkout=$1
python=$2
controller=/opt/unbazarbot-controller
account=ub-update-smoke
config=/etc/unbazarbot
bot_unit=/etc/systemd/system/unbazarbot.service
worker_unit=/etc/systemd/system/unbazarbot-update.service
guard_dir=/etc/systemd/system/unbazarbot.service.d
sudo_rule=/etc/sudoers.d/ub-update-smoke

for path in "$controller" "$config" "$bot_unit" "$worker_unit" "$guard_dir" "$sudo_rule" \
    /var/lib/unbazarbot-update /run/unbazarbot-update /var/lib/"$account"; do
    test ! -e "$path"
done
! getent passwd "$account"
id -u | grep -qx 0
useradd --create-home --home-dir /var/lib/"$account" "$account"
runtime=/var/lib/"$account"/runtime
cleanup() {
    result=$?
    if (( result != 0 )); then
        journalctl -u unbazarbot.service -u unbazarbot-update.service --no-pager -n 80 || true
    fi
    systemctl stop unbazarbot.service unbazarbot-update.service || true
    rm -rf -- "$bot_unit" "$worker_unit" "$guard_dir" "$config" "$controller" "$sudo_rule" \
        /var/lib/unbazarbot-update /run/unbazarbot-update
    systemctl daemon-reload
    userdel -r "$account"
}
trap cleanup EXIT

install -d -m 0755 "$controller" "$config" "$guard_dir"
cp -r "$checkout/scripts" "$checkout/voicebot" "$controller/"
"$python" -m venv "$controller/venv"
"$controller/venv/bin/python" -m pip install -q python-dotenv==1.2.4
sed "s/^User=.*/User=$account/" "$checkout/systemd/unbazarbot-update.service.example" > "$worker_unit"
cp "$checkout/systemd/unbazarbot-update-guard.conf.example" "$guard_dir/update.conf"
sed "s/^unbazarbot /$account /" "$checkout/systemd/unbazarbot-update.sudoers.example" > "$sudo_rule"
chmod 0440 "$sudo_rule"
visudo -cf "$sudo_rule"
cat > "$bot_unit" <<EOF
[Service]
Type=simple
User=$account
WorkingDirectory=$runtime/current
EnvironmentFile=$runtime/bot.env
ExecStart=$runtime/current/.venv/bin/python $runtime/current/bot.py
Restart=on-failure
RestartSec=1
TimeoutStopSec=10
KillMode=control-group
UMask=0077
EOF
cat > "$config/update.json" <<EOF
{"repo":"$runtime/source","current":"$runtime/current","releases":"$runtime/releases",
"config":"$runtime/config.yaml","env_file":"$runtime/bot.env","database":"$runtime/bot.sqlite3",
"backups":"$runtime/backups","owners":[],"notification_token_file":null}
EOF

as_bot() { runuser -u "$account" -- "$@"; }
ctl() { as_bot "$controller/scripts/unbazarbotctl" "$@"; }
as_bot /usr/bin/sudo -n -l /usr/bin/systemctl start unbazarbot.service
if as_bot /usr/bin/sudo -n -l /usr/bin/systemctl restart unbazarbot.service; then exit 1; fi
if as_bot /usr/bin/sudo -n -l /usr/bin/systemctl start different.service; then exit 1; fi

as_bot mkdir -m 0700 "$runtime"
as_bot bash -s -- "$runtime" "$python" <<'BASH'
set -euo pipefail
umask 077
cd "$1"
mkdir releases
git init -q -b main upstream
cd upstream
git config user.name Synthetic
git config user.email synthetic@example.invalid
mkdir scripts voicebot tests
cat > bot.py <<'PY'
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

assert 'NoNewPrivs:\t1' in Path('/proc/self/status').read_text()
if Path('fail-start').exists():
    with closing(sqlite3.connect(os.environ['DB_PATH'])) as db:
        db.execute('INSERT INTO events VALUES (2)')
        db.commit()
    time.sleep(2)
    raise SystemExit(1)
time.sleep(300)
PY
cat > scripts/maintenance.py <<'PY'
import argparse
from pathlib import Path
import sqlite3
import time

parser = argparse.ArgumentParser()
parser.add_argument('action')
parser.add_argument('--database', required=True)
parser.add_argument('--config')
parser.add_argument('--env-file')
args = parser.parse_args()
with sqlite3.connect(args.database) as db:
    assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
if args.action == 'trial' and Path('slow-prepare').exists():
    Path(args.database).with_name('preparing.marker').touch()
    time.sleep(90)
PY
printf 'def test_fixture():\n    assert True\n' > tests/test_fixture.py
printf "VERSION = '0.0.1'\n" > voicebot/version.py
printf 'pytest==9.1.1\n' > requirements.lock
git add .
git commit -qm 'Исходный выпуск для стенда'
revision=$(git rev-parse HEAD)
release=../releases/$revision
mkdir -m 0700 "$release"
git archive HEAD | tar -x -C "$release"
printf '%s\n' "$revision" > "$release/REVISION"
"$2" -m venv "$release/.venv"
cd ..
ln -s "releases/$revision" current
git clone -q "$1/upstream" source
git -C source remote set-url origin https://github.com/dilukhin/unbazarbot.git
git -C source config "url.file://$1/upstream.insteadOf" https://github.com/dilukhin/unbazarbot.git
printf 'synthetic\n' > config.yaml
printf 'CONFIG_PATH=%s/config.yaml\nDB_PATH=%s/bot.sqlite3\n' "$1" "$1" > bot.env
"$2" - <<'PY'
import sqlite3
with sqlite3.connect('bot.sqlite3') as db:
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE events (value INTEGER)')
    db.execute('INSERT INTO events VALUES (1)')
PY
BASH

systemctl daemon-reload
systemctl start unbazarbot-update.service
for _ in {1..20}; do
    if test -S /run/unbazarbot-update/control.sock; then break; fi
    sleep 1
done
systemctl start unbazarbot.service
old=$(<"$runtime/current/REVISION")
pid=$(systemctl show --property=MainPID --value unbazarbot.service)
ctl status | grep -F "Работает: $old"
ctl update | grep -F 'Перезапуска не было'
test "$pid" = "$(systemctl show --property=MainPID --value unbazarbot.service)"

new_release() {
    as_bot git -C "$runtime/upstream" commit -q -m "$1" --allow-empty
    as_bot git -C "$runtime/upstream" rev-parse HEAD
}
good=$(new_release 'Проверка обновления')
printf 'нет\n' | ctl update | grep -F 'Обновление отменено'
test "$pid" = "$(systemctl show --property=MainPID --value unbazarbot.service)"

# Disconnect the CLI immediately after the durable acceptance reply.
as_bot "$controller/venv/bin/python" - "$controller" <<'PY'
import os
from pathlib import Path
import signal
import subprocess
import sys

with subprocess.Popen([Path(sys.argv[1])/'scripts/unbazarbotctl', 'update'],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      text=True, start_new_session=True) as client:
    client.stdin.write('да\n')
    client.stdin.flush()
    while True:
        line = client.stdout.readline()
        if not line:
            raise SystemExit('CLI did not confirm the request')
        if 'Заявка принята' in line:
            os.killpg(client.pid, signal.SIGHUP)
            break
PY

# Wait through the same operation without creating or confirming a second job.
ctl update | grep -E 'Выпуск запущен|Перезапуска не было'
ctl status | grep -F "Работает: $good"
test "$good" = "$(<"$runtime/current/REVISION")"
test "$pid" != "$(systemctl show --property=MainPID --value unbazarbot.service)"

# Interrupt the executor's cgroup during preparation and check reconciliation.
good_pid=$(systemctl show --property=MainPID --value unbazarbot.service)
as_bot touch "$runtime/upstream/slow-prepare"
as_bot git -C "$runtime/upstream" add slow-prepare
interrupted=$(new_release 'Прерывание подготовки')
printf 'да\n' | ctl update > "$runtime/interrupted.out" &
waiting_cli=$!
for _ in {1..120}; do
    if test -f "$runtime/preparing.marker"; then break; fi
    sleep 1
done
test -f "$runtime/preparing.marker"
systemctl restart unbazarbot-update.service
wait "$waiting_cli" || true
for _ in {1..25}; do
    if test -S /run/unbazarbot-update/control.sock         && ctl status | grep -F 'Исполнитель был прерван'; then break; fi
    sleep 1
done
ctl status | grep -F 'Исполнитель был прерван'
test "$good_pid" = "$(systemctl show --property=MainPID --value unbazarbot.service)"
as_bot git -C "$runtime/upstream" rm -q slow-prepare

# An unreadable-as-private tariff marker fails after SQLite backup, before start.
before=$(new_release 'Сбой перед запуском')
as_bot touch "$runtime/routerai-prices.json.paused"
as_bot chmod 0644 "$runtime/routerai-prices.json.paused"
set +e
result=$(printf 'да\n' | ctl update)
status=$?
set -e
test "$status" -eq 1
grep -F 'Прежний выпуск работает' <<< "$result"
ctl status | grep -F "Работает: $good"
as_bot rm "$runtime/routerai-prices.json.paused"

# The next candidate writes a new row after startup and then crashes.
as_bot touch "$runtime/upstream/fail-start"
as_bot git -C "$runtime/upstream" add fail-start
after=$(new_release 'Сбой после запуска')
set +e
result=$(printf 'да\n' | ctl update)
status=$?
set -e
test "$status" -eq 1
grep -F 'Требуется ручное восстановление' <<< "$result"
test "$good" = "$(<"$runtime/current/REVISION")"
! systemctl is-active --quiet unbazarbot.service
systemctl start unbazarbot.service
! systemctl is-active --quiet unbazarbot.service
systemctl restart unbazarbot-update.service
for _ in {1..20}; do
    if test -S /run/unbazarbot-update/control.sock; then break; fi
    sleep 1
done
ctl history | grep -F "$after"

as_bot "$controller/venv/bin/python" - "$runtime" "$good" "$interrupted" "$before" "$after" <<'PY'
from pathlib import Path
import sqlite3
import sys

runtime = Path(sys.argv[1])
with sqlite3.connect('/var/lib/unbazarbot-update/operations.sqlite3') as db:
    results = db.execute('''
        SELECT revision, phase, backup, database_backup, start_attempted
        FROM operations ORDER BY accepted''').fetchall()
assert [(r[0], r[1], r[3], r[4]) for r in results] == [
    (sys.argv[2], 'succeeded', 1, 1), (sys.argv[3], 'failed', 0, 0),
    (sys.argv[4], 'failed', 1, 0), (sys.argv[5], 'recovery', 1, 1)]
for _, _, backup, database_backup, _ in results:
    if not database_backup:
        continue
    with sqlite3.connect(Path(backup) / 'bot.sqlite3') as db:
        assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
        assert db.execute('SELECT value FROM events').fetchall() == [(1,)]
with sqlite3.connect(runtime / 'bot.sqlite3') as db:
    assert db.execute('SELECT value FROM events ORDER BY value').fetchall() == [(1,), (2,)]
PY
printf '%s\n' 'Systemd, narrow sudo, independent CLI and SQLite acceptance passed.'
