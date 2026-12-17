import { WorkerEntrypoint } from "cloudflare:workers";
import { positiveInteger } from "./evidence.ts";
import { Preview } from "./preview.ts";
import { validateTarget, type PullRequestEnv } from "./pull-request.ts";
import { webhook } from "./webhook.ts";

export { Preview };

type Env = PullRequestEnv & {
  GITHUB_WEBHOOK_SECRET: string;
  PREVIEWS: DurableObjectNamespace<Preview>;
};

function preview(env: Env, pr: number) {
  validateTarget(env);
  return env.PREVIEWS.getByName(
    JSON.stringify([
      env.GITHUB_REPOSITORY_ID,
      env.GITHUB_BRANCH,
      env.POLICY,
      positiveInteger.parse(pr),
    ]),
  );
}

// Private service binding only. A preview is advisory and cannot authorize a build.
export class PreviewReader extends WorkerEntrypoint<Env> {
  buildRequest(pr: number) {
    return preview(this.env, pr).buildRequest();
  }

  status(pr: number) {
    return preview(this.env, pr).status();
  }
}

export default {
  fetch(request: Request, env: Env) {
    return webhook(request, env, (event) =>
      preview(env, event.pr).receive(event),
    );
  },
};
