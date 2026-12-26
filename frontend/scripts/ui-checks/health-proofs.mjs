/**
 * Health's Proof receipts section draws what `/api/proofs` served: a verified
 * receipt with its prover, checks, Ed25519 badge and a screenshot thumbnail the
 * server hands over; a refused one with its reasons and no artifact links; an
 * unconfigured gate as one sentence; and no section at all when the read is not
 * served. None of it changes the page headline. Run under `npm run
 * ui-check:proof`, it leaves a screenshot of the verified section at each width
 * in `$KEW_UI_CHECK_ARTIFACTS_DIR` for the proof bundle.
 *
 * One surface of `npm run ui-check`; `scripts/ui-check.mjs` runs it.
 */
// ui-check-owns: src/lib/components/ProofReceiptsCard.svelte
// ui-check-owns: src/lib/proofs.ts
import { join } from 'node:path';

const WIDTHS = [390, 1440];
const SHOT = '.kew/proofs/playwright/health.png';
const SHOT_URL = `/api/proofs/artifact/${encodeURIComponent(SHOT)}`;
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==',
  'base64'
);

const RECEIPT = {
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
    { name: SHOT, kind: 'screenshot', path: SHOT, sha256: 'a'.repeat(64), verified: true, url: SHOT_URL },
    {
      name: '.kew/proofs/playwright/ui-check.log',
      kind: 'log',
      path: '.kew/proofs/playwright/ui-check.log',
      sha256: 'b'.repeat(64),
      verified: true,
      url: '/api/proofs/artifact/.kew%2Fproofs%2Fplaywright%2Fui-check.log'
    }
  ]
};
const REFUSED = {
  ...RECEIPT,
  passed: false,
  signed: false,
  reasons: ['artifact_sha256_mismatch'],
  artifacts: RECEIPT.artifacts.map((artifact, n) => ({ ...artifact, verified: n !== 0, url: null }))
};
const UNCONFIGURED = { configured: false, reasons: [], artifacts: [], signed: false };

/** Serve this proofs reading (or a 404), and the screenshot the receipt names. */
const serve = (proofs) => async (page) => {
  await page.route(
    (url) => url.pathname === '/api/proofs',
    (route) => (proofs ? route.fulfill({ json: proofs }) : route.fulfill({ status: 404, json: { detail: 'not found' } }))
  );
  await page.route(
    (url) => url.pathname.startsWith('/api/proofs/artifact/'),
    (route) => route.fulfill({ status: 200, contentType: 'image/png', body: PNG })
  );
};

/** Each proof row's text, whether it runs past its row, and the drawn thumbnails. */
function readSection() {
  const rows = [...document.querySelectorAll('[data-proof-row]')].map((row) => {
    const box = row.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(row);
    const ink = range.getBoundingClientRect();
    return {
      text: row.innerText.replace(/\s+/g, ' ').trim().toLowerCase(),
      cut: ink.right > box.right + 0.5 || ink.bottom > box.bottom + 0.5 || box.right > window.innerWidth + 0.5
    };
  });
  const images = [...document.querySelectorAll('section#proofs img')].map((img) => ({
    loaded: img.complete && img.naturalWidth > 0,
    right: img.getBoundingClientRect().right
  }));
  const reasons = [...document.querySelectorAll('[data-proof-reasons] li')].map((li) => li.innerText.trim());
  const links = [...document.querySelectorAll('section#proofs a[href]')].map((a) => a.getAttribute('href'));
  return { rows, images, reasons, links, width: window.innerWidth };
}

const headlineOf = (page) => page.locator('main header p.text-15').innerText();

export async function checks({ check, visit, expect, sizes: { HEIGHT } }) {
  for (const width of WIDTHS) {
    await check(`Health draws a verified, signed proof receipt with its screenshot at ${width}px`, () =>
      visit(
        '/health',
        async (page, problems) => {
          await page.locator('section#proofs img').first().waitFor({ state: 'visible', timeout: 15_000 });
          await page.waitForFunction(() => [...document.querySelectorAll('section#proofs img')].every((i) => i.complete));
          const drawn = await page.evaluate(readSection);
          expect(drawn.rows.length === 2, `drew ${drawn.rows.length} proof rows, not 2`);
          const [gate, signature] = drawn.rows;
          for (const word of ['verified', 'playwright 1.63.0', '6 checks', '2h ago']) {
            expect(gate.text.includes(word), `"${gate.text}" does not say "${word}"`);
          }
          for (const word of ['ed25519 signed', 'ci-playwright']) {
            expect(signature.text.includes(word), `"${signature.text}" does not say "${word}"`);
          }
          for (const row of drawn.rows) expect(!row.cut, `"${row.text}" runs past its row at ${width}px`);
          expect(drawn.images.length === 1, `drew ${drawn.images.length} thumbnails, not the one screenshot`);
          expect(drawn.images[0].loaded, 'the screenshot thumbnail did not load');
          expect(drawn.images[0].right <= drawn.width + 0.5, `the thumbnail runs off the page at ${width}px`);
          expect(drawn.links.includes(SHOT_URL), `no link to ${SHOT_URL}: ${drawn.links.join(', ')}`);
          expect(drawn.reasons.length === 0, `a verified receipt listed reasons: ${drawn.reasons.join('; ')}`);
          expect(problems.length === 0, problems.join('\n'));
          expect(/^Nothing required is down/.test(await headlineOf(page)), 'the receipt changed the headline');
          const bundle = process.env.KEW_UI_CHECK_ARTIFACTS_DIR;
          if (bundle) await page.locator('section#proofs').screenshot({ path: join(bundle, `health-proofs-${width}.png`) });
        },
        { width, height: HEIGHT },
        serve(RECEIPT)
      )
    );
  }

  await check('Health draws a refused receipt with its reasons and links no artifact', () =>
    visit(
      '/health',
      async (page) => {
        await page.locator('[data-proof-reasons]').waitFor({ state: 'visible', timeout: 15_000 });
        const drawn = await page.evaluate(readSection);
        expect(drawn.rows[0]?.text.includes('refused'), `the gate row reads "${drawn.rows[0]?.text}"`);
        expect(drawn.rows[1]?.text.includes('unsigned'), `the signature row reads "${drawn.rows[1]?.text}"`);
        expect(
          drawn.reasons.includes("an artifact's bytes differ from the receipt"),
          `the reasons read: ${drawn.reasons.join('; ')}`
        );
        expect(drawn.images.length === 0 && drawn.links.length === 0, 'a refused receipt linked an artifact');
        expect(/^Nothing required is down/.test(await headlineOf(page)), 'the refusal changed the headline');
      },
      { width: 1440, height: HEIGHT },
      serve(REFUSED)
    )
  );

  await check('Health says an unconfigured proof gate in one sentence', () =>
    visit(
      '/health',
      async (page) => {
        await page.locator('section#proofs').waitFor({ state: 'visible', timeout: 15_000 });
        const text = await page.locator('section#proofs').innerText();
        expect(/No proof gate is configured/.test(text), `the section reads "${text}"`);
        expect((await page.locator('[data-proof-row]').count()) === 0, 'an unconfigured gate drew receipt rows');
      },
      { width: 1440, height: HEIGHT },
      serve(UNCONFIGURED)
    )
  );

  await check('Health draws no Proof receipts section when the server does not serve one', () =>
    visit(
      '/health',
      async (page) => {
        await page.locator('section#runners').waitFor({ state: 'visible', timeout: 15_000 });
        expect((await page.locator('section#proofs').count()) === 0, 'an unserved read drew a section');
      },
      { width: 1440, height: HEIGHT },
      serve(null)
    )
  );
}
