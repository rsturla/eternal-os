import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { digest, read, verifyAssignment } from "../worker/identity.mjs";

const vectors = JSON.parse(readFileSync("tests/fixtures/identity.json", "utf8"));
for (const vector of vectors) {
  const record = read(vector.text);
  assert.ok(Object.isFrozen(record));
  assert.equal(await digest(Object.fromEntries(Object.entries(record).reverse())), vector.digest);
}
// tests/test_identity.py supplies valid JSON that violates the identity protocol.
const input = readFileSync(0, "utf8");
assert.ok(input.trim(), "Run through tests/test_identity.py to supply invalid identity vectors");
const invalid = JSON.parse(input);
assert.ok(Array.isArray(invalid) && invalid.length > 0);
for (const text of invalid) {
  assert.throws(() => read(text), { name: "Error", message: /identity/ }, text);
}

const assignment = read(vectors[1].text);
const expires = Number(assignment.expires);
assert.equal(assignment.revision, vectors[0].digest);
await verifyAssignment(assignment, vectors[1].digest, expires - 1);
for (const now of [expires, -1, true]) {
  await assert.rejects(verifyAssignment(assignment, vectors[1].digest, now),
                       /Expired or mismatched assignment/);
}
await assert.rejects(verifyAssignment({ ...assignment, attempt: "0".repeat(32) },
                                      vectors[1].digest, expires - 1), /Expired or mismatched assignment/);
