import {
  buildAffectedTestsUrl,
  buildCalleesUrl,
  buildCallersUrl,
  buildDependencyPathUrl,
  buildImpactUrl,
  buildProjectsUrl,
  buildSourceUrl,
  buildSymbolAtPositionUrl,
} from "./routeEncoding.js";
import type {
  AffectedTestsResponse,
  ApiErrorDetails,
  CalleesResponse,
  CallersResponse,
  DependencyPathResponse,
  ImpactAnalysisResponse,
  ImpactEdge,
  ImpactNodeItem,
  ImpactTargetNode,
  ProjectInfo,
  SourceExcerptResponse,
  SymbolAtPositionResponse,
} from "./types.js";

export type FetchLike = (
  input: string | URL,
  init?: RequestInit
) => Promise<Response>;

export class NeuroCodeApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryable: boolean;
  readonly project?: string;
  readonly revision?: number;
  readonly relativePath?: string;

  constructor(status: number, details: ApiErrorDetails) {
    super(details.message);
    this.name = "NeuroCodeApiError";
    this.status = status;
    this.code = details.code ?? `http_${status}`;
    this.retryable = Boolean(details.retryable);
    this.project = details.project;
    this.revision = details.revision;
    this.relativePath = details.relative_path;
  }
}

export class NeuroCodeRequestAbortedError extends Error {
  constructor(message = "Request cancelled") {
    super(message);
    this.name = "NeuroCodeRequestAbortedError";
  }
}

export class NeuroCodeConnectionError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "NeuroCodeConnectionError";
  }
}

function asRecord(val: unknown, context: string): Record<string, unknown> {
  if (!val || typeof val !== "object" || Array.isArray(val)) {
    throw new Error(`Invalid ${context}: expected object`);
  }
  return val as Record<string, unknown>;
}

function asString(val: unknown, field: string): string {
  if (typeof val !== "string") {
    throw new Error(`Invalid field '${field}': expected string`);
  }
  return val;
}

function asOptionalString(val: unknown): string | null | undefined {
  if (val === undefined || val === null) {
    return val;
  }
  return typeof val === "string" ? val : String(val);
}

function asNumber(val: unknown, field: string): number {
  if (typeof val !== "number" || Number.isNaN(val)) {
    throw new Error(`Invalid field '${field}': expected number`);
  }
  return val;
}

function asOptionalNumber(val: unknown): number | null | undefined {
  if (val === undefined || val === null) {
    return val;
  }
  return typeof val === "number" && !Number.isNaN(val) ? val : null;
}

function asBoolean(val: unknown, fallback = false): boolean {
  return typeof val === "boolean" ? val : fallback;
}

function parseImpactTargetNode(raw: unknown): ImpactTargetNode {
  const obj = asRecord(raw, "ImpactTargetNode");
  return {
    id: asString(obj.id, "node.id"),
    name: asString(obj.name, "node.name"),
    type: asString(obj.type, "node.type"),
    qualified_name: asOptionalString(obj.qualified_name),
    file_path: asOptionalString(obj.file_path),
    line_number: asOptionalNumber(obj.line_number),
  };
}

function parseImpactEdge(raw: unknown): ImpactEdge {
  const obj = asRecord(raw, "ImpactEdge");
  const traversal = obj.traversal === "reverse" ? "reverse" : "forward";
  return {
    source_id: asString(obj.source_id, "edge.source_id"),
    target_id: asString(obj.target_id, "edge.target_id"),
    relationship_type: asString(obj.relationship_type, "edge.relationship_type"),
    traversal,
  };
}

function parseImpactNodeItem(raw: unknown): ImpactNodeItem {
  const obj = asRecord(raw, "ImpactNodeItem");
  const rels = Array.isArray(obj.relationship_types)
    ? obj.relationship_types.filter((r): r is string => typeof r === "string")
    : [];
  const path = Array.isArray(obj.path) ? obj.path.map(parseImpactEdge) : [];
  return {
    id: asString(obj.id, "item.id"),
    name: asString(obj.name, "item.name"),
    type: asString(obj.type, "item.type"),
    qualified_name: asOptionalString(obj.qualified_name),
    file_path: asOptionalString(obj.file_path),
    line_number: asOptionalNumber(obj.line_number),
    depth: asNumber(obj.depth, "item.depth"),
    relationship_types: rels,
    path,
    via_owned_symbol: asOptionalString(obj.via_owned_symbol),
    reason: typeof obj.reason === "string" ? obj.reason : "",
    confidence: typeof obj.confidence === "string" ? obj.confidence : "confirmed",
  };
}

