/**
 * The Proof receipts section in words: what `/api/proofs` says about the
 * `[verify.proof_gate]` receipt, as rows Health draws without re-deciding
 * anything. The verdict is the server's; this module only names it.
 */
import type { ProofArtifact, ProofReceipts } from './api';
import { relativeAge, type HealthState } from './health';
import { safeAppHref } from './safe-href';

/** The gate's three readings, plus a read that never arrived. */
export type ProofState = 'verified' | 'refused' | 'unconfigured' | 'unknown';

/** Which Health state (and so which status mark) each reading draws as. */
export const PROOF_HEALTH_STATE: Record<ProofState, HealthState> = {
  verified: 'running',
  refused: 'required',
  unconfigured: 'not-enabled',
  unknown: 'unknown'
};

/** The receipt's reading, or `unknown` when the read did not arrive. */
export function proofState(proofs: ProofReceipts | null): ProofState {
  if (proofs === null) return 'unknown';
  if (!proofs.configured) return 'unconfigured';
  return proofs.passed ? 'verified' : 'refused';
}

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** `playwright 1.63.0 · 6 checks · 1 failed · 2h ago`, from what the receipt says. */
export function proverLine(proofs: ProofReceipts): string {
  const prover = [proofs.prover, proofs.prover_version].filter(Boolean).join(' ');
  const parts = [prover || 'no readable receipt'];
  if (proofs.checks_executed != null) parts.push(plural(proofs.checks_executed, 'check'));
  if (proofs.failed_checks) parts.push(`${proofs.failed_checks} failed`);
  if (proofs.age_seconds != null) parts.push(relativeAge(proofs.age_seconds));
  return parts.join(' · ');
}

/** The signature badge: only a signature that verifies against a configured key counts. */
export function signatureWord(proofs: ProofReceipts): 'Ed25519 signed' | 'unsigned' {
  return proofs.signed ? 'Ed25519 signed' : 'unsigned';
}

const REASON_WORDS: Record<string, string> = {
  receipt_missing: 'no receipt at the configured path',
  receipt_too_large: 'the receipt is larger than 1 MiB',
  receipt_invalid: 'the receipt is not a proof-receipt/0.1 document',
  prover_not_allowed: 'the prover is not on the allowed list',
  checks_below_min: 'fewer checks ran than the gate requires',
  checks_failed: 'some checks failed',
  sorry_or_admit_present: 'the proof leans on sorry or admit',
  unapproved_axioms_present: 'the proof uses unapproved axioms',
  unsafe_or_partial_present: 'the proof is partial or unsafe',
  receipt_in_future: 'the receipt is dated in the future',
  receipt_expired: 'the receipt is older than the gate allows',
  expected_tree_sha256_missing: "the checkout's tree could not be hashed",
  tree_sha256_mismatch: 'the receipt is for a different tree',
  target_repo_mismatch: 'the receipt is for a different repository',
  spec_tree_sha256_mismatch: 'the receipt is for a different spec',
  signature_invalid: 'the signature does not verify against a configured key',
  required_artifact_kind_missing: 'a required artifact kind is missing',
  artifacts_root_missing: 'the artifacts could not be checked',
  artifact_missing: 'an artifact the receipt names is missing',
  artifact_path_unsafe: 'an artifact path is unsafe or a symlink',
  artifact_sha256_mismatch: "an artifact's bytes differ from the receipt"
};

/** Each refusal reason as a sentence, the code itself when it is a new one. */
export function refusalLines(proofs: ProofReceipts): string[] {
  return (proofs.reasons ?? []).map((code) => REASON_WORDS[code] ?? code);
}

/** One artifact as drawn: a link only for a URL inside kew, a thumbnail only for a screenshot. */
export type ArtifactView = {
  name: string;
  kind: string;
  verified: boolean;
  href: string | null;
  thumbnail: boolean;
};

/** The artifacts, each with the link it may carry and whether it shows as an image. */
export function artifactViews(proofs: ProofReceipts): ArtifactView[] {
  return (proofs.artifacts ?? []).map((artifact: ProofArtifact) => {
    const href = artifact.url?.startsWith('/api/proofs/artifact/') ? safeAppHref(artifact.url) : null;
    return {
      name: artifact.name,
      kind: artifact.kind,
      verified: artifact.verified,
      href,
      thumbnail: href !== null && artifact.kind === 'screenshot'
    };
  });
}

/** The last segment of an artifact's name: the file, without the folders a tooltip carries. */
export function baseName(name: string): string {
  return name.split('/').filter(Boolean).pop() ?? name;
}
