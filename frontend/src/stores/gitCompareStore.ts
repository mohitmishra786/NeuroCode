/**
 * Zustand store for Git comparison state, cancellation, and staleness tracking.
 *
 * Keeps committed comparisons pinned across live graph updates, invalidates
 * working-tree comparisons when edits land (via WebSocket or digest check),
 * and never inserts historical/deleted nodes into useTreeStore.
 */

import { create } from 'zustand';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import {
    GitCompareResponse,
    GitCompareSide,
    GitComparisonMode,
    GitRefsResponse,
    GitSymbolChangeType,
    GitUnresolvedChangeType,
    IMPACT_RELATIONSHIP_TYPES,
    ImpactRelationshipType,
    IndexedProjectItem,
} from '@/types/graph.types';
import { useSourceStore } from '@/stores/sourceStore';

export type GitCompareErrorKind =
    | 'unavailable_git'
    | 'unavailable_api'
    | 'incomplete'
    | 'stale'
    | 'validation'
    | 'limit'
    | 'unknown';

export interface GitCompareFailure {
    readonly status: number;
    readonly code: string;
    readonly message: string;
    readonly retryable: boolean;
    readonly kind: GitCompareErrorKind;
}

let refsSeq = 0;
let refsController: AbortController | null = null;

let compareSeq = 0;
let compareController: AbortController | null = null;

function isAbort(error: unknown): boolean {
    return error instanceof DOMException && error.name === 'AbortError';
}

function classifyFailure(error: unknown): GitCompareFailure {
    if (error instanceof ApiError) {
        const code = typeof error.context?.code === 'string' ? error.context.code : 'request_failed';
        const retryable = error.context?.retryable === true || error.status === 409;
        let kind: GitCompareErrorKind = 'unknown';
        if (code === 'not_git_repository') {
            kind = 'unavailable_git';
        } else if (code === 'incomplete_snapshot') {
            kind = 'incomplete';
        } else if (code === 'working_tree_changed' || code === 'comparison_expired' || error.status === 409) {
            kind = 'stale';
        } else if (
            code === 'no_merge_base' ||
            code === 'ambiguous_merge_base' ||
            code === 'ref_not_found' ||
            code === 'invalid_selector' ||
            code === 'wrong_project' ||
            error.status === 400 ||
            error.status === 404 ||
            error.status === 422
        ) {
            kind = 'validation';
        } else if (code === 'snapshot_too_large' || code === 'comparison_timeout' || error.status === 413 || error.status === 504) {
            kind = 'limit';
        } else if (error.status === 503 || error.status >= 500) {
            kind = 'unavailable_api';
        }
        return {
            status: error.status,
            code,
            message: error.message,
            retryable,
            kind,
        };
    }
    if (error instanceof TypeError) {
        return {
            status: 0,
            code: 'network_error',
            message: 'Git comparison unavailable — cannot reach the backend API.',
            retryable: true,
            kind: 'unavailable_api',
        };
    }
    return {
        status: 0,
        code: 'unknown',
        message: error instanceof Error ? error.message : 'Git comparison failed',
        retryable: false,
        kind: 'unknown',
    };
}

function cancelRefsRequest(): number {
    refsSeq += 1;
    refsController?.abort();
    refsController = null;
    return refsSeq;
}

function cancelCompareRequest(): number {
    compareSeq += 1;
    compareController?.abort();
    compareController = null;
    return compareSeq;
}

function pickDefaultSelectors(refs: GitRefsResponse): { base: string; target: string } {
    const names = refs.branches.map((b) => b.name);
    const current = refs.current_branch ?? (refs.head_commit_sha ? 'HEAD' : '');
    const preferredBase =
        names.find((n) => n === 'main') ??
        names.find((n) => n === 'master') ??
        names.find((n) => n !== current) ??
        names[0] ??
        'HEAD';
    const preferredTarget =
        names.find((n) => n === current && n !== preferredBase) ??
        names.find((n) => n !== preferredBase) ??
        current ??
        'HEAD';
    return { base: preferredBase, target: preferredTarget };
}

