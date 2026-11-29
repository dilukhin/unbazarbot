"""Подготовка и управляемое переключение выпуска на сервере Linux."""
import argparse
from datetime import datetime,timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from scripts.maintenance import backup_database,private_file
from voicebot.runtime import InstanceLock
from voicebot.release_contract import ensure_release_compatible, CONTRACT_FILE
from voicebot.runtime_paths import validate_tariff_path

ORIGINS={'https://github.com/dilukhin/unbazarbot.git','https://github.com/dilukhin/unbazarbot',
         'git@github.com:dilukhin/unbazarbot.git','ssh://git@github.com/dilukhin/unbazarbot.git'}


def run(args,*,cwd=None,binary=False,timeout=300):
    env={**os.environ,'GIT_TERMINAL_PROMPT':'0'}
    result=subprocess.run([str(arg) for arg in args],cwd=cwd,env=env,capture_output=True,
                          text=not binary,timeout=timeout)
    if result.returncode:
        raise RuntimeError('Операция '+str(args[0])+' не выполнена; вывод скрыт для защиты рабочих данных')
    return result.stdout


def main_revision(repo, *, managed=False):
    repo=repo.resolve()
    if not (repo/'.git').exists():
        raise ValueError('Нужна существующая рабочая копия Git')
    if Path(run(['git','-C',repo,'rev-parse','--show-toplevel']).strip()).resolve()!=repo:
        raise ValueError('Корень репозитория не совпадает')
    if run(['git','-C',repo,'config','--get','remote.origin.url']).strip() not in ORIGINS:
        raise ValueError('origin не соответствует dilukhin/unbazarbot')
    if managed:
        run(['git','-C',repo,'fetch','--quiet','--no-tags','origin','refs/heads/main'],timeout=20)
        revision=run(['git','-C',repo,'rev-parse','FETCH_HEAD^{commit}']).strip()
    else:
        run(['git','-C',repo,'fetch','--quiet','origin','main'])
        revision=run(['git','-C',repo,'rev-parse','refs/remotes/origin/main']).strip()
    if not re.fullmatch('[0-9a-f]{40}',revision):
        raise ValueError('Не удалось определить main')
    return revision


def extract_archive(data,release):
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive.getmembers():
            path=release/member.name
            if not path.resolve().is_relative_to(release.resolve()) or not (member.isfile() or member.isdir()):
                raise ValueError('Архив содержит небезопасный путь или ссылку')
            member.mode &= 0o777
        # Все элементы уже проверены, включая тип и конечный путь (Python 3.10).
        if hasattr(tarfile,'data_filter'):
            archive.extractall(release,filter='data')
        else:
            archive.extractall(release)


def external_runtime(args,release):
    from dotenv import dotenv_values
    for path in (args.config,args.env_file,args.database):
        private_file(path)
        if path.resolve().is_relative_to(release.resolve()) or path.resolve().is_relative_to(args.repo.resolve()):
            raise ValueError('Рабочие данные должны находиться вне выпуска и Git')
    values=dotenv_values(args.env_file)
    for key,path in (('CONFIG_PATH',args.config),('DB_PATH',args.database)):
        if not values.get(key) or not Path(values[key]).is_absolute() or Path(values[key]).resolve()!=path.resolve():
            raise ValueError('В рабочем .env нужны совпадающие абсолютные CONFIG_PATH и DB_PATH')
    validate_tariff_path(values.get('TARIFF_CACHE_PATH') or str(args.database.resolve().parent/'routerai-prices.json'),
        database=args.database, config=args.config, env_file=args.env_file,
        lock=values.get('LOCK_PATH'), application_roots=(args.repo,args.releases))


