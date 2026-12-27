// The door. Style sheets, scripts and the simulation are files that Cloudflare serves by
// itself (see _routes.json). Everything else goes to the market, which is one Durable Object.
export default {
  async fetch(request, env) {
    const res = await env.MARKET.getByName(env.ROOM).fetch(request);
    if (env.LISTED === "1") return res;
    const quiet = new Response(res.body, res);
    quiet.headers.set("X-Robots-Tag", "noindex, nofollow");
    return quiet;
  },
};
