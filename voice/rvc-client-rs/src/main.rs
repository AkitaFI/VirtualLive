//! Lightweight RVC streaming client (Rust): mic -> RVC server -> VB-Cable.
//!
//! Wire protocol is identical to client_rvc.py:
//!   GET  /health  -> layout: ctx_samples, block_samples, fade_samples, sr_in, sr_out
//!   POST /convert?ctx=&block=&fade=
//!        body : float32[ctx + block] @ 16 kHz
//!        reply: float32[block + fade] @ 48 kHz
//!
//! The heavy RVC model stays on the server (Colab T4 or local GPU); this client
//! only captures the mic, cleans it (notch + high-pass + speech-band gate + AGC),
//! resamples to 16 kHz, talks HTTP, crossfades chunks and plays the result into
//! `CABLE Input (VB-Audio Virtual Cable)`.
mod dsp;

use std::collections::VecDeque;
use std::io::Read;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use cpal::{Device, SampleFormat, Stream, StreamConfig};

const SR: u32 = 48000;
const SR_NET: f64 = 16000.0;
const MAX_BLOCK_SEC: f64 = 2.0;
const MIC_FRAME: usize = 480; // 10 ms conditioning frame (look-ahead gate needs fine frames)

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------
#[derive(Clone)]
struct Args {
    url: String,
    in_dev: String,
    out_dev: String,
    monitor_thru: bool,
    monitor_gain: f32,
    gain: f32,
    target_buffer: f64,
    timeout: f64,
    in_hp: f64,
    agc: bool,
    agc_target: Option<f64>,
    agc_max: Option<f64>,
    in_gate: Option<f64>,
    gate_mult: Option<f64>,
    gate_hangover: Option<f64>,
    profile: String,
    verbose: bool,
    list_devices: bool,
    pitch: Option<f64>,
    control: String,
    pipeline: usize,
    nr: f64,
}

impl Default for Args {
    fn default() -> Self {
        let env = |k: &str| std::env::var(k).ok();
        // Platform defaults: the app always passes RVC_IN_DEV / RVC_OUT_DEV
        // explicitly; these are only fallbacks for standalone runs.
        let default_in = if cfg!(target_os = "windows") {
            "Микрофон (3- USB PnP Audio Device)"
        } else {
            ""
        };
        let default_out = if cfg!(target_os = "windows") {
            "CABLE Input (VB-Audio Virtual Cable)"
        } else if cfg!(target_os = "macos") {
            "BlackHole 2ch"
        } else {
            "VirtualLive_Cable"
        };
        Self {
            url: env("RVC_URL").unwrap_or_default(),
            in_dev: env("RVC_IN_DEV").unwrap_or_else(|| default_in.into()),
            out_dev: env("RVC_OUT_DEV").unwrap_or_else(|| default_out.into()),
            monitor_thru: env("RVC_MONITOR_THRU").map(|v| v == "1" || v == "true").unwrap_or(false),
            monitor_gain: env("RVC_MONITOR_GAIN").and_then(|v| v.parse().ok()).unwrap_or(0.8),
            gain: env("RVC_GAIN").and_then(|v| v.parse().ok()).unwrap_or(1.0),
            target_buffer: env("RVC_TARGET_BUFFER")
                .and_then(|v| v.parse().ok())
                .unwrap_or(0.8),
            timeout: 30.0,
            in_hp: env("RVC_IN_HP").and_then(|v| v.parse().ok()).unwrap_or(120.0),
            agc: env("RVC_NO_IN_AGC").map(|v| v != "1").unwrap_or(true),
            agc_target: None,
            agc_max: None,
            in_gate: None,
            gate_mult: None,
            gate_hangover: None,
            profile: env("RVC_INPUT_PROFILE").unwrap_or_else(|| "medium".into()),
            verbose: env("RVC_VERBOSE").map(|v| v == "1" || v == "true").unwrap_or(false),
            list_devices: false,
            pitch: None,
            control: env("RVC_CONTROL_FILE").unwrap_or_default(),
            pipeline: env("RVC_PIPELINE").and_then(|v| v.parse().ok()).unwrap_or(2),
            nr: env("RVC_NR").and_then(|v| v.parse().ok()).unwrap_or(0.6),
        }
    }
}

