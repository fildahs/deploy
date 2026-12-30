import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from scripts.assert_config import assert_config
from scripts import release

ROOT = Path(__file__).resolve().parents[1]
PROJECT = {'staging': 'staging', 'production': 'deploy'}
SAFE_ENV = {'PATH': os.environ['PATH'], 'HOME': os.environ.get('HOME', '/tmp')}


def run(*args, env=None):
    return subprocess.check_output(args, cwd=ROOT, env=env, text=True, stderr=subprocess.PIPE)


def placeholder_env(env, directory, paused=()):
    """Every env.sample name with a placeholder, plus this environment's images."""
    names = re.findall(r'^([A-Z_][A-Z0-9_]*)=', (ROOT / 'env.sample').read_text(), re.M)
    values = {name: 'placeholder' for name in names}
    values.update(STAGING_NETWORK_CIDR='172.30.90.0/24', ACCOUNT_OIDC_KEY_FILE=str(directory / 'oidc.pem'))
    (directory / 'oidc.pem').write_text('placeholder')
    for variable, (repo, package, _, _) in release.IMAGES.items():
        if repo not in paused:
            values[variable] = release.tag(env, package)
    with patch.object(release, 'PAUSED', paused):
        values.update(release.opened())
    path = directory / f'{env}.env'
    path.write_text(''.join(f'{key}={value}\n' for key, value in values.items()))
    return path


def config(env, paused=()):
    with tempfile.TemporaryDirectory() as directory:
        env_file = placeholder_env(env, Path(directory), paused)
        return json.loads(run('docker', 'compose', '--project-directory', str(ROOT), '-p', PROJECT[env],
                              '-f', str(ROOT / 'compose.yml'), '-f', str(ROOT / env / f'compose.{env}.yml'),
                              '--env-file', str(env_file), 'config', '--format', 'json', env=SAFE_ENV))


def adapt(caddyfile, **env):
    args = ['docker', 'run', '--rm', '--network', 'none', '-e', 'CADDY_ACME_EMAIL=placeholder@example.invalid',
            '-v', f'{caddyfile}:/etc/caddy/Caddyfile:ro']
    for key, value in env.items():
        args.extend(['-e', f'{key}={value}'])
    return json.loads(run(*args, 'caddy:2.8-alpine', 'caddy', 'adapt', '--config', '/etc/caddy/Caddyfile'))


def site_routes(data):
    return [route for server in data['apps']['http']['servers'].values() for route in server.get('routes', [])
            if any(match.get('host') for match in route.get('match', []))]


def hosts(data):
    return {host for route in site_routes(data) for match in route['match'] for host in match['host']}


CADDY = {'staging': ROOT / 'staging/Caddyfile.staging', 'production': ROOT / 'production/Caddyfile'}
CADDY_ENV = {'staging': {'CADDY_TRUSTED_PROXIES': '172.30.90.0/24'}, 'production': {}}
APPS = ('www', 'account', 'stock', 'care', 'rxchat', 'index', 'console')


