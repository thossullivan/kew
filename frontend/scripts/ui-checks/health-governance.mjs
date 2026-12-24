/**
 * Health's Governance section draws what `/api/health` served: the verifier and
 * its version, the policy mode and the shadow evidence, whole at every width. It
 * never adds to the headline's count, and an older `kew serve` that reports no
 * governance draws no section.
 *
 * One surface of `npm run ui-check`; `scripts/ui-check.mjs` runs it.
 */
// ui-check-owns: src/routes/(factory)/health/+page.svelte
// ui-check-owns: src/lib/health.ts
const WIDTHS = [390, 1440];

const ENFORCED = {
  boundary_backend: 'rust',
  boundary_version: 'kew-boundary 9.8.7',
  policy_enforce: true,
  shadow_policy: { settled_observations: 12, false_passes: 0, promotion_ready: true }
};
const SHADOW = {
  boundary_backend: 'python',
  boundary_version: null,
  policy_enforce: false,
  shadow_policy: { settled_observations: 12, false_passes: 2, promotion_ready: false }
};

/** Serve the fixture's health reading with this governance, or with none. */
const serve = (governance) => (page) =>
  page.route(
    (url) => url.pathname === '/api/health',
    async (route) => {
      const response = await route.fetch();
      const { governance: _served, ...body } = await response.json();
      await route.fulfill({ response, json: governance ? { ...body, governance } : body });
    }
  );

/** Each governance row's text, and whether any of it runs past its row. */
function readRows() {
  return [...document.querySelectorAll('[data-governance-row]')].map((row) => {
    const box = row.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(row);
    const ink = range.getBoundingClientRect();
    return {
      text: row.innerText.replace(/\s+/g, ' ').trim(),
      cut: ink.right > box.right + 0.5 || ink.bottom > box.bottom + 0.5 || box.right > window.innerWidth + 0.5
    };
  });
}

export async function checks({ check, visit, expect, sizes: { HEIGHT } }) {
  for (const width of WIDTHS) {
    for (const [name, governance, words] of [
      [
        'enforced',
        ENFORCED,
        [
          ['rust', 'kew-boundary 9.8.7'],
          ['enforced'],
          ['ready to promote', '12 settled observations', 'no false passes']
        ]
      ],
      ['shadow', SHADOW, [['python'], ['shadow'], ['not ready', '12 settled observations', '2 false passes']]]
    ]) {
      await check(`Health draws the ${name} governance posture whole at ${width}px`, () =>
        visit(
          '/health',
          async (page) => {
            await page.locator('section#governance').waitFor({ state: 'visible', timeout: 15_000 });
            const rows = await page.evaluate(readRows);
            expect(rows.length === words.length, `drew ${rows.length} governance rows, not ${words.length}`);
            rows.forEach((row, n) => {
              // A state word is uppercased by its style, and `innerText` reads it as drawn.
              const said = row.text.toLowerCase();
              for (const word of words[n]) expect(said.includes(word), `"${row.text}" does not say "${word}"`);
              expect(!row.cut, `"${row.text}" runs past its row at ${width}px`);
            });
            const headline = await page.locator('main header p.text-15').innerText();
            expect(/^Nothing required is down/.test(headline), `governance changed the headline: "${headline}"`);
          },
          { width, height: HEIGHT },
          serve(governance)
        )
      );
    }
  }

  await check('Health draws no Governance section when the server reports none', () =>
    visit(
      '/health',
      async (page) => {
        await page.locator('section#runners').waitFor({ state: 'visible', timeout: 15_000 });
        expect((await page.locator('section#governance').count()) === 0, 'an unreported posture was drawn');
      },
      { width: 1440, height: HEIGHT },
      serve(null)
    )
  );
}
