#!/usr/bin/env python3
"""Quiesced RxChat PostgreSQL transfer, verified before source retirement.

Run explicitly by local migration or rollout. Database/role names are fixed;
source containers and backups stay intact. No network/provider calls.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess


def command(*args, **kwargs):
    return subprocess.run(list(args), check=True, **kwargs)


def sql(container, user, database, query):
    return command('docker', 'exec', container, 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-U', user,
                   '-d', database, '-At', '-c', query, stdout=subprocess.PIPE).stdout


def manifest(container, user, database):
    # Deterministic content checks without exposing rows (including private chats).
    tables = sql(container, user, database,
                 "SELECT quote_ident(schemaname)||'.'||quote_ident(tablename) FROM pg_tables "
                 "WHERE schemaname='public' ORDER BY 1").decode().splitlines()
    result = {}
    for table in tables:
        query = f"COPY (SELECT row_to_json(t)::text FROM {table} t ORDER BY row_to_json(t)::text COLLATE \"C\") TO STDOUT"
        process = subprocess.Popen(['docker', 'exec', container, 'psql', '-Xq', '-v', 'ON_ERROR_STOP=1',
                                    '-U', user, '-d', database, '-c', query], stdout=subprocess.PIPE)
        digest = hashlib.sha256()
        for block in iter(lambda: process.stdout.read(1024 * 1024), b''):
            digest.update(block)
        process.stdout.close()
        if process.wait():
            raise RuntimeError('Database manifest failed')
        result[table] = digest.hexdigest()
    result['extensions'] = sql(container, user, database,
                               'SELECT extname FROM pg_extension ORDER BY extname').decode().splitlines()
    result['sequences'] = sql(container, user, database,
                              "SELECT schemaname||'.'||sequencename||':'||coalesce(last_value::text,'NULL') "
                              "FROM pg_sequences WHERE schemaname='public' ORDER BY 1").decode().splitlines()
    return result


def transfer(source, target, target_user, directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt = directory / 'postgres-verified.json'
    if receipt.exists():
        verified = json.loads(receipt.read_text())
        # Resume before schema migration only; never skip a changed source or destination.
        if (manifest(source, 'rxchat', 'rxchat') == verified['manifest'] ==
                manifest(target, target_user, 'fildah_rxchat')):
            return
        raise RuntimeError('Saved transfer differs from source or destination; investigate before resuming.')
    if sql(target, target_user, 'postgres', "SELECT 1 FROM pg_database WHERE datname='fildah_rxchat'").strip():
        raise RuntimeError('fildah_rxchat already exists without a matching verified receipt; no overwrite performed.')
    expected = manifest(source, 'rxchat', 'rxchat')
    dump = directory / 'rxchat.dump'
    with dump.open('xb') as output:
        command('docker', 'exec', source, 'pg_dump', '-U', 'rxchat', '-d', 'rxchat', '-Fc', stdout=output)
    with dump.open('rb') as data, (directory / 'rxchat.list').open('w') as listing:
        command('docker', 'exec', '-i', target, 'pg_restore', '--list', stdin=data, stdout=listing)
    command('docker', 'exec', target, 'createdb', '-U', target_user, '-O', target_user, 'fildah_rxchat')
    with dump.open('rb') as data:
        command('docker', 'exec', '-i', target, 'pg_restore', '--exit-on-error', '--single-transaction',
                '--no-owner', '--no-acl', '-U', target_user, '-d', 'fildah_rxchat', stdin=data)
    if (expected != manifest(target, target_user, 'fildah_rxchat') or
            expected != manifest(source, 'rxchat', 'rxchat')):
        raise RuntimeError('Restored data manifest mismatch; source retained, cutover refused.')
    receipt.write_text(json.dumps({'source': source, 'target': target, 'manifest': expected,
                                   'dump_sha256': hashlib.sha256(dump.read_bytes()).hexdigest()}, indent=2) + '\n')
    print('PostgreSQL restore verified (tables, content, sequences and extensions); source retained.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('target')
    parser.add_argument('target_user')
    parser.add_argument('backup', type=Path)
    args = parser.parse_args()
    transfer(args.source, args.target, args.target_user, args.backup)
