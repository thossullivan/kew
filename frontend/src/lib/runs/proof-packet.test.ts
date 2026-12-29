import { describe, expect, it } from 'vitest';
import type { ProofReceipts } from '$lib/api';
import { buildProofPacket, runHead } from './proof-packet';

const head = 'a'.repeat(40);
const receipt: ProofReceipts = {
  configured: true,
  spec: 'proof-receipt/0.1',
  target_commit_sha: head,
  passed: true,
  signed: true,
  kind: 'invariant',
  prover: 'hypothesis',
  checks_executed: 6,
  failed_checks: 0
};
const unseen = {
  static: 'unobserved',
  invariants: 'unobserved',
  behavioral: 'unobserved',
  formal: 'unobserved'
};

describe('Flight Recorder proof packet', () => {
  it('flags gate and contract paths at component boundaries, including nested projects', () => {
    const flagged = [
      '.github/workflows/check.yml',
      '.github/actions/build/action.yml',
      'kew/scripts/test.sh',
      'kew.toml',
      'kew/pyproject.toml',
      'uv.lock',
      'frontend/package-lock.json',
      'docker/Dockerfile',
      'Dockerfile.dev',
      'docker-compose.prod.yml',
      'specs/Budget.lean'
    ];
    const ordinary = ['scripts.md', 'my-scripts/run', 'specs-old/a', 'uv.lock.bak', 'Dockerfiles/a', 'kew.toml.example'];
    expect(buildProofPacket(null, [...flagged, ...ordinary]).flaggedPaths).toEqual(flagged);
    expect(buildProofPacket(null, null).flaggedPaths).toBeNull();
  });

  it('credits only the signed kind and distinguishes failed checks from gate refusals', () => {
    const packet = buildProofPacket(head, [], receipt);
    expect(packet.matched).toBe(true);
    expect(packet.checklist).toEqual({ ...unseen, invariants: 'attested' });
    const failure = { ...receipt, kind: 'formal', passed: false, failed_checks: 1 };
    expect(buildProofPacket(head, [], failure).checklist).toEqual({ ...unseen, formal: 'failed' });
    for (const change of [
      { passed: false, reasons: ['receipt_expired'] },
      { signed: false },
      { checks_executed: 0 },
      { configured: false },
      { spec: 'unsupported' },
      { kind: 'unknown' }
    ]) {
      expect(buildProofPacket(head, [], { ...receipt, ...change }).checklist).toEqual(unseen);
    }
  });

  it('only links verified artifacts served under their receipt names', () => {
    const log = {
      name: 'run/check.log',
      kind: 'log',
      path: 'run/check.log',
      sha256: 'c'.repeat(64),
      verified: true,
      url: '/api/proofs/artifact/run%2Fcheck.log'
    };
    const proofs = {
      ...receipt,
      artifacts: [
        log,
        { ...log, verified: false },
        { ...log, url: '/api/proofs/artifact/../other' },
        { ...log, url: 'https://example.org/check.log' }
      ]
    };
    expect(buildProofPacket(head, [], proofs).artifacts.map((a) => a.href)).toEqual([log.url]);
    expect(buildProofPacket(head, [], { ...proofs, passed: false }).artifacts).toEqual([]);
  });

  it('leaves repository evidence and missing reads out of the run checklist', () => {
    for (const target of [null, '', head.slice(0, 8), 'b'.repeat(40)]) {
      const packet = buildProofPacket(head, [], { ...receipt, target_commit_sha: target });
      expect(packet.matched).toBe(false);
      expect(packet.checklist).toEqual(unseen);
      expect(buildProofPacket(target, [], receipt).matched).toBe(false);
    }
    expect(buildProofPacket(head, [], null).checklist).toEqual(unseen);
  });

  it('reads the host publication commit from the verified flight and ignores unrelated heads', () => {
    const commit = {
      kind: 'publication_commit',
      origin: 'attestation',
      attested_by_host: true,
      facts: { head_sha: head }
    };
    const other = { ...commit, kind: 'review', facts: { head_sha: 'b'.repeat(40) } };
    const flight = { sealed: true, chain_verified: true, events: [commit, other] };
    expect(runHead(flight, null)).toBe(head);
    expect(runHead({ ...flight, chain_verified: false }, null)).toBeNull();
    expect(runHead({ ...flight, events: [{ ...commit, attested_by_host: false }] }, null)).toBeNull();
    expect(runHead(flight, { head_sha: 'b'.repeat(40) })).toBeNull();
    expect(runHead(null, { head_sha: head })).toBe(head);
  });
});
