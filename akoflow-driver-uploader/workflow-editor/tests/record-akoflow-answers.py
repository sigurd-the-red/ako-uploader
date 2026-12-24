"""Record what a real AkôFlow server answers to the workflows in akoflow-cases.yaml.

    python record-akoflow-answers.py http://127.0.0.1:8080 > akoflow-answers.json

The editor must accept and refuse exactly the same workflows (tests/workflow.test.js compares them
with these answers). Record again when AkôFlow changes its rules. Use a server you can throw away:
every accepted case is imported into it.
"""
import json
import pathlib
import sys
import urllib.error
import urllib.request

import yaml

here = pathlib.Path(__file__).parent
server = sys.argv[1].rstrip("/")
answers = {}
cases = yaml.safe_load((here / "akoflow-cases.yaml").read_text(encoding="utf-8"))
# akoflow-scalars.txt: each line is tried as the value of spec.namespace
for number, scalar in enumerate((here / "akoflow-scalars.txt").read_text(encoding="utf-8").splitlines()):
    cases[f"scalar {scalar}"] = (f"name: scalar-{number}\nspec:\n  namespace: {scalar}\n  image: alpine\n"
                                 "  activities: [{name: a, run: ls}]\n")
for name, text in cases.items():
    text = text.replace("␍", "\r").replace("␉", "\t").replace("␀BOM", "\ufeff")
    request = urllib.request.Request(f"{server}/akoflow-api/workflow-definitions/", data=text.encode("utf-8"),
                                     headers={"Content-Type": "application/yaml"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body, status = json.load(response), response.status
    except urllib.error.HTTPError as error:
        body, status = json.loads(error.read() or b"{}"), error.code
    if status == 201:
        version, names = body["version"], {}
        for activity in version.get("activities") or []:
            names[activity["id"]] = activity["name"]
        answers[name] = {"accepted": True, "id": body["id"], "name": body["name"], "namespace": body["namespace"],
                         "activities": [{"id": a["id"], "name": a["name"], "cpu": a["resources"]["cpu"],
                                         "memoryBytes": a["resources"]["memoryBytes"],
                                         "entrypoint": a["command"].get("entrypoint", ""),
                                         "environment": a["command"].get("environment") or {}}
                                        for a in version.get("activities") or []],
                         "dependencies": sorted([names[d["dependsOnActivityId"]], names[d["activityId"]]]
                                                for d in version.get("dependencies") or [])}
    else:
        answers[name] = {"accepted": False, "status": status,
                         "error": body.get("message") or body.get("error") or json.dumps(body)}
json.dump(answers, sys.stdout, ensure_ascii=False, indent=1, sort_keys=True)
print()
