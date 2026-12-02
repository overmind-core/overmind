import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

const WIDTH = 384;

/** The first page of a PDF as an image URL the caller must revoke. pdf.js loads on first
 *  use, so it stays out of the initial bundle. An abort stops the parse and the drawing. */
export async function pdfThumbnail(file: File, signal?: AbortSignal): Promise<string> {
  const pdfjs = await import("pdfjs-dist");
  signal?.throwIfAborted();
  pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
  const data = await file.arrayBuffer();
  // An abort during the read fired before the listener below exists.
  signal?.throwIfAborted();
  const task = pdfjs.getDocument({ data });
  const stop = () => void task.destroy();
  signal?.addEventListener("abort", stop, { once: true });
  try {
    const page = await (await task.promise).getPage(1);
    const viewport = page.getViewport({ scale: 1 });
    const scaled = page.getViewport({ scale: WIDTH / viewport.width });
    const canvas = document.createElement("canvas");
    canvas.width = scaled.width;
    canvas.height = scaled.height;
    await page.render({ canvas, viewport: scaled }).promise;
    const blob = await new Promise<Blob | null>((resolve) => canvas.toBlob(resolve, "image/png"));
    signal?.throwIfAborted();
    if (!blob) throw new Error("The page could not be drawn.");
    return URL.createObjectURL(blob);
  } finally {
    signal?.removeEventListener("abort", stop);
    void task.destroy();
  }
}
