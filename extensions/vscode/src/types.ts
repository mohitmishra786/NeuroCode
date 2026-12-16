export type SymbolKind = "module" | "class" | "function" | "method" | "variable";

export type AnalysisMode = "impact" | "callers" | "callees" | "affectedTests";

export type EvidenceGroupKey =
  | "directCallers"
  | "indirectDependents"
  | "callees"
  | "affectedTests";

export interface ProjectInfo {
  id: string;
  name: string;
  root_path: string;
  remote_url?: string | null;
  index_version?: number | null;
  last_indexed?: string | null;
  revision: number;
  root_count: number;
}

export interface Utf16Position {
  line: number;
  character: number;
}

export interface Utf16Range {
  units: "utf16_code_units";
  line_base: 0;
  start: Utf16Position;
  end: Utf16Position;
}

export interface SourceByteRange {
  start_line: number;
  start_column: number;
  end_line: number;
  end_column: number;
  start_byte: number;
  end_byte: number;
}

export interface SymbolAtPositionResponse {
  project: string;
  node_id: string;
  kind: SymbolKind;
  name: string;
  qualified_name?: string | null;
  relative_path: string;
  revision: number;
  content_hash: string;
  position_units: "utf16_code_units";
  selection_range: Utf16Range;
  byte_range: SourceByteRange;
  matched_by: "definition" | "module";
}

export interface ImpactTargetNode {
  id: string;
  name: string;
  type: string;
  qualified_name?: string | null;
  file_path?: string | null;
  line_number?: number | null;
}

export interface ImpactEdge {
  source_id: string;
  target_id: string;
  relationship_type: string;
  traversal: "forward" | "reverse";
}

export interface ImpactNodeItem {
  id: string;
  name: string;
  type: string;
  qualified_name?: string | null;
  file_path?: string | null;
  line_number?: number | null;
  depth: number;
  relationship_types: string[];
  path: ImpactEdge[];
  via_owned_symbol?: string | null;
  reason: string;
  confidence: string;
}

export interface ImpactModuleSummary {
  id: string;
  name: string;
  file_path: string;
  min_depth: number;
  impacted_count: number;
  relationship_types: string[];
  reason: string;
}

export interface ImpactSummary {
  direct_incoming: number;
  indirect_incoming: number;
  outgoing: number;
  affected_modules: number;
  affected_tests: number;
}

export interface ImpactAnalysisResponse {
  node: ImpactTargetNode;
  project: string;
  revision: number;
  max_depth: number;
  relationships: string[];
  semantics: string;
  disclaimer: string;
  incoming: ImpactNodeItem[];
  outgoing: ImpactNodeItem[];
  affected_modules: ImpactModuleSummary[];
  affected_tests: ImpactNodeItem[];
  total_incoming: number;
  total_outgoing: number;
  has_more_incoming: boolean;
  has_more_outgoing: boolean;
  limit: number;
  offset: number;
  truncated: boolean;
  summary: ImpactSummary;
  limitations: string[];
}

export interface CallersResponse {
  node: ImpactTargetNode;
  project: string;
  revision: number;
  max_depth: number;
  relationships: string[];
  semantics: string;
  disclaimer: string;
  callers: ImpactNodeItem[];
  total: number;
  has_more: boolean;
  limit: number;
  offset: number;
  truncated: boolean;
}

export interface CalleesResponse {
  node: ImpactTargetNode;
  project: string;
  revision: number;
  max_depth: number;
  relationships: string[];
  semantics: string;
  disclaimer: string;
  callees: ImpactNodeItem[];
  total: number;
  has_more: boolean;
  limit: number;
  offset: number;
  truncated: boolean;
}

export interface AffectedTestsResponse {
  node: ImpactTargetNode;
  project: string;
  revision: number;
  max_depth: number;
  relationships: string[];
  semantics: string;
  detection_method: string;
  heuristic_rule: string;
  disclaimer: string;
  tests: ImpactNodeItem[];
  total: number;
  has_more: boolean;
  limit: number;
  offset: number;
  truncated: boolean;
}

export interface DependencyPathResponse {
  from_node: ImpactTargetNode;
  to_node: ImpactTargetNode;
  project: string;
  revision: number;
  max_depth: number;
  relationships: string[];
  semantics: string;
  disclaimer: string;
  found: boolean;
  depth?: number | null;
  path: ImpactEdge[];
  nodes: ImpactTargetNode[];
  truncated: boolean;
}

export interface SourceExcerptResponse {
  project: string;
  node_id: string;
  revision: number;
  relative_path: string;
  language: string;
  content_hash: string;
  definition: SourceByteRange;
  excerpt: SourceByteRange;
  text: string;
  selection_start: number;
  selection_end: number;
}

export interface ApiErrorDetails {
  code?: string;
  message: string;
  retryable?: boolean;
  project?: string;
  revision?: number;
  relative_path?: string;
  node_id?: string;
}

export type WsMessage =
  | {
      type: "connected";
      projects: Array<{ id: string; name?: string | null; revision: number }>;
    }
  | {
      type: "graph_updated";
      project: string;
      revision: number;
      added_count?: number;
      modified_count?: number;
      removed_count?: number;
      affected_modules?: string[];
    }
  | {
      type: "heartbeat" | "pong" | "file_changed" | "subscribed" | "unsubscribed" | "error";
      [key: string]: unknown;
    };

export interface GroupPageState {
  items: ImpactNodeItem[];
  total: number;
  hasMore: boolean;
  nextOffset: number;
  loadedVia: "impact" | "callers" | "callees" | "affectedTests";
}

export interface AnalysisSnapshotState {
  mode: AnalysisMode;
  project: string;
  projectRoot: string;
  revision: number;
  maxDepth: number;
  pageSize: number;
  target: ImpactTargetNode;
  fileUri: string;
  relativePath: string;
  contentHash: string;
  dirtyAtRequest: boolean;
  staleRevision: number | null;
  truncated: boolean;
  disclaimer: string;
  heuristicRule: string;
  incomingLoadedCount: number;
  incomingTotal: number;
  incomingHasMore: boolean;
  outgoingTotal: number;
  outgoingHasMore: boolean;
  affectedTestsTotal: number;
  affectedTestsHasMore: boolean;
  directCallers: ImpactNodeItem[];
  indirectDependents: ImpactNodeItem[];
  callees: ImpactNodeItem[];
  affectedTests: ImpactNodeItem[];
}
