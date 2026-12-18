import { execFileSync } from "node:child_process";
import { z } from "zod";
import { positiveInteger, requireState, sha } from "./evidence.ts";
import { gitEnv } from "./git.ts";
import { prepareCandidate } from "./prepare-candidate.ts";

export interface CandidateTarget {
  repositoryId: number;
  nodeId: string;
  token: string;
}

const query = `query Candidate($id: ID!, $oid: GitObjectID!) {
 node(id:$id) { ... on Repository { databaseId object(oid:$oid) {
 ... on Commit {oid tree {oid} parents(first:2){totalCount nodes{oid}}}
 } } }
}`;

const object = z.object({ sha });
const evidence = z.object({
  errors: z.array(z.unknown()).max(0).optional(),
  data: z.object({
    node: z.object({
      databaseId: positiveInteger,
      object: z.object({
        oid: sha,
        tree: z.object({ oid: sha }),
        parents: z.object({
          totalCount: z.literal(1),
          nodes: z.tuple([z.object({ oid: sha })]),
        }),
      }),
    }),
  }),
});

// GitHub already holds the base and reviewed blobs. Only send tree entries
// and commit metadata. A new blob produced by a content merge must fail closed.
function treeChanges(
  git: (...args: string[]) => string,
  base: string,
  tip: string,
) {
  const fields = git(
    "diff-tree",
    "-r",
    "--raw",
    "--no-commit-id",
    "--no-renames",
    "--no-abbrev",
    "-z",
    base,
    tip,
  ).split("\0");
  requireState(
    fields.pop() === "" &&
      fields.length > 0 &&
      fields.length <= 200 &&
      fields.length % 2 === 0,
    "unsupported candidate size",
  );
  const entries = [];
  for (let i = 0; i < fields.length; i += 2) {
    const header =
      /^:(\d{6}) (\d{6}) [0-9a-f]{40} ([0-9a-f]{40}) ([AMD])$/.exec(fields[i]!);
    const path = fields[i + 1]!;
    requireState(
      header && path && !path.includes("\ufffd"),
      "unsupported candidate change",
    );
    const deleted = header[4] === "D";
    const mode = deleted ? header[1] : header[2];
    requireState(
      mode === "100644" || mode === "100755",
      "unsupported candidate file mode",
    );
    entries.push({ path, mode, type: "blob", sha: deleted ? null : header[3] });
  }
  return entries;
}

// Native runner implementation of ChangeServices.prepare. No ref API is
// reachable here. Only the writer can dispatch a subsequent branch update.
export function githubPreparer(
  repo: string,
  target: CandidateTarget,
  request: typeof fetch = fetch,
) {
  const id = positiveInteger.parse(target.repositoryId);
  const nodeId = z.string().min(1).parse(target.nodeId);
  const token = z.string().regex(/^\S+$/).parse(target.token);
  const git = (...args: string[]) =>
    execFileSync("git", args, {
      cwd: repo,
      env: { ...gitEnv(), GIT_NO_LAZY_FETCH: "1" },
      timeout: 15000,
      stdio: "pipe",
      encoding: "utf8",
    });
  async function post(path: string, body: object) {
    try {
      const response = await request("https://api.github.com/" + path, {
        method: "POST",
        redirect: "manual",
        signal: AbortSignal.timeout(15000),
        headers: {
          "User-Agent": "eternal-candidate",
          "Content-Type": "application/json",
          Authorization: "Bearer " + token,
        },
        body: JSON.stringify(body),
      });
      if (response.ok) return await response.json();
    } catch {
      /* Never expose headers or server errors. */
    }
    throw new Error("candidate object request failed");
  }
  async function verify(tip: string, parent: string, tree: string) {
    const result = evidence.parse(
      await post("graphql", { query, variables: { id: nodeId, oid: tip } }),
    ).data.node;
    requireState(
      result.databaseId === id &&
        result.object.oid === tip &&
        result.object.tree.oid === tree &&
        result.object.parents.nodes[0].oid === parent,
      "candidate read-back mismatch",
    );
  }
  return async (base: string, head: string) => {
    const tip = prepareCandidate(repo, base, head);
    const tree = sha.parse(git("rev-parse", tip + "^{tree}").trim());
    if (tip !== head) {
      // Verify the original PR commit against both repository IDs before
      // sending any file names, commit messages or author information.
      await verify(
        head,
        sha.parse(git("rev-parse", head + "^").trim()),
        sha.parse(git("rev-parse", head + "^{tree}").trim()),
      );
      const prefix = "repositories/" + id + "/git/";
      const base_tree = sha.parse(git("rev-parse", base + "^{tree}").trim());
      const created = object.parse(
        await post(prefix + "trees", {
          base_tree,
          tree: treeChanges(git, base, tip),
        }),
      );
      requireState(created.sha === tree, "candidate tree mismatch");
      const [name, email, date, cn, ce, cd, message] = git(
        "show",
        "-s",
        "--format=format:%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B",
        tip,
      ).split("\0");
      const commit = object.parse(
        await post(prefix + "commits", {
          tree,
          parents: [base],
          message,
          author: { name, email, date },
          committer: { name: cn, email: ce, date: cd },
        }),
      );
      requireState(commit.sha === tip, "candidate commit mismatch");
    }
    await verify(tip, base, tree);
    return tip;
  };
}
