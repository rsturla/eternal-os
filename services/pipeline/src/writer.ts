import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import {
  proposal,
  sha,
  verify,
  proof,
  requireState,
  tip,
  recordKey,
  type Candidate,
  type Trust,
  type Proof,
} from "./evidence.ts";

type Slot = Candidate & { proof?: Proof };
type Queue = {
  version: number;
  last: number;
  base: string;
  slots: Slot[];
  intent?: number;
};

export class MergeQueue extends DurableObject<Trust> {
  #state() {
    const q = this.ctx.storage.kv.get<Queue>("queue");
    requireState(q, "uninitialized");
    return q;
  }
  #save(q: Queue) {
    q.version++;
    this.ctx.storage.kv.put("queue", q);
  }
  status() {
    const { version, base, slots, intent } = this.#state();
    return {
      version,
      base,
      intent,
      slots: slots.map((s) => ({
        attempt: s.attempt,
        tip: tip(s),
        ready: !!s.proof,
      })),
    };
  }
  initialize(base: string) {
    requireState(!this.ctx.storage.kv.get("queue"), "already initialized");
    this.#save({ version: 0, last: 0, base: sha.parse(base), slots: [] });
  }
  propose(version: number, input: unknown) {
    const q = this.#state(),
      c = proposal.parse(input);
    const previous = q.slots.at(-1);
    requireState(
      q.version === version && q.slots.length < 2,
      "queue changed or full",
    );
    requireState(
      c.parent === (previous ? tip(previous) : q.base) &&
        c.policy === this.env.POLICY,
      "wrong base or policy",
    );
    const prs = [...q.slots.flatMap((s) => s.heads), ...c.heads].map(
      (h) => h.pr,
    );
    requireState(new Set(prs).size === prs.length, "duplicate PR");
    const commits = [
      q.base,
      ...q.slots.flatMap((s) => s.commits),
      ...c.commits,
    ];
    requireState(new Set(commits).size === commits.length, "repeated commit");
    const slot = { ...c, attempt: ++q.last };
    q.slots.push(slot);
    this.#save(q);
    return slot;
  }
  invalidate(id: number) {
    const q = this.#state(),
      index = q.slots.findIndex((s) => s.attempt === id);
    if (index < 0) return [];
    requireState(id !== q.intent, "resolve push first");
    const removed = q.slots.splice(index);
    this.#save(q);
    return removed.map((s) => s.attempt);
  }
  async accept(input: unknown) {
    const tokens = proof.parse(input);
    const { data } = await verify(this.env, tokens);
    const q = this.#state(),
      slot = q.slots.find((s) => s.attempt === data.attempt);
    requireState(slot, "superseded");
    if (slot.proof) {
      requireState(
        slot.proof.review === tokens.review &&
          slot.proof.verification === tokens.verification,
        "already sealed",
      );
      return;
    }
    requireState(
      JSON.stringify({ ...slot, snapshot: data.snapshot, root: data.root }) ===
        JSON.stringify(data),
      "wrong proposal",
    );
    slot.proof = tokens;
    this.#save(q);
  }
  // Stage both copies before returning an intent. No external Git writes here.
  async prepare(id: number) {
    const first = this.#state().slots[0];
    requireState(first?.attempt === id && first.proof, "head not ready");
    const { data, expires } = await verify(this.env, first.proof);
    const key = recordKey(this.env, tip(data)),
      body = JSON.stringify(first.proof);
    await Promise.all(
      [this.env.PRIMARY, this.env.MIRROR].map(async (bucket) => {
        const stored = await bucket.put(key, body, {
          onlyIf: { etagDoesNotMatch: "*" },
        });
        if (!stored)
          requireState(
            (await (await bucket.get(key))?.text()) === body,
            "conflicting landing record",
          );
      }),
    );
    const q = this.#state();
    requireState(
      !q.intent && q.slots[0]?.attempt === id && expires > Date.now(),
      "stale or pending",
    );
    q.intent = id;
    this.#save(q);
    return { attempt: id, parent: data.parent, tip: tip(data), expires };
  }
  // Called only by the writer after reading Git. An ambiguous push stays locked.
  confirm(id: number, observed: string) {
    const q = this.#state(),
      first = q.slots[0];
    requireState(
      q.intent === id &&
        first &&
        first.attempt === id &&
        tip(first) === observed,
      "unconfirmed push",
    );
    q.base = observed;
    q.slots.shift();
    delete q.intent;
    this.#save(q);
  }
}
// Only proposal and evidence operations cross the service binding.
// Initializing the branch and confirming Git remain private to the writer.
export default class Writer extends WorkerEntrypoint<
  Trust & { QUEUE: DurableObjectNamespace<MergeQueue> }
> {
  get #queue() {
    return this.env.QUEUE.getByName(this.env.SCOPE);
  }
  status() {
    return this.#queue.status();
  }
  propose(version: number, input: unknown) {
    return this.#queue.propose(version, input);
  }
  accept(input: unknown) {
    return this.#queue.accept(input);
  }
}
