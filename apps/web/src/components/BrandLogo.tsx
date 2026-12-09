import React from "react";

export interface BrandMarkProps {
  size?: number;
  variant?: "light" | "dark";
  className?: string;
}

export function BrandMark({
  size = 20,
  variant = "light",
  className = "",
}: BrandMarkProps) {
  const strokeColor = variant === "dark" ? "#FFFFFF" : "#111827";
  const isCompact = size <= 16;
  const bracketWidth = isCompact ? 3 : 2.5;
  const branchWidth = isCompact ? 2.75 : 2.25;
  const baseRadius = isCompact ? 2.5 : 2.1;
  const tipRadius = isCompact ? 3 : 2.5;

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      className={`shrink-0 ${className}`}
    >
      <path
        d="M9.5 5H4.5V27H9.5"
        stroke={strokeColor}
        strokeWidth={bracketWidth}
        strokeLinecap="square"
        strokeLinejoin="miter"
      />
      <path
        d="M22.5 5H27.5V27H22.5"
        stroke={strokeColor}
        strokeWidth={bracketWidth}
        strokeLinecap="square"
        strokeLinejoin="miter"
      />
      <path
        d="M11.5 21.5V11.5"
        stroke={strokeColor}
        strokeWidth={branchWidth}
        strokeLinecap="round"
      />
      <path
        d="M11.5 18.5L20.5 10.5"
        stroke={strokeColor}
        strokeWidth={branchWidth}
        strokeLinecap="round"
      />
      <circle cx="11.5" cy="21.5" r={baseRadius} fill={strokeColor} />
      <circle cx="11.5" cy="11.5" r={baseRadius} fill={strokeColor} />
      <circle cx="20.5" cy="10.5" r={tipRadius} fill="#0891B2" />
    </svg>
  );
}

export interface BrandLogoProps {
  className?: string;
  size?: number;
  variant?: "light" | "dark";
  wordmarkClassName?: string;
}

export function BrandLogo({
  className = "",
  size = 20,
  variant = "light",
  wordmarkClassName = "",
}: BrandLogoProps) {
  const textColor = variant === "dark" ? "text-[#FFFFFF]" : "text-[#111827]";
  return (
    <span className={`inline-flex items-center gap-2 ${className}`}>
      <BrandMark size={size} variant={variant} />
      <span
        className={`whitespace-nowrap text-[14px] font-medium leading-5 tracking-[-0.03em] ${textColor} ${wordmarkClassName}`}
      >
        branchbox
      </span>
    </span>
  );
}
