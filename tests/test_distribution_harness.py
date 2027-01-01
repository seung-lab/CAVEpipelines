"""The injected worker harness: env contract + the outcome -> exit-code matrix."""

import contextlib
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from cave_pipeline.distribution import (
    BAD_INPUT,
    FATAL,
    SUCCESS,
    TRANSIENT,
    BadInputError,
    harness,
    run_and_exit,
)
from cave_pipeline.distribution.harness import run

GRID = [(0, 0, 0), (0, 1, 0), (1, 0, 0), (1, 1, 0)]


@pytest.fixture
def env(monkeypatch):
    for k, v in {
        "PCG_GRAPH_ID": "g",
        "PCG_LAYER": "2",
        "PCG_PERM_SEED": "7",
        "PCG_BATCH_SIZE": "4",
        "JOB_COMPLETION_INDEX": "0",
    }.items():
        monkeypatch.setenv(k, v)


@pytest.fixture(params=[None, 3], ids=["in turn", "side by side"])
def at_once(request, env, monkeypatch):
    if request.param:
        monkeypatch.setenv("PCG_CHUNKS_AT_ONCE", str(request.param))
    return request.param or 1


def _run(outcomes, tmp_path, finalize=None, before=lambda coord: None):
    """Run the harness over a 2x2x1 grid (4 chunks); `outcomes` is the per-chunk result.
    Returns its code and a line for each thing a process did: opened a context, or a chunk
    or the last step, each with that process and its share of the processes."""
    log = tmp_path / "log"
    result = dict(zip(GRID, outcomes))

    def told(what, env=None):
        with log.open("a") as f:
            f.write(json.dumps([os.getpid(), str(what), env]) + "\n")

    def open_context(env):
        told("open", env)
        return "ctx"

    def make_processor(ctx, layer, env):
        assert ctx == "ctx" and layer == 2  # the injected context reaches the workload

        def process_one(coord):
            before(coord)
            told(coord, env)
            return result[coord]

        return process_one

    def finish(ctx, layer):
        told("finish")
        finalize(ctx, layer)

    code = run(
        make_processor,
        context_factory=open_context,
        bounds_fn=lambda ctx, layer: (2, 2, 1),
        finalize=finalize and finish,
    )
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    return code, [(pid, what, had and had["n_processes"]) for pid, what, had in lines]


def _chunks(lines):
    """The chunks that were done, each as often as it was."""
    return sorted(what for _, what, _ in lines if what not in ("open", "finish"))


def test_all_ok_returns_success_and_finalizes(at_once, tmp_path):
    code, did = _run(["ok"] * 4, tmp_path, finalize=lambda ctx, layer: None)
    assert code == SUCCESS and _chunks(did) == sorted(map(str, GRID))
    assert [what for _, what, _ in did if what != "open"][4:] == ["finish"]


def test_transient_returns_transient_and_skips_finalize(at_once, tmp_path):
    code, did = _run(["ok", "transient", "ok", "ok"], tmp_path, finalize=lambda c, lyr: 0)
    # batch is retried; finalize must not run
    assert code == TRANSIENT and "finish" not in [one[1] for one in did]


def test_fatal_without_transient_returns_fatal(at_once, tmp_path):
    assert _run(["ok", "fatal", "ok", "ok"], tmp_path)[0] == FATAL


def test_transient_outranks_fatal(at_once, tmp_path):
    # any transient retries the whole batch (done chunks skip); fatal waits for next round
    assert _run(["fatal", "transient", "ok", "ok"], tmp_path)[0] == TRANSIENT


def test_finalize_failure_is_fatal(at_once, tmp_path):
    def boom(ctx, layer):
        raise RuntimeError("verify failed")

    # a fully-ok batch whose finalize fails must not re-open chunks
    assert _run(["ok"] * 4, tmp_path, finalize=boom)[0] == FATAL


