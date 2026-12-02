import { fetchBackendWithAuth, applyBackendAuthResult } from "@/lib/auth/route-auth";

/**
 * The browser's door to the agent routes.
 *
 * One catch-all rather than eight files: every agent route takes the same
 * session cookie, returns the same `{success, message, data}` envelope and
 * needs no per-route handling, so eight near-identical files would be eight
 * places to keep in step. Client code still calls relative paths and never
 * talks to port 9000 (CLAUDE.md).
 */

type RouteContext = {
  params: Promise<{
    id: string;
    path: string[];
  }>;
};

async function backendPath(context: RouteContext, request: Request) {
  const { id, path } = await context.params;
  // Each segment is already URL-decoded by Next, so re-encode rather than
  // pasting a raw id into the upstream path.
  const segments = path.map(encodeURIComponent).join("/");
  const query = new URL(request.url).search;

  return `/projects/${encodeURIComponent(id)}/agent/${segments}${query}`;
}

export async function GET(request: Request, context: RouteContext) {
  const result = await fetchBackendWithAuth(request, await backendPath(context, request));
  return applyBackendAuthResult(request, result);
}

export async function POST(request: Request, context: RouteContext) {
  // An empty body is normal here -- cancel and undo take none, and accept and
  // reject default to every pending path.
  const body = await request.json().catch(() => ({}));

  const result = await fetchBackendWithAuth(request, await backendPath(context, request), {
    method: "POST",
    body,
  });
  return applyBackendAuthResult(request, result);
}
