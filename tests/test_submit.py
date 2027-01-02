from types import SimpleNamespace

import pytest
from kubernetes.client import ApiException

from cave_pipeline import cli, manifest, ops


def test_meshing_submit_requires_mesh_meta(monkeypatch, cfg):
    cfg.workload = "meshing"  # workers silently default mip=0 without it
    monkeypatch.setattr(ops.util, "mesh_meta_written", lambda c: False)
    with pytest.raises(SystemExit, match="mesh-meta"):
        ops.submit(cfg, 2)


def test_submit_refuses_jobs_owned_by_another_graph(cfg, make_job):
    job = make_job(graph="other")
    with pytest.raises(SystemExit, match="belongs to graph"):
        ops.check_graph_owner(cfg, job)
    ops.check_graph_owner(cfg, job, force=True)  # explicit override
    job.metadata.labels = {"graph": cfg.graph_id}
    ops.check_graph_owner(cfg, job)  # own job passes


def test_submit_blocks_until_prev_layer_complete(monkeypatch, cfg, make_job):
    running = make_job(conditions=[])
    monkeypatch.setattr(
        cli.kube,
        "batch",
        lambda: SimpleNamespace(read_namespaced_job=lambda n, ns: running),
    )
    with pytest.raises(SystemExit, match="not complete"):
        ops.require_prev_complete(cfg, 3, force=False)
    ops.require_prev_complete(cfg, 3, force=True)  # override -> no raise
    ops.require_prev_complete(cfg, 2, force=False)  # L2 has no predecessor


def test_start_layer_is_the_gate_floor(monkeypatch, cfg, make_job):
    """The run's first layer has nothing below it, so the gate must clear at start_layer
    however the layer is submitted — otherwise `pipeline submit 3` is refused for a layer
    job.start_layer already declares built."""
    running = make_job(conditions=[])
    monkeypatch.setattr(
        cli.kube,
        "batch",
        lambda: SimpleNamespace(read_namespaced_job=lambda n, ns: running),
    )
    cfg.job.start_layer = 3
    said = []
    monkeypatch.setattr(ops, "note", said.append)
    ops.require_prev_complete(cfg, 3, force=False)  # at the floor: nothing below to check
    assert "completeness gate skipped" in said[0]  # never waived silently
    with pytest.raises(SystemExit, match="not complete"):
        ops.require_prev_complete(cfg, 4, force=False)  # above it: still gated


def test_meshing_mesh_meta_guard_survives_a_raised_start_layer(
    monkeypatch, cfg, no_cost_sample, no_sleep
):
    """`submit 2` must stay guarded when start_layer is higher — an unguarded L2 writes a
    whole marching-cubes pass at the default mip=0."""
    cfg.workload = "meshing"
    cfg.job.start_layer = 3
    monkeypatch.setattr(ops.util, "mesh_meta_written", lambda c: False)
    for layer in (2, 3):
        with pytest.raises(SystemExit, match="mesh-meta"):
            ops.submit(cfg, layer)
    # and stops above it: an unconditional check would probe graph meta on every submit
    probed = []
    monkeypatch.setattr(ops.util, "mesh_meta_written", lambda c: probed.append(c) or True)
    monkeypatch.setattr(ops, "require_prev_complete", lambda *a, **k: None)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 1)
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, spec: None)
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: None)
    ops.submit(cfg, 4)
    assert probed == []


def test_sample_runs_never_satisfy_the_layer_gate(monkeypatch, cfg, make_job):
    done_sample = make_job(
        conditions=[SimpleNamespace(type="Complete", status="True")],
        annotations={"sample": "true"},
    )
    monkeypatch.setattr(
        cli.kube,
        "batch",
        lambda: SimpleNamespace(read_namespaced_job=lambda n, ns: done_sample),
    )
    with pytest.raises(SystemExit, match="sample run"):
        ops.require_prev_complete(cfg, 3, force=False)


def test_sample_refuses_to_replace_a_real_job(monkeypatch, cfg, make_job):
    real = make_job(conditions=[])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: real)
    with pytest.raises(SystemExit, match="already has a real job"):
        ops.sample(cfg, 2, 5)
    recreated = []
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: recreated.append(s))
    ops.sample(cfg, 2, 5)
    assert recreated[0].metadata.annotations["sample"] == "true"  # gate marker


