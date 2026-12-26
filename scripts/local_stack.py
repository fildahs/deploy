#!/usr/bin/env python3
"""Background local lifecycle. Explicit requests own dependency requirements."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / '.local/stack'
APPS = ('account', 'www', 'console', 'rxchat', 'care', 'index', 'stock')
STORES = ('postgres', 'redis', 'qdrant')
PORTS = dict(zip(('www', 'console', 'account', 'rxchat', 'care', 'index', 'stock'), range(8000, 8007)))
BACKGROUND = {'care', 'rxchat', 'index'}


def requirements(requests):
    apps = set(requests) & set(APPS)
    if 'all' in requests:
        apps.update(APPS)
    if apps - {'account', 'www'}:
        apps.add('account')
    stores = {'postgres', 'redis'} if apps else set()
    if 'rxchat' in apps:
        stores.add('qdrant')
    if {'infra', 'all'} & set(requests):
        stores.update(STORES)
    services = []
    for app in APPS:
        if app in apps:
            services.extend([f'{app}-api', f'{app}-web'])
            if app in BACKGROUND:
                services.extend([f'{app}-worker', f'{app}-beat'])
    return services, stores


def read_state():
    try:
        return json.loads((RUN / 'state.json').read_text())
    except FileNotFoundError:
        return {'requests': [], 'services': {}}


def save(state):
    temp = RUN / 'state.tmp'
    temp.write_text(json.dumps(state, indent=2) + '\n')
    temp.replace(RUN / 'state.json')


def identity(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except (OSError, IndexError):
        return None


def alive(record):
    return bool(record and record.get('start') is not None and identity(record['pid']) == record['start'])


def process_groups(record):
    """Recover our descendants even when their supervisor died; never trust a reused PID."""
    if not record or not record.get('token'):
        return set()
    marker = os.fsencode('FILDAH_LOCAL_LEASE=' + record['token'])
    groups = set()
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            fields = (path / 'stat').read_text().rsplit(') ', 1)[1].split()
            if fields[0] != 'Z' and marker in (path / 'environ').read_bytes().split(b'\0'):
                groups.add(int(fields[2]))
        except (OSError, IndexError, ValueError):
            continue
    return groups


def live_group(pgid):
    for path in Path('/proc').iterdir():
        if path.name.isdigit():
            try:
                fields = (path / 'stat').read_text().rsplit(') ', 1)[1].split()
                if fields[0] != 'Z' and int(fields[2]) == pgid:
                    return True
            except (OSError, IndexError, ValueError):
                continue
    return False


def free_port(port):
    for family, kind, proto, _, address in socket.getaddrinfo('localhost', port, type=socket.SOCK_STREAM):
        with socket.socket(family, kind, proto) as probe:
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(address)
            except OSError:
                raise RuntimeError(f'localhost:{port} is occupied; stop its owner before retrying.') from None


def service_port(name):
    app, kind = name.rsplit('-', 1)
    return PORTS[app] + ( -2830 if kind == 'web' else 0) if kind in ('api', 'web') else None


def compose_env():
    # Capture internally; never display the host-managed environment.
    result = subprocess.run(['bash', '-ec', 'set -a; source "$1"; env -0', 'local-env',
                             str(ROOT / 'deploy/staging/.env')], capture_output=True, check=True)
    values = dict(pair.split(b'=', 1) for pair in result.stdout.split(b'\0') if b'=' in pair)
    env = {k: v for k, v in os.environ.items() if not k.startswith('COMPOSE_')}
    for key in ('POSTGRES_USER', 'POSTGRES_DB', 'POSTGRES_PASSWORD', 'QDRANT_API_KEY'):
        if key.encode() in values:
            env[key] = os.fsdecode(values[key.encode()])
    return env


def compose(*args, capture=False):
    if args and args[0] == 'up' and 'qdrant' in args:
        if not compose_env().get('QDRANT_API_KEY'):
            raise RuntimeError('QDRANT_API_KEY is required when starting Qdrant.')
        volume = 'rxchat-local_rxchat_qdrant'
        owners = subprocess.check_output(['docker', 'ps', '--filter', f'volume={volume}', '--format', '{{.Names}}'], text=True).split()
        if set(owners) - {'fildah-local-qdrant'}:
            raise RuntimeError('Qdrant volume has another active writer; stop it before startup.')
        probe = subprocess.run(['docker', 'volume', 'inspect', volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if probe.returncode:
            subprocess.run(['docker', 'volume', 'create', volume], stdout=subprocess.DEVNULL, check=True)
    return subprocess.run(['docker', 'compose', '-p', 'fildah-local', '-f', str(ROOT / 'deploy/compose.local.yml'),
                           '--env-file', '/dev/null', *args], env=compose_env(), check=True,
                          stdout=subprocess.PIPE if capture else None, text=True)


def running_stores():
    output = compose('ps', '--status', 'running', '--services', capture=True).stdout
    return set(output.split()) & set(STORES)


def ready(name, record):
    if not alive(record):
        return False
    if name.endswith('-beat'):
        return time.monotonic() - record['created'] >= 2
    if name.endswith('-worker'):
        check = subprocess.run(['make', '--no-print-directory', f'_ping-{name}'], cwd=ROOT,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
        return check.returncode == 0 and 'pong' in check.stdout
    try:
        path = '/api/health/' if name.endswith('-api') else '/'
        with urllib.request.urlopen(f'http://localhost:{service_port(name)}{path}', timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def start(name):
    token = uuid.uuid4().hex
    with (RUN / f'{name}.log').open('ab') as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'serve', name],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                 env={**os.environ, 'FILDAH_LOCAL_LEASE': token})
    return {'pid': child.pid, 'start': identity(child.pid), 'created': time.monotonic(), 'token': token}


def stop(name, record):
    if alive(record):
        try:
            os.kill(record['pid'], signal.SIGTERM)
        except ProcessLookupError:
            pass
    else:
        for group in process_groups(record):
            try:
                os.killpg(group, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.monotonic() + 35
    while (alive(record) or process_groups(record)) and time.monotonic() < deadline:
        time.sleep(.1)
    # Only groups bearing our unique inherited lease can be recovered/killed.
    for group in process_groups(record):
        try:
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 5
    while process_groups(record) and time.monotonic() < deadline:
        time.sleep(.1)
    if alive(record) or process_groups(record):
        raise RuntimeError(f'{name} has not stopped; stores retained. Inspect its log.')


def serve(name):
    # One lock per process tree also protects against a stale/missing state file.
    with (RUN / f'{name}.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stopping = False
        def request_stop(_sig, _frame):
            nonlocal stopping
            stopping = True
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, request_stop)
        child = subprocess.Popen(['make', '--no-print-directory', f'_run-{name}'], cwd=ROOT, start_new_session=True)
        try:
            while not stopping and child.poll() is None:
                time.sleep(.1)
        finally:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    child.poll()
                    if not live_group(child.pid):
                        break
                    time.sleep(.1)
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        return 0 if stopping else (child.returncode or 1)


def change(state, command):
    action, target = command.split('-', 1)
    requested = set(state['requests'])
    if action == 'up':
        # Expand all into explicit app requests; stopping one app then behaves normally.
        requested.update(APPS if target == 'all' else [target])
    elif target == 'all':
        requested.clear()
    else:
        requested.discard(target)
    desired, stores = requirements(requested)
    old_stores = running_stores()
    added = []
    try:
        if action == 'up':
            for name in desired:
                if not alive(state['services'].get(name)):
                    stop(name, state['services'].get(name))
                    port = service_port(name)
                    if port:
                        free_port(port)
            if stores:
                compose('up', '-d', '--wait', '--wait-timeout', '60', *sorted(stores))
            # Qdrant's image has no healthcheck tool; probe its HTTP readiness here.
            if 'qdrant' in stores:
                for attempt in range(60):
                    try:
                        with urllib.request.urlopen('http://127.0.0.1:6343/readyz', timeout=2) as response:
                            if response.status == 200:
                                break
                    except OSError:
                        pass
                    time.sleep(.5)
                else:
                    raise RuntimeError('Qdrant did not become ready.')
            for name in desired:
                if not alive(state['services'].get(name)):
                    record = start(name)
                    state['services'][name] = record
                    added.append(name)
                    save(state)  # recoverable even if the invoking terminal disappears
                record = state['services'][name]
                deadline = time.monotonic() + 60
                while not ready(name, record):
                    if not alive(record) or time.monotonic() > deadline:
                        raise RuntimeError(f'{name} did not become ready; inspect .local/stack/{name}.log. Setup and migrations are explicit.')
                    time.sleep(.3)
        for name in reversed(list(state['services'])):
            if name not in desired:
                stop(name, state['services'][name])
                del state['services'][name]
        unused = (set(STORES) if target == 'all' and action == 'down' else old_stores) - stores
        if unused:
            compose('stop', *sorted(unused))
        state['requests'] = sorted(requested)
        save(state)
    except BaseException:
        for name in reversed(added):
            stop(name, state['services'][name])
            del state['services'][name]
        # Keep pre-existing dependencies and requests after failed startup.
        new_stores = running_stores() - old_stores
        if new_stores:
            compose('stop', *sorted(new_stores))
        save(state)
        raise
    print('Running: ' + (', '.join(state['requests']) or '(none)'))
    if action == 'up':
        started = [r['created'] for r in state['services'].values() if 'created' in r]
        if started:
            print(f"Running for {age(time.monotonic() - min(started))}. Stop with make down-<app>, or make down-all.")


def age(seconds):
    if seconds < 60:
        return 'under 1 min'
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hr{'s' if hours != 1 else ''}")
    if minutes:
        parts.append(f"{minutes} min{'s' if minutes != 1 else ''}")
    return ' '.join(parts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = ['status', 'check-infra', 'serve']
    commands += [f'{verb}-{target}' for verb in ('up', 'down', 'logs') for target in (*APPS, 'infra', 'all')]
    parser.add_argument('command', choices=commands)
    parser.add_argument('service', nargs='?')
    args = parser.parse_args(argv)
    RUN.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.umask(0o077)
    if args.command == 'serve':
        valid = requirements(APPS)[0]
        if args.service not in valid:
            parser.error('Unknown service')
        return serve(args.service)
    with (RUN / 'lifecycle.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state()
        if args.command == 'status':
            print('Running: ' + (', '.join(state['requests']) or '(none)'))
            for name, record in state['services'].items():
                print(name + ': ' + ('running' if alive(record) else ('FAILED (orphan children)' if process_groups(record) else 'FAILED')))
            compose('ps', '--all')
        elif args.command == 'check-infra':
            for store, command in [('postgres', ['sh', '-c', 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"']),
                                   ('redis', ['redis-cli', 'ping'])]:
                compose('exec', '-T', store, *command, capture=True)
        elif args.command.startswith('logs-'):
            target = args.command[5:]
            if target in ('infra', 'all'):
                compose('logs', '--tail', '100', *STORES)
            names = requirements(APPS if target == 'all' else [target])[0]
            for name in names:
                path = RUN / f'{name}.log'
                if path.exists():
                    print(f'== {name} ==\n' + '\n'.join(path.read_text(errors='replace').splitlines()[-100:]))
        else:
            change(state, args.command)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        # subprocess exceptions contain command arguments only, never an expanded env.
        print(f'Local stack: {error}', file=sys.stderr)
        sys.exit(1)
