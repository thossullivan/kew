/**
 * Health's Governance section in words: which verifier is in use, whether the
 * policy is enforced, and what the shadow evidence says. No reading is a fault.
 */
import { describe, expect, it } from 'vitest';
import type { HealthGovernance } from './api';
import { governanceRows } from './health';

const read = (over: Partial<HealthGovernance> = {}) => {
  const [verifier, policy, shadow] = governanceRows({
    boundary_backend: 'rust',
    boundary_version: 'kew-boundary 2.2.0',
    policy_enforce: true,
    shadow_policy: { settled_observations: 12, false_passes: 0, promotion_ready: true },
    ...over
  });
  return { verifier, policy, shadow };
};

describe('governanceRows', () => {
  it('names an enforced, natively verified, promotable posture', () => {
    const { verifier, policy, shadow } = read();
    expect(verifier).toMatchObject({ word: 'rust', detail: 'kew-boundary 2.2.0', state: 'running' });
    expect(policy).toMatchObject({ word: 'enforced', state: 'running' });
    expect(shadow).toMatchObject({
      word: 'ready to promote',
      detail: '12 settled observations · no false passes',
      state: 'running'
    });
  });

  it('draws the fallback verifier, shadow mode and missing evidence quietly, never as a fault', () => {
    const { verifier, policy, shadow } = read({
      boundary_backend: 'python',
      boundary_version: null,
      policy_enforce: false,
      shadow_policy: { settled_observations: 0, false_passes: 0, promotion_ready: false }
    });
    expect(verifier).toMatchObject({ word: 'python', state: 'not-enabled' });
    expect(policy).toMatchObject({ word: 'shadow', state: 'not-enabled' });
    expect(shadow).toMatchObject({
      word: 'not ready',
      detail: 'no settled observations',
      state: 'waiting'
    });
  });

  it('counts false passes, and says when a native verifier gave no version', () => {
    const { verifier, shadow } = read({
      boundary_version: null,
      shadow_policy: { settled_observations: 1, false_passes: 1, promotion_ready: false }
    });
    expect(verifier).toMatchObject({ word: 'rust', detail: 'version not reported' });
    expect(shadow.detail).toBe('1 settled observation · 1 false pass');
  });
});