export interface GitCompareState {
    readonly isOpen: boolean;
    readonly projects: readonly IndexedProjectItem[];
    readonly selectedProject: string | null;
    readonly isLoadingProjects: boolean;
    readonly refs: GitRefsResponse | null;
    readonly isLoadingRefs: boolean;
    readonly refsError: GitCompareFailure | null;
    readonly mode: GitComparisonMode;
    readonly baseSelector: string;
    readonly targetSelector: string;
    readonly maxDepth: number;
    readonly relationships: readonly ImpactRelationshipType[];
    readonly changeTypeFilter: 'all' | GitSymbolChangeType | GitUnresolvedChangeType;
    readonly searchFilter: string;
    readonly result: GitCompareResponse | null;
    readonly isLoadingCompare: boolean;
    readonly compareError: GitCompareFailure | null;
    readonly isWorkingTreeStale: boolean;
    readonly staleMessage: string | null;
    readonly limit: number;
    readonly offset: number;
    readonly evidenceOffset: number;

    readonly openPanel: (preferredProject?: string | null) => Promise<void>;
    readonly closePanel: () => void;
    readonly selectProject: (project: string) => Promise<void>;
    readonly setMode: (mode: GitComparisonMode) => void;
    readonly setBaseSelector: (base: string) => void;
    readonly setTargetSelector: (target: string) => void;
    readonly swapSelectors: () => void;
    readonly setMaxDepth: (depth: number) => void;
    readonly toggleRelationship: (rel: ImpactRelationshipType) => void;
    readonly setChangeTypeFilter: (
        filter: 'all' | GitSymbolChangeType | GitUnresolvedChangeType,
    ) => void;
    readonly setSearchFilter: (query: string) => void;
    readonly runComparison: (options?: {
        pageOffset?: number;
        evidenceOffset?: number;
    }) => Promise<void>;
    readonly verifyWorkingTreeFreshness: () => Promise<boolean>;
    readonly openBoundSource: (params: {
        side: GitCompareSide;
        baseNodeId: string | null;
        targetNodeId: string | null;
        canSwitchSide: boolean;
    }) => Promise<void>;
    readonly handleProjectRevision: (project: string, revision: number) => void;
    readonly markWorkingTreeStale: (message?: string) => void;
}

