import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";

export function SignalsTimePicker({
  days,
  start,
  end,
  onDaysChange,
  onRangeChange,
}: {
  days: number;
  start?: string;
  end?: string;
  onDaysChange: (days: 7 | 14 | 30) => void;
  onRangeChange: (start: string, end: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const today = new Date().toISOString().slice(0, 10);
  const earliest = new Date(Date.now() - 364 * 86400000).toISOString().slice(0, 10);
  const [from, setFrom] = useState(start ?? today);
  const [to, setTo] = useState(end ?? today);
  const valid = Boolean(from && to && from >= earliest && from <= to && to <= today);
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next);
        if (next) {
          setFrom(start ?? new Date(Date.now() - (days - 1) * 86400000).toISOString().slice(0, 10));
          setTo(end ?? today);
        }
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <Button aria-label="Signals time picker" size="xs" variant="secondary">
          <Icon.job />
          {start && end ? `${start} – ${end}` : `Last ${days} days`}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 p-3 space-y-3">
        <div className="flex gap-1">
          {([7, 14, 30] as const).map((range) => (
            <Button
              aria-pressed={!start && days === range}
              key={range}
              onClick={() => {
                onDaysChange(range);
                setOpen(false);
              }}
              size="xs"
              variant={!start && days === range ? "secondary" : "ghost"}
            >
              Last {range} days
            </Button>
          ))}
        </div>
        <div className="text-xs text-muted-foreground">Custom range · UTC</div>
        <div className="grid grid-cols-2 gap-2">
          <label className="space-y-1 text-xs">
            From
            <Input
              aria-label="Signals from date"
              max={to || today}
              min={earliest}
              onInput={(event) => setFrom(event.currentTarget.value)}
              type="date"
              value={from}
            />
          </label>
          <label className="space-y-1 text-xs">
            To
            <Input
              aria-label="Signals to date"
              max={today}
              min={from || earliest}
              onInput={(event) => setTo(event.currentTarget.value)}
              type="date"
              value={to}
            />
          </label>
        </div>
        <Button
          className="w-full"
          disabled={!valid}
          onClick={() => {
            onRangeChange(from, to);
            setOpen(false);
          }}
          size="sm"
        >
          Apply range
        </Button>
      </PopoverContent>
    </Popover>
  );
}
