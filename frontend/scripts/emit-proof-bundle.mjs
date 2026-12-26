#!/usr/bin/env node
/**
 * `npm run ui-check:proof` — a Playwright behavioral proof bundle, as a
 * `proof-receipt/0.1` that `kew govern verify` and `GET /api/proofs` accept.
 *
 *   npm run ui-check:proof
 *   npm run ui-check:proof -- --modules health-governance,health-proofs \
 *     --target-repo owner/name --signing-key-env KEW_PROOF_SEED --key-id ci-playwright
 *
 * It runs the named `ui-check` surface modules (`scripts/ui-check.mjs <names>`,
 * which then requires a Chromium), writes the run's whole output to
 * `<out-dir>/ui-check.log`, collects the screenshots, videos and traces the
 * modules left in `--out-dir` (they are told where through
 * `$KEW_UI_CHECK_ARTIFACTS_DIR`), and hands them to
 *
 *   kew govern emit-receipt --kind behavioral --prover playwright ...
 *
 * with the checks the run made and the checks that failed, so the receipt binds
 * every artifact by SHA-256 to the repository's HEAD tree. Artifact paths are
 * relative to `--repo-dir`, the root `/api/proofs` verifies them under, so
 * `--out-dir` must sit inside it. A run that made no check emits nothing and
 * exits 1; a run with failures still emits its honest receipt, then exits 1.
 *
 * Options (all optional):
 *   --modules <a,b>        ui-check modules to run (default: health-governance)
 *   --repo-dir <dir>       repository the receipt binds (default: this checkout)
 *   --out-dir <dir>        artifact folder (default: <repo>/.kew/proofs/playwright)
 *   --receipt-out <path>   receipt file (default: <repo>/.kew/proofs/playwright-receipt.json)
 *   --target-repo <o/n>    owner/name (default: read off the origin remote)
 *   --signing-key-env <E>  variable holding the 64-hex Ed25519 seed (with --key-id)
 *   --key-id <id>          verifier_key_id the signature binds (with --signing-key-env)
 *   --toolchain-image-digest <d>  where the browser ran (default: local:node-<version>)
 *   --kew-bin <path>       the kew executable (default: $KEW_BIN or `kew`)
 */
