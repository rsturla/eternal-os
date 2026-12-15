// Keep the wire format in sync with eternal_build.domain.identity.
const digestPattern = /^[0-9a-f]{64}$/;
const git = /^[0-9a-f]{40}$/;
const id = /^[1-9][0-9]{0,19}$/;
const schemas = new Map([
  ["revision/v1", {
    repository: id, pr: id, head: git, tree: git,
    baseline: digestPattern, policy: digestPattern,
  }],
  ["assignment/v1", {
    revision: digestPattern, work: digestPattern,
    attempt: /^[0-9a-f]{32}$/, expires: /^[1-9][0-9]{0,11}$/,
  }],
]);

export function canonical(record) {
  const fields = schemas.get(record?.schema);
  if (!fields || Array.isArray(record) || !Object.hasOwn(record, "schema") ||
      Object.keys(record).length !== Object.keys(fields).length + 1) {
    throw new Error("Unknown identity schema or fields");
  }
  for (const [key, pattern] of Object.entries(fields)) {
    if (!Object.hasOwn(record, key) || typeof record[key] !== "string" ||
        !pattern.test(record[key])) {
      throw new Error("Invalid identity field: " + key);
    }
  }
  return JSON.stringify(record, Object.keys(record).sort());
}

export async function digest(record) {
  const bytes = new TextEncoder().encode(canonical(record));
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, "0")).join("");
}

export function read(text) {
  const record = JSON.parse(text);
  if (canonical(record) !== text) throw new Error("Noncanonical identity");
  return Object.freeze(record);
}

export async function verifyAssignment(record, expectedDigest, now) {
  if (!Number.isSafeInteger(now) || now < 0 || await digest(record) !== expectedDigest ||
      record.schema !== "assignment/v1" || Number(record.expires) <= now) {
    throw new Error("Expired or mismatched assignment");
  }
}
