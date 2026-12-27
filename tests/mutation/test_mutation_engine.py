#!/usr/bin/env python3
"""The mutation engine's fail-safes, on a scratch harness whose kill command
can be made to fail, pass or hang. The kill command is a real process tree (a
script that starts a grandchild in a session of its own, holding its output,
and a daemon that leaves its tree and its session),
not a stand-in for the engine: the engine is what is under test.

No check here measures the host. The test waits for events (a file written, a
process gone, a grade exited), each up to a generous cap that only ends a test
that would otherwise hang, and the arms' limits are chosen so that a slow host
makes the test slower, never red: the limit a hanging arm meets is minutes
beyond what any kill command here needs, and the one classification that
depends on time (a TIMEOUT counted as killed or not) is checked on the engine's
own arithmetic with given times, and end to end with settings that decide it
whatever the clock says.

    python3 tests/mutation/test_mutation_engine.py
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / "mutation_engine.py"

# a daemon is in the engine's reach only where it can adopt orphans (Linux's
# child subreaper); elsewhere the arm starts none and nothing checks for one
DAEMONS = sys.platform.startswith("linux")
if not DAEMONS:
    print(f"skip: no child subreaper on {sys.platform}; a daemon an arm starts may escape "
          "the engine, so the daemon checks are skipped", flush=True)
if not Path("/proc/self/stat").exists():
    print(f"note: no /proc on {sys.platform}: the engine cannot walk an arm's process tree "
          "and alive() reports every process gone, so the grandchild checks here prove "
          "nothing (DemoVideoScript-pm a0c6b1f)", flush=True)

CHECK = r'''
import os, subprocess, sys, time
mode = open("subject.txt").read().strip()
if mode == "fail":
    print("the suite is red")
    sys.exit(1)
if mode == "hang":
    # a grandchild that leaves the process group, holding our output open,
    # and a command that never ends
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"],
                         start_new_session=True)
    open("grandchild.pid", "w").write(str(g.pid))
    # and a daemon: forked twice with a session of its own, its parent gone at
    # once, so it is no descendant of the arm and in no session the arm has
    if sys.platform.startswith("linux") and os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            open("daemon.pid.tmp", "w").write(str(os.getpid()))
            os.rename("daemon.pid.tmp", "daemon.pid")
            time.sleep(3600)
        os._exit(0)
    open("check.pid", "w").write(str(os.getpid()))
    time.sleep(3600)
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


CAP_S = 900
"""The cap on any one wait: it ends a test that would otherwise hang (the
hanging arm sleeps 3600 s), and decides nothing on a merely slow host."""


def grade(d: Path, env: dict):
    h = str(d / "run-scratch-mutations.py")
    subprocess.run([sys.executable, h, "--record-control-hashes"], cwd=d, check=True,
                   capture_output=True)
    return subprocess.run([sys.executable, h], cwd=d, env=env, capture_output=True,
                          text=True, timeout=CAP_S)


def wait_for(cond, within: float = CAP_S) -> bool:
    """Poll `cond` until it holds, up to `within` seconds."""
    end = time.monotonic() + within
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = Path(f"/proc/{pid}/stat")
    return st.exists() and st.read_text().split(") ")[1][0] != "Z"


# the hanging arm's limit: long enough for any kill command here to start its
# grandchild on a loaded host, far short of the hang (3600 s) and of CAP_S
env = dict(os.environ, MUTATION_ARM_MIN_S="30", MUTATION_ARM_FACTOR="3")

# 1. a hanging arm is ended at its limit, with the grandchild that left its
#    group, and counts as killed when the clean run is well inside the limit
#    (a clean run of a second or so against a 30 s floor)
d = scratch("pass")
r = grade(d, env)
print(r.stdout + r.stderr)
results_file = d / "scratch-mutation-results.txt"
check(results_file.exists(), "the grade writes its results")
results = results_file.read_text() if results_file.exists() else ""
check(r.returncode == 0, "the gate is met: the failing arm and the hanging arm are both killed")
check("KILLED   F1" in results, "the failing arm is KILLED")
check("TIMEOUT  H1" in results, "the hanging arm is TIMEOUT")
check("counted as killed" in results, "the results say the timeout counts as killed, and why")
# the grade exited at all, inside CAP_S, while the hang it started had an hour
# left: it ended the hang rather than waiting for it
gp = d / "grandchild.pid"
check(gp.exists(), "the hanging arm started its grandchild")
gpid = int(gp.read_text()) if gp.exists() else 0
# the engine's kill returns only once what it killed is gone, so each is
# checked once, not waited for
check(gpid > 0 and not alive(gpid), "the grandchild that left the process group is gone too")
dp = d / "daemon.pid"
if DAEMONS:
    check(dp.exists(), "the hanging arm started its daemon")
    dpid = int(dp.read_text()) if dp.exists() else 0
    check(dpid > 0 and not alive(dpid), "the daemon that left the arm's tree and session is gone too")
check((d / "subject.txt").read_text() == "pass\n", "the subject is restored")

# 2. whether a TIMEOUT counts as killed, on the engine's own arithmetic with
#    given times: killed only when the clean run took at most half the limit
sys.path.insert(0, str(ENGINE.parent))
import mutation_engine as engine  # noqa: E402
saved = (engine.ARM_FACTOR, engine.ARM_MIN_S, engine.ARM_TIMEOUT_S)
engine.ARM_FACTOR, engine.ARM_MIN_S, engine.ARM_TIMEOUT_S = 3.0, 300.0, 2400.0
check(engine.arm_limit(10.0) == (300.0, True), "a 10 s clean run: a 300 s limit, a TIMEOUT counts")
check(engine.arm_limit(200.0) == (600.0, True), "a 200 s clean run: 3x, a TIMEOUT counts")
check(engine.arm_limit(1000.0) == (2400.0, True), "a 1000 s clean run: the 2400 s cap, a TIMEOUT counts")
check(engine.arm_limit(1500.0) == (2400.0, False),
      "a 1500 s clean run: more than half the 2400 s cap, a TIMEOUT does not count")
engine.ARM_FACTOR, engine.ARM_MIN_S, engine.ARM_TIMEOUT_S = saved

# 2b. an orphan of the kill command that exits is reaped while the command
#    still runs, so a suite that checks its child is gone sees it gone: the
#    command forks a child that leaves a grandchild and exits at once; the
#    grandchild exits too, and the command waits for `kill -0` to fail
ORPHAN = r'''
import os, sys, time
r, w = os.pipe()
if os.fork() == 0:
    if os.fork() == 0:
        os.write(w, str(os.getpid()).encode() + b"\n")
        os._exit(0)
    os._exit(0)
os.wait()
pid = int(os.read(r, 32).split()[0])
for _ in range(6000):            # a cap that only ends a hang (60 s)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        print("the orphan is gone")
        sys.exit(0)
    time.sleep(0.01)
print("the orphan that exited is still there")
sys.exit(1)
'''
engine.become_subreaper()
code, out, _ = engine.run_limited([sys.executable, "-c", ORPHAN], Path(tempfile.gettempdir()),
                                  dict(os.environ), CAP_S)
check(code == 0 and "the orphan is gone" in out,
      "an orphan of the command that exits is reaped while the command runs: " + out.strip())

#    and end to end, decided whatever the clock says: with a factor of 1 and no
#    floor the limit is the clean run's own time, which is always more than half
#    the limit, so the hanging arm's TIMEOUT counts as survived
d = scratch("pass")
r = grade(d, dict(env, MUTATION_ARM_FACTOR="1", MUTATION_ARM_MIN_S="0"))
results_file = d / "scratch-mutation-results.txt"
results = results_file.read_text() if results_file.exists() else ""
check(r.returncode == 1, "the gate is not met")
check("TIMEOUT  H1" in results and "survived (the clean run took more than half the limit)" in results,
      "the timeout counts as survived, and the results say why")

# 3. a red suite on the unmutated tree grades nothing
d = scratch("fail")
r = grade(d, env)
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

def wait_planted(d: Path, what: str) -> bool:
    return wait_for(lambda: (d / "subject.txt").read_text().strip() == what)


def wait_running(d: Path) -> bool:
    """The hanging arm's kill command has started its grandchild and its
    daemon: each pid file names a live process (an empty or half-written file
    is not a start)."""
    def started(name: str) -> bool:
        try:
            return alive(int((d / name).read_text().strip()))
        except (OSError, ValueError):
            return False
    return wait_for(lambda: started("grandchild.pid") and (not DAEMONS or started("daemon.pid")))

for sig in (_signal.SIGTERM, _signal.SIGINT, _signal.SIGHUP):
    d = scratch("pass")
    p = start_grading(d, dict(env, MUTATION_ARM_MIN_S="3000"))
    check(wait_planted(d, "hang"), f"{sig.name}: the hanging arm is planted")
    check(wait_running(d), f"{sig.name}: its kill command, grandchild and daemon are running")
    p.send_signal(sig)
    try:
        out, _ = p.communicate(timeout=CAP_S)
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
    if DAEMONS:
        dp = d / "daemon.pid"
        check(dp.exists() and not alive(int(dp.read_text())),
              f"{sig.name} mid-arm: the arm's daemon is ended")

# 5. an engine killed outright (SIGKILL, a host loss) cannot restore: the arm
#    stays planted, and the next grade refuses and names it
d = scratch("pass")
p = start_grading(d, dict(env, MUTATION_ARM_MIN_S="3000"))
check(wait_planted(d, "hang"), "SIGKILL: the hanging arm is planted")
check(wait_running(d), "SIGKILL: its kill command, grandchild and daemon are running")
p.kill()
p.communicate()
# nothing restored the tree, so nothing ended the arm's processes either: end them here
for leftover in ("grandchild.pid", "daemon.pid", "check.pid"):
    f = d / leftover
    if f.exists():
        try:
            os.kill(int(f.read_text()), _signal.SIGKILL)
        except ProcessLookupError:
            pass
check(planted_marker(d).exists(), "SIGKILL mid-arm: the planted-arm marker is left behind")
r = subprocess.run([sys.executable, str(d / "run-scratch-mutations.py")], cwd=d, env=env,
                   capture_output=True, text=True, timeout=CAP_S)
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
                   timeout=CAP_S)
msg = r.stdout + r.stderr
check(r.returncode != 0 and "subject.txt" in msg and "git diff" in msg,
      "a stale harness names the changed file and says to check git diff first")

import shutil  # noqa: E402
for d in SCRATCH:
    shutil.rmtree(d, ignore_errors=True)
sys.exit(1 if failures else 0)
