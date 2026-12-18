import { WorkerEntrypoint } from "cloudflare:workers";
import { SignJWT, importPKCS8, calculateJwkThumbprint, exportJWK } from "jose";
import type { EvidenceReader } from "./production-git.ts";
import { requireState } from "./evidence.ts";

interface SignerEnv {
  ROLE: "review" | "verifier";
  SCOPE: string;
  POLICY: string;
  SIGNING_KEY: string;
  EVIDENCE: Service<EvidenceReader>;
}

export default class Signer extends WorkerEntrypoint<SignerEnv> {
  fetch() {
    return new Response(null, { status: 404 });
  }
  async identity() {
    const key = await importPKCS8(this.env.SIGNING_KEY, "ES256", {
      extractable: true,
    });
    const fingerprint = await calculateJwkThumbprint(await exportJWK(key));
    return {
      role: this.env.ROLE,
      scope: this.env.SCOPE,
      policy: this.env.POLICY,
      fingerprint,
    };
  }
  async attest(candidate: unknown, rehearsal = false) {
    const { ROLE, SCOPE, POLICY, SIGNING_KEY, EVIDENCE } = this.env;
    requireState(
      ROLE === "review" || ROLE === "verifier",
      "invalid signing role",
    );
    const admission = await EVIDENCE.check(candidate, ROLE, rehearsal);
    requireState(admission.policy === POLICY, "wrong signing policy");
    return new SignJWT({ admission })
      .setProtectedHeader({ alg: "ES256" })
      .setIssuer(ROLE)
      .setAudience(rehearsal ? SCOPE + "/rehearsal" : SCOPE)
      .setIssuedAt()
      .setExpirationTime("4m")
      .sign(await importPKCS8(SIGNING_KEY, "ES256"));
  }
}
