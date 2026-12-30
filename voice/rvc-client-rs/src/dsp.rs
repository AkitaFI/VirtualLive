//! DSP for the RVC client: biquad filters, adaptive gate/AGC, 48k->16k resampler.
use std::collections::VecDeque;
use std::f64::consts::PI;
use std::sync::{Arc, Mutex};

#[derive(Clone)]
pub struct Biquad {
    b0: f64,
    b1: f64,
    b2: f64,
    a1: f64,
    a2: f64,
    z1: f64,
    z2: f64,
}

impl Biquad {
    fn from_coeffs(b0: f64, b1: f64, b2: f64, a0: f64, a1: f64, a2: f64) -> Self {
        Self {
            b0: b0 / a0,
            b1: b1 / a0,
            b2: b2 / a0,
            a1: a1 / a0,
            a2: a2 / a0,
            z1: 0.0,
            z2: 0.0,
        }
    }

    /// RBJ high-pass (Q = 0.7071 -> Butterworth 2nd order).
    pub fn hp(fs: f64, f: f64) -> Self {
        let q = std::f64::consts::FRAC_1_SQRT_2;
        let w0 = 2.0 * PI * f / fs;
        let alpha = w0.sin() / (2.0 * q);
        let c = w0.cos();
        Self::from_coeffs(
            (1.0 + c) / 2.0,
            -(1.0 + c),
            (1.0 + c) / 2.0,
            1.0 + alpha,
            -2.0 * c,
            1.0 - alpha,
        )
    }

    pub fn lp(fs: f64, f: f64) -> Self {
        let q = std::f64::consts::FRAC_1_SQRT_2;
        let w0 = 2.0 * PI * f / fs;
        let alpha = w0.sin() / (2.0 * q);
        let c = w0.cos();
        Self::from_coeffs(
            (1.0 - c) / 2.0,
            1.0 - c,
            (1.0 - c) / 2.0,
            1.0 + alpha,
            -2.0 * c,
            1.0 - alpha,
        )
    }

    pub fn notch(fs: f64, f: f64, q: f64) -> Self {
        let w0 = 2.0 * PI * f / fs;
        let alpha = w0.sin() / (2.0 * q);
        let c = w0.cos();
        Self::from_coeffs(1.0, -2.0 * c, 1.0, 1.0 + alpha, -2.0 * c, 1.0 - alpha)
    }

    #[inline]
    pub fn process(&mut self, x: f64) -> f64 {
        let y = self.b0 * x + self.z1;
        self.z1 = self.b1 * x - self.a1 * y + self.z2;
        self.z2 = self.b2 * x - self.a2 * y;
        y
    }
}

/// Linear-interpolated percentile, matching numpy.percentile defaults.
pub fn percentile(values: &[f64], p: f64) -> f64 {
    if values.is_empty() {
        return 0.0;
    }
    let mut s = values.to_vec();
    s.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let pos = (p / 100.0) * (s.len() - 1) as f64;
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    if lo == hi {
        s[lo]
    } else {
        s[lo] + (s[hi] - s[lo]) * (pos - lo as f64)
    }
}

pub struct ConditionCfg {
    pub in_hp: f64,
    pub agc: bool,
    pub agc_target: f64,
    pub agc_max: f64,
    pub in_gate: f64,
    pub gate_mult: f64,
    pub gate_hang: f64,
    /// Background-noise suppression strength 0..1 (0 = off).
    pub nr: f64,
}

/// Live-tunable parameters (the launcher writes a control file; the client
/// polls it every 150 ms and copies values here).
#[derive(Clone, Copy, Debug)]
pub struct LiveParams {
    pub gate: f64,
    pub mult: f64,
    pub hang: f64,
    pub agc_target: f64,
    pub agc_max: f64,
    pub mic_gain: f64,
    pub out_gain: f64,
    pub monitor_gain: f64,
    pub target_buffer: f64,
    pub nr: f64,
}

