import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "BranchBox — Ephemeral Branch Sandbox & Live Runner",
  description:
    "Launch isolated branch sandboxes directly from public GitHub repositories, with optional side-by-side comparison and code diffs.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <head>
        <link
          rel="preload"
          href="/fonts/JetBrainsMono-Regular.woff2"
          as="font"
          type="font/woff2"
          crossOrigin="anonymous"
        />
      </head>
      <body className="min-h-screen bg-[#F8FAFC] font-sans text-[#111827] antialiased selection:bg-[#ECFEFF] selection:text-[#0E7490]">
        {children}
      </body>
    </html>
  );
}