fn parse_args() -> Result<Args, String> {
    let mut a = Args::default();
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let mut i = 0usize;
    let need = |i: &mut usize, argv: &Vec<String>, name: &str| -> Result<String, String> {
        *i += 1;
        argv.get(*i).cloned().ok_or_else(|| format!("missing value for {name}"))
    };
    while i < argv.len() {
        match argv[i].as_str() {
            "--url" => a.url = need(&mut i, &argv, "--url")?,
            "--in-dev" => a.in_dev = need(&mut i, &argv, "--in-dev")?,
            "--out-dev" => a.out_dev = need(&mut i, &argv, "--out-dev")?,
            "--monitor-thru" => a.monitor_thru = true,
            "--monitor-gain" => {
                a.monitor_gain = need(&mut i, &argv, "--monitor-gain")?
                    .parse()
                    .map_err(|_| "bad --monitor-gain")?
            }
            "--gain" => a.gain = need(&mut i, &argv, "--gain")?.parse().map_err(|_| "bad --gain")?,
            "--target-buffer" => {
                a.target_buffer = need(&mut i, &argv, "--target-buffer")?
                    .parse()
                    .map_err(|_| "bad --target-buffer")?
            }
            "--timeout" => {
                a.timeout = need(&mut i, &argv, "--timeout")?.parse().map_err(|_| "bad --timeout")?
            }
            "--in-hp" => a.in_hp = need(&mut i, &argv, "--in-hp")?.parse().map_err(|_| "bad --in-hp")?,
            "--no-in-agc" => a.agc = false,
            "--in-agc-target" => {
                a.agc_target = Some(
                    need(&mut i, &argv, "--in-agc-target")?
                        .parse()
                        .map_err(|_| "bad --in-agc-target")?,
                )
            }
            "--in-agc-max" => {
                a.agc_max = Some(
                    need(&mut i, &argv, "--in-agc-max")?.parse().map_err(|_| "bad --in-agc-max")?,
                )
            }
            "--in-gate" => {
                a.in_gate = Some(need(&mut i, &argv, "--in-gate")?.parse().map_err(|_| "bad --in-gate")?)
            }
            "--gate-mult" => {
                a.gate_mult = Some(
                    need(&mut i, &argv, "--gate-mult")?.parse().map_err(|_| "bad --gate-mult")?,
                )
            }
            "--gate-hangover" => {
                a.gate_hangover = Some(
                    need(&mut i, &argv, "--gate-hangover")?
                        .parse()
                        .map_err(|_| "bad --gate-hangover")?,
                )
            }
            "--input-profile" => a.profile = need(&mut i, &argv, "--input-profile")?,
            "--verbose" => a.verbose = true,
            "--list-devices" => a.list_devices = true,
            "--control" => a.control = need(&mut i, &argv, "--control")?,
            "--nr" => a.nr = need(&mut i, &argv, "--nr")?.parse().map_err(|_| "bad --nr")?,
            "--pitch" => {
                a.pitch = Some(need(&mut i, &argv, "--pitch")?.parse().map_err(|_| "bad --pitch")?)
            }
            "-h" | "--help" => {
                println!(
                    "rvc-client: mic -> RVC server -> VB-Cable\n\
                     --url URL  --in-dev NAME  --out-dev NAME  --target-buffer S  --gain G\n\
                     --input-profile low|medium|high  --monitor-thru  --list-devices  --verbose"
                );
                std::process::exit(0);
            }
            other => return Err(format!("unknown argument: {other}")),
        }
        i += 1;
    }
    if !a.list_devices && a.url.is_empty() {
        return Err("--url is required (or set RVC_URL); use --list-devices to see devices".into());
    }
    Ok(a)
}

// ---------------------------------------------------------------------------
// sensitivity presets (matched to client_rvc.py)
// ---------------------------------------------------------------------------
struct Profile {
    target: f64,
    max: f64,
    gate: f64,
    mult: f64,
    hang: f64,
}

fn profile(name: &str) -> Profile {
    // Sensitivity presets.  The gate threshold is deliberately low: the
    // look-ahead gate already uses an adaptive noise floor, so a hard floor
    // here only needs to reject true silence.  A high floor is what cut the
    // first/last letters previously.
    match name {
        "low" => Profile { target: 0.050, max: 4.0, gate: 0.0008, mult: 3.0, hang: 0.25 },
        "high" => Profile { target: 0.060, max: 10.0, gate: 0.0003, mult: 1.8, hang: 0.40 },
        _ => Profile { target: 0.055, max: 6.0, gate: 0.0005, mult: 2.4, hang: 0.32 },
    }
}

// ---------------------------------------------------------------------------
// device helpers
// ---------------------------------------------------------------------------
fn list_devices() {
    let host = cpal::default_host();
    println!("Host: {:?}", host.id());
    if let Ok(devs) = host.devices() {
        for d in devs {
            let name = d.name().unwrap_or_else(|_| "?".into());
            let ic = d
                .default_input_config()
                .map(|c| format!("{:?} {}ch@{}", c.sample_format(), c.channels(), c.sample_rate().0))
                .unwrap_or_else(|_| "no-in".into());
            let oc = d
                .default_output_config()
                .map(|c| format!("{:?} {}ch@{}", c.sample_format(), c.channels(), c.sample_rate().0))
                .unwrap_or_else(|_| "no-out".into());
            println!("  {name}\n    in : {ic}\n    out: {oc}");
        }
    }
}

fn find_device(host: &cpal::Host, spec: &str, input: bool) -> Result<Device, String> {
    let want = spec.split('@').next().unwrap_or(spec).trim().to_lowercase();
    if want.is_empty() {
        // Empty spec = the OS default input/output device.
        return if input {
            host.default_input_device()
                .ok_or_else(|| "no default input device (use --list-devices)".to_string())
        } else {
            host.default_output_device()
                .ok_or_else(|| "no default output device (use --list-devices)".to_string())
        };
    }
    let devs: Vec<Device> = host
        .devices()
        .map_err(|e| format!("enumerate devices: {e}"))?
        .collect();
    let mut best: Option<(usize, Device)> = None; // (score, device)
    for d in devs {
        let name = d.name().unwrap_or_default();
        let lname = name.to_lowercase();
        let caps_ok = if input {
            d.default_input_config().is_ok()
        } else {
            d.default_output_config().is_ok()
        };
        if !caps_ok {
            continue;
        }
        let score = if lname == want {
            0
        } else if lname.contains(&want) || want.contains(&lname) {
            1
        } else {
            continue;
        };
        if best.as_ref().map(|(s, _)| score < *s).unwrap_or(true) {
            best = Some((score, d));
        }
    }
    match best {
        Some((_, d)) => Ok(d),
        None => Err(format!("device not found: {spec:?} (use --list-devices)")),
    }
}

