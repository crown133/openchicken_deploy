"""PWM output leases and explicit calibration. Runtime targets are owned by robotd."""
import argparse
import asyncio
import grp
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import socket
import time

NODES = {'J15': 'fe6f0000.pwm', 'J16': 'fe6f0010.pwm'}
PERIOD_NS = 20_000_000
LEASE = .6


DEFAULT_CONFIG = dict(interface='J15', min_us=1050, max_us=1400, reverse=True)
CONFIG_PATH = Path('/home/openchicken1/openchicken_deploy/config/pwm-mouth.json')


def validate_config(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT_CONFIG):
        raise ValueError('Invalid mouth configuration fields')
    if value['interface'] not in NODES or type(value['reverse']) is not bool:
        raise ValueError('Invalid mouth interface/direction')
    if any(type(value[k]) is not int for k in ('min_us', 'max_us')) or not 1000 <= value['min_us'] < value['max_us'] <= 2000:
        raise ValueError('Invalid mouth pulse range')
    return dict(value)


def trigger_pulse(value, config):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('Mouth opening must be within 0..1')
    fraction = 1-value if config['reverse'] else value
    return round(config['min_us']+(config['max_us']-config['min_us'])*fraction)


def save_config(value):
    value = validate_config(value)
    tmp = CONFIG_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2)+'\n')
    tmp.chmod(0o644)
    tmp.replace(CONFIG_PATH)


def load_config():
    return validate_config(json.loads(CONFIG_PATH.read_text())) if CONFIG_PATH.exists() else dict(DEFAULT_CONFIG)


class Sysfs:
    def __init__(self, root=Path('/sys/class/pwm'), marker=Path('/run/openchicken-pwm/owned')):
        self.root, self.marker, self.channel = root, marker, None

    def open(self, interface):
        candidates = [p for p in self.root.glob('pwmchip*') if p.resolve().parent.parent.name == NODES[interface]]
        if len(candidates) != 1:
            raise ValueError('PWM controller unavailable or ambiguous')
        chip = candidates[0]
        if (chip/'pwm0').exists():
            raise ValueError('PWM already exported; refusing to take ownership')
        self.marker.write_text(chip.name)
        try:
            (chip/'export').write_text('0')
        except OSError:
            self.marker.unlink(missing_ok=True)
            raise
        self.channel = chip/'pwm0'
        try:
            if (self.channel/'enable').read_text().strip() != '0':
                raise ValueError('PWM unexpectedly enabled')
            (self.channel/'period').write_text(str(PERIOD_NS))
            (self.channel/'polarity').write_text('normal')
        except BaseException:
            self.close()
            raise

    def write(self, pulse):
        (self.channel/'duty_cycle').write_text(str(pulse*1000))
        (self.channel/'enable').write_text('1')
        if (self.channel/'enable').read_text().strip() != '1':
            raise OSError('PWM enable readback failed')

    def close(self):
        if self.channel is not None:
            if (self.channel/'enable').read_text().strip() == '1':
                (self.channel/'enable').write_text('0')
            if (self.channel/'enable').read_text().strip() != '0':
                raise OSError('PWM disable readback failed')
            (self.channel.parent/'unexport').write_text('0')
            self.channel = None
        self.marker.unlink(missing_ok=True)


def cleanup(root=Path('/sys/class/pwm'), marker=Path('/run/openchicken-pwm/owned')):
    if not marker.exists():
        return
    name = marker.read_text().strip()
    if not name.startswith('pwmchip') or not name[7:].isdigit():
        raise ValueError('Invalid owned controller')
    chip = root/name
    if chip.resolve().parent.parent.name not in NODES.values():
        raise ValueError('Unexpected owned controller')
    io = Sysfs(root, marker)
    io.channel = chip/'pwm0' if (chip/'pwm0').exists() else None
    io.close()


