"""Observable queue behavior, concurrent edits, and bounded execution."""
import concurrent.futures
import json
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner
from cryri.queue import cloud
from cryri.queue.cli import app
from cryri.queue.runtime import Store, duration, MAX_TTL, MAX_IDLE
from cryri.config import CryConfig


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "queue")
    result.init("test", ttl=60, idle_timeout=2)
    return result


def launch(store):
    return subprocess.Popen([sys.executable, "-m", "cryri.queue", "run", str(store.root)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def wait_for(store, predicate):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        state = store.read()
        if predicate(state):
            return state
        time.sleep(0.03)
    raise AssertionError(store.read())


def check_done(process, expected=0):
    stdout, stderr = process.communicate(timeout=15)
    assert process.returncode == expected, stdout.decode() + stderr.decode()


def py(code):
    return [sys.executable, "-u", "-c", code]


@pytest.mark.parametrize("value,limit", [("8d", MAX_TTL), ("0", MAX_TTL), ("inf", MAX_TTL), ("3h", MAX_IDLE), ("-1", MAX_TTL)])
def test_reject_unbounded_durations(value, limit):
    with pytest.raises(ValueError):
        duration(value, limit)


def test_limit_boundaries():
    assert duration("7d") == MAX_TTL
    assert duration("2h", MAX_IDLE) == MAX_IDLE


def test_live_edit_order_add_crash_continue(store):
    first = store.add("active", py("import time; print('active'); time.sleep(2)"))
    second = store.add("will edit", py("raise SystemExit(9)"))
    third = store.add("will cancel", py("raise SystemExit(99)"))
    process = launch(store)
    wait_for(store, lambda s: s["tasks"][0]["status"] == "running")
    with pytest.raises(ValueError, match="Only queued"):
        store.edit(first, name="must reject")
    store.edit(second, name="edited", argv=py("print('edited successfully')"))
    fourth = store.add("crash", py("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"))
    fifth = store.add("after crash", py("print('still ran')"))
    store.control("cancel", task_id=third)
    store.control("order", order=[fourth, second, fifth])
    check_done(process, 1)
    state = store.read()
    tasks = {t["id"]: t for t in state["tasks"]}
    assert tasks[third]["status"] == "cancelled"
    assert tasks[fourth]["status"] == "failed"
    assert tasks[second]["status"] == tasks[fifth]["status"] == "succeeded"
    assert [e["task"] for e in state["events"] if e["action"] == "start"] == [first, fourth, second, fifth]
    assert "still ran" in (store.root / "tasks" / fifth / "console.log").read_text()
    assert state["reason"] == "empty"
    with pytest.raises(ValueError, match="closed"):
        store.add("too late", py("print('no')"))


def test_empty_exits_immediately_even_paused(store):
    store.control("pause")
    check_done(launch(store))
    assert store.read()["reason"] == "empty"


def test_timeout_then_next_task(store):
    store.add("long", py("import time; time.sleep(50)"), timeout=1)
    store.add("next", py("print('next')"))
    check_done(launch(store), 1)
    assert [t["status"] for t in store.read()["tasks"]] == ["timed_out", "succeeded"]


def test_cancel_running_then_continue(store):
    task = store.add("cancel me", py("import time; time.sleep(50)"))
    store.add("next", py("print('next')"))
    process = launch(store)
    wait_for(store, lambda s: s["tasks"][0]["status"] == "running")
    store.control("cancel", task_id=task)
    check_done(process)
    assert [t["status"] for t in store.read()["tasks"]] == ["cancelled", "succeeded"]


def test_paused_idle_closes_with_pending_tasks(store):
    store.add("pending", py("print('should not run')"))
    store.control("pause")
    check_done(launch(store), 124)
    assert store.read()["reason"] == "idle_timeout"
    assert store.read()["tasks"][0]["status"] == "cancelled"


def test_deadline_is_fixed_and_kills_active_task(tmp_path):
    store = Store(tmp_path / "ttl")
    store.init("TTL", ttl=2)
    deadline = store.read()["deadline"]
    store.add("infinite", py("import time; time.sleep(50)"))
    store.add("pending", py("print('no')"))
    assert store.read()["deadline"] == deadline
    check_done(launch(store), 124)
    assert store.read()["reason"] == "deadline"
    assert [t["status"] for t in store.read()["tasks"]] == ["timed_out", "cancelled"]


def test_stop_cancels_pending(store):
    store.add("active", py("import time; time.sleep(50)"))
    store.add("pending", py("print('no')"))
    process = launch(store)
    wait_for(store, lambda s: s["tasks"][0]["status"] == "running")
    store.control("stop")
    check_done(process, 130)
    assert all(t["status"] == "cancelled" for t in store.read()["tasks"])


def test_start_failure_does_not_block_next(store):
    store.add("missing program", ["/nonexistent/program"])
    store.add("next", py("print('ok')"))
    check_done(launch(store), 1)
    assert [t["status"] for t in store.read()["tasks"]] == ["failed", "succeeded"]


def test_duplicate_workers_cannot_replay(store):
    store.add("once", py("import time; time.sleep(1)"))
    first = launch(store)
    wait_for(store, lambda s: bool(s["worker"]))
    check_done(launch(store), 1)
    check_done(first)
    check_done(launch(store), 1)
    assert len([e for e in store.read()["events"] if e["action"] == "start"]) == 1


def test_concurrent_writers_preserve_all_tasks(store):
    commands = [[sys.executable, "-m", "cryri.queue", "add", str(store.root),
                 "--name", "task%d" % n, "--", sys.executable, "-c", "print('ok')"] for n in range(10)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda cmd: subprocess.run(cmd, capture_output=True), commands))
    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    assert len(store.read()["tasks"]) == 10


def test_revision_conflict_and_drain(store):
    first = store.add("a", py("print(1)"))
    revision = store.read()["revision"]
    store.add("b", py("print(2)"))
    with pytest.raises(ValueError, match="changed"):
        store.edit(first, name="stale", revision=revision)
    store.control("drain")
    with pytest.raises(ValueError, match="draining"):
        store.add("no", py("print(3)"))
    check_done(launch(store))


def test_cli_argv_preserves_special_characters(store):
    runner = CliRunner()
    command = "print('literal $HOME `uname` ;')"
    result = runner.invoke(app, ["add", str(store.root), "--name", "quotes", "--", sys.executable, "-c", command])
    assert result.exit_code == 0, result.output
    assert store.read()["tasks"][0]["argv"] == [sys.executable, "-c", command]
    result = runner.invoke(app, ["show", str(store.root), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["name"] == "test"


def config(store):
    return CryConfig(container={"image": "test-image", "work_dir": str(store.root)}, cloud={"instance_type": "cpu.2C.8G"})


def test_submit_is_opt_in_and_never_retries(store, monkeypatch):
    store.add("test", py("print(1)"))
    request = Mock(return_value=Mock(status_code=200, json=lambda: {"job_name": "full-job-id"}))
    monkeypatch.setattr(cloud.api, "_request", request)
    monkeypatch.setattr(cloud, "start_guard", Mock())
    cfg = config(store)
    assert cloud.submit(store, cfg) == "full-job-id"
    assert cfg.container.command is None
    assert request.call_args.kwargs["retries"] == 0
    with pytest.raises(ValueError, match="already"):
        cloud.submit(store, cfg)
    assert request.call_count == 1


def test_ambiguous_submit_is_not_retried(store, monkeypatch):
    store.add("test", py("print(1)"))
    request = Mock(side_effect=TimeoutError("network"))
    monkeypatch.setattr(cloud.api, "_request", request)
    with pytest.raises(TimeoutError):
        cloud.submit(store, config(store))
    assert store.read()["submission"]["status"] == "uncertain"
    with pytest.raises(ValueError):
        cloud.submit(store, config(store))
    assert request.call_count == 1


def test_guard_cancels_exact_pending_job_at_deadline(store, monkeypatch):
    with store.transaction() as state:
        state["deadline"] = time.time() - 0.01
        state["created_at"] = state["deadline"] - 60
        state["submission"] = {"job_id": "exact-job", "region": "SR006"}
    request = Mock(return_value=Mock(status_code=200, json=lambda: [{"job_name": "exact-job", "status": "Killed"}]))
    monkeypatch.setattr(cloud.api, "_request", request)
    assert cloud.guard(store, interval=0.01) == 1
    assert request.call_args_list[0].args == ("POST", "/delete_job/v2")
    assert request.call_args_list[0].kwargs["json"]["job_name"] == "exact-job"
    assert store.read()["reason"] == "deadline"


def test_background_children_are_stopped_before_next_task(store):
    marker = store.root / 'orphan-result'
    child = "import signal,time,pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(4); pathlib.Path(%r).write_text('leaked')" % str(marker)
    parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r]); time.sleep(.3)" % child
    store.add('spawns child', py(parent))
    store.add('wait beyond orphan lifetime', py('import time; time.sleep(3)'))
    check_done(launch(store))
    assert not marker.exists()


def test_guard_does_not_call_missing_job_success(store, monkeypatch):
    with store.transaction() as state:
        state['created_at'] = time.time() - 61
        state['deadline'] = time.time() - 1
        state['submission'] = {'job_id': 'missing-job', 'region': 'SR006'}
    request = Mock(return_value=Mock(status_code=200, json=lambda: []))
    monkeypatch.setattr(cloud.api, '_request', request)
    clock = [time.time()]
    monkeypatch.setattr(cloud.time, 'time', lambda: clock[0])
    monkeypatch.setattr(cloud.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + 70))
    assert cloud.guard(store) == 2
    assert 'without confirmed terminal' in store.read()['submission']['error']
    assert store.read()['submission']['cloud_status'] == 'unknown'