// ---------------------------------------------------------------------------
// HTTP client
// ---------------------------------------------------------------------------
struct HttpClient {
    agent: ureq::Agent,
    url: String,
}

#[derive(Clone, Debug)]
struct Layout {
    ctx: usize,
    block: usize,
    fade: usize,
    pitch: f64,
    index_rate: f64,
    protect: f64,
    index_rows: u64,
    index_device: String,
    providers: String,
}

impl HttpClient {
    fn new(url: &str, timeout: f64) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(10))
            .timeout_read(Duration::from_secs_f64(timeout))
            .timeout_write(Duration::from_secs_f64(timeout))
            .build();
        Self { agent, url: url.trim_end_matches('/').to_string() }
    }

    fn health(&self) -> Result<Layout, String> {
        let resp = self
            .agent
            .get(&format!("{}/health", self.url))
            .call()
            .map_err(|e| format!("health: {e}"))?;
        let v: serde_json::Value = resp.into_json().map_err(|e| format!("health json: {e}"))?;
        if v.get("ready").and_then(|x| x.as_bool()) != Some(true) {
            return Err("server not ready".into());
        }
        let g = |k: &str| v.get(k).cloned().unwrap_or(serde_json::Value::Null);
        Ok(Layout {
            ctx: g("ctx_samples").as_u64().unwrap_or(0) as usize,
            block: g("block_samples").as_u64().unwrap_or(0) as usize,
            fade: g("fade_samples").as_u64().unwrap_or(0) as usize,
            pitch: g("pitch").as_f64().unwrap_or(0.0),
            index_rate: g("index_rate").as_f64().unwrap_or(0.0),
            protect: g("protect").as_f64().unwrap_or(0.0),
            index_rows: g("index_rows").as_u64().unwrap_or(0),
            index_device: g("index_device").as_str().unwrap_or("?").to_string(),
            providers: g("providers")
                .as_array()
                .map(|a| a.iter().filter_map(|x| x.as_str()).collect::<Vec<_>>().join(", "))
                .unwrap_or_else(|| "?".into()),
        })
    }

    fn wait_ready(&self) -> Result<Layout, String> {
        let mut last = String::new();
        for i in 0..240 {
            match self.health() {
                Ok(l) => return Ok(l),
                Err(e) => {
                    last = e;
                    if i % 5 == 0 {
                        println!("[client] waiting for server ({i}): {last}");
                    }
                    std::thread::sleep(Duration::from_secs(2));
                }
            }
        }
        Err(format!("server not ready: {last}"))
    }

    fn convert(
        &self,
        payload: &[f32],
        ctx: usize,
        block: usize,
        fade: usize,
    ) -> Result<Vec<f32>, String> {
        let mut body = Vec::with_capacity(payload.len() * 4);
        for &s in payload {
            body.extend_from_slice(&s.to_le_bytes());
        }
        let resp = self
            .agent
            .post(&format!("{}/convert?ctx={ctx}&block={block}&fade={fade}", self.url))
            .set("Content-Type", "application/octet-stream")
            .send_bytes(&body)
            .map_err(|e| format!("convert: {e}"))?;
        let mut buf = Vec::new();
        resp.into_reader()
            .read_to_end(&mut buf)
            .map_err(|e| format!("read response: {e}"))?;
        let want = (block + fade) * 3;
        if buf.len() != want * 4 {
            return Err(format!("bad response size: got {} bytes, want {}", buf.len(), want * 4));
        }
        let mut out = Vec::with_capacity(want);
        for chunk in buf.chunks_exact(4) {
            out.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
        }
        Ok(out)
    }
}

// ---------------------------------------------------------------------------
// shared audio state
// ---------------------------------------------------------------------------
struct Shared {
    in_q: Mutex<VecDeque<Vec<f32>>>,
    out_q: Mutex<VecDeque<Vec<f32>>>,
    out_samples: Mutex<usize>,
    primed: AtomicBool,
    primed_reported: AtomicBool,
    underruns: AtomicU64,
    overruns: AtomicU64,
    in_peak_micro: AtomicU64,  // conditioned peak * 1e6, reset each stats tick
    raw_peak_micro: AtomicU64, // raw peak * 1e6, reset each stats tick
    gate_open: AtomicBool,
    running: AtomicBool,
    // monitor ("hear yourself") path
    mon_q: Mutex<VecDeque<Vec<f32>>>,
    mon_samples: Mutex<usize>,
    mon_primed: AtomicBool,
    metrics: Mutex<VecDeque<f64>>,
    // live-tunable parameters, polled from the control file by a helper thread
    live: Arc<Mutex<dsp::LiveParams>>,
    // last applied output gain (atomic-free: output callback reads this small mutex)
    out_gain: Mutex<f32>,
    mon_gain: Mutex<f32>,
}

