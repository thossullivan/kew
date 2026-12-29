import type { Diff, FlightEvent, FlightTimeline, ProofReceipts } from '$lib/api';
import { artifactViews, type ArtifactView } from '$lib/proofs';

type HeadEvidence = Pick<FlightTimeline, 'sealed' | 'chain_verified' | 'head_sha'> & {
  events: Pick<FlightEvent, 'kind' | 'origin' | 'attested_by_host' | 'facts'>[];
};

/** Publication attestations belong to the selected attempt. Base, tree and review IDs do not. */
export function runHead(flight: HeadEvidence | null, diff: Pick<Diff, 'head_sha'> | null): string | null {
  if (flight && (!flight.sealed || !flight.chain_verified)) return null;
  const heads = new Set<string>();
  if (flight?.head_sha) heads.add(flight.head_sha);
  if (diff?.head_sha) heads.add(diff.head_sha);
  for (const event of flight?.events ?? []) {
    if (event.kind !== 'publication_commit' || event.origin !== 'attestation' || !event.attested_by_host) continue;
    if (typeof event.facts.head_sha === 'string') heads.add(event.facts.head_sha);
  }
  return heads.size === 1 ? [...heads][0] : null;
}

const gateFiles = new Set(['kew.toml', 'pyproject.toml', 'uv.lock', 'package-lock.json']);

function gateOrContract(path: string): boolean {
  const normalized = path.replaceAll('\\', '/');
  const file = normalized.split('/').at(-1) ?? '';
  return (
    /(?:^|\/)(?:\.github\/(?:workflows|actions)|scripts|specs)\//.test(normalized) ||
    gateFiles.has(file) ||
    /^(?:Dockerfile|docker-compose)(?:[.-]|$)/.test(file)
  );
}

type Status = 'attested' | 'failed' | 'unobserved';
type Checklist = Record<'static' | 'invariants' | 'behavioral' | 'formal', Status>;

function receiptStatus(proofs: ProofReceipts): Status {
  if ((proofs.failed_checks ?? 0) > 0) return 'failed';
  const count = proofs.checks_executed ?? 0;
  const ran = Number.isSafeInteger(count) && count > 0;
  return ran && proofs.passed === true && proofs.failed_checks === 0 ? 'attested' : 'unobserved';
}

/** Match the server's percent-encoded artifact name as one URL segment. */
function servedArtifact({ verified, href, name }: ArtifactView): boolean {
  if (!verified || !href || !name || name === '.' || name === '..') return false;
  const encoded = encodeURIComponent(name).replace(/[!'()*]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());
  return href === '/api/proofs/artifact/' + encoded;
}

/** Only a verified signature binds check results to a commit. A refused gate need not mean a failed check. */
export function buildProofPacket(
  head: string | null,
  paths: readonly string[] | null,
  proofs?: ProofReceipts | null
) {
  const checklist: Checklist = {
    static: 'unobserved',
    invariants: 'unobserved',
    behavioral: 'unobserved',
    formal: 'unobserved'
  };
  const matched =
    proofs?.configured === true &&
    proofs.spec === 'proof-receipt/0.1' &&
    proofs.signed === true &&
    head !== null &&
    /^[0-9a-f]{40}$/.test(head) &&
    proofs.target_commit_sha === head;
  if (matched) {
    const kind = proofs.kind === 'invariant' ? 'invariants' : proofs.kind;
    if (kind && Object.hasOwn(checklist, kind)) checklist[kind as keyof Checklist] = receiptStatus(proofs);
  }
  const artifacts = matched && proofs.passed === true ? artifactViews(proofs).filter(servedArtifact) : [];
  return { matched, checklist, artifacts, flaggedPaths: paths?.filter(gateOrContract) ?? null };
}
