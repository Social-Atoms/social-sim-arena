# Market and Urban rollout — December 2026

This release adds a future question batch to the current arena. It preserves
published questions, results, scoring and the frozen S0/Common cohort. It does
not reset the leaderboard or create a separate Season 1.

## Rights standard (15 November)

A source is usable unless its terms prohibit the route SSA fetches it by, SSA
keeping an archived copy of what it scored, or publishing scores. Attribution,
disclaimer and indemnity clauses are conditions, not prohibitions; maintainers
confirm each verdict in `ssa/inventory.py`. Every credit line and required
disclaimer is written once in `ssa/source_notices.py` and printed on each
question page and under "Data sources & terms" in the docs.

## Launch schedule

| Track | Target | First listing (UTC) |
| --- | --- | --- |
| Market | AAII bull–bear spread for the weekly survey ending 23 December | 15 Dec, 15:00; locks 22 Dec, 15:00; the following release is estimated |
| Market | EU and euro-area January consumer confidence | 12 Jan, 15:00; locks 19 Jan, 15:00; flash 21 Jan; settles on the 28 Jan full release |
| Urban | Singapore Category A COE | 14 Dec, 03:00; locks 21 Dec, 03:00 |
| Urban | NYC 311, New York subway, national TSA checkpoint throughput, Seattle community calls | 14 Dec, 04:59–07:59; corresponding locks 21 Dec |
| Urban | Singapore taxi availability and HDB carpark occupancy | 16–17 Dec; corresponding locks 23–24 Dec |
| Urban | Singapore LTA station and bus interchange volumes, BLS rent CPI | Later releases on each source’s calendar |
| Urban | Austin mixed-beverage receipts and Chicago CTA rail ridership | February–April 2027 target months, integrated from #276 |

The earliest round needs the production deployment by **14 December at 03:00 UTC
(14:00 Sydney)** for its full listing week. The manifest drops the original
November survey rounds and Urban locks that did not leave a full week.
NY Fed SCE spending, stocks, unemployment and the Urban moving profile are
wired for a later wave once its release is confirmed. The European Commission's
[2027 release calendar](https://ec.europa.eu/economy_finance/db_indicators/surveys/documents/calendar/Publication%20dates%202027.pdf)
supplies the flash and full-release timestamps.

The new scalar targets take `quantile_grid` with 21 ordered values at
`(i − 0.5) / 21`, or `mean` and `sd`. Both formats and the reference forecast
use the same 21-point pinball score. Existing published questions retain their
scoring. The Urban cards still set each target’s reference, observation window
and missing-data rule. Profile and ranking questions use their registered
contracts. Weighted multi-station profiles and special-event designs need
their own reviewed rounds.

The [Market source spec](https://docs.google.com/document/d/1bQ_t1HlgdA5PIfARGs2VU_u8ysVAaojSj92KeumiNDY/edit)
and [Urban dataset spec](https://docs.google.com/document/d/1cColIJonaIfA4dlclnWUat2_zRz6nT5eF48QVSkuGp0/edit)
describe the wider research program. The Urban opening uses the routine targets:
systemwide subway and checkpoint counts, city service calls and the named
Singapore locations. Geography profiles, congestion events, Zillow rankings,
and proposals such as Bluebikes remain future question designs. The existing
Market IMDb vote-count/ranking implementation still needs a reviewed future
film slate and a capture rehearsal before publication.

## Waiting outside this release's active question set

| Sources | What is still needed |
| --- | --- |
| Michigan inflation | Written publisher approval received 4 December for academic, free, ad-free display of agreed attributed headlines. The next question needs an official release date and verified first-print capture. Originals stay private. |
| Netflix, ACSI | Source-specific permission to publish resolved values |
| NYT | Evidence for the sales/publication window; API key is configured |
| Steam | Production key and reviewed measurement window |
| US Mint | Eligible product evidence and adjacent manual reports |
| Zillow | Private archive support; metro profile and ranking questions need review |
| OpenTable | Parked; no collection or activation |

These sources are not added as live questions. Disabled reusable adapters may
remain in dev; their existence does not bypass admission. The pending review PR
holds the outstanding decisions and original cards without enabling collection.

## Regular data fetching

`market-urban-data-fetch` runs at minute 37 every six hours, independently of
model forecasting. It can also be dispatched manually on a reviewed branch.
It checks inventory rights before each public collector, captures each source
independently, and records sanitized status in `sources/track-fetch-status.json`.
A failed source cannot skip later sources. Successful public captures are kept
before the job reports failures. Consumer originals remain age-encrypted on the
existing sealed branch; public consumer data is rebuilt only after persistence.
No provider keys or participant signing keys are supplied to this workflow.

The existing six-hour forecast/resolve refresh is retained. The additional
NYC pre-lock captures, BLS release-hour captures and Singapore Friday/Saturday
captures remain scheduled. Manual MTA/Mint routes are not replaced by scraping.
MTA and TSA are captured once a UTC day by the same collector since their rights were granted (15 November); a refused MTA fetch falls back to a person's weekend download (`tools/ingest_mta_daily.py`), a refused TSA fetch to a maintainer's Mac. The MTA export moved to `data.ny.gov/api/v3/views/sayj-mze2/export.csv`; the old `rows.csv` export is retired on 22 December 2026 (its `Sunset` header).

GitHub schedule triggers run only after the workflows reach the default branch
(main). A dev merge or preview is not production activation. LTA_API_KEY and
NYT_API_KEY are configured; the existing age recipient/identities are reused.
STEAM_API_KEY is absent, so Steam stays in preparation.

Before main merges, review the future dates and the pending-source exclusions.
If the release slips past a new lock, move only unpublished questions forward;
never backdate admission or rewrite an already public question.
