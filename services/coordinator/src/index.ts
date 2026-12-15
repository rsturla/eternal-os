import { acceptance } from "./acceptance";
import { dispatchProbe } from "./dispatch-probe";
import { reconcile } from "./reconcile";
import { replay } from "./probe";
import type { Bindings } from "./env";
import { register } from "./github/register";
import { webhook } from "./github/webhook";

export { StagingTransaction } from "./transactions/workflow";
export { Deliveries } from "./deliveries";

export default {
  async fetch(request: Request, env: Bindings) {
    const { pathname } = new URL(request.url);
    if (request.method === "POST" && pathname === "/staging/acceptance/offer")
      return acceptance(request, env, "offer");
    if (request.method === "POST" && pathname === "/staging/acceptance/claim")
      return acceptance(request, env, "claim");
    if (request.method === "POST" && pathname === "/staging/dispatch")
      return dispatchProbe(request, env);
    if (request.method === "POST" && pathname === "/staging/reconcile")
      return reconcile(request, env);
    if (request.method === "POST" && pathname === "/staging/replay")
      return replay(request, env);
    if (request.method === "POST" && pathname === "/github")
      return webhook(request, env);
    if (
      !env.APP_ID &&
      request.method === "GET" &&
      ["/register", "/registered"].includes(pathname)
    )
      return register(request);
    return new Response(null, { status: 404 });
  },
} satisfies ExportedHandler<Bindings>;
