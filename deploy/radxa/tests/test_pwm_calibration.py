import importlib.util
from pathlib import Path
import unittest

spec=importlib.util.spec_from_file_location('pwm_calibration',Path(__file__).resolve().parents[1]/'pwm_calibration.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class Fake:
    def __init__(self):self.events=[];self.fail=False
    def open(self,interface):self.events.append(('open',interface))
    def write(self,pulse):
        if self.fail:raise OSError('write failed')
        self.events.append(('pulse',pulse))
    def close(self):self.events.append(('off',))

class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.now=10.;self.io=Fake();self.c=m.Controller(self.io,lambda:self.now)
    def request(self,action='enable',**kw):
        return dict(action=action,interface='J15',pulse_us=1500,session='a'*32,deadline=self.now+.2,**kw)
    def test_startup_and_status_do_not_output(self):
        self.assertFalse(self.c.call({'action':'status'})['enabled']);self.assertEqual(self.io.events,[])
    def test_lease_expiry_stops_and_cannot_be_revived_by_update(self):
        self.c.call(self.request());self.now+=.61;self.c.tick()
        self.assertFalse(self.c.state()['enabled']);self.assertEqual(self.io.events[-1],('off',))
        with self.assertRaises(ValueError):self.c.call(self.request('update'))
        self.c.call(self.request());self.assertTrue(self.c.state()['enabled'])
    def test_interface_change_requires_stop_and_new_enable(self):
        self.c.call(self.request())
        for action in ('update','enable'):
            p=self.request(action);p['interface']='J16'
            with self.assertRaises(ValueError):self.c.call(p)
        self.c.call({'action':'disable'});p=self.request();p['interface']='J16';self.c.call(p)
        self.assertEqual(self.io.events,[('open','J15'),('pulse',1500),('off',),('open','J16'),('pulse',1500)])
    def test_reject_expired_wrong_session_and_out_of_range(self):
        for k,v in [('deadline',10.),('deadline',float('nan')),('deadline',11.),('pulse_us',999),('pulse_us',2001),('pulse_us',True),('pulse_us',1500.5),('interface','J17'),('session','short')]:
            p=self.request();p[k]=v
            with self.assertRaises(ValueError):self.c.call(p)
        self.assertEqual(self.io.events,[])
        self.c.call(self.request());p=self.request('update');p['session']='b'*32
        with self.assertRaises(ValueError):self.c.call(p)
    def test_write_failure_closes_output(self):
        self.io.fail=True
        with self.assertRaises(OSError):self.c.call(self.request())
        self.assertFalse(self.c.state()['enabled']);self.assertEqual(self.io.events[-1],('off',))
    def test_status_does_not_renew_lease(self):
        self.c.call(self.request());self.now+=.5;self.c.call({'action':'status'});self.now+=.11;self.c.tick()
        self.assertFalse(self.c.state()['enabled'])


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.now=10.;self.io=Fake();self.c=m.Controller(self.io,lambda:self.now)
    def runtime(self, value, **kw):
        return self.c.call(dict(action='runtime',open=value,inhibit=False,stop=False,deadline=self.now+.2,**kw))
    def test_endpoints_direction_and_output_lease(self):
        self.runtime(None);self.assertEqual(self.io.events,[])
        for v,pulse in [(0,1400),(.5,1225),(1,1050)]:
            self.runtime(v);self.assertEqual(self.io.events[-1],('pulse',pulse))
        self.now+=.61;self.c.tick();self.assertFalse(self.c.state()['enabled'])
        self.c.call(dict(action='configure',config=dict(m.DEFAULT_CONFIG,reverse=False)))
        self.runtime(1);self.assertEqual(self.io.events[-1],('pulse',1400))
        self.runtime(0);self.assertEqual(self.io.events[-1],('pulse',1050))
    def test_manual_calibration_retains_ownership(self):
        self.c.call(dict(action='enable',interface='J16',pulse_us=1500,session='a'*32,deadline=self.now+.2))
        before=list(self.io.events)
        self.runtime(1);self.runtime(None);self.assertEqual(self.io.events,before)
        with self.assertRaises(ValueError):self.c.call(dict(action='configure',config=m.DEFAULT_CONFIG))
    def test_shutdown_stops_even_manual_and_refuses_reenable(self):
        self.c.call(dict(action='enable',interface='J15',pulse_us=1300,session='a'*32,deadline=self.now+.2))
        self.c.call(dict(action='runtime',open=None,inhibit=True,stop=True,deadline=self.now+.2))
        self.assertFalse(self.c.state()['enabled'])
        with self.assertRaisesRegex(ValueError,'inhibited'):
            self.c.call(dict(action='enable',interface='J15',pulse_us=1300,session='a'*32,deadline=self.now+.2))
    def test_stop_and_runtime_idle_are_distinct(self):
        self.runtime(.5)
        self.c.call(dict(action='runtime',open=None,inhibit=False,stop=True,deadline=self.now+.2))
        self.assertFalse(self.c.state()['enabled'])
    def test_old_bypasses_invalid_and_expired_targets_are_rejected(self):
        for action in ('trigger','crow','release_trigger'):
            with self.assertRaises(ValueError):self.c.call(dict(action=action,deadline=self.now+.2))
        for v in (-1,2,True,float('nan')):
            with self.assertRaises(ValueError):self.runtime(v)
        with self.assertRaises(ValueError):
            self.c.call(dict(action='runtime',open=1,inhibit=False,stop=False,deadline=self.now-.1))
        self.assertEqual(self.io.events,[])
    def test_configuration_persisted_without_output(self):
        saved=[];self.c.persist=lambda c:saved.append(c)
        cfg=dict(m.DEFAULT_CONFIG,reverse=False)
        self.c.call(dict(action='configure',config=cfg));self.assertEqual(saved,[cfg]);self.assertEqual(self.io.events,[])

if __name__=='__main__':unittest.main()
