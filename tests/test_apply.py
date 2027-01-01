"""`pipeline apply` — the reconcile of running layers from an edited pipeline.yml:
in-place pod resize + parallelism, gated by a strict immutable-field drift check."""

import dataclasses
import os
from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException

from cave_pipeline import config, kube, manifest, ops
from cave_pipeline.db import state


def _job(cfg, layer=2, completions=100, parallelism=4, run_id="deploy-1"):
    """A real Job built by job_spec, so immutable_drift is tested against the actual
    spec layout it mirrors (status is set to a running Job for reconcile)."""
    job = manifest.job_spec(
        cfg, layer, completions, completions, parallelism, run_id=run_id
    )
    job.status = SimpleNamespace(conditions=[])
    return job


def _pod(name, phase, container, requests):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(phase=phase),
        spec=SimpleNamespace(
            containers=[
                SimpleNamespace(
                    name=container, resources=SimpleNamespace(requests=requests)
                )
            ]
        ),
    )


# ---- immutable_drift: the strict guard rail ----------------------------------


def test_immutable_drift_none_for_matching_job(cfg):
    assert manifest.immutable_drift(cfg, 2, _job(cfg)) == []


def test_immutable_drift_ignores_run_id(cfg):
    # run-id is per-deploy mutable; a different one must NOT register as drift
    assert manifest.immutable_drift(cfg, 2, _job(cfg, run_id="other")) == []


@pytest.mark.parametrize(
    "mutate, field",
    [
        (lambda c: setattr(c.job, "perm_seed", 99), "perm_seed"),
        (lambda c: setattr(c.job, "batch_size", 500), "batch_size"),
        (lambda c: setattr(c.job, "compute_class", "Scale-Out"), "compute_class"),
        (lambda c: setattr(c, "zone", "us-east1-b"), "zone"),
        (lambda c: setattr(c.job, "task_retries", 9), "task_retries"),
        (lambda c: setattr(c.job, "max_failed_tasks", 999), "max_failed_tasks"),
        (lambda c: setattr(c.images, "pcg", "repo/pcg:new"), "image"),
        (lambda c: setattr(c.job, "parallel", False), "parallel"),
        # the documented OOM remedy: it only reaches pods via a resubmit, so it must drift
        (lambda c: setattr(c.job, "processes_per_vcpu", 1), "processes_per_vcpu"),
        (lambda c: setattr(c.job, "chunks_per_vcpu", 1), "chunks_per_vcpu"),
    ],
)
def test_immutable_drift_flags_each_changed_field(cfg, mutate, field):
    job = _job(cfg)  # built from the original cfg
    mutate(cfg)  # operator edits the yml after the Job is running
    assert field in {f for f, _, _ in manifest.immutable_drift(cfg, 2, job)}


def test_a_job_from_before_a_setting_has_not_drifted_from_it(cfg):
    job = _job(cfg)
    for key in manifest.PROCESS_FIELDS:
        del job.metadata.annotations[key]
    assert manifest.immutable_drift(cfg, 2, job) == []


def test_immutable_drift_ignores_a_resource_edit(cfg, container_env):
    """`apply` exists to resize a running layer, so a cpu-curve edit — which moves
    PCG_N_PROCESSES — must not register as immutable drift and block itself."""
    job = _job(cfg, layer=5)
    cfg.job.resources.cpu.base *= 2  # the "widen a saturated layer" edit
    assert manifest.layer_processes(cfg.job, 5) > int(
        container_env(job)["PCG_N_PROCESSES"]
    )  # the count really did move
    assert manifest.immutable_drift(cfg, 5, job) == []


def test_immutable_drift_flags_l2cache_env(cfg):
    cfg.workload = "l2cache"
    cfg.dataset["l2cache_config"] = {"cv_path": "gs://a", "table_id": "t"}
    job = _job(cfg)
    cfg.dataset["l2cache_config"]["cv_path"] = "gs://b"
    assert ("env:L2CACHE_CV_PATH", "gs://a", "gs://b") in manifest.immutable_drift(
        cfg, 2, job
    )


# ---- kube.resize_pod: the /resize subresource call ---------------------------


def _fake_core(monkeypatch, raise_status=None):
    calls = []

    def patch_resize(name, namespace, body):
        calls.append((name, namespace, body))
        if raise_status:
            raise ApiException(status=raise_status)

    monkeypatch.setattr(
        kube, "core", lambda: SimpleNamespace(patch_namespaced_pod_resize=patch_resize)
    )
    return calls


def test_resize_pod_targets_the_resize_subresource(monkeypatch):
    calls = _fake_core(monkeypatch)
    kube.resize_pod("ns", "pod-1", "ingest", {"cpu": "2000m", "memory": "8192Mi"})
    assert calls == [
        (
            "pod-1",
            "ns",
            {
                "spec": {
                    "containers": [
                        {
                            "name": "ingest",
                            "resources": {
                                "requests": {"cpu": "2000m", "memory": "8192Mi"}
                            },
                        }
                    ]
                }
            },
        )
    ]


@pytest.mark.parametrize("status", [404, 422])
def test_resize_pod_swallows_gone_and_unsupported(monkeypatch, status):
    _fake_core(monkeypatch, raise_status=status)
    kube.resize_pod("ns", "pod-1", "ingest", {"cpu": "1", "memory": "1Gi"})  # no raise


def test_resize_pod_reraises_other_errors(monkeypatch):
    _fake_core(monkeypatch, raise_status=500)
    with pytest.raises(ApiException):
        kube.resize_pod("ns", "pod-1", "ingest", {"cpu": "1", "memory": "1Gi"})


