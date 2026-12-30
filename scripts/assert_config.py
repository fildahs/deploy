"""Check an expanded Compose config for one environment without displaying it.

  docker compose ... config --format json | assert_config.py staging|production
"""
import json
import sys

PROJECT = {'staging': 'staging', 'production': 'deploy'}
APPS = {'account-api', 'account-jobs', 'account-web', 'stock-api', 'stock-emails', 'stock-web', 'care-api', 'care-worker', 'care-beat', 'care-web',
        'rxchat-api', 'rxchat-worker', 'rxchat-beat', 'rxchat-web', 'index-api', 'index-worker', 'index-beat',
        'index-web', 'console-api', 'console-web', 'www-api', 'www-web'}
STORES = {'caddy', 'postgres', 'redis', 'rxchat-qdrant'}
SERVICES = {'staging': APPS | STORES | {'cloudflared'}, 'production': APPS | STORES}
# All of an optional app runs, or none of it.
OPTIONAL = {app: {name for name in APPS if name.startswith(app + '-')} for app in ('care', 'index')}
CADDYFILE = {'staging': '/staging/Caddyfile.staging', 'production': '/production/Caddyfile'}
# RxChat's former standalone volumes, adopted by production as they are.
ADOPTED = {'rxchat_qdrant', 'rxchat_media'}


def host_ok(env, host):
    if '.' not in host:
        return host.endswith('-api')  # a service name, reached inside the network
    return host.startswith('fsandcube-') == (env == 'staging') and host.endswith('.fildah.com')


def assert_config(config, env):
    assert config['name'] == PROJECT[env], f'Project must be {PROJECT[env]}'
    services = config['services']
    paused = {app for app, names in OPTIONAL.items() if not names & set(services)}
    assert set(services) == SERVICES[env] - {name for app in paused for name in OPTIONAL[app]}, 'Unexpected or missing services'
    for service, name, app in (('stock-api', 'CARE_SERVICE_URL', 'care'), ('console-api', 'CARE_ADMIN_URL', 'care'), ('console-api', 'INDEX_ADMIN_URL', 'index')):
        address = '' if app in paused else f'http://{app}-api:8000'
        assert services[service]['environment'][name] == address, f'{service}: {name} must match whether {app} runs'
    for name, service in services.items():
        assert service.get('container_name') == f'fildah-{env}-{name}', f'{name}: environment-qualified name required'
        if name in APPS:
            assert service['image'].startswith(f'fildah-{env}/') and service['image'].endswith(':current'), f'{name}: local {env} image required'
            assert service.get('pull_policy') == 'never' or env == 'production', f'{name}: application image pulls forbidden'
        if env == 'staging':
            assert not service.get('ports'), f'{name}: host ports forbidden'
            assert set(service.get('networks', {})) == {'default'}, f'{name}: foreign network forbidden'
        else:
            assert not service.get('ports') or name in ('caddy', 'postgres'), f'{name}: only Caddy and local Postgres publish ports'
        assert name not in APPS or (service.get('mem_limit') and float(service.get('cpus', 0)) > 0), f'{name}: resource limits required'
        for mount in service.get('volumes', []):
            if mount.get('type') == 'bind':
                assert mount['source'].endswith(CADDYFILE[env]), f'{name}: unexpected bind mount'
                other = '/srv/fildah/production/' if env == 'staging' else '/srv/fildah/staging/'
                assert not mount['source'].startswith(other), f'{name}: other environment bind forbidden'
        environment = service.get('environment') or {}
        if 'ALLOWED_HOSTS' in environment:
            hosts = environment['ALLOWED_HOSTS'].split(',')
            assert all(host_ok(env, host) for host in hosts), f'{name}: host outside {env}'
            assert environment.get('FILDAH_ENVIRONMENT') == env, f'{name}: wrong environment'
    namespaces = {'rxchat': 1, 'account': 2, 'stock': 3, 'care': 4, 'index': 5, 'console': 6, 'www': 7}
    for name, service in services.items():
        prefix = name.split('-')[0]
        if prefix in namespaces and name in APPS and not name.endswith('-web'):
            environment = service['environment']
            assert environment['DATABASE_URL'].endswith(f'@postgres:5432/fildah_{prefix}'), f'{name}: own database on shared Postgres required'
            assert environment['REDIS_URL'] == f'redis://redis:6379/{namespaces[prefix]}', f'{name}: own Redis namespace required'
    for volume in config.get('volumes', {}).values():
        if env == 'production' and volume['name'] in ADOPTED:
            assert volume.get('external'), 'Adopted RxChat volumes must stay external'
            continue
        assert not volume.get('external') and volume['name'].startswith(PROJECT[env] + '_'), 'Foreign volume forbidden'
    for network in config.get('networks', {}).values():
        assert not network.get('external') and network['name'].startswith(PROJECT[env] + '_'), 'Foreign network forbidden'


if __name__ == '__main__':
    env = sys.argv[1] if len(sys.argv) == 2 else ''
    if env not in PROJECT:
        raise SystemExit('Usage: assert_config.py staging|production')
    try:
        assert_config(json.load(sys.stdin), env)
    except (AssertionError, KeyError, ValueError, TypeError) as error:
        # Only our own assertion text, never the expanded environment.
        raise SystemExit(f'{env} configuration check failed: ' + (str(error) if isinstance(error, AssertionError) else 'invalid configuration')) from None
    print(f'{env.capitalize()} configuration verified.')
