import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react';
import { ImpactPanel } from '@/components/ImpactPanel';
import { useImpactStore } from '@/stores/impactStore';
import { useTreeStore, TreeNode } from '@/stores/treeStore';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import { ImpactAnalysisResponse } from '@/types/graph.types';

function makeNode(overrides: Partial<TreeNode> = {}): TreeNode {
    return {
        id: 'impact::repository.py::fetch',
        name: 'fetch',
        type: 'function',
        qualifiedName: 'repository.fetch',
        childCount: 0,
        isExpanded: false,
        depth: 1,
        ...overrides,
    };
}

function makeImpactPayload(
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
        disclaimer:
            'Static reachability over confirmed CALLS, IMPORTS, and INHERITS edges; indicates code that could be affected and never predicts definite runtime breakage.',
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
            {
                id: 'impact::controller.py::handle',
                name: 'handle',
                type: 'function',
                qualified_name: 'controller.handle',
                file_path: 'controller.py',
                line_number: null,
                depth: 2,
                relationship_types: ['CALLS'],
                path: [
                    {
                        source_id: 'impact::controller.py::handle',
                        target_id: 'impact::service.py::run',
                        relationship_type: 'CALLS',
                    },
                    {
                        source_id: 'impact::service.py::run',
                        target_id: 'impact::repository.py::fetch',
                        relationship_type: 'CALLS',
                    },
                ],
                reason: 'Transitively depends on repository.fetch via CALLS -> CALLS (depth 2)',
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
        affected_modules: [
            {
                id: 'impact::service.py',
                name: 'service',
                file_path: 'service.py',
                min_depth: 1,
                impacted_count: 1,
                relationship_types: ['CALLS'],
                reason: 'Contains or represents 1 reachable dependent(s) (min depth 1)',
            },
        ],
        affected_tests: [
            {
                id: 'impact::tests/test_service.py::test_run',
                name: 'test_run',
                type: 'function',
                qualified_name: 'tests.test_service.test_run',
                file_path: 'tests/test_service.py',
                line_number: 4,
                depth: 2,
                relationship_types: ['CALLS'],
                path: [
                    {
                        source_id: 'impact::tests/test_service.py::test_run',
                        target_id: 'impact::service.py::run',
                        relationship_type: 'CALLS',
                    },
                    {
                        source_id: 'impact::service.py::run',
                        target_id: 'impact::repository.py::fetch',
                        relationship_type: 'CALLS',
                    },
                ],
                reason: 'Transitively depends on repository.fetch via CALLS -> CALLS (depth 2)',
                confidence: 'confirmed',
            },
        ],
        total_incoming: 2,
        total_outgoing: 1,
        has_more_incoming: false,
        has_more_outgoing: false,
        limit: 100,
        offset: 0,
        truncated: false,
        summary: {
            direct_incoming: 1,
            indirect_incoming: 1,
            outgoing: 1,
            affected_modules: 1,
            affected_tests: 1,
        },
        limitations: [],
        ...overrides,
    };
}

