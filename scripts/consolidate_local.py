#!/usr/bin/env python3
"""Explicit local backup/restore. --plan inventories only; --apply transfers.

Requires stopped app writers. Existing data, containers and volumes are retained.
"""
import argparse
import datetime
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time

from local_stack import ROOT, RUN, read_state, alive
from transfer_stores import command, transfer


def exists(container):
    return subprocess.run(['docker', 'container', 'inspect', container], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def main(apply=False):
    source = 'rxchat-local-postgres-1'
    target = 'fildah-local-postgres-1' if exists('fildah-local-postgres-1') else 'fildah-local-postgres'
    shared_redis = 'fildah-local-redis-1' if exists('fildah-local-redis-1') else 'fildah-local-redis'
    print(f'RxChat: {source} -> {target}/fildah_rxchat; Redis DB 0 -> {shared_redis}/1.')
    print('Back up all local PostgreSQL databases, both Redis stores, Qdrant and host uploads; verify restore; retain sources.')
    if not apply:
        print('Plan only. No containers or data changed. Use --apply after review/approval.')
        return
    if any(alive(record) for record in read_state()['services'].values()):
        raise RuntimeError('Stop managed applications before consolidation.')
    # Recognize foreground app writers by argv, never kill them automatically.
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            argv = (process / 'cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        if b'runserver' in argv or any(Path(os.fsdecode(arg)).name in ('celery', 'gunicorn', 'uvicorn', 'daphne') for arg in argv if arg) or any(b'scripts/local.py' in a for a in argv):
            raise RuntimeError('A foreground application/worker is running; stop it before consolidation.')
    for project in ('rxchat-local', 'fildah-local'):
        data = subprocess.check_output(['docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={project}'], text=True).split()
        for container in data:
            service = subprocess.check_output(['docker', 'inspect', '--format', '{{index .Config.Labels \"com.docker.compose.service\"}}', container], text=True).strip()
            if service not in ('postgres', 'redis', 'qdrant', 'embeddings'):
                raise RuntimeError('A Docker application writer is running; stop it before consolidation.')
    backup = ROOT / 'AAA/backups' / ('local-stores-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    backup.mkdir(parents=True, mode=0o700)
    for container in (target, shared_redis, source, 'rxchat-local-redis-1'):
        if exists(container):
            command('docker', 'start', container, stdout=subprocess.DEVNULL)
    for container in (target, source):
        if not exists(container):
            continue
        user = subprocess.check_output(['docker', 'exec', container, 'printenv', 'POSTGRES_USER'], text=True).strip()
        for attempt in range(30):
            if subprocess.run(['docker', 'exec', container, 'pg_isready', '-U', user], stdout=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError('PostgreSQL did not become ready')
        with (backup / f'{container}-globals.sql').open('xb') as output:
            command('docker', 'exec', container, 'pg_dumpall', '-U', user, '--globals-only', stdout=output)
        dbs = subprocess.check_output(['docker', 'exec', container, 'psql', '-U', user, '-d', 'postgres', '-At', '-c',
                                      'SELECT datname FROM pg_database WHERE NOT datistemplate'], text=True).splitlines()
        for db in dbs:
            with (backup / f'{container}-{db}.dump').open('xb') as output:
                command('docker', 'exec', container, 'pg_dump', '-U', user, '-d', db, '-Fc', stdout=output)
    for container in (shared_redis, 'rxchat-local-redis-1'):
        if exists(container):
            command('docker', 'exec', container, 'redis-cli', 'SAVE', stdout=subprocess.DEVNULL)
            command('docker', 'cp', f'{container}:/data/dump.rdb', str(backup / f'{container}.rdb'))
    if exists('rxchat-local-qdrant-1'):
        command('docker', 'stop', 'rxchat-local-qdrant-1', stdout=subprocess.DEVNULL)
    volume = 'rxchat-local_rxchat_qdrant'
    if subprocess.run(['docker', 'volume', 'inspect', volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        with (backup / 'qdrant.tar').open('xb') as output:
            command('docker', 'run', '--rm', '--network', 'none', '--mount', f'type=volume,src={volume},dst=/data,readonly',
                    '--entrypoint', 'tar', 'postgres:16-alpine', '-C', '/data', '-cf', '-', '.', stdout=output)
    for product in ('rxchat', 'care'):
        directory = ROOT / product / 'api/media'
        if directory.exists():
            with (backup / f'{product}-media.tar').open('xb') as output:
                command('tar', '-C', str(directory), '-cf', '-', '.', stdout=output)
    user = subprocess.check_output(['docker', 'exec', target, 'printenv', 'POSTGRES_USER'], text=True).strip()
    if exists(source):
        transfer(source, target, user, backup / 'rxchat-transfer')
    if exists('rxchat-local-redis-1'):
        command(str(ROOT / 'rxchat/api/.venv/bin/python'), str(ROOT / 'deploy/scripts/transfer_redis.py'),
                'redis://127.0.0.1:6380/0', 'redis://127.0.0.1:6379/1', str(backup / 'rxchat-transfer'))
    (backup / 'local-verified.json').write_text(json.dumps({'target': target, 'source_retained': True})+'\n')
    for container in (source, 'rxchat-local-redis-1'):
        if exists(container):
            command('docker', 'stop', container, stdout=subprocess.DEVNULL)
    print(f'Local consolidation verified. Recoverable backups: {backup}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    RUN.mkdir(parents=True, exist_ok=True, mode=0o700)
    import os
    os.umask(0o077)
    try:
        with (RUN / 'lifecycle.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            main(args.apply)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'Local consolidation stopped: {error}')
