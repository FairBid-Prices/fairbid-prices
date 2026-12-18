// FairBid slab-price proxy (v1.4.28) — Supabase Edge Function.
//
// Why this exists: graded (slab) prices come from PokeInvest, whose API
// key must never ship in the APK or the web JS. This function holds the
// key as a Supabase secret (POKEINVEST_API_KEY), caches each product's
// payload for 7 days in public.slab_price_cache (see
// supabase/slab-price-cache.sql), and serves guests and signed-in users
// alike. Deploy steps: supabase/SLAB-PRICE-DEPLOY.md.
//
// Auth model: JWT verification is OFF for this function (dashboard
// toggle — see deploy doc). The new-style publishable key
// (sb_publishable_…) is not a JWT, so verify_jwt would reject guest
// calls that carry it; turning it off is the robust option. As friction
// against casual scraping, callers must send the FairBid publishable
// key in the `apikey` header (it is public by design — it already ships
// in the app/web — so this is not a security boundary; the 24h cache is
// what protects the PokeInvest quota: at most one upstream call per
// product per day, however many clients ask).
//
// Request:  GET  /functions/v1/slab-price?product_id=517045
//           POST /functions/v1/slab-price  {"product_id": 517045}
//           header: apikey: <publishable key>
// Response: 200 {"product_id":…, "fetched_at":"…", "cached":bool,
//                "stale":bool, "data": <PokeInvest payload data>}
//           400 bad product_id · 401 missing/wrong apikey ·
//           502 upstream failed and no cached copy exists.

const POKEINVEST_BASE = "https://www.pokeinvest.io/api/prices";
// v1.4.45: 7 days (was 24h) — free quota out until Jan 1;
// stale still served on upstream error after that.
const CACHE_TTL_MS = 7 * 24 * 60 * 60 * 1000;

// Public by design (ships in app + web); used only as the apikey check.
const EXPECTED_APIKEY = "sb_publishable_0Tza-cUH_tF0fJxTN-6LFA_g8r-N98R";

const corsHeaders: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers":
    "apikey, authorization, content-type, x-client-info",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

// Service-role access to the cache table via PostgREST (no SDK import,
// so the dashboard paste stays a single self-contained file).
// SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY are auto-provided to Edge
// Functions. The service key may be a legacy JWT or a new sb_secret_…
// key: the latter belongs in `apikey` only, never in Authorization.
function serviceHeaders(extra: Record<string, string> = {}): Record<string, string> {
  const key = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ??
    Deno.env.get("SUPABASE_SECRET_KEY") ?? "";
  const headers: Record<string, string> = { apikey: key, ...extra };
  if (key.split(".").length === 3) {
    headers["Authorization"] = `Bearer ${key}`;
  }
  return headers;
}

function cacheUrl(query: string): string {
  const base = (Deno.env.get("SUPABASE_URL") ?? "").replace(/\/$/, "");
  return `${base}/rest/v1/slab_price_cache${query}`;
}

interface CacheRow {
  payload: unknown;
  fetched_at: string;
}

async function readCache(productId: number): Promise<CacheRow | null> {
  try {
    const res = await fetch(
      cacheUrl(
        `?product_id=eq.${productId}&select=payload,fetched_at&limit=1`,
      ),
      { headers: serviceHeaders() },
    );
    if (!res.ok) return null;
    const rows = await res.json().catch(() => null);
    if (Array.isArray(rows) && rows.length > 0) return rows[0] as CacheRow;
  } catch (_) {
    // Cache read failure must not break the proxy; fall through to
    // the upstream fetch.
  }
  return null;
}

async function writeCache(productId: number, payload: unknown): Promise<void> {
  try {
    await fetch(cacheUrl(""), {
      method: "POST",
      headers: serviceHeaders({
        "Content-Type": "application/json",
        Prefer: "resolution=merge-duplicates",
      }),
      body: JSON.stringify({
        product_id: productId,
        payload,
        fetched_at: new Date().toISOString(),
      }),
    });
  } catch (e) {
  }
}

async function parseProductId(req: Request): Promise<number | null> {
  const url = new URL(req.url);
  let raw: string | null = url.searchParams.get("product_id");
  if (raw == null && req.method === "POST") {
    try {
      const body = await req.json();
      if (body != null && typeof body === "object") {
        const v = (body as Record<string, unknown>)["product_id"];
        raw = v == null ? null : String(v);
      }
    } catch (_) {
      raw = null;
    }
  }
  if (raw == null || !/^\d{1,12}$/.test(raw.trim())) return null;
  const id = Number(raw.trim());
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}


