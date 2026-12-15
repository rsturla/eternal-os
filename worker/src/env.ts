// Wrangler generates public configuration and binding types. Secrets live outside source control.
export interface Bindings extends Env {
  WEBHOOK_SECRET: string;
  APP_ID?: string;
  APP_PRIVATE_KEY?: string;
  INSTALLATION_ID?: string;
  STAGING_PROBE?: string;
}
