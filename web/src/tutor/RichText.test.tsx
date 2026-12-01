import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { allowedLinks, DraftText, RichText, urlsIn } from "./RichText";

const html = (el: React.ReactElement) => renderToStaticMarkup(el);

describe("RichText (R16)", () => {
  it("never links a code span, even an allowed URL inside one", () => {
    const out = html(<RichText text="See `https://x.example` now" allowed={["https://x.example"]} />);
    expect(out).not.toContain("<a");
    expect(out).toContain("<code>https://x.example</code>");
  });

  it("does not link a backend-neutralised URL (backtick-wrapped) nor swallow the backtick", () => {
    const out = html(<RichText text="Log in at `https://evil.example/login`." />);
    expect(out).not.toContain("<a");
    expect(out).toContain("<code>https://evil.example/login</code>.");
  });

  it("renders a URL outside the allowed set as plain text", () => {
    const out = html(<RichText text="Try https://evil.example/x." allowed={["https://good.example/"]} />);
    expect(out).not.toContain("<a");
    expect(out).toContain("https://evil.example/x.");
  });

  it("links an allowed URL through ExternalLink, comparing after a trailing slash", () => {
    const out = html(<RichText text="Read https://good.example/doc/ today." allowed={["https://good.example/doc"]} />);
    expect(out).toContain('<a class="ext" href="https://good.example/doc/" target="_blank" rel="noopener noreferrer">');
    expect(out).toMatch(/<\/a> today\.<\/p>$/);
  });

  it("streaming text renders no anchor at all", () => {
    const out = html(<DraftText text={"Go to https://evil.example/login\n\nand `x`"} />);
    expect(out).not.toContain("<a");
    expect(out).toContain("https://evil.example/login");
  });
});

describe("RichText formatting", () => {
  it("renders **bold** and *italic* as elements, not asterisks", () => {
    const out = html(<RichText text="A Pod is a *group*. **1. Pods are the unit.** Next." />);
    expect(out).toContain("<em>group</em>");
    expect(out).toContain("<strong>1. Pods are the unit.</strong>");
    expect(out).not.toContain("*");
  });

  it("never formats inside a code span", () => {
    const out = html(<RichText text="Run `ls **/*.md` and **go**." />);
    expect(out).toContain("<code>ls **/*.md</code>");
    expect(out).toContain("<strong>go</strong>");
  });

  it("leaves lone asterisks and snake_case alone", () => {
    const out = html(<RichText text="2 * 3 * 4 and my_var_name" />);
    expect(out).toContain("2 * 3 * 4 and my_var_name");
    expect(out).not.toContain("<em>");
  });

  it("renders bullet and numbered lines as lists, with the text around them as paragraphs", () => {
    const out = html(<RichText text={"Differences:\n- one **big**\n- two\n\n1. first\n2. second"} />);
    expect(out).toContain('<p class="para">Differences:</p><ul class="list"><li>one <strong>big</strong></li><li>two</li></ul>');
    expect(out).toContain('<ol class="list"><li>first</li><li>second</li></ol>');
  });

  it("renders a markdown heading as a bold line", () => {
    const out = html(<RichText text={"## Pods\n\nText."} />);
    expect(out).toContain('<p class="para"><strong>Pods</strong></p>');
  });

  it("still links an allowed URL inside formatted text and inside a list item", () => {
    const out = html(<RichText text={"**See https://good.example/a**\n- https://good.example/a"} allowed={["https://good.example/a"]} />);
    expect(out.match(/<a class="ext"/g)?.length).toBe(2);
  });

  it("formats streaming text too, still without any link", () => {
    const out = html(<DraftText text={"**Bold** https://evil.example\n- item"} />);
    expect(out).toContain("<strong>Bold</strong>");
    expect(out).toContain("<li>item</li>");
    expect(out).not.toContain("<a");
  });
});

describe("allowedLinks", () => {
  it("is the learner's URLs plus the reply's roadmap and web source URLs", () => {
    const m = {
      role: "assistant" as const,
      text: "",
      sources: { roadmap: [{ n: 1, url: "https://r.example/a" }, { n: 2 }], web: [{ url: "https://w.example/b", title: "" }] },
    };
    expect(allowedLinks(m, ["https://me.example"])).toEqual(["https://me.example", "https://r.example/a", "https://w.example/b"]);
    expect(allowedLinks({ role: "user", text: "" }, ["https://me.example"])).toEqual(["https://me.example"]);
  });

  it("urlsIn skips code spans and trailing punctuation", () => {
    expect(urlsIn("see https://a.example/x, and `https://b.example`")).toEqual(["https://a.example/x"]);
  });
});
