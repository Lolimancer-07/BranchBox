import type { Config } from "tailwindcss";

const config: Config = {
  content: [
    "./src/app/**/*.{js,ts,jsx,tsx,mdx}",
    "./src/components/**/*.{js,ts,jsx,tsx,mdx}",
  ],
  theme: {
    extend: {
      colors: {
        surface: "#FFFFFF",
        "on-surface": "#111827",
        "surface-secondary": "#F8FAFC",
        "surface-hover": "#F1F5F9",
        "on-surface-muted": "#64748B",
        "border-hairline": "#E5E7EB",
        "border-strong": "#CBD5E1",
        "cyan-accent": "#0891B2",
        "cyan-tint": "#ECFEFF",
        "on-cyan-tint": "#0E7490",
        destructive: "#DC2626",
        "success-text": "#15803D",
        "success-dot": "#22C55E",
        "warning-dot": "#F59E0B",
        cyan: {
          600: "#0891B2",
          700: "#0E7490",
        },
      },
      fontFamily: {
        sans: [
          '"Inter"',
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "BlinkMacSystemFont",
          '"Segoe UI"',
          "Roboto",
          "sans-serif",
        ],
        mono: [
          '"JetBrains Mono"',
          "ui-monospace",
          "SFMono-Regular",
          "Menlo",
          "Monaco",
          "Consolas",
          '"Liberation Mono"',
          "monospace",
        ],
      },
    },
  },
  plugins: [],
};

export default config;
