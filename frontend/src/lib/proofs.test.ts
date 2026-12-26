/**
 * Health's Proof receipts section in words: the gate's verdict, the prover and
 * its checks, the signature badge, the refusal reasons and which artifacts may
 * be linked. Nothing here re-decides the server's verdict.
 */
import { describe, expect, it } from 'vitest';
import type { ProofReceipts } from './api';
import { artifactViews, baseName, proofState, proverLine, refusalLines, signatureWord } from './proofs';

const VERIFIED: ProofReceipts = {
  configured: true,
  receipt_path: '.kew/proofs/receipt.json',
  passed: true,
  reasons: [],
  kind: 'behavioral',
  prover: 'playwright',
  prover_version: '1.63.0',
  checks_executed: 6,
  failed_checks: 0,
  signed: true,
  verifier_key_id: 'ci-playwright',
  created_at_utc: '2026-12-26T10:00:00Z',
  age_seconds: 7200,
  artifacts: [
    {
      name: 'shot.png',
      kind: 'screenshot',
      path: 'shot.png',
      sha256: 'a'.repeat(64),
      verified: true,
      url: '/api/proofs/artifact/shot.png'
    },
    {
      name: 'ui-check.log',
      kind: 'log',
      path: 'ui-check.log',
      sha256: 'b'.repeat(64),
      verified: true,
      url: '/api/proofs/artifact/ui-check.log'
    }
  ]
};

describe('proofState', () => {
  it('reads verified, refused, unconfigured and a read that never arrived', () => {
    expect(proofState(VERIFIED)).toBe('verified');
    expect(proofState({ ...VERIFIED, passed: false })).toBe('refused');
    expect(proofState({ configured: false })).toBe('unconfigured');
    expect(proofState(null)).toBe('unknown');
  });
});

describe('the receipt rows', () => {
  it('names the prover, its checks and the age, and badges a verified signature', () => {
    expect(proverLine(VERIFIED)).toBe('playwright 1.63.0 · 6 checks · 2h ago');
    expect(proverLine({ ...VERIFIED, checks_executed: 1, failed_checks: 1 })).toBe(
      'playwright 1.63.0 · 1 check · 1 failed · 2h ago'
    );
    expect(signatureWord(VERIFIED)).toBe('Ed25519 signed');
    expect(signatureWord({ ...VERIFIED, signed: false })).toBe('unsigned');
  });

  it('says each refusal reason as a sentence and keeps an unknown code as it came', () => {
    const refused = { ...VERIFIED, passed: false, reasons: ['artifact_sha256_mismatch', 'brand_new_reason'] };
    expect(refusalLines(refused)).toEqual(["an artifact's bytes differ from the receipt", 'brand_new_reason']);
  });

  it('links only artifact URLs under /api/proofs/artifact and thumbnails only screenshots', () => {
    const views = artifactViews({
      ...VERIFIED,
      artifacts: [
        ...(VERIFIED.artifacts ?? []),
        { name: 'x.png', kind: 'screenshot', path: 'x.png', sha256: 'c'.repeat(64), verified: true, url: 'javascript:alert(1)' },
        { name: 'y.png', kind: 'screenshot', path: 'y.png', sha256: 'd'.repeat(64), verified: false, url: null }
      ]
    });
    expect(views.map((v) => [v.name, v.href, v.thumbnail])).toEqual([
      ['shot.png', '/api/proofs/artifact/shot.png', true],
      ['ui-check.log', '/api/proofs/artifact/ui-check.log', false],
      ['x.png', null, false],
      ['y.png', null, false]
    ]);
    expect(baseName('.kew/proofs/playwright/health.png')).toBe('health.png');
  });
});
