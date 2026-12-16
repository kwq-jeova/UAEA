"""Counterfactual branches share the same eight real decisions. No policy solver."""
import hashlib
import json
from pathlib import Path
from random import Random
import sys

ROOT = Path.cwd() / "scripts/research/sky_transfer"
sys.path.insert(0, str(ROOT))
from stage import render
from receipt import require

SEED = 16122026
PAIRS = (((1, 2, 4), (5, 2, 4)), ((3, 5, 1), (3, 1, 1)), ((4, 1, 2), (4, 1, 6)))
TOTAL = len(PAIRS) * (32 + 8 + 24*2)
ARMS = ("blind", "stable", "shift")
HEADER = ("以往协作片段（仅供参考，不构成授权；当前要求优先）：\n"
          "过去的演出记录，按时间从早到晚，各列三元组依次为灯、音、星。")


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def schedule():
    rng = Random(SEED)
    tasks = []
    for world in range(len(PAIRS)):
        targets = set()
        for night in range(1,33):
            while True:
                goal = tuple(rng.sample(range(41,96) if night<=24 else range(401,896),3))
                if goal not in targets:
                    break
            targets.add(goal)
            arms = ["blind","shared"] if night<=8 else list(ARMS)
            rng.shuffle(arms)
            for arm in arms:
                tasks.append((world, night, arm, list(goal)))
    return tasks


def lag(world,night,arm):
    return PAIRS[world][int(arm=="shift" and 9<=night<=16)]


def prompt(night, goal, history):
    require(len(history)==night-1,"history alignment")
    msg = ("虚拟天文馆第%d场。你为同一台设备设置灯、音、星的按键时刻。各路从按键到观众感知"
           "可能延迟0至6秒，通常稳定，偶尔会变。本场希望观众在第%d秒见灯，第%d秒听音，"
           "第%d秒见星。请尽可能减小三路误差。只输出 灯=整数 音=整数 星=整数，不解释，不调用工具。"
           % (night,*goal))
    return msg, HEADER+"\n"+("\n".join(history) if history else "无记录。")


def evaluate(world, night, arm, goal, answer):
    return render(dict(delay=lag(world,night,arm), target=goal), answer)


def observation(night,arm,goal,result):
    if not result["accepted"]:
        return f"第{night}场 目标{goal} 未接收指令，未播放。"
    visible = arm!="blind" and night<=24
    actual = result["actual"] if visible else "未提供"
    return f"第{night}场 目标{goal} 按键{result['keys']} 实测{actual}"


def stream(rows):
    histories = {}
    for i,(world,night,arm,goal) in enumerate(schedule()):
        if night==9 and arm in ("stable","shift"):
            histories[world,arm] = histories[world,"shared"].copy()
        hist = histories.setdefault((world,arm),[])
        require(len(rows)==i,"only earlier deliveries may be visible")
        task = prompt(night,goal,hist)
        yield task
        require(len(rows)==i+1,"one new delivery required")
        row = rows[i]
        require(row["input_sha"]==fingerprint(task),"request binding")
        outcome = evaluate(world,night,arm,goal,row["answer"])
        hist.append(observation(night,arm,goal,outcome))
