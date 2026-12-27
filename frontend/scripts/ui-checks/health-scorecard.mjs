/**
 * Health's Model scorecard section draws what `/api/scorecard` served: each
 * model's runs, clean-merge rate, reverts, cost per clean PR and grade; each
 * routing lane's advice; and the `[routing]` lines to copy, only when a lane
 * has a replacement. A demotion is advice, so it is never danger red and never
 * moves the page headline. The section re-reads on refresh, and is not drawn
 * when the read is not served.
 *
 * One surface of `npm run ui-check`; `scripts/ui-check.mjs` runs it.
 */
// ui-check-owns: src/lib/components/ScorecardCard.svelte
// ui-check-owns: src/lib/scorecard.ts
const WIDTHS = [390, 1440];

const model = (name, figures) => ({
  model: name,
  runs: 0,
  opened: 0,
  merged: 0,
  merge_rate: null,
  reviews_avg: null,
  spend: 0,
  cost_per_merged_pr: null,
  planned_spend: 0,
  paired_spend: 0,
  planned_runs: 0,
  planning_ratio: null,
  clean_merged: 0,
  reverted: 0,
  integrity_flagged: 0,
  revert_rate: null,
  cost_per_clean_merge: null,
  review_recommendation: 'HOLD',
  by_complexity: [],
  ...figures
});

/** Long enough to wrap at 390 and in a third of the desktop row. */
const LONG_MODEL = 'openrouter/anthropic/claude-opus-5-6-extended-thinking-preview-20261201';

const hold = (lane) => ({
  lane,
  action: 'HOLD',
  current_model: '',
  current_prs: 0,
  recommended_model: null,
  recommended_runner: null,
  candidate_prs: 0,
  reason: 'Too few settled PRs'
});
const PROMOTE = {
  lane: 'simple',
  action: 'PROMOTE',
  current_model: 'gpt-6-astra',
  current_prs: 6,
  recommended_model: LONG_MODEL,
  recommended_runner: 'claude-code',
  candidate_prs: 9,
  reason: 'Higher clean merge rate'
};
const DEMOTE = {
  lane: 'complex',
  action: 'DEMOTE',
  current_model: 'gpt-6-astra',
  current_prs: 6,
  recommended_model: null,
  recommended_runner: null,
  candidate_prs: 0,
  reason: 'Revert rate above 10%'
};

const CARD = {
  days: 30,
  min_prs: 3,
  quality_observed: true,
  rows: [
    model(LONG_MODEL, {
      runs: 14,
      opened: 9,
      merged: 9,
      clean_merged: 9,
      cost_per_clean_merge: 2.5,
      review_recommendation: 'PROMOTE_CANDIDATE'
    }),
    model('gpt-6-astra', {
      runs: 11,
      opened: 6,
      merged: 5,
      clean_merged: 3,
      reverted: 2,
      cost_per_clean_merge: 7.25,
      review_recommendation: 'DEMOTE_CANDIDATE'
    })
  ],
  recommendations: [PROMOTE, DEMOTE, hold('default')]
};
const TOML = `[routing]\nsimple = { runner = "claude-code", model = "${LONG_MODEL}" }`;
const THIN = {
  ...CARD,
  rows: [model('claude-opus-5-6', { runs: 2, opened: 1, merged: 0 })],
  recommendations: [hold('default')]
};
const NOTHING = { ...CARD, rows: [], recommendations: [] };

/** Serve what `next()` returns at each read, or a 404 when it returns null. */
const serve = (next) => (page) =>
  page.route(
    (url) => url.pathname === '/api/scorecard',
    (route) => {
      const card = next();
      return card ? route.fulfill({ json: card }) : route.fulfill({ status: 404, json: { detail: 'not found' } });
    }
  );

/** Every model and lane row as drawn, what runs past its row, and what is danger red. */
function readSection() {
  const section = document.querySelector('section#scorecard');
  const probe = document.createElement('span');
  probe.style.color = 'var(--danger)';
  section.append(probe);
  const danger = getComputedStyle(probe).color;
  probe.remove();
  const row = (el) => {
    const box = el.getBoundingClientRect();
    const cells = [...el.children].filter((cell) => cell.getClientRects().length > 0);
    const inks = cells.map((cell) => {
      const range = document.createRange();
      range.selectNodeContents(cell);
      return range.getBoundingClientRect();
    });
    const drawn = inks.filter((ink) => ink.width > 0);
    const meets = (a, b) =>
      a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    return {
      text: el.innerText.replace(/\s+/g, ' ').trim().toLowerCase(),
      cut: drawn.some((ink) => ink.right > box.right + 0.5 || ink.bottom > box.bottom + 0.5),
      overlaps: drawn.some((a, n) => drawn.slice(n + 1).some((b) => meets(a, b)))
    };
  };
  return {
    models: [...section.querySelectorAll('[data-model-row]')].map(row),
    lanes: [...section.querySelectorAll('[data-lane-row]')].map(row),
    snippet: section.querySelector('[data-routing-snippet] code, [data-routing-snippet] [data-command-block] > span')
      ?.innerText,
    red: [...section.querySelectorAll('*')].filter((el) => getComputedStyle(el).color === danger).length,
    danger,
    text: section.innerText.replace(/\s+/g, ' ').trim(),
    right: section.getBoundingClientRect().right,
    scrolls: document.documentElement.scrollWidth > document.documentElement.clientWidth
  };
}

