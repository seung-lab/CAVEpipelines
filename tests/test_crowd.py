"""How many workers a layer gets, by what those that run use of their processors."""

from statistics import fmean

import pytest

from cave_pipeline.config import Ramp
from cave_pipeline.crowd import FULL, Crowd

RAMP = Ramp(start=16, factor=2, period=30, max=2000)


def _layer(crowd, feeds, looks=90, most=2000, full=FULL, told=1.0, left=1, room=2000):
    """The numbers a layer has, look by look. Its table `feeds` so many workers; one that
    does not wait uses `full` of its processors; the metrics tell of the part `told` of
    them all, and there is `room` for so many. These four may go by the look."""
    numbers = [crowd.begin(most)]
    for look in range(looks):
        given = (feeds, full, told, room)
        fed, can, part, places = (by(look) if callable(by) else by for by in given)
        run = min(numbers[-1], places)
        shares = dict.fromkeys(range(int(part * run)), can * min(1.0, fed / run))
        numbers.append(crowd.look(run, shares, left))
    return numbers


def _runs(numbers):
    """Each number once for as long as it stood."""
    return [n for at, n in enumerate(numbers) if not at or n != numbers[at - 1]]


CLIMB = [16, 32, 64, 128, 256, 512, 1024, 2000]
FED_500 = [1500, 1125, 844, 643]  # a table that feeds 500 keeps this many, from 2,000
AGAIN = [161, 322, 643]  # the next layer begins so
TRIED = [1286, 965, 724]  # more do no more there, and go again


@pytest.fixture
def crowd():
    """One that has a first layer behind it, whose table fed 500 workers."""
    crowd = Crowd(RAMP, 30, 2000)
    assert _runs(_layer(crowd, feeds=500)) == [*CLIMB, *FED_500]
    return crowd


@pytest.mark.parametrize("period, looks", [(30, 1), (60, 2)])
def test_the_first_layer_climbs_as_the_ramp_says(period, looks):
    ramp = Ramp(start=16, factor=2, period=period, max=2000)
    numbers = _layer(Crowd(ramp, 30, ramp.max), feeds=10**6, looks=7 * looks)
    assert _runs(numbers) == CLIMB and numbers.count(64) == looks


def test_a_later_layer_begins_with_a_part_of_what_the_last_came_to(crowd):
    """And has more for some minutes, to see whether they do more together."""
    assert _runs(_layer(crowd, feeds=500)) == [*AGAIN, *TRIED]


@pytest.mark.parametrize(
    "ramp, top, climb",
    [(RAMP, 300, [16, 32, 64, 128, 256, 300]), (Ramp(4, 3, 30, 2000), 30, [4, 12, 30])],
)
def test_the_first_layer_climbs_to_what_it_is_told_and_goes_on_where_more_do_more(
    ramp, top, climb
):
    """As the nodes say how many their table can feed, by a guess."""
    fed = _layer(Crowd(ramp, 30, top), feeds=10**6)
    on = [top * ramp.factor, top * ramp.factor**2]
    assert _runs(fed)[: len(climb) + 2] == [*climb, *on]
    assert max(_layer(Crowd(ramp, 30, top), feeds=top // 2, looks=60)) == top


@pytest.mark.parametrize("full", [FULL, 0.7, 0.6])
def test_a_layer_that_waits_for_its_workers_gets_more(crowd, full):
    """Whatever they can use of their processors, and within some minutes."""
    numbers = _layer(crowd, feeds=1900, full=full)
    assert _runs(numbers) == [*AGAIN, 1286, 2000] and numbers.index(1286) < 12


@pytest.mark.parametrize("full", [FULL, 0.6])
def test_a_layer_gets_more_once_its_table_feeds_more(crowd, full):
    """As when it was given more nodes."""
    grown = _layer(crowd, feeds=lambda look: 500 if look < 60 else 1900, full=full)
    assert grown[60] < 800 and grown[84] > 1900


def test_a_table_that_feeds_more_just_as_some_went_has_them_back():
    fed = lambda look: 500 if look < 22 else 1900
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=fed, looks=60)
    assert _runs(numbers) == [*CLIMB, 1500, 2000] and numbers.index(1500) < 22


def test_a_layer_whose_table_gives_less_later_lets_more_go(crowd):
    """Once those that went last were back for some minutes and did no more."""
    slowed = _layer(crowd, feeds=lambda look: 500 if look < 60 else 300, looks=130)
    assert _runs(slowed) == [*AGAIN, *TRIED, 965, 724, 543, 408]


def test_workers_are_not_held_against_what_a_table_gave_once():
    """Where it gives less to as many, that is what it gives now."""
    fed = lambda look: 1900 if look < 30 else 1000
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=fed, looks=60)
    assert _runs(numbers) == [*CLIMB, 1500]


