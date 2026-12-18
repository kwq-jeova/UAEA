"""Post-freeze, CPU-only selection ablations. Run with python3 -B shadow.py.
No delivery score or new evidence inferred when a hypothetical archive differs.
"""
from math import exp
from protocol import Agent, features, plan, pretrain, read, root


def muted(agent, x):
    # _votes requires an index even on this path. Exclude that rule entirely
    # and never use adviser-based tie breaking. Keep the training data intact.
    votes = [(rule, group) for rule, group in agent._votes(x, 0) if rule is not None]
    top = max(agent.rules[rule] for rule, _ in votes)
    scores = [0.0] * len(x)
    for rule, group in votes:
        share = exp(agent.rules[rule] - top) / len(group)
        for j in group:
            scores[j] += share
    peak = max(scores)
    return next(j for j, s in enumerate(scores) if peak - s < 1e-12)


def replay():
    runs = plan()
    assert runs == read(root / 'plan.json')
    # fresh receives no 43 training. Both live and fresh update only on the
    # selection label after the two deliveries. frozen never updates on 44.
    fresh = Agent()
    live, frozen, rotated = pretrain()[0], pretrain()[0], pretrain(1)[0]
    agents = dict(fresh=fresh, live=live, frozen=frozen, rotated=rotated)
    rows = []
    for i, case in enumerate(runs['runs']):
        rec = read(root / f'pair-{i:02}.json')
        assert read(root / f'select-{i:02}.json') == dict(
            choice=rec['choice'], sel=rec['sel'], replies={})
        labels, x = features(case['ctx'])
        model = labels.index(rec['choice'])
        both, = [j for j, flags in enumerate(x) if flags[0] and flags[1]]
        picks = dict(model=model, first=0, join=both, cold_muted=muted(Agent(), x))
        for name, agent in agents.items():
            picks[name] = agent.choose(x, model)
            picks[name+'_muted'] = muted(agent, x)
            if name != 'fresh':
                assert rec['sel'][name] == labels[picks[name]]
        assert rec['sel']['cold'] == labels[Agent().choose(x, model)] == labels[model]
        truth = labels.index(case['target'])
        assert both == truth
        rows.append((truth, picks))
        for agent in (fresh, live):
            agent.observe(x, model, truth)
    print('selection only. indices 1..4 = catalog rows, 5 = skip')
    print('target', ''.join(str(t+1) for t, _ in rows))
    for name in rows[0][1]:
        series = ''.join(str(p[name]+1) for _, p in rows)
        hits = sum(p[name] == t for t, p in rows)
        print(name, series, hits, '/', len(rows),
              'different_from_live', sum(p[name] != p['live'] for _, p in rows))


if __name__ == '__main__':
    replay()
