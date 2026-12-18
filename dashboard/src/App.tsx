import { type FormEvent, useEffect, useState } from 'react';
import { api, type Session, UNAUTHORIZED_EVENT } from './api';
import { Keys } from './pages/Keys';
import { Overview } from './pages/Overview';
import { Playground } from './pages/Playground';

const TABS = { overview: 'Overview', keys: 'Keys', playground: 'Playground' } as const;
type Tab = keyof typeof TABS;

const tabFromHash = (): Tab => {
  const h = window.location.hash.slice(1);
  return h in TABS ? (h as Tab) : 'overview';
};

export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [tab, setTab] = useState<Tab>(tabFromHash);

  useEffect(() => {
    api<Session>('GET', 'session')
      .then(setSession)
      .catch(() => setSession({ authenticated: false, configured: true }));
    const onUnauthorized = () => setSession((s) => s && { ...s, authenticated: false });
    const onHash = () => setTab(tabFromHash());
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    window.addEventListener('hashchange', onHash);
    return () => {
      window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
      window.removeEventListener('hashchange', onHash);
    };
  }, []);

  if (!session) return null;
  if (!session.authenticated) {
    return (
      <Login
        configured={session.configured}
        onDone={() => setSession({ ...session, authenticated: true })}
      />
    );
  }

  async function logout() {
    await api('POST', 'logout').catch(() => undefined);
    setSession((s) => s && { ...s, authenticated: false });
  }

  return (
    <div className="shell">
      <header className="topbar">
        <span className="brand">AegisLLM</span>
        <nav aria-label="Sections">
          {(Object.keys(TABS) as Tab[]).map((t) => (
            <a key={t} href={`#${t}`} aria-current={t === tab ? 'page' : undefined}>
              {TABS[t]}
            </a>
          ))}
        </nav>
        <button type="button" className="ghost" onClick={logout}>
          Sign out
        </button>
      </header>
      <main>
        {tab === 'overview' && <Overview />}
        {tab === 'keys' && <Keys />}
        {tab === 'playground' && <Playground />}
      </main>
    </div>
  );
}

function Login({ configured, onDone }: { configured: boolean; onDone: () => void }) {
  const [token, setToken] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      await api('POST', 'login', { token });
      onDone();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
      setToken('');
    }
  }

  return (
    <main className="login">
      <form onSubmit={submit} className="card">
        <h1>AegisLLM console</h1>
        {configured ? (
          <>
            <label>
              Admin token
              <input
                type="password"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                autoComplete="current-password"
                autoFocus
                required
              />
            </label>
            <button type="submit" className="primary" disabled={busy}>
              Sign in
            </button>
            {error && <p className="error">{error}</p>}
            <p className="muted small">
              The token is checked by the dashboard server and is not kept in the browser.
            </p>
          </>
        ) : (
          <p className="error">
            The dashboard server has no AEGIS_ADMIN_TOKEN. Set it in .env and restart.
          </p>
        )}
      </form>
    </main>
  );
}
