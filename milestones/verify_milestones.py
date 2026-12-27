"""Run cumulative checkpoints against /app, persisting telemetry even on failure."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import re
import time


def now():
    return datetime.now(timezone.utc).isoformat()


def verify(through, output):
    stages = json.loads(Path(__file__).with_name("checkpoints.json").read_text())["stages"]
    done = {}
    for stage in stages:
        assert all(done[parent]["exit_code"] == 0 for parent in stage["depends_on"])
        name = stage["id"]
        result = dict(stage=name, started_utc=now(), tokens=None, token_encoding=None,
                      provider_usage=None, output="", wait_seconds=0)
        for command in stage["commands"]:
            start = time.monotonic()
            try:
                run = subprocess.run(command, cwd="/app", stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, timeout=180, text=True)
                code, text = run.returncode, run.stdout
                if "pytest" in command or "/tests/test.sh" in command:
                    count = re.search(r"(\d+) passed", text)
                    if not count or int(count.group(1)) < stage["minimum_tests"]:
                        code = 1
            except subprocess.TimeoutExpired as exc:
                code, text = 124, (exc.stdout or b"").decode(errors="replace") + "\nTIMEOUT\n"
            result["wait_seconds"] += time.monotonic()-start
            result["output"] += text
            print(name, text, flush=True)
            if code:
                break
        result.update(tokens=len(re.findall(r"\w+|[^\w\s]", result["output"])),
                      token_encoding="regex_word_punct_v1", exit_code=code, finished_utc=now(), wait_seconds=round(result["wait_seconds"],4))
        done[name] = result
        output.write_text(json.dumps(done, ensure_ascii=False, indent=2)+"\n")
        if code or name == through:
            return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--through", choices=["M1","M2","M3","M4","M5"], default="M5")
    parser.add_argument("--output", type=Path, default=Path("/logs/verifier/milestones.json"))
    args = parser.parse_args()
    raise SystemExit(verify(args.through, args.output))
