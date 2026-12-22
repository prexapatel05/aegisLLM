import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { after, before, describe, test } from 'node:test';
import { createHandler, loadConfig, sessions } from './app.mjs';
import { bucketQuantile, parsePromText } from './metrics.mjs';

const TOKEN = 'admin-secret-token';
const KEY_ID = '0b9f3c4e-1d2a-4b5c-8d9e-0f1a2b3c4d5e';
const H = { 'x-aegis-dashboard': '1' };

let base;
let server;
const upstream = []; // requests the fake gateway received

function fakeFetch(url, init = {}) {
  upstream.push({ url, init });
  if (url.includes('/api/v1/query')) return Promise.reject(new Error('down'));
  if (url.endsWith('/actuator/prometheus')) {
    return Promise.resolve(
      new Response(
        [
          'aegis_request_seconds_count{provider="p",model="m",cache="MISS",status="200"} 3',
          'aegis_request_seconds_count{provider="p",model="m",cache="MISS",status="502"} 1',
          'aegis_cache_results_total{result="HIT-EXACT"} 1',
          'aegis_cache_results_total{result="MISS"} 3',
          'aegis_breaker_state{provider="p"} 2',
        ].join('\n'),
      ),
    );
  }
  if (url.endsWith('/v1/chat/completions')) {
    return Promise.resolve(
      new Response('data: {"x":1}\n\ndata: [DONE]\n\n', {
        headers: {
          'content-type': 'text/event-stream',
          'x-aegis-cache': 'MISS',
          'set-cookie': 'leak=1',
        },
      }),
    );
  }
  return Promise.resolve(
    new Response(JSON.stringify({ ok: true, path: new URL(url).pathname }), {
      status: init.method === 'POST' ? 201 : 200,
      headers: { 'content-type': 'application/json' },
    }),
  );
}

before(async () => {
  const staticDir = await mkdtemp(path.join(tmpdir(), 'aegis-dash-'));
  await mkdir(path.join(staticDir, 'assets'));
  await writeFile(path.join(staticDir, 'index.html'), '<!doctype html><title>x</title>');
  await writeFile(path.join(staticDir, 'assets', 'app-abc.js'), 'console.log(1)');
  const cfg = loadConfig({
    AEGIS_ADMIN_TOKEN: TOKEN,
    GATEWAY_URL: 'http://gw',
    PROMETHEUS_URL: 'http://prom',
    STATIC_DIR: staticDir,
  });
  server = createServer(createHandler(cfg, { fetchImpl: fakeFetch }));
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  base = `http://127.0.0.1:${server.address().port}`;
});
after(() => server.close());

async function login(token = TOKEN) {
  const r = await fetch(`${base}/api/login`, {
    method: 'POST',
    headers: { ...H, 'content-type': 'application/json' },
    body: JSON.stringify({ token }),
  });
  const cookie = r.headers.get('set-cookie')?.split(';')[0];
  return { r, cookie };
}

describe('auth', () => {
  test('api needs a session', async () => {
    const r = await fetch(`${base}/api/keys`, { headers: H });
    assert.equal(r.status, 401);
    assert.equal((await r.json()).error.code, 'unauthenticated');
  });

  test('api needs the CSRF header, even when signed in', async () => {
    const { cookie } = await login();
    const r = await fetch(`${base}/api/keys`, { headers: { cookie } });
    assert.equal(r.status, 403);
  });

  test('wrong token is rejected, right token sets a hardened cookie', async () => {
    assert.equal((await login('nope')).r.status, 401);
    const { r } = await login();
    assert.equal(r.status, 200);
    const setCookie = r.headers.get('set-cookie');
    assert.match(setCookie, /HttpOnly/);
    assert.match(setCookie, /SameSite=Strict/);
    assert.ok(!setCookie.includes(TOKEN));
  });

  test('sessions expire and cannot be forged', () => {
    const cfg = { sessionSecret: 's', adminToken: 't', sessionTtlS: 60, cookieSecure: false };
    const s = sessions(cfg);
    const v = s.issue(0);
    assert.ok(s.valid(v, 1000));
    assert.ok(!s.valid(v, 61_000)); // expired
    assert.ok(!s.valid(v.replace(/^\d+/, '99999999999'), 1000)); // tampered expiry
    assert.ok(!sessions({ ...cfg, adminToken: 'rotated' }).valid(v, 1000)); // token rotated
  });
});

