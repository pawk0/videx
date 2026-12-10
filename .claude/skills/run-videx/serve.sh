#!/usr/bin/env bash
# Start videx-server in the foreground with throwaway keys and its own database.
#   .claude/skills/run-videx/serve.sh WORKDIR [PORT]
# WORKDIR gets key (the API key), preview-keys.json, videx.sqlite3 and server.log.
# Run it in the background; it is ready when GET /api/v1/files answers 200.
set -euo pipefail
work=${1:?usage: serve.sh WORKDIR [PORT]}
port=${2:-8765}
mkdir -p "$work"
cd "$(dirname "$0")/../../.."  # The repository root, where the uv workspace is.
if [ ! -s "$work/key" ]; then
  uv run --offline python -c "import secrets; print(secrets.token_urlsafe(32))" > "$work/key"
fi
if [ ! -s "$work/preview-keys.json" ]; then
  uv run --offline python -c "import base64, json, secrets; print(json.dumps({'k1': base64.b64encode(secrets.token_bytes(32)).decode()}))" > "$work/preview-keys.json"
fi
VIDEX_API_KEY=$(cat "$work/key") \
VIDEX_PREVIEW_ACTIVE_KID=k1 \
VIDEX_PREVIEW_KEYS_FILE="$work/preview-keys.json" \
VIDEX_DATABASE="$work/videx.sqlite3" \
VIDEX_PORT="$port" \
  exec uv run --offline videx-server > "$work/server.log" 2>&1
