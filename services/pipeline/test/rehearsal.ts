// Stand in for GitHub only. The Git Worker still handles the App token,
// approval queries, conditional mutation and post-landing read-back.
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { execFileSync } from "node:child_process";
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pinRepository, fileDigest } from "../src/channel.ts";
import { intakeRuntime, pullRequest } from "./intake-runtime.ts";
import { rehearsalRuntime, repositoryFiles } from "./rehearsal-runtime.ts";
import { buildReleasePreview } from "./pr-rpm.ts";
import { prepareCandidate } from "../src/prepare-candidate.ts";
import { verifyReleaseChange } from "./release-change.ts";
import { acceptRpm, buildRpm, rpmRoot, stageRpm } from "./local-rpm.ts";
import { runChange } from "../src/one-change.ts";
import { previewBuilder } from "../src/preview-build.ts";
import { pullPreview } from "../src/pull-preview.ts";
import { releaseStore } from "./release-store.ts";

async function sandbox(
  repo: string,
  withdraw: boolean,
  emptyLicense = false,
  advance = false,
) {
  const git = (...args: string[]) =>
    execFileSync("git", args, {
      cwd: repo,
      encoding: "utf8",
      env: { PATH: process.env.PATH, HOME: repo, GIT_CONFIG_NOSYSTEM: "1" },
    }).trim();
  git("init", "-q", "-b", "main");
  git("config", "user.name", "Rehearsal");
  git("config", "user.email", "test@example.invalid");
  for (const path of ["packages/basesystem", "profiles/native.profile.yaml"]) {
    await cp("../../" + path, join(repo, path), { recursive: true });
  }
  if (emptyLicense)
    await writeFile(join(repo, "packages/basesystem/files/LICENSE"), "");
  git("add", "packages", "profiles");
  git("commit", "-qm", "base");
  const parent = git("rev-parse", "HEAD");
  git("switch", "-qc", "change");
  const recipe = join(repo, "packages/basesystem/package.yaml");
  const source = await readFile(recipe, "utf8");
  await writeFile(
    recipe,
    source.replace(
      /^(  release: )([0-9]+)$/m,
      (_, prefix, n) => prefix + (Number(n) + 1),
    ),
  );
  git("commit", "-qam", "bump basesystem release");
  const head = git("rev-parse", "HEAD");
  git("update-ref", "refs/pull/1/head", head);
  const main = () => git("rev-parse", "refs/heads/main");
  if (advance) {
    git("switch", "-q", "main");
    await writeFile(join(repo, "README.md"), "unrelated main change");
    git("add", "README.md");
    git("commit", "-qm", "advance main");
  }
  const base = main();
  const expected = advance ? prepareCandidate(repo, base, head) : head;
  let pushes = 0;
  const github = async (request: Request) => {
    if (request.url.startsWith("https://api.github.com/app/installations/"))
      return Response.json(
        {
          token: "mock",
          expires_at: new Date(Date.now() + 3600000).toISOString(),
        },
        { status: 201 },
      );
    assert.equal(request.url, "https://api.github.com/graphql");
    assert.equal(request.headers.get("Authorization"), "Bearer mock");
    const { query, variables } = (await request.json()) as {
      query: string;
      variables: {
        p0?: number;
        input?: {
          clientMutationId: string;
          refUpdates: unknown[];
          repositoryId: string;
        };
      };
    };
    if (query.includes("pullRequest(")) {
      assert.equal(variables.p0, 1);
      const p0 = {
        state: main() === head ? "MERGED" : "OPEN",
        isDraft: false,
        baseRefName: "main",
        headRefOid: head,
        reviewDecision:
          withdraw && main() === head ? "REVIEW_REQUIRED" : "APPROVED",
        author: { login: "author" },
        latestOpinionatedReviews: {
          pageInfo: { hasNextPage: false },
          nodes: [
            {
              state: "APPROVED",
              commit: { oid: head },
              author: { __typename: "User", login: "reviewer" },
            },
          ],
        },
      };
      return Response.json({ data: { repository: { id: "R_exact", p0 } } });
    }
    if (variables.input) {
      assert.equal(++pushes, 1);
      const { clientMutationId, repositoryId, refUpdates } = variables.input;
      assert.equal(repositoryId, "R_exact");
      assert.deepEqual(refUpdates, [
        {
          name: "refs/heads/main",
          beforeOid: base,
          afterOid: expected,
          force: false,
        },
      ]);
      git("update-ref", "refs/heads/main", expected, base);
      return Response.json({ data: { updateRefs: { clientMutationId } } });
    }
    return Response.json({
      data: {
        node: {
          ref: { prefix: "refs/heads/", name: "main", target: { oid: main() } },
        },
      },
    });
  };
  return {
    github,
    base,
    expected,
    main,
    parent,
    head,
    revoke: () => {
      withdraw = true;
    },
    approve: () => {
      withdraw = false;
    },
  };
}

