"""Builders: Config -> Indexed Job / task Job (kubernetes client objects), and
helm values (dicts, rendered to YAML by helm — not client objects)."""

import hashlib
import re
from urllib.parse import urlsplit

from kubernetes import client

from . import cgcache, gke, note
from . import config as cfgmod
from .contract import STANDARD, WORKLOADS
from .costs import GP_MAX, billed_cpu, normalize_requests, parse_cpu, parse_mem
from .distribution import BAD_INPUT, FATAL
from .packing import fill_node

MIGRATE_COMMAND = ["python", "-m", "pychunkedgraph.pipeline.migrate"]
L2CACHE_COMMAND = ["python", "-m", "pcgl2cache.pipeline.l2cache"]
# All three are GKE's, so `gke` defines them; the names stay bound here because callers and
# tests import them from this module.
SPOT_SELECTOR = gke.SPOT_SELECTOR
BUILTIN_COMPUTE_CLASSES = gke.BUILTIN_COMPUTE_CLASSES
SPOT_TOLERATION = gke.SPOT_TOLERATION
UTIL_REQUESTS = {"cpu": "250m", "memory": "1Gi"}  # cheapest that still imports PCG

#: A spot preemption reruns the pod without spending a retry: the platform's doing, never
#: the task's. Every Job the operator renders carries it.
IGNORE_PREEMPTION = client.V1PodFailurePolicyRule(
    action="Ignore",
    on_pod_conditions=[
        client.V1PodFailurePolicyOnPodConditionsPattern(
            type="DisruptionTarget", status="True"
        )
    ],
)

#: How long a finished task Job outlives its run when the CLI dies before deleting it.
TASK_TTL_SECONDS = 3600
# Autopilot caps Spot pods at 25s and defaults to it. A worker cannot finish a chunk in
# any grace period, so the wait only slows every teardown and preemption. It lets go of
# its chunks' locks, which takes less than this; a lock that stays runs out, and a retry
# redoes the chunk.
GRACE_SECONDS = 5


def _workload_dns(cfg) -> str:
    # DNS-1123: migrate_cleanup's underscore is invalid in Job/container names
    return cfg.workload.replace("_", "-")


def job_name(cfg, layer: int) -> str:
    return f"{_workload_dns(cfg)}-l{layer}"


def task_name(cfg, name: str) -> str:
    """A task Job's name, per workload: stages set up in parallel never share one."""
    return f"{_workload_dns(cfg)}-{name}"


def _curve_value(curve, layer: int) -> float:
    val = curve.base * curve.factor ** (layer - 2) + curve.add
    return min(val, curve.max) if curve.max else val


def _said(res, layer: int, name: str) -> float | None:
    """What `res` has a layer ask for, its `cpu` or its `memory`; None where it does not
    say: per-layer override > curve."""
    exact = getattr(res.overrides.get(layer), name, None) if res else None
    if exact is not None:
        return float(exact)  # yaml can hand back a string
    curve = getattr(res, name) if res else None
    return _curve_value(curve, layer) if curve else None


def requests_for(job, layer: int) -> tuple:
    """(vCPU, GiB) for a layer: what `resources` says > what is measured."""

    def asked(name: str) -> float:
        for res in (job.resources, job.measured):
            value = _said(res, layer, name)
            if value is not None:
                return value
        raise SystemExit(
            f"job.resources.{name} is required — a base/factor curve or a per-layer override"
        )

    return asked("cpu"), asked("memory")


