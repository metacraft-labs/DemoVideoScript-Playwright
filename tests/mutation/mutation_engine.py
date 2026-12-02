"""A small mutation-testing engine shared by the run-dvsN-mutations.py harnesses.

An arm is a named source edit: replace `old` (which must occur exactly once in
its file) with `new`, run the kill command, restore the file. The arm is KILLED
when the command fails, SURVIVED when it passes. A gate is met only when every
arm is killed.

Before the arms, the kill command runs once on the unmutated tree (the clean
run): it must pass, or grading stops, since a gate graded against a red suite
proves nothing. Its time sets each arm's limit: `MUTATION_ARM_FACTOR` (3) times
the clean run, at least `MUTATION_ARM_MIN_S` (300 s), at most
`MUTATION_ARM_TIMEOUT_S` (2400 s). An arm still running at its limit is ended
with every process it started (its session, including any that left its
process group) and graded TIMEOUT. A mutation that makes the suite hang is a
suite that cannot pass, so TIMEOUT counts as killed, but only when the clean
run finished well inside the limit (at most half of it); otherwise the limit
says nothing about the arm, and TIMEOUT counts as survived. The results file
says which.

An arm is planted only while a marker beside the harness
(`<name>-mutation-planted.json`) names it, its file and the file's original
text. SIGTERM, SIGINT and SIGHUP end the grade the way an error does: the arm's
process tree is ended, the subject restored and the marker removed, and the
grade fails. A grade ended with no chance to restore (SIGKILL, a lost host)
leaves the marker, and the next grade refuses to start until the reader has
restored the file and removed it.

The subject files' SHA-256 are recorded beside the harness
(`<name>-mutation-control.sha256`); a grading run refuses to start when a
subject changed since they were recorded, because an arm's needle may then no
longer mean what it meant.

    run-dvsN-mutations.py --needle-scan             check every needle, run nothing
    run-dvsN-mutations.py --record-control-hashes   record the subjects' hashes
    run-dvsN-mutations.py [--only=ID,...]           grade (writes <name>-mutation-results.txt)
"""
import hashlib
import json
import re
import select
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Arm:
    id: str
    file: str
    old: str
    new: str
    why: str
    pre: list = field(default_factory=list)       # commands run after the edit, before the kill command
    restore: list = field(default_factory=list)   # further files the pre-commands rewrite


ARM_FACTOR = float(os.environ.get("MUTATION_ARM_FACTOR", "3"))
ARM_MIN_S = float(os.environ.get("MUTATION_ARM_MIN_S", "300"))
ARM_TIMEOUT_S = float(os.environ.get("MUTATION_ARM_TIMEOUT_S", "2400"))


def _procs() -> dict:
    """Every process: pid -> (ppid, session id)."""
    procs = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            stat = Path(f"/proc/{d}/stat").read_text()
            fields = stat[stat.rindex(")") + 2:].split()
            procs[int(d)] = (int(fields[1]), int(fields[3]))   # ppid, session id
        except (OSError, ValueError, IndexError):
            pass
    return procs


def _gone(pid: int) -> bool:
    """`pid` has exited: no such process, or only its zombie is left. Without
    /proc (macOS) a zombie cannot be told from a live process, so nothing is
    waited for there."""
    st = Path(f"/proc/{pid}/stat")
    if not Path("/proc/self/stat").exists():
        return True
    try:
        text = st.read_text()
    except OSError:
        return True
    return text[text.rindex(")") + 2:].startswith("Z")


