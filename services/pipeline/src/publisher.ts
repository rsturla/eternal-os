import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import { z } from "zod";
import { positiveInteger, requireState, tip } from "./evidence.ts";
import {
  fileDigest,
  repository,
  releasePath,
  signPointer,
  verifyPointer,
  type Pointer,
  type Repository,
} from "./channel.ts";
import type { ReleaseGate } from "./writer.ts";

interface Env {
  CHANNEL: string;
  RELEASE_KEY: string;
  RELEASE_PUBLIC_KEY: string;
  GATE: Service<ReleaseGate>;
  PRIMARY: R2Bucket;
  MIRROR: R2Bucket;
}
type Pending = { data: Pointer; contents: Repository | null };
const decode = (body: string) =>
  Uint8Array.from(atob(body), (c) => c.charCodeAt(0));
export class ReleaseChannel extends DurableObject<Env> {
  get #kv() {
    return this.ctx.storage.kv;
  }
  status() {
    const generation = this.#kv.get<number>("generation") ?? 0;
    return {
      generation,
      current: this.current(),
      pending: this.#kv.get<Pending>("pending")?.data ?? null,
    };
  }

  current() {
    const generation = this.#kv.get<number>("generation");
    return generation
      ? (this.#kv.get<string>("release/" + generation) ?? null)
      : null;
  }

  #reserve(expected: number, pending: Pending) {
    const state = this.status();
    requireState(
      state.generation === expected && !state.pending,
      "stale or busy channel",
    );
    this.#kv.put("pending", pending);
    return pending.data.operation;
  }

  async begin(expected: number, attempt: number, input: Repository) {
    z.int().nonnegative().parse(expected);
    const contents = repository.parse(input);
    requireState(
      JSON.stringify(contents).length <= 256 * 1024,
      "repository too large",
    );
    const paths = new Set(contents.map((file) => file.path));
    requireState(
      paths.size === contents.length && paths.has("repodata/repomd.xml"),
      "invalid repository",
    );
    const files = await Promise.all(
      contents.map(async (file) => ({
        path: file.path,
        hash: await fileDigest(decode(file.body)),
      })),
    );
    const landed = await this.env.GATE.eligible(positiveInteger.parse(attempt));
    const rpms = files.filter((file) => !file.path.startsWith("repodata/"));
    requireState(
      rpms.length === 1 && rpms[0]?.hash === landed.snapshot,
      "wrong release RPM",
    );
    return this.#reserve(expected, {
      contents,
      data: {
        channel: this.env.CHANNEL,
        generation: expected + 1,
        operation: crypto.randomUUID(),
        rollbackOf: null,
        attempt,
        tip: tip(landed),
        snapshot: landed.snapshot,
        files,
      },
    });
  }

  async rollback(expected: number, target: number) {
    positiveInteger.parse(expected);
    const token = this.#kv.get<string>(
      "release/" + positiveInteger.parse(target),
    );
    requireState(token && target < expected, "unknown rollback generation");
    const prior = await verifyPointer(
      token,
      this.env.RELEASE_PUBLIC_KEY,
      this.env.CHANNEL,
      target,
    );
    requireState(prior.generation === target, "wrong rollback generation");
    return this.#reserve(expected, {
      contents: null,
      data: {
        ...prior,
        generation: expected + 1,
        operation: crypto.randomUUID(),
        rollbackOf: target,
      },
    });
  }

  cancel(operation: string) {
    requireState(
      this.status().pending?.operation === operation,
      "wrong pending release",
    );
    this.#kv.delete("pending");
  }

  async resume(operation: string): Promise<string> {
    const pending = this.#kv.get<Pending>("pending");
    if (pending?.data.operation !== operation) {
      const state = this.status();
      requireState(
        state.current && this.#kv.get<string>("completed") === operation,
        "unknown publication",
      );
      return state.current;
    }
    const { data, contents } = pending;
    for (const [index, file] of data.files.entries()) {
      const path = releasePath(data.files, file.path);
      await Promise.all(
        [this.env.PRIMARY, this.env.MIRROR].map(async (bucket) => {
          if (contents)
            await bucket.put(path, decode(contents[index]!.body), {
              onlyIf: { etagDoesNotMatch: "*" },
            });
          const object = await bucket.get(path);
          requireState(
            object &&
              object.size <= 256 * 1024 &&
              (await fileDigest(await object.arrayBuffer())) === file.hash,
            "missing or corrupt release file",
          );
        }),
      );
    }
    const signed = await signPointer(data, this.env.RELEASE_KEY);
    await verifyPointer(
      signed,
      this.env.RELEASE_PUBLIC_KEY,
      this.env.CHANNEL,
      data.generation,
    );
    if (data.rollbackOf === null) {
      const landing = await this.env.GATE.eligible(data.attempt);
      requireState(
        tip(landing) === data.tip && landing.snapshot === data.snapshot,
        "landing changed",
      );
    }
    return this.ctx.storage.transactionSync(() => {
      const state = this.status();
      if (this.#kv.get<string>("completed") === operation && state.current)
        return state.current;
      requireState(
        state.generation === data.generation - 1 &&
          state.pending?.operation === operation,
        "publication superseded",
      );
      this.#kv.put("release/" + data.generation, signed);
      this.#kv.put("generation", data.generation);
      this.#kv.put("completed", operation);
      this.#kv.delete("pending");
      return signed;
    });
  }
}

export default class Publisher extends WorkerEntrypoint<
  Env & { CHANNELS: DurableObjectNamespace<ReleaseChannel> }
> {
  get #channel() {
    return this.env.CHANNELS.getByName(this.env.CHANNEL);
  }
  status() {
    return this.#channel.status();
  }
  begin(expected: number, attempt: number, files: Repository) {
    return this.#channel.begin(expected, attempt, files);
  }
  resume(operation: string) {
    return this.#channel.resume(operation);
  }
  cancel(operation: string) {
    return this.#channel.cancel(operation);
  }
  rollback(expected: number, target: number) {
    return this.#channel.rollback(expected, target);
  }
}

// Readers never receive the publication, cancellation or rollback RPCs.
export class ReleaseReader extends WorkerEntrypoint<
  Pick<Env, "CHANNEL"> & {
    CHANNELS: DurableObjectNamespace<ReleaseChannel>;
  }
> {
  async current(): Promise<string | null> {
    return this.env.CHANNELS.getByName(this.env.CHANNEL).current();
  }
}