// ---------------------------------------------------------------------------
// Background noise suppressor (STFT spectral subtraction, 512-pt FFT)
// ---------------------------------------------------------------------------
//
// The adaptive gate already outputs exact zeros in silence; this stage removes
// the remaining fan / PC / room noise *while the user is speaking*, which the
// RVC model would otherwise copy into the converted voice.
//
// Frames are 480 samples (10 ms), FFT size 512.  The signal is split into
// 240-sample hops: Hann analysis window, 50% overlap-add with a rectangular
// synthesis window (Hann satisfies COLA at 50% overlap).  A per-bin noise
// estimate is learned while the gate is closed and slowly tracks the room; the
// Wiener-style gain is smoothed in time and frequency and clamped to a floor so
// quiet consonants are not destroyed.  Total added latency: 240 samples (5 ms).
const NS_FFT: usize = 512;
const NS_FRAME: usize = 480;
const NS_HOP: usize = 240;
const NS_BINS: usize = NS_FFT / 2 + 1;

fn fft(re: &mut [f64], im: &mut [f64], inverse: bool) {
    let n = re.len();
    let mut j = 0usize;
    for i in 1..n {
        let mut bit = n >> 1;
        while j & bit != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            re.swap(i, j);
            im.swap(i, j);
        }
    }
    let mut len = 2usize;
    while len <= n {
        let ang = 2.0 * PI / len as f64 * if inverse { 1.0 } else { -1.0 };
        let (wlen_re, wlen_im) = (ang.cos(), ang.sin());
        let mut i = 0usize;
        while i < n {
            let (mut w_re, mut w_im) = (1.0f64, 0.0f64);
            for k in 0..len / 2 {
                let u_re = re[i + k];
                let u_im = im[i + k];
                let b_re = re[i + k + len / 2];
                let b_im = im[i + k + len / 2];
                let v_re = b_re * w_re - b_im * w_im;
                let v_im = b_re * w_im + b_im * w_re;
                re[i + k] = u_re + v_re;
                im[i + k] = u_im + v_im;
                re[i + k + len / 2] = u_re - v_re;
                im[i + k + len / 2] = u_im - v_im;
                let nw_re = w_re * wlen_re - w_im * wlen_im;
                let nw_im = w_re * wlen_im + w_im * wlen_re;
                w_re = nw_re;
                w_im = nw_im;
            }
            i += len;
        }
        len <<= 1;
    }
    if inverse {
        let inv = 1.0 / n as f64;
        for k in 0..n {
            re[k] *= inv;
            im[k] *= inv;
        }
    }
}

pub struct NoiseSuppressor {
    win: Vec<f64>,
    prev: Vec<f32>,
    ola: Vec<f32>,
    noise: Vec<f64>,
    gain_prev: Vec<f64>,
    gamma_prev: Vec<f64>,
    init: bool,
    /// Tuning (overrides for offline experiments; defaults are the shipped ones).
    over_base: f64,
    over_slope: f64,
    floor_db: f64,
    dd_alpha: f64,
    drift: f64,
    learn: f64,
    /// Last measured suppression in dB (for logging/tests).
    pub last_reduction_db: f64,
}

