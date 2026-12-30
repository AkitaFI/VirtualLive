//! Offline harness for the background noise suppressor.
//!
//! Reads a 48 kHz mono f32 WAV, runs it through `dsp::NoiseSuppressor` in
//! 480-sample frames (noise profile learned while `noise_only` is true, i.e.
//! where the RMS is below a threshold), writes the result back to WAV.
//!
//! Usage: ns_test <in.wav> <out.wav> <strength 0..1> [gate_rms]
//! The WAV must be 16-bit PCM or 32-bit float, mono, 48 kHz.
use std::env;
use std::fs::File;
use std::io::{Read, Write};

#[path = "../dsp.rs"]
mod dsp;

fn read_wav(path: &str) -> (Vec<f32>, u32, u16, u16) {
    let mut buf = Vec::new();
    File::open(path).expect("open wav").read_to_end(&mut buf).expect("read wav");
    assert_eq!(&buf[0..4], b"RIFF");
    assert_eq!(&buf[8..12], b"WAVE");
    let mut pos = 12usize;
    let mut fmt_tag = 1u16;
    let mut channels = 1u16;
    let mut sr = 48000u32;
    let mut bits = 16u16;
    let mut data_range = (0usize, 0usize);
    while pos + 8 <= buf.len() {
        let id = &buf[pos..pos + 4];
        let size = u32::from_le_bytes([buf[pos + 4], buf[pos + 5], buf[pos + 6], buf[pos + 7]]) as usize;
        let body = pos + 8;
        if id == b"fmt " {
            fmt_tag = u16::from_le_bytes([buf[body], buf[body + 1]]);
            channels = u16::from_le_bytes([buf[body + 2], buf[body + 3]]);
            sr = u32::from_le_bytes([buf[body + 4], buf[body + 5], buf[body + 6], buf[body + 7]]);
            bits = u16::from_le_bytes([buf[body + 14], buf[body + 15]]);
        } else if id == b"data" {
            data_range = (body, (body + size).min(buf.len()));
        }
        pos = body + size + (size & 1);
    }
    let raw = &buf[data_range.0..data_range.1];
    let mut samples = Vec::new();
    if fmt_tag == 3 && bits == 32 {
        for c in raw.chunks_exact(4) {
            samples.push(f32::from_le_bytes([c[0], c[1], c[2], c[3]]));
        }
    } else if bits == 16 {
        for c in raw.chunks_exact(2) {
            samples.push(i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0);
        }
    } else {
        panic!("unsupported wav: tag={fmt_tag} bits={bits}");
    }
    let ch = channels as usize;
    if ch > 1 {
        let mono: Vec<f32> = samples.chunks_exact(ch).map(|f| f[0]).collect();
        samples = mono;
    }
    (samples, sr, channels, bits)
}

fn write_wav_f32(path: &str, samples: &[f32], sr: u32) {
    let data_len = samples.len() * 4;
    let mut f = File::create(path).expect("create wav");
    f.write_all(b"RIFF").unwrap();
    f.write_all(&((36 + data_len) as u32).to_le_bytes()).unwrap();
    f.write_all(b"WAVEfmt ").unwrap();
    f.write_all(&16u32.to_le_bytes()).unwrap();
    f.write_all(&3u16.to_le_bytes()).unwrap(); // IEEE float
    f.write_all(&1u16.to_le_bytes()).unwrap();
    f.write_all(&sr.to_le_bytes()).unwrap();
    f.write_all(&(sr * 4).to_le_bytes()).unwrap();
    f.write_all(&4u16.to_le_bytes()).unwrap();
    f.write_all(&32u16.to_le_bytes()).unwrap();
    f.write_all(b"data").unwrap();
    f.write_all(&(data_len as u32).to_le_bytes()).unwrap();
    for s in samples {
        f.write_all(&s.to_le_bytes()).unwrap();
    }
}

fn main() {
    let a: Vec<String> = env::args().collect();
    if a.len() < 4 {
        eprintln!("usage: ns_test <in.wav> <out.wav> <strength 0..1> [gate_rms]");
        std::process::exit(2);
    }
    let strength: f64 = a[3].parse().unwrap();
    let gate_rms: f64 = a.get(4).and_then(|s| s.parse().ok()).unwrap_or(0.01);
    let (x, sr, _, _) = read_wav(&a[1]);
    assert_eq!(sr, 48000);
    let mut ns = dsp::NoiseSuppressor::new();
    let mut out: Vec<f32> = Vec::with_capacity(x.len() + 480);
    let mut max_db = 0.0f64;
    let mut sum_db = 0.0f64;
    let mut n_frames = 0.0f64;
    let mut frame = vec![0.0f32; 480];
    let mut i = 0usize;
    while i < x.len() {
        let n = (x.len() - i).min(480);
        for k in 0..480 {
            frame[k] = if k < n { x[i + k] } else { 0.0 };
        }
        let rms = (frame.iter().map(|&s| (s as f64) * (s as f64)).sum::<f64>() / 480.0).sqrt();
        let noise_only = rms < gate_rms;
        ns.process_frame(&mut frame, noise_only, strength);
        out.extend_from_slice(&frame);
        if !noise_only && strength > 0.01 {
            max_db = max_db.max(ns.last_reduction_db);
            sum_db += ns.last_reduction_db;
            n_frames += 1.0;
        }
        i += 480;
    }
    write_wav_f32(&a[2], &out, sr);
    println!(
        "processed {} samples; speech frames {}; avg reduction {:.1} dB; peak {:.1} dB",
        out.len(),
        n_frames,
        if n_frames > 0.0 { sum_db / n_frames } else { 0.0 },
        max_db
    );
}
