import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import { z } from "zod";
import { digest, positiveInteger, requireState, tip } from "./evidence.ts";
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
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS staged (attempt INTEGER PRIMARY KEY, contents TEXT NOT NULL)",
    );
  }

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
    return generation ? this.published(generation) : null;
  }

  published(generation: number) {
    return (
      this.#kv.get<string>("release/" + positiveInteger.parse(generation)) ??
      null
    );
  }

  #reserve(expected: number, pending: Pending, replacing?: string) {
    const state = this.status();
    requireState(
      state.generation === expected && state.pending?.operation === replacing,
      "stale or busy channel",
    );
    this.#kv.put("pending", pending);
    return pending.data.operation;
  }

  async #inspect(input: Repository, snapshot: string) {
    const contents = repository.parse(input);
    requireState(
      JSON.stringify(contents).length <= 256 * 1024,
      "repository too large",
    );
    contents.sort((a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0));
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
    const rpms = files.filter((file) => !file.path.startsWith("repodata/"));
    requireState(
      rpms.length === 1 && rpms[0]?.hash === snapshot,
      "wrong release RPM",
    );
    return { contents, files };
  }

  #staged(attempt: number) {
    return this.ctx.storage.sql
      .exec<{ contents: string }>(
        "SELECT contents FROM staged WHERE attempt=?",
        attempt,
      )
      .toArray()[0]?.contents;
  }

  #retire(attempt: number) {
    this.ctx.storage.sql.exec("DELETE FROM staged WHERE attempt<=?", attempt);
    this.#kv.put(
      "retired",
      Math.max(attempt, this.#kv.get<number>("retired") ?? 0),
    );
  }

  // Private, inert bytes. An attempt number alone never proves a landing.
  async stage(attempt: number, snapshot: string, input: Repository) {
    positiveInteger.parse(attempt);
    const { contents } = await this.#inspect(input, digest.parse(snapshot));
    const body = JSON.stringify(contents);
    requireState(
      attempt > (this.#kv.get<number>("retired") ?? 0),
      "retired release",
    );
    const pending = this.status().pending;
    requireState(
      !pending || pending.rollbackOf === null,
      "rollback in progress",
    );
    const prior = this.#staged(attempt);
    if (prior !== undefined) {
      requireState(prior === body, "conflicting staged release");
      return;
    }
    this.ctx.storage.sql.exec(
      "INSERT INTO staged (attempt,contents) VALUES (?,?)",
      attempt,
      body,
    );
  }

  async begin(expected: number, attempt: number, input: Repository) {
    return this.#select(expected, attempt, input);
  }

  async #select(
    expected: number,
    attempt: number,
    input: Repository,
    replacing?: string,
  ) {
    z.int().nonnegative().parse(expected);
    const landed = await this.env.GATE.eligible(positiveInteger.parse(attempt));
    const { contents, files } = await this.#inspect(input, landed.snapshot);
    requireState(
      attempt > (this.#kv.get<number>("retired") ?? 0),
      "retired release",
    );
    return this.#reserve(
      expected,
      {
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
      },
      replacing,
    );
  }

  #running: Promise<void> | undefined;
  async reconcile() {
    this.#running ??= this.#reconcile().finally(() => {
      this.#running = undefined;
    });
    await this.#running;
  }

  async #reconcile() {
    const { generation, pending } = this.status();
    // Only an operator can finish a rollback. Avoid idle cross-Worker calls.
    if (pending && pending.rollbackOf !== null) return;
    if (
      !pending &&
      !this.ctx.storage.sql.exec("SELECT 1 FROM staged LIMIT 1").toArray()
        .length
    )
      return;
    const {
      confirmed: latest,
      firstOpen,
      blocked,
    } = await this.env.GATE.releaseState();
    // Only the writer knows which attempts can no longer land.
    this.ctx.storage.sql.exec(
      "DELETE FROM staged WHERE attempt < ? AND attempt != ?",
      firstOpen,
      latest ?? 0,
    );
    if (blocked || latest === null) return;
    if (pending?.attempt === latest) {
      await this.resume(pending.operation);
      return;
    }
    if (pending && pending.attempt > latest) return;
    const body = this.#staged(latest);
    if (!body) return;
    // A newer confirmed tip can supersede an interrupted upload. The operation
    // and generation checks fence concurrent cancellation and late completions.
    const id = await this.#select(
      generation,
      latest,
      JSON.parse(body),
      pending?.operation,
    );
    await this.resume(id);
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
    const pending = this.status().pending;
    requireState(
      pending && pending.operation === operation,
      "wrong pending release",
    );
    this.ctx.storage.transactionSync(() => {
      if (pending.rollbackOf === null) this.#retire(pending.attempt);
      this.#kv.delete("pending");
    });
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
      // Do not let a scheduled tick undo an operator rollback.
      const through =
        data.rollbackOf === null
          ? data.attempt
          : (this.ctx.storage.sql
              .exec<{ last: number | null }>(
                "SELECT MAX(attempt) AS last FROM staged",
              )
              .one().last ?? data.attempt);
      this.#retire(through);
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
  stage(attempt: number, snapshot: string, files: Repository) {
    return this.#channel.stage(attempt, snapshot, files);
  }
  async scheduled() {
    await this.#channel.reconcile();
  }
  async reconcile() {
    await this.#channel.reconcile();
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
  Pick<Env, "CHANNEL" | "PRIMARY" | "MIRROR" | "RELEASE_PUBLIC_KEY"> & {
    CHANNELS: DurableObjectNamespace<ReleaseChannel>;
  }
> {
  get #channel() {
    return this.env.CHANNELS.getByName(this.env.CHANNEL);
  }

  async current(): Promise<string | null> {
    return this.#channel.current();
  }

  async fetch(request: Request): Promise<Response> {
    if (request.method !== "GET" && request.method !== "HEAD")
      return new Response(null, {
        status: 405,
        headers: { Allow: "GET, HEAD" },
      });
    const url = new URL(request.url);
    const error = (status: number) =>
      new Response(null, {
        status,
        headers: { "Cache-Control": "no-store" },
      });
    if (url.search) return error(404);
    const match = /^\/generations\/([1-9]\d{0,15})\/(.{1,200})$/.exec(
      url.pathname,
    );
    const generation = match ? Number(match[1]) : 1;
    if (
      (!match && url.pathname !== "/current") ||
      !Number.isSafeInteger(generation)
    )
      return error(404);
    try {
      const token = match
        ? await this.#channel.published(generation)
        : await this.current();
      if (!token) return error(404);
      const pointer = await verifyPointer(
        token,
        this.env.RELEASE_PUBLIC_KEY,
        this.env.CHANNEL,
        generation,
      );
      if (!match)
        return new Response(request.method === "HEAD" ? null : token, {
          headers: {
            "Content-Type": "application/jose",
            "Cache-Control": "no-store",
          },
        });
      if (pointer.generation !== generation) return error(503);
      const path = match[2]!;
      const file = pointer.files.find((entry) => entry.path === path);
      if (!file) return error(404);
      const key = releasePath(pointer.files, path);
      for (const bucket of [this.env.PRIMARY, this.env.MIRROR]) {
        try {
          const object = await bucket.get(key);
          if (!object) continue;
          if (object.size > 256 * 1024) {
            await object.body.cancel();
            continue;
          }
          const bytes = await object.arrayBuffer();
          if ((await fileDigest(bytes)) !== file.hash) continue;
          return new Response(request.method === "HEAD" ? null : bytes, {
            headers: {
              "Content-Type": path.endsWith(".rpm")
                ? "application/x-rpm"
                : path.endsWith(".xml")
                  ? "application/xml"
                  : "application/octet-stream",
              "Cache-Control": "private, immutable, max-age=3600",
              ETag: '"' + file.hash + '"',
            },
          });
        } catch {
          // An unavailable replica cannot authorize serving unverified bytes.
        }
      }
    } catch {
      // Do not disclose signing or storage errors to consumers.
    }
    return error(503);
  }
}
