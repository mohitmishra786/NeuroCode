import { describe, it, expect, beforeEach, vi } from 'vitest';
import { useGitCompareStore, resetGitCompareStore } from '@/stores/gitCompareStore';
import { useSourceStore, resetSourceStore } from '@/stores/sourceStore';
import { useTreeStore } from '@/stores/treeStore';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import type {
    GitCompareResponse,
    GitRefsResponse,
    GitSourceExcerpt,
} from '@/types/graph.types';

function makeRefs(overrides: Partial<GitRefsResponse> = {}): GitRefsResponse {
    return {
        project: 'cmp',
        is_git_repo: true,
        live_revision: 3,
        head_commit_sha: 'b'.repeat(40),
        current_branch: 'feature/change-impact',
        detached_head: false,
        branches: [
            { name: 'main', commit_sha: 'a'.repeat(40), is_current: false },
            { name: 'feature/change-impact', commit_sha: 'b'.repeat(40), is_current: true },
        ],
        ...overrides,
    };
}

function makeCompareResponse(overrides: Partial<GitCompareResponse> = {}): GitCompareResponse {
    return {
        comparison_id: 'cmp-123',
        expires_in_seconds: 600,
        project: 'cmp',
        mode: 'branches',
        live_revision: 3,
        base: {
            requested: 'main',
            resolved: 'a'.repeat(40),
            kind: 'branch',
            commit_sha: 'a'.repeat(40),
            file_count: 14,
            total_bytes: 1200,
            skipped_symlinks: 0,
            skipped_submodules: 0,
        },
        target: {
            requested: 'feature/change-impact',
            resolved: 'b'.repeat(40),
            kind: 'branch',
            commit_sha: 'b'.repeat(40),
            file_count: 14,
            total_bytes: 1250,
            skipped_symlinks: 0,
            skipped_submodules: 0,
        },
        max_depth: 3,
        relationships: ['CALLS', 'IMPORTS', 'INHERITS'],
        semantics: 'static_reachability',
        detection_method: 'naming_heuristic',
        heuristic_rule: 'Matches test_*.py',
        disclaimer: 'Static reachability; never predicts definite runtime breakage.',
        limitations: [],
        parent_change_policy: 'Container fingerprints include child edits.',
        limits: {
            max_files: 5000,
            max_file_bytes: 1048576,
            max_total_bytes: 52428800,
            timeout_seconds: 30,
            max_cached_comparisons: 16,
            ttl_seconds: 600,
            page_limit_max: 2000,
        },
        summary: {
            symbols_added: 1,
            symbols_removed: 1,
            symbols_modified: 1,
            symbols_moved: 1,
            symbols_renamed: 1,
            symbols_location_changed: 0,
            edges_added: 1,
            edges_removed: 1,
            edges_modified: 0,
            unresolved_became_unresolved: 0,
            unresolved_newly_resolved: 0,
            unresolved_added_unresolved: 0,
            unresolved_removed_unresolved: 0,
            rename_ambiguous_count: 0,
            impacted_base_count: 2,
            impacted_target_count: 2,
            affected_tests_base_count: 1,
            affected_tests_target_count: 1,
            impact_partial_base: false,
            impact_partial_target: false,
            partial: false,
        },
        symbol_changes: [
            {
                change_type: 'removed',
                kind: 'function',
                id: 'cmp::core/legacy.py::legacy_helper',
                before_id: 'cmp::core/legacy.py::legacy_helper',
                after_id: null,
                name: 'legacy_helper',
                before_name: 'legacy_helper',
                after_name: null,
                before_path: 'core/legacy.py',
                after_path: null,
                before_location: { start_line: 1, end_line: 2, start_byte: 0, end_byte: 45 },
                after_location: null,
                content_changed: true,
                path_changed: false,
                side_availability: 'base',
            },
            {
                change_type: 'modified',
                kind: 'function',
                id: 'cmp::app/service.py::run',
                before_id: 'cmp::app/service.py::run',
                after_id: 'cmp::app/service.py::run',
                name: 'run',
                before_name: 'run',
                after_name: 'run',
                before_path: 'app/service.py',
                after_path: 'app/service.py',
                before_location: { start_line: 4, end_line: 5, start_byte: 30, end_byte: 80 },
                after_location: { start_line: 4, end_line: 5, start_byte: 30, end_byte: 84 },
                content_changed: true,
                path_changed: false,
                side_availability: 'both',
            },
        ],
        relationship_changes: [],
        unresolved_changes: [],
        impact_results: [],
        total_symbol_changes: 2,
        total_relationship_changes: 0,
        total_unresolved_changes: 0,
        total_impact_results: 0,
        has_more_symbols: false,
        has_more_relationships: false,
        has_more_unresolved: false,
        has_more_impact: false,
        has_more_impact_evidence: false,
        limit: 100,
        offset: 0,
        evidence_limit: 100,
        evidence_offset: 0,
        truncated: false,
        partial: false,
        ...overrides,
    };
}

