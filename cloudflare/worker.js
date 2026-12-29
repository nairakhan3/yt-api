const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Authorization, X-API-Key",
  "Access-Control-Max-Age": "86400"
};

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...corsHeaders
    }
  });
}

async function sameSecret(a, b) {
  const encoder = new TextEncoder();
  const [left, right] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b))
  ]);
  const x = new Uint8Array(left);
  const y = new Uint8Array(right);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders });
    }

    if (url.pathname === "/healthz") {
      return json({
        ok: true,
        service: "SMART MUSIC API",
        gateway: "cloudflare",
        configured: Boolean(env.ORIGIN_API_URL && env.API_ACCESS_KEY)
      });
    }

    if (!url.pathname.startsWith("/api/")) {
      return json({ ok: false, error: "Not found" }, 404);
    }

    if (!env.ORIGIN_API_URL || !env.API_ACCESS_KEY) {
      return json({
        ok: false,
        error: "Gateway is not configured. Set ORIGIN_API_URL and API_ACCESS_KEY in Worker secrets."
      }, 503);
    }

    const suppliedKey = request.headers.get("x-api-key") || "";
    if (!(await sameSecret(suppliedKey, env.API_ACCESS_KEY))) {
      return json({ ok: false, error: "Invalid or missing API key" }, 401);
    }

    let origin;
    try {
      origin = new URL(env.ORIGIN_API_URL);
      if (origin.protocol !== "https:") {
        return json({ ok: false, error: "ORIGIN_API_URL must use HTTPS" }, 500);
      }
    } catch {
      return json({ ok: false, error: "ORIGIN_API_URL is not a valid URL" }, 500);
    }

    const upstreamUrl = new URL(request.url);
    upstreamUrl.protocol = origin.protocol;
    upstreamUrl.host = origin.host;
    upstreamUrl.username = origin.username;
    upstreamUrl.password = origin.password;

    const headers = new Headers(request.headers);
    headers.delete("x-api-key");
    headers.delete("host");
    headers.set("x-forwarded-host", url.host);
    headers.set("x-forwarded-proto", "https");

    try {
      const upstreamRequest = new Request(upstreamUrl.toString(), {
        method: request.method,
        headers,
        body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
        redirect: "manual"
      });
      const upstreamResponse = await fetch(upstreamRequest);
      // Preserve the upstream WebSocket object for upgrade responses.
      if (upstreamResponse.webSocket) return upstreamResponse;

      const responseHeaders = new Headers(upstreamResponse.headers);
      for (const [key, value] of Object.entries(corsHeaders)) {
        responseHeaders.set(key, value);
      }
      responseHeaders.set("Cache-Control", "no-store");
      return new Response(upstreamResponse.body, {
        status: upstreamResponse.status,
        statusText: upstreamResponse.statusText,
        headers: responseHeaders
      });
    } catch {
      return json({ ok: false, error: "Upstream API is unavailable" }, 502);
    }
  }
};
