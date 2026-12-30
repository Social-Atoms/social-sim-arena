"""Accept new registrations into main, on a schedule, with nobody online.

`.github/workflows/registration-intake.yml` runs `--sweep` every 15 minutes.
Each open pull request against main that touches `entrants/` is read and
answered once per head commit. One that adds a single valid
`entrants/<id>.json` is accepted; `judge` holds the rules, and
docs/registration.md states them. A failed check gets a reply saying what to
fix. Anything that needs judgement waits for a person.

Why this is safe to run with write access:

  - A clock on main starts it, never the pull request, and it runs main's code.
  - It never merges a pull request. It reads one file's text, checks that text,
    commits exactly that text to main as a new plain file, and closes the pull
    request. The branch's history, file modes, other files, description and
    push timing therefore cannot reach main: a crafted history can make a
    three-way merge change files that no diff of the pull request shows.
  - The commit's parent is the very main commit the file was judged against, and
    main only moves forward. If anything else landed meanwhile, GitHub refuses
    and the file is judged again, so it cannot replace anything or slip a
    duplicate past a check. When a write's outcome is unknown the run stops.
  - The commit message is ours, and replies quote contributor text inertly.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import validate_submission  # noqa: E402

MAIN = "origin/main"
REGISTRATION = re.compile(r"entrants/([a-z0-9][a-z0-9_.-]{1,47})\.json")
MAX_BYTES = 8192
MAX_PER_LOGIN = 3     # entrants one account may add without a person looking
MAX_PER_RUN = 5
MAX_PER_DAY = 15
MAX_READ_PER_RUN = 60  # pull requests; each costs 2 of the 1,000 API requests an hour
COMMAND_SECONDS = 60
SWEEP_SECONDS = 600   # the job itself stops at 15 minutes

ACCEPTED, FIX, MAINTAINER, WAITING = "accepted", "fix", "maintainer", "waiting"
MARKER = "<!-- ssa-registration-intake -->"
LABELS = {
    ACCEPTED: ("registration-accepted", "0e8a16",
               "Registration passed the checks and is on main"),
    FIX: ("registration-needs-fix", "d93f0b",
          "Registration failed a check; the bot reply says what to change"),
    MAINTAINER: ("needs-maintainer", "fbca04",
                 "Not a registration the bot accepts; a maintainer will look"),
    WAITING: ("registration-waiting", "c5def5",
              "Registration passed; the bot's limit is reached for now"),
}


class Stop(Exception):
    """What is on main is uncertain; accept nothing more in this run."""


def run(*args, stdin=None):
    proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                          input=stdin, timeout=COMMAND_SECONDS)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def gh(*args, stdin=None):
    return run("gh", *args, stdin=stdin)


def git(*args):
    return run("git", *args)


def api(path, jq, *flags):
    """JSON lines from the GitHub API. Split on \\n only: `splitlines` also
    breaks on characters a contributor can put inside a string."""
    out = gh("api", *flags, f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", "--jq", jq)
    return [json.loads(line) for line in out.split("\n") if line.strip()]


def send(method, path, body):
    """One write to the GitHub API, as a JSON body."""
    out = gh("api", "-X", method, f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}",
             "--input", "-", stdin=json.dumps(body))
    return json.loads(out) if out.strip() else {}


# --- reading GitHub ----------------------------------------------------------

PULL = "{number, draft, state, base: .base.ref, head: .head.sha, author: .user.login}"


def open_pull_requests():
    return api("pulls?state=open&base=main&per_page=100", ".[] | " + PULL, "--paginate")


def unchanged(pr):
    """Still open, not a draft, against main, and at the commit that was read."""
    return api(f"pulls/{pr['number']}", PULL) == [pr]


def changed_files(base, sha):
    """What `sha` changes since it left `base`. Two fixed commits, so a push
    while this runs cannot change the answer. GitHub lists up to 300 files."""
    return api(f"compare/{base}...{sha}?per_page=1",
               ".files[] | {filename, status, sha, previous: .previous_filename}")


def blob(sha):
    """A file's bytes, or None when it is too large to be a registration."""
    row, = api(f"git/blobs/{sha}",
               f"if .size > {MAX_BYTES} then {{size}} else {{size, content}} end")
    return base64.b64decode(row["content"]) if "content" in row else None


def our_reply(number):
    """The bot's reply on this pull request, {id, body}, or None."""
    rows = api(f"issues/{number}/comments?per_page=100",
               '.[] | select(.user.login == "github-actions[bot]") | {id, body}',
               "--paginate")
    return next((r for r in rows if MARKER in r["body"]), None)


