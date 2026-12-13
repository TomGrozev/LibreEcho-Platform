#!/usr/bin/env bash
# Apply a product target's web overlay to a staged UI web root.
#
# usage: apply_target_web.sh <ui-source> <target> <web-root>
#
# The UI keeps per-product pages under src/adapter/targets/<target>/web (for
# the Lidar: the Smart Home Hub page in js/target.js, which replaces the empty
# web/js/target.js stub) and the matching API paths in
# src/adapter/targets/<target>/openapi-paths.json.  The UI Makefile's
# stage-web applies both; the image bundle copies web/ directly, so it must
# apply them here too or the image ships the stub and an API document without
# the target's endpoints.
#
# A target with no overlay directory and no paths file is left untouched.
set -euo pipefail

ui=${1:?ui source}
target=${2:?target}
web=${3:?web root}

overlay="$ui/src/adapter/targets/$target/web"
paths="$ui/src/adapter/targets/$target/openapi-paths.json"
merge="$ui/tools/merge-openapi-paths.py"

[[ -d "$web" ]] || { echo "ERROR: web root missing: $web" >&2; exit 1; }

if [[ -L "$overlay" ]]; then
    echo "ERROR: target web overlay must not be a symlink: $overlay" >&2
    exit 1
fi
if [[ -d "$overlay" ]]; then
    cp -R "$overlay/." "$web/"
    # Prove every overlay file landed byte for byte.
    while IFS= read -r -d '' file; do
        relative=${file#"$overlay/"}
        cmp -s "$file" "$web/$relative" || {
            echo "ERROR: target web file not staged: $relative" >&2
            exit 1
        }
    done < <(find "$overlay" -type f -print0)
    echo "target web overlay applied: $target ($(find "$overlay" -type f | wc -l) files)"
fi

if [[ -f "$paths" ]]; then
    [[ -f "$merge" ]] || { echo "ERROR: $paths needs $merge" >&2; exit 1; }
    [[ -f "$web/openapi.json" ]] || { echo "ERROR: no openapi.json to extend in $web" >&2; exit 1; }
    python3 "$merge" "$web/openapi.json" "$paths"
    # Every target path must now be in the served document.
    python3 - "$web/openapi.json" "$paths" <<'EOF'
import json, sys
document = json.load(open(sys.argv[1]))
wanted = json.load(open(sys.argv[2]))["paths"]
missing = sorted(set(wanted) - set(document.get("paths", {})))
if missing:
    sys.exit("ERROR: target API paths not merged: " + ", ".join(missing))
print(f"target API paths merged: {len(wanted)}")
EOF
fi
