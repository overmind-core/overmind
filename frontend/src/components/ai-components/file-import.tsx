import { useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { FileTypeIcon } from "@/components/file-type-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import type { DatasetUpload } from "@/hooks/use-uploads";
import { formatBytes } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import type { UploadReadOptionsRequest } from "@/openapi";

export const IMPORT_ACCEPT =
  ".csv,.tsv,.json,.jsonl,.ndjson,.parquet,.xlsx,.gz,.pdf,.docx,.md,.txt,.png,.jpg,.jpeg,.webp";
const separators = [
  { label: "Comma", mark: ",", value: "comma" },
  { label: "Tab", mark: "Tab", value: "tab" },
  { label: "Semicolon", mark: ";", value: "semicolon" },
  { label: "Pipe", mark: "|", value: "pipe" },
] as const;
const encodings = [
  { label: "UTF-8", value: "utf-8-sig" },
  { label: "UTF-16", value: "utf-16" },
  { label: "Windows-1252", value: "windows-1252" },
] as const;

export function FileImport({
  entry,
  busy,
  onRemove,
  onClose,
  onRetry,
  onContinue,
  onRead,
}: {
  entry: DatasetUpload;
  busy?: boolean;
  onRemove: () => void;
  onClose?: () => void;
  onRetry: () => void;
  onContinue: () => void;
  onRead: (options: UploadReadOptionsRequest) => void;
}) {
  const reduce = useReducedMotion();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const info = entry.inspection;
  const options = entry.readOptions ?? info?.options ?? {};
  const csv = /\.(csv|tsv)(\.gz)?$/i.test(entry.file.name);
  const excel = /\.xlsx$/i.test(entry.file.name);
  const working = ["queued", "uploading", "counting"].includes(entry.status);
  const change = (patch: UploadReadOptionsRequest) => onRead({ ...options, ...patch });
  const columns = info?.columns ?? [];
  const rows = (info?.preview ?? []).slice(0, 5);
  const readingLabel = excel
    ? (options.sheet ?? info?.sheets?.[0] ?? "Excel")
    : `${separators.find((item) => item.value === (options.delimiter ?? "comma"))?.label ?? "Comma"} · ${encodings.find((item) => item.value === (options.encoding ?? "utf-8-sig"))?.label ?? "UTF-8"}`;
  return (
    <section
      aria-busy={working}
      aria-label={`Import ${entry.file.name}`}
      className="flex min-w-0 flex-col gap-3 text-foreground"
      data-slot="file-import"
    >
      <div className="flex min-w-0 items-start gap-2">
        <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-info/10 text-info">
          <FileTypeIcon className="size-3.5" filename={entry.file.name} />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5 pt-1">
          <div className="truncate text-[13px] leading-4 font-medium tracking-[-0.01em]">
            {entry.file.name}
          </div>
          <div className="truncate text-xs leading-4 text-muted-foreground tabular-nums">
            {entry.rows != null && `${entry.rows.toLocaleString()} rows, `}
            {columns.length > 0 && `${columns.length.toLocaleString()} columns shown, `}
            {formatBytes(entry.file.size)}
          </div>
        </div>
        <Button
          aria-label={onClose ? "Close" : `Remove ${entry.file.name}`}
          className="text-muted-foreground"
          disabled={busy}
          onClick={onClose ?? onRemove}
          size="icon-xs"
          type="button"
          variant="ghost"
        >
          <Icon.close className="size-3.5" />
        </Button>
      </div>
      <AnimatePresence initial={false} mode="wait">
        {columns.length > 0 ? (
          <motion.div
            animate={{ opacity: 1, y: 0 }}
            className={cn(
              "min-w-0 overflow-hidden rounded-sm bg-background",
              working && "opacity-50"
            )}
            initial={{ opacity: 0, y: reduce ? 0 : 4 }}
            key="preview"
          >
            <div className="overflow-x-auto overscroll-x-contain [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
              <table className="w-max min-w-full border-separate border-spacing-0 text-left text-xs leading-4">
                <caption className="sr-only">
                  The first {rows.length} rows of {entry.file.name}
                </caption>
                <thead>
                  <tr>
                    {columns.map((column) => (
                      <th
                        className="max-w-48 truncate px-2.5 pt-2 pb-1.5 font-medium whitespace-nowrap"
                        key={column}
                        scope="col"
                      >
                        {column}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row, index) => (
                    <tr key={index}>
                      {columns.map((column) => (
                        <td
                          className="max-w-48 truncate border-t border-border/60 px-2.5 py-1.5 whitespace-nowrap text-muted-foreground tabular-nums"
                          key={column}
                        >
                          {row[column] ?? ""}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </motion.div>
        ) : working ? (
          <div className="flex min-h-36 items-center justify-center gap-2 rounded-sm bg-background text-[13px] text-muted-foreground">
            <Spinner size="sm" />
            {entry.status === "uploading"
              ? `Uploading ${entry.percent}%`
              : entry.status === "queued"
                ? "Queued"
                : "Reading file"}
          </div>
        ) : (
          <p className="m-0 text-xs text-muted-foreground">
            {entry.status === "error" ? null : "Preview available after extraction."}
          </p>
        )}
      </AnimatePresence>
      {entry.error && (
        <p className="m-0 px-0.5 text-xs leading-4 text-destructive" role="alert">
          {entry.error}
        </p>
      )}
      <div className="-mt-0.5 flex min-h-6 min-w-0 items-center justify-between gap-2">
        {(csv || excel) && entry.uploadId ? (
          <Popover onOpenChange={setSettingsOpen} open={settingsOpen}>
            <PopoverTrigger asChild>
              <button
                aria-label={`How the file is read: ${readingLabel}`}
                className="inline-flex h-6 min-w-0 items-center gap-1.5 rounded-sm pr-1.5 pl-2 text-xs font-medium text-muted-foreground hover:bg-foreground/6 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                type="button"
              >
                <span className="truncate">{readingLabel}</span>
                <Icon.chevronDown className="size-3 shrink-0" />
              </button>
            </PopoverTrigger>
            <PopoverContent
              align="start"
              aria-label="File settings"
              className="flex w-72 flex-col gap-2.5 p-3"
              data-blur-background="false"
              sideOffset={6}
            >
              {csv && (
                <>
                  <div className="flex items-center gap-2">
                    <span className="w-20 flex-none text-xs text-muted-foreground">Separator</span>
                    <div
                      aria-label="Separator"
                      className="relative grid h-6 flex-1 grid-cols-4 rounded-sm bg-foreground/6 p-0.5"
                      role="radiogroup"
                    >
                      <span
                        aria-hidden="true"
                        className="absolute inset-y-0.5 left-0.5 w-[calc(25%-1px)] rounded-sm bg-card transition-transform duration-200 motion-reduce:transition-none"
                        style={{
                          transform: `translateX(${
                            Math.max(
                              0,
                              separators.findIndex(
                                (item) => item.value === (options.delimiter ?? "comma")
                              )
                            ) * 100
                          }%)`,
                        }}
                      />
                      {separators.map((item, index) => (
                        <button
                          aria-checked={(options.delimiter ?? "comma") === item.value}
                          aria-label={item.label}
                          className={cn(
                            "relative rounded-sm leading-none font-medium focus-visible:ring-2 focus-visible:ring-ring",
                            item.value === "tab" ? "text-[11px]" : "font-mono text-[13px]",
                            (options.delimiter ?? "comma") === item.value
                              ? "text-foreground"
                              : "text-muted-foreground"
                          )}
                          disabled={busy || working}
                          key={item.value}
                          onClick={() => change({ delimiter: item.value })}
                          onKeyDown={(event) => {
                            if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
                            event.preventDefault();
                            const next = (index + (event.key === "ArrowRight" ? 1 : 3)) % 4;
                            change({ delimiter: separators[next].value });
                            event.currentTarget.parentElement
                              ?.querySelectorAll<HTMLElement>("[role=radio]")
                              [next]?.focus();
                          }}
                          role="radio"
                          tabIndex={(options.delimiter ?? "comma") === item.value ? 0 : -1}
                          type="button"
                        >
                          {item.mark}
                        </button>
                      ))}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="w-20 text-xs text-muted-foreground">Encoding</span>
                    <Select
                      disabled={busy || working}
                      onValueChange={(value) =>
                        change({ encoding: value as UploadReadOptionsRequest["encoding"] })
                      }
                      value={options.encoding ?? "utf-8-sig"}
                    >
                      <SelectTrigger aria-label="Encoding" size="xs">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent data-blur-background="false">
                        {encodings.map((item) => (
                          <SelectItem key={item.value} value={item.value}>
                            {item.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                </>
              )}
              {excel && (info?.sheets?.length ?? 0) > 1 && (
                <div className="flex items-center gap-2">
                  <span className="w-20 text-xs text-muted-foreground">Sheet</span>
                  <Select
                    disabled={busy || working}
                    onValueChange={(sheet) => change({ sheet })}
                    value={options.sheet}
                  >
                    <SelectTrigger aria-label="Sheet" size="xs">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent data-blur-background="false">
                      {info?.sheets?.map((sheet) => (
                        <SelectItem key={sheet} value={sheet}>
                          {sheet}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              )}
              <div className="flex items-center gap-2">
                <span className="w-20 text-xs text-muted-foreground">Headers</span>
                <span className="flex flex-1 items-center justify-between text-xs">
                  First row
                  <Switch
                    aria-label="First row is headers"
                    checked={options.header ?? true}
                    disabled={busy || working}
                    onCheckedChange={(header) => change({ header })}
                    size="sm"
                  />
                </span>
              </div>
            </PopoverContent>
          </Popover>
        ) : (
          <span />
        )}
        {entry.status === "error" && (
          <Button disabled={busy} onClick={onRetry} size="xs" type="button">
            Retry
          </Button>
        )}
        {entry.status !== "error" && !entry.reviewed && (
          <Button disabled={busy || working} onClick={onContinue} size="xs" type="button">
            {working && <Spinner size="sm" />}Continue
          </Button>
        )}
        {entry.reviewed && <span className="text-xs text-success">Ready</span>}
      </div>
    </section>
  );
}

export function FileImportPicker({
  disabled,
  onFiles,
  onError,
}: {
  disabled?: boolean;
  onFiles: (files: File[]) => void;
  onError: (message: string) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const depth = useRef(0);
  const [dragging, setDragging] = useState(false);
  return (
    <section
      aria-label="Import"
      className="flex min-w-0 flex-col gap-3"
      data-slot="file-import"
      onDragEnter={(event) => {
        event.preventDefault();
        if (!disabled) {
          depth.current++;
          setDragging(true);
        }
      }}
      onDragLeave={() => {
        depth.current = Math.max(0, depth.current - 1);
        if (!depth.current) setDragging(false);
      }}
      onDragOver={(event) => {
        event.preventDefault();
        event.stopPropagation();
      }}
      onDrop={(event) => {
        event.preventDefault();
        event.stopPropagation();
        depth.current = 0;
        setDragging(false);
        if (disabled) return;
        if (
          Array.from(event.dataTransfer.items).some(
            (item) => item.webkitGetAsEntry?.()?.isDirectory
          )
        ) {
          onError("Drop files, not folders.");
          return;
        }
        onFiles(Array.from(event.dataTransfer.files));
      }}
      onPaste={(event) => {
        if (
          disabled ||
          event.target instanceof HTMLInputElement ||
          event.target instanceof HTMLTextAreaElement
        )
          return;
        const text = event.clipboardData.getData("text/plain");
        if (!text.trim()) return;
        event.preventDefault();
        onFiles([
          new File([text], text.includes("\t") ? "Pasted cells.tsv" : "Pasted cells.csv", {
            type: "text/plain",
          }),
        ]);
      }}
    >
      <div className="flex items-center gap-2">
        <span className="inline-flex size-6 items-center justify-center rounded-md bg-info/10 text-info">
          <Icon.upload className="size-3.5" />
        </span>
        <span className="text-[13px] font-medium">Import</span>
      </div>
      <input
        accept={IMPORT_ACCEPT}
        aria-label="Choose dataset files"
        className="hidden"
        disabled={disabled}
        multiple
        onChange={(event) => {
          onFiles(Array.from(event.target.files ?? []));
          event.target.value = "";
        }}
        ref={input}
        type="file"
      />
      <button
        className={cn(
          "group flex min-h-36 w-full cursor-pointer flex-col items-center justify-center gap-1 rounded-sm bg-background px-4 py-6 text-center outline-dashed outline-transparent transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50",
          dragging && "bg-info/10 outline-info"
        )}
        disabled={disabled}
        onClick={() => input.current?.click()}
        type="button"
      >
        <span className="mb-2 inline-flex size-8 items-center justify-center rounded-sm border border-border bg-card text-muted-foreground">
          <Icon.upload className="size-4" />
        </span>
        <span className="text-[13px] font-medium">
          {dragging ? (
            "Drop to import"
          ) : (
            <>
              Drop data, or <span className="underline underline-offset-2">choose a file</span>
            </>
          )}
        </span>
        <span className="text-xs leading-4 text-muted-foreground">
          Tables, documents or images. You can paste cells too.
        </span>
      </button>
    </section>
  );
}
