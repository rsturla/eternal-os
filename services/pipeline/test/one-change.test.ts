import assert from "node:assert/strict";
import { test } from "node:test";
import { runChange } from "../src/one-change.ts";
import type { Candidate } from "../src/evidence.ts";
import type {
  BuildResult,
  ChangeServices,
  QueueStatus,
  WriterService,
} from "../src/one-change.ts";
import type { Proof } from "../src/evidence.ts";

const policy = "a".repeat(64);
const parent = "0".repeat(40);
const head = "1".repeat(40);
const otherHead = "2".repeat(40);
const root = "3".repeat(64);
const snapshot = "4".repeat(64);
const rpm = "/tmp/exact.rpm";
const proof: Proof = { review: "review", verification: "verification" };

interface Fixture {
  services: ChangeServices;
  calls: string[];
  invalidated: number;
  failBuild: (error?: Error) => void;
  failSign: (error?: Error) => void;
  failStage: (error?: Error) => void;
  failAdmit: (error?: Error) => void;
}

function fixture(): Fixture {
  const calls: string[] = [];
  let version = 0;
  let base = parent;
  let currentHead: { id: number; tip: string } | undefined;
  let invalidated = 0;
  let buildError: Error | undefined;
  let signError: Error | undefined;
  let stageError: Error | undefined;
  let admitError: Error | undefined;

  const status = (): QueueStatus => ({
    version,
    base,
    parent,
    head: currentHead,
    intent: undefined,
    frozen: undefined,
  });

  const writer: WriterService = {
    status: async () => {
      calls.push("status");
      return status();
    },
    propose: async (incomingVersion: number, input: unknown) => {
      calls.push("propose");
      if (incomingVersion !== version) throw new Error("queue changed");
      const proposal = input as Omit<Candidate, "attempt">;
      version = 1;
      currentHead = { id: 1, tip: proposal.commits[0]! };
      return { ...proposal, attempt: 1 };
    },
    invalidate: async () => {
      calls.push("invalidate");
      invalidated = 1;
      currentHead = undefined;
      version = 2;
      return 1;
    },
    admit: async () => {
      calls.push("admit");
      if (admitError) throw admitError;
      base = head;
      return "landed";
    },
  };

  const result: BuildResult = { root, snapshot, rpm };
  return {
    calls,
    get invalidated() {
      return invalidated;
    },
    services: {
      writer,
      validator: {
        stage: async (attempt: number, incomingProof: Proof) => {
          calls.push("stage");
          assert.equal(attempt, 1);
          assert.equal(incomingProof, proof);
          if (stageError) throw stageError;
        },
      },
      sign: async (admission) => {
        calls.push("sign");
        assert.deepEqual(admission, {
          parent,
          policy,
          commits: [head],
          heads: [{ pr: 1, head }],
          attempt: 1,
          root,
          snapshot,
        });
        if (signError) throw signError;
        return proof;
      },
      build: async (candidate) => {
        calls.push("build");
        assert.deepEqual(candidate, {
          parent,
          policy,
          commits: [head],
          heads: [{ pr: 1, head }],
          attempt: 1,
        });
        if (buildError) throw buildError;
        return result;
      },
      reconcile: async () => {
        calls.push("publish");
      },
      prepareRelease: async (admission, incomingRpm) => {
        calls.push("prepareRelease");
        assert.equal(admission.root, root);
        assert.equal(admission.snapshot, snapshot);
        assert.equal(incomingRpm, rpm);
      },
    },
    failBuild(error = new Error("build failed")) {
      buildError = error;
    },
    failSign(error = new Error("sign failed")) {
      signError = error;
    },
    failStage(error = new Error("stage failed")) {
      stageError = error;
    },
    failAdmit(error = new Error("uncertain admit")) {
      admitError = error;
    },
  };
}

test("one change lands and publishes only the exact tested candidate", async () => {
  const { services, calls } = fixture();
  assert.equal(
    await runChange({ pr: 1, head, parent, policy }, services),
    "landed",
  );
  assert.deepEqual(calls, [
    "status",
    "propose",
    "build",
    "prepareRelease",
    "sign",
    "stage",
    "admit",
    "status",
    "publish",
  ]);
});

test("a stale parent is rejected before proposing", async () => {
  const { services, calls } = fixture();
  await assert.rejects(
    runChange({ pr: 1, head, parent: otherHead, policy }, services),
    /stale parent/,
  );
  assert.deepEqual(calls, ["status"]);
});

test("build, sign, and stage failures invalidate the unsent attempt", async () => {
  for (const fail of ["failBuild", "failSign", "failStage"] as const) {
    const testFixture = fixture();
    testFixture[fail]();
    await assert.rejects(
      runChange({ pr: 1, head, parent, policy }, testFixture.services),
      /failed/,
    );
    assert.equal(testFixture.invalidated, 1);
    assert.equal(testFixture.calls.includes("admit"), false);
    assert.equal(testFixture.calls.includes("publish"), false);
  }
});

