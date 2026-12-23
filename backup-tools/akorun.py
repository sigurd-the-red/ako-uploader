"""Imports a workflow into a real AkôFlow server and runs it on this machine: akorun.py <file.yaml> [server]"""
import json, sys, time, urllib.request, urllib.error
API = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:18082") + "/akoflow-api"
def call(method, path, body=None, kind="application/json", ok=()):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(API + path, data=data, method=method, headers={"Content-Type": kind})
    try:
        with urllib.request.urlopen(request, timeout=60) as r: return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        if e.code in ok: return None
        sys.exit(f"{method} {path}: {e.code} {text[:600]}")
MACHINE = {"id": "pc-machine", "environmentVersionId": "pc-v1", "executionTarget": "direct", "type": "local_machine", "name": "this computer", "providerId": "local",
           "cpuCores": 4, "cpuCapacity": 4, "memoryBytes": 4 << 30, "computeSpeedup": 1, "schedulable": True, "metadata": {"localAllocation": True, "connectionId": "pc-connection"}}
RUNTIME = {"environmentVersionId": "pc-v1", "id": "pc-runtime", "name": "Docker", "driver": "local", "mode": "execution",
           "configuration": {"connectionId": "pc-connection"}, "capabilities": {"container": True, "cancellation": True, "logStreaming": True}}
BINDING = {"resourceId": "pc-machine", "runtimeId": "pc-runtime", "enabled": True}
SCOPE = {"id": "pc-scope", "name": "This computer", "networkTopologyId": "pc-network", "environmentVersionIds": ["pc-v1"]}
NETWORK = {"id": "pc-network", "name": "none", "version": 1, "executionScopeId": "pc-scope", "links": []}
if call("GET", "/environments/pc/", ok=(404, 422, 500)) is None:
    call("POST", "/environments/", {"environment": {"id": "pc", "name": "This computer", "status": "defined"},
        "version": {"id": "pc-v1", "environmentId": "pc", "version": 1, "status": "published", "networkModel": "none", "interferenceModel": "none", "costModel": "none"},
        "connections": [{"id": "pc-connection", "environmentId": "pc", "name": "This computer", "type": "local"}],
        "runtimes": [RUNTIME], "resources": [MACHINE], "resourceRuntimeBindings": [BINDING]})
    call("POST", "/execution-scopes/", SCOPE); call("POST", "/network-topologies/", NETWORK)
workflow = call("POST", "/workflow-definitions/", open(sys.argv[1], "rb").read(), "application/yaml")
version = workflow["version"]; names = {a["id"]: a["name"] for a in version["activities"]}
before = {a: [d["dependsOnActivityId"] for d in version.get("dependencies") or [] if d["activityId"] == a] for a in names}
order = []
while len(order) < len(names): order += [a for a in names if a not in order and all(b in order for b in before[a])]
run_id, plan_id = f"{workflow['id']}-run"[:120], f"{workflow['id']}-plan"[:120]
plan = {"id": plan_id, "workflowVersionId": version["id"], "executionScopeId": "pc-scope", "networkTopologyId": "pc-network", "source": "manual", "algorithm": "manual",
        "deadlineSeconds": 0, "budget": 0, "predicted": {},
        "assignments": [{"id": f"{plan_id}-{i}", "planId": plan_id, "activityId": a, "resourceId": "pc-machine", "coreId": "0", "orderOnResource": i, "priority": 0,
                         "predictedReadyAt": i, "predictedStartAt": i, "predictedFinishAt": i + 1, "predictedRuntimeSeconds": 1} for i, a in enumerate(order)]}
plan = call("POST", "/schedule-plans/", {"plan": plan, "workflow": version, "resources": [MACHINE], "executionScope": SCOPE, "networkTopology": NETWORK})
call("POST", "/execution-runs/", {"Run": {"id": run_id, "schedulePlanId": plan_id, "mode": "real", "kind": "workflow", "workflowId": workflow["id"], "workflowVersionId": version["id"]},
     "Plan": plan, "Workflow": version, "Resources": [MACHINE], "ExecutionScope": SCOPE, "Runtimes": [RUNTIME], "RuntimeBindings": [BINDING], "NetworkTopology": NETWORK})
end = time.time() + 100
while time.time() < end:
    projection = call("GET", f"/execution-runs/{run_id}/")
    if projection["run"]["status"] in ("completed", "failed", "cancelled"): break
    time.sleep(1)
run = projection["run"]
print(f"##### {workflow['name']}: {run['status']} ({run.get('completedActivityCount')}/{run.get('activityCount')}) {run.get('failureReason') or ''}")
json.dump(projection, open(f"{run_id}.json", "w"))
for task in projection.get("tasks") or projection.get("taskExecutions") or projection.get("activities") or []:
    print("---", names.get(task.get("activityId"), task.get("activityId")), task.get("status"), task.get("exitCode"), (task.get("failureReason") or task.get("failure") or "")[:300])
sys.exit(run["status"] != "completed")
