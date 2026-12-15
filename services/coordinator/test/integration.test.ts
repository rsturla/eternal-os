import { env } from "cloudflare:workers";
import {
  abortAllDurableObjects,
  reset,
  runInDurableObject,
} from "cloudflare:test";
import { afterEach, expect, it } from "vitest";
import fixture from "../../../tests/fixtures/wave.json";
import { canonical, digest, read } from "../src/identity";
import { sha256Hex } from "../src/sha256";
import { reconcileMerge } from "../src/github/integration";
import { IntegrationLedger } from "../src/integration/ledger";
import { Journal } from "../src/transactions/journal";

const baseline = {
  commit: "a".repeat(40),
  tree: "b".repeat(40),
  generation: "c".repeat(64),
};
const event = {
  intent: "1".repeat(64),
  parent: baseline.commit,
  head: "d".repeat(40),
  pr: "42",
  tree: "e".repeat(40),
  commit: "f".repeat(40),
};
const revision = canonical({
  schema: "revision/v1",
  repository: env.REPOSITORY_ID,
  pr: event.pr,
  head: event.head,
  tree: event.tree,
  baseline: baseline.generation,
  policy: "7".repeat(64),
});
const run = <T>(fn: (ledger: IntegrationLedger, journal: Journal) => T) =>
  runInDurableObject(env.DELIVERIES.getByName(env.REPOSITORY_ID), (_, ctx) =>
    fn(
      new IntegrationLedger(ctx.storage, env.REPOSITORY_ID),
      new Journal(ctx.storage),
    ),
  );

async function prepare(j: Journal, packages = false) {
  const id = await digest(read(revision));
  const { checkpoint, wave } = fixture;
  j.start({ revision: id, checkpoint, wave });
  async function plan(version: number, state: string, decision: unknown) {
    const text = JSON.stringify({
      ...fixture,
      checkpoint: state,
      revision: id,
      decision,
    });
    const hash = await sha256Hex(new TextEncoder().encode(text));
    await j.plan(id, version, text, hash);
    return hash;
  }
  async function finish(version: number, state: string, evidence: string) {
    const { assignment } = await j.dispatch(
      id,
      version,
      Math.floor(Date.now() / 1000) + 300,
      null,
    );
    const run = String(version);
    j.claim(id, version, assignment, run);
    j.verified(id, version, state, evidence, { assignment, run });
  }
  const proposal = { intent: event.intent, base: event.parent, revision };
  if (!packages)
    return {
      ...proposal,
      evidence: await plan(1, checkpoint, { action: "empty" }),
    };
  const sealed = "2".repeat(64),
    evidence = "3".repeat(64);
  await plan(1, checkpoint, { action: "seal" });
  await finish(2, sealed, "4".repeat(64));
  await plan(3, sealed, {
    action: "accept",
    packages: ["lib"],
    repositories: { x86_64: sealed, aarch64: sealed },
  });
  await finish(4, sealed, evidence);
  return { ...proposal, evidence };
}
afterEach(async () => {
  await reset();
});

it("reconciles a lost push once after eviction and fences a competing admission", async () => {
  const other = "5".repeat(64);
  const evidence = await run(async (ledger, j) => {
    ledger.initialize(baseline);
    const admission = await prepare(j, true);
    await ledger.prepare(admission);
    await ledger.prepare({ ...admission, intent: other });
    expect(ledger.latest()).toEqual(baseline);
    return admission.evidence;
  });
  await abortAllDurableObjects();
  await run((ledger) => {
    expect(ledger.confirm(event)).toBe("advanced");
    expect(() => ledger.confirm({ ...event, intent: other })).toThrow("stale");
  });
  await abortAllDurableObjects();
  await run((ledger) => {
    expect(ledger.confirm(event)).toBe("duplicate");
    expect(() => ledger.confirm({ ...event, commit: baseline.commit })).toThrow(
      "Conflicting",
    );
    expect(ledger.latest()).toEqual({
      commit: event.commit,
      tree: event.tree,
      generation: evidence,
    });
  });
});

it("advances main for empty plans while preserving the package generation", async () => {
  await run(async (ledger, j) => {
    ledger.initialize(baseline);
    const admission = await prepare(j);
    await expect(
      ledger.prepare({ ...admission, evidence: baseline.generation }),
    ).rejects.toThrow("evidence");
    await ledger.prepare(admission);
    await ledger.prepare(admission);
    for (const change of [
      { head: baseline.commit },
      { parent: event.head },
      { tree: event.head },
      { pr: "43" },
    ])
      expect(() => ledger.confirm({ ...event, ...change })).toThrow();
    expect(ledger.latest()).toEqual(baseline);
    ledger.confirm(event);
    expect(ledger.latest()?.generation).toBe(baseline.generation);
    await expect(ledger.prepare(admission)).rejects.toThrow("Stale");
  });
});

it("never revives a cancelled enrollment even when preparation arrives late", async () => {
  await run(async (ledger, j) => {
    ledger.initialize(baseline);
    const admission = await prepare(j);
    ledger.cancel(event.intent);
    await expect(ledger.prepare(admission)).rejects.toThrow("Cancelled");
    const intent = "9".repeat(64);
    await ledger.prepare({ ...admission, intent });
    ledger.cancel(intent);
    expect(() => ledger.confirm({ ...event, intent })).toThrow("Cancelled");
    expect(ledger.latest()).toEqual(baseline);
  });
});

it("reconciles a multi-commit rebase from complete linear main history", async () => {
  await run(async (ledger, j) => {
    ledger.initialize(baseline);
    await ledger.prepare(await prepare(j));
    const repo = { id: Number(env.REPOSITORY_ID) };
    const pr = {
      merged: true,
      state: "closed",
      number: 42,
      commits: 2,
      merge_commit_sha: event.commit,
      base: { repo, ref: "main" },
      head: { repo, sha: event.head },
    };
    const middle = "2".repeat(40),
      tip = "3".repeat(40);
    function commit(sha: string, parent: string, tree: string) {
      return {
        sha,
        parents: [{ sha: parent }],
        commit: { tree: { sha: tree } },
      };
    }
    const commits = [
      commit(middle, event.parent, middle),
      commit(event.commit, middle, event.tree),
      commit(tip, event.commit, tip),
    ];
    const range = {
      status: "ahead",
      behind_by: 0,
      ahead_by: 3,
      total_commits: 3,
      base_commit: { sha: event.parent },
      merge_base_commit: { sha: event.parent },
      commits,
    };
    const expected = {
      intent: event.intent,
      parent: event.parent,
      tip,
    };
    for (const delta of [
      { merged: false },
      { commits: 1 },
      { merge_commit_sha: tip },
    ])
      expect(() =>
        reconcileMerge(ledger, expected, { ...pr, ...delta }, range),
      ).toThrow();
    for (const delta of [
      { commits: commits.slice(0, 2) },
      { merge_base_commit: { sha: middle } },
      {
        commits: [
          commits[0],
          commit(event.commit, tip, event.tree),
          commits[2],
        ],
      },
    ])
      expect(() =>
        reconcileMerge(ledger, expected, pr, { ...range, ...delta }),
      ).toThrow();
    expect(ledger.latest()).toEqual(baseline);
    expect(reconcileMerge(ledger, expected, pr, range)).toBe("advanced");
    expect(ledger.latest()?.commit).toBe(event.commit);
    expect(reconcileMerge(ledger, expected, pr, range)).toBe("duplicate");
  });
});
