import { loader, type Monaco } from "@monaco-editor/react";

export const BRANCHBOX_MONACO_THEME = "branchbox-light";

let monacoConfigured = false;
let themeDefined = false;

export function ensureMonacoConfigured(): void {
  if (monacoConfigured || typeof window === "undefined") {
    return;
  }
  monacoConfigured = true;
  if (loader && typeof loader.config === "function") {
    loader.config({
      paths: {
        vs: "/monaco/vs",
      },
    });
  }
}

export function defineBranchBoxMonacoTheme(monaco: Monaco | null | undefined): void {
  if (!monaco?.editor?.defineTheme || themeDefined) {
    return;
  }
  themeDefined = true;
  monaco.editor.defineTheme(BRANCHBOX_MONACO_THEME, {
    base: "vs",
    inherit: true,
    rules: [
      { token: "comment", foreground: "64748B", fontStyle: "italic" },
      { token: "keyword", foreground: "0E7490" },
      { token: "type.identifier", foreground: "0891B2" },
      { token: "string", foreground: "15803D" },
      { token: "number", foreground: "B45309" },
      { token: "delimiter", foreground: "475569" },
    ],
    colors: {
      "editor.background": "#FFFFFF",
      "editor.foreground": "#111827",
      "editorGutter.background": "#F8FAFC",
      "editorLineNumber.foreground": "#94A3B8",
      "editorLineNumber.activeForeground": "#0891B2",
      "editor.lineHighlightBackground": "#F8FAFC",
      "editor.lineHighlightBorder": "#F1F5F9",
      "editorCursor.foreground": "#0891B2",
      "editor.selectionBackground": "#CFFAFE",
      "editor.inactiveSelectionBackground": "#ECFEFF",
      "editorIndentGuide.background1": "#E5E7EB",
      "editorIndentGuide.activeBackground1": "#CBD5E1",
      "editorBracketMatch.background": "#ECFEFF",
      "editorBracketMatch.border": "#0891B2",
      "diffEditor.insertedTextBackground": "#DCFCE799",
      "diffEditor.removedTextBackground": "#FEE2E299",
    },
  });
}
