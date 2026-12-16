"""Verify released cards and print descriptive paired outcomes, never CPU-corrected."""
from collections import Counter
from pathlib import Path
import sys
from design import plan, fingerprint, grade, MODES, ARMS
from experiment import read
from receipt import require

LOCK = "9d6967db67124add6e0b7dd3ce54d3db28e5f00f72bedb8ab4e082d62d1ebf11"


def analyze(card):
    tasks = plan()
    require(fingerprint(tasks)==card["lock"]["plan"]==LOCK, "plan mismatch")
    rows = card["rows"]
    require(len(rows)==len(tasks)==96, "count")
    for k in ("model", "params_sha", "tools_sha", "position"):
        require(len({r[k] for r in rows})==1, k)
    for k in ("thread_sha", "wire_sha", "sse_sha", "input_sha"):
        require(len({r[k] for r in rows})==96, k)
    data = {}
    for t, r in zip(tasks, rows):
        require(r["input_sha"]==fingerprint([t["message"],t["context"]]), "input")
        require(grade(t,r["answer"])==r["verdict"], "grade")
        data[t["mode"], t["block"], t["arm"]] = r["verdict"]
    return data


def paired(a,b):
    return dict(Counter(("both" if x else "neither") if x==y else ("gain" if y else "loss")
                        for x,y in zip(a,b,strict=True)))


def report(card):
    data = analyze(card)
    print(card["rows"][0]["model"])
    for m in MODES:
        wins = {}
        for a in ARMS:
            values = [data[m,i,a] for i in range(8)]
            wins[a] = [x=="ok" for x in values]
            print(m, a, dict(Counter(values)))
        for u,v in (("raw","delta"),("raw","raw_rule"),("delta","delta_rule"),("raw_rule","delta_rule")):
            print(m, u,"->",v,paired(wins[u],wins[v]))
    return data


if __name__=="__main__":
    cards = [read(Path(p)) for p in sys.argv[1:]]
    require(1<=len(cards)<=2, "provide one or two cards")
    series = [report(card) for card in cards]
    if len(cards)==2:
        require({c["rows"][0]["model"] for c in cards}=={"nemotron-bolt-n1x","gpt-oss-20b"}, "model pair")
        for mode in MODES:
            for arm in ARMS:
                left,right = [[d[mode,i,arm]=="ok" for i in range(8)] for d in series]
                print("first -> second",mode,arm,paired(left,right))
