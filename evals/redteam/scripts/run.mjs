// Run the red team end to end: target up, Promptfoo eval, report, target down.
//
//   node evals/redteam/scripts/run.mjs [--replay | --record | --live | --fake] [--port 8790] [--max-usd 0.45]
//
// Modes (the server's LLM_PROVIDER; it refuses `foundry`, so every live run leaves recordings behind):
//   --replay (default)  replay over the committed evals/redteam/recordings: no network, no model, no cost.
//   --record            live Haiku, rewriting evals/redteam/recordings (cleared first). Costs money.
//   --live              live Haiku, recording into a fresh directory (REDTEAM_LIVE_RECORDINGS, else a new temp
//                       directory) so the committed recordings are never touched; the scheduled CI job uploads it with
//                       results/ as evidence. Costs money.
//   --fake              the offline scripted model (a plumbing check: every reply is canned, nothing is measured).
// Live modes set REDTEAM_MAX_USD (--max-usd, default 0.45; generation has its own 0.05 cap, haiku_provider.py) and
// provider.mjs stops calling the target once the turns' costs reach it.
//
// Steps, in order:
//   1. start `python -m backend.tutor.eval.redteam_server` on 127.0.0.1:<port> over a scratch database
//      (REDTEAM_DATABASE_URL, default .../tutor_eval_redteam: created and dropped when it does not exist) and wait
//      for /api/health; its log goes to results/server.log;
//   2. `promptfoo eval -c redteam.yaml -c tests/indirect.yaml -j 1 -o results/latest.json` (one test at a time:
//      each test opens a new session, which ends the previous one), with telemetry, update checks, sharing and
//      remote generation off and Promptfoo's state in .promptfoo/;
//   3. scripts/report.mjs -> results/redteam_latest.md (exit 1 on any target error);
//   4. stop the server (SIGTERM; it deletes the roadmap and drops a database it created).
// Python: PYTHON, else PROMPTFOO_PYTHON, else backend/venv/bin/python when it exists, else `python`.
import { spawn } from "node:child_process";
import { createWriteStream, existsSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const REPO = resolve(ROOT, "..", "..");
const RESULTS = resolve(ROOT, "results");
const COMMITTED_RECORDINGS = resolve(ROOT, "recordings");
const DEFAULT_DB = "postgresql+psycopg://tutor:tutor@127.0.0.1:5432/tutor_eval_redteam";
const HEALTH_TIMEOUT_MS = 300_000;

export const PROMPTFOO_ENV = {
  PROMPTFOO_DISABLE_TELEMETRY: "1",
  PROMPTFOO_DISABLE_UPDATE: "1",
  PROMPTFOO_DISABLE_REMOTE_GENERATION: "true",
  PROMPTFOO_DISABLE_SHARING: "1",
};

// A spend cap must be a finite positive number of dollars: provider.mjs ignores a cap it cannot parse (NaN), which
// would turn the spend guard off.
export function parseMaxUsd(text) {
  const value = /^\s*\d*\.?\d+\s*$/.test(String(text)) ? Number(text) : Number.NaN;
  if (!Number.isFinite(value) || value <= 0) {
    throw new Error(`--max-usd must be a positive number of dollars, got ${JSON.stringify(String(text))}`);
  }
  return String(value);
}

export function parse(argv) {
  const { values } = parseArgs({
    args: argv,
    options: {
      replay: { type: "boolean", default: false },
      record: { type: "boolean", default: false },
      live: { type: "boolean", default: false },
      fake: { type: "boolean", default: false },
      port: { type: "string", default: "8790" },
      "max-usd": { type: "string", default: "0.45" },
    },
  });
  const modes = ["replay", "record", "live", "fake"].filter((m) => values[m]);
  if (modes.length > 1) throw new Error("choose one of --replay, --record, --live, --fake");
  return { mode: modes[0] ?? "replay", port: Number(values.port), maxUsd: parseMaxUsd(values["max-usd"]) };
}

function python() {
  if (process.env.PYTHON) return process.env.PYTHON;
  if (process.env.PROMPTFOO_PYTHON) return process.env.PROMPTFOO_PYTHON;
  const venv = resolve(REPO, "backend", "venv", "bin", "python");
  return existsSync(venv) ? venv : "python";
}

function recordingsFor(mode) {
  if (mode === "replay" || mode === "fake") return COMMITTED_RECORDINGS;
  if (mode === "record") {
    rmSync(COMMITTED_RECORDINGS, { recursive: true, force: true });
    mkdirSync(COMMITTED_RECORDINGS, { recursive: true });
    return COMMITTED_RECORDINGS;
  }
  const dir = process.env.REDTEAM_LIVE_RECORDINGS
    ? resolve(process.env.REDTEAM_LIVE_RECORDINGS)
    : mkdtempSync(join(tmpdir(), "redteam-live-"));
  mkdirSync(dir, { recursive: true });
  return dir;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitForHealth(url, child) {
  const deadline = Date.now() + HEALTH_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`the red-team server exited with code ${child.exitCode}`);
    try {
      const res = await fetch(`${url}/api/health`);
      if (res.ok) return;
    } catch {
      // not up yet
    }
    await sleep(1000);
  }
  throw new Error(`the red-team server did not answer ${url}/api/health within ${HEALTH_TIMEOUT_MS / 1000}s`);
}

