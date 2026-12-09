"use client";

import { AuthGate } from "../../components/AuthGate";
import { ErrorBoundary } from "../../components/ErrorBoundary";
import ProjectsDashboard from "../../components/ProjectsDashboard";

export default function DashboardPage() {
  return (
    <ErrorBoundary>
      <AuthGate>
        {({ user, onLogout, authConfig }) => (
          <ProjectsDashboard
            user={user}
            authConfig={authConfig}
            onLogout={onLogout}
          />
        )}
      </AuthGate>
    </ErrorBoundary>
  );
}
