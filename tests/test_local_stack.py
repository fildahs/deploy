import importlib.util
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import local_stack as stack


class RequirementsTests(unittest.TestCase):
    def test_stack_age(self):
        self.assertEqual(stack.age(59), 'under 1 min')
        self.assertEqual(stack.age(60), '1 min')
        self.assertEqual(stack.age(3600), '1 hr')
        self.assertEqual(stack.age(7380), '2 hrs 3 mins')

    def test_cold_starts_and_optional_features(self):
        for app in stack.APPS:
            services, stores = stack.requirements([app])
            self.assertIn(app+'-api', services)
            self.assertIn(app+'-web', services)
            self.assertEqual('qdrant' in stores, app == 'rxchat')
            self.assertEqual('account-api' in services, app != 'www')
            self.assertEqual('console-api' in services, app == 'console')
            if app == 'care':
                self.assertNotIn('stock-api', services)
            if app in stack.BACKGROUND:
                self.assertIn(app+'-worker', services)
                self.assertIn(app+'-beat', services)

    def test_infra_and_all_are_truthful(self):
        self.assertEqual(stack.requirements(['infra']), ([], set(stack.STORES)))
        services, stores = stack.requirements(stack.APPS)
        self.assertEqual(len(services), 20)
        self.assertEqual(stores, set(stack.STORES))

    def test_repeated_dependencies_are_not_duplicated(self):
        for order in (['rxchat','index'], ['index','rxchat']):
            services, stores = stack.requirements(order)
            self.assertEqual(services.count('account-api'), 1)
            self.assertEqual(stack.requirements(order), stack.requirements(order+order))

    def test_qdrant_key_is_required_only_when_qdrant_is_requested(self):
        with patch.object(stack, 'compose_env', return_value={}), \
             patch.object(stack.subprocess, 'run') as run:
            stack.compose('up', '-d', 'postgres', 'redis')
            run.assert_called_once()
            run.reset_mock()
            with self.assertRaisesRegex(RuntimeError, 'QDRANT_API_KEY'):
                stack.compose('up', '-d', 'qdrant')
            run.assert_not_called()

    def test_failed_spawn_without_process_identity_is_not_alive(self):
        self.assertFalse(stack.alive({'pid': 999999999, 'start': None}))

    def test_unmanaged_listener_is_never_stopped(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0)); listener.listen()
            with self.assertRaisesRegex(RuntimeError, 'occupied'):
                stack.free_port(listener.getsockname()[1])
            self.assertGreater(listener.fileno(), 0)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patches = [patch.object(stack, 'RUN', Path(self.temp.name)),
                        patch.object(stack, 'running_stores', return_value={'postgres','redis','qdrant'}),
                        patch.object(stack, 'compose'), patch.object(stack, 'ready', return_value=True),
                        patch.object(stack, 'free_port'), patch.object(stack, 'alive', side_effect=lambda r: bool(r)),
                        patch.object(stack, 'start', side_effect=lambda n: {'pid': 42, 'start':'x', 'created':0}),
                        patch.object(stack, 'stop'), patch.object(stack.urllib.request, 'urlopen')]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.mocks[-1].return_value.__enter__.return_value.status = 200
        self.state={'requests': [], 'services':{}}

    def test_both_orders_repeated_start_last_user_and_explicit_account(self):
        for order in [('rxchat','index'), ('index','rxchat')]:
            self.state={'requests': [], 'services':{}}
            stack.change(self.state, 'up-'+order[0])
            pid = self.state['services']['account-api']
            stack.change(self.state, 'up-'+order[1])
            stack.change(self.state, 'up-'+order[1])
            self.assertIs(self.state['services']['account-api'], pid)
            stack.change(self.state, 'down-'+order[0])
            self.assertIn('account-api', self.state['services'])
            stack.change(self.state, 'up-account')
            stack.change(self.state, 'down-'+order[1])
            self.assertEqual(set(self.state['services']), {'account-api','account-web'})
            stack.change(self.state, 'down-account')
            self.assertFalse(self.state['services'])

    def test_infra_pin_release_retains_required_stores(self):
        stack.change(self.state,'up-infra')
        stack.change(self.state,'up-index')
        stack.change(self.state,'down-index')
        self.assertEqual(self.state['requests'], ['infra'])
        stack.change(self.state,'up-index')
        self.mocks[2].reset_mock()
        stack.change(self.state,'down-infra')
        self.mocks[2].assert_called_once_with('stop','qdrant')
        stack.change(self.state,'down-all')
        self.assertFalse(self.state['requests'])
        self.assertFalse(self.state['services'])

    def test_failed_start_rolls_back_only_new_processes(self):
        stack.change(self.state,'up-account')
        previous=self.state['services'].copy()
        with patch.object(stack, 'ready', side_effect=lambda n,r: n != 'index-api'), \
             patch.object(stack.time, 'monotonic', side_effect=[0, 0, 0, 100]):
            with self.assertRaisesRegex(RuntimeError,'did not become ready'):
                stack.change(self.state,'up-index')
        self.assertEqual(self.state['services'], previous)
        self.assertEqual(self.state['requests'], ['account'])

    def test_stop_failure_preserves_store_and_state(self):
        stack.change(self.state,'up-index')
        self.mocks[7].side_effect=RuntimeError('stop failed')
        self.mocks[2].reset_mock()
        with self.assertRaisesRegex(RuntimeError,'stop failed'):
            stack.change(self.state,'down-index')
        self.mocks[2].assert_not_called()
        self.assertEqual(self.state['requests'], ['index'])


if __name__ == '__main__':
    unittest.main()

class ProcessRecoveryTests(unittest.TestCase):
    def test_dead_supervisor_descendants_are_recovered_without_signalling_foreign_process(self):
        import os
        import signal
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            run=root/'run'; run.mkdir()
            child_script=root/'child.py'
            child_script.write_text('import os,pathlib,time\npathlib.Path("child.pid").write_text(str(os.getpid()))\ntime.sleep(120)\n')
            (root/'Makefile').write_text(f'_run-index-api:\n\t@{sys.executable} {child_script}\n')
            token=uuid.uuid4().hex
            module=Path(stack.__file__).resolve()
            code=f'import sys;sys.path.insert(0,{str(module.parent)!r});import local_stack as s;from pathlib import Path;s.ROOT=Path({str(root)!r});s.RUN=Path({str(run)!r});s.serve("index-api")'
            supervisor=subprocess.Popen([sys.executable,'-c',code],start_new_session=True,
                                         env={**os.environ,'FILDAH_LOCAL_LEASE':token},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            foreign=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)'],start_new_session=True)
            record={'pid':supervisor.pid,'start':stack.identity(supervisor.pid),'token':token,'created':time.monotonic()}
            try:
                deadline=time.monotonic()+5
                while not (root/'child.pid').exists():
                    if time.monotonic()>deadline:
                        self.fail('Synthetic service did not start')
                    time.sleep(.02)
                child_pid=int((root/'child.pid').read_text())
                os.kill(supervisor.pid,signal.SIGKILL); supervisor.wait(timeout=5)
                self.assertFalse(stack.alive(record))
                self.assertIsNotNone(stack.identity(child_pid))
                self.assertTrue(stack.process_groups(record))
                stack.stop('index-api',record)
                self.assertFalse(stack.process_groups(record))
                self.assertIsNone(stack.identity(child_pid))
                self.assertIsNone(foreign.poll())
            finally:
                stack.stop('index-api',record)
                if supervisor.poll() is None:
                    supervisor.kill();supervisor.wait()
                foreign.terminate();foreign.wait(timeout=5)