impl NoiseSuppressor {
    pub fn new() -> Self {
        let win: Vec<f64> = (0..NS_FRAME)
            .map(|n| 0.5 - 0.5 * (2.0 * PI * n as f64 / (NS_FRAME as f64 - 1.0)).cos())
            .collect();
        let envf = |k: &str, d: f64| std::env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d);
        Self {
            win,
            prev: vec![0.0; NS_HOP],
            ola: vec![0.0; NS_HOP],
            noise: vec![0.0; NS_BINS],
            gain_prev: vec![1.0; NS_BINS],
            gamma_prev: vec![0.0; NS_BINS],
            init: false,
            over_base: envf("RVC_NS_OVER_BASE", 1.0),
            over_slope: envf("RVC_NS_OVER_SLOPE", 0.3),
            floor_db: envf("RVC_NS_FLOOR_DB", 16.0),
            dd_alpha: envf("RVC_NS_ALPHA", 0.97),
            drift: envf("RVC_NS_DRIFT", 0.00002),
            learn: envf("RVC_NS_LEARN", 0.05),
            last_reduction_db: 0.0,
        }
    }

    /// Process one hop (240 samples).  `noise_only` is true while the gate is
    /// closed (pure background) so the noise profile can adapt.  Output is the
    /// reconstructed hop delayed by 240 samples (5 ms).
    ///
    /// Gain rule: decision-directed Wiener filter (Ephraim-Malah style) with
    /// over-subtraction and a gain floor.  Compared with plain power
    /// subtraction this keeps the weak consonant bins much better, which is
    /// exactly what the RVC model needs to reproduce the words.
    fn process_hop(&mut self, hop: &[f32], out: &mut [f32], noise_only: bool, strength: f64) {
        let mut re = vec![0.0f64; NS_FFT];
        let mut im = vec![0.0f64; NS_FFT];
        for n in 0..NS_HOP {
            re[n] = self.prev[n] as f64 * self.win[n];
            re[NS_HOP + n] = hop[n] as f64 * self.win[NS_HOP + n];
        }
        self.prev.copy_from_slice(hop);
        fft(&mut re, &mut im, false);

        // strength 0 = bypass, but keep learning the noise profile so turning
        // the slider up takes effect immediately.
        let active = strength > 0.01;
        let over_sub = self.over_base + self.over_slope * strength;
        let floor_gain = 10f64.powf(-(self.floor_db * strength) / 20.0);
        let dd_alpha = self.dd_alpha;
        let drift = self.drift;
        let learn = self.learn;
        let mut gains = vec![1.0f64; NS_BINS];
        let mut before = 0.0f64;
        let mut after = 0.0f64;
        for k in 0..NS_BINS {
            let p = re[k] * re[k] + im[k] * im[k];
            if !self.init {
                if noise_only {
                    self.noise[k] = p;
                } else {
                    // No silence seen yet: keep a tiny estimate so speech is
                    // never mistaken for noise.  It is learned at the first pause.
                    self.noise[k] = (self.noise[k] * 0.9).max(1e-12);
                }
            } else if noise_only {
                self.noise[k] = (1.0 - learn) * self.noise[k] + learn * p;
            } else if p < self.noise[k] {
                // inside a short dip between syllables: follow the noise down
                self.noise[k] = 0.98 * self.noise[k] + 0.02 * p;
            } else {
                // very slow upward drift so a slowly changing fan is eventually
                // learned without speech ever inflating the noise estimate
                self.noise[k] = self.noise[k] * (1.0 + drift) + drift * p;
            }
            if active {
                let eps = 1e-12;
                let gamma = (p / (self.noise[k] * over_sub + eps)).min(1.0e4);
                let gain_prev = self.gain_prev[k];
                let g_prev_sq_gamma = gain_prev * gain_prev * self.gamma_prev[k];
                let xi_inst = (gamma - 1.0).max(0.0);
                let xi = (dd_alpha * g_prev_sq_gamma + (1.0 - dd_alpha) * xi_inst).max(0.0);
                let g = if self.noise[k] < 1e-11 {
                    1.0
                } else {
                    (xi / (1.0 + xi)).clamp(floor_gain, 1.0)
                };
                gains[k] = g;
                self.gamma_prev[k] = gamma;
                before += p;
                after += p * g * g;
            } else {
                self.gamma_prev[k] = 0.0;
            }
        }
        if noise_only {
            self.init = true;
        }
        if active && before > 1e-12 {
            let ratio = (after / before).clamp(1e-6, 1.0);
            let db = -10.0 * ratio.log10();
            self.last_reduction_db = 0.7 * self.last_reduction_db + 0.3 * db;
            for k in 0..NS_BINS {
                self.gain_prev[k] = gains[k];
                re[k] *= gains[k];
                im[k] *= gains[k];
            }
        } else {
            // bypass: keep the smoother from lagging when re-enabled
            for k in 0..NS_BINS {
                self.gain_prev[k] = 0.7 * self.gain_prev[k] + 0.3;
            }
        }
        // hermitian symmetry for the IFFT
        for k in 1..NS_BINS - 1 {
            re[NS_FFT - k] = re[k];
            im[NS_FFT - k] = -im[k];
        }
        fft(&mut re, &mut im, true);
        for n in 0..NS_HOP {
            out[n] = (re[n] as f32) + self.ola[n];
            self.ola[n] = re[NS_HOP + n] as f32;
        }
    }

    /// Feed a full 480-sample frame, get 480 processed samples back (5 ms delay).
    pub fn process_frame(&mut self, frame: &mut [f32], noise_only: bool, strength: f64) {
        if frame.len() != NS_FRAME {
            return;
        }
        let mut h0 = [0.0f32; NS_HOP];
        let mut h1 = [0.0f32; NS_HOP];
        h0.copy_from_slice(&frame[..NS_HOP]);
        h1.copy_from_slice(&frame[NS_HOP..]);
        let mut o0 = [0.0f32; NS_HOP];
        let mut o1 = [0.0f32; NS_HOP];
        self.process_hop(&h0, &mut o0, noise_only, strength);
        self.process_hop(&h1, &mut o1, noise_only, strength);
        frame[..NS_HOP].copy_from_slice(&o0);
        frame[NS_HOP..].copy_from_slice(&o1);
    }
}

