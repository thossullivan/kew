/**
 * Health's Model scorecard section in words: each model's figures, each lane's
 * advice, and the `[routing]` snippet `kew report recommend` would print for
 * the same advice. Nothing here re-decides a grade or an action.
 */
import { describe, expect, it } from 'vitest';
import type { RoutingScorecard } from './api';
import { adviceNote, adviceView, gradeWord, modelView, qualityNote, routingToml } from './scorecard';

type Model = RoutingScorecard['rows'][number];
type Advice = RoutingScorecard['recommendations'][number];

const model = (over: Partial<Model> = {}): Model => ({
  model: 'claude-sonnet-5',
  runs: 12,
  opened: 10,
  merged: 9,
  merge_rate: 0.9,
  reviews_avg: 1,
  spend: 18,
  cost_per_merged_pr: 2,
  planned_spend: 0,
  paired_spend: 0,
  planned_runs: 0,
  planning_ratio: null,
  clean_merged: 8,
  reverted: 1,
  integrity_flagged: 0,
  revert_rate: 1 / 9,
  cost_per_clean_merge: 2.25,
  review_recommendation: 'DEMOTE_CANDIDATE',
  by_complexity: [],
  ...over
});

const advice = (over: Partial<Advice> = {}): Advice => ({
  lane: 'simple',
  action: 'PROMOTE',
  current_model: 'claude-opus-5',
  current_prs: 5,
  recommended_model: 'claude-sonnet-5',
  recommended_runner: 'claude-code',
  candidate_prs: 8,
  reason: 'Higher clean merge rate',
  ...over
});

const HOLD = advice({
  lane: 'default',
  action: 'HOLD',
  recommended_model: null,
  recommended_runner: null,
  candidate_prs: 0,
  reason: 'No stronger candidate'
});

const card = (over: Partial<RoutingScorecard> = {}): RoutingScorecard => ({
  days: 30,
  min_prs: 3,
  quality_observed: true,
  rows: [model()],
  recommendations: [advice()],
  ...over
});

describe('modelView', () => {
  it('counts only clean merges in the rate and in the cost', () => {
    expect(modelView(model())).toEqual({
      model: 'claude-sonnet-5',
      runs: 12,
      cleanRate: '80% (8/10)',
      reverts: 1,
      costPerClean: '$2.25',
      grade: 'demote candidate'
    });
  });

  it('prints no rate and no cost for a model with nothing to divide by', () => {
    const view = modelView(model({ opened: 0, merged: 0, clean_merged: 0, reverted: 0, cost_per_clean_merge: null }));
    expect([view.cleanRate, view.costPerClean]).toEqual(['—', '—']);
  });

  it('prints a free model as $0, which is a cost and not a missing one', () => {
    expect(modelView(model({ cost_per_clean_merge: 0 })).costPerClean).toBe('$0');
  });
});

describe('gradeWord', () => {
  it("says the server's grade in words, a grade it does not know included", () => {
    expect(['PROMOTE_CANDIDATE', 'HOLD', 'NEW_GRADE'].map(gradeWord)).toEqual([
      'promote candidate',
      'hold',
      'new grade'
    ]);
  });
});

describe('adviceView', () => {
  it('names the current route, the candidate with its runner, and the sample of each', () => {
    expect(adviceView(advice())).toMatchObject({
      lane: 'simple',
      action: 'PROMOTE',
      current: 'claude-opus-5 · 5 PRs',
      candidate: 'claude-sonnet-5 via claude-code · 8 PRs',
      reason: 'Higher clean merge rate'
    });
  });

  it('says a demotion with no replacement has none, and leaves a hold without a candidate', () => {
    const demoted = advice({ action: 'DEMOTE', recommended_model: null, recommended_runner: null, candidate_prs: 0 });
    expect(adviceView(demoted).candidate).toBe('no qualified replacement');
    expect(adviceView(HOLD).candidate).toBe('');
  });

  it('says so when the lane names no model, and counts one PR as one', () => {
    expect(adviceView(advice({ current_model: '', current_prs: 1 })).current).toBe('no model set · 1 PR');
  });
});

describe('routingToml', () => {
  it('assigns each lane with a replacement and leaves out the holds', () => {
    const complex = advice({ lane: 'complex', action: 'DEMOTE', recommended_model: 'gpt-6', recommended_runner: 'codex' });
    expect(routingToml([advice(), complex, HOLD])).toBe(
      '[routing]\n' +
        'simple = { runner = "claude-code", model = "claude-sonnet-5" }\n' +
        'complex = { runner = "codex", model = "gpt-6" }'
    );
  });

  it('omits the runner when the advice names none', () => {
    expect(routingToml([advice({ recommended_runner: null })])).toBe('[routing]\nsimple = { model = "claude-sonnet-5" }');
  });

  it('is empty when no lane has a replacement', () => {
    expect(routingToml([])).toBe('');
    expect(routingToml([HOLD, advice({ action: 'DEMOTE', recommended_model: null })])).toBe('');
  });

  it('keeps a hostile model id inside its string', () => {
    const id = 'a"\n[agent]\nmodel = "x\\\u007f';
    expect(routingToml([advice({ recommended_runner: null, recommended_model: id })])).toBe(
      '[routing]\nsimple = { model = "a\\"\\n[agent]\\nmodel = \\"x\\\\\\u007f" }'
    );
  });
});

describe('the sentences around the table', () => {
  it('says when no lane is configured, and nothing when there is advice to draw', () => {
    expect(adviceNote(card({ recommendations: [] }))).toBe(
      'No [routing] lanes are configured in kew.toml, so there is no route to advise on.'
    );
    expect(adviceNote(card())).toBe('');
  });

  it('warns that clean merges may be overstated only when PRs were counted without a quality reading', () => {
    expect(qualityNote(card({ quality_observed: false }))).toMatch(/may be overstated/);
    expect(qualityNote(card())).toBe('');
    expect(qualityNote(card({ quality_observed: false, rows: [model({ opened: 0 })] }))).toBe('');
  });
});