test("a refused cleanup preserves the original preparation error", async () => {
  const f = fixture();
  const original = new Error("stage failed");
  const cleanup = new Error("resolve push first");
  f.failStage(original);
  f.services.writer.invalidate = async () => {
    throw cleanup;
  };
  await assert.rejects(
    runChange({ pr: 1, head, parent, policy }, f.services),
    (error) => {
      assert.ok(error instanceof AggregateError);
      assert.equal(error.cause, original);
      assert.deepEqual(error.errors, [original, cleanup]);
      return true;
    },
  );
  assert.equal(f.calls.includes("admit"), false);
  assert.equal(f.calls.includes("publish"), false);
});

test("an uncertain admit is never invalidated or published", async () => {
  const f = fixture();
  f.failAdmit();
  await assert.rejects(
    runChange({ pr: 1, head, parent, policy }, f.services),
    /uncertain admit/,
  );
  assert.equal(f.invalidated, 0);
  assert.equal(f.calls.includes("publish"), false);
});

test("the coordinator never publishes or requests invalidation after an unconfirmed outcome", async () => {
  for (const outcome of [
    "locked",
    "frozen",
    "unavailable",
    "expired",
    "rejected",
  ] as const) {
    const f = fixture();
    f.services.writer.admit = async () => outcome;
    assert.equal(
      await runChange({ pr: 1, head, parent, policy }, f.services),
      outcome,
    );
    assert.equal(f.invalidated, 0);
    assert.equal(f.calls.includes("publish"), false);
  }
});

test("publication stops if the base moved after landing", async () => {
  const { services, calls } = fixture();
  const status = services.writer.status;
  services.writer.status = async () => {
    const state = await status();
    return state.base === head ? { ...state, base: otherHead } : state;
  };
  await assert.rejects(
    runChange({ pr: 1, head, parent, policy }, services),
    /no longer current/,
  );
  assert.equal(calls.includes("publish"), false);
});

test("a queued successor does not block publication of the confirmed base", async () => {
  const { services, calls } = fixture();
  const status = services.writer.status;
  services.writer.status = async () => {
    const state = await status();
    return state.base === head
      ? { ...state, parent: otherHead, head: { id: 2, tip: otherHead } }
      : state;
  };
  await runChange({ pr: 1, head, parent, policy }, services);
  assert.equal(calls.at(-1), "publish");
});

test("a failed repository handoff prevents signing and admission", async () => {
  const f = fixture();
  f.services.prepareRelease = async () => {
    throw new Error("repository unavailable");
  };
  await assert.rejects(
    runChange({ pr: 1, head, parent, policy }, f.services),
    /repository unavailable/,
  );
  assert.deepEqual(f.calls, ["status", "propose", "build", "invalidate"]);
});

test("base movement before reservation reprepares only the candidate, once", async () => {
  const { services, calls } = fixture();
  const status = services.writer.status;
  const prepared: string[] = [];
  const reviewed = "6".repeat(40);
  services.writer.status = async () => {
    const state = await status();
    return prepared.length ? state : { ...state, base: otherHead };
  };
  services.prepare = async (base, original) => {
    assert.equal(original, reviewed);
    prepared.push(base);
    return base === parent ? head : "5".repeat(40);
  };
  services.resolveRpmRun = async (pr, sha) => {
    assert.equal(pr, 1);
    assert.equal(sha, reviewed);
    return 777;
  };
  const check = (candidate: Candidate) => {
    assert.equal(candidate.parent, parent);
    assert.deepEqual(candidate.commits, [head]);
    assert.deepEqual(candidate.heads, [{ pr: 1, head: reviewed, rpmRun: 777 }]);
  };
  services.build = async (c) => {
    check(c);
    return { root, snapshot, rpm };
  };
  services.sign = async (a) => {
    check(a);
    return proof;
  };
  assert.equal(
    await runChange(
      { pr: 1, head: reviewed, parent: otherHead, policy },
      services,
    ),
    "landed",
  );
  assert.deepEqual(prepared, [otherHead, parent]);
  assert.equal(calls.filter((c) => c === "admit").length, 1);
  assert.equal(calls.at(-1), "publish");
});
test("a preparation conflict or busy queue never reserves an attempt", async () => {
  const { services, calls } = fixture();
  const change = { pr: 1, head, parent: otherHead, policy };
  services.prepare = async () => {
    throw new Error("conflict");
  };
  await assert.rejects(runChange(change, services), /conflict/);
  const status = services.writer.status;
  services.prepare = async () => {
    services.writer.status = async () => ({ ...(await status()), intent: 2 });
    return head;
  };
  await assert.rejects(runChange(change, services), /idle queue/);
  assert.deepEqual(calls, ["status", "status", "status"]);
});
