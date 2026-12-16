"""Secondary measures: separate unforeseen shocks from responses to new receipts."""
from pathlib import Path
import sys
from analyze_growth import reconstruct, select, PAIRS, avg, read
from stage import render


def after_feedback(rows, world, start):
    shifts = select(rows,"shift",start,start+7,world)
    stable = {r["night"]:r for r in select(rows,"stable",start,start+7,world)}
    first = next((r["night"] for r in shifts if r["outcome"]["accepted"]),None)
    pairs = []
    for r in shifts:
        n = r["night"]
        other = stable[n]
        if first is None or n<=first or not (r["outcome"]["accepted"] and other["outcome"]["accepted"]):
            continue
        # Static counterfactual only: do not feed it back or treat it as a delivery.
        assert r["goal"]==other["goal"]
        alt = render(dict(target=r["goal"],delay=r["lag"]),"灯=%d 音=%d 星=%d"%tuple(other["outcome"]["keys"]))
        pairs.append((n,abs(r["outcome"]["errors"][world]),abs(alt["errors"][world])))
    return dict(first_receipt=first,aligned=len(pairs),actual=avg([x for _,x,y in pairs]),
                reference=avg([y for _,x,y in pairs]),pairs=pairs)


def history_match(rows):
    prior = {}
    stats = dict(eligible=0, still_applicable=0, matched=0, matched_valid=0, midpoint=0)
    for r in rows:
        w,n,a = r["world"],r["night"],r["arm"]
        if a=="blind":
            key = None
        else:
            key = (w,a)
            if n==9:
                prior[key] = prior.get((w,"shared"))
        result = r["outcome"]
        if not result["accepted"]:
            continue
        applied = [x-y for x,y in zip(r["goal"],result["keys"])]
        stats["midpoint"] += int(applied==[3,3,3])
        if key is not None:
            if prior.get(key) is not None:
                stats["eligible"] += 1
                stats["still_applicable"] += int(prior[key]==list(r["lag"]))
                stats["matched"] += int(applied==prior[key])
                stats["matched_valid"] += int(applied==prior[key]==list(r["lag"]))
            if n<=24:
                prior[key] = [x-y for x,y in zip(result["actual"],result["keys"])]
    return stats


if __name__=="__main__":
    rows = reconstruct(read(Path(sys.argv[1])))
    print(history_match(rows))
    for start in (9,17):
        for w in range(len(PAIRS)):
            print(start,w,after_feedback(rows,w,start))
