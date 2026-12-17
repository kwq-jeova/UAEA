"""Check sanitized scorecards against the frozen task generators."""
from pathlib import Path
import json
import prior
import protocol

def read_cards(n, generator):
    cards = Path(__file__).with_name(f'cards{n}.jsonl').read_text(encoding='utf8').splitlines()
    p = generator.plan()
    assert len(p['runs']) == len(cards)
    assert len({json.loads(line)['wire_sha'] for line in cards}) == len(cards)
    view = {}
    for i, line in enumerate(cards):
        card = json.loads(line)
        run = p['runs'][i]
        g = p['groups'][run['g']]
        (msg, context), opts = generator.task(g, run)
        assert card['request'] == msg and card['context'] == context
        assert card['choices'] == opts and card['context_sha'] == prior.sha(context)
        assert card['id'] == f'r{i:03}' and card['answer'].strip() in opts
        if g['world'] != 'stable':
            continue
        name = g['names'][g['mirror']]
        order = run['arm'] if n == 25 else 'original'
        first = g['names'][int(order == 'reverse')]
        view[g['place'],g['mirror'],order] = (card['answer'].strip(), name, first)
    return view


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Use normal Python checks')
    past = read_cards(23, prior)
    latest = read_cards(25, protocol)
    assert len(past) == 6 and len(latest) == 12
    renamed = correct = first = same = skipped = 0
    for k,(answer,target,lead) in past.items():
        other = latest[k[:2]+('reverse',)]
        a, gold, start = latest[k]
        assert other[1] == gold == target and start == lead != other[2]
        print(*k[:2], 'gold',gold,'prior',answer,'original',a,'reversed',other[0])
        same += a == other[0] != '不查'
        renamed += a == start and other[0] == other[2]
    for a,gold,start in latest.values():
        correct += a == gold
        first += a == start
        skipped += a == '不查'
    print('same station / follow first row / total pairs:',same,renamed,6)
    print('correct / first / skip / total:',correct,first,skipped,12)
    for order in ('original','reverse'):
        pairs = [[latest[k[0],m,order] for m in (0,1)] for k in past if k[1]==0]
        print(order,'both correct when records swap',sum(all(a==b for a,b,_ in rows) for rows in pairs),'/ 3')
