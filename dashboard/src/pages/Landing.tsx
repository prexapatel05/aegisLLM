import { type ReactNode, useEffect, useState } from 'react';
import { api } from '../api';
import { Brand } from '../Brand';
import { FollowRequest } from './FollowRequest';

const REPO = 'https://github.com/prexapatel05/aegisLLM';
const CONSOLE = '#overview';

// In production the gateway answers on this same origin. The local stack serves
// the console on its own port and the gateway on 8080.
const isLocal = ['localhost', '127.0.0.1'].includes(window.location.hostname);
const GATEWAY = isLocal ? 'http://localhost:8080' : window.location.origin;

export function Landing({ signedIn }: { signedIn: boolean }) {
  return (
    <div className="landing">
      <header className="site-head">
        <Brand href="#home" />
        <nav aria-label="On this page">
          <a href="#what">What it does</a>
          <a href="#results">Test results</a>
          <a href="#start">Quick start</a>
          <a href={REPO}>GitHub</a>
        </nav>
        <a className="button" href={CONSOLE}>
          {signedIn ? 'Open console' : 'Admin sign in'}
        </a>
      </header>

      <main>
        <section className="hero">
          <div className="hero-text">
            <h1>One API in front of your AI models</h1>
            <p className="lead">
              AegisLLM is a gateway. It sits between your app and AI providers such as Groq and
              Gemini. Your app calls one address, and AegisLLM checks the key, reuses answers it
              already has, and switches provider when one fails.
            </p>
            <div className="hero-actions">
              <a className="button primary" href="#start">
                Send your first request
              </a>
              <GatewayStatus />
            </div>
          </div>
          <FollowRequest />
        </section>

        <section id="what" className="band">
          <h2>What changes for your app</h2>
          <div className="table-wrap">
            <table className="compare">
              <thead>
                <tr>
                  <th scope="col">When this happens</th>
                  <th scope="col">Calling a provider directly</th>
                  <th scope="col">Through AegisLLM</th>
                </tr>
              </thead>
              <tbody>
                <Row
                  when="The provider is down or refusing requests"
                  before="Your users see an error."
                  after="The next provider answers. The failing one is left alone until it recovers."
                />
                <Row
                  when="Your users ask the same thing again"
                  before="You wait and pay for every copy."
                  after="Repeats and close rewordings come from a cache. This covers single questions sent with a temperature of 0.2 or lower."
                />
                <Row
                  when="One user sends far too much"
                  before="They use up the quota for everyone."
                  after="Each key has its own requests per minute and daily token budget."
                />
                <Row
                  when="Someone pastes a phone or card number"
                  before="It goes to the provider as typed."
                  after={
                    <>
                      It is replaced with a tag like <code>[PHONE]</code> first. Emails, Indian phone
                      and PAN numbers, card numbers and API keys are covered.
                    </>
                  }
                />
                <Row
                  when="You want to know who used what"
                  before="You get one total for the whole account."
                  after="The console shows requests, tokens and errors for each key and provider."
                />
              </tbody>
            </table>
          </div>
        </section>

        <section id="results" className="band">
          <h2>What the tests measured</h2>
          <dl className="results">
            <Result figure="0 failed" title="of 15,299 requests, at up to 200 per second">
              The gateway itself added 2.5 ms or less to 95% of them.
            </Result>
            <Result figure="100%" title="answered in a test that broke the main provider twice">
              15,001 of 15,001 requests, through errors, slow replies and recovery.
            </Result>
            <Result figure="0 of 91" title="look-alike questions got the wrong cached answer">
              Plain similarity search got 25 of the same 91 wrong. In return, 36% of rewordings are
              answered from the cache.
            </Result>
          </dl>
          <p className="fineprint">
            Load tests ran on a laptop on 22 December 2026 against a simulated provider, so they
            measure the gateway and not Groq, Gemini or this free server.{' '}
            <a href={`${REPO}/blob/main/benchmarks/RESULTS.md`}>Method and full results</a>
          </p>
        </section>

        <section id="start" className="band">
          <h2>Quick start</h2>
          <div className="start">
            <ol>
              <li>
                <h3>Get an API key</h3>
                <p>
                  Keys start with <code>ak_live_</code>. The person who runs this gateway creates them
                  in the <a href={CONSOLE}>console</a>, so ask them for one.
                </p>
              </li>
              <li>
                <h3>Change two settings</h3>
                <p>
                  AegisLLM speaks the same format as OpenAI’s API. If your app already uses an OpenAI
                  library, set the base URL and the key. The rest of your code stays the same.
                </p>
              </li>
              <li>
                <h3>Pick a model name</h3>
                <dl className="models">
                  <div>
                    <dt>
                      <code>aegis-fast</code>
                    </dt>
                    <dd>small model, quick replies</dd>
                  </div>
                  <div>
                    <dt>
                      <code>aegis-smart</code>
                    </dt>
                    <dd>larger model, harder questions</dd>
                  </div>
                  <div>
                    <dt>
                      <code>aegis-auto</code>
                    </dt>
                    <dd>picks one from the prompt length</dd>
                  </div>
                </dl>
              </li>
            </ol>
            <Snippets />
          </div>
        </section>
      </main>

      <footer className="site-foot">
        <p>
          Built with Python and FastAPI, Redis, PostgreSQL with pgvector, and React. The source code
          is public.
        </p>
        <nav aria-label="Links">
          <a href={REPO}>Source code</a>
          <a href={`${GATEWAY}/docs`}>API reference</a>
          <a href={CONSOLE}>Console</a>
        </nav>
      </footer>
    </div>
  );
}

