#!/usr/bin/env bash
set -euo pipefail

release_arg="${1-}"
[[ -n "$release_arg" ]] || {
  printf 'usage: run_packaged_browser_gate.sh RELEASE_DIR\n' >&2
  exit 2
}
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(cd -- "$script_dir/.." && pwd -P)"
dist_root="$repo_root/dist"
working_dir="$(pwd -P)"
if [[ "$release_arg" = /* ]]; then
  requested="$release_arg"
else
  requested="$working_dir/$release_arg"
fi
case "/$requested/" in
  */../*)
    printf 'refusing unsafe release directory: %s\n' "$release_arg" >&2
    exit 2
    ;;
esac
canonical_dist_root="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$dist_root")"
lexical_release="$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$requested")"
canonical_release="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$requested")"
case "$canonical_release" in
  "$canonical_dist_root"/*) ;;
  *)
    printf 'refusing unsafe release directory: %s\n' "$release_arg" >&2
    exit 2
    ;;
esac
case "$lexical_release" in
  "$canonical_dist_root"/*) ;;
  *)
    printf 'refusing unsafe release directory: %s\n' "$release_arg" >&2
    exit 2
    ;;
esac
[[ "$canonical_release" != "$canonical_dist_root" ]] || {
  printf 'refusing unsafe release directory: %s\n' "$release_arg" >&2
  exit 2
}
[[ "$lexical_release" == "$canonical_release" && -d "$canonical_release" ]] || {
  printf 'refusing unsafe release directory: %s\n' "$release_arg" >&2
  exit 2
}

release_python="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$release_python" != "3.12" && "$release_python" != "3.13" ]]; then
  available="$(find "$canonical_release/wheelhouses" -mindepth 1 -maxdepth 1 -type d \
    \( -name '3.12' -o -name '3.13' \) -print 2>/dev/null || true)"
  available_count="$(printf '%s\n' "$available" | grep -c . || true)"
  [[ "$available_count" == "1" ]] || {
    printf 'packaged browser gate requires one Python 3.12 or 3.13 wheelhouse\n' >&2
    exit 1
  }
  release_python="$(basename "$available")"
fi
wheel_count="$(find "$canonical_release" -maxdepth 1 -name '*.whl' | wc -l | tr -d ' ')"
[[ "$wheel_count" == "1" ]] || {
  printf 'release directory must contain one wheel\n' >&2
  exit 1
}
wheel="$(find "$canonical_release" -maxdepth 1 -name '*.whl' -print -quit)"
runtime_requirements="$canonical_release/runtime-requirements.txt"
wheelhouse="$canonical_release/wheelhouses/$release_python"
[[ -s "$runtime_requirements" ]] || {
  printf 'missing locked runtime requirements: %s\n' "$runtime_requirements" >&2
  exit 1
}
[[ ! -L "$wheelhouse" && -d "$wheelhouse" ]] || {
  printf 'missing offline runtime wheelhouse: %s\n' "$wheelhouse" >&2
  exit 1
}

temp_root="$(mktemp -d)"
trap 'rm -rf "$temp_root"' EXIT
venv="$temp_root/venv"
UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never uv venv --offline --no-python-downloads \
  --python "$release_python" "$venv"
UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never uv pip install --offline --no-python-downloads \
  --require-hashes --no-index --find-links "$wheelhouse" \
  --python "$venv/bin/python" -r "$runtime_requirements"
UV_OFFLINE=1 UV_PYTHON_DOWNLOADS=never uv pip install --offline --no-python-downloads --no-deps \
  --python "$venv/bin/python" "$wheel"
cli="$venv/bin/agentic-saga"
[[ -x "$cli" ]] || {
  printf 'wheel did not install the recorder CLI\n' >&2
  exit 1
}

metrics="$canonical_release/browser-metrics.json"
p95_file="$canonical_release/browser-p95-ms.txt"
rm -f -- "$metrics" "$p95_file"
(
  cd -- "$repo_root/web/flight-recorder"
  AGENTIC_SAGA_CLI="$cli" AGENTIC_SAGA_BROWSER_METRICS="$metrics" \
    corepack pnpm test:e2e:packaged
)
[[ -s "$metrics" ]] || {
  printf 'packaged browser gate produced no measurement evidence: %s\n' "$metrics" >&2
  exit 1
}
python3 - "$metrics" "$p95_file" <<'PY'
import json
import math
import pathlib
import sys

metrics = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
samples = metrics.get("samples_ms")
if not isinstance(samples, list) or not samples:
    raise SystemExit("packaged browser gate produced no latency samples")
if not all(isinstance(value, (int, float)) and value >= 0 for value in samples):
    raise SystemExit("packaged browser gate produced invalid latency samples")
ordered = sorted(samples)
p95 = ordered[math.ceil(len(ordered) * 0.95) - 1]
pathlib.Path(sys.argv[2]).write_text(f"{p95:.3f}\n", encoding="utf-8")
print(f"BROWSER_FRESH_NAVIGATION_P95_MS={p95:.3f}")
PY
