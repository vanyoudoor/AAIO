#!/usr/bin/env python3
"""regress.py [--keep] [case …] — end-to-end acceptance suite on the new layout.

Covers four groups:

  · **Runtime side** (group c): basic loop, kill mid-request, upstream down, concurrency,
    inter-instance messaging, timeout, auto-archiving… Runs on the default pi adapter,
    where `adapters/pi/fake-pi.py` plays a scripted model via `fake/replies.json` and runs
    real bash commands;
  · **Group d** (d1–d6): dynamic per-group concurrency slots & "no slot", hop budget
    (including `budget: 0`, persistent balance, live delivery), four `to:` forms across the
    registry tree, backoff and backlog notices;
  · **Black-box adapters** (groups e/h/p/y): `adapters/claude` (stream-json translation,
    `--resume`, new id on session collision), `adapters/codex` (translation, thread tracking,
    resume), `adapters/pi` (translation, session id follows ③), `adapters/agy` (translation,
    inbox read body injection, `--conversation` continuation);
  · **Ops actions** (group g): `ops.py stop` (interrupt a turn, set message budget to 0),
    `ops.py fresh` (switch conversation on next wake), `recruit --upgrade` / `--switch`.

How it runs: each case runs `init` into its own temp global dir and `recruit`s the instances
it needs. Every adapter CLI is swapped via env vars (`AAIO_TEST_PI_CMD`, etc., so zero real model
requests are made) and one backoff unit is set to 0 s. Instance scripts come from `runtime/`
and `adapter/<name>/` (copied by recruit): `runtime/run.py` manages waking and logging,
`adapter/run.py` invokes the CLI and translates events, and `deliver.py` delivers messages —
exercising the real end-to-end path.

    ./dev/tests/regress.py             # all cases
    ./dev/tests/regress.py --keep      # keep temp artifacts regardless of pass/fail
    ./dev/tests/regress.py c1 d2       # run selected cases only

Prints PASS / FAIL per case; exit code = number of failures; artifacts are always kept on failure.
"""
import fcntl
import gzip
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

# Test from the "outside the namespace" viewpoint; when an instance itself runs tests inside
# its PID namespace this env var is set, making ops.py delegate stop to watch — not what we want here.
os.environ.pop("AAIO_IN_NAMESPACE", None)

# ── Knobs ────────────────────────────────────────────────────────────

def _repo_root(start: Path) -> Path:
    """Walk up to the repo root (the level with `instance/init.py`): works from the release's `dev/` too."""
    for p in (start, *start.parents):
        if (p / "instance" / "init.py").is_file():
            return p
    return start


REPO = _repo_root(Path(__file__).resolve().parent)
PY = sys.executable
INIT = REPO / "instance" / "init.py"
RECRUIT = REPO / "instance" / "recruit.py"
FAKE_CLAUDE = REPO / "adapters" / "claude" / "fake-claude.py"   # stand-in for real claude (group e)
FAKE_CODEX = REPO / "adapters" / "codex" / "fake-codex.py"      # stand-in for real codex (group h)
FAKE_PI = REPO / "adapters" / "pi" / "fake-pi.py"               # stand-in for real pi (group p)
FAKE_AGY = REPO / "adapters" / "agy" / "fake-agy.py"            # stand-in for real agy (group y)
WORK = REPO / ".regress"            # temp working dir for each run (removed on pass unless --keep)
RETRY_SECONDS = "0"                 # backoff unit = 0 s: retries become due immediately
STEP_TIMEOUT = 120                  # max seconds for a single runtime invocation
WAIT_TIMEOUT = 20                   # max seconds to wait for a file-system change
POLL = 0.05                         # polling interval, seconds
BUDGET_NAME = "local/budget"

PASS, FAIL = "PASS", "FAIL"


# ── Helpers ──────────────────────────────────────────────────────────

def say(text: str) -> None:
    print(text, flush=True)


def run(cmd: list) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=STEP_TIMEOUT)
    if result.returncode != 0:
        raise AssertionError(f"{' '.join(str(c) for c in cmd)} failed: "
                             f"{(result.stderr or result.stdout).strip()[:400]}")
    return result


def setup(root: Path, tree: list) -> dict:
    """Create a temp global dir and recruit the requested instances; adapters use fake stubs."""
    home = root / "home"
    home.mkdir(parents=True)
    run([PY, str(INIT), "--home", str(home), "--bin", str(root / "bin")])   # install entries into temp dir, never touch ~/.local/bin
    insts = {}
    for spec in tree:
        path = root / "inst" / spec["name"]
        path.parent.mkdir(parents=True, exist_ok=True)
        extra = []
        for key in ("role", "group", "parent", "adapter"):
            if spec.get(key):
                extra += [f"--{key}", spec[key]]
        run([PY, str(RECRUIT), str(path), "--home", str(home)] + extra)
        insts[spec["name"]] = path / ".aaio"        # instance files live under .aaio/
    return {"home": home, "insts": insts}


def env() -> dict:
    return dict(os.environ, AAIO_TEST_RETRY_SECONDS=RETRY_SECONDS,
                AAIO_TEST_NO_POKE="1",                              # do not auto-wake after delivery: regression steps manually
                AAIO_TEST_CLAUDE_CMD=f"{PY} {FAKE_CLAUDE}",        # read only by claude adapter
                AAIO_TEST_CODEX_CMD=f"{PY} {FAKE_CODEX}",          # read only by codex adapter
                AAIO_TEST_PI_CMD=f"{PY} {FAKE_PI}",                # read only by pi adapter
                AAIO_TEST_AGY_CMD=f"{PY} {FAKE_AGY}")              # read only by agy adapter


def run_step(inst: Path) -> None:
    subprocess.run([PY, str(inst / "runtime" / "run.py"), str(inst)], env=env(),
                   capture_output=True, timeout=STEP_TIMEOUT)


def start_step(inst: Path) -> subprocess.Popen:
    return subprocess.Popen([PY, str(inst / "runtime" / "run.py"), str(inst)], env=env(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def run_deliver(inst: Path) -> str:
    result = subprocess.run([PY, str(inst / "runtime" / "deliver.py"), str(inst)],
                            stdin=subprocess.DEVNULL,   # deliver may read stdin: do not let it wait on our terminal
                            capture_output=True, text=True, timeout=STEP_TIMEOUT)
    return result.stdout.strip()


def write_script(inst: Path, replies: list, default: dict | None = None) -> None:
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "replies.json").write_text(
        json.dumps({"replies": replies, "default": default or {"text": "(script used up)"}},
                   ensure_ascii=False), encoding="utf-8")


def events(inst: Path) -> list:
    db = inst / "local" / "events.db"
    if not db.is_file():
        return []
    try:
        sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    except OSError:
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        out = []
        for seq, ts, type_, blob in conn.execute(
                "SELECT seq, ts, type, payload FROM events WHERE session_id=? ORDER BY seq", (sid,)):
            out.append({"seq": seq, "ts": ts, "type": type_, "payload": json.loads(gzip.decompress(blob))})
        return out
    finally:
        conn.close()


def of_type(evs: list, type_: str) -> list:
    return [e for e in evs if e["type"] == type_]


def texts_of(event: dict) -> str:
    return "".join(b.get("text", "") for b in event["payload"].get("blocks", [])
                   if b.get("kind") == "text")


def inbox(inst: Path) -> list:
    return sorted(p.name for p in (inst / "inbox").iterdir()
                  if p.is_file() and not p.name.startswith("."))


def wait_for(what: str, pred, timeout: float = WAIT_TIMEOUT) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(POLL)
    raise AssertionError(f"timed out waiting for: {what}")


def outbox_message(inst: Path, name: str, body: str) -> None:
    (inst / "outbox").mkdir(exist_ok=True)
    (inst / "outbox" / name).write_text(body, encoding="utf-8")


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def budget_of(path: Path) -> str:
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:10]:
        if line.startswith("budget:"):
            return line.split(":", 1)[1].strip()
    return ""


# ── Core runtime cases (new layout) ──────────────────────────────────

def c1_basic(ctx) -> None:
    """1. Basic loop: wake → tool → reply → message moved to read/ → next heartbeat does nothing."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "move inbox message to read/", "command": "mv .aaio/inbox/0001.md .aaio/inbox/read/ && echo received", "timeout": 10}}]},
        {"text": "Done."},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    assert inbox(inst) == [], f"inbox not empty: {inbox(inst)}"
    assert (inst / "inbox" / "read" / "0001.md").is_file(), "message was not moved to read/"
    assert len(of_type(evs, "assistant_message")) == 2, "expected one tool round-trip + one closing reply"
    assert len(of_type(evs, "tool_result")) == 1, "expected exactly one tool_result"
    run_step(inst)
    assert len(of_type(events(inst), "assistant_message")) == 2, "second heartbeat sent another request"


def c3_kill_during_request(ctx) -> None:
    """3. SIGKILL mid-request: next heartbeat retries, with no partial event left in the log."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"text": "A very long first reply streamed slowly enough to be interrupted.", "hang": 15},
        {"tool_calls": [{"name": "bash", "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/", "timeout": 10}}]},
        {"text": "Reply after retry."},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    proc = start_step(inst)
    wait_for("fake model starts first reply", lambda: (inst / "fake" / "seq").exists())
    proc.kill()
    proc.wait(timeout=STEP_TIMEOUT)
    assert not of_type(events(inst), "assistant_message"), "killed too late: interrupted turn already logged"
    run_step(inst)
    evs = events(inst)
    assert "A very long first reply" not in json.dumps(evs, ensure_ascii=False), "interrupted turn left partial content"
    assistants = of_type(evs, "assistant_message")
    assert len(assistants) == 2, f"expected one tool round-trip + closing reply after retry, got {len(assistants)}"
    assert texts_of(assistants[-1]) == "Reply after retry.", "retry did not reach the 3rd scripted reply"


