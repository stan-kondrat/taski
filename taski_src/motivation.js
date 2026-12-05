// Motivation engine: what to work on next, why a project stopped moving, and what small change
// could restart it. Pure functions of the loaded workspace and a date: the same files and the same
// day always give the same answer, so a ranking can be explained and trusted. No DOM, no storage,
// no AI. An agent (taski-ai) may load this file to read the same signals and explain them.
//
// Goal first: priority, milestones, due dates and blockers decide most of a task's score. Motivation
// only nudges: a small win when a valuable project is stuck, finishing what was started, and
// a warning about large tasks with no steps. Weights live in WEIGHTS so they can be tuned in one place.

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
/** Tasks in progress at once before "too much at once". */
const MAX_ACTIVE = 3;
/** Weeks in the finished-per-week series. */
const WEEKS = 8;

/** Points a task's score gets for each reason. */
const WEIGHTS = {
  priorityTop: 40,       // the project's highest priority; lower ones get a share by rank
  priorityNone: 5,
  overdue: 25,
  dueIn3: 18,
  dueIn7: 10,
  nextMilestone: 20,     // in the project's next unfinished milestone
  milestoneSoon: 10,     // that milestone is due within 14 days
  milestoneOverdue: 15,
  unblocksEach: 8,       // per open task waiting on it
  unblocksMax: 24,
  inProgress: 12,        // finish what you started
  valueStep: 5,          // per step of project value above or below 3
  smallWin: 12,          // a small task in a stuck project: a visible result soon
  largeNoSteps: -8,      // the largest size and no checklist: hard to start
};

/** Open statuses that mean the task waits on something (blocked, waiting, on hold): not ready to start. */
const WAITING_RE = /block|wait|hold/i;
/** Closed statuses that mean the work was dropped, not delivered: they never count as progress. */
const DROPPED_RE = /cancel|drop|won'?t|wont|reject|abandon|duplicate|obsolete/i;

// ---------- dates ----------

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

// ---------- milestones ----------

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
 * @property {string} projected     When it lands at the current pace, `YYYY-MM-DD`; empty without a pace.
 * @property {'empty' | 'done' | 'on-track' | 'late' | 'overdue' | 'no-pace' | 'no-date'} state  `empty`: no tasks yet; `no-pace`: dated, but nothing finished lately to project from
 * @property {number} daysLate      Days the projection is after the date (0 when on track).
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
  const start = tasks.flatMap((t) => [t.created, t.finished]).filter(Boolean).sort()[0] || today;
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
    paceNeeded: m.due && pointsLeft > 0 ? pointsLeft / Math.max(daysLeft, 1) : 0,
    projected,
    state,
    daysLate: projected && m.due && projected > m.due ? daysBetween(m.due, projected) : 0,
    burnup,
    start,
  };
}

// ---------- projects ----------