def test_queue_rejects_incompatible_resources_before_submission(store, monkeypatch):
    store.add('task', py('print(1)'))
    request = Mock()
    monkeypatch.setattr(cloud.api, '_request', request)
    cfg = config(store)
    cfg.cloud.n_workers = 2
    with pytest.raises(ValueError, match='exactly one'):
        cloud.submit(store, cfg)
    cfg.cloud.n_workers = 1
    cfg.container.command = 'python train.py'
    with pytest.raises(ValueError, match='Omit container.command'):
        cloud.submit(store, cfg)
    assert request.call_count == 0


def test_overdue_guard_reconnect_still_cancels(store, monkeypatch):
    with store.transaction() as state:
        state['created_at'] = time.time() - 1060
        state['deadline'] = time.time() - 1000
        state['submission'] = {'job_id': 'overdue-job', 'region': 'SR006'}
    request = Mock(return_value=Mock(status_code=200, json=lambda: [{'job_name': 'overdue-job', 'status': 'Killed'}]))
    monkeypatch.setattr(cloud.api, '_request', request)
    assert cloud.guard(store, interval=.01) == 1
    assert request.call_args_list[0].args == ('POST', '/delete_job/v2')
    assert request.call_args_list[0].kwargs['json']['job_name'] == 'overdue-job'


