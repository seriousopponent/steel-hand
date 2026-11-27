#!/usr/bin/env bash
# Steel Hand uninstaller: thin wrapper around `install.sh --uninstall`.
set -euo pipefail
HERE="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
exec bash "$HERE/install.sh" --uninstall "$@"
