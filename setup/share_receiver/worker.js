// Приёмник общей базы опыта Газик Диагноста: Cloudflare Worker + хранилище R2 (бесплатный тариф).
// POST /       - принять пакет (JSON от bridge/share.py), сохранить в R2.
// GET  /list   - список пакетов (нужен ?token=READ_TOKEN)
// GET  /get    - один пакет: ?key=...&token=READ_TOKEN
// Привязки: R2 bucket SHARES, секрет READ_TOKEN (wrangler secret put READ_TOKEN).
export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method === "POST" && url.pathname === "/") {
      const body = await req.text();
      if (body.length > 2_000_000) return new Response("too big", { status: 413 });
      let data;
      try { data = JSON.parse(body); } catch { return new Response("bad json", { status: 400 }); }
      if (data.program !== "gazik-diagnost") return new Response("bad program", { status: 400 });
      const key = `share/${new Date().toISOString().slice(0, 10)}/${crypto.randomUUID()}.json`;
      await env.SHARES.put(key, body, { httpMetadata: { contentType: "application/json" } });
      return new Response("ok");
    }
    if (req.method === "GET" && (url.pathname === "/list" || url.pathname === "/get")) {
      if (!env.READ_TOKEN || url.searchParams.get("token") !== env.READ_TOKEN)
        return new Response("forbidden", { status: 403 });
      if (url.pathname === "/list") {
        const keys = [];
        let cursor;
        do {
          const page = await env.SHARES.list({ prefix: "share/", cursor });
          keys.push(...page.objects.map(o => o.key));
          cursor = page.truncated ? page.cursor : undefined;
        } while (cursor);
        return Response.json(keys);
      }
      const obj = await env.SHARES.get(url.searchParams.get("key") || "");
      return obj ? new Response(obj.body, { headers: { "Content-Type": "application/json" } })
                 : new Response("not found", { status: 404 });
    }
    return new Response("Gazik Diagnost: приёмник общей базы опыта");
  },
};
