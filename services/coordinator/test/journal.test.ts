import { env } from "cloudflare:workers";
import {
  abortAllDurableObjects,
  reset,
  runInDurableObject,
} from "cloudflare:test";
import { afterEach, expect, it } from "vitest";
import fixture from "../../../tests/fixtures/wave.json";
import { sha256Hex } from "../src/sha256";
import { Journal } from "../src/transactions/journal";

const { revision, checkpoint, wave } = fixture;
const start = { revision, checkpoint, wave };
const built = "c".repeat(64);
const sealed = "d".repeat(64);
const evidence = "e".repeat(64);
const withJournal = <T>(fn: (j: Journal) => T) =>
  runInDurableObject(env.DELIVERIES.getByName(env.REPOSITORY_ID), (_, ctx) =>
    fn(new Journal(ctx.storage)),
  );
async function plan(j: Journal, version: number, blob: unknown) {
  const text = JSON.stringify(blob);
  return j.plan(
    revision,
    version,
    text,
    await sha256Hex(new TextEncoder().encode(text)),
  );
}
async function claim(j: Journal, version: number) {
  const expires = Math.floor(Date.now() / 1000) + 300;
  const { assignment } = await j.dispatch(
    revision,
    version,
    expires,
    version === 2 ? built : null,
  );
  const run = String(version);
  j.claim(revision, version, assignment, run);
  return { assignment, run };
}
function finish(j: Journal, proof: { assignment: string; run: string }) {
  const targets = j.inventory(revision, 2);
  for (const platform of ["source", "x86_64", "aarch64"] as const) {
    for (const [index, target] of targets.entries()) {
      if (target.platform !== platform || target.receipt) continue;
      const source =
        platform === "source"
          ? null
          : j
              .inventory(revision, 2)
              .find(
                (row) => row.name === target.name && row.platform === "source",
              )!.receipt;
      j.recordTarget(revision, 2, proof, {
        name: target.name,
        platform,
        source,
        receipt: String(index + 1).repeat(64),
      });
    }
  }
}

afterEach(async () => {
  await reset();
});

it("resumes the Python build, seal and acceptance sequence after eviction", async () => {
  await withJournal(async (j) => {
    expect(j.start(start).version).toBe(1);
    expect((await plan(j, 1, fixture)).phase).toBe("building");
    const proof = await claim(j, 2);
    finish(j, proof);
    expect(j.verified(revision, 2, built, evidence, proof)).toMatchObject({
      wave: 1,
      phase: "planning",
    });
  });
  await abortAllDurableObjects();
  await withJournal(async (j) => {
    expect(j.start(start)).toMatchObject({
      version: 3,
      checkpoint: built,
      reference: evidence,
    });
    const next = { ...fixture, wave: 1, checkpoint: built };
    await expect(
      plan(j, 3, { ...next, decision: { action: "empty" } }),
    ).rejects.toThrow("sequence");
    expect(
      (await plan(j, 3, { ...next, decision: { action: "seal" } })).phase,
    ).toBe("sealing");
    expect(
      j.verified(revision, 4, sealed, evidence, await claim(j, 4)).wave,
    ).toBe(1);
    const accept = {
      ...next,
      checkpoint: sealed,
      decision: {
        action: "accept",
        packages: ["lib", "tool"],
        repositories: { aarch64: built, x86_64: sealed },
      },
    };
    expect((await plan(j, 5, accept)).phase).toBe("accepting");
    const proof = await claim(j, 6);
    expect(() => j.verified(revision, 6, built, evidence, proof)).toThrow(
      "checkpoint",
    );
    expect(j.verified(revision, 6, sealed, evidence, proof)).toMatchObject({
      version: 7,
      phase: "ready",
    });
    expect(j.verified(revision, 6, sealed, evidence, proof)).toMatchObject({
      version: 7,
      phase: "ready",
    });
    expect(() => j.verified(revision, 6, sealed, built, proof)).toThrow(
      "Stale",
    );
  });
});

