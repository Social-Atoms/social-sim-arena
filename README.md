<p align="center">
  <img src="brand/ssa-mark-512-dark.svg" width="120" alt="">
</p>

<h1 align="center">Social Simulation Arena</h1>

<p align="center"><strong>Social Simulation vs. The Real Future</strong></p>

<p align="center">Can a simulator predict a public before it moves?</p>

<p align="center">
  <a href="https://social-simulation-arena.com">Site</a> ·
  <a href="https://social-simulation-arena.com/docs.html">Docs</a> ·
  <a href="https://social-simulation-arena.com/background.html">Background</a> ·
  <a href="https://social-simulation-arena.com/faq.html">FAQ</a> ·
  <a href="https://social-simulation-arena.com/index.html#leaderboard">Leaderboard</a>
</p>

<p align="center">
  <img src="assets/teaser.png" width="100%" alt="The published past on the left; the lock; then the real future, where forecasts are filed before the answer exists and graded in public.">
</p>

A live benchmark for social simulation. Before each release, entrants forecast what a population will do: how it will answer a poll, what it will search for, what it will read. Forecasts lock before the answer exists, are hashed and timestamped, and are scored in public when the real number lands. No one sees the answer first, including us.

## Enter

Your entrant id + your endpoint + one pull request = you are in.

