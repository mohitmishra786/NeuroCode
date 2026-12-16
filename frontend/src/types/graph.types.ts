/**
 * NeuroCode Graph Types
 *
 * Type definitions for the code visualization graph.
 *
 * Naming Convention:
 * - API Response types (ApiNode, SearchResponse, etc.) use snake_case to match
 *   the backend API responses (qualified_name, line_number, child_count, etc.)
 * - Internal types (GraphNode, TreeNode, etc.) use camelCase for consistency
 *   with frontend conventions (qualifiedName, lineNumber, childCount, etc.)
 * - Transformation functions (apiNodeToGraphNode) handle the conversion.
 */

// Branded types for ID type safety
// Using opaque types prevents accidentally passing a FileId where a NodeId is expected
type Brand<T, B> = T & { __brand: B };

export type NodeId = Brand<string, 'NodeId'>;
export type EdgeId = Brand<string, 'EdgeId'>;
export type FileId = Brand<string, 'FileId'>;

/**
 * Type guard to check if a string is a valid NodeId
 */
export function isNodeId(value: unknown): value is NodeId {
    return typeof value === 'string' && value.length > 0;
}

/**
 * Type guard to check if a string is a valid EdgeId
 */
export function isEdgeId(value: unknown): value is EdgeId {
    return typeof value === 'string' && value.length > 0 && value.includes('->');
}

/**
 * Type guard to check if a string is a valid FileId
 */
export function isFileId(value: unknown): value is FileId {
    return typeof value === 'string' && value.length > 0;
}

/**
 * Create a NodeId from a string
 */
export function createNodeId(id: string): NodeId {
    return id as NodeId;
}

/**
 * Create an EdgeId from source and target node IDs
 */
export function createEdgeId(sourceId: NodeId, targetId: NodeId): EdgeId {
    return `${sourceId}->${targetId}` as EdgeId;
}

/**
 * Create a FileId from a string path
 */
export function createFileId(path: string): FileId {
    return path as FileId;
}

export type NodeType = 'package' | 'module' | 'class' | 'function' | 'variable' | 'unknown';

const NODE_TYPE_VALUES = ['package', 'module', 'class', 'function', 'variable', 'unknown'] as const;

export function isValidNodeType(value: unknown): value is NodeType {
    return typeof value === 'string' && NODE_TYPE_VALUES.includes(value as NodeType);
}

export type ValidNodeType = typeof NODE_TYPE_VALUES[number];

/** Matches backend RelationshipType enum string values (lowercase). */
export type RelationshipType =
    | 'contains'
    | 'imports'
    | 'calls'
    | 'instantiates'
    | 'inherits'
    | 'decorates'
    | 'defines'
    | 'uses';

export const RELATIONSHIP_TYPE_VALUES = [
    'contains',
    'imports',
    'calls',
    'instantiates',
    'inherits',
    'decorates',
    'defines',
    'uses',
] as const satisfies ReadonlyArray<RelationshipType>;

export interface GraphNode {
    id: string;
    name: string;
    type: NodeType;
    qualifiedName?: string;
    lineNumber?: number;
    docstring?: string;
    childCount: number;
    isExpanded: boolean;
    isAsync?: boolean;
    isMethod?: boolean;
    isAbstract?: boolean;
    complexity?: number;
    returnType?: string;
    typeHint?: string;
    // Visual properties
    x?: number;
    y?: number;
    size?: number;
    color?: string;
    label?: string;
}

export interface GraphEdge {
    id: string;
    source: string;
    target: string;
    type: RelationshipType;
    weight?: number;
    callCount?: number;
}

export function isValidRelationshipType(value: unknown): value is RelationshipType {
    return (
        typeof value === 'string' &&
        RELATIONSHIP_TYPE_VALUES.includes(value as RelationshipType)
    );
}

export type EdgeType = 'contains' | 'calls' | 'imports' | 'inherits';

export const EDGE_TYPE_VALUES = ['contains', 'calls', 'imports', 'inherits'] as const satisfies ReadonlyArray<EdgeType>;

export const NODE_TYPE_CIRCLE = 'circleNode' as const;

export function isValidEdgeType(value: unknown): value is EdgeType {
    return typeof value === 'string' && EDGE_TYPE_VALUES.includes(value as EdgeType);
}

