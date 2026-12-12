"""Send the stack of an unexpected error to Cloud Error Reporting.

Error Reporting puts the same defect in one entry. You read the entries in the Google Cloud
console. The record goes to the Cloud Logging log `quiver_error`. The service account of the box
can write it. Off the box (a laptop, a test) this module sends nothing.

report() takes a caught exception. install() also reports an exception that no code catches.
Neither one raises. An error report never stops a run.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

LOG_NAME = "quiver_error"
REPEAT_S = 600          # each process sends one record for one defect in this time
TIMEOUT_S = 3
STACK_CHARS = 16_000    # keep the newest part of a longer stack
_HEAD = "Traceback (most recent call last):\n"
_DMI = Path("/sys/class/dmi/id/product_name")     # "Google Compute Engine" on the box
_METADATA = "http://metadata.google.internal/computeMetadata/v1/"
_WRITE = "https://logging.googleapis.com/v2/entries:write"
# These are not defects: the network failed, or quiver raised the error on purpose.
_EXPECTED = {"ToolError", "QueryError", "FetchError", "RunLockError", "EdgarBlocked"}
_NETWORK = {"urllib", "urllib3", "http", "socket", "ssl", "requests", "httpx", "httpcore", "curl_cffi"}
# Read the secret values at import. The chat bridge removes them from its environment later.
_VALUES = sorted((v for k, v in os.environ.items()
                  if re.search("TOKEN|KEY|SECRET|PASSWORD|ACCOUNT", k) and len(v) >= 8), key=len, reverse=True)
_PATTERNS = (re.compile(r"bot\d+:[\w-]+"), re.compile(r"sk-ant-[\w-]+"),
             re.compile(r"(?i)(?<=apikey=)[^&\s'\"]+"), re.compile(r"(?i)(?<=Bearer )[\w.~+/=-]+"))
_sent: dict = {}


def scrub(text: str) -> str:
    """Remove the secrets from a text."""
    for value in _VALUES:
        text = text.replace(value, "<redacted>")
    for pattern in _PATTERNS:
        text = pattern.sub("<redacted>", text)
    return text


def entry(where: str, message: str, stack: str) -> dict:
    """One log entry in the form that Error Reporting reads. `where` names the program."""
    stack = scrub(stack)[-STACK_CHARS:]
    if not stack.startswith("Traceback"):              # a cut stack needs the header again
        at = stack.find('  File "')
        stack = _HEAD + (stack[at:] if at >= 0 else stack)
    return {"severity": "ERROR",
            "jsonPayload": {"message": scrub(message)[:2000], "where": where, "stack_trace": stack,
                            "serviceContext": {"service": f"quiver-{where}"}}}


def on_box() -> bool:
    try:
        return "Google" in _DMI.read_text()
    except OSError:
        return False


def _metadata(path: str) -> str:
    req = urllib.request.Request(_METADATA + path, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
        return res.read().decode()


def _send(record: dict) -> None:
    project = _metadata("project/project-id")
    token = json.loads(_metadata("instance/service-accounts/default/token"))["access_token"]
    body = {"logName": f"projects/{project}/logs/{LOG_NAME}",
            "resource": {"type": "global", "labels": {"project_id": project}}, "entries": [record]}
    req = urllib.request.Request(_WRITE, data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=TIMEOUT_S).close()


def report_stack(where: str, message: str, stack: str, key: tuple = ()) -> bool:
    """Send one stack that is already text. Return True when the record went out."""
    try:
        if not on_box():
            return False
        key = (where, *(key or (message,)))
        now = time.monotonic()
        if now - _sent.get(key, -REPEAT_S) < REPEAT_S:
            return False
        _sent[key] = now
        _send(entry(where, message, stack))
        return True
    except Exception as failed:  # noqa: BLE001 — an error report never stops a run
        print(f"errlog: the error record did not go out: {type(failed).__name__}", file=sys.stderr)
        return False


def report(where: str, exc: BaseException) -> bool:
    """Send the stack of a caught exception, unless the error is an expected one."""
    try:
        kind = type(exc)
        if (isinstance(exc, (ConnectionError, TimeoutError)) or kind.__name__ in _EXPECTED
                or kind.__module__.split(".")[0] in _NETWORK):
            return False
        frames = traceback.extract_tb(exc.__traceback__)
        at = f"{frames[-1].filename}:{frames[-1].lineno}" if frames else ""
        stack = "".join(traceback.format_exception(kind, exc, exc.__traceback__))
        return report_stack(where, f"{kind.__name__}: {exc}", stack, (kind.__name__, at))
    except Exception:  # noqa: BLE001 — never raise from an except block
        return False


def install(where: str) -> None:
    """Report an exception that no code catches, in the main thread and in the other threads."""
    hook, thread_hook = sys.excepthook, threading.excepthook

    def on_error(kind, exc, tb):
        if not issubclass(kind, KeyboardInterrupt):
            report(where, exc.with_traceback(tb))
        hook(kind, exc, tb)

    def on_thread_error(args):
        if args.exc_value is not None:
            report(where, args.exc_value)
        thread_hook(args)

    sys.excepthook, threading.excepthook = on_error, on_thread_error
