//! Held rooster voice, using the spectral parameters of the approved crow preview.
//! Oscillator phases and fresh noise continue across blocks; no PCM segment repeats.
use crate::rng::Rng;

const TABLE: &[u8] = include_bytes!("../assets/crow-parameters.bin");
const WIDTH: usize = 18; // Eight frequencies, eight amplitudes, RMS and periodicity.
type Frame = [f64; WIDTH];
const ATTACK: f64 = 1.01;
const RELEASE: f64 = 0.385;
const BLEND: f64 = 0.22;

fn frame(seconds: f64) -> Frame {
    let position = (seconds / 0.005).clamp(0.0, (TABLE.len() / (WIDTH * 4) - 1) as f64);
    let index = position as usize;
    let next = (index + 1).min(TABLE.len() / (WIDTH * 4) - 1);
    std::array::from_fn(|i| {
        let read = |row| {
            let offset = (row * WIDTH + i) * 4;
            f32::from_le_bytes(TABLE[offset..offset + 4].try_into().unwrap()) as f64
        };
        read(index) + (read(next) - read(index)) * position.fract()
    })
}

fn blend(a: Frame, b: Frame, fraction: f64) -> Frame {
    let w = 0.5 - 0.5 * (std::f64::consts::PI * fraction.clamp(0.0, 1.0)).cos();
    std::array::from_fn(|i| a[i] + (b[i] - a[i]) * w)
}

pub struct Crow {
    rate: f64,
    samples: u64,
    rng: Rng,
    phase: [f64; 8],
    base: Frame,
    current: Frame,
    from: Frame,
    to: Frame,
    drift: [f64; 10],
    smooth: [f64; 10],
    released: Option<(u64, Frame)>,
    noise_low: f64,
    noise_high: f64,
    noise_power: f64,
    voice_power: f64,
}

impl Crow {
    pub fn new(rate: u32, seed: u32) -> Self {
        let mut base = [0.0; WIDTH];
        for index in 280..=330 {
            let f = frame(index as f64 * 0.005);
            for i in 0..WIDTH { base[i] += f[i] / 51.0; }
        }
        let first = frame(0.34);
        Self {
            rate: rate as f64, samples: 0, rng: Rng::from_seed(seed), phase: [0.0; 8],
            base, current: first, from: first, to: first,
            drift: [0.0; 10], smooth: [0.0; 10], released: None,
            noise_low: 0.0, noise_high: 0.0, noise_power: 0.1, voice_power: 0.05,
        }
    }

    /// Release once, including an early release during the opening syllables.
    pub fn release(&mut self) {
        if self.released.is_none() { self.released = Some((self.samples, self.current)); }
    }

    pub fn finished(&self) -> bool {
        self.released.is_some_and(|(at, _)| (self.samples - at) as f64 / self.rate >= RELEASE)
    }

    fn parameters(&mut self) -> Frame {
        let elapsed = self.samples as f64 / self.rate;
        if let Some((at, previous)) = self.released {
            let t = (self.samples - at) as f64 / self.rate;
            return blend(previous, frame(1.75 + t), t / BLEND);
        }
        if elapsed < ATTACK { return frame(0.34 + elapsed); }
        // Smooth random changes at 200 Hz, independent of audio block boundaries.
        for i in 0..10 {
            self.drift[i] += 0.04 * (self.rng.standard_normal() as f64 - self.drift[i]);
            self.smooth[i] += 0.04 * (self.drift[i] - self.smooth[i]);
        }
        let mut target = self.base;
        for i in 0..8 {
            target[i] *= 1.0 + (self.smooth[0] * 0.07).clamp(-0.025, 0.025);
            target[i + 8] *= 1.0 + (self.smooth[i + 1] * 0.5).clamp(-0.2, 0.2);
        }
        target[16] *= 1.0 + (self.smooth[9] * 0.7).clamp(-0.25, 0.25);
        target[17] = 0.94;
        blend(frame(1.35), target, (elapsed - ATTACK) / BLEND)
    }

    pub fn block(&mut self, output: &mut [f32]) {
        let hop = (self.rate * 0.005).round() as u64;
        let low = 1.0 - (-std::f64::consts::TAU * 650.0 / self.rate).exp();
        let high = 1.0 - (-std::f64::consts::TAU * 7000.0 / self.rate).exp();
        let rms_alpha = 1.0 - (-1.0 / (0.01 * self.rate)).exp();
        for sample in output {
            if self.finished() { *sample = 0.0; continue; }
            if self.samples % hop == 0 {
                self.from = self.current;
                self.to = self.parameters();
            }
            let w = (self.samples % hop + 1) as f64 / hop as f64;
            self.current = std::array::from_fn(|i| self.from[i] + (self.to[i] - self.from[i]) * w);
            let mut voice = 0.0;
            for i in 0..8 {
                self.phase[i] = (self.phase[i] + std::f64::consts::TAU * self.current[i] / self.rate)
                    % std::f64::consts::TAU;
                voice += self.current[i + 8] * self.phase[i].sin();
            }
            let white = self.rng.standard_normal() as f64;
            self.noise_low += low * (white - self.noise_low);
            self.noise_high += high * (white - self.noise_high);
            let noise = self.noise_high - self.noise_low;
            self.noise_power += rms_alpha * (noise * noise - self.noise_power);
            self.voice_power += rms_alpha * (voice * voice - self.voice_power);
            let roughness = ((1.0 - self.current[17]) * 0.65).clamp(0.025, 0.45);
            let mixed = self.current[16] * ((1.0 - roughness).sqrt() * voice / self.voice_power.max(0.000025).sqrt()
                + roughness.sqrt() * noise / self.noise_power.max(0.0004).sqrt());
            let attack = (self.samples as f64 / self.rate / 0.02).min(1.0);
            let release = self.released.map_or(1.0, |(at, _)| {
                ((RELEASE - (self.samples - at) as f64 / self.rate) / 0.02).clamp(0.0, 1.0)
            });
            *sample = (0.7 * (mixed / 0.7).tanh() * attack * release) as f32;
            self.samples += 1;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn block_boundaries_do_not_change_the_voice_and_hold_does_not_repeat() {
        let mut a = Crow::new(48000, 134);
        let mut b = Crow::new(48000, 134);
        let mut whole = vec![0.0; 480000];
        let mut chunks = whole.clone();
        a.block(&mut whole);
        for chunk in chunks.chunks_mut(137) { b.block(chunk); }
        assert_eq!(whole, chunks);
        assert!(whole.iter().all(|s| s.is_finite() && s.abs() <= 0.7));
        assert_ne!(&whole[96000..115200], &whole[115200..134400]);
        assert!(!a.finished());
    }

    #[test]
    fn early_and_late_release_finish_without_restarting_on_repeated_false() {
        for held in [4800, 480000] {
            let mut voice = Crow::new(48000, 134);
            voice.block(&mut vec![0.0; held]);
            voice.release();
            let mut tail = vec![0.0; 24000];
            for chunk in tail.chunks_mut(480) { voice.release(); voice.block(chunk); }
            assert!(voice.finished());
            assert!(tail[20000..].iter().all(|s| *s == 0.0));
        }
    }
}
