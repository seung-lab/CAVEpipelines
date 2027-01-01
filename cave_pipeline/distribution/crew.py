"""The processes of a pod that do its steps side by side, and how many it has room for."""

import contextlib
import logging
import multiprocessing
import os
import sys
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from functools import partial
from multiprocessing.connection import Connection, wait
from typing import TypeVar

from .exit_codes import TRANSIENT

logger = logging.getLogger(__name__)
LOOK = 5.0  # seconds, the least by which a pod tells how much of its processors it uses
FULL = 0.9  # the part in use of what it asked for from which a pod is full
GOES = 60.0  # seconds, the most it is waited for a process that was told to end
CGROUP = "/sys/fs/cgroup"  # the container's own, as the kernel shows it there

One, Gives = TypeVar("One"), TypeVar("Gives")


class Died(Exception):
    """One of the processes is gone with what it was asked for, by a failure or a kill."""


class Crew:
    """
    Processes that do one step after another each, as they are told. They are forked, so
    they share the memory of what is imported, by one that holds nothing a fork spoils,
    such as a storage client.

    One more joins at a time, while those that are there leave room for it of what the pod
    asked for, both processors and memory.
    """

    def __init__(
        self,
        begin: Callable[[], None],
        first: int,
        most: int,
        asked: tuple[float, int],
    ):
        """`begin`: what each of them does before its first step. `first`: how many there
        are at once; `most`: how many there can be. `asked`: the processors and the bytes
        of memory the pod asked for."""
        self._fork, self._begin = multiprocessing.get_context("fork"), begin
        self._most, (self._cpu, self._memory) = most, asked
        self._each = 0.0  # bytes, the most one of them held on the mean
        self._crew: dict[Connection, multiprocessing.Process] = {}
        self._busy: list[Connection] = []  # those of them that have a step in hand
        for _ in range(first):
            self._join()

    def __len__(self) -> int:
        return len(self._crew)

    def ask(self, step: Callable[[], Gives]) -> Gives:
        """What `step()` gives in one of them."""
        (gives,) = self._all([step])
        return gives

    def each(self, step: Callable[[One], Gives], given: Iterable[One]) -> Iterator[Gives]:
        """What `step(one)` gives for each one of `given`, as it comes. A caller that
        stops asking has the steps in hand ended by `leave`, and the rest never begun."""
        return self._all([partial(step, one) for one in given])

    def leave(self) -> None:
        """Has all of them end. One with nothing in hand goes by a last word, as a
        workload may have a handler of its own for any signal. One with a step in hand
        gets SIGTERM, by which it can give back what it holds. Who stays is killed."""
        for pipe, process in self._crew.items():
            if pipe in self._busy:
                process.terminate()
            else:
                with contextlib.suppress(OSError):  # it is gone already
                    pipe.send(None)
        until = time.monotonic() + GOES
        for process in self._crew.values():
            process.join(max(0.0, until - time.monotonic()))
            process.kill()  # one that ended gets no signal
            process.join()

    def _join(self) -> Connection:
        ours, theirs = self._fork.Pipe()
        process = self._fork.Process(target=_serve, args=(theirs, self._begin))
        process.start()
        theirs.close()
        self._crew[ours] = process
        return ours

    def _all(self, steps: list[Callable[[], Gives]]) -> Iterator[Gives]:
        left = deque(steps)
        idle, busy = [*self._crew], self._busy
        self._since, self._did = None, set()  # when that began to count, who did a step
        try:
            while left or busy:
                while left and idle:
                    busy.append(idle.pop())
                    busy[-1].send(left.popleft())
                for one in wait(busy, LOOK):
                    gives = one.recv()
                    busy.remove(one)
                    idle.append(one)
                    self._did.add(one)
                    yield gives
                if not all(self._crew[one].is_alive() for one in busy):
                    raise Died  # its pipe may stay open, in what it forked
                if len(left) > len(idle) and self._has_room():
                    idle.append(self._join())
        except (EOFError, ConnectionError) as gone:
            raise Died from gone

    def _has_room(self) -> bool:
        """Whether one more would leave the pod short of full, by what they used since
        the last one joined. Not before each of them did a step since, as one that is
        still at its first, or at a large one, may hold little yet."""
        crew, now = len(self._crew), time.monotonic()
        if crew >= self._most:
            return False
        try:
            used, held = _used()
        except (OSError, LookupError, ValueError):  # nothing tells, so none joins
            self._most = crew
            return False
        self._each = max(self._each, held / crew)
        if self._since is None:
            self._since, self._did = (now, used), set()
        began, before = self._since
        if now - began < LOOK or len(self._did) < crew:
            return False
        self._since, self._did = (now, used), set()
        busy = (used - before) / (now - began) / self._cpu
        return busy < FULL and self._each * (crew + 1) < FULL * self._memory


def _serve(pipe: Connection, begin: Callable[[], None]) -> None:
    """What a process of a crew does, until it is sent None for a step."""
    try:
        begin()
        for step in iter(pipe.recv, None):
            pipe.send(step())
    except Exception:
        logger.exception("a process of the pod failed")
    finally:  # at once: a thread of a storage client could keep it from ending
        sys.stdout.flush()
        os._exit(TRANSIENT)


def _used() -> tuple[float, int]:
    """The seconds of processor time the container has used, and the bytes of memory it
    holds, without the pages of files, which it could drop."""

    def counts(name: str) -> dict[str, int]:
        with open(os.path.join(CGROUP, name)) as lines:
            return {key: int(value) for key, value in map(str.split, lines)}

    memory = counts("memory.stat")
    with open(os.path.join(CGROUP, "memory.current")) as told:
        held = int(told.read()) - memory["active_file"] - memory["inactive_file"]
    return counts("cpu.stat")["usage_usec"] / 1e6, held
