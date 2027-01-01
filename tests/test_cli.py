import logging
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from kubernetes.client import ApiException

from cave_pipeline import cli, ops
from cave_pipeline.term import DropTransientRetries


def _record(name, level):
    return logging.LogRecord(name, level, __file__, 1, "msg", None, None)


def test_transient_retries_dropped_from_urllib3_children_only():
    """Must hold on a *child* logger: kubernetes' Configuration resets the urllib3 level on
    construction, and a logger filter never sees records propagated up from a child."""
    keep = DropTransientRetries().filter
    assert not keep(_record("urllib3.connectionpool", logging.WARNING))
    assert keep(_record("urllib3.connectionpool", logging.ERROR))  # real failures survive
    assert keep(_record("pipeline", logging.WARNING))  # our own output is untouched


def run_cmd(command, argv, cfg):
    """Invoke one click command with a prebuilt Config (no group, no config file)."""
    return CliRunner().invoke(command, argv, obj=cfg, catch_exceptions=False)


def _capture_run_workload(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        cli.util,
        "run_workload",
        lambda c, name, argv, **kw: seen.update(name=name, argv=argv) or "",
    )
    return seen


def _capture_run_with_dataset(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        cli.util,
        "run_with_dataset",
        lambda c, name, argv: seen.update(name=name, argv=argv) or "",
    )
    return seen


def test_setup_runs_pipeline_ingest_setup(monkeypatch, cfg):
    seen = _capture_run_with_dataset(monkeypatch)  # ingest setup reads the dataset
    run_cmd(cli.setup, [], cfg)
    assert seen["argv"] == [
        "python",
        "-m",
        "pychunkedgraph.pipeline.ingest.setup",
        cfg.graph_id,
    ]


def test_a_refused_image_stops_deploy_before_helm(monkeypatch, cfg):
    """The check comes first, so a broken image never reaches helm, a prompt or a pod."""

    def refuse(self):
        raise SystemExit("image-preflight: breaks the PCG image contract")

    monkeypatch.setattr(cli.preflight.Preflight, "require", refuse)
    monkeypatch.setattr(ops, "deploy_infra", lambda c, s: pytest.fail("helm ran"))
    res = run_cmd(cli.deploy, [], cfg)
    assert res.exit_code == 1 and "breaks the PCG image contract" in res.output


def test_setup_enables_raw_when_agglomeration_present(monkeypatch, cfg):
    cfg.dataset["ingest_config"] = {"AGGLOMERATION": "gs://b/agg"}
    seen = _capture_run_with_dataset(monkeypatch)
    run_cmd(cli.setup, [], cfg)
    assert seen["argv"][-1] == "--raw"  # presence of the source enables the raw path


def test_setup_exists_flag_passes_exist_ok(monkeypatch, cfg):
    seen = _capture_run_with_dataset(monkeypatch)
    run_cmd(cli.setup, ["--exists"], cfg)
    assert "--exist-ok" in seen["argv"]  # resume-safe create reaches the worker
    seen.clear()
    run_cmd(cli.setup, [], cfg)
    assert "--exist-ok" not in seen["argv"]  # default errors on an existing table


def test_setup_runs_migrate_setup_for_migrate_workload(monkeypatch, cfg):
    cfg.workload = "migrate"
    seen = _capture_run_workload(monkeypatch)
    run_cmd(cli.setup, [], cfg)
    assert seen["argv"] == [
        "python",
        "-m",
        "pychunkedgraph.pipeline.migrate.setup",
        cfg.graph_id,
    ]


def test_setup_l2cache_creates_table_and_registers_cave(monkeypatch, cfg):
    cfg.workload = "l2cache"
    cfg.dataset["l2cache_config"] = {
        "table_id": "l2cache_g",
        "cv_path": "graphene://h/seg/table/g",
        "cave_host": "https://cave.example",
        "cave_dataset": "ds",
        "cave_service": "pychunkedgraph",
    }
    seen = _capture_run_workload(monkeypatch)
    run_cmd(cli.setup, [], cfg)
    assert seen["argv"] == [
        "python",
        "-m",
        "pcgl2cache.pipeline.l2cache.setup",
        "l2cache_g",
        cfg.graph_id,
        "graphene://h/seg/table/g",
        "--cave-host",
        "https://cave.example",
        "--cave-dataset",
        "ds",
        "--cave-service",
        "pychunkedgraph",
    ]


