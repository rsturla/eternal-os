import type { Change } from "./one-change.ts";
import { buildRequest, previewBuilder } from "./preview-build.ts";

// The sandbox has no live preview reader, so a queue version cannot prove
// freshness. A constant key makes identical pinned changes share one result.
const cacheVersion = 1;

function sameChange(left: Change, right: Change) {
  return (
    left.pr === right.pr &&
    left.head === right.head &&
    left.parent === right.parent &&
    left.policy === right.policy
  );
}

export function sandboxPreview(
  expected: Change,
  read: (pr: number) => Promise<Change | null>,
  build: () => Promise<{ root: string; snapshot: string }>,
) {
  const receive = previewBuilder({
    current: async () => {
      const current = await read(expected.pr);
      if (!current || !sameChange(current, expected)) return null;
      return { change: expected, version: cacheVersion };
    },
    build: () => build(),
  });

  return async (
    message: unknown,
  ): Promise<{
    root: string;
    snapshot: string;
  }> => {
    const delivery = buildRequest.parse(message);
    if (!sameChange(delivery.change, expected))
      throw new Error("sandbox preview mismatch");

    const output = await receive({
      change: expected,
      version: cacheVersion,
    });
    if (!output) throw new Error("stale sandbox preview");
    return output;
  };
}