def code_hashes(release):
    result={}
    for path in release.rglob('*'):
        parts=path.relative_to(release).parts
        if path.is_file() and not any(part in {'.venv','__pycache__','.pytest_cache','.ready'} for part in parts):
            result[str(path.relative_to(release))]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def verify_prepared(release,revision):
    ready=release/'.ready'
    if not ready.is_file() or ready.is_symlink():
        raise ValueError('Выпуск не подготовлен')
    manifest=json.loads(ready.read_text())
    if manifest.get('revision')!=revision or manifest.get('files')!=code_hashes(release):
        raise ValueError('Подготовленный выпуск изменён')


def release_command(args, command, *, cwd=None):
    if getattr(args, 'managed', False):
        command = ['/usr/bin/setpriv', '--no-new-privs', '--', *command]
    return run(command, cwd=cwd) if cwd else run(command)


def prepare(args,revision):
    if args.revision!=revision:
        raise ValueError('Выбранный SHA должен совпадать с текущим origin/main; повторите check')
    releases=args.releases.resolve()
    releases.mkdir(parents=True,mode=0o700,exist_ok=True)
    if releases.stat().st_mode & 0o077:
        raise ValueError('Каталог выпусков должен быть закрыт для других пользователей')
    release=releases/revision
    external_runtime(args,release)
    if release.exists():
        ready=release/'.ready'
        if not ready.is_file():
            raise ValueError('Незавершённый выпуск уже существует; проверьте его отдельно')
        verify_prepared(release,revision)
        ensure_release_compatible(args.database,release)
    else:
        release.mkdir(mode=0o700)
        data=run(['git','-C',args.repo,'archive','--format=tar',revision],binary=True)
        extract_archive(data,release)
        # Inspect the candidate before executing any of its code or migrations.
        ensure_release_compatible(args.database,release)
        (release/'REVISION').write_text(revision+'\n')
        release_command(args,[sys.executable,'-m','venv',release/'.venv'])
        python=release/'.venv/bin/python'
        release_command(args,[python,'-m','pip','install','-r',release/'requirements.lock'])
        release_command(args,[python,'-m','compileall','-q','bot.py','voicebot','scripts','tests'],cwd=release)
        release_command(args,[python,'-m','pytest','-q'],cwd=release)
        (release/'.ready').write_text(json.dumps({'revision':revision,'files':code_hashes(release)}))
    python=release/'.venv/bin/python'
    if (release/CONTRACT_FILE).exists():
        release_command(args,[python,release/'scripts/media_doctor.py'],cwd=release)
    release_command(args,[python,release/'scripts/maintenance.py','trial','--config',args.config,
         '--database',args.database,'--env-file',args.env_file],cwd=release)
    return release


def switch_link(current,target):
    if not current.is_symlink():
        raise ValueError('current должен быть подготовленной символической ссылкой')
    temporary=current.with_name(current.name+'.switch-'+uuid.uuid4().hex)
    try:
        temporary.symlink_to(target,target_is_directory=True)
        os.replace(temporary,current)
        fd = os.open(current.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def private_copy(source,target):
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'wb') as dst,Path(source).open('rb') as src:
        shutil.copyfileobj(src,dst)


def backup_tariffs(args,backup):
    from dotenv import dotenv_values
    values=dotenv_values(args.env_file)
    cache=validate_tariff_path(
        values.get('TARIFF_CACHE_PATH') or str(args.database.resolve().parent/'routerai-prices.json'),
        database=args.database,config=args.config,env_file=args.env_file,lock=values.get('LOCK_PATH'))
    # Locks are process leases, not state. Preserve the last document and pause
    # marker after service stop; neither is restored automatically on failure.
    for source,name in ((cache,'routerai-prices.json'),(Path(str(cache)+'.paused'),'routerai-prices.json.paused')):
        if source.exists():
            private_file(source)
            private_copy(source,backup/name)


class MainMoved(ValueError):
    pass


def wait_started(inspect, revision):
    # Type=simple may report a MainPID before the child has entered its cwd.
    for _ in range(10):
        status = inspect()
        if status['running'] == status['selected'] == revision:
            return status
        time.sleep(0.2)
    raise RuntimeError('Служба не запустила выбранную ревизию')


