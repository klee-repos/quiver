"""lib/errlog.py: what goes to Error Reporting. Plain asserts, no network."""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import errlog  # noqa: E402

sent = []
errlog.on_box = lambda: True
errlog._send = sent.append


def fail(exc):
    try:
        raise exc
    except BaseException as caught:  # noqa: BLE001
        return caught


assert errlog.report("tick", fail(KeyError("coin"))) is True
body = sent[0]["jsonPayload"]
assert sent[0]["severity"] == "ERROR" and body["serviceContext"] == {"service": "quiver-tick"}
assert body["stack_trace"].startswith("Traceback") and "test_errlog.py" in body["stack_trace"]

# One defect goes out once, and an expected error does not go out.
same = fail(KeyError("coin"))
assert errlog.report("tick", same) is False
assert errlog.report("tick", fail(ConnectionError("down"))) is False
assert errlog.report("tick", fail(TimeoutError())) is False
assert len(sent) == 1

# Secrets do not leave the box.
errlog.report("chat", fail(RuntimeError(
    "https://api.telegram.org/bot123456:AbCdEf-gh/sendMessage apikey=XYZ123&x=1 Bearer ya29.abc")))
text = sent[-1]["jsonPayload"]["message"] + sent[-1]["jsonPayload"]["stack_trace"]
assert "AbCdEf" not in text and "XYZ123" not in text and "ya29" not in text

# A long stack keeps the newest part and the header.
stack = errlog.entry("x", "m", errlog._HEAD + '  File "a.py", line 1, in f\n' * 2000)["jsonPayload"]["stack_trace"]
assert stack.startswith("Traceback") and len(stack) <= errlog.STACK_CHARS + len(errlog._HEAD)

# A send that fails never raises.
def broken(_):
    raise OSError("no network")


errlog._send = broken
assert errlog.report("tick", fail(IndexError("new"))) is False

# The hooks report an uncaught exception from a thread.
errlog._send = sent.append
threading.excepthook = lambda args: None
errlog.install("worker")
t = threading.Thread(target=lambda: {}["gone"])
t.start()
t.join()
assert sent[-1]["jsonPayload"]["where"] == "worker"

# Off the box nothing goes out.
errlog.on_box = lambda: False
assert errlog.report("tick", fail(ValueError("laptop"))) is False
print("errlog: ok")
