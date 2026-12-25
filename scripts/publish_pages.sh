#!/usr/bin/env bash
set -euo pipefail

refuse() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: publish_pages.sh [--first-deploy] [--empty]

Options:
  --first-deploy  Initial placeholder deploy before Cloudflare Access is configured.
                  Forces an empty snapshot (no tasks/projects) and verifies data.js is empty.
  --empty         Export an empty placeholder snapshot.
  -h, --help      Show this help message.
EOF
}

FIRST_DEPLOY=0
EMPTY_SNAPSHOT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --first-deploy)
      FIRST_DEPLOY=1
      EMPTY_SNAPSHOT=1
      shift
      ;;
    --empty)
      EMPTY_SNAPSHOT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

get_file_mode() {
  local target="$1"
  if stat -c '%a' "$target" >/dev/null 2>&1; then
    stat -c '%a' "$target"
  else
    stat -f '%Lp' "$target"
  fi
}

DEVFLOW_DIR="${DEVFLOW_DIR:-$HOME/dev/devflow}"
ENV_FILE="${DEVFLOW_PAGES_ENV:-$HOME/dev/devflow/bots/pages.env}"

if [[ -n "${DEVFLOW_PAGES_ENV:-}" && ! -e "$ENV_FILE" ]]; then
  refuse "Specified DEVFLOW_PAGES_ENV does not exist: $ENV_FILE"
fi

if [[ -e "$ENV_FILE" || -L "$ENV_FILE" ]]; then
  [[ -f "$ENV_FILE" && ! -L "$ENV_FILE" ]] || refuse "Env file must be a regular file: $ENV_FILE"
  mode="$(get_file_mode "$ENV_FILE")"
  [[ "$mode" == "600" ]] || refuse "Refusing to load $ENV_FILE: permissions must be 600 (got $mode)"
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

PAGES_PROJECT="${PAGES_PROJECT:-}"
PAGES_HOST="${PAGES_HOST:-}"
CLOUDFLARE_API_TOKEN="${CLOUDFLARE_API_TOKEN:-}"
CLOUDFLARE_ACCOUNT_ID="${CLOUDFLARE_ACCOUNT_ID:-}"

[[ -n "$PAGES_PROJECT" ]] || refuse "Missing required environment variable: PAGES_PROJECT"
[[ -n "$PAGES_HOST" ]] || refuse "Missing required environment variable: PAGES_HOST"
[[ -n "$CLOUDFLARE_API_TOKEN" ]] || refuse "Missing required environment variable: CLOUDFLARE_API_TOKEN"
[[ -n "$CLOUDFLARE_ACCOUNT_ID" ]] || refuse "Missing required environment variable: CLOUDFLARE_ACCOUNT_ID"

export CLOUDFLARE_API_TOKEN CLOUDFLARE_ACCOUNT_ID

[[ "$PAGES_PROJECT" =~ ^[a-z0-9][a-z0-9-]*$ ]] || refuse "Invalid PAGES_PROJECT format"
[[ "$PAGES_HOST" =~ ^[a-z0-9][a-z0-9-]*\.pages\.dev$ ]] || refuse "Invalid PAGES_HOST format"

if [[ -n "${DEVFLOW_PYTHON:-}" ]]; then
  PYTHON_BIN="$DEVFLOW_PYTHON"