def _await_exit(pid: int):
    """Block until the SIGKILLed `pid` has exited, then reap it if it is ours
    (an orphan reparented here). The wait is on the process's exit itself, a
    pidfd that becomes readable then; where there is none (no `os.pidfd_open`,
    or an older kernel) /proc is polled at a 50 ms interval, and without /proc
    (macOS) nothing is waited for. There is no deadline that calls a process
    gone: one still present 30 s after SIGKILL (uninterruptible sleep, say) is
    named once on stderr and then waited for."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        fd = -1
        pid_gone = True
    except (AttributeError, OSError):
        fd = None
        pid_gone = False
    else:
        pid_gone = False
    try:
        named = False
        t0 = time.monotonic()
        while not pid_gone:
            if fd is not None:
                pid_gone = bool(select.select([fd], [], [], 30)[0])
            else:
                pid_gone = _gone(pid)
                if not pid_gone:
                    time.sleep(0.05)
            if not pid_gone and not named and time.monotonic() - t0 >= 30:
                print(f"mutation engine: pid {pid} is still present 30 s after SIGKILL "
                      "(in uninterruptible sleep?); still waiting for it to exit",
                      file=sys.stderr, flush=True)
                named = True
    finally:
        if fd is not None and fd >= 0:
            os.close(fd)
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def become_subreaper():
    """Make this process the reaper of every orphan below it (Linux
    `PR_SET_CHILD_SUBREAPER`). A process whose parent exits is then reparented
    here rather than to init, so it stays in reach of `kill_session` through
    the parent links even after leaving the arm's tree and its session: a
    daemon (forked twice, a session of its own, its parent gone) is the
    case. Where the call is unavailable this does nothing, and such a daemon
    is out of reach, as it was before."""
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(36, 1, 0, 0, 0)   # PR_SET_CHILD_SUBREAPER
    except (OSError, AttributeError):
        pass


# The kill command runs under this small init: it is the child subreaper of
# the command's tree and reaps every orphan that exits, at once, then exits
# with the command's own status. Without it the orphans of a command that is
# still running are reparented to the engine (a subreaper too, for the
# daemons), which reaps nothing until the command ends: an exited orphan stays
# a zombie, and a suite that checks its child is gone (`kill -0`) sees it
# alive. The WebDriverIO arm's "an arm ended by its input closing leaves no
# child running" failed only under the engine that way.
_INIT = r"""
import ctypes, os, signal, sys
try:
    ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)   # PR_SET_CHILD_SUBREAPER (Linux)
except (OSError, AttributeError):
    pass
pid = os.fork()
if pid == 0:
    os.execvp(sys.argv[1], sys.argv[1:])
while True:
    try:
        w, status = os.wait()
    except ChildProcessError:
        sys.exit(1)
    if w == pid:
        code = os.waitstatus_to_exitcode(status)
        sys.exit(code if code >= 0 else 128 - code)
