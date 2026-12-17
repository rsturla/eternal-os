import { Credential } from "./credential.ts";
import {
  credentialStub,
  gitWorker,
  parseGitWorkerConfig,
  type GitWorkerEnv,
} from "./git-worker.ts";

export { Credential };

export default {
  async fetch(request: Request, env: GitWorkerEnv): Promise<Response> {
    return gitWorker(env)(request);
  },
  async scheduled(_event: ScheduledEvent, env: GitWorkerEnv): Promise<void> {
    await credentialStub(parseGitWorkerConfig(env)).refresh();
  },
};
