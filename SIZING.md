# How large a worker is, how many run, and what it costs

[What are you paying for](#what-are-you-paying-for) · [What does an ingest work out by itself](#what-does-an-ingest-work-out-by-itself) · [How is a layer sized](#how-is-a-layer-sized) · [How does a layer get its size](#how-does-a-layer-get-its-size) · [Why does a worker ask for more than the curve](#why-does-a-worker-ask-for-more-than-the-curve) · [How many workers run at once](#how-many-workers-run-at-once) · [What does a worker do with several processes](#what-does-a-worker-do-with-several-processes) · [How is an ingest done sooner](#how-is-an-ingest-done-sooner) · [What does the bill depend on](#what-does-the-bill-depend-on)

### What are you paying for
- [Google bills](https://cloud.google.com/kubernetes-engine/pricing) each worker for the processors and the memory it *asks for*, by the second, whether it uses them or not.
- Asking for too much costs money, and for too little ends a worker for want of memory, or makes it slow. So a layer is worth measuring before it runs whole.

### What does an ingest work out by itself
**It ends as soon as its table allows, and its workers use the processors and the memory they ask for, a high share of both in every layer.** People wait for the graph, and what is asked for and not used is paid for all the same. So you set none of this:

| what | how it is found |
|---|---|
| [how large a worker is](#how-does-a-layer-get-its-size), and how many chunks it gets | measured on two volumes |
| [how many chunks it has in hand](#what-does-a-worker-do-with-several-processes) | it takes on one more as long as its processors are not busy and its memory holds it |
| [how many workers run](#how-many-workers-run-at-once) | at first as many as the nodes of your Bigtable can feed, then as many as do more together |

- **What you do set counts before that**, each setting by itself, in `job` or under `job.workloads.ingest`.
- `pipeline top` shows how much of their processors and memory the workers of a layer use. In the first half hour of a layer that can be little, while it finds out what the table feeds.
- Workers can use little to the end where a volume is much denser than those two, so that only one chunk fits into the memory: give them more then, `job.resources.memory`.

### How is a layer sized
```shell
pipeline sample 4 8    # runs 8 workers on chunks of layer 4, spread over the volume
pipeline top 4         # what they use of what they asked for
```

Ingest has its sizes, every other workload needs them from you:

1. Write what you saw into `job.resources`, as a curve over the layers or for this layer alone. What stands under `job.workloads` for a workload counts there before that, as in the example.
2. `pipeline apply` gives it to a running layer without starting it anew. Any other change of a layer needs `pipeline submit` again, which passes over the chunks that are done.
3. A layer whose workers use far less than they asked for is waiting for the table. More workers do not help it, they only lead to more tries.

### How does a layer get its size
A chunk of a higher layer is heavier, so what a worker asks for can grow by layer, for processors and for memory alike:

```
value(layer) = min(base × factor^(layer − 2) + add, max)        max 0: no limit
```

- **An ingest's worker has one processor up to layer 6, and 8 from layer 7 up.** Its lower layers go as fast as the table takes their rows. Of the upper ones there are few chunks, each so large that everything waits for it, and a worker's processes share it.
- It has 1.25 GiB in layer 2, a fifth more with each layer, 2.6 in layer 6 and 16 above. In two volumes of 11,000 and 17,000 supervoxels a chunk, three chunks at once took 0.6 to 0.8 GiB in layer 2, and take up to 1.9 in layer 6.
- A curve of yours takes the place of these in every layer, an entry under `overrides` in its own alone.
- No other workload has any: what no curve and no entry under `overrides` says is refused, so that nothing is guessed.
- Each value is then brought to the cheapest one Google accepts: at least a quarter of a processor and half a gigabyte, from 1 to 6.5 GiB for each processor, in steps of a quarter of a processor. Google would round it up itself, and bill it, without a word.
- 30 processors and 110 GiB are the most a worker of the general kind can have. More is cut to that, with a warning that names `compute_class`.
- Both go by [Google's limits](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/autopilot-resource-requests) as [gke.py](cave_pipeline/gke.py) holds them. When Google changes one, change it there.

### Why does a worker ask for more than the curve
Google counts your quota by whole machines, and bills you by worker. A worker of 8 processors alone on a machine of 16 uses up twice the quota it can work with. So a request is made larger, up to what its machine holds anyway:

| layer | 2 | 3 | 4 | 5 | 6 | 7 and up |
|---|---|---|---|---|---|---|
| processors by the curve | 1 | 2 | 4 | 8 | 16 | 28, the limit |
| GiB by the curve | 2 | 3 | 5 | 9 | 17 | 33, the limit |
| **processors asked for** | 1 | 2.75 | 6.75 | 14.75 | 30 | 30 |
| **GiB asked for** | 2 | 4.12 | 8.44 | 16.59 | 31.88 | 35.36 |

The curves here are `cpu: base 1, factor 2, max 28` and `memory: base 1, factor 2, add 1, max 33`.

- The bill of a worker grows by up to 1.9 times, and the layer is done as much sooner. Work out how many workers your quota allows from the bold rows.
- `job.resources.pack: false` turns this off. What stands under `overrides` is taken as it is, and so are the sizes an ingest has by itself.

### How many workers run at once
- A layer has as many batches as its chunks divided by `batch_size`, and a worker for each. With every layer above 2 `batch_size` is divided once more by `batch_divisor`, as a chunk there takes longer. Unless set they are 1,000 and 2, and 250 and 3 for an ingest.
- `job.ramp` says how many run at once: `start` of them, then `factor` times more every `period` seconds, up to `max`, and never more than there are batches.
- Smaller batches mean finer steps in the status, less to do again after a fault, and more containers to start.
- One `max` holds for every layer, so where the workers of upper layers are larger, the same number can take many times the processors there.

**An ingest's number follows the table**, as with any workload that has `job.ramp.adapt: true`. Unless `max` is set, its first layer grows to 15 workers for each node your Bigtable can have, those its autoscaling may add included; no layer of the two volumes could use more. Then a whole run, `pipeline deploy --oneshot` or `--all-layers`, looks each half minute at how much of their processors a layer's workers use, and after each change of their number at whether they do more together:

| what it sees | then |
|---|---|
| they use 55 % of their processors or more | there are `factor` times as many, and again as long as more of them do more, up to `max`, or to 2,000 |
| more of them did no more | the table is the limit, and the number stays: until they use a tenth more than then, as when Bigtable has more nodes, or for half an hour, later ever longer |
| they use less than 55 % | they seem to wait for the table: up to a quarter of them go, the last started first, until the others use 70 % |
| fewer of them did less | they had not waited for the table: as many come back as did the most |

- A layer after the first begins with a quarter of what the one before came to, and grows to that number as fast as `ramp` says.
- Workers that go cost little: the chunks they have done stay done, and their batches are taken up again within the layer.
- A number you set with `pipeline scale` stays as long as the layer runs. A layer you start by itself, with `pipeline submit`, grows to what the nodes can feed, or to `max`, and stays there.
- Where Google does not tell of the nodes, the first number is 2,000. Where the cluster does not tell what its workers use, a layer gets as many as it can have, and keeps them.

### What does a worker do with several processes
Each waits a good part of its time, for the table or for files, so there are more of them than processors.
- **Below layer 7 each process of an ingest's worker builds a chunk of its own.** The worker begins with three chunks for each processor, or as many as its memory is measured to hold. One more joins at a time, up to twice as many, while the worker uses less than 90 % of its processors and has the memory for it.
- From layer 7 up, and in any other workload, one chunk is done after another, and all processes share it: `job.processes_per_vcpu` for each processor, 2 unless set.
- `job.chunks_per_vcpu` sets another number of chunks at once for each processor, of any workload. It stays as it is then.
- They share the worker's memory. A batch that failed is tried again one chunk after another, so a few dense chunks only take longer.
- When many workers run out of memory, give the layer more, up to 6.5 GiB for each processor. Past that more memory brings more processors, and with them more processes, so lower the number of these instead.

### How is an ingest done sooner
The table sets its pace. Layer 2 writes a row for each supervoxel and each node over them, more than all layers above together, and each node of your Bigtable cluster takes so many a second. So go by the supervoxels of your volume, not by its chunks alone. Two volumes, as examples:

| Bigtable nodes | hours, 17 billion supervoxels in 1.6 million chunks | hours, 168 billion in 10 million chunks |
|---|---|---|
| 10 | 6 to 12 | 30 to 60 |
| 30 | 2.5 to 4.5 | 11 to 21 |
| 100 | 1.2 to 1.8 | 4 to 7 |
| 200 | 0.9 to 1.2 | 2.5 to 4 |

- **More nodes are not as many times the bill.** Ten times the nodes are there for a fifth to an eighth of the time, and the workers do the same work either way.
- **Raise the nodes before you start.** Bigtable adds nodes by itself once there is load, but [only so far above the least](https://docs.cloud.google.com/bigtable/docs/autoscaling) the cluster is set to keep, and an added node [does not help at once](https://docs.cloud.google.com/bigtable/docs/scaling). So set that least number to what the ingest is to have, and back once layer 6 is done.
- **Look at both quotas some days ahead**, as Google raises them when asked. How many nodes a project may have [goes by the region](https://docs.cloud.google.com/bigtable/quotas#node-quotas). And each node can feed up to 10 workers in layer 2, where it takes longest: so many spare processors are needed, `PREEMPTIBLE_CPUS` among the quotas of the region. Layer 7 can ask for more: its 384 chunks in the larger volume have a worker of 8 processors each. With fewer it takes a minute or two longer.
- These numbers are estimates for PyChunkedGraph 3.2.0: from how long single chunks of both volumes take, and from 100,000 to 200,000 rows written a second by each node, where one table took some 100,000. Yours may take more or fewer.

### What does the bill depend on
Prices differ by region and by kind of machine, and they change. [rates.csv](cave_pipeline/rates.csv) holds those this tool counts with, and a weekly job of this repository keeps it up to date; [Google's page](https://cloud.google.com/kubernetes-engine/pricing) has today's. Compare them before a large run, for each thing you choose:

- **Spare machines**, which Google sells for less and may take back. Every worker asks for them. With a compute class of your own you have to say so in the class, `spot: true` in its `spec.priorities`; without it the full price is billed, and nothing tells you.
- **The kind of machine**, `compute_class`: empty for the general kind, or `Balanced` or `Scale-Out`, each at prices of its own.
- **The region.** The workers belong where your Bigtable instance is, as they read and write there all the time. So compare the regions before you make the instance.
- **What is billed while nothing runs.** The cluster has a fee for each hour it stands, and Google's page says what of it is free. With `persistent_util: true` one small container is kept waiting too, so that some commands answer sooner.
- **Logs.** A cluster made as [terraform/README.md](terraform/README.md) says sends no worker's words to Google's log store, which would bill them. `pipeline inspect` shows them.
