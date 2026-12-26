<script lang="ts">
  /**
   * Health's Proof receipts section: what `/api/proofs` says about the
   * `[verify.proof_gate]` receipt — verified, refused or unconfigured — with the
   * prover and its checks, the signature badge, the refusal reasons when it is
   * refused, and the artifacts the verified receipt names (screenshots as
   * thumbnails, the rest as links).
   *
   * It takes its own read and re-reads whenever `refreshed` changes, so the
   * page's refresh control covers it. A read that does not arrive (an older
   * `kew serve`) draws no section, as Governance does.
   */
  import { SectionHead, StatusMark } from '$lib/ui';
  import { dataRowClasses } from '$lib/factory/classes';
  import { fetchProofs, type ProofReceipts } from '$lib/api';
  import { STATE_MARK } from '$lib/health';
  import {
    PROOF_HEALTH_STATE,
    artifactViews,
    baseName,
    proofState,
    proverLine,
    refusalLines,
    signatureWord
  } from '$lib/proofs';

  let { refreshed = 0 }: { refreshed?: number } = $props();

  let proofs = $state<ProofReceipts | null>(null);

  $effect(() => {
    void refreshed;
    let live = true;
    fetchProofs()
      .then((read) => {
        if (live) proofs = read;
      })
      .catch(() => {
        // Keep the last good reading: a dropped read is not evidence the receipt changed.
      });
    return () => {
      live = false;
    };
  });

  const gateState = $derived(proofState(proofs));
  const artifacts = $derived(proofs ? artifactViews(proofs) : []);
  const reasons = $derived(proofs && gateState === 'refused' ? refusalLines(proofs) : []);

  const row = dataRowClasses({
    height: 50,
    class:
      'grid-cols-[minmax(0,1fr)_auto] gap-y-1 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_200px] ' +
      'max-sm:[&>:nth-child(2)]:col-span-full max-sm:[&>:nth-child(2)]:row-start-2 h-auto min-h-[50px] py-2.5'
  });
</script>

{#if proofs !== null}
  <section id="proofs" aria-label="Proof receipts" class="flex flex-col scroll-mt-8" data-proof-state={gateState}>
    <SectionHead
      label="Proof receipts"
      note={proofs.configured ? (proofs.receipt_path ?? '') : 'no [verify.proof_gate] in kew.toml'}
    />
    {#if !proofs.configured}
      <p class="py-4 text-13 text-text-3">
        No proof gate is configured, so there is no receipt to verify.
      </p>
    {:else}
      <div class={row} data-proof-row="gate">
        <span class="text-13 text-text-1">Proof gate</span>
        <span class="min-w-0 text-13 text-text-2 wrap-anywhere">{proverLine(proofs)}</span>
        <span class="flex justify-end">
          <StatusMark
            kind={STATE_MARK[PROOF_HEALTH_STATE[gateState]]}
            vocabulary="run"
            word
            label={gateState}
            size={12}
            class="text-11"
          />
        </span>
      </div>
      <div class={row} data-proof-row="signature">
        <span class="text-13 text-text-1">Signature</span>
        <span class="min-w-0 font-mono text-13 text-text-2 wrap-anywhere">
          {proofs.verifier_key_id ?? 'no key id'}
        </span>
        <span class="flex justify-end">
          <StatusMark
            kind={STATE_MARK[proofs.signed ? 'running' : 'not-enabled']}
            vocabulary="run"
            word
            label={signatureWord(proofs)}
            size={12}
            class="text-11"
          />
        </span>
      </div>
      {#if reasons.length > 0}
        <ul class="flex flex-col gap-1 border-b border-hair-quiet py-2.5 text-13 text-text-2" data-proof-reasons>
          {#each reasons as reason (reason)}<li>{reason}</li>{/each}
        </ul>
      {/if}
      {#if artifacts.length > 0}
        <ul class="flex flex-wrap gap-3 py-3" aria-label="Receipt artifacts">
          {#each artifacts as artifact (artifact.name)}
            <li
              class="flex max-w-[220px] min-w-0 flex-col gap-1.5 text-11 text-text-3"
              data-proof-artifact={artifact.kind}
              data-verified={artifact.verified}
            >
              {#if artifact.thumbnail && artifact.href}
                <a href={artifact.href} target="_blank" rel="noopener noreferrer" class="block">
                  <img
                    src={artifact.href}
                    alt={`${artifact.kind}: ${artifact.name}`}
                    loading="lazy"
                    class="h-[96px] w-[160px] border border-hair-quiet object-cover object-top"
                  />
                </a>
              {/if}
              {#if artifact.href}
                <a
                  href={artifact.href}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={artifact.name}
                  class="truncate font-mono normal-case text-text-2 underline decoration-hair-quiet underline-offset-2"
                >
                  {baseName(artifact.name)}
                </a>
              {:else}
                <span class="truncate font-mono normal-case" title={artifact.name}>{baseName(artifact.name)}</span>
              {/if}
              <span>{artifact.kind} · {artifact.verified ? 'sha256 matches' : 'bytes differ or unreadable'}</span>
            </li>
          {/each}
        </ul>
      {/if}
    {/if}
  </section>
{/if}
