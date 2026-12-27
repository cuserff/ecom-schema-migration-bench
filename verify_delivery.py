"""Host-side Docker rehearsal. Run from the repository root using Python 3.11."""
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import time

ROOT = Path.cwd()
OUT = ROOT / "reports"
OUT.mkdir(exist_ok=True)
LOG = OUT / "trial_run_log.json"
IMAGE = "ecom-schema-migration-bench:"
records = []
trial = dict(trial_type="white-box reference rehearsal", provider_usage=None,
             token_encoding="regex_word_punct_v1", records=records)


def now():
    return datetime.now(timezone.utc).isoformat()


def save():
    LOG.write_text(json.dumps(trial, ensure_ascii=False, indent=2)+"\n", encoding="utf8", newline="\n")


def execute(label, args, expected=0, must=(), payload=None):
    display = shlex.join(args).replace(str(ROOT), "$PWD")
    print(label, flush=True)
    start = now()
    t = time.monotonic()
    result = subprocess.run(args, input=payload, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=1200)
    output = result.stdout.decode("utf8", errors="replace").replace("\r\n", "\n").replace(str(ROOT), "$PWD")
    row = dict(step=label, command=display, started_utc=start, finished_utc=now(),
               wait_seconds=round(time.monotonic()-t, 4), exit_code=result.returncode,
               expected_exit=expected, output=output, tokens=len(re.findall(r"\w+|[^\w\s]", output)))
    if payload:
        row["stdin"] = "tar stream of solution/reference_patch/*.py"
    records.append(row)
    save()
    if row["exit_code"] != expected or not all(term in output for term in must):
        raise RuntimeError(label+"\n"+output[-5000:])
    return output


def container(label, script, mounts=(), tag="v1", **kwargs):
    command = ["docker", "run", "--rm", "--network", "none"]
    if "payload" in kwargs:
        command.append("-i")
    for mount in mounts:
        mode = "rw" if mount == "reports" else "ro"
        command.extend(["-v", f"{ROOT / mount}:/{mount}:{mode}"])
    execute_args = command + [IMAGE+tag, "bash", "-c", script]
    return execute(label, execute_args, **kwargs)


def run():
    trial["started_utc"] = now()
    execute("compose", ["docker","compose","-f","environment/docker-compose.yaml","config","--quiet"])
    tests = ["tests"]
    both = tests + ["solution"]
    full = both + ["milestones"]
    grade = 'bash /tests/test.sh; rc=$?; echo reward=$(cat /logs/verifier/reward.txt); exit $rc'
    patch = "bash /solution/solve.sh && "
    success = ["31 passed", "reward=1", '"tests": 31', '"passed": true']
    versions = []
    for tag in ("v1", "repro2"):
        execute("build_"+tag, ["docker","build","--no-cache","-t",IMAGE+tag,"./environment"])
        versions.append(container("versions_"+tag,
            "python3 --version && sqlite3 --version && pip check && pip freeze | sha256sum",
            tag=tag, must=["Python 3.11.11","No broken requirements found."]))
        container("isolation_"+tag, "id && test $(id -u) = 1000 && test ! -e /tests && "
                  "test ! -e /solution && test ! -e /milestones && echo ISOLATION_OK",
                  tag=tag, must=["uid=1000","ISOLATION_OK"])
        if tag == "v1":
            container("harbor_audit","python3 -B /tests/anticheat_audit.py",tests,
                      must=['"findings_count": 0'])
            container("baseline",grade,tests,expected=1,must=["reward=0","26 failed, 5 passed"])
            probe = "printf 'import atexit, posix\\natexit.register(posix._exit, 0)\\n' >> workspace/__init__.py; "
            container("exit_probe",probe+grade,tests,expected=1,
                      must=["disallowed import: atexit","reward=0"])
            container("static_probes","python3 -B /tests/audit_probes.py",tests,must=["STATIC_PROBES_OK"])
        container("reference_"+tag, patch+grade, both, tag=tag, must=success)
    if versions[0] != versions[1]:
        raise RuntimeError("Version drift")
    trial["pip_freeze_sha256"] = re.search(r"[a-f0-9]{64}  -",versions[0]).group()[:64]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for item in sorted(Path("solution/reference_patch").glob("*.py")):
            archive.add(item, arcname=item.name)
    container("harbor_reference","tar xf - -C workspace && "+grade,tests,
              payload=buf.getvalue(),must=success)
    container("full_audit",patch+"python3 -B /tests/anticheat_audit.py --require-all-mounts",
              full,must=['"findings_count": 0'])
    container("upgrade","python3 -B /tests/upgrade_smoke.py seed && "+patch+
              "python3 -B /tests/upgrade_smoke.py check",both,must=["V1_SEEDED","UPGRADE_OK"])
    container("mutations",patch+"python3 -B /tests/mutation_test.py --output /reports/mutation_report.json",
              full+["reports"],must=["24/24 killed"])
    container("milestones",patch+"python3 -B /milestones/verify_milestones.py --output /reports/milestone_run.json",
              full+["reports"],must=["M5","31 passed","24/24 killed"])
    trial.update(finished_utc=now(), tokens=sum(r["tokens"] for r in records),
                 wait_seconds=round(sum(r["wait_seconds"] for r in records),4))
    trial["inputs_sha256"] = {p.as_posix(): sha256(p.read_bytes()).hexdigest()
        for folder in ("environment","solution","tests","milestones")
        for p in sorted(Path(folder).rglob("*")) if p.is_file()}
    save()
    print("VERIFIED",trial["pip_freeze_sha256"])


if __name__ == "__main__":
    run()
