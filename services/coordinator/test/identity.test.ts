import { describe, expect, it } from "vitest";
import { canonical, digest, read, verifyAssignment } from "../src/identity";
import vectors from "../../../tests/fixtures/identity.json";

describe("Python and Worker wire format", () => {
  for (const vector of vectors) {
    const record = read(vector.text);
    it(`matches ${record.schema} canonical bytes and SHA-256`, async () => {
      expect(Object.isFrozen(record)).toBe(true);
      expect(
        canonical(Object.fromEntries(Object.entries(record).reverse())),
      ).toBe(vector.text);
      expect(await digest(record)).toBe(vector.digest);
    });
    it(`rejects noncanonical ${record.schema} records`, () => {
      const text = vector.text;
      for (const input of [
        "null",
        "[]",
        '"x"',
        text + "\n",
        text.replace(":", ": "),
        text.replace("schema", "\\u0073chema"),
        "{" + text.slice(1, text.indexOf(",")) + "," + text.slice(1),
        '{"schema":"unknown",' + text.slice(1),
        text.replace("/v1", "/v2"),
      ]) {
        expect(() => read(input)).toThrow();
      }
      expect(() => canonical({ ...record, extra: "1" })).toThrow();
      for (const [key, value] of Object.entries(record)) {
        for (const bad of [undefined, null, 1, [], "0", "é", value + "\n"]) {
          expect(() => canonical({ ...record, [key]: bad })).toThrow();
        }
      }
    });
    if (record.schema === "assignment/v1") {
      it("checks the active attempt and exclusive expiry", async () => {
        expect(record.revision).toBe(vectors[0]?.digest);
        const expires = Number(record.expires);
        await verifyAssignment(record, vector.digest, expires - 1);
        for (const now of [expires, -1, Number.NaN, 0.5]) {
          await expect(
            verifyAssignment(record, vector.digest, now),
          ).rejects.toThrow("Expired");
        }
        await expect(
          verifyAssignment(
            { ...record, attempt: "0".repeat(32) },
            vector.digest,
            expires - 1,
          ),
        ).rejects.toThrow("mismatched");
      });
    }
  }
});
