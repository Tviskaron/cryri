# Live task queues (opt-in)

`cryri.queue` runs several sequential computing tasks inside **one cloud job**.
Add or edit pending work while the worker is busy. The module is available as
`cryri-queue`, `cr queue`, and `python -m cryri.queue`; all use the same code.
Existing `cr submit`, configuration models, setup hooks, and batch behavior are
unchanged. No daemon, new service, or extra dependency is installed.

## Lifecycle

- Initialize a fresh directory on storage shared by the submission host and the
  worker. One queue belongs to one cloud job, one worker, and one process slot.
  A task can itself use several GPUs within that worker.
- Tasks run in order. Nonzero exits, process crashes, launch errors, and task
  timeouts are recorded; the next task runs. No automatic retries or replay.
- **Empty queue: exit immediately**, even when paused. Admission and closure
  share a lock: an addition either joins the live queue or is rejected as closed.
- Pause stops dispatch after the current task finishes. Idle waiting is bounded
  by `--idle-timeout` (default and maximum **2h**). Resume does not reset a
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
stdlib-only, and does not require Cryri or gateway credentials in the image.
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
| `runtime.py` | Frozen worker implementation for this run |
| `console.log`, `guard.log` | Worker lifecycle and bounded cloud guard output |
| `tasks/ID/task.json` | Command/cwd/timeout snapshot at task start |
| `tasks/ID/console.log`, `result.json`, `exit_code` | Per-task logs and result |
| `exit_code` | Aggregate worker result: 0 success, 1 task failure, 124 deadline/idle, 130 stop |

Tasks receive `CRYRI_TASK_DIR`, `CRYRI_QUEUE_DIR`, and `CRYRI_TASK_ID` for artifact
paths. Requested task cancellations are visible and do not count as failures;
failed/timed-out tasks make the final aggregate exit nonzero despite continuation.
Check each requested result, the worker exit, and cloud terminal status separately.
A missing job or stale heartbeat is unresolved, never proof of completion.

Local verification (no cloud submission): `cryri-queue run DIR`.