impl Default for NoiseSuppressor {
    fn default() -> Self {
        Self::new()
    }
}


/// Mic conditioning: notch mains hum, high-pass, speech-band detector, adaptive
/// noise-floor gate (exact zeros in silence), auto-gain only while speech is
/// present.
///
/// Look-ahead gate (fixes "не слышно первую/последнюю букву"):
///  * filtered frames are kept in a 140 ms look-ahead ring;
///  * the gate decision uses the *newest* frame, but the audio emitted is the
///    frame from 140 ms earlier.  When speech crosses the threshold, the soft
///    first consonant / first syllable that was below the threshold is still
///    in the ring and is faded in instead of being cut;
///  * after the last speech frame, a hangover (~0.3 s) keeps the gate open and
///    the remaining look-ahead frames are emitted with a slow release fade, so
///    the word tail / last consonant is preserved;
///  * in silence the emitted audio is mathematically zero (fan/breath gone).
pub struct Conditioner {
    hp: Option<Biquad>,
    notches: Vec<Biquad>,
    sp_hp: Biquad,
    sp_lp: Biquad,
    agc: bool,
    cfg_gate: f64,
    cfg_mult: f64,
    cfg_hang: f64,
    cfg_agc_target: f64,
    cfg_agc_max: f64,
    mic_gain: f64,
    cfg_nr: f64,
    ns: NoiseSuppressor,
    live: Option<Arc<Mutex<LiveParams>>>,
    agc_gain: f64,
    noise_hist: VecDeque<f64>,
    gate_open: bool,
    gate_hang_left: i64,
    look: VecDeque<Vec<f32>>,
    look_frames: usize,
    emitting: bool,
    release_left: usize,
    env: f64,
    scratch: Vec<f64>,
    pub speech_rms: f64,
    pub gate_threshold: f64,
}

impl Conditioner {
    pub fn new(cfg: &ConditionCfg, fs: f64, live: Option<Arc<Mutex<LiveParams>>>) -> Self {
        let hp = if cfg.in_hp > 0.0 { Some(Biquad::hp(fs, cfg.in_hp)) } else { None };
        let mut notches = Vec::new();
        if cfg.in_hp > 0.0 {
            for hf in [50.0, 100.0, 150.0, 200.0, 250.0, 300.0] {
                if hf < cfg.in_hp + 40.0 {
                    notches.push(Biquad::notch(fs, hf, 30.0));
                }
            }
        }
        // 140 ms look-ahead, in frames of the caller's frame size (10 ms).
        let look_frames = ((0.14 * fs) as usize / 480).max(1);
        Self {
            hp,
            notches,
            sp_hp: Biquad::hp(fs, 300.0),
            sp_lp: Biquad::lp(fs, 3500.0),
            agc: cfg.agc,
            cfg_gate: cfg.in_gate,
            cfg_mult: cfg.gate_mult,
            cfg_hang: cfg.gate_hang,
            cfg_agc_target: cfg.agc_target,
            cfg_agc_max: cfg.agc_max,
            mic_gain: 1.0,
            cfg_nr: cfg.nr,
            ns: NoiseSuppressor::new(),
            live,
            agc_gain: 1.0,
            noise_hist: VecDeque::with_capacity(120),
            gate_open: false,
            gate_hang_left: 0,
            look: VecDeque::with_capacity(32),
            look_frames,
            emitting: false,
            release_left: 0,
            env: 0.0,
            scratch: Vec::new(),
            speech_rms: 0.0,
            gate_threshold: 0.0,
        }
    }