class Controller:
    def __init__(self, io, clock=time.monotonic, config=None, persist=None):
        self.io, self.clock = io, clock
        self.interface = self.session = self.pulse = None
        self.until = 0.
        self.error = None
        self.config = validate_config(config or DEFAULT_CONFIG)
        self.persist = persist
        self.owner = None
        self.inhibited = False

    def state(self):
        return dict(version=3, available=True, interface=self.interface, enabled=self.session is not None,
                    owner=self.owner, config=dict(self.config),
                    pulse_us=self.pulse, period_us=20000, feedback=False, error=self.error)

    def stop(self):
        try:
            self.io.close()
        except OSError as exc:
            self.error = 'Output state unknown: '+str(exc)
            raise
        self.session = None
        self.owner = None
        self.until = 0.

    def tick(self):
        now = self.clock()
        if self.session and now >= self.until:
            self.stop()

    def call(self, p):
        self.tick()
        if not isinstance(p, dict):
            raise ValueError('Expected an object')
        action = p.get('action')
        if action == 'status':
            return self.state()
        if action == 'disable':
            self.stop()
            return self.state()
        if action == 'configure':
            if self.session:
                raise ValueError('Stop PWM output before changing mouth calibration')
            config = validate_config(p.get('config'))
            if self.persist:
                self.persist(config)
            self.config = config
            return self.state()
        if action not in ('enable', 'update', 'runtime'):

            raise ValueError('Unknown PWM operation')
        deadline = p.get('deadline')
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or not 0 < deadline-self.clock() <= .3:
            raise ValueError('PWM input expired')
        if action == 'runtime':
            return self.runtime(p)
        if self.inhibited:
            raise ValueError('robotd has inhibited mouth output during shutdown')
        interface, pulse, session = p.get('interface'), p.get('pulse_us'), p.get('session')
        if interface not in NODES or type(pulse) is not int or not 1000 <= pulse <= 2000:
            raise ValueError('Use J15/J16 and integer 1000–2000 microseconds')
        if not isinstance(session, str) or len(session) != 32 or any(c not in '0123456789abcdef' for c in session):
            raise ValueError('Invalid calibration session')
        if self.error:
            raise ValueError(self.error)
        if action == 'enable':
            if self.session:
                raise ValueError('Stop existing PWM output before enabling or switching')
            self.io.open(interface)
        elif self.session != session or self.interface != interface:
            raise ValueError('PWM lease ended or interface changed; explicitly enable again')
        try:
            self.io.write(pulse)
        except BaseException:
            self.stop()
            raise
        self.owner = 'manual'
        self.interface, self.session, self.pulse = interface, session, pulse
        self.until = self.clock()+LEASE
        return self.state()


    def runtime(self, p):
        # robotd resolves ownership, freshness, neutral re-arm and animation.
        value, inhibit, stop = p.get('open'), p.get('inhibit'), p.get('stop')
        if type(inhibit) is not bool or type(stop) is not bool:
            raise ValueError('Invalid runtime output gate')
        pulse = trigger_pulse(value, self.config) if value is not None else None
        self.inhibited = inhibit
        if inhibit or stop:
            self.stop()
            return self.state()
        if self.owner == 'manual':
            return self.state()
        if pulse is None:
            if self.session:
                self.stop()
            return self.state()
        if self.error:
            raise ValueError(self.error)
        if not self.session:
            self.io.open(self.config['interface'])
        try:
            self.io.write(pulse)
        except BaseException:
            self.stop()
            raise
        self.interface, self.session, self.owner, self.pulse = self.config['interface'], 'robotd', 'robotd', pulse
        self.until = self.clock()+LEASE
        return self.state()


async def serve(path, group):
    lock = open('/run/openchicken-pwm/lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cleanup()
    controller = Controller(Sysfs(), config=load_config(), persist=save_config)
    async def client(reader, writer):
        try:
            while raw := await reader.readline():
                req = json.loads(raw)
                try:
                    if req.get('method') != 'pwm.control':
                        raise ValueError('Unknown method')
                    result = controller.call(req.get('params') or {})
                    reply = dict(jsonrpc='2.0', id=req.get('id'), result=result)
                except (ValueError, OSError, TypeError) as exc:
                    reply = dict(jsonrpc='2.0', id=req.get('id'), error=dict(code=-32000, message=str(exc)))
                writer.write((json.dumps(reply)+'\n').encode())
                await writer.drain()
        except (OSError, ValueError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(client, str(path), limit=4096)
    os.chown(path, 0, grp.getgrnam(group).gr_gid)
    path.chmod(0o660)
    # systemd starts robotd only after the PWM control socket is ready for boot crowing.
    notify = os.environ.get('NOTIFY_SOCKET')
    if notify:
        address = '\0'+notify[1:] if notify.startswith('@') else notify
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ready:
            ready.sendto(b'READY=1', address)
    try:
        while not stop.is_set():
            controller.tick()
            try:
                await asyncio.wait_for(stop.wait(), .02)
            except asyncio.TimeoutError:
                pass
    finally:
        server.close()
        await server.wait_closed()
        controller.stop()
        path.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cleanup', action='store_true')
    parser.add_argument('--socket', type=Path, default=Path('/run/openchicken-pwm/control.sock'))
    parser.add_argument('--group', default='openchicken1')
    args = parser.parse_args()
    if args.cleanup:
        cleanup()
    else:
        asyncio.run(serve(args.socket, args.group))
