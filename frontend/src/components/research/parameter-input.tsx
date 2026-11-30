import { useEffect, useState } from "react";

import { Input } from "@/components/ui/input";

export function ParameterInput({
  name,
  value,
  disabled,
  onChange,
}: {
  name: string;
  value: string | number;
  disabled: boolean;
  onChange: (value: string | number) => void;
}) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => setDraft(String(value)), [value]);
  const numeric = typeof value === "number";
  return (
    <Input
      aria-label={name}
      className="bg-background"
      disabled={disabled}
      onBlur={() => setDraft(String(value))}
      onChange={(event) => {
        const text = event.target.value;
        setDraft(text);
        if (!numeric) onChange(text);
        else if (text.trim() && Number.isFinite(Number(text))) onChange(Number(text));
      }}
      size="default"
      step={numeric ? "any" : undefined}
      type={numeric ? "number" : "text"}
      value={draft}
    />
  );
}
