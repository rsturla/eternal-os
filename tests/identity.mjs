import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { digest, read, verifyAssignment } from "../worker/identity.mjs";

const vectors = JSON.parse(readFileSync("tests/fixtures/identity.json", "utf8"));
for (const vector of vectors) {
  const record = read(vector.text);
  assert.equal(await digest(Object.fromEntries(Object.entries(record).reverse())), vector.digest);
}
for (const text of JSON.parse(readFileSync(0, "utf8"))) {
  assert.throws(() => read(text), text);
}

const assignment = read(vectors[1].text);
const expires = Number(assignment.expires);
assert.equal(assignment.revision, vectors[0].digest);
await verifyAssignment(assignment, vectors[1].digest, expires - 1);
await assert.rejects(verifyAssignment(assignment, vectors[1].digest, expires));
await assert.rejects(verifyAssignment({ ...assignment, attempt: "0".repeat(32) },
                                      vectors[1].digest, expires - 1));
