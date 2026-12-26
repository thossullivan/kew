/**
 * `npm run ui-check:proof`'s pure half: the options it reads, the counts it
 * takes off a ui-check run, the artifacts it collects and the exact
 * `kew govern emit-receipt` command it builds.
 */
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  checkCounts,
  collectArtifacts,
  emitArgs,
  insideRoot,
  parseArgs,
  repoFromRemote
} from './emit-proof-bundle.mjs';

const roots: string[] = [];
afterEach(() => {
  for (const root of roots.splice(0)) rmSync(root, { recursive: true, force: true });
});

function repo(): string {
  const root = mkdtempSync(join(tmpdir(), 'proof-bundle-'));
  roots.push(root);
  return root;
}

describe('parseArgs', () => {
  it('fills every default under the repository it binds', () => {
    const options = parseArgs(['--repo-dir', '/r', '--target-repo', 'o/n'], {});
    expect(options).toMatchObject({
      modules: ['health-governance'],
      repoDir: '/r',
      outDir: '/r/.kew/proofs/playwright',
      receiptOut: '/r/.kew/proofs/playwright-receipt.json',
      targetRepo: 'o/n',
      signingKeyEnv: null,
      keyId: null,
      kewBin: 'kew'
    });
  });

  it('reads a module list, an inline value and the kew binary from the environment', () => {
    const options = parseArgs(['--modules=health-proofs, health-governance', '--repo-dir', '/r'], { KEW_BIN: '/bin/kew' });
    expect(options.modules).toEqual(['health-proofs', 'health-governance']);
    expect(options.kewBin).toBe('/bin/kew');
    expect(parseArgs(['--kew-bin', 'bin/kew'], {}).kewBin).toBe(join(process.cwd(), 'bin', 'kew'));
  });

  it('refuses an unknown flag, a missing value and half a signing pair', () => {
    expect(() => parseArgs(['--shell', 'x'], {})).toThrow('unknown option --shell');
    expect(() => parseArgs(['--out-dir'], {})).toThrow('--out-dir needs a value');
    expect(() => parseArgs(['--key-id', 'k'], {})).toThrow('must be given together');
  });
});

describe('checkCounts', () => {
  it('reads the last summary line, and refuses a run that made no check', () => {
    expect(checkCounts('ui-check: only health-proofs\nui-check: 5/6 checks passed, 1 skipped\n')).toEqual({
      executed: 6,
      failed: 1
    });
    expect(checkCounts('ui-check: 0/0 checks passed\n')).toBeNull();
    expect(checkCounts('ui-check: skipped: no Chromium.\n')).toBeNull();
  });
});

describe('repoFromRemote and insideRoot', () => {
  it('reads owner/name off ssh and https remotes', () => {
    expect(repoFromRemote('git@github.com:kew-dev/kew.git\n')).toBe('kew-dev/kew');
    expect(repoFromRemote('https://github.com/kew-dev/kew')).toBe('kew-dev/kew');
    expect(repoFromRemote('')).toBeNull();
  });

  it('places a folder inside the root, or refuses it', () => {
    expect(insideRoot('/r', '/r/.kew/proofs')).toBe('.kew/proofs');
    expect(insideRoot('/r', '/r')).toBeNull();
    expect(insideRoot('/r', '/elsewhere')).toBeNull();
  });
});

describe('collectArtifacts', () => {
  it('binds regular files by extension, repo-relative, and leaves out symlinks and unknown types', () => {
    const root = repo();
    const out = join(root, '.kew', 'proofs', 'playwright');
    mkdirSync(out, { recursive: true });
    writeFileSync(join(out, 'health-proofs-1440.png'), 'png');
    writeFileSync(join(out, 'ui-check.log'), 'log');
    writeFileSync(join(out, 'run.webm'), 'webm');
    writeFileSync(join(out, 'page.html'), '<p>');
    writeFileSync(join(root, 'secret.txt'), 'outside');
    symlinkSync(join(root, 'secret.txt'), join(out, 'linked.txt'));

    expect(collectArtifacts(out, root)).toEqual([
      'screenshot:.kew/proofs/playwright/health-proofs-1440.png',
      'video:.kew/proofs/playwright/run.webm',
      'log:.kew/proofs/playwright/ui-check.log'
    ]);
    expect(() => collectArtifacts(root, join(root, 'nested'))).toThrow('is not inside');
  });
});

describe('emitArgs', () => {
  it('builds a behavioral playwright receipt bound to the repository and its artifacts', () => {
    const options = parseArgs(
      ['--repo-dir', '/r', '--target-repo', 'o/n', '--signing-key-env', 'SEED', '--key-id', 'ci'],
      {}
    );
    const args = emitArgs(options, { executed: 6, failed: 1 }, ['log:.kew/proofs/playwright/ui-check.log'], '1.63.0');
    expect(args.slice(0, 6)).toEqual(['govern', 'emit-receipt', '--kind', 'behavioral', '--prover', 'playwright']);
    const value = (flag: string) => args[args.indexOf(flag) + 1];
    expect(value('--prover-version')).toBe('1.63.0');
    expect(value('--checks-executed')).toBe('6');
    expect(value('--failed-checks')).toBe('1');
    expect(value('--artifacts-dir')).toBe('/r');
    expect(value('--output')).toBe('/r/.kew/proofs/playwright-receipt.json');
    expect(value('--artifact')).toBe('log:.kew/proofs/playwright/ui-check.log');
    expect(value('--signing-key-env')).toBe('SEED');
    expect(value('--key-id')).toBe('ci');
    expect(args).toContain('--json');
  });
});
