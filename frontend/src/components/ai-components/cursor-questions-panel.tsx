// Adapted from AI SDK Agents cursor-questions-panel; see NOTICE.md.
import { useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Kbd } from "@/components/ui/kbd";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import type { ChatQuestion } from "@/openapi";

export function CursorQuestionsPanel({
  questions,
  state,
  disabled,
  onSubmit,
  answers,
}: {
  questions: ChatQuestion[];
  answers?: Record<string, string>;
  state: "pending" | "answered" | "cancelled";
  disabled?: boolean;
  onSubmit: (text: string, answers: Record<string, string>) => Promise<void>;
}) {
  const [index, setIndex] = useState(0);
  const [picks, setPicks] = useState<Record<string, string[]>>({});
  const [other, setOther] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [error, setError] = useState(false);
  const focusQuestion = useRef(false);
  const reduce = useReducedMotion();
  const question = questions[index];
  const answered = (id: string) => !!(picks[id]?.length || other[id]?.trim());
  const locked = disabled || sending || state !== "pending";
  const goTo = (next: number) => {
    focusQuestion.current = true;
    setIndex(next);
  };
  const pick = (option: string) => {
    if (locked) return;
    setPicks((values) => ({
      ...values,
      [question.id]: question.multiSelect
        ? values[question.id]?.includes(option)
          ? values[question.id].filter((value) => value !== option)
          : [...(values[question.id] ?? []), option]
        : [option],
    }));
    if (!question.multiSelect) setOther((values) => ({ ...values, [question.id]: "" }));
  };
  const submit = async () => {
    if (locked || !questions.every((q) => answered(q.id))) return;
    setSending(true);
    setError(false);
    try {
      await onSubmit(
        questions
          .map(
            (q) =>
              `${q.question}\n${[...(picks[q.id] ?? []), other[q.id]?.trim()].filter(Boolean).join(", ")}`
          )
          .join("\n\n"),
        Object.fromEntries(
          questions.map((q) => [
            q.id,
            [...(picks[q.id] ?? []), other[q.id]?.trim()].filter(Boolean).join(", "),
          ])
        )
      );
    } catch {
      setError(true);
    } finally {
      setSending(false);
    }
  };
  if (!question) return null;
  if (state === "answered" && answers)
    return (
      <section
        aria-label="Answered agent questions"
        className="space-y-3 rounded-md border border-border bg-card p-3 text-xs"
      >
        {questions.map((q) => (
          <div key={q.id}>
            <p className="text-muted-foreground">{q.question}</p>
            <p>{answers[q.id]}</p>
          </div>
        ))}
      </section>
    );
  return (
    <section
      aria-label="Agent questions"
      className="questions-panel border border-border bg-card p-3 text-xs"
      onKeyDown={(event) => {
        if (
          (event.target as HTMLElement).matches("textarea,input") ||
          locked ||
          event.altKey ||
          event.ctrlKey ||
          event.metaKey
        )
          return;
        if (/^[1-6]$/.test(event.key) && question.options[Number(event.key) - 1]) {
          event.preventDefault();
          pick(question.options[Number(event.key) - 1]);
        }
      }}
    >
      <div className="mb-3 flex items-center gap-2 text-muted-foreground">
        <img alt="" className="size-4" height={16} src="/favicon.png" width={16} />
        <span className="flex-1">
          {state === "pending"
            ? "Questions"
            : state === "answered"
              ? "Answered"
              : "Question cancelled"}
        </span>
        <span>
          {index + 1} of {questions.length}
        </span>
      </div>
      {questions.length > 1 && (
        <div aria-hidden className="mb-3 flex gap-1">
          {questions.map((item, i) => (
            <span
              className="h-0.5 flex-1 rounded-xs bg-border data-[current=true]:bg-foreground data-[past=true]:bg-muted-foreground"
              data-current={i === index}
              data-past={i < index}
              key={item.id}
            />
          ))}
        </div>
      )}
      <AnimatePresence initial={false} mode="wait">
        <motion.div
          animate={{ opacity: 1, x: 0 }}
          className="space-y-2"
          exit={{ opacity: 0, x: -6 }}
          initial={{ opacity: 0, x: 6 }}
          key={question.id}
          transition={{ duration: reduce ? 0 : 0.15 }}
        >
          <h3
            className="questions-panel-question leading-5 outline-none"
            ref={(node) => {
              if (node && focusQuestion.current) {
                focusQuestion.current = false;
                node.focus();
              }
            }}
            tabIndex={-1}
          >
            {question.question}
          </h3>
          <div aria-label={question.question} className="space-y-1" role="group">
            {question.options.map((option, i) => (
              <Button
                aria-label={option}
                aria-pressed={!!picks[question.id]?.includes(option)}
                className="questions-panel-option h-auto w-full justify-start whitespace-normal py-1.5 text-left text-xs font-normal"
                disabled={locked}
                key={option}
                onClick={() => pick(option)}
                size="xs"
                variant={picks[question.id]?.includes(option) ? "secondary" : "outline"}
              >
                <Kbd aria-hidden>{i + 1}</Kbd>
                <span className="min-w-0 flex-1">{option}</span>
                {picks[question.id]?.includes(option) && <Icon.success aria-hidden />}
              </Button>
            ))}
          </div>
          {state === "pending" && (
            <Textarea
              aria-label={`Your answer: ${question.question}`}
              className="min-h-14 text-xs md:text-xs"
              disabled={locked}
              onChange={(event) => {
                setOther((values) => ({ ...values, [question.id]: event.target.value }));
                if (!question.multiSelect) setPicks((values) => ({ ...values, [question.id]: [] }));
              }}
              placeholder={
                question.options.length ? "Or write your own answer…" : "Write your answer…"
              }
              value={other[question.id] ?? ""}
            />
          )}
        </motion.div>
      </AnimatePresence>
      {error && (
        <p className="mt-2 text-error" role="alert">
          Could not send your answers. Try again.
        </p>
      )}
      <div className="mt-3 flex justify-end gap-2 border-t border-border/70 pt-3">
        <Button
          disabled={index === 0 || sending}
          onClick={() => goTo(index - 1)}
          size="xs"
          variant="secondary"
        >
          Back
        </Button>
        {index < questions.length - 1 ? (
          <Button
            disabled={sending || (state === "pending" && !answered(question.id))}
            onClick={() => goTo(index + 1)}
            size="xs"
            variant="secondary"
          >
            Next
          </Button>
        ) : (
          state === "pending" && (
            <Button
              disabled={locked || !questions.every((q) => answered(q.id))}
              onClick={() => void submit()}
              size="xs"
            >
              {sending ? <Spinner size="sm" /> : <Icon.send />}Submit answers
            </Button>
          )
        )}
      </div>
    </section>
  );
}
