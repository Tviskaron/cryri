"""Optional CLI, available as cr queue, cryri-queue, and python -m cryri.queue."""
import functools
import json
import time
from pathlib import Path
from typing import List, Optional

import typer
import yaml
from rich.console import Console
from rich.live import Live
from rich.prompt import Confirm
from rich.terminal_theme import MONOKAI

from .runtime import Store, duration, worker, schedule_takeover
from .display import board, tail

app = typer.Typer(no_args_is_help=True, help="Editable task queues inside one bounded cloud job.")
console = Console()


def errors(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except typer.Exit:
            raise
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            console.print(str(exc), style="red", markup=False)
            raise typer.Exit(1)
    return wrapped


@app.command()
@errors
def init(directory: Path, name: str = typer.Option("Task queue", "--name"),
         ttl: str = typer.Option("1d", "--ttl", help="Fixed lifetime from initialization, maximum 7d."),
         idle_timeout: str = typer.Option("1h", "--idle-timeout", help="Paused idle timeout, maximum 2h. Empty queues exit immediately."),
         gpu_idle_timeout: str = typer.Option("1h", "--gpu-idle-timeout", help="All GPUs inactive: stop the task and continue. Maximum 2h."),
         gpu_ids: Optional[str] = typer.Option(None, "--gpu-ids", help="Comma-separated worker-visible GPU indices/UUIDs; default all visible devices.")):
    """Create a new queue on shared storage; this does not submit a job."""
    store = Store(directory)
    store.init(name, duration(ttl), duration(idle_timeout, 7200), duration(gpu_idle_timeout, 7200), gpu_ids)
    console.print(board(store))


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
@errors
def add(ctx: typer.Context, directory: Path,
        name: str = typer.Option(..., "--name"),
        cwd: Optional[Path] = typer.Option(None, "--cwd"),
        timeout: str = typer.Option("1d", "--timeout"),
        revision: Optional[int] = typer.Option(None, "--if-revision"),
        resumable: bool = typer.Option(False, "--resumable", help="Command resumes its checkpoint; on CRYRI_STOP_FILE, save and exit 75.")):
    """Append a task: add DIR --name NAME [options] -- COMMAND [ARG ...]."""
    task_id = Store(directory).add(name, list(ctx.args), cwd, duration(timeout), revision, resumable)
    console.print(task_id, markup=False)


@app.command()
@errors
def takeover(directory: Path, source: Path,
             wait: str = typer.Option("10m", "--wait", help="Maximum wait for A to stop, at most 2h."),
             python: str = typer.Option("python3", "--python", help="Python executable inside B's image.")):
    """Append B's final setup task: takeover B A. Does not stop A now."""
    console.print(schedule_takeover(Store(directory), source, python, duration(wait, 7200)), markup=False)


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
@errors
def edit(ctx: typer.Context, directory: Path, task_id: str,
         name: Optional[str] = typer.Option(None, "--name"),
         cwd: Optional[Path] = typer.Option(None, "--cwd"),
         timeout: Optional[str] = typer.Option(None, "--timeout"),
         revision: Optional[int] = typer.Option(None, "--if-revision")):
    """Edit a queued task. Optional replacement command follows --."""
    Store(directory).edit(task_id, name, list(ctx.args) or None, cwd,
                          duration(timeout) if timeout else None, revision)


@app.command()
@errors
def order(directory: Path, task_ids: List[str], revision: Optional[int] = typer.Option(None, "--if-revision")):
    """Set pending execution order; include every queued ID exactly once."""
    Store(directory).control("order", order=task_ids, revision=revision)


@app.command()
@errors
def cancel(directory: Path, task_id: str, revision: Optional[int] = typer.Option(None, "--if-revision")):
    """Cancel a queued task, or request termination of the active task only."""
    Store(directory).control("cancel", task_id=task_id, revision=revision)


@app.command()
@errors
def pause(directory: Path):
    """Pause starting tasks; the active task continues. Idle is bounded to 2h."""
    Store(directory).control("pause")


@app.command()
@errors
def resume(directory: Path):
    """Resume dispatch without changing the deadline."""
    Store(directory).control("resume")


@app.command()
@errors
def drain(directory: Path):
    """Close admissions and finish all queued tasks; then exit."""
    Store(directory).control("drain")


@app.command()
@errors
def stop(directory: Path):
    """Stop this queue, terminate its active task, and cancel pending tasks."""
    store = Store(directory)
    store.control("stop")
    console.print("Stop requested. Verify worker result and cloud terminal status.")


@app.command()
@errors
def show(directory: Path, json_output: bool = typer.Option(False, "--json"),
         html: Optional[Path] = typer.Option(None, "--html", help="Export a standalone HTML snapshot.")):
    """Show queue, cloud status, deadline, task history, and current log tail."""
    store = Store(directory)
    if json_output:
        typer.echo(json.dumps(store.read(), indent=2))
    elif html:
        import io
        snapshot = Console(record=True, width=120, file=io.StringIO())
        snapshot.print(board(store))
        snapshot.save_html(str(html), inline_styles=True, theme=MONOKAI)
        console.print("Saved snapshot: " + str(html), markup=False)
    else:
        console.print(board(store))


@app.command()
@errors
def watch(directory: Path, max_duration: str = typer.Option("7d", "--max-duration")):
    """Live board. Exits at worker completion or its time limit; never submits."""
    store = Store(directory)
    until = min(time.time() + duration(max_duration), store.read()["deadline"] + 180)
    with Live(board(store), console=console, refresh_per_second=1) as live:
        while time.time() < until:
            live.update(board(store))
            if store.read()["status"] == "finished":
                break
            time.sleep(1)


@app.command()
@errors
def logs(directory: Path, task_id: str, lines: int = typer.Option(30, "--lines", min=1, max=1000)):
    """Read the saved stdout/stderr tail for a task, including after completion."""
    store = Store(directory)
    Store.task(store.read(), task_id)
    typer.echo(tail(store.root / "tasks" / task_id / "console.log", lines))


@app.command("run")
@errors
def run_worker(directory: Path):
    """Run the worker here, for local validation or inside a worker container."""
    raise typer.Exit(worker(directory))


@app.command()
@errors
def submit(directory: Path, config: Path,
           yes: bool = typer.Option(False, "--yes", "-y"),
           python: str = typer.Option("python3", "--python", help="Worker image Python executable.")):
    """Submit one cloud job and start its detached deadline guard on this host."""
    from cryri.config import CryConfig
    from cryri.api import ApiError
    from .cloud import submit as submit_cloud
    store = Store(directory)
    cfg = CryConfig(**yaml.safe_load(config.read_text()))
    console.print(board(store))
    console.print("%s • %s • %s" % (cfg.cloud.region, cfg.cloud.instance_type, cfg.container.image), markup=False)
    if not yes and not Confirm.ask("Submit this queue and start its deadline guard?", default=False):
        raise typer.Exit()
    try:
        job_id = submit_cloud(store, cfg, python)
    except ApiError as exc:
        console.print("Cloud submission failed or is uncertain. Inspect queue.json and the provider job list before retrying.", style="red")
        raise typer.Exit(1) from exc
    console.print("Submitted " + job_id, markup=False)


@app.command(hidden=True)
@errors
def guard(directory: Path):
    """Reconnect the bounded guard for an existing, saved cloud job."""
    from .cloud import guard as run_guard
    raise typer.Exit(run_guard(Store(directory)))


def main():
    app()