    fn refresh_live(&mut self) {
        if let Some(l) = &self.live {
            if let Ok(p) = l.lock() {
                self.cfg_gate = p.gate;
                self.cfg_mult = p.mult;
                self.cfg_hang = p.hang;
                self.cfg_agc_target = p.agc_target;
                self.cfg_agc_max = p.agc_max;
                self.mic_gain = p.mic_gain;
                self.cfg_nr = p.nr;
            }
        }
    }

    pub fn is_gate_open(&self) -> bool {
        self.gate_open
    }

    pub fn agc_gain(&self) -> f64 {
        self.agc_gain
    }

    /// Process one frame (10 ms) in place.  Returns (raw_peak, emitted_peak).
    /// The emitted audio is delayed by the look-ahead window (~140 ms).
    pub fn process_frame(&mut self, frame: &mut [f32], fs: f64) -> (f64, f64) {
        let n = frame.len();
        if n == 0 {
            return (0.0, 0.0);
        }
        self.refresh_live();
        let raw_peak = frame.iter().fold(0.0f64, |m, &x| m.max(x.abs() as f64));
        if self.scratch.len() < n {
            self.scratch.resize(n, 0.0);
        }
        let mut sp_energy = 0.0f64;
        for i in 0..n {
            let mut x = frame[i] as f64;
            if let Some(hp) = &mut self.hp {
                x = hp.process(x);
            }
            for nt in &mut self.notches {
                x = nt.process(x);
            }
            self.scratch[i] = x;
            let sp = self.sp_lp.process(self.sp_hp.process(x));
            sp_energy += sp * sp;
        }
        let speech_rms = (sp_energy / n as f64).sqrt();
        let mut filtered: Vec<f32> = self.scratch.iter().map(|&v| v as f32).collect();

        // adaptive noise floor: learn only while the gate is closed
        if !self.gate_open {
            self.noise_hist.push_back(speech_rms);
            if self.noise_hist.len() > 120 {
                self.noise_hist.pop_front();
            }
        }
        let hist: Vec<f64> = self.noise_hist.iter().copied().collect();
        let floor = if hist.len() >= 8 {
            percentile(&hist, 20.0)
        } else {
            percentile(&hist, 50.0)
        };
        let threshold = self.cfg_gate.max(floor * self.cfg_mult);
        let hang = (self.cfg_hang * fs).round() as i64;

        if speech_rms > threshold {
            self.gate_open = true;
            self.gate_hang_left = hang;
        } else if self.gate_open {
            self.gate_hang_left -= n as i64;
            if self.gate_hang_left <= 0 {
                self.gate_open = false;
            }
        }

        // AGC: applies only while speech is present; never below 1.0.
        // Attack is deliberately slow (0.10) so the opening syllable is not
        // pumped; release is very slow so a word tail is not swallowed.
        if self.agc {
            if self.gate_open && speech_rms > self.cfg_gate {
                let desired = (self.cfg_agc_target / speech_rms.max(1e-6)).min(self.cfg_agc_max);
                self.agc_gain = self.agc_gain * 0.90 + desired * 0.10;
            } else {
                self.agc_gain += (1.0 - self.agc_gain) * 0.01;
            }
            self.agc_gain = self.agc_gain.clamp(1.0, self.cfg_agc_max);
        }

        // Background-noise suppression while the gate is open (and noise-profile
        // learning while it is closed).  Applied before look-ahead so the
        // onset/tail logic and AGC operate on the cleaned signal.
        if n == NS_FRAME {
            self.ns.process_frame(&mut filtered, !self.gate_open, self.cfg_nr);
        }

        // Push the filtered frame into the look-ahead ring.
        self.look.push_back(filtered);

        // Decide which frame (if any) to emit now.
        //  * gate open: emit the oldest frame -> delayed by the full look-ahead.
        //    The frames that were captured just before the threshold crossing
        //    (soft consonant / first syllable) are still in the ring and are
        //    emitted now, so the first letter is not clipped.
        //  * gate just closed: drain everything still in the ring, applying a
        //    slow release fade -> the final consonant / word tail is kept.
        //  * closed and drained: output exact zeros and keep only the latest
        //    `look_frames` frames, ready for the next onset.
        let mut out_frame: Option<Vec<f32>> = None;
        if self.gate_open {
            if self.look.len() > self.look_frames {
                out_frame = self.look.pop_front();
            }
            self.emitting = true;
            self.release_left = self.look_frames;
        } else if self.emitting {
            if self.look.len() > self.look_frames {
                out_frame = self.look.pop_front();
            }
            self.release_left = self.release_left.saturating_sub(1);
            if self.look.len() <= self.look_frames && self.release_left == 0 {
                // release finished: drop the oldest silent frames, stay ready
                while self.look.len() > self.look_frames {
                    self.look.pop_front();
                }
                self.emitting = false;
            }
        } else {
            while self.look.len() > self.look_frames {
                self.look.pop_front();
            }
        }

        let mut emitted_peak = 0.0f64;
        match out_frame.take() {
            Some(mut of) => {
                if self.gate_open && self.env < 1.0 {
                    self.env += (1.0 - self.env) * 0.55; // ~25 ms fade-in
                    if self.env > 0.985 {
                        self.env = 1.0;
                    }
                } else if !self.gate_open {
                    self.env *= 0.93; // ~140 ms release while draining
                    if self.env < 0.02 {
                        self.env = 0.0;
                    }
                } else {
                    self.env = 1.0;
                }
                if !self.gate_open && self.env <= 0.0 {
                    of.iter_mut().for_each(|s| *s = 0.0);
                } else {
                    let scale = self.agc_gain * self.env * self.mic_gain;
                    for s in of.iter_mut() {
                        let y = (*s as f64 * scale).clamp(-0.95, 0.95) as f32;
                        *s = y;
                        emitted_peak = emitted_peak.max(y.abs() as f64);
                    }
                }
                frame.fill(0.0);
                let m = frame.len().min(of.len());
                frame[..m].copy_from_slice(&of[..m]);
            }
            None => {
                frame.fill(0.0);
            }
        }
        if !self.emitting {
            self.env = 0.0;
        }
        self.speech_rms = speech_rms;
        self.gate_threshold = threshold;
        (raw_peak, emitted_peak)
    }
}