impl Shared {
    fn new(live: dsp::LiveParams) -> Self {
        Self {
            in_q: Mutex::new(VecDeque::new()),
            out_q: Mutex::new(VecDeque::new()),
            out_samples: Mutex::new(0),
            primed: AtomicBool::new(false),
            primed_reported: AtomicBool::new(false),
            underruns: AtomicU64::new(0),
            overruns: AtomicU64::new(0),
            in_peak_micro: AtomicU64::new(0),
            raw_peak_micro: AtomicU64::new(0),
            gate_open: AtomicBool::new(false),
            running: AtomicBool::new(true),
            mon_q: Mutex::new(VecDeque::new()),
            mon_samples: Mutex::new(0),
            mon_primed: AtomicBool::new(false),
            metrics: Mutex::new(VecDeque::with_capacity(100)),
            live: Arc::new(Mutex::new(live)),
            out_gain: Mutex::new(1.0),
            mon_gain: Mutex::new(0.8),
        }
    }
}

/// Everything the input callback needs, own state kept inside the closure.
struct InputState {
    cond: dsp::Conditioner,
    acc: Vec<f32>,
}

fn build_input_stream(
    device: &Device,
    shared: Arc<Shared>,
    cond_cfg: dsp::ConditionCfg,
    live: Arc<Mutex<dsp::LiveParams>>,
    verbose: bool,
) -> Result<Stream, String> {
    let supported = device.default_input_config().map_err(|e| format!("input config: {e}"))?;
    let fmt = supported.sample_format();
    let mut cfg: StreamConfig = supported.config();
    cfg.sample_rate = cpal::SampleRate(SR);
    let ch = cfg.channels as usize;
    let state = InputState {
        cond: dsp::Conditioner::new(&cond_cfg, SR as f64, Some(live)),
        acc: Vec::with_capacity(MIC_FRAME * 2),
    };
    let err_cb = move |e| {
        if verbose {
            eprintln!("[client] input stream error: {e}");
        }
    };
    let on_frame = |frame: &mut [f32], state: &mut InputState, shared: &Shared| {
        let (raw_peak, cond_peak) = state.cond.process_frame(frame, SR as f64);
        let ip = (cond_peak * 1e6) as u64;
        shared.in_peak_micro.fetch_max(ip, Ordering::Relaxed);
        let rp = (raw_peak * 1e6) as u64;
        shared.raw_peak_micro.fetch_max(rp, Ordering::Relaxed);
        shared.gate_open.store(state.cond.is_gate_open(), Ordering::Relaxed);
        shared.in_q.lock().unwrap().push_back(frame.to_vec());
    };

    let stream = match fmt {
        SampleFormat::F32 => {
            let mut st = state;
            let sh = shared.clone();
            let cb = move |data: &[f32], _: &cpal::InputCallbackInfo| {
                for frame in data.chunks_exact(ch) {
                    st.acc.push(frame[0]);
                    if st.acc.len() == MIC_FRAME {
                        let mut f: Vec<f32> = st.acc.drain(..).collect();
                        on_frame(&mut f, &mut st, &sh);
                    }
                }
            };
            device.build_input_stream(&cfg, cb, err_cb, None)
        }
        SampleFormat::I16 => {
            let mut st = state;
            let sh = shared.clone();
            let cb = move |data: &[i16], _: &cpal::InputCallbackInfo| {
                for frame in data.chunks_exact(ch) {
                    st.acc.push(frame[0] as f32 / 32768.0);
                    if st.acc.len() == MIC_FRAME {
                        let mut f: Vec<f32> = st.acc.drain(..).collect();
                        on_frame(&mut f, &mut st, &sh);
                    }
                }
            };
            device.build_input_stream(&cfg, cb, err_cb, None)
        }
        other => return Err(format!("unsupported input sample format {other:?}")),
    }
    .map_err(|e| format!("build input stream: {e}"))?;
    stream.play().map_err(|e| format!("play input: {e}"))?;
    Ok(stream)
}

fn queue_to_output(
    data: &mut [f32],
    frames: usize,
    channels: usize,
    q: &mut VecDeque<Vec<f32>>,
    samples: &mut usize,
    primed: &AtomicBool,
    target: usize,
    gain: f32,
    underruns: Option<&AtomicU64>,
) {
    for s in data.iter_mut() {
        *s = 0.0;
    }
    if !primed.load(Ordering::Relaxed) && *samples >= target {
        primed.store(true, Ordering::Relaxed);
    }
    if !primed.load(Ordering::Relaxed) {
        return;
    }
    let mut got = 0usize;
    while got < frames {
        let Some(front) = q.front_mut() else { break };
        let take = (frames - got).min(front.len());
        for k in 0..take {
            let y = (front[k] * gain).clamp(-1.0, 1.0);
            let base = (got + k) * channels;
            for c in 0..channels {
                data[base + c] = y;
            }
        }
        if take == front.len() {
            q.pop_front();
        } else {
            front.drain(..take);
        }
        got += take;
    }
    *samples = samples.saturating_sub(got);
    if got < frames {
        // Brief starvation: output what we have and keep playing.  Re-priming
        // to the full target buffer here would insert a long silence every
        // time a single chunk is late -> the "запинки" the user heard.
        if let Some(u) = underruns {
            u.fetch_add(1, Ordering::Relaxed);
        }
    }
}

