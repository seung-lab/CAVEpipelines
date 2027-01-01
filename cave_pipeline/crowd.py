"""How many workers a layer has, by how much of their processors those that run use.

An ingest's workers mostly wait for the table. More of them than it feeds are paid for and
win no time, fewer lose some. What it feeds is not known beforehand and changes while a
layer runs: it spreads the layer's rows, all of them new, over its nodes, and may be given
more nodes. So whoever stays with a run looks at the number again and again.
"""

import math
from collections.abc import Mapping
from statistics import fmean

FULL = 0.9  # what a worker is taken to use of its processors that waits for nothing
AIM, IDLE = 0.7 / FULL, 0.55 / FULL  # of that
LOW = 0.1  # who uses less than this of its processors waits, however it was judged
FEWER = 0.75  # the part of the workers that stays each time some go, at the least
TOLD = 1 / 3  # of those that run, the least the metrics must tell of
SETTLE = 5  # looks until the metrics tell of a number's own workers, and of no others
LOOKS = 6  # looks by which it is said that workers wait
MORE = 1.1  # times as much, or as many: it still grows
REST = 60  # looks for which that holds at first, then twice as many each time
PART = 4  # a layer after the first begins with the last one's number divided by this

Did = tuple[int, float]  # so many workers, and the part of its processors each used


class Crowd:
    """
    The number of workers of one layer after another, as long as a run lasts.

    A layer's number climbs first: in the run's first layer as `job.ramp` says, in a later
    one from a part of what the last came to, up to that. Then each change of it tells
    whether the workers wait for the table: they do where more of them do no more
    together, or fewer no less.

    - They use less than `IDLE` of what they can: a quarter of them go, or as many as
      bring the others to `AIM`. Where these do less together than more of them did, that
      many come back.
    - They use more, and are not known to wait: `ramp.factor` times as many.
    - They are known to wait: they stay, until each uses more than it did, or for a time.
    """

    def __init__(self, ramp, period: int, top: int):
        """`period`: the seconds between two looks. `top`: the number the first layer
        climbs to, as far as it can have so many."""
        self.ramp, self.top, self.first = ramp, top, True
        self.step = max(1, round(ramp.period / period))  # looks

    def begin(self, most: int, running: int = 0) -> int:
        """The number a layer begins with. `most`: what it can have, by its batches and by
        what any may have; `running`: what a Job that is there already has."""
        start = self.ramp.start if self.first else math.ceil(self.top / PART)
        self.most, self.first, self.climbing, self.ran = most, False, True, 1
        self.least = min(most, self.ramp.start)
        self.rest, self.seen = REST, frozenset()
        self.before: Did | None = None  # those that were there, while more are tried
        self._forget()
        return self._to(running or min(most, start))

    def look(self, ready: int, shares: Mapping[str, float], left: int) -> int:
        """The number from now on. `ready`: how many workers run; `shares`: of each the
        metrics tell of, the part of its processors it uses; `left`: the batches that no
        worker has begun."""
        use, come = self._use(shares, ready), not ready or ready > MORE * self.ran
        self.looks, self.ran = self.looks + 1, max(self.ran, ready)
        if self.climbing:
            return self._climb()
        # From when no more of them come. Some never do, for want of quota or of machines.
        if come:
            self.looks, self.uses = 0, []
        if not left or self.looks <= SETTLE:
            return self.number
        if self.looks > self.rest:
            self.rest, self.looks = 2 * self.rest, SETTLE
            self._forget()
        self.untold = 0 if use is not None else self.untold + 1
        if 0 < self.untold < LOOKS:  # as when many began at one time
            return self.number
        self.uses = [*self.uses, FULL if use is None else use][-LOOKS:]
        # At two looks in a row, as one can be off.
        if len(self.uses) > 1 and self._busy(min(self.uses[-2:])):
            return self._more(fmean(self.uses[-2:]))
        early, late = self.uses[: LOOKS // 2], self.uses[LOOKS // 2 :]
        if len(self.uses) < LOOKS or fmean(late) > MORE * fmean(early):
            return self.number
        return self._judged(fmean(late))

    def _forget(self) -> None:
        self.full = FULL  # what a worker can use
        self.waits = 0.0  # what each uses as they wait for the table, once that is known
        self.best: Did | None = None  # those that did the most together

    def _use(self, shares: Mapping[str, float], ready: int) -> float | None:
        """The part of their processors the workers use, None where the metrics tell of
        few or of none. If that lasts they count as busy: who waits for nothing is gone
        before it is told of. One told of for the first time is left out, as it may still
        be starting."""
        known = [min(1.0, shares[pod]) for pod in self.seen & shares.keys()]
        self.seen = frozenset(shares) or self.seen
        return fmean(known) if known and len(known) >= TOLD * ready else None

    def _to(self, number: int) -> int:
        self.number, self.looks, self.uses = number, 0, []
        self.ran, self.untold = min(self.ran, number), 0  # those that run already
        return number

    def _climb(self) -> int:
        top = min(self.most, self.top)
        if self.number >= top:
            self.climbing = False
            return self._to(self.number)
        if self.looks < self.step:
            return self.number
        return self._to(min(top, self.number * self.ramp.factor))

    def _busy(self, use: float) -> bool:
        """Whether more of them would do more, as far as is known."""
        number = min(self.number, self.ran)
        if self.before:
            return number > self.before[0] and _less(self.before, (number, use))
        return use >= IDLE * self.full and use > MORE * self.waits

    def _more(self, use: float) -> int:
        if self.before:  # those that came did as much each as the ones before them
            self.full, self.before = max(use, self.before[1]), None
            if self.waits:  # as many as are needed came back
                return self.number
        self.best, self.waits = (min(self.number, self.ran), use), 0.0
        if self.number >= self.most:
            return self.number
        self.before, number = self.best, min(self.most, self.number * self.ramp.factor)
        self.top = max(self.top, number)
        return self._to(number)

    def _judged(self, use: float) -> int:
        # As many as ran at one time. Those that began together end together, too.
        number = min(self.number, self.ran)
        now = number, use
        if use < LOW:
            self._forget()
        if self.before:
            if number > MORE * self.before[0]:  # more of them do no more together
                self.waits, self.best = use, now
            elif use >= IDLE * self.full:
                return self.number  # those that were to come have not: it tells nothing
            self.before = None
        elif self.best and number < self.best[0] and _less(now, self.best):
            self.before, (self.top, used) = now, self.best
            self.waits = used if use > MORE * used else 0.0  # those had not waited either
            return self._to(self.top)
        if not self.best or number >= self.best[0] or _all(now) > _all(self.best):
            self.best = now
        self.top = number
        if use >= IDLE * self.full:
            return self.number
        fewer = math.ceil(number * max(FEWER, use / (AIM * self.full)))
        fewer = max(self.least, fewer)
        if fewer >= number:  # no fewer can tell whether they wait
            return self.number if self.waits or use < LOW else self._more(use)
        self.waits, self.top = use * number / fewer, fewer
        return self._to(fewer)


def _all(did: Did) -> float:
    """What they did together."""
    return did[0] * did[1]


def _less(fewer: Did, more: Did) -> bool:
    """Whether the fewer workers did less together. The line is halfway between as much,
    as where they wait for the table, and less by as much as they are fewer."""
    return _all(fewer) < _all(more) * (1 + fewer[0] / more[0]) / 2