def test_l2cache_sample_waits_for_setup_to_save_the_info(monkeypatch, cfg):
    """Without it every pod would start, fail on the absent file and spend its retries."""
    cfg.workload = "l2cache"
    cv = "graphene://https://h/segmentation/table/g"
    cfg.dataset["l2cache_config"] = {"table_id": "l2cache_g", "cv_path": cv}
    saved, recreated = [], []
    monkeypatch.setattr(cli.kube, "list_configmaps", lambda ns, selector: saved)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: recreated.append(s))
    with pytest.raises(SystemExit, match="pipeline setup"):
        ops.sample(cfg, 2, 5)
    name = manifest.l2cache_info_configmap_name(cfg.graph_id)
    saved.append(SimpleNamespace(metadata=SimpleNamespace(name=name)))
    ops.sample(cfg, 2, 5)
    assert len(recreated) == 1


def test_submit_sizes_job_and_ramps_to_pmax(monkeypatch, cfg, no_cost_sample, no_sleep):
    cfg.job.ramp = cli.config.Ramp(start=4, factor=2, period=60, max=256)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 10001)
    created, scaled = [], []
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: created.append(s))
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: scaled.append(p))
    ops.submit(cfg, 2)
    spec = created[0].spec
    assert spec.completions == 11  # ceil(10001 / 1000)
    assert spec.parallelism == 4  # ramp.start
    assert scaled == [8, 11]  # doubles, then caps at the task count


def test_a_layer_that_ends_on_bad_input_gets_no_more_workers(
    monkeypatch, cfg, make_job, no_sleep
):
    """Who submitted it is told why, and what its workers cost is recorded to their end."""
    cfg.job.ramp = cli.config.Ramp(start=4, factor=2, period=60, max=256)
    going, ended = make_job(), make_job()
    jobs, scaled, finals = iter([None, going, ended]), [], []
    monkeypatch.setattr(ops.cost, "sample", lambda c, final=False: finals.append(final))
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: next(jobs))
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 100_000)
    why = {id(going): None, id(ended): "edge 1 to 2 is alone"}
    monkeypatch.setattr(ops.util, "bad_input", lambda c, job: why[id(job)])
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: None)
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: scaled.append(p))
    with pytest.raises(ops.BadInput, match="L2 .*bad input: edge 1 to 2 is alone"):
        ops.submit(cfg, 2)
    assert (scaled, finals) == ([8], [False, True])


@pytest.mark.parametrize("stays, most", [(False, 6), (True, 11)])
def test_a_layer_whose_most_workers_are_not_said_goes_by_bigtable_s_nodes(
    monkeypatch, cfg, no_cost_sample, no_sleep, stays, most
):
    """Unless somebody stays with it, who sees how many its table feeds."""
    cfg.job.ramp.max, scaled = 0, []
    crowd = SimpleNamespace(begin=lambda most: scaled.append(most) or most)
    monkeypatch.setattr(ops.bigtable, "feeds", lambda c: 6)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 10001)
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: None)
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: scaled.append(p))
    ops.submit(cfg, 2, crowd=crowd if stays else None)
    assert scaled == [most]


def test_submit_leaves_the_number_of_workers_to_who_stays_with_the_layer(
    monkeypatch, cfg, no_cost_sample, no_sleep
):
    asked, created, scaled = [], [], []
    crowd = SimpleNamespace(begin=lambda most: asked.append(most) or 7)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: None)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 10001)
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: created.append(s))
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: scaled.append(p))
    ops.submit(cfg, 2, crowd=crowd)
    assert (asked, created[0].spec.parallelism, scaled) == ([11], 7, [])


def test_submit_uses_the_layer_adjusted_batch(
    monkeypatch, cfg, make_job, no_cost_sample, no_sleep
):
    done = make_job(conditions=[SimpleNamespace(type="Complete", status="True")])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: done if layer == 2 else None)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 1000)
    created = []
    monkeypatch.setattr(cli.kube, "recreate_job", lambda ns, s: created.append(s))
    monkeypatch.setattr(cli.kube, "set_parallelism", lambda ns, n, p: None)
    ops.submit(cfg, 3)
    # completions and the worker's batch annotation must agree, or tasks mis-slice
    assert created[0].spec.completions == 2  # ceil(1000 / (1000 // 2))
    assert created[0].metadata.annotations["batch_size"] == "500"


def test_submit_blocks_when_prev_layer_missing(monkeypatch, cfg):
    def boom(name, ns):
        raise ApiException(status=404, reason="Not Found")

    monkeypatch.setattr(
        cli.kube, "batch", lambda: SimpleNamespace(read_namespaced_job=boom)
    )
    with pytest.raises(SystemExit, match="submit it first"):
        ops.require_prev_complete(cfg, 3, force=False)