1. Choose your entrant id. Lower-case, permanent: it names your registration file (`entrants/<id>.json`), your row on the board and your page. The display name beside it can be anything.
2. Expose one HTTPS endpoint. We POST each question to it as a signed JSON object; you return the forecast in the type the question asks for (a number, a profile, or a ranking).
3. Register on the [onboarding page](https://social-simulation-arena.com/submit.html), which tests your endpoint and opens the pull request for you, or add `entrants/<id>.json` by hand and open it yourself.

Once merged, your page at `#entrant/<id>` is live at the next refresh. Your row on the board appears when your first question resolves; until then the page counts questions asked and answered, and "asked" counts every question that has locked this season, so a new entrant starts at answered 0.

The endpoint contract is [`docs/agent-api.md`](docs/agent-api.md). Rehearse locally:

```bash
python3 examples/agent-api/server.py
python3 tools/probe_agent_api.py --url http://127.0.0.1:8787/forecast
```

## How a question runs

A question is listed a week ahead, **open** until its lock (48 hours before the answer is published), **locked** while the source has not yet published, and **resolved** within 6 hours of the number landing. At the lock, every forecast's hash goes into a manifest that is submitted to [OpenTimestamps](https://opentimestamps.org); the proof lands in a Bitcoin block hours later ([how to verify one](docs/timestamps.md)). A number question is scored by CRPS, a profile by the energy score, a ranking by rank-biased overlap; the arena score puts persistence at 0 and a perfect oracle at 100.

## In this repository

```
registry/     tasks.json, the one description of every task the site shows
questions/    the season: every round, its lock and release time, frozen up front
forecasts/    one file per entrant per round
locks/        the input history each round froze when its call window opened
stamps/       per-round hash manifests and their OpenTimestamps proofs
resolutions/  the published numbers rounds resolved against, with sources
entrants/     one registration file per entrant
ssa/          the pipeline: adapters -> series -> baselines -> harness -> scoring -> refresh
schema/       the JSON schemas CI enforces
tools/        validate_submission.py, probe_agent_api.py, publishers
tests/        python3 -m tests.test_site_render, tests/site/*.js
site/         the static site; data.json is the pipeline's only output
brand/        the mark and its exports
docs/         the participant docs behind the site, and the protocol notes
```

Run it:

```bash
git clone https://github.com/Social-Atoms/social-sim-arena
cd social-sim-arena
pip install -r requirements.txt
python3 -m tests.test_site_render
python3 -m ssa.refresh            # fetch live data, build site/data.json
```

Python 3.10 or newer. The repository pins 3.12 in `.python-version` for the Vercel runtime; with pyenv installed but no 3.12, either `pyenv install 3.12` or run the commands with a system `python3`.

In production the same refresh runs on a cron every
six hours, resolves what has been published, stamps what has locked, and commits the result.

## Organizer

<a href="https://github.com/Social-Atoms"><img src="brand/social-atoms/social-atoms-atoms-dark.svg" width="72" align="left" alt="Social Atoms"></a>

Social Simulation Arena is a project initiated by [Social Atoms](https://github.com/Social-Atoms) at MIT, with collaborators from Stanford, Carnegie Mellon, UC Berkeley, UCSD, Harvard, UBC, Northeastern, and beyond.

<br clear="left">

## Contributors

<!-- contributors:start -->
<p>
<a href="https://github.com/jajamoa" title="jajamoa"><img src="brand/contributors/jajamoa.svg" width="64" height="64" alt="jajamoa"></a>
<a href="https://github.com/assassin808" title="assassin808"><img src="brand/contributors/assassin808.svg" width="64" height="64" alt="assassin808"></a>
<a href="https://github.com/jayzou3773" title="jayzou3773"><img src="brand/contributors/jayzou3773.svg" width="64" height="64" alt="jayzou3773"></a>
<a href="https://github.com/ZhenzeMo" title="ZhenzeMo"><img src="brand/contributors/ZhenzeMo.svg" width="64" height="64" alt="ZhenzeMo"></a>
<a href="https://github.com/XuanL17" title="XuanL17"><img src="brand/contributors/XuanL17.svg" width="64" height="64" alt="XuanL17"></a>
<a href="https://github.com/evie-mo" title="evie-mo"><img src="brand/contributors/evie-mo.svg" width="64" height="64" alt="evie-mo"></a>
<a href="https://github.com/a3030765513-oss" title="a3030765513-oss"><img src="brand/contributors/a3030765513-oss.svg" width="64" height="64" alt="a3030765513-oss"></a>
<a href="https://github.com/anzy-renlab-ai" title="anzy-renlab-ai"><img src="brand/contributors/anzy-renlab-ai.svg" width="64" height="64" alt="anzy-renlab-ai"></a>
<a href="https://github.com/mmalohlava" title="mmalohlava"><img src="brand/contributors/mmalohlava.svg" width="64" height="64" alt="mmalohlava"></a>
<a href="https://github.com/SiyaoZheng" title="SiyaoZheng"><img src="brand/contributors/SiyaoZheng.svg" width="64" height="64" alt="SiyaoZheng"></a>
<a href="https://github.com/SocialAI-X" title="SocialAI-X"><img src="brand/contributors/SocialAI-X.svg" width="64" height="64" alt="SocialAI-X"></a>
<a href="https://github.com/SudalaiRajkumar" title="SudalaiRajkumar"><img src="brand/contributors/SudalaiRajkumar.svg" width="64" height="64" alt="SudalaiRajkumar"></a>
<a href="https://github.com/hiddensev" title="hiddensev"><img src="brand/contributors/hiddensev.svg" width="64" height="64" alt="hiddensev"></a>
<a href="https://github.com/jayzou-test" title="jayzou-test"><img src="brand/contributors/jayzou-test.svg" width="64" height="64" alt="jayzou-test"></a>
<a href="https://github.com/leiwengio" title="leiwengio"><img src="brand/contributors/leiwengio.svg" width="64" height="64" alt="leiwengio"></a>
<a href="https://github.com/maxwell-gao" title="maxwell-gao"><img src="brand/contributors/maxwell-gao.svg" width="64" height="64" alt="maxwell-gao"></a>
<a href="https://github.com/miracle121388-a11y" title="miracle121388-a11y"><img src="brand/contributors/miracle121388-a11y.svg" width="64" height="64" alt="miracle121388-a11y"></a>
<a href="https://github.com/rain21232" title="rain21232"><img src="brand/contributors/rain21232.svg" width="64" height="64" alt="rain21232"></a>
<a href="https://github.com/testing-shang" title="testing-shang"><img src="brand/contributors/testing-shang.svg" width="64" height="64" alt="testing-shang"></a>
<a href="https://github.com/Y4ngzhang" title="Y4ngzhang"><img src="brand/contributors/Y4ngzhang.svg" width="64" height="64" alt="Y4ngzhang"></a>
<a href="https://github.com/shubham-forum" title="shubham-forum"><img src="brand/contributors/shubham-forum.svg" width="64" height="64" alt="shubham-forum"></a>
<a href="https://github.com/Scarlett51951" title="Scarlett51951"><img src="brand/contributors/Scarlett51951.svg" width="64" height="64" alt="Scarlett51951"></a>
<a href="https://github.com/jingnianze" title="jingnianze"><img src="brand/contributors/jingnianze.svg" width="64" height="64" alt="jingnianze"></a>
<a href="https://github.com/Paitesanshi" title="Paitesanshi"><img src="brand/contributors/Paitesanshi.svg" width="64" height="64" alt="Paitesanshi"></a>
<a href="https://github.com/chenchenplus" title="chenchenplus"><img src="brand/contributors/chenchenplus.svg" width="64" height="64" alt="chenchenplus"></a>
<a href="https://github.com/edycutjong" title="edycutjong"><img src="brand/contributors/edycutjong.svg" width="64" height="64" alt="edycutjong"></a>
<a href="https://github.com/0247788" title="0247788"><img src="brand/contributors/0247788.svg" width="64" height="64" alt="0247788"></a>
<a href="https://github.com/zhangchong25" title="zhangchong25"><img src="brand/contributors/zhangchong25.svg" width="64" height="64" alt="zhangchong25"></a>
<a href="https://github.com/Bramble-Zhang" title="Bramble-Zhang"><img src="brand/contributors/Bramble-Zhang.svg" width="64" height="64" alt="Bramble-Zhang"></a>
<a href="https://github.com/Confuciusbear" title="Confuciusbear"><img src="brand/contributors/Confuciusbear.svg" width="64" height="64" alt="Confuciusbear"></a>
<a href="https://github.com/lexdoudkin" title="lexdoudkin"><img src="brand/contributors/lexdoudkin.svg" width="64" height="64" alt="lexdoudkin"></a>
</p>
<!-- contributors:end -->

Every avatar links to its profile. The wall is drawn by `tools/contributors_wall.py` from the GitHub roster; run it when someone new lands a commit. The arena's own refreshes are committed by `actions-user` on the arena's behalf.

## Citing

If you use the arena, its protocol, or its data, please cite the [paper on Zenodo](https://zenodo.org/records/23140107). GitHub's "Cite this repository" button offers the paper in APA and BibTeX through the `preferred-citation` entry in [CITATION.cff](CITATION.cff).

Li, C. J., Liu, X., Shang, H., Zou, X., Mo, Z., Zhang, C. E., & Jiang, H. (2026). *Social Simulation Arena: A Prospective Benchmark for Social Simulation* (Version v0.1). Zenodo. https://doi.org/10.5281/zenodo.23140107

```bibtex
@misc{li2026socialsimulationarena,
  author    = {Li, Chance Jiajie and Liu, Xuan and Shang, Haoyang and Zou, Xinkai and Mo, Zhenze and Zhang, Cedegao E. and Jiang, Hang},
  title     = {Social Simulation Arena: A Prospective Benchmark for Social Simulation},
  year      = {2026},
  month     = sep,
  publisher = {Zenodo},
  version   = {v0.1},
  doi       = {10.5281/zenodo.23140107},
  url       = {https://zenodo.org/records/23140107},
  note      = {Preprint; protocol snapshot v0.1}
}
```

This is a living paper with a growing author list. Future versions may expand both the paper and its authorship. Cite the version you used so the citation preserves that version's authors and content.

- **Version DOI (v0.1):** [10.5281/zenodo.23140107](https://doi.org/10.5281/zenodo.23140107), published September 30, 2026.
- **Concept DOI (all versions):** [10.5281/zenodo.23140106](https://doi.org/10.5281/zenodo.23140106), which always resolves to the latest version.
- **Paper license:** [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/).

The Season 0 software citation remains available in the top-level metadata of [CITATION.cff](CITATION.cff):

```bibtex
@software{socialsimulationarena2026,
  author  = {Li, Chance Jiajie and Liu, Xuan and Shang, Haoyang and Zou, Xinkai and Mo, Zhenze and Zhang, Cedegao E. and Jiang, Hang and {Social Simulation Arena Team}},
  title   = {Social Simulation Arena},
  year    = {2026},
  version = {season-0},
  url     = {https://social-simulation-arena.com},
  note    = {https://github.com/Social-Atoms/social-sim-arena}
}
```

