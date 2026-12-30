"""The scheduled registration intake (tools/auto_merge.py).

Each case is a real commit built on HEAD with git plumbing, judged by the real
validator. Only GitHub itself is stubbed. No branch, index or file is changed.

Run: PYTHONPATH=. python tests/test_registration_intake.py
"""
import base64
import glob
import hashlib
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import auto_merge as am  # noqa: E402

ID = "zz-intake-test"
PATH = f"entrants/{ID}.json"
IDENT = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
         for what, value in (("NAME", "t"), ("EMAIL", "t@example.org"))}
os.environ.setdefault("GITHUB_REPOSITORY", "arena/test")


def git(*args, env=None, data=None):
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                          input=data, env={**os.environ, **IDENT, **(env or {})}
                          ).stdout.decode().strip()


BASE = git("rev-parse", "HEAD")


def commit(files, parent=BASE):
    """A commit on `parent` with {path: bytes | (mode, bytes) | None}."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git("read-tree", parent, env=env)
        for path, value in files.items():
            if value is None:
                git("update-index", "--force-remove", path, env=env)
                continue
            mode, data = value if isinstance(value, tuple) else ("100644", value)
            blob = git("hash-object", "-w", "--stdin", data=data)
            git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
        return git("commit-tree", git("write-tree", env=env), "-p", parent, "-m", "x")


def public(seed="intake test key"):
    return base64.b64encode(hashlib.sha256(seed.encode()).digest()).decode()


def doc(**changes):
    d = {"entrant_id": ID, "name": "Zz Intake Test", "type": "participant",
         "github": "newcomer",
         "keys": [{"id": "k1", "alg": "ed25519", "public": public()}]}
    d.update(changes)
    return json.dumps({k: v for k, v in d.items() if v is not None}).encode()


def judge(files, author="newcomer"):
    sha = commit(files)
    return am.judge(am.changes(sha, BASE), sha, author, BASE)


def existing():
    """A registration on HEAD with an owner and a key."""
    for path in sorted(glob.glob(os.path.join(ROOT, "entrants", "*.json"))):
        with open(path) as f:
            d = json.load(f)
        if d.get("github") and d.get("keys"):
            return os.path.relpath(path, ROOT), d
    raise AssertionError("no keyed registration to test against")


def test_a_valid_registration_is_accepted_and_leaves_no_file_behind():
    assert judge({PATH: doc()}) == (am.ACCEPTED, "", ID)
    assert not os.path.exists(os.path.join(ROOT, PATH))


def test_what_the_author_can_fix_is_explained():
    for bad, says in ((doc(github="someone-else"), "github"),
                      (doc(github=""), "github"),
                      (doc(entrant_id="zz-other"), "does not match file name"),
                      (doc(keys=None), "signing key"),
                      (doc(type="llm"), "participant"),
                      (doc(extra=1), "schema"),
                      (doc(homepage="javascript:alert(1)"), "schema"),
                      (doc(homepage='https://x.org/" onmouseover="alert(1)'), "schema"),
                      (doc(name="<img src=x onerror=alert(1)>"), "schema"),
                      (doc(organization="a\u202eb"), "schema"),
                      (b"not json", "JSON"),
                      (b"\xff\xfe", "UTF-8"),
                      (doc(method="x" * 9000), "larger")):
        state, detail, _ = judge({PATH: bad})
        assert state == am.FIX and says in detail, (bad[:60], state, detail)


def test_what_needs_a_person_waits_for_one():
    path, taken = existing()
    cases = {
        "a second file": {PATH: doc(), "site/index.html": b"x"},
        "two registrations": {PATH: doc(), "entrants/zz-two.json": doc(entrant_id="zz-two")},
        "code": {"tools/auto_merge.py": b"x"},
        "a workflow": {".github/workflows/x.yml": b"x"},
        "a nested path": {"entrants/a/b.json": doc()},
        "an edit": {path: json.dumps(taken).encode()},
        "a removal": {path: None},
        "a symlink": {PATH: ("120000", b"../.git/config")},
        "an executable": {PATH: ("100755", doc())},
        "an endpoint": {PATH: doc(route={"kind": "agent_api", "url": "https://x.org/a"})},
        "another entrant's key": {PATH: doc(keys=taken["keys"])},
        "another entrant's name": {PATH: doc(name=f" {taken['name'].upper()}. ")},
        "one of our names": {PATH: doc(name="Kimi News")},
        "a name with no letters": {PATH: doc(name="...")},
    }
    for label, files in cases.items():
        state, detail, _ = judge(files)
        assert state == am.MAINTAINER, (label, state, detail)


def test_an_account_at_its_limit_waits_for_a_person():
    saved = am.existing_entrants
    am.existing_entrants = lambda base: [
        {"entrant_id": f"a{i}", "name": f"a{i}", "github": "NewComer"}
        for i in range(am.MAX_PER_LOGIN)]
    try:
        assert judge({PATH: doc()})[0] == am.MAINTAINER
    finally:
        am.existing_entrants = saved


def test_an_id_already_on_main_is_not_overwritten_from_an_old_fork():
    path, _taken = existing()
    old = commit({path: None})
    sha = commit({path: doc()}, parent=old)
    state, detail, _ = am.judge([("A", "100644", path)], sha, "newcomer", BASE)
    assert state == am.FIX and "already taken" in detail


class Hub:
    """GitHub, stubbed at `gh`; git reads are real."""

    def __init__(self, prs, comments=(), refuse_merge=False):
        self.prs, self.comments, self.calls = prs, list(comments), []
        self.refuse = refuse_merge

    def gh(self, *a):
        self.calls.append(a)
        if a[0] == "api" and "/pulls?" in " ".join(a):
            return "\n".join(json.dumps(p) for p in self.prs)
        if a[0] == "api" and a[-2] == "--jq":
            return "\n".join(json.dumps(c) for c in self.comments)
        if a[:2] == ("pr", "merge") and self.refuse:
            raise RuntimeError("head moved")
        return ""

    def did(self, *start):
        return [c for c in self.calls if c[:len(start)] == start]


def pull(sha, number=9, **kw):
    return {"number": number, "draft": False, "base": "main", "head": sha,
            "author": "newcomer", **kw}


def sweep(hub, today=0, **kw):
    names = ("gh", "fetch", "changes", "judge", "added_today")
    saved = {n: getattr(am, n) for n in names}
    am.gh, am.fetch, am.added_today = hub.gh, lambda n, s: None, lambda: today
    am.changes = lambda sha: saved["changes"](sha, BASE)
    am.judge = lambda c, sha, author: saved["judge"](c, sha, author, BASE)
    try:
        return am.sweep(**kw)
    finally:
        for n, v in saved.items():
            setattr(am, n, v)


def test_a_sweep_merges_the_exact_commit_then_says_so():
    sha = commit({PATH: doc()})
    hub = Hub([pull(sha)])
    assert sweep(hub) == 0
    merged, = hub.did("pr", "merge")
    assert merged[merged.index("--match-head-commit") + 1] == sha
    assert merged[merged.index("--subject") + 1] == f"Register entrant {ID} (#9)"
    assert "Received-At: " in merged[merged.index("--body") + 1]
    reply, = hub.did("pr", "comment")
    assert "merged into `main`" in reply[-1]
    assert hub.calls.index(merged) < hub.calls.index(reply)


def test_a_refused_merge_claims_nothing_and_does_not_stop_the_sweep():
    good, bad = commit({PATH: doc()}), commit({PATH: doc(github="x")})
    hub = Hub([pull(good), pull(bad, number=10)], refuse_merge=True)
    assert sweep(hub) == 1
    reply, = hub.did("pr", "comment")
    assert reply[2] == "10" and "did not pass" in reply[-1]


def test_each_commit_is_answered_once_and_a_new_one_edits_the_reply():
    sha = commit({PATH: doc(github="")})
    old = {"id": 77, "login": "github-actions[bot]",
           "body": am.reply_body(am.FIX, "newcomer", sha, "x")}
    hub = Hub([pull(sha)], [old])
    assert sweep(hub) == 0 and not hub.did("pr") and not hub.did("api", "-X")
    # a copy of the marker by anyone else silences nothing
    hub = Hub([pull(sha)], [dict(old, login="newcomer")])
    assert sweep(hub) == 0 and hub.did("pr", "comment")
    hub = Hub([pull(commit({PATH: doc()}))], [old])
    assert sweep(hub) == 0 and hub.did("pr", "merge")
    assert hub.did("api", "-X", "PATCH") and not hub.did("pr", "comment")


def test_limits_drafts_dry_runs_maintainers_and_code_are_left_alone():
    sha = commit({PATH: doc()})
    for hub, kw in ((Hub([pull(sha)]), {"today": am.MAX_PER_DAY}),
                    (Hub([pull(sha)]), {"dry_run": True}),
                    (Hub([pull(sha, draft=True)]), {}),
                    (Hub([pull(sha, base="dev")]), {}),
                    (Hub([pull(sha, author="assassin808")]), {}),
                    (Hub([pull(commit({"README.md": b"x"}))]), {})):
        assert sweep(hub, **kw) == 0
        assert not hub.did("pr") and not hub.did("api", "-X"), hub.calls


def test_one_run_merges_a_limited_number():
    prs = [pull(commit({f"entrants/zz-n{i}.json": doc(entrant_id=f"zz-n{i}")}), number=i + 1)
           for i in range(am.MAX_PER_RUN + 1)]
    hub = Hub(prs)
    assert sweep(hub) == 0 and len(hub.did("pr", "merge")) == am.MAX_PER_RUN


def test_a_head_that_moved_is_not_judged():
    saved = am.git
    am.git = lambda *a: "" if a[0] == "fetch" else "f" * 40
    try:
        am.fetch(9, "a" * 40)
    except am.Skip:
        pass
    else:
        raise AssertionError("a moved head was accepted")
    finally:
        am.git = saved


def test_a_reply_cannot_carry_mentions_or_escape_its_block():
    body = am.reply_body(am.FIX, "newcomer", "a" * 40, "```\n@everyone")
    assert body.count("```") == 2 and "@everyone" not in body


def test_every_current_entrant_still_passes_the_schema():
    import jsonschema
    with open(os.path.join(ROOT, "schema", "entrant.schema.json")) as f:
        schema = json.load(f)
    for path in glob.glob(os.path.join(ROOT, "entrants", "*.json")):
        with open(path) as f:
            jsonschema.validate(json.load(f), schema)


def test_only_the_clock_starts_it_and_no_other_workflow_merges():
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


if __name__ == "__main__":
    tests = [fn for k, fn in dict(globals()).items() if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
