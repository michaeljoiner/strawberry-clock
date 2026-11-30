// strawberry-stt: fallback speech-to-text for the Strawberry clock when Groq Whisper is rate-limited.
// POST /stt  header X-Strawberry-Key: <STT_SECRET>  body: 16 kHz mono WAV bytes
// -> Workers AI whisper-large-v3-turbo JSON ({text, segments: [{text, avg_logprob, no_speech_prob, ...}]})

function bad(msg, status) {
  return new Response(JSON.stringify({ error: msg }), { status, headers: { "content-type": "application/json" } });
}

function sameSecret(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

function toBase64(bytes) {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

// POST /llm  same header, body: OpenAI chat request {messages, max_tokens, temperature}
// -> {choices: [{message: {content}}], usage}
const LLM_MODEL = "@cf/openai/gpt-oss-20b";

function llmText(out) {
  if (!out) return "";
  if (typeof out === "string") return out;
  if (out.choices && out.choices[0]) {
    const m = out.choices[0].message || {};
    return m.content || out.choices[0].text || "";
  }
  if (typeof out.response === "string") return out.response;
  if (Array.isArray(out.output)) {  // Responses-style
    for (const item of out.output) {
      if (item && item.type === "message" && Array.isArray(item.content)) {
        const t = item.content.map((c) => c.text || "").join("");
        if (t) return t;
      }
    }
  }
  return "";
}

async function llm(req, env) {
  let body;
  try { body = await req.json(); } catch { return bad("bad json", 400); }
  const messages = Array.isArray(body.messages) ? body.messages.slice(-12) : null;
  if (!messages || !messages.length) return bad("no messages", 400);
  if (JSON.stringify(messages).length > 20000) return bad("too long", 413);
  const t0 = Date.now();
  let out;
  try {
    out = await env.AI.run(LLM_MODEL, {
      messages,
      max_tokens: Math.min(Number(body.max_tokens) || 300, 400),
      temperature: Number(body.temperature ?? 0.6),
      reasoning_effort: "low",
    });
  } catch (e) {
    const m = String((e && e.message) || e);
    if (/3036|4006|allocation|neurons|quota/i.test(m)) return bad("Workers AI free allocation used up (per day)", 429);
    if (/rate|limit|3040/i.test(m)) return bad("Workers AI rate limited", 429);
    return bad("ai error", 502);
  }
  const content = llmText(out);
  return new Response(JSON.stringify({ choices: [{ message: { role: "assistant", content } }], usage: out && out.usage || null, model: LLM_MODEL }), {
    headers: { "content-type": "application/json", "cache-control": "no-store", "x-llm-ms": String(Date.now() - t0) },
  });
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "GET" && url.pathname === "/health") return new Response("ok");
    if (req.method !== "POST" || (url.pathname !== "/stt" && url.pathname !== "/llm")) return bad("not found", 404);
    if (!sameSecret(req.headers.get("x-strawberry-key") || "", env.STT_SECRET || "")) return bad("forbidden", 403);
    if (url.pathname === "/llm") return llm(req, env);
    const bytes = new Uint8Array(await req.arrayBuffer());
    if (bytes.length < 1000) return bad("empty audio", 400);
    if (bytes.length > 2_000_000) return bad("too long", 413);
    const t0 = Date.now();
    let out;
    try {
      out = await env.AI.run("@cf/openai/whisper-large-v3-turbo", { audio: toBase64(bytes), language: "en" });
    } catch (e) {
      const m = String((e && e.message) || e);
      if (/3036|allocation|quota|limit/i.test(m)) return bad("quota", 429);
      return bad("ai error", 502);
    }
    return new Response(JSON.stringify(out || {}), {
      headers: { "content-type": "application/json", "cache-control": "no-store", "x-stt-ms": String(Date.now() - t0) },
    });
  },
};
