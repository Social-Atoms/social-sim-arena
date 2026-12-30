"""The Vercel clock that starts the registration intake (api/registration_tick.py).

Run: PYTHONPATH=. python tests/test_registration_tick.py
"""
import http.client
import json
import os
import re
import sys
import threading
from http.server import HTTPServer
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from api import registration_tick as rt  # noqa: E402

SECRET = "test-only-" + "x" * 20


def call(header=None, method="GET", tick=lambda: True, secret=SECRET):
    calls, old = [], (rt.tick, os.environ.pop("CRON_SECRET", None))
    rt.tick = lambda: (calls.append(1), tick())[1]
    if secret is not None:
        os.environ["CRON_SECRET"] = secret
    server = HTTPServer(("127.0.0.1", 0), rt.handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    try:
        c = http.client.HTTPConnection(*server.server_address, timeout=10)
        c.request(method, "/", headers={"Authorization": header} if header else {})
        r = c.getresponse()
        return r.status, r.read().decode(), len(calls)
    finally:
        server.server_close()
        rt.tick = old[0]
        os.environ.pop("CRON_SECRET", None)
        if old[1] is not None:
            os.environ["CRON_SECRET"] = old[1]


def test_only_the_secret_opens_it():
    assert call("Bearer " + SECRET) == (200, '{"status": "started"}', 1)
    for header in (None, "", "Bearer ", "Bearer wrong", SECRET, "bearer " + SECRET, "Bearer é"):
        assert call(header and header.encode("latin-1"))[::2] == (401, 0), header
    # A missing or short secret must close the door, not open it.
    assert call("Bearer ", secret=None)[::2] == (401, 0)
    assert call("Bearer ", secret="")[::2] == (401, 0)
    assert call("Bearer short", secret="short")[::2] == (401, 0)
    assert call("Bearer " + SECRET, method="POST")[::2] == (501, 0)


def test_a_failure_is_an_error_and_says_nothing_private():
    def boom():
        raise RuntimeError("ghs_private")
    assert call("Bearer " + SECRET, tick=boom)[:2] == (503, '{"status": "not_started"}')
    assert call("Bearer " + SECRET, tick=lambda: False)[0] == 503


def test_it_sends_one_fixed_event():
    sent = []

    def post(url, **kw):
        sent.append((url, kw["json"]))
        return SimpleNamespace(status_code=code)
    store = SimpleNamespace(base="https://api.github.com/repos/o/r", session=SimpleNamespace(post=post))
    code = 204
    assert rt.tick(store)
    code = 403
    assert not rt.tick(store)
    assert sent == [("https://api.github.com/repos/o/r/dispatches", {"event_type": rt.EVENT})] * 2


def test_the_pieces_name_each_other():
    with open(os.path.join(ROOT, "vercel.json")) as f:
        config = json.load(f)
    assert config["crons"] == [{"path": "/api/registration-tick", "schedule": "*/15 * * * *"}]
    first = next(r for r in config["routes"]
                 if "has" not in r and re.fullmatch(r["src"], config["crons"][0]["path"]))
    assert first["dest"] == "/api/registration_tick.py"
    with open(os.path.join(ROOT, ".github", "workflows", "registration-intake.yml")) as f:
        assert f"repository_dispatch:\n    types: [{rt.EVENT}]" in f.read()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
