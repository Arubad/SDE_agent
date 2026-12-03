import { expect, test } from "vitest";
import worker from "../src/index";

test("stub answers 404", async () => {
  const res = await worker.fetch();
  expect(res.status).toBe(404);
});
