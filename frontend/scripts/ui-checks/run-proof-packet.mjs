/** The run checklist belongs to the selected commit, even when Health has a newer receipt. */
// ui-check-owns: src/routes/(factory)/runs/[id]/**
// ui-check-owns: src/lib/components/RunProofPacketCard.svelte
// ui-check-owns: src/lib/runs/proof-packet.ts
// ui-check-owns: fixtures/factory/runs-f5dcb6a5-*.json
import { readFileSync } from 'node:fs';
import { FRONTEND } from '../ui-check-lib.mjs';

const fixture = (name) => JSON.parse(readFileSync(new URL(`fixtures/factory/${name}.json`, FRONTEND), 'utf8'));
const flight = fixture('runs-f5dcb6a5-flight');
const diff = fixture(`runs-${flight.run_id}-nodes-${flight.artifact_node_id.replace(':', '_')}-diff`);
const RUN = `/runs/${flight.run_id}`;
const HEAD = 'a'.repeat(40);
const PATH = '.github/workflows/verify-the-published-proof-artifacts-before-release.yml';
const LOG = '.kew/proofs/playwright/ui-check.log';
const LOG_URL = `/api/proofs/artifact/${encodeURIComponent(LOG)}`;

flight.events.push({
  ...flight.events.at(-1),
  seq: flight.through_seq + 1,
  kind: 'publication_commit',
  origin: 'attestation',
  producer_name: 'kew.artifact_receipt',
  sealed: false,
  attested_by_host: true,
  facts: { head_sha: HEAD, tree_sha: diff.tree_sha, receipt_digest: diff.receipt_digest }
});
flight.proof_bundle = {
  tier: 'critical',
  merge_mode: 'human_required',
  required_proofs: ['static'],
  satisfied_proofs: [],
  missing_proofs: ['static'],
  escalation_reasons: [],
  eligible_for_auto_merge: false
};
diff.text = diff.text.replace(diff.files[0].path, PATH);
diff.files[0].path = PATH;

function packet(target) {
  return async (page) => {
    await page.route('**/api/proofs', (route) =>
      route.fulfill({
        json: {
          configured: true,
          spec: 'proof-receipt/0.1',
          target_commit_sha: target,
          kind: 'behavioral',
          prover: 'playwright',
          prover_version: '1.63.0',
          checks_executed: 6,
          failed_checks: 0,
          passed: true,
          signed: true,
          artifacts: [{ name: LOG, kind: 'log', path: LOG, sha256: 'c'.repeat(64), verified: true, url: LOG_URL }]
        }
      })
    );
    await page.route(`**/api${RUN}/flight`, (route) => route.fulfill({ json: flight }));
    await page.route(`**/api${RUN}/nodes/*/diff`, (route) => route.fulfill({ json: diff }));
  };
}

export async function checks({ check, visit, expect }) {
  for (const width of [1440, 390]) {
    await check(`Flight Recorder shows signed proof before events at ${width}px`, () =>
      visit(
        RUN,
        async (page, problems) => {
          const card = page.locator('section[aria-label="Proof packet"]');
          await card.getByRole('link', { name: 'ui-check.log' }).waitFor({ timeout: 10_000 });
          const text = await card.innerText();
          for (const fact of ['critical', 'Commit matched', 'playwright 1.63.0', '6 checks', 'Ed25519 signed', PATH]) {
            expect(text.includes(fact), `Missing ${fact} in ${text}`);
          }
          const rows = await card.getByRole('list', { name: 'Proof checklist' }).getByRole('listitem').allInnerTexts();
          expect(rows.length === 4 && rows.some((s) => /behavioral\s*attested/i.test(s)), rows.join(', '));
          expect(rows.filter((s) => s.includes('unobserved')).length === 3, rows.join(', '));
          expect((await card.getByRole('link').getAttribute('href')) === LOG_URL, 'wrong artifact link');
          const changes = page.locator('[data-disclosure="changes"] > button');
          expect((await changes.getAttribute('aria-expanded')) === 'false', 'Changes opened on load');
          const layout = await card.evaluate((node) => {
            const top = (el) => el.getBoundingClientRect().top;
            return {
              afterAction: top(document.querySelector('[aria-label="Safest action"]')) < top(node),
              beforeEvents: top(node) < top(document.querySelector('[aria-label="Run events"]')),
              fits: node.scrollWidth <= node.clientWidth && document.documentElement.scrollWidth <= innerWidth
            };
          });
          expect(layout.afterAction && layout.beforeEvents && layout.fits, JSON.stringify(layout));
          expect(problems.length === 0, problems.join('\n'));
        },
        { width, height: 900 },
        packet(HEAD)
      )
    );
  }

  await check('A newer repository receipt gives the run no credit', () =>
    visit(
      RUN,
      async (page) => {
        const card = page.locator('section[aria-label="Proof packet"]');
        await card.getByText(/Repository latest/).waitFor({ timeout: 10_000 });
        const rows = await card.getByRole('list', { name: 'Proof checklist' }).innerText();
        expect(rows.match(/unobserved/g)?.length === 4, rows);
        expect((await card.getByRole('link').count()) === 0, 'another commit supplied an artifact');
      },
      undefined,
      packet('b'.repeat(40))
    )
  );
}