def _bad(first, folder):
    """Done before each chunk: the first to come finds bad input, the others take 20 s each
    and note that they let go of theirs."""

    def found(coord):
        try:
            with contextlib.suppress(FileExistsError):
                first.mkdir()
                time.sleep(0.5)  # until others are at work
                raise BadInputError("edge 1 to 2 is not in the file of chunk (0, 1)")
            time.sleep(20)
        finally:
            (folder / f"back {coord}").touch()

    return found


def test_bad_input_ends_the_batch_at_once_and_is_told(at_once, tmp_path, monkeypatch):
    """Whatever else is in hand lets go of its chunk, and nothing else begins."""
    last = tmp_path / "last-word"
    last.touch()
    monkeypatch.setattr(harness, "LAST_WORD", str(last))
    began, log = time.monotonic(), tmp_path / "log"
    log.touch()
    before = _bad(tmp_path / "first", tmp_path)
    code, did = _run(["ok"] * 4, tmp_path, finalize=lambda c, lyr: 0, before=before)
    assert code == BAD_INPUT == 43 and not _chunks(did)
    assert "finish" not in [what for _, what, _ in did]
    assert last.read_text() == "edge 1 to 2 is not in the file of chunk (0, 1)"
    assert len(list(tmp_path.glob("back *"))) == at_once
    assert time.monotonic() - began < 10


def test_bad_input_outranks_what_the_batch_did_before(env, tmp_path, monkeypatch):
    """A chunk that may pass the next time is not worth another try of the batch."""
    monkeypatch.setattr(harness, "LAST_WORD", str(tmp_path / "none"))

    def last_is_bad(coord):
        if len(list(tmp_path.glob("seen *"))) == 3:
            raise BadInputError("wrong")
        (tmp_path / f"seen {coord}").touch()

    outcomes = ["transient", "fatal", "ok", "transient"]
    assert _run(outcomes, tmp_path, before=last_is_bad)[0] == BAD_INPUT
    assert not (tmp_path / "none").exists()  # only a container has one


def test_chunks_in_turn_are_done_by_this_process(env, tmp_path, monkeypatch):
    monkeypatch.setenv("PCG_N_PROCESSES", "6")
    _, did = _run(["ok"] * 4, tmp_path)
    assert {(pid, share) for pid, _, share in did} == {(os.getpid(), 6)}
    assert [one[1] for one in did].count("open") == 1


def test_chunks_side_by_side_are_each_done_once_and_share_the_processes(
    env, tmp_path, monkeypatch
):
    """Each process opens one context, this one none, and none is left when it is over."""
    monkeypatch.setenv("PCG_CHUNKS_AT_ONCE", "3")
    monkeypatch.setenv("PCG_N_PROCESSES", "7")
    begun = tmp_path / "begun"
    begun.mkdir()

    def together(coord):
        # A chunk ends only once another has begun beside it.
        (begun / str(coord)).touch()
        until = time.monotonic() + 20
        while len(list(begun.iterdir())) < 2 and time.monotonic() < until:
            time.sleep(0.01)
        assert len(list(begun.iterdir())) >= 2

    code, did = _run(["ok"] * 4, tmp_path, before=together)
    opened = [pid for pid, what, _ in did if what == "open"]
    assert code == SUCCESS and _chunks(did) == sorted(map(str, GRID))
    assert len(opened) == len(set(opened)) == 3 and os.getpid() not in opened
    assert {share for _, _, share in did} == {2}
    for pid in opened:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_a_process_that_is_killed_has_the_batch_tried_again(env, tmp_path, monkeypatch):
    monkeypatch.setenv("PCG_CHUNKS_AT_ONCE", "3")

    def killed(coord):
        if coord == GRID[2]:
            os.kill(os.getpid(), signal.SIGKILL)

    code, did = _run(["ok"] * 4, tmp_path, finalize=lambda c, lyr: 0, before=killed)
    assert code == TRANSIENT and "finish" not in [one[1] for one in did]


