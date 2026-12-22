// Public challenge and ingress only. The bearer-gated inbox holds untrusted
// deliveries until Merchant verifies the original bytes with eBay's public key.
const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const headers = { "cache-control": "no-store" };
const empty = (status) => new Response(null, { status, headers });
const json = (value) => Response.json(value, { headers });

async function digest(value) {
  const hash = await crypto.subtle.digest("SHA-256", encoder.encode(value));
  return Array.from(new Uint8Array(hash), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function readBounded(request) {
  if (!request.body || Number(request.headers.get("content-length")) > 16384) return null;
  const bytes = new Uint8Array(16384);
  let n = 0;
  for await (const chunk of request.body) {
    if (n + chunk.length > bytes.length) return null;
    bytes.set(chunk, n);
    n += chunk.length;
  }
  return decoder.decode(bytes.subarray(0, n));
}

async function delivery(request) {
  const signature = request.headers.get("x-ebay-signature");
  if (!signature || signature.length > 2048) return empty(412);
  let raw;
  try {
    const sig = JSON.parse(atob(signature));
    if (sig?.alg?.toLowerCase() !== "ecdsa" || !/^[a-zA-Z0-9_-]{1,128}$/.test(sig.kid || "") ||
        typeof sig.signature !== "string" || !atob(sig.signature)) return empty(412);
    raw = await readBounded(request);
    if (raw === null) return empty(413);
    const { metadata, notification } = JSON.parse(raw);
    if (metadata?.topic !== "MARKETPLACE_ACCOUNT_DELETION" ||
        typeof notification?.notificationId !== "string" || !notification.notificationId ||
        !["userId", "username", "eiasToken"].some((k) => typeof notification.data?.[k] === "string" &&
          notification.data[k].length > 0)) return empty(400);
  } catch {
    return empty(400);
  }
  return { id: await digest(signature + "\n" + raw), raw, signature };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!env.ENDPOINT || !env.VERIFICATION_TOKEN || !env.INBOX_SECRET) return empty(503);
    const endpoint = new URL(env.ENDPOINT);
    if (url.origin !== endpoint.origin) return empty(404);
    const inbox = () => env.INBOX.get(env.INBOX.idFromName("merchant"));
    if (url.pathname === endpoint.pathname) {
      if (request.method === "GET") {
        const codes = url.searchParams.getAll("challenge_code");
        if (codes.length !== 1 || !codes[0] || codes[0].length > 1024) return empty(400);
        const challengeResponse = await digest(codes[0] + env.VERIFICATION_TOKEN + env.ENDPOINT);
        return json({ challengeResponse });
      }
      if (request.method !== "POST") return empty(405);
      const entry = await delivery(request);
      if (entry instanceof Response) return entry;
      return inbox().fetch("https://internal/enqueue", { method: "POST", body: JSON.stringify(entry) });
    }
    if (url.pathname !== "/pending") return empty(404);
    const given = encoder.encode(request.headers.get("authorization") || "");
    const expected = encoder.encode("Bearer " + env.INBOX_SECRET);
    if (given.length !== expected.length || !crypto.subtle.timingSafeEqual(given, expected)) return empty(401);
    if (request.method === "GET") return inbox().fetch("https://internal/list");
    if (request.method !== "DELETE") return empty(405);
    const ids = url.searchParams.getAll("id");
    if (!ids.length || ids.length > 100 || ids.some((id) => !/^[a-f0-9]{64}$/.test(id))) return empty(400);
    return inbox().fetch("https://internal/ack", { method: "POST", body: JSON.stringify(ids) });
  },
};

export class Inbox {
  constructor(state) {
    this.sql = state.storage.sql;
    this.sql.exec("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, raw TEXT, signature TEXT)");
  }

  async fetch(request) {
    switch (new URL(request.url).pathname) {
      case "/enqueue": {
        const { id, raw, signature } = await request.json();
        // The Durable Object output gate delays the 202 until this write commits.
        this.sql.exec("INSERT OR IGNORE INTO pending VALUES (?, ?, ?)", id, raw, signature);
        return empty(202);
      }
      case "/list":
        return json(this.sql.exec("SELECT * FROM pending ORDER BY rowid LIMIT 100").toArray());
      case "/ack": {
        const ids = await request.json();
        this.sql.exec("DELETE FROM pending WHERE id IN (" + ids.map(() => "?").join(",") + ")", ...ids);
        return empty(204);
      }
      default:
        return empty(404);
    }
  }
}
