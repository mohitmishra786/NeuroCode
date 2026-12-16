import { describe, it, expect, beforeEach, vi } from 'vitest';
import { useImpactStore } from '@/stores/impactStore';
import { useTreeStore } from '@/stores/treeStore';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import { ImpactAnalysisResponse } from '@/types/graph.types';

function makeResponse(
    overrides: Partial<ImpactAnalysisResponse> = {},
): ImpactAnalysisResponse {
    return {
        node: {
            id: 'impact::repository.py::fetch',
            name: 'fetch',
            type: 'function',
            qualified_name: 'repository.fetch',
            file_path: 'repository.py',
            line_number: 4,
        },
        project: 'impact',
        revision: 1,
        max_depth: 3,
        relationships: ['CALLS', 'IMPORTS', 'INHERITS'],
        semantics: 'static_reachability',
        disclaimer: 'Static reachability over confirmed edges.',
        incoming: [
            {
                id: 'impact::service.py::run',
                name: 'run',
                type: 'function',
                qualified_name: 'service.run',
                file_path: 'service.py',
                line_number: 4,
                depth: 1,
                relationship_types: ['CALLS'],
                path: [
                    {
                        source_id: 'impact::service.py::run',
                        target_id: 'impact::repository.py::fetch',
                        relationship_type: 'CALLS',
                    },
                ],
                reason: 'Calls repository.fetch (depth 1)',
                confidence: 'confirmed',
            },
        ],
        outgoing: [
            {
                id: 'impact::database.py::read',
                name: 'read',
                type: 'function',
                qualified_name: 'database.read',
                file_path: 'database.py',
                line_number: 1,
                depth: 1,
                relationship_types: ['CALLS'],
                path: [
                    {
                        source_id: 'impact::repository.py::fetch',
                        target_id: 'impact::database.py::read',
                        relationship_type: 'CALLS',
                    },
                ],
                reason: 'Called by repository.fetch (depth 1)',
                confidence: 'confirmed',
            },
        ],
        affected_modules: [],
        affected_tests: [],
        total_incoming: 1,
        total_outgoing: 1,
        has_more_incoming: false,
        has_more_outgoing: false,
        limit: 100,
        offset: 0,
        truncated: false,
        summary: {
            direct_incoming: 1,
            indirect_incoming: 0,
            outgoing: 1,
            affected_modules: 0,
            affected_tests: 0,
        },
        limitations: [],
        ...overrides,
    };
}

