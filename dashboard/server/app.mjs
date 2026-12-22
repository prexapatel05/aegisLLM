// Backend-for-frontend for the AegisLLM dashboard. No runtime dependencies.
//
// Why it exists:
//  * the admin token stays on the server. The browser gets an HttpOnly session
//    cookie after typing the token once; JavaScript never holds the token.
//  * Prometheus and the gateway admin API stay on the internal network. Only this
//    server talks to them, and only through the fixed routes below (not an open proxy).
//  * it serves the built React app, so production is one container and one origin.

import { createHmac, createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { liveMetrics } from './metrics.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const COOKIE = 'aegis_session';
const MAX_BODY = 64 * 1024;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DATE = /^\d{4}-\d{2}-\d{2}$/;
// response headers from the gateway the playground is allowed to see
const PASS_HEADERS = /^(content-type|retry-after|x-request-id|x-aegis-.*|x-ratelimit-.*)$/i;

export function loadConfig(env = process.env) {
  const gatewayUrl = (env.GATEWAY_URL || 'http://127.0.0.1:8080').replace(/\/$/, '');
  return {
    host: env.HOST || '0.0.0.0',
    port: Number(env.PORT || 3001),
    gatewayUrl,
    prometheusUrl: env.PROMETHEUS_URL?.replace(/\/$/, '') || null,
    // fallback metrics source when Prometheus is unset or down (dev stack)
    gatewayMetricsUrl:
      env.GATEWAY_METRICS_URL === 'off'
        ? null
        : env.GATEWAY_METRICS_URL || `${gatewayUrl}/actuator/prometheus`,
    adminToken: env.AEGIS_ADMIN_TOKEN || '',
    // unset = random per process: sessions end when the server restarts
    sessionSecret: env.DASHBOARD_SESSION_SECRET || randomBytes(32).toString('hex'),
    sessionTtlS: Number(env.DASHBOARD_SESSION_TTL_S || 8 * 3600),
    cookieSecure: env.COOKIE_SECURE === 'true',
    staticDir: path.resolve(env.STATIC_DIR || path.join(HERE, '..', 'dist')),
  };
}

// ------------------------------------------------------------------ helpers

class HttpError extends Error {
  constructor(status, message, code = 'dashboard_error') {
    super(message);
    this.status = status;
    this.code = code;
  }
}

const SECURITY_HEADERS = {
  'x-content-type-options': 'nosniff',
  'referrer-policy': 'no-referrer',
  'x-frame-options': 'DENY',
  'content-security-policy':
    "default-src 'self'; img-src 'self' data:; style-src 'self'; frame-ancestors 'none'; base-uri 'none'",
};

function send(res, status, body, headers = {}) {
  const isJson = typeof body !== 'string' && !Buffer.isBuffer(body);
  res.writeHead(status, {
    ...SECURITY_HEADERS,
    'cache-control': 'no-store',
    ...(isJson ? { 'content-type': 'application/json' } : {}),
    ...headers,
  });
  res.end(isJson ? JSON.stringify(body) : body);
}

// same error shape as the gateway, so the UI handles both the same way
const sendError = (res, status, message, code) =>
  send(res, status, { error: { message, type: 'dashboard_error', code } });

async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY) throw new HttpError(413, 'Request body too large', 'too_large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString('utf8');
}

function parseCookies(header = '') {
  const out = {};
  for (const part of header.split(';')) {
    const i = part.indexOf('=');
    if (i > 0) out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
  }
  return out;
}

const safeEqual = (a, b) => {
  // hash first so the comparison is constant-time even for different lengths
  const ha = createHash('sha256').update(a).digest();
  const hb = createHash('sha256').update(b).digest();
  return timingSafeEqual(ha, hb);
};

// ------------------------------------------------------------------ sessions

export function sessions(cfg) {
  // the admin token is part of the key: rotating the token ends every session
  const key = `${cfg.sessionSecret}:${cfg.adminToken}`;
  const sign = (payload) => createHmac('sha256', key).update(payload).digest('base64url');
  return {
    issue(now = Date.now()) {
      const payload = `${Math.floor(now / 1000) + cfg.sessionTtlS}.${randomBytes(9).toString('base64url')}`;
      return `${payload}.${sign(payload)}`;
    },
    valid(value, now = Date.now()) {
      if (!value || !cfg.adminToken) return false;
      const i = value.lastIndexOf('.');
      if (i < 0) return false;
      const payload = value.slice(0, i);
      const exp = Number(payload.split('.')[0]);
      return exp * 1000 > now && safeEqual(value.slice(i + 1), sign(payload));
    },
    cookie(value, maxAge) {
      return [
        `${COOKIE}=${value}`,
        'Path=/',
        'HttpOnly',
        'SameSite=Strict',
        `Max-Age=${maxAge}`,
        ...(cfg.cookieSecure ? ['Secure'] : []),
      ].join('; ');
    },
  };
}

