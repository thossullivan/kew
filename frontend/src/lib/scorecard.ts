/**
 * The Model scorecard section in words: what `/api/scorecard` says about each
 * model and each routing lane, as rows Health draws without re-deciding
 * anything. The grades and the actions are the server's; this module only
 * names them and writes the `[routing]` lines `kew report recommend` prints.
 */
import type { RoutingScorecard } from './api';
import { gaugeMoney } from './factory/gauge';
import { mergeRate } from './scorecard-headline';

type ModelQuality = RoutingScorecard['rows'][number];
type Recommendation = RoutingScorecard['recommendations'][number];

/** One model's row as drawn. */
export type ModelView = {
  model: string;
  runs: number;
  cleanRate: string;
  reverts: number;
  costPerClean: string;
  grade: string;
};

/** `PROMOTE_CANDIDATE` as `promote candidate`; a grade this build does not know reads the same way. */
export function gradeWord(grade: string): string {
  return grade.replaceAll('_', ' ').toLowerCase();
}

/** One model's figures. A rate or a cost with nothing to divide by is "—", never a zero. */
export function modelView(row: ModelQuality): ModelView {
  return {
    model: row.model,
    runs: row.runs,
    cleanRate: mergeRate({ opened: row.opened, merged: row.clean_merged }),
    reverts: row.reverted,
    costPerClean: row.cost_per_clean_merge === null ? '—' : gaugeMoney(row.cost_per_clean_merge),
    grade: gradeWord(row.review_recommendation)
  };
}

/**
 * The run-vocabulary mark each action draws as. A demotion is advice about a
 * route, not something down, so it never takes the danger mark Health counts.
 */
const ACTION_MARK: Record<Recommendation['action'], string> = {
  PROMOTE: 'success',
  DEMOTE: 'held',
  HOLD: 'idle'
};

/** One lane's advice as drawn. `candidate` is empty for a hold. */
export type AdviceView = {
  lane: string;
  action: Recommendation['action'];
  mark: string;
  current: string;
  candidate: string;
  reason: string;
};

const prs = (n: number) => `${n} ${n === 1 ? 'PR' : 'PRs'}`;

function candidateLine(item: Recommendation): string {
  if (!item.recommended_model) return item.action === 'DEMOTE' ? 'no qualified replacement' : '';
  const via = item.recommended_runner ? ` via ${item.recommended_runner}` : '';
  return `${item.recommended_model}${via} · ${prs(item.candidate_prs)}`;
}

/** One lane: the route in force, the candidate for it, and the settled PRs behind each. */
export function adviceView(item: Recommendation): AdviceView {
  return {
    lane: item.lane,
    action: item.action,
    mark: ACTION_MARK[item.action],
    current: `${item.current_model || 'no model set'} · ${prs(item.current_prs)}`,
    candidate: candidateLine(item),
    reason: item.reason
  };
}

/** A TOML basic string. JSON escapes everything TOML needs escaped except DEL. */
const quote = (value: string) => JSON.stringify(value).replaceAll('\u007f', '\\u007f');

/**
 * The `[routing]` lines for every lane with a replacement, as
 * `kew.routing_advisor.routing_toml` writes them, or "" when no lane has one.
 */
export function routingToml(advice: Recommendation[]): string {
  const lines = advice.flatMap((item) => {
    if (!item.recommended_model) return [];
    const runner = item.recommended_runner ? `runner = ${quote(item.recommended_runner)}, ` : '';
    return [`${item.lane} = { ${runner}model = ${quote(item.recommended_model)} }`];
  });
  return lines.length > 0 ? ['[routing]', ...lines].join('\n') : '';
}

/** Why no lane has advice, or "" when at least one does. */
export function adviceNote(card: RoutingScorecard): string {
  return card.recommendations.length > 0
    ? ''
    : 'No [routing] lanes are configured in kew.toml, so there is no route to advise on.';
}

/** What a missing quality reading does to the figures, or "" when it changes none of them. */
export function qualityNote(card: RoutingScorecard): string {
  return card.quality_observed || !card.rows.some((row) => row.opened > 0)
    ? ''
    : 'No revert or integrity reading is recorded for these PRs, so clean merges may be overstated.';
}