def test_a_layer_is_not_held_against_the_one_before(crowd):
    """Whose last workers were still to come as it ended."""
    _layer(crowd, feeds=1900, looks=12)
    numbers = _layer(crowd, feeds=10**6, full=0.57, looks=20)
    assert _runs(numbers) == [322, 644, 1286, 2000]


def test_more_are_tried_again_ever_more_rarely():
    """Where nothing else tells that a table feeds more. After half an hour with no
    change, then an hour, then two."""
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=500, looks=1000)
    changes = [at for at in range(8, 1000) if numbers[at + 1] != numbers[at]]
    more = [at for at in changes if numbers[at + 1] > numbers[at]]
    assert [at - max(was for was in changes if was < at) for at in more] == [61, 121, 241]


def test_workers_that_use_hardly_anything_wait_for_the_table():
    """Also where it gives less and less while they are judged. As many stay as a layer
    begins with."""
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=lambda look: 40 / 1.02**look, looks=400)
    assert _runs(numbers)[:11] == [*CLIMB, 1500, 1125, 844]
    assert numbers[7:] == sorted(numbers[7:], reverse=True) and numbers[-1] == 16


def test_as_few_as_a_layer_begins_with_stay_where_they_wait():
    numbers = _layer(Crowd(RAMP, 30, 64), feeds=8)
    assert _runs(numbers) == [16, 32, 64, 48, 36, 27, 21, 16]


def test_none_goes_while_the_table_gives_more_and_more():
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=lambda look: 20 * 1.05**look, looks=80)
    assert _runs(numbers) == CLIMB


@pytest.mark.parametrize("looks, times", [(60, 1), (200, 2), (400, 3), (900, 4)])
def test_workers_that_did_not_wait_for_the_table_all_come_back(looks, times):
    """They use a third of their processors, however few they are. They are tried again,
    ever more rarely."""
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=10**6, looks=looks, full=0.3)
    assert _runs(numbers) == [*CLIMB, *[1500, 2000] * times]


def test_no_more_come_back_than_the_table_feeds():
    """Once those that are left do less together."""
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=700, full=0.4, looks=130)
    assert _runs(numbers) == [*CLIMB, 1500, 1125, 844, 633, 475, 844]


@pytest.mark.parametrize("seems, looks", [(1.25, 20), (1.5, 14), (2.0, 10)])
def test_few_go_for_good_however_often_they_are_judged_wrongly(seems, looks):
    """Workers that do all they can, and seem to do more for so many looks after each
    change, as new ones do that are starting: each time some go it looks right."""
    crowd, since = Crowd(RAMP, 30, 2000), 0
    numbers = [crowd.begin(2000)]
    for _ in range(600):
        use = 0.45 * (seems if since < looks else 1.0)
        numbers.append(crowd.look(numbers[-1], dict.fromkeys(range(numbers[-1]), use), 1))
        since = since + 1 if numbers[-1] == numbers[-2] else 0
    assert min(numbers[7:]) > 1100 and fmean(numbers[7:]) > 1800


def test_a_layer_of_few_workers_gets_more_however_little_they_can_use():
    """There are no fewer of them to compare with."""
    numbers = _layer(Crowd(RAMP, 30, RAMP.start), feeds=10**6, full=0.3, looks=70)
    assert _runs(numbers) == CLIMB


@pytest.mark.parametrize("full", [0.5, 0.3])
def test_workers_that_can_use_little_and_did_not_wait_get_more(crowd, full):
    numbers = _layer(crowd, feeds=1900, full=full)
    assert _runs(numbers) == [*AGAIN, 483, 643, 1286, 2000]


def test_workers_that_begin_to_wait_for_the_table_later_go_then():
    """However little they could use before."""
    numbers = _layer(
        Crowd(RAMP, 30, 2000),
        feeds=lambda look: 10**6 if look < 60 else 500,
        full=lambda look: 0.3 if look < 60 else FULL,
        looks=150,
    )
    assert _runs(numbers) == [*CLIMB, 1500, 2000, *FED_500]


def test_fewer_workers_than_asked_for_are_judged_by_those_that_run():
    """A quota holds the others back, or there are no machines for them."""
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=100, room=600)
    assert _runs(numbers) == [*CLIMB, 450, 338, 254, 191, 144]


def test_more_of_which_only_some_came_are_judged_by_those(crowd):
    tried = _layer(crowd, feeds=500, room=900, looks=60)
    assert _runs(tried) == [*AGAIN, 1286, 675]


@pytest.mark.parametrize("come", [16, 30, 90])
def test_workers_that_come_late_are_judged_from_then_on(crowd, come):
    """Until they do, the number asked for has tried nothing, however long that takes."""
    room = lambda look: AGAIN[-1] if look < come else 2000
    numbers = _layer(crowd, 1900, looks=110, room=room)
    assert _runs(numbers) == [*AGAIN, 1286, 2000]
    assert numbers.index(1286) < 16 and come < numbers.index(2000) < come + 12


