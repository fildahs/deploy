import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import release
from scripts.validate_release import IMAGES as VALIDATED, validate

ROOT = Path(__file__).resolve().parents[1]
SELECTED = {repo: 'a' * 40 for repo in release.SOURCES}


def builds(env, paused=()):
    with patch.object(release, 'PAUSED', paused):
        return {name: args for name, _, args in release.build_commands(env, SELECTED, Path('/export'))}


class BuildTests(unittest.TestCase):
    def test_sixteen_local_images_per_environment(self):
        for env in release.BRANCH:
            with patch.object(release, 'PAUSED', ()):
                commands = list(release.build_commands(env, SELECTED, Path('/export')))
            self.assertEqual(len(commands), 16)
            for variable, tag, args in commands:
                with self.subTest(env=env, image=variable):
                    self.assertEqual(tag, release.tag(env, release.IMAGES[variable][1]))
                    self.assertIn('--load', args)
                    self.assertNotIn('--push', args)
                    self.assertIn(f'com.fildah.environment={env}', args)
                    self.assertIn('linux/amd64', args)

    def test_paused_apps_are_not_checked_or_built(self):
        self.assertEqual(release.PAUSED, ('care', 'index'))
        self.assertEqual(set(release.SOURCES) - set(release.OPEN), set(release.PAUSED))
        built = builds('production', release.PAUSED)
        self.assertEqual({name for name in release.IMAGES if name not in built},
                         {'CARE_API_IMAGE', 'CARE_WORKER_IMAGE', 'CARE_WEB_IMAGE', 'INDEX_API_IMAGE', 'INDEX_WEB_IMAGE'})
        self.assertEqual(release.opened(), {'COMPOSE_PROFILES': '', 'CARE_URL': '', 'INDEX_URL': ''})

    def test_validator_and_builder_name_the_same_images(self):
        self.assertEqual({key: value[0] for key, value in VALIDATED.items()},
                         {key: value[1] for key, value in release.IMAGES.items()})

    def test_build_addresses_follow_the_environment(self):
        www = builds('staging')['WWW_WEB_IMAGE']
        self.assertIn('VITE_ACCOUNT_URL=https://fsandcube-account.fildah.com', www)
        self.assertNotIn('id=ui_token,env=UI_BUILD_TOKEN', www)
        self.assertEqual(www[-1], '/export/context-www')
        self.assertIn('id=ui_token,env=UI_BUILD_TOKEN', builds('staging')['INDEX_WEB_IMAGE'])
        self.assertIn('VITE_INDEX_URL=https://index.fildah.com', builds('production')['INDEX_WEB_IMAGE'])
        self.assertIn('VITE_BUSINESS_URL=https://stock.fildah.com', builds('production')['INDEX_WEB_IMAGE'])
        for env in release.BRANCH:
            self.assertTrue(all(url.startswith(release.HOSTS[env].split('{')[0]) for url in release.urls(env).values()))

    def test_a_release_needs_the_public_key_of_its_own_address(self):
        half = "{ x: '" + 'a' * 43 + "', y: '" + 'b' * 43 + "' }"
        text = "export const PASS_KEYS = {\n  localhost: LOCAL,\n  'fsandcube-stock.fildah.com': {\n    'abcdefgh': %s,\n  },\n  'stock.fildah.com': {},\n}\n" % half
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / release.PASS_KEYS
            path.parent.mkdir(parents=True)
            path.write_text(text)
            release.require_pass_key('staging', Path(folder))
            with self.assertRaisesRegex(ValueError, 'no public key for stock.fildah.com'):
                release.require_pass_key('production', Path(folder))
            path.write_text(text.replace("'fsandcube-stock.fildah.com': {\n    'abcdefgh': %s,\n  }" % half, "'fsandcube-stock.fildah.com': {}"))
            with self.assertRaises(ValueError):
                release.require_pass_key('staging', Path(folder))

    def test_workers_use_their_targets_and_vite_webs_build_from_ui_and_their_repo(self):
        args = builds('staging')
        self.assertEqual(args['CARE_WORKER_IMAGE'][args['CARE_WORKER_IMAGE'].index('--target') + 1], 'worker')
        self.assertEqual(args['RXCHAT_API_IMAGE'][args['RXCHAT_API_IMAGE'].index('--target') + 1], 'app')
        self.assertEqual(args['ACCOUNT_API_IMAGE'][-1], '/export/account/api')
        account = args['ACCOUNT_WEB_IMAGE']
        self.assertEqual(account[-1], '/export/context-account')
        self.assertEqual(account[account.index('-f') + 1], '/export/context-account/account/web/Dockerfile')
        self.assertEqual(args['RXCHAT_WEB_IMAGE'][-1], '/export/context-rxchat')
        self.assertIn('UNDER_CONSTRUCTION=false', args['RXCHAT_WEB_IMAGE'])

    def test_bundle_carries_only_one_environments_files(self):
        self.assertEqual(release.bundle_files('staging'),
                         ['compose.yml', 'staging/compose.staging.yml', 'staging/Caddyfile.staging', 'scripts'])
        self.assertIn('production/Caddyfile', release.bundle_files('production'))


