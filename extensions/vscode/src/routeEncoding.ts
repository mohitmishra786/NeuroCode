export function validateApiBaseUrl(rawUrl: string): URL {
  const trimmed = rawUrl.trim().replace(/\/+$/, "");
  if (!trimmed) {
    throw new Error("NeuroCode API URL cannot be empty.");
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`Invalid NeuroCode API URL: ${rawUrl}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(
      `Unsupported NeuroCode API URL scheme '${parsed.protocol}'; only http:// and https:// are supported.`
    );
  }
  return parsed;
}

export function encodeNodePath(nodeId: string): string {
  return nodeId
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

export function buildProjectsUrl(baseUrl: string): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  return `${base}/graph/projects`;
}

export function buildSymbolAtPositionUrl(
  baseUrl: string,
  params: {
    project: string;
    relativePath: string;
    line: number;
    character: number;
    expectedRevision?: number;
  }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    project: params.project,
    relative_path: params.relativePath,
    line: String(params.line),
    character: String(params.character),
  });
  if (params.expectedRevision !== undefined) {
    query.set("expected_revision", String(params.expectedRevision));
  }
  return `${base}/graph/symbol-at-position?${query.toString()}`;
}

export function buildImpactUrl(
  baseUrl: string,
  nodeId: string,
  params: {
    maxDepth: number;
    project: string;
    limit: number;
    offset: number;
    relationships?: string;
  }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    max_depth: String(params.maxDepth),
    project: params.project,
    limit: String(params.limit),
    offset: String(params.offset),
  });
  if (params.relationships) {
    query.set("relationships", params.relationships);
  }
  return `${base}/graph/impact/${encodeNodePath(nodeId)}?${query.toString()}`;
}

export function buildCallersUrl(
  baseUrl: string,
  nodeId: string,
  params: { maxDepth: number; project: string; limit: number; offset: number }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    max_depth: String(params.maxDepth),
    project: params.project,
    limit: String(params.limit),
    offset: String(params.offset),
  });
  return `${base}/graph/callers/${encodeNodePath(nodeId)}?${query.toString()}`;
}

export function buildCalleesUrl(
  baseUrl: string,
  nodeId: string,
  params: { maxDepth: number; project: string; limit: number; offset: number }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    max_depth: String(params.maxDepth),
    project: params.project,
    limit: String(params.limit),
    offset: String(params.offset),
  });
  return `${base}/graph/callees/${encodeNodePath(nodeId)}?${query.toString()}`;
}

export function buildAffectedTestsUrl(
  baseUrl: string,
  nodeId: string,
  params: {
    maxDepth: number;
    project: string;
    limit: number;
    offset: number;
    relationships?: string;
  }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    max_depth: String(params.maxDepth),
    project: params.project,
    limit: String(params.limit),
    offset: String(params.offset),
  });
  if (params.relationships) {
    query.set("relationships", params.relationships);
  }
  return `${base}/graph/affected-tests/${encodeNodePath(nodeId)}?${query.toString()}`;
}

export function buildDependencyPathUrl(
  baseUrl: string,
  params: {
    fromId: string;
    toId: string;
    project: string;
    maxDepth: number;
    relationships?: string;
  }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams({
    from: params.fromId,
    to: params.toId,
    project: params.project,
    max_depth: String(params.maxDepth),
  });
  if (params.relationships) {
    query.set("relationships", params.relationships);
  }
  return `${base}/graph/dependency-path?${query.toString()}`;
}

export function buildSourceUrl(
  baseUrl: string,
  nodeId: string,
  params?: { contextLines?: number; expectedRevision?: number }
): string {
  const base = validateApiBaseUrl(baseUrl).toString().replace(/\/+$/, "");
  const query = new URLSearchParams();
  if (params?.contextLines !== undefined) {
    query.set("context_lines", String(params.contextLines));
  }
  if (params?.expectedRevision !== undefined) {
    query.set("expected_revision", String(params.expectedRevision));
  }
  const qs = query.toString();
  return `${base}/graph/source/${encodeNodePath(nodeId)}${qs ? `?${qs}` : ""}`;
}

export function buildWebSocketUrl(baseUrl: string): string {
  const url = validateApiBaseUrl(baseUrl);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.pathname = `${url.pathname.replace(/\/+$/, "")}/ws`;
  url.search = "";
  url.hash = "";
  return url.toString();
}
