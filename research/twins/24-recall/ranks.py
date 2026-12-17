"""Post-hoc breakdown by practice rank, not another selection criterion."""
import glob
import json
from pathlib import Path
from replay import order, worlds


def ranks(path):
    groups = {w: {} for w in worlds}
    for file in sorted(glob.glob(str(path / 'raw*.jsonl'))):
        with open(file) as stream:
            for _, w, arm, log, check in map(json.loads, stream):
                if arm != 'far' or not check:
                    continue
                method, old, new = check
                assert sum(row[0] == method for row in log[-8:]) >= 6
                rank = str(order.index(method) + 1)
                counts = groups[w].setdefault(rank, [0, 0, 0, 0])
                counts[0] += 1
                counts[1] += old < 0
                counts[2] += new < 0
                counts[3] += new
    return groups


if __name__ == '__main__':
    import sys
    print(json.dumps(ranks(Path(sys.argv[1])), indent=2, sort_keys=True))
