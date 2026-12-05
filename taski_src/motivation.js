// Motivation engine: what to work on next, why a project stopped moving, how it stands against its
// goal, and what small change could restart it. Pure functions of the loaded workspace and a date:
// the same files and the same day always give the same answer, so a ranking can be explained and
// trusted. No DOM, no storage, no AI. AI agents read the same results through Taski's MCP tools
// (whats_next, review_project, goal_review), computed by the Python twin of this file in server.py:
// change both together.
//
// Goal first: priority, milestones, due dates and blockers decide most of a task's score. Motivation
// only nudges: a small win when a valuable project is stuck, finishing what was started, a pull
// toward a milestone that is nearly done (goal gradient), and the project's value as a multiplier.
// Weights live in WEIGHTS so they can be tuned in one place.
//
// Project motivation follows Temporal Motivation Theory (Steel, 2007):
//   M = (E × V) / (1 + Γ × D)
// E expectancy (stated confidence, corrected by the evidence: pace against the pace needed),
// V value (1 to 5, a written reward adds a little), D days until the next reward (the next
// milestone), Γ sensitivity to delay, higher when work is spread over many tasks at once.
// The weakest factor is the lever a coach should pull.

(function (Taski) {
'use strict';

const { effortPoints, isBlocked, priorityRank, statusKind } = Taski.tasks;

/** Days without a finished task before a project counts as stagnating. */
const STAGNANT_DAYS = 14;
/** Days without any activity (created, started, finished) before a project may be abandoned. */
const ABANDONED_DAYS = 30;
/** Days a task may stay in progress before it counts as stuck. */
const STUCK_DAYS = 14;
/** Days of history the pace (points per day) is measured over. */
const PACE_DAYS = 28;
/** Days in each half of the traction comparison (this period against the one before). */
const TRACTION_DAYS = 14;
/** Tasks in progress at once before "too much at once". */
const MAX_ACTIVE = 3;
/** Weeks in the finished-per-week series. */
const WEEKS = 8;
/** Weeks looked back for the streak of weeks with something finished. */
const STREAK_WEEKS = 52;
/** Days without a goal log entry before a project with a goal is due for a check-in. */
const CHECK_IN_DAYS = 30;
/** Days after a check-in (any goal log entry) during which no new check-in is asked for, whatever the reasons. */
const CHECK_IN_QUIET_DAYS = 7;
/** Times a milestone date may move before it counts as slipping. */
const MAX_SLIPS = 2;
/** Γ: how much each day of delay weakens motivation (at 50 days, M is halved). */
const GAMMA = 0.02;
/** D when there is no next milestone to look forward to. */
const NO_MILESTONE_DAYS = 60;

/** Points a task's score gets for each reason. */
const WEIGHTS = {
  priorityTop: 40,       // the project's highest priority; lower ones get a share by rank
  priorityNone: 5,
  overdue: 25,
  dueIn3: 18,
  dueIn7: 10,
  nextMilestone: 20,     // in the project's next milestone: × (0.5 + share done), so 10 to 30 (goal gradient)
  milestoneSoon: 10,     // that milestone is due within 14 days
  milestoneOverdue: 15,
  unblocksEach: 8,       // per open task waiting on it
  unblocksMax: 24,
  inProgress: 12,        // finish what you started
  valueBase: 0.7,        // the score is multiplied by valueBase + valueStep × value (value 3: × 1)
  valueStep: 0.1,
  smallWin: 12,          // a small task in a stuck project: a visible result soon
  largeNoSteps: -8,      // the largest size and no checklist: hard to start
};

/** What pulling each lever means, for a coach or the Goal panel (server.py LEVER_HINTS says the same). */
const LEVER_HINTS = {
  expectancy: 'Show the progress made and offer one small, sure win.',
  value: 'Reconnect the work with its reward, or ask what would make it worth it.',
  delay: 'Bring a reward closer: a nearer, smaller milestone.',
  focus: 'One thing at a time: finish or park a task before starting another.',
};

/** Open statuses that mean the task waits on something (blocked, waiting, on hold): not ready to start. */
const WAITING_RE = /block|wait|hold/i;
/** Closed statuses that mean the work was dropped, not delivered: they never count as progress. */
const DROPPED_RE = /cancel|drop|won'?t|wont|reject|abandon|duplicate|obsolete/i;

// ---------- numbers and dates ----------

/** @param {string} day `YYYY-MM-DD` */
function dayNumber(day) {
  return Math.floor(Date.parse(`${day}T00:00:00Z`) / 864e5);
}

/** @param {number} n Days since the epoch. */
function dayString(n) {
  return new Date(n * 864e5).toISOString().slice(0, 10);
}

/** Whole days from `from` to `to` (negative when `to` is earlier). @param {string} from @param {string} to */
function daysBetween(from, to) {
  return dayNumber(to) - dayNumber(from);
}

/** @param {string} day @param {number} n */
function addDays(day, n) {
  return dayString(dayNumber(day) + n);
}

/** One decimal. @param {number} n */
function round1(n) {
  return Math.round(n * 10) / 10;
}

/** Two decimals. @param {number} n */
function round2(n) {
  return Math.round(n * 100) / 100;
}

/** @param {number} n @param {string} word */
function plural(n, word) {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

// ---------- tasks ----------

/**
 * @typedef {import('./tasks.js').Task} Task
 * @typedef {import('./projects.js').Project} Project
 */

/** Delivered: in a closed status that is not a "dropped" one (cancelled, won't do...). @param {Project} p @param {Task} t */
function isDelivered(p, t) {
  return statusKind(p.workflow, t.status) === 'closed' && !DROPPED_RE.test(t.status);
}

/** @param {Project} p @param {Task} t */
function isOpenTask(p, t) {
  return statusKind(p.workflow, t.status) !== 'closed';
}

/**
 * Ready to work on now: open, no unfinished blocker, and not in a waiting status (`blocked`, `on hold`...).
 * @param {Project} p
 * @param {Task} t
 */
function isReady(p, t) {
  const kind = statusKind(p.workflow, t.status);
  return kind !== 'closed' && !isBlocked(t) && !(kind === 'open' && WAITING_RE.test(t.status));
}

/**
 * Points a task counts for: its effort's points, or the middle size of the project's list when it has
 * none, so unsized tasks still count (about average) in points-based progress.
 * @param {Project} p
 * @param {Task} t
 */
function pointsOf(p, t) {
  const own = effortPoints(p.workflow, t.effort);
  if (own) return own;
  const sizes = p.workflow.efforts;
  return sizes.length ? sizes[Math.floor((sizes.length - 1) / 2)].points : 1;
}

/** Whether the task has the project's smallest effort size. @param {Project} p @param {Task} t */
function isSmall(p, t) {
  const sizes = p.workflow.efforts;
  return !!t.effort && sizes.length > 1 && t.effort === sizes[0].name;
}

/** Whether the task has the project's largest effort size and no checklist to start from. @param {Project} p @param {Task} t */
function isLargeWithoutSteps(p, t) {
  const sizes = p.workflow.efforts;
  return !!t.effort && sizes.length > 1 && t.effort === sizes[sizes.length - 1].name && t.progress.total === 0;
}

/** The last date anything happened to a task: finished, started or created. @param {Task} t */
function lastTouched(t) {
  return [t.finished, t.started, t.created].filter(Boolean).sort().pop() || '';
}

/** @param {Project} p @param {Task} t */
function priorityRankOrNone(p, t) {
  return priorityRank(p.workflow, t.priority) || 999;
}

// ---------- milestones ----------

/**
 * @typedef {Object} Fix
 * @property {string} moveTo      A date the current pace makes, or empty without a pace.
 * @property {number} cutPoints   Points to move out to make the date at the current pace (0 when that cannot work).
 * @property {string[]} cutTasks  Open, not started tasks that add up to cutPoints: lowest priority first, then largest.
 */

/**
 * @typedef {Object} Forecast
 * @property {string} name
 * @property {string} due           `YYYY-MM-DD`, or empty.
 * @property {string} reward        What reaching it gives, or empty.
 * @property {number} total         Tasks in it, dropped ones left out.
 * @property {number} done
 * @property {number} left
 * @property {number} points        Points of those tasks (unsized ones count as the middle size).
 * @property {number} pointsDone
 * @property {number} pointsLeft
 * @property {number} pace          Points the project finished per day lately (all its tasks), 0 when none.
 * @property {number} paceNeeded    Points per day still needed to make the date; 0 without one.
 * @property {number | null} fit    pace ÷ paceNeeded (1 or more: on pace); null without a date or when done.
 * @property {string} projected     When it lands at the current pace, `YYYY-MM-DD`; empty without a pace.
 * @property {'empty' | 'done' | 'on-track' | 'late' | 'overdue' | 'no-pace' | 'no-date'} state  `empty`: no tasks yet; `no-pace`: dated, but nothing finished lately to project from
 * @property {number} daysLate      Days the projection is after the date (0 when on track).
 * @property {number} added         Points of its tasks created in the last TRACTION_DAYS days (scope added).
 * @property {number} doneRecently  Points of its tasks finished in the last TRACTION_DAYS days.
 * @property {number} slips         Times its date moved later (from the goal log).
 * @property {string} reached       Day the last task was finished when it is done, else empty.
 * @property {Fix | null} fix       Ways to make the date, when late or overdue.
 * @property {{day: string, points: number, tasks: number}[]} burnup  Done so far, one point per finishing day.
 * @property {string} start         First day of the burn-up: the earliest created or finished date of its tasks.
 */

/**
 * How a milestone is going, and when it lands at the current pace.
 * @param {Project} p
 * @param {import('./tasks.js').Milestone} m
 * @param {string} today
 * @param {number} pace  Project points per day.
 * @returns {Forecast}
 */
function milestoneForecast(p, m, today, pace) {
  const tasks = p.tasks.filter((t) => t.milestone === m.name && !(statusKind(p.workflow, t.status) === 'closed' && !isDelivered(p, t)));
  const done = tasks.filter((t) => isDelivered(p, t));
  const points = tasks.reduce((n, t) => n + pointsOf(p, t), 0);
  const pointsDone = done.reduce((n, t) => n + pointsOf(p, t), 0);
  const pointsLeft = points - pointsDone;
  const daysLeft = m.due ? daysBetween(today, m.due) : 0;
  const projected = pointsLeft > 0 && pace > 0 ? addDays(today, Math.ceil(pointsLeft / pace)) : '';
  /** @type {Forecast['state']} */
  let state;
  if (!tasks.length) state = 'empty';
  else if (pointsLeft === 0) state = 'done';
  else if (m.due && daysLeft < 0) state = 'overdue';
  else if (!pace) state = m.due ? 'no-pace' : 'no-date';
  else if (!m.due) state = 'no-date';
  else state = projected <= m.due ? 'on-track' : 'late';
  const paceNeeded = m.due && pointsLeft > 0 ? pointsLeft / Math.max(daysLeft, 1) : 0;
  // Burn-up: cumulative points and tasks on each day a task finished.
  /** @type {Map<string, {points: number, tasks: number}>} */
  const byDay = new Map();
  for (const t of done) {
    const day = t.finished || '';
    if (!day) continue;
    const e = byDay.get(day) || { points: 0, tasks: 0 };
    e.points += pointsOf(p, t);
    e.tasks += 1;
    byDay.set(day, e);
  }
  let sumP = 0;
  let sumT = 0;
  const burnup = [...byDay.keys()].sort().map((day) => {
    const e = /** @type {{points: number, tasks: number}} */ (byDay.get(day));
    sumP += e.points;
    sumT += e.tasks;
    return { day, points: sumP, tasks: sumT };
  });
  const recent = (/** @type {string} */ day) => !!day && day <= today && daysBetween(day, today) < TRACTION_DAYS;
  /** @type {Fix | null} */
  let fix = null;
  if (state === 'late' || state === 'overdue') {
    // Cut: what the pace cannot reach by the date; only possible while the date is ahead.
    const cutPoints = state === 'late' ? Math.ceil(pointsLeft - pace * Math.max(daysLeft, 0)) : 0;
    const candidates = tasks
      .filter((t) => isOpenTask(p, t) && statusKind(p.workflow, t.status) !== 'active')
      .sort((a, b) => priorityRankOrNone(p, b) - priorityRankOrNone(p, a) || pointsOf(p, b) - pointsOf(p, a) || a.title.localeCompare(b.title));
    /** @type {string[]} */
    const cutTasks = [];
    let cut = 0;
    for (const t of candidates) {
      if (cut >= cutPoints) break;
      cutTasks.push(t.path);
      cut += pointsOf(p, t);
    }
    fix = { moveTo: projected, cutPoints: cut >= cutPoints ? cutPoints : 0, cutTasks: cut >= cutPoints ? cutTasks : [] };
  }
  const slips = (p.goalLog || []).filter((e) => e.field === `${m.name} due` && e.from && e.to && e.to > e.from).length;
  return {
    name: m.name,
    due: m.due,
    reward: m.reward || '',
    total: tasks.length,
    done: done.length,
    left: tasks.length - done.length,
    points,
    pointsDone,
    pointsLeft,
    pace,
    paceNeeded,
    fit: paceNeeded ? round2(pace / paceNeeded) : null,
    projected,
    state,
    daysLate: projected && m.due && projected > m.due ? daysBetween(m.due, projected) : 0,
    added: tasks.filter((t) => recent(t.created)).reduce((n, t) => n + pointsOf(p, t), 0),
    doneRecently: done.filter((t) => recent(t.finished)).reduce((n, t) => n + pointsOf(p, t), 0),
    slips,
    reached: state === 'done' && burnup.length ? burnup[burnup.length - 1].day : '',
    fix,
    burnup,
    start: tasks.flatMap((t) => [t.created, t.finished]).filter(Boolean).sort()[0] || today,
  };
}

// ---------- projects ----------

/**
 * @typedef {'inactive' | 'finished' | 'abandoned' | 'overdue-milestone' | 'stagnating' | 'slowing' | 'moving' | 'steady'} Health
 */

/**
 * @typedef {Object} Traction
 * @property {number} recent     Points finished in the last TRACTION_DAYS days.
 * @property {number} previous   In the TRACTION_DAYS days before those.
 * @property {'up' | 'flat' | 'down' | 'none'} trend
 */

/**
 * Project motivation after Temporal Motivation Theory: M = (E × V) / (1 + Γ × D), and the weakest factor.
 * @typedef {Object} Motivation
 * @property {number} score       M × 100, 0 to 100.
 * @property {number} expectancy  E, 0 to 1: confidence ÷ 5 (3 when not set) × evidence.
 * @property {number} evidence    How the pace backs the confidence, 0.5 to 1.
 * @property {number} value       V, 0 to 1: value ÷ 5 (3 when not set), + 0.1 with a written reward.
 * @property {number} delay       D, days until the next milestone lands (projected, else due).
 * @property {number} gamma       Γ, GAMMA × (1 + scatter).
 * @property {number} focus       1 ÷ (1 + scatter); scatter grows with tasks in progress beyond one.
 * @property {'expectancy' | 'value' | 'delay' | 'focus'} lever  The weakest factor.
 */

/**
 * @typedef {Object} Signals
 * @property {string} project        Project folder.
 * @property {Health} health
 * @property {string} healthReason   Why, in a few words.
 * @property {number} open
 * @property {number} ready          Open, not blocked, not in a waiting status.
 * @property {number} active         In an active status.
 * @property {number} blocked        Open tasks that cannot start: an unfinished blocker or a waiting status.
 * @property {number} overdue        Open tasks past their due date.
 * @property {string} lastFinished   `YYYY-MM-DD` of the last delivered task, or empty.
 * @property {number | null} daysSinceFinished
 * @property {number | null} daysSinceActivity
 * @property {number} done7          Tasks delivered in the last 7 days.
 * @property {number} done30
 * @property {number} donePrev30     In the 30 days before those.
 * @property {number} points30
 * @property {number} pointsPrev30
 * @property {number} pace           Points delivered per day over the last PACE_DAYS days.
 * @property {Traction} traction
 * @property {number} streak         Weeks in a row, up to today, with at least one task delivered.
 * @property {Task[]} wins           Tasks delivered in the last 7 days, newest first.
 * @property {{week: string, tasks: number, points: number}[]} weeks  Delivered per week, oldest first; `week` is its first day.
 * @property {Task[]} largeWithoutSteps  Open tasks of the largest size with no checklist.
 * @property {Task[]} stuck          Active tasks started more than STUCK_DAYS days ago.
 * @property {Forecast[]} milestones Listed milestones, in order.
 * @property {Forecast | null} nextMilestone  The first listed milestone that is not done.
 * @property {number} value          0 when not set.
 * @property {number} confidence     0 when not set.
 * @property {string} reward
 * @property {string} lastCheckIn    Date of the latest goal log entry, or empty.
 * @property {number | null} daysSinceCheckIn
 * @property {Motivation | null} motivation  null for inactive and finished projects.
 */

/**
 * Everything the engine knows about one project on a given day.
 * @param {Project} p
 * @param {string} today  `YYYY-MM-DD`
 * @returns {Signals}
 */
function projectSignals(p, today) {
  const open = p.tasks.filter((t) => isOpenTask(p, t));
  const delivered = p.tasks.filter((t) => isDelivered(p, t) && t.finished && t.finished <= today);
  const ago = (/** @type {string} */ day) => daysBetween(day, today);
  const inLast = (/** @type {number} */ from, /** @type {number} */ to) => delivered.filter((t) => ago(t.finished) >= from && ago(t.finished) < to);
  const pointsIn = (/** @type {Task[]} */ list) => list.reduce((n, t) => n + pointsOf(p, t), 0);
  const lastFinished = delivered.map((t) => t.finished).sort().pop() || '';
  const lastActivity = p.tasks.map(lastTouched).filter((d) => d && d <= today).sort().pop() || '';
  const pace = pointsIn(inLast(0, PACE_DAYS)) / PACE_DAYS;

  // Weeks end today: the last bucket is the 7 days up to and including today.
  const weeks = [];
  for (let w = WEEKS - 1; w >= 0; w--) {
    const tasks = inLast(w * 7, w * 7 + 7);
    weeks.push({ week: addDays(today, -(w * 7 + 6)), tasks: tasks.length, points: pointsIn(tasks) });
  }
  let streak = 0;
  while (streak < STREAK_WEEKS && inLast(streak * 7, streak * 7 + 7).length) streak++;

  const recent = pointsIn(inLast(0, TRACTION_DAYS));
  const previous = pointsIn(inLast(TRACTION_DAYS, TRACTION_DAYS * 2));
  /** @type {Traction['trend']} */
  const trend = !recent && !previous ? 'none' : !previous || recent >= previous * 1.25 ? 'up' : recent <= previous * 0.75 ? 'down' : 'flat';

  const milestones = p.milestones.filter((m) => m.listed).map((m) => milestoneForecast(p, m, today, pace));
  const nextMilestone = milestones.find((f) => f.state !== 'done' && f.state !== 'empty') || null;
  const lastCheckIn = (p.goalLog || []).map((e) => e.date).filter((d) => d <= today).sort().pop() || '';

  /** @type {Signals} */
  const s = {
    project: p.path,
    health: 'steady',
    healthReason: '',
    open: open.length,
    ready: open.filter((t) => isReady(p, t)).length,
    active: open.filter((t) => statusKind(p.workflow, t.status) === 'active').length,
    blocked: open.filter((t) => !isReady(p, t) && statusKind(p.workflow, t.status) !== 'active').length,
    overdue: open.filter((t) => t.due && t.due < today).length,
    lastFinished,
    daysSinceFinished: lastFinished ? ago(lastFinished) : null,
    daysSinceActivity: lastActivity ? ago(lastActivity) : null,
    done7: inLast(0, 7).length,
    done30: inLast(0, 30).length,
    donePrev30: inLast(30, 60).length,
    points30: pointsIn(inLast(0, 30)),
    pointsPrev30: pointsIn(inLast(30, 60)),
    pace,
    traction: { recent, previous, trend },
    streak,
    wins: inLast(0, 7).sort((a, b) => b.finished.localeCompare(a.finished) || a.title.localeCompare(b.title)),
    weeks,
    largeWithoutSteps: open.filter((t) => isLargeWithoutSteps(p, t)),
    stuck: open.filter((t) => statusKind(p.workflow, t.status) === 'active' && t.started && ago(t.started) > STUCK_DAYS),
    milestones,
    nextMilestone,
    value: p.value || 0,
    confidence: p.confidence || 0,
    reward: p.reward || '',
    lastCheckIn,
    daysSinceCheckIn: lastCheckIn ? ago(lastCheckIn) : null,
    motivation: null,
  };
  Object.assign(s, health(p, s));
  s.motivation = motivation(s, today);
  return s;
}

/**
 * One word for how a project is doing, checked in this order (the first match wins).
 * @param {Project} p
 * @param {Signals} s
 * @returns {{health: Health, healthReason: string}}
 */
function health(p, s) {
  if (p.status === 'paused' || p.status === 'archived') return { health: 'inactive', healthReason: `project ${p.status}` };
  if (!s.open) return { health: 'finished', healthReason: 'no open tasks' };
  if (s.daysSinceActivity !== null && s.daysSinceActivity >= ABANDONED_DAYS) {
    return { health: 'abandoned', healthReason: `nothing created, started or finished for ${plural(s.daysSinceActivity, 'day')}` };
  }
  const late = s.milestones.find((f) => f.state === 'overdue');
  if (late) return { health: 'overdue-milestone', healthReason: `${late.name} was due ${late.due}, ${plural(late.left, 'task')} left` };
  const quiet = s.daysSinceFinished === null ? s.daysSinceActivity : s.daysSinceFinished;
  if (quiet !== null && quiet >= STAGNANT_DAYS) {
    return { health: 'stagnating', healthReason: s.lastFinished ? `no task finished for ${plural(quiet, 'day')}` : `no task finished yet, ${plural(quiet, 'day')} since the last change` };
  }
  if (s.donePrev30 >= 2 && s.points30 * 2 < s.pointsPrev30) return { health: 'slowing', healthReason: `${s.points30} points in 30 days, ${s.pointsPrev30} the 30 before` };
  if (s.done7) return { health: 'moving', healthReason: `${s.done7} finished this week` };
  return { health: 'steady', healthReason: s.lastFinished ? `last finished ${plural(/** @type {number} */ (s.daysSinceFinished), 'day')} ago` : 'nothing finished yet' };
}

/**
 * M = (E × V) / (1 + Γ × D) for a live project, with its weakest factor.
 * @param {Signals} s
 * @param {string} today
 * @returns {Motivation | null}
 */
function motivation(s, today) {
  if (s.health === 'inactive' || s.health === 'finished') return null;
  const next = s.nextMilestone;
  const fit = next ? next.fit : null;
  const evidence = fit !== null ? Math.min(1, Math.max(0.5, fit)) : s.health === 'stagnating' || s.health === 'abandoned' ? 0.6 : 1;
  const expectancy = round2(((s.confidence || 3) / 5) * evidence);
  const value = round2(Math.min(1, (s.value || 3) / 5 + (s.reward ? 0.1 : 0)));
  const landing = next ? next.projected || next.due : '';
  const delay = landing ? Math.max(0, daysBetween(today, landing)) : NO_MILESTONE_DAYS;
  const scatter = Math.max(0, s.active - 1) / MAX_ACTIVE;
  const gamma = round2(GAMMA * (1 + scatter));
  const focus = round2(1 / (1 + scatter));
  const factors = { expectancy, value, delay: 1 / (1 + GAMMA * delay), focus };
  /** @type {Motivation['lever']} */
  let lever = 'expectancy';
  for (const k of /** @type {const} */ (['value', 'delay', 'focus'])) if (factors[k] < factors[lever]) lever = k;
  return { score: Math.round((100 * expectancy * value) / (1 + gamma * delay)), expectancy, evidence: round2(evidence), value, delay, gamma, focus, lever };
}

// ---------- insights ----------

/**
 * A problem the rules found, with one concrete thing to try.
 * @typedef {Object} Insight
 * @property {string} id         Stable rule id, e.g. `progress-starvation`.
 * @property {number} severity   3 high, 2 medium, 1 low.
 * @property {boolean} goal      Whether it questions the goal or the plan (a reason to check in), not only the work.
 * @property {string} title
 * @property {string} detail     The facts behind it.
 * @property {string} suggestion
 * @property {string[]} tasks    Paths of the tasks it names.
 */

/**
 * The rules, applied to one project's signals. At most `limit`, most severe first.
 * @param {Project} p
 * @param {Signals} s
 * @param {string} today
 * @param {number} [limit]
 * @returns {Insight[]}
 */
function projectInsights(p, s, today, limit = 3) {
  if (s.health === 'inactive' || s.health === 'finished') return [];
  /** @type {Insight[]} */
  const out = [];
  const add = (/** @type {string} */ id, /** @type {number} */ severity, /** @type {boolean} */ goal, /** @type {string} */ title,
    /** @type {string} */ detail, /** @type {string} */ suggestion, /** @type {Task[]} */ tasks = []) =>
    out.push({ id, severity, goal, title, detail, suggestion, tasks: tasks.map((t) => t.path) });
  const names = (/** @type {Task[]} */ list) => list.slice(0, 2).map((t) => `"${t.title}"`).join(' and ') + (list.length > 2 ? ` and ${list.length - 2} more` : '');
  const ready = p.tasks.filter((t) => isReady(p, t));
  const valued = !s.value || s.value >= 3;

  if (s.health === 'abandoned') {
    add('possibly-abandoned', 2, true, `Nothing happened for ${s.daysSinceActivity} days`,
      s.value ? `Value is ${s.value} of 5, and ${s.open} tasks are still open.` : `No value is set, and ${s.open} tasks are still open.`,
      s.value ? 'Decide: pause the project, or pick one task for this week.' : 'Decide: pause the project, or set its value and pick one task for this week.');
  }

  const overdue = s.milestones.find((f) => f.state === 'overdue');
  if (overdue) {
    add('milestone-overdue', 3, true, `${overdue.name} is overdue`,
      `It was due ${overdue.due}; ${overdue.left} of ${overdue.total} tasks are left.`,
      overdue.fix && overdue.fix.moveTo ? `Move the date to ${overdue.fix.moveTo} (where the current pace lands), or cut tasks from it to the next milestone.`
        : 'Move the date to one you can keep, or cut tasks from it to the next milestone.');
  }

  const late = s.milestones.find((f) => f.state === 'late');
  if (late) {
    const fix = /** @type {Fix} */ (late.fix);
    add('milestone-late', 2, true, `${late.name} lands ${late.daysLate} days late at this pace`,
      `Projected ${late.projected}, due ${late.due}: ${round1(late.pointsLeft)} points left, ${round1(late.pace * 7)} done a week, ${round1(late.paceNeeded * 7)} needed.`,
      fix.cutTasks.length ? `Move ${plural(fix.cutPoints, 'point')} out (${plural(fix.cutTasks.length, 'task')}), or move the date to ${fix.moveTo}.`
        : `Finish its smallest tasks first, or move the date to ${fix.moveTo}.`,
      p.tasks.filter((t) => fix.cutTasks.includes(t.path)));
  }

  const slipping = s.milestones.find((f) => f.state !== 'done' && f.slips >= MAX_SLIPS);
  if (slipping) {
    add('date-slipping', 2, true, `${slipping.name}'s date moved ${slipping.slips} times`,
      `It is due ${slipping.due || 'with no date'} now; each move pushed it later.`,
      'Cut scope to fit the date instead of moving it again.');
  }

  const next = s.nextMilestone;
  // Only when some of it is older than the window: a brand-new milestone is all "added".
  if (next && next.added >= 3 && next.added > next.doneRecently && next.added < next.points) {
    add('scope-growing', 2, true, `${next.name} grows faster than it gets done`,
      `${next.added} points were added to it in ${TRACTION_DAYS} days, ${next.doneRecently} finished.`,
      'Put new tasks in a later milestone, or accept a later date.');
  }

  if (s.health === 'stagnating' && valued) {
    const win = smallestWin(p, ready, s);
    add('progress-starvation', s.value >= 4 ? 3 : 2, false, `No progress for ${s.daysSinceFinished ?? s.daysSinceActivity} days`,
      `${s.value ? `Value is ${s.value} of 5, but` : 'Still'} no task was finished${s.lastFinished ? ` since ${s.lastFinished}` : ' yet'}.`,
      win ? `Finish one small task with a visible result: "${win.title}".` : 'Pick or write one task you can finish today.', win ? [win] : []);
  }

  if (s.traction.trend === 'down' && s.traction.previous >= 3 && s.health !== 'stagnating' && s.health !== 'abandoned') {
    add('losing-traction', 2, false, 'Losing traction',
      `${s.traction.recent} points finished in ${TRACTION_DAYS} days, ${s.traction.previous} the ${TRACTION_DAYS} before.`,
      'Look at what got in the way, and finish one small task to get going again.');
  }

  if (s.largeWithoutSteps.length) {
    add('large-without-steps', 2, false, `${plural(s.largeWithoutSteps.length, 'large task')} with no next step`,
      `${names(s.largeWithoutSteps)} ${s.largeWithoutSteps.length === 1 ? 'is' : 'are'} the largest size, with no checklist.`,
      'Split each into steps you can finish in a day, as a checklist or as smaller tasks.', s.largeWithoutSteps);
  }

  if (s.stuck.length) {
    add('stuck-in-progress', 2, false, `${plural(s.stuck.length, 'task')} in progress for over ${STUCK_DAYS} days`,
      `${names(s.stuck)} started long ago and ${s.stuck.length === 1 ? 'is' : 'are'} still open.`,
      'Name what blocks it, split off the part that is done, or move it back to the backlog.', s.stuck);
  }

  if (s.open && !s.ready) {
    add('all-blocked', 3, false, 'Every open task is blocked', `${s.open} open tasks, none can start.`,
      'Work on a blocker, even in another project, or remove a blocker that no longer holds.');
  }

  if (s.active > MAX_ACTIVE) {
    add('too-much-at-once', 1, false, `${s.active} tasks in progress at once`,
      `More than ${MAX_ACTIVE} open fronts spread the effort thin.`, 'Finish or park one before starting another.');
  }

  if (s.value >= 4 && !s.reward) {
    add('reward-unclear', 1, true, 'The reward is not written down', `Value is ${s.value} of 5, but what finishing gives you is not said.`,
      'Write one line in Settings › Goal › Reward: what you get when this is done.');
  }

  if (s.confidence && s.confidence <= 2) {
    add('low-confidence', 1, true, 'Low confidence you can reach the goal', `Confidence is ${s.confidence} of 5.`,
      'Next, pick the task that would most reduce the doubt: a test, a question, a prototype.');
  }

  if ((s.value || s.confidence) && (s.daysSinceCheckIn === null || s.daysSinceCheckIn >= CHECK_IN_DAYS)) {
    add('goal-check-in', 1, true, s.lastCheckIn ? `Goal not checked for ${s.daysSinceCheckIn} days` : 'Goal never checked',
      s.lastCheckIn ? `The last goal log entry is from ${s.lastCheckIn}.` : 'The goal log is empty.',
      `Check in: is the confidence still ${s.confidence || 'unset'} of 5, and is the reward still worth it?`);
  }

  return out.sort((a, b) => b.severity - a.severity).slice(0, limit);
}

/**
 * The best "small win": a ready task of the smallest size, in the next milestone if possible.
 * @param {Project} p
 * @param {Task[]} ready
 * @param {Signals} s
 */
function smallestWin(p, ready, s) {
  const byPoints = [...ready].sort((a, b) =>
    pointsOf(p, a) - pointsOf(p, b) ||
    Number(b.milestone === s.nextMilestone?.name) - Number(a.milestone === s.nextMilestone?.name) ||
    priorityRankOrNone(p, a) - priorityRankOrNone(p, b));
  return byPoints[0] || null;
}

// ---------- goal review ----------

/**
 * The goal side of a project, for a check-in: whether one is due and why (the goal rules that fire).
 * A check-in (any goal log entry) answers the reasons for CHECK_IN_QUIET_DAYS days: none is due meanwhile.
 * @typedef {Object} GoalReview
 * @property {boolean} checkInDue
 * @property {string[]} reasons   Ids of the goal insights that fire, most severe first.
 * @property {import('./tasks.js').GoalLogEntry[]} log  The goal log, newest first (at most 10).
 */

/** @param {Project} p @param {Signals} s @param {string} today @returns {GoalReview} */
function goalReview(p, s, today) {
  const reasons = projectInsights(p, s, today, 100).filter((i) => i.goal).map((i) => i.id);
  const quiet = s.daysSinceCheckIn !== null && s.daysSinceCheckIn < CHECK_IN_QUIET_DAYS;
  return { checkInDue: reasons.length > 0 && !quiet, reasons, log: [...(p.goalLog || [])].reverse().slice(0, 10) };
}

// ---------- ranking ----------

/**
 * @typedef {Object} Suggestion
 * @property {Task} task
 * @property {Project} project
 * @property {number} score
 * @property {string[]} reasons  Why, most important first (at most 3).
 */

/**
 * Tasks a project can work on now (see `isReady`), best first, each with its score and reasons.
 * @param {Project} p
 * @param {Signals} s
 * @param {string} today
 * @returns {Suggestion[]}
 */
function rankTasks(p, s, today) {
  if (s.health === 'inactive') return [];
  const n = p.workflow.priorities.length;
  const next = s.nextMilestone;
  const share = next && next.points ? next.pointsDone / next.points : 0;
  const stuckProject = s.health === 'stagnating' || s.health === 'abandoned';
  const multiplier = s.value ? WEIGHTS.valueBase + WEIGHTS.valueStep * s.value : 1;
  return p.tasks.filter((t) => isReady(p, t)).map((t) => {
    /** @type {[number, string][]} */
    const parts = [];
    const add = (/** @type {number} */ w, /** @type {string} */ why) => { if (w) parts.push([w, why]); };
    const rank = priorityRank(p.workflow, t.priority);
    if (rank === 0) add(WEIGHTS.priorityNone, '');
    else add(Math.round(WEIGHTS.priorityTop * (n - Math.min(rank, n + 1) + 1) / n), rank === 1 ? `${t.priority} priority` : '');
    if (t.due) {
      const d = daysBetween(today, t.due);
      if (d < 0) add(WEIGHTS.overdue, `overdue ${plural(-d, 'day')}`);
      else if (d <= 3) add(WEIGHTS.dueIn3, d === 0 ? 'due today' : `due in ${plural(d, 'day')}`);
      else if (d <= 7) add(WEIGHTS.dueIn7, `due in ${d} days`);
    }
    if (next && t.milestone === next.name) {
      add(Math.round(WEIGHTS.nextMilestone * (0.5 + share)), `moves ${next.name} (${next.done} of ${next.total})`);
      if (next.state === 'overdue') add(WEIGHTS.milestoneOverdue, `${next.name} is overdue`);
      else if (next.due && daysBetween(today, next.due) <= 14) add(WEIGHTS.milestoneSoon, `${next.name} due in ${daysBetween(today, next.due)} days`);
    }
    const waiting = t.relations.blocks.filter((r) => !r.closed).length;
    if (waiting) add(Math.min(WEIGHTS.unblocksEach * waiting, WEIGHTS.unblocksMax), `unblocks ${plural(waiting, 'task')}`);
    if (statusKind(p.workflow, t.status) === 'active') add(WEIGHTS.inProgress, t.started ? `in progress since ${t.started}` : 'in progress');
    if (stuckProject && isSmall(p, t)) add(WEIGHTS.smallWin, 'small, visible result');
    if (isLargeWithoutSteps(p, t)) add(WEIGHTS.largeNoSteps, 'large, no steps yet');
    // Value multiplies what the task is worth; shown as its own part so the reasons can name it.
    const raw = parts.reduce((sum, [w]) => sum + w, 0);
    add(Math.round(raw * (multiplier - 1)), s.value >= 4 ? 'high-value project' : s.value && s.value <= 2 ? 'low-value project' : '');
    const score = parts.reduce((sum, [w]) => sum + w, 0);
    const reasons = parts.filter(([, why]) => why).sort((a, b) => Math.abs(b[0]) - Math.abs(a[0])).slice(0, 3).map(([, why]) => why);
    return { task: t, project: p, score, reasons };
  }).sort((a, b) => b.score - a.score || a.task.title.localeCompare(b.task.title));
}

// ---------- workspace ----------

/**
 * @typedef {Object} ProjectReport
 * @property {Project} project
 * @property {Signals} signals
 * @property {Insight[]} insights  The first 3.
 * @property {Suggestion[]} next   Ranked tasks, best first.
 * @property {GoalReview} goal
 */

/**
 * The engine over a whole workspace: a report per project that is not archived, and the best next
 * tasks across them (`perProject` at most from each, so one big project does not fill the list).
 * @param {import('./projects.js').Workspace} ws
 * @param {string} today  `YYYY-MM-DD`
 * @param {{limit?: number, perProject?: number}} [opts]
 */
function analyze(ws, today, { limit = 5, perProject = 2 } = {}) {
  /** @type {ProjectReport[]} */
  const projects = ws.projects.filter((p) => p.status !== 'archived').map((project) => {
    const signals = projectSignals(project, today);
    return { project, signals, insights: projectInsights(project, signals, today), next: rankTasks(project, signals, today), goal: goalReview(project, signals, today) };
  });
  const next = projects.flatMap((r) => r.next.slice(0, perProject)).sort((a, b) => b.score - a.score).slice(0, limit);
  const all = projects.map((r) => r.signals);
  return {
    today,
    projects,
    next,
    totals: {
      done7: all.reduce((n, s) => n + s.done7, 0),
      points7: all.reduce((n, s) => n + s.weeks[s.weeks.length - 1].points, 0),
      active: all.reduce((n, s) => n + s.active, 0),
      overdue: all.reduce((n, s) => n + s.overdue, 0),
      moving: all.filter((s) => s.health === 'moving').length,
      live: all.filter((s) => s.health !== 'inactive' && s.health !== 'finished').length,
    },
  };
}

Taski.motivation = {
  WEIGHTS, LEVER_HINTS, STAGNANT_DAYS, ABANDONED_DAYS, STUCK_DAYS, PACE_DAYS, TRACTION_DAYS, CHECK_IN_DAYS, CHECK_IN_QUIET_DAYS, GAMMA,
  daysBetween, addDays, isDelivered, isReady, pointsOf, milestoneForecast, projectSignals, projectInsights, goalReview, rankTasks, analyze,
};
})(window.Taski = window.Taski || {});
