import { useState } from 'react';

// The path one request takes, for five situations. An illustration: nothing is
// sent. Stop order and header names match src/aegis_gateway/chat.py.

type State = 'pass' | 'answer' | 'fail' | 'skip';
interface Step {
  state: State;
  text: string;
}
interface Scenario {
  label: string;
  steps: [limits: Step, mask: Step, cache: Step, first: Step, second: Step];
  reply: [name: string, value: string][];
}

const STOPS = ['Key and limits', 'Private data', 'Cache', 'Groq', 'Gemini'];
const skip = (text = 'Not needed'): Step => ({ state: 'skip', text });
const ALLOWED: Step = { state: 'pass', text: 'Key is valid and under its limits' };
const MASKED: Step = { state: 'pass', text: 'Emails, phone and card numbers are hidden' };

const SCENARIOS: [Scenario, ...Scenario[]] = [
  {
    label: 'New question',
    steps: [
      ALLOWED,
      MASKED,
      { state: 'pass', text: 'Not asked before, so there is nothing to reuse' },
      { state: 'answer', text: 'Writes the answer, which is saved for next time' },
      skip(),
    ],
    reply: [
      ['status', '200'],
      ['x-aegis-cache', 'MISS'],
      ['x-aegis-provider', 'groq'],
    ],
  },
  {
    label: 'Asked again',
    steps: [
      ALLOWED,
      MASKED,
      { state: 'answer', text: 'Same question, so the saved answer goes back' },
      skip(),
      skip(),
    ],
    reply: [
      ['status', '200'],
      ['x-aegis-cache', 'HIT-EXACT'],
    ],
  },
  {
    label: 'Reworded',
    steps: [
      ALLOWED,
      MASKED,
      { state: 'answer', text: 'Same meaning, and a word check rules out a look-alike' },
      skip(),
      skip(),
    ],
    reply: [
      ['status', '200'],
      ['x-aegis-cache', 'HIT-SEMANTIC'],
    ],
  },
  {
    label: 'Groq is down',
    steps: [
      ALLOWED,
      MASKED,
      { state: 'pass', text: 'Not asked before, so there is nothing to reuse' },
      { state: 'fail', text: 'Fails before sending a word' },
      { state: 'answer', text: 'Takes over and writes the answer' },
    ],
    reply: [
      ['status', '200'],
      ['x-aegis-cache', 'MISS'],
      ['x-aegis-provider', 'gemini'],
    ],
  },
  {
    label: 'Over the limit',
    steps: [
      { state: 'fail', text: 'Too many requests this minute, so it stops here' },
      skip('Not reached'),
      skip('Not reached'),
      skip('Not reached'),
      skip('Not reached'),
    ],
    reply: [
      ['status', '429'],
      ['retry-after', '12'],
    ],
  },
];

const STATE_WORD: Record<State, string> = {
  pass: 'Passed',
  answer: 'Answered here',
  fail: 'Stopped here',
  skip: 'Skipped',
};

export function FollowRequest() {
  const [i, setI] = useState(0);
  const s = SCENARIOS[i] ?? SCENARIOS[0];
  return (
    <section className="follow" aria-labelledby="follow-title">
      <h2 id="follow-title">Follow a request</h2>
      <div className="follow-tabs" role="group" aria-label="Situation">
        {SCENARIOS.map((x, n) => (
          <button key={x.label} type="button" aria-pressed={n === i} onClick={() => setI(n)}>
            {x.label}
          </button>
        ))}
      </div>
      {/* the key restarts the short reveal when the situation changes */}
      <ol className="stops" key={i} aria-live="polite">
        {s.steps.map((step, n) => (
          <li key={STOPS[n]} className={`stop ${step.state}`}>
            <span className="stop-dot" aria-hidden="true" />
            <div>
              <strong>{STOPS[n]}</strong>
              <span className="sr-only">. {STATE_WORD[step.state]}.</span>
              <p>{step.text}</p>
            </div>
          </li>
        ))}
      </ol>
      <div className="reply">
        <p>What your app gets back</p>
        <code>
          {s.reply.map(([k, v]) => (
            <span key={k}>
              {k}: <b>{v}</b>
            </span>
          ))}
        </code>
      </div>
      <p className="fineprint">An example, not live traffic.</p>
    </section>
  );
}
