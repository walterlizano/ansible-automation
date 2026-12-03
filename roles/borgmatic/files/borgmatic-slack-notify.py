#!/usr/bin/python3
"""Collect borgmatic hook results and post one Slack summary per run."""

import fcntl
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


CONFIG_DIR = Path("/etc/borgmatic.d")
NOTIFICATION_CONFIG = CONFIG_DIR / "slack-notification.json"
TOKEN_PATH = CONFIG_DIR / "slack-token"
STATE_DIR = Path("/run/borgmatic-slack-notify")
STATE_PATH = STATE_DIR / "results.json"
LOCK_PATH = STATE_DIR / "results.lock"


def empty_state() -> dict[str, list[dict[str, str]]]:
    return {"successes": [], "failures": []}


def read_state() -> dict[str, list[dict[str, str]]]:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty_state()
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid notification state in {STATE_PATH}") from error

    if not isinstance(state, dict) or any(
        not isinstance(state.get(key), list) for key in ("successes", "failures")
    ):
        raise ValueError(f"Invalid notification state in {STATE_PATH}")

    return state


def write_state(state: dict[str, list[dict[str, str]]]) -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".results-", dir=STATE_DIR, text=True
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(state, output)
            output.write("\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, STATE_PATH)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def update_state(action: str, record: dict[str, str] | None = None) -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOCK_PATH.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        state = empty_state() if action == "begin" else read_state()
        if record is not None:
            records = state[action]
            if record not in records:
                records.append(record)
        write_state(state)


def take_state() -> dict[str, list[dict[str, str]]]:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOCK_PATH.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        state = read_state()
        STATE_PATH.unlink(missing_ok=True)
        return state


def record(action: str, configuration_filename: str, repository: str) -> None:
    destination = urlsplit(repository).hostname or "unknown destination"
    update_state(
        action,
        {
            "backup": Path(configuration_filename).stem,
            "destination": destination,
        },
    )


def render_entries(entries: list[dict[str, str]]) -> str:
    if not entries:
        return "- None"
    return "\n".join(
        f"- {entry['backup']} -> {entry['destination']}"
        for entry in sorted(
            entries, key=lambda item: (item["backup"], item["destination"])
        )
    )


def notification_settings() -> tuple[str, str, str]:
    try:
        settings = json.loads(NOTIFICATION_CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Cannot read Slack notification settings: {error}") from error

    if not isinstance(settings, dict):
        raise ValueError("Slack notification settings must be a JSON object")

    url = settings.get("url")
    channel = settings.get("channel")
    token = TOKEN_PATH.read_text(encoding="utf-8").strip()
    if not isinstance(url, str) or not url:
        raise ValueError("Slack notification URL is missing")
    if not isinstance(channel, str) or not channel:
        raise ValueError("Slack notification channel is missing")
    if not token:
        raise ValueError("Slack notification token is empty")

    return url, channel, token


def post_summary(state: dict[str, list[dict[str, str]]]) -> None:
    url, channel, token = notification_settings()
    successes = state["successes"]
    failures = state["failures"]
    if failures:
        result = "completed with failures"
    elif successes:
        result = "completed successfully"
    else:
        result = "finished without recorded repository results"

    message = (
        f"Borg backup run {result}\n\n"
        f"Source server: {os.uname().nodename}\n"
        f"Successful backups:\n{render_entries(successes)}\n"
        f"Failed backups:\n{render_entries(failures)}\n"
        f"Timestamp: {datetime.now(timezone.utc).isoformat(timespec='seconds')}"
    )
    request = Request(
        url,
        data=json.dumps({"channel": channel, "text": message}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=15) as response:
            answer = json.loads(response.read().decode("utf-8"))
            if response.status != 200 or not isinstance(answer, dict):
                raise ValueError("Slack returned an unexpected API response")
    except HTTPError as error:
        raise ValueError(f"Slack returned HTTP {error.code}") from error
    except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Could not post to the configured Slack API") from error

    if answer.get("ok") is not True:
        raise ValueError(
            f"Slack rejected the message ({answer.get('error') or 'unknown error'})"
        )

    print("Slack backup summary sent.")


def main() -> int:
    args = sys.argv[1:]
    try:
        if args == ["begin"]:
            update_state("begin")
        elif args == ["report"]:
            post_summary(take_state())
        elif len(args) == 3 and args[0] in ("successes", "failures"):
            record(args[0], args[1], args[2])
        else:
            print(
                "Usage: borgmatic-slack-notify.py begin|report|successes CONFIG REPOSITORY",
                file=sys.stderr,
            )
            return 2
    except (OSError, ValueError) as error:
        print(f"Borg backup notification error: {error}", file=sys.stderr)

    # Notification bookkeeping and delivery must not change backup results.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
