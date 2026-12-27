#!/bin/sh
# R2.2-00 explicit offline replay. Pass a separate, exact ad5d0af checkout.
set -eu
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
baseline=$(CDPATH='' cd -- "${1:?usage: sh replay.sh /path/to/clean-ad5d0af-checkout [python3]}" && pwd)
py=${2:-python3}
pin=ad5d0afca7f9c2c29dc5cac2ac01e888738bc3f6
[ "$(git -C "$baseline" rev-parse HEAD)" = "$pin" ] || { echo 'ERROR wrong baseline' >&2; exit 2; }
[ -z "$(git -C "$baseline" status --porcelain)" ] || { echo 'ERROR dirty baseline' >&2; exit 2; }
cd "$here"
sha256sum -c SHA256SUMS
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT HUP INT TERM
set +e
PYTHONPATH="$baseline" "$py" -B legacy_storage/test_legacy_batch_identity.py > "$out/legacy-storage.log" 2>&1
s=$?
set -e
cat "$out/legacy-storage.log"
[ "$s" = 1 ] && grep -F 'Ran 10 tests' "$out/legacy-storage.log" >/dev/null && grep -F 'FAILED (failures=7)' "$out/legacy-storage.log" >/dev/null || { echo 'Unexpected baseline result' >&2; exit 3; }
grep '^FAIL: ' legacy_storage/baseline-original.log | sort > "$out/expected-failures"
grep '^FAIL: ' "$out/legacy-storage.log" | sort > "$out/observed-failures"
cmp "$out/expected-failures" "$out/observed-failures"
"$py" -B legacy_runner/repro_legacy_runner.py --repo "$baseline" > "$out/legacy-runner.log"
cat "$out/legacy-runner.log"
cmp legacy_runner/frozen-legacy-runner.log "$out/legacy-runner.log"
"$py" -B -O legacy_runner/repro_legacy_runner.py --repo "$baseline" > "$out/legacy-runner-opt.log"
cmp "$out/legacy-runner.log" "$out/legacy-runner-opt.log"
PYTHONPATH="$baseline" "$py" -B review/raw_identity_independent.py
"$py" -B proto_test/test_suppl.py
"$py" -B -O proto_test/test_suppl.py
"$py" -B review/prototype_hard_crash.py
"$py" -B review/prototype_boundary_controls.py
echo 'R2.2-00 isolated replay complete: expected legacy defects reproduced; final experimental acceptance passed.'
