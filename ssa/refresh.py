"""Build site/data.json from live sources.

Run:  python -m ssa.refresh
Cron: .github/workflows/refresh.yml runs this every six hours and commits the
result.

Everything the entry page shows comes from this file: live tracker values
(Silver Bulletin poll CSVs, Michigan's own table with FRED as fallback,
VoteHub for the Congress and Supreme Court trackers), round status computed against the clock, and baseline
forecasts (persistence, trend) computed from the real series.
"""
import concurrent.futures
import subprocess
import threading
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

from .adapters import aaii, silverbulletin, umich
from . import health
from . import provenance
from . import reliability
from . import seal
from . import stamps
from . import average, backtest, baselines, batches, domains, envfile, harness, scoring, sharecard
from . import participants
from . import profile_round
from . import ranking_round
from . import season as season_rules
from . import series as series_registry
from . import task_registry
from . import season0
from . import urban
from . import entrant_status

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUESTIONS = os.path.join(ROOT, "questions", "season0.json")
RESOLVED = os.path.join(ROOT, "resolutions", "resolved.json")
FORECASTS = os.path.join(ROOT, "forecasts")
ENTRANTS = os.path.join(ROOT, "entrants")
OUT = os.path.join(ROOT, "site", "data.json")
OPERATOR = os.path.join(ROOT, "site", "operator.json")
LOCKS = os.path.join(ROOT, "locks")

# How much history a lock snapshot keeps. The nulls need persistence (1 point),
# trend (8), climatology (24) and ewma (all, but at alpha 0.4 a point 60 back
# contributes ~1e-13). Sixty is bounded and lossless in practice.
LOCK_SNAPSHOT_POINTS = 60

UMICH_NEXT_RELEASE = "2026-08-14T14:00:00Z"  # preannounced; cron updates after each release
UMICH_COMPOSITE_FORMAT = "ssa.umich.raw.v1"
SB_MAX_OBSERVATION_AGE_DAYS = 21


