#!/bin/bash
# Open CommentCAD for a project: start the viewer server and a background Claude reviewer if they aren't running,
# then open the page.
#   launch.sh <project dir> [state folder, relative to the project; default out] [port; default 8765]
# The project needs a Python with the viewer's requirements (default <project>/.venv/bin/python; set CC_PYTHON to override).
set -u
PROJECT="$(cd "${1:?project dir}" && pwd)"
ROOT="${2:-out}"
PORT="${3:-8765}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${CC_PYTHON:-$PROJECT/.venv/bin/python}"
CLAUDE="${CC_CLAUDE:-$(command -v claude || echo "$HOME/.local/bin/claude")}"
NAME="CommentCAD reviewer ($(basename "$PROJECT"))"
cd "$PROJECT" || exit 1
mkdir -p "$ROOT"

# 1. viewer server
if ! curl -s -o /dev/null --max-time 2 "http://localhost:$PORT/"; then
  nohup "$PY" "$HERE/server.py" --root "$ROOT" --port "$PORT" >> "$ROOT/commentcad_server.log" 2>&1 < /dev/null &
  for _ in $(seq 1 40); do curl -s -o /dev/null --max-time 1 "http://localhost:$PORT/" && break; sleep 0.25; done
fi

# 2. background reviewer (one per project; skipped if a session with this name is active)
if [ -x "$CLAUDE" ] && ! "$CLAUDE" agents --json 2>/dev/null | grep -q "\"name\": \"$NAME\""; then
  "$CLAUDE" --bg -n "$NAME" --permission-mode auto \
    "Read $HERE/REVIEWER.md and act as the CommentCAD reviewer for this project. ROOT=$ROOT, SERVER=$HERE/server.py, python=$PY. Start the wait loop now." \
    >> "$ROOT/commentcad_reviewer.log" 2>&1 < /dev/null
fi

# 3. the page
open "http://localhost:$PORT/"
