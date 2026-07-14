#!/bin/sh
set -eu

case "$(uname -s)" in
  Darwin) destination="$HOME/Library/Application Support/Commander/plugins/containers-fs" ;;
  Linux) destination="${XDG_DATA_HOME:-$HOME/.local/share}/commander/plugins/containers-fs" ;;
  *) echo "On Windows, copy this folder to %APPDATA%\\Commander\\plugins\\containers-fs" >&2; exit 1 ;;
esac

mkdir -p "$destination"
cp "$(dirname "$0")/plugin.json" "$(dirname "$0")/containersfs.py" "$destination/"
echo "Installed containers-fs in $destination"