export interface Viewport {
    x: number;
    y: number;
    zoom: number;
    width: number;
    height: number;
}

export interface SearchResult {
    id: string;
    name: string;
    type: NodeType;
    qualifiedName?: string;
    lineNumber?: number;
    docstring?: string;
    score: number;
}

export interface BreadcrumbItem {
    id: string;
    name: string;
    type: NodeType;
}

export interface ReferenceNode {
    id: string;
    name: string;
    type: NodeType;
    qualifiedName?: string;
    relationshipType: string;
    direction: 'incoming' | 'outgoing';
    lineNumber?: number;
}

// API Response types
export interface RootNodesResponse {
    readonly nodes: readonly ApiNode[];
    readonly total: number;
}

export interface ChildrenResponse {
    readonly parent_id: string;
    readonly children: readonly ApiNode[];
    readonly total: number;
}

export interface AncestorsResponse {
    readonly node_id: string;
    readonly ancestors: readonly ApiNode[];
}

export interface SearchResponse {
    readonly query: string;
    readonly results: readonly SearchResult[];
    readonly total: number;
}

export interface ReferencesResponse {
    readonly node_id: string;
    readonly references: readonly ReferenceNode[];
    readonly total: number;
}

export interface ApiNode {
    readonly id: string;
    readonly name: string;
    readonly type: NodeType;
    readonly qualified_name?: string;
    readonly line_number?: number;
    readonly docstring?: string;
    readonly child_count: number;
    readonly is_async?: boolean;
    readonly is_method?: boolean;
    readonly is_abstract?: boolean;
    readonly complexity?: number;
    readonly return_type?: string;
    readonly type_hint?: string;
}

// WebSocket message types with index signature for dynamic properties
export interface WebSocketMessage {
    /** Message type discriminator */
    type: string;
    /** Dynamic properties for message data */
    [key: string]: unknown;
}

export interface FileChangedMessage extends WebSocketMessage {
    type: 'file_changed';
    path: string;
    change_type: 'created' | 'modified' | 'deleted';
}

export interface GraphUpdatedMessage extends WebSocketMessage {
    type: 'graph_updated';
    added_count: number;
    modified_count: number;
    removed_count: number;
    affected_modules: string[];
}

export interface HeartbeatMessage extends WebSocketMessage {
    type: 'heartbeat';
    timestamp: number;
}

export interface ProjectTreeNode {
    readonly id: string;
    readonly type: NodeType | 'root' | 'package';
    readonly label?: string;
    readonly data?: Readonly<Record<string, unknown>>;
    readonly children?: readonly ProjectTreeNode[];
}

// Validation helper types - REMOVED: StringOrUndefined, NumberOrUndefined, BooleanOrUndefined
// These were unused helper types that added no value

// Validation functions for runtime type checking
export function isValidApiNode(value: unknown): value is ApiNode {
    if (typeof value !== 'object' || value === null) return false;
    const node = value as Record<string, unknown>;
    // The backend serializes absent optional fields as JSON null; treat
    // null like undefined for every optional field.
    const absentable = (v: unknown, type: 'string' | 'number' | 'boolean') =>
        v === undefined || v === null || typeof v === type;
    return (
        typeof node.id === 'string' &&
        typeof node.name === 'string' &&
        isValidNodeType(node.type) &&
        absentable(node.qualified_name, 'string') &&
        absentable(node.line_number, 'number') &&
        absentable(node.docstring, 'string') &&
        typeof node.child_count === 'number' &&
        absentable(node.is_async, 'boolean') &&
        absentable(node.is_method, 'boolean') &&
        absentable(node.is_abstract, 'boolean') &&
        absentable(node.complexity, 'number') &&
        absentable(node.return_type, 'string') &&
        absentable(node.type_hint, 'string')
    );
}

export function isValidSearchResult(value: unknown): value is SearchResult {
    if (typeof value !== 'object' || value === null) return false;
    const result = value as Record<string, unknown>;
    // Backend nulls are equivalent to absent optional fields.
    const absentable = (v: unknown, type: 'string' | 'number') =>
        v === undefined || v === null || typeof v === type;
    return (
        typeof result.id === 'string' &&
        typeof result.name === 'string' &&
        isValidNodeType(result.type) &&
        absentable(result.qualified_name, 'string') &&
        absentable(result.line_number, 'number') &&
        absentable(result.docstring, 'string') &&
        typeof result.score === 'number'
    );
}

