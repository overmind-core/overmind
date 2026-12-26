import { isMessage, type JsonObject, toJson } from "@bufbuild/protobuf";
import { type Struct, StructSchema } from "@bufbuild/protobuf/wkt";

export function formatDuration(ns: bigint): string {
  const value = Number(ns);
  if (!Number.isFinite(value)) return "—";
  if (value < 1_000) return `${value}ns`;
  if (value < 1_000_000) return `${trim(value / 1_000)}µs`;
  if (value < 1_000_000_000) return `${trim(value / 1_000_000)}ms`;
  return `${trim(value / 1_000_000_000)}s`;
}

export function formatTokens(tokens: bigint | undefined): string {
  if (tokens === undefined) return "—";
  return new Intl.NumberFormat().format(tokens);
}

export function formatCost(cost: number | undefined): string {
  if (cost === undefined) return "—";
  if (cost === 0) return "$0";
  if (Math.abs(cost) < 0.01) return `$${cost.toFixed(6)}`;
  return `$${cost.toFixed(4)}`;
}

export function structJson(value: Struct | JsonObject | undefined): JsonObject {
  const raw = value as unknown;
  if (!raw || typeof raw !== "object") return {};
  if (isMessage(raw, StructSchema)) return toJson(StructSchema, raw);
  return raw as JsonObject;
}

export function percent(part: bigint, whole: bigint): number {
  if (whole <= 0n) return 0;
  return Number((part * 10_000n) / whole) / 100;
}

function trim(value: number): string {
  return value >= 100 ? value.toFixed(0) : value.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
}