/** 10 failed logins per minute per client address, then 429. */
function loginLimiter(limit = 10, windowMs = 60_000) {
  const fails = new Map();
  return {
    blocked(ip, now = Date.now()) {
      const f = fails.get(ip);
      if (f && now > f.reset) fails.delete(ip);
      return (fails.get(ip)?.count ?? 0) >= limit;
    },
    fail(ip, now = Date.now()) {
      const f = fails.get(ip) ?? { count: 0, reset: now + windowMs };
      f.count += 1;
      fails.set(ip, f);
      if (fails.size > 10_000) fails.clear(); // bounded memory under abuse
    },
  };
}

// ------------------------------------------------------------------ static files

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.json': 'application/json',
  '.ico': 'image/x-icon',
  '.png': 'image/png',
  '.woff2': 'font/woff2',
  '.txt': 'text/plain; charset=utf-8',
};

async function serveStatic(cfg, pathname, res) {
  let rel;
  try {
    rel = decodeURIComponent(pathname).replace(/^\/+/, '');
  } catch {
    throw new HttpError(400, 'Bad path', 'bad_path');
  }
  const file = path.resolve(cfg.staticDir, rel);
  const inside = file === cfg.staticDir || file.startsWith(cfg.staticDir + path.sep);
  const candidates = inside && rel && !rel.endsWith('/') ? [file] : [];
  candidates.push(path.join(cfg.staticDir, 'index.html')); // SPA fallback
  for (const f of candidates) {
    try {
      const body = await readFile(f);
      const immutable = f.includes(`${path.sep}assets${path.sep}`); // hashed by Vite
      return send(res, 200, body, {
        'content-type': MIME[path.extname(f)] ?? 'application/octet-stream',
        'cache-control': immutable ? 'public, max-age=31536000, immutable' : 'no-cache',
      });
    } catch {
      // try the next candidate
    }
  }
  sendError(res, 404, 'Dashboard not built: run `npm run build`', 'not_built');
}

// ------------------------------------------------------------------ handler

