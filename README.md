> **Note:** `main` is under active rework; the previous stable pipeline is frozen on the [`legacy`](https://github.com/seung-lab/CAVEpipelines/tree/legacy) branch.

# CAVEpipelines

[![PyPI](https://img.shields.io/pypi/v/cave-pipeline.svg)](https://pypi.org/project/cave-pipeline/)
[![codecov](https://codecov.io/gh/seung-lab/CAVEpipelines/branch/main/graph/badge.svg)](https://codecov.io/gh/seung-lab/CAVEpipelines)

This package builds what [PyChunkedGraph](https://github.com/CAVEconnectome/PyChunkedGraph) serves: the graph of a segmented volume, its meshes, and numbers kept for each of its parts. It runs on a cluster of Google Kubernetes Engine that has machines only while there is work.

[What is this for](#what-is-this-for) · [Which words mean what](#which-words-mean-what) · [What happens in a run](#what-happens-in-a-run) · [How is it used](#how-is-it-used) · [What if something goes wrong](#what-if-something-goes-wrong) · [What always holds](#what-always-holds) · [What does it cost](#what-does-it-cost) · [What to read next](#what-to-read-next)

### What is this for
- Building a graph is millions of small pieces of work, each on one box of the volume, and each step up puts together what the step below made.
- This package gives that work to as many machines as you allow, sees to it that every piece is done, and tells you what it cost.
- There is no queue, and no server to keep running. Each worker finds out by itself which pieces are its own, does them and ends.
- The machines are spare ones, which Google sells for less and may take back at any time. Work lost that way is done again by itself.

### Which words mean what
| word | meaning |
|---|---|
| chunk | one box of the volume |
| layer | all chunks of one size: layer 2 has the smallest, and each layer above has larger ones, up to one chunk over the whole volume, the root |
| workload | what is built: `ingest` makes the graph, `meshing` its meshes, `l2cache` the numbers; `migrate` makes a graph of version 3 out of one of version 2 |
| batch | the chunks one worker gets, up to 1,000 of them unless set |
| worker | a container that is started for one batch and ends with it |

### What happens in a run
```
ingest     layer 2 → layer 3 → … → root
                                     ├─▶ meshing    layer 2 → … → as high as you ask for
                                     └─▶ l2cache    layer 2 alone, if your dataset asks for it
```

1. The chunks of a layer are mixed into an order every worker works out alike, and each worker takes its own stretch of it. Neighbours lie beside each other in the table, so mixed up they do not all write to one place of it at once.
2. A few workers start, and then more and more, as a new table needs time to spread over Google's machines.
3. A worker whose machine is taken back, or whose request fails on the way, is started again. It passes over the chunks that are done.
4. At 100% the layer is complete, and the next one can start: when you say so, or by itself in a whole run.

### How is it used
It needs Python 3.11, Terraform 1.6, Helm 3.13 and kubectl 1.30, or later ones, Google's command line tools, and a Bigtable instance.

1. **Make the cluster**, once, as [terraform/README.md](terraform/README.md) says.
2. **Install the command:**

   ```shell
   pip install -e ".[operator]"
   ```
3. **Say what to build.** Copy the two example files and fill them in, as [config/README.md](config/README.md) says:

   ```shell
   cp config/pipeline-example.yml config/pipeline.yml
   cp config/dataset-example.yml config/dataset.yml
   ```
4. **Build it**, all in one go:

   ```shell
   pipeline deploy --oneshot
   ```

   Or one layer at a time, to look at each before the next:

   ```shell
   pipeline deploy --setup --submit-l2    # the cluster's fixed parts, the graph's table, layer 2
   pipeline status                        # watch it to 100%
   pipeline submit 3                      # and so on, up to the root
   ```

   A run in one go stays in your terminal, so keep it open, or start it in `tmux`. `pipeline pause` from another terminal stops it and loses nothing, and `pipeline resume` goes on.
5. **Clean up:**

   ```shell
   pipeline undeploy                      # what the commands put into the cluster
   cd terraform && terraform destroy      # the cluster itself
   ```

   The graph, the meshes and the record of costs stay.

### What if something goes wrong
| what you see | what happened | what to do |
|---|---|---|
| `retries` goes up | workers were started again, and went on | nothing |
| `failed` is above 0 | a batch met a fault that trying again does not cure | [find it](cave_pipeline/README.md#how-is-a-fault-found), mend it, and submit the layer again |
| the share turns red | more batches failed than the settings allow, so the layer stopped | the same |
| the run ends on `bad input`, all its workers with it | the input breaks something the build relies on, and the line says what and where; the search ends at the first such thing | put the input right, and build it into a new table |
| your terminal closed in the middle of a run | the layer in hand goes on, and no other one is started | `pipeline resume` |
| a command ends in `FAIL` before anything starts | the image lacks something a worker needs; the command lists what | use an image that has it |
| it ends in `UNCHECKED` | Docker Hub did not hand over the image, for instance as you asked it too often | try again later |

### What always holds
| what | why |
|---|---|
| a layer starts only when the one below it is complete, unless you force it | its chunks are made out of those below |
| a chunk of the graph is written by one worker at a time, and once it is done, never again | writing it twice would put its parts into the graph twice |
| a run that was stopped goes on where it was | what is done is kept in the table and the bucket, not in the cluster |
| nothing starts with an image that lacks something a worker needs | thousands of workers would each fail on it, and be paid for |
| nothing here removes a graph or its meshes | they are what people work on |

### What does it cost
- Google bills each worker for the processors and memory it asks for, by the second, used or not. [SIZING.md](SIZING.md) says how to find out what a layer needs, and what else the bill depends on.
- The cluster itself has a fee for each hour it stands, with no worker in it too. [Google's page](https://cloud.google.com/kubernetes-engine/pricing) says how much, and what of it is free.
- `pipeline costs <layer>` says what a layer has cost, and `pipeline runs` lists every run. Both are estimates.

### What to read next
| to learn about | read |
|---|---|
| each workload, step by step | [WORKLOADS.md](WORKLOADS.md) |
| the commands, and how to find a fault | [cave_pipeline/README.md](cave_pipeline/README.md) |
| every setting | [config/README.md](config/README.md) |
| how large a worker is, how many run, and what that costs | [SIZING.md](SIZING.md) |
| the cluster | [terraform/README.md](terraform/README.md) |
| why it is built this way | [ARCHITECTURE.md](ARCHITECTURE.md) |
| how a version is released | [RELEASING.md](RELEASING.md) |
