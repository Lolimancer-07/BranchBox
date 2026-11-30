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
      <body className="min-h-screen bg-[#FFFFFF] text-[#18181B] antialiased selection:bg-[#0891B2]/15 selection:text-[#0891B2]">
        {children}
      </body>
    </html>
  );
}
