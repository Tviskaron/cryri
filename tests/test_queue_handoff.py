"""Two real workers, one logical task, and ordered transfer without replay."""
import json
import subprocess
import sys
import time

import pytest
from typer.testing import CliRunner

from cryri.queue.cli import app
from cryri.queue import runtime
from cryri.queue.runtime import Store, atomic_json, schedule_takeover, snapshot_runtime, take_over


def py(code):
    return [sys.executable, "-u", "-c", code]


def wait_for(check):
    until = time.monotonic() + 12
    while time.monotonic() < until:
        if check():
            return
        time.sleep(0.03)
    raise AssertionError("Timed out waiting for observable progress")


@pytest.fixture
def queues(tmp_path):
    a, b = Store(tmp_path / "a"), Store(tmp_path / "b")
    for store in (a, b):
        store.init(store.root.name, ttl=45)
    return a, b


@pytest.fixture
def start():
    processes = []

    def launch(store):
        snapshot_runtime(store.root)
        output = (store.root / "test-worker.log").open("wb")
        process = subprocess.Popen([sys.executable, str(store.root / "runtime.py"), str(store.root)],
                                   stdout=output, stderr=subprocess.STDOUT)
        output.close()
        processes.append((store, process))
        return process

    yield launch
    for store, process in processes:
        if process.poll() is None:
            store.control("stop")
        process.wait(timeout=12)


@pytest.fixture
def trainer(tmp_path):
    script = tmp_path / "trainer.py"
    script.write_text('''import fcntl, json, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
with (root / "trainer.lock").open("a") as lock:
    # A second trainer must never enter before the first process group exits.
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    def log(event):
        with (root / "events.jsonl").open("a") as f:
            f.write(json.dumps([event, Path(os.environ["CRYRI_QUEUE_DIR"]).name]) + "\\n")
    log("start")
    state = root / "checkpoint.json"
    if state.exists():
        assert json.loads(state.read_text())["step"] == 1
        log("resumed")
        sys.exit(0)
    while True:
        if (root / "fail").exists():
            sys.exit(9)
        if (root / "complete").exists():
            log("complete")
            sys.exit(0)
        if Path(os.environ["CRYRI_STOP_FILE"]).exists():
            (root / "stop_seen").touch()
            while (root / "delay_checkpoint").exists():
                time.sleep(.02)
            tmp = root / "checkpoint.tmp"
            with tmp.open("w") as f:
                json.dump({"step": 1}, f)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(state)
            log("checkpoint")
            sys.exit(75)
        time.sleep(.02)
''')
    return [sys.executable, str(script), str(tmp_path)]


def append_task(store, name, path):
    return store.add(name, py("from pathlib import Path; "
                             "p=Path(%r); p.open('a').write(%r)" % (str(path), name + "\n")))


def assert_done(process, expected=0):
    assert process.wait(timeout=15) == expected


def test_checkpoint_and_transfer_pending_in_order(queues, start, trainer, tmp_path):
    a, b = queues
    order = tmp_path / "order"
    append_task(a, "already done", order)
    active = a.add("train", trainer, resumable=True)
    first = append_task(a, "first pending", order)
    second = append_task(a, "second pending", order)
    # Explicit reordering must survive transfer.
    a.control("order", order=[a.read()["tasks"][0]["id"], active, second, first])
    pa = start(a)
    wait_for(lambda: (tmp_path / "events.jsonl").exists())
    before = a.read()["deadline"]
    append_task(b, "B prepared", order)
    takeover_id = schedule_takeover(b, a.root, sys.executable, 10)
    assert not a.read().get("handoff")  # Submission/preparation does not stop A.
    pb = start(b)
    assert_done(pa)
    assert_done(pb)
    sa, sb = a.read(), b.read()
    assert sa["reason"] == "handoff"
    assert sa["deadline"] == before
    assert [t["status"] for t in sa["tasks"]] == ["succeeded", "checkpointed", "transferred", "transferred"]
    assert [t["name"] for t in sb["tasks"]] == ["B prepared", "Take over a", "train", "second pending", "first pending"]
    assert all(t["status"] == "succeeded" for t in sb["tasks"])
    assert sb["tasks"][2]["origin"] == {"queue": str(a.root), "task": active}
    assert 0 < sb["tasks"][2]["timeout"] < sa["tasks"][1]["timeout"]
    assert order.read_text().splitlines() == ["already done", "B prepared", "second pending", "first pending"]
    assert [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()] == [
        ["start", "a"], ["checkpoint", "a"], ["start", "b"], ["resumed", "b"]]
    assert not (b.root / "tasks" / sb["tasks"][2]["id"] / "STOP").exists()
    assert Store.task(sb, takeover_id)["exit_code"] == 0


