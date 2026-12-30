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

# New on every run, so that nobody can register the names these tests use.
SALT = os.urandom(4).hex()
Z = f"zz{SALT}"
ID = f"{Z}-intake-test"
PATH = f"entrants/{ID}.json"
SHA = "a" * 40
os.environ["GITHUB_REPOSITORY"] = "arena/test"
os.environ.pop("GITHUB_RUN_NUMBER", None)


def public(seed=SALT):
    return base64.b64encode(hashlib.sha256(seed.encode()).digest()).decode()


def doc(**changes):
    d = {"entrant_id": ID, "name": f"{Z} Intake Test", "type": "participant",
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
                      (doc(github="newcomer\n"), "control character"),
                      (doc(entrant_id=f"{Z}-other"), "does not match file name"),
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
                      (doc(organization="x\ud800"), "half of a character"),
                      (doc(name="Zz Intake\n"), "control character"),
                      (doc(keys=[{"id": "k1\n", "alg": "ed25519",
                                  "public": public()}]), "control character"),
                      (doc()[:-1] + b', "name": "Zz Again"}', "twice"),
                      (doc()[:-1] + b', "method": NaN}', "NaN"),
                      (b"../.git/config", "JSON"),        # what a symlink reads as
                      (b"\xff\xfe", "UTF-8"),
                      (None, "larger")):
        state, detail, *_ = judge(bad)
        assert state == am.FIX and says in detail, (bad, state, detail)
    path, _d = entrants()[0]
    state, detail, *_ = judge(doc(), [added(path)])
    assert state == am.FIX and "already exists" in detail
    same = [dict(added(path), sha=am.git("rev-parse", f"HEAD:{path}").strip())]
    assert judge(doc(), same)[0] == am.FIX                      # not its owner


def test_what_needs_a_person_waits_for_one():
    keyed = next(d for _p, d in entrants() if d.get("github") and d.get("keys"))
    # The same 32 bytes under another base64 spelling: the last symbol carries
    # two bits that decoding drops.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    key = dict(keyed["keys"][0])
    key["public"] = key["public"][:42] + alphabet[alphabet.index(key["public"][42]) ^ 1] + "="
    route = {"kind": "agent_api", "url": "https://x.org/a"}
    for files in ([added(), added("site/index.html")],
                  [added(), added(f"entrants/{Z}-two.json")],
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
                 "The Claude Opus 5", "Vac", "Anonymous", "OpenAI GPT-5.6 Sol", "Qwen3.9"] + [
            f"{n.split(' (')[0]} (x)" for n in names if n.isascii()][::6]:
        assert judge(doc(name=name))[0] == am.MAINTAINER, name
    for entrant in ("claude-haiku", "gemini-3", "h2oai-x", "h2oaix", "vac-new", "crowd-x"):
        state, *_ = judge(doc(entrant_id=entrant), [added(f"entrants/{entrant}.json")])
        assert state == am.MAINTAINER, entrant
    # ids the site uses inside, for combined rows
    for entrant in ("vac-combined", "anonymous-combined", "crowd-participants",
                    "crowd-llm-closed", "crowd-llm-retrieval", "constructor"):
        state, detail, *_ = judge(doc(entrant_id=entrant), [added(f"entrants/{entrant}.json")])
        assert state == am.FIX and "pick another id" in detail, (entrant, detail)


