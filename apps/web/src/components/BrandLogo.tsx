export function BrandLogo({ className = "" }: { className?: string }) {
  return (
    <span className={`inline-flex items-center gap-2 ${className}`}>
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true" className="shrink-0">
        <rect x="1.5" y="1.5" width="15" height="15" rx="3.5" stroke="#111827" strokeWidth="1.5" />
        <path
          d="M6 5.5V12.5M6 9H9.5C10.6046 9 11.5 8.10457 11.5 7V5.5"
          stroke="#111827"
          strokeWidth="1.5"
          strokeLinecap="round"
        />
        <circle cx="11.5" cy="12" r="1.5" fill="#0891B2" />
      </svg>
      <span className="text-[14px] font-semibold tracking-tight text-[#111827]">branchbox</span>
    </span>
  );
}
