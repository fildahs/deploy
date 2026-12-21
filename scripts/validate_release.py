"""Validate a release file and configuration archive before any change on the VPS.

  validate_release.py staging|production BUNDLE RELEASE [--check-images]
"""
import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import tarfile

SOURCES = ('UI', 'ACCOUNT', 'STOCK', 'CARE', 'RXCHAT', 'INDEX', 'CONSOLE', 'FILDAH', 'DEPLOY')
# Kept in step with release.IMAGES: variable -> (package, source).
IMAGES = {
    'ACCOUNT_API_IMAGE': ('account-api', 'ACCOUNT'), 'ACCOUNT_WEB_IMAGE': ('account-web', 'ACCOUNT'),
    'STOCK_API_IMAGE': ('stock-api', 'STOCK'), 'STOCK_WEB_IMAGE': ('stock-web', 'STOCK'),
    'CARE_API_IMAGE': ('care-api', 'CARE'), 'CARE_WORKER_IMAGE': ('care-worker', 'CARE'), 'CARE_WEB_IMAGE': ('care-web', 'CARE'),
    'RXCHAT_API_IMAGE': ('rxchat-api', 'RXCHAT'), 'RXCHAT_WORKER_IMAGE': ('rxchat-worker', 'RXCHAT'),
    'RXCHAT_WEB_IMAGE': ('rxchat-web', 'RXCHAT'),
    'INDEX_API_IMAGE': ('index-api', 'INDEX'), 'INDEX_WEB_IMAGE': ('index-web', 'INDEX'),
    'CONSOLE_API_IMAGE': ('console-api', 'CONSOLE'), 'CONSOLE_WEB_IMAGE': ('console-web', 'CONSOLE'),
    'SITE_API_IMAGE': ('site-api', 'FILDAH'), 'SITE_WEB_IMAGE': ('site-web', 'FILDAH'),
}
SCRIPTS = {'scripts/assert_config.py', 'scripts/rollout', 'scripts/validate_release.py', 'scripts/refresh-collation', 'scripts/transfer_stores.py', 'scripts/transfer_redis.py'}


def required_files(env):
    caddy = 'Caddyfile.staging' if env == 'staging' else 'Caddyfile'
    return {'compose.yml', f'{env}/compose.{env}.yml', f'{env}/{caddy}'}


def validate(env, bundle, release, check_images=False):
    values = {}
    for line in release.read_text().splitlines():
        key, value = line.split('=', 1)
        if key in values:
            raise SystemExit('Duplicate release field')
        values[key] = value
    if set(values) != {s + '_SHA' for s in SOURCES} | set(IMAGES) | {key + '_ID' for key in IMAGES} | {'CONFIG_SHA256'}:
        raise SystemExit('Unexpected or missing release fields')
    for source in SOURCES:
        if not re.fullmatch('[0-9a-f]{40}', values[source + '_SHA']):
            raise SystemExit('Invalid source SHA')
    for key, (package, source) in IMAGES.items():
        if values[key] != f'fildah-{env}/{package}:current' or not re.fullmatch('sha256:[0-9a-f]{64}', values[key + '_ID']):
            raise SystemExit(f'Release images must be local {env} tags with exact image IDs')
        if check_images:
            try:
                info = json.loads(subprocess.check_output(['docker', 'image', 'inspect', values[key]], text=True, stderr=subprocess.DEVNULL))[0]
                labels = info['Config'].get('Labels') or {}
                if (info['Id'] != values[key + '_ID'] or labels.get('org.opencontainers.image.revision') != values[source + '_SHA']
                        or labels.get('com.fildah.environment') != env):
                    raise SystemExit('Loaded image identity, revision or environment mismatch: ' + key)
            except (subprocess.CalledProcessError, ValueError, KeyError, IndexError):
                raise SystemExit('Cannot inspect loaded image: ' + key) from None
    if hashlib.sha256(bundle.read_bytes()).hexdigest() != values['CONFIG_SHA256']:
        raise SystemExit('Config bundle hash mismatch')
    allowed = required_files(env)
    with tarfile.open(bundle) as archive:
        names = archive.getnames()
        if len(names) != len(set(names)) or not (allowed | SCRIPTS) <= set(names):
            raise SystemExit('Missing or duplicate config entries')
        for item in archive:
            name = pathlib.PurePosixPath(item.name)
            if name.is_absolute() or '..' in name.parts or not (item.isfile() or item.isdir()):
                raise SystemExit('Unsafe archive entry')
            if item.isdir():
                if item.name not in ('scripts', env):
                    raise SystemExit('Unexpected config entry')
            elif item.name not in allowed and not item.name.startswith('scripts/'):
                raise SystemExit('Unexpected config entry')
    return values


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('env', choices=('staging', 'production'))
    parser.add_argument('bundle', type=pathlib.Path)
    parser.add_argument('release', type=pathlib.Path)
    parser.add_argument('--check-images', action='store_true')
    args = parser.parse_args()
    validate(args.env, args.bundle, args.release, args.check_images)