for (const scenario of ["immediate", "missed", "withdrawn"]) {
  const withdraw = scenario === "withdrawn";
  const title = withdraw
    ? "late withdrawal retains evidence and blocks RPM publication"
    : scenario === "missed"
      ? "cron publishes after a missed landing notification"
      : "one basesystem change lands and publishes the exact tested RPM";
  test(title, async (t) => {
    const repo = await mkdtemp(join(tmpdir(), "pipeline-rehearsal-"));
    t.after(() => rm(repo, { recursive: true, force: true }));
    const { github, main, parent, head, revoke, approve } = await sandbox(
      repo,
      withdraw,
    );
    const pr = pullRequest(parent, head);
    const intake = await intakeRuntime(async () => Response.json(pr));
    t.after(() => intake.dispose());
    assert.equal(await intake.deliver(pr), 202);
    const { change } = await intake.settled();
    assert.ok(change);
    // Only this local fixture owns the prepared commit and can hand it to the writer.
    assert.deepEqual(change, { pr: 1, parent, head, policy: "a".repeat(64) });
    const runtime = await rehearsalRuntime(github);
    t.after(() => runtime.dispose());
    const { writer, validator, sign } = runtime;
    await writer.initialize();
    const destination = join(repo, "staging");
    const dir = join(repo, "verified");
    const inputs = {
      repositoryId: "1",
      branch: "main",
      fixture: parent,
      change,
    };
    const { privateKey, publicKey } = generateKeyPairSync("ed25519");
    const preview = await releaseStore(dir, inputs, {
      replicas: runtime.replicas,
      receiptKey: privateKey,
    }).preview(
      { change, version: 1 },
      async () => change,
      (work) =>
        buildReleasePreview(work, { local: repo }, change, {
          repo,
          commit: parent,
        }),
    );
    assert.equal(preview.reused, false);
    // Lose the entire first runner's cache. Admission has only the pins and receipt.
    await rm(dir, { recursive: true });
    const restarted = releaseStore(join(repo, "admission"), inputs, {
      replicas: runtime.replicas,
      receiptKey: publicKey,
    });
    const outcome = await runChange(change, {
      writer,
      validator,
      sign,
      build: (candidate) =>
        restarted.forCandidate(candidate, { local: repo }, repo),
      prepareRelease: async (admission, rpm) => {
        assert.equal(admission.snapshot, preview.snapshot);
        assert.equal(main(), parent);
        await assert.rejects(
          stageRpm(rpm, "0".repeat(64), destination),
          /RPM digest mismatch/,
        );
        await stageRpm(rpm, admission.snapshot, destination);
        const files = await repositoryFiles(destination);
        await runtime.channel.stage(
          admission.attempt,
          admission.snapshot,
          files,
        );
        await runtime.tick();
        assert.equal((await runtime.channel.status()).current, null);
        await rm(destination, { recursive: true });
      },
      // Simulate a dropped notification in one run.
      reconcile:
        scenario === "missed" ? async () => {} : runtime.channel.reconcile,
    });
    assert.equal(main(), head);
    if (withdraw) {
      await runtime.tick();
      assert.equal(outcome, "frozen");
      assert.equal((await runtime.channel.status()).generation, 0);
      const status = await writer.status();
      assert.equal(status.base, parent);
      assert.ok(status.frozen);
      assert.equal(status.frozen.tip, head);
      assert.deepEqual(
        await runtime.record(head),
        await validator.ready(status.frozen.id),
      );
      await assert.rejects(readFile(destination), { code: "ENOENT" });
      return;
    }
    assert.equal(outcome, "landed");
    assert.deepEqual(await runtime.record(head), await validator.ready(1));
    if (scenario === "missed") {
      assert.equal((await runtime.channel.status()).current, null);
      revoke();
      await assert.rejects(
        runtime.channel.reconcile(),
        /release checks failed/,
      );
      assert.equal((await runtime.channel.status()).current, null);
      approve();
    } else {
      assert.equal((await runtime.channel.status()).generation, 1);
    }
    await runtime.tick();
    const state = await runtime.channel.status();
    assert.equal(state.generation, 1);
    const pointer = await pinRepository(
      runtime.reader,
      runtime.releaseKey,
      "test",
      1,
    );
    assert.equal(pointer.tip, head);
    assert.equal(pointer.snapshot, preview.snapshot);
    assert.ok(pointer.paths.includes("repodata/repomd.xml"));
    assert.equal(pointer.generation, state.generation);
    for (const path of pointer.paths) {
      const bytes = await pointer.file(path);
      if (path.endsWith(".rpm"))
        assert.equal(await fileDigest(bytes), preview.snapshot);
    }
    t.diagnostic("Published " + head + " and RPM sha256:" + pointer.snapshot);
  });
}

