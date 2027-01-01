use anyhow::{bail, Result};
use reqwest::Client;
use serde_json::json;
use std::path::Path;
use tokio::io::AsyncReadExt;

const CHUNK_SIZE: usize = 4 * 1024 * 1024; // 4 MiB fixed buffer for low RAM usage

/// Strip `<`, `>`, and ASCII control characters, and enforce optional max char length.
pub fn sanitize_text(input: &str, max_len: Option<usize>) -> String {
    let cleaned: String = input
        .chars()
        .filter(|&c| c != '<' && c != '>' && (c >= ' ' || c == '\n' || c == '\t'))
        .collect();
    let trimmed = cleaned.trim();
    match max_len {
        Some(n) => trimmed.chars().take(n).collect(),
        None => trimmed.to_string(),
    }
}

async fn refresh_access_token(client: &Client) -> Result<String> {
    let client_id = std::env::var("YOUTUBE_CLIENT_ID")?;
    let client_secret = std::env::var("YOUTUBE_CLIENT_SECRET")?;
    let refresh_token = std::env::var("YOUTUBE_REFRESH_TOKEN")?;

    let resp = client
        .post("https://oauth2.googleapis.com/token")
        .form(&[
            ("client_id", client_id.as_str()),
            ("client_secret", client_secret.as_str()),
            ("refresh_token", refresh_token.as_str()),
            ("grant_type", "refresh_token"),
        ])
        .send()
        .await?
        .error_for_status()?
        .json::<serde_json::Value>()
        .await?;

    resp.get("access_token")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .ok_or_else(|| anyhow::anyhow!("No access_token in OAuth response"))
}

#[allow(clippy::too_many_arguments)]
pub async fn publish_video(
    video_path: &Path,
    title: &str,
    description: &str,
    tags: &[String],
    thumbnail_path: Option<&Path>,
    privacy_status: &str,
    publish_at: Option<&str>,
    playlist_id: Option<&str>,
    dry_run: bool,
) -> Result<serde_json::Value> {
    let clean_title = sanitize_text(title, Some(100));
    let clean_desc = sanitize_text(description, Some(5000));
    let clean_tags: Vec<String> = tags
        .iter()
        .map(|t| sanitize_text(t, Some(50)))
        .filter(|t| !t.is_empty())
        .take(25)
        .collect();

    let mut status = json!({ "privacyStatus": if publish_at.is_some() { "private" } else { privacy_status } });
    if let Some(ts) = publish_at {
        status["publishAt"] = json!(ts);
    }
    let body = json!({
        "snippet": {
            "title": clean_title,
            "description": clean_desc,
            "tags": clean_tags,
            "categoryId": "24"
        },
        "status": status
    });

    if dry_run {
        return Ok(json!({
            "dry_run": true,
            "video_path": video_path,
            "thumbnail_path": thumbnail_path,
            "playlist_id": playlist_id,
            "body": body
        }));
    }

    if !video_path.exists() {
        bail!("Video file not found: {}", video_path.display());
    }

    let client = Client::new();
    let token = refresh_access_token(&client).await?;
    let total_len = std::fs::metadata(video_path)?.len();

    // 1. Initiate resumable upload session
    let init = client
        .post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status")
        .bearer_auth(&token)
        .header("X-Upload-Content-Length", total_len.to_string())
        .header("X-Upload-Content-Type", "video/mp4")
        .json(&body)
        .send()
        .await?
        .error_for_status()?;

    let upload_url = init
        .headers()
        .get("location")
        .and_then(|v| v.to_str().ok())
        .ok_or_else(|| anyhow::anyhow!("Missing Location header in resumable upload init"))?
        .to_string();

    // 2. Stream fixed 4 MiB chunks from disk (constant RAM footprint)
    let mut file = tokio::fs::File::open(video_path).await?;
    let mut buf = vec![0u8; CHUNK_SIZE];
    let mut offset: u64 = 0;
    let mut video_id = String::new();

    while offset < total_len {
        let n = file.read(&mut buf).await?;
        if n == 0 {
            break;
        }
        let end = offset + n as u64 - 1;
        let range = format!("bytes {offset}-{end}/{total_len}");
        let resp = client
            .put(&upload_url)
            .header("Content-Range", range)
            .header("Content-Type", "video/mp4")
            .body(buf[..n].to_vec())
            .send()
            .await?;

        if resp.status().is_success() {
            let v: serde_json::Value = resp.json().await?;
            video_id = v.get("id").and_then(|x| x.as_str()).unwrap_or("").to_string();
            break;
        } else if resp.status().as_u16() != 308 {
            bail!("Resumable upload chunk failed with HTTP {}", resp.status());
        }
        offset += n as u64;
    }

    let mut result = json!({
        "video_id": video_id,
        "url": format!("https://www.youtube.com/watch?v={video_id}"),
        "status": status
    });

    // 3. Optional thumbnail upload
    if let Some(tp) = thumbnail_path {
        if tp.exists() {
            let mime = if tp.extension().and_then(|e| e.to_str()) == Some("png") { "image/png" } else { "image/jpeg" };
            let bytes = tokio::fs::read(tp).await?;
            let url = format!("https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=media");
            client
                .post(&url)
                .bearer_auth(&token)
                .header("Content-Type", mime)
                .body(bytes)
                .send()
                .await?
                .error_for_status()?;
            result["thumbnail_uploaded"] = json!(true);
        }
    }

    // 4. Optional playlist insertion
    if let Some(pl) = playlist_id {
        if !pl.is_empty() {
            client
                .post("https://www.googleapis.com/youtube/v3/playlistItems?part=snippet")
                .bearer_auth(&token)
                .json(&json!({
                    "snippet": {
                        "playlistId": pl,
                        "resourceId": { "kind": "youtube#video", "videoId": video_id }
                    }
                }))
                .send()
                .await?
                .error_for_status()?;
            result["playlist_id"] = json!(pl);
        }
    }

    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_sanitize_metadata() {
        let raw = "  Hello <script>World\x07!  ";
        assert_eq!(sanitize_text(raw, Some(100)), "Hello scriptWorld!");
        let long = "a".repeat(150);
        assert_eq!(sanitize_text(&long, Some(100)).len(), 100);
    }
}