export function isValidSearchResponse(value: unknown): value is SearchResponse {
    if (typeof value !== 'object' || value === null) return false;
    const response = value as Record<string, unknown>;
    return (
        typeof response.query === 'string' &&
        Array.isArray(response.results) &&
        response.results.every(isValidSearchResult) &&
        typeof response.total === 'number'
    );
}

export function isValidRootNodesResponse(value: unknown): value is RootNodesResponse {
    if (typeof value !== 'object' || value === null) return false;
    const response = value as Record<string, unknown>;
    return (
        Array.isArray(response.nodes) &&
        response.nodes.every(isValidApiNode) &&
        typeof response.total === 'number'
    );
}

export function isValidChildrenResponse(value: unknown): value is ChildrenResponse {
    if (typeof value !== 'object' || value === null) return false;
    const response = value as Record<string, unknown>;
    return (
        typeof response.parent_id === 'string' &&
        Array.isArray(response.children) &&
        response.children.every(isValidApiNode) &&
        typeof response.total === 'number'
    );
}

export function isValidAncestorsResponse(value: unknown): value is AncestorsResponse {
    if (typeof value !== 'object' || value === null) return false;
    const response = value as Record<string, unknown>;
    return (
        typeof response.node_id === 'string' &&
        Array.isArray(response.ancestors) &&
        response.ancestors.every(isValidApiNode)
    );
}

// Safe parsing functions that return null on failure
export function parseApiNode(data: unknown): ApiNode | null {
    return isValidApiNode(data) ? data : null;
}

export function parseSearchResponse(data: unknown): SearchResponse | null {
    return isValidSearchResponse(data) ? data : null;
}

export function parseRootNodesResponse(data: unknown): RootNodesResponse | null {
    return isValidRootNodesResponse(data) ? data : null;
}

export function parseChildrenResponse(data: unknown): ChildrenResponse | null {
    return isValidChildrenResponse(data) ? data : null;
}

export function parseAncestorsResponse(data: unknown): AncestorsResponse | null {
    return isValidAncestorsResponse(data) ? data : null;
}

// ============================================================================
// Impact Analysis Types (Phase 5)
// ============================================================================

export type ImpactRelationshipType = 'CALLS' | 'IMPORTS' | 'INHERITS';

export const IMPACT_RELATIONSHIP_TYPES: readonly ImpactRelationshipType[] = [
    'CALLS',
    'IMPORTS',
    'INHERITS',
] as const;

export interface ImpactEdge {
    readonly source_id: string;
    readonly target_id: string;
    readonly relationship_type: string;
    /** Omitted or `forward` walks source to target. `reverse` walks target to source. */
    readonly traversal?: 'forward' | 'reverse';
}

export interface ImpactTargetNode {
    readonly id: string;
    readonly name: string;
    readonly type: NodeType;
    readonly qualified_name?: string | null;
    readonly file_path?: string | null;
    readonly line_number?: number | null;
}

export interface ImpactNodeItem {
    readonly id: string;
    readonly name: string;
    readonly type: NodeType;
    readonly qualified_name?: string | null;
    readonly file_path?: string | null;
    readonly line_number?: number | null;
    readonly depth: number;
    readonly relationship_types: readonly string[];
    readonly path: readonly ImpactEdge[];
    readonly via_owned_symbol?: string | null;
    readonly reason: string;
    readonly confidence: string;
}

export interface ImpactModuleSummary {
    readonly id: string;
    readonly name: string;
    readonly file_path: string;
    readonly min_depth: number;
    readonly impacted_count: number;
    readonly relationship_types: readonly string[];
    readonly reason: string;
}

export interface ImpactSummary {
    readonly direct_incoming: number;
    readonly indirect_incoming: number;
    readonly outgoing: number;
    readonly affected_modules: number;
    readonly affected_tests: number;
}

export interface ImpactAnalysisResponse {
    readonly node: ImpactTargetNode;
    readonly project: string;
    readonly revision: number;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly disclaimer: string;
    readonly incoming: readonly ImpactNodeItem[];
    readonly outgoing: readonly ImpactNodeItem[];
    readonly affected_modules: readonly ImpactModuleSummary[];
    readonly affected_tests: readonly ImpactNodeItem[];
    readonly total_incoming: number;
    readonly total_outgoing: number;
    readonly has_more_incoming: boolean;
    readonly has_more_outgoing: boolean;
    readonly limit: number;
    readonly offset: number;
    readonly truncated: boolean;
    readonly summary: ImpactSummary;
    readonly limitations: readonly string[];
}

