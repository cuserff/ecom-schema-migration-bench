#!/bin/bash
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
cd /app
mkdir -p /logs/verifier
printf '0\n' > /logs/verifier/reward.txt
verdict_dir=$(mktemp -d /tmp/verdict.XXXXXXXX)
trap 'rm -rf "$verdict_dir"' EXIT
verdict="$verdict_dir/verdict.json"
/usr/local/bin/python3 -I -B /tests/grade.py --min-tests 31 --verdict-out "$verdict"
/usr/local/bin/python3 -I -B -c 'import json, sys; data = json.load(open(sys.argv[1])); raise SystemExit(0 if data.get("passed") is True and data.get("tests", 0) >= 31 and data.get("failures") == 0 and data.get("errors") == 0 and data.get("skipped") == 0 else 1)' "$verdict"
printf '1\n' > /logs/verifier/reward.txt
