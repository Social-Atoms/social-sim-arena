"""Merge new registrations into main, on a schedule, with nobody online.

`.github/workflows/registration-intake.yml` runs `--sweep` every 15 minutes.
Each open pull request against main that touches `entrants/` is read, answered
once per head commit, and merged only if all of this holds:

  - exactly one file changes, and it is a new `entrants/<id>.json`;
  - that file is a plain file (mode 100644) of at most MAX_BYTES;
  - `tools/validate_submission.py --author <PR author>` passes, so its `github`
    field names the pull request's author and its id is not one of ours;
  - it is a `participant` with signing keys and no endpoint for us to call;
  - its key and display name are not already another entrant's;
  - the account, the day and the run are under their limits.

Everything else gets a reply: a failed check says what to fix, and anything
that needs judgement (an endpoint, an edit, a second file) waits for a person.

Why this is safe to run with write access:

  - it is started by a clock on main, never by the pull request, and runs main's
    own code. Nothing from a pull request is checked out or executed;
  - the change is read from git at one pinned commit, not from GitHub's file
    list, which describes whatever the head is at that moment. The merge names
    the same commit, so swapping the content back and forth cannot help;
  - no text a contributor wrote reaches the commit message, where
    "Closes #12" would act, or an unescaped comment.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import validate_submission  # noqa: E402

REGISTRATION = re.compile(r"entrants/([a-z0-9][a-z0-9_.-]{1,47})\.json")
MAX_BYTES = 8192
MAX_PER_LOGIN = 3     # entrants one account may add without a person looking
MAX_PER_RUN = 5
MAX_PER_DAY = 15

ACCEPTED, FIX, MAINTAINER = "accepted", "fix", "maintainer"
MARKER = "<!-- ssa-registration-intake -->"
LABELS = {
    ACCEPTED: ("registration-accepted", "0e8a16",
               "Registration passed the checks and was merged"),
    FIX: ("registration-needs-fix", "d93f0b",
          "Registration failed a check; the bot reply says what to change"),
    MAINTAINER: ("needs-maintainer", "fbca04",
                 "Not a registration the bot merges; a maintainer will look"),
}


class Skip(Exception):
    """Say nothing and look again on the next run."""


def run(*args, check=True):
    proc = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])}: {proc.stderr.strip()[:500]}")
    return proc.stdout


def gh(*args):
    return run("gh", *args)


def git(*args):
    return run("git", *args)


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def open_pull_requests():
    out = gh("api", "--paginate",
             f"repos/{repo()}/pulls?state=open&base=main&sort=created&direction=asc&per_page=100",
             "--jq", ".[] | {number, draft, base: .base.ref, head: .head.sha, "
                     "author: .user.login}")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def fetch(number, sha):
    """Fetch main and the pull request; its head must still be `sha`."""
    git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main",
        f"+refs/pull/{number}/head:refs/pr/{number}")
    if git("rev-parse", f"refs/pr/{number}").strip() != sha:
        raise Skip("the head moved while it was being read")


def changes(sha, base="origin/main"):
    """[(status, mode, path)] of what merging `sha` would change, from git."""
    fork = git("merge-base", base, sha).strip()
    fields = git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", fork, sha).split("\0")
    out = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        _old, mode, _a, _b, status = meta.lstrip(":").split()
        out.append((status, mode, path))
    return out


def fold(name):
    """A display name reduced to what a reader would confuse."""
    text = unicodedata.normalize("NFKC", str(name)).casefold()
    return "".join(c for c in text if c.isalnum())


def existing_entrants(base="origin/main"):
    paths = [p for p in git("ls-tree", "--name-only", base, "entrants/").split()
             if REGISTRATION.fullmatch(p)]
    text = git("show", *(f"{base}:{p}" for p in paths)) if paths else ""
    docs, at, decoder = [], 0, json.JSONDecoder()
    while text[at:].strip():              # one JSON document after another
        at += len(text[at:]) - len(text[at:].lstrip())
        doc, at = decoder.raw_decode(text, at)
        docs.append(doc)
    if len(docs) != len(paths):
        raise RuntimeError(f"read {len(docs)} of {len(paths)} registrations")
    return docs


def validate(name, text, author, base="origin/main"):
    """Main's validator on the file's text, written to its own path as a new
    plain file and removed again. The path is known not to exist on `base`."""
    path = os.path.join(ROOT, name)
    with open(path, "x", encoding="utf-8") as f:
        f.write(text)
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "tools", "validate_submission.py"),
             "--author", author, "--base", base, name],
            cwd=ROOT, capture_output=True, text=True)
    finally:
        os.remove(path)
    report = (proc.stdout + proc.stderr).strip()
    if "SCHEMA NOT CHECKED" in report or "NOT checked" in report:
        raise RuntimeError("jsonschema is missing; refusing to judge without the schema")
    return proc.returncode == 0, report


def judge(changed, sha, author, base="origin/main"):
    """(state, detail, entrant_id) for one pull request's change."""
    if len(changed) != 1:
        return MAINTAINER, f"it changes {len(changed)} files, not one new registration", None
    status, mode, name = changed[0]
    match = REGISTRATION.fullmatch(name)
    if not match:
        return MAINTAINER, "the changed file is not entrants/<id>.json", None
    if status != "A":
        return MAINTAINER, "it edits or removes an existing registration", None
    if mode != "100644":
        return MAINTAINER, f"the file is not a plain file (mode {mode})", None
    if git("ls-tree", "--name-only", base, "--", name).strip():
        return FIX, f"{name} is already taken on main; pick another entrant_id", None
    if int(git("cat-file", "-s", f"{sha}:{name}")) > MAX_BYTES:
        return FIX, f"the file is larger than {MAX_BYTES} bytes", None
    try:
        text = git("show", f"{sha}:{name}")
    except UnicodeDecodeError:
        return FIX, "the file is not UTF-8 text", None

    valid, report = validate(name, text, author, base)
    if not valid:
        return FIX, report, None
    doc = json.loads(text)
    if doc["type"] != "participant":
        return FIX, 'an outside entrant registers with "type": "participant"', None
    if doc.get("route"):
        return MAINTAINER, "it asks the arena to call an endpoint", None
    if doc.get("status", "active") != "active":
        return MAINTAINER, "a new registration is not marked active", None
    if not any(not k.get("revoked") for k in doc.get("keys", [])):
        return FIX, 'it has no usable signing key in "keys"', None

    others = existing_entrants(base)
    keys = {k["public"] for k in doc["keys"]}
    if any(k["public"] in keys for o in others for k in o.get("keys", [])):
        return MAINTAINER, "its public key already belongs to another entrant", None
    shown = fold(doc["name"])
    if not shown or shown in {fold(x) for o in others for x in (o["name"], o["entrant_id"])}:
        return MAINTAINER, "its display name matches an existing entrant", None
    slug = re.sub(r"[^a-z0-9.]+", "-", unicodedata.normalize("NFKC", doc["name"]).lower())
    if validate_submission._reserved(slug.strip("-")):
        return MAINTAINER, "its display name is one the arena uses", None
    mine = sum((o.get("github") or "").lower() == author.lower() for o in others)
    if mine >= MAX_PER_LOGIN:
        return MAINTAINER, f"this account already has {mine} entrants", None
    return ACCEPTED, "", match.group(1)


