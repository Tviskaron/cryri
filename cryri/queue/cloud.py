"""Opt-in cloud submission and bounded detached deadline guard."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from cryri import api
from .runtime import Store, atomic_json, locked, finish

TERMINAL = {"Completed", "Failed", "Error", "Killed", "Cancelled", "Canceled"}


def submit(store, cfg, python="python3"):
    if api.use_legacy_backend():
        raise ValueError("Queue submission currently requires the direct API backend")
    if cfg.cloud.n_workers != 1 or cfg.cloud.processes_per_worker != 1:
        raise ValueError("A queue requires exactly one worker and one process; tasks may use multiple GPUs inside it")
    if cfg.container.parallel != 1:
        raise ValueError("Queue tasks run sequentially; container.parallel must be 1")
    if cfg.container.run_from_copy:
        raise ValueError("Queues require live shared storage: run_from_copy must be false")
    if cfg.container.uv.enabled or cfg.container.setup_command:
        raise ValueError("Prepare dependencies first, or add an explicit setup task; queue submission does not run setup hooks")
    if not cfg.container.image or not cfg.cloud.instance_type:
        raise ValueError("Specify container.image and cloud.instance_type")
    if cfg.container.command:
        raise ValueError("Omit container.command from queue resource config; add commands as queue tasks")
    if not python or any(c.isspace() for c in python):
        raise ValueError("--python must name one Python executable available inside the image")
    with locked(store.root / "submission.lock", wait=0):
        with store.transaction() as state:
            Store.editable(state)
            if state["submission"] or state["worker"].get("started_at"):
                raise ValueError("Queue already submitted/started or submission is uncertain; inspect it, never resubmit blindly")
            if not any(t["status"] == "queued" for t in state["tasks"]):
                raise ValueError("Add at least one task before submitting")
            state["submission"] = dict(attempted_at=time.time(), region=cfg.cloud.region, status="submitting")
            Store.event(state, "submitting")
        runtime = store.root / "runtime.py"
        shutil.copyfile(Path(__file__).with_name("runtime.py"), runtime)
        shutil.copyfile(Path(__file__).with_name("gpu.py"), store.root / "queue_gpu.py")
        # Persist resource choices only. Do not copy environment credentials into metadata.
        atomic_json(store.root / "resources.json", dict(image=cfg.container.image,
                    instance=cfg.cloud.instance_type, region=cfg.cloud.region, workers=1))
        script = "%s -u %s %s" % (shlex.quote(python), shlex.quote(str(runtime)), shlex.quote(str(store.root)))
        payload = dict(script="bash -c " + shlex.quote(script), base_image=cfg.container.image,
                       instance_type=cfg.cloud.instance_type, region=cfg.cloud.region, type="binary",
                       n_workers=1, processes_per_worker=1,
                       env_variables=cfg.container.environment or {},
                       job_desc=cfg.cloud.description or ("cryri-queue-" + store.root.name), flags={})
        try:
            # Submission is non-idempotent: existing generic retries are intentionally not used.
            response = api._request("POST", "/run_job", json=payload, retries=0)
            if response.status_code != 200:
                raise api.ApiError(response.status_code, response.text)
            job_id = response.json().get("job_name")
            if not isinstance(job_id, str) or not job_id.strip():
                raise ValueError("Submission response has no job_name; resolve the job list before any retry")
        except Exception as exc:
            with store.transaction() as state:
                state["submission"].update(status="uncertain", error=type(exc).__name__ + ": submission outcome unresolved; inspect provider job list")
            raise
        (store.root / "job_name").write_text(job_id + "\n")
        with store.transaction() as state:
            state["submission"].update(job_id=job_id, status="accepted", accepted_at=time.time())
            Store.event(state, "submitted")
        try:
            start_guard(store)
        except Exception:
            # Do not leave an accepted, potentially Pending job without a host guard.
            try:
                kill(job_id, cfg.cloud.region)
            finally:
                with store.transaction() as state:
                    state["submission"]["error"] = "Guard startup failed; cancellation requested; verify cloud terminal state"
            raise
    return job_id


def start_guard(store):
    with (store.root / "guard.log").open("ab", buffering=0) as log:
        process = subprocess.Popen([sys.executable, "-m", "cryri.queue", "guard", str(store.root)],
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True, close_fds=True)
    until = time.monotonic() + 10
    while time.monotonic() < until:
        state = store.read()
        if state["submission"].get("guard_pid") == process.pid:
            return
        if process.poll() is not None:
            raise RuntimeError("Deadline guard exited during startup; inspect guard.log")
        time.sleep(0.1)
    process.terminate()
    raise RuntimeError("Deadline guard did not confirm startup")


def kill(job_id, region):
    response = api._request("POST", "/delete_job/v2", json={"job_name": job_id, "region": region}, retries=0, timeout=10)
    if response.status_code != 200:
        raise api.ApiError(response.status_code, response.text)


def guard(store, interval=5):
    """Finite guard; unknown/missing jobs are unresolved, never success."""
    with locked(store.root / "guard.lock", wait=0):
        state = store.read()
        job_id = state["submission"]["job_id"]
        region = state["submission"]["region"]
        deadline = state["deadline"]
        # A reconnect after a long host outage must still attempt bounded cleanup.
        observed = state["submission"].get("cloud_status")
        if observed in TERMINAL:
            return 0 if observed == "Completed" and state.get("exit_code") == 0 else 1
        guard_until = max(deadline, time.time()) + 180
        deadline_mono = time.monotonic() + max(0, deadline - time.time())
        guard_until_mono = deadline_mono + 180
        with store.transaction() as state:
            state["submission"].update(guard_pid=os.getpid(), guard_started_at=time.time())
        last_kill = 0
        cleanup_until = None
        while time.time() < guard_until and time.monotonic() < guard_until_mono:
            state = store.read()
            now = time.time()
            done = state["status"] == "finished"
            stale_worker = state["worker"].get("heartbeat") and now - state["worker"]["heartbeat"] > 120
            must_stop = now >= deadline or time.monotonic() >= deadline_mono or state["stop_requested"] or stale_worker
            if done and now - state.get("ended_at", now) > 30:
                must_stop = True
            if must_stop:
                cleanup_until = cleanup_until or now + 120
            try:
                if must_stop and now - last_kill >= 15:
                    last_kill = now
                    kill(job_id, region)
                    print("Requested cancellation for %s" % job_id, flush=True)
                response = api._request("POST", "/job_list", json={"region": region}, retries=0, timeout=10)
                if response.status_code != 200:
                    raise api.ApiError(response.status_code, "Job list failed")
                # Use the API's existing response parser without making a second request.
                jobs = response.json()
                if isinstance(jobs, dict):
                    jobs = jobs.get("jobs", [])
                record = next((j for j in jobs if isinstance(j, dict) and j.get("job_name") == job_id), None)
                status = record.get("status", "unknown") if record else "unknown"
                with store.transaction() as state:
                    state["submission"].update(cloud_status=status, checked_at=time.time(), error=None,
                                               guard_heartbeat=time.time())
                if status in TERMINAL:
                    if state["status"] != "finished":
                        finish(store, "stopped" if state["stop_requested"] else "deadline" if time.time() >= deadline else "worker_error")
                    print("Cloud terminal: %s" % status, flush=True)
                    return 0 if status == "Completed" and store.read().get("exit_code") == 0 else 1
            except Exception as exc:
                with store.transaction() as state:
                    # Avoid serializing request objects/headers or gateway credentials.
                    state["submission"].update(error=type(exc).__name__ + ": cloud check/cancellation failed; inspect guard.log", guard_heartbeat=time.time())
                print("%s during cloud check/cancellation" % type(exc).__name__, flush=True)
            if cleanup_until and time.time() >= cleanup_until:
                break
            time.sleep(min(interval, max(0.05, guard_until - time.time())))
        with store.transaction() as state:
            state["submission"]["error"] = "Guard ended without confirmed terminal state; manual cloud inspection required"
        return 2
