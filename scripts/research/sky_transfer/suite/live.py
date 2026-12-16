"""One managed 5090D launch. No local service setup or retries here."""
import argparse
import os
import subprocess
from series import Series, TOTAL, grades, reference, require, read, Path, json, sys
from experiment import HEAD, HERE
import compare
import rtx


def audit(out):
    require((out/'commit.txt').read_text().strip()==subprocess.check_output(
        ['git','rev-parse','HEAD'],text=True).strip(),'different commit')
    batch = Series(False)
    for n,_ in enumerate(batch.cases()):
        batch.record(out,n)
    require(len(batch.threads)==TOTAL,'missing trial')
    first,card = compare.report(out)
    return first,card,dict(bolt=grades(reference()),gpt_oss=grades(batch.answers))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('out',type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--run',action='store_true')
    mode.add_argument('--audit',action='store_true')
    args = parser.parse_args()
    repo = Path.cwd().resolve()
    out = args.out.expanduser().resolve()
    if HERE!=repo/'scripts/research/sky_transfer' or out.is_relative_to(repo) or 'real-user' in out.parts:
        parser.error('expected repo root and external isolated output')
    rtx.check_baseline(HEAD)
    if args.run:
        if out.exists():
            parser.error('new directory required')
        os.umask(0o077)
        os.environ['PYTHONDONTWRITEBYTECODE']='1'
        sys.path.insert(0,str(repo/'scripts'))
        import h3_harness_interactive_repl as repl
        import rtx5090d_repl as managed
        out.mkdir(parents=True)
        (out/'commit.txt').write_bytes(subprocess.check_output(['git','rev-parse','HEAD']))
        batch = Series(True)
        rc = rtx.launch(repl,managed,out,batch.cases(),batch.record)
        if rc:
            return rc
    first,card,more = audit(out)
    outputs = {'comparison.md':first,'gpt-oss.json':json.dumps(card,indent=2),
               'extra.json':json.dumps(more,ensure_ascii=False,indent=2)}
    for name,text in outputs.items():
        if args.run:
            with (out/name).open('x',encoding='utf8') as f:
                f.write(text)
        else:
            require((out/name).read_text(encoding='utf8')==text,'summary mismatch '+name)
    print('verified 51 isolated trials',out)
    return 0


if __name__=='__main__':
    raise SystemExit(main())