def batch_for(job, layer: int) -> int:
    """Chunks per task: `batch_divisor` divides `batch_size` once more with every layer
    above 2 — a chunk there is heavier, so a flat batch would balloon upper-layer tasks."""
    return max(1, job.batch_size // job.batch_divisor ** (layer - 2))


def _normalized(job, layer: int) -> tuple:
    """(vCPU, GiB, warnings) after the Autopilot snap — the one derivation the k8s
    requests and the process count both read, so they cannot disagree."""
    cpu, mem = requests_for(job, layer)
    res = job.resources
    # a curve's value alone. What an override names exactly, or was measured, is more
    # specific than a curve, and growing it would silently overrule it
    if res and res.cpu and res.pack and layer not in res.overrides:
        # only the default class has a ceiling; filling past it would just be clamped back
        cpu, mem = fill_node(cpu, mem, max_cpu=0.0 if job.compute_class else GP_MAX[0])
    return normalize_requests(cpu, mem, job.compute_class)


def layer_requests(job, layer: int) -> dict:
    """The layer's normalized k8s requests — the cheapest valid Autopilot point."""
    cpu, mem, warnings = _normalized(job, layer)
    for warning in warnings:
        note(warning)
    return {"cpu": f"{round(cpu * 1000)}m", "memory": f"{round(mem * 1024)}Mi"}


def normalized_requests(job, layer: int) -> tuple:
    """(vCPU, GiB) the pod will request — `layer_requests` without the warnings.

    A read-only consumer needs the numbers only; `layer_requests` notes each warning,
    which a Live view would reprint on every refresh."""
    cpu, mem, _ = _normalized(job, layer)
    return cpu, mem


# what a worker's processes are counted and divided by
PROCESS_FIELDS = ("processes_per_vcpu", "chunks_per_vcpu")
# An ingest's worker has so many chunks in hand at first for each vCPU, and for as much
# memory as is measured for one; later twice as many at the most, if it has room for them.
SIDE_BY_SIDE = 3


def layer_processes(job, layer: int) -> int:
    """Worker processes for the layer: `processes_per_vcpu` x the vCPUs the pod owns, and
    one at least for each chunk it has in hand.

    PCG's builder pools must size themselves from this: `mp.cpu_count()` is `os.cpu_count()`,
    i.e. the system's cores with no cgroup awareness, so it oversubscribes a small pod into
    CFS throttling. Counted off the *billed* cpu, which Autopilot rounds up to CPU_STEP: a
    1.9-vCPU ask is charged (and scheduled) as 2, so flooring the raw ask would idle a core.

    Oversubscribed by default because a parent-chunk worker waits on Bigtable a good part
    of its time, so one process per vCPU leaves the pod idle meanwhile. The cost is
    memory: the pod's request is split this many ways, and the Autopilot ceiling of
    6.5 GiB/vCPU makes that a hard cap per worker, so a layer that OOMs is tuned here
    rather than by raising memory."""
    if not job.parallel:
        return 1
    cpu, _, _ = _normalized(job, layer)  # layer_requests logs the warnings
    shared = int(billed_cpu(cpu)) * max(1, job.processes_per_vcpu)
    return max(chunks_at_once(job, layer)[0], shared)


def chunks_at_once(job, layer: int) -> tuple[int, int]:
    """How many chunks a worker of the layer builds side by side, each by a process of its
    own, as far as a batch has chunks: at first, and at the most. 1, 1: one after another,
    each by all of its processes."""
    if not job.parallel or (job.measured and layer >= cfgmod.LARGE):
        return 1, 1
    cpu, mem, _ = _normalized(job, layer)
    if job.chunks_per_vcpu:
        first = most = job.chunks_per_vcpu * max(1, int(billed_cpu(cpu)))
    elif job.measured:
        room = min(cpu, mem / _said(job.measured, layer, "memory"))
        first = max(1, int(round(SIDE_BY_SIDE * room, 6)))
        most = 2 * first
    else:
        return 1, 1
    batch = batch_for(job, layer)
    return min(first, batch), min(most, batch)


def job_requests(job) -> tuple:
    """(vCPU, GiB) the Job's pods actually request, off the live pod template.

    `pipeline apply` re-scales a running Job, so the yml curve is the value most likely
    to disagree with the pods being measured."""
    spec = job.spec.template.spec
    res = spec.containers[0].resources if spec.containers else None
    req = (res.requests if res else None) or {}
    return parse_cpu(req.get("cpu")), parse_mem(req.get("memory"))


def job_env(job) -> dict:
    """{name: value} for the Job's worker container env, off the live pod template."""
    spec = job.spec.template.spec
    env = (spec.containers[0].env if spec.containers else None) or []
    return {e.name: e.value for e in env if e.value is not None}


#: The label each of a graph's ConfigMaps carries, and undeploy's selector for it.
GRAPH_CONFIGMAP_LABEL = ("pipeline", "dataset")
GRAPH_CONFIGMAP_SELECTOR = "=".join(GRAPH_CONFIGMAP_LABEL)


def graph_configmap_labels(graph_id: str) -> dict[str, str]:
    return dict([GRAPH_CONFIGMAP_LABEL], graph=graph_id)


def _graph_configmap_name(kind: str, graph_id: str) -> str:
    """DNS-safe per-graph ConfigMap name; the raw id lives in the `graph` label."""
    prefix = f"pcg-{kind}-"
    safe = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", graph_id.lower())).strip("-")
    budget = 63 - len(prefix) - 7  # keep room for the "-xxxxxx" disambiguator
    changed = safe != graph_id or len(safe) > budget
    safe = safe[:budget].rstrip("-")
    if changed:  # sanitized or truncated ids could collide without the hash
        safe = f"{safe}-{hashlib.sha1(graph_id.encode()).hexdigest()[:6]}"
    return f"{prefix}{safe}"


def dataset_configmap_name(graph_id: str) -> str:
    return _graph_configmap_name("dataset", graph_id)


def l2cache_info_configmap_name(graph_id: str) -> str:
    """The ConfigMap holding the graph's saved graphene info, which l2cache Jobs mount."""
    return _graph_configmap_name("l2cache-info", graph_id)


def command_for(cfg):
    if cfg.workload in WORKLOADS:
        return WORKLOADS[cfg.workload].worker_argv()
    if cfg.workload == "migrate":
        return MIGRATE_COMMAND
    if cfg.workload == "migrate_cleanup":
        return MIGRATE_COMMAND + ["--clean"]
    if cfg.workload == "l2cache":  # commands.l2cache overrides the built-in
        return cfg.commands.get("l2cache") or L2CACHE_COMMAND
    return cfg.commands.get(cfg.workload)  # any other custom workload from pipeline.yml


def _spot_tolerations():
    return [client.V1Toleration(**SPOT_TOLERATION)]


def _secrets_mount():
    return client.V1VolumeMount(
        name="secrets", mount_path="/root/.cloudvolume/secrets", read_only=True
    )


def _secrets_volume(cfg):
    return client.V1Volume(
        name="secrets",
        secret=client.V1SecretVolumeSource(secret_name=cfg.secret_name, optional=True),
    )


def _env_from():
    return [
        client.V1EnvFromSource(
            config_map_ref=client.V1ConfigMapEnvSource(name=cfgmod.ENV_CONFIGMAP)
        )
    ]


def extra_env(cfg):
    """Operator env from pipeline.yml ``env:`` — injected into worker + util containers.
    Unset keys are skipped: container env overrides the ConfigMap, so injecting an
    empty value would clobber vars published there (e.g. BIGTABLE_*)."""
    return [
        client.V1EnvVar(name=k, value=str(v))
        for k, v in cfg.env.items()
        if v is not None and v != ""
    ]


def _failed_before():
    """How often the pod's batch failed before, which Kubernetes counts for a Job that
    has a retry budget per index, and notes on each of its pods."""
    path = "metadata.annotations['batch.kubernetes.io/job-index-failure-count']"
    source = client.V1EnvVarSource(
        field_ref=client.V1ObjectFieldSelector(field_path=path)
    )
    return client.V1EnvVar(name=STANDARD.worker_env.failed_before, value_from=source)


def _asked(name: str, resource: str, unit: str):
    """What the pod asks for of a resource, as the cluster has it in the end."""
    field = client.V1ResourceFieldSelector(resource=f"requests.{resource}", divisor=unit)
    source = client.V1EnvVarSource(resource_field_ref=field)
    return client.V1EnvVar(name=name, value_from=source)


#: Where an l2cache pod reads the graphene info setup saved, and the ConfigMap key for it.
L2CACHE_INFO_DIR = "/etc/l2cache"
L2CACHE_INFO_KEY = "info.json"
L2CACHE_INFO_PATH = f"{L2CACHE_INFO_DIR}/{L2CACHE_INFO_KEY}"


#: The graphene paths CloudVolume documents, `table`, `api/v<N>` and legacy `<N>`; each
#: serves its info at `/<modality>/table/<id>/info`.
GRAPHENE_PATH = re.compile(r"/(\w+)/(?:table|api/v[\d.]+|[\d.]+)/([\w.-]+)/?")


def l2cache_info_url(cfg) -> str:
    """The PCG server's info URL for the l2cache volume, or "" for a volume on any other
    scheme, whose info no PCG server serves.

    A graphene path outside `GRAPHENE_PATH` stops here, where every pod's CloudVolume
    would otherwise misread it."""
    cv = (cfg.dataset.get("l2cache_config") or {}).get("cv_path") or ""
    if not cv.startswith("graphene://"):
        return ""
    url = urlsplit(cv.removeprefix("graphene://").replace("middleauth+", ""))
    path = GRAPHENE_PATH.fullmatch(url.path)
    if url.scheme not in ("http", "https") or not url.netloc or not path:
        raise SystemExit(
            f"l2cache_config.cv_path {cv!r} is not a graphene path CloudVolume reads"
        )
    modality, table = path.groups()
    return f"{url.scheme}://{url.netloc}/{modality}/table/{table}/info"


def l2cache_info_volume(cfg) -> client.V1Volume | None:
    """The saved graphene info an l2cache Job mounts, so no pod asks the server for it.

    Optional: a pod missing it fails on the absent file, where a required volume would
    hold every pod in ContainerCreating, billed and silent."""
    if cfg.workload != "l2cache" or not l2cache_info_url(cfg):
        return None
    source = client.V1ConfigMapVolumeSource(
        name=l2cache_info_configmap_name(cfg.graph_id), optional=True
    )
    return client.V1Volume(name="l2cache-info", config_map=source)


def _l2cache_env(cfg):
    """The l2cache worker's config from ``l2cache_config`` (graphene cv + cache table);
    the snapshot timestamp is read worker-side off the cache table (recorded at setup,
    so the whole fleet shares it), not passed here. Empty for other workloads."""
    if cfg.workload != "l2cache":
        return []
    lc = cfg.dataset.get("l2cache_config") or {}
    pairs = {
        "L2CACHE_CV_PATH": lc.get("cv_path"),
        "L2CACHE_TABLE_ID": lc.get("table_id"),
        "L2CACHE_CV_INFO": L2CACHE_INFO_PATH if l2cache_info_volume(cfg) else None,
    }
    return [client.V1EnvVar(name=k, value=str(v)) for k, v in pairs.items() if v]


def job_spec(
    cfg,
    layer: int,
    chunks: int,
    completions: int,
    parallelism: int,
    *,
    batch_size=None,
    name=None,
    run_id="",
) -> client.V1Job:
    command = command_for(cfg)
    if not command:
        raise SystemExit(
            f"no container command for '{cfg.workload}'; set commands.{cfg.workload} in pipeline.yml"
        )
    batch_size = batch_for(cfg.job, layer) if batch_size is None else batch_size
    name = name or job_name(cfg, layer)
    # A custom ComputeClass owns spot-ness itself (spec.priorities carry `spot`) and GKE
    # rejects a pod that pins gke-spot alongside it; the built-in classes take both. The
    # toleration is only a permit, never a request, so a custom class whose priorities
    # omit `spot` provisions on-demand.
    compute_class = cfg.job.compute_class
    if compute_class and compute_class not in BUILTIN_COMPUTE_CLASSES:
        node_selector = {gke.COMPUTE_CLASS_LABEL: compute_class}
        note(
            f"compute class '{compute_class}' is not built-in: the gke-spot selector is "
            f"dropped, so spot must come from `spot: true` in its own spec.priorities"
        )
    else:
        node_selector = dict(SPOT_SELECTOR)
        if compute_class:
            node_selector[gke.COMPUTE_CLASS_LABEL] = compute_class
    # optional: co-locate workers in one zone (e.g. Bigtable's) for lower latency
    if cfg.zone:
        node_selector["topology.kubernetes.io/zone"] = cfg.zone

    requests = layer_requests(cfg.job, layer)
    at_once, at_most = chunks_at_once(cfg.job, layer)
    names = STANDARD.worker_env
    mounts, volumes = [_secrets_mount()], [_secrets_volume(cfg)]
    info = l2cache_info_volume(cfg)
    if info:
        mounts.append(
            client.V1VolumeMount(
                name=info.name, mount_path=L2CACHE_INFO_DIR, read_only=True
            )
        )
        volumes.append(info)
    container = client.V1Container(
        name=cfg.workload.replace("_", "-"),
        image=cfg.image(),
        command=command,
        env=[
            client.V1EnvVar(name=k, value=v)
            for k, v in (
                (names.graph_id, cfg.graph_id),
                (names.layer, str(layer)),
                (names.perm_seed, str(cfg.job.perm_seed)),
                (names.batch_size, str(batch_size)),
                # the builder's pool size: the pod's own cpu. Left to itself the pool uses
                # mp.cpu_count() (= os.cpu_count(), the *node*) and oversubscribes the pod.
                (names.n_processes, str(layer_processes(cfg.job, layer))),
                (names.chunks_at_once, str(at_once)),
                (names.chunks_at_most, str(at_most)),
            )
        ]
        + [_asked(names.cpu, "cpu", "1m"), _asked(names.memory, "memory", "1")]
        + [_failed_before()]
        + _l2cache_env(cfg)
        + extra_env(cfg),
        env_from=_env_from(),
        # requests only: Autopilot bills them and a cpu limit would forfeit the burst into
        # a node's spare cores for nothing. The pod-billed classes admit a template without
        # limits — only a class naming a machineFamily requires them.
        resources=client.V1ResourceRequirements(requests=requests),
        volume_mounts=mounts,
    )
    template = client.V1PodTemplateSpec(
        metadata=client.V1ObjectMeta(labels={"pipeline": cfg.workload}),
        spec=client.V1PodSpec(
            restart_policy="Never",
            service_account_name=cfg.workload_identity.service_account,
            node_selector=node_selector,
            tolerations=_spot_tolerations(),
            containers=[container],
            volumes=volumes,
            termination_grace_period_seconds=GRACE_SECONDS,
        ),
    )
    return client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(
            name=name,
            labels={
                "pipeline": cfg.workload,
                "graph": cfg.graph_id,
                "layer": str(layer),
            },
            # total chunks (N) so `status` shows chunk progress without re-reading meta;
            # run-id tags this Job's cost rows with the deploy that created it
            annotations={
                "chunks": str(chunks),
                "batch_size": str(batch_size),
                # the gate itself: PCG_N_PROCESSES is 1 both when parallelism is off and
                # when the layer simply owns one core, so the env cannot stand in for it
                "parallel": str(cfg.job.parallel),
                # the factors, not the product: PCG_N_PROCESSES also moves when a cpu-curve
                # edit does, and that is an `apply` field, not immutable drift
                **{key: str(getattr(cfg.job, key)) for key in PROCESS_FIELDS},
                "run-id": run_id,
            },
        ),
        spec=client.V1JobSpec(
            completion_mode="Indexed",
            completions=completions,
            parallelism=parallelism,
            backoff_limit_per_index=cfg.job.task_retries,
            # k8s rejects maxFailedIndexes > completions; small layers have few tasks
            max_failed_indexes=min(cfg.job.max_failed_tasks, completions),
            pod_failure_policy=client.V1PodFailurePolicy(
                rules=[
                    IGNORE_PREEMPTION,
                    client.V1PodFailurePolicyRule(
                        action="FailIndex",
                        on_exit_codes=client.V1PodFailurePolicyOnExitCodesRequirement(
                            operator="In", values=[FATAL]
                        ),
                    ),
                    client.V1PodFailurePolicyRule(
                        action="FailJob",  # ends every pod of the layer
                        on_exit_codes=client.V1PodFailurePolicyOnExitCodesRequirement(
                            operator="In", values=[BAD_INPUT]
                        ),
                    ),
                ]
            ),
            template=template,
        ),
    )