test(
  "a signed webhook automatically builds the trusted preview without landing",
  { timeout: 30000 },
  async (t) => {
    const repo = await mkdtemp(join(tmpdir(), "pipeline-preview-"));
    t.after(() => rm(repo, { recursive: true, force: true }));
    const { main, parent, head } = await sandbox(repo, false);
    const pr = pullRequest(parent, head);
    const work = join(repo, "build");
    await mkdir(work);
    const completed = Promise.withResolvers<{
      root: string;
      snapshot: string;
    } | null>();
    let builds = 0;
    const intake = await intakeRuntime(
      async () => Response.json(pr),
      undefined,
      {
        consume: async (message) => {
          await consume(message).then(completed.resolve, completed.reject);
        },
      },
    );
    t.after(() => intake.dispose());
    const consume = previewBuilder({
      current: intake.current,
      build: async (change) => {
        // This runner accepts only the exact commit created by sandbox() above.
        assert.deepEqual(change, {
          pr: 1,
          parent,
          head,
          policy: "a".repeat(64),
        });
        builds++;
        return buildRpm(repo, head, work);
      },
    });
    assert.equal(await intake.deliver(pr), 202);
    assert.equal((await intake.settled()).state, "ready");
    const receipt = await completed.promise;
    assert.ok(receipt);
    assert.match(receipt.snapshot, /^[a-f0-9]{64}$/);
    assert.equal(builds, 1);
    assert.equal(main(), parent);
    await assert.rejects(readFile(join(repo, "staging/repodata/repomd.xml")), {
      code: "ENOENT",
    });
    t.diagnostic("Preview RPM sha256:" + receipt.snapshot);
  },
);

