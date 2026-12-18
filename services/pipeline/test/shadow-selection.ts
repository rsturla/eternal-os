import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { gitEnv } from "../src/git.ts";
import { ManualReview, prepareCandidate } from "../src/prepare-candidate.ts";
import { execFileSync } from "node:child_process";
import { resolve, join, isAbsolute } from "node:path";
import { z } from "zod";
import { sha } from "../src/evidence.ts";
import type { sample } from "../src/shadow.ts";

const root = resolve(import.meta.dirname, "../../..");
const inputs = resolve(root, "scripts/eternal_build/planner/inputs.py");
type Row = Awaited<ReturnType<typeof sample>>["rows"][number];

// Local objects only. The trusted selector is shipped alongside the sampler,
// never taken from the observed commit. Git must not lazily fetch a blob.
export function selectPackages(
  base: string,
  head: string,
  repo = process.env.SHADOW_REPOSITORY ?? root,
) {
  const output = execFileSync(
    "python3",
    [
      "-I",
      "-B",
      inputs,
      "affected",
      "--json",
      "--base",
      sha.parse(base),
      "--commit",
      sha.parse(head),
    ],
    {
      cwd: repo,
      env: {
        PATH: "/usr/bin:/bin",
        GIT_NO_REPLACE_OBJECTS: "1",
        GIT_NO_LAZY_FETCH: "1",
        GIT_CONFIG_NOSYSTEM: "1",
        GIT_CONFIG_GLOBAL: "/dev/null",
        GIT_TERMINAL_PROMPT: "0",
      },
      encoding: "utf8",
      timeout: 5000,
      stdio: "pipe",
    },
  );
  return z
    .array(z.string().regex(/^[A-Za-z0-9_+.-]+$/))
    .parse(JSON.parse(output));
}

export function compareSelection(row: Row, select = selectPackages) {
  if (row.exclusion) return row;
  const info = row.rpmTransaction;
  const job = info && "job" in info ? info.job : undefined;
  const observed =
    job === "empty-docs" || job === "empty-preflight"
      ? "empty"
      : job === "exported" || job === "failure-reported"
        ? "wave"
        : "unknown";
  try {
    const packages = select(row.base, row.head);
    const expected = packages.length ? "wave" : "empty";
    const comparison =
      observed === "unknown"
        ? "inconclusive"
        : observed === expected
          ? "agree"
          : "differ";
    return { ...row, selection: { packages, observed, comparison } };
  } catch {
    return { ...row, selection: { observed, comparison: "unavailable" } };
  }
}

// A trial must never create refs or objects in the operator's checkout.
export function trialCandidate(
  main: string,
  head: string,
  repo = process.env.SHADOW_REPOSITORY ?? root,
) {
  const scratch = mkdtempSync(join(tmpdir(), "trial-candidate-"));
  try {
    const env = gitEnv();
    const objects = execFileSync(
      "git",
      [
        "-C",
        repo,
        "rev-parse",
        "--path-format=absolute",
        "--git-path",
        "objects",
      ],
      { env, stdio: "pipe", encoding: "utf8", timeout: 5000 },
    ).trimEnd();
    if (!isAbsolute(objects) || /[\r\n]/.test(objects))
      throw new Error("invalid object store");
    execFileSync("git", ["init", "--bare", "--template=", scratch], {
      env,
      stdio: "pipe",
      timeout: 5000,
    });
    writeFileSync(join(scratch, "objects/info/alternates"), objects + "\n");
    const tip = prepareCandidate(scratch, main, head);
    return {
      state: tip === head ? "direct" : "prepared",
      tip,
      packages: selectPackages(main, tip, scratch),
    };
  } catch (e) {
    if (e instanceof ManualReview) return { state: e.reason };
    if (e instanceof Error && e.message === "overlapping recipe changes")
      return { state: "recipe-overlap" };
    return { state: "unavailable" };
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}
