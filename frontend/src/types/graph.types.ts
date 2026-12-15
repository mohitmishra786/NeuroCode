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