describe('impactStore', () => {
    beforeEach(() => {
        useImpactStore.getState().clearAnalysis();
        useImpactStore.setState({
            maxDepth: 3,
            relationships: ['CALLS', 'IMPORTS', 'INHERITS'],
            projectRevisions: {},
            removedProjects: new Set<string>(),
        });
        vi.restoreAllMocks();
    });

    it('analyzes impact and populates graph highlight sets', async () => {
        const resp = makeResponse();
        vi.spyOn(api, 'getImpact').mockResolvedValue(resp);

        await useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');

        const state = useImpactStore.getState();
        expect(state.result).toEqual(resp);
        expect(state.isLoading).toBe(false);
        expect(state.highlightedNodeIds.has('impact::repository.py::fetch')).toBe(true);
        expect(state.highlightedNodeIds.has('impact::service.py::run')).toBe(true);
        expect(state.highlightedNodeIds.has('impact::database.py::read')).toBe(true);
        expect(
            state.highlightedEdgePairs.has(
                'impact::service.py::run->impact::repository.py::fetch',
            ),
        ).toBe(true);
    });

    it('discards stale response when selection or filter changes in flight', async () => {
        let resolveFirst!: (val: ImpactAnalysisResponse) => void;
        let resolveSecond!: (val: ImpactAnalysisResponse) => void;
        const firstPromise = new Promise<ImpactAnalysisResponse>((res) => {
            resolveFirst = res;
        });
        const secondPromise = new Promise<ImpactAnalysisResponse>((res) => {
            resolveSecond = res;
        });

        const spy = vi
            .spyOn(api, 'getImpact')
            .mockReturnValueOnce(firstPromise)
            .mockReturnValueOnce(secondPromise);

        const p1 = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        // Filter change cancels/supersedes first request and starts a second request
        useImpactStore.getState().setMaxDepth(2);
        expect(spy).toHaveBeenCalledTimes(2);

        // Resolve second request first, then stale first request arrives later
        resolveSecond(makeResponse({ max_depth: 2 }));
        await new Promise((r) => setTimeout(r, 0));

        resolveFirst(makeResponse({ max_depth: 3 }));
        await p1;

        expect(useImpactStore.getState().result?.max_depth).toBe(2);

        // Now start another request and change tree selection while in flight
        let resolveThird!: (val: ImpactAnalysisResponse) => void;
        spy.mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((res) => {
                resolveThird = res;
            }),
        );
        const p3 = useImpactStore.getState().analyzeImpact('impact::service.py::run');
        useImpactStore.getState().onSelectionChanged('impact::other.py::fn');
        expect(useImpactStore.getState().isLoading).toBe(false);

        resolveThird(
            makeResponse({
                node: {
                    id: 'impact::service.py::run',
                    name: 'run',
                    type: 'function',
                },
            }),
        );
        await p3;
        expect(useImpactStore.getState().result?.node.id).toBe(
            'impact::repository.py::fetch',
        );
    });

    it('invalidates only when the analyzed project advances revision (including reconnect)', async () => {
        vi.spyOn(api, 'getImpact').mockResolvedValue(makeResponse({ revision: 1 }));
        await useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');

        // Another project updates -> must NOT erase valid results for "impact"
        useImpactStore.getState().handleProjectRevision('other_proj', 5);
        expect(useImpactStore.getState().result).not.toBeNull();
        expect(useImpactStore.getState().isStale).toBe(false);

        // Same project updates -> invalidates active result
        useImpactStore.getState().handleProjectRevision('impact', 2);
        expect(useImpactStore.getState().result).toBeNull();
        expect(useImpactStore.getState().isStale).toBe(true);
        expect(useImpactStore.getState().staleRevision).toBe(2);
        expect(useImpactStore.getState().highlightedNodeIds.size).toBe(0);

        // Re-analyze at revision 2, then test reconnect sync
        vi.spyOn(api, 'getImpact').mockResolvedValue(makeResponse({ revision: 2 }));
        await useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        expect(useImpactStore.getState().result?.revision).toBe(2);

        // Reconnect where only other_proj changed -> keeps impact rev 2 intact
        useImpactStore.getState().syncProjectRevisions({ impact: 2, other_proj: 9 });
        expect(useImpactStore.getState().result?.revision).toBe(2);
        expect(useImpactStore.getState().isStale).toBe(false);

        // Reconnect where impact missed rev 3 -> invalidates
        useImpactStore.getState().syncProjectRevisions({ impact: 3, other_proj: 9 });
        expect(useImpactStore.getState().result).toBeNull();
        expect(useImpactStore.getState().isStale).toBe(true);
        expect(useImpactStore.getState().staleRevision).toBe(3);
    });

    it('classifies unavailable / not_found errors and supports path navigation', async () => {
        vi.spyOn(api, 'getImpact').mockRejectedValueOnce(new ApiError(503, 'DB down'));
        await useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        expect(useImpactStore.getState().error?.kind).toBe('unavailable');

        const focusSpy = vi.fn().mockResolvedValue(undefined);
        useTreeStore.setState({ focusNode: focusSpy });
        const item = makeResponse().incoming[0];
        await useImpactStore.getState().navigateToPathNode(item.id, item);
        expect(focusSpy).toHaveBeenCalledWith('impact::service.py::run');
        expect(useImpactStore.getState().activePathItemId).toBe('impact::service.py::run');

        useImpactStore.getState().clearAnalysis();
        expect(useImpactStore.getState().analyzedNodeId).toBeNull();
        expect(useImpactStore.getState().activePathItemId).toBeNull();
    });

    it('does not display a revision older than one learned during the initial request', async () => {
        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveFirst = resolve;
            }),
        );
        useImpactStore.setState({ result: null, projectRevisions: { impact: 1 } });

        const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().handleProjectRevision('impact', 2);
        resolveFirst(makeResponse({ revision: 1 }));
        await pending;

        const state = useImpactStore.getState();
        expect(state.result?.revision === 1 && state.isStale === false).toBe(false);
        expect(state.isStale === false && state.highlightedNodeIds.size > 0).toBe(false);
        expect(state.isLoading).toBe(false);
        expect(state.projectRevisions.impact).toBe(2);
    });

    it('rejects a stale initial response after reconnect sync', async () => {
        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveFirst = resolve;
            }),
        );
        useImpactStore.setState({ result: null, projectRevisions: { impact: 1 } });

        const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().syncProjectRevisions({ impact: 2 });
        resolveFirst(makeResponse({ revision: 1 }));
        await pending;

        const state = useImpactStore.getState();
        expect(state.result?.revision === 1 && state.isStale === false).toBe(false);
        expect(state.highlightedNodeIds.size).toBe(0);
        expect(state.projectRevisions.impact).toBe(2);
        expect(state.isLoading).toBe(false);
    });

    it('keeps the newest of two revision events and ignores an older response', async () => {
        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveFirst = resolve;
            }),
        );
        useImpactStore.setState({ result: null, projectRevisions: { impact: 1 } });

        const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().handleProjectRevision('impact', 2);
        useImpactStore.getState().handleProjectRevision('impact', 4);
        useImpactStore.getState().handleProjectRevision('impact', 3);
        resolveFirst(makeResponse({ revision: 1 }));
        await pending;

        const state = useImpactStore.getState();
        expect(state.projectRevisions.impact).toBe(4);
        expect(state.result?.revision === 1 && state.isStale === false).toBe(false);
        expect(state.highlightedNodeIds.size).toBe(0);
        expect(state.isLoading).toBe(false);
    });

    it('keeps an unrelated project update from discarding the in-flight analysis', async () => {
        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveFirst = resolve;
            }),
        );
        useImpactStore.setState({ result: null, projectRevisions: { impact: 1 } });

        const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().handleProjectRevision('other', 9);
        resolveFirst(makeResponse({ revision: 1 }));
        await pending;

        const state = useImpactStore.getState();
        expect(state.result?.revision).toBe(1);
        expect(state.isStale).toBe(false);
        expect(state.highlightedNodeIds.has('impact::service.py::run')).toBe(true);
        expect(state.projectRevisions.other).toBe(9);
        expect(state.projectRevisions.impact).toBe(1);
    });

    it('does not let a late response replace the project switched to in flight', async () => {
        let resolveImpact!: (value: ImpactAnalysisResponse) => void;
        let resolveOther!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact')
            .mockReturnValueOnce(
                new Promise<ImpactAnalysisResponse>((resolve) => {
                    resolveImpact = resolve;
                }),
            )
            .mockReturnValueOnce(
                new Promise<ImpactAnalysisResponse>((resolve) => {
                    resolveOther = resolve;
                }),
            );

        const first = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        const second = useImpactStore.getState().analyzeImpact('other::mod.py::fn');
        resolveImpact(makeResponse({ revision: 1 }));
        await first;
        expect(useImpactStore.getState().analyzedNodeId).toBe('other::mod.py::fn');
        expect(useImpactStore.getState().result?.project).not.toBe('impact');

        resolveOther(
            makeResponse({
                revision: 3,
                project: 'other',
                node: {
                    id: 'other::mod.py::fn',
                    name: 'fn',
                    type: 'function',
                    qualified_name: 'mod.fn',
                    file_path: 'mod.py',
                    line_number: 1,
                },
                incoming: [],
                outgoing: [],
            }),
        );
        await second;
        expect(useImpactStore.getState().result?.project).toBe('other');
        expect(useImpactStore.getState().result?.revision).toBe(3);
        expect(useImpactStore.getState().isLoading).toBe(false);
    });

    it('does not resurrect results cleared while the request is in flight', async () => {
        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveFirst = resolve;
            }),
        );
        const pending = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().clearAnalysis();
        resolveFirst(makeResponse({ revision: 4 }));
        await pending;

        const state = useImpactStore.getState();
        expect(state.result).toBeNull();
        expect(state.analyzedNodeId).toBeNull();
        expect(state.highlightedNodeIds.size).toBe(0);
        expect(state.isLoading).toBe(false);
        expect(state.isStale).toBe(false);
    });

    it('removes a project without treating that as an out-of-order revision', async () => {
        vi.spyOn(api, 'getImpact').mockResolvedValue(makeResponse({ revision: 2 }));
        useImpactStore.setState({ projectRevisions: { impact: 2, other: 4 } });
        await useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        expect(useImpactStore.getState().result?.revision).toBe(2);

        useImpactStore.getState().handleProjectRevision('impact', 1);
        expect(useImpactStore.getState().projectRevisions.impact).toBe(2);
        expect(useImpactStore.getState().result?.revision).toBe(2);

        useImpactStore.getState().syncProjectRevisions({ other: 4 });
        expect(useImpactStore.getState().projectRevisions.impact).toBeUndefined();
        expect(useImpactStore.getState().projectRevisions.other).toBe(4);
        expect(useImpactStore.getState().result).toBeNull();
        expect(useImpactStore.getState().highlightedNodeIds.size).toBe(0);
        expect(useImpactStore.getState().isLoading).toBe(false);

        let resolveLate!: (value: ImpactAnalysisResponse) => void;
        vi.spyOn(api, 'getImpact').mockReturnValueOnce(
            new Promise<ImpactAnalysisResponse>((resolve) => {
                resolveLate = resolve;
            }),
        );
        const late = useImpactStore.getState().analyzeImpact('impact::repository.py::fetch');
        useImpactStore.getState().syncProjectRevisions({ other: 4 });
        resolveLate(makeResponse({ revision: 2 }));
        await late;
        expect(useImpactStore.getState().result).toBeNull();
        expect(useImpactStore.getState().projectRevisions.impact).toBeUndefined();
        expect(useImpactStore.getState().highlightedNodeIds.size).toBe(0);

        useImpactStore.getState().syncProjectRevisions({ impact: 5, other: 4 });
        expect(useImpactStore.getState().projectRevisions.impact).toBe(5);
        expect(useImpactStore.getState().result).toBeNull();
    });
});