def test_setup_l2cache_skips_cave_when_unconfigured(monkeypatch, cfg):
    cfg.workload = "l2cache"  # public CV needs no CAVE registration
    cfg.dataset["l2cache_config"] = {
        "table_id": "g",
        "cv_path": "graphene://h/seg/table/g",
    }
    seen = _capture_run_workload(monkeypatch)
    run_cmd(cli.setup, [], cfg)
    assert "--cave-host" not in seen["argv"]


def test_setup_dispatches_meshing_to_mesh_meta(monkeypatch, cfg):
    cfg.workload = "meshing"  # meshing's setup is mesh-meta, never ingest.setup
    seen = _capture_run_with_dataset(monkeypatch)
    run_cmd(cli.setup, [], cfg)
    assert seen["argv"] == [
        "python",
        "-m",
        "pychunkedgraph.pipeline.meshing.setup",
        cfg.graph_id,
    ]


def test_mesh_meta_runs_pipeline_meshing_setup(monkeypatch, cfg):
    seen = _capture_run_with_dataset(monkeypatch)  # mesh meta reads mesh_config
    run_cmd(cli.mesh_meta, [], cfg)
    assert seen["name"] == "mesh-meta"
    assert seen["argv"] == [
        "python",
        "-m",
        "pychunkedgraph.pipeline.meshing.setup",
        cfg.graph_id,
    ]


def test_graph_id_flag_overrides_config(monkeypatch, cfg):
    monkeypatch.setattr(cli.config, "load", lambda name, workload=None: cfg)
    seen = _capture_run_with_dataset(monkeypatch)
    CliRunner().invoke(
        cli.cli, ["-g", "other_graph", "mesh-meta"], catch_exceptions=False
    )
    assert seen["argv"][-1] == "other_graph"  # the override reaches the workload


def test_api_errors_exit_cleanly(monkeypatch, cfg, stub_layer_counts):
    monkeypatch.setattr(cli.config, "load", lambda name, workload=None: cfg)
    stub_layer_counts(None)  # no cluster I/O

    def boom(ns, workload=None):
        raise ApiException(status=403, reason="Forbidden")

    monkeypatch.setattr(cli.kube, "list_jobs", boom)
    with pytest.raises(SystemExit, match="403"):
        cli._dispatch(
            ["status"]
        )  # main() wraps this in os._exit; _dispatch is the testable unit


def test_status_quiet_when_no_jobs(monkeypatch, cfg, stub_layer_counts):
    # cached a-priori counts persist locally across runs; they are NOT evidence of a
    # live deployment. With counts present but zero jobs, status must stay quiet.
    stub_layer_counts({2: 847, 3: 144})
    monkeypatch.setattr(cli.kube, "list_jobs", lambda ns, workload=None: [])
    built = {}
    monkeypatch.setattr(
        cli.util, "status_table", lambda c, t=None: built.setdefault("yes", True)
    )
    run_cmd(cli.status, ["--once"], cfg)
    assert not built  # no table rendered, just a note


def test_undeploy_deletes_jobs_then_uninstalls_release(monkeypatch, cfg):
    deleted, ran = [], {}
    job = SimpleNamespace(metadata=SimpleNamespace(name="ingest-l2"))
    cm = SimpleNamespace(metadata=SimpleNamespace(name="pcg-dataset-g"))
    monkeypatch.setattr(cli.kube, "list_jobs", lambda ns, workload=None: [job])
    monkeypatch.setattr(cli.kube, "delete_job", lambda ns, name: deleted.append(name))
    monkeypatch.setattr(cli.kube, "list_configmaps", lambda ns, sel: [cm])
    monkeypatch.setattr(
        cli.kube, "delete_configmap", lambda ns, name: deleted.append(name)
    )
    monkeypatch.setattr(
        ops.subprocess,
        "run",
        lambda argv, **kw: (
            ran.setdefault("argv", argv),
            SimpleNamespace(returncode=0, stdout="released", stderr=""),
        )[1],
    )
    run_cmd(cli.undeploy, ["--yes"], cfg)
    assert deleted == ["ingest-l2", "pcg-dataset-g"]  # jobs, then dataset configmaps
    assert ran["argv"][:2] == ["helm", "uninstall"]


