import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('source',Path(__file__).resolve().parents[1]/'control_source.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class Fake:
    def __init__(self):
        self.active=True;self.limp=True;self.fail_block=False;self.fail_connect=False;self.events=[]
        self.devices=[dict(address='12:2D:06:01:40:3D',blocked=False,connected=True)]
    def require_limp(self):
        self.events.append('check_limp')
        if not self.limp:raise ValueError('not Limp')
    def pads(self):return [dict(p) for p in self.devices]
    def connect(self,pad,timeout):
        self.events.append(('connect',timeout))
        if self.fail_connect:raise RuntimeError('not available')
        self.devices[0]['connected']=True
    def native(self,on):self.events.append(('native',on));self.active=on
    def native_active(self):return self.active
    def block(self,pad,value):
        self.events.append(('block',value))
        if not self.fail_block:
            self.devices[0]['blocked']=value
            if value:self.devices[0]['connected']=False

class SelectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();root=Path(self.tmp.name)
        self.system=Fake();self.s=m.Selector(self.system,root/'config.json',root/'mode')
    def tearDown(self):self.tmp.cleanup()
    def test_default_bluetooth_without_starting_native_during_init(self):
        self.s.initialize();self.assertEqual(self.s.mode,'bluetooth')
        self.assertEqual(self.system.events,[])
    def test_console_stops_native_then_blocks_and_persists(self):
        self.s.select('console')
        self.assertEqual(self.system.events,['check_limp',('native',False),('block',True),'check_limp'])
        self.assertFalse(self.system.active);self.assertFalse(self.system.devices[0]['connected'])
        self.assertEqual(json.loads(self.s.config.read_text()),{'mode':'console'})
    def test_bluetooth_unblocks_before_native_start(self):
        self.s.select('console');self.system.events=[];self.s.select('bluetooth')
        self.assertLess(self.system.events.index(('block',False)),self.system.events.index(('native',True)))
        self.assertTrue(self.system.active);self.assertEqual(self.s.mode_file.read_text(),'bluetooth\n')
    def test_not_limp_has_no_mutation(self):
        self.system.limp=False
        with self.assertRaises(ValueError):self.s.select('console')
        self.assertEqual(self.system.events,['check_limp']);self.assertFalse(self.s.mode_file.exists())
    def test_failed_isolation_never_allows_console_or_native(self):
        self.system.fail_block=True
        with self.assertRaises(RuntimeError):self.s.select('console')
        self.assertEqual(self.s.mode,'unavailable');self.assertFalse(self.system.active)
        self.assertFalse(self.s.config.exists())
    def test_saved_console_is_enforced_before_native_can_start(self):
        self.s.config.write_text('{"mode":"console"}')
        self.s.initialize();self.assertEqual(self.s.mode,'console')
        self.assertTrue(self.system.devices[0]['blocked']);self.assertFalse(self.system.devices[0]['connected'])
    def test_switch_back_attempts_connect_after_unblock_before_native(self):
        self.s.select('console');self.system.events=[]
        self.s.select('bluetooth')
        connect=next(e for e in self.system.events if isinstance(e,tuple) and e[0]=='connect')
        self.assertGreater(connect[1],0);self.assertLessEqual(connect[1],8)
        self.assertLess(self.system.events.index(('block',False)),self.system.events.index(connect))
        self.assertLess(self.system.events.index(connect),self.system.events.index(('native',True)))
        self.assertTrue(self.s.status()['bluetooth_connected'])
        self.assertFalse(self.s.status()['input_ready'])
    def test_offline_pad_is_not_reported_as_ready_and_can_retry(self):
        self.s.select('console');self.system.fail_connect=True
        result=self.s.select('bluetooth')
        self.assertEqual(result['mode'],'bluetooth');self.assertTrue(result['available'])
        self.assertFalse(result['bluetooth_connected']);self.assertFalse(result['input_ready'])
        self.assertIsNotNone(result['connection_note'])
        self.system.fail_connect=False;self.s.select('bluetooth')
        self.assertTrue(self.s.status()['bluetooth_connected'])
    def test_input_readiness_tracks_device_and_disconnect_without_reconnect_loop(self):
        self.s.initialize();self.system.events=[]
        self.system.devices[0]['input_ready']=True;self.s.refresh()
        self.assertTrue(self.s.status()['input_ready'])
        self.system.devices[0]['connected']=False;self.s.refresh()
        self.assertFalse(self.s.status()['input_ready']);self.assertEqual(self.system.events,[])
    def test_console_never_attempts_reconnect(self):
        self.s.select('console')
        self.assertFalse(any(isinstance(e,tuple) and e[0]=='connect' for e in self.system.events))
    def test_invalid_mode_is_rejected_without_mutation(self):
        with self.assertRaises(ValueError):self.s.select('both')
        self.assertEqual(self.system.events,[])

if __name__=='__main__':unittest.main()