export function createHandler(cfg, { fetchImpl = globalThis.fetch } = {}) {
  const sess = sessions(cfg);
  const limiter = loginLimiter();

  async function admin(res, method, upstreamPath, body) {
    let r;
    try {
      r = await fetchImpl(cfg.gatewayUrl + upstreamPath, {
        method,
        headers: {
          authorization: `Bearer ${cfg.adminToken}`,
          ...(body !== undefined ? { 'content-type': 'application/json' } : {}),
        },
        body,
        signal: AbortSignal.timeout(10_000),
      });
    } catch (e) {
      throw new HttpError(502, `Gateway unreachable: ${e.message}`, 'gateway_unreachable');
    }
    send(res, r.status, await r.text(), {
      'content-type': r.headers.get('content-type') ?? 'application/json',
    });
  }

  /** Chat request with the *user's* API key, streamed back unbuffered. */
  async function playground(req, res, upstreamPath, method) {
    const apiKey = req.headers['x-api-key'];
    if (typeof apiKey !== 'string' || !apiKey) {
      throw new HttpError(400, 'Paste an API key first', 'missing_api_key');
    }
    const body = method === 'POST' ? await readBody(req) : undefined;
    const ac = new AbortController();
    // client went away (Stop button, tab closed): cancel upstream, which makes
    // the gateway cancel its provider stream too
    res.on('close', () => {
      if (!res.writableEnded) ac.abort();
    });
    let r;
    try {
      r = await fetchImpl(cfg.gatewayUrl + upstreamPath, {
        method,
        headers: {
          authorization: `Bearer ${apiKey}`,
          ...(body ? { 'content-type': 'application/json' } : {}),
          ...(req.headers['x-aegis-cache'] ? { 'x-aegis-cache': req.headers['x-aegis-cache'] } : {}),
        },
        body,
        signal: ac.signal,
      });
    } catch (e) {
      throw new HttpError(502, `Gateway unreachable: ${e.message}`, 'gateway_unreachable');
    }
    const headers = { ...SECURITY_HEADERS, 'cache-control': 'no-store', 'x-accel-buffering': 'no' };
    r.headers.forEach((v, k) => {
      if (PASS_HEADERS.test(k)) headers[k] = v;
    });
    res.writeHead(r.status, headers);
    try {
      for await (const chunk of r.body ?? []) res.write(chunk);
    } catch {
      // aborted mid-stream; nothing left to send
    }
    res.end();
  }

  function query(url, allowed) {
    const out = new URLSearchParams();
    for (const name of allowed) {
      const v = url.searchParams.get(name);
      if (v == null) continue;
      if ((name === 'from' || name === 'to') && !DATE.test(v)) {
        throw new HttpError(400, `Bad '${name}' date`, 'invalid_range');
      }
      if (name === 'include_revoked' && !/^(true|false)$/.test(v)) {
        throw new HttpError(400, "Bad 'include_revoked'", 'invalid_param');
      }
      out.set(name, v);
    }
    const s = out.toString();
    return s ? `?${s}` : '';
  }

  async function route(req, res) {
    const url = new URL(req.url, 'http://dashboard');
    const { pathname } = url;
    const method = req.method ?? 'GET';

    if (pathname === '/healthz') return send(res, 200, { status: 'ok' });
    if (!pathname.startsWith('/api/')) {
      if (method !== 'GET' && method !== 'HEAD') throw new HttpError(405, 'Method not allowed');
      return serveStatic(cfg, pathname, res);
    }

    // CSRF: every API call must carry a custom header. A cross-site form cannot
    // set one, and cross-site fetch() would need a CORS preflight we never answer.
    if (req.headers['x-aegis-dashboard'] !== '1') {
      throw new HttpError(403, 'Missing X-Aegis-Dashboard header', 'csrf');
    }

    if (pathname === '/api/login' && method === 'POST') {
      if (!cfg.adminToken) {
        throw new HttpError(503, 'AEGIS_ADMIN_TOKEN is not set on the dashboard server', 'no_token');
      }
      const ip = req.socket.remoteAddress ?? 'unknown';
      if (limiter.blocked(ip)) throw new HttpError(429, 'Too many attempts, wait a minute', 'slow_down');
      let token = '';
      try {
        token = String(JSON.parse(await readBody(req)).token ?? '');
      } catch {
        throw new HttpError(400, 'Expected {"token": "..."}', 'bad_request');
      }
      if (!safeEqual(token, cfg.adminToken)) {
        limiter.fail(ip);
        throw new HttpError(401, 'Wrong admin token', 'invalid_admin_token');
      }
      return send(res, 200, { authenticated: true }, {
        'set-cookie': sess.cookie(sess.issue(), cfg.sessionTtlS),
      });
    }
    if (pathname === '/api/logout' && method === 'POST') {
      return send(res, 200, { authenticated: false }, { 'set-cookie': sess.cookie('', 0) });
    }

    // public, for the home page: only whether the gateway process answers. Liveness
    // does not touch Postgres, so visitors cannot keep a sleeping database awake.
    if (pathname === '/api/status' && method === 'GET') {
      const up = await fetchImpl(`${cfg.gatewayUrl}/actuator/health/liveness`, {
        signal: AbortSignal.timeout(3000),
      }).then(
        (r) => r.ok,
        () => false,
      );
      return send(res, 200, { gateway: up ? 'up' : 'down' });
    }

    const authed = sess.valid(parseCookies(req.headers.cookie)[COOKIE]);
    if (pathname === '/api/session' && method === 'GET') {
      return send(res, 200, { authenticated: authed, configured: Boolean(cfg.adminToken) });
    }
    if (!authed) throw new HttpError(401, 'Not signed in', 'unauthenticated');

    if (pathname === '/api/overview' && method === 'GET') {
      return send(res, 200, await liveMetrics(cfg, fetchImpl));
    }
    if (pathname === '/api/usage' && method === 'GET') {
      return admin(res, 'GET', `/admin/usage${query(url, ['from', 'to'])}`);
    }
    if (pathname === '/api/keys' && method === 'GET') {
      return admin(res, 'GET', `/admin/keys${query(url, ['include_revoked'])}`);
    }
    if (pathname === '/api/keys' && method === 'POST') {
      return admin(res, 'POST', '/admin/keys', await readBody(req));
    }
    const m = pathname.match(/^\/api\/keys\/([^/]+)(\/usage)?$/);
    if (m) {
      if (!UUID.test(m[1])) throw new HttpError(400, 'Bad key id', 'invalid_id');
      if (m[2] && method === 'GET') {
        return admin(res, 'GET', `/admin/keys/${m[1]}/usage${query(url, ['from', 'to'])}`);
      }
      if (!m[2] && method === 'DELETE') return admin(res, 'DELETE', `/admin/keys/${m[1]}`);
    }
    if (pathname === '/api/playground/models' && method === 'GET') {
      return playground(req, res, '/v1/models', 'GET');
    }
    if (pathname === '/api/playground/chat' && method === 'POST') {
      return playground(req, res, '/v1/chat/completions', 'POST');
    }
    throw new HttpError(404, 'Not found', 'not_found');
  }

  return async (req, res) => {
    try {
      await route(req, res);
    } catch (e) {
      if (res.headersSent) return res.end();
      const status = e instanceof HttpError ? e.status : 500;
      if (status === 500) console.error(e);
      sendError(res, status, status === 500 ? 'Internal error' : e.message, e.code ?? 'internal');
    }
  };
}
