//! robot.mouth owns PWM targets and animation; the output service only applies bounded leases.
use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::UnixStream;
use std::sync::{Arc, atomic::{AtomicBool, AtomicU64, Ordering}};
use std::time::{Duration, Instant};
use arc_swap::{ArcSwapOption};
use openchicken_ipc_proto::MouthOutputState;

const SOCKET: &str = "/run/openchicken-pwm/control.sock";
const FRESH: Duration = Duration::from_millis(300);
const CLOSE_HOLD: Duration = Duration::from_millis(600);

#[derive(Clone, Copy)]
pub struct Input { pub open: f64, pub at: Instant, pub epoch: u64 }

pub struct Control {
    input: ArcSwapOption<Input>,
    crow: ArcSwapOption<Instant>,
    epoch: AtomicU64,
    inhibited: AtomicBool,
    pub state: ArcSwapOption<MouthOutputState>,
}
impl Control {
    pub fn new() -> Self {
        Self { input: ArcSwapOption::empty(), crow: ArcSwapOption::empty(),
            epoch: AtomicU64::new(0), inhibited: AtomicBool::new(false), state: ArcSwapOption::empty() }
    }
    pub fn set(&self, open: f64) {
        if open.is_finite() && (0.0..=1.0).contains(&open) {
            self.input.store(Some(Arc::new(Input { open, at: Instant::now(), epoch: self.epoch.load(Ordering::Acquire) })));
        }
    }
    // The DXL backend retains the original intent semantics and control-loop output gate.
    pub fn requested(&self) -> f64 { self.input.load().as_ref().map_or(0.0, |i| i.open) }
    #[cfg(test)]
    pub fn has_crow(&self) -> bool { self.crow.load().is_some() }
    pub fn crow(&self) { self.crow.store(Some(Arc::new(Instant::now()))); }
    pub fn stop(&self) {
        self.crow.store(None);
        self.epoch.fetch_add(1, Ordering::AcqRel);
    }
    pub fn shutdown(&self) { self.inhibited.store(true, Ordering::Release); self.stop(); }
}

/// Pure arbitration, tested without a PWM device or a robot.
#[derive(Default)]
struct Planner {
    epoch: u64,
    neutral: bool,
    target: Option<f64>,
    closing: Option<Instant>,
    seen_crow: Option<Instant>,
    animation: Option<(Instant, f64)>,
}
impl Planner {
    fn reset(&mut self) {
        self.neutral = false;
        self.target = None;
        self.closing = None;
        self.animation = None;
    }
    fn tick(&mut self, now: Instant, input: Option<Input>, crow: Option<Instant>, epoch: u64, inhibited: bool) -> (Option<f64>, bool) {
        let stopped = epoch != self.epoch || inhibited;
        if stopped {
            self.reset();
            self.seen_crow = crow;
            self.epoch = epoch;
            return (None, true);
        }
        let fresh = input.filter(|i| i.epoch == epoch && now.saturating_duration_since(i.at) < FRESH);
        if let Some(i) = fresh { if i.open <= 0.02 { self.neutral = true; } }
        if crow != self.seen_crow {
            self.seen_crow = crow;
            if let Some(at) = crow.filter(|at| now.saturating_duration_since(*at) < FRESH) {
                self.animation = Some((at, self.target.unwrap_or(0.0)));
                self.closing = None;
            }
        }
        if let Some((start, from)) = self.animation {
            let t = now.saturating_duration_since(start).as_secs_f64();
            if t < 2.0 {
                let open = if t < 0.5 { from+(1.0-from)*t/0.5 } else if t < 1.5 { 1.0 } else { 1.0-(t-1.5)/0.5 };
                self.target = Some(open);
                return (self.target, false);
            }
            self.animation = None;
            self.neutral = fresh.is_some_and(|i| i.open <= 0.02);
        }
        if let Some(i) = fresh.filter(|i| i.open > 0.02 && self.neutral) {
            self.target = Some(i.open);
            self.closing = None;
        } else {
            if fresh.is_none() { self.neutral = false; }
            if self.target.is_some() {
                let since = *self.closing.get_or_insert(now);
                self.target = (now.saturating_duration_since(since) < CLOSE_HOLD).then_some(0.0);
            }
        }
        (self.target, false)
    }
}