class ComposeTests(unittest.TestCase):
    def test_local_config_has_no_optional_qdrant_credential_requirement(self):
        data = json.loads(run('docker', 'compose', '-p', 'fildah-local', '-f', str(ROOT / 'compose.local.yml'),
                              '--env-file', '/dev/null', 'config', '--format', 'json',
                              env={**SAFE_ENV, 'POSTGRES_PASSWORD': 'synthetic-only'}))
        self.assertEqual(set(data['services']), {'postgres', 'redis', 'qdrant'})
        self.assertFalse(data['services']['qdrant']['environment']['QDRANT__SERVICE__API_KEY'])
        self.assertTrue(all(s['container_name'] == f'fildah-local-{name}' for name,s in data['services'].items()))

    def test_each_environment_passes_its_own_checks(self):
        for env in PROJECT:
            with self.subTest(env=env):
                assert_config(config(env), env)

    def test_a_paused_app_leaves_out_all_of_itself_and_nothing_else(self):
        for env in PROJECT:
            everything = config(env)
            for paused in (release.PAUSED, ('care',), ('index',)):
                with self.subTest(env=env, paused=paused):
                    data = config(env, paused)
                    assert_config(data, env)
                    gone = {name for name in everything['services'] if name.split('-')[0] in paused}
                    self.assertEqual(len(gone), 4 * len(paused))
                    self.assertEqual(set(everything['services']) - set(data['services']), gone)
                    self.assertEqual(data['services']['stock-api']['environment']['CARE_SERVICE_URL'], '' if 'care' in paused else 'http://care-api:8000')

    def test_an_app_cannot_run_in_part_or_with_the_wrong_address(self):
        data = config('staging')
        del data['services']['care-worker']
        with self.assertRaises(AssertionError):
            assert_config(data, 'staging')
        data = config('staging', ('care',))
        data['services']['console-api']['environment']['CARE_ADMIN_URL'] = 'http://care-api:8000'
        with self.assertRaises(AssertionError):
            assert_config(data, 'staging')

    def test_staging_check_refuses_ports_foreign_networks_images_pulls_and_hosts(self):
        data = config('staging')
        for key, changed in [('container_name', 'foreign-account'), ('ports', ['80:80']), ('networks', {'foreign-network': None}), ('mem_limit', 0),
                             ('pull_policy', 'always'), ('image', 'fildah-production/account-api:current')]:
            bad = copy.deepcopy(data)
            bad['services']['account-api'][key] = changed
            with self.subTest(key=key), self.assertRaises(AssertionError):
                assert_config(bad, 'staging')
        bad = copy.deepcopy(data)
        bad['services']['account-api']['environment']['ALLOWED_HOSTS'] = 'account.fildah.com'
        with self.assertRaises(AssertionError):
            assert_config(bad, 'staging')
        for collection in ('volumes', 'networks'):
            bad = copy.deepcopy(data)
            next(iter(bad[collection].values()))['external'] = True
            with self.subTest(collection=collection), self.assertRaises(AssertionError):
                assert_config(bad, 'staging')

    def test_production_keeps_existing_volumes_and_adopts_rxchat_volumes(self):
        volumes = {volume['name']: volume.get('external', False) for volume in config('production')['volumes'].values()}
        for name in ('deploy_postgres_data', 'deploy_redis_data', 'deploy_caddy_data', 'deploy_caddy_config'):
            self.assertIn(name, volumes)
            self.assertFalse(volumes[name])
        for name in ('rxchat_qdrant', 'rxchat_media'):
            self.assertTrue(volumes[name], name)
        bad = config('production')
        bad['volumes']['rxchat_qdrant']['external'] = False
        with self.assertRaises(AssertionError):
            assert_config(bad, 'production')

    def test_only_production_caddy_and_local_postgres_publish_ports(self):
        services = config('production')['services']
        self.assertEqual({name for name, service in services.items() if service.get('ports')}, {'caddy', 'postgres'})
        self.assertTrue(all(port.get('host_ip') == '127.0.0.1' for port in services['postgres']['ports']))

    def test_account_media_is_shared_read_only_with_web(self):
        for env in PROJECT:
            services = config(env)['services']
            api = next(m for m in services['account-api']['volumes'] if m['target'] == '/app/media')
            web = next(m for m in services['account-web']['volumes'] if m['target'] == '/var/lib/account-media')
            self.assertEqual(api['source'], web['source'])
            self.assertTrue(web['read_only'])

    def test_private_files_and_media_never_reach_a_web_image(self):
        services = config('staging')['services']
        for api, target in (('account-api', '/app/private'), ('stock-api', '/app/private'), ('index-api', '/app/media'),
                            ('www-api', '/app/media'), ('care-api', '/app/media'), ('rxchat-api', '/app/media')):
            source = next(m['source'] for m in services[api]['volumes'] if m['target'] == target)
            web = services[api.replace('-api', '-web')].get('volumes', [])
            self.assertNotIn(source, [m['source'] for m in web], api)

    def test_every_api_answers_its_own_host_and_its_service_name(self):
        for env in PROJECT:
            services = config(env)['services']
            for name in ('account', 'stock', 'care', 'rxchat', 'index', 'www'):
                allowed = services[f'{name}-api']['environment']['ALLOWED_HOSTS'].split(',')
                self.assertIn(f'{name}-api', allowed, (env, name))
            console = services['console-api']['environment']
            for app in ('ACCOUNT', 'STOCK', 'CARE', 'RXCHAT', 'INDEX', 'WWW'):
                self.assertTrue(console[f'{app}_ADMIN_URL'].startswith('http://'), app)

    def test_one_ai_key_per_environment_reaches_the_apps_that_chat(self):
        services = config('staging')['services']
        for name in ('care-api', 'care-worker', 'rxchat-api', 'rxchat-worker', 'stock-api'):
            self.assertEqual(services[name]['environment']['DEEPSEEK_API_KEY'], 'placeholder', name)
        self.assertNotIn('DEEPSEEK_API_KEY', services['account-api']['environment'])

    def test_owners_emails_run_beside_the_stock_api_from_its_image(self):
        for env in PROJECT:
            services = config(env)['services']
            api, emails = services['stock-api'], services['stock-emails']
            self.assertEqual(emails['image'], api['image'])
            self.assertEqual(emails['command'], ['python', 'manage.py', 'send_emails', '--every', '300'])
            self.assertEqual(emails['environment'], api['environment'])
            self.assertEqual(emails['environment']['BREVO_API_KEY'], 'placeholder')

    def test_plan_charges_run_beside_the_account_api_from_its_image(self):
        for env in PROJECT:
            services = config(env)['services']
            api, jobs = services['account-api'], services['account-jobs']
            self.assertEqual(jobs['image'], api['image'])
            self.assertEqual(jobs['command'], ['python', 'manage.py', 'run_payments', '--every', '300'])
            self.assertEqual(jobs['environment'], api['environment'])
            self.assertEqual(jobs['secrets'], api['secrets'])

    def test_the_account_is_the_only_payment_gateway(self):
        for env in PROJECT:
            services = config(env)['services']
            self.assertEqual(services['account-api']['environment']['PAYSTACK_SECRET_KEY'], 'placeholder')
            for name, service in services.items():
                if name not in ('account-api', 'account-jobs'):
                    self.assertFalse((service.get('environment') or {}).get('PAYSTACK_SECRET_KEY'), (env, name))

    def test_rxchat_uses_shared_stores_with_its_own_namespaces(self):
        environment = config('production')['services']['rxchat-api']['environment']
        self.assertIn('@postgres:5432/fildah_rxchat', environment['DATABASE_URL'])
        self.assertEqual(environment['REDIS_URL'], 'redis://redis:6379/1')
        self.assertEqual(environment['QDRANT_URL'], 'http://rxchat-qdrant:6333')


