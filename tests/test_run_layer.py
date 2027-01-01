from types import SimpleNamespace

import pytest

from cave_pipeline import config, ops
from cave_pipeline.crowd import Crowd
from cave_pipeline.db import state

_CONDS = {
    "complete": [SimpleNamespace(type="Complete", status="True")],
    "running": [],
}


def test_run_layer_skips_complete_layers(monkeypatch, cfg, make_job, no_cost_sample):
    job = make_job(conditions=_CONDS["complete"], succeeded=5)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: job)
    submitted = []
    monkeypatch.setattr(ops, "submit", lambda c, layer: submitted.append(True))
    ops.run_layer(cfg, 2)
    assert not submitted


def test_skipping_a_complete_layer_still_closes_out_its_cost(monkeypatch, cfg, make_job):
    """A driver that died mid-layer never ran the poll loop's final pass, so the layer's
    last pods stay frozen at an interim estimate until something re-reads them."""
    job = make_job(conditions=_CONDS["complete"], succeeded=5)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: job)
    monkeypatch.setattr(ops, "submit", lambda c, layer: None)
    finals = []
    monkeypatch.setattr(ops.cost, "sample", lambda c, final=False: finals.append(final))
    ops.run_layer(cfg, 2)
    assert finals == [True]  # true terminated timestamps, not the interim freeze


def test_run_layer_attaches_and_stops_on_dead_tasks(
    monkeypatch, running_run, make_job, no_cost_sample
):
    job = make_job(conditions=_CONDS["running"], succeeded=5, failed_indexes="0-3")
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: job)
    submitted = []
    monkeypatch.setattr(ops, "submit", lambda c, layer: submitted.append(True))
    monkeypatch.setattr(ops.util, "bad_input", lambda c, job: None)
    with pytest.raises(SystemExit, match="inspect 2"):
        ops.run_layer(running_run, 2)
    assert not submitted  # a running layer is attached, never recreated


def test_run_layer_says_what_is_wrong_with_the_input(
    monkeypatch, running_run, make_job, no_cost_sample
):
    failed = [SimpleNamespace(type="FailureTarget", status="True")]
    jobs = iter([make_job(conditions=[]), make_job(conditions=failed)])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: next(jobs))
    monkeypatch.setattr(ops.util, "bad_input", lambda c, job: "edge 1 to 2 is alone")
    with pytest.raises(ops.BadInput, match="bad input: edge 1 to 2 is alone") as told:
        ops.run_layer(running_run, 2)
    assert "new table" in str(told.value) and "\n" not in str(told.value)


@pytest.mark.parametrize("why", ["edge 1 to 2 is alone", None])
def test_who_starts_a_layer_again_is_told_that_it_ended_on_bad_input(
    monkeypatch, running_run, make_job, no_cost_sample, no_sleep, why
):
    """And what that passes over; one that failed otherwise starts without a word of it."""
    ended = make_job(conditions=[SimpleNamespace(type="Failed", status="True")])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: ended)
    monkeypatch.setattr(ops.util, "bad_input", lambda c, job: why)
    monkeypatch.setattr(ops.util, "read_n", lambda c, layer: 1)
    made, said = [], []
    monkeypatch.setattr(ops.kube, "recreate_job", lambda ns, job: made.append(job))
    monkeypatch.setattr(ops, "note", said.append)
    ops.submit(running_run, 2)
    assert len(made) == 1
    assert any("ended on bad input before" in line for line in said) == bool(why)


def test_run_layer_replaces_a_stale_job_it_would_otherwise_attach_to(
    monkeypatch, running_run, make_job, no_cost_sample
):
    """A running Job carries the image it was created with, so attaching blind runs the
    old one — this is how a suspended dev5 Job survived a config bumped to dev6."""
    stale = make_job(conditions=_CONDS["running"], image="repo/pcg:old", succeeded=0)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: stale)
    submitted = []
    monkeypatch.setattr(ops, "submit", lambda c, layer: submitted.append(layer))
    monkeypatch.setattr(
        ops.util, "job_progress", lambda j, t=None: 1 / 0
    )  # stop the poll
    with pytest.raises(ZeroDivisionError):
        ops.run_layer(running_run, 2)
    assert submitted == [2]  # rebuilt from the yml, not attached


def test_run_layer_replaces_a_drifted_job_that_has_progress(
    monkeypatch, running_run, make_job, no_cost_sample
):
    """Completed tasks must not pin a bad image: chunks carry their own done marker, so a
    replacement re-scans them. Halting here made `resume` useless after an image fix."""
    stale = make_job(conditions=_CONDS["running"], image="repo/pcg:old", succeeded=7)
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: stale)
    submitted = []
    monkeypatch.setattr(ops, "submit", lambda c, layer: submitted.append(layer))
    monkeypatch.setattr(
        ops.util, "job_progress", lambda j, t=None: 1 / 0
    )  # stop the poll
    with pytest.raises(ZeroDivisionError):
        ops.run_layer(running_run, 2)
    assert submitted == [2]


def test_run_layer_attaches_when_drift_only_changes_scheduling(
    monkeypatch, running_run, make_job, no_cost_sample
):
    """`processes_per_vcpu` changes how a chunk is worked, not what it produces, so the
    finished chunks stay valid — resubmitting to apply it would rebuild all of them."""
    drifted = make_job(
        conditions=_CONDS["running"],
        annotations={"processes_per_vcpu": "9"},
        succeeded=7,
    )
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: drifted)
    submitted = []
    monkeypatch.setattr(ops, "submit", lambda c, layer: submitted.append(layer))
    monkeypatch.setattr(
        ops.util, "job_progress", lambda j, t=None: 1 / 0
    )  # stop the poll
    with pytest.raises(ZeroDivisionError):  # reached the poll, so it attached
        ops.run_layer(running_run, 2)
    assert not submitted