export const useGitCompareStore = create<GitCompareState>((set, get) => ({
    isOpen: false,
    projects: [],
    selectedProject: null,
    isLoadingProjects: false,
    refs: null,
    isLoadingRefs: false,
    refsError: null,
    mode: 'branches',
    baseSelector: 'main',
    targetSelector: 'HEAD',
    maxDepth: 3,
    relationships: [...IMPACT_RELATIONSHIP_TYPES],
    changeTypeFilter: 'all',
    searchFilter: '',
    result: null,
    isLoadingCompare: false,
    compareError: null,
    isWorkingTreeStale: false,
    staleMessage: null,
    limit: 100,
    offset: 0,
    evidenceOffset: 0,

    openPanel: async (preferredProject?: string | null) => {
        set({ isOpen: true });
        const seq = cancelRefsRequest();
        const controller = new AbortController();
        refsController = controller;
        set({ isLoadingProjects: true, refsError: null });

        try {
            const resp = await api.getProjects(controller.signal);
            if (seq !== refsSeq || !get().isOpen) return;
            const projects = resp.projects;
            const currentSelected = get().selectedProject;
            const chosen =
                (preferredProject && projects.some((p) => p.id === preferredProject)
                    ? preferredProject
                    : null) ??
                (currentSelected && projects.some((p) => p.id === currentSelected)
                    ? currentSelected
                    : null) ??
                projects[0]?.id ??
                null;

            set({ projects, isLoadingProjects: false });
            if (chosen) {
                await get().selectProject(chosen);
            }
        } catch (error) {
            if (seq !== refsSeq || isAbort(error)) return;
            set({
                isLoadingProjects: false,
                refsError: classifyFailure(error),
            });
        }
    },

    closePanel: () => {
        cancelRefsRequest();
        cancelCompareRequest();
        set({ isOpen: false });
    },

    selectProject: async (project: string) => {
        cancelCompareRequest();
        const seq = cancelRefsRequest();
        const controller = new AbortController();
        refsController = controller;
        set({
            selectedProject: project,
            refs: null,
            refsError: null,
            isLoadingRefs: true,
            isLoadingCompare: false,
            result: null,
            compareError: null,
            isWorkingTreeStale: false,
            staleMessage: null,
            offset: 0,
            evidenceOffset: 0,
        });

        try {
            const refs = await api.getGitRefs(project, controller.signal);
            if (seq !== refsSeq || get().selectedProject !== project) return;
            const defaults = pickDefaultSelectors(refs);
            set({
                refs,
                isLoadingRefs: false,
                refsError: refs.is_git_repo
                    ? null
                    : {
                          status: 422,
                          code: 'not_git_repository',
                          message: 'Selected project is not inside a Git repository.',
                          retryable: false,
                          kind: 'unavailable_git',
                      },
                baseSelector: defaults.base,
                targetSelector: defaults.target,
            });
        } catch (error) {
            if (seq !== refsSeq || isAbort(error)) return;
            set({
                isLoadingRefs: false,
                refsError: classifyFailure(error),
            });
        }
    },

    setMode: (mode: GitComparisonMode) => {
        cancelCompareRequest();
        const currentTarget = get().targetSelector;
        const refs = get().refs;
        let nextTarget = currentTarget;
        if (mode === 'working_tree') {
            nextTarget = 'WORKING_TREE';
        } else if (currentTarget === 'WORKING_TREE' && refs) {
            nextTarget = pickDefaultSelectors(refs).target;
        }
        set({
            mode,
            targetSelector: nextTarget,
            isLoadingCompare: false,
            compareError: null,
            isWorkingTreeStale: false,
            staleMessage: null,
        });
    },

    setBaseSelector: (baseSelector: string) => {
        cancelCompareRequest();
        set({
            baseSelector,
            isLoadingCompare: false,
            compareError: null,
        });
    },

    setTargetSelector: (targetSelector: string) => {
        cancelCompareRequest();
        set({
            targetSelector,
            isLoadingCompare: false,
            compareError: null,
        });
    },

    swapSelectors: () => {
        const { mode, baseSelector, targetSelector } = get();
        if (mode === 'working_tree') return;
        cancelCompareRequest();
        set({
            baseSelector: targetSelector,
            targetSelector: baseSelector,
            isLoadingCompare: false,
            compareError: null,
        });
    },

    setMaxDepth: (maxDepth: number) => {
        const clamped = Math.max(1, Math.min(10, Math.round(maxDepth)));
        set({ maxDepth: clamped });
    },

    toggleRelationship: (rel: ImpactRelationshipType) => {
        const current = get().relationships;
        const exists = current.includes(rel);
        const next = exists
            ? current.filter((item) => item !== rel)
            : [...current, rel];
        if (next.length === 0) return;
        set({ relationships: next });
    },

    setChangeTypeFilter: (changeTypeFilter) => set({ changeTypeFilter }),
    setSearchFilter: (searchFilter) => set({ searchFilter }),

    runComparison: async (options?: { pageOffset?: number; evidenceOffset?: number }) => {
        const state = get();
        const project = state.selectedProject;
        if (!project) return;

        const isPagination =
            (options?.pageOffset !== undefined || options?.evidenceOffset !== undefined) &&
            state.result !== null;
        const nextOffset = options?.pageOffset ?? (isPagination ? state.offset : 0);
        const nextEvidenceOffset =
            options?.evidenceOffset ??
            (options?.pageOffset !== undefined ? 0 : isPagination ? state.evidenceOffset : 0);
        const comparisonId = isPagination ? state.result?.comparison_id : undefined;

        const expectedMode = state.mode;
        const expectedBase = state.baseSelector;
        const expectedTarget = state.targetSelector;

        const seq = cancelCompareRequest();
        const controller = new AbortController();
        compareController = controller;

        set({
            isLoadingCompare: true,
            compareError: null,
            ...(isPagination ? {} : { isWorkingTreeStale: false, staleMessage: null }),
        });

        try {
            const response = await api.compareGit(
                {
                    project,
                    mode: expectedMode,
                    base: expectedBase,
                    target: expectedTarget,
                    comparison_id: comparisonId,
                    max_depth: state.maxDepth,
                    relationships: state.relationships.join(','),
                    limit: state.limit,
                    offset: nextOffset,
                    evidence_limit: state.limit,
                    evidence_offset: nextEvidenceOffset,
                },
                controller.signal,
            );
            const latest = get();
            if (
                seq !== compareSeq ||
                latest.selectedProject !== project ||
                latest.mode !== expectedMode ||
                latest.baseSelector !== expectedBase ||
                latest.targetSelector !== expectedTarget
            ) {
                return;
            }
            set({
                result: response,
                isLoadingCompare: false,
                compareError: null,
                isWorkingTreeStale: false,
                staleMessage: null,
                offset: response.offset,
                evidenceOffset: response.evidence_offset,
            });
        } catch (error) {
            if (seq !== compareSeq || isAbort(error)) return;
            const failure = classifyFailure(error);
            const isStale = failure.kind === 'stale';
            set({
                isLoadingCompare: false,
                compareError: failure,
                isWorkingTreeStale: isStale,
                staleMessage: isStale ? failure.message : null,
            });
        }
    },

    verifyWorkingTreeFreshness: async () => {
        const { result, selectedProject } = get();
        if (!result || result.mode !== 'working_tree' || !selectedProject) {
            return true;
        }
        try {
            await api.compareGit({
                project: result.project,
                mode: 'working_tree',
                base: result.base.requested,
                target: result.target.requested,
                comparison_id: result.comparison_id,
                limit: result.limit,
                offset: result.offset,
            });
            return true;
        } catch (error) {
            const failure = classifyFailure(error);
            if (failure.kind === 'stale') {
                set({
                    isWorkingTreeStale: true,
                    staleMessage: failure.message,
                    compareError: failure,
                });
                return false;
            }
            return true;
        }
    },

    openBoundSource: async ({ side, baseNodeId, targetNodeId, canSwitchSide }) => {
        const { result } = get();
        if (!result) return;
        await useSourceStore.getState().openGitSource({
            comparisonId: result.comparison_id,
            project: result.project,
            mode: result.mode,
            side,
            baseNodeId,
            targetNodeId,
            canSwitchSide,
            snapshotId: side === 'base' ? result.base.resolved : result.target.resolved,
        });
        const sourceErr = useSourceStore.getState().error;
        if (sourceErr?.code === 'working_tree_changed' || sourceErr?.code === 'comparison_expired') {
            set({
                isWorkingTreeStale: true,
                staleMessage: sourceErr.message,
            });
        }
    },

    handleProjectRevision: (project: string, revision: number) => {
        const { result } = get();
        if (!result || result.project !== project) return;
        // Committed comparisons stay pinned regardless of live workspace updates.
        if (result.mode !== 'working_tree') return;
        set({
            isWorkingTreeStale: true,
            staleMessage: `Working tree updated (live rev ${revision}); refresh comparison to inspect current disk edits.`,
        });
    },

    markWorkingTreeStale: (message?: string) => {
        set({
            isWorkingTreeStale: true,
            staleMessage:
                message ?? 'Working tree changed since this comparison ran; refresh to update.',
        });
    },
}));

export function resetGitCompareStore(): void {
    cancelRefsRequest();
    cancelCompareRequest();
    useGitCompareStore.setState({
        isOpen: false,
        projects: [],
        selectedProject: null,
        isLoadingProjects: false,
        refs: null,
        isLoadingRefs: false,
        refsError: null,
        mode: 'branches',
        baseSelector: 'main',
        targetSelector: 'HEAD',
        maxDepth: 3,
        relationships: [...IMPACT_RELATIONSHIP_TYPES],
        changeTypeFilter: 'all',
        searchFilter: '',
        result: null,
        isLoadingCompare: false,
        compareError: null,
        isWorkingTreeStale: false,
        staleMessage: null,
        limit: 100,
        offset: 0,
        evidenceOffset: 0,
    });
}