class GateTests(unittest.TestCase):
    def test_every_repo_has_a_gate(self):
        for repo in release.SOURCES:
            self.assertTrue(release.commands(repo), repo)
        self.assertIn(('<root>', ['make', 'www-check']), release.commands('www'))
        self.assertIn((None, ['npm', 'run', 'api:check']), release.commands('index'))
        self.assertEqual(release.cwd('stock', None), release.ROOT / 'stock/web')

    def test_receipt_rejects_other_environment_sources_makefiles_urls_or_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            logs = {}
            for repo in SELECTED:
                (directory / f'{repo}.log').write_text('passed')
                logs[repo] = hashlib.sha256(b'passed').hexdigest()
            data = {'environment': 'staging', 'sources': SELECTED, 'makefiles_sha256': 'make-hash',
                    'build_urls': release.urls('staging'), 'logs': logs}
            receipt = directory / 'gates.json'
            receipt.write_text(json.dumps(data))
            with patch.object(release, 'fingerprint', return_value='make-hash'):
                release.require_receipt('staging', directory, SELECTED)
                for bad_env, bad_sources in (('production', SELECTED), ('staging', {**SELECTED, 'care': 'b' * 40})):
                    with self.assertRaises(ValueError):
                        release.require_receipt(bad_env, directory, bad_sources)
                receipt.write_text(json.dumps({**data, 'build_urls': {}}))
                with self.assertRaises(ValueError):
                    release.require_receipt('staging', directory, SELECTED)
                receipt.write_text(json.dumps(data))
                (directory / 'stock.log').write_text('tampered')
                with self.assertRaises(ValueError):
                    release.require_receipt('staging', directory, SELECTED)

    def test_selection_refuses_wrong_branch_dirty_and_unpushed(self):
        for env, answers in [('staging', ('main',)), ('production', ('staging',)), ('staging', ('staging', ' M x.py')),
                             ('production', ('main', '', 'a' * 40, 'b' * 40))]:
            with self.subTest(env=env, answers=answers), patch.object(release, 'run', side_effect=answers), self.assertRaises(ValueError):
                release.select(env, Path('/workspace'), require_pushed=True)

    def test_failed_gate_removes_old_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            receipt = directory / 'gates.json'
            receipt.write_text('old success')
            with patch.object(release, 'select', return_value=SELECTED), patch.object(release, 'fingerprint', return_value='hash'), \
                    patch.object(release.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'test')):
                with self.assertRaises(subprocess.CalledProcessError):
                    release.gate('staging', directory)
            self.assertFalse(receipt.exists())

    def test_checkpoint_reuses_only_identical_inputs_and_unchanged_log(self):
        with tempfile.TemporaryDirectory() as temp:
            checkpoint, log = Path(temp) / 'gate.json', Path(temp) / 'gate.log'
            log.write_text('passed')
            inputs = {'source': 'a' * 40, 'commands': [['test']], 'makefiles_sha256': 'original'}
            release.record_gate(checkpoint, inputs, log)
            self.assertTrue(release.reusable(checkpoint, inputs, log))
            for key, value in [('source', 'b' * 40), ('commands', [['other']]), ('makefiles_sha256', 'changed')]:
                self.assertFalse(release.reusable(checkpoint, {**inputs, key: value}, log))
            log.write_text('modified')
            self.assertFalse(release.reusable(checkpoint, inputs, log))


class VpsScriptTests(unittest.TestCase):
    def test_rollout_refuses_unknown_environment_and_other_directories_before_docker(self):
        for args, message in ((['qa', 'b', 'r'], 'staging or production'), (['staging', 'b', 'r'], 'Wrong directory'),
                              (['production', 'b', 'r'], 'Wrong directory')):
            result = subprocess.run(['bash', str(ROOT / 'scripts/rollout'), *args], cwd='/tmp', capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stderr)

    def test_old_github_production_path_is_gone(self):
        self.assertFalse((ROOT / '.github/workflows/deploy-production.yml').exists())
        self.assertFalse((ROOT / 'scripts/require_release_ci.py').exists())


