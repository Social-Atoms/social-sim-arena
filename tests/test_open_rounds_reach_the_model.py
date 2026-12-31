"""Every open number question can be asked of our models before its lock.

From 2026-12-15 to 12-31 no web model answered an open urban round: the code
read the round's ranking reference, which exists only from the lock on, before
it asked the model. This runs the real filing path on the published rounds,
with the provider and the search index replaced. No network, no keys, no cost.

Run: PYTHONPATH=. python tests/test_open_rounds_reach_the_model.py
"""
import json
import os
import sys
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from ssa import harness, profile_round, ranking_round, refresh, reliability, replies  # noqa: E402
from ssa.adapters import search  # noqa: E402

ENTRANT = "claude-sonnet-web"


def file_one(r):
    """What the refresh files for one round, or the exception it raises."""
    mean = r["baselines"]["persistence"]["mean"]
    asked = []

    def provider(entrant, prompt, with_usage=False, **_kw):
        asked.append(prompt)
        text = json.dumps({"mean": mean, "sd": max(abs(mean) * 0.05, 0.1)}
                          if len(asked) > 1 else {"queries": ["test query"]})
        return (text, {}) if with_usage else text

    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"SSA_SEAL_FORECASTS": "0"}), \
            mock.patch.object(harness, "call_provider", provider), \
            mock.patch.object(harness, "has_key", lambda _e: True), \
            mock.patch.object(harness, "standby_route", lambda _e: None), \
            mock.patch.object(harness, "_provider_text",
                              lambda e, p, params=None: provider(e, p)), \
            mock.patch.object(search, "ROUNDS", os.path.join(d, "rounds")), \
            mock.patch.object(search, "gather",
                              lambda qs: [{"query": q, "results": []} for q in qs]), \
            mock.patch.object(replies, "ROOT", d):
        body = harness.forecast(ENTRANT, r, history=[
            {"date": "2026-01-0%d" % i, "value": mean} for i in (1, 2, 3)])
    assert len(asked) == 2, f"{r['round_id']}: asked {len(asked)} time(s)"
    return body


def published():
    with open(os.path.join(ROOT, "site", "data.json")) as f:
        return json.load(f)["rounds"]


def test_a_round_whose_reference_comes_at_lock_is_still_asked():
    r = {"round_id": "test-urban-round", "tracker": "t", "series": None, "season": 1,
         "question": "q", "unit": "percent", "release_at": "2027-01-02T12:00:00Z",
         "zero_point": "yoy4", "baselines": {"persistence": {"mean": 45.0, "sd": 2.0}}}
    assert file_one(r)["topline"]["mean"] == 45.0


def test_every_open_published_round_files():
    done = []
    for r in published():
        if r.get("status") != "open" or not (r.get("baselines") or {}).get("persistence") \
                or profile_round.is_profile(r) or ranking_round.is_ranking(r):
            continue
        refresh.validate_arena_forecast(r, file_one(r))
        done.append(r["round_id"])
    print("  open rounds checked:", len(done))


def test_our_own_bug_is_not_reported_as_the_providers():
    for error in (KeyError("private words"), TypeError("x"), AttributeError("x")):
        told = reliability.public_entrant_error(error)
        assert told == f"internal error, not the provider ({type(error).__name__})"
    assert reliability.public_entrant_error(RuntimeError("odd")) == "provider call failed"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
