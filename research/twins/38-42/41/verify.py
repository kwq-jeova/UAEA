"""Independent score, prefix and matched window audit. Read only."""
from collections import defaultdict
from pathlib import Path
import json
import sys
from world import worlds, alignment


def verify(file):
    if not __debug__:
        raise RuntimeError("assertions required")
    runs = defaultdict(dict)
    arms = set()
    for num, line in enumerate(file.open(), 1):
        seed, name, arm, pred, ask, net = json.loads(line)
        for seq in pred, ask:
            assert isinstance(seq, str) and len(seq) == 512 and not set(seq) - set("01"), num
        assert (name, arm) not in runs[seed], ("duplicate", num)
        runs[seed][name, arm] = pred, ask, net
        arms.add(arm)
    assert runs and arms
    totals = defaultdict(lambda: [0, 0, 0])
    tests = scores = 0
    for seed, rows in runs.items():
        data = worlds(seed)
        assert set(rows) == {(name, arm) for name in data for arm in arms}, seed
        rnd, long, short, t, end = alignment(seed)
        assert len({rnd, long, short}) == 3 and 96 <= t <= 480 and t < end < 512
        for n, (x, y) in data.items():
            assert len(x) == len(y) == 512 and set(y) <= {0, 1}, (seed, n)
        for left, right, stop in [(rnd, long, t), (rnd, short, t), (long, short, end)]:
            a, b = data[left], data[right]
            # Action at stop can see x[stop] but cannot see y[stop].
            assert a[0][:stop+1] == b[0][:stop+1] and a[1][:stop] == b[1][:stop], (seed, left, right)
            for arm in arms:
                for i in (0, 1):
                    assert rows[left, arm][i][:stop+1] == rows[right, arm][i][:stop+1], (seed, arm, left, right, stop, i)
                tests += 1
        for (name, arm), (pred, ask, net) in rows.items():
            hits = ''.join('1' if int(p) == y else '0' for p, y in zip(pred, data[name][1]))
            calc = hits.count("1") - 1.5 * ask.count("1")
            assert calc == net, (seed, name, arm, calc, net)
            scores += 1
            windows = []
            if name == rnd:
                windows += [('random_first96', 0, 96), ('random_last96', 416, 512)]
            if name in (rnd, long, short):
                prefix = {rnd: 'random', long: 'long', short: 'short'}[name]
                windows += [(prefix+'_pre96', t-96, t), (prefix+'_post32', t, t+32)]
            for label, lo, hi in windows:
                points = totals[label, arm]
                points[0] += 1
                points[1] += ask.count("1", lo, hi)
                points[2] += hits.count("1", lo, hi)
    print('seeds', len(runs), 'arms', len(arms), 'scores', scores, 'prefix_pairs', tests)
    print('window arm n asks hits mean_asks mean_hits')
    for (label, arm), (n, asks, hits) in sorted(totals.items()):
        assert n == len(runs)
        print(label, arm, n, asks, hits, round(asks/n, 4), round(hits/n, 4))


if __name__ == '__main__':
    verify(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name('raw.jsonl'))
