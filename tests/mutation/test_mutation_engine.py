#!/usr/bin/env python3
"""The mutation engine's fail-safes, on a scratch harness whose kill command
can be made to fail, pass or hang. The kill command is a real process tree (a
script that starts a grandchild in a session of its own, holding its output),
not a stand-in for the engine: the engine is what is under test.

    python3 tests/mutation/test_mutation_engine.py
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / "mutation_engine.py"

CHECK = r'''
import os, subprocess, sys, time
mode = open("subject.txt").read().strip()
if mode == "slow":
    time.sleep(1.5)
if mode == "fail":
    print("the suite is red")
    sys.exit(1)
if mode == "hang":
    # a grandchild that leaves the process group, holding our output open,
    # and a command that never ends
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                         start_new_session=True)
    open("grandchild.pid", "w").write(str(g.pid))
    open("check.pid", "w").write(str(os.getpid()))
    time.sleep(600)
print("the suite is green")
'''

HARNESS = r'''
import sys
sys.path.insert(0, {engine_dir!r})
from pathlib import Path
from mutation_engine import Arm, main
ROOT = Path(__file__).resolve().parent
ARMS = [
    Arm("F1", "subject.txt", "{clean}", "fail", "the suite turned red"),
    Arm("H1", "subject.txt", "{clean}", "hang", "the suite hangs"),
]
main("scratch", ROOT, ARMS, [sys.executable, "check.py"])
'''

failures = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


SCRATCH = []


def scratch(clean: str):
    d = Path(tempfile.mkdtemp(prefix="engine-test-"))
    SCRATCH.append(d)
    (d / "subject.txt").write_text(clean + "\n")
    (d / "check.py").write_text(CHECK)
    (d / "run-scratch-mutations.py").write_text(
        HARNESS.format(engine_dir=str(ENGINE.parent), clean=clean))
    return d


def grade(d: Path, env: dict):
    h = str(d / "run-scratch-mutations.py")
    subprocess.run([sys.executable, h, "--record-control-hashes"], cwd=d, check=True,
                   capture_output=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, h], cwd=d, env=env, capture_output=True, text=True,
                       timeout=120)
    return r, time.time() - t0


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = Path(f"/proc/{pid}/stat")
    return st.exists() and st.read_text().split(") ")[1][0] != "Z"


env = dict(os.environ, MUTATION_ARM_MIN_S="3", MUTATION_ARM_FACTOR="3")

# 1. a hanging arm is ended at its limit, with the grandchild that left its
#    group, and counts as killed when the clean run is well inside the limit
d = scratch("pass")
r, dt = grade(d, env)
print(r.stdout + r.stderr)
results = (d / "scratch-mutation-results.txt").read_text()
check(r.returncode == 0, "the gate is met: the failing arm and the hanging arm are both killed")
check("KILLED   F1" in results, "the failing arm is KILLED")
check("TIMEOUT  H1" in results, "the hanging arm is TIMEOUT")
check("counted as killed" in results, "the results say the timeout counts as killed, and why")
check(dt < 30, f"grading ends near the limit, not when the hang would ({dt:.1f}s)")
gpid = int((d / "grandchild.pid").read_text())
check(not alive(gpid), "the grandchild that left the process group is gone too")
check((d / "subject.txt").read_text() == "pass\n", "the subject is restored")

# 2. a clean run that takes more than half the limit: a timeout says nothing
#    about the arm and counts as survived
d = scratch("slow")
r, dt = grade(d, dict(env, MUTATION_ARM_TIMEOUT_S="2", MUTATION_ARM_MIN_S="2"))
results = (d / "scratch-mutation-results.txt").read_text()
check(r.returncode == 1, "the gate is not met")
check("TIMEOUT  H1" in results and "survived (the clean run took more than half the limit)" in results,
      "the timeout counts as survived, and the results say why")

# 3. a red suite on the unmutated tree grades nothing
d = scratch("fail")
r, dt = grade(d, env)
check(r.returncode != 0 and "does not pass on the unmutated tree" in r.stderr,
      "a kill command red on the unmutated tree stops the grading")
check(not (d / "scratch-mutation-results.txt").exists(), "and writes no results")

# 4. the engine ended by a signal mid-arm restores the subject first: SIGTERM,
#    SIGINT and SIGHUP alike, with the arm's process tree ended too
import signal as _signal  # noqa: E402

def planted_marker(d: Path) -> Path:
    return d / "scratch-mutation-planted.json"

def start_grading(d: Path, env: dict):
    h = str(d / "run-scratch-mutations.py")
    subprocess.run([sys.executable, h, "--record-control-hashes"], cwd=d, check=True,
                   capture_output=True)
    return subprocess.Popen([sys.executable, h], cwd=d, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)

def wait_planted(d: Path, what: str, within: float = 30) -> bool:
    end = time.time() + within
    while time.time() < end:
        if (d / "subject.txt").read_text().strip() == what:
            return True
        time.sleep(0.05)
    return False

for sig in (_signal.SIGTERM, _signal.SIGINT, _signal.SIGHUP):
    d = scratch("pass")
    p = start_grading(d, dict(env, MUTATION_ARM_MIN_S="60"))
    check(wait_planted(d, "hang"), f"{sig.name}: the hanging arm is planted")
    time.sleep(0.5)   # its kill command and grandchild are running
    p.send_signal(sig)
    try:
        out, _ = p.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
    check((d / "subject.txt").read_bytes() == b"pass\n",
          f"{sig.name} mid-arm: the subject is restored, byte for byte")
    check(not planted_marker(d).exists(), f"{sig.name} mid-arm: no planted-arm marker is left")
    check(p.returncode != 0, f"{sig.name} mid-arm: the grade fails, it does not pass")
    gp = d / "grandchild.pid"
    check(gp.exists() and not alive(int(gp.read_text())),
          f"{sig.name} mid-arm: the arm's grandchild is ended")

# 5. an engine killed outright (SIGKILL, a host loss) cannot restore: the arm
#    stays planted, and the next grade refuses and names it
d = scratch("pass")
p = start_grading(d, dict(env, MUTATION_ARM_MIN_S="60"))
check(wait_planted(d, "hang"), "SIGKILL: the hanging arm is planted")
time.sleep(0.5)
p.kill()
p.communicate()
# nothing restored the tree, so nothing ended the arm's processes either: end them here
for leftover in ("grandchild.pid", "check.pid"):
    f = d / leftover
    if f.exists():
        try:
            os.kill(int(f.read_text()), _signal.SIGKILL)
        except ProcessLookupError:
            pass
check(planted_marker(d).exists(), "SIGKILL mid-arm: the planted-arm marker is left behind")
r = subprocess.run([sys.executable, str(d / "run-scratch-mutations.py")], cwd=d, env=env,
                   capture_output=True, text=True, timeout=60)
msg = r.stdout + r.stderr
check(r.returncode != 0 and "H1" in msg and "subject.txt" in msg and "planted" in msg,
      "a grade that finds the marker refuses, naming the arm and the file")
check((d / "subject.txt").read_text().strip() == "hang",
      "and it changes nothing: the planted line is left for the reader to see")

# 6. a stale harness names each changed file and says to read the diff before
#    recording, so a planted line is not recorded as the control
d = scratch("pass")
h = str(d / "run-scratch-mutations.py")
subprocess.run([sys.executable, h, "--record-control-hashes"], cwd=d, check=True,
               capture_output=True)
(d / "subject.txt").write_text("pass\n# changed\n")
r = subprocess.run([sys.executable, h], cwd=d, env=env, capture_output=True, text=True,
                   timeout=60)
msg = r.stdout + r.stderr
check(r.returncode != 0 and "subject.txt" in msg and "git diff" in msg,
      "a stale harness names the changed file and says to check git diff first")

import shutil  # noqa: E402
for d in SCRATCH:
    shutil.rmtree(d, ignore_errors=True)
sys.exit(1 if failures else 0)