export interface CallersResponse {
    readonly node: ImpactTargetNode;
    readonly project: string;
    readonly revision: number;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly disclaimer: string;
    readonly callers: readonly ImpactNodeItem[];
    readonly total: number;
    readonly has_more: boolean;
    readonly limit: number;
    readonly offset: number;
    readonly truncated: boolean;
}

export interface CalleesResponse {
    readonly node: ImpactTargetNode;
    readonly project: string;
    readonly revision: number;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly disclaimer: string;
    readonly callees: readonly ImpactNodeItem[];
    readonly total: number;
    readonly has_more: boolean;
    readonly limit: number;
    readonly offset: number;
    readonly truncated: boolean;
}

export interface DependencyPathResponse {
    readonly from_node: ImpactTargetNode;
    readonly to_node: ImpactTargetNode;
    readonly project: string;
    readonly revision: number;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly disclaimer: string;
    readonly found: boolean;
    readonly depth?: number | null;
    readonly path: readonly ImpactEdge[];
    readonly nodes: readonly ImpactTargetNode[];
    readonly truncated: boolean;
}

export interface AffectedTestsResponse {
    readonly node: ImpactTargetNode;
    readonly project: string;
    readonly revision: number;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly detection_method: string;
    readonly heuristic_rule: string;
    readonly disclaimer: string;
    readonly tests: readonly ImpactNodeItem[];
    readonly total: number;
    readonly has_more: boolean;
    readonly limit: number;
    readonly offset: number;
    readonly truncated: boolean;
}

export interface SourceRange {
    readonly start_line: number;
    readonly start_column: number;
    readonly end_line: number;
    readonly end_column: number;
    readonly start_byte: number;
    readonly end_byte: number;
}

export interface SourceExcerpt {
    readonly project: string;
    readonly node_id: string;
    readonly revision: number;
    readonly relative_path: string;
    readonly language: string;
    readonly content_hash: string;
    readonly definition: SourceRange;
    readonly excerpt: SourceRange;
    readonly text: string;
    readonly selection_start: number;
    readonly selection_end: number;
}

// ============================================================================
// Git Comparison Types (Phase 7)
// ============================================================================

export type GitComparisonMode = 'branches' | 'merge_base' | 'commits' | 'working_tree';
export type GitCompareSide = 'base' | 'target';
export type GitSymbolChangeType =
    | 'added'
    | 'removed'
    | 'modified'
    | 'moved'
    | 'renamed'
    | 'location_changed';

export interface IndexedProjectItem {
    readonly id: string;
    readonly name: string;
    readonly root_path: string;
    readonly remote_url?: string | null;
    readonly index_version?: number | null;
    readonly last_indexed?: string | null;
    readonly root_count?: number;
}

export interface ProjectsListResponse {
    readonly projects: readonly IndexedProjectItem[];
    readonly total: number;
}

export interface GitBranchRef {
    readonly name: string;
    readonly commit_sha: string;
    readonly is_current: boolean;
}

export interface GitRefsResponse {
    readonly project: string;
    readonly is_git_repo: boolean;
    readonly live_revision: number;
    readonly head_commit_sha?: string | null;
    readonly current_branch?: string | null;
    readonly detached_head: boolean;
    readonly branches: readonly GitBranchRef[];
}

export interface EndpointSnapshotInfo {
    readonly requested: string;
    readonly resolved: string;
    readonly kind: 'commit' | 'branch' | 'merge_base' | 'working_tree';
    readonly commit_sha?: string | null;
    readonly working_tree_digest?: string | null;
    readonly head_commit_sha?: string | null;
    readonly file_count: number;
    readonly total_bytes: number;
    readonly skipped_symlinks: number;
    readonly skipped_submodules: number;
}

export interface LocationSpan {
    readonly start_line: number;
    readonly start_column?: number;
    readonly end_line: number;
    readonly end_column?: number;
    readonly start_byte: number;
    readonly end_byte: number;
}