function extractApiErrorDetails(status: number, body: unknown): ApiErrorDetails {
  if (body && typeof body === "object" && !Array.isArray(body)) {
    const rec = body as Record<string, unknown>;
    const errObj =
      rec.error && typeof rec.error === "object" && !Array.isArray(rec.error)
        ? (rec.error as Record<string, unknown>)
        : rec.detail && typeof rec.detail === "object" && !Array.isArray(rec.detail)
          ? (rec.detail as Record<string, unknown>)
          : rec;
    const msg =
      typeof errObj.message === "string"
        ? errObj.message
        : typeof rec.detail === "string"
          ? rec.detail
          : typeof rec.error === "string"
            ? rec.error
            : `NeuroCode API returned HTTP ${status}`;
    return {
      code: typeof errObj.code === "string" ? errObj.code : undefined,
      message: msg,
      retryable: Boolean(errObj.retryable),
      project: typeof errObj.project === "string" ? errObj.project : undefined,
      revision: typeof errObj.revision === "number" ? errObj.revision : undefined,
      relative_path:
        typeof errObj.relative_path === "string" ? errObj.relative_path : undefined,
      node_id: typeof errObj.node_id === "string" ? errObj.node_id : undefined,
    };
  }
  return { message: `NeuroCode API returned HTTP ${status}` };
}

export class NeuroCodeApiClient {
  private readonly getBaseUrl: () => string;
  private readonly getTimeoutMs: () => number;
  private readonly fetchImpl: FetchLike;

  constructor(opts: {
    getBaseUrl: () => string;
    getTimeoutMs?: () => number;
    fetchImpl?: FetchLike;
  }) {
    this.getBaseUrl = opts.getBaseUrl;
    this.getTimeoutMs = opts.getTimeoutMs ?? (() => 5000);
    this.fetchImpl = opts.fetchImpl ?? ((input, init) => fetch(input, init));
  }

  private async requestJson(url: string, signal?: AbortSignal): Promise<unknown> {
    if (signal?.aborted) {
      throw new NeuroCodeRequestAbortedError();
    }
    const timeoutMs = Math.max(250, this.getTimeoutMs());
    const controller = new AbortController();
    let timedOut = false;

    const onExternalAbort = () => controller.abort();
    signal?.addEventListener("abort", onExternalAbort, { once: true });

    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, timeoutMs);