def test_no_others_are_asked_for_before_those_asked_for_come(crowd):
    """However much more the ones that run do."""
    fed = lambda look: 500 * 1.01**look
    numbers = _layer(crowd, feeds=fed, looks=30, room=AGAIN[-1])
    assert _runs(numbers) == [*AGAIN, 1286]


def test_what_late_workers_use_as_they_start_is_not_held_against_them(crowd):
    numbers = _layer(
        crowd,
        feeds=1900,
        full=lambda look: 0.2 if 30 <= look < 36 else FULL,
        room=lambda look: AGAIN[-1] if look < 30 else 2000,
    )
    assert _runs(numbers) == [*AGAIN, 1286, 2000]


def test_a_table_that_feeds_less_while_more_are_to_come_lets_some_go(crowd):
    fed = lambda look: 1900 if look < 20 else 300
    numbers = _layer(crowd, feeds=fed, looks=40, room=AGAIN[-1])
    assert _runs(numbers)[:5] == [*AGAIN, 1286, 483]


def test_a_moment_at_which_hardly_any_runs_changes_nothing(crowd):
    """As batches that began together end together. Nor in the layer after it."""
    numbers = [crowd.begin(2000)]
    for look in range(92):  # the last of them such a moment
        shares = dict.fromkeys(range(numbers[-1]), FULL * min(1.0, 500 / numbers[-1]))
        ready = numbers[-1] if look % 7 else 3
        numbers.append(crowd.look(ready, shares, 1))
    assert _runs(numbers) == [*AGAIN, *TRIED]
    assert _runs(_layer(crowd, feeds=500))[:3] == [181, 362, 724]


def test_none_goes_before_the_first_of_them_runs(crowd):
    crowd.begin(2000)
    assert _runs([crowd.look(0, {}, 1) for _ in range(40)]) == AGAIN[1:]


@pytest.mark.parametrize("told", [0.0, 0.3])
def test_workers_the_metrics_do_not_tell_of_count_as_busy(crowd, told):
    """There are none, or the workers are gone too soon to be told of."""
    numbers = _layer(crowd, feeds=500, told=told)
    assert _runs(numbers) == [*AGAIN, 1286, 2000]


@pytest.mark.parametrize("few, of", [(1, 2), (1, 10), (3, 10)])
def test_metrics_that_tell_of_few_for_some_looks_change_nothing(crowd, few, of):
    """As they do not answer, or as many workers began at one time."""
    numbers = _layer(crowd, feeds=500, told=lambda look: float(look % of >= few))
    assert _runs(numbers) == [*AGAIN, *TRIED]


def test_one_look_at_which_all_seem_busy_changes_nothing(crowd):
    numbers = _layer(crowd, feeds=lambda look: 500 if look % 9 else 10**6)
    assert _runs(numbers) == [*AGAIN, *TRIED]


def test_no_such_look_counts_as_one_of_busy_workers():
    """Those left would seem to use more than before, so to have waited for the table."""
    told = lambda look: 0.3 if look in (26, 27) else 1.0
    numbers = _layer(Crowd(RAMP, 30, 2000), feeds=10**6, full=0.35, told=told, looks=60)
    assert _runs(numbers) == [*CLIMB, 1500, 2000]


def test_a_worker_told_of_for_the_first_time_does_not_count():
    """It may still be starting, with all its processors at work."""
    ramp, numbers = Ramp(start=8, factor=2, period=30, max=16), []
    crowd = Crowd(ramp, 30, ramp.max)
    crowd.begin(16)
    for look in range(16):
        shares = {f"{look} {n}": 1.0 for n in range(10)} | dict.fromkeys(range(6), 0.1)
        numbers.append(crowd.look(16, shares, 1))
    assert _runs(numbers) == [16, 12]


def test_a_layer_whose_last_batches_run_is_left_alone():
    assert _runs(_layer(Crowd(RAMP, 30, 2000), feeds=500, left=0)) == CLIMB


def test_a_layer_has_no_more_workers_than_it_can():
    crowd = Crowd(RAMP, 30, 2000)
    assert _runs(_layer(crowd, feeds=10**6, most=100)) == [16, 32, 64, 100]
    assert _runs(_layer(crowd, feeds=10**6, most=900)) == [500, 900]


def test_a_job_that_runs_keeps_the_number_it_has_and_climbs_from_there():
    crowd = Crowd(RAMP, 30, 2000)
    numbers = [crowd.begin(2000, running=700)]
    numbers += [crowd.look(numbers[-1], {}, 1) for _ in range(5)]
    assert _runs(numbers) == [700, 1400, 2000]
