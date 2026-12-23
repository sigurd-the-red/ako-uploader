import json, sys, urllib.request, urllib.error, collections
from concurrent.futures import ThreadPoolExecutor
SERVER = sys.argv[1]
def post(text):
    request = urllib.request.Request(SERVER + "/akoflow-api/workflow-definitions/", data=text.encode("utf-8", "surrogatepass"), headers={"Content-Type": "application/yaml"})
    try:
        with urllib.request.urlopen(request, timeout=60) as r: return 201, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
def check(c):
    code, body = post(c["text"])
    if code == 409: return "name exists (not compared)", None, None
    theirs = code == 201
    if c.get("crash"): return "CRASH", c, body
    ours = not c["problems"]
    if ours != theirs: return ("we accept, AkôFlow refuses" if ours else "we refuse, AkôFlow accepts"), c, body
    if code == 201:
        deps = collections.Counter(d["activityId"] for d in body["version"].get("dependencies") or [])
        got = [[a["name"], a["resources"]["cpu"], a["resources"]["memoryBytes"], a["command"].get("entrypoint", ""), a["command"].get("environment") or {}, deps[a["id"]]] for a in body["version"]["activities"] or []]
        if got != c["activities"] or (body["name"], body["id"]) != (c["name"], c["id"]): return "read differently", c, [g for g, o in zip(got, c["activities"]) if g != o][:2] or [body["name"], c["name"], len(got), len(c["activities"])]
    return ("both accept" if ours else "both refuse"), None, None
cases = [c for f in sys.argv[2:] for c in json.load(open(f))]
with ThreadPoolExecutor(8) as pool: results = list(pool.map(check, cases))
print(collections.Counter(r[0] for r in results))
seen = collections.Counter()
for kind, c, body in results:
    if c is None: continue
    key = (kind, str(body.get("error", body))[:60] if isinstance(body, dict) else "", str((c["problems"] or [c.get("crash")])[:1])[:60])
    seen[key] += 1
    if seen[key] == 1 and len(seen) <= 14:
        print("---", kind, "| ours:", (c["problems"] or [c.get("crash")])[:2], "| theirs:", str(body.get("error") or body.get("message") or "imported" if isinstance(body, dict) else body)[:200])
        import difflib; json.dump(c["text"], open(f"diff-{len(seen)}.json", "w"))
for k, n in seen.most_common(20): print(n, k)
