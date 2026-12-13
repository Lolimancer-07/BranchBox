"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";

import { AuthGate } from "../../components/AuthGate";
import { ErrorBoundary } from "../../components/ErrorBoundary";
import NewDeployConfigurator from "../../components/NewDeployConfigurator";
import GitHubRepoImportPanel from "../../components/GitHubRepoImportPanel";
import { isGitHubAccountUser } from "../../lib/projects-client";

function NewDeployInner() {
  const searchParams = useSearchParams();
  const repo = searchParams.get("repo") || "";
  const branch = searchParams.get("branch") || "";

  return (
    <AuthGate>
      {({ user, authConfig, onLogout }) => (
        repo ? <NewDeployConfigurator
          user={user}
          authConfig={authConfig}
          onLogout={onLogout}
          initialRepo={repo}
          initialBranch={branch}
        /> : <main className="mx-auto max-w-4xl p-6">
          <a href="/dashboard" className="text-sm text-neutral-500">← Dashboard</a>
          <h1 className="mb-6 mt-8 text-2xl font-semibold">Import a repository</h1>
          <GitHubRepoImportPanel enabled={isGitHubAccountUser(user)} maxItems={50} />
        </main>
      )}
    </AuthGate>
  );
}

export default function NewDeployPage() {
  return (
    <ErrorBoundary>
      <Suspense fallback={null}>
        <NewDeployInner />
      </Suspense>
    </ErrorBoundary>
  );
}