class ProxyTests(unittest.TestCase):
    def test_each_environment_serves_exactly_its_hosts(self):
        expected = {'staging': {f'fsandcube-{name}.fildah.com' for name in APPS},
                    'production': {f'{name}.fildah.com' for name in APPS} | {'fildah.com', 'auth.fildah.com'}}
        for env in PROJECT:
            with self.subTest(env=env):
                self.assertEqual(hosts(adapt(CADDY[env], **CADDY_ENV[env])), expected[env])

    def test_every_app_host_refuses_admin_paths_first(self):
        for env in PROJECT:
            for route in site_routes(adapt(CADDY[env], **CADDY_ENV[env])):
                host = route['match'][0]['host'][0]
                if host in ('fildah.com', 'auth.fildah.com'):
                    continue  # redirects only
                # Response headers only wrap the answer; the first route that answers is the 404.
                steps = [s for s in route['handle'][0]['routes'] if s['handle'][0]['handler'] != 'headers']
                with self.subTest(env=env, host=host):
                    self.assertEqual(steps[0]['match'], [{'path': ['/api/admin/*']}])
                    self.assertEqual(steps[0]['handle'][0]['routes'][0]['handle'][0], {'handler': 'static_response', 'status_code': 404})

    def test_every_app_host_sends_the_security_headers(self):
        for env in PROJECT:
            for route in site_routes(adapt(CADDY[env], **CADDY_ENV[env])):
                host = route['match'][0]['host'][0]
                if host in ('fildah.com', 'auth.fildah.com'):
                    continue
                headers = [s['handle'][0] for s in route['handle'][0]['routes'] if s['handle'][0]['handler'] == 'headers']
                with self.subTest(env=env, host=host):
                    self.assertTrue(headers)
                    self.assertIn('Strict-Transport-Security', headers[0]['response']['set'])

    def test_old_addresses_redirect(self):
        routes = {route['match'][0]['host'][0]: route for route in site_routes(adapt(CADDY['production']))}
        for host, location in (('fildah.com', 'https://www.fildah.com{http.request.uri}'),
                               ('auth.fildah.com', 'https://account.fildah.com{http.request.uri}')):
            handler = routes[host]['handle'][0]['routes'][0]['handle'][0]
            self.assertEqual(handler, {'handler': 'static_response', 'status_code': 301, 'headers': {'Location': [location]}})

    def test_production_proxy_starts_without_upstream_containers(self):
        name = 'fildah-proxy-start-' + uuid.uuid4().hex[:10]
        run('docker', 'run', '-d', '--name', name, '--network', 'none', '-e', 'CADDY_ACME_EMAIL=placeholder@example.invalid',
            '-v', f'{CADDY["production"]}:/etc/caddy/Caddyfile:ro', 'caddy:2.8-alpine')
        try:
            for attempt in range(30):
                try:
                    self.assertIn('http', json.loads(run('docker', 'exec', name, 'wget', '-qO-', 'http://127.0.0.1:2019/config/'))['apps'])
                    break
                except subprocess.CalledProcessError:
                    if attempt == 29:
                        self.fail('Proxy failed to start: ' + run('docker', 'logs', name))
                    time.sleep(0.2)
        finally:
            run('docker', 'rm', '-f', '-v', name)

    def test_tunnel_https_real_client_ip_and_account_avatars_through_staging_caddy(self):
        suffix = uuid.uuid4().hex[:10]
        network, caddy, upstream = (f'fildah-header-{suffix}-{name}' for name in ('net', 'caddy', 'echo'))
        containers = []
        run('docker', 'network', 'create', '--internal', network)
        try:
            subnet = json.loads(run('docker', 'network', 'inspect', network))[0]['IPAM']['Config'][0]['Subnet']
            with tempfile.TemporaryDirectory() as directory:
                echo = Path(directory) / 'echo.conf'
                echo.write_text('server { listen 8000; location / { default_type application/json; return 200 \'{"scheme":"$http_x_forwarded_proto","client":"$http_x_real_ip"}\'; } }')
                media = Path(directory) / 'media'
                (media / 'photos').mkdir(parents=True)
                (media / 'photos' / 'avatar.jpg').write_text('synthetic-avatar')
                run('docker', 'run', '-d', '--name', upstream, '--network', network, '--network-alias', 'stock-api',
                    '--network-alias', 'account-web', '-v', f'{echo}:/etc/nginx/conf.d/default.conf:ro',
                    '-v', f'{ROOT.parent / "account/web/nginx.conf"}:/etc/nginx/conf.d/account.conf:ro',
                    '-v', f'{media}:/var/lib/account-media:ro', 'nginx:1.27-alpine')
                containers.append(upstream)
                run('docker', 'run', '-d', '--name', caddy, '--network', network, '--network-alias', 'caddy',
                    '-e', 'CADDY_ACME_EMAIL=placeholder@example.invalid', '-e', f'CADDY_TRUSTED_PROXIES={subnet}',
                    '-v', f'{CADDY["staging"]}:/etc/caddy/Caddyfile:ro', 'caddy:2.8-alpine')
                containers.append(caddy)
                for attempt in range(30):
                    try:
                        result = json.loads(run('docker', 'exec', upstream, 'wget', '-qO-',
                            '--header=Host: fsandcube-stock.fildah.com', '--header=Cf-Connecting-Ip: 203.0.113.77',
                            '--header=X-Forwarded-Proto: https', 'http://caddy/api/health/'))
                        break
                    except subprocess.CalledProcessError:
                        if attempt == 29:
                            self.fail('Disposable staging proxy did not become ready: ' + run('docker', 'logs', caddy))
                        time.sleep(0.2)
                self.assertEqual(result, {'scheme': 'https', 'client': '203.0.113.77'})
                avatar = run('docker', 'exec', upstream, 'wget', '-qO-', '--header=Host: fsandcube-account.fildah.com',
                             'http://caddy/api/media/photos/avatar.jpg')
                self.assertEqual(avatar, 'synthetic-avatar')
                with self.assertRaises(subprocess.CalledProcessError):
                    run('docker', 'exec', upstream, 'wget', '-qO-', '--header=Host: fsandcube-stock.fildah.com',
                        'http://caddy/api/admin/shops/')
        finally:
            for container in reversed(containers):
                run('docker', 'rm', '-f', '-v', container)
            run('docker', 'network', 'rm', network)


