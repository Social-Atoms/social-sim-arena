"""The scheduled registration intake (tools/auto_merge.py).

GitHub is stubbed; the rules run against the real validator and the real
registrations at HEAD. No branch or tracked file is changed.

Run: PYTHONPATH=. python tests/test_registration_intake.py
"""
import base64
import glob
import hashlib
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import auto_merge as am  # noqa: E402

ID = "zz-intake-test"
PATH = f"entrants/{ID}.json"
SHA = "a" * 40
os.environ["GITHUB_REPOSITORY"] = "arena/test"
os.environ.pop("GITHUB_RUN_NUMBER", None)


def public(seed="intake test key"):
    return base64.b64encode(hashlib.sha256(seed.encode()).digest()).decode()


def doc(**changes):
    d = {"entrant_id": ID, "name": "Zz Intake Test", "type": "participant",
         "github": "newcomer",
         "keys": [{"id": "k1", "alg": "ed25519", "public": public()}]}
    d.update(changes)
    return json.dumps({k: v for k, v in d.items() if v is not None}).encode()


def added(name=PATH, status="added"):
    return {"filename": name, "status": status, "sha": name}


def judge(data=None, files=None, author="newcomer"):
    return am.judge(files or [added()], author, read=lambda sha: data, base="HEAD")


def entrants():
    out = []
    for path in sorted(glob.glob(os.path.join(ROOT, "entrants", "*.json"))):
        with open(path) as f:
            out.append((os.path.relpath(path, ROOT), json.load(f)))
    return out


def test_a_valid_registration_is_accepted_and_leaves_no_file_behind():
    state, detail, name, text = judge(doc())
    assert (state, detail, name) == (am.ACCEPTED, "", PATH) and text.encode() == doc()
    assert not os.path.exists(os.path.join(ROOT, PATH))


def test_what_the_author_can_fix_is_explained():
    for bad, says in ((doc(github="someone-else"), "github"),
                      (doc(github=""), "github"),
                      (doc(github="newcomer\n"), "github"),
                      (doc(entrant_id="zz-other"), "does not match file name"),
                      (doc(keys=None), "signing key"),
                      (doc(keys=[{"id": "k1", "alg": "ed25519", "public": public(),
                                  "revoked": True}]), "signing key"),
                      (doc(type="llm"), "participant"),
                      (doc(extra=1), "schema"),
                      (doc(homepage="javascript:alert(1)"), "schema"),
                      (doc(homepage="NOT checked"), "schema"),
                      (doc(homepage='https://x.org/" onmouseover="alert(1)'), "schema"),
                      (doc(name="<img src=x onerror=alert(1)>"), "schema"),
                      (doc(organization="a\u202eb"), "schema"),
                      (b"../.git/config", "JSON"),        # what a symlink reads as
                      (b"\xff\xfe", "UTF-8"),
                      (None, "larger")):
        state, detail, *_ = judge(bad)
        assert state == am.FIX and says in detail, (bad, state, detail)
    path, _d = entrants()[0]
    state, detail, *_ = judge(doc(), [added(path)])
    assert state == am.FIX and "already exists" in detail
    with open(os.path.join(ROOT, path), "rb") as f:
        assert judge(f.read(), [added(path)])[0] == am.FIX      # not its owner


def test_what_needs_a_person_waits_for_one():
    keyed = next(d for _p, d in entrants() if d.get("github") and d.get("keys"))
    # The same 32 bytes under another base64 spelling: the last symbol carries
    # two bits that decoding drops.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    key = dict(keyed["keys"][0])
    key["public"] = key["public"][:42] + alphabet[alphabet.index(key["public"][42]) ^ 1] + "="
    route = {"kind": "agent_api", "url": "https://x.org/a"}
    for files in ([added(), added("site/index.html")],
                  [added(), added("entrants/zz-two.json")],
                  [added("tools/auto_merge.py")],
                  [added(".github/workflows/x.yml")],
                  [added("entrants/a/b.json")],
                  [added(PATH + "\n")],
                  [added(status="modified")], [added(status="removed")],
                  [added(status="renamed")]):
        assert judge(doc(), files)[0] == am.MAINTAINER, files
    for label, data in {
            "an endpoint": doc(route=route),
            "a retired newcomer": doc(status="retired"),
            "another entrant's key": doc(keys=keyed["keys"]),
            "that key spelled differently": doc(keys=[key]),
            "a name with no letters": doc(name="..."),
            "a look-alike letter": doc(name="\u0405pinoza"),
            "an invisible letter": doc(name="Zz\u3164")}.items():
        state, detail, *_ = judge(data)
        assert state == am.MAINTAINER, (label, state, detail)


