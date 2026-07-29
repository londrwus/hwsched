import { cn } from "@/lib/utils";
import { toneClass, type Tone } from "@/lib/status";

export function StatusDot({
  tone,
  size = 8,
  pulse = false,
  className,
}: {
  tone: Tone;
  size?: number;
  pulse?: boolean;
  className?: string;
}) {
  return (
    <span className={cn("relative inline-flex shrink-0", className)} style={{ width: size, height: size }}>
      {pulse && (
        <span
          className={cn("absolute inset-0 animate-ping rounded-full opacity-60", toneClass[tone].dot)}
        />
      )}
      <span className={cn("relative rounded-full", toneClass[tone].dot)} style={{ width: size, height: size }} />
    </span>
  );
}
