import { expect, test } from "vitest";
import worker from "../src/index";
import type { Env } from "../src/env";

test("unknown path answers 404 without touching the coordinator", async () => {
  const res = await worker.fetch(new Request("https://w.example/"), { ALLOWED_ORIGIN: "https://arubad.github.io" } as Env);
  expect(res.status).toBe(404);
});
