# runwf.py <workflow.yaml> <image> <workdir> [key=value replacements]: runs a workflow the way AkôFlow's local runtime does
import sys, os, shutil, subprocess, yaml, pathlib, time
wf_path, image, work = sys.argv[1], sys.argv[2], pathlib.Path(sys.argv[3]); text=open(wf_path,encoding='utf-8').read()
for r in sys.argv[4:]:
    a,b=r.split('=>'); assert a in text, a; text=text.replace(a,b)
wf=yaml.safe_load(text); shutil.rmtree(work,ignore_errors=True); work.mkdir(parents=True)
print(f"##### {wf['name']}  image={image}", flush=True)
for act in wf['spec']['activities']:
    ws=work/act['name']; ws.mkdir()
    for dep in act.get('dependsOn') or []: shutil.copytree(work/dep, ws, dirs_exist_ok=True, symlinks=True)
    cmd=act['command']; env=[x for k,v in (cmd.get('environment') or {}).items() for x in ('-e',f'{k}={v}')]
    mem=act['memoryLimit'].replace('Gi','g').replace('Mi','m')
    p=subprocess.run(['docker','run','--rm','--network','host','--add-host','host.docker.internal:127.0.0.1','--memory',mem,'-v',f'{ws}:/w','-w','/w',*env,image,cmd['entrypoint'],*map(str,cmd.get('arguments') or [])],capture_output=True,text=True)
    out=(p.stderr+p.stdout).splitlines()
    print(f"--- {act['name']}: exit {p.returncode}")
    for l in out:
        if not l.startswith('{"complete"'): print('   ',l[:200])
    for e in act.get('expectedOutputs') or []:
        if not (ws/e).is_file(): print('    MISSING expected output', e); sys.exit(1)
    if p.returncode: sys.exit(1)
