import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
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

// Seed the remote branch by a real push, so the remote holds the objects.
function moveRemote(gitDir: string, origin: string, oid: string) {
  return sh(["--git-dir", gitDir, "push", origin, `${oid}:refs/heads/main`]);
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

// A second bare repo plays the GitHub remote. The insteadOf rewrite sends
// the fixture https URL to that local path, so no test can reach a network
// and the token stays a dummy.
const FIXTURE_URL = "https://github.com/fixture/repo.git";

async function github(
  t: TestContext,
  token = "dummy-token",
  expiresAt = Date.now() + 3600000,
) {
  const dir = await mkdtemp(join(tmpdir(), "git-remote-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const gitDir = join(dir, "local.git");
  const origin = join(dir, "origin.git");
  assert.equal((await sh(["init", "--bare", gitDir])).status, 0);
  assert.equal((await sh(["init", "--bare", origin])).status, 0);
  assert.equal(
    (
      await sh([
        "--git-dir",
        gitDir,
        "config",
        `url.${origin}.insteadOf`,
        FIXTURE_URL,
      ])
    ).status,
    0,
  );
  const remote = {
    gitDir,
    branch: "main",
    github: { repository: "fixture/repo", token, expiresAt },
  };
  return {
    dir,
    gitDir,
    origin,
    cli: new GitCli(remote),
    missing: new GitCli({
      ...remote,
      github: { repository: "fixture/missing", token, expiresAt },
    }),
  };
}

// Point the missing-repository URL at a local path that does not exist, so
// the invalid repository fails without any network access.
function mapMissing(dir: string) {
  return sh([
    "--git-dir",
    join(dir, "local.git"),
    "config",
    `url.${join(dir, "missing.git")}.insteadOf`,
    "https://github.com/fixture/missing.git",
  ]);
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

test("read returns the remote branch tip over the GitHub transport", async (t) => {
  const { gitDir, origin, cli } = await github(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await moveRemote(gitDir, origin, c1)).status, 0);
  assert.equal(await cli.read(), c1);
  assert.equal((await moveRemote(gitDir, origin, c2)).status, 0);
  assert.equal(await cli.read(), c2);
});

test("push lands a fast-forward on the expected parent only", async (t) => {
  const { gitDir, origin, cli } = await github(t);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  const c3 = await commit(gitDir, "three", c2);
  const side = await commit(gitDir, "side", c1);
  assert.equal((await moveRemote(gitDir, origin, c1)).status, 0);
  assert.equal(await cli.push(intent(c1, c2)), "accepted");
  assert.equal(await cli.read(), c2);
  // The remote moved. A replay on the stale parent and a longer chain
  // both reject without changing the remote.
  assert.equal(await cli.push(intent(c1, c3)), "rejected");
  // The parent matches the remote, but the tip diverges.
  assert.equal(await cli.push(intent(c2, side)), "rejected");
  assert.equal(await cli.read(), c2);
});

test("a server refusal rejects the attempt without changing the branch", async (t) => {
  const { gitDir, origin, cli } = await github(t);
  const parent = await commit(gitDir, "one");
  const tip = await commit(gitDir, "two", parent);
  assert.equal((await moveRemote(gitDir, origin, parent)).status, 0);
  await writeFile(join(origin, "hooks", "pre-receive"), "#!/bin/sh\nexit 1\n", {
    mode: 0o755,
  });
  assert.equal(await cli.push(intent(parent, tip)), "rejected");
  assert.equal(await cli.read(), parent);
});

test("credentials must cover the Git command timeout", async (t) => {
  const { gitDir, origin, cli } = await github(t, "fixture", Date.now() + 5000);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await moveRemote(gitDir, origin, c1)).status, 0);
  assert.equal(await cli.push(intent(c1, c2)), "unavailable");
  await assert.rejects(
    cli.read(),
    /cannot read branch: refresh installation token/,
  );
  assert.equal(await new GitCli({ gitDir: origin, branch: "main" }).read(), c1);
});

test("a lost remote connection during push leaves the outcome unknown", async (t) => {
  const { dir, gitDir, missing } = await github(t);
  assert.equal((await mapMissing(dir)).status, 0);
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  await assert.rejects(missing.read(), /cannot read branch/);
  assert.equal(await missing.push(intent(c1, c2)), "unknown");
});

test("the token never reaches a git command line", async (t) => {
  const { dir, gitDir, origin, cli } = await github(t, "secret-token");
  const c1 = await commit(gitDir, "one");
  const c2 = await commit(gitDir, "two", c1);
  assert.equal((await moveRemote(gitDir, origin, c1)).status, 0);
  const bin = join(dir, "bin");
  await mkdir(bin);
  const log = join(bin, "argv.log");
  // Let ancestry pass, then lose the response to the actual push.
  await writeFile(
    join(bin, "git"),
    `#!/bin/sh\nprintf '%s\n' "$@" >> "${log}"\ncase " $* " in *" merge-base "*) exit 0;; esac\nexit 128\n`,
    { mode: 0o755 },
  );
  const path = process.env.PATH;
  process.env.PATH = `${bin}:${path}`;
  try {
    assert.equal(await cli.push(intent(c1, c2)), "unknown");
  } finally {
    process.env.PATH = path;
  }
  assert.equal(await cli.read(), c1);
  const argv = await readFile(log, "utf8");
  assert.match(argv, /^push$/m);
  assert.ok(
    !argv.includes(
      Buffer.from("x-access-token:secret-token").toString("base64"),
    ),
  );
  assert.ok(!argv.includes("secret-token"), "token leaked to git arguments");
});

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
