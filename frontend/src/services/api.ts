/**
 * NeuroCode API Client
 *
 * HTTP client for the backend API.
 */

import {
    ApiNode,
    SearchResponse,
    ReferencesResponse,
    GraphNode,
    ProjectTreeNode,
    ImpactAnalysisResponse,
    ImpactRelationshipType,
    CallersResponse,
    CalleesResponse,
    DependencyPathResponse,
    AffectedTestsResponse,
    SourceExcerpt,
    ProjectsListResponse,
    GitRefsResponse,
    GitCompareRequest,
    GitCompareResponse,
    GitSourceRequest,
    GitSourceExcerpt,
    isValidApiNode,
    isValidSearchResponse,
    isValidRootNodesResponse,
    isValidChildrenResponse,
    isValidAncestorsResponse,
} from '@/types/graph.types';
import { ApiError } from '@/types/errors';

/** API base URL from environment or default. */
const API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000';

// Request deduplication with cancellation support
const pendingRequests = new Map<string, { promise: Promise<unknown>; controller: AbortController }>();

function createAbortController(): AbortController {
    return new AbortController();
}

/**
 * Generic fetcher function type with AbortSignal support.
 * @typeParam T - The expected return type of the fetcher
 */
type Fetcher<T> = (signal: AbortSignal) => Promise<T>;

async function dedupedFetch<T>(
    key: string,
    fetcher: Fetcher<T>,
    options?: { timeout?: number },
): Promise<T> {
    const existing = pendingRequests.get(key);
    if (existing) {
        return existing.promise as Promise<T>;
    }

    const controller = createAbortController();
    const timeoutId = options?.timeout
        ? window.setTimeout(() => controller.abort(), options.timeout)
        : null;

    const promise = (async () => {
        try {
            const result = await fetcher(controller.signal);
            return result;
        } finally {
            pendingRequests.delete(key);
            if (timeoutId) {
                clearTimeout(timeoutId);
            }
        }
    })();

    pendingRequests.set(key, { promise, controller });
    return promise;
}

// Cancel a pending request
export function cancelRequest(key: string): void {
    const existing = pendingRequests.get(key);
    if (existing) {
        existing.controller.abort();
        pendingRequests.delete(key);
    }
}

// Cancel all pending requests
export function cancelAllRequests(): void {
    for (const [, { controller }] of pendingRequests) {
        controller.abort();
    }
    pendingRequests.clear();
}

/**
 * Fetch JSON response with type safety.
 * @typeParam T - The expected JSON response type
 */
async function fetchJson<T>(
    url: string,
    options?: RequestInit & { signal?: AbortSignal },
): Promise<T> {
    const response = await fetch(url, {
        ...options,
        signal: options?.signal,
        headers: {
            'Content-Type': 'application/json',
            ...options?.headers,
        },
    });

    if (!response.ok) {
        const errorText = await response.text();
        let errorMessage: string;
        try {
            const errorJson = JSON.parse(errorText) as {
                message?: string;
                detail?: string;
            };
            errorMessage =
                errorJson?.message || errorJson?.detail || errorText || 'Unknown error';
        } catch {
            errorMessage = errorText || 'Unknown error';
        }
        throw new ApiError(response.status, errorMessage);
    }

    const text = await response.text();
    if (!text) {
        return {} as T;
    }

    const json = JSON.parse(text);
    return json as T;
}

async function fetchNoStoreJson<T>(
    url: string,
    fallbackErrorMessage: string,
    options?: RequestInit & { signal?: AbortSignal },
): Promise<T> {
    const response = await fetch(url, {
        ...options,
        signal: options?.signal,
        cache: 'no-store',
        headers: {
            Accept: 'application/json',
            ...(options?.body ? { 'Content-Type': 'application/json' } : {}),
            ...options?.headers,
        },
    });
    const raw = await response.text();
    let payload: {
        detail?: string;
        message?: string;
        error?: {
            code?: string;
            message?: string;
            retryable?: boolean;
            revision?: number;
            project?: string;
            relative_path?: string;
        };
    } = {};
    if (raw) {
        try {
            payload = JSON.parse(raw) as typeof payload;
        } catch {
            payload = {};
        }
    }
    if (!response.ok) {
        const error = payload.error;
        throw new ApiError(
            response.status,
            error?.message || payload.message || payload.detail || fallbackErrorMessage,
            {
                code: error?.code,
                retryable: error?.retryable === true,
                revision: error?.revision,
                project: error?.project,
                relativePath: error?.relative_path,
            },
        );
    }
    return (raw ? JSON.parse(raw) : {}) as T;
}