test("the sandbox fetches the exact PR release bump and rechecks it before acknowledgement", async (t) => {
  const repo = await mkdtemp(join(tmpdir(), "pipeline-smoke-"));
  t.after(() => rm(repo, { recursive: true, force: true }));
  const { head, parent, main } = await sandbox(repo, false);
  const expected = {
    pr: 1,
    parent,
    head,
    policy: "a".repeat(64),
  };
  // Both builds use the same trusted inputs. Only the recipe commit changes.
  const baseline = join(repo, "baseline");
  await mkdir(baseline);
  const original = await buildRpm(repo, parent, baseline, {
    repo,
    commit: parent,
  });
  const steps: string[] = [];
  const dir = join(repo, "verified");
  const inputs = {
    repositoryId: "1",
    branch: "main",
    fixture: parent,
    change: expected,
  };
  const store = releaseStore(dir, inputs);
  const run = (message: unknown) =>
    store.preview(
      message,
      async (pr) => {
        assert.equal(pr, 1);
        steps.push("read");
        return expected;
      },
      async (work) => {
        steps.push("build");
        const built = await buildReleasePreview(
          work,
          { local: repo },
          expected,
          {
            repo,
            commit: parent,
          },
        );
        assert.notEqual(
          built.root,
          original.root,
          "input root must bind the PR recipe commit",
        );
        assert.notEqual(
          built.snapshot,
          original.snapshot,
          "release bump must change the RPM",
        );
        assert.equal(
          execFileSync(
            "rpm",
            ["-qp", "--qf", "[%{FILEMODES:perms}]", built.rpm],
            { encoding: "utf8" },
          ),
          "-rw-r--r--",
        );
        const release = execFileSync(
          "rpm",
          ["-qp", "--qf", "%{RELEASE}", built.rpm],
          { encoding: "utf8" },
        );
        const recipe = await readFile(
          join(repo, "packages/basesystem/package.yaml"),
          "utf8",
        );
        assert.equal(
          release,
          recipe.match(/^  release: (\d+)$/m)?.[1] + ".eternal",
        );
        t.diagnostic("Built basesystem release " + release + " from " + head);
        return built;
      },
    );
  const body = Buffer.from(
    JSON.stringify({ change: expected, version: 1 }),
  ).toString("base64");
  const consumed = await pullPreview(
    { account: "a".repeat(32), queue: "b".repeat(32), token: "test" },
    async (message) => {
      const receipt = await run(message);
      assert.match(receipt.snapshot, /^[a-f0-9]{64}$/);
    },
    async (url, init) => {
      if (String(url).endsWith("/pull")) {
        steps.push("pull");
        return Response.json({
          success: true,
          result: {
            messages: [{ id: "d".repeat(32), body, lease_id: "lease" }],
          },
        });
      }
      steps.push("ack");
      assert.deepEqual(JSON.parse(String(init?.body)), {
        acks: [{ lease_id: "lease" }],
        retries: [],
      });
      return Response.json({
        success: true,
        result: { ackCount: 1, retryCount: 0 },
      });
    },
  );
  assert.equal(consumed, true);
  assert.deepEqual(steps, ["pull", "read", "build", "read", "ack"]);
  const cached = execFileSync(
    process.execPath,
    ["test/replay-preview.ts", dir, JSON.stringify(inputs)],
    {
      encoding: "utf8",
      env: {
        PATH: process.env.PATH,
        RPMX: process.env.RPMX,
        RPMX_SHA256: process.env.RPMX_SHA256,
      },
    },
  );
  const candidate = {
    attempt: 2,
    policy: expected.policy,
    parent,
    commits: [head],
    heads: [{ pr: 1, head }],
  };
  await assert.rejects(
    store.forCandidate({ ...candidate, parent: head }, { local: repo }, repo),
    /does not match/,
  );
  const saved = await store.load();
  assert.ok(saved);
  assert.equal(saved.snapshot, cached);
  const other = releaseStore(join(repo, "withdrawn"), inputs);
  let reads = 0;
  await assert.rejects(
    other.preview(
      { change: expected, version: 1 },
      async () => (++reads === 1 ? expected : null),
      async () => saved,
    ),
    /stale/,
  );
  assert.equal(await other.load(), null);
  await writeFile(saved.rpm, "corrupt");
  await assert.rejects(store.load());
  await assert.rejects(
    store.preview(
      { change: expected, version: 3 },
      async () => null,
      async () => saved,
    ),
    /stale/,
  );
  assert.equal(main(), parent);
});

test("the recipe license test blocks admission even for two identical builds", async (t) => {
  const repo = await mkdtemp(join(tmpdir(), "acceptance-rehearsal-"));
  t.after(() => rm(repo, { recursive: true, force: true }));
  const { github, main, parent, head } = await sandbox(repo, false, true);
  const runtime = await rehearsalRuntime(github);
  t.after(() => runtime.dispose());
  await runtime.writer.initialize();
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const change = { pr: 1, parent, head, policy: runtime.policy };
  const inputs = { repositoryId: "1", branch: "main", fixture: parent, change };
  const source = { local: repo };
  const work = join(repo, "first");
  await mkdir(work);
  const built = await buildReleasePreview(work, source, change, {
    repo,
    commit: parent,
  });
  await runtime.replicas.replicate(
    { ...inputs, tool: process.env.RPMX_SHA256! },
    built,
    privateKey,
  );
  const reader = releaseStore(join(repo, "reader"), inputs, {
    replicas: runtime.replicas,
    receiptKey: publicKey,
  });
  await assert.rejects(
    runChange(change, {
      writer: runtime.writer,
      validator: runtime.validator,
      build: (candidate) => reader.forCandidate(candidate, source, repo),
      sign: async () => assert.fail("unexpected admission signing"),
      prepareRelease: async () => assert.fail("unexpected staging"),
      reconcile: async () => assert.fail("unexpected publication"),
    }),
    /license: failed/,
  );
  assert.equal((await runtime.writer.status()).head, undefined);
  assert.equal(main(), parent);
});

