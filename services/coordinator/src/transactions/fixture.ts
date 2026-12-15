// Hosted smoke test only. The caller cannot provide a plan, checkpoint or evidence.
import fixture from "../../../../tests/fixtures/wave.json";
import { sha256Hex } from "../sha256";
import { AssignmentConflict } from "./attempts";
import { Journal } from "./journal";

const { revision, checkpoint, wave } = fixture;
const encode = (text: string) => new TextEncoder().encode(text);

export async function prepareFixture(sql: SqlStorage) {
  const journal = new Journal(sql);
  const text = JSON.stringify(fixture);
  const plan = await sha256Hex(encode(text));
  const reservation = await sha256Hex(encode("fixture-reservations:" + plan));
  const current = journal.start({ revision, checkpoint, wave });
  if (current.phase === "planning")
    await journal.plan(revision, current.version, text, plan);
  const intent = await journal.dispatch(
    revision,
    2,
    Math.floor(Date.now() / 1000) + 900,
    reservation,
  );
  return intent.assignment;
}

export function claimFixture(sql: SqlStorage, assignment: string, run: string) {
  const journal = new Journal(sql);
  try {
    journal.claim(revision, 2, assignment, run);
    return true;
  } catch (error) {
    if (error instanceof AssignmentConflict) return false;
    throw error;
  }
}
