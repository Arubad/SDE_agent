import { ExternalLink } from "../ExternalLink";
import type { ChatMessage } from "./chat";

// The backtick is excluded: the backend neutralises a disallowed URL by wrapping it in a code span (R16).
const URL_RE = /https?:\/\/[^\s<>"'`]+/g;
const CODE_RE = /`([^`\n]+)`/g;
const TRAIL_RE = /[.,;:!?)\]]+$/;

/** A URL as the link allow-list compares it: trailing `/` dropped (as the backend's `sanitize_links` does). */
export function normUrl(url: string): string {
  return url.replace(/\/+$/, "");
}

/** The http(s) URLs in `text`, trailing sentence punctuation dropped; URLs inside code spans are not counted. */
export function urlsIn(text: string): string[] {
  const out: string[] = [];
  for (const part of text.split(CODE_RE).filter((_, i) => i % 2 === 0)) {
    for (const m of part.matchAll(URL_RE)) out.push(m[0].replace(TRAIL_RE, ""));
  }
  return out;
}

/** The URLs a message may link: the learner's own URLs, plus a reply's roadmap and web source URLs (R16). */
export function allowedLinks(m: ChatMessage, learnerUrls: readonly string[]): string[] {
  const sources = m.sources ? [...m.sources.roadmap.map((r) => r.url), ...m.sources.web.map((w) => w.url)] : [];
  return [...learnerUrls, ...sources.filter((u): u is string => !!u)];
}

/** Text with http(s) URLs: a URL in `allowed` (by `normUrl`) becomes an anchor, any other stays plain text. */
function linkify(text: string, key: string, allowed: ReadonlySet<string>) {
  const out: React.ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(URL_RE)) {
    const trail = TRAIL_RE.exec(m[0])?.[0] ?? "";
    const url = m[0].slice(0, m[0].length - trail.length);
    if (!allowed.has(normUrl(url))) continue;
    const at = m.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    out.push(<ExternalLink key={`${key}-${at}`} url={url} label={url} />);
    last = at + url.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

// `**bold**`, or `*italic*` whose asterisks touch the words inside and no word outside (so `2 * 3` and `a*b*c`
// stay as they are). Underscores are never emphasis: identifiers like `my_var_name` are common in replies.
const EMPH_RE = /\*\*([^*\n]+?)\*\*|(?<![*\w])\*(?![\s*])([^*\n]+?)(?<![\s*])\*(?![*\w])/g;

/** Text with `**bold**` and `*italic*` as `<strong>` / `<em>`; every text piece, inside or out, is linkified. */
function emphasis(text: string, key: string, allowed: ReadonlySet<string>) {
  const out: React.ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(EMPH_RE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(...linkify(text.slice(last, at), `${key}-${last}`, allowed));
    const inner = linkify(m[1] ?? m[2], `${key}-e${at}`, allowed);
    out.push(m[1] !== undefined ? <strong key={`${key}-s${at}`}>{inner}</strong> : <em key={`${key}-i${at}`}>{inner}</em>);
    last = at + m[0].length;
  }
  if (last < text.length) out.push(...linkify(text.slice(last), `${key}-${last}`, allowed));
  return out;
}

/** A line: code spans render as `<code>` text (never formatted or linked); the rest gets emphasis and links. */
function inline(line: string, key: string, allowed: ReadonlySet<string>) {
  const out: React.ReactNode[] = [];
  let last = 0;
  for (const m of line.matchAll(CODE_RE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(...emphasis(line.slice(last, at), `${key}-${last}`, allowed));
    out.push(<code key={`${key}-c${at}`}>{m[1]}</code>);
    last = at + m[0].length;
  }
  if (last < line.length) out.push(...emphasis(line.slice(last), `${key}-${last}`, allowed));
  return out;
}

function paragraphs(text: string): string[] {
  return text
    .split(/\n{2,}/)
    .map((p) => p.trim())
    .filter(Boolean);
}

const BULLET_RE = /^\s*[-*•]\s+(.*)$/;
const NUMBER_RE = /^\s*(\d{1,3})[.)]\s+(.*)$/;
const HEADING_RE = /^\s{0,3}#{1,6}\s+(.*?)[\s#]*$/;

type Block =
  | { kind: "p"; lines: string[] }
  | { kind: "h"; text: string }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; start: number; items: string[] };

/** A paragraph's lines grouped into runs: bullet lines, numbered lines, headings and plain text. */
export function blocks(paragraph: string): Block[] {
  const out: Block[] = [];
  for (const line of paragraph.split("\n")) {
    const prev = out[out.length - 1];
    const heading = HEADING_RE.exec(line);
    const bullet = BULLET_RE.exec(line);
    const number = NUMBER_RE.exec(line);
    if (heading) out.push({ kind: "h", text: heading[1] });
    else if (bullet) {
      if (prev?.kind === "ul") prev.items.push(bullet[1]);
      else out.push({ kind: "ul", items: [bullet[1]] });
    } else if (number) {
      if (prev?.kind === "ol") prev.items.push(number[2]);
      else out.push({ kind: "ol", start: Number(number[1]), items: [number[2]] });
    } else if (prev?.kind === "p") prev.lines.push(line);
    else out.push({ kind: "p", lines: [line] });
  }
  return out;
}

function renderBlock(b: Block, key: string, allowed: ReadonlySet<string>) {
  switch (b.kind) {
    case "h":
      return (
        <p key={key} className="para">
          <strong>{inline(b.text, key, allowed)}</strong>
        </p>
      );
    case "ul":
      return (
        <ul key={key} className="list">
          {b.items.map((t, i) => (
            <li key={i}>{inline(t, `${key}-${i}`, allowed)}</li>
          ))}
        </ul>
      );
    case "ol":
      return (
        <ol key={key} className="list" start={b.start === 1 ? undefined : b.start}>
          {b.items.map((t, i) => (
            <li key={i}>{inline(t, `${key}-${i}`, allowed)}</li>
          ))}
        </ol>
      );
    default:
      return (
        <p key={key} className="para">
          {inline(b.lines.join("\n"), key, allowed)}
        </p>
      );
  }
}

function formatted(text: string, allowed: ReadonlySet<string>) {
  return paragraphs(text).flatMap((p, i) => blocks(p).map((b, j) => renderBlock(b, `${i}.${j}`, allowed)));
}

/**
 * Assistant or user text as paragraphs, lists and bold headings, with `**bold**`, `*italic*` and code spans.
 * Never HTML: everything is built from React elements. Only URLs in `allowed` (the reply's sources and the
 * learner's own URLs, R16) become anchors; code spans render as `<code>` and are never formatted or linked.
 */
export function RichText({ text, allowed = [] }: { text: string; allowed?: Iterable<string> }) {
  return <>{formatted(text, new Set([...allowed].map(normUrl)))}</>;
}

/** A reply still streaming: raw, unsanitised model text. Formatted the same way, but with no links at all (R16). */
export function DraftText({ text }: { text: string }) {
  return <>{formatted(text, new Set())}</>;
}