def added_today(base="origin/main"):
    out = git("log", base, "--since=24 hours ago", "--diff-filter=A",
              "--name-only", "--format=", "--", "entrants/")
    return len(set(out.split()))


def quote(text):
    """Contributor-influenced text, made inert inside a code block."""
    return str(text)[-1500:].replace("`", "'").replace("@", "@\u200b")


def reply_body(state, author, sha, detail=""):
    """The one reply a pull request carries. Pure, so it is tested directly."""
    if state == ACCEPTED:
        text = (f"Thanks @{author}. Your registration passed every check and is "
                "merged into `main` automatically.\n\n"
                "Next: send signed forecasts with the private key that matches the "
                "public key in your file. The intake accepts your key after the "
                "next site update, usually within a few hours. Guide: "
                "https://social-simulation-arena.com/docs.html\n\n"
                "Your entrant appears on the board after its first scored question.")
    elif state == FIX:
        text = (f"Thanks @{author}. The registration did not pass yet, so it is "
                "not merged. Push a fix to this same pull request; it is checked "
                "again within about 15 minutes.\n\nWhat the check said:\n\n```\n"
                f"{quote(detail)}\n```\n\nCommon fixes:\n\n"
                f"- The `github` line must read `\"github\": \"{author}\"`, the "
                "account that opened this pull request. The form leaves it empty; "
                "filling it in confirms that this account owns the entrant.\n"
                "- The file name must be `<entrant_id>.json`.\n"
                "- Each key needs a unique `id`, `\"alg\": \"ed25519\"` and the "
                "44-character base64 public key ending in `=`.")
    else:
        text = (f"Thanks @{author}. The bot does not merge this pull request by "
                f"itself: {quote(detail)}. A maintainer will look at it.")
    return f"{MARKER}\n<!-- head:{sha} state:{state} -->\n{text}"


