// Local fixture only. Package the committed license without executing recipe scripts.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  copyFile,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import assert from "node:assert/strict";

const rpmx = process.env.RPMX;
assert.ok(rpmx, "use npm run rehearse to check the pinned rpmx");
// rpmx forbids --offline with --stage. Isolate both packaging and indexing.
const isolated = ["--user", "--map-root-user", "--net", "--", rpmx];
const recipePath = "packages/basesystem/package.yaml";
const profilePath = "profiles/native.profile.yaml";
const licensePath = "packages/basesystem/files/LICENSE";
const payloadPath = "usr/share/licenses/basesystem/LICENSE";

function commands(cwd: string) {
  const env = {
    PATH: process.env.PATH,
    HOME: cwd,
    TMPDIR: cwd,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_NO_REPLACE_OBJECTS: "1",
  };
  return (cmd: string, args: string[], input?: Buffer) =>
    execFileSync(cmd, args, { cwd, env, input, stdio: "pipe" });
}

function digest(bytes: Buffer) {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function buildRpm(repo: string, commit: string, work: string) {
  assert.match(commit, /^[0-9a-f]{40}$/);
  const run = commands(work);
  const inputs = [recipePath, profilePath, licensePath];
  const paths = [recipePath, profilePath, "stage/" + payloadPath];
  for (const [index, path] of inputs.entries()) {
    const file = join(work, paths[index]!);
    await mkdir(dirname(file), { recursive: true });
    await writeFile(
      file,
      run("git", ["-C", repo, "show", commit + ":" + path]),
    );
  }
  const recipe = await readFile(join(work, recipePath), "utf8");
  const release = recipe.match(/^  release: (\d+)$/m)?.[1];
  const version = recipe.match(/^  version: "([^"]+)"$/m)?.[1];
  assert.ok(release && version);
  const args = [
    "build",
    recipePath,
    "--profile",
    profilePath,
    "--stage",
    "stage",
    "--output",
    "output",
    "--no-tests",
    "--no-index",
  ];
  run("unshare", [...isolated, ...args]);
  const files = (
    await readdir(join(work, "output"), { recursive: true })
  ).filter((path) => path.endsWith(".rpm"));
  assert.equal(files.length, 1);
  const rpm = join(work, "output", files[0]!);
  const identity = run("rpm", [
    "-qp",
    "--qf",
    "%{NAME}|%{VERSION}|%{RELEASE}|%{ARCH}",
    rpm,
  ]);
  assert.equal(
    identity.toString(),
    `basesystem|${version}|${release}.eternal|noarch`,
  );
  const license = await readFile(join(work, "stage", payloadPath));
  assert.ok(license.length);
  assert.deepEqual(
    run(
      "cpio",
      ["-i", "--to-stdout", "./" + payloadPath],
      run("rpm2cpio", [rpm]),
    ),
    license,
  );
  const root = digest(Buffer.from(JSON.stringify({ commit, inputs, args })));
  return { root, snapshot: digest(await readFile(rpm)), rpm };
}

export async function stageRpm(
  rpm: string,
  snapshot: string,
  destination: string,
) {
  const temp = await mkdtemp(join(dirname(destination), ".stage-"));
  try {
    const file = basename(rpm);
    await mkdir(join(temp, "input"));
    const copy = join(temp, "input", file);
    await copyFile(rpm, copy);
    assert.equal(digest(await readFile(copy)), snapshot, "RPM digest mismatch");
    commands(temp)("unshare", [
      ...isolated,
      "repo",
      "--rpms",
      "input",
      "--output",
      "repository",
    ]);
    const output = join(temp, "repository");
    assert.equal(digest(await readFile(join(output, file))), snapshot);
    assert.match(
      await readFile(join(output, "repodata/repomd.xml"), "utf8"),
      /<repomd/,
    );
    await rename(output, destination);
  } finally {
    await rm(temp, { recursive: true, force: true });
  }
}
