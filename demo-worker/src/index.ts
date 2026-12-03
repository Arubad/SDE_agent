export { Coordinator } from "./coordinator";

export default {
  async fetch(): Promise<Response> {
    return new Response("not found", { status: 404 });
  },
};