// Server daily cap + per-IP limit (v1.4.53, supabase/security-limits.sql).
// Fail-open if SQL not run yet so deploy order cannot break the app.
async function rateAllowed(req: Request, scope: string, globalCap: number, ipCap: number): Promise<boolean> {
  try {
    const url = Deno.env.get("SUPABASE_URL");
    const key = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
    if (!url || !key) return true;
    const ip = (req.headers.get("x-forwarded-for") ?? "unknown").split(",")[0].trim();
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(ip));
    const ipHash = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
    const res = await fetch(`${url}/rest/v1/rpc/proxy_usage_hit`, {
      method: "POST",
      headers: { apikey: key, Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
      body: JSON.stringify({ p_scope: scope, p_ip_hash: ipHash, p_global_cap: globalCap, p_ip_cap: ipCap }),
    });
    if (!res.ok) return true;
    return (await res.json()) === true;
  } catch (_) { return true; }
}

Deno.serve(async (req: Request): Promise<Response> => {
  if (req.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: corsHeaders });
  }
  if (req.method !== "GET" && req.method !== "POST") {
    return json({ error: "method not allowed" }, 405);
  }
  if (req.headers.get("apikey") !== EXPECTED_APIKEY) {
    return json({ error: "missing or wrong apikey header" }, 401);
  }
  const productId = await parseProductId(req);
  if (productId == null) {
    return json({ error: "product_id must be a positive integer" }, 400);
  }

  const cached = await readCache(productId);
  const cachedAgeMs = cached
    ? Date.now() - Date.parse(cached.fetched_at)
    : Number.POSITIVE_INFINITY;
  if (cached && cachedAgeMs < CACHE_TTL_MS) {
    return json({
      product_id: productId,
      fetched_at: cached.fetched_at,
      cached: true,
      stale: false,
      data: cached.payload,
    });
  }

  const apiKey = Deno.env.get("POKEINVEST_API_KEY");
  if (!apiKey) {
    // Secret not set yet: serve stale cache if we have it, else a
    // clean 502 the clients render as "—".
    if (cached) {
      return json({
        product_id: productId,
        fetched_at: cached.fetched_at,
        cached: true,
        stale: true,
        data: cached.payload,
      });
    }
    return json({ error: "POKEINVEST_API_KEY secret is not set" }, 502);
  }

  if (!(await rateAllowed(req, "slab-price", 500, 200))) {
    if (cached) {
      return json({ product_id: productId, fetched_at: cached.fetched_at, cached: true, stale: true, data: cached.payload });
    }
    return json({ error: "daily slab limit reached" }, 429);
  }
  let upstream: Response;
  try {
    upstream = await fetch(`${POKEINVEST_BASE}/${productId}`, {
      headers: { "X-API-Key": apiKey, Accept: "application/json" },
    });
  } catch (_) {
    if (cached) {
      return json({
        product_id: productId,
        fetched_at: cached.fetched_at,
        cached: true,
        stale: true,
        data: cached.payload,
      });
    }
    return json({ error: "upstream fetch failed" }, 502);
  }

  if (upstream.status === 404) {
    // Unknown product: cache an empty graded set for 24h so repeat
    // lookups don't burn quota. Clients render "—".
    const empty = { graded: [], ungraded: null, population: null };
    await writeCache(productId, empty);
    return json({
      product_id: productId,
      fetched_at: new Date().toISOString(),
      cached: false,
      stale: false,
      data: empty,
    });
  }
  if (!upstream.ok) {
    if (cached) {
      return json({
        product_id: productId,
        fetched_at: cached.fetched_at,
        cached: true,
        stale: true,
        data: cached.payload,
      });
    }
    return json(
      { error: `upstream returned ${upstream.status}` },
      502,
    );
  }

  const body = await upstream.json().catch(() => null);
  if (body == null || typeof body !== "object") {
    if (cached) {
      return json({
        product_id: productId,
        fetched_at: cached.fetched_at,
        cached: true,
        stale: true,
        data: cached.payload,
      });
    }
    return json({ error: "upstream returned non-JSON" }, 502);
  }
  // PokeInvest wraps the payload in `data`; cache/serve that inner
  // object (graded/ungraded/population). Tolerate an unwrapped body.
  const data =
    "data" in body && (body as Record<string, unknown>)["data"] != null
      ? (body as Record<string, unknown>)["data"]
      : body;
  await writeCache(productId, data);
  return json({
    product_id: productId,
    fetched_at: new Date().toISOString(),
    cached: false,
    stale: false,
    data,
  });
});
