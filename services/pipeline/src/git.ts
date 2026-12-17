// Conditional Git ref transport. GitCli runs the git command in a trusted
// external process, so this module must stay outside the Worker bundle.
// The Git interface is the seam. A Worker-side adapter would use fetch and
// live in its own module.
//
// Result meanings:
// accepted - Git moved the branch to the tip.
// rejected - Nothing landed. The tip is not a descendant of the parent, or
//   Git refused the conditional update.
// expired - The send deadline passed. Nothing was sent.
// unavailable - Git could not check ancestry or the writer could not
//   prepare dispatch. No update was sent.
// unknown - The update was interrupted. Reconcile before further writes.
//
// With Remote.github set, the same conditional semantics move a live GitHub
// branch instead. The trusted bare gitDir still holds the candidate commits:
// ancestry and intent checks stay local. Reads use one exact ls-remote against
// a fixed https://github.com URL. Writes use git push --porcelain with
// --force-with-lease, so a remote that moved past the expected parent refuses
// the update. Only a porcelain line that names the target ref counts as an
// explicit rejection; every other failure stays unknown.
import type { InstallationToken } from "./github-app.ts";
import { isAbsolute } from "node:path";
import { Buffer } from "node:buffer";
import { execFile } from "node:child_process";
import { requireState, sha } from "./evidence.ts";

export type Intent = {
  attempt: number;
  parent: string;
  tip: string;
  sendBefore: number;
};
export type Result =
  "accepted" | "rejected" | "unknown" | "expired" | "unavailable";

export interface Git {
  read(): Promise<string>;
  push(intent: Intent): Promise<Result>;
}

// The operator configures one target. An intent cannot select a branch.
export interface Remote {
  gitDir: string;
  branch: string;
  commandTimeoutMs?: number;
  // Prepare the installation credential outside admission.
  github?: { repository: string } & InstallationToken;
}

type Run = { status: number | null; stdout: string };

type Env = NodeJS.ProcessEnv;

function git(
  remote: Remote,
  args: string[],
  budget = Infinity,
  env: Env = gitEnv(),
): Promise<Run> {
  return new Promise((resolve) => {
    execFile(
      "git",
      ["--git-dir", remote.gitDir, ...args],
      { timeout: Math.min(remote.commandTimeoutMs ?? 10_000, budget), env },
      (error, stdout) => {
        resolve({
          status: error
            ? typeof error.code === "number"
              ? error.code
              : null
            : 0,
          stdout: String(stdout),
        });
      },
    );
  });
}

// Accept a conservative subset of Git branch names.
function safeBranch(branch: string) {
  return branch
    .split("/")
    .every(
      (part) =>
        /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(part) &&
        !part.includes("..") &&
        !part.endsWith(".") &&
        !part.endsWith(".lock"),
    );
}

// Accept exactly one trusted owner/name pair. The fixed URL below cannot
// redirect to another host, carry user info, or change the path.
function safeRepository(repository: string) {
  const parts = repository.split("/");
  return (
    parts.length === 2 &&
    parts.every(
      (part) =>
        /^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$/.test(part) &&
        !part.includes(".."),
    )
  );
}

// A fresh environment per GitHub command. No inherited Git overrides: the
// user, global and system configurations stay off, prompts stay disabled, and
// the token appears only as a URL-scoped extra header for github.com.
function gitEnv(): Env {
  return {
    PATH: process.env.PATH,
    GIT_TERMINAL_PROMPT: "0",
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_CONFIG_SYSTEM: "/dev/null",
    GIT_NO_REPLACE_OBJECTS: "1",
    GIT_CONFIG_COUNT: "1",
    GIT_CONFIG_KEY_0: "core.hooksPath",
    GIT_CONFIG_VALUE_0: "/dev/null",
  };
}

function githubEnv(token: string): Env {
  const credential = Buffer.from(`x-access-token:${token}`).toString("base64");
  return {
    ...gitEnv(),
    GIT_CONFIG_COUNT: "3",
    GIT_CONFIG_KEY_1: "http.https://github.com/.extraheader",
    GIT_CONFIG_VALUE_1: `Authorization: Basic ${credential}`,
    GIT_CONFIG_KEY_2: "http.https://github.com/.followredirects",
    GIT_CONFIG_VALUE_2: "false",
  };
}