fn build_output_stream(
    device: &Device,
    shared: Arc<Shared>,
    _gain: f32,
    monitor: bool,
    verbose: bool,
) -> Result<Stream, String> {
    let supported = device.default_output_config().map_err(|e| format!("output config: {e}"))?;
    let fmt = supported.sample_format();
    let mut cfg: StreamConfig = supported.config();
    cfg.sample_rate = cpal::SampleRate(SR);
    let ch = cfg.channels as usize;
    let err_cb = move |e| {
        if verbose {
            eprintln!("[client] output stream error: {e}");
        }
    };
    let stream = match fmt {
        SampleFormat::F32 => {
            let sh = shared.clone();
            let cb = move |data: &mut [f32], _: &cpal::OutputCallbackInfo| {
                let frames = data.len() / ch;
                let gain = if monitor {
                    *sh.mon_gain.lock().unwrap()
                } else {
                    *sh.out_gain.lock().unwrap()
                };
                let target = {
                    let p = sh.live.lock().unwrap();
                    (SR as f64 * (p.target_buffer - 0.20).clamp(0.30, 1.5)) as usize
                };
                let mut q = if monitor { sh.mon_q.lock().unwrap() } else { sh.out_q.lock().unwrap() };
                let mut samples =
                    if monitor { sh.mon_samples.lock().unwrap() } else { sh.out_samples.lock().unwrap() };
                let primed = if monitor { &sh.mon_primed } else { &sh.primed };
                queue_to_output(
                    data,
                    frames,
                    ch,
                    &mut q,
                    &mut samples,
                    primed,
                    target,
                    gain,
                    if monitor { None } else { Some(&sh.underruns) },
                );
            };
            device.build_output_stream(&cfg, cb, err_cb, None)
        }
        SampleFormat::I16 => {
            let sh = shared.clone();
            let cb = move |data: &mut [i16], _: &cpal::OutputCallbackInfo| {
                let frames = data.len() / ch;
                let gain = if monitor {
                    *sh.mon_gain.lock().unwrap()
                } else {
                    *sh.out_gain.lock().unwrap()
                };
                let target = {
                    let p = sh.live.lock().unwrap();
                    (SR as f64 * (p.target_buffer - 0.15).clamp(0.35, 1.5)) as usize
                };
                let mut tmp = vec![0.0f32; data.len()];
                let mut q = if monitor { sh.mon_q.lock().unwrap() } else { sh.out_q.lock().unwrap() };
                let mut samples =
                    if monitor { sh.mon_samples.lock().unwrap() } else { sh.out_samples.lock().unwrap() };
                let primed = if monitor { &sh.mon_primed } else { &sh.primed };
                queue_to_output(
                    &mut tmp,
                    frames,
                    ch,
                    &mut q,
                    &mut samples,
                    primed,
                    target,
                    gain,
                    if monitor { None } else { Some(&sh.underruns) },
                );
                for (i, s) in data.iter_mut().enumerate() {
                    *s = (tmp[i].clamp(-1.0, 1.0) * 32767.0) as i16;
                }
            };
            device.build_output_stream(&cfg, cb, err_cb, None)
        }
        other => return Err(format!("unsupported output sample format {other:?}")),
    }
    .map_err(|e| format!("build output stream: {e}"))?;
    stream.play().map_err(|e| format!("play output: {e}"))?;
    Ok(stream)
}

