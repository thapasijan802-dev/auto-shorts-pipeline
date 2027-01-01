#!/usr/bin/env bash
set -euo pipefail

echo "=== [1/7] System dependencies (Ubuntu 24.04) ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get upgrade -y -qq
apt-get install -y -qq curl git build-essential ffmpeg python3 python3-venv python3-pip \
  libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 libxkbcommon0 \
  libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 libasound2t64

if ! command -v node >/dev/null 2>&1 || [ "$(node -v | cut -d. -f1 | tr -d v)" -lt 22 ]; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -qq nodejs
fi

if ! command -v cargo >/dev/null 2>&1; then
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
fi
# shellcheck source=/dev/null
source "$HOME/.cargo/env"

echo "=== [2/7] 4 GB Swapfile safety cushion ==="
if [ ! -f /swapfile ]; then
  fallocate -l 4G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "=== [3/7] Clone / sync auto-shorts-pipeline ==="
REPO_DIR="/opt/auto-shorts-pipeline"
if [ ! -d "$REPO_DIR/.git" ]; then
  git clone https://github.com/thapasijan802-dev/auto-shorts-pipeline.git "$REPO_DIR"
else
  git -C "$REPO_DIR" pull --ff-only || true
fi

echo "=== [4/7] Install Sculta, LumReels, and Explainer Video ==="
if ! command -v sculta >/dev/null 2>&1; then
  curl -fsSL https://raw.githubusercontent.com/wrong-nebula/sculta/main/scripts/install.sh | sh
fi

if [ ! -d /opt/lumreels/.git ]; then
  git clone https://github.com/lumtekvn/lumreels.git /opt/lumreels
fi
(cd /opt/lumreels && npm install --no-audit --no-fund)

if [ ! -d /opt/explainer-video/.git ]; then
  git clone https://github.com/doorlessai/explainer-video.git /opt/explainer-video
fi
(cd /opt/explainer-video && npm install --no-audit --no-fund && node core/render/readcheck.mjs --aspect both || true)

APP_DIR="$REPO_DIR"
if [ -d "$REPO_DIR/1animation" ]; then
  APP_DIR="$REPO_DIR/1animation"
fi

echo "=== [5/7] Python venv & dependencies ==="
python3 -m venv "$REPO_DIR/.venv"
# shellcheck source=/dev/null
source "$REPO_DIR/.venv/bin/activate"
pip install --upgrade pip
pip install -r "$APP_DIR/orchestrator/requirements-control.txt" \
  openai google-api-python-client google-auth google-auth-oauthlib requests

echo "=== [6/7] Remotion renderer dependencies ==="
(cd "$APP_DIR/renderer" && (npm ci --no-audit --no-fund || npm install --no-audit --no-fund) && npx remotion browser ensure)

echo "=== [7/7] Build orchestrator-rs & initialize .env ==="
if [ -d "$APP_DIR/orchestrator-rs" ]; then
  (cd "$APP_DIR/orchestrator-rs" && cargo check && cargo test && cargo build --release)
fi

if [ ! -f "$REPO_DIR/.env" ] && [ -f "$APP_DIR/.env.example" ]; then
  cp "$APP_DIR/.env.example" "$REPO_DIR/.env"
  echo "Copied .env.example to $REPO_DIR/.env — remember to fill in your API keys & OAuth tokens."
fi

echo "=== Deployment complete! ==="
