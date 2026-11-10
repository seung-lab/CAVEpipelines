---
name: pre-deploy
description: Check everything a CAVEpipelines run needs before it touches the cluster, a table or a bucket, for one settings file -- that the session points at this run, what it could write over, the account it runs as, its image, its input, and the Bigtable nodes, processors and sizes it gets. One block of read-only commands for each question, with what has to come out, then the commands that change something, handed to the operator in order. Use before the first run of a new or copied settings file, after a change of its graph, paths, project, image, key or workload, and whenever the operator asks whether a run is ready or wants to deploy, set up, sample, submit or build.
---

# Pre-deploy
[How it goes](#how-it-goes) · [1 This run](#1-is-it-this-run) · [2 Writes over](#2-what-could-it-write-over) · [3 Account](#3-may-its-account-do-all-of-it) · [4 Image](#4-can-the-image-run-it) · [5 Input](#5-is-the-input-where-the-settings-say) · [6 Nodes and sizes](#6-are-there-nodes-processors-and-sizes-for-it) · [7 Handover](#7-what-does-the-operator-run)

### How it goes
- Everything up to section 6 only reads. Run a section's block whole, and report one table for it: what was checked, what came out, whether it passes.
- One thing that does not pass holds the run. Say what it is, and hand over nothing of section 7.
- Fill each `<name>` in from the settings as they are in effect, which this prints for the settings file `CFG`:

  ```shell
  python -c "
  import dataclasses, sys, yaml
  from cave_pipeline import config
  cfg = dataclasses.asdict(config.load(sys.argv[1]))
  del cfg['database']  # can hold a password
  print(yaml.safe_dump(cfg, sort_keys=False))" CFG
  ```

- `<key file>` and `<token file>` are what `secret_files` has for `google-secret.json` and `cave-secret.json`. Never print the key or the token in them.
- Leave to `pipeline` what it refuses by itself: a layer whose lower one is not complete, a Job of another graph, too few `SPATIAL_BITS`, a `mip` the segmentation does not have. Above all do not search an ingest's input for faults: layer 2 holds it to what a graph relies on as it reads it, and ends the ingest at the first thing wrong.

### 1. Is it this run?
```shell
cat config/.current
pgrep -af '[p]ipeline.*(deploy|resume)'
kubectl config current-context
gcloud container clusters list --project=<project> --format='table(name,location,status)'
which helm kubectl gcloud gke-gcloud-auth-plugin
```

- The settings in effect have the workload, graph, images, project, instance and region the operator means, and a `job.start_layer` of 2, unless every layer below it is built already.
- There is no `config/.current`, or it holds `CFG`. Otherwise `pipeline reset` comes first in section 7.
- No other run is driven from here, and all four tools are found.
- The context is that of a cluster in `region`, and the cluster is `RUNNING`.

### 2. What could it write over?
```shell
gcloud bigtable instances tables list --instances=<instance> --project=<project> \
  --format='value(name.basename())'
gcloud bigtable backups list --instance=<instance> --project=<project> \
  --format='table(name.basename(),sourceTable.basename(),expireTime.date())'
gcloud storage ls <folder> | head -3        # each folder of the table below
find config -name '*.yml' -exec grep -Hn -e '<graph_id>' -e '<folder>' {} +
```

| workload | where it writes | what has to be there |
|---|---|---|
| `ingest` | the table `graph_id` | no such table. `setup` refuses one that is there, but a whole run, `deploy --oneshot` or `--all-layers`, builds on in it, which is right only for the same graph, stopped before |
| `ingest` with `AGGLOMERATION` | the folders `EDGES` and `COMPONENTS` as well | nothing, or an earlier try at this graph. Without `AGGLOMERATION` both are input: section 5 |
| `meshing` | `<WATERSHED>/<mesh_config.dir>` | nothing, or this graph's own meshes |
| `l2cache` | the table `l2cache_config.table_id`, which setup takes as it finds it | no such table, or this graph's own |
| `migrate_cleanup`, `migrate` | the graph itself | the table is a copy; or it has a backup, and a migrated copy was looked at before |

- No settings file but `CFG` and its dataset has these names. Git ignores settings files, so a search that goes by `.gitignore` misses them.

### 3. May its account do all of it?
The commands and every worker sign in with one account, by the key in `<key file>`.

```shell
jq -r '.client_email, .private_key_id' secrets/<key file>
gcloud iam service-accounts keys list --iam-account=<client_email> --managed-by=user
gcloud projects get-iam-policy <project> --flatten=bindings --format='value(bindings.role)' \
  --filter=bindings.members:serviceAccount:<client_email>
jq 'has("token")' secrets/<token file>
```

- The account is `workload_identity.gsa_email`. Its key is listed, and has not run out.
- It has the three roles [terraform](../../../terraform/serviceaccount.tf) gives: `roles/container.developer` in the cluster's project, `roles/bigtable.admin` in Bigtable's, which an ingest needs up to its last worker, and `roles/storage.objectAdmin` on every bucket. Ask a bucket of another project by itself, with `gcloud storage buckets get-iam-policy gs://<bucket>`.
- The last line is `true` where the dataset has a `cave_config` or an `l2cache_config`. The others need no token.

### 4. Can the image run it?
```shell
pipeline image-preflight <images.pcg>
docker run --rm --entrypoint python <images.pcg> -c "
from importlib.metadata import version
print(version('cave-pipeline'))"
```

- `image-preflight` prints nothing: it speaks only of what is wrong.
- For an ingest the version is 0.0.5 or later. A worker of an older one builds one chunk after another, and does not end the ingest on bad input.

It does not cover the image of `l2cache`. That one has to print `True`:

```shell
docker run --rm --entrypoint python <images.l2cache> -c "
import inspect
from pcgl2cache.pipeline.l2cache import worker
print('L2CACHE_CV_INFO' in inspect.getsource(worker))"
```

- With `False` each worker asks the graph's server how the graph is laid out. 10,000 at once failed on their DNS lookups, so lower `ramp.max`.

### 5. Is the input where the settings say?
**Ingest.** A chunk without a file counts as one without edges. So an ingest of the wrong folder ends well, with an empty graph, and nothing but this tells of it.

```shell
gcloud storage cat <WATERSHED>/info | jq -c '.scales[0].size'
# X = the first number / the first of CHUNK_SIZE, rounded up: so many chunks lie along x
gcloud storage ls '<EDGES>/edges_<X-1>_*' | head -1
gcloud storage ls '<COMPONENTS>/components_<X-1>_*' | head -1
gcloud storage ls '<EDGES>/edges_<X>_*' | head -1
```

- There are files for `X-1` in both folders, and none for `X`. A volume that ends in background can lack those for `X-1`: then there are some a few chunks further in.
- With `AGGLOMERATION` the input is there instead: `chunked_rg/in_chunk_0_<X-1>_*` and `remap/done_0_<X-1>_*`.

**Meshing.** `mesh-meta` refuses a graph whose ingest is not complete. Ask the operator whether people edit it already: the meshes show it as it was before the first edit.

**L2cache.** The graph's server is up, and answers with the `WATERSHED` and `CHUNK_SIZE` of the dataset:

```shell
curl -s -H "Authorization: Bearer $(jq -r .token secrets/<token file>)" \
  <server>/segmentation/table/<graph_id>/info | jq -c '{data_dir, chunk: .graph.chunk_size}'
```

### 6. Are there nodes, processors and sizes for it?
```shell
gcloud bigtable clusters list --instances=<instance> --project=<project> --format='table(
  location.basename(), serveNodes:label=NODES,
  clusterConfig.clusterAutoscalingConfig.autoscalingLimits.minServeNodes:label=LEAST,
  clusterConfig.clusterAutoscalingConfig.autoscalingLimits.maxServeNodes:label=MOST)'
gcloud compute regions describe <region> --project=<project> --format=json \
  | jq -c '.quotas[] | select(.metric == "PREEMPTIBLE_CPUS" or .metric == "CPUS")'
```

- Bigtable's cluster is in `region`. Before an ingest `LEAST` is already what the run is to have, as [nodes added later do not help at once](../../../SIZING.md#how-is-an-ingest-done-sooner).
- What is left of the quota holds the workers at their most: 15 processors for each node Bigtable can have in an ingest, `ramp.max` times the processors of its largest layer in any other workload. Spare machines count against `PREEMPTIBLE_CPUS`, or against `CPUS` where its limit is 0.
- An ingest [sizes its workers by itself](../../../SIZING.md#what-does-an-ingest-work-out-by-itself): `job.resources` is `null`, unless the operator means to set them. Any other workload has a curve there for `cpu` and for `memory`.

### 7. What does the operator run?
These change something, so they are the operator's: `deploy`, `setup`, `mesh-meta`, `sample`, `submit`, `scale`, `apply`, `pause`, `resume`, `delete`, `undeploy` and `purge`. Hand over one at a time, and look at what it did before the next:

| command | what to look at then |
|---|---|
| `pipeline -c CFG deploy` | it ended on `deployed` |
| `pipeline setup`, or `pipeline mesh-meta` for meshing | it ended without an error. For an ingest and an l2cache the new table is in the list of section 2 |
| `pipeline sample 2 10` | while they run, no worker comes near the memory it asked for in `pipeline top 2 -o`; then `pipeline inspect 2` has 10 ok and none failed |
| `pipeline submit 2`, and each next layer once the one below is complete; or every layer of this workload by itself, `pipeline deploy --all-layers` in `tmux` | `pipeline status -o` goes up, and no batch failed |

- `pipeline deploy --oneshot` is for a new graph alone. Whatever `workload` says, it begins with the ingest, then makes the meshes, and the l2cache if the dataset has one. So go through sections 2 to 6 for each of these first, with `workload` set to it.
