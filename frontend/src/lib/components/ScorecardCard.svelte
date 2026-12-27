<script lang="ts">
  /**
   * Health's Model scorecard section: what `/api/scorecard` says about each
   * model's settled work, and the `kew report recommend` advice for each
   * `[routing]` lane, with the lines to copy when a lane has a replacement.
   * It changes no route: the advice is text to paste.
   *
   * It takes its own read and re-reads whenever `refreshed` changes, so the
   * page's refresh control covers it. A read that does not arrive (an older
   * `kew serve`) draws no section, as Proof receipts does.
   */
  import { Command, CopyButton, DataRow, SectionHead, StatusMark } from '$lib/ui';
  import { fetchRoutingScorecard, type RoutingScorecard } from '$lib/api';
  import { adviceNote, adviceView, modelView, qualityNote, routingToml } from '$lib/scorecard';

  let { refreshed = 0 }: { refreshed?: number } = $props();

  let card = $state<RoutingScorecard | null>(null);

  $effect(() => {
    void refreshed;
    let live = true;
    fetchRoutingScorecard()
      .then((read) => {
        if (live) card = read;
      })
      .catch(() => {
        // Keep the last good reading: a dropped read is not evidence the outcomes changed.
      });
    return () => {
      live = false;
    };
  });

  const models = $derived((card?.rows ?? []).map(modelView));
  const lanes = $derived((card?.recommendations ?? []).map(adviceView));
  const toml = $derived(routingToml(card?.recommendations ?? []));
  const noAdvice = $derived(card ? adviceNote(card) : '');
  const caveat = $derived(card ? qualityNote(card) : '');

  /** Model · runs · clean merges · reverts · $/clean PR · grade. */
  const MODEL_COLUMNS = 'minmax(0, 1fr) 64px 132px 72px 104px 160px';
  /** Lane · action · current route · candidate · reason. */
  const LANE_COLUMNS = '72px 104px minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr)';
  /** Below 1024 a row wraps its cells as labelled figures, as Scorecard's do. */
  const WRAPPED_ROW =
    'flex h-auto flex-wrap items-baseline gap-x-5 gap-y-1.5 py-2.5 lg:grid lg:h-auto lg:min-h-[50px] lg:items-center';
  /** A figure's own label, drawn where the head is not (below 1024). */
  const CELL_LABEL = 'mr-1.5 text-text-3 lg:hidden';
  const FIGURE = 'font-mono text-13 text-text-2';
  const ROUTE = 'min-w-0 basis-full text-13 text-text-2 wrap-anywhere lg:basis-auto';
</script>

{#if card !== null}
  <section id="scorecard" aria-label="Model scorecard" class="flex flex-col scroll-mt-8">
    <SectionHead label="Model scorecard" note={`last ${card.days} days`} />
    {#if models.length === 0}
      <p class="py-4 text-13 text-text-3">No runs in the last {card.days} days, so there is no model to score.</p>
    {:else}
      <div class="hidden lg:contents">
        <DataRow columns={MODEL_COLUMNS} head>
          <span>Model</span><span class="text-right">Runs</span><span>Clean merges</span><span class="text-right"
            >Reverts</span
          ><span class="text-right">$/clean PR</span><span class="text-right">Grade</span>
        </DataRow>
      </div>
      {#each models as model (model.model)}
        <DataRow columns={MODEL_COLUMNS} height={50} class={WRAPPED_ROW} data-model-row={model.model}>
          <span class="min-w-0 basis-full font-mono text-13 text-text-1 wrap-anywhere lg:basis-auto">{model.model}</span>
          <span class={`${FIGURE} lg:text-right`}><span class={CELL_LABEL}>runs</span>{model.runs}</span>
          <span class={FIGURE}><span class={CELL_LABEL}>clean merges</span>{model.cleanRate}</span>
          <span class={`${FIGURE} lg:text-right`}><span class={CELL_LABEL}>reverts</span>{model.reverts}</span>
          <span class={`${FIGURE} lg:text-right`}><span class={CELL_LABEL}>$/clean PR</span>{model.costPerClean}</span>
          <span class="text-13 text-text-2 lg:text-right"
            ><span class={`${CELL_LABEL} font-mono`}>grade</span>{model.grade}</span
          >
        </DataRow>
      {/each}
      {#if caveat}
        <p class="py-2.5 text-13 text-text-3" data-quality-note>{caveat}</p>
      {/if}
    {/if}

    <SectionHead
      as="h3"
      label="Routing advice"
      note={`needs ${card.min_prs} settled ${card.min_prs === 1 ? 'PR' : 'PRs'} per model`}
      class="mt-6"
    />
    {#if noAdvice}
      <p class="py-4 text-13 text-text-3">{noAdvice}</p>
    {:else}
      <div class="hidden lg:contents">
        <DataRow columns={LANE_COLUMNS} head>
          <span>Lane</span><span>Action</span><span>Current</span><span>Candidate</span><span>Reason</span>
        </DataRow>
      </div>
      {#each lanes as lane (lane.lane)}
        <DataRow
          columns={LANE_COLUMNS}
          height={50}
          class={WRAPPED_ROW}
          data-lane-row={lane.lane}
          data-lane-action={lane.action}
        >
          <span class="font-mono text-13 text-text-1">{lane.lane}</span>
          <StatusMark kind={lane.mark} vocabulary="run" word label={lane.action} size={12} class="text-11" />
          <span class={ROUTE}><span class={CELL_LABEL}>current</span>{lane.current}</span>
          <span class={lane.candidate ? ROUTE : 'hidden lg:block'}
            >{#if lane.candidate}<span class={CELL_LABEL}>candidate</span>{lane.candidate}{/if}</span
          >
          <span class={ROUTE}>{lane.reason}</span>
        </DataRow>
      {/each}
      {#if toml}
        <div class="flex flex-col gap-2 py-3" data-routing-snippet>
          <p class="m-0 text-13 text-text-3">
            Merge these lanes into the [routing] section of kew.toml. Nothing is applied for you.
          </p>
          <div
            class="flex min-w-0 flex-wrap items-start gap-x-2.5 gap-y-1.5 rounded-[7px] border border-hair-box bg-ink-raised px-3 py-2"
            data-command-block
          >
            <span class="min-w-0 flex-1 font-mono text-13 text-text-1 wrap-anywhere"><Command command={toml} /></span>
            <CopyButton text={toml} label="Copy the [routing] lines" class="shrink-0 rounded-[7px]" />
          </div>
        </div>
      {/if}
    {/if}
  </section>
{/if}