def max_parallelism(ramp_max: int, completions: int) -> int:
    """A Job's parallelism ceiling — never more concurrent pods than there are tasks."""
    return min(ramp_max, completions)


# Drift that invalidates work already done — the running Job is computing the wrong thing,
# so finished chunks are suspect and a resubmit is the point. Everything else only changes
# how pods are scheduled or retried: it reaches pods on the next resubmit anyway, and
# throwing away progress to apply it would redo every finished chunk. That matters because
# only ingest has a per-chunk done marker; meshing/l2cache/migrate would rebuild in full.
STALE_WORK_DRIFT = frozenset({"image", "perm_seed", "batch_size"})


def resubmit_drift(drift: list) -> list:
    """The subset of ``immutable_drift`` whose change makes completed work wrong."""
    return [d for d in drift if d[0] in STALE_WORK_DRIFT or d[0].startswith("env:")]


def immutable_drift(cfg, layer: int, job) -> list:
    """``(field, running, desired)`` for every immutable Job field whose yml value differs
    from the running Job — mirrors ``job_spec``. The live ``apply`` fields (resources,
    parallelism) and the per-deploy ``run-id`` are excluded; graph ownership is guarded
    separately by ``check_graph_owner``."""
    spec = job.spec
    container = spec.template.spec.containers[0]
    env = {e.name: e.value for e in (container.env or [])}
    selector = spec.template.spec.node_selector or {}
    annotations = job.metadata.annotations or {}
    checks = [
        ("perm_seed", env.get(STANDARD.worker_env.perm_seed), str(cfg.job.perm_seed)),
        ("batch_size", annotations.get("batch_size"), str(batch_for(cfg.job, layer))),
        # the gate and the factor, never PCG_N_PROCESSES: the product also tracks
        # job.resources, which `apply` edits live and must not read as drift
        ("parallel", annotations.get("parallel"), str(cfg.job.parallel)),
        # absent means the Job predates the annotation, not that it disagrees: reading
        # that as drift strands every already-running layer on the next upgrade
        *(
            (key, annotations.get(key, getattr(cfg.job, key)), getattr(cfg.job, key))
            for key in PROCESS_FIELDS
        ),
        (
            "compute_class",
            selector.get(gke.COMPUTE_CLASS_LABEL, ""),
            cfg.job.compute_class,
        ),
        ("zone", selector.get("topology.kubernetes.io/zone", ""), cfg.zone),
        ("image", container.image, cfg.image()),
        ("task_retries", spec.backoff_limit_per_index, cfg.job.task_retries),
        (
            "max_failed_tasks",
            spec.max_failed_indexes,
            min(cfg.job.max_failed_tasks, spec.completions),
        ),
    ]
    for var in _l2cache_env(cfg) + extra_env(cfg):  # workload + operator env vars
        checks.append((f"env:{var.name}", env.get(var.name), var.value))
    return [(field, run, want) for field, run, want in checks if str(run) != str(want)]


