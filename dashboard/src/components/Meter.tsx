import { cn } from "@/lib/utils";

/** A thin capsule progress bar. `value` is 0..1 (clamped). */
export function Meter({
  value,
  fillClass = "bg-primary",
  trackClass = "bg-surface-2",
  className,
}: {
  value: number;
  fillClass?: string;
  trackClass?: string;
  className?: string;
}) {
  const pct = Math.max(0, Math.min(1, value)) * 100;
  return (
    <div className={cn("flex h-[7px] w-full overflow-hidden rounded-full", trackClass, className)}>
      <div className={cn("h-full rounded-full", fillClass)} style={{ width: `${pct}%` }} />
    </div>
  );
}
