// Official openai Node SDK against a running gateway.
//   cd tests/compat/node && npm install
//   AEGIS_BASE_URL=http://localhost:8080/v1 AEGIS_KEY=ak_live_... node compat.mjs
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: process.env.AEGIS_BASE_URL ?? "http://localhost:8080/v1",
  apiKey: process.env.AEGIS_KEY,
  maxRetries: 0,
});

const resp = await client.chat.completions.create({
  model: "aegis-fast",
  messages: [{ role: "user", content: "Say hi" }],
  temperature: 0.7,
});
if (!resp.choices[0].message.content) throw new Error("empty non-stream reply");

const stream = await client.chat.completions.create({
  model: "aegis-fast",
  messages: [{ role: "user", content: "Count to five" }],
  temperature: 0.7,
  stream: true,
  stream_options: { include_usage: true },
});
let text = "";
let usage = null;
for await (const chunk of stream) {
  text += chunk.choices[0]?.delta?.content ?? "";
  if (chunk.usage) usage = chunk.usage;
}
if (!text || !usage) throw new Error(`stream incomplete: text=${text.length} usage=${usage}`);

try {
  await client.chat.completions.create({ model: "no-such-model", messages: [{ role: "user", content: "x" }] });
  throw new Error("expected NotFoundError");
} catch (e) {
  if (!(e instanceof OpenAI.NotFoundError)) throw e;
}
console.log(`node SDK ok: ${text.length} chars streamed, usage=${usage.total_tokens}`);