def test_nobody_can_wear_an_existing_entrants_name():
    names = [d["name"] for _p, d in entrants()]
    for name in ["Persistence (x)", "Crowd (x)", "Claude Next", "gemini", "GPT-9 Turbo",
                 "The Claude Opus 5", "OpenAI GPT-5.6 Sol", "Qwen3.9"] + [
            f"{n.split(' (')[0]} (x)" for n in names if n.isascii()][::6]:
        assert judge(doc(name=name))[0] == am.MAINTAINER, name
    for entrant in ("claude-haiku", "gemini-3", "h2oai-x", "h2oaix", "vac-new", "crowd-x"):
        state, *_ = judge(doc(entrant_id=entrant), [added(f"entrants/{entrant}.json")])
        assert state == am.MAINTAINER, entrant
    # ids the site uses inside, for combined rows
    for entrant in ("vac-combined", "anonymous-combined", "crowd-participants",
                    "crowd-llm-closed", "crowd-llm-retrieval"):
        state, detail, *_ = judge(doc(entrant_id=entrant), [added(f"entrants/{entrant}.json")])
        assert state == am.FIX and "pick another id" in detail, (entrant, detail)


def test_a_common_short_word_cannot_be_squatted():
    real = am.existing_entrants
    am.existing_entrants = lambda base: real(base) + [
        {"entrant_id": f"{w}-x", "name": f"{w} x", "github": "squatter",
         "type": "participant"} for w in ("the", "sim")]
    try:
        for entrant, name in (("simulacra", "Simulacra"), ("thetis-lab", "The Thetis Lab")):
            state, detail, *_ = judge(doc(entrant_id=entrant, name=name),
                                      [added(f"entrants/{entrant}.json")])
            assert state == am.ACCEPTED, (entrant, detail)
    finally:
        am.existing_entrants = real


def test_a_submodule_waits_for_a_person():
    def missing(sha):
        raise RuntimeError("gh api: Not Found (HTTP 404)")
    assert am.judge([added()], "newcomer", read=missing, base="HEAD")[0] == am.MAINTAINER


def test_an_account_adds_variants_of_its_own_up_to_the_limit():
    real = am.existing_entrants
    def with_mine(n):
        return lambda base: real(base) + [
            {"entrant_id": f"zz-mine{i}", "name": f"Zz {i}", "github": "NewComer",
             "type": "participant"}
            for i in range(n)]
    try:
        am.existing_entrants = with_mine(am.MAX_PER_LOGIN - 1)
        assert judge(doc())[0] == am.ACCEPTED
        am.existing_entrants = with_mine(am.MAX_PER_LOGIN)
        assert judge(doc())[0] == am.MAINTAINER
    finally:
        am.existing_entrants = real


class Hub:
    """GitHub, stubbed at `gh`. `prs` is [(pull request, files)]."""

    def __init__(self, *prs, comments=(), refuse=(), data=None, break_on=None):
        self.break_on = break_on
        self.prs, self.comments, self.refuse = prs, list(comments), refuse
        self.data, self.calls = data or doc(), []

    def gh(self, *a):
        self.calls.append(a)
        line = " ".join(a)
        if "PUT" in a and any(f"(from #{n})" in line for n in self.refuse):
            raise RuntimeError("sha wasn't supplied")
        if self.break_on and self.break_on in line:
            raise RuntimeError("broken")
        if a[0] != "api" or "-X" in a:
            return ""
        path = next(x for x in a if x.startswith("repos/"))
        if "/pulls?" in path:
            rows = [p for p, _f in self.prs]
        elif path.endswith("/files?per_page=100"):
            rows = next(f for p, f in self.prs if f"/pulls/{p['number']}/" in path)
        elif "/comments" in path:
            assert 'select(.user.login == "github-actions[bot]")' in line
            rows = self.comments
        else:
            eid = path.split("/entrants/")[1][:-5]
            body = json.dumps(dict(json.loads(self.data), entrant_id=eid,
                                   name=eid, keys=[{"id": "k", "alg": "ed25519",
                                                    "public": public(eid)}]))
            rows = [{"size": 9, "content": base64.b64encode(body.encode()).decode()}]
        # raw, as gh prints it: U+0085 inside a string must not split a line
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)

    def did(self, method, part):
        return [c for c in self.calls if method in c and part in " ".join(c)]

    def wrote(self):
        return [c for c in self.calls if c[0] != "api" or "-X" in c]


