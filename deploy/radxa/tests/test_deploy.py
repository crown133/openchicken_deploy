"""Local release/update regression tests; no SSH to a robot or hardware access."""
import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


deploy = module('deploy', ROOT / 'deploy/radxa/deploy.py')
remote = module('remote', ROOT / 'deploy/radxa/remote.py')
build = module('build', ROOT / 'build/radxa/run.py')


def states(active=True):
    return {name: dict(LoadState='loaded', ActiveState='active' if active else 'inactive',
                      MainPID='123' if active else '0', UnitFileState='enabled', ExecMainStatus='0')
            for name in remote.BASE_SERVICES + remote.OPTIONAL_SERVICES}


class DeployTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = dict(profile_id='robot-1', host='robot-1', port=22, ssh_user='root',
                           deploy_root=str(self.root), robot_socket='/run/robotd/robotd.sock')
        self.target_path = self.root / 'target.json'
        self.target_path.write_text(json.dumps(self.target))

    def release(self, name):
        path = self.root / 'releases' / name
        path.mkdir(parents=True)
        (path / 'build-info.json').write_text(json.dumps({'build_id': name}))
        return path

    def bundle(self, name='new', bad_path=None):
        info = dict(package_format=1, build_id=name, build_time='2026-11-03T00:00:00Z')
        folder = self.root / ('openchicken-' + name)
        (folder / 'bin').mkdir(parents=True)
        (folder / 'bin/robotd').write_bytes(b'new robotd')
        (folder / 'build-info.json').write_text(json.dumps(info))
        (folder / 'SHA256SUMS').write_text(''.join(
            f'{remote.sha256(path)}  {path.relative_to(folder)}\n'
            for path in folder.rglob('*') if path.is_file()))
        output = self.root / 'dist' / name
        output.mkdir(parents=True)
        archive = output / f'openchicken-{name}.tar.gz'
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(folder, arcname=folder.name)
            if bad_path:
                member = tarfile.TarInfo(bad_path)
                member.size = 4
                tar.addfile(member, io.BytesIO(b'evil'))
        (output / 'build-info.json').write_text(json.dumps(info))
        archive.with_name(archive.name + '.sha256').write_text(
            f'{remote.sha256(archive)}  {archive.name}\n')
        return archive, info

    def test_pwm_mouth_config_migration_is_explicit_reversible_and_preserves_dxl(self):
        (self.root/'config').mkdir()
        config=self.root/'config/robotd.toml'
        config.write_text('[bus]\nport = "/dev/test"\n')
        release=self.release('mouth-v52')
        ref=release/'reference/radxa';ref.mkdir(parents=True)
        fragment=(ROOT/'deploy/radxa/robotd-mouth.toml').read_text()
        (ref/'robotd-mouth.toml').write_text(fragment)
        before,after=remote.mouth_config(self.root,release,states())
        self.assertIn(fragment,after);self.assertTrue(after.startswith(before))
        config.write_text(after)
        self.assertEqual(remote.mouth_config(self.root,release,states()),(after,after))
        old=self.release('pre-mouth')
        _,rollback=remote.mouth_config(self.root,old,states())
        self.assertNotIn('[mouth]',rollback);self.assertIn('/dev/test',rollback)
        config.write_text(before+'\n[mouth]\nbackend = "dxl"\n')
        self.assertEqual(*remote.mouth_config(self.root,release,states()))
        with self.assertRaisesRegex(ValueError,'explicitly migrate'):
            remote.mouth_config(self.root,old,states())
        config.write_text(before)
        missing=states();missing['openchicken-pwm.service']['LoadState']='not-found'
        self.assertEqual(remote.mouth_config(self.root,release,missing),(before,before))

    def test_list_skips_partial_and_apply_verifies_bytes(self):
        archive, _ = self.bundle()
        (self.root / 'dist/partial').mkdir()
        with patch.object(deploy, 'DIST', self.root / 'dist'):
            result = deploy.packages()
            self.assertEqual([x['build_id'] for x in result['packages']], ['new'])
            self.assertEqual(len(result['skipped']), 1)
            archive.write_bytes(b'damaged')
            with self.assertRaisesRegex(ValueError, 'SHA256'):
                deploy.package('new', verify=True)

    def test_snapshot_excludes_outputs_and_preserves_working_edits(self):
        project = self.root / 'repo'
        project.mkdir()
        (project / 'main.rs').write_text('edited code')
        (project / 'dist').mkdir()
        (project / 'dist/old.tar').write_text('must not be copied')
        (project / '.cache').mkdir()
        (project / '.cache/loop').symlink_to(project, target_is_directory=True)
        with patch.object(build.subprocess, 'check_output', return_value=b'main.rs\0deleted.rs\0dist/old.tar\0.cache/loop\0'):
            _, digest = build.snapshot(project, self.root / 'snapshot')
        self.assertEqual((self.root / 'snapshot/main.rs').read_text(), 'edited code')
        self.assertFalse((self.root / 'snapshot/dist').exists())
        self.assertFalse((self.root / 'snapshot/.cache').exists())
        self.assertEqual(len(digest), 64)

    def test_snapshot_refuses_external_link(self):
        project = self.root / 'repo'
        project.mkdir()
        (project / 'private').symlink_to('/etc/passwd')
        with patch.object(build.subprocess, 'check_output', return_value=b'private\0'):
            with self.assertRaisesRegex(ValueError, 'symlink'):
                build.snapshot(project, self.root / 'snapshot')

    def test_unpack_and_unsafe_archive(self):
        archive, info = self.bundle()
        (self.root / 'releases').mkdir()
        release = remote.unpack(archive, self.root, 'new', remote.sha256(archive), info)
        self.assertEqual((release / 'bin/robotd').read_bytes(), b'new robotd')
        evil, info = self.bundle('evil', 'openchicken-evil/../../escape')
        with self.assertRaisesRegex(ValueError, 'Unsafe'):
            remote.unpack(evil, self.root, 'evil', remote.sha256(evil), info)
        self.assertFalse((self.root / 'escape').exists())

    def test_checksum_failure_does_not_publish_release(self):
        archive, info = self.bundle()
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            remote.unpack(archive, self.root, 'new', '0' * 64, info)
        self.assertFalse((self.root / 'releases/new').exists())

    def test_ready_without_policy_is_still_torqued(self):
        with patch.object(remote, 'robot_state', return_value=dict(enabled=False, bringup='Ready')):
            with self.assertRaisesRegex(ValueError, 'Stop/relax'):
                remote.require_limp(self.target, states())
        with patch.object(remote, 'robot_state', return_value=dict(enabled=False, bringup='Limp')):
            remote.require_limp(self.target, states())

    def test_switch_failure_keeps_previous_and_rollback_restores_it(self):
        old, new = self.release('old'), self.release('new')
        (self.root / 'current').symlink_to(old)
        (self.root / 'config').mkdir()
        (self.root / 'config/robotd.toml').write_text('calibration stays')
        calls = []
        with patch.object(remote, 'require_limp'), patch.object(remote, 'verify_dependencies'), \
                patch.object(remote, 'command', side_effect=lambda *args: calls.append(args) or ''), \
                patch.object(remote, 'verify_started', side_effect=ValueError('robotd startup failed')), \
                patch.object(remote, 'emit'):
            result = remote.activate(self.target, new, states(), remote.BASE_SERVICES,
                                     remote.BASE_SERVICES, 'apply', 'task-1')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual((self.root / 'current').resolve(), new)
        self.assertEqual(result['previous_release'], str(old))
        self.assertEqual(calls[0], ('systemctl', 'stop', 'openchicken-agent.service'))
        self.assertTrue(old.is_dir())
        with patch.object(remote, 'preflight', return_value=states(False)), \
                patch.object(remote, 'require_limp'), patch.object(remote, 'verify_dependencies'), \
                patch.object(remote, 'command', return_value=''), \
                patch.object(remote, 'verify_started', return_value={'robot_state': {'bringup': 'Limp'}}), \
                patch.object(remote, 'emit'):
            result = remote.dispatch(dict(action='rollback', target=self.target, task_id='task-2'))
        self.assertEqual(result['status'], 'success')
        self.assertEqual((self.root / 'current').resolve(), old)
        self.assertEqual((self.root / 'config/robotd.toml').read_text(), 'calibration stays')
        self.assertTrue((self.root / 'state/deployments/task-1.json').is_file())

    def test_upload_failure_never_calls_apply(self):
        self.bundle()
        args = argparse.Namespace(command='apply', build_id='new', target_file=self.target_path)
        with patch.object(deploy, 'DIST', self.root / 'dist'), \
                patch.object(deploy.Client, 'remote', return_value={'status': 'success', 'upload_path': '/upload'}) as rpc, \
                patch.object(deploy.Client, 'upload', side_effect=subprocess.CalledProcessError(1, 'scp')):
            with self.assertRaises(subprocess.CalledProcessError):
                deploy.execute(args, lambda event: None)
        self.assertEqual([call.args[0] for call in rpc.call_args_list], ['prepare'])

    def test_target_rejects_shell_and_secret_fields(self):
        for key, value in [('host', '-oProxyCommand=bad'), ('deploy_root', '/home/../etc'), ('password', 'secret')]:
            self.target_path.write_text(json.dumps(dict(self.target, **{key: value})))
            with self.assertRaises(ValueError):
                deploy.load_target(self.target_path)

    def test_fake_ssh_transport_unknown_and_argument_quoting(self):
        # Exercise the actual subprocess transport without opening a network connection.
        tools = self.root / 'tools'
        tools.mkdir()
        ssh = tools / 'ssh'
        log = self.root / 'request.json'
        ssh.write_text('''#!/usr/bin/env python3
import json, os, shlex, sys
args = shlex.split(sys.argv[-1])
request = json.loads(args[-1])
open(os.environ['TEST_REQUEST'], 'w').write(json.dumps(request))
assert 'def dispatch' in sys.stdin.read()
if request['action'] == 'apply':
    sys.exit(255)
print(json.dumps({'event':'result', 'status':'success', 'build_id':'live'}))
''')
        ssh.chmod(0o755)
        client = deploy.Client(self.target, lambda event: None)
        with patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ['PATH'], TEST_REQUEST=str(log)):
            result = client.remote('status')
            self.assertEqual(result['build_id'], 'live')
            result = client.remote('apply', task_id='task-3')
            self.assertEqual(result['status'], 'unknown')
        self.assertEqual(json.loads(log.read_text())['target']['profile_id'], 'robot-1')


if __name__ == '__main__':
    unittest.main()
