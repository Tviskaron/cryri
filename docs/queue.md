# Live task queues (opt-in)

`cryri.queue` runs several sequential computing tasks inside **one cloud job**.
Add or edit pending work while the worker is busy. The module is available as
`cryri-queue`, `cr queue`, and `python -m cryri.queue`; all use the same code.
Existing `cr submit`, setup hooks, and batch behavior are preserved, including
command lists and `container.parallel` from the installed parallel-execution branch. No daemon, new service, or extra dependency is installed.

## Lifecycle

- Initialize a fresh directory on storage shared by the submission host and the
  worker. One queue belongs to one cloud job, one worker, and one process slot.
  A task can itself use several GPUs within that worker.
- Tasks run in order. Nonzero exits, process crashes, launch errors, and task
  timeouts are recorded; the next task runs. No automatic retries or replay.
- **Empty queue: exit immediately**, even when paused. Admission and closure
  share a lock: an addition either joins the live queue or is rejected as closed.
- Pause stops dispatch after the current task finishes. Idle waiting is bounded
  by `--idle-timeout` (default **1h**, maximum **2h**). Resume does not reset a
  continuous idle interval unless a task actually starts. There is no empty
  keepalive mode or infinite sleep loop.
- `--ttl` defaults to **1d**, with a hard configuration maximum of **7d**.
  The deadline starts at initialization, includes preparation and cloud pending
  time, and cannot be extended by additions, edits, pause, resume, or reconnects.
  Tasks have their own finite timeout and are also bounded by the job deadline.
- Task termination sends TERM to its process group, then KILL after up to two
  seconds. Foreground tasks must not daemonize or escape their process group.
  There is no automatic continuation after loss of the whole worker/container.

The worker checks the deadline independently. Cloud submission also launches a
**detached guard on the submission host**, surviving terminal/SSH disconnects.
The guard cancels the saved, exact job ID at deadline, on stop, or after stale
worker activity. It waits a bounded period for terminal confirmation and records
an unresolved error if the API cannot confirm it. A host reboot requires
reconnecting the guard; `watch` is read-only and does not replace it.

The current Cryri API/config has no verified provider-enforced job deadline.
These are worker and submission-host controls, **not a provider-side guarantee**
during simultaneous host/worker outages or unavailable cloud cancellation APIs.
Cancellation and cleanup can lag the deadline by API latency and the short TERM
grace. Do not advertise stronger enforcement until the backend supports it.

## Install the queue feature branch

The queue is currently on `feat/live-task-queue`; `main` does not contain it.
Install the whole Cryri package, not a separate package named cryri-queue:

```bash
uv tool install --force 'git+https://github.com/Tviskaron/cryri.git@feat/live-task-queue'
cr queue --help
cryri-queue --help
cryri --help
```

For a reproducible deployment, replace the branch name with its verified commit
hash and record that hash. Inspect `uv tool list --show-paths` first and preserve
the existing UV_TOOL_DIR/UV_TOOL_BIN_DIR so old aliases continue to resolve. A
plain `uv tool install cryri` or default-branch Git install does not select this
feature. The package supplies `cr`, `cryri`, and `cryri-queue` together.

## GPU inactivity

New queues default to `--gpu-idle-timeout 1h` (maximum **2h**). While a task is
running, the worker queries NVIDIA GPU and memory-controller utilization about
once per second with a bounded query timeout. If every monitored device reports
zero compute and memory activity for the full interval, it terminates that task's
process group, saves `gpu_idle_timeout`, and dispatches the next queued task.
The timer starts afresh for each task; an empty queue still exits immediately.
Any positive utilization on any monitored device resets the interval. Allocated
VRAM alone does not count as activity. CPU-only preparation counts toward the
GPU inactivity limit when valid readings confirm idle GPUs.

The default scope is all GPUs visible to `nvidia-smi` in the worker container.
Use `init --gpu-ids 0,1` or worker-visible UUIDs to explicitly scope it when a
container can see other allocations. Respect scheduler visibility; never copy
physical IDs from the submission notebook. GPU UUIDs and sampled percentages
are saved with each task's result and shown in the board's GPU activity status.

