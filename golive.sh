#!/usr/bin/env bash
# Put Razorpay TEST keys in .env, check them, then run the live demo.
# Prompts for the secret so it never lands in shell history or `ps` output.
# Usage:  ./golive.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
[ -f .env ] || cp .env.example .env

read -rp  "Razorpay test key id (rzp_test_...): " KEY_ID
read -rsp "Razorpay test key secret (hidden):   " KEY_SECRET; echo
case "$KEY_ID" in rzp_test_*) ;; *) echo "not a test-mode key id; refusing" >&2; exit 1 ;; esac

KEY_ID="$KEY_ID" KEY_SECRET="$KEY_SECRET" python3 - <<'PY'
import os, pathlib
new = {"RAZORPAY_KEY_ID": os.environ["KEY_ID"], "RAZORPAY_KEY_SECRET": os.environ["KEY_SECRET"]}
path = pathlib.Path(".env")
kept = [l for l in path.read_text().splitlines() if l.split("=", 1)[0] not in new]
path.write_text("\n".join(kept + [f"{k}={v}" for k, v in new.items()]) + "\n")
path.chmod(0o600)
PY

make keys
make demo LIVE=1