@pytest.mark.parametrize("resumable", [False, True])
def test_normal_completion_never_replayed(queues, start, tmp_path, resumable):
    a, b = queues
    marker = tmp_path / "release"
    # Deliberately finish normally, even if a checkpoint is requested.
    active = a.add("finish naturally", py("import time; from pathlib import Path; "
        "p=Path(%r)\nwhile not p.exists(): time.sleep(.02)" % str(marker)), resumable=resumable)
    append_task(a, "next", tmp_path / "order")
    pa = start(a)
    wait_for(lambda: Store.task(a.read(), active)["status"] == "running")
    schedule_takeover(b, a.root, sys.executable, 10)
    pb = start(b)
    wait_for(lambda: bool(a.read().get("handoff")))
    with pytest.raises(ValueError, match="handoff"):
        a.control("resume")
    with pytest.raises(ValueError, match="handoff"):
        a.add("late", py("print('no')"))
    assert not (tmp_path / "order").exists()
    if not resumable:
        assert not (a.root / "tasks" / active / "STOP").exists()
    marker.touch()
    assert_done(pa)
    assert_done(pb)
    assert [t["name"] for t in b.read()["tasks"]] == ["Take over a", "next"]


def test_failed_preparation_leaves_a_running(queues, start, trainer, tmp_path):
    a, b = queues
    a.add("train", trainer, resumable=True)
    pa = start(a)
    wait_for(lambda: (tmp_path / "events.jsonl").exists())
    b.add("broken setup", py("raise SystemExit(5)"))
    schedule_takeover(b, a.root, sys.executable, 10)
    assert_done(start(b), 1)
    assert not a.read().get("handoff")
    assert pa.poll() is None
    (tmp_path / "complete").touch()
    assert_done(pa)


@pytest.mark.parametrize("failure", ["source_stop", "source_failure", "destination_stop", "wait_timeout"])
def test_unclean_or_cancelled_handoff_never_resumes(queues, start, trainer, tmp_path, failure):
    a, b = queues
    delay = tmp_path / "delay_checkpoint"
    delay.touch()
    a.add("train", trainer, resumable=failure != "source_failure")
    append_task(a, "must not run", tmp_path / "order")
    pa = start(a)
    wait_for(lambda: (tmp_path / "events.jsonl").exists())
    schedule_takeover(b, a.root, sys.executable, 1 if failure == "wait_timeout" else 10)
    pb = start(b)
    if failure != "source_failure":
        wait_for(lambda: (tmp_path / "stop_seen").exists())
    else:
        wait_for(lambda: bool(a.read().get("handoff")))
        (tmp_path / "fail").touch()
    if failure == "source_stop":
        a.control("stop")
    elif failure == "destination_stop":
        b.control("stop")
    assert_done(pb, 130 if failure == "destination_stop" else 1)
    if delay.exists():
        delay.unlink()
    pa.wait(timeout=15)
    assert not b.read().get("handoff_in", {}).get("completed_at")
    assert not [t for t in b.read()["tasks"] if t.get("origin")]
    assert not (tmp_path / "order").exists()


def test_partial_commit_retry_does_not_duplicate(queues, monkeypatch):
    a, b = queues
    active = a.add("resumable", py("print('resume')"), resumable=True)
    pending = a.add("pending", py("print('pending')"))
    takeover_id = schedule_takeover(b, a.root, sys.executable)
    with a.transaction() as state:
        state.update(status="finished", reason="handoff", handoff=dict(to=str(b.root), task=takeover_id, active_task=active))
        Store.task(state, active).update(status="checkpointed", exit_code=75, started_at=1, ended_at=2)
    with b.transaction() as state:
        Store.task(state, takeover_id)["status"] = "running"
    monkeypatch.setenv("CRYRI_QUEUE_DIR", str(b.root))
    monkeypatch.setenv("CRYRI_TASK_ID", takeover_id)
    real_write = atomic_json

    def crash_after_import(path, state):
        if path == a.path and state["handoff"].get("completed_at"):
            raise OSError("simulated crash after B's atomic import")
        real_write(path, state)

    monkeypatch.setattr(runtime, "atomic_json", crash_after_import)
    with pytest.raises(OSError, match="simulated crash"):
        take_over(a.root, b.root)
    assert len(b.read()["tasks"]) == 3
    monkeypatch.setattr(runtime, "atomic_json", real_write)
    take_over(a.root, b.root)
    assert len(b.read()["tasks"]) == 3
    assert Store.task(a.read(), pending)["status"] == "transferred"


