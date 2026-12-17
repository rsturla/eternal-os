import { test, type TestContext } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { verifyReleaseChange } from "./release-change.ts";

const recipePath = "packages/basesystem/package.yaml";
const identity = {
  PATH: process.env.PATH,
  GIT_AUTHOR_NAME: "test",
  GIT_AUTHOR_EMAIL: "test@example.com",
  GIT_COMMITTER_NAME: "test",
  GIT_COMMITTER_EMAIL: "test@example.com",
};

let indexes = 0;

function git(args: string[], input?: Buffer) {
  return execFileSync("git", args, {
    env: identity,
    input,
    stdio: "pipe",
  })
    .toString("utf8")
    .trim();
}

async function repo(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "release-change-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const path = join(root, "repo.git");
  git(["init", "--bare", path]);
  return path;
}

type File = { data: string; mode?: string };

function commit(
  repo: string,
  files: Record<string, File>,
  ...parents: string[]
) {
  const index = join(dirname(repo), `index-${++indexes}`);
  const env = { ...identity, GIT_INDEX_FILE: index };
  for (const [path, file] of Object.entries(files)) {
    const oid = execFileSync(
      "git",
      ["--git-dir", repo, "hash-object", "-w", "--stdin"],
      { env, input: Buffer.from(file.data), stdio: "pipe" },
    )
      .toString("utf8")
      .trim();
    execFileSync(
      "git",
      [
        "--git-dir",
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        `${file.mode ?? "100644"},${oid},${path}`,
      ],
      { env, stdio: "pipe" },
    );
  }
  const tree = execFileSync("git", ["--git-dir", repo, "write-tree"], {
    env,
    stdio: "pipe",
  })
    .toString("utf8")
    .trim();
  const args = ["--git-dir", repo, "commit-tree", tree, "-m", "test"];
  for (const parent of parents) args.push("-p", parent);
  return execFileSync("git", args, {
    env: identity,
    stdio: "pipe",
  })
    .toString("utf8")
    .trim();
}

const recipe = (release: string) => `package:
  version: "1"
  release: ${release}
`;

test("accepts only the exact trusted release increment", async (t) => {
  const candidate = await repo(t);
  const trusted = await repo(t);
  const trustedCommit = commit(trusted, {
    [recipePath]: { data: recipe("1") },
  });
  const parent = commit(candidate, {
    [recipePath]: { data: recipe("1") },
  });
  const head = commit(
    candidate,
    { [recipePath]: { data: recipe("2") } },
    parent,
  );
  verifyReleaseChange(candidate, parent, head, trusted, trustedCommit);
});

test("rejects extra edits and invalid release increments", async (t) => {
  const candidate = await repo(t);
  const trusted = await repo(t);
  const trustedCommit = commit(trusted, {
    [recipePath]: { data: recipe("1") },
  });
  const parent = commit(candidate, {
    [recipePath]: { data: recipe("1") },
  });
  const multiEdit = commit(
    candidate,
    {
      [recipePath]: {
        data: recipe("2") + "\n  extra: true\n",
      },
    },
    parent,
  );
  const otherFile = commit(
    candidate,
    {
      [recipePath]: { data: recipe("2") },
      "packages/other/file": { data: "changed\n" },
    },
    parent,
  );
  const wrongIncrement = commit(
    candidate,
    { [recipePath]: { data: recipe("3") } },
    parent,
  );
  const multipleReleases = commit(
    candidate,
    {
      [recipePath]: {
        data: recipe("2") + "  release: 2\n",
      },
    },
    parent,
  );
  for (const head of [multiEdit, otherFile, wrongIncrement, multipleReleases]) {
    assert.throws(() =>
      verifyReleaseChange(candidate, parent, head, trusted, trustedCommit),
    );
  }
});

test("rejects unsafe ancestry, mode, and trusted recipe mismatches", async (t) => {
  const candidate = await repo(t);
  const trusted = await repo(t);
  const trustedCommit = commit(trusted, {
    [recipePath]: { data: recipe("2") },
  });
  const parent = commit(candidate, {
    [recipePath]: { data: recipe("1") },
  });
  const sideBranch = commit(candidate, {
    [recipePath]: { data: recipe("9") },
  });
  const merge = commit(
    candidate,
    { [recipePath]: { data: recipe("2") } },
    parent,
    sideBranch,
  );
  const executable = commit(
    candidate,
    { [recipePath]: { data: recipe("2"), mode: "100755" } },
    parent,
  );
  assert.throws(
    () => verifyReleaseChange(candidate, parent, merge, trusted, trustedCommit),
    /direct child/,
  );
  assert.throws(
    () =>
      verifyReleaseChange(
        candidate,
        parent,
        executable,
        trusted,
        trustedCommit,
      ),
    /invalid release change/,
  );
  assert.throws(
    () =>
      verifyReleaseChange(
        candidate,
        parent,
        commit(candidate, { [recipePath]: { data: recipe("2") } }, parent),
        trusted,
        trustedCommit,
      ),
    /untrusted parent recipe/,
  );
});
