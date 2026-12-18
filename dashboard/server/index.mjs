import { createServer } from 'node:http';
import { createHandler, loadConfig } from './app.mjs';

const cfg = loadConfig();
if (!cfg.adminToken) {
  console.warn('AEGIS_ADMIN_TOKEN is not set: nobody can sign in to the dashboard');
}

const server = createServer(createHandler(cfg));
server.headersTimeout = 15_000;
server.requestTimeout = 0; // playground streams can run up to the gateway's 120 s limit
server.listen(cfg.port, cfg.host, () => {
  const metrics = cfg.prometheusUrl ?? `${cfg.gatewayMetricsUrl} (fallback)`;
  console.log(
    `dashboard on http://${cfg.host}:${cfg.port}  gateway=${cfg.gatewayUrl}  metrics=${metrics}`,
  );
});

for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => server.close(() => process.exit(0)));
}
