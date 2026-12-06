//! Render the exact streaming RT voice without opening an audio device.
fn main() -> anyhow::Result<()> {
    let path = std::env::args().nth(1).expect("output WAV path");
    let mut voice = sounds::crow::Crow::new(sounds::SR, 134);
    let mut samples = vec![0.0; sounds::SR as usize * 10];
    let held = (sounds::SR as f64 * 9.615).round() as usize;
    voice.block(&mut samples[..held]);
    voice.release();
    voice.block(&mut samples[held..]);
    sounds::to_wav(&samples, std::path::Path::new(&path))?;
    Ok(())
}