def c6_upstream_down(ctx) -> None:
    """6. Upstream down: error logged, retried when due, stops when backoff is exhausted; a new message recovers it."""
    inst = ctx["insts"]["a"]
    error = {"error": {"class": "transient", "message": "fake adapter: simulated upstream 500", "status": 500}}
    write_script(inst, [dict(error) for _ in range(6)] + [
        {"tool_calls": [{"name": "bash", "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/", "timeout": 10}}]},
        {"text": "Recovered."},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    for _ in range(7):
        run_step(inst)
    assert len(of_type(events(inst), "error")) == 6, "expected 6 error events (backoff table exhausted)"
    assert (inst / "STALLED.md").is_file(), "STALLED.md not written after backoff exhausted"
    note = inst / "inbox" / "ERROR.md"
    assert note.is_file(), "ERROR.md not written for the model after failure"
    text = note.read_text(encoding="utf-8")
    assert text.startswith("from: @system\nbudget: 0\n"), f"expected budget:0 notice from @system: {text[:50]!r}"
    assert "transient" in text and "upstream 500" in text, "ERROR.md did not state why it failed"
    (inst / "inbox" / "0002.md").write_text("new message\n", encoding="utf-8")
    run_step(inst)
    assert inbox(inst) == [], f"inbox not empty after recovery: {inbox(inst)}"
    assert not (inst / "STALLED.md").exists(), "STALLED.md not removed after recovery"


def c7_two_steps(ctx) -> None:
    """7. Concurrency: starting two runtime steps at once lets only one run."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "move inbox message to read/", "command": "mv .aaio/inbox/0001.md .aaio/inbox/read/", "timeout": 10}}],
         "stream_delay": 0.05},
        {"text": "Done."},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    first, second = start_step(inst), start_step(inst)
    first.wait(timeout=STEP_TIMEOUT)
    second.wait(timeout=STEP_TIMEOUT)
    evs = events(inst)
    assert len(of_type(evs, "assistant_message")) == 2, "both steps ran"
    assert len(of_type(evs, "tool_result")) == 1, "tool ran twice"


def c8_two_instances(ctx) -> None:
    """8. Inter-instance messaging: worker sends to manager (`to: .`), manager replies."""
    boss, worker = ctx["insts"]["boss"], ctx["insts"]["worker"]
    write_script(worker, [
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/;"
                                               " printf 'to: .\\n\\nDone on my side.\\n' > .aaio/outbox/report.md",
                                   "timeout": 10}}]},
        {"text": "Reported up."},
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/", "timeout": 10}}]},
        {"text": "Got boss's reply."},
    ])
    write_script(boss, [
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/;"
                                               " printf 'to: worker\\n\\nGot it, carry on.\\n' > .aaio/outbox/ack.md",
                                   "timeout": 10}}]},
        {"text": "Replied."},
    ])
    # Send via the observer backend (full budget: human-initiated chains get full budget) —
    # otherwise the chain stops after hop 1 by design (messages without budget default to 1).
    # `wake=False`: this test steps through `run_step` manually; do not let the observer's auto-poke race ahead.
    observer_data = load_module(REPO / "observer" / "observer_data.py", "observer_data_under_test")
    observer_data.Backend(ctx["home"]).send("worker", "do this", wake=False)
    run_step(worker)                                   # worker runs → to: . → delivered to boss
    assert inbox(boss), "boss did not receive worker's report"
    run_step(boss)                                     # boss reads → replies to worker
    assert inbox(worker), "worker did not receive reply"
    run_step(worker)                                   # worker moves reply to read/
    done = worker / "inbox" / "read"
    assert any("from: boss" in p.read_text(encoding="utf-8", errors="replace")
               for p in done.iterdir()), "no reply from boss in worker's read/"


# ── Group d ──────────────────────────────────────────────────────────

def d1_slots(ctx) -> None:
    """Concurrency locks: when all slots are taken ("no slot"), ③ acquires the lock before touching books, leaving **no trace**; runs once released."""
    home, boss, worker = ctx["home"], ctx["insts"]["boss"], ctx["insts"]["worker"]

    locks = load_module(home / "get_lock.py", "get_lock_under_test")
    assert locks.group_of(worker) == "boss", "worker's group should be its manager"

    held = []                                           # hold every slot lock so nobody can get one
    for path in sorted((home / "slots").glob("*.lock")):
        f = open(path, "a+")
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(f)
    write_script(worker, [{"text": "This should never appear."}])
    (worker / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    (worker / "local" / "fresh").write_text("", encoding="utf-8")     # fresh requested while queued must not be consumed
    for _ in range(2):                                  # two ticks with no slot: no attempt counted, no backoff
        run_step(worker)
        status = json.loads((worker / "local" / "status.json").read_text(encoding="utf-8"))
        assert status["state"] == "busy", f"expected busy when lock unavailable, got {status['state']}"
        assert not events(worker), f"no events should be logged when no slot: {[e['type'] for e in events(worker)]}"
    assert not (worker / "local" / "budget").exists(), "should not write turn budget when no slot"
    assert (worker / "local" / "fresh").exists(), "should not consume fresh marker when no slot"
    assert inbox(worker), "inbox messages should remain untouched when no slot"

    for f in held:                                      # release locks
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()
    (worker / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    write_script(worker, [{"tool_calls": [{"name": "bash",
                                               "input": {"description": "move inbox messages to read/", "command": "mv .aaio/inbox/*.md .aaio/inbox/read/",
                                                         "timeout": 10}}]},
                          {"text": "Finished once lock was released."}])
    run_step(worker)
    assert of_type(events(worker), "assistant_message"), "should run once locks are released"
    wakes = [e for e in of_type(events(worker), "user_message") if "files" in e["payload"]]
    assert len(wakes) == 1, f"expected one wake even after queuing, got {len(wakes)}"
    assert wakes[0]["payload"].get("attempt") == 0, f"queuing must not count as an attempt: {wakes[0]['payload']}"
    assert not (worker / "local" / "fresh").exists(), "fresh marker should be consumed on actual wake"


def d2_budget(ctx) -> None:
    """Hop budget: consecutive sends decrement by 1, explicit smaller budget is capped, budget: 0 delivers without waking."""
    boss, worker = ctx["insts"]["boss"], ctx["insts"]["worker"]
    (boss / BUDGET_NAME).parent.mkdir(parents=True, exist_ok=True)
    (boss / BUDGET_NAME).write_text("6\n", encoding="utf-8")
    for i in (1, 2, 3):
        outbox_message(boss, f"m{i}.md", f"to: worker\n\nmessage {i}\n")
    outbox_message(boss, "m4.md", "to: worker\nbudget: 1\n\nsmaller\n")
    outbox_message(boss, "quiet.md", "to: worker\nbudget: 0\n\njust FYI\n")
    run_deliver(boss)
    got = {p.name.split("-")[-1]: p for p in (worker / "inbox").iterdir()}
    assert budget_of(got["m1.md"]) == "5", f"expected m1 budget 5, got {budget_of(got['m1.md'])}"
    assert budget_of(got["m2.md"]) == "4", f"expected m2 budget 4, got {budget_of(got['m2.md'])}"
    assert budget_of(got["m3.md"]) == "3", f"expected m3 budget 3, got {budget_of(got['m3.md'])}"
    assert budget_of(got["m4.md"]) == "1", "explicit smaller budget must not be lowered further"
    assert budget_of(got["quiet.md"]) == "0", "budget: 0 must be preserved as-is"

    # A budget: 0 message does not count as wakeable work: if it is all that remains in inbox, step does nothing
    (worker / "inbox" / "read").mkdir(parents=True, exist_ok=True)
    for path in list((worker / "inbox").iterdir()):
        if path.is_file() and budget_of(path) != "0":           # keep only the FYI note
            path.rename(worker / "inbox" / "read" / path.name)
    write_script(worker, [{"text": "This should never appear."}])
    before = len(events(worker))
    run_step(worker)
    after = events(worker)
    assert len(after) == before, f"should not wake when only budget: 0 remains (added {len(after) - before} events)"
    kept = [p for p in (worker / "inbox").iterdir() if p.is_file()]
    assert len(kept) == 1 and budget_of(kept[0]) == "0", \
        f"only the FYI note should remain: {[p.name for p in kept]}"


def d6_persistent_budget(ctx) -> None:
    """Across real wakes, a low-budget arrival cannot lower the balance, and a high-budget message left in inbox is credited only once."""
    boss, worker = ctx["insts"]["boss"], ctx["insts"]["worker"]
    (boss / "inbox" / "first.md").write_text("budget: 10\n\nhigh-budget mail\n", encoding="utf-8")
    write_script(boss, [{"text": "First turn: leave it unread in inbox."}])
    outbox_message(boss, "one.md", "to: worker\n\nfirst send\n")
    run_step(boss)
    assert len(of_type(events(boss), "user_message")) == 1
    assert (boss / "inbox" / "first.md").exists()
    (boss / "inbox" / "low.md").write_text("budget: 1\n\nlow-budget mail\n", encoding="utf-8")
    outbox_message(boss, "two.md", "to: worker\n\nsecond send\n")
    run_step(boss)
    assert len(of_type(events(boss), "user_message")) == 2
    got = {p.name.split("-")[-1]: p for p in (worker / "inbox").iterdir() if p.is_file()}
    assert [budget_of(got[n]) for n in ("one.md", "two.md")] == ["9", "8"]
    with sqlite3.connect(worker / "local" / "budget.db") as conn:
        assert conn.execute("SELECT value FROM balance WHERE id=1").fetchone() == ("9",), "credited on arrival without waking worker"


def d5_live_deliver(ctx) -> None:
    """Live delivery: messages written mid-turn are delivered before the turn finishes; per-send decrements span the whole turn."""
    boss, worker = ctx["insts"]["boss"], ctx["insts"]["worker"]
    write_script(boss, [
        {"tool_calls": [{"name": "bash",
                         "input": {"description": "assign work, then keep working", "command":
                                   "mv .aaio/inbox/*.md .aaio/inbox/read/;"
                                   " printf 'to: worker\\ntype: goal\\n\\nDo this first.\\n' > .aaio/outbox/goal.md;"
                                   " sleep 20;"            # fake adapter reuses call id: keep both writes in one tool call
                                   " printf 'to: worker\\n\\nOne more note.\\n' > .aaio/outbox/more.md",
                                   "timeout": 60}}]},
        {"text": "Assigned."},
    ])
    (boss / "inbox" / "0001.md").write_text("budget: 5\n\nassign work to worker\n", encoding="utf-8")
    proc = start_step(boss)
    try:
        # Previously delivery waited until the whole turn ended (20 s sleep); now it arrives within seconds
        wait_for("mid-turn goal delivered to worker immediately", lambda: any(n.endswith("goal.md") for n in inbox(worker)),
                 timeout=10)
        assert proc.poll() is None and not of_type(events(boss), "tool_result"), \
            "boss's tool should still be running when goal arrives"
    finally:
        proc.wait(timeout=STEP_TIMEOUT)
    got = {p.name.split("-")[-1]: p for p in (worker / "inbox").iterdir() if p.is_file()}
    assert set(got) == {"goal.md", "more.md"}, f"worker should receive both messages: {sorted(got)}"
    assert budget_of(got["goal.md"]) == "4", f"expected 1st message budget 4, got {budget_of(got['goal.md'])}"
    assert budget_of(got["more.md"]) == "3", f"expected 2nd message (separate delivery) budget 3, got {budget_of(got['more.md'])}"
    assert not [p for p in (boss / "outbox").iterdir() if p.is_file()], "boss's outbox should be empty"


def d3_addressing(ctx) -> None:
    """All four `to:` forms resolve across the registry tree; unresolved targets report an error and keep the original."""
    root = ctx["home"]
    a, a1 = ctx["insts"]["managerA"], ctx["insts"]["workerA1"]
    b, b1 = ctx["insts"]["managerB"], ctx["insts"]["workerB1"]
    c = ctx["insts"]["managerC"]

    cases = [(a, "workerA1", a1, "relative name"),
             (a, "managerB/workerB1", b1, "multi-segment downward path"),
             (b1, ".", b, "`.` = parent manager"),
             (b1, "/managerC", c, "`/` from root"),
             (b, "../workerA1", a1, "`..` one level up")]
    for sender, to, want, why in cases:
        outbox_message(sender, "msg.md", f"to: {to}\n\nhello\n")
        report = run_deliver(sender)
        assert '"report": null' in report, f"{why} ({to}) delivery failed: {report}"
        assert (want / "inbox").glob("*.md"), f"{why}: {want.name} did not receive message"
        for path in (want / "inbox").glob("*-msg.md"):
            path.unlink()                               # clean up before next case

    outbox_message(b, "bad.md", "to: /managerA/managerC\n\nhello\n")
    report = run_deliver(b)
    assert "not delivered" in report, "unresolved target should report an error"
    assert (b / "outbox" / "bad.md").is_file(), "undelivered message should stay in outbox"

    for who in ("@user", "@system", "user"):        # @ prefix = non-instance; bare reserved words too
        outbox_message(b, "to-none.md", f"to: {who}\n\nhello\n")
        report = run_deliver(b)
        assert "@ names are not instances; messages cannot be delivered to them." in report, f"sending to {who} should report @-name error: {report}"
        assert (b / "outbox" / "to-none.md").is_file(), f"original message to {who} should stay in outbox"
        (b / "outbox" / "to-none.md").unlink()


def d4_backlog(ctx) -> None:
    """When backoff is exhausted, a worker reports a backlog to `to: .`; a top-level manager (with a registry) does not."""
    boss, worker = ctx["insts"]["boss"], ctx["insts"]["worker"]
    write_script(worker, [{"error": {"class": "transient", "message": "fake adapter: simulated upstream 500"}}] * 10)
    (worker / "inbox" / "0001.md").write_text("do this\n", encoding="utf-8")
    for _ in range(8):
        run_step(worker)
    status = json.loads((worker / "local" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "stalled", f"expected stalled, got {status['state']}"
    assert len(of_type(events(worker), "error")) == 6, "expected exactly 6 error events"
    assert "errors in a row" in (worker / "STALLED.md").read_text(encoding="utf-8"), "STALLED.md should mention consecutive errors"
    reports = [p for p in (boss / "inbox").iterdir() if "backlog" in p.name]
    assert reports, "manager did not receive backlog report"
    body = reports[0].read_text(encoding="utf-8")
    assert body.startswith("from: worker\n"), f"report should be from worker: {body[:60]}"
    assert "budget: 1" in body, "backlog report should carry budget: 1"

    write_script(boss, [{"error": {"class": "transient", "message": "fake adapter: simulated upstream 500"}}] * 10)
    (boss / "inbox" / "0001.md").write_text("boss task\n", encoding="utf-8")
    for _ in range(8):
        run_step(boss)
    assert json.loads((boss / "local" / "status.json").read_text(encoding="utf-8"))["state"] == "stalled"
    assert not [p for p in (boss / "outbox").iterdir() if "backlog" in p.name], \
        "top-level manager has nobody above it and should not send a backlog report"


# ── Group e: claude adapter (black box, owns its own tools) ────

def write_claude_script(inst: Path, lines: list) -> None:
    """Fake claude script: one stream-json event per line; `{"__action": …}` simulates tool side effects."""
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "claude.jsonl").write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")


def e6_claude_two_segments(ctx) -> None:
    """e6. Two segments and two result lines in one claude call (model launches a built-in background task,
    claude waits for it to finish, then lets the model speak again): each segment's final reply gets its own
    usage, with the three counts as the claude adapter defines them.

    Numbers are taken from a real `claude -p` run: segment 1 had two requests (19944, 20226), and `result`
    reports their summed input.
    """
    inst = ctx["insts"]["a"]

    def usage(new, wrote, read, out):
        return {"input_tokens": new, "cache_creation_input_tokens": wrote,
                "cache_read_input_tokens": read, "output_tokens": out}

    write_claude_script(inst, [
        {"type": "system", "subtype": "init", "session_id": "x"},
        {"type": "assistant", "message": {"usage": usage(2, 8549, 11393, 16), "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash",
             "input": {"command": "sleep 15", "run_in_background": True}}]}},
        {"__action": "move_inbox"},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1",
             "content": [{"type": "text", "text": "Command running in background"}]}]}},
        {"type": "assistant", "message": {"usage": usage(2, 282, 19942, 5),
                                          "content": [{"type": "text", "text": "Started."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Started.",
         "usage": usage(4, 8831, 31335, 111)},
        {"type": "system", "subtype": "task_notification"},
        {"type": "assistant", "message": {"usage": usage(4, 426, 20224, 3),
                                          "content": [{"type": "text", "text": "Background task finished."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Background task finished.",
         "usage": usage(4, 426, 20224, 27)},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    assert not of_type(evs, "error"), f"two result lines are not an error: {of_type(evs, 'error')}"
    replies = of_type(evs, "assistant_message")
    assert len(replies) == 3, f"expected all 3 replies, got {len(replies)}"
    assert replies[0]["payload"].get("usage") == {"prompt_tokens": 19944}, \
        f"tool-call reply is not segment's last: attach only its own request's input; got {replies[0]['payload'].get('usage')}"
    got = replies[1]["payload"].get("usage")
    assert got == {"prompt_tokens": 20226, "completion_tokens": 111, "total_tokens": 40281}, \
        f"segment 1: anchor = last request's input (not sum of both), total = real segment cost; got {got}"
    got = replies[2]["payload"].get("usage")
    assert got == {"prompt_tokens": 20654, "completion_tokens": 27, "total_tokens": 20681}, \
        f"segment 2 counted independently; got {got}"
    order = [e["type"] for e in evs if e["type"] in ("assistant_message", "tool_result")]
    assert order == ["assistant_message", "tool_result", "assistant_message", "assistant_message"], order


def e9_claude_subagent(ctx) -> None:
    """e9. Claude spawns a subagent: child lines (with `parent_tool_use_id`) stay out of the log,
    leaving only start/finish `user_note` (kind: subagent), keeping the context anchor on the main line,
    and touching `local/subagent.beat` while the subagent works."""
    inst = ctx["insts"]["a"]

    def usage(read):
        return {"input_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": read,
                "output_tokens": 5}

    sub = "toolu_A"
    write_claude_script(inst, [
        {"type": "system", "subtype": "init", "session_id": "x"},
        {"type": "assistant", "message": {"usage": usage(20000), "content": [
            {"type": "tool_use", "id": sub, "name": "Agent", "input": {"description": "Fetch papers"}}]}},
        {"type": "system", "subtype": "task_started", "task_id": "a9", "task_type": "local_agent",
         "description": "Fetch papers", "subagent_type": "general-purpose", "session_id": "x"},
        {"__action": "move_inbox"},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": sub, "content": "Async agent launched"}]}},
        {"type": "assistant", "message": {"usage": usage(21000),
                                          "content": [{"type": "text", "text": "Dispatched"}]}},
        {"type": "assistant", "parent_tool_use_id": sub, "message": {"usage": usage(7000), "content": [
            {"type": "tool_use", "id": "toolu_s1", "name": "Read",
             "input": {"file_path": "inbox/0001.md"}}]}},
        {"type": "user", "parent_tool_use_id": sub, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_s1", "content": "hello"}]}},
        {"type": "assistant", "parent_tool_use_id": sub, "message": {"usage": usage(7600),
                                          "content": [{"type": "text", "text": "Text but no PDFs"}]}},
        {"__action": "pause"},
        {"type": "system", "subtype": "task_notification", "task_id": "a9", "status": "completed",
         "usage": {"tool_uses": 1, "duration_ms": 5000}, "session_id": "x"},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Dispatched",
         "usage": usage(41000)},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    with start_step(inst) as proc:
        try:
            # while the subagent runs, the main reply is already in the log (no held-reply preview)
            wait_for("main reply stored during background work",
                     lambda: (inst / "local/subagent.beat").exists()
                     and any(b.get("text") == "Dispatched" for e in of_type(events(inst), "assistant_message")
                             for b in e["payload"]["blocks"]))
            assert proc.poll() is None
            assert len(of_type(events(inst), "user_note")) == 1
            assert not (inst / "response.part").exists()
        finally:
            (inst / "fake/continue").touch()
            proc.wait(timeout=STEP_TIMEOUT)
    assert not (inst / "response.part").exists()
    evs = events(inst)
    assert not of_type(evs, "error"), f"unexpected error: {of_type(evs, 'error')}"
    texts = [b.get("text") for e in of_type(evs, "assistant_message") for b in e["payload"]["blocks"]]
    assert texts.count("Dispatched") == 1, texts
    assert "Text but no PDFs" not in texts, f"subagent text leaked into main log: {texts}"
    calls = [b.get("name") for e in of_type(evs, "assistant_message") for b in e["payload"]["blocks"]
             if b.get("kind") == "tool_use"]
    assert calls == ["Agent"], f"only the main-line tool call should appear: {calls}"
    notes = [e["payload"] for e in of_type(evs, "user_note") if e["payload"].get("kind") == "subagent"]
    assert [n["task"] for n in notes] == ["a9", "a9"], notes
    assert notes[0]["text"].startswith("Subagent started: Fetch papers"), notes[0]
    assert notes[1]["text"].startswith("Subagent finished: Fetch papers (completed, 5 s, tools ×1)"), notes[1]
    last = of_type(evs, "assistant_message")[-1]["payload"]
    assert last.get("usage", {}).get("prompt_tokens") == 21001, f"anchor should stay on main line: {last.get('usage')}"
    assert (inst / "local" / "subagent.beat").is_file(), "subagent.beat should be refreshed while subagent runs"


def e7_claude_usage_limit(ctx) -> None:
    """e7. Claude hits a usage limit: adapter leaves a hold note (`local/hold`), ③ skips calling it
    until the reset time, then calls once when due.

    Acceptance for A2: fake stub emits a rate-limit error with reset time; every tick before the
    reset skips the adapter, and once due it invokes once.
    """
    inst = ctx["insts"]["a"]
    resets = int(time.time()) + 3600
    write_claude_script(inst, [
        {"type": "system", "subtype": "init", "session_id": "x"},
        {"nth": 1, "type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": resets,
            "unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": resets}}}},
        {"nth": 1, "type": "result", "subtype": "success", "is_error": True,
         "result": "You've hit your session limit · resets 6pm (America/New_York)"},
        {"nth": 2, "__action": "move_inbox"},
        {"nth": 2, "type": "assistant", "message": {"content": [{"type": "text", "text": "Resumed and finished."}]}},
        {"nth": 2, "type": "result", "subtype": "success", "is_error": False, "result": "Resumed and finished."},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    hold = json.loads((inst / "local" / "hold").read_text(encoding="utf-8"))
    assert abs(hold["until"] - (resets + 120)) < 1, f"hold should store reset time + margin: {hold}"
    errors = of_type(events(inst), "error")
    assert len(errors) == 1 and "usage limit" in errors[0]["payload"]["message"], errors
    seen = len(events(inst))
    first = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))
    assert first["state"] == "hold" and abs(first["until"] - hold["until"]) < 1, \
        f"status should immediately show hold, not error: {first}"

    for _ in range(3):                                  # before reset: skip adapter, leave log untouched
        run_step(inst)
    assert len(claude_argv(inst)) == 1, f"should not invoke claude before reset time: {len(claude_argv(inst))} calls"
    assert len(events(inst)) == seen, "should not write events while on hold"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "hold" and abs(status["until"] - hold["until"]) < 1, status
    assert "usage limit" in status.get("reason", ""), status

    (inst / "local" / "hold").write_text(               # move reset time into the past = due now
        json.dumps({"until": time.time() - 1, "reason": "x"}), encoding="utf-8")
    run_step(inst)
    argv = claude_argv(inst)
    assert len(argv) == 2 and "--resume" in argv[1], f"should resume the same session once due: {argv}"
    assert not (inst / "local" / "hold").exists(), "expired hold note should be removed"
    assert of_type(events(inst), "assistant_message"), "post-hold turn should succeed"
    assert len([e for e in of_type(events(inst), "user_message") if "files" in e["payload"]]) == 1, \
        "post-hold retry should not write another wake event"


def e8_read_away_then_failed(ctx) -> None:
    """e8. Message moved away first, then the turn fails: still retried — completion is judged by the log, not inbox.

    Models follow the rule "archive after reading, then work"; if the turn then fails, only the non-waking
    ERROR.md remains in inbox. Previously this looked idle and silently dropped the task.
    """
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [
        {"nth": 1, "__action": "move_inbox"},
        {"nth": 1, "__action": "stderr", "text": "boom"},
        {"nth": 1, "__action": "exit", "code": 1},
        {"nth": 2, "type": "assistant", "message": {"content": [{"type": "text", "text": "Resumed and finished."}]}},
        {"nth": 2, "type": "result", "subtype": "success", "is_error": False, "result": "Resumed and finished."},
    ])
    (inst / "inbox" / "0001.md").write_text("long-running task\n", encoding="utf-8")
    run_step(inst)
    assert of_type(events(inst), "error"), "first turn should log an error"
    assert (inst / "inbox" / "read" / "0001.md").is_file(), "message should already be moved to read/"
    assert inbox(inst) == ["ERROR.md"], f"only ERROR.md should remain in inbox: {inbox(inst)}"
    run_step(inst)                                       # backoff step 1 = 0 s: retried immediately
    argv = claude_argv(inst)
    assert len(argv) == 2, f"failed turn should be retried once, got {len(argv)} claude calls"
    assert "--resume" in argv[1], "retry should continue the same session"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "ok", f"state should be ok after retry succeeds, got {status['state']}"
    run_step(inst)
    assert len(claude_argv(inst)) == 2, "should not call claude again after finishing"


def claude_argv(inst: Path) -> list:
    try:
        return (inst / "fake" / "claude.argv").read_text(encoding="utf-8").strip().splitlines()
    except OSError:
        return []


def e1_claude(ctx) -> None:
    """e1. Claude adapter: fake claude emits stream-json, ③ translates into the log; once inbox is handled, next tick stops."""
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [
        {"type": "system", "subtype": "init", "session_id": "x"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Checking inbox."}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash",
             "input": {"command": "mv .aaio/inbox/0001.md .aaio/inbox/read/"}}]}},
        {"__action": "move_inbox"},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "moved"}]}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Done.",
         "usage": {"input_tokens": 100, "cache_creation_input_tokens": 20,
                   "cache_read_input_tokens": 880, "output_tokens": 7}},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    assert len(of_type(evs, "assistant_message")) == 3, "all three assistant_message events should be translated"
    replies = of_type(evs, "assistant_message")
    assert "usage" not in replies[0]["payload"] and "usage" not in replies[1]["payload"], \
        "usage should attach only to the final reply"
    assert replies[-1]["payload"].get("usage") == {"prompt_tokens": 1000, "completion_tokens": 7,
                                                   "total_tokens": 1007}, \
        f"final reply should carry turn usage (input + both cache fields), got {replies[-1]['payload'].get('usage')}"
    results = of_type(evs, "tool_result")
    assert len(results) == 1 and results[0]["payload"]["name"] == "Bash", "tool_result did not recover tool name by id"
    assert inbox(inst) == [], f"message was not handled: {inbox(inst)}"
    assert "--session-id" in claude_argv(inst)[0], "first call should pass --session-id (new conversation)"
    run_step(inst)
    assert len(of_type(events(inst), "assistant_message")) == 3, "claude was invoked again despite empty inbox"


def e2_claude_resume(ctx) -> None:
    """e2. Claude adapter: when message is still unhandled, retry resumes the same session (--resume) instead of starting a new one."""
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Still looking."}]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    assert inbox(inst) == ["0001.md"], "fake claude did not move the message, so it should remain in inbox"
    run_step(inst)
    argv = claude_argv(inst)
    assert len(argv) == 2, f"expected 2 claude invocations, got {len(argv)}"
    assert "--session-id" in argv[0] and "--resume" in argv[1], "second call should use --resume (same session)"
    replies = of_type(events(inst), "assistant_message")
    assert len(replies) == 2, f"expected 1 reply per call (2 total), got {len(replies)}"
    assert all("usage" not in r["payload"] for r in replies), "should not fabricate usage when claude omits it"


def e3_claude_event_order(ctx) -> None:
    """e3. Claude: events stay in call → result order.

    The translator buffers a reply to attach final turn usage; buffering too long would let
    tool_result be logged **before** its tool_use — breaking observer pairing and reversing the
    order seen on subsequent turns.
    """
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Taking a look."}]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "cat 0001.md"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "hello"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done looking."}]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    kinds = [e["type"] for e in evs]
    assert kinds.count("tool_result") == 1, f"expected one tool_result: {kinds}"
    at = kinds.index("tool_result")
    calls = [b.get("id") for e in evs[:at] if e["type"] == "assistant_message"
             for b in e["payload"]["blocks"] if b.get("kind") == "tool_use"]
    assert calls == ["toolu_1"], f"tool_use must be logged before its tool_result: {kinds}"
    assert "assistant_message" in kinds[at + 1:], f"expected a reply after tool_result: {kinds}"


def e4_claude_mark_before_start(ctx) -> None:
    """e4. Claude: session mapping is recorded **before launching**.

    Even if the first call fails mid-way, `local/claude.session` already records the session id;
    the next tick uses `--resume` instead of colliding on `--session-id` with an existing session.
    """
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [{"__action": "stderr", "text": "connection reset"},
                               {"__action": "exit", "code": 1}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    mark = (inst / "local" / "claude.session").read_text(encoding="utf-8").split()
    assert len(mark) == 2 and mark[0] and mark[1], f"session mapping should be written before launch: {mark}"
    assert of_type(events(inst), "error"), "failed tick should log an error"
    run_step(inst)
    argv = claude_argv(inst)
    assert len(argv) == 2, f"expected 2 calls, got {len(argv)}"
    assert "--session-id" in argv[0] and "--resume" in argv[1], \
        f"tick after failure should use --resume rather than --session-id again: {argv}"


def e5_claude_session_taken(ctx) -> None:
    """e5. Claude: when `--session-id` reports "already in use", retry once with a fresh session id (fallback)."""
    inst = ctx["insts"]["a"]
    write_claude_script(inst, [
        {"__action": "stderr", "text": "Error: Session ID … is already in use.", "nth": 1},
        {"__action": "exit", "code": 1, "nth": 1},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Retried cleanly."}]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    argv = claude_argv(inst)
    assert len(argv) == 2, f"should retry with a new id on collision, got {len(argv)} calls"
    ids = [json.loads(a)[json.loads(a).index("--session-id") + 1] for a in argv]
    assert ids[0] != ids[1], f"replacement session id must be fresh: {ids}"
    replies = [b["text"] for r in of_type(events(inst), "assistant_message")
               for b in r["payload"]["blocks"]]
    assert replies == ["Retried cleanly."], f"retry reply should be logged normally: {replies}"


# ── Group g: ops actions ──────────────────────────────────────

def g1_ops_stop(ctx) -> None:
    """g1. ops stop: interrupt a turn — remove inflight and set the current batch's budget to 0."""
    inst = ctx["insts"]["worker"]
    (inst / "inbox" / "0001.md").write_text("do this\n", encoding="utf-8")
    step = load_module(REPO / "instance" / "runtime" / "run.py", "step_for_ops")
    log = step.Log(inst)
    log.append("user_message", {"text": "do this", "files": ["0001.md"]})
    log.conn.close()
    (inst / "local" / "inflight").write_text("1\n", encoding="utf-8")
    r = subprocess.run([PY, str(inst / "ops.py"), "stop"], capture_output=True, text=True, env=env())
    assert r.returncode == 0, r.stderr
    assert not (inst / "local" / "inflight").exists(), "inflight should be removed so next tick does not retry"
    assert "budget: 0" in (inst / "inbox" / "0001.md").read_text(encoding="utf-8"), \
        "current batch should be set to budget: 0 so next tick does not wake"


def g2_ops_fresh(ctx) -> None:
    """g2. ops fresh: next wake switches to a new conversation (session id changes and marker is consumed)."""
    inst = ctx["insts"]["a"]
    write_script(inst, [{"text": "Connected."}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    sid1 = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    r = subprocess.run([PY, str(inst / "ops.py"), "fresh"], capture_output=True, text=True, env=env())
    assert r.returncode == 0, r.stderr
    (inst / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    run_step(inst)
    sid2 = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    assert sid2 != sid1, f"expected a new session after fresh (still {sid1})"
    assert not (inst / "local" / "fresh").exists(), "fresh marker should be consumed"


def g4_upgrade_in_place(ctx) -> None:
    """g4. recruit --upgrade: after replacing old scripts with current ones, the next message continues in the **same conversation**."""
    home, inst = ctx["home"], ctx["insts"]["a"]
    write_script(inst, [{"text": "First turn."}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    sid1 = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    key = (inst / "local" / "key").read_text(encoding="utf-8")
    for rel in ("runtime/run.py", "adapter/run.py", "ops.py"):              # simulate an older version
        with open(inst / rel, "a", encoding="utf-8") as f:
            f.write("\n# line left by old version\n")
    (inst / "HANDOFF.md").write_text("Halfway done.\n", encoding="utf-8")
    r = subprocess.run([PY, str(RECRUIT), "--upgrade", str(inst.parent), "--home", str(home)],
                       capture_output=True, text=True, env=env())
    assert r.returncode == 0 and ": upgraded" in r.stdout, r.stdout + r.stderr
    for rel in ("runtime/run.py", "adapter/run.py", "ops.py"):
        assert "line left by old version" not in (inst / rel).read_text(encoding="utf-8"), f"{rel} was not upgraded"
    assert (inst / "HANDOFF.md").read_text(encoding="utf-8") == "Halfway done.\n", "docs must not be touched"
    assert (inst / "local" / "key").read_text(encoding="utf-8") == key, "startup key must not be touched"
    assert not (inst / "IDENTITY.md.new").exists(), "unchanged identity template should not create .new"
    write_script(inst, [{"text": "Continuing after upgrade."}])
    (inst / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    run_step(inst)
    assert (inst / "local" / "session").read_text(encoding="utf-8").strip() == sid1, "upgrade must not change conversation"
    assert len(of_type(events(inst), "assistant_message")) == 2, "post-upgrade turn should succeed"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")


def g3_ops_stop_midturn(ctx) -> None:
    """g3. Stop mid-turn: ③ is killed first (no error logged), state becomes stopped, next tick goes idle without retrying."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"text": "This turn is long enough to be interrupted mid-flight.", "hang": 15},
        {"tool_calls": [{"name": "bash", "input": {"description": "move inbox messages to read/",
                                                   "command": "mv .aaio/inbox/*.md .aaio/inbox/read/",
                                                   "timeout": 10}}]},
        {"text": "Only seen after retry."},
    ])
    (inst / "inbox" / "0001.md").write_text("do this\n", encoding="utf-8")
    proc = start_step(inst)
    wait_for("turn starts running", lambda: (inst / "fake" / "seq").exists())
    r = subprocess.run([PY, str(inst / "ops.py"), "stop"], capture_output=True, text=True, env=env())
    assert r.returncode == 0, r.stderr
    proc.wait(timeout=STEP_TIMEOUT)
    assert not of_type(events(inst), "error"), "stop should not leave an error (③ is killed first)"
    assert budget_of(inst / "inbox" / "0001.md") == "0", "batch should be set to budget: 0"
    state = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
    assert state == "stopped", f"state after stop should be stopped, got {state}"
    run_step(inst)                                  # next tick: batch is budget: 0 → idle, no retry
    state = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
    assert state == "idle", f"state on next tick after stop should be idle, got {state}"
    assert "Only seen after retry." not in json.dumps(events(inst), ensure_ascii=False), \
        "stopped turn must not be retried"


def set_block_timeout(home: Path, inst: Path, minutes: float) -> None:
    """Set `turn_timeout_minutes` on the instance's global config block (③ per-turn timeout)."""
    block = (inst / "local" / "config").read_text(encoding="utf-8").strip()
    lines = (home / "config.toml").read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        out.append(line)
        if block and line.strip() == f"[{block}]":
            out.append(f"turn_timeout_minutes = {minutes}")
    (home / "config.toml").write_text("\n".join(out) + "\n", encoding="utf-8")


def c9_turn_timeout(ctx) -> None:
    """9. Turn timeout: ③ kills the adapter when time is up, leaves a timeout ERROR.md for the model, and leaves no stray process."""
    inst = ctx["insts"]["a"]
    set_block_timeout(ctx["home"], inst, 0.02)          # ~1 s turn limit
    write_script(inst, [{"text": "This turn will time out.", "hang": 30}])
    (inst / "inbox" / "0001.md").write_text("do this\n", encoding="utf-8")
    run_step(inst)
    assert of_type(events(inst), "error"), "timeout should log an error"
    note = (inst / "inbox" / "ERROR.md").read_text(encoding="utf-8")
    assert "timeout" in note, f"ERROR.md should clearly mention timeout, got: {note!r}"
    assert not (inst / "local" / "adapter.pid").exists(), "adapter.pid should be cleaned up after timeout"



# ── Group h: codex adapter ────────────────────────────────────

def write_codex_script(inst: Path, lines: list) -> None:
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "codex.jsonl").write_text(
        "".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lines), encoding="utf-8")


def codex_argv(inst: Path) -> list:
    try:
        return [json.loads(l) for l in (inst / "fake" / "codex.argv").read_text(encoding="utf-8").splitlines() if l]
    except OSError:
        return []


def codex_mark(inst: Path) -> list:
    return (inst / "local" / "codex.session").read_text(encoding="utf-8").splitlines()


CODEX_OK = [
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "unknown key in config"}},
    {"type": "item.completed", "item": {"id": "item_1", "type": "reasoning", "text": "Checking inbox first"}},
    {"type": "item.started", "item": {"id": "item_2", "type": "command_execution",
                                      "command": "mv .aaio/inbox/*.md .aaio/inbox/read/",
                                      "aggregated_output": "", "exit_code": None, "status": "in_progress"}},
    {"__action": "move_inbox"},
    {"type": "item.completed", "item": {"id": "item_2", "type": "command_execution",
                                        "command": "mv .aaio/inbox/*.md .aaio/inbox/read/",
                                        "aggregated_output": "", "exit_code": 0, "status": "completed"}},
    {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "Done."}},
    {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 7}},
]


def h1_codex(ctx) -> None:
    """h1. Codex adapter: translates events (thinking / tool_use / tool_result / text + usage), records thread; next message resumes the same thread."""
    inst = ctx["insts"]["a"]
    write_codex_script(inst, CODEX_OK)
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    kinds = [e["type"] for e in evs]
    assert kinds == ["user_message", "assistant_message", "assistant_message", "tool_result", "assistant_message"], kinds
    blocks = [b for e in of_type(evs, "assistant_message") for b in e["payload"]["blocks"]]
    assert [b["kind"] for b in blocks] == ["thinking", "tool_use", "text"], blocks
    call, result = blocks[1], of_type(evs, "tool_result")[0]["payload"]
    assert call["name"] == "shell" and result["tool_use_id"] == call["id"] and result["exit"] == 0, (call, result)
    assert of_type(evs, "assistant_message")[-1]["payload"].get("usage") == \
        {"completion_tokens": 7, "total_tokens": 1007}, "usage reports only completion/total (codex gives whole-turn sum)"
    assert inbox(inst) == [], f"message was not handled: {inbox(inst)}"
    sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    assert codex_mark(inst) == [sid, "thread-1"], codex_mark(inst)
    assert "resume" not in codex_argv(inst)[0], "first call should be a new conversation"
    assert "unknown key in config" in (inst / "local" / "codex.err").read_text(encoding="utf-8"), "warning should be written to codex.err"
    (inst / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    run_step(inst)
    argv = codex_argv(inst)[1]
    assert argv[argv.index("resume") + 1] == "thread-1", f"second call should resume the same thread: {argv}"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")


def h2_codex_thread_lost(ctx) -> None:
    """h2. Codex: resumed thread missing (no rollout found) with nothing emitted → retry with a fresh thread, no error logged."""
    inst = ctx["insts"]["a"]
    write_codex_script(inst, CODEX_OK)
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    write_codex_script(inst, [
        {"__no_thread": True, "nth": 2},
        {"__action": "stderr", "text": "Error: thread/resume failed: no rollout found for thread id thread-1", "nth": 2},
        {"__action": "exit", "code": 1, "nth": 2},
    ] + CODEX_OK)
    (inst / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    run_step(inst)
    argv = codex_argv(inst)
    assert len(argv) == 3 and "resume" in argv[1] and "resume" not in argv[2], argv
    assert codex_mark(inst)[1] == "thread-3", f"should switch to new thread: {codex_mark(inst)}"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")
    assert inbox(inst) == [], "retry should handle the message"


def h3_codex_failed(ctx) -> None:
    """h3. Codex: `turn.failed` (bad request) → permanent, ③ stops immediately without retrying; thread is still recorded."""
    inst = ctx["insts"]["a"]
    bad = json.dumps({"error": {"message": "unknown model", "type": "invalid_request_error"}})
    write_codex_script(inst, [{"type": "turn.started"}, {"type": "error", "message": bad},
                              {"type": "turn.failed", "error": {"message": bad}}, {"__action": "exit", "code": 1}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    errs = of_type(events(inst), "error")
    assert len(errs) == 1 and errs[0]["payload"]["class"] == "permanent", errs
    assert "unknown model" in errs[0]["payload"]["message"], errs
    run_step(inst)
    assert len(codex_argv(inst)) == 1, "permanent error must not be retried"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
    assert status == "stalled", status
    assert codex_mark(inst)[1] == "thread-1"

# ── Group y: agy adapter ──────────────────────────────────────

def write_agy_script(inst: Path, lines: list) -> None:
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "agy.jsonl").write_text(
        "".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lines), encoding="utf-8")


def agy_argv(inst: Path) -> list:
    try:
        return [json.loads(l) for l in (inst / "fake" / "agy.argv").read_text(encoding="utf-8").splitlines() if l]
    except OSError:
        return []


def agy_mark(inst: Path) -> list:
    return (inst / "local" / "agy.session").read_text(encoding="utf-8").splitlines()


def agy_step(i: int, stype: str, state: str, **extra) -> dict:
    return {"event": "step_update", "step_update": {"step_index": i, "state": state, "step_type": stype, **extra}}


def agy_ok(read_path: str) -> list:
    """One turn: model reads an inbox file via read_file (agy stream only reports line/byte counts), runs a command, and replies."""
    usage = {"input_tokens": 300, "output_tokens": 7, "thinking_tokens": 5, "cache_read_tokens": 700,
             "total_tokens": 307}
    return [
        agy_step(0, "user_input", "DONE"),
        agy_step(1, "agent_response", "DONE", usage=usage),
        agy_step(2, "tool", "ACTIVE", tool_name="read_file",
                 tool_info={"name": "read_file", "parameters": {"Path": read_path}}),
        agy_step(2, "tool", "DONE", tool_name="read_file",
                 tool_info={"name": "read_file", "parameters": {"Path": read_path}, "output": "1 lines, 6 bytes"}),
        agy_step(3, "tool", "ACTIVE", tool_name="run_command",
                 tool_info={"name": "run_command", "parameters": {"CommandLine": "ls"}}),
        agy_step(3, "tool", "DONE", tool_name="run_command",
                 tool_info={"name": "run_command", "parameters": {"CommandLine": "ls"},
                            "output": "Command exited with code 0.\n\nCommand output:\na.txt\r\n"}),
        agy_step(4, "agent_response", "ACTIVE", text_delta="Do"),
        agy_step(4, "agent_response", "DONE", text_delta="ne.\n", usage=usage),
        {"event": "result", "result": {"status": "SUCCESS", "response": "Done.\n"}},
    ]


def y1_agy(ctx) -> None:
    """y1. agy adapter: translates events (tool_use / tool_result / text + usage), records conversation;
    appends read_file inbox body → auto-archived; next message continues via --conversation."""
    inst = ctx["insts"]["a"]
    write_agy_script(inst, agy_ok(str(inst / "inbox" / "0001.md")))
    (inst / "inbox" / "0001.md").write_text("to: a\nfrom: @user\n\nhello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    kinds = [e["type"] for e in evs]
    assert kinds == ["user_message", "assistant_message", "tool_result", "assistant_message", "tool_result",
                     "assistant_message"], kinds
    blocks = [b for e in of_type(evs, "assistant_message") for b in e["payload"]["blocks"]]
    assert [b["kind"] for b in blocks] == ["tool_use", "tool_use", "text"], blocks
    read, cmd = of_type(evs, "tool_result")
    assert read["payload"]["tool_use_id"] == blocks[0]["id"] and "hello" in read["payload"]["inline"], read
    assert cmd["payload"]["exit"] == 0 and "\r" not in cmd["payload"]["inline"], cmd
    assert blocks[2]["text"] == "Done.", blocks[2]
    assert of_type(evs, "assistant_message")[-1]["payload"].get("usage") == \
        {"prompt_tokens": 1000, "completion_tokens": 7, "total_tokens": 1007}, "prompt = input + cache_read"
    assert inbox(inst) == [], f"message read via read_file should be auto-archived: {inbox(inst)}"
    sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    assert agy_mark(inst) == [sid, "conv-1"], agy_mark(inst)
    first = agy_argv(inst)[0]
    assert "--conversation" not in first and "--dangerously-skip-permissions" in first, first
    write_agy_script(inst, agy_ok(str(inst / "inbox" / "0002.md")))
    (inst / "inbox" / "0002.md").write_text("to: a\nfrom: @user\n\nagain\n", encoding="utf-8")
    run_step(inst)
    argv = agy_argv(inst)[1]
    assert argv[argv.index("--conversation") + 1] == "conv-1", f"second call should continue the same conversation: {argv}"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")


def y2_agy_conversation_lost(ctx) -> None:
    """y2. agy: `--conversation` id missing (agy starts a new one itself) → record new id, no error logged."""
    inst = ctx["insts"]["a"]
    write_agy_script(inst, agy_ok(str(inst / "inbox" / "0001.md")))
    (inst / "inbox" / "0001.md").write_text("to: a\nfrom: @user\n\nhello\n", encoding="utf-8")
    run_step(inst)
    write_agy_script(inst, [{"__lost": True}] + agy_ok(str(inst / "inbox" / "0002.md")))
    (inst / "inbox" / "0002.md").write_text("to: a\nfrom: @user\n\nagain\n", encoding="utf-8")
    run_step(inst)
    argv = agy_argv(inst)
    assert len(argv) == 2 and "--conversation" in argv[1], argv
    assert agy_mark(inst)[1] == "conv-2", f"should record new conversation id: {agy_mark(inst)}"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")
    assert inbox(inst) == [], "message should be handled"


def y3_agy_failed(ctx) -> None:
    """y3. agy: invalid model selection (result ERROR, exit code 1) → permanent, ③ stops immediately without retrying."""
    inst = ctx["insts"]["a"]
    bad = 'invalid model selection (--model "nosuch" --effort ""): model nosuch is not recognized'
    write_agy_script(inst, [{"__no_init": True}, {"__action": "stderr", "text": "error: " + bad},
                            {"event": "result", "result": {"conversation_id": "", "status": "ERROR", "error": bad}},
                            {"__action": "exit", "code": 1}])
    (inst / "inbox" / "0001.md").write_text("to: a\nfrom: @user\n\nhello\n", encoding="utf-8")
    run_step(inst)
    errs = of_type(events(inst), "error")
    assert len(errs) == 1 and errs[0]["payload"]["class"] == "permanent", errs
    assert "nosuch" in errs[0]["payload"]["message"], errs
    run_step(inst)
    assert len(agy_argv(inst)) == 1, "permanent error must not be retried"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
    assert status == "stalled", status

def y5_agy_usage_every_request(ctx) -> None:
    """y5. agy: a tool-only reply with no text still reports usage (attached to the following tool call) so every request counts toward tokens."""
    inst = ctx["insts"]["a"]
    u1 = {"input_tokens": 900, "output_tokens": 30, "cache_read_tokens": 100}
    u2 = {"input_tokens": 50, "output_tokens": 8, "cache_read_tokens": 1100}
    write_agy_script(inst, [
        agy_step(0, "user_input", "DONE"),
        agy_step(1, "agent_response", "DONE", usage=u1),
        agy_step(2, "tool", "ACTIVE", tool_name="run_command", tool_info={"parameters": {"CommandLine": "ls"}}),
        agy_step(2, "tool", "DONE", tool_name="run_command",
                 tool_info={"parameters": {"CommandLine": "ls"}, "output": "Command exited with code 0.\n"}),
        agy_step(3, "agent_response", "ACTIVE", text_delta="Done."),
        agy_step(3, "agent_response", "DONE", usage=u2),
        {"event": "result", "result": {"status": "SUCCESS"}},
    ])
    (inst / "inbox" / "0001.md").write_text("to: a\nfrom: @user\n\nhello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    assert not of_type(evs, "error"), of_type(evs, "error")
    replies = of_type(evs, "assistant_message")
    assert replies[0]["payload"].get("usage") == {"prompt_tokens": 1000, "completion_tokens": 30,
                                                  "total_tokens": 1030}, \
        f"tool-only reply should attach usage to that tool call: {replies[0]['payload']}"
    total = sum((e["payload"].get("usage") or {}).get("total_tokens", 0) for e in replies)
    assert total == 1030 + 1158, f"both requests should count toward total tokens: {total}"


def agy_usage(inst: Path, gemini_left: float, resets: int) -> None:
    """Fake agy `/usage` response: Gemini group has `gemini_left` remaining; the other group is full."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(resets))
    data = {"groups": [
        {"name": "Gemini Models", "description": "Models within this group: Gemini 3.8 Flash", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": at},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": gemini_left, "reset_time": at}]},
        {"name": "Claude and GPT models", "description": "Models within this group: Claude Sonnet 4.6, GPT-OSS 120B",
         "buckets": [{"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_time": at}]}]}
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "agy-usage.json").write_text(json.dumps(data), encoding="utf-8")


def y4_agy_quota_and_hold(ctx) -> None:
    """y4. agy: `/usage` writes `local/quota.json` after each turn (for the active model's group only);
    on failure with that group exhausted → write hold note so ③ skips calling agy until reset."""
    inst = ctx["insts"]["a"]
    cfg = Path((inst / "local" / "home").read_text(encoding="utf-8").strip()) / "config.toml"
    with open(cfg, "a", encoding="utf-8") as f:
        f.write('\n[configAgyQuota]\nadapter = "agy"\nmodel = "gemini-3.8-flash-low"\n')
    (inst / "local" / "config").write_text("configAgyQuota\n", encoding="utf-8")
    resets = (int(time.time()) // 60 + 120) * 60
    agy_usage(inst, 0.25, resets)
    write_agy_script(inst, agy_ok(str(inst / "inbox" / "0001.md")))
    (inst / "inbox" / "0001.md").write_text("to: a\nfrom: @user\n\nhello\n", encoding="utf-8")
    run_step(inst)
    quota = json.loads((inst / "local" / "quota.json").read_text(encoding="utf-8"))
    assert quota["source"] == "agy" and quota["status"] == "allowed" and quota["group"] == "Gemini Models", quota
    assert {w["name"]: w["utilization"] for w in quota["windows"]} == {"seven_day": 0.1, "five_hour": 0.75}, quota
    assert all(w["resets_at"] == resets for w in quota["windows"]), quota
    assert not (inst / "local" / "hold").exists()

    agy_usage(inst, 0.0, resets)
    write_agy_script(inst, [{"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED"}},
                            {"__action": "exit", "code": 1}])
    (inst / "inbox" / "0002.md").write_text("to: a\nfrom: @user\n\nagain\n", encoding="utf-8")
    run_step(inst)
    hold = json.loads((inst / "local" / "hold").read_text(encoding="utf-8"))
    assert hold["until"] == resets + 60 and "quota used up" in hold["reason"], hold
    errs = of_type(events(inst), "error")
    assert len(errs) == 1 and "quota used up" in errs[0]["payload"]["message"], errs
    calls = len(agy_argv(inst))
    for _ in range(2):
        run_step(inst)
    assert len(agy_argv(inst)) == calls, "should not invoke agy before reset time"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))
    assert status["state"] == "hold", status

# ── Group p: pi adapter ───────────────────────────────────────

def write_pi_script(inst: Path, lines: list) -> None:
    (inst / "fake").mkdir(exist_ok=True)
    (inst / "fake" / "pi.jsonl").write_text(
        "".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lines), encoding="utf-8")


def pi_argv(inst: Path) -> list:
    try:
        return [json.loads(l) for l in (inst / "fake" / "pi.argv").read_text(encoding="utf-8").splitlines() if l]
    except OSError:
        return []


def pi_reply(content: list, stop: str, usage: dict | None = None, error: str = "") -> dict:
    msg = {"role": "assistant", "content": content, "model": "qwen-x", "stopReason": stop,
           "usage": usage or {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0}}
    if error:
        msg["errorMessage"] = error
    return {"type": "message_end", "message": msg}


PI_OK = [
    {"type": "turn_start"},
    {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "…"}},
    pi_reply([{"type": "thinking", "thinking": "Checking inbox first"},
              {"type": "toolCall", "id": "call_1", "name": "bash",
               "arguments": {"command": "mv .aaio/inbox/*.md .aaio/inbox/read/"}}], "toolUse",
             {"input": 1500, "output": 20, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 1520}),
    {"type": "tool_execution_start", "toolCallId": "call_1", "toolName": "bash", "args": {}},
    {"__action": "move_inbox"},
    {"type": "tool_execution_end", "toolCallId": "call_1", "toolName": "bash",
     "result": {"content": [{"type": "text", "text": "ok\n"}], "structuredContent": {"exit_code": 0}},
     "isError": False},
    {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "call_1", "content": []}},
    pi_reply([{"type": "text", "text": "Done."}], "stop",
             {"input": 17, "output": 7, "cacheRead": 1520, "cacheWrite": 0, "totalTokens": 1544}),
]


def p1_pi(ctx) -> None:
    """p1. pi adapter: translates events (thinking / tool_use / tool_result / text + per-reply usage); session id follows ③ and is reused on next turn."""
    inst = ctx["insts"]["a"]
    write_pi_script(inst, PI_OK)
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    evs = events(inst)
    kinds = [e["type"] for e in evs]
    assert kinds == ["user_message", "assistant_message", "tool_result", "assistant_message"], kinds
    blocks = [b for e in of_type(evs, "assistant_message") for b in e["payload"]["blocks"]]
    assert [b["kind"] for b in blocks] == ["thinking", "tool_use", "text"], blocks
    assert blocks[0]["provider"] == "pi", blocks[0]
    call, result = blocks[1], of_type(evs, "tool_result")[0]["payload"]
    assert call["id"] == "call_1" and call["name"] == "bash", call
    assert result["tool_use_id"] == "call_1" and result["exit"] == 0 and result["inline"] == "ok\n", result
    replies = of_type(evs, "assistant_message")
    assert replies[0]["payload"]["usage"] == {"prompt_tokens": 1500, "completion_tokens": 20, "total_tokens": 1520}
    assert replies[-1]["payload"]["usage"] == {"prompt_tokens": 1537, "completion_tokens": 7, "total_tokens": 1544}, \
        "prompt_tokens = new input + cacheRead + cacheWrite"
    assert inbox(inst) == [], f"message was not handled: {inbox(inst)}"
    sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    argv = pi_argv(inst)[0]
    assert argv[argv.index("--session-id") + 1] == sid, argv
    assert argv[argv.index("--session-dir") + 1] == str(inst.resolve() / "local" / "pi-sessions"), argv
    assert argv[-2] == "--" and argv[-1], "wake prompt should follow --"
    (inst / "inbox" / "0002.md").write_text("again\n", encoding="utf-8")
    run_step(inst)
    argv = pi_argv(inst)[1]
    assert argv[argv.index("--session-id") + 1] == sid, f"second call should continue the same session: {argv}"
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")


def p2_pi_error_rc0(ctx) -> None:
    """p2. pi: connection failure with exit code 0 and stopReason=error → transient, ③ retries per backoff table and succeeds."""
    inst = ctx["insts"]["a"]
    write_pi_script(inst, [
        {**pi_reply([], "error", error="Connection error.: bad port"), "nth": 1},
        {"type": "auto_retry_end", "nth": 1},
    ] + [{**l, "nth": 2} for l in PI_OK])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    errs = of_type(events(inst), "error")
    assert len(errs) == 1 and errs[0]["payload"]["class"] == "transient", errs
    assert "Connection error" in errs[0]["payload"]["message"], errs
    run_step(inst)
    assert len(pi_argv(inst)) == 2, "transient error should be retried"
    assert inbox(inst) == [], "retry should handle the message"


def p3_pi_permanent(ctx) -> None:
    """p3. pi: bad API key (unauthorized) → permanent, ③ stops immediately without retrying."""
    inst = ctx["insts"]["a"]
    write_pi_script(inst, [pi_reply([], "error", error="401 Unauthorized: invalid api key")])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    errs = of_type(events(inst), "error")
    assert len(errs) == 1 and errs[0]["payload"]["class"] == "permanent", errs
    run_step(inst)
    assert len(pi_argv(inst)) == 1, "permanent error must not be retried"
    status = json.loads((inst / "local" / "status.json").read_text(encoding="utf-8"))["state"]
    assert status == "stalled", status

def c10_auto_read(ctx) -> None:
    """10. Auto-archiving read messages: model only runs cat without mv → after a normal finish ③ moves it to read/ silently;
    untouched messages stay and trigger a re-wake as usual."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"tool_calls": [{"name": "bash", "input": {"description": "read message",
                                                   "command": "cat .aaio/inbox/0001.md", "timeout": 10}}]},
        {"text": "Read it."},
        {"text": "Second wake: now seeing 0002."},
    ])
    (inst / "inbox" / "0001.md").write_text("from: boss\n\nPlease revise the report\n", encoding="utf-8")
    (inst / "inbox" / "0002.md").write_text("from: boss\n\nOne more task to do\n", encoding="utf-8")
    run_step(inst)
    assert (inst / "inbox" / "read" / "0001.md").is_file(), "read message should be auto-archived to read/"
    assert inbox(inst) == ["0002.md"], f"untouched message should remain in inbox: {inbox(inst)}"
    notes = [e for e in of_type(events(inst), "user_note") if e["payload"].get("kind") == "auto_read"]
    assert not notes, notes
    run_step(inst)                                   # 0002 still present → re-wake (backoff step 1 = 0 s)
    wakes = [e for e in of_type(events(inst), "user_message") if "files" in e["payload"]]
    assert len(wakes) == 2 and wakes[-1]["payload"]["attempt"] == 1, wakes
    assert "0002.md from the last wake is still in the inbox" in wakes[-1]["payload"]["text"], "re-wake should name the unread message"
    assert inbox(inst) == ["0002.md"], "still untouched: should remain"

