"""Agent-assisted queue setup, validated before publishing the proposed config."""
from __future__ import annotations

from dataclasses import asdict
import json
import math
from pathlib import Path

from . import cli_prompts, queue


def ask_preferences(repo: Path):
    existing = (repo / '.the_lab' / 'queue.json').exists()
    mode = cli_prompts.choose('How should experiments run?', [
        ('Locally on this machine', 'local'),
        ('On Slurm (on this machine or through SSH)', 'slurm'),
        ('Other remote machines, or a mix of resources', 'custom'),
        ('Keep the current queue' if existing else 'Configure the queue later', 'keep'),
    ], default='keep' if existing else 'local')
    if mode in (None, 'keep'):
        return None
    hint = ('Concurrency, CPU/GPU limits, or other preferences (optional)' if mode == 'local' else
            'Describe hosts/SSH aliases, Slurm partitions/account, CPU/GPU slots, job limits and paths (unknowns are OK)')
    return {'mode': mode, 'details': cli_prompts.text(hint)}


def instructions(repo: Path, candidate: Path, preferences: dict) -> str:
    return f'''First configure the experiment queue. The user chose {preferences['mode']}.
Their execution preferences: {preferences['details'] or 'No additional execution details were supplied.'}
Read the existing {repo / '.the_lab/queue.json'} if present, preserving unrelated pools/settings.
Write the proposed configuration ONLY to {candidate}; the CLI will validate and publish it
as .the_lab/queue.json. Do not edit the live queue file yourself.
The JSON shape is:
{{"resources":[{{"name":"local","kind":"local","unit_kind":"none","capacity":1,
"jobs_per_unit":1.0,"tags":[],"executor_config":{{}}}}],
"queue":{{"paused":false,"dispatch_interval_s":2.0}}}}
Supported resource kinds are local and slurm; unit_kind is gpu, cpu, or none.
The installed resource schema is in {Path(queue.__file__)}; consult it as needed.
Capacity is a positive integer; jobs_per_unit is > 0 and <= 1, so 0.25 means
four units per job. Do not put derived fields such as max_parallel_jobs in JSON.
For a shared eight-GPU pool with variable-size jobs, use capacity=8 and
jobs_per_unit=1.0. Individual experiments request requirements.units=1 through 8;
the Slurm executor submits their actual reservation as --gres=gpu:N. Do not
reduce jobs_per_unit to 0.125 unless eight GPUs should be the pool's default
and even explicitly smaller jobs should be limited to one concurrent job.
For local resources, inspect local hardware read-only; use nvidia-smi -L if available.
Without GPUs or explicit concurrency preferences, use one local slot, not every CPU core.
Slurm executor_config accepts ssh_host ("local" for local submission or the user's SSH
alias), partition, qos, account, ntasks, cpus_per_task, gpus, mem, time,
git_repo_path, remote_base, slurm_conf, base_venv_path and callback_url.
For CPU-only Slurm jobs set gpus=0 explicitly.
Only use provided or verified hosts, partitions, accounts, paths and resource limits.
Read-only Slurm discovery is OK; remote discovery is limited to user-named hosts,
using SSH BatchMode and a short connection timeout. Do not change SSH configuration.
Plain remote SSH execution without Slurm is not a supported executor: explain this
and leave the queue paused rather than pretending a local pool runs remotely.
If essential settings are unknown, write a valid paused queue (empty resources are
allowed while paused), and explain exactly what is missing. Never invent remote defaults.
Do not submit jobs, start services, launch experiments, install packages, or change
files beyond the explicitly allowed setup files. Summarize the resource pools and
parallelism, whether the queue is paused, and any missing configuration.
'''


def validate_proposal(path: Path):
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {'resources', 'queue'}:
        raise ValueError('Expected resources and queue objects in queue configuration')
    if not isinstance(data['resources'], list) or not isinstance(data['queue'], dict):
        raise ValueError('resources must be a list and queue must be an object')
    config = queue.QueueConfig(**data['queue'])
    if not isinstance(config.paused, bool):
        raise ValueError('queue.paused must be true or false')
    interval = config.dispatch_interval_s
    if isinstance(interval, bool) or not isinstance(interval, (float, int)) or not math.isfinite(interval) or interval <= 0:
        raise ValueError('dispatch_interval_s must be a finite positive number')
    resources = []
    names = set()
    for record in data['resources']:
        if not isinstance(record, dict):
            raise ValueError('Each resource must be an object')
        resource = queue.Resource(**record)
        if not isinstance(resource.name, str) or not isinstance(resource.executor_config, dict):
            raise ValueError('Resources need a string name and an executor_config object')
        if not isinstance(resource.capacity, int) or isinstance(resource.capacity, bool):
            raise ValueError('Resource capacity must be an integer')
        ratio = resource.jobs_per_unit
        if isinstance(ratio, bool) or not isinstance(ratio, (float, int)) or not math.isfinite(ratio):
            raise ValueError('jobs_per_unit must be a finite number')
        if not isinstance(resource.tags, list) or any(not isinstance(tag, str) for tag in resource.tags):
            raise ValueError('Resource tags must be a list of strings')
        queue._validate_resource(resource)
        if resource.name in names:
            raise ValueError(f'Duplicate resource name: {resource.name}')
        if resource.kind == 'local' and resource.executor_config.get('ssh_host') not in (None, 'local'):
            raise ValueError('A local pool cannot execute on a remote SSH host')
        if resource.kind == 'slurm' and not config.paused and not all(resource.executor_config.get(key) for key in ('ssh_host', 'partition')):
            raise ValueError('An active Slurm pool needs an explicit ssh_host and partition')
        names.add(resource.name)
        resources.append(resource)
    if not resources and not config.paused:
        raise ValueError('A queue with no resources must remain paused')
    return resources, config


def apply_proposal(repo: Path, candidate: Path, previous: bytes | None):
    resources, config = validate_proposal(candidate)
    live = repo / '.the_lab' / 'queue.json'
    current = live.read_bytes() if live.exists() else None
    if current != previous:
        raise ValueError('Queue changed during setup; keeping the latest configuration')
    queue.save_config(repo, resources, config)
    return [(resource.name, resource.kind, resource.max_parallel_jobs) for resource in resources], asdict(config)
