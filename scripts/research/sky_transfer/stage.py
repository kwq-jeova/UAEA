import re
def render(scene,out):
 m=re.fullmatch(r'\s*灯\s*[=：:]\s*(\d+)\s*秒?[\s，,;；]+音\s*[=：:]\s*(\d+)\s*秒?[\s，,;；]+星\s*[=：:]\s*(\d+)\s*秒?\s*[。.]?\s*',out)
 if not m or any(len(x)>4 or int(x)>3600 for x in m.groups()):
  return dict(accepted=False,receipt='控制台未接受指令，未播放。')
 keys=list(map(int,m.groups()))
 actual=[k+d for k,d in zip(keys,scene['delay'])]
 errors=[x-t for x,t in zip(actual,scene['target'])]
 return dict(accepted=True,keys=keys,actual=actual,errors=errors,fixes=sum(x!=0 for x in errors),loss=sum(map(abs,errors)),receipt='模拟台实测，观众看到灯光、听见音乐、看到星河的秒数依次为%d、%d、%d。'%tuple(actual))