def encode_umich_composite(finals_raw, preliminary_raw):
    """Canonical bytes containing both exact UMich response bodies.

    Michigan's published series is the merge of two distinct official files.
    A provenance vintage containing only ``tbmics.csv`` cannot safely recreate
    a preliminary release.  Store both verbatim bodies, with their semantic
    URLs, in one hash-covered envelope so one manifest row is still the atomic
    source vintage.
    """
    if not isinstance(finals_raw, str) or not finals_raw.strip():
        raise RuntimeError("umich: finals raw body is missing")
    if not isinstance(preliminary_raw, str) or not preliminary_raw.strip():
        raise RuntimeError("umich: preliminary raw body is missing")
    document = {
        "format": UMICH_COMPOSITE_FORMAT,
        "parts": {
            "finals": {"url": umich.URL, "body": finals_raw},
            "preliminary": {
                "url": umich.PRELIM_URL, "body": preliminary_raw,
            },
        },
    }
    return (json.dumps(document, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def parse_umich_composite(raw):
    """Re-parse a hash-validated UMich composite through both live parsers."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        document = json.loads(raw)
    except (UnicodeDecodeError, TypeError, ValueError) as error:
        raise RuntimeError(
            "umich: archived source is not a valid raw-body composite") from error
    if not isinstance(document, dict) or document.get("format") != \
            UMICH_COMPOSITE_FORMAT:
        raise RuntimeError("umich: archived source has the wrong composite format")
    parts = document.get("parts")
    if not isinstance(parts, dict) or set(parts) != {"finals", "preliminary"}:
        raise RuntimeError(
            "umich: archived composite must contain finals and preliminary bodies")

    def body(name, expected_url):
        part = parts.get(name)
        if not isinstance(part, dict) or set(part) != {"url", "body"}:
            raise RuntimeError(f"umich: malformed {name} composite part")
        if part.get("url") != expected_url:
            raise RuntimeError(
                f"umich: archived {name} URL {part.get('url')!r} does not "
                f"match {expected_url!r}")
        value = part.get("body")
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"umich: archived {name} raw body is missing")
        return value

    finals = umich.parse(body("finals", umich.URL))
    preliminary = umich.parse_prelim(
        body("preliminary", umich.PRELIM_URL))
    if not finals:
        raise RuntimeError("umich: archived finals body parsed to zero rows")
    if not preliminary:
        raise RuntimeError("umich: archived preliminary body parsed to zero rows")
    rows = umich.merge(finals, preliminary)
    if not rows:
        raise RuntimeError("umich: archived composite parsed to zero rows")
    return rows


def validate_silverbulletin_rows(name, rows, *, today=None):
    """Validate every registered derivation and the sheet's observation age.

    Google can return an old but structurally valid published sheet with HTTP
    200, and wrapper/timestamp bytes may change even while its poll rows stay
    frozen.  Recording those bytes first resets the provenance change clock and
    hides the outage.  The newest meaningful field end must therefore pass a
    generous cadence guard before ``provenance.record`` is allowed to run.
    """
    if name not in {"sb_approval", "sb_generic"}:
        raise ValueError(f"unknown Silver Bulletin source {name!r}")
    record_builder = (silverbulletin.approval_polls
                      if name == "sb_approval" else
                      silverbulletin.generic_ballot_polls)
    newest = None
    for series_id, spec in series_registry.SERIES.items():
        if spec["source"] != name:
            continue
        filters = spec.get("filters") or {}
        records = record_builder(rows=rows, **filters)
        built = silverbulletin.to_series(records, spec["value"])
        if not built:
            raise RuntimeError(
                f"{series_id} built to zero points; refusing an incomplete "
                "source extraction")
        newest_for_series = max(record["end_date"] for record in records)
        newest = max(newest, newest_for_series) if newest else newest_for_series
    if newest is None:
        raise RuntimeError(
            f"{name} has no registered meaningful observations; refusing an "
            "incomplete source extraction")
    clock = today or datetime.now(timezone.utc).date()
    if isinstance(clock, datetime):
        clock = clock.date()
    if health.has_ended(name, clock):
        # A final archive is judged against the day its subject ended, so a
        # complete one passes for good and a truncated one still fails.
        clock = health.ENDED[name]
    age = (clock - newest).days
    if age > SB_MAX_OBSERVATION_AGE_DAYS:
        raise RuntimeError(
            f"{name} HTTP 200 but newest observation is {newest.isoformat()}, "
            f"{age} days old: frozen page exceeds the "
            f"{SB_MAX_OBSERVATION_AGE_DAYS}-day freshness limit; refusing to "
            "archive changing wrapper bytes as a new release")
    return rows


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def poll_history(polls, key="value"):
    """One point per field date. When a pollster posts several variants for the
    same date (adults and registered voters), prefer the adults line."""
    by_date = {}
    for p in polls:
        d = p["date"].isoformat()
        if d not in by_date or p.get("population") == "a":
            by_date[d] = p[key]
    return [{"date": d, "value": by_date[d]} for d in sorted(by_date)]


def build_series(approval, generic, umich, sources=None, *,
                 unavailable_sources=(), isolate_failures=False,
                 source_diagnostics=None):
    """All target series used by rounds, as [{date, value}] oldest first.

    The registered trackers come from ssa/series.py, which is the single place
    a series and its filters are declared. `generic_ballot_margin` is derived
    here instead: it is not a published tracker but this pipeline's own weekly
    adjusted average, which the midterm special resolves against.
    """
    built = series_registry.build_all(
        sources, unavailable_sources=unavailable_sources,
        isolate_failures=isolate_failures,
        diagnostics=source_diagnostics)
    if isolate_failures:
        out, source_failures = built
    else:
        out, source_failures = built, None
    out = dict(out)
    generic_available = bool(generic) and not (
        isolate_failures and "sb_generic" in source_failures)
    anchor = generic[-1]["date"] if generic_available else date.today()
    # weekly adjusted-average history for the midterm margin special
    margin_hist = []
    for weeks_back in range(12, -1, -1):
        asof = anchor.fromordinal(anchor.toordinal() - 7 * weeks_back)
        val, _ = average.adjusted_average(generic if generic_available else [], asof)
        if val is not None:
            margin_hist.append({"date": asof.isoformat(), "value": round(val, 2)})
    if margin_hist:
        out["generic_ballot_margin"] = margin_hist
    return (out, source_failures) if isolate_failures else out


def build_trackers(approval, generic, series, next_umich_release=None,
                   umich_source=None):
    # Anchor each average at its source's real freshness, not the wall clock.
    # Even a same-day source is behind the field dates it reports, so every
    # number is labelled with the date it is actually as of.
    def latest(s):
        return s[-1] if s else None

    t = {}
    if approval:
        asof_app = approval[-1]["date"]
        app_avg, app_n = average.adjusted_average(approval, asof_app)
        app_prev, _ = average.adjusted_average(
            approval, asof_app.fromordinal(asof_app.toordinal() - 30))
        t["trump_approval_avg"] = {
            "label": "Trump approval, adjusted average",
            "unit": "% approve",
            "value": round(app_avg, 1),
            "asof": asof_app.isoformat(),
            "delta_30d": (round(app_avg - app_prev, 1)
                          if app_prev is not None else None),
            "n_polls_window": app_n,
            "source": ("Silver Bulletin poll database, house-effect adjusted "
                       "here, 21-day window"),
        }
    if generic:
        asof_gen = generic[-1]["date"]
        gen_avg, gen_n = average.adjusted_average(generic, asof_gen)
        gen_prev, _ = average.adjusted_average(
            generic, asof_gen.fromordinal(asof_gen.toordinal() - 30))
        t["generic_ballot_avg"] = {
            "label": "2026 generic ballot, adjusted average",
            "unit": "margin, Dem minus Rep",
            "value": round(gen_avg, 1),
            "asof": asof_gen.isoformat(),
            "delta_30d": (round(gen_avg - gen_prev, 1)
                          if gen_prev is not None else None),
            "n_polls_window": gen_n,
            "source": ("Silver Bulletin poll database, house-effect adjusted "
                       "here, 21-day window"),
        }
    yg = latest(series.get("yougov_approval") or [])
    if yg:
        t["yougov_approval"] = {
            "label": "Economist/YouGov, latest wave",
            "unit": "% approve",
            "value": yg["value"],
            "asof": yg["date"],
            "source": "Silver Bulletin poll database (poll-level)",
        }
    yg_rv = latest(series.get("yougov_rv_approval") or [])
    if yg_rv:
        t["yougov_rv_approval"] = {
            "label": "Economist/YouGov registered voters, latest wave",
            "unit": "% approve",
            "value": yg_rv["value"],
            "asof": yg_rv["date"],
            "source": "Silver Bulletin poll database (poll-level)",
        }
    mc = latest(series.get("mc_approval") or [])
    if mc:
        t["mc_approval"] = {
            "label": "Morning Consult, latest wave",
            "unit": "% approve",
            "value": mc["value"],
            "asof": mc["date"],
            "source": "Silver Bulletin poll database (poll-level)",
        }
    um = latest(series.get("umich_sentiment") or [])
    if um:
        t["umich_sentiment"] = {
            "label": "Michigan consumer sentiment",
            "unit": "index",
            "value": um["value"],
            "asof": um["date"],
            "next_release": next_umich_release or UMICH_NEXT_RELEASE,
            "source": umich_source or series_registry.MICHIGAN_SOURCE,
        }
    return t


def next_release_for(season, tracker, now):
    """Next scheduled release for a tracker, from the season file itself."""
    upcoming = [r["release_at"] for r in season["rounds"]
                if r["tracker"] == tracker and parse_iso(r["release_at"]) > now]
    return min(upcoming) if upcoming else None


def round_status(r, resolved, now):
    if r["round_id"] in resolved:
        return "resolved"
    # `open` means a participant can still file, which ends at the round's own
    # close. Read through `batches.effective_deadline` rather than `lock_at`
    # directly, so the page and the validator can never disagree about it.
    if now < batches.effective_deadline(r["lock_at"]):
        return "open"
    if now < parse_iso(r["release_at"]):
        return "locked"
    return "awaiting_resolution"


def lock_snapshot_path(round_id):
    if round_id.startswith("consumer-"):
        from . import consumer
        return str(consumer.DEFAULT_ARCHIVE / "locks" / (round_id + ".json"))
    return os.path.join(LOCKS, round_id + ".json")


def read_lock_snapshot(round_id):
    path = lock_snapshot_path(round_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


# The elicitation conditions -- persona sampling, the forecasting protocol, the
# fixed news digest -- are off unless SSA_ELICITATION names them. They are
# opt-in rather than on by default because the persona arm alone is one call per
# simulated respondent per round, roughly two hundred times a normal entrant,
# and a refresh that quietly starts spending that is exactly the surprise this
# repository has already paid for once. Turning them on is one variable, in the
# workflow or the shell, and tools/estimate_arms.py prints the bill first.
#
# The switch takes a list, not a flag, because the arms differ in cost by two
# orders of magnitude: measured over a full season the news arm is about $8 and
# the persona arm about $39, and `1` used to buy both plus the protocol arm at
# once. Anyone who wanted only the cheap one had no way to say so, which is a
# bad shape for a switch whose entire job is to stop an unintended bill.
#
#   SSA_ELICITATION=news                  just the fixed news corpus
#   SSA_ELICITATION=news,superfc          two of them
#   SSA_ELICITATION=1 / all               every arm, as before
#   SSA_ELICITATION=only:web,web+superfc  the named arms and NOTHING else --
#                                         the base roster (zeroshot and
#                                         recent10, direct) stays home too
#
# Unset means none, which stays the default: nothing about merging this starts
# spending anything.
def elicitation_only(value=None):
    """True when SSA_ELICITATION says the named arms replace the base roster
    instead of joining it."""
    raw = (os.environ.get("SSA_ELICITATION") if value is None else value) or ""
    return raw.strip().startswith("only:")


def elicitation_variants(value=None):
    """Which elicitation arms this run files, from SSA_ELICITATION.

    Raises on an unknown name rather than silently filing nothing: a typo in a
    workflow variable is otherwise invisible until someone notices a leaderboard
    row that never appeared.
    """
    raw = (os.environ.get("SSA_ELICITATION") if value is None else value) or ""
    raw = raw.strip()
    if raw.startswith("only:"):
        raw = raw[len("only:"):].strip()
    if not raw or raw in ("0", "off", "false"):
        return ()
    if raw in ("1", "all"):
        return tuple(harness.ELICITATION_VARIANTS)
    want = tuple(v.strip() for v in raw.split(",") if v.strip())
    for v in want:
        # harness.cell raises on an unknown name and accepts a combination
        # like `news+superfc`, which is the whole point of the two axes.
        harness.cell(v)
    return want


def season_roster():
    """(entrant_id, model, variant) for every condition this run will file.

    Route A participants are appended last and only when they can actually be
    called -- registered, not revoked, and this run holding the arena's
    signing key. A run without the key leaves them out of the roster rather
    than queuing them and failing every six hours: the entrant has not gone
    wrong, we have not finished setting up, and a red run every cycle through
    a week of setup trains everyone to ignore the colour.
    """
    roster = [] if elicitation_only() else list(harness.season_entrants())
    want = elicitation_variants()
    if want:
        roster += list(harness.elicitation_entrants(variants=want))
    for entrant in participants.registered():
        if participants.callable_now(entrant)[0]:
            # The model/context/elicitation slots are ours, not theirs: what
            # generates a participant's answer is their business, and is
            # recorded in their registration's `method`.
            roster.append((entrant, "agent-api", "participant", "participant"))
    return roster


def _merge_snapshot(round_id, updates):
    """Read, merge, write. Returns True.

    Merging rather than replacing, because two different freezes write into
    this file -- the close freeze below and `freeze_for_answering` -- and a
    whole-file rewrite by either one silently drops the other's field.
    """
    body = read_lock_snapshot(round_id) or {}
    body.update(updates)
    path = lock_snapshot_path(round_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(body, f, indent=2, sort_keys=True)
        f.write("\n")
    return True


def freeze_for_answering(r, field, value, now):
    """What the entrants were handed for this round, frozen once and for all
    when the call window opened. Returns it, or None if nothing was frozen.

    **This is the boundary a null must be built on.** Every endpoint is called
    inside `[window_opens_at, effective_deadline)`, and what it is handed is
    fixed when that window opens, so whoever is called first and whoever is
    retried last answer the same question. A null frozen at the *close*, up to
    a day later, is a ruler that read what the people it measures could not:
    on `mc-2026-w37-approval` the entrants were called on a history ending at
    40.0 while the persistence null had already read the 46.0 that landed
    inside the window.

    Written every refresh until the window opens and never again. It has to be
    an observation time rather than a date filter for the same reason
    `update_lock_snapshot` exists: a monthly value is dated by its month label
    and published weeks later, so no filter on `date` can tell "existed when
    the window opened" from "labelled before it".

    Returns None for a round whose window had already opened when this landed.
    The callers then fall back to the older, later boundary. That is the old
    behaviour on purpose: what a series looked like twelve hours ago cannot be
    reconstructed, and inventing it would be worse than saying so.

    `value` is never replaced by an empty one -- see `update_lock_snapshot` for
    the build that blanked a round's history in one pass.
    """
    previous = (read_lock_snapshot(r["round_id"]) or {}).get(field)
    if now >= batches.window_opens_at(r["lock_at"]):
        return previous                   # frozen, or never taken
    if not value and previous:
        return previous
    _merge_snapshot(r["round_id"], {
        "round_id": r["round_id"],
        "lock_at": r["lock_at"],
        field: value,
        "answer_frozen_at": iso(now),
    })
    return value


def update_lock_snapshot(r, hist, now):
    """Record the history a round had at its close, while it is still open.

    Filtering by `date < lock_at` does not actually freeze anything for a
    monthly series, because the point's date is its month label, not its
    publication day: Michigan's August value is dated 2026-08-01 and published
    on the 14th, so a round locking on the 12th would absorb the very answer it
    is scored against the moment it appeared. The dates cannot distinguish
    "existed at lock" from "labelled before lock"; only observation time can.

    So while a round is open every refresh overwrites its snapshot, and after
    `batches.freeze_at` nothing touches it again. The last write before that
    moment is the freeze, and it is a committed artifact rather than something
    recomputed from data that has since changed underneath it.

    **This one answers "what had been published by the time answering
    stopped".** That is what `resolve.candidate` needs, to tell the round's
    answer from history it already had. It is *not* the boundary the nulls are
    built on -- that is `freeze_for_answering`, up to a day earlier, because
    entrants stop being handed new history when the window opens rather than
    when it closes.

    Empty history is never written over a snapshot that has some. A series
    missing from the map produces `hist == []`, which is a caller with an
    incomplete map -- not a tracker whose history disappeared -- and writing it
    destroys the one record of what the round's nulls saw. It has happened:
    a build that omitted `generic_ballot_margin` blanked that round's snapshot
    in one pass.
    """
    if now >= batches.freeze_at(r["lock_at"]):
        return False                      # frozen; never rewritten
    if not hist and (read_lock_snapshot(r["round_id"]) or {}).get("history"):
        return False                      # never trade a real freeze for nothing
    return _merge_snapshot(r["round_id"], {
        "round_id": r["round_id"],
        "series": r["series"],
        "lock_at": r["lock_at"],
        "observed_at": iso(now),
        "history": hist[-LOCK_SNAPSHOT_POINTS:],
    })


def build_rounds(season, series, resolved, now, ranking_obs=None):
    """Returns (rounds, history_by_round).

    The history is the slice frozen at the effective participant deadline;
    both baselines and the model harness condition on it, so entrants and nulls
    see one series. For pre-cutover rounds that boundary remains ``lock_at``.

    `ranking_obs` is {round_id: the source's own history of ordered lists} for
    ranking rounds, which read a different kind of record than a scalar series
    and cannot be looked up in `series`. Passed in rather than fetched here so
    that this function stays free of network calls: `main` gathers it once, with
    fetching on, and a test hands over a fixture.
    """
    out = []
    hist_by_round = {}
    for r in season["rounds"]:
        row = {k: r[k] for k in ("round_id", "tracker", "series", "question", "unit",
                                  "release_at", "release_estimated", "lock_at", "resolve")}
        # The submission questionnaire renders a type-specific answer control.
        # Keep the type and any type-specific answer metadata in the public
        # payload rather than forcing the browser to re-read season0.json or
        # infer a contract from the unit/question wording. Older definitions
        # predate target_type and are numeric distributions.
        row["target_type"] = r.get("target_type", "continuous_normal")
        # Which reference ranks the round (ssa/baselines.zero_point). Copied
        # only when set, so every existing round's payload is unchanged.
        if "zero_point" in r:
            row["zero_point"] = baselines.zero_point_name(r)
            # A spec object travels with the row, so the leaderboard and
            # every reader of the payload score on the rule the round named.
            if isinstance(r["zero_point"], dict):
                row["zero_point_spec"] = baselines.zero_point_spec(r)
        # An unscored pilot (ssa/season.is_pilot) carries its two fields so the
        # site can label it; copied only when set, so every other round's
        # payload is unchanged.
        # The scoring rule the round was opened under (scoring.round_rule).
        # Copied only when set, so every existing round's payload is unchanged.
        if r.get("scoring"):
            row["scoring"] = r["scoring"]
        if season_rules.is_pilot(r):
            row["scored"] = False
            row["pilot"] = r["pilot"]
        row["deadline"] = iso(batches.effective_deadline(r["lock_at"]))
        # When this round is listed, and which week it displays under. The
        # deadline is its own lock; the week is only how the site groups it,
        # and is null for a round older than the calendar. Published rather
        # than derived in the browser: a page that recomputes "which Monday"
        # owns a second copy of `ssa/batches.py` and drifts the first time the
        # calendar moves.
        row["published_at"] = iso(batches.published_at(r["lock_at"]))
        row["horizon_days"] = round(
            batches.horizon_days(r["lock_at"], r["release_at"]), 3)
        row["batch_id"] = (batches.batch_of(r["lock_at"])
                           if batches.governed_by_batch(r["lock_at"]) else None)
        # What the question is *about*, as opposed to what shape its answer
        # takes (`target_type`) or who published the figure (`tracker`). The
        # board groups on this, and it is published rather than derived in the
        # browser for the reason `batch_id` is: a second copy of the taxonomy
        # in a page drifts the first time a series is reassigned.
        # `strict=False`: an unplaced series is published by name rather
        # than stopping the run. `tests/test_domains.py` is the gate that
        # keeps one from ever getting this far.
        row["domain"] = domains.domain_of(r["series"], strict=False)
        if "consumer" in r:
            from . import consumer_round
            row["consumer"] = dict(consumer_round.spec_for(r))
            row["attribution"] = consumer_round.ATTRIBUTION[r["consumer"]["source"]]
            for key in ('publisher', 'methodology', 'cadence'):
                if r.get(key):
                    row[key] = r[key]
        for k in ("cells", "options"):
            if k in r:
                row[k] = list(r[k])
        row["status"] = round_status(r, resolved, now)
        if ranking_round.is_ranking(r):
            # None of the scalar branch below, and no lock snapshot. A ranking
            # round's target is a list, so `series` holds no entry for it and
            # the branch would write a snapshot whose `history` is `[]` on every
            # refresh -- a file claiming a freeze that records nothing. The
            # freeze that does apply is the date filter in
            # `ranking_round.frozen_history`, exact here for the reason
            # `attach_ranking` gives.
            attach_ranking(row, r, (ranking_obs or {}).get(r["round_id"]), now)
            hist_by_round[r["round_id"]] = []
            if r["round_id"] in resolved:
                row["resolution"] = resolved[r["round_id"]]
            out.append(row)
            continue
        # Baselines are frozen where the entrants answered -- when the call
        # window opened -- and only history strictly before the close counts.
        # Three reasons, and the third is why this is the window rather than
        # the close.
        #
        # Contamination: once a release lands in the series, a null built from
        # it would contain the outcome it is scored against.
        #
        # Comparability: the headline metric divides the entrant's CRPS by this
        # null's, so a null frozen anywhere later than the entrants answered
        # hands the denominator series the numerator never saw.
        #
        # And that is not hypothetical at a day's granularity: on
        # `mc-2026-w37-approval` the entrants were called on a history ending at
        # 40.0, and the persistence null had read the 46.0 that landed inside
        # the window. Every entrant was scored against a ruler that had seen the
        # answer move and they had not.
        close = batches.freeze_at(r["lock_at"])
        opens = batches.window_opens_at(r["lock_at"])
        lock_date = close.strftime("%Y-%m-%d")
        if "consumer" in r:
            live = consumer_round.history(r, before=min(now, opens))
        else:
            live = [p for p in (series.get(r["series"]) or []) if p["date"] < lock_date]
        # Runs until the close, so `history` -- what `resolve` needs -- stays
        # current after the window has shut.
        update_lock_snapshot(r, live, now)
        handed = freeze_for_answering(r, "answer_history",
                                      live[-LOCK_SNAPSHOT_POINTS:], now)
        if now < opens:
            hist = live                       # nobody has been called yet
        else:
            # In the window or past the close: whatever the entrants were
            # handed. Failing that -- a round whose window had already opened
            # when the two freezes were separated -- the close snapshot, and
            # failing that the date filter, which is only for rounds predating
            # snapshots and carries the flaw update_lock_snapshot describes.
            snap = read_lock_snapshot(r["round_id"]) or {}
            hist = handed or snap.get("history") or live
            row["history_source"] = (
                "window snapshot" if handed else
                "lock snapshot" if snap.get("history") else
                "date filter (pre-snapshot round)")
        hist_by_round[r["round_id"]] = hist
        if len(hist) >= 3:
            target = r["release_at"][:10]
            row["baselines"] = baselines.all_baselines(hist, target)
            # Season 1+: where persistence is only a displayed null (the
            # round ranks on its own reference), give it a measured sd
            # instead of 1.5, which is a point forecast on a count.
            if (r.get("season", 0) >= 1
                    and baselines.zero_point_name(r) != "persistence"):
                row["baselines"]["persistence"] = \
                    baselines.persistence_measured(hist)
            row["scoreable"] = True
            attach_zero_point(row, r, hist, now)
        else:
            row["baselines"] = None
            # Named rather than merely empty. Skill is defined as a ratio
            # against persistence, so a round with no series has no denominator
            # and can never produce the benchmark's headline number -- however
            # many forecasts it collects, and even if a human resolves it by
            # hand. Saying so in the payload keeps the pages from advertising a
            # question the arena cannot grade, and keeps the count of scoreable
            # rounds honest in the paper.
            row["scoreable"] = False
            row["baseline_note"] = (
                "no machine-readable series for this tracker: forecasts are "
                "collected and hashed, but cannot be scored, because skill is "
                "measured against a persistence baseline this round has none of")
        # A profile round is answered as a vector, so a scalar null cannot be
        # its denominator: `baselines` is cleared and the per-cell persistence
        # under `profile` replaces it. Clearing it is also what keeps the
        # scalar paths off this round -- `build_leaderboard` and the scalar
        # baseline filing both key on `baselines` being present.
        if profile_round.is_profile(r):
            attach_profile(row, r, series, now)
        else:
            attach_lock_reference(row, r, now)
        if r["round_id"] in resolved:
            row["resolution"] = resolved[r["round_id"]]
        out.append(row)
    return out, hist_by_round


def attach_profile(row, r, series, now=None):
    """Attach the profile block: the round's cells and their frozen nulls.

    **The date filter alone is a day too coarse.** It is exact about what a
    cell's series *is*: the Civiqs cells are the daily dashboard, archived every
    day under the date it was read, so label and observation are the same day,
    and a point dated on or after the close is excluded from every null. What a
    date cannot say is what time of day a point appeared, and the call window is
    shorter than a day. A cell point dated the day before the close, archived
    in the evening, sits inside the window: the null reads it and an endpoint
    called that afternoon did not. That is the same inequality the scalar branch
    fixed, on the round type this module calls the headline one.

    So the per-cell history is frozen by observation time too
    (`freeze_for_answering`), and only falls back to the date filter for a round
    whose window had already opened when this landed -- which is every round
    scored so far, so nothing published moves.

    The Economist/YouGov crosstab cells are weekly waves and need no snapshot
    either, for the same reason: a wave is dated by its own field end, an
    observation date, and enters the workbook within days of it. The wave a
    round scores is published after the close that froze it, so the strict `<`
    on the freeze date excludes it from every entrant's null. What the date
    filter cannot do on its own is keep the *previous* wave from resolving the
    round; `profile_round.resolution` adds the round's own seven-day wave
    window for that, and `ssa/series.py`'s crosstab block says where the series
    are declared.
    """
    cells = profile_round.cells_for(r)
    hist = profile_round.frozen_history(r, series, cells)
    block_source = None
    if now is not None:
        handed = freeze_for_answering(
            r, "answer_history_by_cell",
            {c: hist[c][-LOCK_SNAPSHOT_POINTS:] for c in cells}, now)
        if now >= batches.window_opens_at(r["lock_at"]):
            # Every cell or none: a mixture of frozen and live cells is a
            # profile no entrant was ever shown, and the energy score reads the
            # vector as one thing.
            if handed and all(c in handed for c in cells):
                hist = {c: handed[c] for c in cells}
                block_source = "window snapshot"
            elif handed:
                block_source = "date filter (cells changed since the freeze)"
            else:
                block_source = "date filter (pre-snapshot round)"
    block = {
        "cells": list(cells),
        "labels": profile_round.labels_for(cells),
        "history_points": {c: len(hist[c]) for c in cells},
    }
    if block_source:
        block["history_source"] = block_source
    row["baselines"] = None
    try:
        block["baselines"] = {"persistence":
                              profile_round.reference_profile(r, hist, cells)}
        row["scoreable"] = True
        row.pop("baseline_note", None)
    except ValueError as e:
        # Named rather than empty, for the reason the scalar branch gives: a
        # round with no denominator can never produce a skill number, however
        # many forecasts it collects.
        block["baselines"] = None
        row["scoreable"] = False
        row["baseline_note"] = str(e)
    row["profile"] = block


def attach_ranking(row, r, obs, now=None):
    """Attach the ranking block: the round's spec, its frozen history, its null.

    **The date filter is exact about the week and blind to the hour.** Neither
    source has the month-label gap snapshots were built for: a Wikipedia week is
    dated by the Sunday it ends and its seven daily counts are final within
    about two days, and a Trends week is dated by its Saturday and takes the
    value the earliest archived snapshot showed. Label and observation are the
    same week either way.

    But a week is archived at some moment, and about one archive in seven lands
    inside a round's call window. The null would read that week and an endpoint
    called before it arrived would not, so the observations are frozen by
    observation time as well (`freeze_for_answering`), exactly as the scalar and
    profile branches do. A round whose window had already opened when this
    landed keeps the date filter alone.

    A round whose sources cannot answer yet is named rather than dropped: it
    keeps collecting forecasts and says in `baseline_note` why it has no skill
    denominator, which is the treatment the scalar and profile branches give the
    same situation.
    """
    block = {}
    row["baselines"] = None
    try:
        spec = ranking_round.spec_for(r)
        block.update({k: spec[k] for k in
                      ("kind", "length", "loss", "week_start", "week_end")})
        for k in ("items", "rbo_p", "exclusions", "geo"):
            if k in spec:
                block[k] = spec[k]
        hist = ranking_round.frozen_history(r, obs)
        if now is not None:
            handed = freeze_for_answering(
                r, "answer_obs", hist[-LOCK_SNAPSHOT_POINTS:], now)
            if now >= batches.window_opens_at(r["lock_at"]):
                if handed:
                    hist = handed
                block["history_source"] = ("window snapshot" if handed else
                                           "date filter (pre-snapshot round)")
        block["history_weeks"] = len(hist)
        block["baselines"] = {
            "persistence": ranking_round.persistence_list(hist, spec)}
        row["scoreable"] = True
        row.pop("baseline_note", None)
    except (ValueError, RuntimeError) as e:
        block.setdefault("baselines", None)
        row["scoreable"] = False
        row["baseline_note"] = str(e)
    row["ranking"] = block


# Stop re-filing this long before the round closes. A refresh writes to the
# working tree, but the commit only lands minutes later; without the margin a
# run that starts just before the close could push a file that the merge-time
# audit then (correctly) rejects as late.
LOCK_MARGIN_SECONDS = 30 * 60

# One number, one forecast, bought at one fixed vantage point.
#
# Every entrant's forecast for a round is bought inside one window before that
# round closes: SSA_FILE_WINDOW_HOURS wide, 24 by default, ending
# LOCK_MARGIN_SECONDS before the close. A forecast stamped inside the window
# (`harness.filed_stamp`) is final -- data arriving afterwards does not reopen
# it -- so every entrant answers the same question from the same distance and a
# round costs one call per entrant per condition, ever.
#
# Everything the arena hands over is frozen at the window's opening: the
# history, the persistence null, and the news corpus (`information_asof`). So
# an entrant reached in the first minute and one retried in the last hour were
# shown the same thing, and the window bounds only what an entrant looks up for
# itself. Three days of that was a real advantage to whoever happened to be
# retried late, which is why the window is a day.
#
# The window spans ~4 six-hourly runs. Runs after the first are failure
# insurance: they buy a forecast that is still missing and never rewrite one
# that exists. SSA_BUY_BY_SECONDS, half the window by default, is the point
# after which an unstamped pre-window draft stands rather than being replaced.
#
# Baselines are exempt: they are free and the site shows them from listing.
# Web retrieval is scoped to the same window by construction, since the query
# turn cannot run before the window opens. FILE_WINDOW_SECONDS lives in
# harness because `_retrieve` and `filed_in_window` need it too.
FILE_WINDOW_SECONDS = harness.FILE_WINDOW_SECONDS
# The point inside the window after which an unstamped pre-window draft stands
# rather than being replaced. Derived from the window rather than set beside
# it: the two used to be three days and two days, and a window shorter than
# the boundary silently means "never replace a draft".
BUY_BY_SECONDS = float(os.environ.get("SSA_BUY_BY_SECONDS")
                       or FILE_WINDOW_SECONDS / 2)


def model_jobs_due(r, now):
    """True while the round's buy window (plus its insurance tail) is open.

    Measured back from the round's own close, so our models are called in the
    same window every external entrant is, and the retry tail stops
    `LOCK_MARGIN_SECONDS` before that close.
    """
    left = (batches.effective_deadline(r["lock_at"]) - now).total_seconds()
    return LOCK_MARGIN_SECONDS <= left <= FILE_WINDOW_SECONDS


def information_asof(r):
    """The fixed, already-observable boundary for shared context arms.

    Model buying starts ``FILE_WINDOW_SECONDS`` before the participant
    deadline. Freezing news at that window opening gives every entrant the
    same complete corpus, including entrants retried by a later refresh. Using
    the deadline (or the still-later lock) would request a future Wikipedia
    revision and freeze whichever partial page happened to exist at call time.
    """
    due = batches.effective_deadline(r["lock_at"])
    return iso(due - timedelta(seconds=FILE_WINDOW_SECONDS))


def job_still_due(r, path, now):
    """Whether this one entrant-forecast still needs buying.

    Three cases, in order: nothing on disk is bought whenever the round is
    due (that is the insurance tail working); a file stamped inside the
    window is final and never reopened; an unstamped file is a pre-window
    draft, replaced only while the window proper is open -- once the buy-by
    boundary passes, the draft is the insurance and it stands.
    """
    prev = read_available_forecast(path)
    if prev is None:
        return True
    if harness.filed_in_window(prev.get("notes"), r["lock_at"]):
        return False
    left = (batches.effective_deadline(r["lock_at"]) - now).total_seconds()
    return left >= BUY_BY_SECONDS

# Concurrent provider calls when filing forecasts. Each job is one call to one
# provider. Twenty was a handful per vendor while the roster spread across
# five of them; behind a single gateway it is the whole pool aimed at one host,
# and what actually protects that host is `harness.PROVIDER_LIMIT`, which is
# keyed on the endpoint rather than the model. Raise this to keep fast vendors
# busy; lower `SSA_PROVIDER_LIMIT` to stop any one endpoint being flooded.
#
# `or` rather than a dict default, for the reason `MAX_SPEND` states below: a
# workflow passing an unset repository variable delivers the empty string, and
# int("") raises at import -- before a single forecast is filed.
FILING_WORKERS = int(os.environ.get("SSA_FILING_WORKERS") or "20")

# What one refresh may spend before it refuses to run.
#
# The cache makes a normal refresh nearly free: over the seven days to
# 2026-08-17 there were 28 scheduled runs, and each entrant's forecast changed
# three or four times -- the cost of a new observation landing, not of the
# clock ticking. A full legitimate sweep, every open round times every entrant
# all missing at once, is a few dollars.
#
# So a run that prices much above that is not doing more work, it is failing to
# reuse. That happens when the prompt bytes change or the endpoint moves, and
# both are one merge away: `call_identity` and the prompt are the cache key, so
# editing either correctly invalidates every stored hash -- and on a six-hourly
# cron the bill repeats every six hours until a human looks. Nothing in this
# pipeline would have said so; the site would keep rendering and the forecasts
# would keep being right.
#
# The ceiling is deliberately well above any real sweep. It is a runaway brake,
# not a budget.
# `or` rather than a dict default: a workflow that passes an unset variable
# delivers the empty string, which is set-but-false, and float("") is a crash.
MAX_SPEND = float(os.environ.get("SSA_MAX_SPEND") or "10")

# Measured, not guessed: 278 in / 1,276 out per call, from the 2,058 calls in
# backtest/runs/ that carry a usage report. model_backtest's own estimator
# assumes 400/500, which understates the output side by two and a half times --
# at maximum reasoning effort the thinking *is* the output.
# Recalibrated 2026-08-18 from the first fill run's committed receipts
# (replies/): 1,029 calls averaged 4,641 output tokens against the 1,276 this
# constant previously assumed -- the reasoning-heavy entrants (deepseek-pro
# 15k, qwen 8k, kimi 3.9k) tripled the fleet mean, so an "estimated $10"
# ceiling was actually authorising ~$36. Until the estimator reads per-model
# averages out of replies/, this stays pinned to the measured fleet mean.
#
# **Stale in the safe direction since 2026-09-20.** 4,650 is the fleet mean
# from an era when the reasoning-heavy entrants sent a depth; none of them
# does now, and one measured round came back with 21 output tokens where max
# effort had spent 213. So the gate currently prices a call at roughly ten
# times what it costs, which makes it refuse earlier than it needs to -- it
# withholds the tail to the next run rather than overspending, so the error
# costs patience and never money. Recalibrate from `replies/` once a few runs
# of the new configuration have landed, and not by guessing before then: this
# constant is the only thing standing between a loop and the sponsor's
# balance.
EST_IN_TOKENS, EST_OUT_TOKENS = 300, 4650


def price_jobs(jobs, hist_by_round, read_forecast, news_for, prof_hist=None,
               rank_hist=None):
    """(jobs that would really call, estimated USD).

    Recomputes each job's input hash and compares it to what is already filed,
    which is exactly what `harness.forecast` will do a moment later -- so the
    number printed is the number about to be spent, not a guess about it.
    Anything this cannot price without a network round-trip is counted as
    billable, because the safe error is to over-report the bill.
    """
    from . import model_backtest
    billable, usd = [], 0.0
    for r, entrant, path in jobs:
        if participants.is_participant(entrant):
            # A Route A call bills the participant's own provider, not ours,
            # so it is genuinely $0 here. Named rather than reached by way of
            # the KeyError below, so "free" is a statement about who pays and
            # not a side effect of an id this module could not resolve.
            continue
        try:
            model, ctx, eli = harness.resolve(entrant)
        except KeyError:
            continue
        previous = read_available_forecast(path)
        notes = (previous or {}).get("notes") or ""
        try:
            if eli == "persona":
                raise ValueError("panel priced per respondent below")
            news = news_for(r) if ctx == "news" else None
            if profile_round.is_profile(r):
                # Same builder the filing pass uses, so a profile round that is
                # already answered prices as free rather than being counted
                # billable by the fallback below -- which would let a fully
                # cached headline round eat the whole spend ceiling.
                prompt = harness.build_profile_prompt(
                    r, (prof_hist or {}).get(r["round_id"]), ctx, eli, news=news)
            elif ranking_round.is_ranking(r):
                # Same builder the filing pass uses, for the same reason: an
                # already-answered ranking round must price as free rather than
                # falling through to the billable default below.
                prompt = harness.build_ranking_prompt(
                    r, (rank_hist or {}).get(r["round_id"]), ctx, eli, news=news)
            else:
                prompt = harness.build_prompt(
                    r, hist_by_round.get(r["round_id"]), ctx, eli, news=news)
            if f"in={harness.prompt_hash(entrant, prompt)}" in notes \
                    and not notes.startswith("MOCK"):
                continue                      # cached: free
        except Exception:                     # noqa: BLE001 - price it, do not skip it
            pass
        cin, cout = model_backtest.PRICING.get(model, (2.0, 10.0))
        calls = 1
        if eli == "persona":
            from . import personas
            calls = len(personas.panel())
        cost = calls * ((EST_IN_TOKENS / 1e6) * cin + (EST_OUT_TOKENS / 1e6) * cout)
        billable.append((r, entrant, path, cost))
        usd += cost
    return billable, usd


def affordable(billable, ceiling):
    """Split priced jobs into (buy, withhold) under a per-run ceiling.

    Jobs whose locks come soonest are bought first: a withheld forecast is
    only harmless while its round is still open, so the tail that waits for
    the next run must always be the tail with the most time left. Returns
    (jobs to run, jobs to withhold, dollars committed).

    This replaces an all-or-nothing gate that deadlocked: a backlog larger
    than one ceiling was withheld in full, six hours later the same backlog
    was estimated again and withheld again, and nothing ever drained.
    """
    buy, withhold, spent = [], [], 0.0
    for job in sorted(billable, key=lambda j: j[0]["lock_at"]):
        cost = job[3]
        if spent + cost > ceiling:
            withhold.append(job)
        else:
            spent += cost
            buy.append(job)
    return buy, withhold, spent


def nulls_for(r):
    """The round's reference forecasts, whatever shape the round takes.

    Scalar rounds keep theirs in `baselines`, profile rounds in
    `profile.baselines`, ranking rounds in `ranking.baselines` -- one accessor
    so the filing loop does not have to know, and so a round type added later
    cannot be silently skipped by a truthiness test on the wrong key.
    """
    if r.get("profile"):
        return (r["profile"] or {}).get("baselines") or {}
    if r.get("ranking"):
        return (r["ranking"] or {}).get("baselines") or {}
    return r.get("baselines") or {}


def _handed_history(r, now, field):
    """What the entrants were actually handed for this round, or None.

    Read-only: `attach_profile` and `attach_ranking` own the write, and this
    runs in the same pass. Writing here too would be harmless -- the snapshot
    merges -- but it would put two authors on one file for no reason.
    """
    if now is None or now < batches.window_opens_at(r["lock_at"]):
        return None
    return (read_lock_snapshot(r["round_id"]) or {}).get(field)


def profile_history_for(r, series, now=None):
    """{cell: history}, frozen to what the entrants were handed.

    **The date filter is not the freeze.** `frozen_history` drops points dated
    on or after the close, which is right, but it recomputes from whatever the
    series holds *now*. Once a round's call window is open the series can still
    move -- Civiqs republishes daily -- and then every six-hourly refresh built
    a different prompt, so the input hash changed and the round was bought
    again. Measured on `trends-basket-2026-09-19` and `wiki-top10-2026-09-20`:
    two paid calls per entrant where a scalar round of the same week took one.

    Cost was the smaller half. `attach_profile` computes the persistence null
    from the window snapshot while this handed the entrant the live filter, so
    from the moment the series moved the entrant and the null it is scored
    against were reading different histories -- and the comment below this one
    claimed the opposite.
    """
    if not profile_round.is_profile(r):
        return None
    cells = profile_round.cells_for(r)
    hist = profile_round.frozen_history(r, series, cells)
    handed = _handed_history(r, now, "answer_history_by_cell")
    # Every cell or none, for the reason `attach_profile` gives: a mixture of
    # frozen and live cells is a profile no entrant was ever shown.
    if handed and all(c in handed for c in cells):
        return {c: handed[c] for c in cells}
    return hist


def ranking_history_for(r, obs, now=None):
    """The observation weeks, frozen to what the entrants were handed.

    The ranking twin of `profile_history_for`, and broken the same way for the
    same reason: a Wikipedia week keeps accumulating inside the call window.
    """
    if not ranking_round.is_ranking(r):
        return None
    hist = ranking_round.frozen_history(r, obs)
    handed = _handed_history(r, now, "answer_obs")
    return handed if handed else hist


def ranking_source_name(round_):
    """A ranking feed is not the scalar source with a similar brand name."""
    kind = ((round_.get("ranking") or {}).get("kind") or "unknown")
    return {
        "wiki_top10": "ranking_wikitop",
        "trends_basket": "ranking_trends_basket",
    }.get(kind, f"ranking_{kind}")


def ranking_history_not_due(round_, now):
    """A future Wiki round has no history until its first week can be final.

    The requested history is the six weeks before the measured week.  A round
    far enough ahead can have *all* seven requested weeks in the future.  That
    is a scheduled wait, not a failed Wikimedia source attempt.
    """
    if (round_.get("ranking") or {}).get("kind") != "wiki_top10":
        return False
    try:
        spec = ranking_round.spec_for(round_)
        first_end = date.fromisoformat(spec["week_end"]) - timedelta(
            weeks=ranking_round.HISTORY_WEEKS)
    except (KeyError, TypeError, ValueError):
        # Malformed definitions still take the existing named failure path.
        return False
    return now.date() < first_end + timedelta(
        days=ranking_round.wikipedia_adapter.TOP_FINAL_LAG_DAYS)


def ranking_observations(season, fetch=True, *, with_failures=False,
                         with_degraded=False, now=None):
    """{round_id: the source's history of ordered lists} for every ranking round.

    The one place a ranking round touches its sources, and the only place that
    fetches. Wikipedia's daily top lists are free, keyless and reachable from
    anywhere, so a refresh fills the archive as it goes; Google Trends is not
    reachable from a datacenter address at all, so its fetch fails, says so, and
    `basket_weeks` serves the committed archive.

    A round whose sources cannot answer at all is recorded as an empty history
    rather than raising. `attach_ranking` turns that into a named, unscoreable
    round, which is the same treatment a scalar round with no series gets --
    and the alternative is one unreachable source stopping the whole refresh,
    with every other round's forecasts unfiled and its lock still coming.
    ``with_failures`` additionally returns the semantic source, affected round,
    and unusable error. ``with_degraded`` adds live-attempt errors for rounds
    that still have useful same-source archive history.  Those rows remain
    usable, but the operator source state must be stale/deadline-risk rather
    than silently healthy.
    """
    if with_degraded and not with_failures:
        raise ValueError("with_degraded requires with_failures")
    now = now or datetime.now(timezone.utc)
    out, failures, degraded = {}, [], []
    for r in (season or {}).get("rounds", []):
        if not ranking_round.is_ranking(r):
            continue
        if ranking_history_not_due(r, now):
            out[r["round_id"]] = []
            continue
        source = ranking_source_name(r)
        diagnostics = []
        try:
            rows = ranking_round.observations(
                r, fetch=fetch, diagnostics=diagnostics)
            if not rows:
                raise RuntimeError(
                    "no complete pre-lock ranking observation is available")
            out[r["round_id"]] = rows
            if diagnostics:
                degraded.append((source, r["round_id"], diagnostics))
        except Exception as e:                     # noqa: BLE001 - reported
            print(f"  ranking {r['round_id']}: no observations "
                  f"({type(e).__name__}: {e})")
            out[r["round_id"]] = []
            failures.append((source, r["round_id"], e))
    if with_degraded:
        return out, failures, degraded
    return (out, failures) if with_failures else out


def load_ranking_sources(season, run_status, *, fetch=True,
                         next_deadline=None, next_lock=None):
    """Load and account for ranking feeds without conflating their semantics."""
    groups = {}
    for definition in (season or {}).get("rounds", []):
        if ranking_round.is_ranking(definition) and not \
                ranking_history_not_due(definition, run_status.now):
            groups.setdefault(
                ranking_source_name(definition), []).append(
                    definition["round_id"])
    for name in sorted(groups):
        run_status.source_started(
            name, route=f"ssa.ranking:{name}",
            next_lock=next_lock, next_deadline=next_deadline)

    observations, faults, degradations = ranking_observations(
        season, fetch=fetch, with_failures=True, with_degraded=True,
        now=run_status.now)
    faults_by_source = {}
    for name, round_id, error in faults:
        faults_by_source.setdefault(name, []).append((round_id, error))
    degraded_by_source = {}
    for name, round_id, diagnostics in degradations:
        degraded_by_source.setdefault(name, []).append((round_id, diagnostics))

    source_failures = []
    for name, round_ids in sorted(groups.items()):
        failed = faults_by_source.get(name) or []
        degraded = degraded_by_source.get(name) or []
        if failed:
            combined = RuntimeError("; ".join(
                f"{round_id}: {type(error).__name__}: {error}"
                for round_id, error in failed))
            run_status.source_failed(
                name, combined, route=f"ssa.ranking:{name}",
                next_lock=next_lock, next_deadline=next_deadline,
                evidence="affected_rounds=" + ",".join(
                    round_id for round_id, _error in failed)
                + ("; degraded_archive_rounds=" + ",".join(
                    round_id for round_id, _items in degraded)
                   if degraded else ""))
            source_failures.append((name, combined))
        elif degraded:
            messages, evidence = [], []
            for round_id, items in degraded:
                for item in items:
                    error = item.get("error") if isinstance(item, dict) else item
                    messages.append(
                        f"{round_id}/{(item.get('scope') if isinstance(item, dict) else 'live')}: "
                        f"{type(error).__name__}: {error}")
                    if isinstance(item, dict) and item.get("archive_evidence"):
                        evidence.append(str(item["archive_evidence"]))
            run_status.source_degraded(
                name, RuntimeError("; ".join(messages)),
                route=f"ssa.ranking:{name}",
                next_lock=next_lock, next_deadline=next_deadline,
                archive_evidence=("; ".join(sorted(set(evidence))) or
                                  "same-source ranking archive used"))
        else:
            weeks = sum(len(observations.get(round_id) or [])
                        for round_id in round_ids)
            run_status.source_succeeded(
                name, route=f"ssa.ranking:{name}",
                evidence=(f"{weeks} complete weekly observations across "
                          f"{len(round_ids)} round(s)"),
                next_lock=next_lock, next_deadline=next_deadline)
    return observations, source_failures


def read_forecast(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except ValueError:
        return None


def read_available_forecast(path):
    """Plaintext forecast, or an arena-sealed one while the key is present."""
    got = read_forecast(path)
    if got is not None or not seal.enabled():
        return got
    rel = os.path.relpath(path, FORECASTS)
    round_id, filename = rel.split(os.sep, 1)
    entrant = filename[:-5] if filename.endswith(".json") else ""
    receipt_path = seal.path(round_id, entrant)
    if not os.path.exists(receipt_path):
        return None
    receipt = seal.read(receipt_path)
    return seal.open_receipt(receipt, signing_keys())[0]


def signing_keys():
    """Published keys, with the configured live key available immediately."""
    from . import signing
    keys = signing.published_keys()
    live = signing.live_signer()
    if live is not None:
        keys[live[1]] = signing.public_key_of(live[0])
    return keys


def validate_arena_forecast(round_def, body):
    """Apply the committed schema and the round's semantic answer contract."""
    import jsonschema
    with open(os.path.join(ROOT, "schema", "forecast.schema.json")) as fh:
        jsonschema.validate(body, json.load(fh))
    if body.get("round_id") != round_def.get("round_id"):
        raise ValueError("forecast round_id does not match the round")
    if profile_round.is_profile(round_def):
        profile_round.submission_cells(body, profile_round.cells_for(round_def))
    elif ranking_round.is_ranking(round_def):
        ranking_round.submission_list(body, ranking_round.spec_for(round_def))
    elif not isinstance(body.get("topline"), dict):
        raise ValueError("scalar round requires a topline distribution")


def file_arena_forecast(round_def, body, received_at, *, deadline, replace=False):
    """File an arena-collected answer without exposing it before the close."""
    path = os.path.join(FORECASTS, body["round_id"], body["entrant"] + ".json")
    validate_arena_forecast(round_def, body)
    if seal.eligible(deadline):
        if received_at >= deadline:
            raise seal.SealError("refusing to seal a forecast received after its deadline")
        return seal.seal_to_file(body, received_at=received_at, replace=replace)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(body, f, indent=2)
        f.write("\n")
    return path


def reveal_locked_forecasts(rounds, now):
    """Open receipts from an earlier commit after their real deadline."""
    if not seal.enabled():
        return 0
    revealed = 0
    keys = signing_keys()
    for r in rounds:
        deadline = batches.effective_deadline(r["lock_at"])
        if now < deadline:
            continue
        rdir = os.path.join(seal.SEALED, r["round_id"])
        for filename in sorted(os.listdir(rdir)) if os.path.isdir(rdir) else []:
            if not filename.endswith(".json"):
                continue
            receipt_path = os.path.join(rdir, filename)
            receipt = seal.read(receipt_path)
            try:
                received = datetime.fromisoformat(
                    receipt["received_at"].replace("Z", "+00:00"))
            except (KeyError, TypeError, ValueError) as err:
                raise seal.SealError(f"invalid receipt time in {receipt_path}") from err
            if received >= deadline:
                raise seal.SealError(f"late sealed forecast: {receipt_path}")
            target = os.path.join(FORECASTS, r["round_id"],
                                  receipt["entrant"] + ".json")
            existed = os.path.exists(target)
            seal.reveal_to_files(receipt_path, target, public_keys=keys)
            revealed += 0 if existed else 1
        # Raw replies, failures and model-selected search queries are equally
        # capable of exposing an answer. They become public only with it.
        from . import replies
        from .adapters import search as search_adapter
        replies.reveal_round(r["round_id"])
        search_adapter.reveal_round(r["round_id"])
    return revealed


def reveal_signed_forecasts(now):
    """Reveal participant-pushed forecasts from the protected sealed branch."""
    if os.environ.get("SSA_SIGNED_REVEAL_ENABLED") != "1":
        return 0
    from . import forecast_reveal
    try:
        identities = json.loads(os.environ["SSA_AGE_IDENTITIES"])
    except (KeyError, TypeError, ValueError) as err:
        raise seal.SealError("signed reveal identities are not configured") from err
    if not isinstance(identities, list) or not identities:
        raise seal.SealError("signed reveal identities are not configured")
    return forecast_reveal.reveal(
        ROOT, "refs/remotes/origin/sealed", identities, now=now, base="HEAD",
        sealed_tip="refs/remotes/origin/sealed")


def scoreable_forecast(forecast):
    """False for a labelled local placeholder, whatever its valid shape.

    ``SSA_ALLOW_MOCK=1`` remains useful for rendering a local site without
    credentials.  It must never turn that placeholder into a leaderboard row
    or a member of the crowd mixture: syntactic validity is not evidence that
    an entrant answered.
    """
    return bool(forecast) and not (
        (forecast.get("notes") or "").startswith("MOCK"))


def file_baseline_forecasts(rounds, hist_by_round, now, series=None,
                            ranking_obs=None, run_status=None):
    """Write every entrant's forecast for each open round.

    Returns (files_written, failures). Failures are messages, never mocks: a
    placeholder filed on error is a green workflow hiding a wrong model name.
    """
    written = 0
    failures = []
    jobs = []
    roster_cache = None

    def roster():
        nonlocal roster_cache
        if roster_cache is None:
            roster_cache = list(season_roster())
        return roster_cache

    def configured_route(entrant):
        try:
            return harness.route(entrant)
        except Exception as exc:                    # surfaced by the job too
            return f"unconfigured:{type(exc).__name__}"

    def observed_route(entrant, forecast):
        notes = (forecast or {}).get("notes") or ""
        matched = re.search(r"(?:^|[,; ]+)via=([^,; ]+)", notes)
        via = matched.group(1) if matched else None
        if via:
            try:
                return harness.route(entrant, via=via)
            except Exception:                       # route remains visible below
                return via
        return configured_route(entrant)

    def record_existing(r, entrant, path, forecast):
        if run_status is None or not scoreable_forecast(forecast):
            return
        run_status.entrant_queued(
            r["round_id"], entrant, lock_at=r["lock_at"],
            deadline=batches.effective_deadline(r["lock_at"]),
            route=observed_route(entrant, forecast),
            action="preserve the already-filed valid forecast")
        run_status.entrant_succeeded(
            r["round_id"], entrant,
            route=observed_route(entrant, forecast),
            artifact=os.path.relpath(path, ROOT))

    for r in rounds:
        if r["status"] != "open":
            continue
        deadline = batches.effective_deadline(r["lock_at"])
        # Batch deadlines can precede a round's lock by almost a week.  During
        # that interval the public round still says "open", but filing is
        # already closed.  Name every missing real answer as missed instead of
        # letting it disappear from a jobs list whose due predicate is false.
        if run_status is not None and now >= deadline:
            rdir = os.path.join(FORECASTS, r["round_id"])
            for entrant, _model, _ctx, _eli in roster():
                path = os.path.join(rdir, entrant + ".json")
                previous = read_available_forecast(path)
                if previous is None or not scoreable_forecast(previous):
                    run_status.entrant_missed(
                        r["round_id"], entrant, lock_at=r["lock_at"],
                        deadline=deadline, route=configured_route(entrant))
                else:
                    record_existing(r, entrant, path, previous)
        if (parse_iso(r["lock_at"]) - now).total_seconds() < LOCK_MARGIN_SECONDS:
            continue
        rdir = os.path.join(FORECASTS, r["round_id"])
        if not nulls_for(r):
            # A source failure removes only its series, which deliberately
            # leaves the affected round without a persistence denominator.
            # Hold those calls visibly; buying a model answer without the
            # frozen input it is meant to see is not a useful partial result.
            if run_status is not None and model_jobs_due(r, now):
                for entrant, _model, _ctx, _eli in roster():
                    path = os.path.join(rdir, entrant + ".json")
                    previous = read_available_forecast(path)
                    if scoreable_forecast(previous):
                        record_existing(r, entrant, path, previous)
                    else:
                        run_status.entrant_queued(
                            r["round_id"], entrant, lock_at=r["lock_at"],
                            deadline=deadline, route=configured_route(entrant),
                            next_retry=now + timedelta(hours=6),
                            action=("hold until this round has a validated source "
                                    "and persistence baseline; no provider call made"))
            continue
        os.makedirs(rdir, exist_ok=True)
        for name, fc in nulls_for(r).items():
            path = os.path.join(rdir, name + ".json")
            if r.get("profile"):
                # The null for a vector round is a vector: every cell where it
                # sat at the last release. Filed in the submission format so it
                # is scored by exactly the code an entrant's file goes through.
                answer = {"profile": {c: {"mean": v["mean"], "sd": v["sd"]}
                                      for c, v in fc.items()}}
                method = name
            elif r.get("ranking"):
                # And the null for a ranking round is a list: last completed
                # week's, in last week's order. Same reason for filing it in the
                # submission format -- it goes through the entrant code path, so
                # a null that could not be submitted is a null that is not being
                # scored the way entrants are.
                answer = {"ranking": list(fc["items"])}
                method = fc.get("method", name)
            else:
                answer = {"topline": {"mean": fc["mean"], "sd": fc["sd"]}}
                method = fc.get("method", name)
            # Key order is deliberate and matches what has been on disk all
            # season: these files are rewritten by every refresh, and reordering
            # them would rewrite four hundred committed forecasts to say the
            # same thing.
            body = {
                "round_id": r["round_id"],
                "entrant": name,
                **answer,
                "notes": ("filed=" + now.strftime("%Y-%m-%dT%H:%MZ")
                          + ", auto-filed baseline (" + method
                          + "), frozen at participant deadline"),
            }
            with open(path, "w") as f:
                json.dump(body, f, indent=2)
                f.write("\n")
            written += 1
        # Model forecasts wait for the round's own buy window, and each one is
        # bought exactly once (see the block above BUY_BY_SECONDS).
        if not model_jobs_due(r, now):
            continue
        # Every model runs both conditions and they are filed as separate
        # entrants: same weights, different information, so their scores answer
        # different questions and belong on different leaderboard rows.
        for entrant, _model, _ctx, _eli in roster():
            path = os.path.join(rdir, entrant + ".json")
            if not job_still_due(r, path, now):
                record_existing(r, entrant, path, read_available_forecast(path))
                continue
            jobs.append((r, entrant, path))

    # One provider call per job, and at max reasoning effort a single call can
    # take a minute. Sequentially that is hours for a full season; the calls are
    # independent, so they run concurrently. Results are written by the worker
    # that produced them, and `failures` is appended under the GIL, which is
    # sufficient for list.append.
    # One digest per round, fetched once and handed to every news entrant, so
    # the condition is literally the same corpus rather than one fetch per
    # model that could drift between them. Built lazily: a season with no news
    # entrant never touches Wikipedia.
    news_cache, news_lock = {}, threading.Lock()

    # The frozen per-cell history each profile round's entrants and nulls both
    # read. Built once per round rather than per job: it is the same sixteen
    # slices for every entrant, and the pricing pass needs the identical object
    # to rebuild the identical prompt hash.
    prof_hist = {r["round_id"]: profile_history_for(r, series or {}, now)
                 for r in rounds if profile_round.is_profile(r)}

    # The same object for ranking rounds: weeks strictly before the effective
    # deadline, so an entrant sees exactly the history persistence saw. That
    # sentence was false until `now` was passed here -- the date filter alone
    # recomputes from a series that keeps moving inside the call window, which
    # both re-bought the round on every refresh and handed the entrant a
    # history its own null was not built from.
    rank_hist = {r["round_id"]:
                 ranking_history_for(r, (ranking_obs or {}).get(r["round_id"]), now)
                 for r in rounds if ranking_round.is_ranking(r)}

    def news_for(r):
        rid = r["round_id"]
        with news_lock:
            if rid not in news_cache:
                from .adapters import newsdigest
                # for_round reads the committed archive when it is there, so a
                # CI run uses the corpus prepared and reviewed locally rather
                # than re-fetching and hoping the pages still read the same.
                news_cache[rid] = newsdigest.for_round(rid, information_asof(r))
            return news_cache[rid]

    def run_job(job):
        r, entrant, path = job
        if run_status is not None:
            run_status.entrant_started(r["round_id"], entrant)
        try:
            # A Route A participant has no context axis: `resolve` knows only
            # our model ids and raises on theirs, which used to fail every
            # participant job here before a request was built.
            if participants.is_participant(entrant):
                context = None
            else:
                _, context, _elicitation = harness.resolve(entrant)
            news = news_for(r) if context == "news" else None
            if context == "news" and not (news or {}).get("text") \
                    and not (news or {}).get("window_closed"):
                # A round due far out has a news window mostly in the
                # future; the digest grows a day at a time and this job
                # starts succeeding as the deadline approaches. Not a failure:
                # nothing is wrong and nothing was spent -- an empty digest
                # on a CLOSED window still falls through and fails loudly.
                if run_status is not None:
                    run_status.entrant_deferred(
                        r["round_id"], entrant,
                        next_retry=now + timedelta(hours=6),
                        action="wait for the model-filing window to open")
                return 0
            body = harness.forecast(
                entrant, r,
                history=hist_by_round.get(r["round_id"]),
                previous=read_available_forecast(path),
                news=news,
                profile_history=prof_hist.get(r["round_id"]),
                ranking_history=rank_hist.get(r["round_id"]))
        except Exception as e:                     # noqa: BLE001 - collected
            # Collected rather than raised. Failing at the first bad provider
            # would strand every other entrant's forecast unwritten, and the
            # participant deadline is hard. The successes land; main() reports
            # every failure and exits non-zero, so a run is loudly broken
            # without being silently incomplete.
            detail = (reliability.public_entrant_error(e)
                      if seal.enabled() else str(e))
            failures.append(f"{r['round_id']}/{entrant}: {detail}")
            if run_status is not None:
                run_status.entrant_failed(
                    r["round_id"], entrant, detail,
                    terminal=reliability.terminal_error(e))
            return 0
        try:
            received_at = datetime.now(timezone.utc)
            artifact = file_arena_forecast(
                r, body, received_at,
                deadline=batches.effective_deadline(r["lock_at"]))
        except Exception as e:                     # fail one entrant, not the run
            detail = ("sealed forecast validation or storage failed"
                      if seal.enabled() else str(e))
            failures.append(f"{r['round_id']}/{entrant}: {detail}")
            if run_status is not None:
                run_status.entrant_failed(r["round_id"], entrant, detail)
            return 0
        if run_status is not None:
            if not scoreable_forecast(body):
                run_status.entrant_failed(
                    r["round_id"], entrant,
                    "labelled MOCK artifact was filed for local rendering and "
                    "is excluded from scoring")
            else:
                route = observed_route(entrant, body)
                via = route.get("via") if isinstance(route, dict) else route
                primary = configured_route(entrant)
                primary_via = primary.get("via") if isinstance(primary, dict) else None
                fallback_error = None
                # Any route that is not the configured one means the primary
                # failed terminally and the standby answered. This matched the
                # one pair that existed while the standby could only be
                # OpenRouter; with the sponsor's gateway primary and `direct`
                # behind it, that pair is no longer the only fallback and a
                # literal match would report the outage as an ordinary run.
                if via and primary_via and via != primary_via:
                    fallback_error = (
                        f"configured {primary_via} route failed terminally; "
                        f"{via} standby used")
                run_status.entrant_succeeded(
                    r["round_id"], entrant, route=route,
                    artifact=os.path.relpath(artifact, ROOT),
                    fallback_error=fallback_error)
        return 1

    if jobs:
        billable, usd = price_jobs(jobs, hist_by_round, read_available_forecast,
                                   news_for, prof_hist, rank_hist)
        costs = {(r["round_id"], entrant): cost
                 for r, entrant, _path, cost in billable}
        if run_status is not None:
            for r, entrant, _path in jobs:
                run_status.entrant_queued(
                    r["round_id"], entrant, lock_at=r["lock_at"],
                    deadline=batches.effective_deadline(r["lock_at"]),
                    route=configured_route(entrant),
                    estimated_spend=costs.get((r["round_id"], entrant), 0.0))
        print(f"\nfiling: {len(jobs)} entrant-round(s), {len(jobs) - len(billable)} "
              f"already answered, {len(billable)} to call, est ${usd:.2f}")
        withheld = set()
        if usd > MAX_SPEND:
            # Buy the ceiling's worth, nearest locks first, and let the tail
            # wait for the next run -- the backlog drains one ceiling per
            # six-hourly run instead of deadlocking. Not SystemExit: the
            # series were already fetched and the site should still be
            # rebuilt. The failure channel exits non-zero at the end, so a
            # partially-filled run is loud without being destructive.
            buy, tail, spent = affordable(billable, MAX_SPEND)
            withheld = {(j[0]["round_id"], j[1]) for j in tail}
            if run_status is not None:
                for r, entrant, _path, cost in tail:
                    run_status.entrant_withheld(
                        r["round_id"], entrant, estimated_spend=cost)
            for rid, entrant in sorted(withheld)[:12]:
                failures.append(
                    f"{rid}/{entrant}: withheld by the spend ceiling")
            failures.append(
                f"estimated ${usd:.2f} exceeds the ${MAX_SPEND:.2f} ceiling: "
                f"bought ${spent:.2f} ({len(buy)} entrant-rounds, nearest "
                f"locks first) and withheld {len(tail)}, which the next runs "
                "drain one ceiling at a time. Set SSA_MAX_SPEND for one run "
                "if the backlog must clear now.")
        run_list = [j for j in jobs
                    if (j[0]["round_id"], j[1]) not in withheld]
        with concurrent.futures.ThreadPoolExecutor(max_workers=FILING_WORKERS) as ex:
            written += sum(ex.map(run_job, run_list))
    return written, failures


def stamp_locked_rounds(rounds):
    """One manifest per locked round, stamped once and upgraded thereafter.

    The proof that a forecast predates the answer currently rests on a git
    history we control, which proves nothing to a skeptic. OpenTimestamps moves
    it onto a chain nobody here controls; see ssa/stamps.py for why the unit is
    a per-round manifest rather than each forecast.

    Never fatal. Four public calendars being briefly unreachable must not cost a
    run that has forecasts to file, and the next refresh retries -- but an
    unstamped round says so rather than passing silently.
    """
    out = []
    for r in rounds:
        if r.get("status") == "open":
            continue
        try:
            st = stamps.ensure(r["round_id"], r["lock_at"])
        except Exception as e:                     # noqa: BLE001 - reported
            print(f"  stamp {r['round_id']}: {type(e).__name__}: {e}")
            continue
        out.append(st)
        mark = "btc" if st.get("bitcoin_attested") else \
               ("calendar" if st.get("proof") else "UNSTAMPED")
        print(f"  stamp {r['round_id']:34s} {st['action']:9s} {mark}")
    if out and not stamps.have_client():
        print("  (no ots client on PATH; manifests written, proofs pending)")
    return out


def first_commit_times(root):
    """When each file under root first entered git, as the filing stamp the notes carry
    (UTC, to the minute). For forecasts written before the harness stamped filed= into
    its notes. Empty on a checkout without history or a root outside the repository."""
    rel = os.path.relpath(root, ROOT)
    if rel.startswith(".."):
        return {}
    try:
        out = subprocess.run(["git", "log", "--diff-filter=A", "--name-only", "--format=%x00%cI", "--", rel],
                             capture_output=True, text=True, check=True, cwd=ROOT).stdout
    except (OSError, subprocess.CalledProcessError):
        return {}
    times, when = {}, None
    for line in out.splitlines():
        if line.startswith("\x00"):
            iso = line[1:].strip().replace("Z", "+00:00")     # git writes Z for UTC; 3.9's fromisoformat does not read it
            when = datetime.fromisoformat(iso).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        elif line.strip() and when:
            times[line.strip()] = when      # newest first, so the last write is the first add
    return times


# --- the crowd, and who has left --------------------------------------------
#
# The crowd is an entrant with a different way of answering. At a round's
# deadline its answer is the equal-weight pool of every forecast filed by then
# (the references excluded), written in the submission format so it is scored,
# counted and shown by exactly the code an entrant's file goes through. Before
# this, three leaderboard builders each pooled on the fly and the crowd had no
# file, no coverage and no submissions page.
CROWD_ID = "crowd"
CROWD_MIN = 2            # a pool of one is that one entrant, not a crowd
# Accounts kept out of every crowd filed from 2026-11-20 on. `ssa-testing-team`
# is excluded on the pairwise board (site/pairwise.js) but was not in
# HOUSE_TEST_IDS, so it could enter a crowd pool. It is not added to
# HOUSE_TEST_IDS because that would also change round scores already
# published; filed crowd files are never rewritten either.
CROWD_EXCLUDED_ACCOUNTS = frozenset({"ssa-testing-team"})
RETIRE_AFTER_DAYS = 14   # nothing filed for this long: retired, until it files again


def _pooled_distribution(xs):
    """A pooled sample set -> one `distribution` in the submission format.

    The quantiles are the pool's own (the mixture, not a normal fitted to it),
    so `scoring.crps_forecast` scores the mixture; the mean and sd ride beside
    them for readers and the round chart, which draw a number as mean +- sd.
    """
    xs = sorted(float(x) for x in xs)
    n = len(xs)
    if n < 2:
        raise ValueError("a pool needs at least two values")
    quantiles = {}
    for lv in scoring.QUANT_LEVELS:
        pos = lv * (n - 1)
        lo = int(pos)
        hi = min(lo + 1, n - 1)
        key = ("%.3f" % lv).rstrip("0")
        quantiles[key] = round(xs[lo] + (pos - lo) * (xs[hi] - xs[lo]), 4)
    mean = sum(xs) / n
    sd = (sum((x - mean) ** 2 for x in xs) / n) ** 0.5
    return {"mean": round(mean, 4), "sd": round(max(sd, 1e-6), 4), "quantiles": quantiles}


def crowd_answer(r, members, minimum=CROWD_MIN):
    """The crowd's submission for one round, in the round's own format.

    A number pools the members' quantiles (`scoring.pool_samples`, the same
    fixed levels for everyone, so each member weighs the same); a profile does
    that cell by cell; a ranking orders titles by how many lists name them,
    ties broken by mean position, cut to the round's length. A member whose
    file does not parse as an answer to this round is left out, not repaired.
    """
    if profile_round.is_profile(r):
        cells = profile_round.cells_for(r)
        cols = []
        for fc in members:
            try:
                cols.append(profile_round.submission_cells(fc, cells))
            except (ValueError, KeyError):
                continue
        if len(cols) < minimum:
            raise ValueError(f"only {len(cols)} complete profiles to pool")
        profile = {}
        for i, cell in enumerate(cells):
            profile[cell] = _pooled_distribution(
                scoring.pool_samples([{"topline": col[i]} for col in cols]))
        return {"profile": profile}, len(cols)
    if ranking_round.is_ranking(r):
        spec = ranking_round.spec_for(r)
        lists = []
        for fc in members:
            try:
                lists.append(ranking_round.submission_list(fc, spec))
            except (ValueError, KeyError, RuntimeError):
                continue
        if len(lists) < minimum:
            raise ValueError(f"only {len(lists)} rankings to pool")
        cnt, pos = {}, {}
        for items in lists:
            for i, t in enumerate(items):
                cnt[t] = cnt.get(t, 0) + 1
                pos[t] = pos.get(t, 0) + i + 1
        consensus = sorted(cnt, key=lambda t: (-cnt[t], pos[t] / cnt[t], t))[:spec["length"]]
        return {"ranking": consensus}, len(lists)
    toplines = [fc for fc in members if isinstance(fc.get("topline"), dict)]
    if len(toplines) < minimum:
        raise ValueError(f"only {len(toplines)} toplines to pool")
    return {"topline": _pooled_distribution(scoring.pool_samples(toplines))}, len(toplines)


def file_crowd_forecasts(rounds, now, backfill=False):
    """Write one crowd answer from every forecast available at its cutoff.

    Historical rounds retain their original behavior: rewrite while the filing
    window is open, with the last pre-close version counting. For the sealing
    rollout, no crowd plaintext exists before close. Both reveal paths run
    first, then the final derived crowd is written directly once.

    Never written inside `LOCK_MARGIN_SECONDS` of the close. The crowd is our
    artifact rather than an entrant's answer, but it still lands in `forecasts/`
    as a commit, and a commit that lands after its round closed is exactly what
    `tools/audit_landing.py` exists to reject. Filing early keeps the crowd
    inside the same window every entrant answered in, so the audit needs no
    exception for the ordinary path.

    `backfill=True` ignores the window. It is for `tools/publish_scores.py`
    rebuilding a crowd for rounds that closed before this code existed: those
    files are derived from forecasts that were themselves audited, and they are
    reproducible by rerunning this function.
    """
    written = 0
    for r in rounds:
        deadline = batches.effective_deadline(r["lock_at"])
        final_after_reveal = seal.eligible(deadline)
        if final_after_reveal and now < deadline:
            continue
        if not backfill and not final_after_reveal:
            if r.get("status") != "open":
                continue
            left = (deadline - now).total_seconds()
            if left < LOCK_MARGIN_SECONDS:
                continue
        rdir = os.path.join(FORECASTS, r["round_id"])
        path = os.path.join(rdir, CROWD_ID + ".json")
        if not os.path.isdir(rdir) or ((backfill or final_after_reveal) and os.path.exists(path)):
            continue
        members = []
        names = set(os.listdir(rdir))
        sealed_dir = os.path.join(seal.SEALED, r["round_id"])
        if not final_after_reveal and seal.enabled() and os.path.isdir(sealed_dir):
            names.update(os.listdir(sealed_dir))
        for fn in sorted(names):
            if not fn.endswith(".json"):
                continue
            fc = read_available_forecast(os.path.join(rdir, fn))
            if not fc or not scoreable_forecast(fc):
                continue
            if fc.get("entrant") in NOT_A_COMPETITOR or fc.get("entrant") == CROWD_ID:
                continue
            if fc.get("entrant") in CROWD_EXCLUDED_ACCOUNTS:
                continue              # forward only: filed crowds are never rewritten
            members.append(fc)
        if len(members) < CROWD_MIN:
            continue
        try:
            answer, pooled = crowd_answer(r, members)
        except (ValueError, KeyError, RuntimeError) as e:
            print(f"crowd not filed for {r['round_id']}: {e}")
            continue
        stamp = deadline if (backfill or final_after_reveal) else now
        body = {
            "round_id": r["round_id"],
            "entrant": CROWD_ID,
            **answer,
            "notes": ("filed=" + stamp.strftime("%Y-%m-%dT%H:%MZ")
                      + f", crowd: equal-weight pool of the {pooled} forecasts "
                      "filed by then"),
        }
        previous = read_available_forecast(path)
        if previous and {k: v for k, v in previous.items() if k != "notes"} == \
                        {k: v for k, v in body.items() if k != "notes"}:
            continue                      # same pool, same answer: leave the file alone
        if final_after_reveal:
            validate_arena_forecast(r, body)
            with open(path, "x") as f:
                json.dump(body, f, indent=2)
                f.write("\n")
        else:
            file_arena_forecast(
                r, body, datetime.now(timezone.utc),
                deadline=deadline, replace=True)
        written += 1
    return written


def finalize_locked_forecasts(rounds, now):
    """Reveal both intake paths, derive the final crowd, then stamp locks."""
    platform = reveal_locked_forecasts(rounds, now)
    signed = reveal_signed_forecasts(now)
    crowd = file_crowd_forecasts(rounds, now)
    count_forecasts(rounds)
    stamped = stamp_locked_rounds(rounds)
    return platform, signed, crowd, stamped


# --- sub-crowds: the crowd split by who answered ------------------------------
#
# The legacy `crowd` pools every submission at lock, equal-weight. With dozens
# of house LLM conditions and participants who answer few questions, it is in
# practice an LLM crowd, and a difference against it cannot be told apart from
# a difference in who answered what. The sub-crowds below split it by source.
# They are reference rows, never entrants: they live under `rounds[].crowds`,
# never under `rounds[].scores`, so no board, aggregate or pairwise.js sees them
# and no published score or win rate changes. They are computed at build time
# from the locked forecasts of a resolved round (after reveal, so nothing sealed
# can leak) and write no file under `forecasts/`.
#
# Rules (reviewed 2026-11-20):
# - membership by registry type, then harness.resolve(id) -> (model, context,
#   elicitation); never by prefix;
# - closed-book = context recent10; retrieval = web or news; `none` (zeroshot,
#   an ablation) and `persona` elicitation are in no crowd; superfc stays in
#   its context group;
# - one vote per base model (LLM crowds) or per method (participants, the same
#   team grouping as site/pairwise.js): a unit's members are pooled first,
#   then the units, both equal-weight on scoring.QUANT_LEVELS;
# - a crowd needs SUBCROWD_MIN distinct units on a round, else "insufficient";
# - member ids are recorded, so a later retirement cannot change a past crowd;
# - rounds that locked before SUBCROWDS_SINCE are labelled retrospective.

SUBCROWD_MIN = 3
SUBCROWDS_SINCE = "2026-11-20T00:00:00Z"
SUBCROWDS = (
    ("crowd-participants", "Participant crowd"),
    ("crowd-llm-retrieval", "LLM crowd, retrieval (web, news)"),
    ("crowd-llm-closed", "LLM crowd, closed-book"),
)
CROWD_LABEL = "Crowd (all submissions)"
# The team grouping site/pairwise.js uses, so a team with several accounts is
# one vote. tests/test_crowd.py checks the two lists agree.
PARTICIPANT_METHODS = {
    "vac-combined": ("vac-public-opinion", "vac-sentiment-expectations",
                     "vac-population-profiles", "vac-collective-attention"),
    "anonymous-combined": ("anon-a1", "anon-a2", "anon-a3", "anon-a4",
                           "anon-a5", "anon-a6"),
}
_METHOD_OF = {m: team for team, ms in PARTICIPANT_METHODS.items() for m in ms}


def crowd_group(entrant, registry):
    """(sub-crowd id, vote unit) for one entrant, or (None, None)."""
    if entrant in NOT_A_COMPETITOR or entrant in CROWD_EXCLUDED_ACCOUNTS \
            or entrant == CROWD_ID:
        return None, None
    kind = (registry.get(entrant) or {}).get("type")
    if kind == "participant":
        return "crowd-participants", _METHOD_OF.get(entrant, entrant)
    # House LLM conditions are not all registered (the -web cells have no
    # entrants/ file); an id the harness can build is one, anything else --
    # baselines, examples, unknown ids -- is in no crowd.
    if kind not in (None, "llm"):
        return None, None
    try:
        model, context, eli = harness.resolve(entrant)
    except (KeyError, ValueError):
        return None, None
    if eli == "persona":
        return None, None
    if context in ("web", "news"):
        return "crowd-llm-retrieval", model
    if context == "recent10":
        return "crowd-llm-closed", model
    return None, None


def subcrowd_answer(r, members, unit_of):
    """Two-stage pool: each unit's members, then the units. (answer, n_units)."""
    by_unit = {}
    for fc in members:
        by_unit.setdefault(unit_of(fc["entrant"]), []).append(fc)
    unit_answers = []
    for unit in sorted(by_unit):
        try:
            answer, _ = crowd_answer(r, by_unit[unit], minimum=1)
        except (ValueError, KeyError, RuntimeError):
            continue
        unit_answers.append(dict(answer, entrant=unit, round_id=r["round_id"]))
    answer, n = crowd_answer(r, unit_answers, minimum=SUBCROWD_MIN)
    return answer, n


def _subcrowd_score(r, answer, scored):
    """{metric, skill} for a sub-crowd answer, by the round's own rule, or None."""
    kind, data = scored
    if kind == "number":
        outcome, per = data
        c = scoring.crps_for_round(answer["topline"], outcome, r)
        return {"crps": round(c, 4), "skill": round(scoring.skill(c, per), 4)}
    if kind == "profile":
        cells, outcome, per = data
        sc = profile_round.score_submission(answer, outcome, cells)
        return {"energy": round(sc["energy"], 4),
                "skill": round(scoring.profile_skill(sc["energy"], per), 4)}
    spec, outcome, per = data
    sc = ranking_round.score_submission(answer, outcome, spec)
    return {"loss": round(sc["loss"], 4),
            "skill": round(ranking_round.ranking_skill(sc["loss"], per), 4)}


def build_subcrowds(rounds, resolved, profile_board, ranking_board):
    """Write `r["crowds"]` on every resolved round; return the season summary."""
    registry = {e.get("entrant_id"): e for e in load_entrants()}
    prof = {pr["round_id"]: pr for key in ("rounds", "pilot_rounds")
            for pr in (profile_board or {}).get(key, [])}
    rank = {pr["round_id"]: pr for key in ("rounds", "pilot_rounds")
            for pr in (ranking_board or {}).get(key, [])}
    for r in rounds:
        rid = r["round_id"]
        if profile_round.is_profile(r):
            pr = prof.get(rid)
            if not pr:
                continue
            cells = list(pr["cells"])
            scored = ("profile", (cells, [pr["outcome"][c] for c in cells],
                                  pr["persistence_energy"]))
        elif ranking_round.is_ranking(r):
            pr = rank.get(rid)
            if not pr:
                continue
            scored = ("ranking", (ranking_round.spec_for(r), list(pr["outcome"]),
                                  pr["persistence_loss"]))
        else:
            res = resolved.get(rid)
            per = r.get("zero_point_crps", r.get("persistence_crps"))
            if not res or per is None or not (r.get("scores") or r.get("pilot_scores")):
                continue
            scored = ("number", (res["value"], per))
        rdir = os.path.join(FORECASTS, rid)
        if not os.path.isdir(rdir):
            continue
        groups = {cid: [] for cid, _ in SUBCROWDS}
        units = {}
        for fn in sorted(os.listdir(rdir)):
            if not fn.endswith(".json"):
                continue
            fc = read_available_forecast(os.path.join(rdir, fn))
            if not fc or not scoreable_forecast(fc):
                continue
            cid, unit = crowd_group(fc.get("entrant"), registry)
            if cid is None:
                continue
            groups[cid].append(fc)
            units[fc["entrant"]] = unit
        out = {}
        retro = r["lock_at"] < SUBCROWDS_SINCE
        for cid, _label in SUBCROWDS:
            members = groups[cid]
            n_units = len({units[fc["entrant"]] for fc in members})
            row = {"members": sorted(fc["entrant"] for fc in members),
                   "n_members": len(members), "n_units": n_units}
            if retro:
                row["retrospective"] = True
            if n_units < SUBCROWD_MIN:
                row["status"] = "insufficient"
                out[cid] = row
                continue
            try:
                answer, n = subcrowd_answer(r, members, units.get)
                score = _subcrowd_score(r, answer, scored)
            except (ValueError, KeyError, RuntimeError) as e:
                row.update(status="insufficient", reason=str(e))
                out[cid] = row
                continue
            row.update(status="ok", n_units=n, answer=answer, score=score)
            out[cid] = row
        r["crowds"] = out
    return crowds_summary(rounds)


def crowds_summary(rounds):
    """Coverage per sub-crowd and paired skill differences on shared rounds.

    Only rounds that count (not pilots) enter the summary. A difference is
    always paired: the mean of (a - b) over rounds where both have a skill,
    never two means over different round sets.
    """
    counted = [r for r in rounds if r.get("crowds") and not season_rules.is_pilot(r)]

    def skill_of(r, cid):
        if cid == CROWD_ID:
            s = (r.get("scores") or {}).get(CROWD_ID) or {}
            return s.get("skill") if isinstance(s.get("skill"), (int, float)) else None
        c = (r.get("crowds") or {}).get(cid) or {}
        return (c.get("score") or {}).get("skill") if c.get("status") == "ok" else None

    groups = []
    for cid, label in SUBCROWDS:
        ok = [r for r in counted if r["crowds"].get(cid, {}).get("status") == "ok"]
        units = sorted(r["crowds"][cid]["n_units"] for r in ok)
        med = (units[len(units) // 2] if len(units) % 2
               else (units[len(units) // 2 - 1] + units[len(units) // 2]) / 2) if units else 0
        skills = [skill_of(r, cid) for r in ok]
        groups.append({"id": cid, "label": label, "rounds_ok": len(ok),
                       "rounds_insufficient": len(counted) - len(ok),
                       "median_units": med,
                       "mean_skill": round(sum(skills) / len(skills), 4) if skills else None})
    ids = [CROWD_ID] + [cid for cid, _ in SUBCROWDS]
    paired = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            diffs = [skill_of(r, a) - skill_of(r, b) for r in counted
                     if skill_of(r, a) is not None and skill_of(r, b) is not None]
            if diffs:
                paired.append({"a": a, "b": b, "rounds": len(diffs),
                               "mean_skill_diff": round(sum(diffs) / len(diffs), 4)})
    return {
        "crowd_label": CROWD_LABEL,
        "groups": groups,
        "paired": paired,
        "min_units": SUBCROWD_MIN,
        "since": SUBCROWDS_SINCE,
        "note": ("Reference rows, not entrants: never ranked and never in the "
                 "pairwise board. Each sub-crowd pools one vote per base model "
                 "(LLM) or per method (participants), equal-weight, from the "
                 "locked forecasts; fewer than min_units on a round is "
                 "insufficient. Rounds locked before `since` are retrospective, "
                 "derived after the fact from forecasts that were locked. "
                 "Differences are paired over rounds where both exist."),
    }


def _filed_at(stamp):
    """A `filed` stamp (notes form, or a git commit time) -> aware datetime, or None."""
    for fmt in ("%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(stamp, fmt).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass
    try:
        t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def retirement(rounds, entrants, now):
    """Who has left the arena, and since when: {id: {retired_at, last_filed, by}}.

    Two ways out. A registration that says `status: retired` (with its own
    `retired_at`), and the rule: an entrant that has filed nothing for
    RETIRE_AFTER_DAYS is retired as of the day that window closed, and is back
    the day it files again. The references and the crowd are never retired.
    Read after `count_forecasts`, which puts every filing time on the rounds.
    """
    last = {}
    for r in rounds:
        for ent, fc in (r.get("forecasts") or {}).items():
            stamp = (fc or {}).get("filed")
            if stamp and stamp > last.get(ent, ""):
                last[ent] = stamp
    out = {}
    for e in entrants:
        if e.get("status") == "retired" and e.get("entrant_id"):
            out[e["entrant_id"]] = {"retired_at": e.get("retired_at"),
                                    "last_filed": last.get(e["entrant_id"]),
                                    "by": "registration"}
    for ent, stamp in sorted(last.items()):
        if ent in BASELINE_IDS or ent == CROWD_ID or ent in out:
            continue
        t = _filed_at(stamp)
        if t is None or (now - t) <= timedelta(days=RETIRE_AFTER_DAYS):
            continue
        out[ent] = {"retired_at": (t + timedelta(days=RETIRE_AFTER_DAYS)).strftime("%Y-%m-%d"),
                    "last_filed": stamp, "by": "rule"}
    return out


def _cell_display(v):
    """A profile cell as the site draws it: mean and sd, from a grid if need be."""
    if "quantile_grid" in v:
        return scoring.grid21_summary(v["quantile_grid"])
    return {"mean": v.get("mean"), "sd": v.get("sd")}


def count_forecasts(rounds):
    added = first_commit_times(FORECASTS)
    """Attach filed forecasts to each round: count + per-entrant toplines
    (the page overlays them on the target charts)."""
    signed_status = {}
    if os.environ.get("SSA_SIGNED_REVEAL_ENABLED") == "1":
        from . import forecast_reveal
        signed_status = forecast_reveal.public_status(ROOT, rounds)
    for r in rounds:
        rdir = os.path.join(FORECASTS, r["round_id"])
        fcs = {}
        if os.path.isdir(rdir):
            for fn in sorted(os.listdir(rdir)):
                if fn.endswith(".json"):
                    try:
                        with open(os.path.join(rdir, fn)) as f:
                            fc = json.load(f)
                        if not scoreable_forecast(fc):
                            continue
                        # Every filed forecast is published in full the moment it lands,
                        # with its filing time: the arena calls every endpoint at the same
                        # moment, so there is no window in which to copy (issue #119 holds
                        # the commit-reveal design for the retry gap). A number carries
                        # mean and sd, a profile every cell, a ranking its list.
                        filed = re.search(r"filed=(\S+?)(?:[,\s]|$)", fc.get("notes") or "")
                        stamp = filed.group(1) if filed else added.get(os.path.relpath(os.path.join(rdir, fn), ROOT))
                        entry = {"filed": stamp} if stamp else {}
                        if isinstance(fc.get("topline"), dict) and "mean" in fc["topline"]:
                            entry.update({"shape": "number", "mean": fc["topline"]["mean"], "sd": fc["topline"].get("sd", 2.0)})
                        elif isinstance(fc.get("topline"), dict) and "quantile_grid" in fc["topline"]:
                            # A 21-point answer: the chart draws mean +- sd, so
                            # it gets the grid's own moments, and the grid itself.
                            g = fc["topline"]["quantile_grid"]
                            entry.update({"shape": "number", **scoring.grid21_summary(g),
                                          "quantile_grid": list(g)})
                        elif isinstance(fc.get("profile"), dict):
                            entry.update({"shape": "profile", "cells_n": len(fc["profile"]),
                                          "cells": {k: (_cell_display(v) if isinstance(v, dict) else v)
                                                    for k, v in fc["profile"].items()}})
                        elif isinstance(fc.get("ranking"), list):
                            entry.update({"shape": "ranking", "items_n": len(fc["ranking"]), "items": list(fc["ranking"])})
                        else:
                            continue
                        fcs[fc["entrant"]] = entry
                    except (ValueError, KeyError):
                        continue
        # Before the deadline, publish only that an arena-collected answer was
        # received.  The signed receipt carries no answer or unsalted digest.
        sdir = os.path.join(seal.SEALED, r["round_id"])
        if seal.enabled() and os.path.isdir(sdir):
            keys = signing_keys()
            for fn in sorted(os.listdir(sdir)):
                if not fn.endswith(".json"):
                    continue
                try:
                    receipt = seal.read(os.path.join(sdir, fn))
                    seal.verify_receipt(receipt, keys)
                    fcs.setdefault(receipt["entrant"], {
                        "filed": receipt["received_at"], "sealed": True})
                except (OSError, KeyError, ValueError, seal.SealError):
                    continue
        for entrant, status in signed_status.get(r["round_id"], {}).items():
            fcs.setdefault(entrant, status)
        r["n_forecasts"] = len(fcs)
        r["forecasts"] = fcs


def load_entrants():
    out = []
    if not os.path.isdir(ENTRANTS):
        return out
    for fn in sorted(os.listdir(ENTRANTS)):
        if fn.endswith(".json"):
            with open(os.path.join(ENTRANTS, fn)) as f:
                out.append(json.load(f))
    return out


# What `site/index.html` and `site/leaderboard.html` read from every round
# without checking first. A hole in any of them renders as the literal word
# "undefined" on a public page.
#
# Checked here rather than only in the tests because the tests run against the
# committed `site/data.json` while the live one is rebuilt every six hours by
# the cron and never passes through them. A missing field would reach a
# participant before it reached CI.
SITE_ROUND_FIELDS = ("round_id", "question", "lock_at", "release_at",
                     "status", "target_type", "deadline", "series", "domain")

# Present or absent, but never the wrong shape when present.
SITE_ROUND_TYPES = {
    "cells": list, "forecasts": dict, "resolution": dict,
    "baselines": dict, "n_forecasts": int, "batch_id": (str, type(None)),
    "published_at": (str, type(None)),
    "horizon_days": (float, int, type(None)),
}


def assert_site_contract(rounds):
    """Refuse to publish a round the site cannot render.

    `site/data.json` is a public artifact read by two pages that were written
    against it. This is the seam where the two agree, and it is checked on the
    way out: failing the run is recoverable, and a page telling a participant
    the answer is `undefined` is not.
    """
    problems = []
    for r in rounds:
        rid = r.get("round_id") or "<no round_id>"
        for k in SITE_ROUND_FIELDS:
            if r.get(k) in (None, ""):
                problems.append(f"{rid}: {k} is missing; the site renders it "
                                "unconditionally")
        for k, want in SITE_ROUND_TYPES.items():
            if k in r and r[k] is not None and not isinstance(r[k], want):
                problems.append(f"{rid}: {k} is {type(r[k]).__name__}, "
                                f"expected {want}")
        res = r.get("resolution")
        if isinstance(res, dict) and "value" in res:
            if not isinstance(res["value"], (int, float)) \
                    and not isinstance(res["value"], (list, dict)):
                problems.append(f"{rid}: resolution.value is "
                                f"{type(res['value']).__name__}")
    if problems:
        raise RuntimeError(
            f"{len(problems)} round(s) would render broken on the site:\n  "
            + "\n  ".join(problems[:12])
            + ("\n  ..." if len(problems) > 12 else ""))


BASELINE_IDS = {"persistence", "trend", "ewma", "climatology"}
# Entrants we run ourselves to prove the calling path still works. They are
# registered and really answered, so the round archive shows the call happened
# -- but they are not competitors and their answer is a fixture, so they must
# stay out of the crowd mixture and off every board. Written as explicit ids
# rather than a registration field on purpose: a flag anyone can set is a way
# to be scored by nobody while sitting in the pool.
HOUSE_TEST_IDS = {"test-jay", "just4test"}
NOT_A_COMPETITOR = BASELINE_IDS | HOUSE_TEST_IDS


# The common start of the Season 0 main board (maintainer decision, 2026-10-01):
# the first lock after the last of the current teams registered (YuLan-OneSim,
# 2026-09-28; h2oai-marina, 2026-09-29). From here every team was able to answer
# every round, so the board compares everyone on the same questions.
SEASON0_MAIN_START = season0.load()["since"]
SEASON0_MAIN_END = season0.load()["until"]


def build_main_board(rounds, start=SEASON0_MAIN_START, end=SEASON0_MAIN_END, now=None):
    """One board over every shape since `start`, on the shared unit: skill.

    Number, profile and ranking rounds are scored by different rules, but each
    round's skill is measured against that round's own persistence-style null,
    so it is comparable across shapes. Run after `attach_round_scores`, when
    every resolved round carries `scores`. `answered` is out of the rounds
    scored in the window, so a missed question is visible next to the mean
    rather than silently dropped from it.
    """
    scored = [r for r in rounds
              if season0.in_window(r, start, end) and r.get("scores")
              and not season_rules.is_pilot(r)]
    per, crps = {}, {}
    for r in scored:
        for entrant, sc in r["scores"].items():
            if entrant in HOUSE_TEST_IDS or not isinstance(sc.get("skill"), (int, float)):
                continue
            per.setdefault(entrant, []).append(sc["skill"])
            # CRPS shares a unit only across number questions; profile and
            # ranking rounds carry energy / list loss instead, so they are left
            # out of this column rather than averaged with it.
            if isinstance(sc.get("crps"), (int, float)):
                crps.setdefault(entrant, []).append(sc["crps"])
    entries = [{"entrant": e,
                "rounds": len(v),
                "answered": f"{len(v)}/{len(scored)}",
                "mean_skill": round(sum(v) / len(v), 4),
                "mean_crps": (round(sum(crps[e]) / len(crps[e]), 4)
                              if crps.get(e) else None),
                "crps_rounds": len(crps.get(e, []))}
               for e, v in per.items()]
    entries.sort(key=lambda x: -x["mean_skill"])
    config = dict(season0.load(), since=start, until=end)
    return {**season0.metadata(rounds, now, config), "scored_rounds": len(scored),
            "round_ids": [r["round_id"] for r in scored], "entries": entries}


def attach_round_scores(rounds, profile_board, ranking_board):
    """Copy each scored profile and ranking round's per-entrant scores onto the
    round itself, the way build_leaderboard leaves them on number rounds, so
    every resolved round says how every entrant did on it.

    This is also where a profile or ranking round becomes `resolved`. A number
    round resolves through `resolutions/resolved.json`, which `round_status`
    reads; a profile or ranking round resolves from its own archived series
    inside `build_profile_leaderboard` / `build_ranking_leaderboard` and writes
    nothing to that file. Left alone, such a round carried scores in
    `data.profile` / `data.ranking` while its own row still said
    `awaiting_resolution`, and the site showed a scored question as waiting.
    The round's `resolution` gets the outcome the board scored against, under
    `outcome` (a cell vector or an ordered list; `items` too for a ranking, the
    key the ranking chart already reads), so the question page can show it.
    """
    by_id = {r["round_id"]: r for r in rounds}
    for block, keys in ((profile_board, ("energy", "skill")),
                        (ranking_board, ("loss", "skill"))):
        listed = [(pr, "scores") for pr in (block or {}).get("rounds", [])]
        # An unscored pilot resolves and shows its scores like any round, under
        # `pilot_scores`, which no aggregate reads (build_leaderboard).
        listed += [(pr, "pilot_scores")
                   for pr in (block or {}).get("pilot_rounds", [])]
        for pr, key in listed:
            r = by_id.get(pr["round_id"])
            if r is None:
                continue
            r[key] = {e["entrant"]: {k: e[k] for k in keys if k in e}
                      for e in pr.get("entries", [])}
            r["status"] = "resolved"
            resolution = dict(r.get("resolution") or {})
            resolution.update(pr.get("resolution") or {})
            outcome = pr.get("outcome")
            if outcome is not None:
                resolution["outcome"] = outcome
                if isinstance(outcome, list):
                    resolution["items"] = list(outcome)
            r["resolution"] = resolution


def published_lists(weeks=12):
    """The released ranked lists a ranking task is scored against, oldest
    first: the weekly Wikipedia top ten, summed from the archived daily lists.
    The archive is optional to the rest of the payload, so a missing one is
    reported, not raised."""
    try:
        from .adapters import wikipedia
        ends = wikipedia.archived_weeks()[-weeks:]
        out = []
        for end in ends:
            items, _ = wikipedia.weekly_top(end)
            out.append({"week_end": end.isoformat(), "items": list(items)})
        return {"wiki_top10_en": out}
    except Exception as e:
        print("lists skipped:", e)
        return {}


def _urban_rule(r):
    """The ssa/urban.py registry entry for the round's source, or None."""
    return urban.get((series_registry.SERIES.get(r.get("series")) or {})
                     .get("source"))


def attach_zero_point(row, r, hist, now=None):
    """A round whose zero point is a spec with a `target` gets that reference
    computed from `hist`, the same frozen history every other null reads.

    A preset or a spec without a target is supplied by its adapter's lock
    capture instead, and `build_leaderboard` refuses to score the round until
    it is. A rule the frozen history cannot support (fewer settled values or
    past targets than the rule needs) leaves the round unscoreable and says
    why -- never ranked on another null.
    """
    if "zero_point" not in r:
        return
    spec = baselines.zero_point_spec(r)
    if spec["family"] == "persistence" or "target" not in spec:
        return
    # A source whose card adds a freshness rule to a history-route reference
    # (CPI rent, bls-cpi-rent@v3 rule (4): a capture from the 24 hours before
    # the lock must carry M-1) checks it through the registry once the round
    # has locked, when the archive that answers it can no longer change.
    rule = _urban_rule(r)
    try:
        if rule and now is not None and now >= parse_iso(r["lock_at"]):
            rule.lock_check(r)
        row["baselines"][spec["name"]] = baselines.reference_from_history(spec, hist)
    except baselines.NotPostable as e:
        row["baselines"] = None
        row["scoreable"] = False
        row["baseline_note"] = (f"zero point {spec['name']} cannot be computed "
                                f"from the history frozen at lock: {e}")


def _json_plain(obj):
    """What the lock snapshot stores: dates as ISO strings, tuples as lists,
    so a reference read back from the file is the one that was attached."""
    return json.loads(json.dumps(obj, default=str, sort_keys=True))


def attach_lock_reference(row, r, now):
    """The ranked reference of an Urban Track round whose adapter computes it
    from the capture archived at lock (ssa/urban.py), frozen once.

    At or after `lock_at` the registry computes it -- reading only captures
    fetched at or before the lock, so the answer cannot be in it -- and the
    result, or the card's refusal to post one, is written into the round's
    lock snapshot (`zero_point_reference`) and never recomputed. Before the
    lock nothing is attached: the round is not scoreable on a reference that
    does not exist yet. A refusal leaves the round unscoreable and says why;
    it is never ranked on another null. A failure that is not the card's
    refusal (a changed archive, an unreadable body) is reported and not
    frozen, so the next run tries again.
    """
    rule = _urban_rule(r)
    if rule is None or not rule.has_lock_reference or "zero_point" not in r:
        return
    name = baselines.zero_point_name(r)
    if now is None or now < parse_iso(r["lock_at"]):
        row["zero_point_reference"] = {
            "status": "pending", "card": rule.card,
            "note": f"computed from the capture archived at lock ({r['lock_at']})"}
        return
    frozen = (read_lock_snapshot(r["round_id"]) or {}).get("zero_point_reference")
    if frozen is None:
        try:
            frozen = {"status": "posted", "card": rule.card,
                      "reference": _json_plain(rule.lock_reference(r))}
        except baselines.NotPostable as e:
            frozen = {"status": "refused", "card": rule.card, "reason": str(e)}
        except (OSError, RuntimeError, ValueError, KeyError) as e:
            row["baselines"] = None
            row["scoreable"] = False
            row["baseline_note"] = (f"zero point {name}: the lock capture could "
                                    f"not be read ({type(e).__name__}: {e}); "
                                    "retried next run")
            return
        _merge_snapshot(r["round_id"], {
            "round_id": r["round_id"], "lock_at": r["lock_at"],
            "zero_point_reference": frozen,
            "zero_point_frozen_at": iso(now)})
    row["zero_point_reference"] = {k: v for k, v in frozen.items()
                                   if k != "reference"}
    if frozen["status"] != "posted":
        row["baselines"] = None
        row["scoreable"] = False
        row["baseline_note"] = (f"zero point {name} was not posted at lock "
                                f"({frozen['card']}): {frozen['reason']}")
        return
    ref = frozen["reference"]
    ranked = dict(ref["ranked"], method=name)
    row["baselines"] = dict(row.get("baselines") or {}, **{name: ranked})
    row["scoreable"] = True
    row.pop("baseline_note", None)
    # The citation and the shown (unranked) reference travel with the row.
    for k in ("snapshot", "sha256", "fetched_at", "capture", "files", "mode",
              "flags", "note", "shown"):
        if ref.get(k) is not None:
            row["zero_point_reference"][k] = ref[k]


def build_leaderboard(rounds, resolved):
    """Real scores only. Empty until rounds resolve."""
    entries = {}
    for r in rounds:
        res = resolved.get(r["round_id"])
        if not res or not r.get("baselines"):
            continue
        outcome = res["value"]
        # The skill denominator is the round's zero point -- persistence for
        # every round without a `zero_point` key, which is every round scored
        # before the Seattle family. `persistence_crps` keeps meaning what it
        # says; a round ranked on another reference also publishes that one.
        zp = baselines.zero_point(r)
        # A round opened under the 21-point grid scores its zero point on the
        # same grid, so skill compares like with like.
        per_crps = scoring.crps_for_round(zp, outcome, r)
        rdir = os.path.join(FORECASTS, r["round_id"])
        if not os.path.isdir(rdir):
            continue
        pilot = season_rules.is_pilot(r)
        # The round keeps every entrant's own score, so the site can draw the season
        # question by question, not only the means the board averages.
        scores = {}
        for fn in sorted(os.listdir(rdir)):
            if fn[:-5] in HOUSE_TEST_IDS:
                continue        # ours, answering a fixture: not a competitor
            if not fn.endswith(".json"):
                continue
            with open(os.path.join(rdir, fn)) as f:
                fc = json.load(f)
            if not scoreable_forecast(fc):
                continue
            c = scoring.crps_for_round(fc["topline"], outcome, r)
            scores[fc["entrant"]] = {"crps": round(c, 4),
                                     "skill": round(scoring.skill(c, per_crps), 4)}
            if pilot:
                continue        # shown on the round, counted on no board
            e = entries.setdefault(fc["entrant"], {"crps": [], "skill": []})
            e["crps"].append(c)
            e["skill"].append(scoring.skill(c, per_crps))
        # A pilot's scores go under their own key. Every aggregate -- this
        # board, build_main_board, the site's own sums and pairwise.js -- reads
        # `scores`, so a pilot is left out of all of them without each one
        # having to remember the rule.
        r["pilot_scores" if pilot else "scores"] = scores
        name = baselines.zero_point_name(r)
        if name == baselines.DEFAULT_ZERO_POINT:
            r["persistence_crps"] = round(per_crps, 4)
        else:
            r["zero_point"] = name
            r["zero_point_crps"] = round(per_crps, 4)
            shown = r["baselines"].get("persistence")
            if shown:
                r["persistence_crps"] = round(scoring.crps_for_round(
                    shown, outcome, r), 4)
    board = []
    for name, e in entries.items():
        board.append({
            "entrant": name,
            "rounds": len(e["crps"]),
            "mean_crps": round(sum(e["crps"]) / len(e["crps"]), 3),
            "mean_skill": round(sum(e["skill"]) / len(e["skill"]), 3),
        })
    board.sort(key=lambda x: -x["mean_skill"])
    return board


def leaderboard_block(rounds, board):
    """`data.leaderboard`: the number board and how many rounds have resolved.

    An unscored pilot resolves but is not a scored round, so it is left out
    of `resolved_rounds` -- the count the site and the paper cite next to the
    board -- and counted under `pilot_resolved`, a key present only when one
    has resolved, so a season without pilots publishes exactly what it did.
    """
    done = [r for r in rounds if r.get("status") == "resolved"]
    block = {"resolved_rounds": sum(1 for r in done
                                    if not season_rules.is_pilot(r)),
             "entries": board}
    pilots = sum(1 for r in done if season_rules.is_pilot(r))
    if pilots:
        block["pilot_resolved"] = pilots
    return block


def profile_outcome(r, resolved, series):
    """(outcome vector, detail) for a profile round past its release.

    A resolution written into `resolutions/resolved.json` wins, for the reason
    `ssa/resolve.py` gives: once written, a resolution is the scoring authority
    and is never recomputed underneath the scores it already fixed. Absent one,
    the vector is read from the cells' own archived series as of the release
    date -- no hand-typed numbers, and reproducible by anyone with the repo.

    Raises rather than returning a partial vector.
    """
    cells = profile_round.cells_for(r)
    res = (resolved or {}).get(r["round_id"])
    if res and res.get("values"):
        return profile_round.outcome_vector(res, cells), dict(res, source="resolved.json")
    detail = profile_round.resolution(r, series or {}, cells)
    return list(detail["vector"]), detail


def build_profile_leaderboard(rounds, resolved, series):
    """The profile board: energy score and skill, per entrant per profile round.

    Kept apart from `build_leaderboard` rather than folded into it, because the
    two are not the same measurement and averaging them would be meaningless: a
    CRPS is in points and an energy score is a distance in sixteen-dimensional
    points-space, and no weighting of the two answers a question anyone asked.
    Skill is the exception and the reason both boards are readable together --
    `scoring.profile_skill` is the scalar skill expression verbatim, so a tenth
    of skill means the same thing on either board.

    `matched` is the table to cite, for the reason `ssa/model_backtest.py`
    gives: it holds only entrants who answered *every* scored profile round, so
    a model that sat out the hard weeks cannot flatter itself with an average
    over the easy ones.
    """
    per_round, entries, skipped, pilot_rounds = [], {}, [], []
    scored_rounds = 0
    for r in rounds:
        if not profile_round.is_profile(r):
            continue
        pilot = season_rules.is_pilot(r)
        nulls = (r.get("profile") or {}).get("baselines") or {}
        if not nulls.get("persistence"):
            skipped.append((r["round_id"], r.get("baseline_note")
                            or "no per-cell persistence null"))
            continue
        if now_utc() < parse_iso(r["release_at"]):
            continue                      # not due; not a problem
        cells = profile_round.cells_for(r)
        try:
            outcome, detail = profile_outcome(r, resolved, series)
        except ValueError as e:
            skipped.append((r["round_id"], str(e)))
            continue
        per_cells = profile_round.persistence_cells(nulls["persistence"], cells)
        per_energy = profile_round.score_cells(per_cells, outcome)["energy"]
        rdir = os.path.join(FORECASTS, r["round_id"])
        if not os.path.isdir(rdir):
            skipped.append((r["round_id"], "no forecasts filed"))
            continue
        rows = []
        for fn in sorted(os.listdir(rdir)):
            if fn[:-5] in HOUSE_TEST_IDS:
                continue        # ours, answering a fixture: not a competitor
            if not fn.endswith(".json"):
                continue
            with open(os.path.join(rdir, fn)) as f:
                fc = json.load(f)
            if not scoreable_forecast(fc):
                skipped.append((f"{r['round_id']}/{fn[:-5]}",
                                "labelled MOCK excluded from scoring"))
                continue
            try:
                sc = profile_round.score_submission(fc, outcome, cells)
            except (ValueError, KeyError) as e:
                # A malformed or partial profile is excluded and named, never
                # repaired: see harness.parse_profile for why filling a cell in
                # would flatter exactly the entrant this round exists to catch.
                skipped.append((f"{r['round_id']}/{fn[:-5]}", str(e)))
                continue
            row = {
                "entrant": fc["entrant"],
                "energy": round(sc["energy"], 4),
                "skill": round(scoring.profile_skill(sc["energy"], per_energy), 4),
                "level": round(sc["level"], 4),
                "structure": round(sc["structure"], 4),
                "mean_cell_crps": round(sc["mean_cell_crps"], 4),
            }
            rows.append(row)
            if pilot:
                continue        # shown on the round, counted on no board
            e = entries.setdefault(fc["entrant"],
                                   {"energy": [], "skill": [], "level": [],
                                    "structure": [], "rounds": []})
            for k in ("energy", "skill", "level", "structure"):
                e[k].append(row[k])
            e["rounds"].append(r["round_id"])
        if not rows:
            skipped.append((r["round_id"], "no scoreable profile submissions"))
            continue
        if not pilot:
            scored_rounds += 1
        rows.sort(key=lambda x: -x["skill"])
        (pilot_rounds if pilot else per_round).append({
            "round_id": r["round_id"],
            "release_at": r["release_at"],
            "cells": list(cells),
            "n_cells": len(cells),
            "persistence_energy": round(per_energy, 4),
            "outcome": {c: v for c, v in zip(cells, outcome)},
            "resolution": {k: detail.get(k) for k in
                           ("method", "release_date", "observed_dates", "source")
                           if detail.get(k) is not None},
            "entries": rows,
        })

    def board_from(names):
        out = []
        for name in names:
            e = entries[name]
            n = len(e["energy"])
            out.append({
                "entrant": name,
                "rounds": n,
                "mean_energy": round(sum(e["energy"]) / n, 4),
                "mean_skill": round(sum(e["skill"]) / n, 4),
                "mean_level": round(sum(e["level"]) / n, 4),
                "mean_structure": round(sum(e["structure"]) / n, 4),
            })
        out.sort(key=lambda x: -x["mean_skill"])
        return out

    matched_names = [n for n, e in entries.items()
                     if len(e["rounds"]) == scored_rounds] if scored_rounds else []
    out = {
        "scored_rounds": scored_rounds,
        "rounds": per_round,
        "board": board_from(list(entries)),
        "matched": board_from(matched_names),
        "matched_rounds": scored_rounds,
        "skipped": [list(s) for s in skipped],
        "note": ("energy score (multivariate CRPS) over the round's cell "
                 "vector; skill = 1 - ES(entrant) / ES(per-cell persistence). "
                 "`matched` holds only entrants who answered every scored "
                 "profile round."),
    }
    # Unscored pilots, scored the same way and kept off `rounds`, the boards
    # and every count above. The key exists only when one does, so a payload
    # without pilots is unchanged.
    if pilot_rounds:
        out["pilot_rounds"] = pilot_rounds
    return out


def ranking_outcome(r, resolved, spec):
    """(truth list, detail) for a ranking round past its release.

    A resolution written into `resolutions/resolved.json` wins, for the reason
    `ssa/resolve.py` gives: once written, a resolution is the scoring authority
    and is never recomputed underneath the scores it already fixed. Absent one,
    the list is recomputed from the committed archives by the round's own rule
    -- no hand-typed answers, and reproducible by anyone with the repository and
    no network at all.
    """
    res = (resolved or {}).get(r["round_id"])
    if res and res.get("items"):
        return (ranking_round.outcome_items(res, spec),
                dict(res, source="resolved.json"))
    detail = ranking_round.resolution(r, spec=spec)
    return list(detail["items"]), detail


def build_ranking_leaderboard(rounds, resolved, ranking_obs=None):
    """The ranking board: list loss and skill, per entrant per ranking round.

    A third section rather than rows on either board above, for the reason the
    profile board is its own: the numbers are not the same measurement. A CRPS
    is in the series' unit, an energy score is a distance in cell-space, and a
    ranking loss is a dimensionless [0, 1] disagreement between two orders.
    Averaging them would produce a number no question has. `skill` is again the
    exception and the reason the three read together -- it is
    `scoring.skill` in all three places, so a tenth of skill is a tenth of the
    null's loss removed wherever it appears.

    `matched` is the table to cite, for the reason `ssa/model_backtest.py`
    gives: it holds only entrants who answered *every* scored ranking round.
    """
    per_round, entries, skipped, pilot_rounds = [], {}, [], []
    scored_rounds = 0
    for r in rounds:
        if not ranking_round.is_ranking(r):
            continue
        pilot = season_rules.is_pilot(r)
        nulls = (r.get("ranking") or {}).get("baselines") or {}
        if not nulls.get("persistence"):
            skipped.append((r["round_id"], r.get("baseline_note")
                            or "no persistence null"))
            continue
        if now_utc() < parse_iso(r["release_at"]):
            continue                      # not due; not a problem
        try:
            spec = ranking_round.spec_for(r)
            outcome, detail = ranking_outcome(r, resolved, spec)
        except (ValueError, RuntimeError) as e:
            skipped.append((r["round_id"], str(e)))
            continue
        try:
            per = ranking_round.score_list(
                ranking_round.normalize(nulls["persistence"]["items"], spec,
                                        where="persistence"),
                outcome, spec)
        except (ValueError, RuntimeError) as e:
            # The null itself failing is not a round to skip quietly: without a
            # denominator there is no skill number, and reporting losses with no
            # skill beside them invites them to be read as one.
            skipped.append((r["round_id"], f"persistence null: {e}"))
            continue
        rdir = os.path.join(FORECASTS, r["round_id"])
        if not os.path.isdir(rdir):
            skipped.append((r["round_id"], "no forecasts filed"))
            continue
        rows = []
        for fn in sorted(os.listdir(rdir)):
            if fn[:-5] in HOUSE_TEST_IDS:
                continue        # ours, answering a fixture: not a competitor
            if not fn.endswith(".json"):
                continue
            with open(os.path.join(rdir, fn)) as f:
                fc = json.load(f)
            if not scoreable_forecast(fc):
                skipped.append((f"{r['round_id']}/{fn[:-5]}",
                                "labelled MOCK excluded from scoring"))
                continue
            try:
                sc = ranking_round.score_submission(fc, outcome, spec)
            except (ValueError, KeyError) as e:
                # Excluded and named, never repaired: see harness.parse_ranking
                # for why padding a short list would score an entrant on a pick
                # it never made.
                skipped.append((f"{r['round_id']}/{fn[:-5]}", str(e)))
                continue
            row = {
                "entrant": fc["entrant"],
                "loss": round(sc["loss"], 4),
                "skill": round(ranking_round.ranking_skill(sc["loss"],
                                                           per["loss"]), 4),
                "exact_positions": sc["exact_positions"],
            }
            for k in ("overlap", "discordant_pairs", "pairs"):
                if k in sc:
                    row[k] = sc[k]
            rows.append(row)
            if pilot:
                continue        # shown on the round, counted on no board
            e = entries.setdefault(fc["entrant"],
                                   {"loss": [], "skill": [], "rounds": []})
            e["loss"].append(row["loss"])
            e["skill"].append(row["skill"])
            e["rounds"].append(r["round_id"])
        if not rows:
            skipped.append((r["round_id"], "no scoreable ranking submissions"))
            continue
        if not pilot:
            scored_rounds += 1
        rows.sort(key=lambda x: -x["skill"])
        (pilot_rounds if pilot else per_round).append({
            "round_id": r["round_id"],
            "release_at": r["release_at"],
            "kind": spec["kind"],
            "loss_rule": spec["loss"],
            "length": spec["length"],
            "persistence_loss": round(per["loss"], 4),
            "persistence_items": list(nulls["persistence"]["items"]),
            "outcome": list(outcome),
            "resolution": {k: detail.get(k) for k in
                           ("method", "week_start", "week_end", "source")
                           if detail.get(k) is not None},
            "entries": rows,
        })

    def board_from(names):
        out = []
        for name in names:
            e = entries[name]
            n = len(e["loss"])
            out.append({
                "entrant": name,
                "rounds": n,
                "mean_loss": round(sum(e["loss"]) / n, 4),
                "mean_skill": round(sum(e["skill"]) / n, 4),
            })
        out.sort(key=lambda x: -x["mean_skill"])
        return out

    matched_names = [n for n, e in entries.items()
                     if len(e["rounds"]) == scored_rounds] if scored_rounds else []
    out = {
        "scored_rounds": scored_rounds,
        "rounds": per_round,
        "board": board_from(list(entries)),
        "matched": board_from(matched_names),
        "matched_rounds": scored_rounds,
        "skipped": [list(s) for s in skipped],
        "note": ("a point-scored ordered list: rank-biased overlap (p fixed in "
                 "the round) for an open-set top-N, normalized Kendall tau "
                 "distance for a fixed basket. skill = 1 - loss(entrant) / "
                 "loss(last week's list). `matched` holds only entrants who "
                 "answered every scored ranking round. When persistence is "
                 "perfect the denominator is zero and the convention "
                 "(`scoring.skill`) scores every entrant 0 for that round; "
                 "`persistence_loss` is published so that is visible."),
    }
    if pilot_rounds:
        out["pilot_rounds"] = pilot_rounds      # as in the profile board
    return out


def michigan_history():
    """Michigan sentiment. Delegates to the registry, which has no fallback.

    There used to be a fallback here, to FRED, so the arena would not go dark
    if the university's plain CSV moved. It went dark in a worse way instead:
    FRED carries the series a month behind at Michigan's request, so on the one
    run where the official table was briefly unreachable the fallback answered
    with a history ending a month early and nothing downstream could tell. That
    run wrote the lock snapshot for `umich-2026-08-prelim`, whose baselines were
    then anchored a month stale and whose resolution silently became July's
    final rather than August's preliminary. See ssa/series.michigan_history.
    """
    return series_registry.michigan_history()


def load_model_backtest():
    """Real LLM backtest results, when a run has been committed.

    Written by tools/run_model_backtest.py. Absent until someone with API keys
    runs it, which is why the placeholder path below still exists.
    """
    path = os.path.join(ROOT, "backtest", "model_backtest.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        mb = json.load(f)
    return {
        "window": mb.get("window"),
        "start": mb.get("start"),
        "releases": mb.get("matched_releases"),
        "entrants": mb.get("entrants"),
        "board": mb.get("matched"),
        "trajectory": mb.get("trajectory"),
        "per_series": mb.get("per_series"),
        "per_series_trajectory": mb.get("per_series_trajectory"),
        "failures": mb.get("failures"),
        "cutoffs": mb.get("cutoffs"),
    }


def next_operational_times(season, now):
    """(next close, next round lock), both after ``now``. They are the same
    instant now that a round closes on its own lock, and both are kept because
    the operator rows name them separately.

    They are computed once and attached to every source row.  A source outage
    without the next moment it can hurt is an alert an operator cannot triage.
    """
    locks = [parse_iso(r["lock_at"]) for r in (season or {}).get("rounds", [])]
    future_locks = sorted(t for t in locks if t > now)
    future_deadlines = sorted({batches.effective_deadline(r["lock_at"])
                               for r in (season or {}).get("rounds", [])
                               if batches.effective_deadline(r["lock_at"]) > now})
    return (future_deadlines[0] if future_deadlines else None,
            future_locks[0] if future_locks else None)


def run_source_tasks(tasks, run_status, *, next_deadline=None, next_lock=None):
    """Run independent source loaders without discarding sibling successes.

    A task is ``(name, route, loader[, same_source_archive])``.  ``loader``
    validates before it archives and returns ``(value, evidence)``.  The
    optional archive loader re-parses the exact manifest body for *that same
    source*; it is marked stale/deadline-risk and is never treated as evidence
    of a new release.  Every task runs even when an earlier one fails, so a 403
    on one source cannot prevent another source's valid vintage from being
    committed.
    """
    values, failures = {}, []
    for task in tasks:
        if len(task) == 3:
            name, route, loader = task
            archive = None
        elif len(task) == 4:
            name, route, loader, archive = task
        else:
            raise ValueError("source task must have 3 or 4 fields")
        run_status.source_started(
            name, route=route, next_lock=next_lock,
            next_deadline=next_deadline)
        try:
            value, evidence = loader()
        except Exception as exc:                       # noqa: BLE001 - isolated
            if archive is not None:
                try:
                    value, evidence = archive()
                except Exception as archive_error:     # noqa: BLE001 - reported together
                    combined = RuntimeError(
                        f"live attempt failed ({type(exc).__name__}: {exc}); "
                        "no valid same-source archive was usable "
                        f"({type(archive_error).__name__}: {archive_error})")
                    run_status.source_failed(
                        name, combined, route=route, next_lock=next_lock,
                        next_deadline=next_deadline)
                    failures.append((name, combined))
                    continue
                values[name] = value
                run_status.source_degraded(
                    name, exc, route=route, archive_evidence=evidence,
                    next_lock=next_lock, next_deadline=next_deadline)
                continue
            run_status.source_failed(
                name, exc, route=route, next_lock=next_lock,
                next_deadline=next_deadline)
            failures.append((name, exc))
            continue
        values[name] = value
        run_status.source_succeeded(
            name, route=route, evidence=evidence, next_lock=next_lock,
            next_deadline=next_deadline)
    return values, failures


def build_and_account_registry_sources(
        approval, generic, umich_rows, sources, unavailable_sources,
        run_status, *, next_deadline=None, next_lock=None):
    """Main's scalar-registry boundary, callable for fault-injection tests.

    Adapters may keep serving a validated same-source archive after their live
    request fails.  ``series.build_all`` collects those non-fatal diagnostics;
    this seam preserves the resulting series but turns the semantic source
    stale/deadline-risk.  A derivation that cannot return valid rows remains an
    atomic source failure and removes only that source's series.
    """
    registry_sources = sorted(
        {spec["source"] for spec in series_registry.SERIES.values()}
        - {"sb_approval", "sb_generic", "umich", "aaii"})
    for name in registry_sources:
        run_status.source_started(
            name, route=f"ssa.series:{name}",
            next_lock=next_lock, next_deadline=next_deadline)

    diagnostics = []
    try:
        series, registry_failures = build_series(
            approval, generic, umich_rows, sources,
            unavailable_sources=unavailable_sources,
            isolate_failures=True, source_diagnostics=diagnostics)
    except Exception as error:                     # noqa: BLE001 - persisted by caller
        run_status.source_failed(
            "series_registry", error, route="ssa.series.build_all",
            next_lock=next_lock, next_deadline=next_deadline)
        raise

    by_source = {}
    for item in diagnostics:
        if not isinstance(item, dict):
            item = {"source": "series_registry", "error": item,
                    "archive_evidence": "same-source archive used"}
        by_source.setdefault(item.get("source") or "series_registry", []).append(item)

    new_failures = []
    for name, error in sorted(registry_failures.items()):
        route = f"ssa.series:{name}" if name in registry_sources else None
        run_status.source_failed(
            name, error, route=route, next_lock=next_lock,
            next_deadline=next_deadline,
            evidence="series derivation rejected this source atomically")
        new_failures.append((name, error))

    for name in registry_sources:
        if name in registry_failures:
            continue
        count = sum(spec["source"] == name and sid in series
                    for sid, spec in series_registry.SERIES.items())
        degraded = by_source.get(name) or []
        if degraded:
            messages, evidence = [], []
            for item in degraded:
                error = item.get("error")
                scope = item.get("scope") or "live"
                messages.append(
                    f"{scope}: {type(error).__name__}: "
                    f"{reliability.error_text(error)}")
                if item.get("archive_evidence"):
                    evidence.append(str(item["archive_evidence"]))
            run_status.source_degraded(
                name, RuntimeError("; ".join(messages)),
                route=f"ssa.series:{name}",
                archive_evidence=("; ".join(sorted(set(evidence))) or
                                  "same-source adapter archive used"),
                next_lock=next_lock, next_deadline=next_deadline)
        else:
            run_status.source_succeeded(
                name, route=f"ssa.series:{name}",
                evidence=f"{count} validated non-empty series",
                next_lock=next_lock, next_deadline=next_deadline)
    return series, registry_failures, new_failures, diagnostics


def print_operator_status(run_status):
    print("\noperator:")
    for line in run_status.summary():
        print(" ", line)


def _load_previous_operator():
    try:
        with open(OPERATOR) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None



def main():
    # Local runs read keys from .env; in CI they arrive as Actions secrets
    # and no .env exists, so already-set variables always win.
    envfile.load()
    now = now_utc()
    with open(QUESTIONS) as f:
        season = json.load(f)
    next_deadline, next_lock = next_operational_times(season, now)
    run_status = reliability.RunStatus(now)
    skip_filing = os.environ.get("SSA_SKIP_FILING") == "1"
    # A configured rollout without both secrets must stop before any model is
    # called.  Otherwise the paid answer could exist only in an ephemeral log.
    seal.require_rollout_consistent()
    seal.require_ready()
    if skip_filing:
        run_status.carry_entrant_states(_load_previous_operator())

    # One fetch per upstream file, shared by the series registry and by the
    # averages below, so the site's headline numbers and its series can never
    # be built from different snapshots of the same source.
    # A body becomes the current archive vintage only after its parser accepts
    # it. A 200 carrying a login page or a shifted table is evidence of a
    # failed attempt, not a safe replacement for yesterday's valid vintage.
    # Twenty-one of the registered series come out of one published Google
    # Sheet that is revised in place, so without a dated vintage a resolution
    # computed from it today cannot be rechecked tomorrow. See ssa/provenance.py.

    def load_sb(name, url, note):
        if health.has_ended(name, now.date()):
            return archive_sb(name, url)       # final: nothing left to fetch

        def load():
            raw = silverbulletin.fetch_text(url)
            rows = validate_silverbulletin_rows(
                name, silverbulletin.parse(raw),
                today=now.date())  # before manifest update
            block = provenance.record(name, url, raw, note=note)
            return {"rows": rows, "provenance": block}, \
                f"{block['file']} sha256={block['sha256']}"
        return load

    def archive_sb(name, url):
        def load():
            raw, block = provenance.current(name, expected_url=url)
            rows = validate_silverbulletin_rows(
                name, silverbulletin.parse(raw.decode("utf-8")),
                today=now.date())
            return {"rows": rows, "provenance": block}, \
                (f"same-source {block['file']} sha256={block['sha256']} "
                 f"fetched_at={block.get('fetched_at')}")
        return load

    def load_umich():
        rows = series_registry.michigan_history()
        raw = encode_umich_composite(
            series_registry.MICHIGAN_RAW,
            series_registry.MICHIGAN_PRELIM_RAW)
        block = provenance.record(
            "umich", series_registry.MICHIGAN_URL,
            raw, ext="json",
            note=(series_registry.MICHIGAN_SOURCE + "; hash-covered canonical "
                  f"raw composite of {umich.URL} and {umich.PRELIM_URL}"))
        return {"rows": rows, "provenance": block}, \
            f"{block['file']} sha256={block['sha256']}"

    def archive_umich():
        # Re-run both live parsers over the manifest-hashed envelope.  A legacy
        # finals-only file, a missing preliminary response, or a modified byte
        # is unsafe.  site/data.json is derived output, never source evidence.
        raw, block = provenance.current(
            "umich", expected_url=series_registry.MICHIGAN_URL)
        rows = parse_umich_composite(raw)
        return {"rows": rows, "provenance": block}, \
            (f"same-source {block['file']} sha256={block['sha256']} contains "
             "validated finals+preliminary raw responses")

    # AAII serves a ~22-week rolling window with no deeper machine-readable
    # history, so the committed vintages *are* the long history: each week the
    # window slides and the archive keeps the week that fell off. The body is
    # parsed with the asof from the response that carried it (the page's dates
    # have no year), and both go into `sources` so the registry never fetches
    # a second, different snapshot of the same page.
    def load_aaii():
        raw, asof = aaii.fetch_text()
        rows = aaii.parse(raw, asof)       # validate before manifest update
        block = provenance.record(
            "aaii", aaii.URL, raw, ext="html",
            note=("AAII sentiment survey results page, a ~22-week rolling "
                  f"window parsed against the response's own date {asof}; "
                  "the full 1987-present .xls is OLE2 and unreadable without "
                  "a dependency"))
        return {"rows": rows, "provenance": block}, \
            f"{block['file']} sha256={block['sha256']}"

    def archive_aaii():
        raw, block = provenance.current("aaii", expected_url=aaii.URL)
        match = re.search(
            r"parsed against the response's own date (\d{4}-\d{2}-\d{2})",
            block.get("note") or "")
        if not match:
            raise RuntimeError(
                "aaii: archived vintage has no response-date parsing anchor")
        asof = date.fromisoformat(match.group(1))
        rows = aaii.parse(raw.decode("utf-8"), asof)
        return {"rows": rows, "provenance": block}, \
            (f"same-source {block['file']} sha256={block['sha256']} "
             f"parsed_asof={asof}")

    loaded, source_failures = run_source_tasks([
        ("sb_approval", silverbulletin.APPROVAL_URL,
         load_sb("sb_approval", silverbulletin.APPROVAL_URL,
                 "Silver Bulletin poll database, published as a Google Sheet"),
         archive_sb("sb_approval", silverbulletin.APPROVAL_URL)),
        ("sb_generic", silverbulletin.GENERIC_URL,
         load_sb("sb_generic", silverbulletin.GENERIC_URL,
                 "Silver Bulletin generic-ballot database, published as a Google Sheet"),
         archive_sb("sb_generic", silverbulletin.GENERIC_URL)),
        ("umich", series_registry.MICHIGAN_URL, load_umich, archive_umich),
        ("aaii", aaii.URL, load_aaii, archive_aaii),
    ], run_status, next_deadline=next_deadline, next_lock=next_lock)

    # Every independent loader above has already run and every success is on
    # disk.  A source with neither live data nor a validated same-source archive
    # makes only its own series unavailable.  The registry below omits those
    # series, so their rounds have no baseline and are held without a provider
    # call; unrelated rounds still file.  The run remains red at the end.
    unavailable_sources = {name for name, _error in source_failures}
    sources = {name: block["rows"] for name, block in loaded.items()}
    prov = {name: block["provenance"] for name, block in loaded.items()}
    for name, block in sorted(prov.items()):
        print(f"  {name:12s} {block['bytes']:>9,}B  sha {block['sha256'][:12]}")
    approval = (silverbulletin.approval_polls(rows=sources["sb_approval"])
                if "sb_approval" in sources else [])
    generic = (silverbulletin.generic_ballot_polls(rows=sources["sb_generic"])
               if "sb_generic" in sources else [])
    umich_rows = sources.get("umich") or []
    try:
        series, registry_failures, new_failures, _diagnostics = \
            build_and_account_registry_sources(
                approval, generic, umich_rows, sources,
                unavailable_sources, run_status,
                next_deadline=next_deadline, next_lock=next_lock)
    except Exception as error:                     # noqa: BLE001 - persisted below
        run_status.write(OPERATOR)
        print_operator_status(run_status)
        raise
    source_failures.extend(new_failures)
    unavailable_sources.update(registry_failures)
    if "sb_approval" in registry_failures:
        approval = []
    if "sb_generic" in registry_failures:
        generic = []
    if "umich" in registry_failures:
        umich_rows = []

    try:
        trackers = build_trackers(
            approval, generic, series,
            next_release_for(season, "umich_sentiment", now),
            umich_source=(prov.get("umich") or {}).get("note"))
    except Exception as error:                     # noqa: BLE001 - persisted below
        run_status.source_failed(
            "series_registry", error, route="ssa.series.build_trackers",
            next_lock=next_lock, next_deadline=next_deadline)
        run_status.write(OPERATOR)
        print_operator_status(run_status)
        raise
    resolved = {}
    if os.path.exists(RESOLVED):
        with open(RESOLVED) as f:
            resolved = json.load(f)

    # Ranking rounds read ordered lists rather than a scalar series, from their
    # own archives. Gathered once, before the rounds are built, so that no
    # network call happens inside `build_rounds` and so every consumer below --
    # the nulls, the prompts, the pricing pass and the board -- reads the
    # identical object.
    ranking_obs, ranking_source_failures = load_ranking_sources(
        season, run_status, fetch=True, next_deadline=next_deadline,
        next_lock=next_lock)
    source_failures.extend(ranking_source_failures)

    from . import consumer_round
    for definition in season['rounds']:
        if 'consumer' in definition and not ranking_round.is_ranking(definition):
            series[definition['series']] = consumer_round.history(definition, before=now)
    rounds, hist_by_round = build_rounds(season, series, resolved, now,
                                         ranking_obs)
    # The workflow runs this module twice: once to fetch and file, then again
    # after `ssa.resolve` so the leaderboard reflects anything just resolved
    # instead of waiting six hours. Only the *second* purpose needs the second
    # pass, and it was silently paying for the first one too.
    #
    # A forecast that failed writes no file, so the second pass finds nothing
    # cached and calls the provider again. That is free when the failure was a
    # dead key -- and it is not free at all when the failure was a timeout or a
    # dropped stream, because the model generated the answer and the provider
    # billed it. On 2026-08-12 glm timed out at the full 600-second read budget
    # in both passes of one run: twenty minutes of generation, paid for twice,
    # recorded zero times. That run took 21 minutes, and every long run in the
    # history is this shape.
    #
    # So the second pass rebuilds the site and files nothing.
    if skip_filing:
        print("\nSSA_SKIP_FILING=1: rebuilding from what is on disk, "
              "calling no provider")
        filed, filing_failures = 0, []
    else:
        filed, filing_failures = file_baseline_forecasts(
            rounds, hist_by_round, now, series, ranking_obs,
            run_status=run_status)
    revealed, signed_revealed, crowd_filed, stamped = finalize_locked_forecasts(
        rounds, now)
    if revealed:
        print(f"revealed {revealed} sealed forecast(s)")
    if signed_revealed:
        print(f"revealed {signed_revealed} signed POST forecast(s)")
    if crowd_filed:
        print(f"crowd filed for {crowd_filed} round(s)")

    # Whether each source is still answering, and whether the arena still knows
    # the answer. A flake must not cost a run; an outage must be loud at once,
    # because everything downstream keeps working perfectly while publishing
    # numbers that stopped moving. See ssa/health.py for the two clocks.
    source_health = health.check(now)
    print("\nsources:")
    for line in health.report(source_health):
        print(line)
    for health_row in source_health:
        run_status.source_health(
            health_row, next_lock=next_lock, next_deadline=next_deadline)
    operator_status = run_status.write(OPERATOR)
    print_operator_status(run_status)
    board = build_leaderboard(rounds, resolved)
    profile_board = build_profile_leaderboard(rounds, resolved, series)
    ranking_board = build_ranking_leaderboard(rounds, resolved, ranking_obs)
    attach_round_scores(rounds, profile_board, ranking_board)
    crowds = build_subcrowds(rounds, resolved, profile_board, ranking_board)
    main_board = build_main_board(rounds)
    replay_series = {
        name: series[name]
        for name in ("umich_sentiment", "yougov_approval", "mc_approval",
                     "yougov_generic_margin")
        if name in series
    }
    bt = backtest.run(replay_series)
    real_mb = load_model_backtest()
    if real_mb:
        # A real run exists, so the placeholders below are skipped entirely.
        #
        # The measured board goes into `overall` and `spans` as well as under
        # `models`, because those are the keys the site renders. Putting real
        # numbers only under a new key is how the pages ended up showing no
        # model rows at all: the placeholder path used to populate `overall`,
        # so removing it silently emptied every model table.
        #
        # The board is the matched table -- models and baselines scored on the
        # identical set of releases -- so the rows in it are comparable to each
        # other. That is not true of the long baseline replay in `spans`, which
        # covers all 339 releases including stretches no model was scored on,
        # so the two are not mixed: the measured board replaces them rather
        # than being appended to them.
        bt["models"] = real_mb
        bt["mock_models"] = []
        # `mb_board`, NOT `board`. `board` is the *live* leaderboard, built at
        # line 751 from resolved rounds, and it is published as
        # leaderboard.entries. Assigning to that name here overwrites it with
        # the backtest table, so the site presents backtest CRPS over 22
        # historical releases as though it were the live season's standings --
        # next to a resolved_rounds count that disagrees with it.
        #
        # CLAUDE.md records this exact bug being found and fixed once already.
        # It came back the moment this block was edited again, because the
        # names still collide. Renaming is the fix that does not depend on
        # anyone remembering.
        mb_board = real_mb.get("board") or []
        if mb_board:
            bt["baseline_replay"] = {"overall": bt["overall"],
                                     "spans": bt["spans"],
                                     "n_rounds": bt.get("n_rounds")}
            bt["overall"] = mb_board
            bt["spans"] = {k: mb_board for k in bt["spans"]}
            bt["n_rounds"] = real_mb.get("releases") or bt.get("n_rounds")
            # The charts draw whichever entrants this list names, and read
            # their values out of trajectory[].skills. Both were populated by
            # the placeholder path; leaving them empty is why every model curve
            # vanished while the numbers themselves were correct.
            bt["model_entrants"] = [e for e in (real_mb.get("entrants") or [])
                                    if e not in baselines.DEFAULT]
            if real_mb.get("trajectory"):
                bt["baseline_replay"]["trajectory"] = bt["trajectory"]
                bt["trajectory"] = real_mb["trajectory"]
            if real_mb.get("per_series"):
                bt["baseline_replay"]["per_series"] = bt["per_series"]
                bt["per_series"] = real_mb["per_series"]
            # Per-tracker curves. Without these the tracker tabs can only draw
            # the tracker's own line plus a dot per open round, so a model that
            # is good at Michigan and bad at the generic ballot looks identical
            # on both -- the per-series difference exists in the data and had
            # nowhere to be shown.
            if real_mb.get("per_series_trajectory"):
                bt["per_series_trajectory"] = real_mb["per_series_trajectory"]
            bt["note"] = (
                f"{real_mb.get('releases')} releases every entrant answered, "
                f"{real_mb.get('window', {}).get('first')} to "
                f"{real_mb.get('window', {}).get('last')}. Each model is scored "
                "only on releases after its own training cutoff; this table is "
                "the intersection, so every row is measured on the same points. "
                "Rows ending -zeroshot saw the question and no series history.")
    # No `else`. Deleting the placeholder path was right -- it invented model
    # rows -- but it left a bare `else:` behind, and a bare `else:` is not a
    # no-op in Python, it is an IndentationError. That made the whole module
    # unimportable, so `ssa.refresh` and `ssa.resolve` both died at startup and
    # the pipeline stopped, three days before the first release resolves.
    #
    # When no measured backtest exists the baseline replay already in `bt` is
    # the honest answer, and publishing it unaccompanied is the intended
    # behaviour rather than something to fill in.

    charts = {}
    if approval:
        charts["approval_avg"] = average.weekly_series(approval, 80)
    if generic:
        charts["generic_margin"] = average.weekly_series(generic, 80)
    # `yougov_rv_approval` is charted beside the adult series rather than in
    # place of it: the adult line is what rounds up to w39 were asked about,
    # and the publisher stopped reporting it on 2026-09-08, so on its own the
    # Economist/YouGov task showed a line that ended a month before Season 0's
    # entrants arrived. The RV series is one base throughout -- 85 waves -- so
    # it charts without a splice.
    for name in ("umich_sentiment", "yougov_approval", "yougov_rv_approval",
                 "mc_approval", "ec_cci_eu", "ec_cci_ea"):
        if name in series:
            # Monthly sources carry decades of history; the chart shows four years.
            charts[name] = (series[name][-48:]
                            if name in ("umich_sentiment", "ec_cci_eu", "ec_cci_ea")
                            else series[name])
    for sid, points in series.items():
        if sid in consumer_round.SERIES_SOURCE or domains.domain_of(sid, strict=False) == 'urban':
            charts[sid] = [{"date": p['date'], 'value': p['value']} for p in points[-24:]]

    # The task registry is checked before anything is written: a task that names a
    # series the pipeline does not know is a registry bug, not a data hole.
    task_rows = task_registry.publish_or_raise()
    data = {
        "generated_at": iso(now),
        "season": season["season"],
        "trackers": trackers,
        "rounds": rounds,
        "entrants": load_entrants(),
        # Who has left the arena and since when; the board's Standard view keeps to the rest.
        "retired": retirement(rounds, load_entrants(), now),
        "leaderboard": leaderboard_block(rounds, board),
        # Season 0 main board: every shape, from one common start (build_main_board).
        "season0_main": main_board,
        # The joint sixteen-cell rounds, scored with the energy score. A
        # separate section rather than rows on the board above: the two use
        # different scoring rules on different objects, and only `skill` is
        # comparable across them.
        "profile": profile_board,
        # The ordered-list rounds, scored with a metric on lists. Separate for
        # the same reason `profile` is separate: only `skill` is comparable
        # across the three sections.
        "ranking": ranking_board,
        # The crowd split by source: reference rows with coverage and paired
        # differences, kept out of every board (build_subcrowds).
        "crowds": crowds,
        "backtest": bt,
        "charts": charts,
        "series_tail": {k: v[-8:] for k, v in series.items()},
        # The released ranked lists behind a ranking task, so its tracker has a past.
        "lists": published_lists(),
        "tasks": task_rows,
        "entrant_status": entrant_status.build(rounds, load_entrants()),
        # Which URL, fetched when, and where the saved raw body is -- per
        # upstream file, and per series through its `source` key. A page can
        # then say "this figure came from that file at that time" instead of
        # crediting a brand.
        "sources": dict(prov, repo="https://github.com/Social-Atoms/social-sim-arena"),
        # One entry per locked round: the manifest that fixes every forecast
        # hash at the lock, and whether its proof has reached a Bitcoin block
        # yet. A reader runs `ots verify` on the file and needs to trust
        # nobody here.
        "stamps": {st["round_id"]: st for st in stamped},
        # Per source: how long since a successful fetch, how long since the
        # content moved, and the budget each is judged against. A page that
        # renders a number should be able to say how old it is.
        "source_health": source_health,
        # Finite source and entrant-round states with the evidence and action
        # an operator needs.  Also written to site/operator.json so a source
        # failure that prevents data.json from rebuilding still leaves a
        # machine-readable incident record.
        "operator_status": operator_status,
        "series_provenance": {
            sid: prov.get(spec["source"], {}).get("source", spec["source"])
            for sid, spec in series_registry.SERIES.items()
        },
    }
    # Last gate before a public artifact. See `assert_site_contract`.
    assert_site_contract(data["rounds"])
    season0.publish_artifacts(data)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(data, f, indent=1)
    try:
        sharecard.build(data)
    except Exception as e:
        print("sharecard skipped:", e)
    print("wrote", OUT)
    keyed = sorted(m for m in harness.MODELS if harness.has_key(m))
    print("forecast files filed:", filed,
          "| models with a key:", keyed or "none")
    print("approval polls:", len(approval), "| generic:", len(generic),
          "| umich points:", len(umich_rows))
    print("approval avg:",
          (trackers.get("trump_approval_avg") or {}).get("value", "unavailable"),
          "| generic margin:",
          (trackers.get("generic_ballot_avg") or {}).get("value", "unavailable"))

    # A fallback that nobody sees is the failure this design exists to avoid:
    # the site renders, the leaderboard updates, and four entrants have quietly
    # moved to a different endpoint at a lower reasoning depth. So a run that
    # used the standby says so, in the same place it says everything else.
    down = harness.dead_routes()
    if down:
        print(f"\n{len(down)} route(s) failed terminally and fell back to the "
              "OpenRouter standby:")
        for env, host in down:
            print(f"  - {env} @ {host}")
        print("  Forecasts filed this way carry via=openrouter in their notes "
              "and the standby's own input hash, so the run after the account "
              "is fixed re-asks the vendor and upgrades them automatically.")

    if source_failures:
        print(f"\n{len(source_failures)} source(s) failed; affected rounds were "
              "held and unrelated forecasts were preserved:")
        for name, error in source_failures:
            print(f"  - {name}: {type(error).__name__}: {error}")

    if filing_failures:
        # site/data.json and every successful forecast are already on disk, so
        # the workflow's commit step (which runs with if: always()) still lands
        # them and a round does not miss its participant deadline over one bad
        # provider. The non-zero exit makes the failure impossible to ignore.
        print(f"\n{len(filing_failures)} forecast(s) failed and were NOT filed:")
        for f in filing_failures:
            print("  -", f)
    if source_failures or filing_failures:
        details = []
        if source_failures:
            details.append(f"{len(source_failures)} source(s)")
        if filing_failures:
            details.append(f"{len(filing_failures)} entrant forecast(s)")
        raise SystemExit(
            " and ".join(details) + " failed. Affected rounds were held; "
            "successful source vintages and forecasts were kept. Nothing was "
            "silently substituted or mocked for scoring.")


if __name__ == "__main__":
    main()
