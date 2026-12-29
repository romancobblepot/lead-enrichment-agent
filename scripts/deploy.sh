#!/bin/sh
# Deploy to Railway. Safe to run again. Secrets go over stdin, never argv or logs.
set -eu
cd "$(dirname "$0")/.."

SERVICE="lead-agent"

# Same trimming and unquoting as app/config.py.
envval() {
  sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | head -n 1 |
    sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e "s/^[\"']*//" -e "s/[\"']*$//"
}

required() {
  value="$(envval "$1")"
  [ -n "$value" ] || { echo "$1 is missing from .env" >&2; exit 1; }
  printf '%s' "$value"
}

WORKSPACE="$(required RAILWAY_WORKSPACE_ID)"
PROJECT="$(required RAILWAY_PROJECT)"   # an existing project; the service sits beside any others in it
CREDIT_CAP="$(required DEPLOY_CREDIT_CAP)"   # most the live app may spend in one Apollo cycle

linked_project() { python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("name",""))'; }

# Link only when this folder is linked to nothing; any other failure stops the script.
if ! status="$(railway status --json 2>&1)"; then
  case "$status" in
    *"No linked project"*) railway link --workspace "$WORKSPACE" --project "$PROJECT" --environment production </dev/null
                           status="$(railway status --json)" ;;
    *) echo "$status" >&2; exit 1 ;;
  esac
fi
name="$(printf '%s' "$status" | linked_project)"
if [ "$name" != "$PROJECT" ]; then
  echo "This folder is linked to '$name', not '$PROJECT'. Stopping." >&2
  exit 1
fi
railway service link "$SERVICE" >/dev/null 2>&1 || { railway add --service "$SERVICE"; railway service link "$SERVICE"; }
railway volume list 2>/dev/null | grep -q "/data" || railway volume add --mount-path /data

for key in APOLLO_API_KEY GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET GOOGLE_REFRESH_TOKEN \
           APP_PASSWORD SESSION_SECRET OPERATOR_EMAIL; do
  value="$(envval "$key")"
  [ -n "$value" ] || { echo "$key is missing from .env" >&2; exit 1; }
  printf '%s' "$value" | railway variable set "$key" --stdin --skip-deploys --service "$SERVICE" >/dev/null
  echo "set $key"
done
for key in SENDER_NAME SENDER_EMAIL; do  # optional: they sign the lead email
  value="$(envval "$key")"
  [ -z "$value" ] || printf '%s' "$value" | railway variable set "$key" --stdin --skip-deploys --service "$SERVICE" >/dev/null
done
printf '%s' /data | railway variable set DATA_DIR --stdin --skip-deploys --service "$SERVICE" >/dev/null
printf '%s' "$CREDIT_CAP" | railway variable set INSTALL_CREDIT_CAP --stdin --skip-deploys --service "$SERVICE" >/dev/null

# Upload an explicit list of files only. Without a git repo, `railway up` ignores .gitignore and would send .env and data/.
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
cp Dockerfile .dockerignore requirements.txt "$stage/"
cp -R app "$stage/app"
find "$stage" -name __pycache__ -prune -exec rm -rf {} +
echo "uploading $(find "$stage" -type f | wc -l | tr -d ' ') files"
railway up "$stage" --path-as-root --service "$SERVICE" --ci
railway domain --service "$SERVICE"
echo "Check <the URL above>/health, then sign in with APP_PASSWORD from .env."
