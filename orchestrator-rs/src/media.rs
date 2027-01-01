use anyhow::{bail, Result};
use serde::Serialize;
use std::path::Path;
use tokio::process::Command;

#[derive(Debug, Serialize)]
pub struct QaLayerAReport {
    pub ok: bool,
    pub resolution: Option<String>,
    pub video_codec: Option<String>,
    pub audio_codec: Option<String>,
    pub duration_s: Option<f64>,
    pub issues: Vec<String>,
}

fn bin_name(key: &str, default: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| default.to_string())
}

pub async fn concat_chunks(chunks: &[String], out_video: &Path) -> Result<()> {
    if chunks.is_empty() {
        bail!("No chunk files provided");
    }
    let list_path = out_video.with_extension("concat.txt");
    let content = chunks
        .iter()
        .map(|c| format!("file '{}'", c.replace('\\', "/")))
        .collect::<Vec<_>>()
        .join("\n");
    std::fs::write(&list_path, content)?;

    let status = Command::new(bin_name("FFMPEG_BIN", "ffmpeg"))
        .args(["-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i"])
        .arg(&list_path)
        .args(["-c", "copy", "-y"])
        .arg(out_video)
        .status()
        .await?;
    let _ = std::fs::remove_file(&list_path);
    if !status.success() {
        bail!("ffmpeg concat failed with status {status}");
    }
    Ok(())
}

pub async fn master_loudnorm(video: &Path, audio: &Path, out: &Path) -> Result<()> {
    let status = Command::new(bin_name("FFMPEG_BIN", "ffmpeg"))
        .args(["-hide_banner", "-nostats", "-i"])
        .arg(video)
        .args(["-i"])
        .arg(audio)
        .args([
            "-map", "0:v:0", "-map", "1:a:0",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", "-y",
        ])
        .arg(out)
        .status()
        .await?;
    if !status.success() {
        bail!("ffmpeg loudnorm master failed with status {status}");
    }
    Ok(())
}

pub async fn extract_keyframes(video: &Path, out_dir: &Path, interval_s: f64) -> Result<()> {
    std::fs::create_dir_all(out_dir)?;
    let pattern = out_dir.join("kf_%04d.jpg");
    let vf = format!("fps=1/{interval_s:.2}");
    let status = Command::new(bin_name("FFMPEG_BIN", "ffmpeg"))
        .args(["-hide_banner", "-loglevel", "error", "-i"])
        .arg(video)
        .args(["-vf", &vf, "-q:v", "4", "-y"])
        .arg(pattern)
        .status()
        .await?;
    if !status.success() {
        bail!("ffmpeg keyframe extraction failed with status {status}");
    }
    Ok(())
}

pub async fn qa_layer_a(video: &Path, fmt: &str) -> Result<QaLayerAReport> {
    let (exp_w, exp_h) = if fmt == "short" { (1080u64, 1920u64) } else { (1920u64, 1080u64) };
    let mut issues = Vec::new();
    let mut resolution = None;
    let mut video_codec = None;
    let mut audio_codec = None;
    let mut duration_s = None;

    if !video.exists() {
        return Ok(QaLayerAReport {
            ok: false,
            resolution,
            video_codec,
            audio_codec,
            duration_s,
            issues: vec![format!("Video not found: {}", video.display())],
        });
    }

    let out = Command::new(bin_name("FFPROBE_BIN", "ffprobe"))
        .args([
            "-v", "error", "-show_entries",
            "stream=codec_type,codec_name,width,height:format=duration",
            "-of", "json",
        ])
        .arg(video)
        .output()
        .await?;

    if out.status.success() {
        let v: serde_json::Value = serde_json::from_slice(&out.stdout)?;
        if let Some(streams) = v.get("streams").and_then(|s| s.as_array()) {
            for s in streams {
                match s.get("codec_type").and_then(|x| x.as_str()) {
                    Some("video") => {
                        video_codec = s.get("codec_name").and_then(|x| x.as_str()).map(String::from);
                        if let (Some(w), Some(h)) = (
                            s.get("width").and_then(|x| x.as_u64()),
                            s.get("height").and_then(|x| x.as_u64()),
                        ) {
                            resolution = Some(format!("{w}x{h}"));
                            if (w, h) != (exp_w, exp_h) {
                                issues.push(format!("Resolution mismatch: {w}x{h} != {exp_w}x{exp_h}"));
                            }
                        }
                    }
                    Some("audio") => {
                        audio_codec = s.get("codec_name").and_then(|x| x.as_str()).map(String::from);
                    }
                    _ => {}
                }
            }
        }
        duration_s = v
            .get("format")
            .and_then(|f| f.get("duration"))
            .and_then(|d| d.as_str())
            .and_then(|s| s.parse::<f64>().ok());
        if fmt == "short" {
            if let Some(d) = duration_s {
                if d >= 60.0 {
                    issues.push(format!("Short duration {d:.2}s exceeds 60s limit"));
                }
            }
        }
    } else {
        issues.push("ffprobe failed".into());
    }

    // Black/freeze/silence detection
    let det = Command::new(bin_name("FFMPEG_BIN", "ffmpeg"))
        .args(["-hide_banner", "-nostats", "-i"])
        .arg(video)
        .args([
            "-vf", "blackdetect=d=1.5:pix_th=0.05,freezedetect=n=0.003:d=4",
            "-af", "silencedetect=noise=-45dB:d=3.0",
            "-f", "null", "-",
        ])
        .output()
        .await?;
    let stderr = String::from_utf8_lossy(&det.stderr);
    let blacks = stderr.matches("black_start:").count();
    let freezes = stderr.matches("freeze_start:").count();
    let silences = stderr.matches("silence_start:").count();
    if blacks > 0 { issues.push(format!("Detected {blacks} black segment(s)")); }
    if freezes > 0 { issues.push(format!("Detected {freezes} freeze segment(s)")); }
    if silences > 0 { issues.push(format!("Detected {silences} extended silence(s)")); }

    Ok(QaLayerAReport {
        ok: issues.is_empty(),
        resolution,
        video_codec,
        audio_codec,
        duration_s,
        issues,
    })
}
