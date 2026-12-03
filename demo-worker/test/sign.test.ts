import { describe, expect, it } from "vitest";
import { sign, verify } from "../src/sign";

const VECTOR = "fb1d9d3fe809cff31559db56348e6b9b9c28e18b88e7fb26753dfc24308d4757";

describe("sign", () => {
  it("matches the plan 2 vector", async () => {
    expect(await sign("test-secret", 1700000000, "POST", "/live", '{"a":1}')).toBe(VECTOR);
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1}', VECTOR, 1700000000)).toBe(true);
  });

  it("verifies signatures made by the real backend/tutor/demo/worker_client.sign", async () => {
    // Produced by worker_client.sign("shared-secret-for-tests", 1800000000, "POST", path, json.dumps(..., separators=(",", ":")).encode()).
    const live = '{"url":"https://abc-def.trycloudflare.com/demo/redeem?t=Zm9v","signin_deadline":"2026-12-03T10:10:00.123456+00:00","budget_usd":2.0}';
    const progress = '{"line":"caf\\u00e9 opened lesson 3"}';
    expect(await verify("shared-secret-for-tests", "1800000000", "POST", "/live", live,
      "8b286bd8620c06ffe3f6e4c548108ac0b1d32ff1339efddd1b44437eaf7d4f47", 1800000000)).toBe(true);
    expect(await verify("shared-secret-for-tests", "1800000000", "POST", "/progress", progress,
      "4cca0a35bdfbac923960b2c4b34a5ec7e5aaea3dc1386a7a7412dcc0b3e00a74", 1800000000)).toBe(true);
  });

  it("accepts the body as bytes too", async () => {
    const bytes = new TextEncoder().encode('{"a":1}');
    expect(await verify("test-secret", "1700000000", "POST", "/live", bytes, VECTOR, 1700000000)).toBe(true);
  });

  it("rejects stale timestamp", async () => {
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1}', VECTOR, 1700000060)).toBe(true);
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1}', VECTOR, 1700000061)).toBe(false);
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1}', VECTOR, 1699999939)).toBe(false);
  });

  it("rejects changed body", async () => {
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":2}', VECTOR, 1700000000)).toBe(false);
    expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1} ', VECTOR, 1700000000)).toBe(false);
  });

  it("rejects changed path, method or secret", async () => {
    expect(await verify("test-secret", "1700000000", "POST", "/progress", '{"a":1}', VECTOR, 1700000000)).toBe(false);
    expect(await verify("test-secret", "1700000000", "GET", "/live", '{"a":1}', VECTOR, 1700000000)).toBe(false);
    expect(await verify("other", "1700000000", "POST", "/live", '{"a":1}', VECTOR, 1700000000)).toBe(false);
  });

  it("rejects malformed timestamps and signatures", async () => {
    for (const ts of ["", "1700000000.0", " 1700000000", "1e9", "abc", "-1700000000", "0x65"]) {
      expect(await verify("test-secret", ts, "POST", "/live", '{"a":1}', VECTOR, 1700000000)).toBe(false);
    }
    for (const sig of ["", VECTOR.toUpperCase(), VECTOR.slice(0, 63), VECTOR + "0", "z" + VECTOR.slice(1)]) {
      expect(await verify("test-secret", "1700000000", "POST", "/live", '{"a":1}', sig, 1700000000)).toBe(false);
    }
  });
});
