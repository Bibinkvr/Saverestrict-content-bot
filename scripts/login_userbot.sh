#!/usr/bin/env bash
set -e

# Locate project root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

echo "=========================================="
echo "  📱 Telegram UserBot Login Setup"
echo "=========================================="

# Check config file
if [ ! -f "config.yaml" ]; then
    echo "⚠️ config.yaml not found! Please copy config.example.yaml to config.yaml and set api_id / api_hash first."
    exit 1
fi

# 1. Check for local virtual environment (venv)
if [ -f "venv/bin/python" ]; then
    echo "✅ Local virtual environment (venv) found, launching..."
    venv/bin/python scripts/login_userbot.py "$@"
    exit 0
fi

# 2. Check for Docker
if command -v docker >/dev/null 2>&1 && [ -f "docker-compose.yaml" ]; then
    echo "🐳 Docker found, running interactive login in container..."
    docker compose run --rm bot python scripts/login_userbot.py "$@"
    exit 0
fi

# 3. Fallback: detect system python3 and create lightweight venv
if command -v python3 >/dev/null 2>&1; then
    echo "📦 No existing environment found, creating lightweight venv..."
    python3 -m venv venv || {
        echo "❌ Failed to create venv. Please install: sudo apt update && sudo apt install -y python3-venv python3-pip"
        exit 1
    }
    echo "⬇️ Installing login dependencies (telethon, pyyaml, cryptg)..."
    venv/bin/pip install --upgrade pip -q
    venv/bin/pip install telethon pyyaml cryptg -q
    echo "🚀 Starting interactive login..."
    venv/bin/python scripts/login_userbot.py "$@"
    exit 0
fi

# 4. No Python3 or Docker found
echo "❌ Neither Python3 nor Docker was found!"
echo "Please install one of the following first:"
echo "  - Install Python: sudo apt update && sudo apt install -y python3 python3-venv python3-pip"
echo "  - Or install Docker: curl -fsSL https://get.docker.com | bash"
exit 1
