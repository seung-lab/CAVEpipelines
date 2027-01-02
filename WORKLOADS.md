# The workloads, step by step

[Which are there](#which-are-there) · [Ingest](#ingest) · [Meshing](#meshing) · [L2cache](#l2cache) · [Migration](#migration)

### Which are there
| `workload` | what it makes | when |
|---|---|---|
| `ingest` | the graph | first |
| `meshing` | the meshes of every object | after ingest, before anyone edits the graph |
| `l2cache` | numbers kept for each of the graph's smallest parts, such as its volume | after ingest, if wanted |
| `migrate_cleanup`, then `migrate` | a graph of version 3 out of one of version 2, in place | on its own, never as part of a build |

- `workload:` in `pipeline.yml` names the one the commands act on. Any of them runs by itself to the end with `pipeline deploy --all-layers`.
- A layer starts once the one below it is complete. You start each one, or a whole run does.

### Ingest
```shell
pipeline submit 2     # layer 2
pipeline status       # watch it to 100%
pipeline submit 3     # the next layer, and so on up to the root
```

- Workers start few and grow in number, by `job.ramp`, so that a new table can spread over Google's machines before the full load arrives.
- Before a large layer, find out how much a worker needs: [SIZING.md](SIZING.md).
- Layer 2 makes sure that its input holds what the graph relies on, as it reads it. At the first thing that does not hold the ingest ends, and says what it is.

### Meshing
Set `workload: meshing`, and add a `mesh_config` to the dataset, whose fields are in [config/README.md](config/README.md#mesh_config-meshing-only). Then, once ingest has reached the root:

```shell
pipeline mesh-meta    # once: writes into the graph where its meshes are
pipeline submit 2     # makes a mesh of each piece in a chunk
pipeline submit 3     # joins them into larger ones, and so on up to max_layer
```

- **Mesh before the graph is edited.** `mesh-meta` notes a moment before the first edit, and the meshes show the graph as it was then.
- A layer is refused until `mesh-meta` has run. Meshing again writes over what is there.
- The meshes go into the bucket of the segmentation, in the [sharded format](https://github.com/seung-lab/cloud-volume/wiki/Sharding:-Reducing-Load-on-the-Filesystem). The workers' account needs `storage.objectAdmin` there.
- Joining takes about 8 times more memory with each layer: one chunk of layer 7 can need 30 to 50 GB. Let `max_layer` be 6 or 7, and give the upper layers plenty of `job.resources.memory`, or a larger `compute_class`.

### L2cache
It keeps numbers for each of a graph's smallest parts. A neuron's volume is then a sum over its parts, and after an edit only the parts of the edited chunk are worked out again.

```shell
pipeline setup        # once: the cache's own table, and how the graph is laid out
pipeline submit 2     # its one layer
```

- Set `workload: l2cache`, and add an [`l2cache_config`](config/README.md#l2cache_config-optional) to the dataset.
- The graph has to be served already. `setup` asks its server how the graph is laid out, with the token in `cave-secret.json`, and hands that to every worker, so that thousands of them do not ask at once. Run it again when that has changed.
- It writes a Bigtable table of its own, and may be run again at any time. The service that answers questions from that table is a separate one.

### Migration
> **Try it on a copy first.** Migration rewrites the graph in place. Run it on a copy of the table, look at the result, and only then migrate the graph people use.

It works out anew, for each chunk, what joins its parts to those of other chunks. It is two passes over every layer, the whole first one before the second:

1. Prepare the table, once: `pipeline setup`.
2. Set `workload: migrate_cleanup`, which mends damaged parts, and run every layer from 2 up to the root.
3. Set `workload: migrate`, and run every layer again, from 2 up to the root.

```shell
pipeline submit 2     # and 3, 4, ... up to the root, each once the one before is complete
```

- Nothing checks that the first pass was run: that is up to you.
- Both may be run again: they write over what they wrote.
- How fast it goes is set under `env:` in `pipeline.yml`: `TASK_SIZE`, `PROCESS_MULTIPLIER`, `PARENT_CACHE_LIMIT` and `MAX_CHEBYSHEV_DISTANCE`.
