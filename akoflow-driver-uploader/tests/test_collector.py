"""The shell script that dev/collect-test-report.ps1 runs inside the Silo image.

The image has sh and mcli but no sed, grep, awk or find, so the first version of the script listed
and downloaded nothing, silently. Here it runs with a PATH that holds only a stand-in mcli, whose
answers were copied from the real one (RELEASE.2026-12-16T00-00-00Z)."""
import subprocess
from pathlib import Path

import pytest

COLLECTOR = Path(__file__).resolve().parent.parent / "dev" / "collect-test-report.ps1"
MCLI = r"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$*" in "$FAIL"*) echo "mcli: <ERROR> stand-in failure" >&2; exit 1 ;; esac
case "$*" in
  "ls local") echo "[2026-12-21 09:57:52 UTC]     0B test-bucket/" ;;
  "ls --json local") echo '{"status":"success","type":"folder","size":0,"key":"test-bucket/","url":"http://silo:9000/"}' ;;
  "ls --recursive --json local"*) echo '{"status":"success","type":"file","size":65,"key":"test-bucket/output/metrics.json"}' ;;
  "du --json local") echo "$USAGE" ;;
esac
"""


def usage(size):
    return '{"prefix":"","size":%s,"objects":16,"status":"success","isVersions":false}' % size


@pytest.fixture
def collect(tmp_path):
    out, tools, calls = tmp_path / "out", tmp_path / "bin", tmp_path / "calls.txt"
    out.mkdir()
    tools.mkdir()
    (tools / "mcli").write_text(MCLI)
    (tools / "mcli").chmod(0o755)
    text = COLLECTOR.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    script = text.split("$siloScript = @'\n", 1)[1].split("\n'@", 1)[0].replace("/out/", f"{out}/")

    def run(usage_json, fail="(nothing)"):
        env = {"PATH": str(tools), "CALLS": str(calls), "USAGE": usage_json, "FAIL": fail,
               "MINIO_ROOT_USER": "u", "MINIO_ROOT_PASSWORD": "p"}
        result = subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, text=True)
        downloads = [c for c in calls.read_text().splitlines() if c.startswith("mirror")]
        return result, downloads, out

    return run


def test_silo_objects_are_listed_and_downloaded(collect):
    result, downloads, out = collect(usage(83042))
    assert (result.returncode, result.stderr) == (0, "")
    assert "test-bucket/" in (out / "silo-buckets.txt").read_text()
    assert "output/metrics.json" in (out / "silo-objects.jsonl").read_text()
    assert downloads == [f"mirror --quiet local {out}/silo-objects"]


def test_silo_above_the_limit_is_listed_but_not_downloaded(collect):
    result, downloads, out = collect(usage(524288001))
    assert result.returncode == 0 and downloads == []
    assert (out / "silo-objects.jsonl").read_text()
    assert "524288001 bytes" in (out / "silo-objects-skipped.txt").read_text()


@pytest.mark.parametrize("command", ["alias set", "ls local", "ls --recursive", "du", "mirror"])
def test_a_failing_silo_command_is_reported(collect, command):
    result, _, _ = collect(usage(83042), fail=command)
    assert result.returncode != 0


@pytest.mark.parametrize("answer", ["", "{}", '{"size":null}', '{"status":"error"}'])
def test_an_unknown_size_is_an_error_not_zero(collect, answer):
    result, downloads, _ = collect(answer)
    assert result.returncode != 0 and downloads == []