def apply(args,release, *, journal=None, start_permit=None, inspect=None):
    managed = getattr(args, 'managed', False)
    if not managed and main_revision(args.repo)!=args.revision:
        raise MainMoved('main изменился после prepare; повторите check до остановки службы')
    ensure_release_compatible(args.database,release)
    verify_prepared(release,args.revision)
    external_runtime(args,release)
    current=args.current.absolute()
    if not current.is_symlink() or not current.resolve().is_dir():
        raise ValueError('Сначала настройте управляемую ссылку current и службу по инструкции')
    previous=current.resolve()
    if previous==release:
        print('Эта ревизия уже выбрана. Проверьте /about и /system.')
        return
    if os.geteuid()!=args.database.stat().st_uid:
        raise ValueError('Запускайте скрипт от владельца рабочей базы')
    prefix=['sudo','-n'] if args.sudo else []
    def ctl(*values):
        if managed:
            modifying = values[0] in {'stop', 'start'}
            command = (['/usr/bin/sudo', '-n'] if args.sudo and modifying else [])
            command += ['/usr/bin/systemctl', *values, args.service]
            return run(command).strip()
        return run(prefix+['systemctl',*values,args.service]).strip()
    def record(**fields):
        if journal:
            journal(**fields)
    def start():
        if start_permit:
            with start_permit():
                ctl('start')
        else:
            ctl('start')
    if ctl('show','--property=WorkingDirectory','--value')!=str(current):
        raise ValueError('WorkingDirectory службы должен указывать на current')
    exec_start = ctl('show','--property=ExecStart','--value')
    if str(current/'.venv/bin/python') not in exec_start:
        raise ValueError('ExecStart службы должен использовать окружение current')
    if managed:
        import pwd
        python = current / '.venv/bin/python'
        if f'path={python} ; argv[]={python} {current}/bot.py ;' not in exec_start:
            raise ValueError('ExecStart должен запускать bot.py из current')
        if ctl('show','--property=User','--value') != pwd.getpwuid(os.geteuid()).pw_name:
            raise ValueError('Служба и исполнитель должны работать от владельца БД')
        if ctl('show','--property=NoNewPrivileges','--value') != 'yes':
            raise ValueError('Службе бота требуется NoNewPrivileges=yes')
        condition = ctl('show','--property=ExecCondition','--value')
        if '/opt/unbazarbot-controller/scripts/update_controller.py guard ; ignore_errors=no' not in condition:
            raise ValueError('Подключите условие запуска из инструкции контроллера')
    environment=ctl('show','--property=EnvironmentFiles','--value')
    if environment!=str(args.env_file)+' (ignore_errors=no)':
        raise ValueError('Нужен единственный EnvironmentFile с рабочими путями')
    if ctl('show','--property=KillMode','--value')!='control-group':
        raise ValueError('Для остановки медиапроцессов требуется KillMode=control-group')
    if ctl('is-active')!='active':
        raise ValueError('Исходная служба не активна; требуется отдельная диагностика')
    baseline = inspect() if inspect else None
    if baseline and (not baseline['running'] or baseline['running'] != baseline['selected']
                     or previous != args.releases.resolve() / baseline['running']):
        raise ValueError('Запущенный выпуск не совпадает с current')
    args.backups.mkdir(parents=True,mode=0o700,exist_ok=True)
    if args.backups.stat().st_mode & 0o077:
        raise ValueError('Каталог резервных копий должен быть закрыт')
    backup=args.backups/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8])
    backup.mkdir(mode=0o700)
    record(backup=str(backup))
    private_copy(args.config,backup/'config.yaml')
    private_copy(args.env_file,backup/'bot.env')
    (backup/'release.json').write_text(json.dumps({'previous':str(previous),'new':str(release),'service':args.service}))
    if managed and main_revision(args.repo, managed=True) != args.revision:
        raise MainMoved('main изменился после prepare; повторите check до остановки службы')
    record(phase='switching')
    ctl('stop')
    state=ctl('show','--property=ActiveState','--value')
    if state not in {'inactive','failed'}:
        raise RuntimeError('Прежняя служба не остановлена; переключение запрещено')
    # Если ошибка здесь, новый процесс ещё не запускался: прежнюю службу можно вернуть.
    try:
        backup_database(args.database,backup/'bot.sqlite3')
        record(database_backup=True)
        backup_tariffs(args,backup)
        switch_link(current,release)
    except BaseException:
        if current.resolve()!=previous:
            switch_link(current,previous)
        start()
        if inspect:
            wait_started(inspect, baseline['running'])
        raise
    record(start_attempted=True)
    try:
        start()
        launched = wait_started(inspect, args.revision) if inspect else None
        if inspect:
            record(start_observed=True)
        restarts=ctl('show','--property=NRestarts','--value')
        for _ in range(10):
            time.sleep(1)
            if (ctl('is-active')!='active' or ctl('show','--property=NRestarts','--value')!=restarts
                    or (inspect and inspect() != launched)):
                raise RuntimeError('Новая служба не удержалась в активном состоянии')
        release_command(args,[current/'.venv/bin/python',current/'scripts/maintenance.py','health',
             '--config',args.config,'--database',args.database,'--env-file',args.env_file],cwd=current)
        if inspect and inspect() != launched:
            raise RuntimeError('Процесс изменился во время проверки SQLite')
    except BaseException:
        ctl('stop')
        if managed and ctl('show','--property=ActiveState','--value') not in {'inactive', 'failed'}:
            raise RuntimeError('Не удалось подтвердить остановку нового выпуска')
        switch_link(current,previous)
        # После запуска нельзя исключить новые сообщения; БД не перезаписывается.
        print('Обновление остановлено. Предыдущий код возвращён, служба оставлена остановленной.\n'
              'Рабочая база сохранена. Для восстановления следуйте инструкции; копии: '+str(backup),file=sys.stderr)
        raise
    print('Установлен выпуск '+release.name+'. Служба активна, SQLite проверена.\n'
          'Подтвердите команды и кеш в Telegram; платная проверка требует отдельного допуска. Копии: '+str(backup))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['check','prepare','apply'])
    parser.add_argument('--repo',required=True,type=Path)
    parser.add_argument('--revision')
    for field in ('current','releases','config','env-file','database','backups'):
        parser.add_argument('--'+field,type=Path)
    parser.add_argument('--service',default='unbazarbot.service')
    parser.add_argument('--sudo',action='store_true',help='systemctl через sudo -n с заранее выданными правами')
    args=parser.parse_args()
    try:
        if os.name=='nt':
            raise ValueError('Скрипт запускается на сервере Linux; с Windows используйте ssh_relay')
        if args.action=='check':
            print('Последняя ревизия main: '+main_revision(args.repo))
            return 0
        required=('revision','current','releases','config','env_file','database','backups')
        if any(getattr(args,key) is None for key in required):
            parser.error('Для prepare/apply нужны SHA и все пути рабочего экземпляра')
        if not re.fullmatch('[0-9a-f]{40}',args.revision):
            raise ValueError('Укажите полный SHA из check')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+\.service',args.service):
            raise ValueError('Укажите имя systemd службы')
        args.releases=args.releases.resolve()
        args.releases.mkdir(parents=True,mode=0o700,exist_ok=True)
        with InstanceLock(args.releases/'.update.lock'):
            release=prepare(args,main_revision(args.repo))
            if args.action=='apply':
                apply(args,release)
            else:
                print('Выпуск подготовлен без остановки бота: '+str(release))
    except Exception as exc:
        print('Обновление не выполнено: '+str(exc),file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
