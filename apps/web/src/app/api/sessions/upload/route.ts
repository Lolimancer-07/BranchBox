import { NextRequest } from "next/server";
import { proxyToOrchestrator } from "../../../../lib/orchestrator-proxy";

export const dynamic = "force-dynamic";
export const maxDuration = 300;

export async function POST(req: NextRequest) {
  return proxyToOrchestrator(req, "/api/sessions/upload", {
    timeoutMs: 300_000,
    streamBody: true,
  });
}
