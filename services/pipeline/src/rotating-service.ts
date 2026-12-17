import { gitOrigin } from "./git-contract.ts";
import type { InstallationToken } from "./github-app.ts";
import { githubService } from "./git-service.ts";

const refreshLeadTimeMs = 5 * 60 * 1000;
const credentialSafetyMarginMs = 30 * 1000;

export type GithubServiceTarget = Parameters<typeof githubService>[0];

type TokenLoader = () => Promise<InstallationToken>;

function accepted(credential: InstallationToken, now: number) {
  return (
    typeof credential.token === "string" &&
    credential.token.trim() !== "" &&
    typeof credential.expiresAt === "number" &&
    Number.isSafeInteger(credential.expiresAt) &&
    credential.expiresAt > now + credentialSafetyMarginMs
  );
}

function unavailable(request: Request) {
  if (request.method !== "POST") return new Response(null, { status: 405 });
  // HTTP 200 tells the writer no push started. A transport error leaves it locked.
  if (request.url === gitOrigin + "/push") return Response.json("unavailable");
  if (
    request.url === gitOrigin + "/read" ||
    request.url === gitOrigin + "/verify"
  )
    return new Response(null, { status: 503 });
  return new Response(null, { status: 404 });
}

export function rotatingService(
  target: GithubServiceTarget,
  load: TokenLoader,
  makeService: typeof githubService = githubService,
) {
  const config = structuredClone(target);
  let active:
    | { expiresAt: number; handler: ReturnType<typeof githubService> }
    | undefined;
  let refreshing: Promise<void> | undefined;

  const fetch = async (request: Request): Promise<Response> => {
    const current = active;
    if (!current || current.expiresAt <= Date.now() + credentialSafetyMarginMs)
      return unavailable(request);
    return current.handler(request);
  };

  async function rotate() {
    const credential = await load();
    if (!accepted(credential, Date.now()))
      throw new Error("invalid installation token");
    active = {
      expiresAt: credential.expiresAt,
      handler: makeService(config, credential),
    };
  }

  const refresh = (): Promise<void> => {
    const current = active;
    if (current && current.expiresAt > Date.now() + refreshLeadTimeMs)
      return Promise.resolve();
    if (refreshing) return refreshing;

    refreshing = rotate().finally(() => {
      refreshing = undefined;
    });
    return refreshing;
  };

  return { fetch, refresh };
}
