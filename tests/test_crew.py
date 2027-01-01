"""The processes of a pod that do its steps side by side, and how many of them join."""

import os
import signal
import time
from functools import partial

import pytest

from cave_pipeline.distribution import crew
from cave_pipeline.distribution.crew import Crew, Died

CPU, MEMORY = 2.0, 1000


@pytest.fixture
def made(monkeypatch):
    """Makes crews that look twenty times a second, and sees them off."""
    monkeypatch.setattr(crew, "LOOK", 0.05)
    some = []

    def make(first=2, most=6, begin=lambda: None):
        some.append(Crew(begin, first, most, (CPU, MEMORY)))
        return some[-1]

    yield make
    for one in some:
        one.leave()


@pytest.fixture
def uses(monkeypatch):
    """Has the kernel say that a pod uses such a share of its processors, but for `idle`
    seconds before, and of memory what `held` gives for the number of its processes."""

    def say(of, share=0.5, held=lambda crew: 0, idle=0.0):
        busy = lambda: share * CPU * (time.monotonic() - idle)
        monkeypatch.setattr(crew, "_used", lambda: (busy(), held(len(of))))

    return say


def _slept(one) -> tuple[int, int]:
    time.sleep(0.02)
    return one, os.getpid()


def _done(crew, steps=150):
    """The processes that did `steps` steps, each of which was done once."""
    came = list(crew.each(_slept, range(steps)))
    assert sorted(one for one, _ in came) == list(range(steps))
    return {process for _, process in came}


def test_each_step_is_done_once_by_processes_that_began_once(made, tmp_path):
    some = made(first=3, most=3, begin=lambda: (tmp_path / str(os.getpid())).touch())
    assert some.ask(os.getpid) != os.getpid()
    processes = _done(some)
    assert len(processes) == len(some) == 3 and os.getpid() not in processes
    assert {int(path.name) for path in tmp_path.iterdir()} == processes


@pytest.mark.parametrize("share, came_to", [(0.5, 6), (0.85, 6), (0.95, 2), (1.4, 2)])
def test_more_join_up_to_the_most_while_processors_are_left(made, uses, share, came_to):
    some = made()
    uses(some, share)
    assert len(_done(some)) == len(some) == came_to


@pytest.mark.parametrize("each, came_to", [(50, 6), (200, 4), (290, 3), (310, 2)])
def test_none_joins_that_would_not_fit_into_the_memory(made, uses, each, came_to):
    """One more would hold as much as each of those there, and a tenth stays free."""
    some = made()
    uses(some, held=lambda crew: each * crew)
    assert len(_done(some)) == came_to


def test_the_most_they_ever_held_counts(made, uses):
    """What is between two large steps now can come to it again."""
    some, held = made(), iter([700])
    uses(some, held=lambda crew: next(held, 100))
    assert len(_done(some)) == 2


@pytest.fixture
def joins(monkeypatch):
    """When each that joins such a crew from now on does, `also` done just before."""

    def of(some, also=lambda: None):
        times, join = [], some._join

        def joined():
            times.append(time.monotonic())
            also()
            return join()

        monkeypatch.setattr(some, "_join", joined)
        return times

    return of


def test_what_each_held_when_there_were_fewer_counts(made, uses):
    """The one that joined last may not have held as much yet."""
    some = made()
    uses(some, held=lambda crew: 400)
    assert len(_done(some)) == 4


@pytest.mark.parametrize("steps", [[0.5] * 9, [0.5] + [0.02] * 120])
def test_none_joins_before_each_has_done_a_step(made, uses, joins, steps):
    """Nobody knows before then what one takes, however many steps the others did."""
    some = made(first=3)
    uses(some)
    times, began = joins(some), time.monotonic()
    list(some.each(time.sleep, steps))
    assert 0.5 < times[0] - began < 0.9


def _large_once(there, old, one):
    """Takes long in an `old` process from when `there` is a file."""
    time.sleep(0.5 if there.exists() and os.getpid() in old else 0.02)


def test_none_joins_before_each_has_done_a_step_since_the_last_did(
    made, uses, joins, tmp_path
):
    """What they did before tells nothing of the larger ones they are at now."""
    some, there = made(), tmp_path / "joined"
    uses(some)
    times = joins(some, there.touch)
    old = {process.pid for process in some._crew.values()}
    list(some.each(partial(_large_once, there, old), range(60)))
    assert times[1] - times[0] > 0.4


def test_none_joins_by_what_a_moment_tells(made, uses, joins, monkeypatch):
    """However many steps they did in it."""
    monkeypatch.setattr(crew, "LOOK", 0.3)
    some = made()
    uses(some)
    times = joins(some)
    _done(some)
    assert len(times) > 1 and times[1] - times[0] > 0.3


