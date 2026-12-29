#!/usr/bin/env node
// The starter's copy of the JavaScript client (examples/custom-frontend/tico-client.js and .d.ts) is what the pinned
// TypeScript makes of clients/js/tico-client.ts. The copies are committed so the starter runs with no build.
//
//   node scripts/check_tico_client.mjs --check   fails when a copy is stale, or the source has a type error
//   node scripts/check_tico_client.mjs --write   makes the copies again
//
// Takes a second or two. Needs the root `npm ci` (package.json pins the compiler, and another version may print the
// same source differently).
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

const ROOT = resolve(import.meta.dirname, '..');
const STARTER = 'examples/custom-frontend';
const COPIES = ['tico-client.js', 'tico-client.d.ts'];
const mode = process.argv[2];

function fail(message) {
  console.error(message);
  process.exit(1);
}

if (process.argv.length !== 3 || !['--check', '--write'].includes(mode)) fail('usage: check_tico_client.mjs --check | --write');

const compiler = join(ROOT, 'node_modules/typescript');
if (!existsSync(join(compiler, 'package.json'))) fail('TypeScript is not installed: run npm ci in the repository root');
const pinned = JSON.parse(readFileSync(join(ROOT, 'package.json'), 'utf8')).devDependencies.typescript;
const installed = JSON.parse(readFileSync(join(compiler, 'package.json'), 'utf8')).version;
if (installed !== pinned) fail(`TypeScript ${installed} is installed and package.json pins ${pinned}: run npm ci`);

const out = mkdtempSync(join(tmpdir(), 'tico-client-'));
const stale = [];
let broken = '';
try {
  const args = ['-p', 'clients/js/tsconfig.json', '--noEmit', 'false', '--declaration', '--outDir', out, '--pretty', 'false'];
  // The old declarations are in the project, so a broken one must not stop --write from replacing it.
  const done = spawnSync(process.execPath, [join(compiler, 'bin/tsc'), ...args], { cwd: ROOT, encoding: 'utf8' });
  const errors = (done.stdout ?? '') + (done.stderr ?? '');
  if (done.status !== 0 && (mode === '--check' || errors.includes('clients/js/'))) broken = errors || `tsc exited ${done.status}`;
  for (const name of broken ? [] : COPIES) {
    const made = readFileSync(join(out, name), 'utf8');
    const path = join(ROOT, STARTER, name);
    if (existsSync(path) && readFileSync(path, 'utf8') === made) continue;
    stale.push(`${STARTER}/${name}`);
    if (mode === '--write') writeFileSync(path, made);
  }
} finally {
  rmSync(out, { recursive: true, force: true });
}

if (broken) fail(broken);
if (mode === '--check' && stale.length) {
  fail(`${stale.join(' and ')} differ from clients/js/tico-client.ts: run node scripts/check_tico_client.mjs --write`);
}
console.log(mode === '--write' ? `wrote ${stale.join(' and ') || 'nothing: already current'}` : 'tico client: ok');