def test_undeploy_clears_layer_counts_cache(monkeypatch, cfg, tmp_path):
    # stale cached counts would phantom-fill `status` after teardown; undeploy drops them.
    cfg.config_dir = str(tmp_path)
    cli.util._write_cache(cfg, {cfg.graph_id: {"2": 847, "3": 144}})
    monkeypatch.setattr(cli.kube, "list_jobs", lambda ns, workload=None: [])
    monkeypatch.setattr(cli.kube, "list_configmaps", lambda ns, sel: [])
    monkeypatch.setattr(
        ops.subprocess,
        "run",
        lambda argv, **kw: SimpleNamespace(returncode=0, stdout="released", stderr=""),
    )
    run_cmd(cli.undeploy, ["--yes"], cfg)
    assert cli.util.cached_layer_counts(cfg) is None


def test_undeploy_requires_confirmation(monkeypatch, cfg):
    # a destructive teardown must not run unprompted
    monkeypatch.setattr(cli.kube, "list_jobs", lambda ns, workload=None: [])
    ran = []
    monkeypatch.setattr(
        ops.subprocess,
        "run",
        lambda argv, **kw: (
            ran.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )
    res = CliRunner().invoke(cli.undeploy, [], obj=cfg, input="n\n")
    assert res.exit_code != 0  # aborted at the prompt
    assert not ran  # helm uninstall never runs


@pytest.mark.parametrize("why", ["edge 1 to 2 is alone", None])
def test_inspect_says_that_a_layer_ended_on_bad_input(monkeypatch, cfg, make_job, why):
    """And then nothing of batches that failed, as there is none to look at."""
    job = make_job(succeeded=3, failed=1)
    monkeypatch.setattr(cli.kube, "read_job", lambda ns, name: job)
    monkeypatch.setattr(cli.util, "bad_input", lambda c, j: why)
    told = []
    monkeypatch.setattr(cli, "note", told.append)
    run_cmd(cli.inspect, ["2"], cfg)
    assert ("ended on bad input: edge 1 to 2 is alone" in told) == bool(why)
    assert any("no permanently-failed indexes" in line for line in told) != bool(why)


def test_delete_requires_confirmation_then_deletes_with_yes(monkeypatch, cfg):
    deleted = []
    monkeypatch.setattr(cli.kube, "delete_job", lambda ns, name: deleted.append(name))
    res = CliRunner().invoke(cli.delete, ["2"], obj=cfg, input="n\n")
    assert res.exit_code != 0 and not deleted  # aborts before any deletion
    run_cmd(cli.delete, ["2", "--yes"], cfg)
    assert deleted == [cli.manifest.job_name(cfg, 2)]  # --yes deletes the layer's Job


def test_layer_counts_cache_round_trip(monkeypatch, cfg, tmp_path):
    cfg.config_dir = str(tmp_path)
    calls = []
    monkeypatch.setattr(
        cli.util,
        "_query_meta",
        lambda c, op, gid, quiet=False: calls.append(op) or "import noise\n100 50 1\n",
    )
    assert cli.util.read_layer_counts(cfg) == {2: 100, 3: 50, 4: 1}
    assert cli.util.read_layer_counts(cfg) == {2: 100, 3: 50, 4: 1}  # served from cache
    assert calls == ["counts"]  # ChunkedGraph hit exactly once
    assert cli.util.read_n(cfg, 3) == 50
    cli.util.invalidate_layer_counts(cfg)
    cli.util.read_layer_counts(cfg)
    assert calls == ["counts", "counts"]  # recomputed after invalidate


def test_layer_counts_failure_is_loud(monkeypatch, cfg):
    # unparseable pod output must never be read as empty/zero counts
    monkeypatch.setattr(
        cli.util, "_query_meta", lambda c, op, gid, quiet=False: "WARNING: only noise\n"
    )
    with pytest.raises(SystemExit, match="could not read layer counts"):
        cli.util.read_layer_counts(cfg)


def test_runs_command_reads_the_cost_db(cfg, seed_cost):
    assert run_cmd(cli.runs, [], cfg).output == ""  # empty db -> note (stderr), no table
    seed_cost("r1")
    assert "r1" in run_cmd(cli.runs, [], cfg).output  # rows -> table printed to stdout


def test_run_command_reads_the_cost_db(cfg, seed_cost):
    assert run_cmd(cli.run, ["r1"], cfg).output == ""  # unknown run -> note, no table
    seed_cost("r1", workload="meshing")
    assert (
        "r1" in run_cmd(cli.run, ["r1"], cfg).output
    )  # found -> breakdown (title "run r1")