test("a forged receipt or a valid signature on the wrong RPM stops admission", async (t) => {
  const repo = await mkdtemp(join(tmpdir(), "receipt-rehearsal-"));
  t.after(() => rm(repo, { recursive: true, force: true }));
  const { github, main, parent, head } = await sandbox(repo, false);
  const runtime = await rehearsalRuntime(github);
  t.after(() => runtime.dispose());
  await runtime.writer.initialize();
  const { publicKey, privateKey } = generateKeyPairSync("ed25519");
  const change = { pr: 1, parent, head, policy: runtime.policy };
  const inputs = { repositoryId: "1", branch: "main", fixture: parent, change };

  // Simulate a compromised builder signing the prior release as the candidate.
  const work = join(repo, "old-release");
  await mkdir(work);
  const old = await buildRpm(repo, parent, work);
  await runtime.replicas.replicate(
    { ...inputs, tool: process.env.RPMX_SHA256! },
    { ...old, root: rpmRoot(head, parent) },
    privateKey,
  );
  for (const [receiptKey, reason] of [
    [generateKeyPairSync("ed25519").publicKey, /invalid build receipt/],
    [publicKey, /independent RPM rebuild mismatch/],
  ] as const) {
    const reader = releaseStore(join(repo, "reader"), inputs, {
      replicas: runtime.replicas,
      receiptKey,
    });
    await assert.rejects(
      runChange(change, {
        writer: runtime.writer,
        validator: runtime.validator,
        build: (candidate) =>
          reader.forCandidate(candidate, { local: repo }, repo),
        sign: async () => assert.fail("unexpected admission signing"),
        prepareRelease: async () => assert.fail("unexpected staging"),
        reconcile: async () => assert.fail("unexpected publication"),
      }),
      reason,
    );
    const status = await runtime.writer.status();
    assert.equal(status.head, undefined);
    assert.equal(status.intent, undefined);
    assert.equal(main(), parent);
  }
});

test("a behind PR lands and publishes the rebuilt candidate with the original review", async (t) => {
  const repo = await mkdtemp(join(tmpdir(), "prepared-release-"));
  t.after(() => rm(repo, { recursive: true, force: true }));
  const { github, base, expected, parent, head, main } = await sandbox(
    repo,
    false,
    false,
    true,
  );
  assert.notEqual(expected, head);
  const runtime = await rehearsalRuntime(github);
  t.after(() => runtime.dispose());
  await runtime.writer.initialize();
  const outcome = await runChange(
    { pr: 1, head, parent, policy: "a".repeat(64) },
    {
      writer: runtime.writer,
      validator: runtime.validator,
      sign: runtime.sign,
      prepare: async (current, reviewed) =>
        prepareCandidate(repo, current, reviewed),
      build: async (candidate) => {
        assert.deepEqual(candidate.heads, [{ pr: 1, head }]);
        assert.deepEqual(candidate.commits, [expected]);
        assert.equal(candidate.parent, base);
        verifyReleaseChange(repo, base, expected, repo, parent);
        async function build(dir: string) {
          const work = join(repo, dir);
          await mkdir(work);
          return buildRpm(repo, expected, work, { repo, commit: parent });
        }
        const first = await build("first");
        const second = await build("second");
        assert.equal(first.root, rpmRoot(expected, parent));
        assert.equal(first.root, second.root);
        assert.deepEqual(await readFile(first.rpm), await readFile(second.rpm));
        await acceptRpm(join(repo, "second"), second.rpm);
        return first;
      },
      prepareRelease: async (admission, rpm) => {
        const destination = join(repo, "release");
        await stageRpm(rpm, admission.snapshot, destination);
        await runtime.channel.stage(
          admission.attempt,
          admission.snapshot,
          await repositoryFiles(destination),
        );
      },
      reconcile: runtime.channel.reconcile,
    },
  );
  assert.equal(outcome, "landed");
  assert.equal(main(), expected);
  assert.equal((await runtime.writer.status()).base, expected);
  assert.deepEqual(
    await runtime.record(expected),
    await runtime.validator.ready(1),
  );
  assert.equal(
    (await pinRepository(runtime.reader, runtime.releaseKey, "test", 1)).tip,
    expected,
  );
});