#: A task Job's label key; never `pipeline`, so layer listings, costs and pauses skip it.
TASK_LABEL = "pipeline-task"


def task_job_spec(
    cfg, name: str, argv: list[str], dataset_configmap=None, image=None
) -> client.V1Job:
    """A one-off task (setup, mesh-meta, a probe) as a single-pod Job on a spot node.

    It runs the workload's image unless `image` pins another; a preemption reruns the pod,
    any other failure fails the Job, and the dataset mount is opt-in."""
    mounts = [_secrets_mount()]
    volumes = [_secrets_volume(cfg)]
    if dataset_configmap:
        mounts.insert(
            0, client.V1VolumeMount(name="datasets", mount_path=STANDARD.dataset_dir)
        )
        volumes.insert(
            0,
            client.V1Volume(
                name="datasets",
                config_map=client.V1ConfigMapVolumeSource(name=dataset_configmap),
            ),
        )
    container = client.V1Container(
        name="task",
        image=image or cfg.image(),
        command=argv,
        env=extra_env(cfg),
        env_from=_env_from(),
        resources=client.V1ResourceRequirements(requests=UTIL_REQUESTS),
        volume_mounts=mounts,
    )
    labels = {TASK_LABEL: name, "graph": cfg.graph_id}
    return client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=client.V1ObjectMeta(name=task_name(cfg, name), labels=labels),
        spec=client.V1JobSpec(
            completions=1,
            parallelism=1,
            backoff_limit=0,
            ttl_seconds_after_finished=TASK_TTL_SECONDS,
            pod_failure_policy=client.V1PodFailurePolicy(rules=[IGNORE_PREEMPTION]),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=labels),
                spec=client.V1PodSpec(
                    restart_policy="Never",
                    service_account_name=cfg.workload_identity.service_account,
                    node_selector=SPOT_SELECTOR,
                    tolerations=_spot_tolerations(),
                    containers=[container],
                    volumes=volumes,
                ),
            ),
        ),
    )


