"""GPU policy using simulated telemetry; these tests allocate no GPUs."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner
from cryri.queue import gpu, runtime
from cryri.queue.cli import app


def sample(state='idle', ids=('GPU-0',)):
    return dict(state=state, devices=[dict(uuid=i, gpu_percent=5 if state=='active' else 0, memory_percent=0) for i in ids], error=None)


def test_one_hour_defaults_and_two_hour_cap(tmp_path):
    store=runtime.Store(tmp_path/'queue')
    state=store.init('gpu')
    assert state['idle_timeout']==state['gpu_idle_timeout']==3600
    with pytest.raises(ValueError):
        runtime.Store(tmp_path/'bad').init('bad',gpu_idle_timeout=7201)
    assert not (tmp_path/'bad'/'queue.json').exists()
    target=tmp_path/'cli'
    result=CliRunner().invoke(app,['init',str(target),'--gpu-idle-timeout','1h','--gpu-ids','0,GPU-test'])
    assert result.exit_code==0,result.output
    assert runtime.Store(target).read()['gpu_ids']=='0,GPU-test'


@pytest.mark.parametrize('output,expected',[
 ('GPU-0, 0, 0\nGPU-1, 0, 0\n','idle'),
 ('GPU-0, 0, 0\nGPU-1, 3, 0\n','active'),
 ('GPU-0, 0, 5\n','active'),
 ('GPU-0, N/A, N/A\n','unknown'),
 ('GPU-0, 0, 0\nGPU-1, N/A, 0\n','unknown'),
 ('GPU-0, nan, 0\n','unknown'),
 ('GPU-0, 101, 0\n','unknown'),
 ('GPU-0, 0, 0\nGPU-0, 0, 0\n','unknown'),
 ('','unknown'),
 ('malformed','unknown'),
])
def test_gpu_samples_require_complete_valid_telemetry(monkeypatch,output,expected):
    run=Mock(return_value=Mock(returncode=0,stdout=output))
    monkeypatch.setattr(gpu.subprocess,'run',run)
    assert gpu.sample_gpus('GPU-0')['state']==expected
    command=run.call_args.args[0]
    assert '--id=GPU-0' in command
    assert '--query-gpu=uuid,utilization.gpu,utilization.memory' in command
    assert run.call_args.kwargs['timeout']==2


@pytest.mark.parametrize('error',[FileNotFoundError(), subprocess.TimeoutExpired('nvidia-smi',2)])
def test_unavailable_probe_is_unknown(monkeypatch,error):
    monkeypatch.setattr(gpu.subprocess,'run',Mock(side_effect=error))
    assert gpu.sample_gpus()['state']=='unknown'


def test_idle_expiry_and_activity_reset():
    values=iter([sample(),sample(),sample('active'),sample(),sample(),sample()])
    monitor=gpu.GpuIdleMonitor(2,sample=lambda _:next(values))
    for now in range(5):
        monitor.refresh(now=now)
        assert not monitor.expired
    monitor.refresh(now=5)
    assert monitor.expired and monitor.snapshot['idle_seconds']==2


def test_unknown_telemetry_resets_consecutive_idle_interval():
    values=iter([sample(),sample(),dict(state='unknown',devices=[],error='missing'),sample(),sample(),sample()])
    monitor=gpu.GpuIdleMonitor(2,sample=lambda _:next(values))
    for now in range(5):
        monitor.refresh(now=now)
        assert not monitor.expired
    monitor.refresh(now=5)
    assert monitor.expired


def test_stale_samples_and_device_changes_are_not_idle():
    monitor=gpu.GpuIdleMonitor(2,sample=lambda _:sample())
    monitor.refresh(now=0)
    monitor.refresh(now=10)
    assert not monitor.expired and monitor.snapshot['idle_seconds']==0
    monitor.sample=lambda _:sample(ids=('GPU-1',))
    monitor.refresh(now=11)
    assert monitor.snapshot['state']=='unknown' and not monitor.expired


def fake_smi(tmp_path,text):
    binary=tmp_path/'nvidia-smi'
    binary.write_text('#!'+sys.executable+'\nprint('+repr(text)+')\n')
    binary.chmod(0o755)
    return dict(os.environ, PATH=str(tmp_path)+os.pathsep+os.environ.get('PATH',''))


@pytest.mark.parametrize('telemetry,expected,exit_code',[
 ('GPU-0, 0, 0','gpu_idle_timeout',1),
 ('GPU-0, N/A, N/A','succeeded',0),
 ('GPU-0, 0, 6','succeeded',0),
])
def test_standalone_worker_gpu_policy_then_next_task(tmp_path,telemetry,expected,exit_code):
    store=runtime.Store(tmp_path/'queue')
    store.init('simulated GPU',ttl=20,gpu_idle_timeout=1)
    first=store.add('CPU-only phase',[sys.executable,'-c','import time; time.sleep(2.5)'])
    second=store.add('next task',[sys.executable,'-c',"print('NEXT_TASK_OK')"])
    # Exercise the exact two-file worker snapshot used by cloud submission.
    shutil.copyfile(Path(runtime.__file__),store.root/'runtime.py')
    shutil.copyfile(Path(gpu.__file__),store.root/'queue_gpu.py')
    result=subprocess.run([sys.executable,str(store.root/'runtime.py'),str(store.root)],
                          env=fake_smi(tmp_path,telemetry),capture_output=True,text=True,timeout=15)
    assert result.returncode==exit_code,result.stdout+result.stderr
    state=store.read()
    assert [t['status'] for t in state['tasks']]==[expected,'succeeded']
    assert state['reason']=='empty'
    assert 'NEXT_TASK_OK' in (store.root/'tasks'/second/'console.log').read_text()
    saved=json.loads((store.root/'tasks'/first/'result.json').read_text())
    assert saved['gpu']['state'] in ('idle','unknown','active')


def test_legacy_queue_does_not_silently_enable_gpu_policy(tmp_path):
    store=runtime.Store(tmp_path/'legacy')
    store.init('legacy')
    with store.transaction() as state:
        del state['gpu_idle_timeout']
    monitor=gpu.GpuIdleMonitor(store.read().get('gpu_idle_timeout'))
    assert not monitor.refresh(now=100000)
    assert monitor.snapshot['state']=='disabled'
