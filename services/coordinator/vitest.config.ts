import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: {
        compatibilityFlags: ["nodejs_compat"],
        bindings: {
          DISPATCH_PROBE_SHA: "f".repeat(40),
          SHADOW_CHECKS: false,
          WEBHOOK_SECRET: "local-test-only",
        },
      },
    }),
  ],
});
