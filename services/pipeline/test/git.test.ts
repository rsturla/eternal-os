import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { GitCli, type Intent } from "../src/git.ts";

// The empty tree object is a fixed Git constant. It needs no object file.
const EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904";
const identity = {
  ...process.env,
  GIT_AUTHOR_NAME: "test",
  GIT_AUTHOR_EMAIL: "test@example.com",
  GIT_COMMITTER_NAME: "test",
  GIT_COMMITTER_EMAIL: "test@example.com",
};

function sh(args: string[], env = process.env) {
  return new Promise<{ status: number | null; stdout: string; stderr: string }>(
    (resolve) => {
      execFile("git", args, { env }, (error, stdout, stderr) => {
        resolve({
          status: error
            ? typeof error.code === "number"
              ? error.code
              : null
            : 0,
          stdout: String(stdout),
          stderr: String(stderr),
        });
      });
    },
  );
}

function commit(gitDir: string, message: string, parent?: string) {
  const args = ["--git-dir", gitDir, "commit-tree", EMPTY_TREE, "-m", message];
  if (parent) args.push("-p", parent);
  return sh(args, identity).then((r) => {
    assert.equal(r.status, 0, r.stderr);
    return r.stdout.trim();
  });
}

// Move the branch outside the adapter to act as an independent writer.
function move(gitDir: string, branch: string, oid: string) {
  return sh(["--git-dir", gitDir, "update-ref", `refs/heads/${branch}`, oid]);
}

async function repo(t: TestContext, branch = "main", timeoutMs?: number) {
  const dir = await mkdtemp(join(tmpdir(), "git-cli-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const gitDir = join(dir, "repo.git");
  const init = await sh(["init", "--bare", gitDir]);
  assert.equal(init.status, 0, init.stderr);
  const remote =
    timeoutMs === undefined
      ? { gitDir, branch }
      : { gitDir, branch, commandTimeoutMs: timeoutMs };
  return { dir, gitDir, cli: new GitCli(remote) };
}

function intent(
  parent: string,
  tip: string,
  sendBefore = Date.now() + 60_000,
): Intent {
  return { attempt: 1, parent, tip, sendBefore };
}

test("read returns the configured branch tip", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  assert.equal(await cli.read(), c1);
  await assert.rejects(
    new GitCli({ gitDir, branch: "nope" }).read(),
    /cannot read branch/,
  );
});

test("push lands only the exact fast-forward", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  const c3 = await commit(gitDir, "three", c2);
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  assert.equal(await cli.push(intent(c1, c2)), "accepted");
  assert.equal(await cli.read(), c2);
  // The parent moved already. Both a replay and a longer chain reject.
  assert.equal(await cli.push(intent(c1, c2)), "rejected");
  assert.equal(await cli.push(intent(c1, c3)), "rejected");
  assert.equal(await cli.read(), c2);
});

test("push rejects a tip that is not a descendant", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  const side = await commit(gitDir, "side", c1);
  assert.equal((await move(gitDir, "main", c2)).status, 0);
  // The expected parent matches, but the tip diverges. The ancestry check
  // must reject it before the conditional update.
  assert.equal(await cli.push(intent(c2, side)), "rejected");
  assert.equal(await cli.read(), c2);
});

test("an expired intent is never sent", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  assert.equal(await cli.push(intent(c1, c2, Date.now() - 1)), "expired");
  assert.equal(await cli.push(intent(c1, c2, Date.now())), "expired");
  assert.equal(await cli.read(), c1);
});

test("a repository that cannot answer prevents dispatch", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "git-cli-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const cli = new GitCli({ gitDir: join(dir, "missing.git"), branch: "main" });
  assert.equal(
    await cli.push(intent("a".repeat(40), "b".repeat(40))),
    "unavailable",
  );
});

test("a tip missing from the repository prevents dispatch", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  assert.equal(await cli.push(intent(c1, "f".repeat(40))), "unavailable");
});

// These serial tests temporarily change PATH in this test file’s process.
test("a missing git binary prevents dispatch and changes nothing", async (t) => {
  const { gitDir, cli } = await repo(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  const path = process.env.PATH;
  process.env.PATH = "/nonexistent";
  try {
    assert.equal(await cli.push(intent(c1, c2)), "unavailable");
  } finally {
    process.env.PATH = path;
  }
  assert.equal(await cli.read(), c1);
});

test("an interrupted update has an unknown outcome", async (t) => {
  const { dir, gitDir, cli } = await repo(t, "main", 250);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await move(gitDir, "main", c1)).status, 0);
  const bin = join(dir, "bin");
  await mkdir(bin);
  await writeFile(
    join(bin, "git"),
    '#!/bin/sh\nif [ "$3" = merge-base ]; then exit 0; fi\nexec sleep 5\n',
    {
      mode: 0o755,
    },
  );
  const path = process.env.PATH;
  process.env.PATH = `${bin}:${path}`;
  try {
    assert.equal(await cli.push(intent(c1, c2)), "unknown");
  } finally {
    process.env.PATH = path;
  }
  assert.equal(await cli.read(), c1);
});

test("push rejects an invalid intent before any git call", async (t) => {
  const { cli } = await repo(t);
  const valid = intent("a".repeat(40), "b".repeat(40));
  await assert.rejects(
    cli.push({ ...valid, sendBefore: NaN }),
    /invalid deadline/,
  );
  await assert.rejects(cli.push({ ...valid, attempt: 0 }), /invalid attempt/);
  await assert.rejects(
    cli.push(intent("not-an-oid", "b".repeat(40))),
    /invalid object ids/,
  );
});

test("Git targets require an absolute path and a plain branch name", () => {
  assert.throws(() => new GitCli({ gitDir: ".", branch: "main" }), /absolute/);
  for (const branch of [
    "-x",
    "a..b",
    "a.lock",
    "a@{1}",
    "a//b",
    "a/.b",
    "a.lock/b",
  ]) {
    assert.throws(
      () => new GitCli({ gitDir: tmpdir(), branch }),
      /unsafe branch/,
    );
  }
});

test("only one concurrent update can land on the same parent", async (t) => {
  const { gitDir, cli } = await repo(t);
  const parent = await commit(gitDir, "base");
  const tips = [
    await commit(gitDir, "one", parent),
    await commit(gitDir, "two", parent),
  ];
  assert.equal((await move(gitDir, "main", parent)).status, 0);
  const results = await Promise.all(
    tips.map((tip) => cli.push(intent(parent, tip))),
  );
  assert.equal(await cli.read(), tips[results.indexOf("accepted")]);
  assert.deepEqual(results.sort(), ["accepted", "rejected"]);
});
