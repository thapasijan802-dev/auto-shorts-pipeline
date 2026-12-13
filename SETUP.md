# Deploying the pipeline ($0/month)

```
 Telegram /short <topic>  or  cron
          │
  ┌───────▼──────────── Pella (1 GB, always on) ─────────────┐
  │ telegram_bot.py → main.py --mode control --dispatch       │
  │   1 script + grounded fact-check (Gemini)                 │
  │   2 voiceover + word timestamps (Edge-TTS)                │
  │   4 final_manifest.json                                   │
  │   dispatch_ci.py: pre-release job-<id> (+4 files) → repository_dispatch
  └───────────────────────────────┬──────────────────────────┘
                                  │
  ┌───────────────────────────────▼─ GitHub Actions (private repo) ─┐
  │ render.yml: cache restore → download job → main.py --mode worker│
  │   3 Sculta .glb (cache-first) · 5 Remotion (swangle) · 6 master │
  │ → sendVideo to Telegram → delete job release                    │
  └─────────────────────────────────────────────────────────────────┘
```

## 1. GitHub (render worker)
1. Create a **private** repo and push this folder (`.env`, `build/` and `node_modules/` are git-ignored).
   Commit `renderer/package-lock.json`, `assets/glb/*.glb`, `assets/glb/.sculta-hashes.json`, `assets/bgm`, `assets/sfx`.
2. Repo **Settings → Secrets and variables → Actions → New secret**:
   - `TELEGRAM_BOT_TOKEN`: from @BotFather
   - `TELEGRAM_CHAT_ID`: your chat id (message the bot, then open `https://api.telegram.org/bot<token>/getUpdates`)
3. Create a **fine-grained personal access token** limited to that one repo with
   **Contents: Read and write** (enough for releases + `repository_dispatch`). Pella uses it.

## 2. Pella (control plane)
```bash
pip install -r orchestrator/requirements-control.txt
```
`.env` on Pella:
```
GEMINI_API_KEYS=key1,key2
GEMINI_MODEL=gemini-3.5-flash         # 2.5-flash is closed to new users; fallbacks are automatic
GITHUB_TOKEN=<fine-grained PAT>
GITHUB_REPO=<you>/<repo>
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```
Run the bot (keep it alive with Pella's process manager):
```bash
python orchestrator/telegram_bot.py
```
Or, without the bot, use cron (3 a day from a topics file):
```
0 9,14,19 * * *  cd /app && python orchestrator/main.py "$(head -n1 topics.txt)" --mode control --dispatch && sed -i 1d topics.txt
```

## 3. Re-render a job by hand
Actions → render-short → **Run workflow** → `tag` = `job-…` (failed jobs keep their release for this).

## Review policy
Every script goes through a Google-Search-grounded fact-check. If a claim can't be verified after one
rewrite, or the checker is unavailable (quota), the Telegram caption says **NEEDS REVIEW** and lists what
failed. Videos are delivered to you, never auto-posted.
