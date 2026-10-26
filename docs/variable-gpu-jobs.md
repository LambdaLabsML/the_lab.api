# Variable-size GPU jobs

One resource pool can contain eight GPUs while individual experiments reserve
one, two, four, or all eight. Set the pool's total `capacity` to `8` and request
the experiment's count with `requirements.units`.

For example, create a Slurm pool with `PUT /api/v1/resources/shared-gpu`:

```json
{
  "name": "shared-gpu",
  "kind": "slurm",
  "unit_kind": "gpu",
  "capacity": 8,
  "jobs_per_unit": 1.0,
  "tags": ["shared-gpu"],
  "executor_config": {
    "ssh_host": "local",
    "partition": "YOUR_GPU_PARTITION"
  }
}
```

Use `ssh_host: "local"` when the Lab server can submit Slurm jobs directly;
otherwise supply your existing SSH host alias. Replace the partition placeholder
and add your cluster's account/QoS or other existing defaults as needed. This
configuration belongs in the `resources` array of `.the_lab/queue.json` when
configuring the queue as a file instead of through the API.

Keep `jobs_per_unit: 1.0` for a one-GPU default and up to eight concurrent
one-GPU jobs. Setting it to `0.125` would instead make eight GPUs the default
and limit the pool to one concurrent job, including explicitly smaller jobs.

Create a one-GPU experiment using `POST /api/v1/ideas/<id>/experiments`:

```json
{
  "description": "One GPU",
  "script_content": "#!/bin/bash\npython train.py\n",
  "requirements": {"kind": "gpu", "tags": ["shared-gpu"], "units": 1}
}
```

For an eight-GPU experiment, change `units` to `8`. The same field can live in
`meta.requirements`, including per-entry metadata in batch creation or clone
overrides. Use `units`, not a `gpus` field in requirements or Slurm options.
Omitting `units` uses the matched pool's default; the legacy value `0` retains
that meaning. Negative counts, booleans and fractional counts are rejected.

The Lab reserves the requested number of logical units before submission.
An eight-GPU experiment waits until all eight are free; it is not partially
allocated. Mixed jobs can share the pool while their reservations fit, such as
one one-GPU job and one seven-GPU job. The pool does not preempt running work
to make room for a larger job.

For Slurm, the actual reservation determines `#SBATCH --gres=gpu:N`, overriding
any fixed `executor_config.gpus` default for that dispatch. Slurm chooses the
physical GPU IDs; the Lab does not impose its logical IDs through
`CUDA_VISIBLE_DEVICES`. With the default single-task allocation, requesting
eight GPUs requires a Slurm node that can supply eight; this is not automatic
multi-node distributed training. Slurm still controls physical availability,
while `capacity` is this Lab's reservation budget.

For local GPU pools, the same requirements reserve physical local GPU slots and
set `CUDA_VISIBLE_DEVICES` to those assigned IDs.
