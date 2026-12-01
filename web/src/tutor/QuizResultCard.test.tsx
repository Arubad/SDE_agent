import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { QuizResultCard } from "./QuizResultCard";

const html = (el: React.ReactElement) => renderToStaticMarkup(el);
const grade = (over: Partial<{ score: number; given: string; answer: string }>) => ({
  id: "q1",
  score: 1,
  feedback: "Good.",
  given: "my words",
  answer: "the reference",
  explanation: "why",
  ...over,
});

describe("QuizResultCard", () => {
  it("shows the learner's own answer, not the reference, under 'Your answer'", () => {
    const out = html(<QuizResultCard result={{ skill_id: "s", grades: [grade({})], mastery: { before: 0.1, after: 0.4 } }} />);
    expect(out).toContain("Your answer: my words");
    expect(out).not.toContain("Your answer: the reference");
  });

  it("shows the reference answer only when the grade is below full marks", () => {
    const full = html(<QuizResultCard result={{ skill_id: "s", grades: [grade({})], mastery: { before: 0, after: 0 } }} />);
    expect(full).not.toContain("the reference");
    const part = html(
      <QuizResultCard result={{ skill_id: "s", grades: [grade({ score: 0.5 })], mastery: { before: 0, after: 0 } }} />,
    );
    expect(part).toContain("Answer: the reference");
  });

  it("omits 'Your answer' for a result from before the field existed", () => {
    const old = { id: "q1", score: 0, feedback: "x", answer: "b2", explanation: "" };
    const out = html(<QuizResultCard result={{ skill_id: "s", grades: [old], mastery: { before: 0, after: 0 } }} />);
    expect(out).not.toContain("Your answer");
    expect(out).toContain("Answer: b2");
  });
});