def helm_values(cfg, secret_data=None) -> dict:
    values = {
        "serviceAccounts": [
            {
                "name": cfg.workload_identity.service_account,
                "namespace": cfg.namespace,
                "annotations": {gke.GSA_ANNOTATION: cfg.workload_identity.gsa_email},
            }
        ],
        "env": [
            {
                "name": cfgmod.ENV_CONFIGMAP,
                "namespace": cfg.namespace,
                "vars": {
                    STANDARD.pod_env.bigtable_project: cfg.bigtable.project,
                    STANDARD.pod_env.bigtable_instance: cfg.bigtable.instance,
                    # ADC: all Google clients (Bigtable + buckets) use the mounted key
                    STANDARD.pod_env.credentials: "/root/.cloudvolume/secrets/google-secret.json",
                },
            }
        ],
    }
    # helm owns the Secret's lifecycle (created/updated/removed with the release)
    values["secrets"] = (
        [{"name": cfg.secret_name, "namespace": cfg.namespace, "data": secret_data}]
        if secret_data
        else []
    )
    if cfg.persistent_util:
        values["deployments"] = [_util_deployment(cfg)]
    return values


def _util_deployment(cfg) -> dict:
    repo, sep, tag = cfg.images.pcg.rpartition(":")
    if not sep or "/" in tag:  # untagged image, or the colon was a registry port
        repo, tag = cfg.images.pcg, ""
    return {
        "enabled": True,
        "name": "pipeline-util",
        "namespace": cfg.namespace,
        "replicaCount": 1,
        "serviceAccountName": cfg.workload_identity.service_account,
        "hpa": {"enabled": False},
        "nodeSelector": SPOT_SELECTOR,
        "tolerations": [SPOT_TOLERATION],
        "affinity": {},
        "imagePullSecrets": [],
        "volumes": [
            {
                "name": "secrets-volume",
                "secret": {"secretName": cfg.secret_name, "optional": True},
            },
        ],
        "containers": [
            {
                "name": "util",
                "image": {"repository": repo, "tag": tag or "latest"},
                "command": ["python", "-u", "-c", cgcache.SERVER_SRC, cgcache.CG_SOCK],
                "volumeMounts": [
                    {
                        "name": "secrets-volume",
                        "mountPath": "/root/.cloudvolume/secrets",
                        "readOnly": True,
                    },
                ],
                "envFromConfigMap": [cfgmod.ENV_CONFIGMAP],
                "resources": {"requests": UTIL_REQUESTS},
            }
        ],
    }
