#!/bin/sh
# Double-click on a Mac. On Linux, run it in a terminal.
cd "$(dirname "$0")" || exit 1
for name in "$AGENT_BRIDGE_PYTHON" /opt/homebrew/bin/python3 /usr/local/bin/python3 \
  python3 python3.14 python3.13 python3.12 python3.11; do
  python=$(command -v "$name" 2>/dev/null) || continue
  # Apple's own python3 is too old, and on a new Mac it opens an installer.
  [ "$(uname)" = Darwin ] && [ "$python" = /usr/bin/python3 ] && continue
  if "$python" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
    exec "$python" -I setup_bridge.py start
  fi
done
echo "Agent Bridge needs Python 3.11 or newer."
echo "Install it from https://www.python.org/downloads/ and open this file again."
exit 1
