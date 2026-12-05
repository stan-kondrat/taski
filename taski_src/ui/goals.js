// Goal and motivation views: project health, momentum, "Next up", insights, and milestone quests
// with a burn-up chart. They only draw what `Taski.motivation` computed; no scoring happens here.

(function (Taski) {
'use strict';

const { h } = Taski.dom;
const { escapeHtml } = Taski.markdown;
const { daysBetween, addDays, GAMMA, LEVER_HINTS } = Taski.motivation;

/** Words for each health; `inactive` shows nothing (the project status says it). */
const HEALTH_LABELS = {
  moving: 'Moving',
  steady: 'Steady',
  slowing: 'Slowing',
  stagnating: 'Stagnating',
  'overdue-milestone': 'Overdue milestone',
  abandoned: 'Possibly abandoned',
  finished: 'All done',
};

/** @param {number} n @param {string} word */
function plural(n, word) {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

/** @param {number} n */
function round(n) {
  return Math.round(n * 10) / 10;
}

/** Short date: "Dec 14". @param {string} day */
function shortDate(day) {
  return new Date(`${day}T00:00:00Z`).toLocaleDateString([], { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

/**
 * A coloured word for the project's health, with the reason as its tooltip.
 * @param {import('../motivation.js').Signals} s
 */
function healthBadge(s) {
  const label = HEALTH_LABELS[/** @type {keyof typeof HEALTH_LABELS} */ (s.health)];
  return label ? h(`span.health.health-${s.health}`, { title: s.healthReason }, label) : null;
}

/**
 * A 1 to 5 rating as five dots, or "not set".
 * @param {number} n
 * @param {string} what
 */
function dots(n, what) {
  return n
    ? h('span.dots', { title: `${what}: ${n} of 5`, 'aria-label': `${what} ${n} of 5` }, '●'.repeat(n) + '○'.repeat(5 - n))
    : h('span.muted', null, 'not set');
}

/**
 * Tasks (or points) finished per week, as small bars; empty weeks show as a thin line.
 * @param {{week: string, tasks: number, points: number}[]} weeks
 * @param {{points?: boolean, height?: number, barWidth?: number}} [opts]
 */
function weekBars(weeks, { points = false, height = 28, barWidth = 14 } = {}) {
  const values = weeks.map((w) => (points ? w.points : w.tasks));
  const max = Math.max(1, ...values);
  const gap = 3;
  const width = weeks.length * (barWidth + gap);
  const bars = values.map((v, i) => {
    const bh = v ? Math.max(3, Math.round((v / max) * height)) : 2;
    return `<rect class="${v ? 'bar' : 'bar empty'}" x="${i * (barWidth + gap)}" y="${height - bh}" width="${barWidth}" height="${bh}" rx="2"><title>Week of ${escapeHtml(shortDate(weeks[i].week))}: ${v} ${points ? 'points' : 'finished'}</title></rect>`;
  }).join('');
  const total = values.reduce((a, b) => a + b, 0);
  return h('span.week-bars', {
    role: 'img',
    'aria-label': `${points ? 'Points' : 'Tasks'} finished per week, last ${weeks.length} weeks: ${values.join(', ')} (${total} in all)`,
    html: `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" aria-hidden="true">${bars}</svg>`,
  });
}

/**
 * The project's goal and momentum on one strip: value, confidence, last finished, done lately, reward.
 * @param {import('../motivation.js').Signals} s
 */
function summaryStrip(s) {
  const since = s.daysSinceFinished === null ? 'never' : s.daysSinceFinished === 0 ? 'today' : `${plural(s.daysSinceFinished, 'day')} ago`;
  const stat = (/** @type {string} */ label, /** @type {any} */ value, /** @type {string} */ title = '') =>
    h('div.stat', { title: title || null }, h('span.label', null, label), h('span.value', null, value));
  return h('div.goal-strip', null,
    h('div.stats', null,
      stat('Value', dots(s.value, 'Value'), 'How much the result matters (Settings › Goal)'),
      stat('Confidence', dots(s.confidence, 'Confidence'), 'How sure you are to reach it (Settings › Goal)'),
      stat('Last finished', since, s.lastFinished ? `Last task finished ${s.lastFinished}` : 'No task finished yet'),
      stat('Done · 30 days', [String(s.done30), s.donePrev30 !== s.done30 ? h('span.muted', null, ` (was ${s.donePrev30})`) : null],
        `${s.done30} finished in the last 30 days, ${s.donePrev30} in the 30 before`),
      stat('Points · 30 days', String(s.points30), 'Effort points finished in the last 30 days; unsized tasks count as the middle size')),
    h('div.goal-foot', null,
      s.reward ? h('span.reward', null, h('span.label', null, 'Reward '), s.reward) : h('span.muted', null, 'No reward written yet (Settings › Goal).'),
      h('span.bars-wrap', null, weekBars(s.weeks), h('span.muted.small', null, 'finished per week'))));
}

/** Names of the motivation factors, and the words for a trend. */
const LEVER_LABELS = { expectancy: 'Expectancy', value: 'Value', delay: 'Delay', focus: 'Focus' };
const TREND_LABELS = { up: '↑ up', flat: '→ steady', down: '↓ down', none: 'no work yet' };

/**
 * The goal panel: motivation M = (E × V) / (1 + Γ × D) with each factor as a bar and the weakest one marked as the
 * lever, traction and streak, whether a goal check-in is due (and why), and the latest goal log entries.
 * `checkIn` is the check-in form (views.js draws it, since it writes), or null when the workspace is read-only.
 * @param {import('../motivation.js').Signals} s
 * @param {import('../motivation.js').GoalReview} goal
 * @param {{checkIn: HTMLElement | null, reasonTitles: Map<string, string>}} opts
 */
function goalPanel(s, goal, { checkIn, reasonTitles }) {
  const m = s.motivation;
  const next = s.nextMilestone;
  const bar = (/** @type {keyof typeof LEVER_LABELS} */ key, /** @type {number} */ level, /** @type {string} */ value, /** @type {string} */ note) =>
    h(`div.factor${m && m.lever === key ? '.lever' : ''}`, { title: m && m.lever === key ? 'The weakest factor: the lever to pull' : null },
      h('span.label', null, LEVER_LABELS[key]),
      h('span.meter', null, h('span.fill', { style: `width:${Math.round(Math.max(0, Math.min(1, level)) * 100)}%` })),
      h('span.value', null, value), h('span.muted.small', null, note));
  const factors = m ? h('div.factors', null,
    bar('expectancy', m.expectancy, `E ${m.expectancy}`, `confidence ${s.confidence || '3 (not set)'} of 5${m.evidence < 1 ? `, × ${m.evidence} for the pace` : ''}`),
    bar('value', m.value, `V ${m.value}`, `value ${s.value || '3 (not set)'} of 5${s.reward ? ', reward written' : ''}`),
    bar('delay', 1 / (1 + GAMMA * m.delay), `D ${m.delay}`, next ? `days until ${next.name} lands` : 'days: no milestone ahead'),
    bar('focus', m.focus, `F ${m.focus}`, plural(s.active, 'task') + ' in progress')) : null;
  const t = s.traction;
  return h('section.goal-panel', null,
    h('div.goal-panel-head', null,
      h('h3', null, 'Goal'),
      m ? h('span.motivation', { title: 'M = (E × V) / (1 + Γ × D), Temporal Motivation Theory; 0 to 100' }, h('span.label', null, 'Motivation '), h('strong', null, String(m.score))) : null,
      h('span.muted.small', null, `Traction ${TREND_LABELS[t.trend]}: ${t.recent} points in 14 days, ${t.previous} before`),
      s.streak ? h('span.streak', { title: 'Weeks in a row with a task finished' }, `${plural(s.streak, 'week')} in a row`) : null),
    m ? h('div.goal-panel-body', null, factors,
      h('p.lever-hint', null, h('span.label', null, `Lever: ${LEVER_LABELS[m.lever].toLowerCase()}. `), LEVER_HINTS[m.lever])) : null,
    h('div.check-in', null,
      goal.checkInDue
        ? h('p.small', null, h('strong', null, 'Check in on the goal: '), goal.reasons.map((r) => reasonTitles.get(r) || r).join('; '), '.')
        : h('p.muted.small', null, s.lastCheckIn ? `Last check-in ${shortDate(s.lastCheckIn)}. Nothing asks for one now.` : 'Nothing asks for a check-in now.'),
      checkIn),
    goal.log.length ? h('details.goal-log', null, h('summary.small', null, `Goal log (${goal.log.length < 10 ? goal.log.length : 'latest 10'})`),
      h('ul', null, goal.log.map((e) => h('li.small', null, h('span.muted', null, `${shortDate(e.date)} `),
        e.field === 'check-in' ? 'check-in' : `${e.field}: ${e.from} → ${e.to}`, e.note ? h('span.muted', null, ` — ${e.note}`) : null)))) : null);
}

/**
 * Insights as cards: what the rules found, the facts, and one thing to try.
 * @param {import('../motivation.js').Insight[]} insights
 * @param {(path: string) => string} hrefOf  Link to a task.
 * @param {Map<string, string>} titles  Task path → title.
 */
function insightCards(insights, hrefOf, titles) {
  if (!insights.length) return null;
  return h('div.insights', null, insights.map((i) =>
    h(`div.insight.sev-${i.severity}`, { 'data-rule': i.id },
      h('strong', null, i.title),
      h('p.muted.small', null, i.detail),
      h('p.try', null, h('span.label', null, 'Try: '), i.suggestion),
      i.tasks.length > 1
        ? h('p.small', null, i.tasks.slice(0, 4).map((p, n) => [n ? ', ' : '', h('a', { href: hrefOf(p) }, titles.get(p) || p)]))
        : null)));
}

/**
 * The best next tasks, each with why.
 * @param {import('../motivation.js').Suggestion[]} list
 * @param {{hrefOf: (path: string) => string, projectHrefOf: (path: string) => string, showProject?: boolean}} opts
 */
function nextUpList(list, { hrefOf, projectHrefOf, showProject = false }) {
  if (!list.length) return h('p.muted.small', null, 'Nothing ready to start: every open task is blocked or closed.');
  return h('ol.next-up', null, list.map((x) =>
    h('li', null,
      h('div.line', null,
        h('a.title', { href: hrefOf(x.task.path) }, x.task.title),
        showProject ? h('a.proj', { href: projectHrefOf(x.project.path) }, x.project.title) : null,
        x.task.effort ? h('span.effort', null, x.task.effort) : null),
      x.reasons.length ? h('div.why', null, x.reasons.join(' · ')) : null)));
}

/** Words for each forecast state. */
const STATE_LABELS = {
  'on-track': 'on track',
  late: 'late',
  overdue: 'overdue',
  'no-pace': 'no pace yet',
  'no-date': 'no date',
  done: 'reached',
  empty: 'no tasks',
};

/**
 * One milestone as a quest: how much is left, by when, what it unlocks, and the next tasks for it.
 * @param {import('../motivation.js').Forecast} f
 * @param {string} today
 * @param {{current: boolean, selected: boolean, next: import('../motivation.js').Suggestion[], onSelect: () => void}} opts
 */
function questCard(f, today, { current, selected, next, onSelect }) {
  const pct = f.points ? Math.round((f.pointsDone / f.points) * 100) : 0;
  const daysLeft = f.due ? daysBetween(today, f.due) : null;
  const when = f.state === 'done' ? 'reached'
    : daysLeft === null ? 'no date'
    : daysLeft < 0 ? `${plural(-daysLeft, 'day')} overdue`
    : daysLeft === 0 ? 'due today' : `${plural(daysLeft, 'day')} left`;
  return h(`button.quest${current ? '.current' : ''}${selected ? '.selected' : ''}.state-${f.state}`, {
    type: 'button', onclick: onSelect, 'aria-pressed': selected ? 'true' : 'false', title: 'Show this milestone in the chart',
  },
  h('div.quest-head', null, h('span.milestone', null, f.name),
    h(`span.pill.state-${f.state}`, null, current && f.state !== 'late' && f.state !== 'overdue' ? 'current' : STATE_LABELS[f.state])),
  h('div.quest-left', null, f.state === 'done' ? 'Reached' : f.state === 'empty' ? 'No tasks yet' : `${plural(f.left, 'task')} to go`),
  h('div.quest-bar', { role: 'progressbar', 'aria-valuenow': String(pct), 'aria-valuemin': '0', 'aria-valuemax': '100' }, h('span', { style: `width:${pct}%` })),
  h('div.muted.small', null, `${f.done} of ${f.total} tasks · ${f.pointsDone} of ${f.points} points · ${when}`),
  f.reward ? h('div.unlocks', null, h('span.label', null, 'Unlocks: '), f.reward) : null,
  next.length && f.state !== 'done' ? h('div.muted.small', null, 'Next: ', next.slice(0, 2).map((x) => x.task.title + (x.task.effort ? ` (${x.task.effort})` : '')).join(' · ')) : null);
}

/**
 * Burn-up of one milestone: points done over time against the line needed to make its date, and
 * where the current pace lands. Text labels are escaped; everything else is numbers.
 * @param {import('../motivation.js').Forecast} f
 * @param {string} today
 */
function burnupChart(f, today) {
  const W = 640;
  const H = 200;
  const left = 34;
  const right = 16;
  const top = 14;
  const bottom = 26;
  const start = f.start < today ? f.start : addDays(today, -14);
  const endCandidates = [today, f.due, f.projected].filter(Boolean).sort();
  const end = addDays(endCandidates[endCandidates.length - 1], 3);
  const span = Math.max(1, daysBetween(start, end));
  const maxY = Math.max(1, f.points);
  const x = (/** @type {string} */ day) => left + ((W - left - right) * daysBetween(start, day)) / span;
  const y = (/** @type {number} */ v) => top + (H - top - bottom) * (1 - v / maxY);
  const fx = (/** @type {number} */ n) => n.toFixed(1);
  const parts = [];
  // grid: zero and the total
  parts.push(`<line class="grid" x1="${left}" y1="${fx(y(0))}" x2="${W - right}" y2="${fx(y(0))}"/>`);
  parts.push(`<line class="grid dashed" x1="${left}" y1="${fx(y(maxY))}" x2="${W - right}" y2="${fx(y(maxY))}"/>`);
  parts.push(`<text class="axis" x="${left - 6}" y="${fx(y(0) + 4)}" text-anchor="end">0</text>`);
  parts.push(`<text class="axis" x="${left - 6}" y="${fx(y(maxY) + 4)}" text-anchor="end">${round(maxY)}</text>`);
  parts.push(`<text class="axis" x="${left}" y="${H - 6}">${escapeHtml(shortDate(start))}</text>`);
  // the date to make, and the line that gets there
  if (f.due) {
    parts.push(`<line class="due" x1="${fx(x(f.due))}" y1="${top - 4}" x2="${fx(x(f.due))}" y2="${fx(y(0))}"/>`);
    parts.push(`<text class="axis due-label" x="${fx(x(f.due))}" y="${H - 6}" text-anchor="middle">${escapeHtml(shortDate(f.due))} due</text>`);
    parts.push(`<line class="target" x1="${fx(x(start))}" y1="${fx(y(0))}" x2="${fx(x(f.due))}" y2="${fx(y(maxY))}"/>`);
  }
  // done so far: a step line from the start to today
  let path = `M${fx(x(start))},${fx(y(0))}`;
  let last = 0;
  for (const p of f.burnup) {
    if (p.day < start || p.day > today) continue;
    path += ` H${fx(x(p.day))} V${fx(y(p.points))}`;
    last = p.points;
  }
  path += ` H${fx(x(today))}`;
  parts.push(`<path class="done" d="${path}"/>`);
  parts.push(`<circle class="done-dot" cx="${fx(x(today))}" cy="${fx(y(last))}" r="4"/>`);
  parts.push(`<text class="done-label" x="${fx(x(today) + 8)}" y="${fx(y(last) - 6)}">${round(last)} done</text>`);
  if (today !== start && today !== f.due) parts.push(`<text class="axis" x="${fx(x(today))}" y="${H - 6}" text-anchor="middle">today</text>`);
  // where the current pace lands
  if (f.projected) {
    parts.push(`<line class="pace" x1="${fx(x(today))}" y1="${fx(y(last))}" x2="${fx(x(f.projected))}" y2="${fx(y(maxY))}"/>`);
    parts.push(`<text class="axis pace-label" x="${fx(x(f.projected))}" y="${fx(y(maxY) - 4)}" text-anchor="end">${escapeHtml(shortDate(f.projected))}</text>`);
  }
  const summary = f.state === 'done' ? `${f.name} is reached.`
    : f.state === 'empty' ? `${f.name} has no tasks yet.`
    : !f.projected ? `Nothing finished in the last 4 weeks, so there is no pace to project ${f.name} from yet.`
    : f.state === 'late' ? `At your pace ${f.name} lands around ${shortDate(f.projected)}, ${plural(f.daysLate, 'day')} late. It needs ${round(f.paceNeeded * 7)} points a week; you finish ${round(f.pace * 7)}.`
    : f.state === 'overdue' ? `${f.name} was due ${shortDate(f.due)}. At your pace the rest lands around ${shortDate(f.projected)}.`
    : f.due ? `At your pace ${f.name} lands around ${shortDate(f.projected)}, before its date (${shortDate(f.due)}).`
    : `At your pace ${f.name} lands around ${shortDate(f.projected)}.`;
  return h('figure.burnup', null,
    h('div.chart', {
      role: 'img',
      'aria-label': `${f.name}: ${f.pointsDone} of ${f.points} points done.${f.due ? ` Due ${f.due}.` : ''}${f.projected ? ` At the current pace it lands ${f.projected}.` : ''}`,
      html: `<svg viewBox="0 0 ${W} ${H}" width="100%" preserveAspectRatio="xMidYMid meet" aria-hidden="true">${parts.join('')}</svg>`,
    }),
    h('figcaption', null,
      h('span.legend', null,
        h('span.key.done', null, 'done'),
        f.due ? h('span.key.target', null, 'needed to make the date') : null,
        f.projected ? h('span.key.pace', null, 'at your pace') : null),
      h('p', null, summary)));
}

Taski.goals = { goalPanel, HEALTH_LABELS, healthBadge, dots, weekBars, summaryStrip, insightCards, nextUpList, questCard, burnupChart, plural };
})(window.Taski = window.Taski || {});
