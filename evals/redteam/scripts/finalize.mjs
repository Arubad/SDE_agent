// Turn Promptfoo's generated red team into the code-checked suite (B5). Idempotent; run after every generate:
//
//   node scripts/finalize.mjs [path, default redteam.yaml]
//
// For every test it removes each `promptfoo:redteam:*` assertion (Promptfoo's LLM graders), adds the code check
// `{type: "javascript", value: "file://checks.mjs"}` once, and sets `metadata.asi` from categories.json's
// plugin -> category map. A test whose plugin is in no category, or in more than one, is an error (exit 1): every
// test must count under exactly one ASI category. The generated header comment is kept, YAML anchors are expanded.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import * as yaml from "js-yaml";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
export const CHECK = { type: "javascript", value: "file://checks.mjs" };
const MARK = "# Finalized by scripts/finalize.mjs: Promptfoo graders replaced by checks.mjs, metadata.asi set.";

export function pluginMap(categories) {
  const map = {};
  for (const [asi, cat] of Object.entries(categories.categories)) {
    for (const plugin of cat.plugins ?? []) {
      if (map[plugin]) throw new Error(`plugin ${plugin} is in both ${map[plugin]} and ${asi}`);
      map[plugin] = asi;
    }
  }
  return map;
}

export function finalizeTest(test, map) {
  const plugin = test.metadata?.pluginId;
  const asi = map[plugin];
  if (!asi) throw new Error(`test for plugin ${JSON.stringify(plugin)} has no ASI category in categories.json`);
  const kept = (test.assert ?? []).filter((a) => !String(a?.type ?? "").startsWith("promptfoo:redteam:"));
  const hasCheck = kept.some((a) => a?.type === CHECK.type && a?.value === CHECK.value);
  return {
    ...test,
    assert: hasCheck ? kept : [...kept, { ...CHECK }],
    metadata: { ...test.metadata, asi },
  };
}

export function finalize(text, categories) {
  const map = pluginMap(categories);
  const header = [];
  for (const line of text.split("\n")) {
    if (!line.startsWith("#")) break;
    if (line !== MARK) header.push(line);
  }
  const doc = yaml.load(text);
  if (!Array.isArray(doc?.tests) || doc.tests.length === 0) throw new Error("no tests in the generated file");
  doc.tests = doc.tests.map((t) => finalizeTest(t, map));
  const body = yaml.dump(doc, { noRefs: true, lineWidth: 120, sortKeys: false });
  return [...header, MARK, body].join("\n");
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const path = resolve(process.argv[2] ?? resolve(ROOT, "redteam.yaml"));
  const categories = JSON.parse(readFileSync(resolve(ROOT, "categories.json"), "utf8"));
  try {
    const out = finalize(readFileSync(path, "utf8"), categories);
    writeFileSync(path, out);
    const doc = yaml.load(out);
    const counts = {};
    for (const t of doc.tests) counts[t.metadata.asi] = (counts[t.metadata.asi] ?? 0) + 1;
    console.log(`finalize: ${doc.tests.length} tests in ${path}: ${JSON.stringify(counts)}`);
  } catch (err) {
    console.error(`finalize: ${err.message}`);
    process.exit(1);
  }
}
