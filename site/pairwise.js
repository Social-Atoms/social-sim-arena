/* Active registered methods. Scores come only from the public round payload. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.SSAPairwise = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  // Explicit method selections for multi-account teams; never choose a team's
  // best answer after resolution. worldVac and Marina are separate methods,
  // discovered from registrations, never fallbacks for Vac or SuperAgent.
  const EXTERNAL = [
    {id: 'apodex-futureflow', name: 'Apodex-FutureFlow'},
    {id: 'h2oai-superagent', name: 'H2O.ai SuperAgent'},
    {id: 'vac-combined', name: 'Vac', members: [
      'vac-public-opinion', 'vac-sentiment-expectations',
      'vac-population-profiles', 'vac-collective-attention'
    ]},
    {id: 'yulan-onesim', name: 'YuLan-OneSim'},
    {id: 'zhengzheng-agent', name: 'ZhengZheng Forecaster'},
    {id: 'anonymous-combined', name: 'Anonymous', scope: 'all', duplicate: 'priority',
      members: ['anon-a1', 'anon-a2', 'anon-a3', 'anon-a4', 'anon-a5', 'anon-a6']}
  ];
  const EXCLUDED = new Set(['test-jay', 'just4test', 'ssa-testing-team']);
  // Frozen Season 0 eligibility, agreed 2026-10-19. Exact method IDs, not
  // prefixes or first-answer dates: later registrations/variants are All-only.
  // Common uses this same cohort across history, not the expanding All field.
  const SEASON0_METHODS = Object.freeze([
    'apodex-futureflow', 'h2oai-superagent', 'h2oai-marina',
    'vac-combined', 'worldvac-base', 'yulan-onesim', 'zhengzheng-agent',
    'claude-sonnet-web', 'claude-sonnet-web-superfc',
    'deepseek-pro-web', 'deepseek-pro-web-superfc',
    'gemini-pro-web', 'gemini-pro-web-superfc',
    'glm-web', 'glm-web-superfc',
    'gpt-5.6-luna-web', 'gpt-5.6-luna-web-superfc',
    'grok-web', 'grok-web-superfc',
    'persistence', 'trend', 'ewma', 'climatology', 'crowd'
  ]);
  const season0Eligible = new Set(SEASON0_METHODS);
  const SEASON0_SINCE = '2026-09-30T00:00:00Z';
  const SEASON0_UNTIL = '2026-11-15T14:00:00Z';
  const FOUNDING_ENTRANTS = Object.freeze([
    'apodex-futureflow','h2oai-superagent','h2oai-marina','worldvac-base',
    'vac-public-opinion','vac-sentiment-expectations','vac-population-profiles',
    'vac-collective-attention','yulan-onesim','zhengzheng-agent'
  ]);
  function inSeason0(r, data = {}) {
    const meta = data.season0_main || {};
    if ((meta.dispositions || []).some(d => d.round_id === r.round_id)) return false;
    return (meta.since || SEASON0_SINCE) <= (r.lock_at || '') &&
      (r.lock_at || '') <= (meta.until || SEASON0_UNTIL);
  }
  // Tracks are the published `domain` of each round (ssa/domains.py). 'all'
  // is today's board. A track board re-runs the same pass over that track's
  // questions only: its own N, its own opponents, missing answers still zero.
  const TRACKS = Object.freeze(['all', 'public-opinion', 'consumer', 'attention', 'elections', 'urban']);
  function inTrack(r, track) {
    return !track || track === 'all' || r.domain === track;
  }
  function isFoundingEntrant(id) {
    return id === 'vac-combined' || FOUNDING_ENTRANTS.includes(id);
  }


  function lossOf(score) {
    if (!score) return null;
    const keys = ['crps', 'energy', 'loss'].filter(k => Object.hasOwn(score, k));
    if (keys.length !== 1) return null;
    const value = score[keys[0]];
    return Number.isFinite(value) && value >= 0 ? value : null;
  }

  function rosterOf(data, field, scope = 'all', track = 'all') {
    const registered = new Map((data.entrants || []).map(e => [e.entrant_id, e]));
    const answered = new Set();
    for (const r of data.rounds || []) {
      if (scope === 's0' && !inSeason0(r, data)) continue;
      if (!inTrack(r, track)) continue;
      if (r.status && r.status !== 'resolved') continue;
      for (const [id, score] of Object.entries(r.scores || {})) {
        if (lossOf(score) !== null) answered.add(id);
      }
    }
    const active = id => !EXCLUDED.has(id) && !(data.retired || {})[id]
      && (!registered.has(id) || !['retired','revoked'].includes(registered.get(id).status));
    const eligible = id => scope === 'all' || season0Eligible.has(id);
    const roster = [], consumed = new Set();
    for (const method of EXTERNAL) {
      const members = method.members || [method.id];
      members.forEach(id => consumed.add(id));
      if (!eligible(method.id)) continue;
      if (method.scope && method.scope !== scope) continue;
      if (members.some(id => registered.has(id) && answered.has(id) && active(id))) {
        roster.push(method.duplicate === 'priority'
          ? {...method, members: members.filter(id => registered.has(id) && active(id))} : method);
      }
    }
    // Generated harness variants may not have their own registration record;
    // resolve their type from the longest registered model-id prefix. A retired
    // base registration does not retire a distinct active web variant.
    const modelBases = [...registered.values()].filter(e => e.type === 'llm')
      .sort((a, b) => b.entrant_id.length - a.entrant_id.length);
    for (const id of [...answered].sort()) {
      if (consumed.has(id) || !active(id) || !eligible(id)) continue;
      const entry = registered.get(id);
      if (entry && entry.type === 'participant') {
        roster.push({id, name: entry.name || id});
      } else if (field === 'mixed' && ((entry && ['llm','baseline'].includes(entry.type)) ||
        (!entry && modelBases.some(e => id.startsWith(e.entrant_id + '-'))))) {
        roster.push({id, ...(entry && entry.type === 'baseline' ? {name: entry.name || id} : {})});
      }
    }
    return roster;
  }

  function build(data, options) {
    options = options || {};
    const field = options.field || 'mixed', scope = options.scope || 'all';
    const track = options.track || 'all';
    if (!['mixed', 'external'].includes(field) || !['all', 's0', 'matched'].includes(scope)) {
      throw new Error('Unknown pairwise field or question window');
    }
    if (!TRACKS.includes(track)) throw new Error('Unknown track: ' + track);
    const closed = data.season0_main || {};
    // The frozen S0 standings are the all-track board; a track view is computed.
    if(scope === 's0' && field === 'mixed' && track === 'all' && closed.phase === 'final' && closed.frozen_standings)
      return JSON.parse(JSON.stringify(closed.frozen_standings));
    const roster = options.roster || rosterOf(data, field, scope, track);
    const ids = roster.map(m => m.id), accounts = roster.flatMap(m => m.members || [m.id]);
    if (new Set(ids).size !== ids.length || new Set(accounts).size !== accounts.length) {
      throw new Error('An account cannot occupy two comparison slots');
    }
    const since = (data.season0_main || {}).since || SEASON0_SINCE;
    const until = (data.season0_main || {}).until || SEASON0_UNTIL;
    const acc = new Map(ids.map(id => [id, {answered: 0, points: 0, top3: 0, skill: 0, skillN: 0, crps: 0, crpsN: 0}]));
    const roundIds = [], candidates = [], seen = new Set(), trajectory = [];
    let excluded = 0;
    // Resolution order gives a running score, with a stable order inside ties.
    const dateOf = r => String((r.resolution || {}).resolved_at || r.release_at || r.lock_at || '');
    const rounds = [...(data.rounds || [])].sort((a, b) =>
      dateOf(a).localeCompare(dateOf(b)) || String(a.round_id).localeCompare(String(b.round_id)));
    for (const r of rounds) {
      if (!r.scores || (r.status && r.status !== 'resolved')) continue;
      if (scope === 's0' && !inSeason0(r, data)) continue;
      if (!inTrack(r, track)) continue;
      if (seen.has(r.round_id)) throw new Error('Duplicate scored question: ' + r.round_id);
      seen.add(r.round_id);
      const scores = new Map();
      for (const method of roster) {
        const available = (method.members || [method.id]).filter(id => lossOf(r.scores[id]) !== null);
        if (available.length > 1 && method.duplicate !== 'priority') {
          throw new Error(method.name + ' has multiple answers for ' + r.round_id +
            '; an official method must be selected before ranking this question.');
        }
        // Priority follows declared member order, independent of loss or skill.
        if (available.length) scores.set(method.id, r.scores[available[0]]);
      }
      if (scores.size < 2) { excluded++; continue; }
      candidates.push(r.round_id);
      if (scope === 'matched' && scores.size !== roster.length) continue;
      roundIds.push(r.round_id);
      // Sort once and count tied groups: O(m log m), rather than enumerating
      // every pair as the field grows.
      const ordered = [...scores].map(([id, score]) => ({id, score, loss: lossOf(score)}))
        .sort((a, b) => a.loss - b.loss);
      for (let start = 0; start < ordered.length;) {
        let end = start + 1;
        while (end < ordered.length && ordered[end].loss === ordered[start].loss) end++;
        const tied = end - start, n = ordered.length;
        const points = 100 * (n - end + .5 * (tied - 1)) / (n - 1);
        const top3 = Math.max(0, Math.min(tied, Math.min(3, n) - start)) / tied;
        for (let i = start; i < end; i++) {
          const {id, score} = ordered[i], a = acc.get(id);
          a.answered++; a.points += points; a.top3 += top3;
          if (Number.isFinite(score.skill)) { a.skill += score.skill; a.skillN++; }
          if (Number.isFinite(score.crps)) { a.crps += score.crps; a.crpsN++; }
        }
        start = end;
      }
      const date = dateOf(r).slice(0, 10), count = roundIds.length;
      const point = {date, n: count, pairwise: {}, skills: {}, crps: {}, live: true};
      for (const [id, a] of acc) {
        point.pairwise[id] = a.points / count;
        if (a.skillN) point.skills[id] = a.skill / a.skillN;
        if (a.crpsN) point.crps[id] = a.crps / a.crpsN;
      }
      // Publish one checkpoint per day after incorporating every resolved question.
      if (trajectory.length && trajectory[trajectory.length - 1].date === date) trajectory.pop();
      trajectory.push(point);
    }
    const n = roundIds.length;
    const entries = n ? roster.map(method => {
      const a = acc.get(method.id);
      return {entrant: method.id, name: method.name || method.id, members: method.members || [method.id],
        rounds: a.answered, total_rounds: n, answered: a.answered + '/' + n,
        pairwise: a.points / n, top3: a.top3,
        mean_skill: a.skillN ? a.skill / a.skillN : null,
        mean_crps: a.crpsN ? a.crps / a.crpsN : null};
    }).sort((a, b) => b.pairwise - a.pairwise || a.entrant.localeCompare(b.entrant)) : [];
    let rank = 1, rankValue = entries.length ? entries[0].pairwise : 0;
    for (let i = 0; i < entries.length; i++) {
      if (rankValue - entries[i].pairwise > 1e-9) { rank = i + 1; rankValue = entries[i].pairwise; }
      entries[i].rank = rank;
    }
    const board = {field, scope, since, until, entries, trajectory, scored_rounds: n, round_ids: roundIds,
      comparable_rounds: candidates.length, excluded_rounds: excluded, methods: roster.length};
    // `track` appears only off the default, so the All board is unchanged.
    if (track !== 'all') board.track = track;
    return board;
  }
  return {build, lossOf, rosterOf, tracks: TRACKS, inTrack, external: EXTERNAL, season0Methods: SEASON0_METHODS, inSeason0, isFoundingEntrant, foundingEntrants: FOUNDING_ENTRANTS};
});
