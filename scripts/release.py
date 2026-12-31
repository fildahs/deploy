#!/usr/bin/env python3
"""Local release gates and committed-only images for staging or production.

Staging builds from each repo's `staging` branch, production from `main`; each
checkout must be on that branch, clean and pushed. No command here connects to
the VPS, pushes images or reads an env file: transfer-images and rollout do the
approved remote steps.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
BRANCH = {'staging': 'staging', 'production': 'main'}
SOURCES = ('ui', 'account', 'stock', 'care', 'rxchat', 'index', 'console', 'www', 'deploy')
# Left out of staging and production: not checked, built or started. Remove a name to open that app.
PAUSED = ('care', 'index')
OPTIONAL = ('care', 'index')
OPEN = tuple(repo for repo in SOURCES if repo not in PAUSED)
SHA_KEYS = {repo: repo.upper() + '_SHA' for repo in SOURCES}
# variable: (repo, package, Dockerfile folder, target). A folder under web/ that
# copies ../../ui builds from a workspace context holding just ui/ and that repo.
IMAGES = {
    'ACCOUNT_API_IMAGE': ('account', 'account-api', 'api', None),
    'ACCOUNT_WEB_IMAGE': ('account', 'account-web', 'web', None),
    'STOCK_API_IMAGE': ('stock', 'stock-api', 'api', None),
    'STOCK_WEB_IMAGE': ('stock', 'stock-web', 'web', None),
    'CARE_API_IMAGE': ('care', 'care-api', 'api', 'app'),
    'CARE_WORKER_IMAGE': ('care', 'care-worker', 'api', 'worker'),
    'CARE_WEB_IMAGE': ('care', 'care-web', 'web', None),
    'RXCHAT_API_IMAGE': ('rxchat', 'rxchat-api', 'api', 'app'),
    'RXCHAT_WORKER_IMAGE': ('rxchat', 'rxchat-worker', 'api', 'worker'),
    'RXCHAT_WEB_IMAGE': ('rxchat', 'rxchat-web', 'web', None),
    'INDEX_API_IMAGE': ('index', 'index-api', 'api', None),
    'INDEX_WEB_IMAGE': ('index', 'index-web', 'web', None),
    'CONSOLE_API_IMAGE': ('console', 'console-api', 'api', None),
    'CONSOLE_WEB_IMAGE': ('console', 'console-web', 'web', None),
    'WWW_API_IMAGE': ('www', 'www-api', 'api', None),
    'WWW_WEB_IMAGE': ('www', 'www-web', 'web', None),
}
WORKSPACE_CONTEXT = {'account', 'stock', 'care', 'rxchat', 'console', 'www'}
# The web that installs @fildah/ui from its private git tag.
UI_TOKEN = {'INDEX_WEB_IMAGE'}
HOSTS = {'staging': 'https://fsandcube-{}.fildah.com', 'production': 'https://{}.fildah.com'}
URL_HOSTS = {'VITE_WWW_URL': 'www', 'VITE_ACCOUNT_URL': 'account', 'VITE_RXCHAT_URL': 'rxchat',
             'VITE_CARE_URL': 'care', 'VITE_STOCK_URL': 'stock', 'VITE_INDEX_URL': 'index',
             # Index still names Fildah Business; Stock took its place.
             'VITE_BUSINESS_URL': 'stock'}
BUILD_ARGS = {
    'INDEX_WEB_IMAGE': ('VITE_BUSINESS_URL', 'VITE_WWW_URL', 'VITE_INDEX_URL'),
    'WWW_WEB_IMAGE': ('VITE_WWW_URL', 'VITE_ACCOUNT_URL', 'VITE_RXCHAT_URL', 'VITE_CARE_URL',
                       'VITE_STOCK_URL', 'VITE_INDEX_URL'),
}
MAKEFILES = (ROOT / 'Makefile',)
PASS_KEYS = 'web/src/lib/passKeys.ts'


def urls(env):
    return {name: HOSTS[env].format(host) for name, host in URL_HOSTS.items()}


def run(args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def select(env, root=ROOT, require_pushed=False):
    branch, result = BRANCH[env], {}
    for repo in OPEN:
        path = root / repo
        if run(['git', 'branch', '--show-current'], cwd=path) != branch:
            raise ValueError(f'{repo}: checkout must be {branch}')
        if run(['git', 'status', '--porcelain'], cwd=path):
            raise ValueError(f'{repo}: commit or resolve working-tree changes first')
        sha = run(['git', 'rev-parse', 'HEAD'], cwd=path)
        # The runbook fetches first; this refuses commits that are not on the remote.
        if require_pushed and sha != run(['git', 'rev-parse', f'origin/{branch}'], cwd=path):
            raise ValueError(f'{repo}: selected commit must match origin/{branch}')
        result[repo] = sha
    return result


def require_pass_key(env, stock):
    """Without the public half for this address, no counter could sell offline."""
    host = HOSTS[env].format('stock').removeprefix('https://')
    listed = re.search(rf"'{re.escape(host)}':\s*\{{(.*?)\n?\s*\}},?\n(?=\s*'|\}})", (stock / PASS_KEYS).read_text(), re.DOTALL)
    if listed is None or not re.search(r"x:\s*'[\w-]{43}',\s*y:\s*'[\w-]{43}'", listed[1]):
        raise ValueError(f'stock: {PASS_KEYS} has no public key for {host}')


def fingerprint():
    return hashlib.sha256(b''.join(path.read_bytes() for path in MAKEFILES)).hexdigest()


def web(*extra):
    return [(None, ['npm', 'run', 'lint']), (None, ['npm', 'run', 'typecheck']), (None, ['npm', 'test']),
            (None, ['npm', 'run', 'build'])] + [(None, command) for command in extra]


def commands(repo):
    """(folder under the repo, or None for its web/ or the repo itself; command)."""
    if repo == 'deploy':
        return [('.', ['python3', '-m', 'unittest', 'discover', '-s', 'tests', '-v'])]
    if repo == 'ui':
        return [('.', ['npm', 'run', 'lint']), ('.', ['npm', 'run', 'typecheck']), ('.', ['npm', 'test']),
                ('.', ['npm', 'run', 'build']), ('.', ['npm', 'run', 'check:dist'])]
    make = {'rxchat': ('rxchat', 'RXCHAT_ARGS=test apps --noinput'), 'account': ('account', 'ACCOUNT_ARGS=test --noinput'), 'stock': ('stock', 'STOCK_ARGS=test tests --noinput'),
            'care': ('care', 'CARE_ARGS=test apps --noinput'), 'index': ('index', 'INDEX_ARGS=test apps --noinput'),
            'console': ('console', 'CONSOLE_ARGS=test tests --noinput'), 'www': ('www', 'WWW_ARGS=test apps --noinput')}
    prefix, test = make[repo]
    api = [('<root>', ['make', f'{prefix}-check']), ('<root>', ['make', f'{prefix}-manage', test])]
    return api + (web(['npm', 'run', 'api:check'], ['npm', 'run', 'budget']) if repo in ('index', 'rxchat') else web())


def cwd(repo, folder):
    if folder == '<root>':
        return ROOT
    return ROOT / repo / (folder or 'web')


def gate_inputs(env, repo, sources):
    return {'source': sources[repo], 'commands': commands(repo), 'build_urls': urls(env), 'makefiles_sha256': fingerprint()}


def reusable(checkpoint, inputs, logfile):
    try:
        record = json.loads(checkpoint.read_text())
        return record['inputs'] == inputs and record['log_sha256'] == hashlib.sha256(logfile.read_bytes()).hexdigest()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def record_gate(checkpoint, inputs, logfile):
    checkpoint.write_text(json.dumps({'inputs': inputs, 'log_sha256': hashlib.sha256(logfile.read_bytes()).hexdigest()}, indent=2) + '\n')


def gate(env, directory):
    sources = select(env)
    make_sha = fingerprint()
    directory.mkdir(parents=True, exist_ok=True)
    receipt = directory / 'gates.json'
    receipt.unlink(missing_ok=True)  # A failed repeat must not keep an old success.
    evidence = {}
    process_env = {**os.environ, **urls(env), 'UNDER_CONSTRUCTION': 'false'}
    for repo in OPEN:
        path, checkpoint = directory / f'{repo}.log', directory / f'{repo}.gate.json'
        inputs = gate_inputs(env, repo, sources)
        if reusable(checkpoint, inputs, path):
            print(f'Reusing verified {repo} at {sources[repo]}', flush=True)
            evidence[repo] = hashlib.sha256(path.read_bytes()).hexdigest()
            continue
        checkpoint.unlink(missing_ok=True)
        print(f'Checking {repo}; log: {path}', flush=True)
        with path.open('w') as log:
            for folder, command in commands(repo):
                log.write('$ ' + ' '.join(command) + '\n')
                log.flush()
                subprocess.run(command, cwd=cwd(repo, folder), env=process_env, stdout=log, stderr=subprocess.STDOUT, check=True)
        if select(env)[repo] != sources[repo] or gate_inputs(env, repo, sources) != inputs:
            raise ValueError(f'{repo}: gate inputs changed during checks')
        record_gate(checkpoint, inputs, path)
        evidence[repo] = hashlib.sha256(path.read_bytes()).hexdigest()
    if select(env) != sources or fingerprint() != make_sha:
        raise ValueError('Sources changed during the gate; rerun against the final commits')
    receipt.write_text(json.dumps({'environment': env, 'sources': sources, 'makefiles_sha256': make_sha,
                                   'build_urls': urls(env), 'logs': evidence}, indent=2) + '\n')
    print(f'Local release gates passed: {receipt}')


def require_receipt(env, directory, sources):
    receipt = json.loads((directory / 'gates.json').read_text())
    if (receipt.get('environment') != env or receipt['sources'] != sources or receipt['makefiles_sha256'] != fingerprint()
            or receipt['build_urls'] != urls(env)):
        raise ValueError('Gate receipt does not match the environment, selected commits, Makefiles and build URLs')
    for repo in OPEN:
        if hashlib.sha256((directory / f'{repo}.log').read_bytes()).hexdigest() != receipt['logs'][repo]:
            raise ValueError(f'{repo}: gate log changed since verification')


def tag(env, package):
    return f'fildah-{env}/{package}:current'


def build_commands(env, sources, export):
    for variable, (repo, package, folder, target) in IMAGES.items():
        if repo in PAUSED:
            continue
        args = ['docker', 'buildx', 'build', '--platform', 'linux/amd64', '--load',
                '--tag', tag(env, package), '--label', f'com.fildah.environment={env}',
                '--label', f'org.opencontainers.image.revision={sources[repo]}',
                '--build-arg', f'APP_BUILD_SHA={sources[repo]}']
        if target:
            args.extend(['--target', target])
        for name in BUILD_ARGS.get(variable, ()):
            args.extend(['--build-arg', f'{name}={urls(env)[name]}'])
        if repo == 'rxchat' and folder == 'web':
            args.extend(['--build-arg', 'UNDER_CONSTRUCTION=false'])
        if variable in UI_TOKEN:
            # BuildKit passes the value directly; never print it or use ARG.
            args.extend(['--secret', 'id=ui_token,env=UI_BUILD_TOKEN'])
        if folder == 'web' and repo in WORKSPACE_CONTEXT:
            context = export / f'context-{repo}'
            args.extend(['-f', str(context / repo / 'web/Dockerfile'), str(context)])
        else:
            args.append(str(export / repo / folder))
        yield variable, tag(env, package), args


def export_sources(sources, export):
    """Committed files only: ignored env files and installed packages never enter a context."""
    for repo in OPEN:
        dest = export / repo
        dest.mkdir()
        archive = export / f'{repo}.tar'
        subprocess.run(['git', 'archive', '-o', str(archive), sources[repo]], cwd=ROOT / repo, check=True)
        with tarfile.open(archive) as source:
            source.extractall(dest, filter='data')
        archive.unlink()
    for repo in WORKSPACE_CONTEXT - set(PAUSED):
        context = export / f'context-{repo}'
        context.mkdir()
        shutil.copytree(export / 'ui', context / 'ui')
        shutil.copytree(export / repo, context / repo)


def opened():
    """What Compose reads from the release file to start the optional apps and give out their addresses."""
    apps = [app for app in OPTIONAL if app not in PAUSED]
    return {'COMPOSE_PROFILES': ','.join(apps),
            **{f'{app.upper()}_URL': f'http://{app}-api:8000' if app in apps else '' for app in OPTIONAL}}


def bundle_files(env):
    return ['compose.yml', f'{env}/compose.{env}.yml', f'{env}/' + ('Caddyfile.staging' if env == 'staging' else 'Caddyfile'),
            'scripts']


def build(env, directory):
    sources = select(env, require_pushed=True)
    require_receipt(env, directory, sources)
    if any(IMAGES[image][0] in OPEN for image in UI_TOKEN) and not os.environ.get('UI_BUILD_TOKEN'):
        raise ValueError('Set UI_BUILD_TOKEN for private @fildah/ui dependency access (BuildKit secret)')
    (directory / f'{env}.release').unlink(missing_ok=True)
    release = {**{SHA_KEYS[repo]: sha for repo, sha in sources.items()}, **opened()}
    with tempfile.TemporaryDirectory(prefix=f'fildah-{env}-') as temp:
        export = Path(temp)
        export_sources(sources, export)
        require_pass_key(env, export / 'stock')
        for variable, image, args in build_commands(env, sources, export):
            print(f'Building locally {image}', flush=True)
            subprocess.run(args, check=True)
            info = json.loads(run(['docker', 'image', 'inspect', image]))[0]
            if (not re.fullmatch(r'sha256:[0-9a-f]{64}', info['Id']) or
                    info['Config'].get('Labels', {}).get('org.opencontainers.image.revision') != sources[IMAGES[variable][0]]):
                raise ValueError('Local image identity or source revision mismatch')
            release[variable] = image
            release[variable + '_ID'] = info['Id']
        if select(env, require_pushed=True) != sources or fingerprint() != json.loads((directory / 'gates.json').read_text())['makefiles_sha256']:
            raise ValueError('Sources changed during build; no release file written')
        bundle = directory / f'deploy-{env}-{sources["deploy"]}.tar'
        # Runtime and operator files only; no secrets, generated files or .git.
        subprocess.run(['git', 'archive', '-o', str(bundle), sources['deploy'], *bundle_files(env)], cwd=ROOT / 'deploy', check=True)
        release['CONFIG_SHA256'] = hashlib.sha256(bundle.read_bytes()).hexdigest()
    (directory / f'{env}.release').write_text(''.join(f'{key}={value}\n' for key, value in release.items()))
    print(f'Release prepared in {directory}; transfer and rollout remain separate approved steps.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('plan', 'gate', 'build'))
    parser.add_argument('--env', choices=tuple(BRANCH), required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    directory = (args.output or ROOT / '.local/release' / args.env).resolve()
    if args.action == 'gate':
        gate(args.env, directory)
    elif args.action == 'build':
        build(args.env, directory)
    else:
        sources = select(args.env)
        print(json.dumps({'environment': args.env, 'sources': sources, 'build_urls': urls(args.env), 'commands':
                          [cmd for _, _, cmd in build_commands(args.env, sources, Path('<committed-export>'))]}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        # Never echo subprocess environments or provider values.
        raise SystemExit('Local release operation failed: ' + (str(error) if isinstance(error, ValueError) else type(error).__name__)) from None