def test_cli_and_opt_in(queues):
    a, b = queues
    result = CliRunner().invoke(app, ["add", str(a.root), "--name", "train", "--resumable", "--", "python3", "train.py"])
    assert result.exit_code == 0, result.output
    assert a.read()["tasks"][0]["resumable"] is True
    result = CliRunner().invoke(app, ["takeover", str(b.root), str(a.root), "--wait", "5m"])
    assert result.exit_code == 0, result.output
    assert not a.read().get("handoff")
    with pytest.raises(ValueError, match="only one"):
        schedule_takeover(b, a.root)
    with pytest.raises(ValueError, match="inside"):
        take_over(a.root, b.root)


def test_exit_75_without_handoff_is_failure(queues, start):
    a, _ = queues
    a.add("unexpected 75", py("raise SystemExit(75)"), resumable=True)
    assert_done(start(a), 1)
    assert a.read()["tasks"][0]["status"] == "failed"


def test_b_must_finish_preparation_before_request(queues, start, trainer, tmp_path):
    a, b = queues
    a.add("train", trainer, resumable=True)
    pa = start(a)
    wait_for(lambda: (tmp_path / "events.jsonl").exists())
    ready = tmp_path / "b_ready"
    setup = b.add("prepare", py("import time; from pathlib import Path; "
        "p=Path(%r)\nwhile not p.exists(): time.sleep(.02)" % str(ready)))
    schedule_takeover(b, a.root, sys.executable, 10)
    pb = start(b)
    wait_for(lambda: Store.task(b.read(), setup)["status"] == "running")
    assert not a.read().get("handoff")
    assert pa.poll() is None
    ready.touch()
    assert_done(pa)
    assert_done(pb)


def test_two_replacements_cannot_claim_same_source(queues, start, trainer, tmp_path):
    a, b = queues
    c = Store(tmp_path / "c")
    c.init("c", ttl=45)
    (tmp_path / "delay_checkpoint").touch()
    a.add("train", trainer, resumable=True)
    pa = start(a)
    wait_for(lambda: (tmp_path / "events.jsonl").exists())
    for store in (b, c):
        schedule_takeover(store, a.root, sys.executable, 10)
    pb, pc = start(b), start(c)
    wait_for(lambda: bool(a.read().get("handoff")))
    (tmp_path / "delay_checkpoint").unlink()
    assert_done(pa)
    assert sorted([pb.wait(timeout=15), pc.wait(timeout=15)]) == [0, 1]
    imported = [t for store in (b, c) for t in store.read()["tasks"] if t.get("origin")]
    assert len(imported) == 1


@pytest.mark.parametrize("bad", ["old_worker", "extra_pending", "expired_destination"])
def test_reject_before_freezing_source(queues, monkeypatch, bad):
    a, b = queues
    a.add("pending", py("pass"))
    task_id = schedule_takeover(b, a.root, sys.executable)
    with a.transaction() as state:
        state["worker"] = dict(started_at=time.time(), handoff_protocol=0 if bad == "old_worker" else 1)
    if bad == "extra_pending":
        b.add("after takeover", py("pass"))
    with b.transaction() as state:
        state["worker"] = dict(started_at=time.time(), handoff_protocol=1)
        Store.task(state, task_id)["status"] = "running"
        if bad == "expired_destination":
            state.update(created_at=time.time() - 10, deadline=time.time() - 1)
    monkeypatch.setenv("CRYRI_QUEUE_DIR", str(b.root))
    monkeypatch.setenv("CRYRI_TASK_ID", task_id)
    with pytest.raises((ValueError, RuntimeError)):
        take_over(a.root, b.root)
    assert not a.read().get("handoff")
