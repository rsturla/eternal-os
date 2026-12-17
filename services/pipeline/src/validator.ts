import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import {
  proof,
  recordKey,
  requireState,
  tip,
  verify,
  type Proof,
  type Trust,
} from "./evidence.ts";

interface Storage extends Trust {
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
    const key = recordKey(this.env, tip(data));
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
  stage(attempt: number, input: unknown) {
    return this.#record(attempt).stage(attempt, input);
  }
  async ready(attempt: number): Promise<Proof> {
    return this.#record(attempt).ready();
  }
}