@pytest.mark.parametrize(
    "at_most, key",
    [(None, "processes_per_vcpu"), ("1", "processes_per_vcpu"), ("3", "chunks_per_vcpu")],
)
def test_a_layer_out_of_memory_is_told_the_setting_that_counts_there(
    monkeypatch, running_run, make_job, at_most, key
):
    """By what its pods were made with: a run has layers of several workloads."""
    job = make_job(active=1, annotations={"run-id": state.get_run(running_run).run_id})
    env = job.spec.template.spec.containers[0].env
    told = next(one for one in env if one.name == "PCG_CHUNKS_AT_MOST")
    told.value = at_most
    killed = SimpleNamespace(metadata=SimpleNamespace(uid="e"))
    events, looks, said = iter([[], [killed]]), iter([False, True]), []
    monkeypatch.setattr(ops.kube, "oom_events", lambda ns: next(events))
    monkeypatch.setattr(ops.kube, "list_jobs", lambda ns: [job])
    monkeypatch.setattr(ops, "note", said.append)
    ops._watch_oom(running_run, SimpleNamespace(wait=lambda seconds: next(looks)))
    assert [f"set job.{key} lower" in one for one in said] == [True]


@pytest.mark.parametrize("image", [None, "repo/pcg:old"])
def test_a_layer_that_is_started_begins_with_its_crowd_s_number(
    monkeypatch, running_run, make_job, no_cost_sample, image
):
    """Where it has no Job yet, and where the one it has was made with another image."""
    crowd, started = Crowd(running_run.job.ramp, 30, 256), []
    there = make_job(conditions=_CONDS["running"], image=image) if image else None
    jobs = iter([there, make_job(conditions=_CONDS["complete"], succeeded=5)])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: next(jobs))

    def submit(c, layer, crowd=None):
        started.append((layer, crowd))

    monkeypatch.setattr(ops, "submit", submit)
    ops.run_layer(running_run, 2, crowd=crowd)
    assert started == [(2, crowd)]


@pytest.mark.parametrize(
    "most, batches, by_hand, had",
    [
        (80, 1000, None, [40, 80, 60]),
        (0, 1000, None, [40, 80, 60]),
        (80, 1000, 50, [40, 80, 50]),
        (80, 80, None, [40, 80]),
    ],
)
def test_a_layer_has_the_workers_its_table_feeds(
    monkeypatch,
    running_run,
    make_job,
    no_cost_sample,
    no_sleep,
    most,
    batches,
    by_hand,
    had,
):
    """One that runs already, by what the metrics tell of them, whether or not the file
    says a most: until somebody sets a number by hand, and while some batches wait for a
    worker."""
    ramp = config.Ramp(start=16, factor=2, period=30, max=most, adapt=True)
    running_run.job.ramp = ramp
    job, numbers = make_job(chunks=batches, active=80, ready=80), []
    job.spec.parallelism = 40

    def read(c, layer, looks=iter(range(50))):  # noqa: B008 - one for all calls
        look = next(looks)
        if look == 5 and by_hand:
            job.spec.parallelism = by_hand
        if look == 16:  # the first that go
            job.status.conditions = _CONDS["complete"]
        numbers.append(job.spec.parallelism)
        return job

    def scale(ns, name, number):
        job.spec.parallelism = number

    usage = {"name": "ingest", "usage": {"cpu": "330m", "memory": "1Gi"}}  # of 1 cpu
    pods = [{"metadata": {"name": f"p{n}"}, "containers": [usage]} for n in range(80)]
    monkeypatch.setattr(ops, "_read_job", read)
    monkeypatch.setattr(ops.kube, "set_parallelism", scale)
    monkeypatch.setattr(ops.kube, "pod_metrics", lambda ns, name: pods)
    ops.run_layer(running_run, 2, crowd=Crowd(running_run.job.ramp, 30, 80))
    assert list(dict.fromkeys(numbers)) == had


def test_run_layer_stops_cleanly_when_job_vanishes(
    monkeypatch, running_run, make_job, no_cost_sample
):
    job = make_job(conditions=_CONDS["running"])
    reads = iter([job, None])  # present at attach, deleted before the first poll
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: next(reads))
    with pytest.raises(SystemExit, match="disappeared"):
        ops.run_layer(running_run, 2)


def test_run_layer_stops_when_its_job_is_suspended(
    monkeypatch, running_run, make_job, no_cost_sample
):
    job = make_job(conditions=[], suspend=True)  # pause drained it to 0 pods
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: job)
    monkeypatch.setattr(ops, "submit", lambda c, layer: None)
    with pytest.raises(ops.Paused):
        ops.run_layer(running_run, 2)


def test_run_layer_stops_when_run_undeployed(
    monkeypatch, running_run, make_job, no_cost_sample
):
    # undeploy clears the run row while its Job lingers in Terminating (foreground delete);
    # the driver must detect the cleared run and stop, not poll the corpse forever.
    job = make_job(conditions=_CONDS["running"])
    monkeypatch.setattr(ops, "_read_job", lambda c, layer: job)
    state.clear(running_run)  # operator ran `pipeline undeploy` mid-poll
    with pytest.raises(ops.Undeployed):
        ops.run_layer(running_run, 2)
