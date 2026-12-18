import { z } from "zod";
import { DurableObject, WorkerEntrypoint } from "cloudflare:workers";
import {
  proposal,
  sha,
  verify,
  requireState,
  tip,
  type Trust,
  type Candidate,
  type Admission,
} from "./evidence.ts";
import type { EvidenceReader, BranchUpdater } from "./production-git.ts";
import type Validator from "./validator.ts";
import { gitHttpOrigin, result, type Send } from "./git-contract.ts";
import { verifyRecovery, type Recovery } from "./recovery.ts";

// A timed-out push response leaves the intent locked for reconciliation.
const replyTimeoutMs = 15_000;
const admissionMs = 2000;
// The post-push approval check. It runs after the trusted read shows the
// exact tip, before the base advances.
const approval = z.enum(["approved", "rejected", "unavailable", "expired"]);
const retryDelayMs = 1_000;
const maxRetryDelayMs = 60_000;
type State = {
  version: number;
  last: number;
  base: string;
  intent?: number;
  frozen?: { id: number; tip: string };
  pending?: Pending;
};
type Pending = {
  intent: number;
  since: number;
  retries: number;
  nextRetryAt: number;
};
type Entry = { id: number; tip: string };
// One durable recovery audit per landed attempt.
export type Audit = {
  proposal: Candidate;
  id: number;
  operator: string;
  reason: string;
  version: number;
  tip: string;
  time: number;
  policy: string;
};
type Env = Trust & {
  VALIDATOR: Service<Validator>;
  GIT: Pick<Fetcher, "fetch">;
  GIT_SECRET: string;
  RECOVERY_KEY?: string;
  WRITER_MODE?: string;
  UPDATER?: Service<BranchUpdater>;
  EVIDENCE?: Service<EvidenceReader>;
};

const gitSecretPattern = /^[0-9a-f]{64}$/;

function gitSecret(env: Pick<Env, "GIT_SECRET">) {
  requireState(
    typeof env.GIT_SECRET === "string" && gitSecretPattern.test(env.GIT_SECRET),
    "invalid GIT_SECRET",
  );
  return env.GIT_SECRET;
}

function gitFetch(
  env: Pick<Env, "GIT" | "GIT_SECRET">,
  path: "/read" | "/push" | "/verify",
  init: RequestInit = {},
) {
  return env.GIT.fetch(gitHttpOrigin + path, {
    ...init,
    headers: { Authorization: `Bearer ${gitSecret(env)}` },
    // Return redirects as non-OK replies. Never forward the bearer credential.
    redirect: "manual",
    signal: AbortSignal.timeout(replyTimeoutMs),
  });
}

