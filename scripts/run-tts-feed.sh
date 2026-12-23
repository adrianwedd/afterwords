#!/bin/bash
# Run the feed sender from launchd with a Python that works.
#
# The job used to name /opt/homebrew/bin/python3. A Homebrew upgrade can remove that link,
# and launchd then fails to start the job without saying so. The sender needs only the
# standard library, so any of these will do; the last one ships with Apple's developer
# tools and is not Homebrew's to remove.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for py in "$here/../.venv/bin/python3" \
          "$HOME"/.local/share/uv/python/cpython-3.1[0-9]-*/bin/python3 \
          /opt/homebrew/bin/python3 /usr/bin/python3; do
    if [ -x "$py" ] && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        exec "$py" "$here/tts-feed-send.py" "$@"
    fi
done
echo "$(date '+%F %T') tts-feed: no working Python found; nothing was sent" >&2
exit 78
