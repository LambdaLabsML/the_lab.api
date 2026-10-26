"""Per-experiment Slurm sizing for shared, model-independent resource pools."""
from __future__ import annotations

import re

from ..queue import _validate_executor_config


OPTION_KEYS = frozenset({
    "mem", "time", "qos", "ntasks", "cpu_profile",
    "cpus_per_task", "threads_per_core", "cpu_bind",
})
ALLOCATION_KEYS = OPTION_KEYS | {"gpus"}


def validate_slurm_options(options: object) -> dict:
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise ValueError("meta.slurm_options must be an object")
    unknown = set(options) - OPTION_KEYS
    if unknown:
        raise ValueError(f"unsupported meta.slurm_options keys: {sorted(unknown)}")
    for key in ("ntasks", "cpus_per_task", "threads_per_core"):
        value = options.get(key)
        if value is not None and (type(value) is not int or not 1 <= value <= 4096):
            raise ValueError(f"meta.slurm_options.{key} must be an integer in [1, 4096]")
    mem = options.get("mem")
    if mem is not None and (not isinstance(mem, str) or not re.fullmatch(r"[1-9][0-9]*[KMGT]?", mem)):
        raise ValueError("meta.slurm_options.mem must be a positive Slurm memory size, e.g. 300G")
    duration = options.get("time")
    if duration is not None and (
        not isinstance(duration, str)
        or not re.fullmatch(r"(?:[0-9]+-)?[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]", duration)
        or not any(c in "123456789" for c in duration)
    ):
        raise ValueError("meta.slurm_options.time must be a positive [days-]HH:MM:SS duration")
    qos = options.get("qos")
    if qos is not None and (not isinstance(qos, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", qos)):
        raise ValueError("meta.slurm_options.qos must be a Slurm QoS name")
    # CPU profiles are validated after merging with pool defaults. This allows
    # changing just memory/time without restating a pool's paired_24 profile.
    return dict(options)


def slurm_executor_config(resource, meta: dict, assigned: list[int] | None = None) -> dict:
    """Merge sizing only; transport, paths and launchers remain pool-owned.

    Active runs use a frozen sizing receipt during recovery and control. GPU
    reservations map to the same number of GPUs requested from Slurm; CPU
    reservations must cover the requested task CPUs.
    """
    config = dict(resource.executor_config or {})
    frozen = meta.get("slurm_allocation") if assigned is None else None
    if frozen is not None:
        if not isinstance(frozen, dict) or set(frozen) - ALLOCATION_KEYS:
            raise ValueError("invalid server-owned slurm_allocation receipt")
        config.update(frozen)
    else:
        config.update(validate_slurm_options(meta.get("slurm_options")))
    if config.get("ntasks") is None:
        config["ntasks"] = 1
    _validate_executor_config(config)
    if assigned is not None:
        if (not assigned or any(type(unit) is not int or not 0 <= unit < resource.capacity for unit in assigned)
                or len(set(assigned)) != len(assigned)):
            raise ValueError("Slurm allocation needs distinct reserved units within the resource capacity")
        if resource.unit_kind == "gpu":
            config["gpus"] = len(assigned)
        elif resource.unit_kind == "cpu":
            required = int(config.get("ntasks") or 1) * int(config.get("cpus_per_task") or 1)
            if len(assigned) < required:
                raise ValueError(f"CPU requirements.units must be >= {required} for this Slurm allocation")
            config["gpus"] = 0
    return config


def allocation_receipt(config: dict) -> dict:
    # Include absent fields to keep subsequent default changes from altering
    # the allocation's sizing when the API server reattaches after a restart.
    return {key: config.get(key) for key in sorted(ALLOCATION_KEYS)}
