# Architecture

Design and rationale for the CAVEpipelines operator CLI. The [README](README.md) covers
**how to run** the pipeline; this document covers **why it is built the way it is**, for
anyone (human or AI) who needs to understand or change it.

## What it is

The pipeline runs the connectomics build steps — **chunkedgraph ingest**, **meshing**,
**l2cache**, and **graph migration** — on **GKE Autopilot** as stock Kubernetes **Indexed
Jobs**. There is no Redis, RQ, SQS, broker, or long-running worker: one Job per graph layer,
each pod processes a batch of chunks and exits.

Two halves, in two repositories, bridged by Kubernetes:

- **The operator side** (this repo) — a Python CLI using the Kubernetes client. It renders
  helm, builds Job specs, drives multi-stage runs, watches progress, and records cost. It
  never touches a chunk.
- **The worker side** ([PyChunkedGraph](https://github.com/seung-lab/PyChunkedGraph)) — the
  container entrypoint. Each pod reads its assigned index, computes which chunks it owns, and
  processes them.

```
  operator (pipeline CLI)             Kubernetes                worker pods (PyChunkedGraph)
  ───────────────────────             ──────────                ───────────────────────────
  deploy           ──────────────────▶ helm release + Secret
  submit <layer>   ──────────────────▶ Indexed Job  ──────────▶ one worker pod per batch
  status / costs   ◀── poll, sample ── Job + pods
    │
    ├──▶ cost db    (durable: pod runtimes, priced at read time)
    └──▶ state db   (ephemeral: run + stage lifecycle, driver-written)

  each worker pod reads (graph, layer, seed, batch_size) + its Kubernetes index,
                  computes its own chunk slice, then processes each chunk ──▶ Bigtable / GCS
```

## Design principles

1. **No broker, no standing infrastructure.** Stock Kubernetes primitives do the work a
   queue + workers would: parallelism, retries, completion tracking. The cluster scales to
   zero between runs, so an idle pipeline costs nothing but the cluster fee.
2. **Stateless, indexable work distribution.** A worker derives its batch from a few values
   plus its job index — no work-list is shipped, stored, or queued (see *Work distribution*).
3. **Operator-driven and resumable.** A human picks what runs; every step is observable
   through the CLI and survives a pause, a crash, or a re-run.
4. **Cost-honest on Autopilot.** Autopilot bills *requests*, so requests are declared
   explicitly and recorded, never left for Autopilot to round silently.
5. **Backend-agnostic persistence.** Cost and run-state default to local SQLite but point at
   a shared server with one config line.

## Work distribution: the indexable global shuffle

The central decision. A layer's chunks form an `X·Y·Z` grid of `N` chunks, split into batches
of `batch_size`. Instead of materializing a shuffled work-list and dealing it out through a
queue, **each worker computes its own batch** from five inputs — graph, layer, `seed`,
`batch_size`, and its Kubernetes-assigned index — against *one global shuffle of all `N`
chunks*.

That shuffle is a **format-preserving (Feistel) permutation**: a keyed bijection over `[0, N)`
computed point-by-point, with no materialized array, scaling to billions of chunks. It is
deterministic (a retried index rebuilds the identical batch) and invertible (a chunk coord
maps back to its batch for inspection). `batch_divisor` (2 unless set) divides `batch_size`
once more with each layer above 2, because a parent chunk spans ~8× the volume of its children.

**Why not a queue?** A materialized `permutation(N)` array or a Redis/SQS queue is exactly
what this replaces — the indexable shuffle yields the same grid-wide scatter (which keeps the
worker fleet off a single hot Bigtable key range) with no broker to run, scale, or recover.
The full mechanism is [worked through on a toy example](#the-shuffle-worked-through) below.

**Why Indexed Jobs?** Kubernetes assigns each pod a unique index, runs them on Spot capacity,
retries each index independently (per-index backoff), and reports completion as a sticky
terminal condition — so the operator side needs no broker and no custom completion tracking.

### The shuffle, worked through

A layer's `N` chunks are one **indexed job** of `ceil(N / batch_size)` **batches**: Kubernetes
starts one worker (a short-lived pod) per batch and stamps each with a unique number
`0 … batches−1` — its `JOB_COMPLETION_INDEX`. So 144 chunks at `batch_size 15` is 10 batches →
**10 workers**, numbered 0–9.

- **how many run at once** ramps up (`job.ramp.*`, toward `ramp.max`) but never exceeds
  the batch count — there are only that many workers.
- **each worker gets its own cpu/memory**, never shared (the layer's
  [request](SIZING.md#how-does-a-layer-get-its-size)), so the cluster's peak draw is about
  `workers-running-at-once × per-worker request`. Upper-layer chunks are heavier, so
  `batch_size` **shrinks with each layer above 2** (`batch_size // batch_divisor^(layer−2)`):
  fewer chunks per worker where each is heavier.

**No work-list — each worker computes its own chunks.** The job ships no coordinates. The
`seed` fixes **one shuffled ordering of all `N` chunks** — identical on every worker,
computed on demand, never materialized or queued — and worker `i` runs the `i`-th
contiguous slice of it. Reading the grid shape `(X, Y, Z)` from the graph metadata:

```
# the one global shuffle of all N = X·Y·Z chunks — position p -> the p-th chunk,
# defined for every p in [0, N), identical on every worker:
nth_chunk(p) = unravel( permute(p, N, seed), (X, Y, Z) )

# worker i runs only its own window of that one global order:
for p in [i·batch_size, (i+1)·batch_size):
    process( nth_chunk(p) )
```

Because the shuffle spans all `N`, consecutive positions land grid-wide — so worker `i`'s
window, and the windows of every worker running at once, scatter across the whole volume,
**not just within a batch**. The order depends only on the `seed`, so a retried worker
rebuilds the *same* window and no two workers overlap — no queue, no shared cursor, no
coordination.

**How the shuffle works without an array.** A 10M-entry shuffle is normally a *materialized*
permutation array (e.g. `numpy.random.permutation(N)`) that one process builds and feeds to
the workers — the job a Redis/SQS queue did. We want no array, just `permute(p)` for a single
`p`. The tool is a **format-preserving permutation**: a tiny keyed cipher that bijectively
scrambles a number *within a fixed bit-width*, so a position maps to a pseudo-random position
in the same range — by arithmetic alone, nothing stored.

It is a **balanced Feistel network** (the structure inside block ciphers): split the value
into two halves and, for a few rounds, fold one half into the other with a seed-keyed hash —

```
permute_pow2(v):                       # a bijection on [0, 2^b), b even, 2^b >= N
    L, R = high_half(v), low_half(v)
    for key in round_keys(seed):       # 4 rounds, keys derived from the seed
        L, R = R, (L XOR hash(R, key))
    return join(L, R)
```

Every round is reversible, so the whole map is a bijection — and running the rounds backwards
inverts it, mapping a chunk coordinate back to the batch that owns it (for inspecting a
specific failed chunk).

That cipher permutes a **power-of-two** range `[0, 2^b)`, but a layer has exactly `N` chunks.
So it **cycle-walks**: if a result lands `≥ N`, re-apply until it falls inside `[0, N)`.
Because `2^b` is the *smallest* power of two `≥ N`, the range is under `4·N`, so each lookup
retries only a few times on average (under 4). The net `permute(p, N, seed)` is a handful of
hashes with no state — `O(1)` time and memory, scaling to billions of chunks, and a pure
function of `(p, N, seed)`.

So this yields the **same global scatter** as materializing `numpy.random.permutation(N)` and
dealing out windows of it — every chunk in exactly one batch, spread grid-wide — but computed
index-by-index, so each worker does `O(batch_size)` work and the cluster runs no broker at all.

**Why scatter at all.** Neighbouring chunks have neighbouring Bigtable row keys, so walking
the grid in plain order points the whole active fleet at one key range at a time — a write
hotspot. Spreading every window across the volume keeps concurrent writes on distinct row
ranges.

Concretely, an **8×6×3 grid = 144 chunks**, `batch_size 15`, `seed 42` → **10 batches**
(the last holds 9). Worker 0's 15 chunks span the grid:

```
(0,5,1) (0,3,1) (5,2,0) (1,0,2) (2,0,0) (1,1,1) (2,3,1) (7,3,0)
(7,1,0) (5,0,0) (5,4,1) (6,3,2) (2,2,1) (3,2,1) (3,0,1)
```

Which worker (`w0`–`w9`) each chunk goes to, z=0 plane — neighbours land on different
workers:

```
        x=0 x=1 x=2 x=3 x=4 x=5 x=6 x=7
 y=0     w9  w4  w0  w4  w6  w0  w3  w6
 y=1     w7  w1  w2  w7  w4  w5  w7  w0
 y=2     w2  w8  w6  w5  w2  w0  w3  w4
 y=3     w9  w6  w1  w3  w1  w7  w2  w0
 y=4     w9  w4  w1  w5  w1  w3  w3  w4
 y=5     w6  w4  w6  w3  w5  w2  w9  w1
```

Plain row-major order would instead hand worker 0 a solid corner
(`(0,0,0),(0,0,1),(0,0,2),(0,1,0)…`), marching the whole fleet through neighbouring keys in
lockstep — exactly what the shuffle exists to prevent.

## The stage DAG orchestrator

Each workload is a **Stage** with `deps`, a `setup` step, a layer range, and an output
location. The stages form a DAG:

```
ingest ──┬──▶ meshing                 migrate ──▶ migrate_cleanup
         └──▶ l2cache (optional)       (a separate pass, never part of a build)
```

`meshing` is always part of a build; `l2cache` joins only when the dataset declares
`l2cache_config`. The operator selects a **depth range** of this DAG to run (`--oneshot`,
optionally `--from`/`--to`); stages at the same depth run in parallel (thread per stage), and
a failure in one halts everything downstream of it. `--all-layers` runs a single configured
workload instead.

**No completion gate.** Dependencies only *order* the run — the orchestrator topologically
sorts `deps ∩ run_set` and never checks whether an upstream is "done." An upstream outside the
chosen range is assumed satisfied **by any means** (a prior run, a table copy, another tool);
a genuinely missing upstream surfaces as that stage's own worker error, not a guess by the
orchestrator. This keeps the orchestrator simple and lets an operator re-run any slice.

**Operator-gated layers.** Within a workload, layers run lowest-first and one at a time:
submit a layer, watch it to 100%, submit the next. Ingest's writes are **non-idempotent**, so
a layer must not start until the one below is complete — the single guard the orchestrator
*does* enforce (overridable with `--force`). Meshing, l2cache, and migrate are idempotent
overwrites, but follow the same gated flow for uniformity.

## Driver lifecycle: deploy, pause, resume

`deploy --oneshot`/`--all-layers` runs the **driver in the foreground**: it walks the DAG,
submits each layer, polls to completion, and advances. It blocks the terminal (run it under
`tmux`/`screen` for long builds). A detached background driver was considered and dropped —
the foreground driver is the simplest thing that satisfies the actual need, pause/resume.

- **Pause** marks the run `paused` in the state db, then sets `spec.suspend` on every
  non-complete Job. Kubernetes SIGTERMs the active pods and Autopilot scales to zero;
  **nothing is deleted** and finished indexes are kept. The driver's poll loop sees the
  suspend flag and exits cleanly.
- **Resume** unsuspends those Jobs, marks the run `running`, and re-drives. Finished layers
  no-op, the suspended layer resumes its incomplete indexes, the DAG continues.
- **Self-pause on failure.** If the driver hits any error or crash, it suspends the cluster
  before propagating — Jobs never keep burning behind a dead driver.
- **Stall detection.** The state db records the driver's pid; a run still marked `running`
  whose pid is dead is reported as stalled, and `resume` can adopt it.
- **Identity.** The driver authenticates as the worker service account, from the key
  `secret_files` names, rather than as whoever ran `gcloud auth login`. A user credential is
  subject to reauth, which needs a TTY and a person, so a long run would die partway through a
  layer. The token is re-minted on every request, since one lasts about an hour and a run does
  not; the pods already run as this same account, so nothing new is granted.

**How long a paused run lives.** Indefinitely — a paused run is lost only if the operator deletes
it. The Job spec sets no `ttlSecondsAfterFinished` or `activeDeadlineSeconds`, and a *suspended*
Job is not a *finished* one, so the finish-TTL controller never collects it; Kubernetes keeps the
completed indexes for resume, and Autopilot's scale-to-zero removes only nodes, not the Job object.
Even a deleted Job is recoverable — `resume` re-submits it and done chunks skip, since the work
product lives in Bigtable, not the Job. The single durable dependency is the state-db `Run` row,
which `pause` only flips to `paused`; only `undeploy`/`purge` remove it. **Caveat:** with the
default local-SQLite state db that durability is tied to the operator's machine — point
`database.state` at a server to survive losing that machine (and to resume from another).

## The worker harness (container side)

All workloads share one generic harness. A workload supplies a `make_processor(cg, layer, env)
→ process_one(coord)` and an optional `finalize(cg, layer)`; the harness does the rest:

1. Reads the env contract (`PCG_GRAPH_ID`, `PCG_LAYER`, `PCG_PERM_SEED`, `PCG_BATCH_SIZE`,
   `PCG_N_PROCESSES`, `PCG_CHUNKS_AT_ONCE`, `PCG_CHUNKS_AT_MOST`, `PCG_CPU`, `PCG_MEMORY`,
   `PCG_FAILED_BEFORE`) plus the
   Kubernetes-injected `JOB_COMPLETION_INDEX`.
2. Builds **one `ChunkedGraph` per process that does chunks** (the meta row is read once,
   never per chunk, so it never hot-rows).
3. Computes its batch's coords from the index via the global shuffle.
4. Runs each chunk through `process_one`, which returns `ok | done | transient | fatal` or
   raises `BadInputError`: `PCG_CHUNKS_AT_ONCE` of them side by side at first, each in a
   process of its own.
5. Maps the batch outcome to an **exit code** the Job's `podFailurePolicy` understands.

**Why side by side.** A small chunk waits for storage more than half of its time, so one process
leaves most of a vCPU idle. At `PCG_CHUNKS_AT_MOST` 1 the pod's one process does all chunks and
may share each among `PCG_N_PROCESSES`. Else a [crew](cave_pipeline/distribution/crew.py) of
processes does them: forked by one that opens no storage client, as none outlives a fork.

**How many.** What keeps a vCPU at work depends on how fast the table answers, and what fits into
the memory on how dense the volume is, and nobody knows either beforehand. So the pod finds out:

- It begins with what fitted on two volumes, `manifest.chunks_at_once`. Each time every one of its
  processes has done a chunk, it reads from its own cgroup the processor time they used since the
  last one joined, and the most memory there ever was for each. One more joins while both stay
  under 90 % of what the pod asked for, which the downward API tells it. It asks for no limit, so
  nothing in the cgroup would.
- None leaves before the batch is done. Where the cgroup tells nothing, as in version 1, their
  number stays.
- Kubernetes counts how often an index failed (`PCG_FAILED_BEFORE`): such a batch is done one chunk
  after another, so what was too much for the memory side by side has all of it then.
- `job.chunks_per_vcpu` fixes the number.

| Outcome | Exit | Job behaviour |
|---|---|---|
| all `ok`/`done` (and `finalize` ok) | `0` SUCCESS | index complete |
| any `transient` | `1` TRANSIENT | whole batch retried (done chunks skip); counts against the per-index budget |
| any `fatal` | `42` FATAL | `FailIndex` — that index fails immediately, no retry |
| a chunk raised `BadInputError` | `43` BAD_INPUT | `FailJob` — the whole layer fails at once and Kubernetes ends all its pods |

**Bad input.** A workload raises `BadInputError` where its input breaks what it relies on. No other
chunk is worth doing then, so the batch ends at that one, and the layer with the batch, whether a
driver watches it or not. The line that says what is wrong goes into the container's termination
log, which Kubernetes keeps in the pod's status. The driver reads it there, and so do `pipeline
submit`, as long as it adds workers, and `pipeline inspect <layer>`. That the layer ended for this
stays with its Job, also once the pod is gone. What was built so far came of that input and would
be passed over, so the driver does not offer to go on, and who starts the layer again is told so.

`done` chunks are skipped on retry, so a re-run resumes rather than restarts. `finalize` runs
only after a fully successful batch (e.g. ingest verifies the hierarchy once the root chunk is
built; it is safe to re-run because no chunk re-opens).

**The per-chunk lock (ingest only).** Ingest's writes are non-idempotent, so each chunk is
claimed under a per-chunk Bigtable lock: `acquire` (skip if already `done`, defer to
`transient` if held live by another worker), a renew-heartbeat thread that keeps the claim
fresh while the chunk runs, then `mark_done` only if the claim is still held. A *dead* worker's
heartbeat stops and its claim expires, after which retry is safe; a claim lasts as long as any
lock of the graph, whatever the layer. One that is told to end, by SIGTERM before Kubernetes takes
its pod away, gives its claims back on the way out: the harness turns the signal into an exception
in each of its own processes. One that a workload forks dies of the signal at once, as any does.
Meshing, l2cache, and migrate are idempotent overwrites and need **no lock**.

## The Kubernetes Job model

`job_spec` turns one layer into a `completionMode: Indexed` Job:

- `completions = ceil(N / batch_size)` (one index per batch), `parallelism` set by the ramp.
- `backoffLimitPerIndex = job.task_retries` — each index retries on its own budget, so a stuck
  index never starves the rest.
- `maxFailedIndexes = min(job.max_failed_tasks, completions)` — the dead-task tolerance that
  aborts the layer, clamped because Kubernetes rejects a value above `completions`.
- `podFailurePolicy`: **Ignore** Spot preemption (the `DisruptionTarget` condition / SIGTERM —
  it is not a task failure and must not burn the retry budget), **FailIndex** on exit 42,
  **FailJob** on exit 43; everything else counts against the per-index budget.
  `restartPolicy: Never`.
- Per-pod **resources are requests only**, computed per layer (below), so peak cluster draw is
  `parallelism × per-pod request`.

**Progress granularity.** `status` reports `done = succeeded_indexes × batch_size` — whole
*completed batches*, since an Indexed Job only surfaces per-index success, never sub-batch
progress. When `completions ≈ parallelism` (every batch running at once) `done` therefore sits
at 0% until the first batch finishes its `batch_size` chunks, then jumps. For finer, sooner
progress on a layer, lower `job.batch_size` (e.g. 10) so `completions ≫ parallelism` and indexes
complete in waves — at the cost of more pod starts; the work itself is unaffected either way.

**Resource curves.** Upper layers do heavier per-chunk work, so requests are declared as a
curve: per dimension, `value(L) = min(base · factor^(L−2) + add, max)`, with per-layer
`overrides`. An ingest has sizes measured for it, `config.INGEST`, which hold where the yml says
nothing; for any other workload the curve is required — there is no flat fallback. Each layer is then **snapped to the
cheapest valid Autopilot point** (≥ the 1 GiB/vCPU floor, within the 6.5 GiB/vCPU ratio
ceiling, on the 0.25-vCPU grid) and **clamped to the general-purpose ceiling** (30 vCPU /
110 GiB) with a warning rather than silently billed on a pricier class. Declaring requests explicitly keeps
the recorded cost honest, since Autopilot would otherwise round up and bill the result.

**Spot + ramp.** Every Job runs on Spot with the matching toleration; an optional
`compute_class` or `zone` adds node selectors. Parallelism **ramps** geometrically
(`job.ramp.*`) up to `ramp.max` (capped at the task count), so a cold Bigtable can split its
tablets before full load. An ingest without `ramp.max` goes by the nodes the graph's Bigtable
cluster can have, which its admin API tells ([`bigtable.py`](cave_pipeline/bigtable.py)): up to
`A_NODE` pods for each.

**A number that follows the table.** How many pods a Bigtable cluster feeds is not known
beforehand, and it changes while the cluster splits tablets and adds nodes. A pod that waits for
it uses little CPU. So with `job.ramp.adapt` the driver, which polls a running layer anyway, reads
the pods' CPU from the metrics API at each poll and sets the Job's parallelism:
[`crowd.py`](cave_pipeline/crowd.py) is that rule, with no cluster in it.

- It starts with as many as the nodes could feed and lets go, never the other way round: too few
  pods cost wall time, too many only money for some minutes. The nodes give the first number
  alone, as one of them feeds anything from 2 to 14 pods, by layer and volume.
- CPU alone does not tell a pod that waits from one that never uses more. A change of their
  number does: where they wait for the table, twice as many do no more together, and a quarter
  fewer no less. So pods that use little go, at most a quarter at a time; of all others more are
  tried, and again as long as more of them do more.
- Fewer are held against the number that did the most together, however many steps down they
  are, not against the one just before. CPU readings are off at times, and of pods that never use
  half of their CPU a quarter would go again and again, each step looking right. Where the fewer
  do less, that number comes back.
- What is found so holds until the pods use a tenth more than then, or for half an hour, then for
  twice as long each time: the table may have changed its pace just as it was tried.
- Lowering a Job's parallelism ends the youngest pods first and counts as no failure. Their
  batches are the next to start: done chunks skip, and the few in hand were given back.
- Pods the metrics do not tell of count as busy, so without a metrics API a layer has as many as
  it can, as without `adapt`.
- A number somebody else sets, as `pipeline scale` does, ends the rule's say in that layer until
  the run is resumed. So while a run goes on, `pipeline apply` only ever lowers it, to a new
  `ramp.max`, and says so.

## Configuration model

**Single source.** `pipeline.yml` holds everything the operator controls — cluster, images,
identity, Bigtable, job sizing (`batch_size`, ramp, resource curves, per-workload overrides),
env, and the database URLs. `dataset.yml` is the graph definition (`data_source`,
`graph_config`, `mesh_config`, `l2cache_config`), read **only** by `setup`; workers read graph
meta from Bigtable at run time. Field-by-field docs are in [config/README.md](config/README.md).

**Stage tasks vs the util pod.** Every stage task — each workload's `setup`, `mesh-meta`, and a
meta probe when no util pod runs — goes through one runner (`util.run_task`): a **single-pod Job**
in the task's own image (`cfg.image()`, so l2cache setup runs in `images.l2cache`; a probe pins
`images.pcg`). The Job ignores a spot preemption's `DisruptionTarget`, so the pod reruns without
spending its one attempt, while any real failure fails the Job at once; the runner returns the
pod's log and deletes the Job. A task that reads `dataset.yml` (delivered as a per-graph
ConfigMap) mounts it in that fresh pod: a running pod's mount lags the kubelet sync by up to ~90s.
The optional **util pod** has one role — a persistent, graph-agnostic server holding a warm graph
handle in the PCG image for sub-second meta reads (layer counts) between layers; no task execs in
it, since a stage's image need not be PCG's.

**Session config.** The first `-c <pipeline.yml>` becomes the session config (persisted in
`config/.current`); later commands omit `-c` and a different one is refused until `pipeline
reset` — so a long terminal session can't silently target the wrong graph. `-g` overrides
`graph_id` for one command (test iterations). A local layer-counts cache keyed by graph id
avoids re-initializing a ChunkedGraph on every submit.

## Persistence: two databases

Both are backend-agnostic SQLAlchemy, defaulting to a local SQLite file under `costs/`:

- **Cost db** (`database.cost`) — **durable**. Rows scoped by graph, workload, and a per-deploy
  run-id record each pod's *physical quantities* (runtime, requested vCPU/GiB), sampled whenever
  the CLI watches the cluster (`status` ticks, `submit`'s ramp, `costs`). Dollars are computed
  **at read time** = requests × runtime × the (region, compute-class) rate from a maintained rate
  table, so a rate refresh re-prices history. `costs`/`status` scope to the active deploy's
  run-id, so re-running a graph never sums past runs into the figure; the durable db keeps every
  run, surfaced by the `runs` / `run <run-id>` explorer. Unwatched completions
  are backfilled from the mean observed runtime; the cluster fee is charged once over the union
  of job wall-time. Records survive pod garbage collection — they are the only number that
  outlives a run.
- **State db** (`database.state`) — **ephemeral**. One Run row per graph (its stage set,
  parallel flag, status `running`/`paused`/`done`, driver pid) and one Stage row per
  `(graph, workload)`. It backs the orchestrator's lifecycle and the `status` DAG view, and is
  cleared by `undeploy` (this graph) or `purge` (all graphs). Writes are best-effort — a
  progress hiccup never aborts a running workload.

**The engine seam** is what makes both portable: one cached engine per URL; `NullPool` for
SQLite (so a deleted db file is never pinned by an open handle) vs
`pool_pre_ping` for servers; WAL + `busy_timeout` pragmas applied only to SQLite; lock-guarded
create-once; and **read-modify-write upserts** instead of any dialect's `ON CONFLICT`. Point a
URL at Postgres and the same code shares state across machines.

## Failure and recovery model

| Event | Handling |
|---|---|
| Spot preemption | `podFailurePolicy` ignores it; the index reschedules, no retry spent |
| Transient error (exit 1) | index retried up to `task_retries`; the retried pod re-claims only its not-done chunks |
| Fatal chunk (exit 42) | only that index fails (`FailIndex`); `pipeline inspect` shows the chunk + traceback |
| Bad input (exit 43) | the layer ends at once with all its pods (`FailJob`), and the driver says what is wrong |
| Too many dead indexes | the Job aborts once `maxFailedIndexes` is exceeded |
| Re-submit a layer | already-done chunks skip (ingest lock markers; others idempotent) — resumes, not restarts |
| Resize mid-layer | `pipeline apply` reconciles the running layer to the edited `pipeline.yml` in place — worker *count* (`ramp.max` → parallelism) and per-pod *resources* (in-place pod resize, no restart, no progress loss). Immutable fields (seed, batch size, image, …) are skipped by `apply`; the driver resubmits that layer on its next pass, and already-done chunks skip. `scale` still sets parallelism directly |
| Driver crash / pause | cluster suspended (self-pause or `pause`); `resume` continues; a dead-pid `running` run is flagged stalled |

## Design decisions, in brief

| Decision | Rationale | Alternative rejected |
|---|---|---|
| Stock Indexed Jobs | k8s gives parallelism, per-index retry, sticky completion for free | Redis/RQ or SQS + standing workers (a broker to run, scale, recover) |
| Indexable Feistel shuffle | same grid-wide scatter as a materialized shuffle, computed per-index | a `permutation(N)` array shipped via a queue |
| No completion gate | an upstream may be satisfied by any means; a missing one fails loudly | the orchestrator deciding "done" (brittle, blocks re-runs) |
| Foreground driver | simplest thing that delivers pause/resume | a detached background driver (added complexity for no gain) |
| Per-chunk lock for ingest only | ingest is non-idempotent; the rest are overwrites | locking everything (needless Bigtable cost) |
| Chunks in hand set by the pod from its cgroup | it sees its own use within seconds, and needs no permission | a number for each layer in the yml (right for one table and one volume); the driver (it would have to start the pods anew) |
| Worker number set by the driver from pod CPU | what the table feeds shows there first, and the driver has the permission and the timer already | the cluster's own autoscaler (a Job has no scale subresource); Bigtable's load metrics (minutes late, one more permission, and other tables' load is in them) |
| Poll, don't watch | completion is a sticky terminal condition; lag is nil against minute/hour layers; the driver already needs a timer for ramp + cost | a k8s watch stream (lossy events, extra machinery) |
| Recorded, not derived, cost | pod runtimes vanish with GC; record quantities, price at read time | trusting Autopilot's rounding / deriving from job wall-time |
| Backend-agnostic SQLAlchemy | local SQLite for dev, one config line to a shared server | a database hard-wired to one backend |
| Explicit Autopilot requests | Autopilot bills requests; declare them so cost records are true | letting Autopilot round requests up silently |
