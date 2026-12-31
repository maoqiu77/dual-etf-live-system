#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/../.."
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
# First release is explicitly paper-only in the service, including after restart.
exec uv run --no-sync ai-event-trade --mode paper --daemon
