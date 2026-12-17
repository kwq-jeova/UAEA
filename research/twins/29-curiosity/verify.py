"""Replay official CPU branches only in a fresh temporary directory."""
import sys,shutil,os,tempfile,subprocess,hashlib
from pathlib import Path
root=Path(__file__).resolve().parent
assert sys.version_info[:2]==(3,12) and not sys.flags.optimize
def digest(path):
    with path.open('rb') as fp:return hashlib.file_digest(fp,'sha256').hexdigest()
def main():
    with tempfile.TemporaryDirectory(prefix="uaea29-") as tmp:
        sandbox=Path(tmp)
        for p in root.rglob('*.py'):
            if p.relative_to(root).parts[0]=='corrected':continue
            out=sandbox/p.relative_to(root)
            out.parent.mkdir(exist_ok=True,parents=True)
            shutil.copyfile(p,out)
        for directory,paths,scripts in [
            ('.','.', 'lab score second check flip measure transfer tally'),
            ('final','..','compose report'),
            ('horizon','../final:..','horizon summary'),
            ('close','../horizon:../final:..','close sum')]:
            for script in scripts.split():
                print(directory,script,flush=True)
                subprocess.run([sys.executable,'-B',script+'.py'],env=dict(os.environ,PYTHONPATH=paths,OPENBLAS_NUM_THREADS='1'),cwd=sandbox/directory,stdout=subprocess.DEVNULL,check=True)
        for line in (root/'canonical.sha256').read_text().splitlines():
            expected,p=line.split('  ')
            if digest(sandbox/p)!=expected:raise RuntimeError(p)
            print('match',p)
if __name__=='__main__':main()
