"""Trusted local deployment helper, sent over SSH; never installed as a service."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import re
import socket
import subprocess
import sys
import tarfile
import time

BASE_SERVICES = ['tofd.service', 'robotd.service', 'openchicken-agent.service']
OPTIONAL_SERVICES = ['configd.service', 'padd.service', 'openchicken-pwm.service', 'openchicken-control-source.service']
PYTHON_SERVICES = {'openchicken-pwm.service': 'pwm_calibration.py',
                   'openchicken-control-source.service': 'control_source.py'}


def emit(event, **data):
    print(json.dumps(dict(event=event, **data)), flush=True)


def sha256(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def atomic_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n')
    temp.replace(path)


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT, timeout=60).strip()


def unit_state(name):
    result = command('systemctl', 'show', name, '--no-pager',
                     '--property=LoadState,ActiveState,UnitFileState,MainPID,ExecMainStatus')
    state = dict(line.split('=', 1) for line in result.splitlines() if '=' in line)
    if state.get('MainPID', '0') != '0':
        for entry in ('exe', 'cwd'):
            try:
                state[entry] = str(Path(f'/proc/{state["MainPID"]}/{entry}').resolve(strict=True))
            except OSError:
                pass  # A process may exit while status is being read.
    return state


def current_release(root):
    link = root / 'current'
    if not link.is_symlink():
        raise ValueError(f'Existing current symlink required: {link}')
    release = link.resolve(strict=True)
    if release.parent != (root / 'releases').resolve():
        raise ValueError('current must point to a direct child of releases/')
    return release


def metadata(release):
    path = release / 'build-info.json'
    return json.loads(path.read_text()) if path.exists() else {'build_id': release.name}


def robot_state(path):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        sock.connect(path)
        sock.sendall((json.dumps(dict(jsonrpc='2.0', id=1, method='robot.subscribe',
                                     params={'hz': 1})) + '\n').encode())
        with sock.makefile('rb') as stream:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                line = stream.readline(1024 * 1024)
                if not line:
                    raise ValueError('robotd closed the state stream')
                frame = json.loads(line)
                if frame.get('error'):
                    raise ValueError(frame['error'])
                if frame.get('method') == 'robot.state':
                    state = frame['params']
                    return {key: state.get(key) for key in ('enabled', 'bringup', 'policy')}
    raise ValueError('No robot.state received')


def require_limp(target, states):
    state = states['robotd.service']
    if state['ActiveState'] in ('inactive', 'failed') and state['MainPID'] == '0':
        return
    robot = robot_state(target['robot_socket'])
    if robot['enabled'] is not False or robot['bringup'] != 'Limp':
        raise ValueError('Stop/relax the robot in the console before deployment; '
                         f'current state: {robot}')


def inspect(target):
    root = Path(target['deploy_root'])
    release = current_release(root)
    states = {name: unit_state(name) for name in BASE_SERVICES + OPTIONAL_SERVICES}
    result = dict(current_release=str(release), build_id=release.name,
                  build_info=metadata(release), services=states)
    try:
        result['robot_state'] = robot_state(target['robot_socket'])
    except (OSError, ValueError) as exc:
        result['robot_state_error'] = str(exc)
    last = root / 'state/deployments/last.json'
    result['last_deployment'] = json.loads(last.read_text()) if last.exists() else None
    return result


def preflight(target):
    if os.geteuid() != 0:
        raise ValueError('Deployment needs an administrator SSH session (no sudo)')
    if platform.machine() != 'aarch64':
        raise ValueError('Target must be aarch64 Linux')
    root = Path(target['deploy_root'])
    current_release(root)
    for name in ('config/robotd.toml', 'config/agent.private.json'):
        if not (root / name).is_file():
            raise ValueError(f'Missing existing machine configuration: {name}')
    states = {name: unit_state(name) for name in BASE_SERVICES + OPTIONAL_SERVICES}
    for name in BASE_SERVICES:
        if states[name]['LoadState'] != 'loaded':
            raise ValueError(f'Missing existing service: {name}; initialize the robot first')
    return states


def unpack(archive, root, build_id, expected_hash, expected_info):
    if sha256(archive) != expected_hash:
        raise ValueError('Uploaded archive SHA256 mismatch')
    release = root / 'releases' / build_id
    if release.exists():
        raise ValueError(f'Release already exists; choose rollback or a new build: {build_id}')
    staging = archive.parent / 'unpacked'
    staging.mkdir()
    prefix = 'openchicken-' + build_id
    with tarfile.open(archive, 'r:gz') as tar:
        # Packages contain files/directories only; no hooks, device nodes or symlinks.
        for member in tar.getmembers():
            path = PurePosixPath(member.name)
            if (path.is_absolute() or '..' in path.parts or path.parts[0] != prefix
                    or not (member.isfile() or member.isdir())):
                raise ValueError(f'Unsafe archive member: {member.name}')
        tar.extractall(staging, filter='data')
    folder = staging / prefix
    info = metadata(folder)
    if info != expected_info or info.get('package_format') != 1 or info.get('build_id') != build_id:
        raise ValueError('Package metadata does not match the selected local build')
    for row in (folder / 'SHA256SUMS').read_text().splitlines():
        expected, name = row.split('  ', 1)
        path = folder / name
        if not path.resolve().is_relative_to(folder) or sha256(path) != expected:
            raise ValueError(f'Package file checksum mismatch: {name}')
    folder.rename(release)
    return release


def verify_dependencies(release, services):
    for name in services:
        if name == 'openchicken-agent.service':
            continue
        if name in PYTHON_SERVICES:
            if not (release / 'reference/radxa' / PYTHON_SERVICES[name]).is_file():
                raise ValueError(f'Release lacks {name}; stop/disable it before rollback')
            continue
        executable = release / 'bin' / name.removesuffix('.service')
        output = command('ldd', str(executable))
        if 'not found' in output:
            raise ValueError(f'Missing runtime dependency for {executable.name}: {output}')
    environment = command('systemctl', 'show', 'robotd.service', '--property=Environment', '--value')
    import shlex
    ort = next((entry.split('=', 1)[1] for entry in shlex.split(environment)
                if entry.startswith('ORT_DYLIB_PATH=')), None)
    if not ort or not Path(ort).is_file():
        raise ValueError('Existing robotd ONNX Runtime library is missing')


def verify_started(target, release, services):
    deadline = time.monotonic() + 25
    error = 'Services have not started'
    while time.monotonic() < deadline:
        try:
            for name in services:
                state = unit_state(name)
                if state['ActiveState'] != 'active' or state['MainPID'] == '0':
                    raise ValueError(f'{name}: {state}')
                if name in PYTHON_SERVICES:
                    cwd = Path(f'/proc/{state["MainPID"]}/cwd').resolve(strict=True)
                    if cwd != release / 'reference/radxa':
                        raise ValueError(f'{name} working directory is {cwd}')
                elif name != 'openchicken-agent.service':
                    actual = Path(f'/proc/{state["MainPID"]}/exe').resolve(strict=True)
                    expected = release / 'bin' / name.removesuffix('.service')
                    if actual != expected:
                        raise ValueError(f'{name} running {actual}, expected {expected}')
                else:
                    cwd = Path(f'/proc/{state["MainPID"]}/cwd').resolve(strict=True)
                    if cwd != release / 'console':
                        raise ValueError(f'Agent working directory is {cwd}')
            state = robot_state(target['robot_socket']) if 'robotd.service' in services else None
            if state and (state['enabled'] is not False or state['bringup'] != 'Limp'):
                raise ValueError(f'Runtime did not start in Limp: {state}')
            return dict(services={name: unit_state(name) for name in services}, robot_state=state)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            error = str(exc)
            time.sleep(1)
    raise ValueError(f'Startup verification failed: {error}')


def mouth_config(root, release, states):
    """Opt existing PWM robots into API52; original DXL configurations stay explicit."""
    path = root / 'config/robotd.toml'
    before = path.read_text()
    fragment = release / 'reference/radxa/robotd-mouth.toml'
    has_section = re.search(r"(?m)^\s*\[\s*['\"]?mouth['\"]?\s*\]", before)
    marker = '# BEGIN OpenChicken managed PWM mouth\n[mouth]\nbackend = "pwm"\n# END OpenChicken managed PWM mouth\n'
    if fragment.exists():
        if not has_section and states.get('openchicken-pwm.service', {}).get('LoadState') == 'loaded':
            return before, before.rstrip()+'\n\n'+fragment.read_text()
    elif has_section:
        if marker not in before:
            raise ValueError('Old release does not support [mouth]; explicitly migrate robotd.toml before rollback')
        return before, before.replace(marker, '')
    return before, before


def activate(target, release, states, services, start_services, action, task_id, package_hash=None):
    root = Path(target['deploy_root'])
    previous = current_release(root)
    require_limp(target, states)
    verify_dependencies(release, start_services)
    prior_config, next_config = mouth_config(root, release, states)
    records = root / 'state/deployments'
    records.mkdir(parents=True, exist_ok=True)
    record = dict(task_id=task_id, action=action, profile_id=target['profile_id'],
                  status='in_progress', build_id=release.name, previous_build_id=previous.name,
                  previous_release=str(previous), current_release=str(release),
                  previous_services=states, services=services, start_services=start_services,
                  sha256=package_hash, started_at=datetime.now(timezone.utc).isoformat())

    def save():
        atomic_json(records / f'{task_id}.json', record)
        atomic_json(records / 'last.json', record)

    save()
    try:
        emit('progress', step='stop', message='Stopping existing services', services=services)
        # Stop input clients first, then the hardware-owning daemons.
        stop_order = ['openchicken-pwm.service', 'openchicken-agent.service', 'padd.service', 'openchicken-control-source.service', 'configd.service',
                      'robotd.service', 'tofd.service']
        for name in stop_order:
            if name in services:
                command('systemctl', 'stop', name)
        if next_config != prior_config:
            backup = records / f'{task_id}-robotd.toml'
            backup.write_text(prior_config)
            backup.chmod(0o600)
            config = root / 'config/robotd.toml'
            temporary = config.with_suffix('.mouth.tmp')
            temporary.write_text(next_config)
            os.chmod(temporary, config.stat().st_mode & 0o777)
            os.chown(temporary, config.stat().st_uid, config.stat().st_gid)
            temporary.replace(config)
            record['mouth_config_backup'] = str(backup)
        emit('progress', step='activate', message='Switching current release', build_id=release.name)
        link = root / ('.current-' + task_id)
        link.symlink_to(release)
        link.replace(root / 'current')
        source_config = root / 'config/control-source.json'
        if ('openchicken-control-source.service' in start_services and source_config.exists()
                and json.loads(source_config.read_text()).get('mode') == 'console'):
            start_services = [name for name in start_services if name != 'padd.service']
        start_order = ['openchicken-pwm.service', 'tofd.service', 'robotd.service',
                       'openchicken-control-source.service', 'openchicken-agent.service', 'configd.service', 'padd.service']
        for name in start_order:
            if name in start_services:
                command('systemctl', 'start', name)
        emit('progress', step='verify', message='Reading running services and robot state')
        record['verification'] = verify_started(target, release, start_services)
        record['status'] = 'success'
    except Exception as exc:
        record['status'] = 'failed'
        record['message'] = str(exc)
    record['finished_at'] = datetime.now(timezone.utc).isoformat()
    record['current_release'] = str(current_release(root))
    save()
    return record


def dispatch(request):
    target = request['target']
    root = Path(target['deploy_root'])
    action = request['action']
    if action == 'status':
        return dict(status='success', **inspect(target))
    states = preflight(target)
    task_id = request['task_id']
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+', task_id):
        raise ValueError('Invalid task_id')
    if action == 'prepare':
        require_limp(target, states)
        upload = root / 'state/deployments/uploads' / task_id
        upload.mkdir(parents=True, exist_ok=False)
        return dict(status='success', upload_path=str(upload / 'package.tar.gz'))
    services = BASE_SERVICES + [name for name in OPTIONAL_SERVICES
                               if states[name]['LoadState'] == 'loaded' and
                               (states[name]['ActiveState'] == 'active' or
                                states[name]['UnitFileState'].startswith('enabled'))]
    if action == 'apply':
        build_id = request['build_id']
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+', build_id) or build_id in ('.', '..'):
            raise ValueError('Invalid build_id')
        emit('progress', step='unpack', message='Verifying and extracting package')
        archive = root / 'state/deployments/uploads' / task_id / 'package.tar.gz'
        release = unpack(archive, root, build_id, request['sha256'], request['build_info'])
        archive.unlink()
        # Upload can take time; read the live state again immediately before stopping.
        states = preflight(target)
        services = BASE_SERVICES + [name for name in OPTIONAL_SERVICES
                                   if states[name]['LoadState'] == 'loaded' and
                                   (states[name]['ActiveState'] == 'active' or
                                    states[name]['UnitFileState'].startswith('enabled'))]
        return activate(target, release, states, services, services, action, task_id, request['sha256'])
    if action == 'rollback':
        last = json.loads((root / 'state/deployments/last.json').read_text())
        release = Path(last['previous_release'])
        if release.parent != root / 'releases' or not release.is_dir():
            raise ValueError('Previous release is no longer available')
        services = list(dict.fromkeys(services + last['services']))
        start = [name for name in services if last['previous_services'][name]['ActiveState'] == 'active']
        return activate(target, release, states, services, start, action, task_id)
    raise ValueError(f'Unknown action: {action}')


def main():
    try:
        result = dispatch(json.loads(sys.argv[1]))
    except Exception as exc:
        result = dict(status='failed', message=str(exc))
    emit('result', **result)
    return 0 if result['status'] == 'success' else 1


if __name__ == '__main__':
    raise SystemExit(main())
