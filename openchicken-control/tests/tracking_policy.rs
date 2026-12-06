//! Interface regression tests only: no trained policy, simulator or hardware.
//! Requires ONNX Runtime >= 1.23, like recurrent_policy.rs.
use openchicken_control::obs::Observation;
use openchicken_control::policy::{Net, Policy, PolicyPaths, validate};
use std::path::PathBuf;

fn fixture(name: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(format!("{name}.onnx"))
}

fn load() -> Policy {
    Policy::load(
        &PolicyPaths {
            walk: fixture("feedforward"),
            skills: vec![fixture("tracking")],
            ..Default::default()
        },
        0.05,
    )
    .unwrap()
}

fn obs(sample: f32, previous_action: f32) -> Observation {
    let mut data = [0.0; 61];
    data[0] = sample;
    data[6] = 0.3;
    data[20] = 0.4;
    data[34..48].fill(previous_action);
    data[48..].fill(99.0); // Native commands must never become tracking observations.
    Observation::from(data)
}

#[test]
#[ignore = "requires ONNX Runtime >= 1.23"]
fn history_prefill_order_previous_action_and_embedded_phase() {
    let mut policy = load();
    let first = policy.infer(&obs(1.0, 88.0), Net::Skill(0)).unwrap();
    assert_eq!(&first[..10], &[1.0; 10]);
    assert_eq!(&first[10..], &[0.0, 0.3, 0.4, 0.0]);
    let mut expected = vec![1.0; 10];
    for step in 1..13 {
        expected.remove(0);
        expected.push((step + 1) as f32);
        let action = policy.infer(&obs((step + 1) as f32, 0.7), Net::Skill(0)).unwrap();
        assert_eq!(&action[..10], expected.as_slice());
        assert_eq!(&action[10..], &[0.7, 0.3, 0.4, (step % 4) as f32]);
    }
}

#[test]
#[ignore = "requires ONNX Runtime >= 1.23"]
fn switch_and_explicit_reset_start_a_fresh_episode_without_changing_native() {
    let mut policy = load();
    let observation = obs(1.0, 88.0);
    let native = policy.infer(&observation, Net::Walk).unwrap();
    let first = policy.infer(&observation, Net::Skill(0)).unwrap();
    assert_ne!(first, policy.infer(&observation, Net::Skill(0)).unwrap());
    assert_eq!(native, policy.infer(&observation, Net::Walk).unwrap());
    assert_eq!(first, policy.infer(&observation, Net::Skill(0)).unwrap());
    policy.infer(&observation, Net::Skill(0)).unwrap();
    policy.reset();
    assert_eq!(first, policy.infer(&observation, Net::Skill(0)).unwrap());
}

#[test]
#[ignore = "requires ONNX Runtime >= 1.23"]
fn reloading_an_unchanged_active_tracking_model_preserves_history_and_phase() {
    let mut old = load();
    old.infer(&obs(1.0, 0.0), Net::Skill(0)).unwrap();
    old.infer(&obs(2.0, 0.6), Net::Skill(0)).unwrap();
    let mut replacement = load();
    replacement.carry_over(&old);
    assert_eq!(
        old.infer(&obs(3.0, 0.7), Net::Skill(0)).unwrap(),
        replacement.infer(&obs(3.0, 0.7), Net::Skill(0)).unwrap()
    );
}

#[test]
#[ignore = "requires ONNX Runtime >= 1.23"]
fn invalid_feedback_resets_tracking_and_commands_are_not_tracking_inputs() {
    let mut policy = load();
    let first = policy.infer(&obs(1.0, 0.0), Net::Skill(0)).unwrap();
    for _ in 0..12 {
        policy.infer(&obs(2.0, 0.5), Net::Skill(0)).unwrap();
    }
    assert!(policy.infer(&obs(f32::NAN, 0.0), Net::Skill(0)).is_err());
    assert_eq!(first, policy.infer(&obs(1.0, 0.0), Net::Skill(0)).unwrap());
    assert!(policy.infer(&obs(1.0, f32::INFINITY), Net::Skill(0)).is_err());
    // The first frame discards the previous policy's action, even if it was invalid.
    assert_eq!(first, policy.infer(&obs(1.0, f32::NAN), Net::Skill(0)).unwrap());
    let mut data = [0.0; 61];
    data[48..].fill(f32::NAN);
    assert!(policy.infer(&Observation::from(data), Net::Skill(0)).is_ok());
    assert!(policy.infer(&Observation::from(data), Net::Walk).is_err());
}

#[test]
#[ignore = "requires ONNX Runtime >= 1.23"]
fn tracking_contract_is_checked_at_load() {
    validate(&fixture("tracking")).unwrap();
    for name in [
        "tracking_bad_history",
        "tracking_bad_time_type",
        "tracking_bad_time_shape",
        "tracking_missing_time",
        "tracking_extra_input",
    ] {
        assert!(validate(&fixture(name)).is_err(), "accepted {name}");
    }
}
