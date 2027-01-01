#!/usr/bin/env python3
"""
Stage 7 - Direct YouTube Publisher (YouTube Data API v3).

Uses google-api-python-client with OAuth 2.0 refresh token credentials from env vars:
  YOUTUBE_CLIENT_ID
  YOUTUBE_CLIENT_SECRET
  YOUTUBE_REFRESH_TOKEN

How to generate and store the initial YOUTUBE_REFRESH_TOKEN:
  1. In Google Cloud Console, enable "YouTube Data API v3" and create an OAuth 2.0 Client ID (Desktop app).
  2. Run a one-time local OAuth flow with scope https://www.googleapis.com/auth/youtube.upload
     (and https://www.googleapis.com/auth/youtube if adding to playlists).
     Example with google-auth-oauthlib:
       flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", SCOPES)
       creds = flow.run_local_server(port=0)
       print(creds.refresh_token)
  3. Store YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, and YOUTUBE_REFRESH_TOKEN as GitHub Actions Secrets
     (never commit them to git).
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

TOKEN_URI = "https://oauth2.googleapis.com/token"
_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_text(text: str, max_len: int | None = None) -> str:
    """Strip '<', '>', and control characters for YouTube API safety."""
    cleaned = _CTRL_CHARS.sub("", text or "").replace("<", "").replace(">", "").strip()
    return cleaned[:max_len] if max_len is not None else cleaned


def build_youtube_client():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Missing YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, or YOUTUBE_REFRESH_TOKEN")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=TOKEN_URI,
        client_id=client_id,
        client_secret=client_secret,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def publish_video(
    video_path: Path,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    thumbnail_path: Path | None = None,
    privacy_status: str = "private",
    publish_at: str | None = None,
    playlist_id: str | None = None,
    category_id: str = "24",
    dry_run: bool = False,
) -> dict:
    clean_title = sanitize_text(title, max_len=100)
    clean_desc = sanitize_text(description, max_len=5000)
    clean_tags = [sanitize_text(t, max_len=50) for t in (tags or []) if t.strip()][:25]

    status: dict = {"privacyStatus": privacy_status}
    if publish_at:
        status["privacyStatus"] = "private"
        status["publishAt"] = publish_at

    body = {
        "snippet": {
            "title": clean_title,
            "description": clean_desc,
            "tags": clean_tags,
            "categoryId": category_id,
        },
        "status": status,
    }

    if dry_run:
        return {
            "dry_run": True,
            "video_path": str(video_path),
            "thumbnail_path": str(thumbnail_path) if thumbnail_path else None,
            "playlist_id": playlist_id,
            "body": body,
        }

    from googleapiclient.http import MediaFileUpload

    if not video_path.exists():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    youtube = build_youtube_client()
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    video_id = resp["id"]
    result: dict = {"video_id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}", "status": status}

    if thumbnail_path and thumbnail_path.exists():
        mime = "image/png" if thumbnail_path.suffix.lower() == ".png" else "image/jpeg"
        thumb_media = MediaFileUpload(str(thumbnail_path), mimetype=mime, resumable=False)
        youtube.thumbnails().set(videoId=video_id, media_body=thumb_media).execute()
        result["thumbnail_uploaded"] = True

    if playlist_id:
        youtube.playlistItems().insert(
            part="snippet",
            body={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        ).execute()
        result["playlist_id"] = playlist_id

    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 7: publish video to YouTube via Data API v3")
    ap.add_argument("--video", required=True)
    ap.add_argument("--metadata", default=None, help="JSON file containing title/description/tags")
    ap.add_argument("--format", choices=["short", "long"], default="long")
    ap.add_argument("--title", default=None)
    ap.add_argument("--description", default=None)
    ap.add_argument("--tags", default=None, help="comma-separated tags")
    ap.add_argument("--thumbnail", default=None)
    ap.add_argument("--privacy", default=os.environ.get("YOUTUBE_PRIVACY_STATUS", "private"), choices=["public", "unlisted", "private"])
    ap.add_argument("--publish-at", default=None, help="RFC 3339 timestamp for scheduled publishing")
    ap.add_argument("--playlist-id", default=os.environ.get("YOUTUBE_PLAYLIST_ID") or None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    meta: dict = {}
    if a.metadata and Path(a.metadata).exists():
        raw = json.loads(Path(a.metadata).read_text("utf-8"))
        if a.format == "long" and isinstance(raw.get("long"), dict):
            meta = raw["long"]
        elif a.format == "short" and isinstance(raw.get("shorts"), list) and raw["shorts"]:
            meta = raw["shorts"][0].get("youtube", raw["shorts"][0])
        else:
            meta = raw

    title = a.title or meta.get("title") or "Untitled Video"
    description = a.description or meta.get("description") or ""
    tags = [t.strip() for t in a.tags.split(",")] if a.tags else meta.get("tags", [])

    res = publish_video(
        video_path=Path(a.video),
        title=title,
        description=description,
        tags=tags,
        thumbnail_path=Path(a.thumbnail) if a.thumbnail else None,
        privacy_status=a.privacy,
        publish_at=a.publish_at,
        playlist_id=a.playlist_id,
        dry_run=a.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
