import type { Env } from "./env";
import { handle } from "./http";

export { Coordinator } from "./coordinator";

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    return handle(request, env);
  },
};
