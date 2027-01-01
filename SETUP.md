# Running the pipeline ($0/month, 100% on GitHub Actions)

```
 cron 02:17 / 10:17 / 18:17 UTC  (or Actions → schedule → Run workflow)
          │
  ┌───────▼──────────── schedule.yml (≤10 min) ─────────────────────┐
  │ restore topic queue ← pipeline-state branch                     │
  │ refill queue if < 3 (Gemini suggestions, de-duplicated)         │
  │ next unique topic → Stage 1 script + fact-check (Wikipedia)     │
  │                   → Stage 2 Edge-TTS → Stage 4 manifest         │
  │ save queue → pipeline-state ([skip ci]) · dispatch render-short │
  │ on failure: Telegram alert                                      │
  └───────────────────────────────┬─────────────────────────────────┘
                                  │ repository_dispatch (job-<id> pre-release)
  ┌───────────────────────────────▼─ render.yml (≤15 min) ──────────┐
  │ Sculta .glb · Remotion (CPU WebGL) · FFmpeg master (-14 LUFS)   │
  │ → MP4 + fact-check caption to Telegram · delete job release     │
  │ on failure: Telegram alert (job kept for a manual re-run)       │
  └─────────────────────────────────────────────────────────────────┘
```

Nothing runs on your laptop. It can be off.

## Repository secrets
`thapasijan802-dev/auto-shorts-pipeline` → Settings → Secrets and variables → Actions:

| Secret | Value |
|---|---|
| `GEMINI_API_KEYS` | `key1,key2` (rotated automatically on quota errors) |
| `GEMINI_MODEL` | `gemini-3.5-flash` (`gemini-2.5-flash` is closed to new users; fallbacks are automatic) |
| `TELEGRAM_BOT_TOKEN` | from @BotFather |
| `TELEGRAM_CHAT_ID` | your chat with @animationpipebot |
| `DISPATCH_TOKEN` | **optional.** Fine-grained PAT, *only this repo*, **Contents: Read and write**. Not needed today: the built-in `GITHUB_TOKEN` is allowed to trigger `repository_dispatch`. Add it only if renders ever stop starting after a scheduled run. |

## Schedule and budget
- `schedule.yml` cron `17 2,10,18 * * *` UTC = **08:02, 16:02 and 00:02 Nepal time**. Edit the cron line to move it (GitHub may delay scheduled runs by a few minutes at busy times).
- Measured cost per video: control run ~3-5 billed min + render ~5-7 billed min, about **10-12 min a video**.
  3 videos a day is about 900-1,100 of the 2,000 free minutes a month.
- `timeout-minutes`: schedule 10 (plus an internal 7-min stage timeout), render 15, so a stalled API call can't burn minutes.

## Everyday use
- **Make a video now:** Actions → **schedule** → *Run workflow*. Leave `topic` empty for the next queued topic, or type one.
- **See the queue / history:** the `pipeline-state` branch → `state/topics.json`.
  Statuses: `queued`, `running`, `dispatched`, `failed`, `skipped`. Topics with a Gemini quota error stay queued.
- **Re-render a failed job:** Actions → **render-short** → *Run workflow* → `tag` = `job-…`.

## How repeats are prevented
Every topic ever queued or made stays in `state/topics.json`. A new topic (yours or Gemini's) is rejected when
it has the same subject, names a subject already covered, shares most of its key words, or is worded almost
identically. Gemini's suggestions also receive the full history as an exclusion list.

## Fact-check policy
Each script's claims are checked: against the relevant Wikipedia articles (Google Search grounding
is opt-in with `GOOGLE_SEARCH_CHECK=1`; free keys aren't allowed to use it). Unsupported claims get one rewrite. Anything still unverified, or a check
that couldn't run, makes the Telegram caption say **NEEDS REVIEW**. Videos are delivered to you, never auto-posted.

## Background music
If a story is about one song, the mix uses the store's 30-second preview of it (iTunes, then Deezer), looped with
a crossfade: 24 LU under speech, 19 in pauses, 12 in the outro. Karaoke, covers, live takes and remixes are
rejected; with no exact match the generic bed is used. The Telegram caption says which one you got.
- **Turn it off:** Settings -> Secrets and variables -> Actions -> **Variables** -> `USE_SUBJECT_SONG` = `false`
  (locally: the same environment variable). Re-rendering a job after that gives a generic-music version.
- **Rights:** previews are copyrighted and these APIs don't license them for use in videos. A posted video may be
  claimed, muted or taken down. For posting, adding the song from the platform's own music library is safer.

## Dual-Format QA & Direct YouTube Publishing Secrets

Add these GitHub Actions secrets in Settings → Secrets and variables → Actions:

| Secret | Value |
|---|---|
| `YOUTUBE_CLIENT_ID` | OAuth 2.0 Desktop client ID from Google Cloud Console |
| `YOUTUBE_CLIENT_SECRET` | OAuth 2.0 client secret |
| `YOUTUBE_REFRESH_TOKEN` | Refresh token generated once locally with YouTube Data API v3 upload scope |
| `GEMINI_API_KEY` | Gemini API key for multimodal QA review (falls back to `GEMINI_API_KEYS`) |
| `DISCORD_WEBHOOK_URL` | **optional.** Webhook URL for QA escalation notifications |

### Local Dry-Run Testing
```bash
# QA Agent (deterministic ffprobe/ffmpeg checks only, skips Gemini API)
python orchestrator/5_qa_agent.py --video build/final_long.mp4 --format long --dry-run

# YouTube Publisher (prints sanitized payload without uploading)
python orchestrator/7_youtube_publish.py --video build/final_long.mp4 --metadata build/metadata.json --format long --dry-run
```

## Optional: a VPS instead of the schedule workflow
`python orchestrator/main.py --mode control --serve` runs the same queue as a persistent process with an
in-process scheduler (`SCHEDULE_TIMES`, `SCHEDULE_TZ`) and Telegram commands (/status /queue /add /short /now
/skip /history /pause /resume). It needs `GITHUB_TOKEN` (fine-grained PAT, Contents: Read and write) and
`GITHUB_REPO` as environment variables plus the secrets above. Disable `schedule.yml` if you use it, so the two
don't both run. Install with `pip install -r orchestrator/requirements-control.txt`.

## Auto-post (dashboard)
Each channel has an **Auto-post** tab. Pick, separately for Shorts and long videos:
- **Days per week** (1–7; the days are spread out automatically, or click the day buttons yourself)
- **Posts per day** (1–6) and the exact times, in the channel's timezone (default Asia/Kathmandu)

The dashboard checks every 30 s. At *post time minus "start rendering before"* it takes the next queued topic,
renders it (`orchestrator/autopost.py` → `main.py --format short|long`) and uploads it with that channel's
YouTube credentials. If the render finished early the upload is private with `publishAt`, so YouTube makes it
public at the exact slot time; if it finished late it is posted at once. Scripts flagged NEEDS REVIEW are uploaded
private (switch off "hold flagged" to change that). A slot is skipped (shown in History) when the queue is empty,
the channel has no refresh token, or the server was down for more than 30 min past the slot.
`AUTOPOST_DRY_RUN=1` renders without uploading.

## LumReels engine
LumReels is driven through its real CLI: `node cli.mjs make --template <id> --content <file> --ratio 9:16 --json`
in `LUMREELS_DIR` (there is no `bin/lumreels.js`). If LumReels is missing or fails, the job falls back to the
built-in Remotion renderer instead of failing (`ENGINE_STRICT=1` disables the fallback).