@pytest.fixture
def made(env, monkeypatch):
    """Of each crew of a pod that has up to six chunks in hand and six processes: how many
    chunks at first, how many at the most, and what the pod asked for."""
    monkeypatch.setenv("PCG_CHUNKS_AT_ONCE", "3")
    monkeypatch.setenv("PCG_CHUNKS_AT_MOST", "6")
    monkeypatch.setenv("PCG_N_PROCESSES", "6")
    monkeypatch.setenv("PCG_CPU", "1500")
    monkeypatch.setenv("PCG_MEMORY", "4096")
    made, crew = [], harness.Crew
    monkeypatch.setattr(
        harness, "Crew", lambda begin, *how: made.append(how) or crew(begin, *how)
    )
    return made


@pytest.mark.parametrize("untold", ["PCG_CPU", "PCG_MEMORY"])
def test_a_pod_that_is_not_told_what_it_asked_for_takes_on_no_more(
    made, tmp_path, monkeypatch, untold
):
    monkeypatch.delenv(untold)
    assert _run(["ok"] * 4, tmp_path)[0] == SUCCESS
    assert [how[:2] for how in made] == [(3, 3)]


@pytest.mark.parametrize("failed, share", [("", 2), ("0", 2), ("1", 6), ("2", 6)])
def test_a_batch_that_failed_before_is_done_one_chunk_after_another(
    made, tmp_path, monkeypatch, failed, share
):
    """By this very process: what was too much for the memory side by side has all of it,
    however often a batch may be tried."""
    monkeypatch.setenv("PCG_FAILED_BEFORE", failed)
    code, did = _run(["ok"] * 4, tmp_path)
    assert code == SUCCESS and {one[2] for one in did} == {share}
    alone = share == 6
    assert made == ([] if alone else [(3, 6, (1.5, 4096))])
    assert (os.getpid() in {pid for pid, _, _ in did}) == alone


def _pod(at_once, helpers, folder):
    """A pod whose chunks take a minute each, those of `helpers` processes that the
    workload forks for a chunk too. Of each chunk it has in hand there is a file, which
    holds the process that has it, and another once that one gave it back."""

    def process_one(coord):
        try:
            (folder / f"held {coord}").write_text(str(os.getpid()))
            if helpers:
                fork = multiprocessing.get_context("fork")
                with ProcessPoolExecutor(helpers, fork) as pool:
                    list(pool.map(time.sleep, [60] * 2 * helpers))
            time.sleep(60)
        finally:
            time.sleep(0.2)  # as long as storage takes to answer
            (folder / f"back {coord}").touch()

    os.environ["PCG_CHUNKS_AT_ONCE"] = str(at_once)
    run_and_exit(
        lambda: run(
            lambda ctx, layer, env: process_one,
            context_factory=lambda env: "ctx",
            bounds_fn=lambda ctx, layer: (2, 2, 1),
        )
    )


@pytest.mark.parametrize(
    "at_once, helpers, killed", [(1, 0, 0), (1, 2, 0), (3, 0, 0), (3, 0, 1)]
)
def test_a_pod_that_ends_gives_back_what_it_has_in_hand(
    env, tmp_path, at_once, helpers, killed
):
    """As it is told to, if more than once, or as one of its processes is killed, whose
    own chunk is not. It begins no other."""
    pod = subprocess.Popen(
        [sys.executable, __file__, str(at_once), str(helpers), str(tmp_path)]
    )
    until, held = time.monotonic() + 20, []
    while len(held) < at_once and time.monotonic() < until:
        time.sleep(0.01)
        held = [path.read_text() for path in tmp_path.glob("held *")]
        held = [int(process) for process in held if process]
    if killed:
        os.kill(held[0], signal.SIGKILL)
    else:
        time.sleep(0.2 * helpers)  # until they are at work
        pod.terminate()
        time.sleep(0.05)
        for process in held:
            with contextlib.suppress(ProcessLookupError):  # it may be gone already
                os.kill(process, signal.SIGTERM)
    try:
        assert pod.wait(20) == TRANSIENT
    finally:
        pod.kill()
    assert len(list(tmp_path.glob("held *"))) == at_once
    assert len(list(tmp_path.glob("back *"))) == at_once - killed


if __name__ == "__main__":
    _pod(int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]))
