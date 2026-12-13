import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Iterator

from jsonschema import Draft202012Validator, SchemaError

AGENT = Path(__file__).with_name("lean-read.md")
AUTH_DIR = Path(".gemini/antigravity-cli")
TOKEN_FILES = (
    "antigravity-oauth-token",
    "antigravity-oauth-token-unified",
)
PROFILE_FILES = (
    AUTH_DIR / "antigravity-oauth-token-unified-session",
    Path(".config/antigravity/credential-user-scope"),
    Path(".gemini/config/projects/default-cli-project.json"),
    AUTH_DIR / "cache/default_project_id.txt",
    AUTH_DIR / "installation_id",
)
BATCH_SIZE = 5000
PROGRESS_INTERVAL = 30
USAGE_TIMEOUT = 30
QUOTA_RESET_GRACE = 180
WEEKLY_QUOTA_EXIT = 75


class PackError(Exception):
    pass


class StopRun(Exception):
    pass


class QuotaRejected(Exception):
    pass


class WeeklyQuotaExhausted(StopRun):
    pass


@dataclass(frozen=True)
class Sample:
    id: str
    audio_path: Path
    prompt: str


def positive(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return count


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Label audio from a JSONL manifest using AGY.")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--schema", type=Path, required=True)
    parser.add_argument("--model", default="gemini-4-neon-low")
    parser.add_argument("--pack-size", type=positive, default=5)
    parser.add_argument("--workers", type=positive, default=8)
    parser.add_argument("--timeout", type=positive, default=300)
    parser.add_argument("--limit", type=positive, help="maximum number of pending samples to run")
    parser.add_argument("--agy-home", type=Path, default=Path.home(), help="home containing AGY file-based login")
    parser.add_argument("--dry-run", action="store_true", help="report pending IDs without calling AGY")
    return parser.parse_args()


def read_samples(path: Path) -> list[Sample]:
    seen = set()
    samples = []
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            row = json.loads(line)
            if not isinstance(row, dict) or any(
                not isinstance(row.get(key), str) or not row[key].strip()
                for key in ("id", "audio_path", "prompt")
            ):
                raise ValueError(f"input line {number}: expected id, audio_path and prompt strings")
            if row["id"] in seen:
                raise ValueError(f"input line {number}: duplicate id {row['id']!r}")
            seen.add(row["id"])
            samples.append(Sample(row["id"], path.parent / row["audio_path"], row["prompt"]))
    return samples