// ---------------------------------------------------------------------------
// reader thread: mic blocks -> server -> playback queue
// ---------------------------------------------------------------------------
fn reader_loop(
    url: String,
    timeout: f64,
    shared: Arc<Shared>,
    args: Arc<Args>,
    layout: Layout,
) {
    let http = Arc::new(HttpClient::new(&url, timeout));
    let block48 = layout.block * 3;
    let ctx = layout.ctx;
    let block = layout.block;
    let fade = layout.fade;
    let fade48 = fade * 3;
    let pipeline = args.pipeline.clamp(1, 4);
    let mut limit = ((args.target_buffer + 2.0 * (block as f64 / SR_NET)) * SR as f64) as usize;

    let mut resampler = dsp::Resampler::new();
    let mut in_acc: Vec<f32> = Vec::with_capacity(block48 * 2);
    let mut hist16: Vec<f32> = vec![0.0; ctx];
    let mut first = true;
    let mut prev_tail: Option<Vec<f32>> = None;
    let fade_ramp: Vec<f32> = (0..fade48).map(|k| k as f32 / fade48.max(1) as f32).collect();

    // Pipelined conversion: up to `pipeline` chunks are converted concurrently
    // by the server (separate connections), so a single slow request never
    // stalls the next chunk.  Results are consumed in FIFO order, so the
    // overlap/crossfade chain stays sample-exact.
    type Job = std::thread::JoinHandle<Result<(Vec<f32>, f64), (String, f64)>>;
    let mut ready: VecDeque<Vec<f32>> = VecDeque::new(); // payloads waiting for a free slot
    let mut inflight: VecDeque<Job> = VecDeque::new();
    let mut last_duration = 0.0f64;

    let dispatch = |ready: &mut VecDeque<Vec<f32>>, inflight: &mut VecDeque<Job>| {
        while inflight.len() < pipeline {
            let Some(payload) = ready.pop_front() else { break };
            let h = http.clone();
            let (c, b, f) = (ctx, block, fade);
            inflight.push_back(std::thread::spawn(move || {
                let t0 = Instant::now();
                match h.convert(&payload, c, b, f) {
                    Ok(s) => Ok((s, t0.elapsed().as_secs_f64())),
                    Err(e) => Err((e, t0.elapsed().as_secs_f64())),
                }
            }));
        }
    };

    while shared.running.load(Ordering::Relaxed) {
        // 1) Move captured audio into payloads (as many as are available).
        loop {
            let popped = { shared.in_q.lock().unwrap().pop_front() };
            match popped {
                Some(f) => in_acc.extend_from_slice(&f),
                None => break,
            }
        }
        while in_acc.len() >= block48 {
            let raw48: Vec<f32> = in_acc.drain(..block48).collect();
            let mut block16: Vec<f32> = Vec::with_capacity(block + 64);
            resampler.process(&raw48, &mut block16);
            block16.resize(block, 0.0);

            let mut payload: Vec<f32> = Vec::with_capacity(ctx + block);
            if ctx > 0 {
                if hist16.len() < ctx {
                    payload.extend(std::iter::repeat(0.0f32).take(ctx - hist16.len()));
                }
                payload.extend_from_slice(&hist16[hist16.len().saturating_sub(ctx)..]);
            }
            payload.extend_from_slice(&block16);
            if ctx > 0 {
                hist16.extend_from_slice(&block16);
                let keep = hist16.len().saturating_sub(ctx);
                hist16.drain(..keep);
            }
            ready.push_back(payload);
        }
        dispatch(&mut ready, &mut inflight);

        // 2) If a result is ready, consume the oldest (FIFO).
        if inflight.is_empty() {
            std::thread::sleep(Duration::from_millis(2));
            continue;
        }
        let handle = inflight.pop_front().unwrap();
        let seg = match handle.join() {            Ok(Ok((seg, rtt))) => {
                last_duration = rtt;
                {
                    let mut m = shared.metrics.lock().unwrap();
                    m.push_back(rtt);
                    if m.len() > 100 {
                        m.pop_front();
                    }
                }
                seg
            }
            Ok(Err((e, _))) => {
                eprintln!("[client] convert failed: {e} - reconnecting");
                std::thread::sleep(Duration::from_secs(1));
                if let Ok(info) = http.wait_ready() {
                    if info.block != block || info.ctx != ctx || info.fade != fade {
                        eprintln!("[client] server layout changed; restarting client");
                        shared.running.store(false, Ordering::Relaxed);
                        return;
                    }
                }
                continue;
            }
            Err(_) => {
                eprintln!("[client] convert worker panicked - reconnecting");
                std::thread::sleep(Duration::from_secs(1));
                continue;
            }
        };

        // crossfade the overlap with the previous chunk's tail
        let mut out: Vec<f32>;
        if first {
            out = seg[fade48..fade48 + block48].to_vec();
            first = false;
            if !shared.primed_reported.swap(true, Ordering::Relaxed) && args.verbose {
                println!(
                    "[client] playback primed (buffer {:.0} ms)",
                    1000.0 * *shared.out_samples.lock().unwrap() as f64 / SR as f64
                );
            }
        } else {
            out = seg[..block48].to_vec();
            if let Some(tail) = &prev_tail {
                let n = fade48.min(out.len()).min(tail.len());
                for k in 0..n {
                    out[k] = tail[tail.len() - n + k] * (1.0 - fade_ramp[k]) + out[k] * fade_ramp[k];
                }
            }
        }
        prev_tail = Some(seg[block48..block48 + fade48].to_vec());

        {
            let mut q = shared.out_q.lock().unwrap();
            let mut samples = shared.out_samples.lock().unwrap();
            let p = *shared.live.lock().unwrap();
            limit = ((p.target_buffer + 2.0 * (block as f64 / SR_NET)) * SR as f64) as usize;
            // Too much buffered?  Drop only the excess from the front so a
            // burst can never create a huge gap (a whole 0.5 s chunk used to
            // be discarded -> audible "запинка"/jump).
            let mut excess = (*samples + out.len()).saturating_sub(limit);
            while excess > 0 {
                match q.front_mut() {
                    Some(front) => {
                        if front.len() <= excess {
                            excess -= front.len();
                            q.pop_front();
                        } else {
                            front.drain(..excess);
                            excess = 0;
                        }
                        shared.overruns.fetch_add(1, Ordering::Relaxed);
                    }
                    None => break,
                }
            }
            *samples = *samples + out.len();
            if *samples > limit {
                *samples = limit;
            }
            q.push_back(out.clone());
        }
        if args.monitor_thru {
            let mut q = shared.mon_q.lock().unwrap();
            let mut samples = shared.mon_samples.lock().unwrap();
            let mut excess = (*samples + out.len()).saturating_sub(limit);
            while excess > 0 {
                match q.front_mut() {
                    Some(front) => {
                        if front.len() <= excess {
                            excess -= front.len();
                            q.pop_front();
                        } else {
                            front.drain(..excess);
                            excess = 0;
                        }
                    }
                    None => break,
                }
            }
            *samples = (*samples + out.len()).min(limit);
            q.push_back(out);
        }
    }
}

