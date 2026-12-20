import copy
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import uuid

from scripts.assert_staging import assert_staging

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / 'tests/fixtures/pre-staging'
SAFE_ENV = {'PATH': os.environ['PATH'], 'HOME': os.environ.get('HOME', '/tmp'),
            'SECRET_KEY': 'placeholder-secret', 'QDRANT_API_KEY': 'placeholder-key',
            'POSTGRES_PASSWORD': 'placeholder-password'}


def run(*args, env=None):
    return subprocess.check_output(args, cwd=ROOT, env=env, text=True, stderr=subprocess.PIPE)


def config(*files, staging=False):
    return json.loads(run('docker', 'compose', '--project-directory', str(ROOT), '-p', 'staging' if staging else 'deploy',
                          '--env-file', str(ROOT / 'staging.env.sample') if staging else '/dev/null',
                          *[arg for file in files for arg in ('-f', str(file))], 'config', '--format', 'json', env=SAFE_ENV))


class ComposeCompatibilityTests(unittest.TestCase):
    def test_production_keeps_baseline_except_memory_and_website_runtime(self):
        expected = config(BASELINE / 'compose.yml')
        actual = config(ROOT / 'compose.yml')
        self.assertEqual(actual['services']['embeddings']['environment']['EMBEDDINGS_BATCH_SIZE'], '16')
        expected['services']['embeddings'] = actual['services']['embeddings']
        del expected['services']['qdrant']
        del expected['volumes']['qdrant_data']
        expected['services']['postgres']['image'] = 'pgvector/pgvector:0.8.1-pg16'
        for key in ('VAPID_PUBLIC_KEY', 'VAPID_PRIVATE_KEY', 'VAPID_SUBJECT', 'DIDIT_API_KEY', 'DIDIT_WEBHOOK_SECRET'):
            expected['x-api-secrets'][key] = ''
        for service in ('api', 'worker', 'attachment-worker', 'billing-beat'):
            definition = expected['services'][service]
            definition.get('depends_on', {}).pop('qdrant', None)
            definition['environment'] = {
                key: value for key, value in definition['environment'].items()
                if not key.startswith('QDRANT_')
            }
            definition['environment']['EMBEDDINGS_URL'] = 'http://embeddings:8080'
            for key in ('VAPID_PUBLIC_KEY', 'VAPID_PRIVATE_KEY', 'VAPID_SUBJECT', 'DIDIT_API_KEY', 'DIDIT_WEBHOOK_SECRET'):
                definition['environment'][key] = ''
            definition['depends_on']['embeddings'] = actual['services'][service]['depends_on']['embeddings']
        expected['x-api-secrets'].pop('QDRANT_API_KEY', None)
        expected['services']['fildah-web']['expose'] = ['3000']
        self.assertEqual(expected, actual)

    def test_staging_is_isolated_and_every_service_is_limited(self):
        data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        assert_staging(data)
        api_limit = int(data['services']['api']['mem_limit'])
        worker_limit = int(data['services']['worker']['mem_limit'])
        self.assertEqual(api_limit, 1024 ** 3)
        self.assertEqual(worker_limit, 1024 ** 3)
        self.assertEqual(data['services']['embeddings']['environment']['EMBEDDINGS_BATCH_SIZE'], '4')
        self.assertTrue(any(mount['source'].endswith('/Caddyfile.staging') for mount in data['services']['caddy']['volumes']))
        for key, changed in [('ports', ['80:80']), ('networks', {'foreign-network': None}), ('mem_limit', 0),
                             ('pull_policy', 'always'), ('image', 'ghcr.io/fildahs/fildah-api:main')]:
            bad = copy.deepcopy(data)
            bad['services']['api'][key] = changed
            with self.subTest(key=key), self.assertRaises(AssertionError):
                assert_staging(bad)
        for collection in ('volumes', 'networks'):
            bad = copy.deepcopy(data)
            next(iter(bad[collection].values()))['external'] = True
            with self.subTest(collection=collection), self.assertRaises(AssertionError):
                assert_staging(bad)

    def test_staging_ssr_services_receive_runtime_access_credentials(self):
        with mock.patch.dict(SAFE_ENV, {
            'CF_ACCESS_CLIENT_ID': 'synthetic-access-id',
            'CF_ACCESS_CLIENT_SECRET': 'synthetic-access-secret',
        }):
            data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        # index-web and site-web read their APIs inside the network, without Access.
        for name in ('business-web',):
            with self.subTest(service=name):
                environment = data['services'][name]['environment']
                self.assertEqual(environment['CF_ACCESS_CLIENT_ID'], 'synthetic-access-id')
                self.assertEqual(environment['CF_ACCESS_CLIENT_SECRET'], 'synthetic-access-secret')

    def test_account_media_is_shared_read_only_with_web(self):
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account'}):
            data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        api_mount = next(mount for mount in data['services']['account-api']['volumes']
                         if mount['target'] == '/app/media')
        web_mount = next(mount for mount in data['services']['account-web']['volumes']
                         if mount['target'] == '/var/lib/account-media')
        self.assertEqual(api_mount['source'], web_mount['source'])
        self.assertTrue(web_mount['read_only'])

    def test_private_files_never_reach_a_web_image(self):
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account,stock', 'STOCK_SECRET_KEY': 'synthetic'}):
            data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        for product in ('account', 'stock'):
            private = next(mount['source'] for mount in data['services'][f'{product}-api']['volumes']
                           if mount['target'] == '/app/private')
            web = data['services'][f'{product}-web'].get('volumes', [])
            self.assertNotIn(private, [mount['source'] for mount in web])

    def test_index_runs_on_its_own_profile_and_keeps_its_media_from_the_web_image(self):
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account,stock,index', 'STOCK_SECRET_KEY': 'synthetic',
                                        'INDEX_SECRET_KEY': 'synthetic'}):
            data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        services = data['services']
        media = next(mount['source'] for mount in services['index-api']['volumes'] if mount['target'] == '/app/media')
        self.assertNotIn(media, [mount['source'] for mount in services['index-web'].get('volumes', [])])
        self.assertEqual(services['index-web']['environment']['INDEX_API_URL'], 'http://index-api:8000')
        self.assertEqual(services['index-beat']['command'][:4], ['celery', '-A', 'config', 'beat'])
        self.assertEqual(services['index-api']['environment']['FILDAH_ENVIRONMENT'], 'staging')
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account'}):
            plain = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)['services']
        self.assertFalse({'index-api', 'index-worker', 'index-beat', 'index-web'} & set(plain))

    def test_site_runs_on_its_own_profile_and_replaces_fildah_web(self):
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account,site', 'SITE_SECRET_KEY': 'synthetic'}):
            data = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)
        services = data['services']
        self.assertNotIn('fildah-web', services)
        self.assertEqual(services['site-web']['environment']['SITE_API_URL'], 'http://site-api:8000')
        self.assertEqual(services['site-api']['environment']['FILDAH_ENVIRONMENT'], 'staging')
        media = next(mount['source'] for mount in services['site-api']['volumes'] if mount['target'] == '/app/media')
        self.assertNotIn(media, [mount['source'] for mount in services['site-web'].get('volumes', [])])
        with mock.patch.dict(SAFE_ENV, {'COMPOSE_PROFILES': 'care,business,account'}):
            plain = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)['services']
        self.assertFalse({'site-api', 'site-web', 'fildah-web'} & set(plain))

    def test_caddy_production_changes_only_redirect_and_website_port(self):
        def adapt(file):
            return json.loads(run('docker', 'run', '--rm', '--network', 'none',
                                  '-e', 'CADDY_ACME_EMAIL=placeholder@example.invalid',
                                  '-v', f'{file}:/etc/caddy/Caddyfile:ro', 'caddy:2.8-alpine',
                                  'caddy', 'adapt', '--config', '/etc/caddy/Caddyfile'))
        actual = adapt(ROOT / 'Caddyfile')
        routes = [route for server in actual['apps']['http']['servers'].values()
                  for route in server.get('routes', [])]
        bare = next(route for route in routes if route.get('match') == [{'host': ['fildah.com']}])
        handler = bare['handle'][0]['routes'][0]['handle'][0]
        self.assertEqual(handler, {'handler': 'static_response', 'status_code': 301,
                                  'headers': {'Location': ['https://www.fildah.com{http.request.uri}']}})
        www = next(route for route in routes if route.get('match') == [{'host': ['www.fildah.com']}])
        self.assertEqual(www['handle'][0]['routes'][0]['handle'][-1]['upstreams'], [{'dial': 'fildah-web:3000'}])
        auth = next(route for route in routes if route.get('match') == [{'host': ['auth.fildah.com']}])
        self.assertEqual(auth['handle'][0]['routes'][0]['handle'][0],
                         {'handler': 'static_response', 'status_code': 301,
                          'headers': {'Location': ['https://account.fildah.com{http.request.uri}']}})
        # Reverse the intended website port and redirect before comparing the frozen baseline.
        text = (ROOT / 'Caddyfile').read_text()
        text = text.replace('fildah.com {\n\tredir https://www.fildah.com{uri} permanent\n}\n', '')
        text = text.replace('\t# RxChat\'s /api/admin/ is for the Console over the private network only.\n'
                            '\thandle /api/admin/* {\n\t\trespond 404\n\t}\n', '')
        text = text.replace('fildah-web:3000', 'fildah-web:80')
        text = text.replace('{$FILDAH_HOSTS:www.fildah.com}', '{$FILDAH_HOSTS:fildah.com, www.fildah.com}')
        text = text.replace('redir https://{$ACCOUNT_HOST:account.fildah.com}{uri} permanent',
                            'encode zstd gzip\n\treverse_proxy auth-web:80')
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / 'Caddyfile'
            original.write_text(text)
            digest = hashlib.sha256(json.dumps(adapt(original), sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest, (BASELINE / 'Caddyfile.sha256').read_text().strip())

    def test_staging_proxy_has_exactly_nine_hosts(self):
        env = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)['services']['caddy']['environment']
        args = ['docker', 'run', '--rm', '--network', 'none',
                '-v', f'{ROOT / "Caddyfile.staging"}:/etc/caddy/Caddyfile:ro']
        for key, value in env.items():
            args.extend(['-e', f'{key}={value}'])
        data = json.loads(run(*args, 'caddy:2.8-alpine', 'caddy', 'adapt', '--config', '/etc/caddy/Caddyfile'))
        hosts = {host for server in data['apps']['http']['servers'].values()
                 for route in server.get('routes', []) for match in route.get('match', [])
                 for host in match.get('host', [])}
        self.assertEqual(hosts, {f'fsandcube-{name}.fildah.com' for name in
                                ('www', 'auth', 'api', 'console', 'care', 'index', 'business', 'account', 'stock')})

    def test_every_staging_host_refuses_admin_paths(self):
        env = config(ROOT / 'compose.yml', ROOT / 'compose.staging.yml', staging=True)['services']['caddy']['environment']
        args = ['docker', 'run', '--rm', '--network', 'none',
                '-v', f'{ROOT / "Caddyfile.staging"}:/etc/caddy/Caddyfile:ro']
        for key, value in env.items():
            args.extend(['-e', f'{key}={value}'])
        data = json.loads(run(*args, 'caddy:2.8-alpine', 'caddy', 'adapt', '--config', '/etc/caddy/Caddyfile'))
        for server in data['apps']['http']['servers'].values():
            for route in server.get('routes', []):
                if not any(match.get('host') for match in route.get('match', [])):
                    continue
                # Encoding only wraps the answer; the first route that answers is the 404.
                steps = [step for step in route['handle'][0]['routes'] if step['handle'][0]['handler'] != 'encode']
                self.assertEqual(steps[0]['match'], [{'path': ['/api/admin/*']}], route['match'])
                self.assertEqual(steps[0]['handle'][0]['routes'][0]['handle'][0], {'handler': 'static_response', 'status_code': 404})

    def test_production_proxy_starts_without_upstream_containers(self):
        name = 'fildah-proxy-start-' + uuid.uuid4().hex[:10]
        run('docker', 'run', '-d', '--name', name, '--network', 'none',
            '-e', 'CADDY_ACME_EMAIL=placeholder@example.invalid',
            '-v', f'{ROOT / "Caddyfile"}:/etc/caddy/Caddyfile:ro', 'caddy:2.8-alpine')
        try:
            for attempt in range(30):
                try:
                    config_data = json.loads(run('docker', 'exec', name, 'wget', '-qO-', 'http://127.0.0.1:2019/config/'))
                    self.assertIn('http', config_data['apps'])
                    break
                except subprocess.CalledProcessError:
                    if attempt == 29:
                        self.fail('Proxy failed to start: ' + run('docker', 'logs', name))
                    time.sleep(0.2)
        finally:
            run('docker', 'rm', '-f', '-v', name)

    def test_env_diff_never_prints_values(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target.env'
            sample = Path(directory) / 'sample.env'
            target.write_text('export KEPT="SENTINEL-PRIVATE-VALUE"\n')
            sample.write_text('KEPT=placeholder\nMISSING=placeholder\n')
            result = run('python3', str(ROOT / 'scripts/env-names-diff'), str(target), '--sample', str(sample))
            self.assertEqual(result, 'MISSING\n')


class ProxyHeaderTests(unittest.TestCase):
    def test_tunnel_https_and_real_client_ip_survive_staging_caddy(self):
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
                run('docker', 'run', '-d', '--name', upstream, '--network', network, '--network-alias', 'api',
                    '--network-alias', 'account-web',
                    '-v', f'{echo}:/etc/nginx/conf.d/default.conf:ro',
                    '-v', f'{ROOT.parent / "account/web/nginx.conf"}:/etc/nginx/conf.d/account.conf:ro',
                    '-v', f'{media}:/var/lib/account-media:ro', 'nginx:1.27-alpine')
                containers.append(upstream)
                args = ['docker', 'run', '-d', '--name', caddy, '--network', network, '--network-alias', 'caddy',
                        '-v', f'{ROOT / "Caddyfile.staging"}:/etc/caddy/Caddyfile:ro']
                env = {'API_HOST': 'http://staging-api.test', 'AUTH_HOST': 'http://auth.test',
                       'FILDAH_HOSTS': 'http://www.test', 'INDEX_HOST': 'http://index.test',
                       'CARE_HOST': 'http://care.test', 'CONSOLE_HOST': 'http://console.test', 'BUSINESS_HOST': 'http://business.test',
                       'ACCOUNT_HOST': 'http://account.test', 'STOCK_HOST': 'http://stock.test',
                       'CADDY_ACME_EMAIL': 'placeholder@example.invalid', 'CADDY_TRUSTED_PROXIES': subnet,
                       'STAGING_PROXY_HEADERS': 'header_up X-Forwarded-Proto {http.request.header.X-Forwarded-Proto}'}
                for key, value in env.items():
                    args.extend(['-e', f'{key}={value}'])
                run(*args, 'caddy:2.8-alpine')
                containers.append(caddy)
                for attempt in range(30):
                    try:
                        result = json.loads(run('docker', 'exec', upstream, 'wget', '-qO-',
                            '--header=Host: staging-api.test', '--header=Cf-Connecting-Ip: 203.0.113.77',
                            '--header=X-Forwarded-Proto: https', 'http://caddy/'))
                        break
                    except subprocess.CalledProcessError:
                        if attempt == 29:
                            self.fail('Disposable staging proxy did not become ready: ' + run('docker', 'logs', caddy))
                        time.sleep(0.2)
                self.assertEqual(result, {'scheme': 'https', 'client': '203.0.113.77'})
                avatar = run('docker', 'exec', upstream, 'wget', '-qO-',
                             '--header=Host: account.test', 'http://caddy/api/media/photos/avatar.jpg')
                self.assertEqual(avatar, 'synthetic-avatar')
                with self.assertRaises(subprocess.CalledProcessError):
                    run('docker', 'exec', upstream, 'wget', '-qO-',
                        '--header=Host: account.test', 'http://caddy/api/media/photos/missing.jpg')
        finally:
            for container in reversed(containers):
                run('docker', 'rm', '-f', '-v', container)
            run('docker', 'network', 'rm', network)
