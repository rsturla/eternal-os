// Wrangler generates public configuration and binding types. Secrets live outside source control.
export interface Bindings extends Omit<
  Env,
  "SHADOW_CHECKS" | "STAGING_TRANSACTIONS"
> {
  STAGING_TRANSACTIONS?: Env["STAGING_TRANSACTIONS"];
  WEBHOOK_SECRET: string;
  APP_ID?: string;
  APP_PRIVATE_KEY?: string;
  INSTALLATION_ID?: string;
  ACCEPTANCE_SHA?: string;
  STAGING_PROBE?: string;
  RECONCILE?: string;
  DISPATCH_PROBE_SHA?: string;
  SHADOW_CHECKS: boolean;
}
