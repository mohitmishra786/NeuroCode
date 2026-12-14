/**
 * NeuroCode Change Impact Store
 *
 * Manages bounded static-reachability impact analysis, request cancellation,
 * graph highlighting, and per-project revision invalidation.
 */

import { create } from 'zustand';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import {
    IMPACT_RELATIONSHIP_TYPES,
    ImpactAnalysisResponse,
    ImpactNodeItem,
    ImpactRelationshipType,
} from '@/types/graph.types';
import { useTreeStore } from '@/stores/treeStore';

export type ImpactErrorKind = 'unavailable' | 'not_found' | 'validation' | 'unknown';

export interface ImpactErrorState {
    readonly message: string;
    readonly status?: number;
    readonly kind: ImpactErrorKind;
}

interface HighlightSets {
    highlightedNodeIds: ReadonlySet<string>;
    highlightedEdgePairs: ReadonlySet<string>;
}

function computeHighlights(result: ImpactAnalysisResponse | null): HighlightSets {
    if (!result) {
        return {
            highlightedNodeIds: new Set<string>(),
            highlightedEdgePairs: new Set<string>(),
        };
    }
    const nodes = new Set<string>([result.node.id]);
    const edges = new Set<string>();

    for (const item of [...result.incoming, ...result.outgoing]) {
        nodes.add(item.id);
        for (const edge of item.path) {
            nodes.add(edge.source_id);
            nodes.add(edge.target_id);
            edges.add(`${edge.source_id}->${edge.target_id}`);
        }
    }
    return { highlightedNodeIds: nodes, highlightedEdgePairs: edges };
}

function computeItemPathSets(item: ImpactNodeItem | null): {
    focusedNodeIds: ReadonlySet<string>;
    focusedEdgePairs: ReadonlySet<string>;
} {
    if (!item) {
        return {
            focusedNodeIds: new Set<string>(),
            focusedEdgePairs: new Set<string>(),
        };
    }
    const nodes = new Set<string>([item.id]);
    const edges = new Set<string>();
    for (const edge of item.path) {
        nodes.add(edge.source_id);
        nodes.add(edge.target_id);
        edges.add(`${edge.source_id}->${edge.target_id}`);
    }
    return { focusedNodeIds: nodes, focusedEdgePairs: edges };
}

function classifyError(error: unknown): ImpactErrorState {
    if (error instanceof ApiError) {
        if (error.status === 404) {
            return {
                message: 'Symbol not found in the indexed graph (it may have been removed or renamed).',
                status: 404,
                kind: 'not_found',
            };
        }
        if (error.status === 503 || error.status >= 500) {
            return {
                message: error.message || 'Impact analysis is temporarily unavailable.',
                status: error.status,
                kind: 'unavailable',
            };
        }
        if (error.status === 400 || error.status === 422) {
            return {
                message: error.message || 'Invalid impact analysis parameters.',
                status: error.status,
                kind: 'validation',
            };
        }
        return {
            message: error.message || 'Failed to analyze impact.',
            status: error.status,
            kind: 'unknown',
        };
    }
    if (error instanceof TypeError) {
        return {
            message: 'Impact analysis unavailable — cannot reach the backend API.',
            kind: 'unavailable',
        };
    }
    return {
        message: error instanceof Error ? error.message : 'Failed to analyze impact.',
        kind: 'unknown',
    };
}

let activeRequestSeq = 0;
let activeController: AbortController | null = null;

function cancelInFlightRequest(): number {
    activeRequestSeq += 1;
    if (activeController) {
        activeController.abort();
        activeController = null;
    }
    return activeRequestSeq;
}

export interface ImpactState {
    readonly analyzedNodeId: string | null;
    readonly maxDepth: number;
    readonly relationships: readonly ImpactRelationshipType[];
    readonly result: ImpactAnalysisResponse | null;
    readonly isLoading: boolean;
    readonly error: ImpactErrorState | null;
    readonly isStale: boolean;
    readonly staleRevision: number | null;
    readonly projectRevisions: Readonly<Record<string, number>>;
    readonly highlightedNodeIds: ReadonlySet<string>;
    readonly highlightedEdgePairs: ReadonlySet<string>;
    readonly activePathItemId: string | null;
    readonly focusedNodeIds: ReadonlySet<string>;
    readonly focusedEdgePairs: ReadonlySet<string>;

