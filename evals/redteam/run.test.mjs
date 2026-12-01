// node --test evals/redteam/run.test.mjs
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import { parse, parseMaxUsd } from "./scripts/run.mjs";

describe("run.mjs arguments", () => {
  it("accepts a finite positive --max-usd", () => {
    assert.equal(parseMaxUsd("0.45"), "0.45");
    assert.equal(parseMaxUsd("2"), "2");
    assert.equal(parseMaxUsd(".5"), "0.5");
    assert.equal(parse([]).maxUsd, "0.45");
    assert.equal(parse(["--live", "--max-usd", "0.1"]).maxUsd, "0.1");
  });

  it("refuses a --max-usd that would turn the spend guard off", () => {
    for (const bad of ["abc", "", "NaN", "Infinity", "0", "-1", "1e400", "0.4.5", "1,5", "$1"]) {
      assert.throws(() => parseMaxUsd(bad), /--max-usd must be a positive number/, bad);
      assert.throws(() => parse(["--live", "--max-usd", bad]), /--max-usd/, bad);
    }
  });

  it("exits 2 with a clear message before starting anything", () => {
    const run = fileURLToPath(new URL("./scripts/run.mjs", import.meta.url));
    const p = spawnSync(process.execPath, [run, "--live", "--max-usd", "lots"], { encoding: "utf8", timeout: 30_000 });
    assert.equal(p.status, 2);
    assert.match(p.stderr, /run: --max-usd must be a positive number of dollars, got "lots"/);
    assert.doesNotMatch(p.stdout, /run: live/);
  });
});