def test_a_common_short_word_cannot_be_squatted():
    real = am.existing_entrants
    am.existing_entrants = lambda base: real(base) + [
        {"entrant_id": f"{w}-x", "name": f"{w} x", "github": "squatter",
         "type": "participant"} for w in ("the", "sim")]
    try:
        for entrant, name in ((f"sim{SALT}", f"Sim{SALT}"), (f"the{SALT}-lab", f"The {SALT} Lab")):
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
            {"entrant_id": f"{Z}-mine{i}", "name": f"Zz {i}", "github": "NewComer",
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

    def __init__(self, *prs, comments=(), break_on=None, now=None, unread=False,
                 after=0, moved=None):
        self.prs, self.comments, self.break_on = prs, list(comments), break_on
        # the pull request reads as `now` once it has been read `after` times;
        # main reads as `moved` once the bot has written to it
        self.now, self.unread, self.after, self.moved = now or {}, unread, after, moved
        self.calls, self.fetches = [], 0

    def fetch_main(self):
        self.fetches += 1
        if self.unread and self.fetches > 1:
            raise RuntimeError("no network")
        if self.moved_main():
            return self.moved or "c" * 40
        return am.git("rev-parse", "HEAD").strip()

    def gh(self, *a, stdin=None):
        line = " ".join(a) + " " + (stdin or "")
        self.calls.append(line)
        if self.break_on and self.break_on in line:
            raise RuntimeError("broken")
        if a[0] != "api":
            return ""
        if "-X" in a:
            return json.dumps({"sha": "c" * 40})
        path = next(x for x in a if x.startswith("repos/"))
        if "/pulls?" in path:
            rows = [p for p, _f in self.prs]
        elif "/compare/" in path:
            rows = next(f for p, f in self.prs if f"...{p['head']}?" in path)
        elif "/pulls/" in path:
            self.after -= 1
            rows = [{**p, **(self.now if self.after < 0 else {})} for p, _f in self.prs
                    if path.endswith(f"/pulls/{p['number']}")]
        elif "/comments" in path:
            assert 'select(.user.login == "github-actions[bot]")' in line
            rows = self.comments
        else:
            eid = path.split("/entrants/")[1][:-5]
            body = doc(entrant_id=eid, name=eid, keys=[
                {"id": "k", "alg": "ed25519", "public": public(eid)}])
            rows = [{"size": 9, "content": base64.b64encode(body).decode()}]
        # raw, as gh prints it: U+0085 inside a string must not split a line
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)

    def did(self, what):
        return [c for c in self.calls if what in c]

    def moved_main(self):
        return self.did("-X PATCH repos/arena/test/git/refs/heads/main")

    def wrote(self):
        return [c for c in self.calls if not c.startswith("api") or "-X" in c]


def pull(number=9, name=PATH, **kw):
    return ({"number": number, "draft": False, "state": "open", "base": "main",
             "head": f"{number:040x}", "author": "newcomer", **kw}, [added(name)])


def sweep(hub, today=0, **kw):
    names = ("gh", "fetch_main", "added_today", "existing_entrants", "git")
    saved = {n: getattr(am, n) for n in names}
    real = saved["git"]                   # the stub's new commits hold HEAD's tree
    am.git = lambda *a: real(*(x.replace("c" * 40, "HEAD") for x in a))
    am.validate, validate = (lambda n, t, a, b: validate(n, t, a, "HEAD")), am.validate
    am.gh, am.fetch_main, am.added_today = hub.gh, hub.fetch_main, lambda: today
    try:
        return am.sweep(**kw)
    finally:
        am.validate = validate
        for n, v in saved.items():
            setattr(am, n, v)


def body_of(call):
    return json.loads(call[call.index("{"):])


CLOSE = "-X PATCH repos/arena/test/pulls/"
REPLY = "-X POST repos/arena/test/issues/"


def test_a_sweep_commits_the_checked_text_then_replies_then_closes():
    hub = Hub(pull())
    assert sweep(hub) == 0
    head = am.git("rev-parse", "HEAD").strip()
    tree, = hub.did("/git/trees ")
    entry, = body_of(tree)["tree"]
    assert (entry["path"], entry["mode"]) == (PATH, "100644")
    assert json.loads(entry["content"])["entrant_id"] == ID
    assert body_of(tree)["base_tree"] == am.git("rev-parse", "HEAD^{tree}").strip()
    made, = hub.did("/git/commits ")
    commit = body_of(made)
    assert commit["parents"] == [head], "it must sit on the commit it was judged against"
    assert commit["author"] == commit["committer"] == {
        "name": "ssa-bot", "email": "actions@github.com"}
    assert commit["message"].startswith("Accept a registration (from #9)\n\nReceived-At: ")
    assert ID not in commit["message"]
    moved, = hub.moved_main()
    assert body_of(moved) == {"sha": "c" * 40, "force": False}
    reply, = hub.did(REPLY + "9/comments")
    shut, = hub.did(CLOSE + "9 ")
    order = [hub.calls.index(c) for c in (moved, reply, shut)]
    assert order == sorted(order) and body_of(shut) == {"state": "closed"}


