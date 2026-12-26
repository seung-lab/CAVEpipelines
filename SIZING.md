# How large a worker is, how many run, and what it costs

[What are you paying for](#what-are-you-paying-for) · [How is a layer sized](#how-is-a-layer-sized) · [How does a layer get its size](#how-does-a-layer-get-its-size) · [Why does a worker ask for more than the curve](#why-does-a-worker-ask-for-more-than-the-curve) · [How many workers run at once](#how-many-workers-run-at-once) · [What keeps the bill low](#what-keeps-the-bill-low)

### What are you paying for
- Google bills each worker for the processors and the memory it *asks for*, by the second, whether it uses them or not. Processors make up most of the bill.
- Asking for too much costs money, and for too little ends a worker for want of memory, or makes it slow. So a layer is worth measuring before it runs whole.

### How is a layer sized
```shell
pipeline sample 4 8    # runs 8 chunks of layer 4, spread over the volume
pipeline top 4         # what they use of what they asked for
```

1. Write what you saw into `job.resources`, as a curve over the layers or for this layer alone.
2. `pipeline apply` gives it to a running layer without starting it anew. Any other change of a layer needs `pipeline submit` again, which passes over the chunks that are done.
3. A layer whose workers use far less than they asked for is waiting for the table. More workers do not help it, they only lead to more tries.

### How does a layer get its size
A chunk of a higher layer is heavier, so what a worker asks for grows by layer, for processors and for memory alike:

```
value(layer) = min(base × factor^(layer − 2) + add, max)        max 0: no limit
```

- There is no default: what no curve and no entry under `overrides` says is refused, so that nothing is guessed.
- Each value is then brought to the cheapest one Google accepts: at least a quarter of a processor and half a gigabyte, from 1 to 6.5 GiB for each processor, in steps of a quarter of a processor. Google would round it up itself, and bill it, without a word.
- 30 processors and 110 GiB are the most a worker of the general kind can have. More is cut to that, with a warning that names `compute_class`.

### Why does a worker ask for more than the curve
Google counts your quota by whole machines, and bills you by worker. A worker of 8 processors alone on a machine of 16 uses up twice the quota it can work with. So a request is made larger, up to what its machine holds anyway:

| layer | 2 | 3 | 4 | 5 | 6 | 7 and up |
|---|---|---|---|---|---|---|
| processors by the curve | 1 | 2 | 4 | 8 | 16 | 28, the limit |
| GiB by the curve | 2 | 3 | 5 | 9 | 17 | 33, the limit |
| **processors asked for** | 1 | 2.75 | 6.75 | 14.75 | 30 | 30 |
| **GiB asked for** | 2 | 4.12 | 8.44 | 16.59 | 31.88 | 35.36 |

The curves are `cpu: base 1, factor 2, max 28` and `memory: base 1, factor 2, add 1, max 33`.

- The bill of a worker grows by up to 1.9 times, and the layer is done as much sooner. Work out how many workers your quota allows from the bold rows.
- `job.resources.pack: false` turns this off. What stands under `overrides` is taken as it is.

### How many workers run at once
- A layer has as many batches as its chunks divided by `batch_size`, and a worker for each. `batch_size` is halved with every layer above 2, as each chunk is about 8 times larger.
- `job.ramp` says how many run at once: `start` of them, then `factor` times more every `period` seconds, up to `max`, and never more than there are batches.
- Smaller batches mean finer steps in the status, less to do again after a fault, and more containers to start.
- One `max` holds for every layer, but the workers of upper layers are larger, so the same number can take many times the processors there.
- A worker builds the chunks of an upper layer with several processes, 2 for each processor, since they mostly wait for the table. They share its memory: when a layer runs out of it, lower `job.processes_per_vcpu`. More memory would bring more processors, and with them more processes.

### What keeps the bill low
- **Spare machines**, 60 to 91% cheaper. Every worker asks for them. With a compute class of your own you have to say so in the class, `spot: true` in its `spec.priorities`; without it the full price is billed, and nothing tells you.
- **The general kind of machine**, which is what `compute_class: ""` means. `Balanced` costs about 45% more and `Scale-Out` about 26% more.
- **Nothing between layers**: with `persistent_util: false` no container is kept waiting, at the price of a slower start of some commands.
- **The region**: `us-central1`, `us-east1` and `us-west1` are the cheapest, others cost 10 to 30% more. The one that holds your Bigtable instance comes first.
- **No logs in Google's store**: what a worker says stays in the cluster, and `pipeline inspect` shows it.
- **The cluster itself** costs $0.10 an hour, about $74 a month. Google's free credit covers one such cluster for each billing account, not for each project.
