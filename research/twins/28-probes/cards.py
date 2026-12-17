"""Export blind questions or score one complete local answer file in a new directory."""
import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import protocol
import prior_protocol

ROOT = Path(__file__).resolve().parent


def generate(module, batch):
    p = module.plan()
    for i, r in enumerate(p['runs']):
        g = p['groups'][r['g']]
        (prompt, history), choices = module.task(g, r)
        card = dict(id=f'{batch}-r{i:03}', prompt=prompt, history=history, choices=choices)
        yield card, r, g


def score(module, batch, answers):
    rows = [{} for _ in module.plan()['groups']]
    for card, r, g in generate(module, batch):
        key = card['id']
        val = answers[key]
        if val not in card['choices']:
            raise ValueError(key)
        target = g['old' if r['arm'] == 'once' else 'new']
        rows[r['g']][r['arm']] = [key.split('-')[1], val, target, val == target]
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('answers', nargs='?', type=Path)
    parser.add_argument('dest', nargs='?', type=Path)
    args = parser.parse_args()
    batches = [(prior_protocol, 27, 'prior.json'), (protocol, 28, 'scores.json')]
    cards = [c for m, b, _ in batches for c, _, _ in generate(m, b)]
    if not args.answers:
        for card in cards:
            print(json.dumps(card, ensure_ascii=False))
        return
    if not args.dest:
        parser.error('new output directory required')
    answers = {}
    for line in args.answers.read_text(encoding='utf-8-sig').splitlines():
        row = json.loads(line)
        if row['id'] in answers:
            raise ValueError('duplicate answer')
        answers[row['id']] = row['answer']
    if answers.keys() != {c['id'] for c in cards}:
        raise ValueError('expected precisely the 60 exported IDs')
    data = {name: score(m, b, answers) for m, b, name in batches}
    args.dest.mkdir()
    for name, items in data.items():
        (args.dest/name).write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding='utf-8')
    for script in ('learn.py', 'order.py'):
        shutil.copyfile(ROOT/script, args.dest/script)
        subprocess.run([sys.executable, '-B', script], cwd=args.dest, check=True)


if __name__ == '__main__':
    main()
