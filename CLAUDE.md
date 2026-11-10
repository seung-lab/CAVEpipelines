# Agent notes

What the other docs don't say. [README.md](README.md) = what it does and how to run it,
[WORKLOADS.md](WORKLOADS.md) = each workload's steps, [cave_pipeline/README.md](cave_pipeline/README.md)
= the commands, [config/README.md](config/README.md) = the settings, [SIZING.md](SIZING.md) = pod
sizes and costs, [terraform/README.md](terraform/README.md) = the cluster,
[ARCHITECTURE.md](ARCHITECTURE.md) = why. The READMEs, WORKLOADS.md and SIZING.md are for people
who run pipelines and may never open the code, so file and function names stay out of them.

## Where things are

| Path | What |
|---|---|
| `cave_pipeline/` | the `pipeline` CLI and the core workers share: `cli.py` parses and presents, `ops.py` changes the cluster, `stages.py` holds each workload as a `Stage`, `manifest.py` builds Jobs, pods and helm values, `config.py` loads the settings |
| `cave_pipeline/distribution/` | what PyChunkedGraph and PCGL2Cache import: the shuffle, the worker harness, the exit codes, the per-chunk lock. A public API: see [RELEASING.md](RELEASING.md) |
| `cave_pipeline/contract.py`, `preflight/` | what a PCG image must follow, and the check of one, read from Docker Hub; its clauses are in `preflight/clauses.py` |
| `cave_pipeline/packing.py`, `rates.py`, `costs.py`, `db/` | pod requests, prices, and the cost and state databases |
| `config/` | the settings; `-c` is the path of a pipeline yaml, whose `dataset:` names the dataset yaml from its own folder |
| `.claude/skills/pre-deploy/` | what to check before a run touches the cluster, as a skill |
| `secrets/` | local secret files, gitignored; `secret_files:` picks which to load |
| `terraform/` | the Autopilot cluster, the workers' service account and its key, written to `secrets/` and revoked by `terraform destroy` |
| `helm/` | the chart of the static infra: service account, ConfigMaps, the optional spot util pod; the CLI renders its values and runs helm |

## The PCG image contract

An image for ingest and meshing is public on Docker Hub, holds `pychunkedgraph` under `/app`, ends
its entrypoints through `os._exit`, has a harness whose env reads and keys line up with what the Job
sets, and setups that take the operator's arguments and read the mounted dataset. The check reads the
image in memory: no tag or package version is ever read. It cannot see runtime faults, a dataset's
content, or images outside Docker Hub.

## Diagnose with the CLI, not kubectl

```shell
pipeline inspect <layer>          # "N ok, N active, N failed attempts" + whether any index is dead
pipeline inspect <layer> <index>  # that pod's log via relevant_log(): anchored at the Traceback
pipeline events <layer>           # scheduling, scale-up, podFailurePolicy
pipeline top <layer>              # per-pod cpu/mem vs request
```

`kubectl logs | grep | tail` shows the traceback's *innermost* frame, so a wrapper exception that
replaced the real one never appears. `relevant_log()` shows the whole failure.

**Capture logs before `pause`/`delete`** — suspending drains the pods and `inspect <index>` then
returns `no pod for index N`.

## `ramp.max` is one pod count, but it spends vCPU

`max_parallelism(ramp_max, completions)` applies the same pod cap to every layer, while
`job.resources.cpu` climbs per layer. Peak draw is `ramp_max × cpu(layer)`, so the same number
costs several times more at the top of the curve than at L2.

**`cpu(layer)` is the *requested* value, not the curve value.** `resources.pack` defaults on and
grows each request to fill the rung it already forced — with the documented curve, L2 1 → 1 but
L3 2 → 2.75, L4 4 → 6.75, L5 8 → 14.75, L6 16 → 30. Read the real number off
`pipeline top <layer>` or `manifest.normalized_requests`; a `ramp.max` sized from the curve
under-counts quota by up to ~1.9x and the layer stalls on capacity mid-run.

L2 holds most of the chunks and most of the wall clock; upper layers self-limit on task count
(`completions` caps parallelism below `ramp_max` once tasks run out). Size `max ≈ headroom /
cpu(L2)` — sizing it so the *widest upper layer* fits leaves L2 running at a fraction of quota
for the longest stretch of the run. Cost is per pod-second, so N× pods = N× sooner at the same
spend, until the backend is the limit.

