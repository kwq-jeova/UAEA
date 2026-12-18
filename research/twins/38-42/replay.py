"""Recount 38–39 from recorded picks without contacting the provider."""
import hashlib
import json
from collections import Counter
from pathlib import Path

if not __debug__:
    raise RuntimeError("assertions required")
for n, name, total in [(38, 'sealed', 48), (39, 'plan', 24)]:
    def read(stem):
        return json.loads((Path(__file__).parent / str(n) / (stem + '.json')).read_bytes())

    tasks, replies, game = read(name)['runs'], read('answers'), read('game')
    assert len(tasks) == len(replies) == len(game) == total
    counts = Counter()
    hits = Counter()
    exact = Counter()
    for i, (r, reply, g) in enumerate(zip(tasks, replies, game)):
        k, a = r['arm'], reply['answer'].strip()
        assert reply['i'] == i and reply['arm'] == k and a in r['choices']
        assert hashlib.sha256(r['ctx'].encode()).hexdigest() == reply['context_sha']
        if n == 38:
            out, y = a, r['truth']
            assert g['answer'].strip() == a
        else:
            out, y = r['p'], r['expected']
            if k == 'whole':
                out = a
            elif a != '保持':
                j = ['松林', '海岛', '山谷', '湖畔'].index(a[:-1])
                out = out[:j] + str('东西'.index(a[-1])) + out[j+1:]
            assert g['action'].strip() == a and g['out'] == out
            assert read('results')[0][i][:6] == [r['j'], k, r['p'], a, out, y]
        counts[k] += 1
        hits[k] += sum(u == v for u, v in zip(out, y))
        exact[k] += out == y
    print(n, dict(counts), dict(hits), dict(exact))
    assert all(t == 12 for t in counts.values())
    if n == 38:
        assert hits == dict(history=27, retrieval=26, full=26, restart=33)
    assert exact == (dict(history=1, retrieval=1, full=1, restart=5)
                     if n == 38 else dict(whole=4, patch=9))