def read_successes(path: Path) -> tuple[set[str], int | None]:
    successes = set()
    if not path.exists():
        return successes, None
    with path.open("rb") as stream:
        while line := stream.readline():
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                if line.endswith(b"\n"):
                    raise ValueError(f"invalid JSONL record in {path} at byte {stream.tell() - len(line)}") from None
                return successes, stream.tell() - len(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row.get("status") not in {"ok", "failed"}:
                raise ValueError(f"invalid result record in {path} at byte {stream.tell() - len(line)}")
            if row["status"] == "ok":
                if not isinstance(row.get("result"), dict) or row["id"] in successes:
                    raise ValueError(f"invalid or duplicate success in {path} for {row['id']!r}")
                successes.add(row["id"])
    return successes, None


@contextmanager
def output_lock(path: Path) -> Iterator[None]:
    with path.with_name(path.name + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another runner is writing {path}") from error
        yield


def copy_login(source: Path, target: Path) -> bool:
    tokens = tuple(AUTH_DIR / name for name in TOKEN_FILES)
    for relative in (*tokens, *PROFILE_FILES):
        path = source / relative
        # AGY uses an empty unified-session file as part of a valid profile.
        if path.is_file():
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(path, destination)
            destination.chmod(0o600)
    return any((target / token).is_file() and (target / token).stat().st_size for token in tokens)


def agy_env(home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
    }


def result_event(stdout: str) -> dict | None:
    result = None
    for line in stdout.splitlines():
        if line.lstrip().startswith("{"):
            event = json.loads(line)
            if event.get("event") == "result":
                result = event["result"]
    return result


def stop_reason(message: str) -> str | None:
    known = {
        "quota": ("resource_exhausted", "quota reached", "quota exceeded", "quota exhausted", "too many requests", "rate limit", "429"),
        "authentication": ("authentication", "unauthenticated", "sign in", "sign-in", "log in", "login required", "not logged in", "oauth"),
        "agent": ("unknown agent", "no custom agents", "agent not found"),
        "configuration": ("unknown flag", "unknown option", "model not found", "unknown model", "unsupported model"),
    }
    lower = message.lower()
    for reason, markers in known.items():
        if any(marker in lower for marker in markers):
            return reason
    return None


def quota_reset(bucket: dict) -> float:
    reset = datetime.fromisoformat(bucket["reset_time"].replace("Z", "+00:00"))
    if reset.utcoffset() is None:
        raise ValueError("missing reset time zone")
    return reset.timestamp()


def wait_for_quota(runner: Path, env: dict[str, str]) -> None:
    try:
        usage = subprocess.run(
            ["agy", "usage", "--json"], cwd=runner, env=env, capture_output=True, text=True,
            timeout=USAGE_TIMEOUT, check=True,
        )
        groups = json.loads(usage.stdout)["command"]["data"]["groups"]
        gemini = [group for group in groups if group["name"] == "Gemini Models"]
        if len(gemini) != 1:
            raise ValueError("expected one Gemini Models group")
        buckets = {bucket["id"]: bucket for bucket in gemini[0]["buckets"]}
        weekly = buckets["gemini-weekly"]
        weekly_left = weekly["remaining_fraction"]
        if type(weekly_left) not in (int, float) or not 0 <= weekly_left <= 1:
            raise ValueError("invalid weekly remaining fraction")
        if weekly_left == 0:
            try:
                reset = datetime.fromtimestamp(quota_reset(weekly)).astimezone().isoformat(timespec="seconds")
                when = f" after {reset}"
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                when = " when the weekly quota resets"
            raise WeeklyQuotaExhausted(f"AGY weekly quota exhausted. Progress saved; rerun the same command{when}.")

        five_hour = buckets["gemini-5h"]
        five_hour_left = five_hour["remaining_fraction"]
        if type(five_hour_left) not in (int, float) or not 0 <= five_hour_left <= 1:
            raise ValueError("invalid five-hour remaining fraction")
        if five_hour_left > 0:
            raise StopRun("AGY rejected a request but usage shows quota left. Progress saved; rerun once AGY is available.")
        resume_at = quota_reset(five_hour) + QUOTA_RESET_GRACE
        resume = datetime.fromtimestamp(resume_at).astimezone().isoformat(timespec="seconds")
    except (OSError, subprocess.SubprocessError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise StopRun("Could not read AGY usage or the quota reset time. Progress saved; rerun once usage is available.") from None

    delay = resume_at - time.time()
    if delay <= 0:
        raise StopRun("AGY still reports an exhausted five-hour quota after its reset. Progress saved; rerun once quota is available.")
    print(f"AGY five-hour quota exhausted. Queue paused until {resume} (reset + 3 minutes).", file=sys.stderr, flush=True)
    time.sleep(delay)
    print("AGY quota wait ended; resuming pending requests.", file=sys.stderr)


def parse_pack(response: str, expected: set[str], validator: Draft202012Validator) -> dict:
    payload = json.loads(response)
    error = next(validator.iter_errors(payload), None)
    if error is not None:
        raise PackError(f"reply fails schema validation ({error.validator})")
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise PackError("reply must contain a results array")
    items = payload["results"]
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in items):
        raise PackError("every result must contain a string ID")
    by_id = {item["id"]: {key: value for key, value in item.items() if key != "id"} for item in items}
    if len(by_id) != len(items) or set(by_id) != expected:
        raise PackError("reply IDs do not match the pack")
    return by_id


def call_pack(
    samples: list[Sample], args: argparse.Namespace, runner: Path, env: dict[str, str],
    schema_path: Path, validator: Draft202012Validator,
) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="pack-", dir=runner) as pack_dir:
        folder = Path(pack_dir)
        inputs = []
        for index, sample in enumerate(samples, 1):
            identifier = f"c{index}"
            extension = sample.audio_path.suffix.lower()
            audio = folder / (identifier + extension)
            shutil.copyfile(sample.audio_path, audio)
            inputs.append({"id": identifier, "path": str(audio), "prompt": sample.prompt})
        settings = folder / "settings.json"
        settings.write_text(json.dumps({
            "allowNonWorkspaceAccess": False,
            "disableSlashCommands": True,
            "permissions": {"allow": [f"read_file({item['path']})" for item in inputs]},
        }), encoding="utf-8")
        prompt = (
            "For each input, call read_file on its exact path, then apply that item's prompt to that audio only. "
            "If a read fails, report the failure instead of inventing an annotation. "
            "Return one JSON object with a results array and exactly one item per input id. "
            "Use the supplied IDs and the output schema.\nAudio inputs (JSON):\n"
            + json.dumps(inputs, ensure_ascii=False)
        )
        command = [
            "agy", "--agent", "lean-read", "--model", args.model,
            "--settings", str(settings), "--json-schema", str(schema_path),
            "--output-format", "stream-json", "--disable-slash-commands",
            "--print-timeout", f"{args.timeout}s", "-p", prompt,
        ]
        try:
            done = subprocess.run(command, cwd=runner, env=env, capture_output=True, text=True, timeout=args.timeout + 20)
        except subprocess.TimeoutExpired:
            raise PackError(f"AGY timed out after {args.timeout}s") from None
        try:
            event = result_event(done.stdout)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise PackError("invalid AGY event stream") from None
        if done.returncode or not isinstance(event, dict) or event.get("status") != "SUCCESS":
            message = str((event or {}).get("error", "")) if isinstance(event, dict) else ""
            reason = stop_reason(message + "\n" + done.stderr)
            if reason == "quota":
                raise QuotaRejected
            if reason:
                raise StopRun(f"AGY stopped for {reason}. Resolve it and rerun the same command.")
            if "content safety" in message.lower() or "blocked by" in message.lower():
                raise PackError("AGY rejected the content")
            raise PackError(f"AGY did not return a successful result (exit {done.returncode})")
        try:
            results = parse_pack(event["response"], {item["id"] for item in inputs}, validator)
        except (ValueError, TypeError, KeyError):
            raise PackError("AGY result is not a single JSON object with the expected fields") from None
        return [
            {"id": sample.id, "status": "ok", "result": results[item["id"]]}
            for sample, item in zip(samples, inputs)
        ]


def label_batch(
    batch: list[Sample], args: argparse.Namespace, output: BinaryIO, login: Path, validator: Draft202012Validator,
) -> tuple[int, int]:
    stopped = threading.Event()
    quota_hit = threading.Event()
    stop_errors = []
    write_lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}
    last_progress = time.monotonic()

    def save(rows: list[dict]) -> None:
        nonlocal last_progress
        with write_lock:
            output.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode())
            output.flush()
            for row in rows:
                counts[row["status"]] += 1
            now = time.monotonic()
            if now - last_progress >= PROGRESS_INTERVAL:
                print(f"Batch: {counts['ok']} labeled, {counts['failed']} failed / {len(batch)}", file=sys.stderr)
                last_progress = now

    with tempfile.TemporaryDirectory(prefix="agy-caption-batch-", dir="/tmp") as directory:
        batch_root = Path(directory).resolve()
        home = batch_root / "home"
        copy_login(login, home)
        env = agy_env(home)
        runner = batch_root / "runner"
        runner.mkdir()
        subprocess.run(["git", "init", "-q", "--template=", str(runner)], env=env, check=True, capture_output=True)
        agent_dir = runner / ".agents/agents"
        agent_dir.mkdir(parents=True)
        shutil.copyfile(AGENT, agent_dir / AGENT.name)
        schema_path = runner / "schema.json"
        schema_path.write_text(json.dumps(validator.schema), encoding="utf-8")

        def worker(pack: list[Sample]) -> list[list[Sample]]:
            if stopped.is_set():
                return []
            if quota_hit.is_set():
                return [pack]
            try:
                save(call_pack(pack, args, runner, env, schema_path, validator))
            except QuotaRejected:
                quota_hit.set()
                return [pack]
            except (StopRun, OSError, UnicodeError) as error:
                with write_lock:
                    stop_errors.append(error)
                    stopped.set()
            except PackError as error:
                if len(pack) == 1:
                    save([{"id": pack[0].id, "status": "failed", "error": str(error)}])
                    return []
                print(f"Pack of {len(pack)} failed ({error}); trying singles", file=sys.stderr)
                return [deferred for sample in pack for deferred in worker([sample])]
            return []

        packs = deque(batch[i:i + args.pack_size] for i in range(0, len(batch), args.pack_size))
        deferred = []
        try:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                active = set()
                try:
                    while packs or active or quota_hit.is_set():
                        if not active:
                            if stopped.is_set():
                                break
                            if quota_hit.is_set():
                                wait_for_quota(runner, env)
                                packs.extendleft(reversed(deferred))
                                deferred.clear()
                                quota_hit.clear()
                        while packs and len(active) < args.workers and not stopped.is_set() and not quota_hit.is_set():
                            active.add(pool.submit(worker, packs.popleft()))
                        done, active = wait(active, return_when=FIRST_COMPLETED)
                        for future in done:
                            deferred.extend(future.result())
                except StopRun as error:
                    stop_errors.append(error)
                except (KeyboardInterrupt, Exception):
                    stopped.set()
                    raise
                finally:
                    print(f"Batch: {counts['ok']} labeled, {counts['failed']} failed / {len(batch)}", file=sys.stderr)
        finally:
            copy_login(home, login)
    print("AGY batch state cleared", file=sys.stderr)
    if stop_errors:
        raise stop_errors[0]
    return counts["ok"], counts["failed"]