export class GitCli implements Git {
  readonly #remote: Remote;
  constructor(remote: Remote) {
    requireState(
      isAbsolute(remote.gitDir),
      "absolute repository path required",
    );
    requireState(safeBranch(remote.branch), "unsafe branch name");
    requireState(
      !remote.github || safeRepository(remote.github.repository),
      "unsafe GitHub repository",
    );
    this.#remote = { ...remote };
    if (remote.github) this.#remote.github = { ...remote.github };
  }
  get #githubUrl() {
    return `https://github.com/${this.#remote.github!.repository}.git`;
  }
  #credentialValid(credential: InstallationToken) {
    return (
      credential.token.length > 0 &&
      credential.expiresAt >
        Date.now() + (this.#remote.commandTimeoutMs ?? 10_000)
    );
  }
  async read() {
    const github = this.#remote.github;
    if (!github) {
      const r = await git(this.#remote, [
        "rev-parse",
        "--verify",
        `refs/heads/${this.#remote.branch}`,
      ]);
      requireState(r.status === 0, "cannot read branch");
      const oid = sha.safeParse(r.stdout.trim());
      requireState(oid.success, "cannot read branch: invalid object ID");
      return oid.data;
    }
    const ref = `refs/heads/${this.#remote.branch}`;
    requireState(
      this.#credentialValid(github),
      "cannot read branch: refresh installation token",
    );
    const r = await git(
      this.#remote,
      ["ls-remote", this.#githubUrl, ref],
      Infinity,
      githubEnv(github.token),
    );
    requireState(r.status === 0, "cannot read branch");
    const line = r.stdout.split("\n").find((l) => l.split("\t").at(-1) === ref);
    requireState(line, "cannot read branch: no exact ref match");
    const oid = sha.safeParse(line.split("\t")[0]);
    requireState(oid.success, "cannot read branch: invalid object ID");
    return oid.data;
  }
  async push(intent: Intent): Promise<Result> {
    requireState(Number.isSafeInteger(intent.sendBefore), "invalid deadline");
    // The transport sends only the two object ids. Git never sees the
    // attempt. The writer binds the attempt to the ids.
    requireState(
      Number.isSafeInteger(intent.attempt) && intent.attempt > 0,
      "invalid attempt",
    );
    requireState(
      sha.safeParse(intent.parent).success && sha.safeParse(intent.tip).success,
      "invalid object ids",
    );
    const budget = intent.sendBefore - Date.now();
    if (budget <= 0) return "expired";
    // A failed read cannot have changed the branch. Only a failed write
    // can leave an uncertain outcome.
    const ancestry = await git(
      this.#remote,
      ["merge-base", "--is-ancestor", intent.parent, intent.tip],
      budget,
    );
    const remaining = intent.sendBefore - Date.now();
    if (remaining <= 0) return "expired";
    if (ancestry.status === 1) return "rejected";
    if (ancestry.status !== 0) return "unavailable";
    const github = this.#remote.github;
    if (!github) {
      const update = await git(
        this.#remote,
        [
          "update-ref",
          "--no-deref",
          `refs/heads/${this.#remote.branch}`,
          intent.tip,
          intent.parent,
        ],
        remaining,
      );
      if (update.status === null) return "unknown";
      return update.status === 0 ? "accepted" : "rejected";
    }
    if (!this.#credentialValid(github)) return "unavailable";
    const env = githubEnv(github.token);
    // sendBefore bounds preparation, not the response. Once dispatched, the
    // command runs to its own timeout so the outcome stays observable.
    if (intent.sendBefore - Date.now() <= 0) return "expired";
    const ref = `refs/heads/${this.#remote.branch}`;
    const push = await git(
      this.#remote,
      [
        "push",
        "--porcelain",
        "--no-verify",
        `--force-with-lease=${ref}:${intent.parent}`,
        this.#githubUrl,
        `${intent.tip}:${ref}`,
      ],
      Infinity,
      env,
    );
    if (push.status === 0) return "accepted";
    // Only a porcelain line that names the target ref and states a refusal is
    // a known rejection. Any other failure may or may not have landed.
    const explicit = push.stdout
      .split("\n")
      .find(
        (line) =>
          line.startsWith("!") &&
          line.includes(`:${ref}\t[`) &&
          (line.includes("[rejected]") || line.includes("[remote rejected]")),
      );
    return explicit ? "rejected" : "unknown";
  }
}
