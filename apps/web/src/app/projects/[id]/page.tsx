"use client";

import { useParams } from "next/navigation";

import { AuthGate } from "../../../components/AuthGate";
import { ErrorBoundary } from "../../../components/ErrorBoundary";
import ProjectOverviewView from "../../../components/ProjectOverviewView";

export default function ProjectOverviewPage() {
  const params = useParams();
  const projectId = String(params?.id || "");

  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, authConfig, onLogout }) => (
          <ProjectOverviewView
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
            projectId={projectId}
          />
        )}
      </AuthGate>
    </ErrorBoundary>
  );
}
