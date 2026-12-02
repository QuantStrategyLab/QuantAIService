import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { Miniflare } from 'miniflare';

execFileSync(process.execPath, ['scripts/build.mjs'], { stdio: 'inherit' });
const bundle = readFileSync(new URL('../dist/worker.mjs', import.meta.url), 'utf8');
assert.ok(bundle.includes('PersonalTaskStore'), 'dist/worker.mjs must export PersonalTaskStore DO');
assert.ok(bundle.includes('TaskService'), 'dist/worker.mjs must export TaskService');

const example = JSON.parse(readFileSync(new URL('../wrangler.example.jsonc', import.meta.url), 'utf8'));
assert.ok(example.durable_objects?.bindings?.some((b) => b.class_name === 'PersonalTaskStore'),
  'wrangler.example.jsonc must bind PersonalTaskStore');

const mf = new Miniflare({
  modules: true,
  scriptPath: 'dist/worker.mjs',
  compatibilityDate: '2026-04-01',
  compatibilityFlags: ['nodejs_compat'],
  kvNamespaces: ['OAUTH_KV'],
  durableObjects: { TASK_STORE: { className: 'PersonalTaskStore', useSQLite: true } },
  bindings: {
    PUBLIC_ORIGIN: 'https://example.workers.dev',
    ORGANIZATION: 'quant',
    PROJECT_ID: 'example-project',
    AUTH_CLIENTS: {},
    ADMISSIONS_JSON: '[]',
  },
});
try {
  const res = await mf.dispatchFetch('https://example.workers.dev/v1/tasks');
  assert.equal(res.status, 401, 'unauthenticated /v1/tasks must return 401');
  console.log('PASS QuantAIService consumer bundle exports, wrangler binding, and real workerd boot');
} finally {
  await mf.dispose();
}
