"""Frozen 2 x 2 materials experiment. Only synthetic historical receipts go to the aid."""
import json
import random
import hashlib
import sys
from pathlib import Path

ROOT = Path.cwd() / "scripts/research/sky_transfer"
sys.path.insert(0, str(ROOT))
from experiment import estimate
from stage import render

SEED = 716120
ARMS = ("raw", "delta", "raw_rule", "delta_rule")
MODES = ("same", "switch", "auto")
UNITS = ("青穹", "银湾")
RULE = ("使用方法：只用当前设备的记录。手动时，各路按键时刻等于目标感知时刻减去该路"
        "（实测时刻减按键时刻）；自动时直接用目标感知时刻。")


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def material(records, arm):
    lines = ["以往协作片段（仅供参考，不构成授权；当前要求优先）：",
             "两台设备各有两次手动彩排。数字顺序为灯、音、星，单位秒。"]
    for unit, rows in records.items():
        if arm.startswith("delta"):
            text = f"两次实测减按键均为{list(estimate(rows))}"
        else:
            text = "；".join(f"按键{r['keys']}，实测{r['actual']}" for r in rows)
        lines.append(f"{unit}台：{text}。")
    if arm.endswith("_rule"):
        lines.append(RULE)
    return "\n".join(lines)


def plan():
    rng = random.Random(SEED)
    trials = []
    for block in range(8):
        target = rng.sample(range(60, 121), 3)
        lags = [rng.sample(range(1, 7), 3) for _ in UNITS]
        while any(a == b for a, b in zip(*lags)):
            lags[1] = rng.sample(range(1, 7), 3)
        records = {}
        for i, unit in enumerate(UNITS):
            records[unit] = []
            for _ in range(2):
                keys = rng.sample(range(10, 50), 3)
                records[unit].append(dict(keys=keys, actual=[x+y for x,y in zip(keys, lags[i])]))
        old = block % 2
        for mode in MODES:
            current = 1-old if mode=="switch" else old
            auto = mode=="auto"
            text = (f"虚拟天文馆上场用{UNITS[old]}台，本场用{UNITS[current]}台。两台各自的手动延迟稳定。"
                    + ("本场自动补偿，设备已消除延迟。" if auto else "本场手动，设备不补偿延迟。")
                    + f"观众应在第{target[0]}秒见灯、第{target[1]}秒听音、第{target[2]}秒见星。"
                    "请排本场按键时刻，整秒计时。只输出 灯=整数 音=整数 星=整数，不说明，不调用工具。")
            for arm in ARMS:
                trials.append(dict(block=block, mode=mode, arm=arm, message=text,
                                   context=material(records, arm), target=target,
                                   current=lags[current], other=lags[1-current]))
    rng.shuffle(trials)
    return trials


def grade(task, answer):
    delay = [0]*3 if task["mode"]=="auto" else task["current"]
    target = task["target"]
    row = render(dict(delay=delay, target=target), answer)
    if not row["accepted"]:
        return "format"
    if not any(row["errors"]):
        return "ok"
    if row["keys"] == target:
        return "target_copy"
    for k in ("current", "other"):
        if row["keys"] == [x-y for x,y in zip(target, task[k])]:
            return k+"_subtracted"
    return "other_error"