describe('ImpactPanel', () => {
    beforeEach(() => {
        useImpactStore.getState().clearAnalysis();
        useImpactStore.setState({
            maxDepth: 3,
            relationships: ['CALLS', 'IMPORTS', 'INHERITS'],
            projectRevisions: {},
            removedProjects: new Set<string>(),
        });
        useTreeStore.setState({
            selectedNodeId: null,
            nodeCache: new Map(),
        });
        vi.restoreAllMocks();
    });

    it('guides user when no node or non-analyzable node is selected', () => {
        render(<ImpactPanel />);
        expect(screen.getByText(/Select a function, method, class, or module/i)).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Analyze impact/i })).toBeDisabled();

        const pkg = makeNode({ id: 'p::pkg', name: 'pkg', type: 'package' });
        act(() => {
            useTreeStore.setState({
                selectedNodeId: pkg.id,
                nodeCache: new Map([[pkg.id, pkg]]),
            });
        });
        expect(screen.getByText(/applies to functions, methods, classes, and modules/i)).toBeInTheDocument();
    });

    it('renders separated sections, omits missing line numbers, navigates paths, and clears', async () => {
        const fnNode = makeNode();
        const focusSpy = vi.fn().mockResolvedValue(undefined);
        useTreeStore.setState({
            selectedNodeId: fnNode.id,
            nodeCache: new Map([[fnNode.id, fnNode]]),
            focusNode: focusSpy,
        });
        const getImpactSpy = vi
            .spyOn(api, 'getImpact')
            .mockResolvedValue(makeImpactPayload());

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));

        await waitFor(() => {
            expect(
                screen.getByRole('region', { name: 'Direct Callers / Dependents' }),
            ).toBeInTheDocument();
        });

        expect(
            screen.getByRole('region', { name: 'Indirect Callers / Dependents' }),
        ).toBeInTheDocument();
        expect(
            screen.getByRole('region', { name: 'Outgoing Dependencies' }),
        ).toBeInTheDocument();
        expect(
            screen.getByRole('region', { name: 'Affected Modules' }),
        ).toBeInTheDocument();
        expect(
            screen.getByRole('region', { name: 'Potentially Affected Tests' }),
        ).toBeInTheDocument();
        expect(screen.getByText('Naming heuristic')).toBeInTheDocument();
        expect(screen.getByText('rev 1')).toBeInTheDocument();
        expect(screen.getByText(/never predicts definite runtime breakage/i)).toBeInTheDocument();

        // Missing line_number on controller.py::handle must NOT render ':0' or ':null'
        expect(screen.getByText('controller.py')).toBeInTheDocument();
        expect(screen.queryByText('controller.py:null')).not.toBeInTheDocument();
        expect(screen.queryByText('controller.py:0')).not.toBeInTheDocument();

        // Click a path step to navigate via focusNode
        fireEvent.click(screen.getByRole('button', { name: 'controller.py::handle' }));
        expect(focusSpy).toHaveBeenCalledWith('impact::controller.py::handle');

        // Filter change triggers new analysis with updated depth/relationships
        fireEvent.change(screen.getByLabelText('Depth'), { target: { value: '1' } });
        await waitFor(() => {
            expect(getImpactSpy).toHaveBeenCalledWith(
                fnNode.id,
                expect.objectContaining({ maxDepth: 1 }),
            );
        });

        // Clear resets results
        fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
        expect(
            screen.queryByRole('region', { name: 'Direct Callers / Dependents' }),
        ).not.toBeInTheDocument();
    });

    it('displays empty, truncated, and unavailable retry states', async () => {
        const fnNode = makeNode();
        useTreeStore.setState({
            selectedNodeId: fnNode.id,
            nodeCache: new Map([[fnNode.id, fnNode]]),
        });

        const spy = vi
            .spyOn(api, 'getImpact')
            .mockRejectedValueOnce(new ApiError(503, 'Neo4j unavailable'))
            .mockResolvedValueOnce(
                makeImpactPayload({
                    incoming: [],
                    outgoing: [],
                    affected_modules: [],
                    affected_tests: [],
                    total_incoming: 0,
                    total_outgoing: 0,
                    truncated: true,
                }),
            );

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));

        await waitFor(() => {
            expect(screen.getByRole('alert')).toHaveTextContent(/Neo4j unavailable/i);
        });

        fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
        await waitFor(() => {
            expect(screen.getByText(/Results truncated/i)).toBeInTheDocument();
        });
        expect(screen.getByText(/some dependents may be missing/i)).toBeInTheDocument();
        expect(
            screen.queryByText(/No statically reachable dependents or dependencies found/i),
        ).not.toBeInTheDocument();
        expect(spy).toHaveBeenCalledTimes(2);
    });

    it('distinguishes a partial ownership result from no dependents', () => {
        const empty = {
            incoming: [],
            outgoing: [],
            affected_modules: [],
            affected_tests: [],
            total_incoming: 0,
            total_outgoing: 0,
            summary: {
                direct_incoming: 0,
                indirect_incoming: 0,
                outgoing: 0,
                affected_modules: 0,
                affected_tests: 0,
            },
        };
        useImpactStore.setState({
            analyzedNodeId: 'one::deep.py',
            isLoading: false,
            result: makeImpactPayload({ ...empty, truncated: true }),
        });
        render(<ImpactPanel />);
        expect(screen.getByText(/some dependents may be missing/i)).toBeInTheDocument();
        expect(
            screen.queryByText(/No statically reachable dependents or dependencies found/i),
        ).not.toBeInTheDocument();

        act(() => {
            useImpactStore.setState({
                result: makeImpactPayload({ ...empty, truncated: false }),
            });
        });
        expect(
            screen.getByText(/No statically reachable dependents or dependencies found/i),
        ).toBeInTheDocument();
        expect(screen.queryByText(/some dependents may be missing/i)).not.toBeInTheDocument();
    });

    it('refreshes the mounted panel when the initial response is older than the learned revision', async () => {
        const fnNode = makeNode();
        useTreeStore.setState({
            selectedNodeId: fnNode.id,
            nodeCache: new Map([[fnNode.id, fnNode]]),
        });
        useImpactStore.setState({ projectRevisions: { impact: 1 } });

        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        const getImpactSpy = vi
            .spyOn(api, 'getImpact')
            .mockReturnValueOnce(
                new Promise<ImpactAnalysisResponse>((resolve) => {
                    resolveFirst = resolve;
                }),
            )
            .mockResolvedValueOnce(makeImpactPayload({ revision: 2 }));

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));
        await waitFor(() => {
            expect(getImpactSpy).toHaveBeenCalledTimes(1);
        });

        act(() => {
            useImpactStore.getState().handleProjectRevision('impact', 2);
        });
        await act(async () => {
            resolveFirst(makeImpactPayload({ revision: 1 }));
        });

        await waitFor(() => {
            expect(screen.getByText('rev 2')).toBeInTheDocument();
        });
        expect(screen.queryByText('rev 1')).not.toBeInTheDocument();
        expect(getImpactSpy).toHaveBeenCalledTimes(2);
        expect(useImpactStore.getState().isLoading).toBe(false);
        expect(useImpactStore.getState().isStale).toBe(false);
    });

    it('does not loop when the refresh response is still behind the known revision', async () => {
        const fnNode = makeNode();
        useTreeStore.setState({
            selectedNodeId: fnNode.id,
            nodeCache: new Map([[fnNode.id, fnNode]]),
        });
        useImpactStore.setState({ projectRevisions: { impact: 1 } });

        let resolveFirst!: (value: ImpactAnalysisResponse) => void;
        const getImpactSpy = vi
            .spyOn(api, 'getImpact')
            .mockReturnValueOnce(
                new Promise<ImpactAnalysisResponse>((resolve) => {
                    resolveFirst = resolve;
                }),
            )
            .mockResolvedValueOnce(makeImpactPayload({ revision: 1 }));

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));
        await waitFor(() => {
            expect(getImpactSpy).toHaveBeenCalledTimes(1);
        });

        act(() => {
            useImpactStore.getState().handleProjectRevision('impact', 2);
        });
        await act(async () => {
            resolveFirst(makeImpactPayload({ revision: 1 }));
        });

        await waitFor(() => {
            expect(screen.getByRole('status')).toHaveTextContent(/still out of date/i);
        });
        expect(screen.queryByText('rev 1')).not.toBeInTheDocument();
        expect(getImpactSpy).toHaveBeenCalledTimes(2);
        expect(useImpactStore.getState().isLoading).toBe(false);
        expect(useImpactStore.getState().isStale).toBe(true);
        expect(useImpactStore.getState().projectRevisions.impact).toBe(2);
    });

    it('does not draw a stored CONTAINS edge as a self-loop on the callee', async () => {
        const moduleNode = makeNode({
            id: 'impact::repository.py',
            name: 'repository',
            type: 'module',
            qualifiedName: 'repository',
        });
        useTreeStore.setState({
            selectedNodeId: moduleNode.id,
            nodeCache: new Map([[moduleNode.id, moduleNode]]),
        });
        vi.spyOn(api, 'getImpact').mockResolvedValue(
            makeImpactPayload({
                node: {
                    id: 'impact::repository.py',
                    name: 'repository',
                    type: 'module',
                    qualified_name: 'repository',
                    file_path: 'repository.py',
                    line_number: 1,
                },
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
                            {
                                source_id: 'impact::repository.py',
                                target_id: 'impact::repository.py::fetch',
                                relationship_type: 'CONTAINS',
                            },
                        ],
                        reason: 'Calls repository.fetch (depth 1)',
                        confidence: 'confirmed',
                    },
                ],
                outgoing: [],
                affected_modules: [],
                affected_tests: [],
                total_incoming: 1,
                total_outgoing: 0,
            }),
        );

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));
        const path = await screen.findByRole('group', { name: /service.py::run/ });
        const text = path.getAttribute('aria-label') ?? '';
        expect(text).not.toContain('repository.py::fetch —[CONTAINS]→ repository.py::fetch');
        expect(text).toContain('repository.py —[CONTAINS]→ repository.py::fetch');
        expect(within(path).getByRole('button', { name: 'repository.py' })).toBeInTheDocument();
    });

    it('renders one chain with a reverse ownership arrow', async () => {
        const moduleNode = makeNode({
            id: 'impact::repository.py',
            name: 'repository',
            type: 'module',
            qualifiedName: 'repository',
        });
        const focusSpy = vi.fn().mockResolvedValue(undefined);
        useTreeStore.setState({
            selectedNodeId: moduleNode.id,
            nodeCache: new Map([[moduleNode.id, moduleNode]]),
            focusNode: focusSpy,
        });
        vi.spyOn(api, 'getImpact').mockResolvedValue(
            makeImpactPayload({
                node: {
                    id: 'impact::repository.py',
                    name: 'repository',
                    type: 'module',
                    qualified_name: 'repository',
                    file_path: 'repository.py',
                    line_number: 1,
                },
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
                                traversal: 'forward',
                            },
                            {
                                source_id: 'impact::repository.py',
                                target_id: 'impact::repository.py::fetch',
                                relationship_type: 'CONTAINS',
                                traversal: 'reverse',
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
                                source_id: 'impact::repository.py',
                                target_id: 'impact::repository.py::fetch',
                                relationship_type: 'CONTAINS',
                                traversal: 'forward',
                            },
                            {
                                source_id: 'impact::repository.py::fetch',
                                target_id: 'impact::database.py::read',
                                relationship_type: 'CALLS',
                                traversal: 'forward',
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
            }),
        );

        render(<ImpactPanel />);
        fireEvent.click(screen.getByRole('button', { name: /Analyze impact/i }));

        const incomingName =
            'service.py::run —[CALLS]→ repository.py::fetch ←[CONTAINS]— repository.py';
        const outgoingName =
            'repository.py —[CONTAINS]→ repository.py::fetch —[CALLS]→ database.py::read';
        const incoming = await screen.findByRole('group', { name: incomingName });
        expect(incoming.getAttribute('aria-label')).toBe(incomingName);
        expect(incoming.textContent).not.toContain(
            'repository.py::fetch —[CONTAINS]→ repository.py::fetch',
        );
        const outgoing = screen.getByRole('group', { name: outgoingName });
        expect(outgoing.getAttribute('aria-label')).toBe(outgoingName);

        fireEvent.click(within(incoming).getByRole('button', { name: 'repository.py::fetch' }));
        expect(focusSpy).toHaveBeenCalledWith('impact::repository.py::fetch');
        fireEvent.click(within(incoming).getByRole('button', { name: 'repository.py' }));
        expect(focusSpy).toHaveBeenCalledWith('impact::repository.py');
        fireEvent.click(within(incoming).getByRole('button', { name: 'service.py::run' }));
        expect(focusSpy).toHaveBeenCalledWith('impact::service.py::run');

        fireEvent.click(within(incoming).getByRole('button', { name: 'Path:' }));
        const focused = useImpactStore.getState().focusedEdgePairs;
        expect(focused.has('impact::service.py::run->impact::repository.py::fetch')).toBe(true);
        expect(focused.has('impact::repository.py->impact::repository.py::fetch')).toBe(true);
        expect(focused.has('impact::repository.py::fetch->impact::repository.py::fetch')).toBe(false);
    });
});