function apiNodeToGraphNode(node: ApiNode, isExpanded = false): GraphNode {
    return {
        id: node.id,
        name: node.name,
        type: node.type,
        qualifiedName: node.qualified_name,
        lineNumber: node.line_number,
        docstring: node.docstring,
        childCount: node.child_count,
        isExpanded,
        isAsync: node.is_async,
        isMethod: node.is_method,
        isAbstract: node.is_abstract,
        complexity: node.complexity,
        returnType: node.return_type,
        typeHint: node.type_hint,
    };
}

// Entry point response type
interface EntryPointResponse {
    readonly entry_point: ApiNode | null;
    readonly imports: readonly ApiNode[];
    readonly all_modules: readonly ApiNode[];
}

export const api = {
    /**
     * Get entry point and its imports for initial flow display
     */
    async getEntryPoint(): Promise<{
        entryPoint: GraphNode | null;
        imports: GraphNode[];
        allModules: GraphNode[];
    }> {
        return dedupedFetch('entry-point', async (signal) => {
            const response = await fetchJson<EntryPointResponse>(
                `${API_BASE}/graph/entry-point`,
                { signal },
            );
            return {
                entryPoint: response.entry_point ? apiNodeToGraphNode(response.entry_point) : null,
                imports: response.imports.map((n) => apiNodeToGraphNode(n)),
                allModules: response.all_modules.map((n) => apiNodeToGraphNode(n)),
            };
        });
    },

    /**
     * Get root-level modules
     */
    async getRootNodes(): Promise<GraphNode[]> {
        return dedupedFetch('root', async (signal) => {
            const rawResponse = await fetchJson<unknown>(
                `${API_BASE}/graph/root`,
                { signal },
            );
            if (!isValidRootNodesResponse(rawResponse)) {
                throw new ApiError(500, 'Invalid response format from server');
            }
            return rawResponse.nodes.map((n) => apiNodeToGraphNode(n));
        });
    },

    /**
     * Get a single node by ID
     */
    async getNode(nodeId: string): Promise<GraphNode> {
        return dedupedFetch(`node:${nodeId}`, async (signal) => {
            const encodedId = encodeURIComponent(nodeId);
            const rawNode = await fetchJson<unknown>(
                `${API_BASE}/graph/node/${encodedId}`,
                { signal },
            );
            if (!isValidApiNode(rawNode)) {
                throw new ApiError(500, 'Invalid node response format');
            }
            return apiNodeToGraphNode(rawNode);
        });
    },

    /**
     * Get immediate children of a node
     */
    async getNodeChildren(nodeId: string, limit = 1000): Promise<GraphNode[]> {
        return dedupedFetch(`children:${nodeId}`, async (signal) => {
            const encodedId = encodeURIComponent(nodeId);
            const rawResponse = await fetchJson<unknown>(
                `${API_BASE}/graph/node/${encodedId}/children?limit=${limit}`,
                { signal },
            );
            if (!isValidChildrenResponse(rawResponse)) {
                throw new ApiError(500, 'Invalid children response format');
            }
            return rawResponse.children.map((n) => apiNodeToGraphNode(n));
        });
    },

    /**
     * Get ancestors of a node (for breadcrumbs)
     */
    async getNodeAncestors(nodeId: string): Promise<GraphNode[]> {
        return dedupedFetch(`ancestors:${nodeId}`, async (signal) => {
            const encodedId = encodeURIComponent(nodeId);
            const rawResponse = await fetchJson<unknown>(
                `${API_BASE}/graph/node/${encodedId}/ancestors`,
                { signal },
            );
            if (!isValidAncestorsResponse(rawResponse)) {
                throw new ApiError(500, 'Invalid ancestors response format');
            }
            return rawResponse.ancestors.map((n) => apiNodeToGraphNode(n));
        });
    },

    /**
     * Get all references to/from a node
     */
    async getNodeReferences(nodeId: string): Promise<ReferencesResponse> {
        return dedupedFetch(`references:${nodeId}`, async (signal) => {
            return fetchJson<ReferencesResponse>(
                `${API_BASE}/graph/node/${nodeId}/references`,
                { signal },
            );
        });
    },

    /**
     * Expand a node to get children + outgoing connections (for incremental loading)
     */
    async expandNode(nodeId: string): Promise<{
        node: GraphNode | null;
        children: GraphNode[];
        outgoing: { id: string; name: string; type: string; edgeType: string }[];
    }> {
        return dedupedFetch(`expand:${nodeId}`, async (signal) => {
            const encodedId = encodeURIComponent(nodeId);
            const response = await fetchJson<{
                node: ApiNode | null;
                children: ApiNode[];
                outgoing: { id: string; name: string; type: string; edge_type: string }[];
            }>(`${API_BASE}/graph/expand/${encodedId}`, { signal });
            return {
                node: response.node ? apiNodeToGraphNode(response.node) : null,
                children: response.children.map((n) => apiNodeToGraphNode(n)),
                outgoing: response.outgoing.map((o) => ({
                    id: o.id,
                    name: o.name,
                    type: o.type,
                    edgeType: o.edge_type,
                })),
            };
        });
    },

    /**
     * Search for nodes
     */
    async search(query: string, limit = 50, typeFilter?: string): Promise<SearchResponse> {
        const params = new URLSearchParams({ q: query, limit: String(limit) });
        if (typeFilter) {
            params.set('type_filter', typeFilter);
        }
        const rawResponse = await fetchJson<unknown>(
            `${API_BASE}/search?${params}`,
        );
        if (!isValidSearchResponse(rawResponse)) {
            throw new ApiError(500, 'Invalid search response format');
        }
        return rawResponse;
    },

    /**
     * Get autocomplete suggestions
     */
    async getSuggestions(query: string, limit = 10): Promise<{ name: string; type: string }[]> {
        const params = new URLSearchParams({ q: query, limit: String(limit) });
        const response = await fetchJson<{ suggestions: { name: string; type: string }[] }>(
            `${API_BASE}/search/suggest?${params}`,
        );
        return response.suggestions;
    },

    /**
     * Parse a codebase
     */
    async parseCodebase(
        path: string,
        recursive = true,
    ): Promise<{ status: string; modules_parsed: number; errors: string[] }> {
        return fetchJson(`${API_BASE}/graph/parse`, {
            method: 'POST',
            body: JSON.stringify({ path, recursive }),
        });
    },

    /**
     * Update changed files
     */
    async updateFiles(
        paths: string[],
    ): Promise<{ status: string; files_updated: number; nodes_added: number }> {
        return fetchJson(`${API_BASE}/graph/update`, {
            method: 'POST',
            body: JSON.stringify({ paths }),
        });
    },

    /**
     * Clear the graph
     */
    async clearGraph(): Promise<{ status: string }> {
        return fetchJson(`${API_BASE}/graph/clear`, { method: 'DELETE' });
    },

    async getProjectTree(path: string, recursive = true): Promise<ProjectTreeNode> {
        return fetchJson(`${API_BASE}/graph/tree?path=${encodeURIComponent(path)}&recursive=${recursive}`);
    },

    /**
     * Health check
     */
    async healthCheck(): Promise<{ status: string; version: string; neo4j: string }> {
        return fetchJson(`${API_BASE}/health`);
    },

    /**
     * Bounded static change-impact analysis for a node
     */
    async getImpact(
        nodeId: string,
        options?: {
            maxDepth?: number;
            relationships?: readonly ImpactRelationshipType[];
            project?: string;
            limit?: number;
            offset?: number;
            signal?: AbortSignal;
        },
    ): Promise<ImpactAnalysisResponse> {
        const encodedId = nodeId.split('/').map(encodeURIComponent).join('/');
        const params = new URLSearchParams();
        if (options?.maxDepth !== undefined) {
            params.set('max_depth', String(options.maxDepth));
        }
        if (options?.relationships && options.relationships.length > 0) {
            params.set('relationships', options.relationships.join(','));
        }
        if (options?.project) {
            params.set('project', options.project);
        }
        if (options?.limit !== undefined) {
            params.set('limit', String(options.limit));
        }
        if (options?.offset !== undefined) {
            params.set('offset', String(options.offset));
        }
        const qs = params.toString();
        const url = `${API_BASE}/graph/impact/${encodedId}${qs ? `?${qs}` : ''}`;
        return fetchJson<ImpactAnalysisResponse>(url, { signal: options?.signal });
    },

    async getCallers(
        nodeId: string,
        options?: { maxDepth?: number; limit?: number; offset?: number; signal?: AbortSignal },
    ): Promise<CallersResponse> {
        const encodedId = nodeId.split('/').map(encodeURIComponent).join('/');
        const params = new URLSearchParams();
        if (options?.maxDepth !== undefined) params.set('max_depth', String(options.maxDepth));
        if (options?.limit !== undefined) params.set('limit', String(options.limit));
        if (options?.offset !== undefined) params.set('offset', String(options.offset));
        const qs = params.toString();
        return fetchJson<CallersResponse>(
            `${API_BASE}/graph/callers/${encodedId}${qs ? `?${qs}` : ''}`,
            { signal: options?.signal },
        );
    },

    async getCallees(
        nodeId: string,
        options?: { maxDepth?: number; limit?: number; offset?: number; signal?: AbortSignal },
    ): Promise<CalleesResponse> {
        const encodedId = nodeId.split('/').map(encodeURIComponent).join('/');
        const params = new URLSearchParams();
        if (options?.maxDepth !== undefined) params.set('max_depth', String(options.maxDepth));
        if (options?.limit !== undefined) params.set('limit', String(options.limit));
        if (options?.offset !== undefined) params.set('offset', String(options.offset));
        const qs = params.toString();
        return fetchJson<CalleesResponse>(
            `${API_BASE}/graph/callees/${encodedId}${qs ? `?${qs}` : ''}`,
            { signal: options?.signal },
        );
    },

    async getDependencyPath(
        fromId: string,
        toId: string,
        options?: {
            maxDepth?: number;
            relationships?: readonly ImpactRelationshipType[];
            signal?: AbortSignal;
        },
    ): Promise<DependencyPathResponse> {
        const params = new URLSearchParams({ from: fromId, to: toId });
        if (options?.maxDepth !== undefined) params.set('max_depth', String(options.maxDepth));
        if (options?.relationships && options.relationships.length > 0) {
            params.set('relationships', options.relationships.join(','));
        }
        return fetchJson<DependencyPathResponse>(
            `${API_BASE}/graph/dependency-path?${params.toString()}`,
            { signal: options?.signal },
        );
    },

    async getAffectedTests(
        nodeId: string,
        options?: {
            maxDepth?: number;
            relationships?: readonly ImpactRelationshipType[];
            limit?: number;
            offset?: number;
            signal?: AbortSignal;
        },
    ): Promise<AffectedTestsResponse> {
        const encodedId = nodeId.split('/').map(encodeURIComponent).join('/');
        const params = new URLSearchParams();
        if (options?.maxDepth !== undefined) params.set('max_depth', String(options.maxDepth));
        if (options?.relationships && options.relationships.length > 0) {
            params.set('relationships', options.relationships.join(','));
        }
        if (options?.limit !== undefined) params.set('limit', String(options.limit));
        if (options?.offset !== undefined) params.set('offset', String(options.offset));
        const qs = params.toString();
        return fetchJson<AffectedTestsResponse>(
            `${API_BASE}/graph/affected-tests/${encodedId}${qs ? `?${qs}` : ''}`,
            { signal: options?.signal },
        );
    },

    /**
     * Local excerpt for one indexed symbol. Not deduplicated: callers cancel
     * the previous request themselves. `cache: 'no-store'` keeps the response
     * out of the browser's HTTP cache.
     */
    async getSource(
        nodeId: string,
        options?: {
            contextLines?: number;
            expectedRevision?: number;
            signal?: AbortSignal;
        },
    ): Promise<SourceExcerpt> {
        const encodedId = nodeId.split('/').map(encodeURIComponent).join('/');
        const params = new URLSearchParams();
        params.set('context_lines', String(options?.contextLines ?? 3));
        if (options?.expectedRevision !== undefined) {
            params.set('expected_revision', String(options.expectedRevision));
        }
        return fetchNoStoreJson<SourceExcerpt>(
            `${API_BASE}/graph/source/${encodedId}?${params.toString()}`,
            'Source request failed',
            { signal: options?.signal },
        );
    },

    async getProjects(signal?: AbortSignal): Promise<ProjectsListResponse> {
        return fetchNoStoreJson<ProjectsListResponse>(
            `${API_BASE}/graph/projects`,
            'Failed to load indexed projects',
            { signal },
        );
    },

    async getGitRefs(project: string, signal?: AbortSignal): Promise<GitRefsResponse> {
        const params = new URLSearchParams({ project });
        return fetchNoStoreJson<GitRefsResponse>(
            `${API_BASE}/graph/git/refs?${params.toString()}`,
            'Failed to load Git refs',
            { signal },
        );
    },

    async compareGit(
        request: GitCompareRequest,
        signal?: AbortSignal,
    ): Promise<GitCompareResponse> {
        return fetchNoStoreJson<GitCompareResponse>(
            `${API_BASE}/graph/git/compare`,
            'Git comparison failed',
            {
                method: 'POST',
                body: JSON.stringify(request),
                signal,
            },
        );
    },

    async getGitSource(
        request: GitSourceRequest,
        signal?: AbortSignal,
    ): Promise<GitSourceExcerpt> {
        return fetchNoStoreJson<GitSourceExcerpt>(
            `${API_BASE}/graph/git/source`,
            'Comparison source request failed',
            {
                method: 'POST',
                body: JSON.stringify(request),
                signal,
            },
        );
    },
};

export default api;