class ValidationTests(unittest.TestCase):
    def artifact(self, env, directory, extra=None, paused=release.PAUSED):
        bundle, manifest = directory / 'config.tar', directory / 'release'
        caddy = 'Caddyfile.staging' if env == 'staging' else 'Caddyfile'
        with tarfile.open(bundle, 'w') as archive:
            for name in ('compose.yml', f'{env}/compose.{env}.yml', f'{env}/{caddy}',
                         'scripts/assert_config.py', 'scripts/rollout', 'scripts/validate_release.py', 'scripts/refresh-collation', 'scripts/transfer_stores.py', 'scripts/transfer_redis.py'):
                member = tarfile.TarInfo(name)
                member.size = 1
                archive.addfile(member, io.BytesIO(b'x'))
            if extra:
                archive.addfile(extra)
        data = {key: 'a' * 40 for repo, key in release.SHA_KEYS.items() if repo not in paused}
        with patch.object(release, 'PAUSED', paused):
            data.update(release.opened())
        for variable, (repo, package, _, _) in release.IMAGES.items():
            if repo in paused:
                continue
            data[variable] = release.tag(env, package)
            data[variable + '_ID'] = 'sha256:' + 'b' * 64
        data['CONFIG_SHA256'] = hashlib.sha256(bundle.read_bytes()).hexdigest()
        manifest.write_text(''.join(f'{key}={value}\n' for key, value in data.items()))
        return bundle, manifest

    def test_accepts_its_own_environment_only(self):
        with tempfile.TemporaryDirectory() as temp:
            validate('staging', *self.artifact('staging', Path(temp)))
            with self.assertRaises(SystemExit):
                validate('production', *self.artifact('staging', Path(temp)))

    def test_a_release_carries_exactly_the_apps_it_opens(self):
        with tempfile.TemporaryDirectory() as temp:
            for paused in ((), ('care',), ('index',), ('care', 'index')):
                validate('staging', *self.artifact('staging', Path(temp), paused=paused))
            bundle, manifest = self.artifact('staging', Path(temp))
            manifest.write_text(manifest.read_text().replace('COMPOSE_PROFILES=', 'COMPOSE_PROFILES=care'))
            with self.assertRaises(SystemExit):
                validate('staging', bundle, manifest)

    def test_refuses_foreign_images_invalid_ids_and_duplicate_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle, manifest = self.artifact('production', Path(temp))
            valid = manifest.read_text()
            for content in [valid.replace('fildah-production/', 'ghcr.io/fildahs/', 1), valid.replace(':current', ':main', 1),
                            valid.replace('sha256:' + 'b' * 64, 'invalid', 1), valid + 'UI_SHA=' + 'a' * 40 + '\n',
                            valid.replace('CONFIG_SHA256=', 'UNKNOWN=')]:
                manifest.write_text(content)
                with self.subTest(content=content[:20]), self.assertRaises(SystemExit):
                    validate('production', bundle, manifest)

    def test_loaded_images_need_exact_id_revision_and_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle, manifest = self.artifact('staging', Path(temp))
            labels = {'org.opencontainers.image.revision': 'a' * 40, 'com.fildah.environment': 'staging'}
            info = {'Id': 'sha256:' + 'b' * 64, 'Config': {'Labels': labels}}
            with patch('scripts.validate_release.subprocess.check_output', return_value=json.dumps([info])):
                validate('staging', bundle, manifest, check_images=True)
            for changed in [{**info, 'Id': 'sha256:' + 'c' * 64},
                            {**info, 'Config': {'Labels': {**labels, 'org.opencontainers.image.revision': 'c' * 40}}},
                            {**info, 'Config': {'Labels': {**labels, 'com.fildah.environment': 'production'}}}]:
                with self.subTest(changed=changed), patch('scripts.validate_release.subprocess.check_output', return_value=json.dumps([changed])), \
                        self.assertRaises(SystemExit):
                    validate('staging', bundle, manifest, check_images=True)

    def test_refuses_changed_archive_traversal_symlinks_and_other_environment_files(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            bundle, manifest = self.artifact('staging', directory)
            bundle.write_bytes(bundle.read_bytes() + b'tampered')
            with self.assertRaises(SystemExit):
                validate('staging', bundle, manifest)
            for name in ('../.env', '/srv/fildah/production/.env', '.env', 'production/Caddyfile'):
                member = tarfile.TarInfo(name)
                with self.subTest(name=name), self.assertRaises(SystemExit):
                    validate('staging', *self.artifact('staging', directory, member))
            member = tarfile.TarInfo('scripts/link')
            member.type = tarfile.SYMTYPE
            member.linkname = '/srv/fildah/production/.env'
            with self.assertRaises(SystemExit):
                validate('staging', *self.artifact('staging', directory, member))
