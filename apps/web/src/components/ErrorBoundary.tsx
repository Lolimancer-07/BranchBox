"use client";

import React, { Component, ReactNode } from "react";
import Link from "next/link";
import { AlertTriangle, RotateCw } from "lucide-react";

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  message: string;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, message: "" };
  }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      message: error?.message || "Unexpected rendering error.",
    };
  }

  render() {
    if (this.state.hasError) {
      return (
        <div className="flex min-h-screen items-center justify-center bg-[#F4F4F5] p-6">
          <div className="w-full max-w-md rounded-lg border border-[#DC2626]/30 bg-[#FFFFFF] p-6 text-center">
            <AlertTriangle className="mx-auto mb-2 h-6 w-6 text-[#DC2626]" />
            <h2 className="text-sm font-semibold text-[#18181B]">Workspace Render Error</h2>
            <p className="mt-2 rounded border border-[#E4E4E7] bg-[#F4F4F5] p-2 font-mono text-xs text-[#B91C1C]">
              {this.state.message}
            </p>
            <div className="mt-4 flex items-center justify-center gap-2">
              <button
                type="button"
                onClick={() => this.setState({ hasError: false, message: "" })}
                className="inline-flex items-center gap-1.5 rounded bg-[#0891B2] px-3 py-1.5 text-xs font-medium text-[#FFFFFF]"
              >
                <RotateCw className="h-3.5 w-3.5" />
                Retry View
              </button>
              <Link
                href="/"
                className="rounded border border-[#E4E4E7] bg-[#FFFFFF] px-3 py-1.5 text-xs font-medium text-[#18181B]"
              >
                Home
              </Link>
            </div>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}
