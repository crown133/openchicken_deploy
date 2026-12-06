"""List local Radxa packages or update an already provisioned robot over SSH/SCP."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import uuid

PROJECT = Path(__file__).resolve().parents[2]
DIST = PROJECT / 'dist/radxa'
HELPER = Path(__file__).with_name('remote.py')


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def valid_id(value):
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+', value) or value in ('.', '..'):
        raise ValueError('Invalid build_id')
    return value


def package(build_id, verify=False):
    valid_id(build_id)
    directory = DIST / build_id
    info = json.loads((directory / 'build-info.json').read_text())
    if info.get('package_format') != 1 or info.get('build_id') != build_id:
        raise ValueError(f'Unsupported/inconsistent package: {directory}')
    archive = directory / f'openchicken-{build_id}.tar.gz'
    expected, filename = archive.with_name(archive.name + '.sha256').read_text().strip().split('  ', 1)
    if not re.fullmatch('[0-9a-f]{64}', expected) or filename != archive.name:
        raise ValueError(f'Invalid checksum file: {archive}')
    if verify and digest(archive) != expected:
        raise ValueError(f'Local package SHA256 mismatch: {archive}')
    return dict(build_id=build_id, build_info=info, package_path=str(archive),
                size=archive.stat().st_size, sha256=expected)


def packages():
    result, skipped = [], []
    for path in sorted(DIST.iterdir()) if DIST.exists() else []:
        if not path.is_dir() or path.name.startswith('.'):
            continue
        try:
            result.append(package(path.name))
        except (OSError, ValueError, KeyError) as exc:
            skipped.append(dict(path=str(path), message=str(exc)))
    result.sort(key=lambda row: (row['build_info']['build_time'], row['build_id']), reverse=True)
    return dict(status='success', packages=result, skipped=skipped)


def load_target(path):
    target = json.loads(path.read_text())
    allowed = {'profile_id', 'host', 'port', 'ssh_user', 'deploy_root', 'robot_socket',
               'known_hosts_file', 'identity_file'}
    if set(target) - allowed:
        raise ValueError(f'Unknown target fields: {sorted(set(target) - allowed)}')
    for key in ('profile_id', 'host', 'ssh_user', 'deploy_root'):
        if not isinstance(target.get(key), str) or not target[key]:
            raise ValueError(f'Target requires {key}')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]*', target['host']):
        raise ValueError('host must be an SSH alias, hostname or IP address')
    if not re.fullmatch(r'[a-z_][a-zA-Z0-9_-]*', target['ssh_user']):
        raise ValueError('Invalid SSH user')
    # SCP and the existing systemd layout use ordinary absolute Linux paths.
    root = target['deploy_root']
    if not re.fullmatch(r'/[a-zA-Z0-9_./-]+', root) or '..' in Path(root).parts or root == '/':
        raise ValueError('deploy_root must be an absolute Linux path without spaces or ..')
    target['deploy_root'] = root.rstrip('/')
    target.setdefault('port', 22)
    if type(target['port']) is not int or not 1 <= target['port'] <= 65535:
        raise ValueError('Invalid SSH port')
    target.setdefault('robot_socket', '/run/robotd/robotd.sock')
    if not isinstance(target['robot_socket'], str) or not target['robot_socket'].startswith('/'):
        raise ValueError('robot_socket must be absolute')
    for key in ('identity_file', 'known_hosts_file'):
        if key in target:
            target[key] = str(Path(target[key]).expanduser().resolve(strict=True))
    return target


class Client:
    def __init__(self, target, output):
        self.target = target
        self.output = output
        self.options = ['-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10',
                        '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3',
                        '-o', 'NumberOfPasswordPrompts=1']
        if 'known_hosts_file' in target:
            self.options += ['-o', 'UserKnownHostsFile=' + target['known_hosts_file']]
        if 'identity_file' in target:
            self.options += ['-i', target['identity_file']]

    def remote(self, action, **payload):
        request = dict(action=action, target={key: self.target[key] for key in
                       ('profile_id', 'deploy_root', 'robot_socket')}, **payload)
        remote_command = shlex.join(['python3', '-', json.dumps(request)])
        argv = ['ssh', '-T', *self.options, '-p', str(self.target['port']),
                '-l', self.target['ssh_user'], self.target['host'], remote_command]
        # Only our local helper is executed; packages never supply install hooks.
        with HELPER.open() as source, subprocess.Popen(
                argv, stdin=source, stdout=subprocess.PIPE, text=True) as process:
            result = None
            assert process.stdout is not None
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    print(line.rstrip(), file=sys.stderr)
                    continue
                if event.get('event') == 'result':
                    result = event
                elif event.get('event') == 'progress':
                    self.output(event)
            code = process.wait()
        if result is None:
            # The board may have switched before SSH disconnected; never retry automatically.
            status = 'unknown' if action in ('apply', 'rollback') else 'failed'
            return dict(event='result', status=status, message=f'SSH ended without a result (exit {code})')
        if code != 0 and result['status'] == 'success':
            result.update(status='unknown', message=f'SSH exited {code} after reporting success; query status')
        return result

    def upload(self, source, destination):
        host = self.target['host']
        if ':' in host:
            host = f'[{host}]'
        argv = ['scp', *self.options, '-P', str(self.target['port']), str(source),
                f'{self.target["ssh_user"]}@{host}:{destination}']
        subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True)


def execute(args, output):
    if args.command == 'list':
        return packages()
    target = load_target(args.target_file)
    task_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8]
    client = Client(target, output)
    if args.command == 'status':
        result = client.remote('status')
    elif args.command == 'rollback':
        output(dict(event='progress', step='rollback', task_id=task_id,
                    message='Restoring the previous release'))
        result = client.remote('rollback', task_id=task_id)
    else:
        selected = package(args.build_id, verify=True)
        output(dict(event='progress', step='prepare', task_id=task_id,
                    message='Checking existing robot deployment'))
        result = client.remote('prepare', task_id=task_id)
        if result['status'] == 'success':
            output(dict(event='progress', step='upload', task_id=task_id, message='Uploading selected package'))
            client.upload(Path(selected['package_path']), result['upload_path'])
            result = client.remote('apply', task_id=task_id, build_id=args.build_id,
                                   sha256=selected['sha256'], build_info=selected['build_info'])
    result.update(profile_id=target['profile_id'])
    if args.command != 'status':
        result['task_id'] = task_id
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('list', 'status', 'apply', 'rollback'):
        command = commands.add_parser(name)
        command.add_argument('--json', action='store_true', help='JSON Lines events on stdout')
        if name != 'list':
            command.add_argument('--target-file', type=Path, required=True)
        if name == 'apply':
            command.add_argument('--build-id', required=True)
    args = parser.parse_args()

    def output(event):
        if args.json:
            print(json.dumps(event), flush=True)
        elif event.get('event') == 'progress':
            print(event['message'], flush=True)
        else:
            print(json.dumps(event, ensure_ascii=False, indent=2), flush=True)

    try:
        result = execute(args, output)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        result = dict(status='failed', message=str(exc))
    result['event'] = 'result'
    output(result)
    return {'success': 0, 'failed': 1, 'unknown': 2}[result['status']]


if __name__ == '__main__':
    raise SystemExit(main())
