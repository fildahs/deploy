#!/usr/bin/env python3
"""Copy quiesced RxChat Redis DB 0 to shared DB 1; requires redis-py.

Run inside an application container or its venv. Backups contain private data.
No overwrite/flush. On a partial failure, retain both stores for investigation.
"""
import argparse
import hashlib
import json
from pathlib import Path
import time
import redis


def transfer(source_url, target_url, backup):
    source, target = redis.Redis.from_url(source_url), redis.Redis.from_url(target_url)
    if source.connection_pool.connection_kwargs == target.connection_pool.connection_kwargs:
        raise RuntimeError('Source and destination must differ')
    backup.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Celery's unacked hash represents interrupted work. Reconcile it before moving.
    if source.hlen('unacked') or source.zcard('unacked_index'):
        raise RuntimeError('Celery has unacknowledged work; drain/reconcile before transfer.')
    if target.dbsize():
        raise RuntimeError('Target Redis namespace is not empty; no overwrite performed.')
    entries = []
    seen = set()
    for key in source.scan_iter():
        if key in seen:
            continue
        seen.add(key)
        with source.pipeline(transaction=True) as pipeline:
            payload, ttl = pipeline.dump(key).pttl(key).execute()
        if payload is not None and ttl != -2:
            entries.append((key, payload, ttl, time.time()))
    artifact = backup / 'redis.json'
    with artifact.open('x') as output:
        json.dump([{'key': k.hex(), 'dump': v.hex(), 'ttl_ms': ttl, 'captured_at': at} for k, v, ttl, at in entries], output)
    verified = 0
    for key, payload, ttl, captured_at in entries:
        remaining = ttl - int((time.time() - captured_at) * 1000) if ttl >= 0 else 0
        if ttl >= 0 and remaining <= 0:
            continue
        target.restore(key, remaining, payload)
        actual = target.dump(key)
        if actual != payload:
            if not (ttl >= 0 and target.pttl(key) == -2):
                raise RuntimeError('Redis restore content mismatch')
        else:
            verified += 1
    # A source writer appearing during transfer invalidates the cutover.
    for key, payload, ttl, captured_at in entries:
        current = source.dump(key)
        if current is not None and current != payload:
            raise RuntimeError('Source Redis changed during transfer; cutover refused.')
    if any(key not in seen for key in source.scan_iter()):
        raise RuntimeError('Source Redis gained keys during transfer; cutover refused.')
    (backup / 'redis-verified.json').write_text(json.dumps({'keys_verified': verified,
        'backup_sha256': hashlib.sha256(artifact.read_bytes()).hexdigest()}) + '\n')
    print(f'Redis restore verified: {verified} keys; TTLs retained, source retained.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source_url')
    parser.add_argument('target_url')
    parser.add_argument('backup', type=Path)
    args = parser.parse_args()
    transfer(args.source_url, args.target_url, args.backup)
