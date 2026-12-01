import type { QuizResult } from "./chat";

/**
 * A graded quiz: per question the verdict, the grader's feedback, what the learner answered (`given`) and, when
 * the grade is below full marks, the reference answer. Results from before `given` existed show no "Your answer".
 */
export function QuizResultCard({ result }: { result: QuizResult }) {
  const { grades, mastery } = result;
  return (
    <div className="msg msg-result card stack">
      <strong>
        Quiz graded: mastery {Math.round(mastery.before * 100)}% → {Math.round(mastery.after * 100)}%
      </strong>
      {grades.map((g) => (
        <div key={g.id} className="small">
          <p className="para">
            <strong>{g.score >= 1 ? "Correct" : g.score > 0 ? "Partly right" : "Not yet"}.</strong> {g.feedback}
          </p>
          {g.given?.trim() && <p className="muted para">Your answer: {g.given.trim()}</p>}
          {g.score < 1 && g.answer && <p className="muted para">Answer: {g.answer}</p>}
          {g.explanation && <p className="muted para">{g.explanation}</p>}
        </div>
      ))}
    </div>
  );
}