def check_auto_read_loop(ctx, loop: str) -> None:
    """Reading multiple messages in a shell loop: auto-archived at turn end; next tick does not re-wake."""
    inst = ctx["insts"]["a"]
    command = f"cd {inst.parent} && ls -lt .aaio/inbox && {loop}"
    write_script(inst, [
        {"tool_calls": [{"name": "bash", "input": {"description": "read new messages one by one",
                                                      "command": command, "timeout": 10}}]},
        {"text": "Read them."},
        {"text": "Should not wake again."},
    ])
    for name, text in [("0001.md", "Fix the report"), ("0002.md", "Check the attachment too")]:
        (inst / "inbox" / name).write_text(f"from: boss\n\n{text}\n", encoding="utf-8")
    run_step(inst)
    assert all((inst / "inbox" / "read" / f).is_file() for f in ("0001.md", "0002.md")), inbox(inst)
    assert not inbox(inst), inbox(inst)
    run_step(inst)
    wakes = [e for e in of_type(events(inst), "user_message") if "files" in e["payload"]]
    assert len(wakes) == 1, wakes


def c13_auto_read_loop(ctx) -> None:
    check_auto_read_loop(ctx, 'for f in .aaio/inbox/*.md; do echo "=== $f ==="; cat "$f"; done')