// A timed-out read can still finish. Only race read-only operations.
async function before<T>(deadline: number, read: Promise<T>) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      read,
      new Promise<never>((_, reject) => {
        timer = setTimeout(
          () => reject(new Error("admission deadline")),
          Math.max(0, deadline - Date.now()),
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

// The base comes from a trusted read. The caller gives no tip.
async function readTip(git: Pick<Env, "GIT" | "GIT_SECRET">) {
  const reply = await gitFetch(git, "/read", { method: "POST" });
  requireState(reply.ok, "read failed");
  const parsed = sha.safeParse(await reply.json());
  requireState(parsed.success, "cannot read branch: invalid object ID");
  return parsed.data;
}

export class MergeQueue extends DurableObject<Env> {
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS chain (id INTEGER PRIMARY KEY, tip TEXT UNIQUE, proposal TEXT NOT NULL)",
    );
    ctx.storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS members (member TEXT PRIMARY KEY, id INTEGER NOT NULL REFERENCES chain(id) ON DELETE CASCADE)",
    );
    ctx.storage.sql.exec(
      "CREATE INDEX IF NOT EXISTS by_attempt ON members(id)",
    );
    ctx.storage.sql.exec(
      "CREATE TABLE IF NOT EXISTS recovery (id INTEGER PRIMARY KEY, record TEXT NOT NULL)",
    );
  }
  #state() {
    const state = this.ctx.storage.kv.get<State>("branch");
    requireState(state, "uninitialized");
    return state;
  }
  #save(state: State) {
    state.version++;
    this.ctx.storage.kv.put("branch", state);
  }
  #head() {
    return this.ctx.storage.sql
      .exec<Entry>("SELECT id,tip FROM chain ORDER BY id LIMIT 1")
      .toArray()[0];
  }
  #retryDelay(retries: number) {
    return Math.min(maxRetryDelayMs, retryDelayMs * 2 ** Math.min(retries, 20));
  }
  status() {
    const state = this.#state();
    const tail = this.ctx.storage.sql
      .exec<Entry>("SELECT id,tip FROM chain ORDER BY id DESC LIMIT 1")
      .toArray()[0];
    const { pending, ...rest } = state;
    const current =
      !state.frozen &&
      state.intent !== undefined &&
      pending?.intent === state.intent
        ? {
            id: state.intent,
            ageMs: Math.max(0, Date.now() - pending.since),
            retries: pending.retries,
            nextRetryAt: pending.nextRetryAt,
          }
        : undefined;
    return {
      ...rest,
      head: this.#head(),
      parent: tail?.tip ?? state.base,
      ...(current ? { pending: current } : {}),
    };
  }
  initialize(base: string) {
    requireState(!this.ctx.storage.kv.get("branch"), "already initialized");
    this.#save({ version: 0, last: 0, base: sha.parse(base) });
  }
  // Spend the command before I/O. A lost reply must not repeat a rewrite.
  reserveRefresh(version: number, pr: number, comment: string) {
    const state = this.#state();
    const key = "refresh:" + pr + ":" + comment;
    if (
      state.version !== version ||
      state.intent ||
      state.frozen ||
      this.#head() ||
      this.ctx.storage.kv.get(key)
    )
      return false;
    this.ctx.storage.kv.put(key, true);
    return true;
  }
  // The scheduler supplies the published base selected by EvidenceReader.
  // Never advance past an in-flight proposal or mint a landing receipt for
  // an update made by the GitHub merge queue.
  async followPublished(version: number, base: string) {
    requireState(this.env.WRITER_MODE === "active", "writer disabled");
    requireState(
      sha.parse(base) === (await readTip(this.env)),
      "unconfirmed base",
    );
    this.ctx.storage.transactionSync(() => {
      const state = this.#state();
      requireState(state.version === version, "queue changed");
      requireState(
        !state.intent && !state.frozen && !this.#head(),
        "queue busy",
      );
      if (state.base === base) return;
      state.base = base;
      this.ctx.storage.kv.delete("landed");
      this.#save(state);
    });
  }
  // Reserve an order only. No validation work or proofs live in this object.
  propose(version: number, input: unknown) {
    const c = proposal.parse(input);
    const state = this.#state();
    requireState(!state.frozen, "branch frozen");
    requireState(version === state.version, "queue changed");
    requireState(
      c.parent === this.status().parent && c.policy === this.env.POLICY,
      "wrong base or policy",
    );
    requireState(!c.commits.includes(state.base), "repeated commit");
    const candidate = { ...c, attempt: ++state.last };
    this.ctx.storage.transactionSync(() => {
      this.ctx.storage.sql.exec(
        "INSERT INTO chain VALUES (?,?,?)",
        candidate.attempt,
        tip(candidate),
        JSON.stringify(candidate),
      );
      const members = [...c.heads.map((h) => "pr:" + h.pr), ...c.commits];
      for (const member of members) {
        const result = this.ctx.storage.sql.exec(
          "INSERT OR IGNORE INTO members VALUES (?,?)",
          member,
          candidate.attempt,
        );
        requireState(result.rowsWritten > 0, "duplicate PR or commit");
      }
      this.#save(state);
    });
    return candidate;
  }
  invalidate(id: number) {
    const state = this.#state();
    requireState(!state.frozen, "branch frozen");
    requireState(id !== state.intent, "resolve push first");
    return this.ctx.storage.transactionSync(() => {
      const sql = this.ctx.storage.sql;
      if (!sql.exec("SELECT id FROM chain WHERE id=?", id).toArray().length)
        return 0;
      const removed = sql
        .exec("DELETE FROM chain WHERE id>=? RETURNING id", id)
        .toArray().length;
      this.#save(state);
      return removed;
    });
  }
  async prepare(id: number, startedAt: number) {
    requireState(this.env.WRITER_MODE === "active", "writer disabled");
    requireState(
      Number.isSafeInteger(startedAt) && startedAt <= Date.now(),
      "invalid start time",
    );
    requireState(this.#head()?.id === id, "not first");
    requireState(!this.#state().intent, "push pending");
    const deadline = startedAt + admissionMs;
    try {
      requireState(Date.now() < deadline, "admission deadline");
      const evidence = this.env.VALIDATOR.ready(id).then((tokens) =>
        verify(this.env, tokens),
      );
      const { data, expires } = await before(deadline, evidence);
      const sendBefore = Math.min(deadline, expires);
      requireState(Date.now() < sendBefore, "admission deadline");
      return await this.#authorize(id, data, sendBefore);
    } catch (error) {
      // A concurrent call may have acquired the push while this read waited.
      // Only discard an unsent chain. A push with unknown outcome stays locked.
      if (this.#head()?.id === id && !this.#state().intent) this.invalidate(id);
      throw error;
    }
  }
  #proposal(id: number): Candidate {
    const row = this.ctx.storage.sql
      .exec<{ proposal: string }>("SELECT proposal FROM chain WHERE id=?", id)
      .one();
    return JSON.parse(row.proposal);
  }
  async #authorize(id: number, data: Admission, sendBefore: number) {
    // Check the candidate before touching the single branch alarm.
    requireState(
      typeof this.env.GIT?.fetch === "function",
      "missing Git binding",
    );
    gitSecret(this.env);
    const state = this.#state();
    requireState(!state.intent && this.#head()?.id === id, "stale or pending");
    const frozen = this.#proposal(id);
    requireState(
      data.parent === state.base &&
        JSON.stringify({
          ...frozen,
          snapshot: data.snapshot,
          root: data.root,
        }) === JSON.stringify(data),
      "wrong proposal",
    );

    requireState(Date.now() < sendBefore, "admission deadline");
    const since = Date.now();
    const nextRetryAt = since + retryDelayMs;
    // Arm first. A crash before the save leaves a harmless one-shot alarm.
    await this.ctx.storage.setAlarm(nextRetryAt);
    const current = this.#state();
    requireState(
      !current.intent && this.#head()?.id === id,
      "stale or pending",
    );
    requireState(
      Date.now() < Math.min(sendBefore, nextRetryAt),
      "admission deadline",
    );
    current.intent = id;
    current.pending = { intent: id, since, retries: 0, nextRetryAt };
    this.ctx.storage.transactionSync(() => {
      this.ctx.storage.kv.put("authorized", data);
      this.#save(current);
    });
    return {
      attempt: id,
      parent: data.parent,
      tip: tip(data),
      sendBefore,
      heads: data.heads,
    };
  }
  // Only a definite non-write can release the intent without observing Git.
  unsent(id: number, reason: "unavailable" | "expired" | "rejected") {
    const state = this.#state();
    requireState(!state.frozen, "branch frozen");
    requireState(state.intent === id, "no pending push");
    this.ctx.storage.transactionSync(() => {
      delete state.intent;
      delete state.pending;
      this.ctx.storage.kv.delete("authorized");
      if (reason !== "unavailable") {
        this.ctx.storage.sql.exec("DELETE FROM chain WHERE id>=?", id);
      }
      this.#save(state);
    });
  }
  // One object owns the decision. Concurrent calls share the read, and
  // after an eviction the durable intent forces a fresh verification.
  #checking: Promise<Outcome> | undefined;
  async confirm(id: number, observed: string): Promise<Outcome> {
    const state = this.#state();
    if (state.frozen) return "frozen";
    if (!state.intent && state.base === observed) return "landed";
    requireState(
      state.intent === id && this.#head()?.tip === observed,
      "unconfirmed push",
    );
    this.#checking ??= this.#settle(id, observed).finally(() => {
      this.#checking = undefined;
    });
    return this.#checking;
  }
  async #verify(heads: Candidate["heads"]) {
    const reply = await gitFetch(this.env, "/verify", {
      method: "POST",
      body: JSON.stringify({ heads }),
    });
    requireState(reply.ok, "verify unavailable");
    const parsed = approval.safeParse(await reply.json());
    requireState(parsed.success, "invalid verify reply");
    return parsed.data;
  }
  async #settle(id: number, observed: string): Promise<Outcome> {
    const candidate = this.#proposal(id);
    const check = await this.#verify(candidate.heads).catch(
      () => "unavailable",
    );
    // Re-read after I/O so a concurrent proposal cannot lose its version.
    const state = this.#state();
    requireState(state.intent === id, "no pending push");
    if (check === "rejected") {
      state.frozen = { id, tip: observed };
      delete state.pending;
      this.#save(state);
      return "frozen";
    }
    if (check !== "approved") return "locked";
    this.ctx.storage.transactionSync(() => {
      this.ctx.storage.sql.exec("DELETE FROM chain WHERE id=?", id);
      this.#land(id);
      state.base = observed;
      delete state.intent;
      delete state.pending;
      this.#save(state);
    });
    return "landed";
  }
  // This runs in the same transaction as the confirmed base change. Older
  // pending attempts can settle, but cannot supply missing publication data.
  #land(id: number) {
    const kv = this.ctx.storage.kv;
    const data = kv.get<Admission>("authorized");
    if (data?.attempt === id) kv.put("landed", data);
    else kv.delete("landed");
    kv.delete("authorized");
  }

  // Discovery never authorizes a switch. The publisher must still call eligible.
  releaseState() {
    const state = this.#state();
    const data = this.ctx.storage.kv.get<Admission>("landed");
    return {
      // Older IDs other than the confirmed attempt can never become current.
      firstOpen: this.#head()?.id ?? state.last + 1,
      confirmed: data && tip(data) === state.base ? data.attempt : null,
      blocked: !!(state.frozen || state.intent),
    };
  }

  async eligible(attempt: number) {
    const data = this.ctx.storage.kv.get<Admission>("landed");
    requireState(
      data?.attempt === attempt && data.policy === this.env.POLICY,
      "unconfirmed release",
    );
    const guard = () => {
      const state = this.#state();
      requireState(
        !state.frozen &&
          !state.intent &&
          state.base === tip(data) &&
          this.ctx.storage.kv.get<Admission>("landed")?.attempt === attempt,
        "landing no longer current",
      );
    };
    guard();
    requireState(
      (await this.#verify(data.heads)) === "approved",
      "release checks failed",
    );
    requireState(
      (await readTip(this.env)) === tip(data),
      "release tip changed",
    );
    guard();
    return data;
  }

  // Read-only reconciliation shared by the public method and the alarm.
  async reconcile() {
    const state = this.#state();
    if (state.frozen) return "frozen";
    if (!state.intent) return "idle";
    const head = this.#head();
    requireState(head?.id === state.intent, "missing pending attempt");
    const observed = await readTip(this.env);
    if (observed !== head.tip) return "locked";
    return this.confirm(state.intent, observed);
  }
  async alarm() {
    const state = this.#state();
    if (
      state.frozen ||
      state.intent === undefined ||
      state.pending?.intent !== state.intent
    ) {
      // Never cancel a successor’s wake-up. This one-shot alarm expires here.
      return;
    }
    // Schedule and record the next wake-up before yielding. Retry bookkeeping
    // alone must not invalidate a coordinator's view of the branch version.
    state.pending.retries++;
    state.pending.nextRetryAt =
      Date.now() + this.#retryDelay(state.pending.retries);
    const armed = this.ctx.storage.setAlarm(state.pending.nextRetryAt);
    this.ctx.storage.kv.put("branch", state);
    await armed;
    if (this.#state().intent !== state.intent) return;
    // An alarm failure is retried by the alarm armed above, not by a resend.
    await this.reconcile().catch(() => undefined);
  }
  // A frozen branch releases only through a signed operator request. This
  // path never pushes, resets, or bypasses evidence. It rechecks approval,
  // reads Git, and confirms one exact landing in a single transaction.
  async recover(token: string): Promise<Outcome> {
    const request = await verifyRecovery(this.env, token);
    const candidate = this.#requireFrozen(request);
    // A fresh approval check on the stored heads. Only APPROVED proceeds.
    const check = await this.#verify(candidate.heads);
    this.#requireFrozen(request);
    requireState(check === "approved", "not approved");
    // The trusted read must show the exact frozen tip.
    const observed = await readTip(this.env);
    requireState(observed === request.tip, "divergent git");
    return this.ctx.storage.transactionSync((): Outcome => {
      this.#requireFrozen(request);
      // Remove only the landed head. Successors and the id counter stay.
      this.ctx.storage.sql.exec(
        "DELETE FROM chain WHERE id=?",
        request.attempt,
      );
      const record: Audit = {
        id: request.attempt,
        operator: request.operator,
        reason: request.reason,
        version: request.version,
        tip: request.tip,
        time: Date.now(),
        policy: request.policy,
        proposal: candidate,
      };
      this.ctx.storage.sql.exec(
        "INSERT INTO recovery (id, record) VALUES (?, ?)",
        record.id,
        JSON.stringify(record),
      );
      const state = this.#state();
      this.#land(request.attempt);
      state.base = request.tip;
      delete state.intent;
      delete state.frozen;
      delete state.pending;
      this.#save(state);
      return "landed";
    });
  }
  // Every claim is rechecked against stored state. Any mismatch, including
  // a state change that happened during an await, refuses the recovery.
  #requireFrozen(request: Recovery): Candidate {
    requireState(Date.now() < request.expires, "recovery expired");
    const state = this.#state();
    requireState(state.frozen, "not frozen");
    requireState(state.frozen.id === request.attempt, "wrong frozen attempt");
    requireState(state.frozen.tip === request.tip, "wrong frozen tip");
    requireState(state.intent === request.attempt, "no pending push");
    requireState(state.version === request.version, "stale version");
    requireState(this.#head()?.id === request.attempt, "not first");
    const candidate = this.#proposal(request.attempt);
    requireState(
      candidate.parent === state.base &&
        candidate.attempt === request.attempt &&
        tip(candidate) === request.tip &&
        candidate.policy === request.policy,
      "wrong proposal",
    );
    return candidate;
  }
  recoveryRecord(id: number): Audit | null {
    const row = this.ctx.storage.sql
      .exec<{ record: string }>("SELECT record FROM recovery WHERE id=?", id)
      .toArray()[0];
    return row ? JSON.parse(row.record) : null;
  }
}

export type Outcome =
  "landed" | "rejected" | "expired" | "locked" | "unavailable" | "frozen";

export default class Writer extends WorkerEntrypoint<
  Env & {
    QUEUE: DurableObjectNamespace<MergeQueue>;
  }
> {
  async scheduled(controller: ScheduledController) {
    controller.noRetry();
    const { WRITER_MODE: mode, EVIDENCE } = this.env;
    requireState(
      EVIDENCE && (mode === "observe" || mode === "active"),
      "automatic admission disabled",
    );
    const state = mode === "active" ? await this.status() : undefined;
    if (state?.intent || state?.frozen || state?.head) return;
    const next = await EVIDENCE.next(mode);
    if (!next) return;
    if (next.refresh) {
      const { pr, head, comment } = next.refresh;
      requireState(
        mode === "active" && state && this.env.UPDATER,
        "branch refresh disabled",
      );
      if (!(await this.#queue.reserveRefresh(state.version, pr, comment)))
        return;
      await this.env.UPDATER.refresh(next.refresh);
      console.info(JSON.stringify({ event: "branch-refresh", pr, head }));
      return;
    }
    const { pr, head, rpmRun } = next;
    let outcome: Outcome | "rehearsed";
    if (mode === "observe") {
      await this.rehearsePrepared(pr, head, rpmRun, next.commits);
      outcome = "rehearsed";
    } else {
      requireState(state, "missing writer state");
      if (state.base === head) return;
      if (state.base !== next.base)
        await this.#queue.followPublished(state.version, next.base);
      outcome = await this.landPrepared(pr, head, rpmRun, next.commits);
    }
    console.info(
      JSON.stringify({
        event: "automatic-admission",
        pr,
        head,
        rpmRun,
        outcome,
      }),
    );
  }
  // Read the live branch without initializing a queue against a moving base.
  async branchTip() {
    return readTip(this.env);
  }
  get #queue() {
    requireState(this.env.WRITER_MODE === "active", "writer disabled");
    return this.env.QUEUE.getByName(this.env.SCOPE);
  }
  status() {
    return this.#queue.status();
  }
  propose(version: number, input: unknown) {
    return this.#queue.propose(version, input);
  }
  // Remove the unsent attempt and all successors built on its predicted tip.
  invalidate(attempt: number) {
    return this.#queue.invalidate(attempt);
  }
  // A non-OK or invalid reply can hide a sent push. Throw, and let the
  // stored intent keep the branch locked.
  async #send(intent: Send) {
    const reply = await gitFetch(this.env, "/push", {
      method: "POST",
      body: JSON.stringify(intent),
    });
    requireState(reply.ok, "git unavailable");
    const parsed = result.safeParse(await reply.json());
    requireState(parsed.success, "invalid push reply");
    return parsed.data;
  }
  async initialize() {
    return this.#queue.initialize(await this.branchTip());
  }
  // Resolve a pending push by trusted read only. Never sends again. A frozen
  // branch never reconciles, even when approval comes back.
  async reconcile() {
    return this.#queue.reconcile();
  }
  // Use the live base without initializing, reserving or staging an attempt.
  async rehearsePrepared(
    pr: number,
    head: string,
    rpmRun: number,
    commits: string[] = [head],
  ) {
    requireState(this.env.WRITER_MODE === "observe", "rehearsal disabled");
    const parent = await this.branchTip();
    const input = proposal.parse({
      parent,
      policy: this.env.POLICY,
      commits,
      heads: [{ pr, head, rpmRun }],
    });
    const evidence = await this.env.VALIDATOR.rehearse({
      ...input,
      attempt: 1,
    });
    requireState(
      (await this.branchTip()) === parent,
      "main moved during rehearsal",
    );
    return { parent, ...evidence };
  }
  // Only a private controller may select a prepared PR. It cannot supply
  // the artifact digest or select the policy, base or attempt number.
  async landPrepared(
    pr: number,
    head: string,
    rpmRun: number,
    commits: string[] = [head],
  ): Promise<Outcome> {
    const queue = this.#queue;
    const state = await queue.status();
    requireState(!state.head && !state.intent && !state.frozen, "queue busy");
    requireState((await this.branchTip()) === state.base, "main moved");
    const candidate = await queue.propose(state.version, {
      parent: state.base,
      policy: this.env.POLICY,
      commits,
      heads: [{ pr, head, rpmRun }],
    });
    try {
      await this.env.VALIDATOR.attest(candidate);
    } catch (error) {
      await queue.invalidate(candidate.attempt);
      throw error;
    }
    // Once admission starts, only the existing reconciliation path can
    // determine whether dispatch occurred.
    const result = await this.admit(candidate.attempt);
    // This single-change controller must sign fresh evidence on the next tick.
    // Unavailability proves dispatch never happened. A thrown send stays locked.
    if (result === "unavailable") await queue.invalidate(candidate.attempt);
    return result;
  }
  // Stamp at ingress so waiting for the branch object consumes the same budget.
  async admit(attempt: number): Promise<Outcome> {
    const intent = await this.#queue.prepare(attempt, Date.now());
    const result =
      Date.now() >= intent.sendBefore ? "expired" : await this.#send(intent);
    if (
      result === "rejected" ||
      result === "expired" ||
      result === "unavailable"
    ) {
      await this.#queue.unsent(intent.attempt, result);
      return result;
    }
    // "accepted" and "unknown" both need the exact tip from a trusted read.
    return this.#observe(intent.attempt, intent.tip);
  }
  async #observe(id: number, tip: string): Promise<Outcome> {
    const observed = await readTip(this.env);
    if (observed !== tip) return "locked";
    return this.#queue.confirm(id, observed);
  }
  // Private operator entry. Recovery rechecks a frozen landing against a
  // signed request. No public route reaches this method.
  recover(token: string): Promise<Outcome> {
    return this.#queue.recover(token);
  }
  // Read-only audit access for one recovered attempt.
  recoveryRecord(id: number) {
    return this.#queue.recoveryRecord(id);
  }
}

// The publisher receives only this read-only entrypoint.
export class ReleaseGate extends WorkerEntrypoint<{
  QUEUE: DurableObjectNamespace<MergeQueue>;
  SCOPE: string;
}> {
  async releaseState(): Promise<ReturnType<MergeQueue["releaseState"]>> {
    return this.env.QUEUE.getByName(this.env.SCOPE).releaseState();
  }
  async eligible(attempt: number): Promise<Admission> {
    return this.env.QUEUE.getByName(this.env.SCOPE).eligible(attempt);
  }
}