function Row({ when, before, after }: { when: string; before: string; after: ReactNode }) {
  return (
    <tr>
      <th scope="row">{when}</th>
      <td data-label="Directly">{before}</td>
      <td data-label="Through AegisLLM">{after}</td>
    </tr>
  );
}

function Result({
  figure,
  title,
  children,
}: {
  figure: string;
  title: string;
  children: ReactNode;
}) {
  return (
    <div>
      <dt>
        <strong>{figure}</strong> {title}
      </dt>
      <dd>{children}</dd>
    </div>
  );
}

function GatewayStatus() {
  const [up, setUp] = useState<boolean | null>(null);
  useEffect(() => {
    api<{ gateway: 'up' | 'down' }>('GET', 'status')
      .then((s) => setUp(s.gateway === 'up'))
      .catch(() => setUp(false));
  }, []);
  return (
    <p className="gateway-status" role="status">
      {up !== null && (
        <>
          <span className={up ? 'dot ok' : 'dot bad'} />
          {up ? 'This gateway is online' : 'This gateway is not answering right now'}
        </>
      )}
    </p>
  );
}

const BODY = `{"model": "aegis-fast", "temperature": 0,
       "messages": [{"role": "user", "content": "What is an LLM gateway?"}]}`;

const SNIPPETS = {
  Python: `from openai import OpenAI

client = OpenAI(
    base_url="${GATEWAY}/v1",
    api_key="ak_live_...",
)

reply = client.chat.completions.create(
    model="aegis-fast",
    temperature=0,
    messages=[{"role": "user", "content": "What is an LLM gateway?"}],
)
print(reply.choices[0].message.content)`,
  'Node.js': `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${GATEWAY}/v1",
  apiKey: "ak_live_...",
});

const reply = await client.chat.completions.create({
  model: "aegis-fast",
  temperature: 0,
  messages: [{ role: "user", content: "What is an LLM gateway?" }],
});
console.log(reply.choices[0].message.content);`,
  curl: `curl -i ${GATEWAY}/v1/chat/completions \\
  -H "Authorization: Bearer ak_live_..." \\
  -H "Content-Type: application/json" \\
  -d '${BODY}'`,
} as const;

function Snippets() {
  const [lang, setLang] = useState<keyof typeof SNIPPETS>('Python');
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(SNIPPETS[lang]);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // clipboard blocked: the text can still be selected
    }
  }

  return (
    <div className="snippets">
      <div className="snippets-head">
        <div className="segmented" role="group" aria-label="Language">
          {(Object.keys(SNIPPETS) as (keyof typeof SNIPPETS)[]).map((l) => (
            <button key={l} type="button" aria-pressed={l === lang} onClick={() => setLang(l)}>
              {l}
            </button>
          ))}
        </div>
        <button type="button" className="ghost" onClick={copy}>
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre tabIndex={0}>
        <code>{SNIPPETS[lang]}</code>
      </pre>
      <p>
        Send it twice. The second reply carries the header <code>x-aegis-cache: HIT-EXACT</code>,
        because it came from the cache.
      </p>
    </div>
  );
}
