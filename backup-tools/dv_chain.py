# Two Dataverse uploads in one run (checkpoint, then final) against the project's mock Dataverse, copying the workspace like AkôFlow does.
import json, os, shutil, subprocess, sys, tempfile, pathlib
root = "/home/user/akoflow-handoff/akoflow-driver-uploader"
sys.path[:0] = [root, root + "/tests"]
from mock_dataverse import API_TOKEN, MockDataverse
def config(name, title, state_dir=None, publish=False):
    c = {"destination": {"driver": "dataverse", "base_url": URL, "publish": publish,
         "create_dataset": {"dataverse": "root", "title": title, "authors": [{"name": "Silva, Ana", "affiliation": "UFF"}],
                            "contacts": [{"name": "Silva, Ana", "email": "ana@example.org"}], "description": "test"}},
         "selection": {"include": ["output/**"]}, "provenance": {"workflow_id": "wf", "activity_name": name, "manifest": f"{name}.json"}}
    if state_dir: c["transfer"] = {"state_dir": state_dir}
    return json.dumps(c)
def upload(ws, cfg, **env):
    p = subprocess.run([sys.executable, "-m", "akoflow_upload"], cwd=ws, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": root, "PYTHONDONTWRITEBYTECODE": "1", "DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": cfg, **env})
    print("   exit", p.returncode); [print("   |", l[:230]) for l in p.stderr.splitlines() if any(k in l for k in ("dataset", "conflict", "ERROR", "WARN", "uploaded", "Summary", "Traceback", "Error"))]
for label, dirs, titles, publish in (("same title, default state_dir", (None, None), ("Results", "Results"), False),
                            ("different titles, default state_dir", (None, None), ("Checkpoint", "Results"), False),
                            ("same title, own state_dir per upload", ("s/a", "s/b"), ("Results", "Results"), False),
                            ("same title, first one published", (None, None), ("Results", "Results"), True)):
    mock = MockDataverse(); URL = mock.start(); base = pathlib.Path(tempfile.mkdtemp(dir=os.getcwd()))
    print("==", label); a = base / "checkpoint"; (a / "output").mkdir(parents=True); (a / "output/a.csv").write_text("a\n")
    upload(a, config("checkpoint", titles[0], dirs[0], publish))
    b = base / "final"; shutil.copytree(a, b); (b / "output/a.csv").write_text("a changed later\n"); (b / "output/b.csv").write_text("b\n")
    upload(b, config("final", titles[1], dirs[1]))
    print("   datasets:", {d["meta"]["datasetVersion"]["metadataBlocks"]["citation"]["fields"][0]["value"] + " " + pid[-4:]: sorted((f.get("directoryLabel") or "") + "/" + f["label"] for f in d["files"]) for pid, d in mock.datasets.items()})
    mock.stop()
# the DATAVERSE_PUBLISH environment variable against publish: false in the config
mock = MockDataverse(); URL = mock.start(); w = pathlib.Path(tempfile.mkdtemp(dir=os.getcwd())); (w / "output").mkdir(); (w / "output/x.csv").write_text("x\n")
print("== publish: false in the config, DATAVERSE_PUBLISH=true in the environment"); upload(w, config("p", "P"), DATAVERSE_PUBLISH="true"); print("   published:", [d["published"] for d in mock.datasets.values()]); mock.stop()
