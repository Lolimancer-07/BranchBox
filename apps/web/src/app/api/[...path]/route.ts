import { NextRequest } from "next/server";
import { proxyToOrchestrator } from "../../../lib/orchestrator-proxy";

export const dynamic = "force-dynamic";

type RouteContext = {
  params: Promise<{ path: string[] }>;
};

async function handle(req: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  const joined = path.map((seg) => encodeURIComponent(seg)).join("/");
  const isMultipartProjectUpload =
    joined === "projects" &&
    req.method === "POST" &&
    (req.headers.get("content-type") ?? "").toLowerCase().includes("multipart/form-data");
  return proxyToOrchestrator(
    req,
    `/api/${joined}`,
    isMultipartProjectUpload
      ? { timeoutMs: 300_000, streamBody: true }
      : { timeoutMs: 45_000 }
  );
}

export async function GET(req: NextRequest, context: RouteContext) {
  return handle(req, context);
}

export async function POST(req: NextRequest, context: RouteContext) {
  return handle(req, context);
}

export async function PUT(req: NextRequest, context: RouteContext) {
  return handle(req, context);
}

export async function PATCH(req: NextRequest, context: RouteContext) {
  return handle(req, context);
}

export async function DELETE(req: NextRequest, context: RouteContext) {
  return handle(req, context);
}
