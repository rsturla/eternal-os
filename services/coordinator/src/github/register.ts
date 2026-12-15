// The browser carries the temporary code. This endpoint never redeems it.
const origin = "https://eternal-build-staging.robertsturla.workers.dev";
const manifest = {
  name: "Eternal OS Build Staging",
  url: "https://github.com/rsturla/eternal-os",
  hook_attributes: { url: origin + "/github", active: true },
  redirect_url: origin + "/registered",
  public: false,
  default_permissions: { pull_requests: "read" },
  default_events: ["pull_request"],
};

function page(body: string, cookie: string, status = 200): Response {
  return new Response(
    `<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Eternal OS · Build staging</title>
    <style>body{max-width:35rem;margin:12vh auto;padding:1rem;background:#101b24;color:#edf5f7;font:18px/1.55 system-ui}
    h1{line-height:1.15}button{font:inherit;background:#94ecd7;color:#101b24;border:0;border-radius:.4rem;padding:.6rem 1rem;cursor:pointer}</style>
    <main><small>ETERNAL OS / BUILD STAGING</small>${body}</main></html>`,
    {
      status,
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "Set-Cookie": cookie + "; Path=/; Secure; HttpOnly; SameSite=Lax",
        "Content-Security-Policy":
          "default-src 'none'; style-src 'unsafe-inline'; form-action https://github.com; frame-ancestors 'none'; base-uri 'none'",
      },
    },
  );
}

export function register(request: Request): Response {
  const url = new URL(request.url);
  if (url.pathname === "/register") {
    const state = crypto.randomUUID();
    return page(
      `<h1>Register the private GitHub App</h1>
      <p>GitHub will ask you to create the app in <b>rsturla</b>. It reads pull requests and repository metadata. It cannot write checks, dispatch builds or merge changes.</p>
      <p>Install it only on <b>rsturla/eternal-os</b> after registration.</p>
      <form method="post" action="https://github.com/organizations/rsturla/settings/apps/new?state=${state}">
      <input type="hidden" name="manifest" value='${JSON.stringify(manifest)}'>
      <button>Review on GitHub</button></form>`,
      `__Host-setup=${state}; Max-Age=3600`,
    );
  }
  const token = request.headers
    .get("cookie")
    ?.match(/(?:^|; *)__Host-setup=([a-f0-9-]{36})(?:;|$)/);
  const clear = "__Host-setup=; Max-Age=0";
  if (
    !token ||
    token[1] !== url.searchParams.get("state") ||
    !url.searchParams.get("code")
  ) {
    return page(
      "<h1>Registration could not be verified</h1><p>Use the same browser for each step.</p>",
      clear,
      400,
    );
  }
  return page(
    `<h1>Registration complete</h1>
    <p>Copy this page’s full address into the secure prompt in T3 Code within one hour. It contains a one-time code. Keep it out of chat.</p>
    <p>On GitHub, open the app’s settings and choose <b>Install App</b>. Select only <b>rsturla/eternal-os</b>.</p>`,
    clear,
  );
}
