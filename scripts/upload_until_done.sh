#!/bin/bash
# Upload attachments to OpenTodo until the manifest is done.
#
# The server allows 120 uploads an hour per account, so this runs the uploader,
# waits for the window to move on, and repeats. Stop it with Ctrl-C: progress is
# in attachments/upload-progress.json and the next run continues from there.
set -u
cd "$(dirname "$0")/.." || exit 1

: "${OPENTODO_URL:?set OPENTODO_URL to your server, e.g. https://todo.example.com}"
: "${OPENTODO_TOKEN:?set OPENTODO_TOKEN to an API token with full access}"

remaining() {
  python3 - "$@" <<'EOF'
import json, os, sys
manifest = json.load(open("attachments/manifest.json"))
progress = json.load(open("attachments/upload-progress.json")) if os.path.exists("attachments/upload-progress.json") else {"done": {}}
files = [(t, f) for t in manifest["tasks"] for f in t["files"]]
left = len(files) - len(progress["done"])
print(left)
EOF
}

while :; do
  before=$(remaining)
  echo "== $(date '+%H:%M') $before file(s) left"
  pass=$(mktemp)
  python3 scripts/upload_to_opentodo.py 2>&1 | tee "$pass"
  if grep -q "Everything in the manifest is on the server." "$pass"; then
    rm -f "$pass"
    echo "== done: every file is on its task"
    break
  fi
  rm -f "$pass"
  after=$(remaining)
  if [ "$after" -eq 0 ]; then
    echo "== done: every file is on its task"
    break
  fi
  if [ "$after" -eq "$before" ]; then
    echo "== nothing went up this pass; waiting 5 minutes for the hourly limit"
  else
    echo "== $((before - after)) uploaded; waiting 5 minutes"
  fi
  sleep 300
done
