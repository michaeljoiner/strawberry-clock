// strawberry-draw: makes a kid-friendly picture for the Strawberry clock with Workers AI.
// POST /draw  header X-Strawberry-Key: <DRAW_SECRET>  body {"prompt": "..."}  -> image/jpeg
// The clock already rewrites and screens the prompt; this is a second, stricter screen.

// subject first (FLUX follows early words most). No "no letters" (letter requests failed) and no
// child's age (a number in the prompt was sometimes painted into the picture).
const style = (subject) =>
  `${subject[0].toUpperCase()}${subject.slice(1)}, drawn as a children's picture-book illustration. ` +
  "Simple flat cartoon style, thick soft outlines, big friendly eyes, rounded shapes, bright cheerful colors, " +
  "one clear subject in the center, plain pastel background. Gentle, cute and happy, made for toddlers.";

// Workers AI's prompt/output filter sometimes rejects harmless prompts (8007 "NSFW", 3030 "flagged");
// the same prompt usually passes on a second try.
const FILTER = /8007|3030|nsfw|flagged/i;

const BLOCK = new RegExp(
  "\\b(blood\\w*|gore|gory|kill\\w*|murder\\w*|dead|death|die|dying|corpse|gun\\w*|rifle|pistol|weapon\\w*|knife|knives|sword|" +
  "bomb\\w*|explod\\w*|war|soldier\\w*|fight\\w*|punch\\w*|violence|violent|scary|horror|creepy|zombie\\w*|demon\\w*|devil|" +
  "skull\\w*|skeleton\\w*|ghost\\w*|witch\\w*|evil|nude|naked|nudity|sex\\w*|sexy|kiss\\w*|underwear|bikini|breast\\w*|butt|poop\\w*|pee|" +
  "drug\\w*|beer|wine|alcohol|cigarette\\w*|smok\\w*|vape|hate|nazi\\w*|terror\\w*|injur\\w*|hurt\\w*|cry\\w*|sad|angry)\\b", "i");

function bad(msg, status) {
  return new Response(JSON.stringify({ error: msg }), { status, headers: { "content-type": "application/json" } });
}

function sameSecret(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "GET" && url.pathname === "/health") return new Response("ok");
    if (req.method !== "POST" || url.pathname !== "/draw") return bad("not found", 404);
    if (!sameSecret(req.headers.get("x-strawberry-key") || "", env.DRAW_SECRET || "")) return bad("forbidden", 403);

    let body;
    try { body = await req.json(); } catch { return bad("bad json", 400); }
    const subject = String(body.prompt || "").replace(/\s+/g, " ").trim().slice(0, 200);
    if (!subject) return bad("empty prompt", 400);
    if (BLOCK.test(subject)) return bad("blocked", 422);

    const steps = Math.min(8, Math.max(1, parseInt(body.steps || 4, 10) || 4));
    const t0 = Date.now();
    let out, tries = 0;
    for (;;) {
      tries++;
      try {
        out = await env.AI.run("@cf/black-forest-labs/flux-1-schnell", { prompt: style(subject), steps });
        break;
      } catch (e) {
        const m = String(e && e.message || e);
        // 3036 / "daily free allocation" = out of free neurons for today
        if (/3036|allocation|quota|limit/i.test(m)) return bad("quota", 429);
        if (tries < 2 && FILTER.test(m)) continue;   // one retry on a filter false positive
        return bad(FILTER.test(m) ? "filtered" : "ai error", 502);
      }
    }
    if (!out || !out.image) return bad("no image", 502);
    const bin = Uint8Array.from(atob(out.image), c => c.charCodeAt(0));
    return new Response(bin, {
      headers: { "content-type": "image/jpeg", "cache-control": "no-store", "x-gen-ms": String(Date.now() - t0), "x-tries": String(tries) },
    });
  },
};