# --- the rules ---------------------------------------------------------------

def existing_entrants(base):
    paths = [p for p in git("ls-tree", "--name-only", base, "entrants/").split()
             if REGISTRATION.fullmatch(p)]
    text = git("show", *(f"{base}:{p}" for p in paths)) if paths else ""
    docs, decoder, at = [], json.JSONDecoder(), 0
    while True:                           # one JSON document after another
        while at < len(text) and text[at].isspace():
            at += 1
        if at == len(text):
            break
        doc, at = decoder.raw_decode(text, at)
        docs.append(doc)
    if len(docs) != len(paths):
        raise RuntimeError(f"read {len(docs)} of {len(paths)} registrations")
    return docs


def validate(name, text, author, base):
    """Main's validator on the text, at its own path, then removed again."""
    path = os.path.join(ROOT, name)
    with open(path, "x", encoding="utf-8", newline="") as f:
        f.write(text)
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tools", "validate_submission.py"),
             "--author", author, "--base", base, name],
            cwd=ROOT, capture_output=True, text=True, timeout=COMMAND_SECONDS)
    finally:
        os.remove(path)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def fold(name):
    """A display name as the boards cut it, reduced to letters and digits."""
    shown = re.split(r" \(| \u00b7 ", str(name))[0]
    return "".join(c for c in unicodedata.normalize("NFKC", shown).casefold()
                   if c.isalnum())


def family(entrant_id):
    """`claude` for claude-opus-news: the part a team's ids share, and the part
    the site picks a logo by."""
    return re.split(r"[-_.]", entrant_id)[0]


