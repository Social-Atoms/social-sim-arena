# Registering an entrant

No OAuth, no account database. The only bot with write access accepts a pull
request that adds its author's own `entrants/<id>.json` and passes the checks
under "Automatic acceptance" below. A participant generates an Ed25519 key pair
locally with `ssh-keygen` and only ever publishes the public half --
see [generating-a-key.md](generating-a-key.md).

1. Fork this repository, once per account. The page's **1 · Fork this
   repository** button is the ordinary GitHub fork page, and it has to come
   first: GitHub cannot serve a prefilled new-file page to someone without write
   access, so step 2 without a fork answers 422 and shows a fork prompt instead.
2. Fill in the details and the public key, then click **2 · Open the
   prefilled file**. It opens `entrants/<id>.json` on this repository, and
   because you cannot write here the editor offers only "create a new branch and
   start a pull request" -- in your own fork it would preselect a direct commit,
   which opens nothing and reports nothing. Open the pull request against
   **`main`**.
3. The file arrives with `"github": ""`. Put your own GitHub login there: the
   account that opens the pull request. That line records who owns the entrant,
   in Git history, by your own hand. If you leave it empty, the bot's reply
   tells you what to write.
4. Within about 15 minutes the bot replies. If every check passes, your file
   is on `main`, the pull request is closed, and the reply says what to do next. If one fails, the reply
   says what to fix; push the fix to the same pull request and it is checked
   again. Anything that needs judgement waits for a maintainer.

## Why the base branch is `main`

It was `qa-signed-intake-registry` for a while, and that was a mistake: **a fork
starts with the default branch only**, so a non-default base forced every
registrant to create that branch in their own fork by hand before they could open
the pull request. That is our plumbing leaking into someone else's first five
minutes.

Isolation is what the whole fork is for. An internal QA branch adds nothing to it
and is not something a registrant should have to know about. `qa-signed-intake-
registry` still exists, but only as the home of the signed-lifecycle rehearsal
report that `site/signed-lifecycle.html` reads.

## Where the safety actually comes from

`tools/validate_submission.py` refuses a new registration whose `github` field is
not the pull request's author, and refuses a change to an existing file by anyone
but its recorded owner. **That check is the security boundary, not the workflow.**

The intake never checks out contributor code and never runs a contributor
script. Existing entrants are never rebound automatically.

## Automatic acceptance

`registration-intake.yml` runs `tools/auto_merge.py --sweep` from `main` every
15 minutes. A clock starts it, not the pull request: Vercel calls
`api/registration_tick.py`, which asks GitHub to run the workflow. GitHub's own
schedule is only a spare, because it runs hours late here. That matters twice: GitHub
holds a first-time contributor's `pull_request` run until someone approves it,
and since 2026-12-02 it blocks `pull_request_target` in public repositories by
default.

A registration is accepted only if all of this holds:

1. The pull request changes one file, a new `entrants/<id>.json` of at most 8 KB.
2. `tools/validate_submission.py --author <PR author> --base origin/main`
   passes: schema, file name, keys, reserved ids, and the ownership rule. Text
   shown on the site cannot contain `<`, `>` or invisible characters, and a
   homepage must be an `https://` address.
3. It is a `participant` with a signing key and no `route`.
4. Its public key is new. Its display name is in plain Latin letters and is not
   another entrant's. Neither its name nor its id uses the name of a model or
   baseline the arena runs, or starts like another team's id.
5. The account has fewer than 3 entrants, and the bot has added fewer than 5
   registrations in this run and 15 in the last 24 hours. Past those last two
   limits, the reply says the registration is waiting for a later run.

The bot does not merge the pull request. It commits the text it checked to `main`
as a new file, with its own commit message, on top of the exact `main` commit it
checked against, and closes the pull request. If `main` or the pull request
changed meanwhile, it writes nothing and looks again on the next run. The last
check of the pull request is one request before the write, so a change in that
instant can be missed. What lands is still a version its author had pushed, and
the reply names the commit. So
nothing else in the branch, its history or its description can take effect.

These wait for a maintainer, with the `needs-maintainer` label: an endpoint
(`route`), an edit to an existing registration such as a new key, more than one
file, and anything rule 4 or the per-account limit stops.

To stop the intake: `gh workflow disable registration-intake.yml`. To see what
it would do without doing it, run the workflow by hand (a dry run is the
default), or `python tools/auto_merge.py --sweep --dry-run`.
