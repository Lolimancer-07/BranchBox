import { NextRequest } from "next/server";
import { proxyToOrchestrator } from "../../lib/orchestrator-proxy";

export const dynamic = "force-dynamic";

export async function GET(req: NextRequest) {
  return proxyToOrchestrator(req, "/health", { timeoutMs: 4_000 });
}