elif [[ -x "$DEVFLOW_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$DEVFLOW_DIR/.venv/bin/python"
else
  PYTHON_BIN="python3"
fi

CONFIG_PATH="${DEVFLOW_CONFIG:-$DEVFLOW_DIR/config.yaml}"
DIST_DIR="${DEVFLOW_PAGES_DIST:-$DEVFLOW_DIR/pages-dist}"
STATE_FILE="${DEVFLOW_PAGES_STATE:-$DEVFLOW_DIR/.pages-last-deployed}"

"$PYTHON_BIN" - "$DIST_DIR" "$STATE_FILE" <<'PY' || refuse "Invalid DEVFLOW_PAGES_STATE path"
from pathlib import Path
import sys

dist_raw = Path(sys.argv[1]).expanduser()
state_raw = Path(sys.argv[2]).expanduser()
if state_raw.is_symlink():
    raise SystemExit(f"state file must not be a symlink: {state_raw}")
if state_raw.exists() and not state_raw.is_file():
    raise SystemExit(f"state file must be a regular file: {state_raw}")
dist_resolved = dist_raw.parent.resolve() / dist_raw.name
state_resolved = state_raw.parent.resolve() / state_raw.name
if state_resolved == dist_resolved or dist_resolved in state_resolved.parents:
    raise SystemExit(f"state file must reside outside DIST_DIR: {state_raw}")
PY

if [[ -d "$DEVFLOW_DIR/devflow" ]]; then
  export PYTHONPATH="${DEVFLOW_DIR}${PYTHONPATH:+:$PYTHONPATH}"
fi

export_cmd=("$PYTHON_BIN" -m devflow.main --config "$CONFIG_PATH" export-static --out "$DIST_DIR")
if [[ -n "${DEVFLOW_EXPORT_LIMIT:-}" ]]; then
  export_cmd+=(--limit "$DEVFLOW_EXPORT_LIMIT")
fi
if [[ "$EMPTY_SNAPSHOT" -eq 1 ]]; then
  export_cmd+=(--empty)
fi

rc=0
"${export_cmd[@]}" || rc=$?
if [[ "$rc" -ne 0 && "$rc" -ne 3 ]]; then
  refuse "export-static failed with exit code ${rc}"
fi

BUNDLE_VERSION="$("$PYTHON_BIN" - "$DIST_DIR" <<'PY'
import json
from pathlib import Path
import sys

dist = Path(sys.argv[1])
data_js = dist / "data.js"
if not data_js.is_file() or data_js.is_symlink():
    raise SystemExit("missing data.js in dist")
raw = data_js.read_text(encoding="utf-8").strip()
if not raw.startswith("window.DEVFLOW_SNAPSHOT"):
    raise SystemExit("invalid data.js prefix")
payload = raw.split("=", 1)[1].strip()
if payload.endswith(";"):
    payload = payload[:-1].strip()
data = json.loads(payload)
version = data.get("bundle_version") or data.get("snapshot_version")
if not isinstance(version, str) or not version:
    raise SystemExit("missing bundle_version in data.js")
print(version)
PY
)" || refuse "Failed to read bundle_version from $DIST_DIR/data.js"

DEPLOY_KEY="${PAGES_PROJECT}:${BUNDLE_VERSION}"

if [[ "$rc" -eq 3 ]]; then
  LAST_DEPLOYED=""
  if [[ -f "$STATE_FILE" && ! -L "$STATE_FILE" ]]; then
    LAST_DEPLOYED="$(tr -d '\r\n' < "$STATE_FILE" 2>/dev/null || true)"
  fi
  if [[ -n "$LAST_DEPLOYED" && "$LAST_DEPLOYED" == "$DEPLOY_KEY" ]]; then
    echo "快照无变化"
    exit 0
  fi
  echo "快照无变化，但尚未成功部署版本 ${DEPLOY_KEY}，继续校验并重试部署..."
fi

"$PYTHON_BIN" - "$DIST_DIR" "$FIRST_DEPLOY" <<'PY' || refuse "Dist directory verification failed"
import json
from pathlib import Path
import sys

dist = Path(sys.argv[1])
first_deploy = sys.argv[2] == "1"
expected = ["_headers", "data.js", "favicon.svg", "index.html", "readonly.css", "readonly.js"]

if not dist.is_dir() or dist.is_symlink():
    raise SystemExit("dist is not a regular directory")

entries = list(dist.iterdir())
for entry in entries:
    if entry.is_symlink() or not entry.is_file():
        raise SystemExit(f"unexpected non-regular entry in dist: {entry.name}")

actual = sorted(entry.name for entry in entries)
if actual != expected:
    raise SystemExit(f"dist file mismatch: actual={actual} expected={expected}")

headers_text = (dist / "_headers").read_text(encoding="utf-8")
for required in (
    "X-Robots-Tag: noindex, nofollow",
    "Cache-Control: private, no-store",
    "X-Frame-Options: DENY",
    "Referrer-Policy: no-referrer",
    "script-src 'self'",
    "connect-src 'none'",
    "frame-ancestors 'none'",
):
    if required not in headers_text:
        raise SystemExit(f"missing required header directive: {required}")

if first_deploy:
    raw = (dist / "data.js").read_text(encoding="utf-8").strip()
    if not raw.startswith("window.DEVFLOW_SNAPSHOT"):
        raise SystemExit("invalid data.js prefix")
    payload = raw.split("=", 1)[1].strip()
    if payload.endswith(";"):
        payload = payload[:-1].strip()
    data = json.loads(payload)
    if (
        data.get("tasks")
        or data.get("projects")
        or data.get("counts")
        or data.get("model_health")
        or int(data.get("total_tasks", 0)) != 0
        or int(data.get("exported_tasks", 0)) != 0
        or bool(data.get("truncated", False))
    ):
        raise SystemExit("first-deploy requires an empty placeholder snapshot")
PY

if [[ "$FIRST_DEPLOY" -eq 0 ]]; then
  [[ "$PAGES_PROJECT" =~ ^[a-z0-9][a-z0-9-]*$ ]] || refuse "Invalid PAGES_PROJECT"
  [[ "$PAGES_HOST" =~ ^[a-z0-9][a-z0-9-]*\.pages\.dev$ ]] || refuse "Invalid PAGES_HOST"
  result=$(curl -q --silent --show-error --max-time 20 --output /dev/null --write-out '%{http_code} %{redirect_url}' "https://${PAGES_HOST}/") || refuse "Cloudflare Access check request failed"
  [[ "$result" =~ ^30[23]\ https://([a-zA-Z0-9-]+\.)+cloudflareaccess\.com(/|$) ]] || refuse "Cloudflare Access protection check failed: ${result}"
else
  echo "First deploy mode: skipped Access check for verified empty placeholder snapshot."
fi

npx --yes wrangler@3 pages deploy "$DIST_DIR" --project-name "$PAGES_PROJECT" --branch main --commit-dirty=true

state_dir="$(dirname "$STATE_FILE")"
mkdir -p "$state_dir"
tmp_state="$(mktemp "${state_dir}/.pages-last-deployed.tmp.XXXXXX")"
printf '%s\n' "$DEPLOY_KEY" > "$tmp_state"
mv -f "$tmp_state" "$STATE_FILE"