describe('public status', () => {
  test('works signed out and tells nothing but up or down', async () => {
    upstream.length = 0;
    const r = await fetch(`${base}/api/status`, { headers: H });
    assert.equal(r.status, 200);
    assert.deepEqual(await r.json(), { gateway: 'up' });
    assert.equal(upstream[0].url, 'http://gw/actuator/health/liveness');
    assert.equal(upstream[0].init.headers, undefined); // no admin token
  });
});

describe('proxy', () => {
  test('admin calls carry the admin token upstream, never to the browser', async () => {
    const { cookie } = await login();
    upstream.length = 0;
    const r = await fetch(`${base}/api/keys?include_revoked=true`, { headers: { ...H, cookie } });
    assert.equal(r.status, 200);
    assert.equal((await r.json()).path, '/admin/keys');
    assert.equal(upstream[0].url, 'http://gw/admin/keys?include_revoked=true');
    assert.equal(upstream[0].init.headers.authorization, `Bearer ${TOKEN}`);
  });

  test('ids and query params are validated before reaching the gateway', async () => {
    const { cookie } = await login();
    upstream.length = 0;
    const bad = await fetch(`${base}/api/keys/..%2F..%2Fx/usage`, { headers: { ...H, cookie } });
    assert.equal(bad.status, 400);
    const badDate = await fetch(`${base}/api/usage?from=yesterday`, { headers: { ...H, cookie } });
    assert.equal(badDate.status, 400);
    assert.equal(upstream.length, 0);
    const ok = await fetch(`${base}/api/keys/${KEY_ID}`, {
      method: 'DELETE',
      headers: { ...H, cookie },
    });
    assert.equal(ok.status, 200);
    assert.equal(upstream[0].url, `http://gw/admin/keys/${KEY_ID}`);
  });

  test('playground uses the pasted key and passes only safe headers', async () => {
    const { cookie } = await login();
    upstream.length = 0;
    const r = await fetch(`${base}/api/playground/chat`, {
      method: 'POST',
      headers: { ...H, cookie, 'x-api-key': 'ak_live_user', 'content-type': 'application/json' },
      body: JSON.stringify({ model: 'aegis-fast', messages: [], stream: true }),
    });
    assert.equal(r.status, 200);
    assert.equal(r.headers.get('x-aegis-cache'), 'MISS');
    assert.equal(r.headers.get('set-cookie'), null);
    assert.match(await r.text(), /\[DONE\]/);
    assert.equal(upstream[0].init.headers.authorization, 'Bearer ak_live_user');
  });

  test('overview falls back to gateway metrics when Prometheus is down', async () => {
    const { cookie } = await login();
    const body = await (await fetch(`${base}/api/overview`, { headers: { ...H, cookie } })).json();
    assert.equal(body.source, 'gateway');
    assert.equal(body.stats.success_rate, 0.75);
    assert.equal(body.stats.cache_hit_rate, 0.25);
    assert.deepEqual(body.breakers, [{ provider: 'p', state: 'open' }]);
  });
});

describe('static', () => {
  test('serves the app, SPA fallback, no traversal', async () => {
    const index = await fetch(`${base}/`);
    assert.equal(index.status, 200);
    assert.match(index.headers.get('content-security-policy'), /default-src 'self'/);
    const asset = await fetch(`${base}/assets/app-abc.js`);
    assert.match(asset.headers.get('cache-control'), /immutable/);
    const traversal = await fetch(`${base}/..%2F..%2Fpackage.json`);
    assert.match(await traversal.text(), /<title>x<\/title>/); // index, not the file
  });
});

describe('metrics parsing', () => {
  test('parses labels and computes histogram quantiles like Prometheus', () => {
    const samples = parsePromText(
      [
        '# HELP x',
        'h_bucket{le="0.1",a="1"} 50',
        'h_bucket{le="0.1",a="2"} 40',
        'h_bucket{le="0.2",a="1"} 100',
        'h_bucket{le="0.2",a="2"} 100',
        'h_bucket{le="+Inf",a="1"} 100',
        'h_bucket{le="+Inf",a="2"} 100',
      ].join('\n'),
    );
    assert.equal(samples.length, 6);
    assert.deepEqual(samples[0].labels, { le: '0.1', a: '1' });
    // 200 total; rank 100 lands in (0.1, 0.2] after 90: 0.1 + 0.1 * 10/110
    assert.ok(Math.abs(bucketQuantile(0.5, samples, 'h') - (0.1 + 0.1 * (10 / 110))) < 1e-9);
    assert.equal(bucketQuantile(0.5, [], 'h'), null);
  });
});
