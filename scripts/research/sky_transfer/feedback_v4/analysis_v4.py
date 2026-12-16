"""Offline replay and descriptive contrasts. Never used in model generation."""
from collections import Counter
from pathlib import Path
from statistics import mean
import sys
from factorial import ARMS, POINTS, PAIRS, schedule, fingerprint
from run import validate
from experiment import read
from receipt import require

LOCK = "edcafcd4adcc6d4890120920d4dbc1b6147e33a18dad92734ce1690c863958d8"
WINDOWS = ((2,8),(9,16),(17,24),(25,32),(2,32))
CONTRASTS = (("none","sensor"),("self","both"),("none","self"),("sensor","both"))


def avg(numbers):
    items = list(numbers)
    return round(mean(items),5) if items else None


def loss(row):
    return sum(map(abs,row["errors"])) if row["errors"] is not None else None


def measures(rows):
    valid = [r for r in rows if loss(r) is not None]
    counts = Counter()
    for r in valid:
        counts["midpoint"] += int(r["action"]==[3,3,3])
        previous = next((a for n,g,a,s in reversed(r["past"]) if a is not None),None)
        sensor = next((s for n,g,a,s in reversed(r["past"]) if s is not None),None)
        if previous is not None:
            counts["with_action"] += 1
            counts["repeat_action"] += int(previous==r["action"])
        if sensor is not None:
            counts["with_sensor"] += 1
            counts["match_sensor"] += int(sensor==r["action"])
    return dict(n=len(rows),reject=len(rows)-len(valid),exact=sum(loss(r)==0 for r in valid),
                mae=avg(loss(r)/3 for r in valid),**counts)


def conflict(rows):
    table = {k:Counter() for k in ("action_right","sensor_right","neither_right")}
    for row in rows:
        if row["action"] is None:
            continue
        own = next((a for _,_,a,_ in reversed(row["past"]) if a is not None),None)
        env = next((s for _,_,_,s in reversed(row["past"]) if s is not None),None)
        if own is None or env is None:
            continue
        for a,b,x,e in zip(own,env,row["action"],row["errors"],strict=True):
            if a==b:
                continue
            actual = x+e
            group = "action_right" if a==actual else "sensor_right" if b==actual else "neither_right"
            table[group]["own" if x==a else "env" if x==b else "other"] += 1
    return table


def transitions(rows):
    """Post-hoc channel counts; only compare consecutive valid turns under stable lag."""
    counts = Counter()
    for row in rows:
        if row["action"] is None or not row["past"]:
            continue
        _,_,prev,measured = row["past"][-1]
        if prev is None or measured is None:
            continue
        for old,sensor,current,err in zip(prev,measured,row["action"],row["errors"],strict=True):
            if sensor!=current+err or old==sensor:
                continue
            if old==current:
                counts["unchanged"]+=1
            elif err==0:
                counts["corrected"]+=1
            elif abs(err)<abs(old-sensor):
                counts["closer"]+=1
            elif abs(err)>abs(old-sensor):
                counts["farther"]+=1
            else:
                counts["equal_distance"]+=1
    return counts


def paired(rows,first,second):
    left = {(r["world"],r["night"]):r for r in rows if r["arm"]==first}
    right = {(r["world"],r["night"]):r for r in rows if r["arm"]==second}
    require(left and left.keys()==right.keys(),"unpaired inputs")
    delta = []
    tally = Counter()
    for k,x in left.items():
        y = right[k]
        require(x["goal"]==y["goal"],"goal")
        if loss(x) is None or loss(y) is None:
            tally["unscored"]+=1
            tally["both_rejected" if loss(x)==loss(y) else
                  "first_rejected" if loss(x) is None else "second_rejected"]+=1
            continue
        d = loss(x)-loss(y)
        delta.append(d/3)
        tally["better" if d>0 else "worse" if d<0 else "equal"]+=1
        tally["changed"]+=int(x["action"]!=y["action"])
        tally["fix"]+=int(loss(x)>0 and loss(y)==0)
        tally["break"]+=int(loss(x)==0 and loss(y)>0)
    return dict(pairs=len(delta),gain=avg(delta),**tally)


def summarize(rows):
    return dict(arms={a:measures([x for x in rows if x["arm"]==a]) for a in ARMS},
                gain={u+"->"+v:paired(rows,u,v) for u,v in CONTRASTS})


def report(card):
    require(card["lock"]["plan"]==LOCK,"wrong plan")
    trace = validate(card)
    paths = [r for r in trace if r["arm"] in ARMS]
    windows = {f"{lo}-{hi}":summarize([r for r in paths if lo<=r["night"]<=hi]) for lo,hi in WINDOWS}
    worlds = {str(w):summarize([r for r in paths if r["world"]==w]) for w in range(len(PAIRS))}
    final_worlds = {str(w):summarize([r for r in paths if r["world"]==w and r["night"]>=25])
                    for w in range(len(PAIRS))}
    missing = {(r["world"],r["night"]) for r in paths if loss(r) is None}
    common = [r for r in paths if (r["world"],r["night"]) not in missing]
    conflicts = {a:conflict([r for r in paths if r["arm"]==a]) for a in ARMS}
    followup = {a:transitions([r for r in paths if r["arm"]==a]) for a in ARMS}
    response, fixed = {}, {}
    for start in (9,17):
        response[str(start)] = {}
        fixed[str(start)] = {}
        for arm in ARMS:
            focus, physical = [], []
            for w in range(len(PAIRS)):
                require([i for i,(a,b) in enumerate(zip(*PAIRS[w])) if a!=b]==[w],"channel mapping")
                block = [r for r in paths if r["arm"]==arm and r["world"]==w
                         and start<=r["night"]<start+8 and loss(r) is not None]
                focus.extend(abs(r["errors"][w]) for r in block[1:])
                physical.extend(abs(r["errors"][w]) for r in block if r["night"]>start)
            if arm in ("both","sensor"):
                response[str(start)][arm] = dict(n=len(focus),mae=avg(focus))
            fixed[str(start)][arm] = dict(n=len(physical),mae=avg(physical))
    checks = [r for r in trace if r["night"] in POINTS and r["arm"] in ("both","mask_sensor","mask_self")]
    for r in checks:
        base, = [x for x in checks if x["world"]==r["world"] and x["night"]==r["night"] and x["arm"]=="both"]
        require(r["past"]==base["past"],"misaligned shadows")
    masks = {a:measures([r for r in checks if r["arm"]==a]) for a in ("both","mask_sensor","mask_self")}
    masks.update({a+"->both":paired(checks,a,"both") for a in ("mask_sensor","mask_self")})
    return dict(model=card["rows"][0]["model"], windows=windows,worlds=worlds,conflicts=conflicts,
                focus_after_observation=response,focus_fixed=fixed,final_worlds=final_worlds,transitions=followup,
                common=summarize(common) if common else None,
                shadows=masks,shared=measures([r for r in trace if r["arm"]=="shared"]))


if __name__=="__main__":
    import json
    print(json.dumps(report(read(Path(sys.argv[1]))),indent=2))
