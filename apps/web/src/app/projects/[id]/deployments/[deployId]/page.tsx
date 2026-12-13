"use client";

import { useParams } from "next/navigation";

import { AuthGate } from "../../../../../components/AuthGate";
import DeploymentDetailView from "../../../../../components/DeploymentDetailView";
import { ErrorBoundary } from "../../../../../components/ErrorBoundary";

export default function ProjectDeploymentDetailPage() {
  const params = useParams<{ id: string; deployId: string }>();
  const projectId = params?.id ? decodeURIComponent(params.id) : "";
  const deployId = params?.deployId ? decodeURIComponent(params.deployId) : "";

  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, authConfig, onLogout }) => (
          <DeploymentDetailView
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
            projectId={projectId}
            deployId={deployId}
          />
        )}
      </AuthGate>
    </ErrorBoundary>
  );
}
