// Vercel serverless proxy for the Main-sim result.
//
// The browser calls this same-origin endpoint (no secrets in client code). This
// function forwards to the thin API on your own server, injecting the bearer
// token from Vercel env vars so the token stays server-side.
//
// Configure in the Vercel project (Settings → Environment Variables):
//   RESULTS_API_URL    e.g. https://data.yourdomain.com   (your server's HTTPS API)
//   RESULTS_API_TOKEN  the same secret as API_TOKEN on the server

export default async function handler(req, res) {
  const base = process.env.RESULTS_API_URL;
  const token = process.env.RESULTS_API_TOKEN;

  if (!base || !token) {
    res.status(500).json({ error: "RESULTS_API_URL / RESULTS_API_TOKEN not set" });
    return;
  }

  try {
    const upstream = await fetch(`${base.replace(/\/$/, "")}/result`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    const body = await upstream.text();
    // Cache at the edge for a minute — the sim only refreshes once a day.
    res.setHeader("Content-Type", "application/json");
    res.setHeader("Cache-Control", "s-maxage=60, stale-while-revalidate=300");
    res.status(upstream.status).send(body);
  } catch (e) {
    res.status(502).json({ error: "upstream fetch failed", detail: String(e) });
  }
}