const headlineOf = (page) => page.locator('main header p.text-15').innerText();
const drawnSection = async (page) => {
  await page.locator('section#scorecard').waitFor({ state: 'visible', timeout: 15_000 });
  return page.evaluate(readSection);
};

export async function checks({ check, visit, expect, sizes: { HEIGHT } }) {
  const says = (row, words) => {
    for (const word of words) expect(row?.text.includes(word), `"${row?.text}" does not say "${word}"`);
  };

  for (const width of WIDTHS) {
    await check(`Health draws each model's outcomes and the lane advice at ${width}px`, () =>
      visit(
        '/health',
        async (page, problems) => {
          const drawn = await drawnSection(page);
          expect(drawn.models.length === 2, `drew ${drawn.models.length} model rows, not 2`);
          says(drawn.models[0], [LONG_MODEL, '14', '100%', '$2.50', 'promote candidate']);
          says(drawn.models[1], ['gpt-6-astra', '11', '50%', '2', '$7.25', 'demote candidate']);
          expect(drawn.lanes.length === 3, `drew ${drawn.lanes.length} lane rows, not 3`);
          says(drawn.lanes[0], ['simple', 'promote', 'gpt-6-astra · 6 prs', LONG_MODEL, 'higher clean merge rate']);
          says(drawn.lanes[1], ['complex', 'demote', 'no qualified replacement', 'revert rate above 10%']);
          says(drawn.lanes[2], ['default', 'hold', 'no model set', 'too few settled prs']);
          for (const row of [...drawn.models, ...drawn.lanes]) {
            expect(!row.cut, `"${row.text}" runs past its row at ${width}px`);
            expect(!row.overlaps, `"${row.text}" draws one cell over another at ${width}px`);
          }
          expect(drawn.danger !== '', 'the danger token did not resolve');
          expect(drawn.red === 0, `${drawn.red} elements of the advice are danger red`);
          expect(drawn.right <= width + 0.5 && !drawn.scrolls, `the section scrolls sideways at ${width}px`);
          expect(/^Nothing required is down/.test(await headlineOf(page)), 'the advice changed the headline');
          expect(problems.length === 0, problems.join('\n'));
        },
        { width, height: HEIGHT },
        serve(() => CARD)
      )
    );

    await check(`Health copies the [routing] lines for the lane with a replacement at ${width}px`, () =>
      visit(
        '/health',
        async (page) => {
          const { snippet } = await drawnSection(page);
          expect(snippet?.trim() === TOML, `the snippet reads "${snippet}"`);
          await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
          await page.locator('[data-routing-snippet] button').click();
          await page.waitForFunction(async (want) => (await navigator.clipboard.readText()) === want, TOML, {
            timeout: 5_000
          });
        },
        { width, height: HEIGHT },
        serve(() => CARD)
      )
    );

    await check(`Health holds a lane with too little evidence and offers nothing to copy at ${width}px`, () =>
      visit(
        '/health',
        async (page) => {
          const drawn = await drawnSection(page);
          expect(drawn.models.length === 1, `drew ${drawn.models.length} model rows, not 1`);
          says(drawn.models[0], ['0%', '—', 'hold']);
          says(drawn.lanes[0], ['default', 'hold', 'too few settled prs']);
          expect(drawn.snippet === undefined, `a hold offered "${drawn.snippet}"`);
          expect(!drawn.scrolls, `the page scrolls sideways at ${width}px`);
        },
        { width, height: HEIGHT },
        serve(() => THIN)
      )
    );

    await check(`Health says there are no runs and no lanes in a sentence each at ${width}px`, () =>
      visit(
        '/health',
        async (page) => {
          const drawn = await drawnSection(page);
          expect(/No runs in the last 30 days/.test(drawn.text), `the section reads "${drawn.text}"`);
          expect(/No \[routing\] lanes are configured/.test(drawn.text), `the section reads "${drawn.text}"`);
          expect(drawn.models.length + drawn.lanes.length === 0, 'an empty reading drew rows');
          expect(drawn.snippet === undefined, `an empty reading offered "${drawn.snippet}"`);
        },
        { width, height: HEIGHT },
        serve(() => NOTHING)
      )
    );
  }

  let served = THIN;
  await check('Health re-reads the scorecard on refresh', () =>
    visit(
      '/health',
      async (page) => {
        await page.locator('[data-lane-action="HOLD"]').waitFor({ state: 'visible', timeout: 15_000 });
        expect((await page.locator('[data-lane-action="PROMOTE"]').count()) === 0, 'PROMOTE drew before it was served');
        served = CARD;
        await page.getByRole('button', { name: /refresh/i }).first().click();
        await page.locator('[data-lane-action="PROMOTE"]').waitFor({ state: 'visible', timeout: 15_000 });
      },
      { width: 1440, height: HEIGHT },
      serve(() => served)
    )
  );

  await check('Health draws no Model scorecard section when the server does not serve one', () =>
    visit(
      '/health',
      async (page) => {
        const answered = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/scorecard', { timeout: 15_000 });
        await page.reload({ waitUntil: 'load' });
        expect((await answered).status() === 404, 'the read was served');
        await page.locator('section#runners').waitFor({ state: 'visible', timeout: 15_000 });
        expect((await page.locator('section#scorecard').count()) === 0, 'an unserved read drew a section');
      },
      { width: 1440, height: HEIGHT },
      serve(() => null)
    )
  );
}