function makeGitSource(overrides: Partial<GitSourceExcerpt> = {}): GitSourceExcerpt {
    return {
        comparison_id: 'cmp-123',
        project: 'cmp',
        side: 'target',
        snapshot_id: 'b'.repeat(40),
        node_id: 'cmp::app/service.py::run',
        relative_path: 'app/service.py',
        language: 'python',
        content_hash: 'h'.repeat(64),
        definition: {
            start_line: 4,
            start_column: 0,
            end_line: 5,
            end_column: 28,
            start_byte: 0,
            end_byte: 48,
        },
        excerpt: {
            start_line: 4,
            start_column: 0,
            end_line: 5,
            end_column: 28,
            start_byte: 0,
            end_byte: 48,
        },
        text: 'def run(item_id: int) -> str:\n    return fetch(item_id + 1)',
        selection_start: 0,
        selection_end: 48,
        ...overrides,
    };
}

describe('gitCompareStore', () => {
    beforeEach(() => {
        resetGitCompareStore();
        resetSourceStore();
        useTreeStore.setState({
            nodes: [],
            edges: [],
            selectedNodeId: null,
            searchQuery: '',
            expandedIds: new Set(),
        });
        vi.restoreAllMocks();
    });

    it('drops late comparison results after rapid selector changes', async () => {
        let resolveFirst!: (val: GitCompareResponse) => void;
        let resolveSecond!: (val: GitCompareResponse) => void;
        const signals: Array<AbortSignal | undefined> = [];

        vi.spyOn(api, 'compareGit')
            .mockImplementationOnce(
                (_req, signal) =>
                    new Promise<GitCompareResponse>((resolve) => {
                        signals.push(signal);
                        resolveFirst = resolve;
                    }),
            )
            .mockImplementationOnce(
                (_req, signal) =>
                    new Promise<GitCompareResponse>((resolve) => {
                        signals.push(signal);
                        resolveSecond = resolve;
                    }),
            );

        useGitCompareStore.setState({
            selectedProject: 'cmp',
            refs: makeRefs(),
            mode: 'branches',
            baseSelector: 'main',
            targetSelector: 'feature/a',
        });

        const p1 = useGitCompareStore.getState().runComparison();
        expect(signals[0]?.aborted).toBe(false);

        // User rapidly switches selector before first response finishes
        useGitCompareStore.getState().setTargetSelector('feature/change-impact');
        expect(signals[0]?.aborted).toBe(true);

        const p2 = useGitCompareStore.getState().runComparison();

        // First (stale) response resolves first — even if mock bypassed abort, it must be ignored
        resolveFirst(
            makeCompareResponse({
                comparison_id: 'stale-cmp',
                target: {
                    requested: 'feature/a',
                    resolved: 'c'.repeat(40),
                    kind: 'branch',
                    commit_sha: 'c'.repeat(40),
                    file_count: 1,
                    total_bytes: 10,
                    skipped_symlinks: 0,
                    skipped_submodules: 0,
                },
            }),
        );
        await p1;
        expect(useGitCompareStore.getState().result).toBeNull();

        resolveSecond(makeCompareResponse({ comparison_id: 'fresh-cmp' }));
        await p2;
        expect(useGitCompareStore.getState().result?.comparison_id).toBe('fresh-cmp');
    });

    it('drops delayed base source response after switching to target side', async () => {
        let resolveBase!: (val: GitSourceExcerpt) => void;
        let resolveTarget!: (val: GitSourceExcerpt) => void;
        const signals: Array<AbortSignal | undefined> = [];

        vi.spyOn(api, 'getGitSource')
            .mockImplementationOnce(
                (_req, signal) =>
                    new Promise<GitSourceExcerpt>((resolve) => {
                        signals.push(signal);
                        resolveBase = resolve;
                    }),
            )
            .mockImplementationOnce(
                (_req, signal) =>
                    new Promise<GitSourceExcerpt>((resolve) => {
                        signals.push(signal);
                        resolveTarget = resolve;
                    }),
            );

        useGitCompareStore.setState({
            selectedProject: 'cmp',
            result: makeCompareResponse(),
        });

        const basePromise = useGitCompareStore.getState().openBoundSource({
            side: 'base',
            baseNodeId: 'cmp::app/service.py::run',
            targetNodeId: 'cmp::app/service.py::run',
            canSwitchSide: true,
        });
        expect(signals[0]?.aborted).toBe(false);

        const targetPromise = useSourceStore.getState().switchGitSide('target');
        expect(signals[0]?.aborted).toBe(true);

        // Delayed base response settles AFTER switching to target -> must be dropped!
        resolveBase(
            makeGitSource({
                side: 'base',
                snapshot_id: 'a'.repeat(40),
                text: 'def run(item_id: int) -> str:\n    return fetch(item_id)',
            }),
        );
        await basePromise;
        expect(useSourceStore.getState().gitTarget?.side).toBe('target');
        expect(useSourceStore.getState().gitExcerpt).toBeNull();

        const targetExcerpt = makeGitSource({ side: 'target' });
        resolveTarget(targetExcerpt);
        await targetPromise;
        expect(useSourceStore.getState().gitExcerpt?.side).toBe('target');
        expect(useSourceStore.getState().gitExcerpt?.text).toContain('item_id + 1');
    });

    it('keeps committed comparisons pinned and invalidates working_tree on edits or digest mismatch', async () => {
        // Committed comparison stays pinned across handleProjectRevision
        useGitCompareStore.setState({
            selectedProject: 'cmp',
            result: makeCompareResponse({ mode: 'branches' }),
        });
        useGitCompareStore.getState().handleProjectRevision('cmp', 10);
        expect(useGitCompareStore.getState().isWorkingTreeStale).toBe(false);

        // Working tree comparison invalidates on live revision change
        useGitCompareStore.setState({
            result: makeCompareResponse({
                mode: 'working_tree',
                target: {
                    requested: 'WORKING_TREE',
                    resolved: 'd'.repeat(64),
                    kind: 'working_tree',
                    commit_sha: null,
                    working_tree_digest: 'd'.repeat(64),
                    file_count: 14,
                    total_bytes: 1200,
                    skipped_symlinks: 0,
                    skipped_submodules: 0,
                },
            }),
            isWorkingTreeStale: false,
        });
        useGitCompareStore.getState().handleProjectRevision('cmp', 11);
        expect(useGitCompareStore.getState().isWorkingTreeStale).toBe(true);

        // Even without a WebSocket event, verifyWorkingTreeFreshness detects 409 digest drift
        useGitCompareStore.setState({ isWorkingTreeStale: false, staleMessage: null });
        vi.spyOn(api, 'compareGit').mockRejectedValueOnce(
            new ApiError(409, 'Working tree changed since this comparison ran', {
                code: 'working_tree_changed',
                retryable: true,
            }),
        );
        const ok = await useGitCompareStore.getState().verifyWorkingTreeFreshness();
        expect(ok).toBe(false);
        expect(useGitCompareStore.getState().isWorkingTreeStale).toBe(true);
    });

    it('preserves treeStore state and never inserts deleted historical nodes', async () => {
        useTreeStore.setState({
            selectedNodeId: 'cmp::app/controller.py::handle',
            searchQuery: 'handle',
            expandedIds: new Set(['cmp::app', 'cmp::app/controller.py']),
        });
        vi.spyOn(api, 'getGitSource').mockResolvedValueOnce(
            makeGitSource({
                side: 'base',
                node_id: 'cmp::core/legacy.py::legacy_helper',
                relative_path: 'core/legacy.py',
                text: 'def legacy_helper(x: int) -> int:\n    return x + 1',
            }),
        );

        useGitCompareStore.setState({
            selectedProject: 'cmp',
            result: makeCompareResponse(),
        });

        await useGitCompareStore.getState().openBoundSource({
            side: 'base',
            baseNodeId: 'cmp::core/legacy.py::legacy_helper',
            targetNodeId: null,
            canSwitchSide: false,
        });

        const tree = useTreeStore.getState();
        expect(tree.selectedNodeId).toBe('cmp::app/controller.py::handle');
        expect(tree.searchQuery).toBe('handle');
        expect(Array.from(tree.expandedIds)).toEqual(['cmp::app', 'cmp::app/controller.py']);
        expect(tree.nodes.some((n) => n.id.includes('legacy_helper'))).toBe(false);
    });
});