def c14_auto_read_loop_group(ctx) -> None:
    check_auto_read_loop(ctx, 'for f in .aaio/inbox/*.md; do [ ! -f "$f" ] || '
                        '{ echo "--- $f"; cat "$f"; }; done')



def c15_auto_read_loop_redirect(ctx) -> None:
    """Real-world loop form with redirection and pipe after `done`; does not replay the shell."""
    check_auto_read_loop(ctx, 'for f in .aaio/inbox/*.md; do echo "=== $f"; '
                        'cat "$f"; done 2>/dev/null | head -120')


def h4_codex_media_stripped(ctx) -> None:
    """h4. Codex: audio/image blocks in MCP results omit base64 in the log, keeping only type, mimeType and size."""
    inst = ctx["insts"]["a"]
    blob = "QUFB" * 50000                       # ~150 KB of fake audio
    write_codex_script(inst, [
        {"type": "turn.started"},
        {"type": "item.completed", "item": {
            "id": "item_1", "type": "mcp_tool_call", "server": "lean", "tool": "view_audio",
            "status": "completed", "arguments": {"path": "a.mp3"},
            "result": {"content": [{"type": "text", "text": "audio: a.mp3"},
                                   {"type": "audio", "data": blob, "mimeType": "audio/mpeg"},
                                   {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}],
                       "structured_content": None}}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Listened."}},
        {"type": "turn.completed"},
    ])
    (inst / "inbox" / "0001.md").write_text("listen to this\n", encoding="utf-8")
    run_step(inst)
    tool, = of_type(events(inst), "tool_result")
    inline = tool["payload"]["inline"]
    assert blob not in inline and "QUFBQUFB" not in inline, "base64 must not enter the log"
    assert "audio/mpeg" in inline and "image/png" in inline and "audio: a.mp3" in inline, inline
    assert "150000 bytes" in inline, inline
    assert not tool["payload"]["is_error"] and not of_type(events(inst), "error")


def c16_auto_read_lean_bash_nonzero(ctx) -> None:
    """Codex MCP Bash prints the message body, then a later command exits non-zero; normal turn finish still archives the message."""
    inst = ctx["insts"]["a"]
    message = "from: peer\nbudget: 3\n\nAlready seen\n"
    (inst / "inbox" / "0001.md").write_text(message, encoding="utf-8")
    command = "cat .aaio/inbox/0001.md; exit 128"
    proc = subprocess.run(["bash", "-c", command], cwd=inst.parent, capture_output=True,
                          text=True, check=False, timeout=10)
    assert (proc.returncode, proc.stdout) == (128, message)
    write_codex_script(inst, [
        {"type": "turn.started"},
        {"type": "item.completed", "item": {
            "id": "item_1", "type": "mcp_tool_call", "server": "lean", "tool": "bash",
            "status": "failed", "arguments": {"command": command},
            "result": {"content": [{"type": "text", "text": f"exit={proc.returncode}\n{proc.stdout}"}],
                       "structured_content": None}}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Read it."}},
        {"type": "turn.completed"},
    ])
    run_step(inst)
    tool, = of_type(events(inst), "tool_result")
    assert tool["payload"]["is_error"] and "exit" not in tool["payload"], tool
    assert not of_type(events(inst), "error")
    assert not inbox(inst) and (inst / "inbox" / "read" / "0001.md").is_file(), inbox(inst)
    run_step(inst)
    assert len(codex_argv(inst)) == 1, "should not re-wake on an already-read original"


def c17_auto_read_claude_bash_nonzero(ctx) -> None:
    """Claude Bash runs cat first, then fails on a missing file; turn itself succeeds, and archiving prevents re-wake."""
    inst = ctx["insts"]["a"]
    message = "from: peer\nbudget: 3\n\nTask received\n"
    (inst / "inbox" / "0001.md").write_text(message, encoding="utf-8")
    command = "cat .aaio/inbox/0001.md; ls .aaio/missing-decision.md 2>&1"
    proc = subprocess.run(["bash", "-c", command], cwd=inst.parent, capture_output=True,
                          text=True, check=False, timeout=10)
    assert proc.returncode != 0 and proc.stdout.startswith(message), proc
    write_claude_script(inst, [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": command}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
             "content": f"Exit code {proc.returncode}\n{proc.stdout}"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Read it."}]}},
        {"type": "result", "subtype": "success", "is_error": False},
    ])
    run_step(inst)
    tool, = of_type(events(inst), "tool_result")
    assert tool["payload"]["name"] == "Bash" and tool["payload"]["is_error"], tool
    assert "exit" not in tool["payload"] and not of_type(events(inst), "error"), tool
    assert not inbox(inst) and (inst / "inbox" / "read" / "0001.md").is_file(), inbox(inst)
    run_step(inst)
    assert len(claude_argv(inst)) == 1, "should not re-wake on an already-read original"


def c18_auto_read_duplicates_and_headless(ctx) -> None:
    """identical letters, header-only letters, and stopped letters all archive once read without blocking each other."""
    inst = ctx["insts"]["a"]
    write_script(inst, [
        {"tool_calls": [{"name": "bash", "input": {"description": "read messages", "timeout": 10,
                                                   "command": "cat .aaio/inbox/*; ls .aaio/nope"}}]},
        {"text": "Read them."},
    ])
    for name in ("0001.md", "0002.md"):
        (inst / "inbox" / name).write_text("from: @user\nbudget: 3\n\nContinue\n", encoding="utf-8")
    (inst / "inbox" / "0003.md").write_text("from: peer\ntype: note\nTODO: fix login\n", encoding="utf-8")
    (inst / "inbox" / "0004.md").write_text("from: boss\nbudget: 0\nstopped: x\n\nHalfway done task\n",
                                            encoding="utf-8")
    run_step(inst)
    assert not inbox(inst), f"all messages should be archived: {inbox(inst)}"
    run_step(inst)
    wakes = [e for e in of_type(events(inst), "user_message") if "files" in e["payload"]]
    assert len(wakes) == 1, "should not wake again"


def g5_switch_adapter(ctx) -> None:
    """Permanently failed Codex → switch to pi to pick up archived task → switch back to Codex without resuming old thread."""
    inst, home = ctx["insts"]["a"], ctx["home"]
    local = inst / "local"
    with (home / "config.toml").open("a", encoding="utf-8") as f:
        f.write('\n[configSwitchCodex]\nadapter = "codex"\n')
    write_codex_script(inst, [{"type": "turn.started"}, {"__action": "move_inbox"},
                              {"type": "turn.failed", "error": {"message": "invalid_request_error: unknown model"}}])
    (inst / "inbox" / "task.md").write_text("Needs an adapter switch to finish.\n", encoding="utf-8")
    run_step(inst)
    assert of_type(events(inst), "error")[-1]["payload"]["class"] == "permanent"
    assert (inst / "inbox" / "read" / "task.md").is_file()
    old_sid = (local / "session").read_text().strip()
    assert codex_mark(inst) == [old_sid, "thread-1"]
    (local / "hold").write_text(json.dumps({"until": time.time() + 3600, "reason": "old"}))
    (local / "quota.json").write_text("{}")
    run([PY, str(RECRUIT), "--switch", str(inst.parent), "--adapter", "pi"])
    assert not any((local / f).exists() for f in ("hold", "quota.json"))
    assert (local / "session").read_text().strip() == old_sid, "switching itself must not modify the session db"
    write_script(inst, [{"text": "pi finished."}])
    run_step(inst)
    evs = events(inst)
    wake, = of_type(evs, "user_message")
    assert wake["payload"]["unfinished"] == ["task.md"], wake
    assert wake["payload"]["attempt"] == 0 and "carried" not in wake["payload"], wake
    assert "pi finished." in evs[-1]["payload"]["blocks"][0]["text"], evs
    new_sid = (local / "session").read_text().strip()
    assert old_sid != new_sid
    with sqlite3.connect(local / "events.db") as conn:
        assert conn.execute("SELECT status FROM sessions WHERE id=?", (old_sid,)).fetchone() == ("retired",)
        assert conn.execute("SELECT count(*) FROM events WHERE session_id=? AND type='error'", (old_sid,)).fetchone() == (1,)
    run([PY, str(RECRUIT), "--switch", str(inst), "--adapter", "codex"])
    run_step(inst)  # no new work → do not call Codex (old error history must not resurface)
    assert len(codex_argv(inst)) == 1 and (local / "session").read_text().strip() == new_sid
    (inst / "inbox" / "again.md").write_text("A new message.\n", encoding="utf-8")
    write_codex_script(inst, CODEX_OK)
    run_step(inst)
    assert len(codex_argv(inst)) == 2 and "resume" not in codex_argv(inst)[-1], codex_argv(inst)
    assert codex_mark(inst)[1] == "thread-2" and codex_mark(inst)[0] not in (old_sid, new_sid)
    assert not (local / "adapter-switch").exists()


def c11_chatbot(ctx) -> None:
    """11. Chatbot: messages are merged verbatim into one wake prompt (headers stripped, timestamps & attachment lines kept),
    with no key / time limit / system boilerplate; archived once sent; system ERROR.md is neither sent nor waking; next tick does nothing."""
    inst = ctx["insts"]["c"]
    write_script(inst, [{"text": "Got it, thanks."}])
    (inst / "inbox" / "0001.md").write_text("to: c\nfrom: @user\nbudget: 6\nattach: /tmp/x.png\n\nLook at this image\n",
                                            encoding="utf-8")
    (inst / "inbox" / "0002.md").write_text("to: c\nfrom: boss\nbudget: 0\n\nFYI: shutting down tonight\n", encoding="utf-8")
    (inst / "inbox" / "ERROR.md").write_text("from: @system\nbudget: 1\n\n# Something failed\n", encoding="utf-8")
    run_step(inst)
    wakes = of_type(events(inst), "user_message")
    assert len(wakes) == 1, wakes
    text = wakes[0]["payload"]["text"]
    assert "Look at this image\nAttachment: /tmp/x.png" in text and "FYI: shutting down tonight" in text, text
    assert text.startswith("[") and "budget" not in text and "from:" not in text, text
    for word in ("key:", "IDENTITY", "inbox", "minutes", "Something failed"):
        assert word not in text, f"wake text should not contain {word!r}: {text}"
    assert inbox(inst) == ["ERROR.md"], f"sent messages should be archived while system notice stays: {inbox(inst)}"
    assert sorted(p.name for p in (inst / "inbox" / "read").iterdir()) == ["0001.md", "0002.md"]
    assert len(of_type(events(inst), "assistant_message")) == 1
    run_step(inst)
    assert len(of_type(events(inst), "user_message")) == 1, "ERROR.md must not wake a chatbot"

def short_turn_block(ctx, inst: Path, minutes: float) -> None:
    """Assign a config block with a very short turn timeout to this instance."""
    with open(ctx["home"] / "config.toml", "a", encoding="utf-8") as f:
        f.write(f'\n[config9]\nturn_timeout_minutes = {minutes}\n')
    (inst / "local" / "config").write_text("config9\n", encoding="utf-8")


def p4_pi_abort_on_timeout(ctx) -> None:
    """p4. Container wrapper: wrapper writes an abort note before launching pi; turn times out and is killed → runtime runs it outside the namespace (with session id) and deletes it."""
    inst = ctx["insts"]["a"]
    short_turn_block(ctx, inst, 0.03)                  # times out in 1.8 s
    write_pi_script(inst, [{"__action": "write_abort"}, {"__action": "sleep", "seconds": 30}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    assert (inst / "aborted").is_file(), "abort note was not executed"
    assert (inst / "aborted").read_text(encoding="utf-8") == sid, "wrapper should receive session id via AAIO_SESSION"
    assert not list((inst / "local").glob("*.abort")), "abort note should be deleted after running"
    errs = of_type(events(inst), "error")
    assert errs and "time limit" in errs[-1]["payload"]["message"], errs


def p5_pi_abort_not_on_success(ctx) -> None:
    """p5. Normal finish: wrapper removes its own abort note, so cleanup command does not run."""
    inst = ctx["insts"]["a"]
    write_pi_script(inst, [{"__action": "write_abort"}] + PI_OK + [{"__action": "drop_abort"}])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    assert not (inst / "aborted").exists(), "abort command should not run on normal finish"
    assert not list((inst / "local").glob("*.abort"))
    assert not of_type(events(inst), "error"), of_type(events(inst), "error")


def c12_abort_any_adapter(ctx) -> None:
    """12. Abort notes are adapter-agnostic: a model's bash tool (not a wrapper) writes an abort note using AAIO_INST / AAIO_SESSION, and timeout executes it."""
    inst = ctx["insts"]["a"]
    short_turn_block(ctx, inst, 0.03)
    code = "import sys, pathlib; pathlib.Path(sys.argv[1], sys.argv[3]).write_text(sys.argv[2])"
    note = '{"argv": ["%s", "-c", "%s", "%%s", "%%s", "aborted"]}' % (PY, code)
    command = f"printf '{note}' \"$AAIO_INST\" \"$AAIO_SESSION\" > \"$AAIO_INST/local/tool.abort\""
    write_script(inst, [
        {"tool_calls": [{"name": "bash", "input": {"description": "write abort note", "command": command, "timeout": 10}}]},
        {"text": "Stuck.", "hang": 30},
    ])
    (inst / "inbox" / "0001.md").write_text("hello\n", encoding="utf-8")
    run_step(inst)
    sid = (inst / "local" / "session").read_text(encoding="utf-8").strip()
    assert (inst / "aborted").is_file() and (inst / "aborted").read_text(encoding="utf-8") == sid, \
        f"abort note written by tool should also run: {(inst / 'local' / 'abort.err').read_text(encoding='utf-8') if (inst / 'local' / 'abort.err').exists() else 'no abort.err'}"
    assert not (inst / "local" / "tool.abort").exists()

CASES = [
    ("c1", "basic loop", c1_basic, [{"name": "a"}]),
    ("c3", "SIGKILL mid-request", c3_kill_during_request, [{"name": "a"}]),
    ("c6", "upstream down and recovery", c6_upstream_down, [{"name": "a"}]),
    ("c7", "concurrent steps", c7_two_steps, [{"name": "a"}]),
    ("c8", "inter-instance messaging", c8_two_instances,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("c9", "turn timeout: leave timeout ERROR.md for model", c9_turn_timeout, [{"name": "a"}]),
    ("c10", "auto-archive read messages", c10_auto_read, [{"name": "a"}]),
    ("c11", "chatbot: raw messages as wake prompt", c11_chatbot, [{"name": "c", "role": "chatbot"}]),
    ("c12", "abort notes work across any adapter", c12_abort_any_adapter, [{"name": "a"}]),
    ("c13", "no re-wake after reading inbox in a shell loop", c13_auto_read_loop, [{"name": "a"}]),
    ("c14", "no re-wake after conditional grouped inbox loop", c14_auto_read_loop_group, [{"name": "a"}]),
    ("c15", "no re-wake after redirected/piped inbox loop", c15_auto_read_loop_redirect, [{"name": "a"}]),
    ("c16", "Codex MCP Bash non-zero with body still auto-archives", c16_auto_read_lean_bash_nonzero,
     [{"name": "a", "adapter": "codex"}]),
    ("c17", "Claude Bash non-zero with body still auto-archives", c17_auto_read_claude_bash_nonzero,
     [{"name": "a", "adapter": "claude"}]),
    ("c18", "duplicate, header-only, and stopped letters archive once read", c18_auto_read_duplicates_and_headless, [{"name": "a"}]),
    ("d1", "concurrency locks and no-slot queuing", d1_slots,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("d2", "hop budget and budget: 0", d2_budget,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("d6", "persistent budget balance and deduplication", d6_persistent_budget,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("d5", "live delivery: mid-turn messages delivered immediately", d5_live_deliver,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("d3", "four `to:` addressing forms across the tree", d3_addressing,
     [{"name": "managerA"}, {"name": "workerA1", "role": "worker", "group": "managerA"},
      {"name": "managerB", "parent": "managerA"}, {"name": "workerB1", "role": "worker", "group": "managerB"},
      {"name": "managerC"}]),
    ("d4", "backoff exhaustion and backlog notice", d4_backlog,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("e1", "claude adapter: event translation and idle stop", e1_claude, [{"name": "a", "adapter": "claude"}]),
    ("h1", "codex adapter: translation, thread tracking, resume", h1_codex, [{"name": "a", "adapter": "codex"}]),
    ("h2", "codex adapter: start fresh thread when old one is gone", h2_codex_thread_lost, [{"name": "a", "adapter": "codex"}]),
    ("h3", "codex adapter: bad request is permanent", h3_codex_failed, [{"name": "a", "adapter": "codex"}]),
    ("h4", "codex adapter: MCP audio/image base64 stripped from log", h4_codex_media_stripped, [{"name": "a", "adapter": "codex"}]),
    ("y1", "agy adapter: translation, read_file body injection, conversation", y1_agy, [{"name": "a", "adapter": "agy"}]),
    ("y2", "agy adapter: record new conversation when old one is gone", y2_agy_conversation_lost, [{"name": "a", "adapter": "agy"}]),
    ("y3", "agy adapter: invalid model is permanent", y3_agy_failed, [{"name": "a", "adapter": "agy"}]),
    ("y4", "agy adapter: quota snapshot and hold when exhausted", y4_agy_quota_and_hold, [{"name": "a", "adapter": "agy"}]),
    ("y5", "agy adapter: usage on every request (tool-only attached to call)", y5_agy_usage_every_request, [{"name": "a", "adapter": "agy"}]),
    ("p1", "pi adapter: translation and session id matches runtime", p1_pi, [{"name": "a", "adapter": "pi"}]),
    ("p2", "pi adapter: error recognized even with exit code 0", p2_pi_error_rc0, [{"name": "a", "adapter": "pi"}]),
    ("p3", "pi adapter: unauthorized key is permanent", p3_pi_permanent, [{"name": "a", "adapter": "pi"}]),
    ("p4", "pi adapter: run abort note on timeout", p4_pi_abort_on_timeout, [{"name": "a", "adapter": "pi"}]),
    ("p5", "pi adapter: skip abort note on normal finish", p5_pi_abort_not_on_success, [{"name": "a", "adapter": "pi"}]),
    ("e2", "claude adapter: retry uses --resume", e2_claude_resume, [{"name": "a", "adapter": "claude"}]),
    ("e3", "claude adapter: tool_use logged before tool_result", e3_claude_event_order, [{"name": "a", "adapter": "claude"}]),
    ("e4", "claude adapter: session mapping saved before launch", e4_claude_mark_before_start,
     [{"name": "a", "adapter": "claude"}]),
    ("e5", "claude adapter: fresh session id on collision", e5_claude_session_taken,
     [{"name": "a", "adapter": "claude"}]),
    ("e6", "claude adapter: two segments and two result lines in one call", e6_claude_two_segments,
     [{"name": "a", "adapter": "claude"}]),
    ("e7", "claude adapter: usage limit hold until reset", e7_claude_usage_limit,
     [{"name": "a", "adapter": "claude"}]),
    ("e8", "message moved before failure still retries", e8_read_away_then_failed,
     [{"name": "a", "adapter": "claude"}]),
    ("e9", "claude adapter: subagent events stay out of main log", e9_claude_subagent,
     [{"name": "a", "adapter": "claude"}]),
    ("g1", "ops stop: interrupt a turn", g1_ops_stop,
     [{"name": "boss"}, {"name": "worker", "role": "worker", "group": "boss"}]),
    ("g2", "ops fresh: switch conversation on next wake", g2_ops_fresh, [{"name": "a"}]),
    ("g3", "ops stop: interrupt mid-turn without error or retry", g3_ops_stop_midturn, [{"name": "a"}]),
    ("g4", "recruit --upgrade: continue same conversation after upgrade", g4_upgrade_in_place, [{"name": "a"}]),
    ("g5", "recruit --switch: round-trip switch, keep unfinished work, do not resume old thread", g5_switch_adapter, [{"name": "a", "adapter": "codex"}]),
]


USAGE = "regress.py [--keep] [case …]"


def help_text() -> str:
    """Usage and case list (`-h` / `--help`)."""
    lines = [f"Usage: {USAGE}", "", "  --keep    keep temp artifacts regardless of pass/fail", "",
             "Cases (all if omitted):"]
    lines += [f"  {key}  {title}" for key, title, _fn, _tree in CASES]
    return "\n".join(lines)


def main(argv: list) -> int:
    if "-h" in argv or "--help" in argv:
        print(help_text())
        return 0
    unknown = [a for a in argv if a.startswith("-") and a != "--keep"]
    if unknown:                                 # report unrecognized flags explicitly instead of running all
        print(f"Unknown option(s): {' '.join(unknown)}\nUsage: {USAGE}", file=sys.stderr)
        return 2
    keep = "--keep" in argv
    picked = [a for a in argv if not a.startswith("-")]
    known = {k for k, _t, _f, _tree in CASES}
    missing = [a for a in picked if a not in known]
    if missing:                                 # stop on any typo instead of silently running only recognized cases
        print(f"Unknown case(s): {' '.join(missing)} (`--help` lists all cases)", file=sys.stderr)
        return 2
    chosen = [(k, t, f, tree) for k, t, f, tree in CASES if not picked or k in picked]
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)

    failed = []
    for key, title, fn, tree in chosen:
        root = WORK / key
        root.mkdir(parents=True)
        started = time.time()
        try:
            fn(setup(root, tree))
            say(f"{PASS}  {key}  {title}  ({time.time() - started:.1f}s)")
        except Exception as e:
            failed.append(key)
            say(f"{FAIL}  {key}  {title}  ({time.time() - started:.1f}s)")
            say(f"      {type(e).__name__}: {e}")
    say(f"\n{len(chosen) - len(failed)}/{len(chosen)} passed")
    if failed or keep:
        say(f"Artifacts kept in {WORK}" + ("" if keep else " (failures)"))
    else:
        shutil.rmtree(WORK)
    return len(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
