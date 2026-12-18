// Never forward the Worker's request directly. Only the two known read
// documents can leave the host, and the Worker receives a dummy credential.
import { buildQuery } from "../src/approvals.ts";
import { READ_QUERY } from "../src/graphql-git.ts";

const endpoint = "https://api.github.com/graphql";
export function approvalProbe(token: string, request: typeof fetch = fetch) {
  const counts = { branches: 0, approvals: 0, blocked: 0 };
  async function github(incoming: Request) {
    if (
      incoming.url ===
      "https://api.github.com/app/installations/1/access_tokens"
    )
      return Response.json({
        token: "local-only",
        expires_at: new Date(Date.now() + 3600000).toISOString(),
      });
    const { query, variables } = (await incoming.json()) as {
      query: string;
      variables: unknown;
    };
    if (
      incoming.url !== endpoint ||
      (query !== READ_QUERY && query !== buildQuery(1))
    ) {
      counts.blocked++;
      return new Response(null, { status: 403 });
    }
    if (query === READ_QUERY) counts.branches++;
    else counts.approvals++;
    return request(endpoint, {
      method: "POST",
      redirect: "manual",
      signal: AbortSignal.timeout(10000),
      headers: {
        Authorization: "Bearer " + token,
        "Content-Type": "application/json",
        "User-Agent": "eternal-staging-probe",
      },
      body: JSON.stringify({ query, variables }),
    });
  }
  return { github, counts };
}
