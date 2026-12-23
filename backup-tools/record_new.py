"""Records the answers of the real server for cases that have none yet."""
import json, subprocess, sys, pathlib, tempfile, shutil, yaml
here=pathlib.Path("tests"); answers=json.loads((here/"akoflow-answers.json").read_text())
cases={k:v for k,v in yaml.safe_load((here/"akoflow-cases.yaml").read_text(encoding="utf-8")).items() if k not in answers}
with tempfile.TemporaryDirectory() as d:
    d=pathlib.Path(d); shutil.copy(here/"record-akoflow-answers.py", d)
    (d/"akoflow-cases.yaml").write_text(yaml.safe_dump(cases)); (d/"akoflow-scalars.txt").write_text("")
    new=json.loads(subprocess.run([sys.executable, str(d/"record-akoflow-answers.py"), "http://127.0.0.1:18081"],capture_output=True,text=True,check=True).stdout)
for k,v in new.items(): print(k, "->", "accepted" if v["accepted"] else "refused: "+v["error"][:90], json.dumps(v["activities"][0]["environment"]) if v["accepted"] and v["activities"][0]["environment"] else "")
answers.update(new); (here/"akoflow-answers.json").write_text(json.dumps(answers, ensure_ascii=False, indent=1, sort_keys=True)+"\n")