def test_more_steps_are_looked_at_by_themselves(made, uses):
    """Not by what the pod did, or did not, before them."""
    some = made()
    uses(some, share=0.95)
    assert len(_done(some)) == 2
    time.sleep(0.5)
    uses(some, share=0.95, idle=0.5)
    assert len(_done(some)) == 2
    uses(some)
    assert len(_done(some, 100)) > 2


def test_none_joins_for_steps_that_are_all_in_hand(made, uses):
    some = made(first=3)
    uses(some)
    list(some.each(time.sleep, [0.3] * 3))
    assert len(some) == 3


@pytest.mark.parametrize(
    "name, text, grows",
    [
        ("cpu.stat", "usage_usec 1\nuser_usec 1\n", True),
        ("cpu.stat", None, False),
        ("cpu.stat", "user_usec 1\n", False),
        ("memory.stat", "1 2 3\n", False),
        ("memory.current", "", False),
    ],
)
def test_their_number_stays_where_nothing_tells_what_they_use(
    made, monkeypatch, tmp_path, name, text, grows
):
    """A file is not there, or is such as nobody knows."""
    monkeypatch.setattr(crew, "CGROUP", str(tmp_path))
    files = {
        "cpu.stat": "usage_usec 1\n",
        "memory.stat": "active_file 0\ninactive_file 0\n",
        "memory.current": "1\n",
    }
    for file, told in (files | {name: text}).items():
        if told is not None:
            (tmp_path / file).write_text(told)
    assert (len(_done(made(), 60)) > 2) == grows


def test_what_a_container_uses_is_read_from_its_own_files(monkeypatch, tmp_path):
    """The pages of files are not held: the kernel takes them back when it needs room."""
    monkeypatch.setattr(crew, "CGROUP", str(tmp_path))
    (tmp_path / "cpu.stat").write_text("usage_usec 2500000\nuser_usec 2000000\n")
    (tmp_path / "memory.current").write_text("1000\n")
    stat = "anon 500\nfile 400\nactive_file 100\ninactive_file 250\n"
    (tmp_path / "memory.stat").write_text(stat)
    assert crew._used() == (2.5, 650)


def _noted(folder, one):
    (folder / str(one)).touch()
    time.sleep(20 if one else 0.2)


def test_what_one_step_gives_comes_before_the_others_are_done(made, tmp_path):
    """A caller that has enough asks no further: what is in hand ends, no other begins."""
    some, began = made(), time.monotonic()
    next(some.each(partial(_noted, tmp_path), range(6)))
    some.leave()
    assert time.monotonic() - began < 10 and len(list(tmp_path.iterdir())) <= 3


def _deaf():
    """As a workload would that has a handler of its own for the signal."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def _gone(process) -> bool:
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return True
    return False


def test_those_with_nothing_in_hand_go_without_a_signal(made, monkeypatch):
    monkeypatch.setattr(crew, "GOES", 3)
    some = made(begin=_deaf)
    processes, began = _done(some, 20), time.monotonic()
    some.leave()
    assert all(map(_gone, processes)) and time.monotonic() - began < 2


def _killed_or_slow(one):
    time.sleep(60 if one else 0.2)
    os.kill(os.getpid(), signal.SIGKILL)


def test_who_does_not_go_by_a_signal_is_killed(made, monkeypatch):
    monkeypatch.setattr(crew, "GOES", 0.3)
    some = made(begin=_deaf)
    processes, began = _done(some, 20), time.monotonic()
    with pytest.raises(Died):
        list(some.each(_killed_or_slow, range(2)))
    some.leave()
    assert all(map(_gone, processes)) and time.monotonic() - began < 2


def _killed(one):
    if one == 3:
        os.kill(os.getpid(), signal.SIGKILL)


def _killed_with_a_helper(one):
    """What it forked lives on, and holds all it had open."""
    if one == 3 and not os.fork():
        time.sleep(3)
        os._exit(0)
    _killed(one)


def _failed(one):
    return 1 // (3 - one)


@pytest.mark.parametrize("step", [_killed, _killed_with_a_helper, _failed])
def test_a_process_that_is_gone_ends_it_at_once(made, step, caplog):
    began = time.monotonic()
    with pytest.raises(Died):
        list(made().each(step, range(20)))
    assert time.monotonic() - began < 2


def test_processes_that_cannot_begin_are_gone(made):
    with pytest.raises(Died):
        made(begin=lambda: 1 // 0).ask(os.getpid)
