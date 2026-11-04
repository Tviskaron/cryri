"""Dependency-free queue store and worker; copied into each cloud run.

State lives on shared POSIX storage supporting flock and atomic rename. Never
replace state by hand or restart a worker to replay an uncertain task.
"""
import argparse
import copy
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .gpu import GpuIdleMonitor
else:
    from queue_gpu import GpuIdleMonitor

MAX_TTL = 7 * 86400
MAX_IDLE = 2 * 3600
DEFAULT_IDLE = 3600
FINAL = {"succeeded", "failed", "cancelled", "timed_out", "gpu_idle_timeout", "interrupted"}


def duration(value, maximum=MAX_TTL):
    match = re.fullmatch(r"(\d+)([smhd]?)", str(value))
    if not match:
        raise ValueError("Use a positive duration such as 30s, 10m, 2h, 7d")
    result = int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    if not 0 < result <= maximum:
        raise ValueError("Duration must be between 1 and %s seconds" % maximum)
    return result


def atomic_json(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".%s-" % path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, str(path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def locked(path, wait=5):
    try:
        import fcntl
    except ImportError as exc:
        raise RuntimeError("Queues require POSIX shared storage with flock support") from exc
    with Path(path).open("a") as handle:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise RuntimeError("Queue lock busy; retry after inspecting the current operation")
                time.sleep(0.02)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / "queue.json"

    def read(self):
        # Some shared mounts stall reads of an inode replaced on another host.
        # Readers therefore participate in the same lock as atomic writers.
        with locked(self.root / "state.lock"):
            return self._read_unlocked()

    def _read_unlocked(self):
        value = json.loads(self.path.read_text())
        if value.get("schema") != 1:
            raise ValueError("Unsupported queue schema")
        ttl = value["deadline"] - value["created_at"]
        if not math.isfinite(ttl) or not 0 < ttl <= MAX_TTL:
            raise ValueError("Invalid queue lifetime")
        if not 0 < value["idle_timeout"] <= MAX_IDLE:
            raise ValueError("Invalid idle timeout")
        gpu_timeout = value.get("gpu_idle_timeout")
        if gpu_timeout is not None and not 0 < gpu_timeout <= MAX_IDLE:
            raise ValueError("Invalid GPU idle timeout")
        return value

    def init(self, name, ttl=86400, idle_timeout=DEFAULT_IDLE,
             gpu_idle_timeout=DEFAULT_IDLE, gpu_ids=None):
        ttl, idle_timeout = duration(ttl), duration(idle_timeout, MAX_IDLE)
        gpu_idle_timeout = duration(gpu_idle_timeout, MAX_IDLE)
        if gpu_ids is not None and (not gpu_ids or any(not re.fullmatch(r"[A-Za-z0-9_./:-]+", part) for part in gpu_ids.split(","))):
            raise ValueError("--gpu-ids requires comma-separated visible GPU indices or UUIDs")
        self.root.mkdir(parents=True, exist_ok=True)
        with locked(self.root / "state.lock"):
            if self.path.exists():
                raise ValueError("Queue already exists; use a new directory for a new job")
            now = time.time()
            state = dict(schema=1, name=name, created_at=now, deadline=now + ttl,
                         idle_timeout=idle_timeout, gpu_idle_timeout=gpu_idle_timeout, gpu_ids=gpu_ids, revision=0, status="open", paused=False,
                         draining=False, stop_requested=False, tasks=[], events=[],
                         worker={}, submission={})
            atomic_json(self.path, state)
        return state

    @contextmanager
    def transaction(self, revision=None):
        with locked(self.root / "state.lock"):
            state = self._read_unlocked()
            before = copy.deepcopy(state)
            if revision is not None and revision != state["revision"]:
                raise ValueError("Queue changed; inspect it and retry with the current revision")
            yield state
            if state != before:
                atomic_json(self.path, state)

    @staticmethod
    def event(state, action, task=None):
        state["revision"] += 1
        state["events"].append(dict(at=time.time(), action=action, task=task))

    @staticmethod
    def editable(state):
        if state["status"] == "finished" or state["stop_requested"] or time.time() >= state["deadline"]:
            raise ValueError("Queue is closed or expired; create a new queue/job")

    @staticmethod
    def task(state, task_id):
        found = next((t for t in state["tasks"] if t["id"] == task_id), None)
        if found is None:
            raise ValueError("Unknown task: %s" % task_id)
        return found

    def add(self, name, argv, cwd=None, timeout=86400, revision=None):
        if not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
            raise ValueError("Task requires a nonempty argument vector without NUL bytes")
        timeout = duration(timeout)
        cwd = str(Path(cwd or self.root).resolve())
        if not Path(cwd).is_dir():
            raise ValueError("Task working directory does not exist: %s" % cwd)
        with self.transaction(revision) as state:
            self.editable(state)
            if state["draining"]:
                raise ValueError("Queue is draining; no new tasks are accepted")
            task = dict(id=uuid.uuid4().hex[:10], name=name, argv=argv, cwd=cwd,
                        timeout=timeout, status="queued", created_at=time.time())
            state["tasks"].append(task)
            self.event(state, "add", task["id"])
        return task["id"]

    def edit(self, task_id, name=None, argv=None, cwd=None, timeout=None, revision=None):
        with self.transaction(revision) as state:
            self.editable(state)
            task = self.task(state, task_id)
            if task["status"] != "queued":
                raise ValueError("Only queued tasks can be edited; running/completed commands are immutable")
            changes = {}
            if name is not None:
                changes["name"] = name
            if argv is not None:
                if not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
                    raise ValueError("Invalid argument vector")
                changes["argv"] = argv
            if cwd is not None:
                if not Path(cwd).is_dir():
                    raise ValueError("Working directory does not exist")
                changes["cwd"] = str(Path(cwd).resolve())
            if timeout is not None:
                changes["timeout"] = duration(timeout)
            task.update(changes)
            self.event(state, "edit", task_id)

    def control(self, action, task_id=None, order=None, revision=None):
        with self.transaction(revision) as state:
            # Stop is also a cleanup request for expired/unconfirmed cloud jobs.
            if action != "stop":
                self.editable(state)
            if action == "cancel":
                task = self.task(state, task_id)
                if task["status"] == "queued":
                    task.update(status="cancelled", ended_at=time.time())
                elif task["status"] == "running":
                    task["cancel_requested"] = True
                else:
                    raise ValueError("Task is already terminal")
            elif action == "order":
                pending = {t["id"]: t for t in state["tasks"] if t["status"] == "queued"}
                if len(order) != len(pending) or set(order) != set(pending):
                    raise ValueError("List every queued task ID exactly once")
                replacement = iter(pending[key] for key in order)
                state["tasks"] = [next(replacement) if t["status"] == "queued" else t for t in state["tasks"]]
            elif action in ("pause", "resume"):
                if action == "pause" and state["draining"]:
                    raise ValueError("Cannot pause a draining queue")
                state["paused"] = action == "pause"
            elif action == "drain":
                state.update(draining=True, paused=False)
            elif action == "stop":
                state["stop_requested"] = True
            else:
                raise ValueError("Unknown action")
            self.event(state, action, task_id)


def emit(root, message):
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + message
    with (root / "console.log").open("a") as log:
        log.write(line + "\n")
    print(line, flush=True)


def terminate(process, grace=2):
    """Stop the whole process group, including children after their parent exits."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    until = time.monotonic() + grace
    while time.monotonic() < until:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=5)


def finish(store, reason):
    with store.transaction() as state:
        now = time.time()
        for task in state["tasks"]:
            if task["status"] in ("queued", "running"):
                was_running = task["status"] == "running"
                task.update(status="interrupted" if was_running else "cancelled",
                            ended_at=now, reason=reason)
                if was_running:
                    task["exit_code"] = None  # Never invent an unobserved process exit.
                    task_dir = store.root / "tasks" / task["id"]
                    task_dir.mkdir(parents=True, exist_ok=True)
                    atomic_json(task_dir / "result.json", dict(status="interrupted", exit_code=None,
                                ended_at=now, reason=reason, error=state["worker"].get("error")))
        failed = any(t["status"] in ("failed", "timed_out", "gpu_idle_timeout", "interrupted") for t in state["tasks"])
        rc = 124 if reason in ("deadline", "idle_timeout") else 130 if reason == "stopped" else 1 if failed or reason == "worker_error" else 0
        state.update(status="finished", reason=reason, ended_at=now, exit_code=rc)
        Store.event(state, "finished:" + reason)
    (store.root / "exit_code").write_text(str(rc) + "\n")
    emit(store.root, "queue finished: %s; exit=%s" % (reason, rc))
    return rc


def worker(root, tick=0.25):
    store = Store(root)
    process = None
    stop_signal = []
    previous = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.signal(sig, lambda signum, frame: stop_signal.append(signum))
    try:
        with locked(store.root / "worker.lock", wait=0):
            with store.transaction() as state:
                if state["worker"].get("started_at") or state["status"] == "finished":
                    raise ValueError("Worker already started; uncertain work is never replayed automatically")
                state["worker"] = dict(started_at=time.time(), heartbeat=time.time(), pid=os.getpid())
                Store.event(state, "worker_started")
            emit(store.root, "queue worker started")
            idle_since = idle_mono = None
            deadline_mono = time.monotonic() + max(0, state["deadline"] - time.time())
            try:
                while True:
                    task = None
                    reason = None
                    with store.transaction() as state:
                        now = time.time()
                        if now - state["worker"]["heartbeat"] >= 1:
                            state["worker"]["heartbeat"] = now
                        pending = [t for t in state["tasks"] if t["status"] == "queued"]
                        if now >= state["deadline"] or time.monotonic() >= deadline_mono:
                            reason = "deadline"
                        elif stop_signal or state["stop_requested"]:
                            reason = "stopped"
                        elif not pending:
                            # Closure and admission are serialized by the same lock.
                            state["status"] = "finished"
                            reason = "empty"
                        elif state["paused"]:
                            idle_since = idle_since if idle_since is not None else now
                            idle_mono = idle_mono if idle_mono is not None else time.monotonic()
                            state["worker"]["idle_since"] = idle_since
                            if (now - idle_since >= state["idle_timeout"] or
                                    time.monotonic() - idle_mono >= state["idle_timeout"]):
                                reason = "idle_timeout"
                        else:
                            idle_since = idle_mono = None
                            state["worker"].pop("idle_since", None)
                            state["worker"].pop("gpu", None)
                            selected = pending[0]
                            selected.update(status="running", started_at=now)
                            Store.event(state, "start", selected["id"])
                            task = copy.deepcopy(selected)
                        if reason:
                            state["status"] = "finished"
                    if reason:
                        return finish(store, reason)
                    if task is None:
                        time.sleep(tick)
                        continue
                    task_dir = store.root / "tasks" / task["id"]
                    task_dir.mkdir(parents=True, exist_ok=False)
                    atomic_json(task_dir / "task.json", task)
                    emit(store.root, "start %s | %s" % (task["id"], task["name"]))
                    task_status, rc, error = "failed", None, None
                    gpu = GpuIdleMonitor(state.get("gpu_idle_timeout"), state.get("gpu_ids"))
                    try:
                        with (task_dir / "console.log").open("ab", buffering=0) as output:
                            env = dict(os.environ, PYTHONUNBUFFERED="1", CRYRI_TASK_DIR=str(task_dir),
                                       CRYRI_QUEUE_DIR=str(store.root), CRYRI_TASK_ID=task["id"])
                            process = subprocess.Popen(task["argv"], cwd=task["cwd"], env=env,
                                                       stdout=output, stderr=subprocess.STDOUT,
                                                       start_new_session=True)
                            until = time.monotonic() + task["timeout"]
                            while True:
                                with store.transaction() as state:
                                    now = time.time()
                                    if now - state["worker"]["heartbeat"] >= 1:
                                        state["worker"]["heartbeat"] = now
                                    current = Store.task(state, task["id"])
                                    cancelled = current.get("cancel_requested") or state["stop_requested"] or stop_signal
                                    expired = now >= state["deadline"] or time.monotonic() >= min(until, deadline_mono)
                                if cancelled or expired:
                                    task_status = "cancelled" if cancelled else "timed_out"
                                    terminate(process)
                                    rc = process.returncode
                                    break
                                rc = process.poll()
                                if rc is not None:
                                    task_status = "succeeded" if rc == 0 else "failed"
                                    terminate(process)  # no background children leak into the next task
                                    break
                                if gpu.refresh():
                                    with store.transaction() as state:
                                        state["worker"]["gpu"] = gpu.snapshot
                                    # A task that completed during the probe keeps its actual result.
                                    rc = process.poll()
                                    if rc is not None:
                                        task_status = "succeeded" if rc == 0 else "failed"
                                        terminate(process)
                                        break
                                    if gpu.expired:
                                        task_status = "gpu_idle_timeout"
                                        emit(store.root, "GPU inactivity timeout for task " + task["id"])
                                        terminate(process)
                                        rc = process.returncode
                                        break
                                time.sleep(tick)
                    except (OSError, ValueError) as exc:
                        error = "%s: %s" % (type(exc).__name__, exc)
                    finally:
                        if process is not None:
                            try:
                                terminate(process)
                            except Exception as exc:
                                message = "Task process-group cleanup unverified: %s" % type(exc).__name__
                                with store.transaction() as state:
                                    state["worker"]["error"] = message
                                emit(store.root, message)
                                raise
                            finally:
                                process = None
                    result = dict(status=task_status, exit_code=rc, error=error, ended_at=time.time(), gpu=gpu.snapshot)
                    atomic_json(task_dir / "result.json", result)
                    (task_dir / "exit_code").write_text(str(rc if rc is not None else 127) + "\n")
                    with store.transaction() as state:
                        Store.task(state, task["id"]).update(result)
                        Store.event(state, task_status, task["id"])
                    emit(store.root, "%s %s | exit=%s" % (task_status, task["id"], rc))
            except BaseException:
                if process is not None:
                    terminate(process)
                finish(store, "worker_error")
                raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    args = parser.parse_args()
    raise SystemExit(worker(args.root))
