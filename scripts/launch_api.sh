#!/usr/bin/env bash
# Production API launcher with verified recovery channel routing.
# Treatment+beats on the fast geminis channel (muse times out on the
# single large treatment response); act/scene chunks on muse; judge and
# continuity stay on the independent deepseek-free defaults in config.
set -euo pipefail
cd /home/ubuntu/MovieAIProducer
export SCREENWRITER_MODEL_TREATMENT=geminis
export SCREENWRITER_MODEL_BEAT_SHEET=geminis
export SCREENWRITER_MODEL_ACT=geminis
export SCREENWRITER_MODEL_SCENE=geminis
export SCREENWRITER_MODEL_DIALOGUE=geminis
export LLM_TIMEOUT_SECONDS=600
exec .venv/bin/uvicorn backend.app.main:app \
  --host 127.0.0.1 --port 8090 \
  --proxy-headers --forwarded-allow-ips=127.0.0.1