def judge(files, author, read, base):
    """(state, detail, name, text) for one pull request's files.

    `text` is what to write to main; None with ACCEPTED means it is there."""
    def no(state, detail):
        return state, detail, None, None

    if len(files) != 1:
        return no(MAINTAINER, "it changes more than one file")
    name = files[0]["filename"]
    match = REGISTRATION.fullmatch(name)
    if not match:
        return no(MAINTAINER, "the changed file is not entrants/<id>.json")
    if files[0]["status"] != "added":
        return no(MAINTAINER, "it changes an existing registration")
    try:
        data = read(files[0]["sha"])
    except RuntimeError as err:
        if "404" not in str(err):
            raise
        return no(MAINTAINER, "the entry is not a file")       # a submodule
    if data is None:
        return no(FIX, f"the file is larger than {MAX_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return no(FIX, "the file is not UTF-8 text")
    there = git("ls-tree", "--object-only", base, "--", name).strip()
    if there:
        owner = json.loads(git("show", f"{base}:{name}")).get("github")
        if there == files[0]["sha"] and str(owner).lower() == author.lower():
            return ACCEPTED, "", name, None     # an earlier run stopped half way
        return no(FIX, f"{name} already exists on main; pick another entrant_id")

    valid, report = validate(name, text, author, base)
    if not valid:
        return no(FIX, report)
    doc = json.loads(text)
    # The validator forgives spaces around the login; the count below cannot.
    if doc["github"].lower() != author.lower():
        return no(FIX, "the github line has extra characters around the account name")
    if doc["type"] != "participant":
        return no(FIX, 'an outside entrant registers with "type": "participant"')
    if doc.get("route"):
        return no(MAINTAINER, "it asks the arena to call an endpoint")
    if doc.get("status", "active") != "active":
        return no(MAINTAINER, "a new registration is not marked active")
    if not any(not k.get("revoked") for k in doc.get("keys", [])):
        return no(FIX, 'it has no usable signing key in "keys"')

    def public(d):
        return {base64.b64decode(k["public"]) for k in d.get("keys", [])}

    everyone = existing_entrants(base)
    mine = [d for d in everyone if (d.get("github") or "").lower() == author.lower()]
    others = [d for d in everyone if d not in mine]
    if any(public(doc) & public(d) for d in everyone):
        return no(MAINTAINER, "its public key is already registered")
    shown = fold(doc["name"])
    if not doc["name"].isascii() or not shown:
        return no(MAINTAINER, "a person checks display names outside plain "
                              "Latin letters, because look-alikes are easy to miss")
    if shown in {fold(x) for d in everyone for x in (d["name"], d["entrant_id"])}:
        return no(MAINTAINER, "its display name matches an existing entrant")
    entrant = match.group(1)
    words = re.split(r"[^a-z0-9]+", f"{entrant} {doc['name']}".lower())
    ours = {family(d["entrant_id"]) for d in others if d["type"] != "participant"}
    if any(w.startswith(f) for f in ours if len(f) >= 3 for w in (*words, shown)):
        return no(MAINTAINER, "its id or name uses the name of a model or "
                              "baseline the arena runs")
    # A short first segment is matched whole, so that nobody can register
    # `the-x` and send everyone whose name starts with "the" to a person.
    teams = {family(d["entrant_id"]) for d in others if d["type"] == "participant"}
    # Rows the site combines from several entrants (`vac-combined`) show the
    # first segment as their name.
    with open(validate_submission.RESERVED_FILE, encoding="utf-8") as f:
        rows = {family(x) for x in json.load(f)["exact"]}
    if family(entrant) in teams or shown in teams | rows or any(
            x.startswith(f) for f in teams if len(f) >= 5 for x in (entrant, shown)):
        return no(MAINTAINER, "its id or name starts like another team's")
    if len(mine) >= MAX_PER_LOGIN:
        return no(MAINTAINER, f"this account already has {len(mine)} entrants")
    return ACCEPTED, "", name, text


# --- acting ------------------------------------------------------------------

def quote(text):
    """Contributor-influenced text, made inert inside a code block."""
    return str(text)[-1500:].replace("`", "'").replace("@", "@\u200b")


def reply_body(state, author, sha, detail=""):
    """The one reply a pull request carries. Pure, so it is tested directly."""
    if state == ACCEPTED:
        text = (f"Thanks @{author}. Your registration, as of commit {sha[:12]}, "
                "passed every check and is now on `main`. The bot adds the file itself, so this pull "
                "request is closed rather than merged; nothing more is needed "
                "here.\n\n"
                "Next: send signed forecasts with the private key that matches the "
                "public key in your file. The intake accepts your key "
                "from now on. Guide: "
                "https://social-simulation-arena.com/docs.html\n\n"
                "Your entrant appears on the board after its first scored question.")
    elif state == WAITING:
        text = (f"Thanks @{author}. Your registration passed every check. The bot "
                "has reached its limit for now and will add it on a later run; "
                "you do not need to do anything.")
    elif state == FIX:
        text = (f"Thanks @{author}. The registration did not pass yet. Push a fix "
                "to this same pull request; it is checked again within about 15 "
                "minutes.\n\nWhat the check said:\n\n```\n"
                f"{quote(detail)}\n```\n\nCommon fixes:\n\n"
                f"- The `github` line must read `\"github\": \"{author}\"`, the "
                "account that opened this pull request. The form leaves it empty; "
                "filling it in confirms that this account owns the entrant.\n"
                "- The file name must be `<entrant_id>.json`.\n"
                "- Each key needs a unique `id`, `\"alg\": \"ed25519\"` and the "
                "44-character base64 public key ending in `=`.")
    else:
        text = (f"Thanks @{author}. The bot does not accept this pull request by "
                f"itself: {quote(detail)}. A maintainer will look at it.")
    return f"{MARKER}\n<!-- head:{sha} state:{state} -->\n{text}"


def answer(number, state, author, sha, detail, old):
    body = {"body": reply_body(state, author, sha, detail)}
    if old:
        send("PATCH", f"issues/comments/{old['id']}", body)
    else:
        send("POST", f"issues/{number}/comments", body)
    try:
        # Every label must exist: `gh pr edit` fails on removing an unknown one.
        for label, color, desc in LABELS.values():
            gh("label", "create", label, "--color", color, "--description", desc, "--force")
        gh("pr", "edit", str(number), "--add-label", LABELS[state][0],
           *sum((["--remove-label", LABELS[k][0]] for k in LABELS if k != state), []))
    except (RuntimeError, subprocess.TimeoutExpired) as err:
        print(f"#{number}: label not set ({quote(err)})")      # the reply is what counts


def add_to_main(pr, name, text, received, base):
    """Commit the file on top of `base`, the commit it was judged against.
    Returns the new commit, or None if the pull request changed meanwhile."""
    tree = send("POST", "git/trees", {
        "base_tree": git("rev-parse", f"{base}^{{tree}}").strip(),
        "tree": [{"path": name, "mode": "100644", "type": "blob", "content": text}]})
    who = {"name": "ssa-bot", "email": "actions@github.com"}
    commit = send("POST", "git/commits", {
        # No contributor's words here, not even the id: commit messages are
        # scanned (hygiene.yml) and act on issues.
        "message": f"Accept a registration (from #{pr['number']})\n\nReceived-At: {received}",
        "tree": tree["sha"], "parents": [base], "author": who, "committer": who})
    if not unchanged(pr):                 # the last moment it can still stop
        return None
    try:
        send("PATCH", "git/refs/heads/main", {"sha": commit["sha"], "force": False})
    except Exception as err:              # noqa: BLE001 - refused, or done and not heard
        raise Stop(f"main was not confirmed updated: {err}") from err
    return commit["sha"]


def close(number):
    send("PATCH", f"pulls/{number}", {"state": "closed"})


def fetch_main():
    """Fetch main and return its commit."""
    git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return git("rev-parse", MAIN).strip()


def added_today(base=MAIN):
    out = git("log", base, "--since=24 hours ago", "--diff-filter=A",
              "--name-only", "--format=", "--", "entrants/")
    return len(set(out.split()))


def process(pr, room, received, base, wrote, dry_run=False):
    """Handle one pull request; returns its state, or None if left alone.
    `wrote` gets the new commit as soon as a file is on main, whatever happens
    next."""
    number, sha, author = pr["number"], pr["head"], pr["author"]
    if pr["draft"] or author.lower() in validate_submission.MAINTAINERS:
        return None
    old = our_reply(number)
    said = re.search(r"head:(\w+) state:(\w+)", old["body"]) if old else None
    before = said.group(2) if said and said.group(1) == sha else None
    if before in (FIX, MAINTAINER):
        return None                       # answered at this commit already
    files = changed_files(base, sha)
    if not any((path or "").startswith("entrants/")
               for f in files for path in (f["filename"], f.get("previous"))):
        return None
    state, detail, name, text = judge(files, author, blob, base)
    if text is not None and room <= 0:
        state = WAITING
    print(f"#{number} @{author}: {state} {quote(detail)}")
    if dry_run or state == before == WAITING:
        return state
    # First the file, then the reply: "is on main" must be true when said.
    if state == ACCEPTED and text is not None:
        commit = add_to_main(pr, name, text, received, base)
        if commit:
            wrote(commit)
    else:
        commit = unchanged(pr)
    if not commit:
        print(f"#{number}: changed while it was being read; left for the next run")
        return None
    answer(number, state, author, sha, detail, old)
    if state == ACCEPTED and unchanged(pr):
        close(number)
    return state


def sweep(dry_run=False, only=None):
    import jsonschema  # noqa: F401  without it the validator checks far less
    received = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stop = time.monotonic() + SWEEP_SECONDS
    base = fetch_main()
    if not dry_run and base != git("rev-parse", "HEAD").strip():
        # The rules in this checkout are older than main's; use main's.
        print("main moved since checkout; the next run starts from it")
        return 0
    room = min(MAX_PER_RUN, MAX_PER_DAY - added_today())
    prs = sorted((p for p in open_pull_requests() if only in (None, p["number"])),
                 key=lambda p: p["number"])
    # Few enough to read them all: start one further along each run, so each is
    # read first in its turn. Too many: take the next block each run.
    n, number = len(prs), int(os.environ.get("GITHUB_RUN_NUMBER", 0))
    turn = number * (MAX_READ_PER_RUN if n > MAX_READ_PER_RUN else 1) % max(1, n)
    failed, mine = 0, None                # `mine`: our commit, not yet read back

    def wrote(commit):
        nonlocal room, mine
        room, mine = room - 1, commit

    for pr in (prs[turn:] + prs[:turn])[:MAX_READ_PER_RUN]:
        if time.monotonic() > stop:
            print("time is up; the rest wait for the next run")
            break
        try:
            if mine:                      # judge against what was just written
                try:
                    base = fetch_main()
                except Exception as err:  # noqa: BLE001
                    raise Stop(f"main could not be read again: {err}") from err
                if base != mine:
                    print("someone else changed main; the rest wait for the next run")
                    break
                mine = None
            process(pr, room, received, base, wrote, dry_run)
        except Stop as err:
            print(f"#{pr['number']}: STOPPED {quote(err)}")
            return 1
        except Exception as err:          # noqa: BLE001 - one bad PR must not stop the rest
            failed += 1
            print(f"#{pr['number']}: ERROR {quote(err)}")
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sweep", action="store_true", required=True,
                    help="read every open pull request against main")
    ap.add_argument("--pr", type=int, help="only this pull request")
    ap.add_argument("--dry-run", action="store_true",
                    help="judge and print; change nothing on GitHub")
    args = ap.parse_args(argv)
    return sweep(args.dry_run, args.pr)


if __name__ == "__main__":
    raise SystemExit(main())