export interface GitSymbolChangeItem {
    readonly change_type: GitSymbolChangeType;
    readonly kind: 'module' | 'class' | 'function' | 'method' | 'variable';
    readonly id: string;
    readonly before_id?: string | null;
    readonly after_id?: string | null;
    readonly name: string;
    readonly before_name?: string | null;
    readonly after_name?: string | null;
    readonly qualified_name?: string | null;
    readonly before_path?: string | null;
    readonly after_path?: string | null;
    readonly before_location?: LocationSpan | null;
    readonly after_location?: LocationSpan | null;
    readonly content_changed: boolean;
    readonly path_changed: boolean;
    readonly match_evidence?: string | null;
    readonly side_availability: 'base' | 'target' | 'both';
}

export interface GitRelationshipChangeItem {
    readonly change_type: 'added' | 'removed' | 'modified';
    readonly relationship_type: 'CALLS' | 'IMPORTS' | 'INHERITS';
    readonly source_id: string;
    readonly target_id: string;
    readonly before_source_id?: string | null;
    readonly before_target_id?: string | null;
    readonly after_source_id?: string | null;
    readonly after_target_id?: string | null;
    readonly before_properties?: Readonly<Record<string, unknown>> | null;
    readonly after_properties?: Readonly<Record<string, unknown>> | null;
    readonly before_location?: LocationSpan | null;
    readonly after_location?: LocationSpan | null;
    readonly unchanged_caller_resolution_changed: boolean;
    readonly side_availability: 'base' | 'target' | 'both';
}

export type GitUnresolvedChangeType =
    | 'became_unresolved'
    | 'newly_resolved'
    | 'added_unresolved'
    | 'removed_unresolved';

export const GIT_UNRESOLVED_CHANGE_TYPES: readonly GitUnresolvedChangeType[] = [
    'became_unresolved',
    'newly_resolved',
    'added_unresolved',
    'removed_unresolved',
] as const;

export function isValidGitUnresolvedChangeType(value: unknown): value is GitUnresolvedChangeType {
    return (
        typeof value === 'string' &&
        (GIT_UNRESOLVED_CHANGE_TYPES as readonly string[]).includes(value)
    );
}

export interface GitUnresolvedChangeItem {
    readonly change_type: GitUnresolvedChangeType;
    readonly ref_type: 'call' | 'import';
    readonly source_id: string;
    readonly before_source_id?: string | null;
    readonly after_source_id?: string | null;
    readonly reference_name: string;
    readonly relative_path: string;
    readonly before_path?: string | null;
    readonly after_path?: string | null;
    readonly line_number?: number | null;
    readonly before_line_number?: number | null;
    readonly after_line_number?: number | null;
    readonly side_availability: 'base' | 'target' | 'both';
}

export function isValidGitUnresolvedChangeItem(value: unknown): value is GitUnresolvedChangeItem {
    if (typeof value !== 'object' || value === null) return false;
    const item = value as Record<string, unknown>;
    const absentableStr = (v: unknown) => v === undefined || v === null || typeof v === 'string';
    const absentableNum = (v: unknown) => v === undefined || v === null || typeof v === 'number';
    return (
        isValidGitUnresolvedChangeType(item.change_type) &&
        (item.ref_type === 'call' || item.ref_type === 'import') &&
        typeof item.source_id === 'string' &&
        absentableStr(item.before_source_id) &&
        absentableStr(item.after_source_id) &&
        typeof item.reference_name === 'string' &&
        typeof item.relative_path === 'string' &&
        absentableStr(item.before_path) &&
        absentableStr(item.after_path) &&
        absentableNum(item.line_number) &&
        absentableNum(item.before_line_number) &&
        absentableNum(item.after_line_number) &&
        (item.side_availability === 'base' ||
            item.side_availability === 'target' ||
            item.side_availability === 'both')
    );
}

export interface SideImpactPathItem {
    readonly side: GitCompareSide;
    readonly id: string;
    readonly name: string;
    readonly type: NodeType;
    readonly qualified_name?: string | null;
    readonly file_path?: string | null;
    readonly line_number?: number | null;
    readonly depth: number;
    readonly relationship_types: readonly string[];
    readonly path: readonly ImpactEdge[];
    readonly via_owned_symbol?: string | null;
    readonly reason: string;
    readonly confidence: string;
}