Missing drivers, no devices, query timeouts, unsupported/N/A readings (including
unsupported MIG utilization), device-set changes and gaps in observations are
**unknown**, not idle. They reset the consecutive inactivity interval, so CPU-only
workers and telemetry outages do not receive a false GPU idle kill. Task timeout
and job TTL still apply. This is sampled utilization, not proof of application
progress; brief activity between samples may be missed. See NVIDIA's
[nvidia-smi telemetry definitions](https://docs.nvidia.com/deploy/nvidia-smi/).

Queues created before this feature retain their original behavior; they are not
silently migrated while running. Create a fresh queue to use the new default.

## Quick start (on the submission host)

Use compatible tasks: the image, hardware, mounts, and base environment cannot
change while a job runs. Prepare dependencies before submission. Shell setup can
be an explicit task; queue submission intentionally rejects ordinary setup/uv
hooks and `run_from_copy`, which would hide mutable queue updates.

```bash
cryri-queue init /shared/experiment/queue-001 --name 'Evaluation sweep' --ttl 1d
cryri-queue add /shared/experiment/queue-001 --name 'Seed 1' --timeout 3h --cwd /shared/project -- python3 -u evaluate.py --seed 1
cryri-queue add /shared/experiment/queue-001 --name 'Seed 2' --timeout 3h --cwd /shared/project -- python3 -u evaluate.py --seed 2
cryri-queue submit /shared/experiment/queue-001 resources.yaml -y
cryri-queue watch /shared/experiment/queue-001
```

The resource file uses the existing config schema, with **no container command**:

```yaml
container:
  image: YOUR_COMPATIBLE_IMAGE
  work_dir: /shared/experiment/queue-001
  run_from_copy: false
cloud:
  region: SR006
  instance_type: cpu.2C.8G
  n_workers: 1
  processes_per_worker: 1
  description: your-unique-queue-description
```

The worker requires Python 3.8+ and POSIX process groups. Use `submit --python`
to select its interpreter. Its runner is copied into the queue directory, is
stdlib-only (`runtime.py` plus `queue_gpu.py`), and does not require Cryri or gateway credentials in the image.
The submission host requires the normal Cryri gateway environment. Queue paths
must exist at the **same absolute path** in the host and container. Storage must
support cross-host `flock` and atomic rename; validate that on a new filesystem.
Readers and writers use the same lock so a remote replacement cannot invalidate
a state file while it is being read. Heartbeats write at most once per second.
Do not use local disk, object-store mounts without locking, or overwrite JSON by
hand. Commands and logs can contain task data; use the normal private run storage
and avoid embedding secrets in command arguments.

## Edit and control

`add` prints a stable task ID. `show --json` returns the revision and full state.

```bash
cryri-queue show /shared/experiment/queue-001
cryri-queue edit /shared/experiment/queue-001 TASK_ID --name 'Seed 3' --timeout 2h -- python3 -u evaluate.py --seed 3
cryri-queue order /shared/experiment/queue-001 QUEUED_ID_2 QUEUED_ID_1
cryri-queue cancel /shared/experiment/queue-001 TASK_ID
cryri-queue pause /shared/experiment/queue-001
cryri-queue resume /shared/experiment/queue-001
cryri-queue drain /shared/experiment/queue-001
cryri-queue stop /shared/experiment/queue-001
```

- Edit and reorder only pending tasks. `order` requires every pending ID exactly
  once. `--if-revision N` on add/edit/order/cancel rejects a stale edit.
- Running task commands and saved completed results are immutable. Cancellation
  of an active task ends its process group, then continues the queue.
- Drain closes new admissions, resumes dispatch, and finishes existing work.
  Stop terminates the active task and cancels pending work. The guard also handles
  stop while the cloud job is still pending.
- Retry deliberately with a new `add` command/ID while open, or a fresh queue
  after closure; never reset a started queue to replay uncertain work.
- Pass arguments after `--`. For pipelines and redirections, use a saved script:
  `-- bash /shared/project/task.sh`. Arguments are not evaluated as shell code.

## Move unfinished work to a replacement job

Job B can start on a separate allocation while A still runs. Both jobs must use
this version of the worker and see the same persistent paths. B prepares first,
then requests a handoff. No background service or automatic job submission is
needed.

```bash
# When constructing A, opt in only commands that can safely resume themselves.
cryri-queue add /shared/A --name train --resumable -- python3 /shared/train.py

# Construct B with its own resource config and fixed lifetime.
cryri-queue init /shared/B --ttl 7d
cryri-queue add /shared/B --name prepare -- bash /shared/prepare.sh
cryri-queue takeover /shared/B /shared/A --wait 10m
cryri-queue submit /shared/B resources-b.yaml -y
```

`takeover B A` **appends B's final preparation task**. It does not stop A when
called on the submission host. B needs only Python; `--python` selects the
interpreter inside its image. Keep this task last, and make preparation exit
nonzero if dependencies, GPU setup, or shared checkpoints are unavailable.

Once B reaches that task:

1. All earlier B tasks must have succeeded. A's task list is frozen; A cannot
   dispatch its next experiment. Only `stop` is accepted during the handoff.
2. For a task marked `--resumable`, A touches its `CRYRI_STOP_FILE`. The task
   must finish a safe update, save a complete checkpoint, close its workers,
   and exit **75**. A normal exit **0** means the task is complete. A task without
   `--resumable` is allowed to finish; it is not interrupted for handoff.
3. After the active process group has exited, A ends with reason `handoff`.
   B imports the checkpointed task first, then all pending tasks in their exact
   order. Completed tasks are not copied. Each imported task has a new attempt
   ID and an `origin` pointing to A's task; A retains all logs and results.
4. B runs the same command and working directory. The command must load its
   checkpoint from shared storage. Its remaining task-time budget is preserved;
   B's own deadline, task timeout, and GPU inactivity limit still apply.

The training-side contract is deliberately small:

```python
stop_file = Path(os.environ["CRYRI_STOP_FILE"])
state = load_checkpoint_if_present(shared_checkpoint)
while not finished(state):
    state = train_one_update(state)
    if stop_file.exists():
        save_checkpoint_atomically(state, shared_checkpoint)  # Include optimizer/RNG state.
        close_training_workers()
        raise SystemExit(75)
save_checkpoint_atomically(state, shared_checkpoint)
```

For distributed training, all ranks must agree to stop at the same safe boundary.
Exit 75 is the application's promise that its checkpoint is ready; Cryri does
not validate model or optimizer files. An unexpected exit 75 without a handoff
is a failure. Each attempt gets a fresh stop-file path, so an old request cannot
stop the resumed task.

If B's preparation fails, A is untouched. If A fails, either job is stopped,
or the wait expires, B does not start A's work. After a request, A stays frozen
even if B disappears; inspect both queues before manual recovery. The transfer
is bound to one destination and imports all tasks in one atomic state update,
so retrying an interrupted commit cannot duplicate the queue. Original task
records remain in A if transfer is incomplete. There is no automatic rollback
or crash replay.

Each job keeps its original maximum seven-day lifetime, including provider queue
waiting. Handoff waiting is bounded by `--wait` (default 10m, maximum 2h) and the
existing stricter timeouts. This command neither submits the next replacement
nor upgrades an existing running worker. A completed handoff releases A through
the normal cloud guard; it does not require both allocations to share GPUs.

## Observe and recover

The live Rich board shows cloud status and observation age, worker heartbeat,
fixed deadline, remaining time, queue mode, ordered tasks, durations, exit codes,
and the active task's actual output tail. It labels stale worker activity. It
exits when the worker finishes or its own finite observation limit is reached.

```bash
cryri-queue show /shared/experiment/queue-001 --html queue-snapshot.html
cryri-queue logs /shared/experiment/queue-001 TASK_ID --lines 50
cryri-queue show /shared/experiment/queue-001 --json
```

HTML is an explicit **snapshot**, not a live service. It needs no server.
Use `watch` in a descriptive tmux pane with `remain-on-exit off`; detaching does
not stop the cloud job. Reconnect the board freely. To restore the guard after a
submission-host restart, run `python -m cryri.queue guard DIR` in a detached tmux
pane with the same environment and installation; its lock prevents duplicates.

An uncertain submission is never retried automatically. Inspect the unique
provider description and job list to resolve the accepted ID before recovery.
Do not create a replacement job merely to restore observation. The queue stores
`job_name` immediately after a confirmed response. If a response is lost, the
accepted ID may require manual reconciliation with the provider.

Durable evidence:

| File | Meaning |
| --- | --- |
| `queue.json` | Atomic state, task order/history, timestamps, cloud observations |
| `job_name`, `resources.json` | Exact job identity and resource choices |
| `runtime.py`, `queue_gpu.py` | Frozen worker and GPU monitor for this run |
| `console.log`, `guard.log` | Worker lifecycle and bounded cloud guard output |
| `tasks/ID/task.json` | Command/cwd/timeout snapshot at task start |
| `tasks/ID/console.log`, `result.json`, `exit_code` | Per-task logs and result |
| `exit_code` | Aggregate worker result: 0 success, 1 task failure, 124 deadline/idle, 130 stop |

Tasks receive `CRYRI_TASK_DIR`, `CRYRI_QUEUE_DIR`, and `CRYRI_TASK_ID` for artifact
paths. Requested task cancellations are visible and do not count as failures;
failed/timed-out/GPU-idle tasks make the final aggregate exit nonzero despite continuation.
Check each requested result, the worker exit, and cloud terminal status separately.
A missing job or stale heartbeat is unresolved, never proof of completion.

Local verification (no cloud submission): `cryri-queue run DIR`.
