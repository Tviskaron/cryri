"""Conservative, dependency-free GPU inactivity telemetry for queue workers."""
import csv
import io
import math
import subprocess
import time

POLL_SECONDS = 1
MAX_SAMPLE_GAP = 5


def sample_gpus(gpu_ids=None):
    """Query visible/explicitly scoped NVIDIA devices; missing data is unknown."""
    command = ['nvidia-smi', '--query-gpu=uuid,utilization.gpu,utilization.memory',
               '--format=csv,noheader,nounits']
    if gpu_ids:
        command.append('--id=' + gpu_ids)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=2,
                                check=False, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            return dict(state='unknown', devices=[], error='nvidia-smi query failed')
        devices = []
        seen = set()
        for row in csv.reader(io.StringIO(result.stdout)):
            if len(row) != 3:
                raise ValueError('Invalid GPU telemetry row')
            device, compute, memory = (field.strip() for field in row)
            compute, memory = float(compute), float(memory)
            if not device or device in seen or any(not math.isfinite(v) or not 0 <= v <= 100 for v in (compute, memory)):
                raise ValueError('Invalid GPU telemetry values')
            seen.add(device)
            devices.append(dict(uuid=device, gpu_percent=compute, memory_percent=memory))
        if not devices:
            return dict(state='unknown', devices=[], error='No GPU telemetry available')
        active = any(d['gpu_percent'] > 0 or d['memory_percent'] > 0 for d in devices)
        return dict(state='active' if active else 'idle', devices=devices, error=None)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return dict(state='unknown', devices=[], error='GPU telemetry unavailable: ' + type(exc).__name__)


class GpuIdleMonitor:
    """Only consecutive complete zero-utilization samples count as inactivity."""
    def __init__(self, timeout, gpu_ids=None, sample=None):
        self.timeout = timeout
        self.gpu_ids = gpu_ids
        self.sample = sample or sample_gpus
        self.next_sample = 0
        self.last_sample = None
        self.idle_since = None
        self.device_ids = None
        self.snapshot = dict(state='waiting' if timeout is not None else 'disabled',
                             limit_seconds=timeout, idle_seconds=0, devices=[])
        self.expired = False

    def refresh(self, now=None):
        """Return whether a new snapshot was produced; never expire on stale data."""
        started = time.monotonic() if now is None else now
        if self.timeout is None or started < self.next_sample:
            return False
        result = self.sample(self.gpu_ids)
        observed = time.monotonic() if now is None else now
        if self.last_sample is not None and observed - self.last_sample > MAX_SAMPLE_GAP:
            self.idle_since = None
        self.last_sample = observed
        self.next_sample = observed + POLL_SECONDS
        ids = {device['uuid'] for device in result['devices']}
        if result['state'] != 'unknown':
            if self.device_ids is None:
                self.device_ids = ids
            elif ids != self.device_ids:
                result = dict(state='unknown', devices=result['devices'], error='GPU device set changed; inactivity is unverified')
        if result['state'] == 'idle':
            self.idle_since = observed if self.idle_since is None else self.idle_since
        else:
            # An outage is not proof of uninterrupted inactivity; require a fresh interval.
            self.idle_since = None
        idle_seconds = observed - self.idle_since if self.idle_since is not None else 0
        self.expired = result['state'] == 'idle' and idle_seconds >= self.timeout
        self.snapshot = dict(result, sampled_at=time.time(), idle_seconds=idle_seconds,
                             limit_seconds=self.timeout)
        return True