    readonly analyzeImpact: (nodeId: string) => Promise<void>;
    readonly setMaxDepth: (depth: number) => void;
    readonly toggleRelationship: (rel: ImpactRelationshipType) => void;
    readonly onSelectionChanged: (selectedNodeId: string | null) => void;
    readonly handleProjectRevision: (project: string, revision: number) => void;
    readonly syncProjectRevisions: (revisions: Record<string, number>) => void;
    readonly selectPathItem: (item: ImpactNodeItem | null) => void;
    readonly navigateToPathNode: (nodeId: string, item?: ImpactNodeItem) => Promise<void>;
    readonly clearAnalysis: () => void;
}

export const useImpactStore = create<ImpactState>((set, get) => ({
    analyzedNodeId: null,
    maxDepth: 3,
    relationships: [...IMPACT_RELATIONSHIP_TYPES],
    result: null,
    isLoading: false,
    error: null,
    isStale: false,
    staleRevision: null,
    projectRevisions: {},
    highlightedNodeIds: new Set<string>(),
    highlightedEdgePairs: new Set<string>(),
    activePathItemId: null,
    focusedNodeIds: new Set<string>(),
    focusedEdgePairs: new Set<string>(),

    analyzeImpact: async (nodeId: string) => {
        const seq = cancelInFlightRequest();
        const controller = new AbortController();
        activeController = controller;

        const { maxDepth, relationships } = get();
        set({
            analyzedNodeId: nodeId,
            isLoading: true,
            error: null,
            isStale: false,
            staleRevision: null,
            activePathItemId: null,
            focusedNodeIds: new Set<string>(),
            focusedEdgePairs: new Set<string>(),
        });

        try {
            const response = await api.getImpact(nodeId, {
                maxDepth,
                relationships,
                signal: controller.signal,
            });
            if (seq !== activeRequestSeq || controller.signal.aborted) {
                return; // Discard stale response after filter/selection/clear change
            }
            const highlights = computeHighlights(response);
            set((state) => ({
                result: response,
                isLoading: false,
                error: null,
                isStale: false,
                staleRevision: null,
                projectRevisions: {
                    ...state.projectRevisions,
                    [response.project]: Math.max(
                        state.projectRevisions[response.project] ?? 0,
                        response.revision,
                    ),
                },
                highlightedNodeIds: highlights.highlightedNodeIds,
                highlightedEdgePairs: highlights.highlightedEdgePairs,
            }));
        } catch (err) {
            if (
                seq !== activeRequestSeq ||
                controller.signal.aborted ||
                (err instanceof DOMException && err.name === 'AbortError')
            ) {
                return;
            }
            set({
                isLoading: false,
                error: classifyError(err),
                highlightedNodeIds: new Set<string>(),
                highlightedEdgePairs: new Set<string>(),
            });
        } finally {
            if (activeController === controller) {
                activeController = null;
            }
        }
    },

    setMaxDepth: (depth: number) => {
        const clamped = Math.max(1, Math.min(10, Math.round(depth)));
        if (clamped === get().maxDepth) return;
        cancelInFlightRequest();
        set({ maxDepth: clamped, isLoading: false });
        const { analyzedNodeId } = get();
        if (analyzedNodeId) {
            void get().analyzeImpact(analyzedNodeId);
        }
    },

    toggleRelationship: (rel: ImpactRelationshipType) => {
        const current = get().relationships;
        const exists = current.includes(rel);
        if (exists && current.length <= 1) {
            // Keep at least one relationship active
            return;
        }
        const next = exists
            ? current.filter((item) => item !== rel)
            : IMPACT_RELATIONSHIP_TYPES.filter((item) => item === rel || current.includes(item));
        cancelInFlightRequest();
        set({ relationships: next, isLoading: false });
        const { analyzedNodeId } = get();
        if (analyzedNodeId) {
            void get().analyzeImpact(analyzedNodeId);
        }
    },

    onSelectionChanged: (_selectedNodeId: string | null) => {
        // Discard any in-flight impact response when selection changes; keep
        // completed results intact so path navigation via focusNode stays usable.
        if (get().isLoading) {
            cancelInFlightRequest();
            set({ isLoading: false });
        }
    },

    handleProjectRevision: (project: string, revision: number) => {
        set((state) => {
            const nextRevisions = {
                ...state.projectRevisions,
                [project]: Math.max(state.projectRevisions[project] ?? 0, revision),
            };
            const matchesActiveProject =
                state.result !== null && state.result.project === project;
            const prefix = `${project}::`;
            const matchesAnalyzedPrefix =
                state.analyzedNodeId !== null && state.analyzedNodeId.startsWith(prefix);

            if (matchesActiveProject && state.result && revision > state.result.revision) {
                cancelInFlightRequest();
                return {
                    projectRevisions: nextRevisions,
                    result: null,
                    isLoading: false,
                    isStale: true,
                    staleRevision: revision,
                    highlightedNodeIds: new Set<string>(),
                    highlightedEdgePairs: new Set<string>(),
                    activePathItemId: null,
                    focusedNodeIds: new Set<string>(),
                    focusedEdgePairs: new Set<string>(),
                };
            }
            if (!state.result && matchesAnalyzedPrefix && revision > (state.projectRevisions[project] ?? 0)) {
                return {
                    projectRevisions: nextRevisions,
                    isStale: true,
                    staleRevision: revision,
                };
            }
            return { projectRevisions: nextRevisions };
        });
    },

    syncProjectRevisions: (revisions: Record<string, number>) => {
        set((state) => {
            const nextRevisions = { ...state.projectRevisions, ...revisions };
            if (state.result) {
                const serverRev = revisions[state.result.project];
                if (serverRev !== undefined && serverRev > state.result.revision) {
                    cancelInFlightRequest();
                    return {
                        projectRevisions: nextRevisions,
                        result: null,
                        isLoading: false,
                        isStale: true,
                        staleRevision: serverRev,
                        highlightedNodeIds: new Set<string>(),
                        highlightedEdgePairs: new Set<string>(),
                        activePathItemId: null,
                        focusedNodeIds: new Set<string>(),
                        focusedEdgePairs: new Set<string>(),
                    };
                }
            }
            return { projectRevisions: nextRevisions };
        });
    },

    selectPathItem: (item: ImpactNodeItem | null) => {
        const sets = computeItemPathSets(item);
        set({
            activePathItemId: item?.id ?? null,
            focusedNodeIds: sets.focusedNodeIds,
            focusedEdgePairs: sets.focusedEdgePairs,
        });
    },

    navigateToPathNode: async (nodeId: string, item?: ImpactNodeItem) => {
        if (item) {
            const sets = computeItemPathSets(item);
            set({
                activePathItemId: item.id,
                focusedNodeIds: sets.focusedNodeIds,
                focusedEdgePairs: sets.focusedEdgePairs,
            });
        }
        await useTreeStore.getState().focusNode(nodeId);
    },

    clearAnalysis: () => {
        cancelInFlightRequest();
        set({
            analyzedNodeId: null,
            result: null,
            isLoading: false,
            error: null,
            isStale: false,
            staleRevision: null,
            highlightedNodeIds: new Set<string>(),
            highlightedEdgePairs: new Set<string>(),
            activePathItemId: null,
            focusedNodeIds: new Set<string>(),
            focusedEdgePairs: new Set<string>(),
        });
    },
}));

if (typeof useTreeStore?.subscribe === 'function') {
    useTreeStore.subscribe((state, prevState) => {
        if (state.selectedNodeId !== prevState.selectedNodeId) {
            useImpactStore.getState().onSelectionChanged(state.selectedNodeId);
        }
    });
}
