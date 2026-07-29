import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** $1,234.56 style, always 2dp. */
export function money(v: number | null | undefined, dp = 2): string {
  if (v === null || v === undefined) return "—";
  return `$${v.toFixed(dp)}`;
}

/** Compact "12m 04s" / "3h 12m" / "2d 13h" from seconds. */
export function duration(s: number | null | undefined): string {
  if (s === null || s === undefined) return "—";
  const sec = Math.max(0, Math.round(s));
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const rs = sec % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(rs).padStart(2, "0")}s`;
  return `${rs}s`;
}

/** "3h 12m" until a future ISO timestamp, or "now". */
export function untilFrom(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "—";
  const t = new Date(iso).getTime();
  const delta = Math.round((t - now) / 1000);
  if (Number.isNaN(delta)) return "—";
  if (delta <= 0) return "now";
  return duration(delta);
}

export function pct(v: number): string {
  return `${Math.round(v * 100)}%`;
}