import { spawnSync } from 'node:child_process';
import { existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const FRONTEND = fileURLToPath(new URL('../', import.meta.url));
const UI_CHECK = fileURLToPath(new URL('./ui-check.mjs', import.meta.url));
const DEFAULT_MODULES = ['health-governance'];
const LOG_NAME = 'ui-check.log';

/** The artifact kind each collected extension is bound as; anything else is left out. */
export const ARTIFACT_KINDS = {
  '.png': 'screenshot',
  '.webp': 'screenshot',
  '.webm': 'video',
  '.zip': 'trace',
  '.json': 'trace',
  '.log': 'log',
  '.txt': 'log'
};

const VALUE_FLAGS = new Set([
  '--modules',
  '--repo-dir',
  '--out-dir',
  '--receipt-out',
  '--target-repo',
  '--signing-key-env',
  '--key-id',
  '--toolchain-image-digest',
  '--kew-bin'
]);

/** A bare command name as given (looked up on PATH); a path made absolute against this cwd. */
const executable = (bin) => (bin.includes('/') ? resolve(bin) : bin);

/** The options a command line names, with every default filled in. Throws on an unknown flag. */
export function parseArgs(argv, env = process.env) {
  const given = {};
  for (let n = 0; n < argv.length; n += 1) {
    const flag = argv[n];
    const [name, inline] = flag.split(/=(.*)/s, 2);
    if (!VALUE_FLAGS.has(name)) throw new Error(`unknown option ${flag}`);
    const value = inline ?? argv[(n += 1)];
    if (value === undefined || value === '') throw new Error(`${name} needs a value`);
    given[name.slice(2)] = value;
  }
  if (Boolean(given['signing-key-env']) !== Boolean(given['key-id'])) {
    throw new Error('--signing-key-env and --key-id must be given together');
  }
  const repoDir = resolve(given['repo-dir'] ?? join(FRONTEND, '..'));
  const modules = (given.modules ?? DEFAULT_MODULES.join(','))
    .split(',')
    .map((m) => m.trim())
    .filter(Boolean);
  if (modules.length === 0) throw new Error('--modules names no module');
  return {
    modules,
    repoDir,
    outDir: resolve(given['out-dir'] ?? join(repoDir, '.kew', 'proofs', 'playwright')),
    receiptOut: resolve(given['receipt-out'] ?? join(repoDir, '.kew', 'proofs', 'playwright-receipt.json')),
    targetRepo: given['target-repo'] ?? null,
    signingKeyEnv: given['signing-key-env'] ?? null,
    keyId: given['key-id'] ?? null,
    toolchainImageDigest: given['toolchain-image-digest'] ?? `local:node-${process.version}`,
    kewBin: executable(given['kew-bin'] ?? env.KEW_BIN ?? 'kew')
  };
}

/** The checks a ui-check run made and the ones that failed, off its summary line, or null. */
export function checkCounts(output) {
  const lines = [...String(output).matchAll(/^ui-check: (\d+)\/(\d+) checks passed/gm)];
  if (lines.length === 0) return null;
  const [, passed, total] = lines[lines.length - 1];
  const executed = Number(total);
  return executed > 0 ? { executed, failed: executed - Number(passed) } : null;
}

/** `owner/name` off a GitHub-style remote URL, or null. */
export function repoFromRemote(url) {
  const match = /[/:]([^/:\s]+)\/([^/\s]+?)(?:\.git)?\/?$/.exec(String(url).trim());
  return match ? `${match[1]}/${match[2]}` : null;
}

/** The path of *dir* inside *root*, `/`-joined, or null when it is not inside. */
export function insideRoot(root, dir) {
  const rel = relative(root, dir);
  if (rel === '' || rel.startsWith('..') || isAbsolute(rel)) return null;
  return rel.split(sep).join('/');
}

/** `kind:relpath` for each regular, non-symlinked file directly in *outDir* with a bound extension. */
export function collectArtifacts(outDir, repoDir) {
  const base = insideRoot(repoDir, outDir);
  if (base === null) throw new Error(`--out-dir ${outDir} is not inside --repo-dir ${repoDir}`);
  return readdirSync(outDir)
    .sort()
    .filter((name) => lstatSync(join(outDir, name)).isFile())
    .map((name) => [ARTIFACT_KINDS[name.slice(name.lastIndexOf('.')).toLowerCase()], name])
    .filter(([kind, name]) => kind !== undefined && name.includes('.'))
    .map(([kind, name]) => `${kind}:${base}/${name}`);
}

/** The `kew govern emit-receipt` arguments for one bundle. */
export function emitArgs(options, counts, artifacts, proverVersion) {
  const args = [
    'govern',
    'emit-receipt',
    '--kind',
    'behavioral',
    '--prover',
    'playwright',
    '--prover-version',
    proverVersion,
    '--toolchain-image-digest',
    options.toolchainImageDigest,
    '--target-repo',
    options.targetRepo,
    '--checks-executed',
    String(counts.executed),
    '--failed-checks',
    String(counts.failed),
    '--repo-dir',
    options.repoDir,
    '--artifacts-dir',
    options.repoDir,
    '--output',
    options.receiptOut,
    '--json'
  ];
  for (const artifact of artifacts) args.push('--artifact', artifact);
  if (options.signingKeyEnv) args.push('--signing-key-env', options.signingKeyEnv, '--key-id', options.keyId);
  return args;
}

function playwrightVersion() {
  const installed = join(FRONTEND, 'node_modules', 'playwright-core', 'package.json');
  if (existsSync(installed)) return JSON.parse(readFileSync(installed, 'utf8')).version;
  const declared = JSON.parse(readFileSync(join(FRONTEND, 'package.json'), 'utf8'));
  return String(declared.devDependencies?.['playwright-core'] ?? 'unknown').replace(/^[^\d]*/, '') || 'unknown';
}

function originRepo(repoDir) {
  const run = spawnSync('git', ['-C', repoDir, 'remote', 'get-url', 'origin'], { encoding: 'utf8' });
  return run.status === 0 ? repoFromRemote(run.stdout) : null;
}

/** Remove the previous run's bundle files, so a stale screenshot is never bound. */
function clearBundle(outDir) {
  mkdirSync(outDir, { recursive: true });
  for (const name of readdirSync(outDir)) {
    const path = join(outDir, name);
    if (lstatSync(path).isFile() && ARTIFACT_KINDS[name.slice(name.lastIndexOf('.')).toLowerCase()]) rmSync(path);
  }
}

function die(message) {
  console.error(`ui-check:proof: ${message}`);
  process.exit(1);
}

function main() {
  let options;
  try {
    options = parseArgs(process.argv.slice(2));
  } catch (error) {
    die(error.message);
  }
  options.targetRepo ??= originRepo(options.repoDir);
  if (!options.targetRepo) die('no --target-repo given and no origin remote to read it from');
  if (insideRoot(options.repoDir, options.outDir) === null) die(`--out-dir must be inside ${options.repoDir}`);

  clearBundle(options.outDir);
  console.log(`ui-check:proof: running ${options.modules.join(', ')}`);
  const run = spawnSync(process.execPath, [UI_CHECK, ...options.modules], {
    cwd: FRONTEND,
    env: { ...process.env, KEW_UI_CHECK_ARTIFACTS_DIR: options.outDir },
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024
  });
  const output = `${run.stdout ?? ''}${run.stderr ?? ''}`;
  writeFileSync(join(options.outDir, LOG_NAME), output);
  process.stdout.write(output);
  const counts = checkCounts(output);
  if (counts === null) die('the ui-check run made no check, so there is nothing to prove');

  const artifacts = collectArtifacts(options.outDir, options.repoDir);
  const emit = spawnSync(options.kewBin, emitArgs(options, counts, artifacts, playwrightVersion()), {
    cwd: options.repoDir,
    encoding: 'utf8'
  });
  if (emit.status !== 0) die(`kew govern emit-receipt failed: ${(emit.stderr || emit.error?.message || '').trim()}`);
  const emitted = JSON.parse(emit.stdout);
  console.log(
    `ui-check:proof: receipt ${emitted.output} · ${counts.executed} checks, ${counts.failed} failed · ` +
      `${artifacts.length} artifacts · ${emitted.signed ? `signed by ${emitted.verifier_key_id}` : 'unsigned'} · ` +
      `sha256 ${emitted.receipt_sha256}`
  );
  process.exit(counts.failed === 0 && run.status === 0 ? 0 : 1);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) main();
