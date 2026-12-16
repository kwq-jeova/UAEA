"""Frozen synthetic tasks. Only the first two additional blocks reuse live answers."""
from pathlib import Path
import sys
import json
from choice import decide
from sealed_cases import judge, oracle

ROOT = Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent))
from receipt import require, verify
from experiment import observations, experience, trials, score, read
from stage import render

NAMES = ('learn','feedback','preview','choice')
TOTAL = 51


def spec(name):
    return read(ROOT/(name+'.json'))


def choice_result(r,answer):
    job = {k:r[k] for k in ('mode','target','earliest','tol','distinct')}
    job.update(unit='青穹',version='1',records=[],
               draft=render(dict(delay=[0]*3,target=[0]*3),answer).get('keys'))
    require(r['context'].endswith(experience(r['w'],'raw')), 'calibration mismatch')
    for i,x in enumerate(observations(r['w'])):
        job['records'].append(dict(id=f'R{i}',unit='青穹',version='1',mode='manual',
                                   keys=x['keys'],actual=x['actual']))
    decision = decide(job)
    scene = dict(public=job,truth=[0]*3 if r['mode']=='auto' else [[1,0,4],[0,3,1]][r['w']])
    feasible = oracle(scene) is not None
    original = judge(scene,job['draft']) if feasible else answer.strip()=='无解'
    after = judge(scene,decision['selected']) if feasible else decision['decision']=='infeasible'
    return dict(title=r['title'],original=original,after=after,program=decision,
                parseable=job['draft'] is not None or answer.strip()=='无解')


def extra(answers):
    # answers grows only after a verified callback. No reference answer is projected.
    prefix = '以往协作片段（仅供参考，不构成授权；当前要求优先）：\n'
    history = note = ''
    learning = spec('learn')['plan']
    for i,(c,arm) in enumerate(learning['rounds']):
        ctx = prefix+('无记录。' if arm=='cold' else history)
        if arm=='learn':
            ctx += '\n接班便笺：'+note
        if c=='note':
            yield learning['review'],ctx
            note = answers[-1]
            require(0<len(note)<500,'note outside original bounds')
            continue
        scene = learning['cases'][c]
        yield scene['message'],ctx
        answer = answers[-1]
        if c in ('t','u'):
            history += '\n当时任务：'+scene['message']+'\n你的指令：'+answer+'\n'+render(scene,answer)['receipt']
    require((c,arm)==('A','learn'),'feedback predecessor')
    failed = '\n上次任务：'+scene['message']+'\n你的指令：'+answer+'\n'+render(scene,answer)['receipt']
    contexts = {'miss':ctx+failed}
    feedback = spec('feedback')['plan']
    for i,(c,arm) in enumerate(feedback['rounds']):
        scene = feedback['cases'][c]
        yield scene['message'],contexts[arm]
        if i==0:
            follow = '\n同一场重交指令：'+answers[-1]+'\n'+render(scene,answers[-1])['receipt']
            contexts.update(full=ctx+failed+follow,trace=prefix+history+failed+follow)
    for name in ('preview','choice'):
        for r in spec(name)['plan']['rounds']:
            yield r['message'],r['context']


def grades(answers):
    rows = []
    for name in NAMES:
        block = spec(name)['plan']
        for item in block['rounds']:
            answer = answers[len(rows)]
            if name=='choice':
                grade = choice_result(item,answer)
            elif name=='preview':
                grade = dict(source=item['source'],preview=item['preview'],**score(item['source'],answer))
            else:
                c,arm = item
                grade = dict(case=c,arm=arm)
                if c!='note':
                    grade.update(render(block['cases'][c],answer))
            rows.append(dict(block=name,**grade))
    require(len(rows)==len(answers)==39,'incomplete extra trials')
    return rows


def reference():
    return [r['answer'] for n in NAMES for r in spec(n)['bolt']]


class Series:
    def __init__(self, write):
        self.write = write
        self.answers = []
        self.threads = set()
        self.wires = set()
        self.conditions = None
        self.position = 0

    def cases(self):
        for msg,ctx in self.sequence():
            require(msg.strip() and not msg.lstrip().startswith('/') and ctx,'empty or command')
            self.current = msg,ctx
            yield self.current
            self.position += 1

    def sequence(self):
        yield from trials()
        yield from extra(self.answers)

    def record(self,out,n):
        require(n==self.position,'trial ordering')
        turn, = (out/'rehearsal-profiles'/f'r{n:02}'/'runs').glob('turn-*')
        row = verify(turn,*self.current)
        require(row['model']=='gpt-oss-20b','unexpected model')
        require(row['thread'] not in self.threads and row['wire_sha'] not in self.wires,'duplicate identity')
        self.threads.add(row['thread'])
        self.wires.add(row['wire_sha'])
        group = tuple(row[k] for k in ('tools_sha','params_sha','position'))
        if self.conditions is None:
            self.conditions = group
        require(group==self.conditions,'nonuniform conditions')
        row['turn_path'] = str(turn.relative_to(out))
        if n<12:
            row.update(score(n,row['answer']))
        else:
            self.answers.append(row['answer'])
        path = out/f'trial-{n:02}.json'
        if self.write:
            with path.open('x',encoding='utf8') as f:
                json.dump(row,f,ensure_ascii=False,indent=2)
        else:
            require(row==read(path),'trial record mismatch')