it("commits one racing decision and fences a late completion after supersession", async () => {
  await withJournal(async (j) => {
    j.start(start);
    expect(() => j.start({ ...start, checkpoint: built })).toThrow(
      "already bound",
    );
    await expect(
      j.plan(revision, 1, JSON.stringify(fixture), built),
    ).rejects.toThrow("digest");
    await expect(plan(j, 1, { ...fixture, wave: 1 })).rejects.toThrow(
      "checkpoint",
    );
    const results = await Promise.allSettled([
      plan(j, 1, fixture),
      plan(j, 1, fixture),
    ]);
    expect(results.map((r) => r.status).sort()).toEqual([
      "fulfilled",
      "rejected",
    ]);
    const proof = await claim(j, 2);
    expect(() => j.verified(revision, 2, checkpoint, evidence, proof)).toThrow(
      "checkpoint",
    );
    j.stop(revision, 2, "superseded", evidence);
    expect(() => j.verified(revision, 2, built, evidence, proof)).toThrow(
      "Stale",
    );
    expect(() => j.verified(revision, 3, built, evidence, proof)).toThrow(
      "terminal",
    );
    expect(j.start(start)).toMatchObject({ phase: "superseded", version: 3 });
  });
});

it("persists an intent before dispatch, binds one run and keeps reservations across retries", async () => {
  let now = 100;
  const resume = <T>(fn: (j: Journal) => T) =>
    runInDurableObject(env.DELIVERIES.getByName(env.REPOSITORY_ID), (_, ctx) =>
      fn(new Journal(ctx.storage, () => now)),
    );
  const first = await resume(async (j) => {
    j.start(start);
    await plan(j, 1, fixture);
    return j.dispatch(revision, 2, 110, sealed);
  });
  await abortAllDurableObjects();
  await resume(async (j) => {
    expect(await j.dispatch(revision, 2, 120, sealed)).toEqual(first);
    const proof = { assignment: first.assignment, run: "123" };
    expect(() => j.verified(revision, 2, built, evidence, proof)).toThrow(
      "Run mismatch",
    );
    j.claim(revision, 2, first.assignment, "123");
    j.claim(revision, 2, first.assignment, "123");
    expect(() => j.claim(revision, 2, first.assignment, "456")).toThrow(
      "Run mismatch",
    );
    now = 110;
    expect(() => j.verified(revision, 2, built, evidence, proof)).toThrow(
      "Inactive",
    );
    await expect(j.dispatch(revision, 2, 120, built)).rejects.toThrow(
      "reservation",
    );
    const retry = await j.dispatch(revision, 2, 120, sealed);
    expect(retry.sequence).toBe(2);
    expect(retry.reservation).toBe(first.reservation);
    expect(retry.assignment).not.toBe(first.assignment);
    expect(() => j.claim(revision, 2, first.assignment, "123")).toThrow(
      "Inactive",
    );
    j.claim(revision, 2, retry.assignment, "456");
    finish(j, { assignment: retry.assignment, run: "456" });
    expect(() => j.verified(revision, 2, built, evidence, proof)).toThrow(
      "Inactive",
    );
    expect(
      j.verified(revision, 2, built, evidence, {
        assignment: retry.assignment,
        run: "456",
      }).version,
    ).toBe(3);
  });
});

it("blocks on exhausted retries and records the final assignment", async () => {
  await runInDurableObject(
    env.DELIVERIES.getByName(env.REPOSITORY_ID),
    async (_, ctx) => {
      let now = 10;
      const j = new Journal(ctx.storage, () => now);
      j.start(start);
      await plan(j, 1, fixture);
      await expect(j.dispatch(revision, 2, now + 1, null)).rejects.toThrow();
      let last;
      for (let i = 1; i <= 3; i++) {
        const lease = await j.dispatch(revision, 2, now + 1, sealed);
        last = lease.assignment;
        expect(lease.sequence).toBe(i);
        now++;
      }
      await expect(j.dispatch(revision, 2, now + 1, sealed)).rejects.toThrow(
        "exhausted",
      );
      expect(new Journal(ctx.storage).latest(revision)).toMatchObject({
        phase: "blocked",
        version: 3,
        reference: last,
      });
      await expect(j.dispatch(revision, 3, now + 1, sealed)).rejects.toThrow(
        "terminal",
      );
    },
  );
});

