// FairBid visual-id proxy (v1.4.49) — Supabase Edge Function.
//
// Why this exists: Pro visual ID uses CardSight AI, whose API key
// must never ship in the APK. This function holds the key as a
// Supabase secret (CARDSIGHT_API_KEY) and forwards one cropped
// card-region JPEG per call. Deploy steps:
// supabase/VISUAL-ID-DEPLOY.md.
//
// Auth model mirrors slab-price: JWT verification OFF (publishable
// key is not a JWT; guests/testing must work), callers must send
// the FairBid publishable key in the `apikey` header. That key is
// public by design, so it is friction, not a security boundary —
// before public Pro launch this needs real entitlement checks
// (signed-in user + subscription) or anyone who extracts the
// publishable key can burn CardSight quota. The app-side guards
// (trigger policy, 1 call/8s, per-lot debounce, daily cap) limit
// honest-client spend; they do not stop a hostile caller.
//
// Request:  POST /functions/v1/visual-id
//           header: apikey: <publishable key>
//           header: content-type: image/jpeg
//           body: raw JPEG bytes, cropped card region, <= 300KB
//           (the app targets <= 200KB)
// Response: 200 {"detections":[{"name":…,"number":…,"set":…,
//                "release":…,"language":…,"confidence":"Low|
//                Medium|High","grade":…|null}], "detected":n,
//                "identified":n}
//           400 empty/oversize body · 401 missing/wrong apikey ·
//           503 CARDSIGHT_API_KEY secret not set (app degrades to
//           OCR-only) · 502 upstream failed.
//
// The image is forwarded and discarded — never stored or logged.

const CARDSIGHT_URL = "https://api.cardsight.ai/v1/identify/card";
const MAX_BODY_BYTES = 300 * 1024;
const UPSTREAM_TIMEOUT_MS = 10_000;

// Public by design (ships in app + web); used only as the apikey check.
const EXPECTED_APIKEY = "sb_publishable_0Tza-cUH_tF0fJxTN-6LFA_g8r-N98R";

const corsHeaders: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers":
    "apikey, authorization, content-type, x-client-info",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...corsHeaders, "Content-Type": "application/json" },
  });
}

type Obj = Record<string, unknown>;

function asObj(v: unknown): Obj {
  return v != null && typeof v === "object" && !Array.isArray(v)
    ? v as Obj
    : {};
}

function str(v: unknown): string {
  if (typeof v === "string") return v.trim();
  if (typeof v === "number") return String(v);
  return "";
}

// CardSight structured fields arrive as card.fields[] {key, value}
// (e.g. CARD_LANGUAGE -> "ja", RELEASE_CODE). Flatten for lookup.
function fieldMap(card: Obj): Record<string, string> {
  const out: Record<string, string> = {};
  const fields = card["fields"];
  if (Array.isArray(fields)) {
    for (const f of fields) {
      const o = asObj(f);
      const k = str(o["key"]).toUpperCase();
      if (k) out[k] = str(o["value"]);
    }
  }
  return out;
}

// Normalize one CardSight detection to the small shape the app
// maps against its own catalog. Field aliases tolerated because
// the upstream shape has shifted across versions (number vs
// cardNumber, releaseName vs setName vs release/set objects).
function normalizeDetection(raw: unknown): Obj | null {
  const det = asObj(raw);
  const card = asObj(det["card"]);
  const name = str(card["name"]);
  if (!name) return null; // slab-only / unidentified detection
  const fields = fieldMap(card);
  const releaseObj = asObj(card["release"]);
  const setObj = asObj(card["set"]);
  const grading = asObj(det["grading"]);
  const gradeCompany = str(asObj(grading["company"])["name"]) ||
    str(grading["company"]);
  const gradeValue = str(grading["grade"]);
  return {
    name,
    number: str(card["number"]) || str(card["cardNumber"]),
    set: str(card["setName"]) || str(setObj["name"]),
    release: str(card["releaseName"]) || str(releaseObj["name"]),
    releaseCode: fields["RELEASE_CODE"] ?? "",
    language: (str(card["language"]) ||
      fields["CARD_LANGUAGE"] || "").toLowerCase(),
    confidence: str(det["confidence"]) || "Low",
    grade: gradeCompany && gradeValue
      ? `${gradeCompany} ${gradeValue}`
      : null,
  };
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
  if (req.method !== "POST") {
    return json({ error: "method not allowed" }, 405);
  }
  if (req.headers.get("apikey") !== EXPECTED_APIKEY) {
    return json({ error: "missing or wrong apikey header" }, 401);
  }
  const apiKey = Deno.env.get("CARDSIGHT_API_KEY");
  if (!apiKey) {
    // Secret not set yet: clean 503, the app stays OCR-only.
    return json({ error: "CARDSIGHT_API_KEY secret is not set" }, 503);
  }
  const declared = Number(req.headers.get("content-length") ?? "0");
  if (declared > MAX_BODY_BYTES) {
    return json({ error: "image too large" }, 400);
  }
  const bytes = new Uint8Array(await req.arrayBuffer());
  if (bytes.length === 0 || bytes.length > MAX_BODY_BYTES) {
    return json({ error: "image body empty or too large" }, 400);
  }
  // JPEG magic only — the app always sends a cropped JPEG.
  if (bytes[0] !== 0xff || bytes[1] !== 0xd8) {
    return json({ error: "body must be a JPEG" }, 400);
  }

  if (!(await rateAllowed(req, "visual-id", 250, 80))) {
    return json({ error: "daily visual limit reached" }, 429);
  }
  const form = new FormData();
  form.append(
    "image",
    new Blob([bytes], { type: "image/jpeg" }),
    "card.jpg",
  );
  let upstream: Response;
  try {
    upstream = await fetch(CARDSIGHT_URL, {
      method: "POST",
      headers: { "X-API-Key": apiKey, Accept: "application/json" },
      body: form,
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
  } catch (_) {
    return json({ error: "upstream fetch failed" }, 502);
  }
  if (!upstream.ok) {
    // Pass the status class through without upstream body detail:
    // 429 = CardSight quota, 401 = bad secret value.
    return json(
      { error: `upstream returned ${upstream.status}` },
      upstream.status === 429 ? 429 : 502,
    );
  }
  const body = asObj(await upstream.json().catch(() => null));
  const rawDetections = Array.isArray(body["detections"])
    ? body["detections"] as unknown[]
    : [];
  const detections = rawDetections
    .map(normalizeDetection)
    .filter((d): d is Obj => d != null)
    .slice(0, 5);
  return json({
    detections,
    detected: typeof body["detectedCount"] === "number"
      ? body["detectedCount"]
      : rawDetections.length,
    identified: typeof body["identifiedCount"] === "number"
      ? body["identifiedCount"]
      : detections.length,
  });
});
