import { useRef, useState } from "react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { AgentIdentityIcon, libraryIcons, pixelIcons } from "./agent-icon";

async function readAgentIcon(file: File): Promise<string> {
  if (!["image/png", "image/jpeg", "image/webp"].includes(file.type))
    throw new Error("Choose a PNG, JPG, or WebP image.");
  if (file.size > 2 * 1024 * 1024) throw new Error("Choose an image smaller than 2 MB.");
  const bitmap = await createImageBitmap(file);
  try {
    const canvas = document.createElement("canvas");
    canvas.width = 128;
    canvas.height = 128;
    const context = canvas.getContext("2d");
    if (!context) throw new Error("This browser could not read the image.");
    const scale = Math.min(128 / bitmap.width, 128 / bitmap.height);
    const width = bitmap.width * scale;
    const height = bitmap.height * scale;
    context.drawImage(bitmap, (128 - width) / 2, (128 - height) / 2, width, height);
    const image = canvas.toDataURL("image/png");
    if (image.length > 90000) throw new Error("This image is too detailed. Choose a simpler icon.");
    return image;
  } finally {
    bitmap.close();
  }
}

export function AgentIconPicker({
  value,
  onChange,
  onBusyChange,
}: {
  value: string;
  onChange: (value: string) => void;
  onBusyChange: (busy: boolean) => void;
}) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const upload = async (file?: File) => {
    if (!file) return;
    setError("");
    setBusy(true);
    onBusyChange(true);
    try {
      onChange(await readAgentIcon(file));
    } catch (e) {
      setError(e instanceof Error ? e.message : "The image could not be read.");
    } finally {
      setBusy(false);
      onBusyChange(false);
    }
  };
  return (
    <Tabs
      className="agent-icon-picker"
      defaultValue={
        value.startsWith("data:")
          ? "upload"
          : value.startsWith("library:") || value === "agent"
            ? "library"
            : "pixel"
      }
    >
      <TabsList aria-label="Icon source">
        <TabsTrigger disabled={busy} value="library">
          Library
        </TabsTrigger>
        <TabsTrigger disabled={busy} value="pixel">
          Pixel icons
        </TabsTrigger>
        <TabsTrigger disabled={busy} value="upload">
          Upload
        </TabsTrigger>
      </TabsList>
      {(
        [
          ["library", libraryIcons.map(([id, label]) => [`library:${id}`, label])],
          ["pixel", pixelIcons],
        ] as const
      ).map(([tab, options]) => (
        <TabsContent key={tab} value={tab}>
          <fieldset className="agent-icon-grid" disabled={busy}>
            <legend className="sr-only">
              {tab === "library" ? "Library icons" : "Pixel icons"}
            </legend>
            {options.map(([id, label]) => (
              <label className="agent-icon-option" data-selected={id === value} key={id}>
                <input
                  aria-label={label}
                  checked={value === id}
                  className="sr-only"
                  name="agent-icon"
                  onChange={() => onChange(id)}
                  type="radio"
                  value={id}
                />
                <AgentIdentityIcon className="size-8 object-contain" name={id} />
              </label>
            ))}
          </fieldset>
        </TabsContent>
      ))}
      <TabsContent value="upload">
        <div className="flex min-h-56 flex-col items-center justify-center gap-4 px-4 py-6 text-center">
          {value.startsWith("data:") ? (
            <AgentIdentityIcon className="size-20 object-contain" name={value} />
          ) : (
            <Icon.upload className="size-8 text-muted-foreground" />
          )}
          <div className="space-y-1">
            <p className="text-sm">Upload an icon</p>
            <p className="text-xs text-muted-foreground">PNG, JPG, or WebP. Up to 2 MB.</p>
          </div>
          <input
            accept="image/png,image/jpeg,image/webp"
            aria-label="Upload agent icon"
            className="sr-only"
            disabled={busy}
            onChange={(event) => {
              void upload(event.target.files?.[0]);
              event.target.value = "";
            }}
            ref={input}
            type="file"
          />
          <Button
            disabled={busy}
            onClick={() => input.current?.click()}
            type="button"
            variant="secondary"
          >
            {busy ? (
              <>
                <Spinner size="sm" />
                Reading image
              </>
            ) : (
              "Choose image"
            )}
          </Button>
        </div>
      </TabsContent>
      {error && (
        <Alert className="mt-2" variant="destructive">
          {error}
        </Alert>
      )}
    </Tabs>
  );
}