def test_cleanup_failure_records_worker_error_and_stops_dispatch(store, monkeypatch):
    from cryri.queue import runtime
    first = store.add('cannot clean up', py('print(1)'))
    store.add('must not start', py('print(2)'))
    process = Mock(pid=123456789, returncode=0)
    process.poll.return_value = 0
    monkeypatch.setattr(runtime.subprocess, 'Popen', Mock(return_value=process))
    monkeypatch.setattr(runtime, 'terminate', Mock(side_effect=PermissionError('denied')))
    with pytest.raises(PermissionError):
        runtime.worker(store.root)
    state = store.read()
    assert state['status'] == 'finished' and state['reason'] == 'worker_error'
    assert state['exit_code'] == 1
    assert [t['status'] for t in state['tasks']] == ['interrupted', 'cancelled']
    result = json.loads((store.root / 'tasks' / first / 'result.json').read_text())
    assert result['exit_code'] is None and 'unverified' in result['error']


def test_stop_is_allowed_after_deadline_for_cloud_cleanup(store):
    with store.transaction() as state:
        state['deadline'] = time.time() - 1
        state['created_at'] = state['deadline'] - 60
    store.control('stop')
    assert store.read()['stop_requested'] is True
    with pytest.raises(ValueError, match='closed or expired'):
        store.add('late', py('print(1)'))


def test_html_snapshot_escapes_task_labels(store):
    store.add('<script>alert(1)</script>', py('print(1)'))
    target = store.root / 'board.html'
    result = CliRunner().invoke(app, ['show', str(store.root), '--html', str(target)])
    assert result.exit_code == 0, result.output
    html = target.read_text()
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;' in html


def test_reader_holds_state_lock_during_read(store, monkeypatch):
    import fcntl
    original = store._read_unlocked
    def checked_read():
        with (store.root / 'state.lock').open('a') as competing:
            with pytest.raises(BlockingIOError):
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return original()
    monkeypatch.setattr(store, '_read_unlocked', checked_read)
    assert store.read()['name'] == 'test'


def test_read_only_transaction_does_not_replace_state_inode(store):
    before = store.path.stat().st_ino
    with store.transaction() as state:
        assert state['name'] == 'test'
    assert store.path.stat().st_ino == before


def test_idle_timeout_survives_stalled_wall_clock(tmp_path, monkeypatch):
    from cryri.queue import runtime
    store = Store(tmp_path / 'idle-clock')
    store.init('idle-clock', ttl=3, idle_timeout=1)
    store.add('pending', py('print(1)'))
    store.control('pause')
    frozen = time.time()
    monkeypatch.setattr(runtime.time, 'time', lambda: frozen)
    started = time.monotonic()
    assert runtime.worker(store.root, tick=.02) == 124
    assert time.monotonic() - started < 2
    assert store.read()['reason'] == 'idle_timeout'
