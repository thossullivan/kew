<script lang="ts">
  import type { Diff, FlightTimeline, ProofReceipts } from '$lib/api';
  import { baseName, proverLine, signatureWord } from '$lib/proofs';
  import { buildProofPacket, runHead } from '$lib/runs/proof-packet';
  import { SectionHead, StatusMark } from '$lib/ui';

  let {
    flight,
    diff,
    proofs
  }: {
    flight: FlightTimeline | null;
    diff: Diff | null;
    proofs: Promise<ProofReceipts | null>;
  } = $props();

  const head = $derived(runHead(flight, diff));
  const paths = $derived(diff?.files?.map((file) => file.path) ?? null);
</script>

{#snippet summary(receipt: ProofReceipts | null | undefined)}
  {@const packet = buildProofPacket(head, paths, receipt)}
  <div class="grid gap-x-10 gap-y-4 text-13 lg:grid-cols-2">
    <div class="min-w-0 text-text-2 wrap-anywhere">
      {#if receipt === undefined}
        <p>Reading proof receipt…</p>
      {:else if receipt === null}
        <p>Proof receipt unavailable.</p>
      {:else if !receipt.configured}
        <p>No proof gate configured.</p>
      {:else if !receipt.kind}
        <p>No readable proof receipt.</p>
      {:else}
        <p class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span class="font-medium text-text-1">{packet.matched ? 'Commit matched' : 'Repository latest'}</span>
          {#if receipt.target_commit_sha}
            <span class="font-mono" title={receipt.target_commit_sha}>{receipt.target_commit_sha.slice(0, 12)}</span>
          {/if}
          <span>{signatureWord(receipt)}</span>
          {#if receipt.passed === false}<span class="text-warn">Gate refused</span>{/if}
        </p>
        <p class="mt-1">{receipt.kind} · {proverLine(receipt)}</p>
        {#if !packet.matched}
          <p class="mt-1 text-text-3">No verified signature ties this receipt to the run commit.</p>
        {/if}
        {#if packet.artifacts.length}
          <ul aria-label="Receipt artifacts" class="flex max-h-24 flex-wrap gap-x-4 overflow-y-auto">
            {#each packet.artifacts as artifact}
              <li class="min-w-0">
                <a
                  href={artifact.href}
                  title={artifact.name}
                  target="_blank"
                  rel="noopener noreferrer"
                  class="inline-flex min-h-8 max-w-full items-center font-mono underline decoration-hair-quiet
                         underline-offset-2 hover:text-text-1"
                >{baseName(artifact.name)}</a>
              </li>
            {/each}
          </ul>
        {/if}
      {/if}
    </div>
    <div class="min-w-0">
      <h3 class="mb-2 text-11 text-text-3">Proof checklist</h3>
      <ul aria-label="Proof checklist" class="grid grid-cols-2 gap-x-5 gap-y-1.5">
        {#each Object.entries(packet.checklist) as [kind, status]}
          <li class="flex flex-wrap items-center justify-between gap-x-2 text-text-2">
            {kind}
            <StatusMark kind={status === 'unobserved' ? 'pending' : status} label={status} size={10} word />
          </li>
        {/each}
      </ul>
    </div>
  </div>
  <div class="mt-3 flex flex-wrap items-baseline gap-x-4 gap-y-1 border-t border-hair-quiet pt-3 text-13">
    <span class="text-text-3">Gate and contract paths</span>
    {#if packet.flaggedPaths?.length}
      <ul class="flex max-h-24 min-w-0 flex-1 basis-56 flex-wrap gap-x-4 gap-y-1 overflow-y-auto font-mono text-text-1 wrap-anywhere">
        {#each packet.flaggedPaths as path}
          <li class="min-w-0">{path}</li>
        {/each}
      </ul>
    {:else}
      <span class="text-text-2">{packet.flaggedPaths ? 'None touched' : 'Change set unavailable'}</span>
    {/if}
  </div>
{/snippet}

<section aria-label="Proof packet" class="border-b border-hair py-[18px]">
  <SectionHead label="Proof packet" meta={`Risk tier · ${flight?.proof_bundle?.tier || 'unavailable'}`} />
  {#await proofs}
    {@render summary(undefined)}
  {:then receipt}
    {@render summary(receipt)}
  {/await}
</section>
