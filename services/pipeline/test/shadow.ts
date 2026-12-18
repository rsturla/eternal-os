import { compareSelection, trialCandidate } from "./shadow-selection.ts";
import { execFileSync } from "node:child_process";
import { sample } from "../src/shadow.ts";
try {
  const token =
    process.env.GITHUB_READ_TOKEN ??
    execFileSync("gh", ["auth", "token", "--hostname", "github.com"], {
      encoding: "utf8",
      stdio: "pipe",
    }).trim();
  const report = await sample(token);
  console.log(
    JSON.stringify({
      ...report,
      rows: report.rows.map((row) =>
        row.exclusion
          ? row
          : {
              ...compareSelection(row),
              candidate: trialCandidate(report.main, row.head),
            },
      ),
    }),
  );
} catch {
  console.error("Production trial failed to obtain a complete sample");
  process.exitCode = 1;
}
