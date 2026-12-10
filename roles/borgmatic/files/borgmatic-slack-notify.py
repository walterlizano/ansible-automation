#!/usr/bin/python3
"""Collect borgmatic hook results and post one Slack summary per run.

borgmatic calls it from these hooks, see borgmatic_config.yaml.j2:

- before_everything: begin, to forget the previous run's results
- before_backup: started CONFIG REPOSITORY, for each repository
- after_backup: succeeded CONFIG REPOSITORY, for each repository
- on_error: failed CONFIG REPOSITORY
- after_everything: report, to post the summary

on_error runs once per configuration file, with only the last repository
that failed, and also after a create that succeeded when a later action
(prune, compact, check) fails. So a repository is reported as succeeded
only when its backup succeeded and no error named it: any repository that
started without succeeding failed, even when on_error didn't name it.

A summary that Slack doesn't accept is kept, and sent again at the next
report.
"""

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
STATE_DIR = Path("/run/borgmatic-slack-notify")
STATE_PATH = STATE_DIR / "results.json"
UNSENT_PATH = STATE_DIR / "unsent.json"
LOCK_PATH = STATE_DIR / "lock"

STARTED = "started"
SUCCEEDED = "succeeded"
FAILED = "failed"
# Each hook action and the status it records. A failure is never replaced by
# a later success or start: on_error comes last for its configuration.
ACTIONS = {STARTED: 0, SUCCEEDED: 1, FAILED: 2}

USAGE = (
    "Usage: borgmatic-slack-notify.py begin|report"
    "|started|succeeded|failed CONFIG REPOSITORY"
)


class lock:
    """Holds the state directory's lock while in a with block."""

    def __enter__(self) -> "lock":
        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_file = LOCK_PATH.open("a", encoding="utf-8")
        fcntl.flock(self._lock_file, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._lock_file.close()


def read_json(path: Path, kind: type) -> object | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid notification state in {path}") from error
    if not isinstance(value, kind):
        raise ValueError(f"Invalid notification state in {path}")
    return value


def write_json(path: Path, value: object) -> None:
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=f".{path.stem}-", dir=STATE_DIR, text=True
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output)
            output.write("\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def read_results() -> list[dict[str, str]]:
    results = read_json(STATE_PATH, list)
    return [] if results is None else results


def read_unsent() -> list[str]:
    unsent = read_json(UNSENT_PATH, list)
    return [] if unsent is None else unsent


def record(action: str, configuration_filename: str, repository: str) -> None:
    backup = Path(configuration_filename).stem
    # on_error gets an empty repository when the configuration failed before
    # any repository, for example on a borg that doesn't start
    destination = urlsplit(repository).hostname or repository or "unknown destination"
    with lock():
        results = read_results()
        for entry in results:
            if entry["backup"] == backup and entry["destination"] == destination:
                if ACTIONS[action] >= ACTIONS[entry["status"]]:
                    entry["status"] = action
                break
        else:
            results.append(
                {"backup": backup, "destination": destination, "status": action}
            )
        write_json(STATE_PATH, results)


def render_entries(entries: list[dict[str, str]]) -> str:
    if not entries:
        return "- None"
    return "\n".join(
        f"- {entry['backup']} -> {entry['destination']}"
        for entry in sorted(
            entries, key=lambda item: (item["backup"], item["destination"])
        )
    )


def summary(results: list[dict[str, str]]) -> str:
    successes = [entry for entry in results if entry["status"] == SUCCEEDED]
    failures = [entry for entry in results if entry["status"] != SUCCEEDED]
    if failures:
        result = "completed with failures"
    elif successes:
        result = "completed successfully"
    else:
        result = "finished without recorded repository results"

    return (
        f"Borg backup run {result}\n\n"
        f"Source server: {os.uname().nodename}\n"
        f"Successful backups:\n{render_entries(successes)}\n"
        f"Failed backups:\n{render_entries(failures)}\n"
        f"Timestamp: {datetime.now(timezone.utc).isoformat(timespec='seconds')}"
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
    credentials_directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credentials_directory:
        raise ValueError("Slack token systemd credential is unavailable")
    token_path = Path(credentials_directory) / "slack-token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError(f"Cannot read Slack token credential: {error}") from error
    if not isinstance(url, str) or not url:
        raise ValueError("Slack notification URL is missing")
    if not isinstance(channel, str) or not channel:
        raise ValueError("Slack notification channel is missing")
    if not token:
        raise ValueError("Slack notification token is empty")

    return url, channel, token


def post(message: str) -> None:
    url, channel, token = notification_settings()
    request = Request(
        url,
        data=json.dumps({"channel": channel, "text": message}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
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
        raise ValueError(f"Could not post to the configured Slack API: {error}") from error

    if answer.get("ok") is not True:
        raise ValueError(
            f"Slack rejected the message ({answer.get('error') or 'unknown error'})"
        )


def report() -> None:
    """Post this run's summary, after the earlier ones that Slack didn't get.

    The results are only dropped once their summary is saved as unsent, and
    a summary only leaves the unsent list once Slack accepted it.
    """
    with lock():
        unsent = read_unsent()
        unsent.append(summary(read_results()))
        write_json(UNSENT_PATH, unsent)
        STATE_PATH.unlink(missing_ok=True)

        error = None
        while unsent and error is None:
            try:
                post(unsent[0])
            except ValueError as post_error:
                error = post_error
            else:
                unsent.pop(0)
                write_json(UNSENT_PATH, unsent)
                print("Slack backup summary sent.")

        if not unsent:
            UNSENT_PATH.unlink(missing_ok=True)
        if error is not None:
            # Logged by borgmatic, and so in the journal
            print("\n\n".join(unsent), file=sys.stderr)
            raise ValueError(
                f"{error}, {len(unsent)} summaries kept in {UNSENT_PATH}"
            )


def main() -> int:
    args = sys.argv[1:]
    try:
        if args == ["begin"]:
            with lock():
                STATE_PATH.unlink(missing_ok=True)
        elif args == ["report"]:
            report()
        elif len(args) == 3 and args[0] in ACTIONS:
            record(*args)
        else:
            print(USAGE, file=sys.stderr)
    except (OSError, ValueError) as error:
        print(f"Borg backup notification error: {error}", file=sys.stderr)

    # Notification bookkeeping and delivery must not change backup results.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