it("needs no native worker for an empty initial decision", async () => {
  await withJournal(async (j) => {
    j.start(start);
    const ready = await plan(j, 1, {
      ...fixture,
      decision: { action: "empty" },
    });
    expect(ready.phase).toBe("ready");
    await expect(j.dispatch(revision, 2, 123, null)).rejects.toThrow(
      "terminal",
    );
  });
});

it("acknowledges an identical durable result after eviction and fences stale receipts", async () => {
  const proof = await withJournal(async (j) => {
    j.start(start);
    await plan(j, 1, fixture);
    const proof = await claim(j, 2);
    finish(j, proof);
    j.verified(revision, 2, built, evidence, proof);
    return proof;
  });
  await abortAllDurableObjects();
  await runInDurableObject(
    env.DELIVERIES.getByName(env.REPOSITORY_ID),
    (_, ctx) => {
      const journal = new Journal(ctx.storage, () => 9_999_999_999);
      const replay = journal.verified(revision, 2, built, evidence, proof);
      expect(replay.version).toBe(3);
      expect(replay).toEqual(journal.latest(revision));
      for (const mismatch of [
        { ...proof, run: "900" },
        { ...proof, assignment: sealed },
      ])
        expect(() =>
          journal.verified(revision, 2, built, evidence, mismatch),
        ).toThrow("Stale");
      expect(() =>
        journal.verified(revision, 2, sealed, evidence, proof),
      ).toThrow("Stale");
      journal.stop(revision, 3, "cancelled", evidence);
      expect(() =>
        journal.verified(revision, 2, built, evidence, proof),
      ).toThrow("Stale");
    },
  );
});

it("retains verified siblings across eviction and refuses a partial or mixed build", async () => {
  let now = 100;
  const resume = <T>(fn: (j: Journal) => T) =>
    runInDurableObject(env.DELIVERIES.getByName(env.REPOSITORY_ID), (_, ctx) =>
      fn(new Journal(ctx.storage, () => now)),
    );
  const source = {
    name: "lib",
    platform: "source",
    source: null,
    receipt: built,
  } as const;
  const native = {
    name: "lib",
    platform: "x86_64",
    source: built,
    receipt: sealed,
  } as const;
  const old = await resume(async (j) => {
    j.start(start);
    await plan(j, 1, fixture);
    const { assignment } = await j.dispatch(revision, 2, 110, evidence);
    const proof = { assignment, run: "123" };
    j.claim(revision, 2, assignment, proof.run);
    expect(() => j.recordTarget(revision, 2, proof, native)).toThrow("Source");
    expect(() =>
      j.recordTarget(revision, 2, proof, { ...source, name: "unknown" }),
    ).toThrow("Unexpected");
    expect(() =>
      j.recordTarget(revision, 2, { ...proof, run: "111" }, source),
    ).toThrow("Run mismatch");
    j.recordTarget(revision, 2, proof, source);
    j.recordTarget(revision, 2, proof, source);
    expect(() =>
      j.recordTarget(revision, 2, proof, { ...source, receipt: sealed }),
    ).toThrow("Conflicting");
    expect(() =>
      j.recordTarget(revision, 2, proof, { ...native, source: sealed }),
    ).toThrow("Source");
    j.recordTarget(revision, 2, proof, native);
    expect(() => j.verified(revision, 2, built, evidence, proof)).toThrow(
      "Incomplete",
    );
    return proof;
  });
  await abortAllDurableObjects();
  now = 111;
  await resume(async (j) => {
    const { assignment } = await j.dispatch(revision, 2, 120, evidence);
    const proof = { assignment, run: "456" };
    j.claim(revision, 2, assignment, proof.run);
    expect(
      j
        .inventory(revision, 2)
        .filter((t) => t.receipt)
        .map((t) => t.assignment),
    ).toEqual([old.assignment, old.assignment]);
    expect(() => j.recordTarget(revision, 2, old, native)).toThrow("Inactive");
    expect(() => j.recordTarget(revision, 2, proof, native)).toThrow(
      "Conflicting",
    );
    finish(j, proof);
    expect(j.verified(revision, 2, built, evidence, proof).wave).toBe(1);
  });
});
