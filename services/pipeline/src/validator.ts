import { calculateJwkThumbprint, exportJWK, importSPKI } from "jose";
import type Signer from "./production-signer.ts";
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import {
  proof,
  proposal,
  positiveInteger,
  recordKey,
  requireState,
  tip,
  verify,
  type Proof,
  type Trust,
} from "./evidence.ts";

interface Storage extends Trust {
  REVIEW?: Service<Signer>;
  VERIFIER?: Service<Signer>;
  PRIMARY: R2Bucket;
  MIRROR: R2Bucket;
}

async function replicate(bucket: R2Bucket, key: string, body: string) {
  const created = await bucket.put(key, body, {
    onlyIf: { etagDoesNotMatch: "*" },
  });
  if (created) return;
  const prior = await bucket.get(key);
  requireState((await prior?.text()) === body, "conflicting landing record");
}

// Each attempt can finish independently. Never put a partial record in the ready set.
export class Validation extends DurableObject<Storage> {
  async stage(attempt: number, input: unknown) {
    const tokens = proof.parse(input);
    const { data, expires } = await verify(this.env, tokens);
    requireState(data.attempt === attempt, "wrong attempt");
    // A new attempt for the same commit needs fresh, immutable signatures.
    const key = recordKey(this.env, tip(data), attempt);
    const body = JSON.stringify(tokens);
    await Promise.all(
      [this.env.PRIMARY, this.env.MIRROR].map((bucket) =>
        replicate(bucket, key, body),
      ),
    );
    requireState(Date.now() < expires, "expired evidence");
    const prior = this.ctx.storage.kv.get<Proof>("ready");
    if (prior)
      requireState(JSON.stringify(prior) === body, "conflicting evidence");
    else this.ctx.storage.kv.put("ready", tokens);
  }
  ready() {
    const tokens = this.ctx.storage.kv.get<Proof>("ready");
    requireState(tokens, "not ready");
    return tokens;
  }
}
export default class Validator extends WorkerEntrypoint<
  Storage & { VALIDATIONS: DurableObjectNamespace<Validation> }
> {
  #record(attempt: number) {
    return this.env.VALIDATIONS.getByName(this.env.SCOPE + "/" + attempt);
  }
  async checkBindings() {
    const {
      REVIEW,
      VERIFIER,
      REVIEW_KEY,
      VERIFIER_KEY,
      SCOPE,
      POLICY,
      PRIMARY,
      MIRROR,
    } = this.env;
    requireState(REVIEW && VERIFIER, "signers unavailable");
    const [r, v] = await Promise.all([
      REVIEW.identity(),
      VERIFIER.identity(),
      PRIMARY.head("health"),
      MIRROR.head("health"),
    ]);
    requireState(
      r.fingerprint !== v.fingerprint &&
        r.role === "review" &&
        v.role === "verifier",
      "signer separation failed",
    );
    for (const [identity, publicKey] of [
      [r, REVIEW_KEY],
      [v, VERIFIER_KEY],
    ] as const) {
      const key = await importSPKI(publicKey, "ES256", { extractable: true });
      requireState(
        identity.scope === SCOPE &&
          identity.policy === POLICY &&
          identity.fingerprint ===
            (await calculateJwkThumbprint(await exportJWK(key))),
        "wrong signer",
      );
    }
    return {
      scope: SCOPE,
      policy: POLICY,
      review: r.fingerprint,
      verifier: v.fingerprint,
    };
  }
  async #signed(input: unknown, rehearsal: boolean) {
    const { REVIEW, VERIFIER } = this.env;
    requireState(REVIEW && VERIFIER, "signers unavailable");
    const candidate = proposal
      .extend({ attempt: positiveInteger })
      .parse(input);
    const [review, verification] = await Promise.all([
      REVIEW.attest(candidate, rehearsal),
      VERIFIER.attest(candidate, rehearsal),
    ]);
    return { candidate, tokens: proof.parse({ review, verification }) };
  }
  // Rehearsals cannot reserve an attempt, stage an R2 record or mint a
  // signature valid for dispatch. Only the two public digests leave this RPC.
  async rehearse(input: unknown) {
    const { candidate, tokens } = await this.#signed(input, true);
    const { REVIEW_KEY, VERIFIER_KEY, POLICY, SCOPE } = this.env;
    const { data } = await verify(
      { REVIEW_KEY, VERIFIER_KEY, POLICY, SCOPE: SCOPE + "/rehearsal" },
      tokens,
    );
    const { root, snapshot, ...signed } = data;
    requireState(
      JSON.stringify(candidate) === JSON.stringify(signed),
      "wrong rehearsal candidate",
    );
    return { root, snapshot };
  }
  async attest(input: unknown) {
    const { candidate, tokens } = await this.#signed(input, false);
    await this.stage(candidate.attempt, tokens);
  }
  stage(attempt: number, input: unknown) {
    return this.#record(attempt).stage(attempt, input);
  }
  async ready(attempt: number): Promise<Proof> {
    return this.#record(attempt).ready();
  }
}