export interface SymbolImpactSideEvaluation {
    readonly subject_id: string;
    readonly change_type: string;
    readonly side: GitCompareSide;
    readonly total_incoming: number;
    readonly total_outgoing: number;
    readonly total_affected_tests: number;
    readonly has_more_incoming: boolean;
    readonly has_more_outgoing: boolean;
    readonly has_more_affected_tests: boolean;
    readonly truncated: boolean;
    readonly partial: boolean;
    readonly incoming: readonly SideImpactPathItem[];
    readonly outgoing: readonly SideImpactPathItem[];
    readonly affected_tests: readonly SideImpactPathItem[];
}

export interface GitComparisonSummary {
    readonly symbols_added: number;
    readonly symbols_removed: number;
    readonly symbols_modified: number;
    readonly symbols_moved: number;
    readonly symbols_renamed: number;
    readonly symbols_location_changed: number;
    readonly edges_added: number;
    readonly edges_removed: number;
    readonly edges_modified: number;
    readonly unresolved_became_unresolved: number;
    readonly unresolved_newly_resolved: number;
    readonly unresolved_added_unresolved: number;
    readonly unresolved_removed_unresolved: number;
    readonly rename_ambiguous_count: number;
    readonly impacted_base_count: number;
    readonly impacted_target_count: number;
    readonly affected_tests_base_count: number;
    readonly affected_tests_target_count: number;
    readonly impact_partial_base: boolean;
    readonly impact_partial_target: boolean;
    readonly partial: boolean;
}

export interface GitLimitsInfo {
    readonly max_files: number;
    readonly max_file_bytes: number;
    readonly max_total_bytes: number;
    readonly timeout_seconds: number;
    readonly max_cached_comparisons: number;
    readonly ttl_seconds: number;
    readonly page_limit_max: number;
}

export interface GitCompareRequest {
    readonly project: string;
    readonly mode: GitComparisonMode;
    readonly base: string;
    readonly target: string;
    readonly comparison_id?: string | null;
    readonly max_depth?: number;
    readonly relationships?: string | null;
    readonly limit?: number;
    readonly offset?: number;
    readonly evidence_limit?: number;
    readonly evidence_offset?: number;
}

export interface GitCompareResponse {
    readonly comparison_id: string;
    readonly expires_in_seconds: number;
    readonly project: string;
    readonly mode: GitComparisonMode;
    readonly live_revision: number;
    readonly base: EndpointSnapshotInfo;
    readonly target: EndpointSnapshotInfo;
    readonly max_depth: number;
    readonly relationships: readonly string[];
    readonly semantics: string;
    readonly detection_method: string;
    readonly heuristic_rule: string;
    readonly disclaimer: string;
    readonly limitations: readonly string[];
    readonly parent_change_policy: string;
    readonly limits: GitLimitsInfo;
    readonly summary: GitComparisonSummary;
    readonly symbol_changes: readonly GitSymbolChangeItem[];
    readonly relationship_changes: readonly GitRelationshipChangeItem[];
    readonly unresolved_changes: readonly GitUnresolvedChangeItem[];
    readonly impact_results: readonly SymbolImpactSideEvaluation[];
    readonly total_symbol_changes: number;
    readonly total_relationship_changes: number;
    readonly total_unresolved_changes: number;
    readonly total_impact_results: number;
    readonly has_more_symbols: boolean;
    readonly has_more_relationships: boolean;
    readonly has_more_unresolved: boolean;
    readonly has_more_impact: boolean;
    readonly has_more_impact_evidence: boolean;
    readonly limit: number;
    readonly offset: number;
    readonly evidence_limit: number;
    readonly evidence_offset: number;
    readonly truncated: boolean;
    readonly partial: boolean;
}

export interface GitSourceRequest {
    readonly comparison_id: string;
    readonly project: string;
    readonly node_id: string;
    readonly side: GitCompareSide;
    readonly context_lines?: number;
}

export interface GitSourceExcerpt {
    readonly comparison_id: string;
    readonly project: string;
    readonly side: GitCompareSide;
    readonly snapshot_id: string;
    readonly node_id: string;
    readonly relative_path: string;
    readonly language: string;
    readonly content_hash: string;
    readonly definition: SourceRange;
    readonly excerpt: SourceRange;
    readonly text: string;
    readonly selection_start: number;
    readonly selection_end: number;
}