def run(args: argparse.Namespace) -> int:
    source = args.input.resolve()
    schema_path = args.schema.resolve()
    output_path = args.output.resolve()
    if output_path in {source, schema_path}:
        raise ValueError("output must differ from the input and schema")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    if not isinstance(schema, dict) or not isinstance(schema.get("properties", {}).get("results"), dict):
        raise ValueError("schema must define properties.results as an array of result objects with an id field")
    validator = Draft202012Validator(schema)
    samples = read_samples(source)

    def pending() -> tuple[list[Sample], int | None]:
        successes, truncate_at = read_successes(output_path)
        rows = [sample for sample in samples if sample.id not in successes]
        selected = rows[:args.limit]
        print(json.dumps({"input": len(samples), "pending": len(rows), "selected": len(selected)}), flush=True)
        return selected, truncate_at

    if args.dry_run:
        pending()
        return 0
    with output_lock(output_path):
        selected, truncate_at = pending()
        if not selected:
            return 0
        for sample in selected:
            if sample.audio_path.resolve() == output_path or not sample.audio_path.is_file():
                raise ValueError(f"invalid audio path for {sample.id!r}: {sample.audio_path}")
        if not shutil.which("agy"):
            raise ValueError("agy was not found on PATH")
        with tempfile.TemporaryDirectory(prefix="agy-caption-login-", dir="/tmp") as credentials:
            login = Path(credentials)
            if not copy_login(args.agy_home.expanduser(), login):
                raise ValueError("AGY file-based login missing. Sign in or pass --agy-home.")
            failed = 0
            with output_path.open("a+b") as output:
                if truncate_at is not None:
                    output.truncate(truncate_at)
                output.seek(0, os.SEEK_END)
                if output.tell():
                    output.seek(-1, os.SEEK_END)
                    if output.read(1) != b"\n":
                        output.write(b"\n")
                for start in range(0, len(selected), BATCH_SIZE):
                    _, batch_failed = label_batch(selected[start:start + BATCH_SIZE], args, output, login, validator)
                    failed += batch_failed
            return 1 if failed else 0


def main() -> int:
    try:
        return run(arguments())
    except KeyboardInterrupt:
        print("Interrupted. Rerun the same command to resume.", file=sys.stderr)
        return 130
    except WeeklyQuotaExhausted as error:
        print(error, file=sys.stderr)
        return WEEKLY_QUOTA_EXIT
    except (StopRun, OSError, ValueError, SchemaError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