**Ingest meets that limit first.** A pod of 1 vCPU writes 20,000 to 30,000 rows a second, worked
out from single chunks, and a Bigtable node took at least 100,000 in one ingest, maybe twice that. So
without `ramp.max` it goes by the nodes, `bigtable.feeds`: past `A_NODE` pods for each, N× pods cost
N× and end no sooner. Check it with `pipeline top 2`.

Ingest's `ramp`, sizes, `batch_size` and `batch_divisor` are `config.INGEST`. What the yml says, in
`job` or under `job.workloads.ingest`, counts before them key by key: a file with sizes in `job`
runs its ingest by those.

```shell
gcloud compute regions describe <region> --project <proj> --format=json \
  | jq '.quotas[] | select(.metric=="PREEMPTIBLE_CPUS")'
```

**Only widen a cpu-saturated layer** — check `pipeline top <layer>` first. A layer sitting well
under its request is backend-bound, and widening it only adds retries.

**`ramp.adapt` does both for a driven run**, not for `pipeline submit`, and is on for ingest:
`crowd.py` decides and `ops._resize` asks it at each poll. The driver notes each change, `L2 (ingest)
workers 2000 -> 1500`.
A layer that never leaves its most is fed, has every batch running, or has no metrics: `pipeline
top` tells which.

`pipeline apply` re-scales a running Job (`ramp.max` + resources are excluded from immutable-drift);
while a run adapts its number, only down to a lower `max`.

## Processes come from `PCG_N_PROCESSES`, never `mp.cpu_count()`

`mp.cpu_count()` is `os.cpu_count()` — "CPUs in the **system**", no cgroup awareness, so in a
container it returns the *node's* cores and a small pod forks itself into CFS throttling.
`layer_processes(job, layer)` = the pod's *billed* cpu × `job.processes_per_vcpu` (default **2**),
or one for each chunk it has in hand at first (`chunks_at_once`) where that is more. `harness.py`
reads it and divides it among those chunks; `parallel: false` → 1. Processes that join later
(`crew.py`) come on top, with the same share each.

The 2× is deliberate — a builder waits on Bigtable for about a third of its time, so one worker per
vCPU idles the pod; a small chunk waits longer still. **It is paid in memory:** the pod's request is
split that many ways, and Autopilot's 6.5 GiB/vCPU ceiling caps a worker at ~3.25 GiB. A layer that
OOMs under that ceiling gets more memory, as ingest's 2 GiB/vCPU from L7 up leaves room for. At
the ceiling it is fixed by lowering `processes_per_vcpu`: more memory would raise cpu, which adds
*more* workers. Where chunks are built side by side, a batch that failed is retried one chunk after
another, so an OOM there costs a try.

Env is immutable on a running Job, so this is **not** an `apply` field: it registers as immutable
drift and reaches pods only on a resubmit. `apply` moves cpu/memory alone.

Explicit passing is correct: `sched_getaffinity`/`os.process_cpu_count()` give the affinity mask,
not the CFS quota Autopilot uses; `/sys/fs/cgroup/cpu.max` is cgroup-version-specific.

- **How many chunks a pod came to** is in its last line: `layer 2 batch 17 done: 250 ok, 0
  transient, 0 fatal, 5 at once`.
- **L2 proves nothing about a parent layer** — atomic ingest never shares a chunk.
- **The harness is the image's, the env the operator's.** An image from before
  `PCG_CHUNKS_AT_ONCE` builds one chunk after another; an operator from before refuses a newer
  image (C7), so update both.
- **A `multiprocessing.pool` traceback is a wrapper.** A worker exception is pickled with its
  traceback; when that holds an unpicklable handle the real exception is *replaced* by
  `MaybeEncodingError`, and the innermost line names the wrong culprit.
- Throttled workers miss RPC deadlines, so the backend looks guilty. Check cpu usage vs request
  before believing a `DeadlineExceeded`.
- **Sample before submitting a parent layer**: `pipeline sample <layer> 20` → `pipeline top <layer>`.

## "failed" means retried, not dead

- `status.failed` = pod attempts that exited non-zero; retried per `backoffLimitPerIndex`.
- `status.failedIndexes` = permanent death, bounded by `maxFailedIndexes`.
- `status.completedIndexes` empty = *nothing ever succeeded*, not "lagging".
- Judge by **depth** (is an index on attempt 4 of 5?), not by the retry *rate*.

An index only completes if one pod clears *all* its chunks in a single run, so a high per-chunk
failure rate can yield zero completions while every layer metric still looks busy.

