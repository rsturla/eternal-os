// Local fixture only. Package the committed license without executing recipe scripts.
import { machine } from "node:os";
import { promisify } from "node:util";
import { execFile, execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  chmod,
  copyFile,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  realpath,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import assert from "node:assert/strict";

assert.ok(process.env.RPMX, "use npm run rehearse to check the pinned rpmx");
const rpmx = process.env.RPMX;
const recipePath = "packages/basesystem/package.yaml";
const profilePath = "profiles/native.profile.yaml";
const licensePath = "packages/basesystem/files/LICENSE";
const payloadPath = "usr/share/licenses/basesystem/LICENSE";
const licenseMode = 0o644;
// Leave room in the 60-second smoke lease for Git fetch and PR rechecks.
const buildTimeoutMs = 15_000;
const buildEnv = { PATH: "/usr/bin:/bin" };

function commands(cwd: string) {
  const env = {
    ...buildEnv,
    HOME: cwd,
    TMPDIR: cwd,
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_NO_REPLACE_OBJECTS: "1",
  };
  return (cmd: string, args: string[], input?: Buffer) =>
    execFileSync(cmd, args, { cwd, env, input, stdio: "pipe" });
}

function runIsolatedRpmx(scratch: string, rpmxBinary: string, args: string[]) {
  execFileSync(
    "bwrap",
    [
      "--unshare-all",
      "--uid",
      "0",
      "--gid",
      "0",
      "--new-session",
      "--die-with-parent",
      "--ro-bind",
      "/usr",
      "/usr",
      "--ro-bind",
      "/lib",
      "/lib",
      "--ro-bind",
      "/lib64",
      "/lib64",
      "--ro-bind",
      rpmxBinary,
      "/rpmx",
      "--bind",
      scratch,
      "/work",
      "--proc",
      "/proc",
      "--dev",
      "/dev",
      "--tmpfs",
      "/tmp",
      "--tmpfs",
      "/var/tmp",
      "--tmpfs",
      "/run",
      "--clearenv",
      "--setenv",
      "PATH",
      "/usr/bin",
      "--setenv",
      "HOME",
      "/tmp",
      "--setenv",
      "TMPDIR",
      "/tmp",
      "--chdir",
      "/work",
      "/rpmx",
      ...args,
    ],
    {
      cwd: scratch,
      env: buildEnv,
      timeout: buildTimeoutMs,
      stdio: "pipe",
    },
  );
}

function digest(bytes: Buffer) {
  return createHash("sha256").update(bytes).digest("hex");
}

const args = [
  "build",
  recipePath,
  "--profile",
  profilePath,
  "--stage",
  "stage",
  "--output",
  "output",
  "--no-index",
];

// Run only on the independently rebuilt, byte-matched release candidate.
export async function acceptRpm(work: string, rpm: string) {
  const profile = process.env.RPMX_TEST_PROFILE;
  await promisify(execFile)(
    "python3",
    [
      join(import.meta.dirname, "../../../scripts/accept-rpms.py"),
      join(work, recipePath),
      "--install-dir",
      dirname(rpm),
      "--arch",
      machine(),
      "--runner",
      "bwrap",
      "--output",
      join(work, "acceptance"),
      ...(profile ? ["--test-profile", profile] : []),
    ],
    {
      env: {
        ...buildEnv,
        RPMX: rpmx,
        HOME: process.env.HOME,
        USER: process.env.USER,
        XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR,
      },
    },
  );
}

export function rpmRoot(commit: string, trustedCommit: string) {
  return digest(
    Buffer.from(
      JSON.stringify({
        commit,
        trustedCommit,
        inputs: [recipePath, profilePath, licensePath],
        licenseMode,
        args,
      }),
    ),
  );
}

export async function buildRpm(
  repo: string,
  commit: string,
  work: string,
  trusted?: { repo: string; commit: string },
) {
  assert.match(commit, /^[0-9a-f]{40}$/);
  if (trusted) assert.match(trusted.commit, /^[0-9a-f]{40}$/);
  const trustedRepo = trusted?.repo ?? repo;
  const trustedCommit = trusted?.commit ?? commit;
  const scratch = await realpath(work);
  const run = commands(scratch);
  const sources = [
    { path: recipePath, destination: recipePath, repo, commit },
    {
      path: profilePath,
      destination: profilePath,
      repo: trustedRepo,
      commit: trustedCommit,
    },
    {
      path: licensePath,
      destination: "stage/" + payloadPath,
      repo: trustedRepo,
      commit: trustedCommit,
    },
  ];
  for (const {
    path,
    destination,
    repo: sourceRepo,
    commit: sourceCommit,
  } of sources) {
    const file = join(scratch, destination);
    await mkdir(dirname(file), { recursive: true });
    await writeFile(
      file,
      run("git", ["-C", sourceRepo, "show", sourceCommit + ":" + path]),
    );
  }
  // Match the trusted recipe even when the runner uses a private umask.
  await chmod(join(scratch, "stage", payloadPath), licenseMode);
  const recipe = await readFile(join(scratch, recipePath), "utf8");
  const release = recipe.match(/^  release: (\d+)$/m)?.[1];
  const version = recipe.match(/^  version: "([^"]+)"$/m)?.[1];
  assert.ok(release && version);
  runIsolatedRpmx(scratch, await realpath(rpmx), args);
  const files = (
    await readdir(join(scratch, "output"), { recursive: true })
  ).filter((path) => path.endsWith(".rpm"));
  assert.equal(files.length, 1);
  const rpm = join(scratch, "output", files[0]!);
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
  const license = await readFile(join(scratch, "stage", payloadPath));
  assert.deepEqual(
    run(
      "cpio",
      ["-i", "--to-stdout", "./" + payloadPath],
      run("rpm2cpio", [rpm]),
    ),
    license,
  );
  const root = rpmRoot(commit, trustedCommit);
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
    runIsolatedRpmx(await realpath(temp), await realpath(rpmx), [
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