def pull(number=9, name=PATH, **kw):
    return ({"number": number, "draft": False, "head": SHA, "author": "newcomer", **kw},
            [added(name)])


def sweep(hub, today=0, **kw):
    saved = {n: getattr(am, n) for n in ("gh", "fetch_main", "added_today", "judge")}
    am.gh, am.fetch_main, am.added_today = hub.gh, lambda: None, lambda: today
    am.judge = lambda files, author: saved["judge"](files, author, read=am.blob, base="HEAD")
    try:
        return am.sweep(**kw)
    finally:
        for n, v in saved.items():
            setattr(am, n, v)


def test_a_sweep_writes_the_checked_text_then_replies_then_closes():
    hub = Hub(pull())
    assert sweep(hub) == 0
    put, = hub.did("PUT", f"/contents/{PATH}")
    sent = next(x for x in put if x.startswith("content="))[8:]
    assert json.loads(base64.b64decode(sent))["entrant_id"] == ID
    assert "branch=main" in put and not any(x.startswith("sha=") for x in put)
    assert "author[name]=ssa-bot" in put and "committer[email]=actions@github.com" in put
    message = next(x for x in put if x.startswith("message="))
    assert message.startswith("message=Accept a registration (from #9)\n\n")
    assert ID not in message
    assert "\nReceived-At: " in message
    reply, = hub.did("POST", "/issues/9/comments")
    shut, = hub.did("PATCH", "/pulls/9")
    order = [hub.calls.index(c) for c in (put, reply, shut)]
    assert order == sorted(order) and "state=closed" in shut


def test_the_bot_never_merges_a_pull_request():
    with open(os.path.join(ROOT, "tools", "auto_merge.py")) as f:
        src = f.read()
    assert '"merge"' not in src and "/merge" not in src and "refs/pull" not in src


def test_a_refused_write_claims_nothing_and_does_not_stop_the_sweep():
    hub = Hub(pull(), pull(10, "entrants/zz-ten.json"), refuse=(9,))
    assert sweep(hub) == 1
    assert not hub.did("POST", "/issues/9/") and not hub.did("PATCH", "/pulls/9")
    assert hub.did("PATCH", "/pulls/10")


def test_a_failure_after_the_write_keeps_the_limit_and_is_finished_later():
    many = [pull(i + 1, f"entrants/zz-n{i}.json") for i in range(am.MAX_PER_RUN + 2)]
    # labels are decoration: the registration is still answered and closed
    hub = Hub(*many, break_on="pr edit")
    assert sweep(hub) == 0
    assert len(hub.did("PUT", "/contents/")) == len(hub.did("PATCH", "/pulls/")) == am.MAX_PER_RUN
    # a reply that fails must not free the slot its file used
    hub = Hub(*many, break_on="/comments -f")
    assert sweep(hub) == 1 and len(hub.did("PUT", "/contents/")) == am.MAX_PER_RUN
    # next run: the file is on main, so only the reply and the closing are left
    path, d = next((p, d) for p, d in entrants() if d.get("github") and d.get("keys"))
    with open(os.path.join(ROOT, path), "rb") as f:
        raw = f.read()
    state, _detail, name, text = judge(raw, [added(path)], author=d["github"])
    assert (state, name, text) == (am.ACCEPTED, path, None)
    saved = am.blob
    am.blob = lambda sha: raw
    hub = Hub(pull(name=path, author=d["github"]))
    try:
        assert sweep(hub, today=am.MAX_PER_DAY) == 0
    finally:
        am.blob = saved
    assert not hub.did("PUT", "") and hub.did("PATCH", "/pulls/9")