fn stats_loop(shared: Arc<Shared>, layout: Layout, args: Arc<Args>) {
    let mut last_signal = Instant::now();
    let mut warned = false;
    while shared.running.load(Ordering::Relaxed) {
        std::thread::sleep(Duration::from_secs(2));
        if !shared.running.load(Ordering::Relaxed) {
            break;
        }
        let ipk = shared.in_peak_micro.swap(0, Ordering::Relaxed) as f64 / 1e6;
        let rpk = shared.raw_peak_micro.swap(0, Ordering::Relaxed) as f64 / 1e6;
        let gate = shared.gate_open.load(Ordering::Relaxed);
        let under = shared.underruns.load(Ordering::Relaxed);
        let over = shared.overruns.load(Ordering::Relaxed);
        let buf = *shared.out_samples.lock().unwrap();
        let primed = shared.primed.load(Ordering::Relaxed);
        let (avg, p95) = {
            let m = shared.metrics.lock().unwrap();
            if m.is_empty() {
                (0.0, 0.0)
            } else {
                let avg = 1000.0 * m.iter().sum::<f64>() / m.len() as f64;
                let mut v: Vec<f64> = m.iter().copied().collect();
                v.sort_by(|a, b| a.partial_cmp(b).unwrap());
                let idx = ((v.len() as f64 - 1.0) * 0.95).round() as usize;
                (avg, 1000.0 * v[idx])
            }
        };
        if ipk > 0.01 {
            last_signal = Instant::now();
            warned = false;
        }
        let silent_for = last_signal.elapsed().as_secs();
        let mut note = String::new();
        if rpk < 0.002 && silent_for > 8 && !warned {
            warned = true;
            note = format!(
                " | [mic] NO SIGNAL for {silent_for} s (raw peak {rpk:.4}) - microphone is silent! Check the physical mute switch / Windows mic privacy / device"
            );
        }
        let block_ms = 1000.0 * layout.block as f64 / SR_NET;
        let buf_ms = 1000.0 * buf as f64 / SR as f64;
        let lat_ms = block_ms + buf_ms + avg;
        println!(
            "[client] rtt+infer avg {:.0} ms p95 {:.0} ms | buffer {:.0} ms | est. latency ~{:.0} ms | in_peak {:.3} raw {:.3} gate {} | underruns {} overruns {}{}{}",
            avg, p95, buf_ms, lat_ms, ipk, rpk,
            if gate { "open" } else { "closed" },
            under, over,
            if primed { "" } else { " (buffering)" },
            note
        );
    }
}

