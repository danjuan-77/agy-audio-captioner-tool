import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from unittest.mock import patch

import run

ROOT = Path(__file__).resolve().parents[1]
FAKE_AGY = """
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["usage", "--json"]:
    assert os.environ.get("FAKE_QUOTA_REPORT"), "unexpected usage query"
    with open(os.environ["FAKE_CALLS"], "a") as log:
        log.write('{"usage": true}\\n')
    if os.environ["FAKE_QUOTA_REPORT"] == "unavailable":
        sys.exit(1)
    print(os.environ["FAKE_QUOTA_REPORT"])
    sys.exit(0)
records = json.loads(args[args.index("-p") + 1].split("Audio inputs (JSON):\\n", 1)[1])
settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
assert settings["allowNonWorkspaceAccess"] is False
assert settings["permissions"]["allow"] == [f"read_file({row['path']})" for row in records]
assert Path(".agents/agents/lean-read.md").is_file()
assert (Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token-unified-session").stat().st_size == 0
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(json.dumps({"size": len(records), "home": str(Path.home())}) + "\\n")

quota_report = os.environ.get("FAKE_QUOTA_REPORT")
quota_request = any(row["prompt"] == "quota" for row in records) and (
    os.environ.get("FAKE_SINGLE_QUOTA") != "1" or len(records) == 1
)
if quota_report and quota_request and not any(
    '"usage"' in line for line in Path(os.environ["FAKE_CALLS"]).read_text().splitlines()
):
    if os.environ.get("FAKE_QUOTA_PAIR") == "1":
        for _ in range(200):
            if len(Path(os.environ["FAKE_CALLS"]).read_text().splitlines()) >= 2:
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("the other in-flight request did not start")
    result = {"status": "ERROR", "error": "Individual quota reached"}
elif os.environ.get("FAKE_AUTH_FAILURE") == "1" and any(row["prompt"] == "stop" for row in records):
    result = {"status": "ERROR", "error": "authentication failed"}
else:
    rows = [
        {"id": row["id"], "text": "", "caption": row["prompt"]}
        for row in reversed(records)
    ]
    if os.environ.get("FAKE_MISSING_ID") == "1" and len(rows) > 1:
        rows.pop()
    for row in records:
        path = Path(row["path"])
        assert path.name == row["id"] + ".wav"
        assert path.is_file()
    result = {"status": "SUCCESS", "response": json.dumps({"results": rows})}
print(json.dumps({"event": "result", "result": result}))
"""


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.input = self.root / "input.jsonl"
        self.output = self.root / "output.jsonl"
        self.calls = self.root / "calls.jsonl"
        self.home = self.root / "login"
        auth = self.home / run.AUTH_DIR
        auth.mkdir(parents=True)
        (auth / run.TOKEN_FILES[0]).write_text("test fixture", encoding="utf-8")
        (auth / "antigravity-oauth-token-unified-session").touch()
        fake = self.root / "agy"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_AGY, encoding="utf-8")
        fake.chmod(0o755)
        (self.root / "source-data.wav").write_bytes(b"test fixture")
        self.env = {
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "FAKE_CALLS": str(self.calls),
        }

    def write_input(self, prompts):
        with self.input.open("w", encoding="utf-8") as stream:
            for index, prompt in enumerate(prompts):
                row = {"id": f"clip-{index}", "audio_path": "source-data.wav", "prompt": prompt}
                stream.write(json.dumps(row) + "\n")

    def cli(self, *args, **env):
        command = [
            sys.executable, str(ROOT / "run.py"), "--input", str(self.input),
            "--output", str(self.output), "--schema", str(ROOT / "examples/audio-caption/schema.json"),
            "--agy-home", str(self.home), "--workers", "1", *args,
        ]
        return subprocess.run(command, env={**os.environ, **self.env, **env}, capture_output=True, text=True)

    def read_rows(self, path):
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def quota_report(self, *, five_hour: float, weekly: float):
        reset = datetime.now(timezone.utc) + timedelta(minutes=5)
        return json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "remaining_fraction": five_hour, "reset_time": reset.isoformat().replace("+00:00", "Z")},
            {"id": "gemini-weekly", "remaining_fraction": weekly, "reset_time": reset.isoformat().replace("+00:00", "Z")},
        ]}]}}})

    def test_five_hour_quota_pauses_parallel_requests_and_retries(self):
        self.write_input(["quota", "quota", "third"])
        args = [
            "run.py", "--input", str(self.input), "--output", str(self.output),
            "--schema", str(ROOT / "examples/audio-caption/schema.json"), "--agy-home", str(self.home),
            "--workers", "2", "--pack-size", "1",
        ]
        environment = {
            **self.env, "FAKE_QUOTA_REPORT": self.quota_report(five_hour=0, weekly=0.5), "FAKE_QUOTA_PAIR": "1",
        }
        with patch.dict(os.environ, environment), patch.object(sys, "argv", args), patch.object(run.time, "sleep") as sleep:
            self.assertEqual(run.main(), 0)
        sleep.assert_called_once()
        self.assertGreater(sleep.call_args.args[0], 290)
        calls = self.read_rows(self.calls)
        self.assertEqual([i for i, row in enumerate(calls) if row.get("usage")], [2])
        results = self.read_rows(self.output)
        self.assertEqual({row["id"] for row in results}, {"clip-0", "clip-1", "clip-2"})
        self.assertEqual([row["status"] for row in results], ["ok"] * 3)

    def test_weekly_quota_exits_with_progress_even_when_five_hour_is_empty(self):
        self.write_input(["first", "quota", "third"])
        completed = self.cli("--pack-size", "1", FAKE_QUOTA_REPORT=self.quota_report(five_hour=0, weekly=0))
        self.assertEqual(completed.returncode, 75, completed.stderr)
        self.assertIn("weekly", completed.stderr)
        self.assertEqual([row.get("size") for row in self.read_rows(self.calls)], [1, 1, None])
        self.assertEqual([row["id"] for row in self.read_rows(self.output)], ["clip-0"])
        self.assertEqual(self.cli().returncode, 0)
        self.assertEqual(len(self.read_rows(self.output)), 3)

    def test_usage_unavailable_stops_without_retrying_or_marking_failures(self):
        self.write_input(["quota", "second"])
        completed = self.cli("--pack-size", "1", FAKE_QUOTA_REPORT="unavailable")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("usage", completed.stderr)
        self.assertEqual([row.get("size") for row in self.read_rows(self.calls)], [1, None])
        self.assertEqual(self.read_rows(self.output), [])

    def test_quota_after_pack_split_only_retries_pending_ids(self):
        self.write_input(["first", "quota", "third"])
        args = [
            "run.py", "--input", str(self.input), "--output", str(self.output),
            "--schema", str(ROOT / "examples/audio-caption/schema.json"), "--agy-home", str(self.home),
            "--workers", "1",
        ]
        environment = {
            **self.env, "FAKE_QUOTA_REPORT": self.quota_report(five_hour=0, weekly=0.5),
            "FAKE_MISSING_ID": "1", "FAKE_SINGLE_QUOTA": "1",
        }
        with patch.dict(os.environ, environment), patch.object(sys, "argv", args), patch.object(run.time, "sleep") as sleep:
            self.assertEqual(run.main(), 0)
        sleep.assert_called_once()
        self.assertEqual([row.get("size") for row in self.read_rows(self.calls)], [3, 1, 1, None, 1, 1])
        self.assertEqual([row["id"] for row in self.read_rows(self.output)], ["clip-0", "clip-1", "clip-2"])

    def test_batch_and_resume_repair(self):
        self.write_input(["first", "second", "third"])
        self.assertEqual(self.cli("--limit", "2").returncode, 0)
        with self.output.open("ab") as stream:
            stream.write(b'{"id":')
        self.assertEqual(self.cli().returncode, 0)
        self.assertEqual(self.cli().returncode, 0)
        rows = self.read_rows(self.output)
        self.assertEqual([row["result"]["caption"] for row in rows], ["first", "second", "third"])
        self.assertEqual([row["size"] for row in self.read_rows(self.calls)], [2, 1])

    def test_missing_id_retries_single_samples(self):
        self.write_input(["first", "second"])
        completed = self.cli(FAKE_MISSING_ID="1")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual([row["size"] for row in self.read_rows(self.calls)], [2, 1, 1])
        self.assertEqual(len(self.read_rows(self.output)), 2)

    def test_auth_failure_stops_new_requests_and_resumes(self):
        self.write_input(["first", "stop", "third"])
        completed = self.cli("--pack-size", "1", FAKE_AUTH_FAILURE="1")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("authentication", completed.stderr)
        self.assertEqual(len(self.read_rows(self.calls)), 2)
        self.assertEqual([row["id"] for row in self.read_rows(self.output)], ["clip-0"])
        self.assertEqual(self.cli("--pack-size", "1").returncode, 0)
        self.assertEqual(len(self.read_rows(self.output)), 3)

    def test_each_batch_has_fresh_state_and_cleans_up(self):
        self.write_input(["first", "second", "third"])
        args = [
            "run.py", "--input", str(self.input), "--output", str(self.output),
            "--schema", str(ROOT / "examples/audio-caption/schema.json"), "--agy-home", str(self.home),
        ]
        with patch.dict(os.environ, self.env), patch.object(sys, "argv", args), patch.object(run, "BATCH_SIZE", 2):
            self.assertEqual(run.main(), 0)
        homes = [Path(row["home"]) for row in self.read_rows(self.calls)]
        self.assertEqual(len(set(homes)), 2)
        self.assertTrue(all(not home.parent.exists() for home in homes))

    def test_dry_run_does_not_start_agy_or_create_output(self):
        self.write_input(["first", "second"])
        completed = self.cli("--dry-run")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout)["pending"], 2)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.output.exists())
