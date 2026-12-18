#!/bin/sh
# Symlink the imessage skill into Claude Code (and Codex, if installed).
set -e
SRC="$(cd "$(dirname "$0")" && pwd)/skill/imessage"
chmod +x "$SRC/bluebubble.py"
# WhatsApp sending: build wa-bridge (whatsapp/, Go) next to bluebubble.py.
if command -v go >/dev/null 2>&1; then
  (cd "$(dirname "$0")/whatsapp" && go build -o "$SRC/bin/wa-bridge" .) && echo "built $SRC/bin/wa-bridge"
else
  echo "skip wa-bridge (install Go to send on WhatsApp: brew install go)"
fi
for d in "$HOME/.claude/skills" "$HOME/.codex/skills"; do
  [ -d "$(dirname "$d")" ] || continue
  mkdir -p "$d"
  if [ -e "$d/imessage" ] && [ ! -L "$d/imessage" ]; then
    echo "skip $d/imessage (exists and is not a symlink)"; continue
  fi
  ln -sfn "$SRC" "$d/imessage" && echo "linked $d/imessage -> $SRC"
done
