/**
 * Local source panel. Opening it does not change the graph, search, or impact.
 * A response for a superseded selection is dropped.
 */

import { create } from 'zustand';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import type { SourceExcerpt } from '@/types/graph.types';
import { useImpactStore } from '@/stores/impactStore';

export interface SourceFailure {
    readonly status: number;
    readonly code: string;
    readonly message: string;
    readonly retryable: boolean;
    readonly revision: number | null;
}

interface SourceState {
    readonly nodeId: string | null;
    readonly excerpt: SourceExcerpt | null;
    readonly isLoading: boolean;
    readonly error: SourceFailure | null;
    readonly isStale: boolean;
    /** Session-only checkout root. Never written to disk or sent to the API. */
    readonly checkoutRoot: string;
    readonly open: (nodeId: string) => Promise<void>;
    readonly close: () => void;
    readonly retry: () => Promise<void>;
    readonly setCheckoutRoot: (root: string) => void;
    readonly handleProjectRevision: (project: string, revision: number) => void;
}

let requestSeq = 0;
let activeController: AbortController | null = null;

function projectOf(nodeId: string | null): string | null {
    if (!nodeId) return null;
    const separator = nodeId.indexOf('::');
    if (separator <= 0) return null;
    return nodeId.slice(0, separator);
}

function isAbort(error: unknown): boolean {
    return error instanceof DOMException && error.name === 'AbortError';
}

function failureFrom(error: unknown): SourceFailure {
    if (error instanceof ApiError) {
        const code = typeof error.context?.code === 'string' ? error.context.code : 'request_failed';
        const revision = typeof error.context?.revision === 'number' ? error.context.revision : null;
        return {
            status: error.status,
            code,
            message: error.message,
            retryable: error.context?.retryable === true || error.status === 409,
            revision,
        };
    }
    return {
        status: 0,
        code: 'request_failed',
        message: 'Source request failed',
        retryable: true,
        revision: null,
    };
}

function cancelInFlight(): number {
    requestSeq += 1;
    activeController?.abort();
    activeController = null;
    return requestSeq;
}

export const useSourceStore = create<SourceState>((set, get) => ({
    nodeId: null,
    excerpt: null,
    isLoading: false,
    error: null,
    isStale: false,
    checkoutRoot: '',

    open: async (nodeId: string) => {
        const seq = cancelInFlight();
        const controller = new AbortController();
        activeController = controller;
        const project = projectOf(nodeId);
        const known = project
            ? useImpactStore.getState().projectRevisions[project]
            : undefined;
        set({
            nodeId,
            excerpt: null,
            isLoading: true,
            error: null,
            isStale: false,
        });

        try {
            const excerpt = await api.getSource(nodeId, {
                contextLines: 3,
                expectedRevision: known,
                signal: controller.signal,
            });
            if (seq !== requestSeq || get().nodeId !== nodeId || excerpt.node_id !== nodeId) {
                return;
            }
            const learned = useImpactStore.getState().projectRevisions[excerpt.project];
            if (learned !== undefined && excerpt.revision < learned) {
                set({
                    isLoading: false,
                    excerpt: null,
                    isStale: true,
                    error: {
                        status: 409,
                        code: 'revision_conflict',
                        message: 'Graph updated; source is out of date.',
                        retryable: true,
                        revision: learned,
                    },
                });
                return;
            }
            set({ excerpt, isLoading: false, error: null, isStale: false });
        } catch (error) {
            if (seq !== requestSeq || isAbort(error)) return;
            const failure = failureFrom(error);
            set({
                isLoading: false,
                excerpt: null,
                isStale: failure.status === 409,
                error: failure,
            });
        }
    },

    close: () => {
        cancelInFlight();
        set({
            nodeId: null,
            excerpt: null,
            isLoading: false,
            error: null,
            isStale: false,
        });
    },

    retry: async () => {
        const { nodeId } = get();
        if (nodeId) await get().open(nodeId);
    },

    setCheckoutRoot: (root: string) => {
        set({ checkoutRoot: root });
    },

    handleProjectRevision: (project: string, revision: number) => {
        const { nodeId, excerpt } = get();
        if (!nodeId) return;
        const owning = excerpt?.project ?? projectOf(nodeId);
        if (owning !== project) return;
        if (excerpt && revision <= excerpt.revision) return;
        set({ isStale: true, excerpt: null });
        void get().open(nodeId);
    },
}));

export function resetSourceStore(): void {
    cancelInFlight();
    useSourceStore.setState({
        nodeId: null,
        excerpt: null,
        isLoading: false,
        error: null,
        isStale: false,
        checkoutRoot: '',
    });
}