/**
 * @typedef {'inactive' | 'finished' | 'abandoned' | 'overdue-milestone' | 'stagnating' | 'slowing' | 'moving' | 'steady'} Health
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
 * @property {number} pace           Points delivered per day over the last PACE_DAYS days.
 * @property {{week: string, tasks: number, points: number}[]} weeks  Delivered per week, oldest first; `week` is its first day.
 * @property {Task[]} largeWithoutSteps  Open tasks of the largest size with no checklist.
 * @property {Task[]} stuck          Active tasks started more than STUCK_DAYS days ago.
 * @property {Forecast[]} milestones Listed milestones, in order.
 * @property {Forecast | null} nextMilestone  The first listed milestone that is not done.
 * @property {number} value          0 when not set.
 * @property {number} confidence     0 when not set.
 * @property {string} reward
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
  const lastFinished = delivered.map((t) => t.finished).sort().pop() || '';
  const lastActivity = p.tasks.map(lastTouched).filter((d) => d && d <= today).sort().pop() || '';
  const pacePoints = inLast(0, PACE_DAYS).reduce((n, t) => n + pointsOf(p, t), 0);
  const pace = pacePoints / PACE_DAYS;

  // Weeks end today: the last bucket is the 7 days up to and including today.
  const weeks = [];
  for (let w = WEEKS - 1; w >= 0; w--) {
    const tasks = inLast(w * 7, w * 7 + 7);
    weeks.push({ week: addDays(today, -(w * 7 + 6)), tasks: tasks.length, points: tasks.reduce((n, t) => n + pointsOf(p, t), 0) });
  }

  const milestones = p.milestones.filter((m) => m.listed).map((m) => milestoneForecast(p, m, today, pace));
  const nextMilestone = milestones.find((f) => f.state !== 'done' && f.state !== 'empty') || null;

  const s = {
    project: p.path,
    health: /** @type {Health} */ ('steady'),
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
    points30: inLast(0, 30).reduce((n, t) => n + pointsOf(p, t), 0),
    pace,
    weeks,
    largeWithoutSteps: open.filter((t) => isLargeWithoutSteps(p, t)),
    stuck: open.filter((t) => statusKind(p.workflow, t.status) === 'active' && t.started && ago(t.started) > STUCK_DAYS),
    milestones,
    nextMilestone,
    value: p.value || 0,
    confidence: p.confidence || 0,
    reward: p.reward || '',
  };
  Object.assign(s, health(p, s));
  return s;
}

/**
 * One word for how a project is doing, checked in this order (the first match wins).
 * @param {Project} p
 * @param {Signals} s
 * @returns {{health: Health, healthReason: string}}
 */
function health(p, s) {
  const days = (/** @type {number} */ n) => `${n} day${n === 1 ? '' : 's'}`;
  if (p.status === 'paused' || p.status === 'archived') return { health: 'inactive', healthReason: `project ${p.status}` };
  if (!s.open) return { health: 'finished', healthReason: 'no open tasks' };
  if (s.daysSinceActivity !== null && s.daysSinceActivity >= ABANDONED_DAYS) {
    return { health: 'abandoned', healthReason: `nothing created, started or finished for ${days(s.daysSinceActivity)}` };
  }
  const late = s.milestones.find((f) => f.state === 'overdue');
  if (late) return { health: 'overdue-milestone', healthReason: `${late.name} was due ${late.due}, ${late.left} task${late.left === 1 ? '' : 's'} left` };
  const quiet = s.daysSinceFinished === null ? s.daysSinceActivity : s.daysSinceFinished;
  if (quiet !== null && quiet >= STAGNANT_DAYS) {
    return { health: 'stagnating', healthReason: s.lastFinished ? `no task finished for ${days(quiet)}` : `no task finished yet, ${days(quiet)} since the last change` };
  }
  if (s.donePrev30 >= 2 && s.done30 * 2 < s.donePrev30) return { health: 'slowing', healthReason: `${s.done30} finished in 30 days, ${s.donePrev30} the 30 before` };
  if (s.done7) return { health: 'moving', healthReason: `${s.done7} finished this week` };
  return { health: 'steady', healthReason: s.lastFinished ? `last finished ${days(/** @type {number} */ (s.daysSinceFinished))} ago` : 'nothing finished yet' };
}

// ---------- insights ----------

