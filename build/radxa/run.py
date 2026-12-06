"""Build a source snapshot and publish a versioned, unsigned Radxa package."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

PROJECT = Path(__file__).resolve().parents[2]
IMAGE = 'openchicken-radxa-build:rust1.94.1'
BRIDGE_FILES = (
    'agent/__init__.py', 'agent/runtime_agent.py', 'agent/control_stream.py', 'agent/control_source.py', 'agent/system_agent.py',
    'agent/system_probe.py', 'agent/power_probe.py', 'protocol/__init__.py',
    'protocol/runtime.py', 'protocol/readonly.py', 'protocol/model.py',
    'protocol/pad.py', 'protocol/pad-defaults.json', 'protocol/control_delivery.py',
)


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def snapshot(project, destination):
    names = subprocess.check_output(
        ['git', '-C', str(project), 'ls-files', '-z', '--cached', '--others', '--exclude-standard']
    ).decode().split('\0')
    rows = []
    names = sorted(set(filter(None, names)))
    for name in names:
        if Path(name).parts[0] in ('.git', '.cache', 'dist'):
            continue
        source = project / name
        if not source.exists() and not source.is_symlink():
            continue  # A working-tree deletion is part of this build too.
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            resolved = source.resolve()
            if (source.readlink().is_absolute() or not resolved.is_relative_to(project)
                    or str(resolved.relative_to(project)) not in names):
                raise ValueError(f'Source symlink must name another included file: {name}')
            target.symlink_to(source.readlink())
            rows.append(dict(path=name, symlink=str(source.readlink())))
        else:
            shutil.copy2(source, target)
            rows.append(dict(path=name, size=target.stat().st_size, sha256=digest(target),
                             mode=target.stat().st_mode & 0o777))
    encoded = (json.dumps(rows, indent=2) + '\n').encode()
    return encoded, hashlib.sha256(encoded).hexdigest()


def emit(as_json, event, **data):
    if as_json:
        print(json.dumps(dict(event=event, **data)), flush=True)
    else:
        print(data.get('message', json.dumps(data, ensure_ascii=False)), flush=True)


def build(args):
    console = args.console_source.resolve()
    for name in BRIDGE_FILES:
        if not (console / name).is_file():
            raise ValueError(f'Missing console bridge source: {console / name}')
    cache = PROJECT / '.cache/radxa'
    cache.mkdir(parents=True, exist_ok=True)
    cache_source = args.cache_from.resolve() if args.cache_from else cache
    for name in ('cargo', 'target'):
        (cache_source / name).mkdir(parents=True, exist_ok=True)
    # One shared Cargo target directory must not be used by concurrent builds.
    with (cache_source / 'build.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another build is using this Cargo cache') from None
        return build_locked(args, console, cache, cache_source)


def build_locked(args, console, cache, cache_source):
    job = cache / 'jobs' / ('.snapshot-' + uuid.uuid4().hex)
    job.mkdir(parents=True)
    manifest, source_hash = snapshot(PROJECT, job / 'source')
    bridge_rows = []
    for name in BRIDGE_FILES:
        target = job / 'console-bridge' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(console / name, target)
        bridge_rows.append([name, digest(target)])
    bridge_hash = hashlib.sha256(json.dumps(bridge_rows).encode()).hexdigest()
    source = job / 'source'
    version = re.search(r'\[workspace.package\]\s*version\s*=\s*"([^"]+)"',
                        (source / 'Cargo.toml').read_text()).group(1)
    api = int(re.search(r'pub const API_VERSION: u32 = (\d+);',
                       (source / 'openchicken-ipc-proto/src/lib.rs').read_text()).group(1))
    revision = subprocess.check_output(['git', '-C', str(PROJECT), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = bool(subprocess.check_output(['git', '-C', str(PROJECT), 'status', '--porcelain']))
    now = datetime.now(timezone.utc)
    base = f'v{version}-api{api}-{now:%Y%m%dT%H%M%SZ}-{revision[:7]}'
    if dirty:
        base += '-dirty-' + source_hash[:8]
    build_id = base
    suffix = 0
    while (job.parent / build_id).exists() or (PROJECT / 'dist/radxa' / build_id).exists():
        suffix += 1
        build_id = f'{base}-{suffix}'
    destination = job.parent / build_id
    job.rename(destination)
    job = destination
    logs = job / 'logs'
    logs.mkdir()
    (job / 'source-manifest.json').write_bytes(manifest)
    metadata = dict(package_format=1, build_id=build_id, version=version, api_version=api,
                    revision=revision, dirty=dirty, source_sha256=source_hash,
                    console_bridge_sha256=bridge_hash, build_time=now.isoformat(),
                    target='aarch64-unknown-linux-gnu')
    (job / 'build-input.json').write_text(json.dumps(metadata, indent=2) + '\n')
    emit(args.json, 'progress', step='build', build_id=build_id, log_dir=str(logs),
         message=f'Build {build_id}; logs: {logs}')
    if not args.image_ready:
        with (logs / 'image-build.log').open('w') as log:
            subprocess.run(['docker', 'build', '--platform', 'linux/amd64', '-t', IMAGE,
                            '-f', str(job / 'source/build/radxa/Dockerfile'),
                            str(job / 'source/build/radxa')], stdout=log,
                           stderr=subprocess.STDOUT, check=True)
    image = json.loads(subprocess.check_output(['docker', 'image', 'inspect', IMAGE]))[0]
    (job / 'build-image.json').write_text(json.dumps(image, indent=2) + '\n')
    command = ['docker', 'run', '--rm', '--platform', 'linux/amd64',
               '--user', f'{os.getuid()}:{os.getgid()}', '--cpus', '6', '--memory', '12g',
               '--pids-limit', '512', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
               '--read-only', '--tmpfs', '/tmp:rw,nosuid,size=2g']
    for host, guest, readonly in [(job / 'source', '/src', True), (job, '/work', False),
                                  (job / 'console-bridge', '/bridge', True),
                                  (cache_source / 'cargo', '/work/cargo', False),
                                  (cache_source / 'target', '/work/target', False)]:
        command += ['--mount', f'type=bind,src={host},dst={guest}' + (',readonly' if readonly else '')]
    command += ['-e', f'OPENCHICKEN_REVISION={revision[:7]}',
                '-e', f'OPENCHICKEN_BUILD_TIME={now.isoformat()}',
                '-e', f'OPENCHICKEN_OFFLINE={int(args.offline)}',
                image['Id'], 'sh', '/src/build/radxa/build.sh']
    (job / 'build-command.json').write_text(json.dumps(command, indent=2) + '\n')
    with (logs / 'build.log').open('w') as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    output = job / 'output'
    archive = output / f'openchicken-{build_id}.tar.gz'
    if not archive.is_file() or not (output / 'build-info.json').is_file():
        raise ValueError(f'Incomplete build output: {output}')
    final = PROJECT / 'dist/radxa' / build_id
    final.parent.mkdir(parents=True, exist_ok=True)
    output.rename(final)
    archive = final / archive.name
    emit(args.json, 'result', status='success', build_id=build_id, package_path=str(archive),
         sha256=digest(archive), size=archive.stat().st_size, log_dir=str(logs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image-ready', action='store_true', help='Use the existing local Docker image')
    parser.add_argument('--offline', action='store_true', help='Use already cached Cargo dependencies')
    parser.add_argument('--console-source', type=Path, default=PROJECT.parent / 'console/openchicken_console/console')
    parser.add_argument('--cache-from', type=Path, help='Reuse an existing cargo/target cache directory')
    parser.add_argument('--json', action='store_true', help='Emit JSON Lines events on stdout')
    args = parser.parse_args()
    try:
        build(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        emit(args.json, 'result', status='failed', message=str(exc))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