Ingest lock-deferrals (`held by another worker` → `N ok, 1 transient`) are normal and rise as the
grid fills.

## Driver is foreground; Jobs are not

If the driver dies the Jobs keep running — only the *next* layer's submit is lost. Check driver
liveness separately; a Job-only monitor reads a dead driver as healthy, and can't tell a crash
from `pause`.

**Restart with `resume`, never `deploy --oneshot`** — `deploy` calls `start_run()`, minting a new
run_id and deleting Stage rows, detaching cost accounting from the running Job.

Segfaults leave no core (`ulimit -c` 0, apport keeps nothing); `journalctl | grep traps:` has the
kernel record.

**A 401 mid-run is the driver's token, not your login.** The driver authenticates as the worker
GSA from the key `secret_files` names, and the kubernetes client re-mints it through
`Configuration.refresh_api_key_hook` before every request. Clear that hook and a pinned token
dies about an hour in, failing every later call — the kubeconfig's `kubectl` context is
irrelevant either way.

**Vendor facts live in `gke.py`.** Label keys, the Workload-Identity annotation, the Autopilot
billing grid and the billing-catalog ids are defined there and re-exported where callers already
import them; `kube`, `costs` and `manifest` spell no `cloud.google.com` literal of their own.

## Config gotchas

- **Image compatibility is the contract, never a version.** `preflight` reads `images.pcg` from
  Docker Hub (about 13 s, nothing created) before deploy, resume, setup, mesh-meta, submit and
  sample; a pass prints nothing, a breach lists every violation and ends on a `FAIL` verdict.
- **Change what workers receive only in `contract.py`.** `manifest` and `stages` build commands,
  setup argv, env names and the dataset mount from it, so the operator and the check move
  together; an image built to the old contract is then refused rather than dying in the pod.
- No `-c` and no `config/.current` → falls back to `config/pipeline.yml`, which may be **another
  project's graph**. Always pass `-c` for destructive commands (`undeploy`, `delete`, `purge`).
- The running driver holds the `cfg` loaded at `deploy`; editing the yml mid-run does not reach
  later layers. Only `apply` (or a restart) re-reads it.

## Cost: read the rates, measure the usage

While a vCPU costs several times a GiB in the row a run is priced by, a memory over-request looks
alarming on a graph and costs little. The
[ratio floor is 1 GiB/vCPU](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/autopilot-resource-requests),
so requesting under that bills as 1 GiB/vCPU anyway — trimming memory below the floor saves nothing.

Rates live in [rates.csv](cave_pipeline/rates.csv) per (region, compute class) and are refreshed by
a workflow; read them there. Google changes prices, discounts and quotas, so no doc states one as a
fact: it links the page that has today's. Measure usage, don't estimate:
`kubectl get --raw "/apis/metrics.k8s.io/v1beta1/namespaces/default/pods"`, and take real spend from
`pipeline costs <layer>` rather than a burn-rate guess.

## Tasks ≠ chunks

`completions = ceil(chunks / batch_size)`, and `batch_divisor` (default 2) divides `batch_size`
once more with each layer above 2. Label the unit — 250 tasks/min at `batch_size 16` is 4,000
chunks/min.

**Size `batch_size` by task *duration*, not by task count.** An index completes only if one pod
clears every chunk in the batch in a single run, so a task longer than the interval between Spot
preemptions rarely finishes — the layer burns pods and reports near-zero completions while every
other metric looks busy. Budget `batch × per-chunk time` and keep it well inside that interval.

The trap is that one number sets every layer, and per-chunk time is not constant. For ingest,
worked out from single chunks of one dataset:

| layer | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
|---|---|---|---|---|---|---|---|---|---|
| vCPU | 1 | 1 | 1 | 1 | 1 | 8 | 8 | 8 | 8 |
| s a chunk | 1.3 | 5 | 6 | 20 | 65 | 50 | 195 | 230 | 360 |

With `batch_size 250`, `batch_divisor 3` and 3 chunks at once up to L6, as the example has them, a
task takes two to three minutes there, where the table keeps up, and above as long as its one chunk.

Measure per-chunk time before trusting the arithmetic:

```shell
kubectl logs <pod> | grep add_parent_chunk   # one line per chunk built; diff the timestamps
```

Sizing it for pod counts or quota instead is how the wrong value gets chosen: those are visible in
a spreadsheet, task duration is only visible on the cluster.