"""


def kill_session(sid: int):
    """SIGKILL everything the kill command started: every process in its session
    `sid` (its process group and any that left the group, as a test that runs a
    tool in a process group of its own does), and every descendant of it that
    left the session too, found through the parent links.

    The tree is frozen before it is killed. Each found process is stopped
    (SIGSTOP), and the scan repeats until it finds none it has not stopped, so
    a process that forks while the scan runs cannot leave a child behind: a
    stopped parent forks no more, and its children are found through it. Only
    then is everything stopped killed. On a loaded host a scan and a fork can
    otherwise interleave, and the child of a process killed a moment later is
    reparented away and survives.

    The engine's own children count too: it runs one kill command at a time,
    and with `become_subreaper` every orphan the command leaves, a daemon
    included, is reparented to the engine."""
    me = os.getpid()
    doomed = set()
    while True:
        procs = _procs()
        found = ({sid} | {pid for pid, (ppid, s) in procs.items() if s == sid or ppid == me}
                 | doomed)
        grew = True
        while grew:
            grew = False
            for pid, (ppid, _) in procs.items():
                if ppid in found and pid not in found:
                    found.add(pid)
                    grew = True
        new = found - doomed
        if not new:
            break
        for pid in new:
            try:
                os.kill(pid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
        doomed |= new
    for pid in doomed:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    # return only once everything killed is gone, so a caller that looks next
    # finds nothing alive (the command itself is its Popen's to wait for)
    for pid in doomed - {sid}:
        _await_exit(pid)


class Interrupted(BaseException):
    """A grade ended by SIGTERM, SIGINT or SIGHUP; raised from the handler so
    that every `finally` runs (the planted arm restored) before the exit."""
    def __init__(self, signum: int):
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


def _interrupted(signum, frame):
    # a second signal must not cut the restore short: ignore them from here on
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    raise Interrupted(signum)


def run_limited(kill: list, root: Path, env: dict, limit_s: float):
    """The kill command in a session of its own, its output in files (not
    pipes, which a surviving process would hold open), ended with its whole
    session at `limit_s`. Returns (returncode or None when it timed out,
    output, seconds)."""
    with tempfile.TemporaryFile() as out:
        t0 = time.time()
        p = subprocess.Popen([sys.executable, "-c", _INIT, *kill], cwd=root, env=env,
                             stdout=out, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            code = p.wait(timeout=limit_s)
        except subprocess.TimeoutExpired:
            code = None
        except BaseException:
            # a signal or an error while it runs: nothing it started outlives us
            kill_session(p.pid)
            p.wait()
            raise
        dt = time.time() - t0
        # whatever the command left behind goes too, timed out or not
        kill_session(p.pid)
        if code is None:
            p.wait()
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return code, text, dt


def arm_limit(clean_s: float) -> tuple:
    """Each arm's limit, from the clean run's time, and whether a TIMEOUT
    then counts as killed: only when the clean run took at most half the limit,
    so that the limit says something about the arm and not about the host."""
    limit_s = min(ARM_TIMEOUT_S, max(ARM_MIN_S, ARM_FACTOR * clean_s))
    return limit_s, clean_s <= limit_s / 2


def scrub(text: str, root: Path, build: str) -> str:
    """Evidence names paths relative to the repository: no machine's directory
    layout ends up in a committed results file."""
    text = text.replace(build, "$BUILD_DIR")
    text = re.sub(r"/tmp/[^\s'\"]*?-mut-[a-z0-9_]+", "$BUILD_DIR", text)
    text = text.replace(str(root.parent) + "/", "../").replace(str(root) + "/", "")
    text = re.sub(r"/home/[^\s'\"]*", "<path>", text)
    return text


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main(name: str, root: Path, arms: list, kill: list):
    become_subreaper()
    here = Path(sys.argv[0]).resolve().parent
    control = here / f"{name}-mutation-control.sha256"
    results = here / f"{name}-mutation-results.txt"
    marker = here / f"{name}-mutation-planted.json"
    if marker.exists():
        try:
            left = json.loads(marker.read_text())
        except ValueError:
            left = {}
        sys.exit(f"an arm was left planted by a grade that was killed: arm {left.get('arm', '?')} "
                 f"in {left.get('file', '?')}. Restore the file (its original text is in "
                 f"{marker.name}, or `git checkout -- {left.get('file', '<file>')}`), check "
                 f"`git diff` shows nothing planted, then remove {marker.name}; nothing is "
                 "graded until then")
    subjects = sorted({a.file for a in arms})
    args = sys.argv[1:]
    only = None
    for a in args:
        if a.startswith("--only="):
            only = set(a[len("--only="):].split(","))

    bad = []
    for a in arms:
        n = (root / a.file).read_text().count(a.old)
        if n != 1:
            bad.append(f"{a.id}: needle occurs {n} times in {a.file}")
    if bad:
        print("\n".join(bad))
        sys.exit(2)
    if "--needle-scan" in args:
        print(f"{len(arms)} needles, each found exactly once")
        return
    if "--record-control-hashes" in args:
        control.write_text("".join(f"{sha(root / s)}  {s}\n" for s in subjects))
        print(f"recorded {len(subjects)} subject hashes in {control.name}")
        return
    if not control.exists():
        sys.exit(f"{control.name} is missing: run with --record-control-hashes")
    recorded = dict(reversed(l.split("  ", 1)) for l in control.read_text().splitlines())
    stale = [s for s in subjects if recorded.get(s) != sha(root / s)]
    if stale:
        sys.exit("stale harness: these subjects changed since the control hashes were "
                 "recorded:\n" + "".join(f"  {s}\n" for s in stale) +
                 "Check `git diff -- " + " ".join(stale) + "` first: a change you did not make "
                 "may be an arm a killed grade left planted, and recording the hashes now "
                 "would make it the control. Then review the needles and run "
                 "--record-control-hashes.")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _interrupted)
    try:
        _grade(name, root, arms, kill, subjects, recorded, results, marker, only)
    except Interrupted as e:
        print(f"grading ended by {e}: the subject is restored, nothing was graded to the end",
              file=sys.stderr, flush=True)
        sys.exit(128 + e.signum)


def _grade(name, root, arms, kill, subjects, recorded, results, marker, only):
    build = tempfile.mkdtemp(prefix=f"{name}-mut-")
    env = dict(os.environ, BUILD_DIR=build)
    # the clean run: it must pass, and its time sets the arms' limit
    code, out, clean_s = run_limited(kill, root, env, ARM_TIMEOUT_S)
    if code != 0:
        tail = [l for l in out.splitlines() if l.strip()][-5:]
        sys.exit(f"the kill command does not pass on the unmutated tree "
                 f"({'timed out' if code is None else 'exit ' + str(code)}): nothing can be "
                 "graded against it\n" + "\n".join(scrub(t, root, build) for t in tail))
    limit_s, timeout_counts = arm_limit(clean_s)
    lines = [f"# {name} mutation results — {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
             f"# kill command: {scrub(' '.join(kill), root, build)}",
             f"# clean run {clean_s:.1f}s; each arm's limit {limit_s:.0f}s; a TIMEOUT counts as "
             + ("killed (the clean run finished within half the limit)" if timeout_counts
                else "survived (the clean run took more than half the limit)"), ""]
    print(lines[2], flush=True)
    survived = 0
    for a in arms:
        if only and a.id not in only:
            continue
        path = root / a.file
        saved = {a.file: path.read_text()}
        for r in a.restore:
            saved[r] = (root / r).read_text()
        # the marker first: a grade killed after it plants the arm leaves it
        marker.write_text(json.dumps({"arm": a.id, "file": a.file,
                                      "original": saved[a.file]}) + "\n")
        try:
            path.write_text(saved[a.file].replace(a.old, a.new, 1))
            for cmd in a.pre:
                subprocess.run(cmd, cwd=root, env=env, check=True, capture_output=True)
            code, out, dt = run_limited(kill, root, env, limit_s)
        finally:
            for f, text in saved.items():
                (root / f).write_text(text)
            marker.unlink(missing_ok=True)
        if code is None:
            verdict = "TIMEOUT"
            if not timeout_counts:
                survived += 1
        else:
            verdict = "KILLED" if code != 0 else "SURVIVED"
            if verdict == "SURVIVED":
                survived += 1
        tail = [l for l in out.splitlines() if l.strip()][-3:]
        lines.append(f"{verdict:8} {a.id:6} {dt:6.1f}s  {a.why}")
        for t in tail:
            lines.append(f"           | {scrub(t, root, build)[:160]}")
        print(lines[-1 - len(tail)], flush=True)
    for s in subjects:
        assert sha(root / s) == recorded[s], f"{s} was not restored"
    total = len([a for a in arms if not only or a.id in only])
    lines.append("")
    timeouts = sum(1 for l in lines if l.startswith("TIMEOUT "))
    lines.append(f"{total - survived}/{total} killed, {survived} survived" +
                 (f" ({timeouts} by timing out, counted as killed)" if timeouts and timeout_counts
                  else f" (including {timeouts} that timed out)" if timeouts else ""))
    if not only:
        results.write_text("\n".join(lines) + "\n")
    print(lines[-1])
    sys.exit(1 if survived else 0)
