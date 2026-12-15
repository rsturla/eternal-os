import { env } from "cloudflare:workers";
import { expect, it } from "vitest";
import worker from "../src/index";

const bindings = { ...env, WEBHOOK_SECRET: "local-test-only" };
const registration = new Request("https://worker.test/register");

it("limits registration to a private read-only app before setup", async () => {
  const page = await worker.fetch(registration, bindings);
  const html = await page.text();
  const input = html.match(/name="manifest" value='([^']+)'/)?.[1];
  expect(input).toBeDefined();
  const manifest = JSON.parse(input ?? "null");
  expect(manifest.public).toBe(false);
  expect(manifest.default_permissions).toEqual({ pull_requests: "read" });
  expect(manifest.default_events).toEqual(["pull_request"]);
  expect(
    (await worker.fetch(registration, { ...bindings, APP_ID: "123" })).status,
  ).toBe(404);
});

it("checks browser state without echoing the conversion code", async () => {
  const page = await worker.fetch(registration, bindings);
  const cookie = page.headers.get("set-cookie")?.split(";")[0] ?? "";
  const callback = new Request(
    "https://worker.test/registered?code=never-echo-this&state=" +
      cookie.split("=")[1],
    { headers: { cookie } },
  );
  expect((await worker.fetch(new Request(callback.url), bindings)).status).toBe(
    400,
  );
  const finish = await worker.fetch(callback, bindings);
  expect(finish.status).toBe(200);
  expect(await finish.text()).not.toContain("never-echo-this");
});