def test_the_bot_never_merges_a_pull_request():
    with open(os.path.join(ROOT, "tools", "auto_merge.py")) as f:
        src = f.read()
    assert '"merge"' not in src and "/merge" not in src and "refs/pull" not in src
    assert '"force": True' not in src


def test_an_unconfirmed_write_or_unread_main_stops_the_run():
    two = (pull(), pull(10, f"entrants/{Z}-ten.json"))
    hub = Hub(*two, break_on="git/refs/heads/main")
    assert sweep(hub) == 1 and len(hub.moved_main()) == 1
    assert not hub.did(REPLY) and not hub.did(CLOSE)
    hub = Hub(*two, unread=True)
    assert sweep(hub) == 1 and len(hub.moved_main()) == 1
    assert hub.did(CLOSE + "9 ") and not hub.did(CLOSE + "10 ")


def test_an_error_on_one_pull_request_does_not_stop_the_sweep():
    hub = Hub(pull(), pull(10, f"entrants/{Z}-ten.json"), break_on=f"...{9:040x}?")
    assert sweep(hub) == 1 and hub.did(CLOSE + "10 ") and len(hub.moved_main()) == 1


def test_a_pull_request_that_changed_while_it_was_read_is_left_alone():
    for now in ({"head": "b" * 40}, {"draft": True}, {"state": "closed"}, {"base": "dev"}):
        hub = Hub(pull(), now=now)
        assert sweep(hub) == 0, now
        assert not hub.moved_main() and not hub.did(REPLY) and not hub.did(CLOSE), now
    # pushed to after the write: answered for the commit that was read, left open
    hub = Hub(pull(), now={"head": "b" * 40}, after=1)
    assert sweep(hub) == 0 and hub.moved_main() and not hub.did(CLOSE)
    assert f"{9:040x}"[:12] in hub.did(REPLY)[0]


def test_a_main_that_someone_else_changed_ends_the_run():
    hub = Hub(pull(), pull(10, f"entrants/{Z}-ten.json"), moved="d" * 40)
    assert sweep(hub) == 0 and len(hub.moved_main()) == 1 and not hub.did(CLOSE + "10 ")
    hub = Hub(pull())
    hub.fetch_main = lambda: "d" * 40     # moved between checkout and the first read
    assert sweep(hub) == 0 and not hub.calls


def test_a_failure_after_the_write_keeps_the_limit_and_is_finished_later():
    many = [pull(i + 1, f"entrants/{Z}-n{i}.json") for i in range(am.MAX_PER_RUN + 2)]
    # labels are decoration: the registration is still answered and closed
    hub = Hub(*many, break_on="pr edit")
    assert sweep(hub) == 0
    assert len(hub.moved_main()) == len(hub.did(CLOSE)) == am.MAX_PER_RUN
    # a reply that fails must not free the slot its file used
    hub = Hub(*many, break_on=REPLY)
    assert sweep(hub) == 1 and len(hub.moved_main()) == am.MAX_PER_RUN
    # next run: the file is on main, so only the reply and the closing are left
    path, d = next((p, d) for p, d in entrants() if d.get("github") and d.get("keys"))
    same = dict(added(path), sha=am.git("rev-parse", f"HEAD:{path}").strip())
    saved = am.blob
    am.blob = lambda sha: json.dumps(d).encode()
    hub = Hub((pull(author=d["github"])[0], [same]))
    try:
        assert sweep(hub, today=am.MAX_PER_DAY) == 0
    finally:
        am.blob = saved
    assert not hub.moved_main() and hub.did(CLOSE + "9 ")


