import { type FormEvent, useRef, useState } from 'react';
import { playgroundFetch } from '../api';
import { Card, ErrorNote, Stat } from '../components';
import { fmtMs } from '../format';

const MODELS = ['aegis-fast', 'aegis-smart', 'aegis-auto'];
const SHOWN_HEADERS = [
  'x-aegis-cache',
  'x-aegis-provider',
  'x-request-id',
  'x-ratelimit-remaining',
  'x-ratelimit-remaining-tokens',
  'retry-after',
];

interface Result {
  status: number;
  headers: Record<string, string>;
  ttftMs: number | null;
  totalMs: number | null;
  usage: { prompt_tokens: number; completion_tokens: number } | null;
}

/** Reads an OpenAI-style SSE body, calling onEvent for each JSON payload. */
async function readSse(body: ReadableStream<Uint8Array>, onEvent: (data: any) => void) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const block = buf.slice(0, i);
      buf = buf.slice(i + 2);
      for (const line of block.split('\n')) {
        if (!line.startsWith('data:')) continue;
        const data = line.slice(5).trim();
        if (data && data !== '[DONE]') onEvent(JSON.parse(data));
      }
    }
  }
}

export function Playground() {
  // the key lives only in this component's memory: never stored, never logged
  const [apiKey, setApiKey] = useState('');
  const [output, setOutput] = useState('');
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const abort = useRef<AbortController | null>(null);

  async function send(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const stream = f.get('stream') === 'on';
    const ac = new AbortController();
    abort.current = ac;
    setRunning(true);
    setOutput('');
    setError(null);
    setResult(null);
    const t0 = performance.now();
    let ttft: number | null = null;
    let usage: Result['usage'] = null;
    try {
      const r = await playgroundFetch('chat', apiKey.trim(), {
        signal: ac.signal,
        bypassCache: f.get('bypass') === 'on',
        body: {
          model: f.get('model'),
          messages: [{ role: 'user', content: String(f.get('prompt')) }],
          temperature: Number(f.get('temperature')),
          max_tokens: Number(f.get('max_tokens')),
          stream,
          ...(stream ? { stream_options: { include_usage: true } } : {}),
        },
      });
      const headers: Record<string, string> = {};
      for (const h of SHOWN_HEADERS) {
        const v = r.headers.get(h);
        if (v) headers[h] = v;
      }
      setResult({ status: r.status, headers, ttftMs: null, totalMs: null, usage: null });
      const isSse = r.headers.get('content-type')?.includes('text/event-stream');
      if (!r.ok || !isSse) {
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data?.error?.message ?? `HTTP ${r.status}`);
        ttft = performance.now() - t0;
        setOutput(data.choices?.[0]?.message?.content ?? '');
        usage = data.usage ?? null;
      } else if (r.body) {
        await readSse(r.body, (ev) => {
          if (ev.error) throw new Error(`Stream ended with an error: ${ev.error.message}`);
          const delta = ev.choices?.[0]?.delta?.content;
          if (delta) {
            ttft ??= performance.now() - t0;
            setOutput((o) => o + delta);
          }
          if (ev.usage) usage = ev.usage;
        });
      }
      const total = performance.now() - t0;
      setResult((res) => res && { ...res, ttftMs: ttft, totalMs: total, usage });
    } catch (err) {
      if ((err as Error).name !== 'AbortError') setError((err as Error).message);
    } finally {
      setRunning(false);
      abort.current = null;
    }
  }

  return (
    <div className="stack">
      <Card title="Playground">
        <p className="muted small">
          Sends a real request through the gateway with the key you paste, so you can see
          caching, failover and rate limits from the client side. The key is kept in memory
          only.
        </p>
        <form className="playground" onSubmit={send}>
          <label className="grow">
            API key
            <input
              type="password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="ak_live_…"
              autoComplete="off"
              required
            />
          </label>
          <div className="form-row">
            <label>
              Model
              <select name="model" defaultValue="aegis-fast">
                {MODELS.map((m) => (
                  <option key={m}>{m}</option>
                ))}
              </select>
            </label>
            <label>
              Temperature
              <input name="temperature" type="number" min={0} max={2} step={0.1} defaultValue={0} />
            </label>
            <label>
              Max tokens
              <input name="max_tokens" type="number" min={1} max={8192} defaultValue={2048} />
            </label>
            <label className="check">
              <input name="stream" type="checkbox" defaultChecked /> Stream
            </label>
            <label className="check">
              <input name="bypass" type="checkbox" /> Bypass cache
            </label>
          </div>
          <label className="grow">
            Prompt
            <textarea
              name="prompt"
              rows={3}
              required
              defaultValue="In one sentence, what does an LLM gateway do?"
            />
          </label>
          <div className="form-row">
            <button type="submit" className="primary" disabled={running || !apiKey.trim()}>
              {running ? 'Running…' : 'Send'}
            </button>
            {running && (
              <button type="button" onClick={() => abort.current?.abort()}>
                Stop
              </button>
            )}
          </div>
        </form>
      </Card>

      {(result || error || output) && (
        <Card title="Response">
          <ErrorNote error={error} />
          {result && (
            <div className="stats">
              <Stat label="Status" value={String(result.status)} />
              <Stat label="Cache" value={result.headers['x-aegis-cache'] ?? '—'} />
              <Stat label="Provider" value={result.headers['x-aegis-provider'] ?? '—'} />
              <Stat label="First token" value={fmtMs(result.ttftMs)} hint="Measured in the browser" />
              <Stat label="Total" value={fmtMs(result.totalMs)} />
              <Stat
                label="Tokens"
                value={
                  result.usage
                    ? `${result.usage.prompt_tokens} + ${result.usage.completion_tokens}`
                    : '—'
                }
                hint="prompt + completion"
              />
            </div>
          )}
          {output && <pre className="output">{output}</pre>}
          {result && Object.keys(result.headers).length > 0 && (
            <dl className="headers">
              {Object.entries(result.headers).map(([k, v]) => (
                <div key={k}>
                  <dt>{k}</dt>
                  <dd>
                    <code>{v}</code>
                  </dd>
                </div>
              ))}
            </dl>
          )}
        </Card>
      )}
    </div>
  );
}
