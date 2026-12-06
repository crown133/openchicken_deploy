"""Exclusive Bluetooth/console control selection. Never commands robot motion."""
import argparse
import asyncio
import grp
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time

ROOT = Path('/home/openchicken1/openchicken_deploy')
CONFIG = ROOT/'config/control-source.json'
RUNTIME = Path('/run/openchicken-control-source')
MODE = RUNTIME/'mode'
SOCKET = RUNTIME/'control.sock'
MODES = ('bluetooth', 'console')


def atomic(path, text):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(text)
    tmp.chmod(0o644)
    tmp.replace(path)


class System:
    def run(self, *args):
        p = subprocess.run(args, capture_output=True, text=True, timeout=20,
                           env=dict(os.environ, LC_ALL='C', TERM='dumb'))
        if p.returncode:
            raise RuntimeError((p.stderr or p.stdout or 'Command failed').strip()[-2000:])
        return re.sub(r'\x1b\[[0-9;]*m', '', p.stdout)

    def pads(self):
        result = []
        inputs = set()
        for path in Path('/sys/class/input').glob('event*/device/uniq'):
            try:
                inputs.add(path.read_text().strip().lower())
            except OSError:
                pass  # Input nodes may disappear while Bluetooth disconnects.
        for address in re.findall(r'^Device ([0-9A-Fa-f:]{17}) ', self.run('bluetoothctl', 'devices', 'Paired'), re.M):
            info = self.run('bluetoothctl', 'info', address)
            fields = dict(re.findall(r'^\s*(Icon|Blocked|Connected): (.+)$', info, re.M))
            if fields.get('Icon') == 'input-gaming':
                result.append(dict(address=address, blocked=fields.get('Blocked') == 'yes',
                                   connected=fields.get('Connected') == 'yes',
                                   input_ready=address.lower() in inputs))
        return result

    def connect(self, pad, timeout):
        self.run('bluetoothctl', '--timeout', str(timeout), 'connect', pad['address'])

    def block(self, pad, value):
        self.run('bluetoothctl', 'block' if value else 'unblock', pad['address'])
        if value and re.search(r'^\s*Connected: yes$', self.run('bluetoothctl', 'info', pad['address']), re.M):
            self.run('bluetoothctl', 'disconnect', pad['address'])

    def native(self, on):
        self.run('systemctl', 'start' if on else 'stop', 'padd.service')

    def native_active(self):
        return self.run('systemctl', 'show', 'padd.service', '-p', 'ActiveState', '--value').strip() == 'active'

    def require_limp(self):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(3)
            s.connect('/run/robotd/robotd.sock')
            s.sendall(b'{"jsonrpc":"2.0","id":1,"method":"robot.subscribe","params":{"hz":1}}\n')
            with s.makefile() as stream:
                for _ in range(4):
                    message = json.loads(stream.readline())
                    if message.get('method') == 'robot.state':
                        state = message['params']
                        if state.get('enabled') is False and state.get('bringup') == 'Limp':
                            return
                        raise ValueError('先固定机器人并松力，再切换控制来源')
            raise ValueError('Cannot verify robot Limp state')


