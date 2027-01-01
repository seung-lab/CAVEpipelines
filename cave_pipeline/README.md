# The `pipeline` command

[What is this for](#what-is-this-for) · [Which graph does a command act on](#which-graph-does-a-command-act-on) · [How is a run started](#how-is-a-run-started) · [How is it watched](#how-is-it-watched) · [How is a fault found](#how-is-a-fault-found) · [How is a run changed or stopped](#how-is-a-run-changed-or-stopped) · [Where do the costs come from](#where-do-the-costs-come-from) · [What to read next](#what-to-read-next)

### What is this for
- Everything you do to a run, you do with this one command: start it, watch it, find out why something failed, and see what it cost. `kubectl` is not needed.
- `pipeline --help` lists the commands, and `-v` before any of them shows each request to the cluster.

### Which graph does a command act on
- One graph and one workload at a time: both stand in the settings file, so a command names only a layer.
- `-c <file>` picks the settings file, `config/pipeline.yml` unless given. The first `-c` holds for every command after it, and another one is refused until `pipeline reset`. So a long day in one terminal cannot end in the wrong graph.
- `-g <graph>` puts another graph's name in its place for one command.
- Before you remove anything, look at the first line a command prints: it names the settings file and the graph.

### How is a run started
| command | what it does |
|---|---|
| `pipeline deploy` | installs the fixed parts in the cluster and hands it your keys; run it again after a change of the settings |
| `pipeline deploy --setup --submit-l2` | that, then the graph's table, then layer 2 |
| `pipeline deploy --oneshot` | builds everything the dataset asks for, asking first where to begin and end (`--from`, `--to`); things that do not depend on each other run side by side, unless `--sequential` |
| `pipeline deploy --all-layers` | runs every layer of the one workload in the settings |
| `pipeline setup` | makes the graph's table; `--exists` passes over one that is there |
| `pipeline mesh-meta` | writes what meshing needs into the graph, once, after ingest |
| `pipeline submit <layer>` | starts one layer, or starts it again; `--force` even if the one below is not complete |
| `pipeline sample <layer> <n>` | runs only `n` chunks, spread over the volume, to see how much they need |
| `pipeline image-preflight [image]` | checks an image before anything starts; the commands above do it by themselves |

- A whole run, `--oneshot` or `--all-layers`, stays in your terminal: keep it open, or start it in `tmux`. A stage you leave out of the range is taken for built.

### How is it watched
| command | what it shows |
|---|---|
| `pipeline status` | each layer's share that is done, its workers, what was tried again, what failed, the time and the cost, until Ctrl-C; `-o` once |
| `pipeline top <layer>` | how much of what they asked for the workers use |
| `pipeline costs <layer>` | what the layer has cost in this run |
| `pipeline runs`, `pipeline run <id>` | every run so far, and one of them by workload and layer |

- What is done goes up in whole batches. When every batch runs at once it stands at 0% for a while, and then jumps.

### How is a fault found
`retries` in the status counts workers that were started again and went on; they need nothing from you. When `failed` is above 0, or the share turns red, go from the layer to the chunk:

```shell
pipeline status            # which layer failed
pipeline inspect 3         # failed indexes: 3,40-71,90-103, the batches that failed
pipeline inspect 3 40      # that batch's own words: the chunk, and the error
```

```
layer 3 batch 40: 1000 chunks
fatal chunk 3_(46, 5, 29)
Traceback (most recent call last):
  ...
  ValueError: <the actual error>
```

| the worker ended with | what it means |
|---|---|
| 42 | a fault that would come again: its batch fails at once |
| 43 | its input breaks what it relies on: the whole layer ends at once, every worker of it, and `pipeline inspect <layer>` says why |
| 1 | one that may pass: the batch is tried again, `job.task_retries` times at most |
| nothing, as Google took the machine back | not counted at all |

- `pipeline pods <layer>` says on which machines the workers are and what they wait for, and `pipeline events <layer>` what the cluster did to them.
- Once the cause is mended, `pipeline submit <layer>` starts the layer again. Chunks that are done are passed over.
- After bad input, put it right and build it into a new table. A layer that is started again passes over the chunks that are done, also those built of what has changed since.
- Look at a failed batch before you pause or delete its layer: with its container the cluster forgets what it said.

### How is a run changed or stopped
| command | what it does |
|---|---|
| `pipeline scale <layer> <n>` | changes how many workers a running layer has |
| `pipeline apply` | brings running layers to the settings as they are now: how many workers, and how large each is |
| `pipeline pause`, `pipeline resume` | stops every worker and forgets nothing; goes on where it was, a whole run whose terminal was closed too |
| `pipeline delete <layer>` | removes a layer from the cluster |
| `pipeline undeploy` | removes all that these commands put into the cluster |
| `pipeline reset` | forgets which settings file was picked |
| `pipeline purge` | forgets every run that was recorded as going on, such as one a crash left behind; what they cost stays recorded |

- None of them touches the graph: its table, the meshes and the record of costs stay.

### Where do the costs come from
- Whenever a command looks at the cluster, it notes how long each worker has run. Costs are worked out from that by Google's prices for your region, so they are an estimate, and the closest one when `pipeline status` was left running.
- They are kept in a file on your machine, or in a database you name in the settings, and outlive the cluster.
- What is shown for a layer is this run's alone; `pipeline runs` has the earlier ones.

### What to read next
- [WORKLOADS.md](../WORKLOADS.md): each workload, step by step.
- [SIZING.md](../SIZING.md): how large a worker should be, and how many.
- [CLAUDE.md](../CLAUDE.md): where each part of the code is.
