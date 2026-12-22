import { type FormEvent, useEffect, useState } from 'react';
import { api, type Session, UNAUTHORIZED_EVENT } from './api';
import { Brand } from './Brand';
import { Keys } from './pages/Keys';
import { Landing } from './pages/Landing';
import { Overview } from './pages/Overview';
import { Playground } from './pages/Playground';

const TABS = { overview: 'Overview', keys: 'Keys', playground: 'Playground' } as const;
type Tab = keyof typeof TABS;

/**
 * The home page is public; the tabs need a session. Any other hash (#start, #results)
 * is a place on the home page. Behind the /console/ prefix the console comes first,
 * so existing bookmarks keep working.
 */
function currentPage(): Tab | 'home' {
  const h = window.location.hash.slice(1);
  if (h in TABS) return h as Tab;
  return !h && window.location.pathname.endsWith('/console/') ? 'overview' : 'home';
}

export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [page, setPage] = useState(currentPage);

  useEffect(() => {
    api<Session>('GET', 'session')
      .then(setSession)
      .catch(() => setSession({ authenticated: false, configured: true }));
    const onUnauthorized = () => setSession((s) => s && { ...s, authenticated: false });
    const onHash = () => setPage(currentPage());
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    window.addEventListener('hashchange', onHash);
    return () => {
      window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
      window.removeEventListener('hashchange', onHash);
    };
  }, []);

  useEffect(() => {
    document.title =
      page === 'home' ? 'AegisLLM: one API in front of your AI models' : `${TABS[page]} · AegisLLM`;
    // a link to a home page section arrives before that section is rendered
    const target = page === 'home' ? document.getElementById(window.location.hash.slice(1)) : null;
    if (target) target.scrollIntoView();
    else window.scrollTo(0, 0);
  }, [page]);

  if (page === 'home') return <Landing signedIn={session?.authenticated ?? false} />;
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
    window.location.hash = 'home';
  }

  return (
    <div className="shell">
      <header className="topbar">
        <Brand href="#home" />
        <nav aria-label="Sections">
          {(Object.keys(TABS) as Tab[]).map((t) => (
            <a key={t} href={`#${t}`} aria-current={t === page ? 'page' : undefined}>
              {TABS[t]}
            </a>
          ))}
        </nav>
        <button type="button" className="ghost" onClick={logout}>
          Sign out
        </button>
      </header>
      <main>
        {page === 'overview' && <Overview />}
        {page === 'keys' && <Keys />}
        {page === 'playground' && <Playground />}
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
    <div className="login">
      <header className="site-head">
        <Brand href="#home" />
      </header>
      <main>
        <div className="login-text">
          <h1>Admin console</h1>
          <p className="lead">
            For the person who runs this gateway: watch its health, create and revoke API keys, and
            try requests in the playground.
          </p>
          <p>
            Just visiting? <a href="#home">See what AegisLLM does</a>. You don’t need an account for
            that.
          </p>
        </div>
        <form onSubmit={submit} className="card">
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
              {error && (
                <p className="error" role="alert">
                  {error}
                </p>
              )}
              <button type="submit" className="primary" disabled={busy}>
                Sign in
              </button>
              <p className="muted small">
                This is the <code>AEGIS_ADMIN_TOKEN</code> set on the server, not an API key. It is
                checked there and not kept in your browser.
              </p>
            </>
          ) : (
            <p className="error">
              The dashboard server has no AEGIS_ADMIN_TOKEN. Set it in .env and restart.
            </p>
          )}
        </form>
      </main>
    </div>
  );
}
