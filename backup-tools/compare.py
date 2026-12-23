"""Imports every generated workflow into the real AkôFlow server and compares what it stored."""
import json, sys, urllib.request, urllib.error, collections
from concurrent.futures import ThreadPoolExecutor
SERVER = sys.argv[1]
cases = [c for c in json.load(open(sys.argv[2])) if "text" in c and "id" in c]
def post(case):
    request = urllib.request.Request(SERVER + "/akoflow-api/workflow-definitions/", data=case["text"].encode("utf-8"), headers={"Content-Type": "application/yaml"})
    try:
        with urllib.request.urlopen(request, timeout=60) as r: return json.load(r)
    except urllib.error.HTTPError as e: return {"refused": e.code, "body": e.read().decode()[:300]}
def check(case):
    got = post(case)
    if "refused" in got: return case["label"], "refused", got
    acts = {a["id"]: a for a in got["version"]["activities"]}
    wrong = []
    if (got["id"], got["name"]) != (case["id"], case["name"]): wrong.append(("name", got["name"], case["name"]))
    if list(acts) != [a["id"] for a in case["activities"]]: wrong.append(("ids", list(acts)))
    for a in case["activities"]:
        s = acts.get(a["id"], {}); cmd = s.get("command") or {}
        for key, theirs in (("name", s.get("name")), ("entrypoint", cmd.get("entrypoint")), ("environment", cmd.get("environment") or {}), ("arguments", cmd.get("arguments") or [])):
            if theirs != a[key]: wrong.append((a["name"], key, theirs, a[key]))
    return case["label"], "different" if wrong else "same", wrong[:3]
print("first answer:", json.dumps(post(cases[0]))[:900])
with ThreadPoolExecutor(4) as pool: results = list(pool.map(check, cases[1:]))
print(collections.Counter(r[1] for r in results))
for r in [r for r in results if r[1] != "same"][:8]: print(json.dumps(r, ensure_ascii=False)[:700])
