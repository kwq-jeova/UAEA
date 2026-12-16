"""No access to simulator outcomes. One batch is decided before any rehearsal."""
from collections import deque
from dataclasses import dataclass
from itertools import product
from fractions import Fraction

PAUSE = 8
LIMIT = 2


@dataclass(frozen=True)
class Schedule:
    draft: tuple
    options: tuple  # best keys for nominal, delayed, and (if possible) both


@dataclass(frozen=True)
class Show:
    schedule: Schedule
    signal: int
    loss: int
    price: int


def prepare(job):
    offsets = set()
    ids = set()
    settings = set()
    for record in job['records']:
        if any(record[k] != job[k] for k in ('unit', 'version', 'mode')):
            continue
        ids.add(record['id'])
        settings.add(tuple(record['keys']))
        offsets.add(tuple(a-b for a, b in zip(record['actual'], record['keys'], strict=True)))
    if job['mode'] != 'manual' or len(offsets) != 1 or min(len(ids), len(settings)) < 2:
        raise ValueError('requires two consistent rehearsals')
    center = tuple(a-b for a, b in zip(job['target'], offsets.pop(), strict=True))
    draft = tuple(job['draft'])
    tol = job['tol']
    feasible = []
    for extra in (0, 2):
        bounds = [range(max(job['earliest'], c-tol), min(3600, c+tol)+1)
                  for c in (center[0]-extra, *center[1:])]
        feasible.append({keys for keys in product(*bounds)
                         if not job['distinct'] or len(set(keys)) == 3})
    if draft not in feasible[0] or not feasible[1]:
        raise ValueError('out of experimental scope')
    def best(pool):
        return min(pool, key=lambda x: (sum(a != b for a,b in zip(x,draft)), x), default=None)
    return Schedule(draft, tuple(map(best, [*feasible, feasible[0] & feasible[1]])))


class Experience:
    def __init__(self, pooled=False, window=32):
        self.groups = [deque(maxlen=window) for _ in range(1 if pooled else 2)]

    def group(self, signal):
        return self.groups[signal % len(self.groups)]

    def estimate(self, signal):
        group = self.group(signal)
        return Fraction(sum(group)+1, len(group)+2)

    def learn(self, signal, delayed):
        self.group(signal).append(int(delayed))


def plan(shows, mode, probabilities=None):
    """Return (action, keys or None, expected net saving or None) per show."""
    plans, bids = [], []
    for i, show in enumerate(shows):
        normal, delayed, both = show.schedule.options
        keys = both or normal
        saving = None
        if mode == 'draft':
            keys = show.schedule.draft
        elif mode == 'cheap':
            bids.append((-show.price, i))
        elif mode == 'all':
            plans.append(('check', None, None))
            continue
        elif mode in ('recent','pool','cumulative','known'):
            p = probabilities[show.signal]
            expected = 0 if both else min(p, 1-p) * show.loss
            if expected >= PAUSE:
                keys = None
            elif not both and p > Fraction(1,2):
                keys = delayed
            saving = min(expected, PAUSE) - show.price
            if saving > 0:
                bids.append((saving, i))
        elif mode != 'compatible':
            raise ValueError(mode)
        plans.append(('play' if keys else 'pause', keys, saving))
    for gain, i in sorted(bids, key=lambda pair: (-pair[0], pair[1]))[:LIMIT]:
        plans[i] = ('check', None, plans[i][2])
    return plans