class Selector:
    def __init__(self, system, config=CONFIG, mode_file=MODE):
        self.system, self.config, self.mode_file = system, config, mode_file
        self.mode, self.error = 'unavailable', None
        self.devices, self.connection_note = [], None

    def publish(self, mode):
        self.mode = mode
        atomic(self.mode_file, mode+'\n')

    def status(self):
        return dict(mode=self.mode, available=self.mode in MODES, error=self.error,
                    bluetooth_connected=any(p['connected'] for p in self.devices),
                    input_ready=any(p['connected'] and p.get('input_ready') for p in self.devices),
                    devices=list(self.devices), connection_note=self.connection_note)

    def refresh(self):
        self.devices = self.system.pads()
        if any(p['connected'] for p in self.devices):
            self.connection_note = None

    def reconnect(self):
        # One bounded attempt on a user-selected switch; no repeated background reconnects.
        deadline = time.monotonic()+8
        for pad in self.system.pads():
            if pad['blocked'] or pad['connected']:
                continue
            remaining = int(deadline-time.monotonic())
            if remaining < 1:
                break
            try:
                self.system.connect(pad, remaining)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                self.connection_note = str(exc)
        self.refresh()
        if not any(p['connected'] for p in self.devices):
            self.connection_note = self.connection_note or '等待手柄连接：请切回蓝牙模式并开机，再点切换来源重试'

    def reconcile(self, mode):
        self.system.native(False)
        pads = self.system.pads()
        for pad in pads:
            if pad['blocked'] != (mode == 'console') or (mode == 'console' and pad['connected']):
                self.system.block(pad, mode == 'console')
        after = self.system.pads()
        if mode == 'console' and (self.system.native_active() or any(not p['blocked'] or p['connected'] for p in after)):
            raise RuntimeError('Bluetooth controller not fully isolated; console control remains blocked')
        if mode == 'bluetooth' and any(p['blocked'] for p in after):
            raise RuntimeError('Bluetooth controller still blocked')

    def initialize(self):
        mode = json.loads(self.config.read_text())['mode'] if self.config.exists() else 'bluetooth'
        if mode not in MODES:
            raise ValueError('Invalid saved control source')
        self.publish('switching')
        # Startup runs before padd; stopping it here could deadlock its pending start job.
        for pad in self.system.pads():
            if pad['blocked'] != (mode == 'console') or (mode == 'console' and pad['connected']):
                self.system.block(pad, mode == 'console')
        pads = self.system.pads()
        if mode == 'console' and any(not p['blocked'] or p['connected'] for p in pads):
            raise RuntimeError('Bluetooth isolation failed during startup')
        if mode == 'bluetooth' and any(p['blocked'] for p in pads):
            raise RuntimeError('Bluetooth unblock failed during startup')
        self.publish(mode)
        self.refresh()

    def select(self, mode):
        if mode not in MODES:
            raise ValueError('Choose bluetooth or console')
        self.system.require_limp()
        self.publish('switching')
        self.error = None
        self.connection_note = None
        try:
            self.reconcile(mode)
            self.system.require_limp()
            if mode == 'bluetooth':
                self.reconnect()
            else:
                self.refresh()
            atomic(self.config, json.dumps(dict(mode=mode))+'\n')
            self.publish(mode)
            if mode == 'bluetooth':
                self.system.native(True)
                if not self.system.native_active():
                    raise RuntimeError('Native controller service did not start')
        except Exception as exc:
            self.publish('unavailable')
            self.error = str(exc)
            self.system.native(False)
            raise
        return self.status()


async def serve():
    selector = Selector(System())
    await asyncio.to_thread(selector.initialize)
    lock = asyncio.Lock()
    clients = set()
    async def handle(reader, writer):
        clients.add(writer)
        try:
            while line := await reader.readline():
                request = json.loads(line)
                try:
                    if request.get('method') != 'control.source':
                        raise ValueError('Unknown method')
                    params = request.get('params') or {}
                    if params.get('action') == 'status':
                        result = selector.status()
                    elif params.get('action') == 'select':
                        if lock.locked():
                            raise ValueError('Control source switch already in progress')
                        async with lock:
                            result = await asyncio.to_thread(selector.select, params.get('mode'))
                    else:
                        raise ValueError('Unknown action')
                    reply = dict(jsonrpc='2.0', id=request.get('id'), result=result)
                except Exception as exc:
                    reply = dict(jsonrpc='2.0', id=request.get('id'), error=dict(code=-32000, message=str(exc)))
                writer.write((json.dumps(reply)+'\n').encode()); await writer.drain()
        except (ValueError, OSError, asyncio.CancelledError):
            pass
        finally:
            clients.discard(writer); writer.close()
    SOCKET.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, str(SOCKET), limit=4096)
    os.chown(SOCKET, 0, grp.getgrnam('openchicken1').gr_gid); SOCKET.chmod(0o660)
    notify = os.environ.get('NOTIFY_SOCKET')
    if notify:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(b'READY=1', '\0'+notify[1:] if notify.startswith('@') else notify)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    while not stop.is_set():
        if not lock.locked():
            try:
                await asyncio.to_thread(selector.refresh)
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
                selector.devices = []
                selector.connection_note = str(exc)
        try:
            await asyncio.wait_for(stop.wait(), 2)
        except asyncio.TimeoutError:
            pass
    selector.publish('unavailable')
    for writer in list(clients): writer.close()
    server.close(); await server.wait_closed()
    SOCKET.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-allowed', action='store_true')
    args = parser.parse_args()
    if args.native_allowed:
        try: allowed = MODE.read_text().strip() == 'bluetooth'
        except OSError: allowed = False
        raise SystemExit(0 if allowed else 1)
    asyncio.run(serve())