/// 48 kHz -> 16 kHz decimator: 96-tap Hamming windowed-sinc FIR (fc 7 kHz)
/// followed by taking every 3rd sample.
pub struct Resampler {
    taps: Vec<f64>,
    hist: VecDeque<f64>,
    counter: u64,
}

impl Resampler {
    pub fn new() -> Self {
        let fs = 48000.0;
        let fc = 7000.0;
        let n = 96usize;
        let mut taps = vec![0.0f64; n];
        let mid = (n - 1) as f64 / 2.0;
        for (k, t) in taps.iter_mut().enumerate() {
            let x = k as f64 - mid;
            let sinc = if x.abs() < 1e-9 {
                1.0
            } else {
                (2.0 * PI * fc / fs * x).sin() / (PI * x)
            };
            let win = 0.54 - 0.46 * (2.0 * PI * k as f64 / (n as f64 - 1.0)).cos();
            *t = (2.0 * fc / fs) * sinc * win;
        }
        let sum: f64 = taps.iter().sum();
        for t in &mut taps {
            *t /= sum;
        }
        Self {
            taps,
            hist: VecDeque::from(vec![0.0f64; n]),
            counter: 0,
        }
    }

    pub fn process(&mut self, input: &[f32], out: &mut Vec<f32>) {
        for &s in input {
            self.hist.pop_front();
            self.hist.push_back(s as f64);
            if self.counter % 3 == 0 {
                let mut y = 0.0f64;
                for (k, &h) in self.taps.iter().enumerate() {
                    y += h * self.hist[k];
                }
                out.push(y as f32);
            }
            self.counter += 1;
        }
    }
}
