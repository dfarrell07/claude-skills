"""Shared read-only command and evidence-format primitives."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unicodedata
from urllib.parse import urlsplit


UTC = timezone.utc
LIMIT = 1000
PAGE_SIZE = 100
HASH = re.compile(r"[0-9a-f]{7,64}\Z")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
HOST = re.compile(r"[A-Za-z0-9.-]+(?::[0-9]+)?\Z")
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
for _key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
    GIT_ENV.pop(_key, None)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def is_pr_url(url):
    return re.fullmatch(r'/[^/]+/[^/]+/pull/[1-9][0-9]*', urlsplit(url).path) is not None


def timestamp(value):
    require(isinstance(value, str), "Timestamp must be a string")
    require(re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})", value),
            "Timestamp must include an ISO date, time, and timezone")
    # Jira emits RFC 822-style offsets; Python 3.10 needs the colon form.
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value)
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(result.tzinfo is not None, "Timestamp needs a timezone")
    return result.astimezone(UTC)


def iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def one_line(value):
    """Untrusted text without line breaks, control or invisible formatting characters."""
    return ' '.join(''.join(' ' if unicodedata.category(char) in {'Cc', 'Cf', 'Cs'} else char
                            for char in str(value)).split())


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def decode_json(raw):
    def invalid_number(value):
        raise ValueError(f"Invalid JSON number: {value}")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_number)


def read_json(filename):
    return decode_json(Path(filename).read_text(encoding="utf-8"))


NETWORK_TOOLS = {"gh", "gh-search", "acli", "acli-inventory"}
# Consecutive reads that timed out, or stayed rate limited through every wait, after which
# the rest of the run skips that provider. Without this, a stalled network or a spent
# hourly quota turns hundreds of reads into hours of waiting.
BREAKER_LIMIT = 3
# Matched against stderr only: stdout can hold PR bodies or ticket text about rate limits.
RATE_LIMIT = re.compile(r"HTTP 429|API rate limit exceeded|secondary rate limit|abuse detection", re.I)
RATE_LIMIT_WAITS = (30, 60)
sleep = time.sleep
_state = {"started": time.monotonic(), "timeouts": {}, "failed_at": {}, "calls": {}}
_lock = threading.Lock()


def reset_network_state():
    """Start each collection with a fresh clock, breaker and request counts."""
    with _lock:
        _state.update(started=time.monotonic(), timeouts={}, failed_at={}, calls={})


def network_calls():
    with _lock:
        return dict(_state["calls"])


def progress(message):
    """One short stderr line so long collections are visibly alive."""
    elapsed = int(time.monotonic() - _state["started"])
    print(f"[work-summary {elapsed // 60}:{elapsed % 60:02d}] {message}", file=sys.stderr, flush=True)


def _count_call(tool):
    with _lock:
        count = _state["calls"][tool] = _state["calls"].get(tool, 0) + 1
    if count % 250 == 0:
        progress(f"{tool}: {count} requests so far")


def _count_failure(tool, kind, began=None):
    with _lock:
        if began is not None and began <= _state["failed_at"].get(tool, began - 1):
            return  # workers side by side met one rate limit, already counted
        count = _state["timeouts"][tool] = _state["timeouts"].get(tool, 0) + 1
        _state["failed_at"][tool] = time.monotonic()
    if count == BREAKER_LIMIT:
        progress(f"{tool}: {count} consecutive {kind}; skipping its remaining reads")


def command(args, timeout=120, env=None, stdin=None):
    tool = os.path.basename(args[0]) if args else ""
    if tool == "acli" and "--paginate" in args:
        # Whole-inventory searches are legitimately slow; give them room and their
        # own breaker so they cannot block the short detail reads that hold the week.
        tool, timeout = "acli-inventory", max(timeout, 300)
    elif tool == "gh" and any(arg.startswith("search/") for arg in args):
        tool = "gh-search"  # GitHub meters search apart from its other reads
    if tool not in NETWORK_TOOLS:
        return subprocess.run(args, capture_output=True, check=True, timeout=timeout,
                              env=env, encoding="utf-8", input=stdin).stdout
    began = time.monotonic()
    for attempt in range(len(RATE_LIMIT_WAITS) + 1):
        with _lock:
            if _state["timeouts"].get(tool, 0) >= BREAKER_LIMIT:
                raise subprocess.TimeoutExpired(args, 0, output="", stderr=f"{tool} skipped after repeated failures")
        _count_call(tool)
        try:
            result = subprocess.run(args, capture_output=True, check=True, timeout=timeout,
                                    env=env, encoding="utf-8", input=stdin).stdout
        except subprocess.TimeoutExpired:
            _count_failure(tool, "timeouts")
            raise
        except subprocess.CalledProcessError as error:
            limited = RATE_LIMIT.search(error.stderr or '')
            if limited and attempt == len(RATE_LIMIT_WAITS):
                _count_failure(tool, "reads still rate limited", began)
                raise
            if not limited:
                with _lock:
                    _state["timeouts"][tool] = 0
                raise
            progress(f"{tool}: rate limited; retrying in {RATE_LIMIT_WAITS[attempt]}s")
            sleep(RATE_LIMIT_WAITS[attempt])
            continue
        with _lock:
            _state["timeouts"][tool] = 0
        return result
    raise AssertionError("unreachable")


def git(repo, *args, stdin=None):
    return command(["git", "--no-optional-locks", "-C", str(repo), *args], env=GIT_ENV, stdin=stdin)

