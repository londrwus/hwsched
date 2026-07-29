import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 rounded-md font-bold tracking-[0.02em] whitespace-nowrap",
  {
    variants: {
      variant: {
        neutral: "bg-surface-2 border border-hair text-muted",
        primary: "bg-primary-weak text-primary",
        success: "bg-success-weak text-success",
        danger: "bg-danger-weak text-danger",
        warning: "bg-warning-weak text-warning",
        steel: "bg-steel-weak text-steel",
      },
      size: {
        sm: "text-[10px] px-2 py-0.5",
        md: "text-[11px] px-2 py-[3px]",
      },
    },
    defaultVariants: { variant: "neutral", size: "md" },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, size, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant, size }), className)} {...props} />;
}
