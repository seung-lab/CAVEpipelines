# The settings

[What is this for](#what-is-this-for) · [How are they made](#how-are-they-made) · [What stands in `pipeline.yml`](#what-stands-in-pipelineyml) · [What stands in `dataset.yml`](#what-stands-in-datasetyml) · [Where are runs and costs kept](#where-are-runs-and-costs-kept) · [What to read next](#what-to-read-next)

### What is this for
Two files say everything about a run, and nothing about it stands anywhere else:

| file | what it says | who reads it |
|---|---|---|
| `pipeline.yml` | where and how to run: the cluster, the images, Bigtable, how large workers are and how many | every `pipeline` command |
| `dataset.yml` | what to build: where the segmentation is, how it is cut into chunks, the meshes | only `pipeline setup` and `pipeline mesh-meta`, which write it into the graph; workers read it there |

### How are they made
```shell
cp config/pipeline-example.yml config/pipeline.yml
cp config/dataset-example.yml config/dataset.yml
```

- Any other names do as well, such as `my_project.yml` with `my_project/dataset.yml`, so several projects lie side by side. `pipeline -c <file>` picks one, and it stays picked until `pipeline reset`.
- Git ignores all of them but the examples.

### What stands in `pipeline.yml`
**What to run, and where**

| setting | meaning |
|---|---|
| `graph_id` | the graph's name, which is its table's; `-g` puts another in its place for one command |
| `dataset` | the other file, seen from this one |
| `workload` | `ingest`, `meshing`, `l2cache`, `migrate_cleanup` or `migrate`; what each does is in [WORKLOADS.md](../WORKLOADS.md) |
| `images.pcg`, `images.l2cache` | the image each workload runs. The first must be public on Docker Hub, and is checked there before anything starts |
| `region` | the cluster's; costs are worked out by its prices |
| `zone` | keeps the workers in one zone, such as Bigtable's: answers come faster, and there are fewer spare machines to have |
| `bigtable.project`, `bigtable.instance` | where the graph's table is |
| `namespace` | the cluster's namespace for all of it |

**Who the workers are**

| setting | meaning |
|---|---|
| `workload_identity.gsa_email` | the workers' account, which [terraform](../terraform/README.md) names |
| `workload_identity.service_account` | its name inside the cluster |
| `secret_files` | the files under `secrets/` the workers are given, each under the name they look for. `google-secret.json` is needed: workers and commands sign in to Google with it. `cave-secret.json`, a CAVE token, is needed only to [register with CAVE](#cave_config-optional) and for an [`l2cache`](../WORKLOADS.md#l2cache) |
| `secret_name` | what they are called together in the cluster |

**How large, and how many**

[An ingest works all of these out by itself](../SIZING.md#what-does-an-ingest-work-out-by-itself), and what is set for it counts before that. The other workloads need the sizes, and how to find them is in [SIZING.md](../SIZING.md).

| setting | meaning |
|---|---|
| `job.batch_size`, `job.batch_divisor` | how many chunks one worker gets in layer 2, and what that is divided by, once more with every layer above it |
| `job.resources` | processors and memory of a worker, by layer |
| `job.compute_class` | a kind of machine other than the general one |
| `job.ramp` | how many workers a layer starts with, how fast they grow in number, and up to how many. `max: 0` goes by the nodes of your Bigtable |
| `job.ramp.adapt` | whether a whole run keeps [only as many as the table feeds](../SIZING.md#how-many-workers-run-at-once); unless set, an ingest does and nothing else |
| `job.parallel`, `job.processes_per_vcpu` | whether a worker has several processes, and how many for each processor where they share a chunk |
| `job.chunks_per_vcpu` | [how many chunks a worker builds at once](../SIZING.md#what-does-a-worker-do-with-several-processes) for each processor. Unless set, an ingest's finds out, and any other builds one |
| `job.task_retries` | how often a batch is tried again before it counts as failed |
| `job.max_failed_tasks` | how many batches may fail before the layer stops |
| `job.perm_seed` | which order the chunks are mixed into; the same number gives the same order |
| `job.workloads.<name>` | any of these for one workload alone, where they count before what stands in `job`. The example has a block for each but ingest |
| `job.workloads.<name>.start_layer` | the first layer to run, 2 unless set |

- **Take `start_layer` out again** once you have started again in the middle of a graph with it. Every layer below it is taken for built, so on a new graph it would leave out real work.

**The rest**

| setting | meaning |
|---|---|
| `persistent_util` | keeps one small container waiting, so that commands ask the graph's size in less than a second; `false` starts one each time |
| `env` | variables given to every worker and setup, such as those of a [migration](../WORKLOADS.md#migration). Bigtable's are set by themselves |
| `commands` | another program for a workload than its own |
| `database.cost`, `database.state` | [where runs and costs are kept](#where-are-runs-and-costs-kept) |

### What stands in `dataset.yml`
#### `data_source`
| setting | meaning |
|---|---|
| `WATERSHED` | the folder of the flat segmentation the graph is built on, with its `info` file |
| `EDGES` | the folder of the edges between its segments |
| `COMPONENTS` | the folder of what was joined into objects |

They are paths as [cloud-files](https://github.com/seung-lab/cloud-files/) and [CloudVolume](https://github.com/seung-lab/cloud-volume/) take them, such as `gs://bucket/ws`.

#### `graph_config`
| setting | meaning |
|---|---|
| `CHUNK_SIZE` | the size of a chunk of layer 2 in voxels, x, y and z |
| `FANOUT` | how many chunks along each side make one of the next layer |
| `SPATIAL_BITS`, `LAYER_ID_BITS` | how many bits of an ID say where its chunk is, and which layer |

The IDs are explained in [CloudVolume's wiki](https://github.com/seung-lab/cloud-volume/wiki/Graphene).

#### `ingest_config` (optional)
- `AGGLOMERATION`: the folder of the agglomeration as it was computed. When it is there, the edges and components are made from it first.

#### `backend_client`
- Leave it as it is in the example. The project and the instance are filled in from `pipeline.yml`.

#### `mesh_config` (meshing only)
Every whole build makes meshes, so `--oneshot` needs it.

| setting | meaning |
|---|---|
| `dir` | the folder for the meshes, inside `WATERSHED` |
| `dynamic_mesh_dir` | the folder for meshes made after an edit. Write `dynamic`: viewers look nowhere else yet |
| `mip` | how coarse a level of the segmentation to mesh; 0 is the finest |
| `max_layer` | the highest layer whose meshes are joined |
| `max_error` | how far a mesh may be simplified |
| `minishard_bits` | how each layer's files are divided, a number for each layer |

#### `l2cache_config` (optional)
When it is there, a whole build fills the cache too.

| setting | meaning |
|---|---|
| `cv_path` | the graph as CloudVolume opens it, `graphene://…/table/<graph_id>` |
| `table_id` | the cache's own table, which setup makes |
| `cave_host`, `cave_dataset`, `cave_service` | all three register the graph with CAVE, which the workers need where CAVE guards it |

#### `cave_config` (optional)
When it is there, `pipeline deploy` tells CAVE which dataset the graph's table belongs to, so that people can open it. It is tried once, and a failure stops nothing: register it by hand then.

| setting | meaning |
|---|---|
| `host` | CAVE's server, such as `https://proofreading.example.com` |
| `dataset` | the dataset the table belongs to |
| `service` | `pychunkedgraph`, unless set |

It signs in with the token in `cave-secret.json`.

### Where are runs and costs kept
- `database.cost` keeps how long each worker ran, for every run there ever was. `database.state` keeps how far the present run is, and is emptied by `pipeline undeploy`.
- Both are files under `costs/` on your machine, unless you name a database, such as `postgresql://…`. Do that when several people run pipelines, or when a paused run has to outlive your machine.

### What to read next
- [How large a worker is, how many run, and what it costs](../SIZING.md)
- [The workloads, step by step](../WORKLOADS.md)
- [The `pipeline` command](../cave_pipeline/README.md)
