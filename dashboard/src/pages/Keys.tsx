import { type FormEvent, useState } from 'react';
import { api, type CreatedKey, type Key, type KeyUsage } from '../api';
import { Card, Empty, ErrorNote, Stat } from '../components';
import { TokenBars } from '../DailyBars';
import { fmtDate, fmtMs, fmtNum, fmtPct } from '../format';
import { useLoad } from '../hooks';

export function Keys() {
  const [showRevoked, setShowRevoked] = useState(false);
  const [selected, setSelected] = useState<Key | null>(null);
  const [created, setCreated] = useState<CreatedKey | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const list = useLoad(
    () => api<{ keys: Key[] }>('GET', `keys?include_revoked=${showRevoked}`),
    0,
    String(showRevoked),
  );

  async function revoke(k: Key) {
    if (!window.confirm(`Revoke "${k.name || k.key_prefix}"? Requests with it fail immediately.`)) {
      return;
    }
    try {
      await api('DELETE', `keys/${k.id}`);
      setActionError(null);
      if (selected?.id === k.id) setSelected(null);
      list.reload();
    } catch (e) {
      setActionError((e as Error).message);
    }
  }

  return (
    <div className="stack">
      <CreateKey
        onCreated={(k) => {
          setCreated(k);
          list.reload();
        }}
      />
      {created && <NewKeyBanner created={created} onClose={() => setCreated(null)} />}

      <Card
        title="API keys"
        actions={
          <label className="check">
            <input
              type="checkbox"
              checked={showRevoked}
              onChange={(e) => setShowRevoked(e.target.checked)}
            />
            Show revoked
          </label>
        }
      >
        <ErrorNote error={list.error ?? actionError} />
        {list.data?.keys.length ? (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Tenant</th>
                  <th>Key</th>
                  <th className="num">RPM</th>
                  <th className="num">Tokens / day</th>
                  <th>Models</th>
                  <th>Created</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {list.data.keys.map((k) => (
                  <tr key={k.id} className={selected?.id === k.id ? 'selected' : undefined}>
                    <td>
                      {k.name || <span className="muted">unnamed</span>}
                      {!k.is_active && <span className="pill state-open">revoked</span>}
                    </td>
                    <td>{k.tenant_id}</td>
                    <td>
                      <code>{k.key_prefix}…</code>
                    </td>
                    <td className="num">{fmtNum(k.rpm_limit)}</td>
                    <td className="num">{fmtNum(k.daily_token_budget)}</td>
                    <td>{k.allowed_models.length ? k.allowed_models.join(', ') : 'all'}</td>
                    <td className="nowrap">{fmtDate(k.created_at)}</td>
                    <td className="actions">
                      <button type="button" onClick={() => setSelected(k)}>
                        Usage
                      </button>
                      {k.is_active && (
                        <button type="button" className="danger" onClick={() => revoke(k)}>
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          !list.loading && <Empty>No keys yet. Create one above.</Empty>
        )}
      </Card>

      {selected && <KeyUsagePanel k={selected} onClose={() => setSelected(null)} />}
    </div>
  );
}

function CreateKey({ onCreated }: { onCreated: (k: CreatedKey) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = e.currentTarget;
    const f = new FormData(form);
    setBusy(true);
    try {
      const k = await api<CreatedKey>('POST', 'keys', {
        tenant_id: String(f.get('tenant_id')).trim(),
        name: String(f.get('name')).trim(),
        rpm_limit: Number(f.get('rpm_limit')),
        daily_token_budget: Number(f.get('daily_token_budget')),
        allowed_models: String(f.get('allowed_models'))
          .split(',')
          .map((m) => m.trim())
          .filter(Boolean),
      });
      setError(null);
      form.reset();
      onCreated(k);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card title="Create key">
      <form className="form-row" onSubmit={submit}>
        <label>
          Tenant
          <input name="tenant_id" required maxLength={128} placeholder="acme" />
        </label>
        <label>
          Name
          <input name="name" maxLength={200} placeholder="backend prod" />
        </label>
        <label>
          RPM
          <input name="rpm_limit" type="number" min={1} max={100000} defaultValue={60} required />
        </label>
        <label>
          Tokens / day
          <input name="daily_token_budget" type="number" min={1} defaultValue={200000} required />
        </label>
        <label className="grow">
          Allowed models <span className="muted">(comma-separated, empty = all)</span>
          <input name="allowed_models" placeholder="aegis-fast, aegis-smart" />
        </label>
        <button type="submit" className="primary" disabled={busy}>
          {busy ? 'Creating…' : 'Create'}
        </button>
      </form>
      <ErrorNote error={error} />
    </Card>
  );
}

function NewKeyBanner({ created, onClose }: { created: CreatedKey; onClose: () => void }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="banner" role="status">
      <p>
        <strong>Key for {created.name || created.tenant_id}.</strong> Copy it now: it is shown once.
        Only its hash is stored.
      </p>
      <div className="secret">
        <code>{created.key}</code>
        <button
          type="button"
          onClick={() =>
            navigator.clipboard.writeText(created.key).then(
              () => setCopied(true),
              () => setCopied(false),
            )
          }
        >
          {copied ? 'Copied' : 'Copy'}
        </button>
        <button type="button" onClick={onClose}>
          Done
        </button>
      </div>
    </div>
  );
}

function KeyUsagePanel({ k, onClose }: { k: Key; onClose: () => void }) {
  const days = 7;
  const usage = useLoad(() => api<KeyUsage>('GET', `keys/${k.id}/usage`), 30_000, k.id);
  const t = usage.data?.totals;
  const p95 = Math.max(0, ...(usage.data?.days ?? []).map((d) => d.p95_ms ?? 0)) || null;
  return (
    <Card
      title={`Usage: ${k.name || k.key_prefix}, last ${days} days`}
      actions={
        <button type="button" onClick={onClose}>
          Close
        </button>
      }
    >
      <ErrorNote error={usage.error} />
      {t && (
        <div className="stats">
          <Stat label="Requests" value={fmtNum(t.requests)} />
          <Stat label="Tokens" value={fmtNum(t.prompt_tokens + t.completion_tokens)} />
          <Stat
            label="Served from cache"
            value={fmtPct(t.requests ? t.cache_hits / t.requests : null)}
          />
          <Stat label="Errors" value={fmtNum(t.errors)} />
          <Stat label="Worst daily p95" value={fmtMs(p95)} />
        </div>
      )}
      {usage.data && <TokenBars days={usage.data.days} span={days} />}
    </Card>
  );
}
