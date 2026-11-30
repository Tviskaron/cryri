"""Read-only Rich queue board; task results remain available after cloud expiry."""
import shlex
import time
from datetime import datetime, timezone

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

COLORS = {"queued": "cyan", "running": "bold yellow", "succeeded": "green",
          "failed": "red", "timed_out": "red", "gpu_idle_timeout": "red", "interrupted": "red", "cancelled": "dim",
          "checkpointed": "cyan", "transferred": "cyan"}


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def elapsed(seconds):
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return "%dh %02dm %02ds" % (hours, minutes, seconds)


def tail(path, lines=8):
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 8192))
            text = stream.read().decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except FileNotFoundError:
        return "No task output yet."


def board(store):
    state = store.read()
    now = time.time()
    submission, worker = state["submission"], state["worker"]
    cloud = submission.get("cloud_status", "not submitted")
    cloud_age = elapsed(now - submission["checked_at"]) if submission.get("checked_at") else "never"
    mode = state.get("reason") if state["status"] == "finished" else "PAUSED" if state["paused"] else "DRAINING" if state["draining"] else "OPEN"
    if state["status"] != "finished" and (state.get("handoff") or state.get("handoff_in", {}).get("status") == "waiting"):
        mode = "HANDOFF"
    if state["status"] != "finished" and now >= state["deadline"]:
        mode = "EXPIRED / verify cloud shutdown"
    heartbeat = worker.get("heartbeat")
    heartbeat_text = elapsed(now - heartbeat) + " ago" if heartbeat else "not started"
    if heartbeat and now - heartbeat > 15 and state["status"] != "finished":
        heartbeat_text += " • STALE"
    counts = {key: sum(t["status"] == key for t in state["tasks"]) for key in COLORS}
    summary = Text()
    summary.append("%s   /   %s   /   revision %s\n" % (state["name"], mode, state["revision"]), "bold")
    summary.append("%s\n" % submission.get("job_id", "Local queue • no cloud job yet"), "cyan")
    summary.append("Cloud: %s (checked %s ago)   Worker heartbeat: %s\n" % (cloud, cloud_age, heartbeat_text))
    summary.append("Deadline: %s   Remaining: %s\n" % (stamp(state["deadline"]), elapsed(state["deadline"] - now)))
    summary.append("%s queued   %s running   %s succeeded   %s failed/timeout   %s cancelled\n" %
                   (counts["queued"], counts["running"], counts["succeeded"], counts["failed"] + counts["timed_out"] + counts["gpu_idle_timeout"] + counts["interrupted"], counts["cancelled"]))
    summary.append("Empty → exit immediately • Paused idle limit: %s • Failed tasks → continue" % elapsed(state["idle_timeout"]), "dim")
    if state.get("handoff"):
        summary.append("\nHanding off to: " + state["handoff"]["to"], "cyan")
    if state.get("handoff_in"):
        summary.append("\nTakeover %s: %s" % (state["handoff_in"]["status"], state["handoff_in"]["from"]), "cyan")
    if worker.get("idle_since"):
        summary.append("\nIdle shutdown in: " + elapsed(worker["idle_since"] + state["idle_timeout"] - now), "yellow")
    gpu = worker.get("gpu")
    if gpu:
        summary.append("\nGPU activity: " + gpu["state"], "yellow" if gpu["state"] == "unknown" else "cyan")
        if gpu.get("limit_seconds") is not None:
            summary.append("   Inactive: %s / %s" % (elapsed(gpu["idle_seconds"]), elapsed(gpu["limit_seconds"])))
        if gpu.get("error"):
            summary.append("   " + gpu["error"], "yellow")
    elif state.get("gpu_idle_timeout"):
        summary.append("\nGPU inactivity timeout: " + elapsed(state["gpu_idle_timeout"]), "cyan")
    if submission.get("error"):
        summary.append("\nCloud check error: " + submission["error"], "red")
    table = Table(expand=True, show_lines=False, header_style="bold cyan")
    for label in ("# / ID", "Task", "Status", "Elapsed", "Limit", "Exit"):
        table.add_column(label, overflow="fold")
    for i, task in enumerate(state["tasks"], 1):
        age = elapsed(task.get("ended_at", now) - task["started_at"]) if task.get("started_at") else "—"
        table.add_row("%s / %s" % (i, task["id"]), Text(task["name"]),
                      Text(task["status"], style=COLORS[task["status"]]), age,
                      elapsed(task["timeout"]), str(task.get("exit_code", "—")))
    active = next((t for t in state["tasks"] if t["status"] == "running"), None)
    latest = active or next((t for t in reversed(state["tasks"]) if t.get("started_at")), None)
    parts = [Panel(summary, title="CRYRI / TASK QUEUE", border_style="cyan"), table]
    if latest:
        command = shlex.join(latest["argv"]).replace("\n", " ")
        detail = Text(command[:157] + ("…" if len(command) > 157 else "") + "\n", style="dim")
        detail.append(tail(store.root / "tasks" / latest["id"] / "console.log"), "white")
        parts.append(Panel(detail, title=Text("Live task output" if active else "Latest task output"), border_style="yellow" if active else "dim"))
    parts.append(Text("Artifacts: %s\nAdd • edit • order • cancel • pause/resume • drain • stop" % store.root, style="dim"))
    return Group(*parts)
