"""Generic one-shot batch-worker harness — the container entrypoint skeleton.

A workload calls ``run(make_processor, context_factory=..., bounds_fn=...)``: this
reads the Indexed-Job env contract, maps JOB_COMPLETION_INDEX to a batch of
scattered chunk coords, and runs each through the workload's per-chunk processor,
returning an exit code for the Job's podFailurePolicy. No Redis, no yaml.

The graph/context is workload-supplied so the harness stays graph-agnostic:
``context_factory(env) -> ctx`` (built once per process that does chunks),
``bounds_fn(ctx, layer) -> (X, Y, Z)``, ``make_processor(ctx, layer, env) ->
process_one``; ``process_one(coord)`` returns ``"ok" | "done" | "transient" | "fatal"``,
or raises ``BadInputError``: the batch then ends at once, and the whole layer with it.

A chunk waits for storage a good part of its time, so a pod can have several in hand:
``PCG_CHUNKS_AT_ONCE`` processes then do a chunk each, and have the pod's
``PCG_N_PROCESSES`` between them. More of them join, up to ``PCG_CHUNKS_AT_MOST``, while
the pod has room left of what it asked for (``PCG_CPU`` in thousandths of a processor,
``PCG_MEMORY`` in bytes). A batch that failed before (``PCG_FAILED_BEFORE``) is done one
chunk after another, each with all the memory of the pod.
"""

import logging
import multiprocessing
import os
import signal
from collections import Counter
from collections.abc import Callable
from functools import partial
from typing import NamedTuple

from . import grid
from .crew import Crew, Died
from .exit_codes import BAD_INPUT, FATAL, SUCCESS, TRANSIENT, BadInputError

logger = logging.getLogger(__name__)
NOTE = logging.INFO + 5  # progress level above other libs' INFO so they stay quiet
logging.addLevelName(NOTE, "NOTE")
# what a container writes there stands in the status of its pod, 4096 bytes at most
LAST_WORD = "/dev/termination-log"


class _Worker(NamedTuple):
    """What a process does the batch's chunks with."""

    coords: list[tuple[int, int, int]]  # all of the batch's
    process_one: Callable
    finish: Callable | None


_own: _Worker | None = None  # this process's


def _open(opened: Callable[[], _Worker]) -> None:
    """Once in a process, not per chunk: it reads the graph's meta, which would hot-row."""
    global _own
    signal.signal(signal.SIGTERM, _end)
    _own = opened()


def _coords() -> list[tuple[int, int, int]]:
    return _own.coords


def _do(coord) -> str:
    try:
        return _own.process_one(coord)
    except BadInputError as error:
        logger.error(f"bad input: {error}")
        if os.path.exists(LAST_WORD):  # in a container
            with open(LAST_WORD, "w") as last:
                last.write(str(error)[:1000])
        return "bad input"


def _finish() -> bool:
    try:
        if _own.finish:
            _own.finish()
        return True
    except Exception:
        logger.exception("finalize failed")
        return False


def _end(*_) -> None:
    """On SIGTERM, which Kubernetes sends before it takes a pod away: each process that
    does chunks leaves what it does by an exception, and a `finally` there can let go of
    what others wait for."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # once: the way out is not cut short
    for process in multiprocessing.active_children():
        process.terminate()
    raise SystemExit(TRANSIENT)


def run(make_processor, *, context_factory, bounds_fn, finalize=None) -> int:
    """Run one batch index for the configured layer; returns a process exit code.

    ``context_factory(env)`` builds a process's context once; ``bounds_fn(ctx, layer)``
    gives the layer's (X,Y,Z) chunk grid. ``finalize(ctx, layer)`` runs only after a
    fully successful batch; its failure fails the pod (FATAL) without re-opening any
    chunk — safe to re-run."""
    logging.basicConfig(level=NOTE)
    signal.signal(signal.SIGTERM, _end)
    # A process that a workload forks dies of it at once. Left by an exception it would
    # hand that on as what came of its task, and do the next.
    dies = partial(signal.signal, signal.SIGTERM, signal.SIG_DFL)
    os.register_at_fork(after_in_child=dies)
    failed_before = int(os.environ.get("PCG_FAILED_BEFORE") or 0)
    at_once = 1 if failed_before else int(os.environ.get("PCG_CHUNKS_AT_ONCE", "1"))
    at_most = 1 if failed_before else int(os.environ.get("PCG_CHUNKS_AT_MOST") or at_once)
    env = {
        "graph_id": os.environ["PCG_GRAPH_ID"],
        "layer": int(os.environ["PCG_LAYER"]),
        "seed": int(os.environ["PCG_PERM_SEED"]),
        "batch_size": int(os.environ["PCG_BATCH_SIZE"]),
        "index": int(os.environ["JOB_COMPLETION_INDEX"]),
        "n_processes": max(1, int(os.environ.get("PCG_N_PROCESSES", "1")) // at_once),
    }
    layer, index = env["layer"], env["index"]
    batch = f"layer {layer} batch {index}"

    def opened() -> _Worker:
        ctx = context_factory(env)
        coords = grid.batch_coords(
            index, bounds_fn(ctx, layer), env["seed"], env["batch_size"]
        )
        finish = partial(finalize, ctx, layer) if finalize else None
        return _Worker(coords, make_processor(ctx, layer, env), finish)

    if at_most == 1:
        _open(opened)
        return _run_batch(batch)
    asked = (
        int(os.environ.get("PCG_CPU") or 0) / 1000,
        int(os.environ.get("PCG_MEMORY") or 0),
    )
    at_most = at_most if all(asked) else at_once  # nothing tells of any room
    crew = Crew(partial(_open, opened), at_once, at_most, asked)
    try:
        return _run_batch(batch, crew)
    except Died:  # mostly for memory
        logger.warning(f"{batch}: one of {len(crew)} processes died")
        return TRANSIENT
    finally:
        crew.leave()


def _run_batch(batch: str, crew: Crew | None = None) -> int:
    """The steps above by the processes of `crew`, or by this one, each of which has a
    worker."""
    ask, each = (crew.ask, crew.each) if crew else (lambda step: step(), map)
    coords = ask(_coords)
    logger.log(NOTE, f"{batch}: {len(coords)} chunks")
    outcomes = Counter()
    for outcome in each(_do, coords):
        if outcome == "bad input":
            logger.log(NOTE, f"{batch} ends: bad input")
            return BAD_INPUT
        outcomes[outcome] += 1
    fatal, transient = outcomes["fatal"], outcomes["transient"]
    at_once = f", {len(crew)} at once" if crew else ""
    logger.log(
        NOTE,
        f"{batch} done: {len(coords) - fatal - transient} ok, "
        f"{transient} transient, {fatal} fatal{at_once}",
    )
    # Retry the batch while any chunk is transiently unfinished (done ones skip);
    # only FailIndex once nothing but fatal chunks remain.
    if transient:
        return TRANSIENT
    if fatal:
        return FATAL
    return SUCCESS if ask(_finish) else FATAL
