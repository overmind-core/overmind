import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

// `value` is a 0–1 fraction; the clamp stops a legacy out-of-range score from
// rendering as something like 5991%.
export const scorePct = (value: number): number =>
  Math.max(0, Math.min(100, Math.round(value * 100)));

export const paginationFromPageLimit = ({
  page,
  pageSize,
  count,
}: {
  page: number;
  pageSize: number;
  count: number;
}) => {
  return {
    count,
    endItem: Math.min(page * pageSize, count),
    hasNext: count > page * pageSize,
    hasPrevious: page > 1,
    nextPage: page + 1,
    page,
    pageSize,
    previousPage: Math.max(1, page - 1),
    startItem: (page - 1) * pageSize + 1,
    total: count,
    totalPages: Math.ceil(count / pageSize),
  };
};

export function usdToOvermindCredits(usd: number): number {
  return Math.round(usd / 0.01);
}

export function formatOvermindCredits(usd: number): string {
  const credits = usd / 0.01;
  return Math.abs(credits) < 1
    ? credits.toLocaleString("en-US", { maximumFractionDigits: 5 })
    : usdToOvermindCredits(usd).toLocaleString("en-US");
}

export function usdToOvermindCreditsWithLabel(usd: number): string {
  return `${formatOvermindCredits(usd)} credits`;
}

export const plural = (count: number, noun: string): string =>
  `${count} ${noun}${count === 1 ? "" : "s"}`;
