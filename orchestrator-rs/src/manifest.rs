use anyhow::{bail, Result};
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WordTiming {
    pub word: String,
    pub start_ms: f64,
    pub end_ms: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WordsFile {
    pub words: Vec<WordTiming>,
    #[serde(default)]
    pub duration_ms: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SfxCue {
    pub file: String,
    pub frame: u64,
    pub gain_db: f64,
    #[serde(default = "default_pitch")]
    pub pitch: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scene: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub trigger: Option<String>,
}

fn default_pitch() -> f64 {
    1.0
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Caption {
    pub word: String,
    pub start_frame: u64,
    pub end_frame: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Chapter {
    pub title: String,
    pub start_frame: u64,
    pub start_s: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Manifest {
    pub fps: u32,
    pub width: u32,
    pub height: u32,
    pub aspect: String,
    pub format: String,
    pub duration_frames: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub topic: Option<String>,
    pub scenes: Vec<serde_json::Value>,
    pub captions: Vec<Caption>,
    pub sfx_cues: Vec<SfxCue>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chapters: Option<Vec<Chapter>>,
}

/// Simple deterministic LCG PRNG so SFX jitter is reproducible across runs.
struct Lcg(u64);
impl Lcg {
    fn next_f64(&mut self) -> f64 {
        self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        ((self.0 >> 33) as f64) / (u32::MAX as f64)
    }
    fn range(&mut self, lo: f64, hi: f64) -> f64 {
        lo + (hi - lo) * self.next_f64()
    }
}

/// Resolve SFX cues with deterministic ±5% pitch and ±10% volume jitter,
/// capping simultaneous cues to `max_simultaneous` within ~160ms (5 frames @ 30fps).
pub fn resolve_sfx_cues(mut cues: Vec<SfxCue>, max_simultaneous: usize, seed: u64) -> Vec<SfxCue> {
    cues.sort_by_key(|c| c.frame);
    let mut rng = Lcg(seed);
    let mut resolved: Vec<SfxCue> = Vec::with_capacity(cues.len());
    for mut cue in cues {
        let nearby = resolved.iter().filter(|r| r.frame.abs_diff(cue.frame) <= 5).count();
        if nearby >= max_simultaneous {
            continue;
        }
        let vol_jitter = rng.range(0.9, 1.1);
        let pitch_jitter = rng.range(0.95, 1.05);
        cue.gain_db = ((cue.gain_db + (vol_jitter - 1.0) * 9.0) * 100.0).round() / 100.0;
        cue.pitch = (pitch_jitter * 1000.0).round() / 1000.0;
        resolved.push(cue);
    }
    resolved
}

pub fn format_dims(fmt: &str) -> (u32, u32, u32, &'static str) {
    match fmt {
        "long" => (1920, 1080, 30, "landscape"),
        _ => (1080, 1920, 30, "portrait"),
    }
}

pub fn compile_manifest(storyboard_path: &Path, words_path: &Path, out_path: &Path, fmt: &str) -> Result<Manifest> {
    let sb_text = std::fs::read_to_string(storyboard_path)?;
    let sb: serde_json::Value = serde_json::from_str(&sb_text)?;
    let words_text = std::fs::read_to_string(words_path)?;
    let wj: WordsFile = serde_json::from_str(&words_text)?;

    let (width, height, fps, aspect) = format_dims(fmt);
    let scenes_in = sb.get("scenes").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    if scenes_in.is_empty() {
        bail!("Storyboard has no scenes");
    }

    let to_frame = |ms: f64| ((ms * fps as f64 / 1000.0).round()) as u64;
    let total_frames = to_frame(wj.duration_ms + 1800.0).max(scenes_in.len() as u64 * 14);
    let per_scene = (total_frames / scenes_in.len() as u64).max(14);

    let mut scenes = Vec::with_capacity(scenes_in.len());
    let mut raw_cues: Vec<SfxCue> = Vec::new();
    for (i, mut s) in scenes_in.into_iter().enumerate() {
        let start = i as u64 * per_scene;
        let dur = if i == 0 { per_scene } else { per_scene };
        if let Some(obj) = s.as_object_mut() {
            obj.insert("start_frame".into(), start.into());
            obj.insert("duration_frames".into(), dur.into());
            if let Some(arr) = obj.get("sfx_cues").and_then(|v| v.as_array()) {
                for sc in arr {
                    let name = sc.get("name").and_then(|v| v.as_str()).unwrap_or("pop").trim_end_matches(".wav");
                    let off_s = sc.get("offset_sec").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let vol = sc.get("volume").and_then(|v| v.as_f64()).unwrap_or(0.6).clamp(0.1, 1.0);
                    let gain_db = 20.0 * vol.log10() - 10.0;
                    raw_cues.push(SfxCue {
                        file: format!("assets/sfx/{name}.wav"),
                        frame: start + to_frame(off_s * 1000.0),
                        gain_db: (gain_db * 10.0).round() / 10.0,
                        pitch: 1.0,
                        scene: obj.get("id").and_then(|v| v.as_str()).map(|s| s.to_string()),
                        trigger: sc.get("trigger").and_then(|v| v.as_str()).map(|s| s.to_string()),
                    });
                }
            }
            obj.remove("narration");
            obj.remove("speech");
            obj.remove("beat");
        }
        scenes.push(s);
    }

    let captions: Vec<Caption> = wj
        .words
        .iter()
        .map(|w| {
            let f0 = to_frame(w.start_ms);
            let f1 = to_frame(w.end_ms).max(f0 + 1);
            Caption { word: w.word.clone(), start_frame: f0, end_frame: f1 }
        })
        .collect();

    let sfx_cues = resolve_sfx_cues(raw_cues, 2, 42);
    let manifest = Manifest {
        fps,
        width,
        height,
        aspect: aspect.to_string(),
        format: fmt.to_string(),
        duration_frames: total_frames,
        topic: sb.get("topic").and_then(|v| v.as_str()).map(|s| s.to_string()),
        scenes,
        captions,
        sfx_cues,
        chapters: None,
    };

    if let Some(parent) = out_path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::write(out_path, serde_json::to_string_pretty(&manifest)?)?;
    Ok(manifest)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_sfx_collision_cap() {
        let cues = vec![
            SfxCue { file: "a.wav".into(), frame: 10, gain_db: -12.0, pitch: 1.0, scene: None, trigger: None },
            SfxCue { file: "b.wav".into(), frame: 11, gain_db: -12.0, pitch: 1.0, scene: None, trigger: None },
            SfxCue { file: "c.wav".into(), frame: 12, gain_db: -12.0, pitch: 1.0, scene: None, trigger: None },
            SfxCue { file: "d.wav".into(), frame: 30, gain_db: -12.0, pitch: 1.0, scene: None, trigger: None },
        ];
        let out = resolve_sfx_cues(cues, 2, 42);
        assert_eq!(out.len(), 3);
        assert!(out[0].pitch >= 0.95 && out[0].pitch <= 1.05);
    }

    #[test]
    fn test_manifest_json_roundtrip() {
        let m = Manifest {
            fps: 30,
            width: 1920,
            height: 1080,
            aspect: "landscape".into(),
            format: "long".into(),
            duration_frames: 900,
            topic: Some("Test".into()),
            scenes: vec![],
            captions: vec![Caption { word: "hi".into(), start_frame: 0, end_frame: 10 }],
            sfx_cues: vec![],
            chapters: None,
        };
        let json = serde_json::to_string(&m).unwrap();
        let parsed: Manifest = serde_json::from_str(&json).unwrap();
        assert_eq!(parsed.width, 1920);
        assert_eq!(parsed.fps, 30);
        assert_eq!(parsed.captions[0].word, "hi");
    }
}