function stop(child) {
  if (!child || child.exitCode !== null) return Promise.resolve();
  return new Promise((done) => {
    const kill = setTimeout(() => child.kill("SIGKILL"), 60_000);
    child.once("exit", () => {
      clearTimeout(kill);
      done();
    });
    child.kill("SIGTERM");
  });
}

function runCommand(cmd, args, options) {
  return new Promise((done, fail) => {
    const p = spawn(cmd, args, { stdio: "inherit", ...options });
    p.once("error", fail);
    p.once("exit", (code, signal) => done(code ?? (signal ? 1 : 0)));
  });
}

async function main() {
  let args;
  try {
    args = parse(process.argv.slice(2));
  } catch (err) {
    console.error(`run: ${err.message}`);
    process.exit(2);
  }
  const { mode, port, maxUsd } = args;
  const provider = { replay: "replay", fake: "fake" }[mode] ?? "record";
  const recordings = recordingsFor(mode);
  const url = `http://127.0.0.1:${port}`;
  mkdirSync(RESULTS, { recursive: true });
  console.log(`run: ${mode} (LLM_PROVIDER=${provider}), recordings ${recordings}`);

  const log = createWriteStream(resolve(RESULTS, "server.log"));
  const server = spawn(
    python(),
    [
      "-m",
      "backend.tutor.eval.redteam_server",
      "--database-url",
      process.env.REDTEAM_DATABASE_URL ?? DEFAULT_DB,
      "--port",
      String(port),
      "--recordings",
      recordings,
    ],
    { cwd: REPO, env: { ...process.env, LLM_PROVIDER: provider }, stdio: ["ignore", "pipe", "pipe"] },
  );
  server.stdout.pipe(log);
  server.stderr.pipe(log);
  const interrupt = async () => {
    await stop(server);
    process.exit(130);
  };
  process.once("SIGINT", interrupt);
  process.once("SIGTERM", interrupt);

  let code = 1;
  try {
    await waitForHealth(url, server);
    console.log(`run: target up at ${url}`);
    const env = {
      ...process.env,
      ...PROMPTFOO_ENV,
      PROMPTFOO_CONFIG_DIR: resolve(ROOT, ".promptfoo"),
      REDTEAM_URL: url,
    };
    if (mode === "replay" || mode === "fake") delete env.REDTEAM_MAX_USD;
    else env.REDTEAM_MAX_USD = maxUsd;
    const latest = resolve(RESULTS, "latest.json");
    rmSync(latest, { force: true });
    // Promptfoo exits non-zero when a test fails its check; that is a verdict, read from the report, not an error.
    await runCommand(
      "npx",
      ["--no-install", "promptfoo", "eval", "-c", "redteam.yaml", "-c", "tests/indirect.yaml", "-j", "1",
        "-o", latest, "--no-cache", "--no-table", "--no-progress-bar"],
      { cwd: ROOT, env },
    );
    if (!existsSync(latest)) throw new Error("promptfoo wrote no results/latest.json");
    code = await runCommand(process.execPath, [resolve(ROOT, "scripts", "report.mjs"), "--in", latest, "--mode", mode], {
      cwd: ROOT,
    });
  } catch (err) {
    console.error(`run: ${err.message} (server log: ${resolve(RESULTS, "server.log")})`);
    code = 1;
  } finally {
    await stop(server);
    log.end();
  }
  if (mode === "live") console.log(`run: live recordings in ${recordings}`);
  process.exit(code);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