/**
 * A problem the rules found, with one concrete thing to try.
 * @typedef {Object} Insight
 * @property {string} id         Stable rule id, e.g. `progress-starvation`.
 * @property {number} severity   3 high, 2 medium, 1 low.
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
  const names = (/** @type {Task[]} */ list) => list.slice(0, 2).map((t) => `"${t.title}"`).join(' and ') + (list.length > 2 ? ` and ${list.length - 2} more` : '');
  const ready = p.tasks.filter((t) => isReady(p, t));
  const valued = !s.value || s.value >= 3;

  if (s.health === 'abandoned') {
    out.push({ id: 'possibly-abandoned', severity: 2, title: `Nothing happened for ${s.daysSinceActivity} days`,
      detail: s.value ? `Value is ${s.value} of 5, and ${s.open} tasks are still open.` : `No value is set, and ${s.open} tasks are still open.`,
      suggestion: s.value ? 'Decide: pause the project, or pick one task for this week.' : 'Decide: pause the project, or set its value and pick one task for this week.', tasks: [] });
  }

  const overdue = s.milestones.find((f) => f.state === 'overdue');
  if (overdue) {
    out.push({ id: 'milestone-overdue', severity: 3, title: `${overdue.name} is overdue`,
      detail: `It was due ${overdue.due}; ${overdue.left} of ${overdue.total} tasks are left.`,
      suggestion: 'Move the date to one you can keep, or cut tasks from it to the next milestone.', tasks: [] });
  }

  const late = s.milestones.find((f) => f.state === 'late');
  if (late) {
    out.push({ id: 'milestone-late', severity: 2, title: `${late.name} lands ${late.daysLate} days late at this pace`,
      detail: `Projected ${late.projected}, due ${late.due}: ${round(late.pointsLeft)} points left, ${round(late.pace * 7)} done a week, ${round(late.paceNeeded * 7)} needed.`,
      suggestion: 'Finish its smallest tasks first, move one out, or move the date.', tasks: [] });
  }

  if (s.health === 'stagnating' && valued) {
    const win = smallestWin(p, ready, s);
    out.push({ id: 'progress-starvation', severity: s.value >= 4 ? 3 : 2, title: `No progress for ${s.daysSinceFinished ?? s.daysSinceActivity} days`,
      detail: `${s.value ? `Value is ${s.value} of 5, but` : 'Still'} no task was finished${s.lastFinished ? ` since ${s.lastFinished}` : ' yet'}.`,
      suggestion: win ? `Finish one small task with a visible result: "${win.title}".` : 'Pick or write one task you can finish today.', tasks: win ? [win.path] : [] });
  }

  if (s.largeWithoutSteps.length) {
    out.push({ id: 'large-without-steps', severity: 2,
      title: `${s.largeWithoutSteps.length} large task${s.largeWithoutSteps.length === 1 ? '' : 's'} with no next step`,
      detail: `${names(s.largeWithoutSteps)} ${s.largeWithoutSteps.length === 1 ? 'is' : 'are'} the largest size, with no checklist.`,
      suggestion: 'Split each into steps you can finish in a day, as a checklist or as smaller tasks.', tasks: s.largeWithoutSteps.map((t) => t.path) });
  }

  if (s.stuck.length) {
    out.push({ id: 'stuck-in-progress', severity: 2, title: `${s.stuck.length} task${s.stuck.length === 1 ? '' : 's'} in progress for over ${STUCK_DAYS} days`,
      detail: `${names(s.stuck)} started long ago and ${s.stuck.length === 1 ? 'is' : 'are'} still open.`,
      suggestion: 'Name what blocks it, split off the part that is done, or move it back to the backlog.', tasks: s.stuck.map((t) => t.path) });
  }

  if (s.open && !s.ready) {
    out.push({ id: 'all-blocked', severity: 3, title: 'Every open task is blocked',
      detail: `${s.open} open tasks, none can start.`, suggestion: 'Work on a blocker, even in another project, or remove a blocker that no longer holds.', tasks: [] });
  }

  if (s.active > MAX_ACTIVE) {
    out.push({ id: 'too-much-at-once', severity: 1, title: `${s.active} tasks in progress at once`,
      detail: `More than ${MAX_ACTIVE} open fronts spread the effort thin.`, suggestion: 'Finish or park one before starting another.', tasks: [] });
  }

  if (s.value >= 4 && !s.reward) {
    out.push({ id: 'reward-unclear', severity: 1, title: 'The reward is not written down',
      detail: `Value is ${s.value} of 5, but what finishing gives you is not said.`,
      suggestion: 'Write one line in Settings › Goal › Reward: what you get when this is done.', tasks: [] });
  }

  if (s.confidence && s.confidence <= 2) {
    out.push({ id: 'low-confidence', severity: 1, title: 'Low confidence you can reach the goal',
      detail: `Confidence is ${s.confidence} of 5.`, suggestion: 'Next, pick the task that would most reduce the doubt: a test, a question, a prototype.', tasks: [] });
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

/** @param {Project} p @param {Task} t */
function priorityRankOrNone(p, t) {
  return priorityRank(p.workflow, t.priority) || 999;
}

/** @param {number} n */
function round(n) {
  return Math.round(n * 10) / 10;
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
  const stuckProject = s.health === 'stagnating' || s.health === 'abandoned';
  return p.tasks.filter((t) => isReady(p, t)).map((t) => {
    /** @type {[number, string][]} */
    const parts = [];
    const add = (/** @type {number} */ w, /** @type {string} */ why) => { if (w) parts.push([w, why]); };
    const rank = priorityRank(p.workflow, t.priority);
    if (rank === 0) add(WEIGHTS.priorityNone, '');
    else add(Math.round(WEIGHTS.priorityTop * (n - Math.min(rank, n + 1) + 1) / n), rank === 1 ? `${t.priority} priority` : '');
    if (t.due) {
      const d = daysBetween(today, t.due);
      if (d < 0) add(WEIGHTS.overdue, `overdue ${-d} day${d === -1 ? '' : 's'}`);
      else if (d <= 3) add(WEIGHTS.dueIn3, d === 0 ? 'due today' : `due in ${d} day${d === 1 ? '' : 's'}`);
      else if (d <= 7) add(WEIGHTS.dueIn7, `due in ${d} days`);
    }
    if (next && t.milestone === next.name) {
      add(WEIGHTS.nextMilestone, `moves ${next.name} (${next.done} of ${next.total})`);
      if (next.state === 'overdue') add(WEIGHTS.milestoneOverdue, `${next.name} is overdue`);
      else if (next.due && daysBetween(today, next.due) <= 14) add(WEIGHTS.milestoneSoon, `${next.name} due in ${daysBetween(today, next.due)} days`);
    }
    const waiting = t.relations.blocks.filter((r) => !r.closed).length;
    if (waiting) add(Math.min(WEIGHTS.unblocksEach * waiting, WEIGHTS.unblocksMax), `unblocks ${waiting} task${waiting === 1 ? '' : 's'}`);
    if (statusKind(p.workflow, t.status) === 'active') add(WEIGHTS.inProgress, t.started ? `in progress since ${t.started}` : 'in progress');
    if (s.value) add(WEIGHTS.valueStep * (s.value - 3), s.value >= 4 ? 'high-value project' : '');
    if (stuckProject && isSmall(p, t)) add(WEIGHTS.smallWin, 'small, visible result');
    if (isLargeWithoutSteps(p, t)) add(WEIGHTS.largeNoSteps, 'large, no steps yet');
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
 * @property {Insight[]} insights
 * @property {Suggestion[]} next   Ranked tasks, best first.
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
    return { project, signals, insights: projectInsights(project, signals, today), next: rankTasks(project, signals, today) };
  });
  const next = projects.flatMap((r) => r.next.slice(0, perProject)).sort((a, b) => b.score - a.score).slice(0, limit);
  const all = projects.map((r) => r.signals);
  return {
    today,
    projects,
    next,
    totals: {
      done7: all.reduce((n, s) => n + s.done7, 0),
      active: all.reduce((n, s) => n + s.active, 0),
      overdue: all.reduce((n, s) => n + s.overdue, 0),
      moving: all.filter((s) => s.health === 'moving').length,
      live: all.filter((s) => s.health !== 'inactive' && s.health !== 'finished').length,
    },
  };
}

Taski.motivation = {
  WEIGHTS, STAGNANT_DAYS, ABANDONED_DAYS, STUCK_DAYS, PACE_DAYS,
  daysBetween, addDays, isDelivered, isReady, pointsOf, milestoneForecast, projectSignals, projectInsights, rankTasks, analyze,
};
})(window.Taski = window.Taski || {});
