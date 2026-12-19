#!/usr/bin/env bash
# Start the Docling PDF-to-HTML web UI.
#
# The first run makes webui/.venv with this repository's docling source
# (editable) and a CPU-only torch, which keeps the venv near 1.6 GB instead of
# the ~5 GB that the CUDA wheels from PyPI take. Set DOCLING_WEBUI_TORCH=auto
# to let uv pick a GPU build instead.
#
# Usage: webui/run.sh [--host 127.0.0.1] [--port 8766] [other uvicorn options]
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"
venv="$here/.venv"

if [[ ! -x "$venv/bin/python" ]]; then
  echo "Creating $venv ..."
  uv venv --python "${DOCLING_WEBUI_PYTHON:-3.13}" "$venv"
  uv pip install --python "$venv" --torch-backend "${DOCLING_WEBUI_TORCH:-cpu}" \
    -e "$repo[standard,feat-ocr-rapidocr-onnx]" \
    fastapi uvicorn python-multipart
fi

host="127.0.0.1"
port="8766"
args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) host="$2"; shift 2 ;;
    --port) port="$2"; shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done

# The app serves only the host names it knows (see README, Security). A
# specific name or address given with --host is one of them.
case "$host" in
  127.0.0.1 | localhost | ::1 | 0.0.0.0 | ::) ;;
  *) export DOCLING_WEBUI_ALLOWED_HOSTS="${DOCLING_WEBUI_ALLOWED_HOSTS:+$DOCLING_WEBUI_ALLOWED_HOSTS,}$host" ;;
esac

cd "$here"
# ${args[@]+...}: bash before 4.4 (macOS) treats an empty array as unset.
exec "$venv/bin/python" -m uvicorn app:app --host "$host" --port "$port" \
  --log-level info ${args[@]+"${args[@]}"}