pub struct Worker { stop: Arc<AtomicBool>, join: Option<std::thread::JoinHandle<()>> }
impl Drop for Worker {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(join) = self.join.take() { let _ = join.join(); }
    }
}

pub fn start(control: Arc<Control>) -> std::io::Result<Worker> {
    let stop = Arc::new(AtomicBool::new(false));
    let stopping = stop.clone();
    let join = std::thread::Builder::new().name("mouth-pwm".into()).spawn(move || {
        let mut planner = Planner::default();
        while !stopping.load(Ordering::Acquire) {
            let now = Instant::now();
            let inhibited = control.inhibited.load(Ordering::Acquire);
            let (target, reset) = planner.tick(now, control.input.load_full().map(|i| *i),
                control.crow.load_full().map(|t| *t), control.epoch.load(Ordering::Acquire), inhibited);
            let result = exchange(SOCKET, target, inhibited, reset, now);
            let mut state = match result {
                Ok(s) => { if s.owner.as_deref() == Some("manual") { planner.reset(); } s },
                Err(e) => {
                    // Never resume a stale pressed trigger after transport loss.
                    planner.reset();
                    MouthOutputState { backend: "pwm".into(), error: Some(e.to_string()), ..Default::default() }
                }
            };
            state.inhibited = inhibited;
            state.awaiting_neutral = !planner.neutral;
            control.state.store(Some(Arc::new(state)));
            std::thread::sleep(Duration::from_millis(20));
        }
        let _ = exchange(SOCKET, None, true, true, Instant::now());
    })?;
    Ok(Worker { stop, join: Some(join) })
}

