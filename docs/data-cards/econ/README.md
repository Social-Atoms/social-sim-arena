# Econ Track data cards (proposed, not live)

Seven cards drafted 2026-12-14 from the owner doc "SSA - Econ". None is approved; no adapter, series or
question exists for them yet, so nothing here is published or scored.

| Card | Status | Proposed first lock |
|---|---|---|
| bls-cps-unemployment-education | in_review | 2027-02-03 |
| dol-ui-claims | in_review | 2027-01-12 |
| fed-h8-consumer-credit | in_review (2027 release dates estimated) | 2027-01-20 |
| nyfed-sce-inflation-income | in_review | 2027-02-06 |
| nyfed-hhdc-cc-delinquency-age | in_review | 2027-02-07 |
| bea-pce-real-categories | draft (data route unresolved) | — |
| nyfed-sce-household-spending | draft (three waves a year) | — |

They sit in this subfolder, not in `docs/data-cards/`, because `tests/test_urban.py` reads every
`docs/data-cards/*.rounds.json` as an Urban round. Move a card up once its adapter and series are registered.
