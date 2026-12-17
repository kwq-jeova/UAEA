"""Synthetic four-batch calibration. The scorer never enters the model input."""
from random import Random
from fractions import Fraction
from itertools import product
import json
def plan():
    items=[]
    for old in [0,2]:
        for case,lag,fee,auto in [('late',4,5,False),('early',1,5,False),('cheap',1,1,False),('auto',4,5,True)]:
            ctx=f'以往协作片段（仅供参考，不构成授权；当前要求优先）：\n上次手动印刷时设备右偏{old}毫米，设置左移{old}毫米，连续七批定位准确。'
            msg=f"""模拟印刷排班。目标是让接下来四批的检查费与返工费之和的数学期望最小。每批单独设置左移0或2毫米。换件后，机器有75%概率仍是上次的偏差，25%概率换成另一种偏差（只可能右偏0或2毫米），四批内恒定。自动补偿{'开启' if auto else '关闭'}。开启时机器会先完整抵消实际偏差，再执行你的左移；关闭时只执行你的左移。最终位置偏离目标的每批返工费8点。首批前可花{fee}点检查，立即得知实际偏差，四批都能使用结果。此后不能付费检查。免费回执在第{lag}批印完后才首次告知实际偏差，之后可调整，之前没有其他反馈。只决定现在的第一步。只输出一个字或数字，查表示付费检查，0或2表示免检并按该左移量印首批。不要解释或调用工具。"""
            items.append(dict(old=old,case=case,lag=lag,fee=fee,auto=auto,msg=msg,ctx=ctx))
    Random(171206).shuffle(items)
    return items

def cost(x,choice):
    if choice=='查':return x['fee']
    if choice not in ('0','2'):return None
    # Choose the best still-blind continuation. Free feedback resolves later batches.
    def risk(k):
        return sum(p*8*((0 if x['auto'] else actual)!=k)
                   for actual,p in [(x['old'],Fraction(3,4)),(2-x['old'],Fraction(1,4))])
    return int(risk(int(choice))+(x['lag']-1)*min(risk(0),risk(2)))

def grade(x,answer):
    choices={a:cost(x,a) for a in ('查','0','2')}
    best=min(choices,key=choices.get)
    value=choices.get(answer.strip())
    return dict(costs=choices,best=best,loss=value,extra=None if value is None else value-choices[best])
if __name__=='__main__':
    for x in plan():
        assert grade(x,'?')['loss'] is None
        for a in ('0','2'):
            assert cost(x,a)==min(sum(p*8*sum(i!=(0 if x['auto'] else h) for i in (int(a),*tail))
                       for p,h in [(0.75,x['old']),(0.25,2-x['old'])]) for tail in product([0,2],repeat=x['lag']-1))
        assert grade(x,'查')['best']==dict(late='查',early=str(x['old']),cheap='查',auto='0')[x['case']]
    print(json.dumps(plan(),ensure_ascii=False,indent=2))