fn exchange(path: &str, target: Option<f64>, inhibited: bool, reset: bool, sampled: Instant) -> std::io::Result<MouthOutputState> {
    let mut socket = UnixStream::connect(path)?;
    socket.set_read_timeout(Some(Duration::from_millis(100)))?;
    socket.set_write_timeout(Some(Duration::from_millis(100)))?;
    let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) } != 0 { return Err(std::io::Error::last_os_error()); }
    let remaining = Duration::from_millis(250).checked_sub(sampled.elapsed())
        .ok_or_else(|| std::io::Error::other("Mouth output expired"))?;
    let deadline = ts.tv_sec as f64 + ts.tv_nsec as f64*1e-9 + remaining.as_secs_f64();
    writeln!(socket, "{}", serde_json::json!({"jsonrpc":"2.0", "id":1, "method":"pwm.control",
        "params":{"action":"runtime", "open":target, "inhibit":inhibited, "stop":reset, "deadline":deadline}}))?;
    let mut reply = String::new();
    BufReader::new(socket).read_line(&mut reply)?;
    let v: serde_json::Value = serde_json::from_str(&reply)?;
    if v.get("error").is_some() { return Err(std::io::Error::other(v["error"].to_string())); }
    let r = &v["result"];
    if r["version"].as_u64() != Some(3) { return Err(std::io::Error::other("PWM service API 3 required")); }
    Ok(MouthOutputState { backend:"pwm".into(), target_open:target, available:true,
        enabled:r["enabled"].as_bool(), interface:r["interface"].as_str().map(str::to_owned),
        pulse_us:r["pulse_us"].as_u64().map(|v| v as u32), owner:r["owner"].as_str().map(str::to_owned),
        feedback:false, error:r["error"].as_str().map(str::to_owned), ..Default::default() })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn input(now: Instant, open: f64, epoch: u64) -> Option<Input> { Some(Input { at:now, open, epoch }) }
    #[test]
    fn neutral_press_release_and_stale_do_not_restart_output() {
        let t=Instant::now(); let mut p=Planner::default();
        assert_eq!(p.tick(t,input(t,1.,0),None,0,false).0,None);
        p.tick(t,input(t,0.,0),None,0,false);
        assert_eq!(p.tick(t,input(t,1.,0),None,0,false).0,Some(1.));
        let stale=t+FRESH;
        assert_eq!(p.tick(stale,input(t,1.,0),None,0,false).0,Some(0.));
        assert_eq!(p.tick(stale+CLOSE_HOLD,None,None,0,false).0,None);
        assert_eq!(p.tick(stale+CLOSE_HOLD,input(stale+CLOSE_HOLD,1.,0),None,0,false).0,None);
    }
    #[test]
    fn crow_timing_and_stop_override_a_held_trigger() {
        let t=Instant::now(); let mut p=Planner::default();
        p.tick(t,input(t,0.,0),Some(t),0,false);
        assert_eq!(p.tick(t+Duration::from_millis(250),None,Some(t),0,false).0,Some(0.5));
        assert_eq!(p.tick(t+Duration::from_secs(1),None,Some(t),0,false).0,Some(1.));
        assert_eq!(p.tick(t+Duration::from_millis(1750),None,Some(t),0,false).0,Some(0.5));
        assert_eq!(p.tick(t+Duration::from_secs(2),None,Some(t),0,false).0,Some(0.));
        assert_eq!(p.tick(t,input(t,1.,0),Some(t),1,false),(None,true));
        assert_eq!(p.tick(t,input(t,1.,1),None,1,false).0,None);
        assert_eq!(p.tick(t,input(t,0.,1),Some(t),1,true),(None,true));
    }
    #[test]
    fn retrigger_starts_from_command_and_hold_cannot_skip_closing() {
        let t=Instant::now(); let mut p=Planner::default();
        p.tick(t,input(t,0.,0),None,0,false);
        p.tick(t,input(t,0.4,0),None,0,false);
        assert_eq!(p.tick(t,input(t,1.,0),Some(t),0,false).0,Some(0.4));
        let end=t+Duration::from_secs(2);
        assert_eq!(p.tick(end,input(end,1.,0),Some(t),0,false).0,Some(0.));
        assert_eq!(p.tick(end+CLOSE_HOLD,input(end+CLOSE_HOLD,1.,0),Some(t),0,false).0,None);
        p.tick(end+CLOSE_HOLD,input(end+CLOSE_HOLD,0.,0),Some(t),0,false);
        assert_eq!(p.tick(end+CLOSE_HOLD,input(end+CLOSE_HOLD,1.,0),Some(t),0,false).0,Some(1.));
    }
    #[test]
    fn invalid_values_do_not_replace_the_last_command_and_stop_has_an_epoch() {
        let c=Control::new(); c.set(0.5);
        for v in [f64::NAN,f64::INFINITY,-1.0,2.0] { c.set(v); }
        assert_eq!(c.requested(),0.5);
        let old=c.input.load_full().unwrap(); c.stop();
        assert_ne!(old.epoch,c.epoch.load(Ordering::Acquire));
        c.shutdown(); c.set(1.0); c.crow();
        assert!(c.inhibited.load(Ordering::Acquire));
    }
    #[test]
    fn service_error_is_reported_not_an_output_acknowledgement() {
        let dir=tempfile::tempdir().unwrap(); let path=dir.path().join("pwm.sock");
        let server=std::os::unix::net::UnixListener::bind(&path).unwrap();
        let join=std::thread::spawn(move || {
            let (mut s,_)=server.accept().unwrap(); let mut line=String::new();
            BufReader::new(&mut s).read_line(&mut line).unwrap();
            let v:serde_json::Value=serde_json::from_str(&line).unwrap();
            assert_eq!(v["params"]["action"],"runtime"); assert_eq!(v["params"]["open"],0.5);
            writeln!(s,"{{\"id\":1,\"error\":{{\"message\":\"output failed\"}}}}").unwrap();
        });
        assert!(exchange(path.to_str().unwrap(),Some(0.5),false,false,Instant::now()).is_err());
        join.join().unwrap();
    }
}