# ---- ops.reconcile: orchestration --------------------------------------------


@pytest.fixture
def fake_kube(monkeypatch):
    """Record set_parallelism / resize_pod; serve a configurable job + pod list."""
    rec = SimpleNamespace(parallelism=[], resized=[], jobs=[], pods=[])
    monkeypatch.setattr(kube, "list_jobs", lambda ns: rec.jobs)
    monkeypatch.setattr(kube, "pods_of", lambda ns, name: rec.pods)
    monkeypatch.setattr(
        kube, "set_parallelism", lambda ns, name, p: rec.parallelism.append((name, p))
    )
    monkeypatch.setattr(
        kube, "resize_pod", lambda ns, pod, c, r: rec.resized.append((pod, r))
    )
    monkeypatch.setattr(ops.util, "job_state", lambda job: "running")
    return rec


def test_reconcile_resizes_running_drifted_pods_and_scales(cfg, fake_kube):
    job = _job(cfg, completions=10, parallelism=4)  # ramp.max 256 -> cap 10; 4 drifts
    desired = manifest.layer_requests(cfg.job, 2)
    fake_kube.jobs = [job]
    fake_kube.pods = [
        _pod(
            "p-old", "Running", "ingest", {"cpu": "1", "memory": "1Gi"}
        ),  # drift -> resize
        _pod("p-ok", "Running", "ingest", desired),  # matches -> skip
        _pod(
            "p-pending", "Pending", "ingest", {"cpu": "1", "memory": "1Gi"}
        ),  # not Running
    ]
    ops.reconcile(cfg)
    assert fake_kube.parallelism == [(job.metadata.name, 10)]
    assert fake_kube.resized == [("p-old", desired)]


@pytest.mark.parametrize(
    "most, running, set_to", [(10, 4, []), (10, 12, [10]), (0, 4, [])]
)
def test_reconcile_leaves_a_number_that_a_run_adapts_below_the_most(
    cfg, fake_kube, monkeypatch, most, running, set_to
):
    """What its driver found out while the layer ran is not undone by a new size."""
    state.start_run(cfg, {"ingest"}, parallel=True, pid=os.getpid())
    cfg.job.ramp.adapt, cfg.job.ramp.max = True, most
    fake_kube.jobs, said = [_job(cfg, completions=100, parallelism=running)], []
    monkeypatch.setattr(ops, "note", said.append)
    ops.reconcile(cfg)
    assert [number for _, number in fake_kube.parallelism] == set_to
    assert ("`pipeline scale 2 <n>`" in said[0]) == (not set_to)


@pytest.mark.parametrize("run", ["none", "paused", "stalled", "by the file"])
def test_reconcile_raises_a_number_that_nobody_adapts(cfg, fake_kube, monkeypatch, run):
    """Of a layer that was submitted by itself, or whose run has stopped or goes by what
    the file says."""
    if run != "none":
        pid = None if run == "stalled" else os.getpid()
        state.start_run(cfg, {"ingest"}, parallel=True, pid=pid)
    if run == "paused":
        state.set_run_status(cfg, state.PAUSED)
    monkeypatch.setattr(ops.bigtable, "feeds", lambda c: 30)
    cfg.job.ramp.adapt, cfg.job.ramp.max = run != "by the file", 0
    fake_kube.jobs = [_job(cfg, completions=100, parallelism=4)]
    ops.reconcile(cfg)
    assert [number for _, number in fake_kube.parallelism] == [30]


def test_reconcile_skips_layer_on_immutable_drift(cfg, fake_kube):
    job = _job(cfg, parallelism=4)
    cfg.job.perm_seed = 99  # operator changed an immutable field
    fake_kube.jobs = [job]
    fake_kube.pods = [_pod("p", "Running", "ingest", {"cpu": "1", "memory": "1Gi"})]
    ops.reconcile(cfg)
    assert fake_kube.parallelism == [] and fake_kube.resized == []


@pytest.mark.parametrize("job, each", [(config.Job(), 1), (config.INGEST, 27)])
def test_a_sample_worker_has_a_batch_where_it_builds_chunks_side_by_side(
    cfg, container_env, monkeypatch, job, each
):
    """With fewer it would not come to as many as a real one, nor to its memory."""
    made = []
    sizes = config.Resources(cpu=config.Curve(1), memory=config.Curve(1))
    cfg.job = dataclasses.replace(job, resources=job.measured or sizes)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(ops.kube, "recreate_job", lambda ns, spec: made.append(spec))
    ops.sample(cfg, 4, 8)
    assert container_env(made[0])["PCG_BATCH_SIZE"] == str(each)
    assert made[0].spec.completions == made[0].spec.parallelism == 8
    notes = made[0].metadata.annotations
    assert (notes["chunks"], notes["sample"]) == (str(8 * each), "true")


@pytest.mark.parametrize("kind", ["complete", "sample", "suspended"])
def test_reconcile_skips_complete_sample_suspended(cfg, fake_kube, monkeypatch, kind):
    job = _job(cfg, parallelism=4)
    if kind == "complete":
        monkeypatch.setattr(ops.util, "job_state", lambda j: "complete")
    elif kind == "sample":
        job.metadata.annotations["sample"] = "1"
    else:
        job.spec.suspend = True
    fake_kube.jobs = [job]
    fake_kube.pods = [_pod("p", "Running", "ingest", {"cpu": "1", "memory": "1Gi"})]
    ops.reconcile(cfg)
    assert fake_kube.parallelism == [] and fake_kube.resized == []