def our_reply(number):
    """(comment id, body) of the bot's reply on this pull request, or None."""
    out = gh("api", "--paginate", f"repos/{repo()}/issues/{number}/comments",
             "--jq", ".[] | {id, login: .user.login, body}")
    for line in out.splitlines():
        c = json.loads(line) if line.strip() else {}
        if c.get("login") == "github-actions[bot]" and MARKER in (c.get("body") or ""):
            return c["id"], c["body"]
    return None


def answer(number, state, author, sha, detail, old):
    body = reply_body(state, author, sha, detail)
    if old:
        gh("api", "-X", "PATCH", f"repos/{repo()}/issues/comments/{old[0]}",
           "-f", f"body={body}")
    else:
        gh("pr", "comment", str(number), "--body", body)
    name, color, desc = LABELS[state]
    gh("label", "create", name, "--color", color, "--description", desc, "--force")
    gh("pr", "edit", str(number), "--add-label", name,
       *sum((["--remove-label", LABELS[k][0]] for k in LABELS if k != state), []))


def merge(number, sha, entrant, author, received):
    # The subject is ours: a pull request title could carry "Closes #12".
    gh("pr", "merge", str(number), "--squash", "--match-head-commit", sha,
       "--subject", f"Register entrant {entrant} (#{number})",
       "--body", f"Received-At: {received}\nValidated at {sha[:12]}, by {author}")


def process(pr, received, dry_run=False, may_merge=True):
    """Handle one pull request; returns its state, or None if left alone."""
    number, sha, author = pr["number"], pr["head"], pr["author"]
    if pr["draft"] or pr["base"] != "main":
        return None
    fetch(number, sha)
    changed = changes(sha)
    if not any(path.startswith("entrants/") for _s, _m, path in changed):
        return None
    if author.lower() in validate_submission.MAINTAINERS:
        return None
    old = our_reply(number)
    if old and f"head:{sha} state:" in old[1] and f"state:{ACCEPTED} " not in old[1]:
        return None                       # answered at this commit already
    state, detail, entrant = judge(changed, sha, author)
    print(f"#{number} @{author}: {state} {quote(detail)}")
    if state == ACCEPTED and not may_merge:
        raise Skip("a merge limit is reached")
    if dry_run:
        return state
    if state == ACCEPTED:
        # Merge first: a reply that says "merged" must be true.
        merge(number, sha, entrant, author, received)
    answer(number, state, author, sha, detail, old)
    return state


def sweep(dry_run=False, only=None):
    received = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    room = min(MAX_PER_RUN, MAX_PER_DAY - added_today())
    failed = 0
    for pr in open_pull_requests():
        if only and pr["number"] != only:
            continue
        try:
            if process(pr, received, dry_run, may_merge=room > 0) == ACCEPTED:
                room -= 1
        except Skip as why:
            print(f"#{pr['number']}: left for the next run ({why})")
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
                    help="judge and print; no reply, label or merge")
    args = ap.parse_args(argv)
    return sweep(args.dry_run, args.pr)


if __name__ == "__main__":
    raise SystemExit(main())
