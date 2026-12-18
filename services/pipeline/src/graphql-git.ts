import { requireState } from "./evidence.ts";
import {
  safeBranch,
  type Git,
  type Intent,
  type Result,
} from "./git-contract.ts";
import { z } from "zod";

const ENDPOINT = "https://api.github.com/graphql";
const REQUEST_TIMEOUT_MS = 10_000;
const ZERO_OID = "0".repeat(40);

export interface GraphqlGitConfig {
  repositoryId: string;
  branch: string;
  token: string;
  expiresAt: number;
}

const oid = z
  .string()
  .regex(/^[0-9a-f]{40}$/)
  .refine((value) => value !== ZERO_OID);
const refResult = z.object({
  node: z.object({
    ref: z.object({
      prefix: z.literal("refs/heads/"),
      name: z.string(),
      target: z.object({ oid }),
    }),
  }),
});
const pushResult = z.object({
  updateRefs: z.object({ clientMutationId: z.string() }),
});
const envelope = z.object({
  data: z.unknown(),
  errors: z.array(z.unknown()).max(0).optional(),
});

export const READ_QUERY = `query Read($id: ID!, $ref: String!) {
  node(id: $id) {
    ... on Repository {
      ref(qualifiedName: $ref) {
        prefix
        name
        target {
          oid
        }
      }
    }
  }
}`;

const PUSH_MUTATION = `mutation Push($input: UpdateRefsInput!) {
  updateRefs(input: $input) {
    clientMutationId
  }
}`;

export class GraphqlGit implements Git {
  readonly #repositoryId: string;
  readonly #branch: string;
  readonly #qualifiedRef: string;
  readonly #token: string;
  readonly #expiresAt: number;
  readonly #request: typeof fetch;

  constructor(config: GraphqlGitConfig, request: typeof fetch = fetch) {
    requireState(
      typeof config.repositoryId === "string" && config.repositoryId.length > 0,
      "repository ID required",
    );
    requireState(
      typeof config.branch === "string" && safeBranch(config.branch),
      "unsafe branch name",
    );
    requireState(
      typeof config.token === "string" && config.token.length > 0,
      "installation token required",
    );
    this.#repositoryId = config.repositoryId;
    this.#branch = config.branch;
    this.#qualifiedRef = `refs/heads/${config.branch}`;
    this.#token = config.token;
    this.#expiresAt = config.expiresAt;
    this.#request = request;
  }

  get #credentialValid() {
    return (
      this.#token.length > 0 &&
      Number.isSafeInteger(this.#expiresAt) &&
      this.#expiresAt > Date.now() + REQUEST_TIMEOUT_MS
    );
  }

  async #graphql(query: string, variables: object): Promise<unknown> {
    const request = this.#request;
    const response = await request(ENDPOINT, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${this.#token}`,
        "User-Agent": "eternal-os-pipeline",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ query, variables }),
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
    requireState(response.ok, "GraphQL request failed");
    // GitHub can return HTTP 200 with a generic error even for a stale parent.
    // Never infer a definite refusal from text or an undocumented error code.
    return envelope.parse(await response.json()).data;
  }

  async read() {
    requireState(
      this.#credentialValid,
      "cannot read branch: refresh installation token",
    );
    try {
      const payload = await this.#graphql(READ_QUERY, {
        id: this.#repositoryId,
        ref: this.#qualifiedRef,
      });
      const { ref } = refResult.parse(payload).node;
      requireState(ref.name === this.#branch, "unexpected branch");
      return ref.target.oid;
    } catch {
      throw new Error("cannot read branch");
    }
  }

  async push(intent: Intent): Promise<Result> {
    requireState(
      Number.isSafeInteger(intent.sendBefore) && intent.sendBefore > 0,
      "invalid deadline",
    );
    requireState(
      Number.isSafeInteger(intent.attempt) && intent.attempt > 0,
      "invalid attempt",
    );
    if (
      !oid.safeParse(intent.parent).success ||
      !oid.safeParse(intent.tip).success
    )
      return "rejected";
    if (intent.parent === intent.tip) return "rejected";
    if (Date.now() >= intent.sendBefore) return "expired";
    if (!this.#credentialValid) return "unavailable";
    try {
      const payload = await this.#graphql(PUSH_MUTATION, {
        input: {
          repositoryId: this.#repositoryId,
          clientMutationId: String(intent.attempt),
          refUpdates: [
            {
              name: this.#qualifiedRef,
              beforeOid: intent.parent,
              afterOid: intent.tip,
              force: false,
            },
          ],
        },
      });
      const { updateRefs } = pushResult.parse(payload);
      return updateRefs.clientMutationId === String(intent.attempt)
        ? "accepted"
        : "unknown";
    } catch {
      return "unknown";
    }
  }
}