    try {
      let resp: Response;
      try {
        resp = await this.fetchImpl(url, {
          method: "GET",
          headers: { Accept: "application/json" },
          signal: controller.signal,
        });
      } catch (err: unknown) {
        if (signal?.aborted) {
          throw new NeuroCodeRequestAbortedError();
        }
        if (timedOut) {
          throw new NeuroCodeConnectionError(
            `NeuroCode API request timed out after ${timeoutMs} ms`
          );
        }
        const msg = err instanceof Error ? err.message : String(err);
        throw new NeuroCodeConnectionError(
          `Cannot reach NeuroCode backend at ${this.getBaseUrl()}: ${msg}`
        );
      }

      const rawText = await resp.text();
      let parsed: unknown = null;
      if (rawText) {
        try {
          parsed = JSON.parse(rawText);
        } catch {
          if (!resp.ok) {
            throw new NeuroCodeApiError(resp.status, {
              message: `NeuroCode API returned HTTP ${resp.status}`,
            });
          }
          throw new Error("Invalid JSON returned by NeuroCode backend");
        }
      }

      if (!resp.ok) {
        throw new NeuroCodeApiError(
          resp.status,
          extractApiErrorDetails(resp.status, parsed)
        );
      }
      return parsed;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onExternalAbort);
    }
  }

  async getProjects(signal?: AbortSignal): Promise<ProjectInfo[]> {
    const raw = await this.requestJson(buildProjectsUrl(this.getBaseUrl()), signal);
    const obj = asRecord(raw, "ProjectsResponse");
    if (!Array.isArray(obj.projects)) {
      throw new Error("Invalid ProjectsResponse: missing projects array");
    }
    return obj.projects.map((p) => {
      const rec = asRecord(p, "ProjectResponse");
      return {
        id: asString(rec.id, "project.id"),
        name: asString(rec.name, "project.name"),
        root_path: typeof rec.root_path === "string" ? rec.root_path : "",
        remote_url: asOptionalString(rec.remote_url),
        index_version: asOptionalNumber(rec.index_version),
        last_indexed: asOptionalString(rec.last_indexed),
        revision: typeof rec.revision === "number" ? rec.revision : 0,
        root_count: typeof rec.root_count === "number" ? rec.root_count : 0,
      };
    });
  }

  async getSymbolAtPosition(
    params: {
      project: string;
      relativePath: string;
      line: number;
      character: number;
      expectedRevision?: number;
    },
    signal?: AbortSignal
  ): Promise<SymbolAtPositionResponse> {
    const url = buildSymbolAtPositionUrl(this.getBaseUrl(), params);
    const raw = await this.requestJson(url, signal);
    const obj = asRecord(raw, "SymbolAtPositionResponse");
    const sel = asRecord(obj.selection_range, "selection_range");
    const selStart = asRecord(sel.start, "selection_range.start");
    const selEnd = asRecord(sel.end, "selection_range.end");
    const br = asRecord(obj.byte_range, "byte_range");
    const kind = asString(obj.kind, "kind");
    if (
      kind !== "module" &&
      kind !== "class" &&
      kind !== "function" &&
      kind !== "method" &&
      kind !== "variable"
    ) {
      throw new Error(`Unexpected symbol kind '${kind}'`);
    }
    return {
      project: asString(obj.project, "project"),
      node_id: asString(obj.node_id, "node_id"),
      kind,
      name: asString(obj.name, "name"),
      qualified_name: asOptionalString(obj.qualified_name),
      relative_path: asString(obj.relative_path, "relative_path"),
      revision: asNumber(obj.revision, "revision"),
      content_hash: asString(obj.content_hash, "content_hash"),
      position_units: "utf16_code_units",
      selection_range: {
        units: "utf16_code_units",
        line_base: 0,
        start: {
          line: asNumber(selStart.line, "selection_range.start.line"),
          character: asNumber(selStart.character, "selection_range.start.character"),
        },
        end: {
          line: asNumber(selEnd.line, "selection_range.end.line"),
          character: asNumber(selEnd.character, "selection_range.end.character"),
        },
      },
      byte_range: {
        start_line: asNumber(br.start_line, "byte_range.start_line"),
        start_column: asNumber(br.start_column, "byte_range.start_column"),
        end_line: asNumber(br.end_line, "byte_range.end_line"),
        end_column: asNumber(br.end_column, "byte_range.end_column"),
        start_byte: asNumber(br.start_byte, "byte_range.start_byte"),
        end_byte: asNumber(br.end_byte, "byte_range.end_byte"),
      },
      matched_by: obj.matched_by === "module" ? "module" : "definition",
    };
  }

  async getImpact(
    nodeId: string,
    params: {
      maxDepth: number;
      project: string;
      limit: number;
      offset: number;
      relationships?: string;
    },
    signal?: AbortSignal
  ): Promise<ImpactAnalysisResponse> {
    const raw = await this.requestJson(
      buildImpactUrl(this.getBaseUrl(), nodeId, params),
      signal
    );
    const obj = asRecord(raw, "ImpactAnalysisResponse");
    const summaryObj = asRecord(obj.summary ?? {}, "summary");
    return {
      node: parseImpactTargetNode(obj.node),
      project: asString(obj.project, "project"),
      revision: asNumber(obj.revision, "revision"),
      max_depth: asNumber(obj.max_depth, "max_depth"),
      relationships: Array.isArray(obj.relationships)
        ? obj.relationships.filter((x): x is string => typeof x === "string")
        : [],
      semantics: typeof obj.semantics === "string" ? obj.semantics : "static_reachability",
      disclaimer: typeof obj.disclaimer === "string" ? obj.disclaimer : "",
      incoming: Array.isArray(obj.incoming) ? obj.incoming.map(parseImpactNodeItem) : [],
      outgoing: Array.isArray(obj.outgoing) ? obj.outgoing.map(parseImpactNodeItem) : [],
      affected_modules: Array.isArray(obj.affected_modules)
        ? obj.affected_modules.map((m) => {
            const mod = asRecord(m, "ImpactModuleSummary");
            return {
              id: asString(mod.id, "mod.id"),
              name: asString(mod.name, "mod.name"),
              file_path: asString(mod.file_path, "mod.file_path"),
              min_depth: asNumber(mod.min_depth, "mod.min_depth"),
              impacted_count: asNumber(mod.impacted_count, "mod.impacted_count"),
              relationship_types: Array.isArray(mod.relationship_types)
                ? mod.relationship_types.filter((r): r is string => typeof r === "string")
                : [],
              reason: typeof mod.reason === "string" ? mod.reason : "",
            };
          })
        : [],
      affected_tests: Array.isArray(obj.affected_tests)
        ? obj.affected_tests.map(parseImpactNodeItem)
        : [],
      total_incoming: asNumber(obj.total_incoming, "total_incoming"),
      total_outgoing: asNumber(obj.total_outgoing, "total_outgoing"),
      has_more_incoming: asBoolean(obj.has_more_incoming),
      has_more_outgoing: asBoolean(obj.has_more_outgoing),
      limit: asNumber(obj.limit, "limit"),
      offset: asNumber(obj.offset, "offset"),
      truncated: asBoolean(obj.truncated),
      summary: {
        direct_incoming: Number(summaryObj.direct_incoming ?? 0),
        indirect_incoming: Number(summaryObj.indirect_incoming ?? 0),
        outgoing: Number(summaryObj.outgoing ?? 0),
        affected_modules: Number(summaryObj.affected_modules ?? 0),
        affected_tests: Number(summaryObj.affected_tests ?? 0),
      },
      limitations: Array.isArray(obj.limitations)
        ? obj.limitations.filter((l): l is string => typeof l === "string")
        : [],
    };
  }

  async getCallers(
    nodeId: string,
    params: { maxDepth: number; project: string; limit: number; offset: number },
    signal?: AbortSignal
  ): Promise<CallersResponse> {
    const raw = await this.requestJson(
      buildCallersUrl(this.getBaseUrl(), nodeId, params),
      signal
    );
    const obj = asRecord(raw, "CallersResponse");
    return {
      node: parseImpactTargetNode(obj.node),
      project: asString(obj.project, "project"),
      revision: asNumber(obj.revision, "revision"),
      max_depth: asNumber(obj.max_depth, "max_depth"),
      relationships: Array.isArray(obj.relationships)
        ? obj.relationships.filter((x): x is string => typeof x === "string")
        : ["CALLS"],
      semantics: typeof obj.semantics === "string" ? obj.semantics : "static_reachability",
      disclaimer: typeof obj.disclaimer === "string" ? obj.disclaimer : "",
      callers: Array.isArray(obj.callers) ? obj.callers.map(parseImpactNodeItem) : [],
      total: asNumber(obj.total, "total"),
      has_more: asBoolean(obj.has_more),
      limit: asNumber(obj.limit, "limit"),
      offset: asNumber(obj.offset, "offset"),
      truncated: asBoolean(obj.truncated),
    };
  }

  async getCallees(
    nodeId: string,
    params: { maxDepth: number; project: string; limit: number; offset: number },
    signal?: AbortSignal
  ): Promise<CalleesResponse> {
    const raw = await this.requestJson(
      buildCalleesUrl(this.getBaseUrl(), nodeId, params),
      signal
    );
    const obj = asRecord(raw, "CalleesResponse");
    return {
      node: parseImpactTargetNode(obj.node),
      project: asString(obj.project, "project"),
      revision: asNumber(obj.revision, "revision"),
      max_depth: asNumber(obj.max_depth, "max_depth"),
      relationships: Array.isArray(obj.relationships)
        ? obj.relationships.filter((x): x is string => typeof x === "string")
        : ["CALLS"],
      semantics: typeof obj.semantics === "string" ? obj.semantics : "static_reachability",
      disclaimer: typeof obj.disclaimer === "string" ? obj.disclaimer : "",
      callees: Array.isArray(obj.callees) ? obj.callees.map(parseImpactNodeItem) : [],
      total: asNumber(obj.total, "total"),
      has_more: asBoolean(obj.has_more),
      limit: asNumber(obj.limit, "limit"),
      offset: asNumber(obj.offset, "offset"),
      truncated: asBoolean(obj.truncated),
    };
  }

  async getAffectedTests(
    nodeId: string,
    params: {
      maxDepth: number;
      project: string;
      limit: number;
      offset: number;
      relationships?: string;
    },
    signal?: AbortSignal
  ): Promise<AffectedTestsResponse> {
    const raw = await this.requestJson(
      buildAffectedTestsUrl(this.getBaseUrl(), nodeId, params),
      signal
    );
    const obj = asRecord(raw, "AffectedTestsResponse");
    return {
      node: parseImpactTargetNode(obj.node),
      project: asString(obj.project, "project"),
      revision: asNumber(obj.revision, "revision"),
      max_depth: asNumber(obj.max_depth, "max_depth"),
      relationships: Array.isArray(obj.relationships)
        ? obj.relationships.filter((x): x is string => typeof x === "string")
        : [],
      semantics: typeof obj.semantics === "string" ? obj.semantics : "static_reachability",
      detection_method:
        typeof obj.detection_method === "string"
          ? obj.detection_method
          : "naming_heuristic",
      heuristic_rule:
        typeof obj.heuristic_rule === "string" ? obj.heuristic_rule : "",
      disclaimer: typeof obj.disclaimer === "string" ? obj.disclaimer : "",
      tests: Array.isArray(obj.tests) ? obj.tests.map(parseImpactNodeItem) : [],
      total: asNumber(obj.total, "total"),
      has_more: asBoolean(obj.has_more),
      limit: asNumber(obj.limit, "limit"),
      offset: asNumber(obj.offset, "offset"),
      truncated: asBoolean(obj.truncated),
    };
  }

  async getDependencyPath(
    params: {
      fromId: string;
      toId: string;
      project: string;
      maxDepth: number;
      relationships?: string;
    },
    signal?: AbortSignal
  ): Promise<DependencyPathResponse> {
    const raw = await this.requestJson(
      buildDependencyPathUrl(this.getBaseUrl(), params),
      signal
    );
    const obj = asRecord(raw, "DependencyPathResponse");
    return {
      from_node: parseImpactTargetNode(obj.from_node),
      to_node: parseImpactTargetNode(obj.to_node),
      project: asString(obj.project, "project"),
      revision: asNumber(obj.revision, "revision"),
      max_depth: asNumber(obj.max_depth, "max_depth"),
      relationships: Array.isArray(obj.relationships)
        ? obj.relationships.filter((x): x is string => typeof x === "string")
        : [],
      semantics: typeof obj.semantics === "string" ? obj.semantics : "static_reachability",
      disclaimer: typeof obj.disclaimer === "string" ? obj.disclaimer : "",
      found: asBoolean(obj.found),
      depth: asOptionalNumber(obj.depth),
      path: Array.isArray(obj.path) ? obj.path.map(parseImpactEdge) : [],
      nodes: Array.isArray(obj.nodes) ? obj.nodes.map(parseImpactTargetNode) : [],
      truncated: asBoolean(obj.truncated),
    };
  }

  async getSource(
    nodeId: string,
    params?: { contextLines?: number; expectedRevision?: number },
    signal?: AbortSignal
  ): Promise<SourceExcerptResponse> {
    const raw = await this.requestJson(
      buildSourceUrl(this.getBaseUrl(), nodeId, params),
      signal
    );
    const obj = asRecord(raw, "SourceExcerptResponse");
    const def = asRecord(obj.definition, "definition");
    const exc = asRecord(obj.excerpt, "excerpt");
    return {
      project: asString(obj.project, "project"),
      node_id: asString(obj.node_id, "node_id"),
      revision: asNumber(obj.revision, "revision"),
      relative_path: asString(obj.relative_path, "relative_path"),
      language: typeof obj.language === "string" ? obj.language : "python",
      content_hash: asString(obj.content_hash, "content_hash"),
      definition: {
        start_line: asNumber(def.start_line, "definition.start_line"),
        start_column: asNumber(def.start_column, "definition.start_column"),
        end_line: asNumber(def.end_line, "definition.end_line"),
        end_column: asNumber(def.end_column, "definition.end_column"),
        start_byte: asNumber(def.start_byte, "definition.start_byte"),
        end_byte: asNumber(def.end_byte, "definition.end_byte"),
      },
      excerpt: {
        start_line: asNumber(exc.start_line, "excerpt.start_line"),
        start_column: asNumber(exc.start_column, "excerpt.start_column"),
        end_line: asNumber(exc.end_line, "excerpt.end_line"),
        end_column: asNumber(exc.end_column, "excerpt.end_column"),
        start_byte: asNumber(exc.start_byte, "excerpt.start_byte"),
        end_byte: asNumber(exc.end_byte, "excerpt.end_byte"),
      },
      text: asString(obj.text, "text"),
      selection_start: asNumber(obj.selection_start, "selection_start"),
      selection_end: asNumber(obj.selection_end, "selection_end"),
    };
  }
}