fn main() {
    let args = match parse_args() {
        Ok(a) => Arc::new(a),
        Err(e) => {
            eprintln!("error: {e}");
            std::process::exit(2);
        }
    };
    if args.list_devices {
        list_devices();
        return;
    }

    let host = cpal::default_host();
    let in_dev = match find_device(&host, &args.in_dev, true) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("[client] {e}");
            std::process::exit(1);
        }
    };
    let out_dev = match find_device(&host, &args.out_dev, false) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("[client] {e}");
            std::process::exit(1);
        }
    };
    println!("[client] input : {}", in_dev.name().unwrap_or_default());
    println!("[client] output: {}", out_dev.name().unwrap_or_default());

    let http = HttpClient::new(&args.url, args.timeout);
    let layout = match http.wait_ready() {
        Ok(l) => l,
        Err(e) => {
            eprintln!("[client] {e}");
            std::process::exit(1);
        }
    };
    let block_sec = layout.block as f64 / SR_NET;
    if !(0.1..=MAX_BLOCK_SEC).contains(&block_sec) {
        eprintln!("[client] unsupported server block size: {block_sec:.2}s");
        std::process::exit(1);
    }
    println!(
        "[client] server ready: block={:.2}s ({} @16k), ctx={:.2}s ({}), fade={:.2}s ({})",
        block_sec, layout.block, layout.ctx as f64 / SR_NET, layout.ctx, layout.fade as f64 / SR_NET, layout.fade
    );
    println!(
        "[client] server: pitch={} index_rate={} protect={} index_rows={} index_device={} providers=[{}]",
        layout.pitch, layout.index_rate, layout.protect, layout.index_rows, layout.index_device, layout.providers
    );
    if let Some(p) = args.pitch {
        if (p - layout.pitch).abs() > 1e-6 {
            println!(
                "[client] WARNING: --pitch={p} differs from server pitch={}; pass --pitch to the server instead",
                layout.pitch
            );
        }
    }
    println!(
        "[client] target buffer {:.2}s, block {:.2}s, ctx {:.2}s, fade {:.2}s",
        args.target_buffer, block_sec, layout.ctx as f64 / SR_NET, layout.fade as f64 / SR_NET
    );

    let prof = profile(&args.profile);
    let cond_cfg = dsp::ConditionCfg {
        in_hp: args.in_hp,
        agc: args.agc,
        agc_target: args.agc_target.unwrap_or(prof.target),
        agc_max: args.agc_max.unwrap_or(prof.max),
        in_gate: args.in_gate.unwrap_or(prof.gate),
        gate_mult: args.gate_mult.unwrap_or(prof.mult),
        gate_hang: args.gate_hangover.unwrap_or(prof.hang),
        nr: args.nr.clamp(0.0, 1.0),
    };
    let live = dsp::LiveParams {
        gate: cond_cfg.in_gate,
        mult: cond_cfg.gate_mult,
        hang: cond_cfg.gate_hang,
        agc_target: cond_cfg.agc_target,
        agc_max: cond_cfg.agc_max,
        mic_gain: 1.0,
        out_gain: args.gain as f64,
        monitor_gain: args.monitor_gain as f64,
        target_buffer: args.target_buffer,
        nr: args.nr.clamp(0.0, 1.0),
    };

    let shared = Arc::new(Shared::new(live));
    *shared.out_gain.lock().unwrap() = args.gain;
    *shared.mon_gain.lock().unwrap() = args.monitor_gain;
    let running = shared.clone();
    let _ = ctrlc::set_handler(move || {
        running.running.store(false, Ordering::Relaxed);
    });

    // Optional live control file: the launcher writes JSON with gain / gate /
    // buffer values; poll it and apply without restarting the client.
    if !args.control.is_empty() {
        let ctl_path = args.control.clone();
        let ctl_shared = shared.clone();
        let ctl_verbose = args.verbose;
        std::thread::spawn(move || {
            let mut last_mtime: Option<std::time::SystemTime> = None;
            loop {
                if !ctl_shared.running.load(Ordering::Relaxed) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(150));
                let meta = match std::fs::metadata(&ctl_path) {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                let mt = meta.modified().ok();
                if mt.is_none() || mt == last_mtime {
                    continue;
                }
                last_mtime = mt;
                let text = match std::fs::read_to_string(&ctl_path) {
                    Ok(t) => t,
                    Err(_) => continue,
                };
                let v: serde_json::Value = match serde_json::from_str(&text) {
                    Ok(v) => v,
                    Err(_) => continue,
                };
                let num = |k: &str| v.get(k).and_then(|x| x.as_f64());
                if let Ok(mut p) = ctl_shared.live.lock() {
                    if let Some(x) = num("gate") {
                        p.gate = x.clamp(0.0001, 0.05);
                    }
                    if let Some(x) = num("mult") {
                        p.mult = x.clamp(1.2, 8.0);
                    }
                    if let Some(x) = num("hang") {
                        p.hang = x.clamp(0.05, 1.0);
                    }
                    if let Some(x) = num("agc_target") {
                        p.agc_target = x.clamp(0.01, 0.2);
                    }
                    if let Some(x) = num("agc_max") {
                        p.agc_max = x.clamp(1.0, 20.0);
                    }
                    if let Some(x) = num("mic_gain") {
                        p.mic_gain = x.clamp(0.0, 8.0);
                    }
                    if let Some(x) = num("out_gain") {
                        p.out_gain = x.clamp(0.0, 4.0);
                    }
                    if let Some(x) = num("monitor_gain") {
                        p.monitor_gain = x.clamp(0.0, 4.0);
                    }
                    if let Some(x) = num("target_buffer") {
                        p.target_buffer = x.clamp(0.3, 2.5);
                    }
                    if let Some(x) = num("nr") {
                        p.nr = x.clamp(0.0, 1.0);
                    }
                }
                if let Ok(mut g) = ctl_shared.out_gain.lock() {
                    if let Some(x) = num("out_gain") {
                        *g = x.clamp(0.0, 4.0) as f32;
                    }
                }
                if let Ok(mut g) = ctl_shared.mon_gain.lock() {
                    if let Some(x) = num("monitor_gain") {
                        *g = x.clamp(0.0, 4.0) as f32;
                    }
                }
                if ctl_verbose {
                    println!("[client] control updated: {}", text.trim());
                }
            }
        });
    }

    let _in_stream = match build_input_stream(&in_dev, shared.clone(), cond_cfg, shared.live.clone(), args.verbose) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("[client] {e}");
            std::process::exit(1);
        }
    };
    let _out_stream =
        match build_output_stream(&out_dev, shared.clone(), args.gain, false, args.verbose) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("[client] {e}");
                std::process::exit(1);
            }
        };

    let _mon_stream = if args.monitor_thru {
        match host.default_output_device() {
            Some(d) => match build_output_stream(
                &d,
                shared.clone(),
                args.monitor_gain,
                true,
                args.verbose,
            ) {
                Ok(s) => {
                    println!(
                        "[client] monitor: слушаю себя на «{}» (gain {:.2}); в игру по-прежнему идёт CABLE Input",
                        d.name().unwrap_or_default(),
                        args.monitor_gain
                    );
                    Some(s)
                }
                Err(e) => {
                    eprintln!("[client] monitor stream failed: {e}");
                    None
                }
            },
            None => {
                eprintln!("[client] monitor stream failed: no default output device");
                None
            }
        }
    } else {
        None
    };

    let r_shared = shared.clone();
    let r_args = args.clone();
    let r_layout = layout.clone();
    let r_url = args.url.clone();
    let reader = std::thread::spawn(move || {
        reader_loop(r_url, r_args.timeout, r_shared, r_args, r_layout);
    });
    let s_shared = shared.clone();
    let s_args = args.clone();
    let s_layout = layout.clone();
    let stats = std::thread::spawn(move || {
        stats_loop(s_shared, s_layout, s_args);
    });

    println!("[client] streaming. Ctrl+C to stop.");
    while shared.running.load(Ordering::Relaxed) {
        std::thread::sleep(Duration::from_millis(200));
    }
    let _ = reader.join();
    let _ = stats.join();
}
