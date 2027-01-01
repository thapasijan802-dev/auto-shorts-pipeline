mod manifest;
mod media;
mod youtube;

use anyhow::Result;
use clap::{Parser, Subcommand};
use std::path::PathBuf;

#[derive(Parser)]
#[command(name = "orchestrator-rs", about = "Lightweight Rust orchestrator for auto-shorts-pipeline")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Inspect or print next topic from queue file
    Queue {
        #[arg(long, default_value = "state/topics.json")]
        file: PathBuf,
    },
    /// Compile storyboard.json + words.json into manifest_{short|long}.json
    Compile {
        #[arg(long)]
        storyboard: PathBuf,
        #[arg(long)]
        words: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value = "short")]
        format: String,
    },
    /// Concatenate chunks (optional), normalize to -14 LUFS, and extract keyframes (optional)
    Master {
        #[arg(long)]
        video: PathBuf,
        #[arg(long)]
        audio: Option<PathBuf>,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, num_args = 0..)]
        chunks: Vec<String>,
        #[arg(long)]
        keyframes_dir: Option<PathBuf>,
        #[arg(long, default_value_t = 2.5)]
        keyframe_interval: f64,
    },
    /// Run deterministic Layer A QA checks via ffprobe/ffmpeg
    QaCheck {
        #[arg(long)]
        video: PathBuf,
        #[arg(long, default_value = "short")]
        format: String,
    },
    /// Publish video directly via YouTube Data API v3 (streaming resumable upload)
    Publish {
        #[arg(long)]
        video: PathBuf,
        #[arg(long)]
        title: String,
        #[arg(long, default_value = "")]
        description: String,
        #[arg(long, default_value = "")]
        tags: String,
        #[arg(long)]
        thumbnail: Option<PathBuf>,
        #[arg(long, env = "YOUTUBE_PRIVACY_STATUS", default_value = "private")]
        privacy: String,
        #[arg(long)]
        publish_at: Option<String>,
        #[arg(long, env = "YOUTUBE_PLAYLIST_ID")]
        playlist_id: Option<String>,
        #[arg(long)]
        dry_run: bool,
    },
    /// End-to-end compile -> qa-check convenience command
    Run {
        #[arg(long)]
        storyboard: PathBuf,
        #[arg(long)]
        words: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value = "short")]
        format: String,
        #[arg(long, default_value = "remotion")]
        engine: String,
        #[arg(long, default_value = "stage")]
        style: String,
    },
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    match cli.command {
        Commands::Queue { file } => {
            if file.exists() {
                println!("{}", std::fs::read_to_string(file)?);
            } else {
                println!("Queue file not found: {}", file.display());
            }
        }
        Commands::Compile { storyboard, words, out, format } => {
            let m = manifest::compile_manifest(&storyboard, &words, &out, &format)?;
            println!(
                "Compiled {}: {} scenes, {} frames ({}x{}@{}fps), {} sfx cues",
                out.display(), m.scenes.len(), m.duration_frames, m.width, m.height, m.fps, m.sfx_cues.len()
            );
        }
        Commands::Run { storyboard, words, out, format, engine, style } => {
            let m = manifest::compile_manifest(&storyboard, &words, &out, &format)?;
            println!(
                "Compiled {} (engine={engine}, style={style}): {} scenes, {} frames ({}x{}@{}fps), {} sfx cues",
                out.display(), m.scenes.len(), m.duration_frames, m.width, m.height, m.fps, m.sfx_cues.len()
            );
        }
        Commands::Master { video, audio, out, chunks, keyframes_dir, keyframe_interval } => {
            if !chunks.is_empty() {
                media::concat_chunks(&chunks, &video).await?;
            }
            if let Some(a) = audio {
                media::master_loudnorm(&video, &a, &out).await?;
            }
            if let Some(dir) = keyframes_dir {
                media::extract_keyframes(&out, &dir, keyframe_interval).await?;
            }
            println!("Master complete -> {}", out.display());
        }
        Commands::QaCheck { video, format } => {
            let rep = media::qa_layer_a(&video, &format).await?;
            println!("{}", serde_json::to_string_pretty(&rep)?);
            if !rep.ok {
                std::process::exit(1);
            }
        }
        Commands::Publish { video, title, description, tags, thumbnail, privacy, publish_at, playlist_id, dry_run } => {
            let tag_vec: Vec<String> = tags.split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect();
            let res = youtube::publish_video(
                &video, &title, &description, &tag_vec, thumbnail.as_deref(),
                &privacy, publish_at.as_deref(), playlist_id.as_deref(), dry_run,
            ).await?;
            println!("{}", serde_json::to_string_pretty(&res)?);
        }
    }
    Ok(())
}