def test_each_commit_is_answered_once_and_a_new_one_edits_the_reply():
    old = {"id": 77, "body": am.reply_body(am.FIX, "newcomer", SHA, "odd \u0085 \u2028 text")}
    hub = Hub(pull(), comments=[old])
    assert sweep(hub) == 0 and not hub.wrote()
    hub = Hub(pull(head="b" * 40), comments=[old])
    assert sweep(hub) == 0 and hub.did("PUT", PATH)
    assert hub.did("PATCH", "/issues/comments/77") and not hub.did("POST", "/comments")


def test_a_full_day_says_so_once_and_finishes_later():
    hub = Hub(pull())
    assert sweep(hub, today=am.MAX_PER_DAY) == 0
    reply, = hub.did("POST", "/issues/9/comments")
    assert "later run" in reply[-1] and not hub.did("PUT", "")
    old = {"id": 7, "body": am.reply_body(am.WAITING, "newcomer", SHA)}
    hub = Hub(pull(), comments=[old])
    assert sweep(hub, today=am.MAX_PER_DAY) == 0 and not hub.wrote()
    hub = Hub(pull(), comments=[old])
    assert sweep(hub) == 0 and hub.did("PUT", PATH)


def test_drafts_dry_runs_maintainers_and_other_changes_are_left_alone():
    for hub, kw in ((Hub(pull()), {"dry_run": True}),
                    (Hub(pull(draft=True)), {}),
                    (Hub(pull(author="assassin808")), {}),
                    (Hub(pull(name="README.md")), {})):
        assert sweep(hub, **kw) == 0 and not hub.wrote(), hub.calls


def test_one_run_accepts_a_limited_number():
    hub = Hub(*(pull(i + 1, f"entrants/zz-n{i}.json") for i in range(am.MAX_PER_RUN + 1)))
    assert sweep(hub) == 0 and len(hub.did("PUT", "/contents/")) == am.MAX_PER_RUN


def test_a_later_run_starts_further_along():
    seen, saved = [], am.process
    am.process = lambda pr, *a: seen.append(pr["number"])
    os.environ["GITHUB_RUN_NUMBER"] = "1"
    try:
        sweep(Hub(*(pull(i) for i in range(40))))
    finally:
        am.process = saved
        del os.environ["GITHUB_RUN_NUMBER"]
    assert seen[0] == 25 and sorted(seen) == list(range(40))


def test_a_reply_cannot_carry_mentions_or_escape_its_block():
    body = am.reply_body(am.FIX, "newcomer", SHA, "```\n@everyone")
    assert body.count("```") == 2 and "@everyone" not in body


def test_every_current_entrant_still_passes_the_schema():
    import jsonschema
    with open(os.path.join(ROOT, "schema", "entrant.schema.json")) as f:
        schema = json.load(f)
    for _path, d in entrants():
        jsonschema.validate(d, schema)
    assert am.existing_entrants("HEAD")


def test_only_the_clock_starts_it_and_no_other_workflow_uses_it():
    folder = os.path.join(ROOT, ".github", "workflows")
    with open(os.path.join(folder, "registration-intake.yml")) as f:
        wf = f.read()
    assert "schedule:" in wf and "ref: main" in wf and "persist-credentials: false" in wf
    assert "github.event" not in wf
    for name in os.listdir(folder):
        with open(os.path.join(folder, name)) as f:
            text = "\n".join(x for x in f.read().splitlines() if not x.strip().startswith("#"))
        assert "pull_request_target:" not in text, name
        assert name == "registration-intake.yml" or "auto_merge.py" not in text, name


def test_a_registrations_words_cannot_fail_the_hygiene_check():
    with open(os.path.join(ROOT, ".github", "workflows", "hygiene.yml")) as f:
        assert "--exclude-dir=entrants --exclude=data.json" in f.read()


if __name__ == "__main__":
    before = subprocess.run(["git", "status", "-s", "entrants"], cwd=ROOT,
                            capture_output=True, text=True).stdout
    tests = [fn for k, fn in dict(globals()).items() if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    assert subprocess.run(["git", "status", "-s", "entrants"], cwd=ROOT,
                          capture_output=True, text=True).stdout == before
    print(f"{len(tests)} passed")