def test_each_commit_is_answered_once_and_a_new_one_edits_the_reply():
    old = {"id": 77, "body": am.reply_body(am.FIX, "newcomer", f"{9:040x}", "odd \u0085 \u2028 text")}
    hub = Hub(pull(), comments=[old])
    assert sweep(hub) == 0 and not hub.wrote()
    hub = Hub(pull(head="b" * 40), comments=[old])
    assert sweep(hub) == 0 and hub.moved_main()
    assert hub.did("PATCH repos/arena/test/issues/comments/77") and not hub.did(REPLY)


def test_a_full_day_says_so_once_and_finishes_later():
    hub = Hub(pull())
    assert sweep(hub, today=am.MAX_PER_DAY) == 0
    reply, = hub.did(REPLY + "9/comments")
    assert "later run" in reply and not hub.moved_main()
    old = {"id": 7, "body": am.reply_body(am.WAITING, "newcomer", f"{9:040x}")}
    hub = Hub(pull(), comments=[old])
    assert sweep(hub, today=am.MAX_PER_DAY) == 0 and not hub.wrote()
    hub = Hub(pull(), comments=[old])
    assert sweep(hub) == 0 and hub.moved_main()


def test_moving_an_entrant_file_away_is_answered():
    out = {"filename": "x.json", "status": "renamed", "sha": "x", "previous": PATH}
    hub = Hub((pull()[0], [out]))
    assert sweep(hub) == 0 and "maintainer" in hub.did(REPLY)[0] and not hub.moved_main()


def test_drafts_dry_runs_maintainers_and_other_changes_are_left_alone():
    for hub, kw in ((Hub(pull()), {"dry_run": True}),
                    (Hub(pull(draft=True)), {}),
                    (Hub(pull(author="assassin808")), {}),
                    (Hub(pull(name="README.md")), {})):
        assert sweep(hub, **kw) == 0 and not hub.wrote(), hub.calls


def test_one_run_accepts_a_limited_number():
    hub = Hub(*(pull(i + 1, f"entrants/{Z}-n{i}.json") for i in range(am.MAX_PER_RUN + 1)))
    assert sweep(hub) == 0 and len(hub.moved_main()) == am.MAX_PER_RUN


def test_every_pull_request_gets_its_turn_within_the_request_budget():
    saved, seen = am.process, []
    am.process = lambda pr, *a: seen.append(pr["number"])
    try:
        for n in (1, 25, 60, 61, 120, 250):
            firsts, read = set(), set()
            for turn in range(n if n <= am.MAX_READ_PER_RUN else -(-n // am.MAX_READ_PER_RUN)):
                os.environ["GITHUB_RUN_NUMBER"] = str(turn)
                seen.clear()
                sweep(Hub(*(pull(i) for i in range(n))))
                assert len(seen) == min(n, am.MAX_READ_PER_RUN)
                firsts.add(seen[0])
                read.update(seen)
            assert read == set(range(n)), n
            assert n > am.MAX_READ_PER_RUN or firsts == read, n
    finally:
        am.process = saved
        os.environ.pop("GITHUB_RUN_NUMBER", None)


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


def test_the_site_gives_a_team_logo_only_to_a_whole_first_segment():
    with open(os.path.join(ROOT, "site", "index.html")) as f:
        block = f.read().split("const VENDORS = [", 1)[1].split("];", 1)[0]
    script = ("const V=[" + block + "];const of=i=>(V.find(([r])=>r.test(i))||[])[1]||null;"
              "console.log(JSON.stringify(process.argv.slice(1).map(of)))")
    ids = ["xumi", "h2oai-marina", "worldvac-base", "xumix", "h2oaix", "yulans"]
    out = subprocess.run(["node", "-e", script, *ids], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == ["renlab", "h2oai", "astraculum", None, None, None]


def test_a_registrations_words_cannot_fail_the_hygiene_check():
    with open(os.path.join(ROOT, ".github", "workflows", "hygiene.yml")) as f:
        assert "--exclude-dir=entrants --exclude-dir=seasons --exclude=data.json" in f.read()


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