class EnvNamesTests(unittest.TestCase):
    def test_names_only_with_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            target, sample = Path(directory) / 'target.env', Path(directory) / 'sample.env'
            target.write_text('export KEPT="SENTINEL-PRIVATE-VALUE"\nOLD=SENTINEL-OTHER\n')
            sample.write_text('# [shared]\nKEPT=\nMISSING=\n# [staging]\nTUNNEL=\n# [production]\nLIVE_ONLY=\n')
            result = subprocess.run(['python3', str(ROOT / 'scripts/env-names-diff'), 'staging', '--file', str(target),
                                     '--sample', str(sample)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, 'missing MISSING\nmissing TUNNEL\nunused  OLD\n')
            self.assertNotIn('SENTINEL', result.stdout + result.stderr)

    def test_sample_lists_every_name_compose_reads(self):
        text = (ROOT / 'compose.yml').read_text() + (ROOT / 'staging/compose.staging.yml').read_text() + (ROOT / 'production/compose.production.yml').read_text()
        read = set(re.findall(r'\$\{([A-Z_][A-Z0-9_]*)', text))
        images = set(release.IMAGES)
        sample = set(re.findall(r'^([A-Z_][A-Z0-9_]*)=', (ROOT / 'env.sample').read_text(), re.M))
        self.assertEqual(read - images - {'ACCOUNT_OIDC_KEY_FILE'} - set(release.opened()) - sample, set())
