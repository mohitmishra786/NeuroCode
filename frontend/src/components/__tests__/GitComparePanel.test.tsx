import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { GitComparePanel } from '@/components/GitComparePanel';
import { SourcePanel } from '@/components/SourcePanel';
import { useGitCompareStore, resetGitCompareStore } from '@/stores/gitCompareStore';
import { resetSourceStore } from '@/stores/sourceStore';
import { api } from '@/services/api';
import type { GitCompareResponse, GitRefsResponse, GitSourceExcerpt } from '@/types/graph.types';

function makeRefs(): GitRefsResponse {
    return {
        project: 'cmp',
        is_git_repo: true,
        live_revision: 4,
        head_commit_sha: 'b'.repeat(40),
        current_branch: 'feature/change-impact',
        detached_head: false,
        branches: [
            { name: 'main', commit_sha: 'a'.repeat(40), is_current: false },
            { name: 'feature/change-impact', commit_sha: 'b'.repeat(40), is_current: true },
        ],
    };
}

function makeCompare(overrides: Partial<GitCompareResponse> = {}): GitCompareResponse {
    return {
        comparison_id: 'cmp-ui-1',
        expires_in_seconds: 600,
        project: 'cmp',
        mode: 'merge_base',
        live_revision: 4,
        base: {
            requested: 'main',
            resolved: 'a'.repeat(40),
            kind: 'merge_base',
            commit_sha: 'a'.repeat(40),
            file_count: 14,
            total_bytes: 1200,
            skipped_symlinks: 0,
            skipped_submodules: 0,
        },
        target: {
            requested: 'feature/change-impact',
            resolved: 'b'.repeat(40),
            kind: 'commit',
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
            symbols_added: 0,
            symbols_removed: 1,
            symbols_modified: 1,
            symbols_moved: 1,
            symbols_renamed: 0,
            symbols_location_changed: 0,
            edges_added: 1,
            edges_removed: 0,
            edges_modified: 0,
            unresolved_became_unresolved: 0,
            unresolved_newly_resolved: 0,
            unresolved_added_unresolved: 0,
            unresolved_removed_unresolved: 0,
            rename_ambiguous_count: 0,
            impacted_base_count: 1,
            impacted_target_count: 1,
            affected_tests_base_count: 1,
            affected_tests_target_count: 0,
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
                change_type: 'moved',
                kind: 'function',
                id: 'cmp::app/relocated.py::keep_me',
                before_id: 'cmp::app/movable.py::keep_me',
                after_id: 'cmp::app/relocated.py::keep_me',
                name: 'keep_me',
                before_name: 'keep_me',
                after_name: 'keep_me',
                before_path: 'app/movable.py',
                after_path: 'app/relocated.py',
                before_location: { start_line: 1, end_line: 2, start_byte: 0, end_byte: 42 },
                after_location: { start_line: 1, end_line: 2, start_byte: 0, end_byte: 42 },
                content_changed: false,
                path_changed: true,
                match_evidence: 'Moved with module app/movable.py -> app/relocated.py',
                side_availability: 'both',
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
        relationship_changes: [
            {
                change_type: 'added',
                relationship_type: 'CALLS',
                source_id: 'cmp::app/repository.py::fetch',
                target_id: 'cmp::core/legacy.py::target_b',
                after_source_id: 'cmp::app/repository.py::fetch',
                after_target_id: 'cmp::core/legacy.py::target_b',
                unchanged_caller_resolution_changed: false,
                side_availability: 'target',
            },
        ],
        unresolved_changes: [],
        impact_results: [
            {
                subject_id: 'cmp::core/legacy.py::legacy_helper',
                change_type: 'removed',
                side: 'base',
                total_incoming: 1,
                total_outgoing: 0,
                total_affected_tests: 1,
                has_more_incoming: false,
                has_more_outgoing: false,
                has_more_affected_tests: false,
                truncated: true,
                partial: true,
                incoming: [
                    {
                        side: 'base',
                        id: 'cmp::app/legacy_client.py::call_legacy',
                        name: 'call_legacy',
                        type: 'function',
                        depth: 1,
                        relationship_types: ['CALLS'],
                        path: [
                            {
                                source_id: 'cmp::app/legacy_client.py::call_legacy',
                                target_id: 'cmp::core/legacy.py::legacy_helper',
                                relationship_type: 'CALLS',
                                traversal: 'forward',
                            },
                        ],
                        reason: 'Calls legacy_helper (depth 1)',
                        confidence: 'confirmed',
                    },
                ],
                outgoing: [],
                affected_tests: [
                    {
                        side: 'base',
                        id: 'cmp::tests/test_flow.py::test_legacy_flow',
                        name: 'test_legacy_flow',
                        type: 'function',
                        depth: 2,
                        relationship_types: ['CALLS'],
                        path: [],
                        reason: 'Transitively depends on legacy_helper (depth 2)',
                        confidence: 'confirmed',
                    },
                ],
            },
        ],
        total_symbol_changes: 3,
        total_relationship_changes: 1,
        total_unresolved_changes: 0,
        total_impact_results: 1,
        has_more_symbols: false,
        has_more_relationships: false,
        has_more_unresolved: false,
        has_more_impact: false,
        has_more_impact_evidence: false,
        limit: 100,
        offset: 0,
        evidence_limit: 100,
        evidence_offset: 0,
        truncated: true,
        partial: true,
        ...overrides,
    };
}

describe('GitComparePanel', () => {
    beforeEach(() => {
        resetGitCompareStore();
        resetSourceStore();
        vi.restoreAllMocks();
    });

    it('renders direction, totals, filters, side-labeled impact, and opens bound source with side switcher', async () => {
        useGitCompareStore.setState({
            isOpen: true,
            projects: [{ id: 'cmp', name: 'cmp', root_path: '/tmp/cmp' }],
            selectedProject: 'cmp',
            refs: makeRefs(),
            mode: 'merge_base',
            baseSelector: 'main',
            targetSelector: 'feature/change-impact',
            result: makeCompare(),
        });

        const baseExcerpt: GitSourceExcerpt = {
            comparison_id: 'cmp-ui-1',
            project: 'cmp',
            side: 'base',
            snapshot_id: 'a'.repeat(40),
            node_id: 'cmp::app/service.py::run',
            relative_path: 'app/service.py',
            language: 'python',
            content_hash: 'h1'.repeat(32),
            definition: {
                start_line: 4,
                start_column: 0,
                end_line: 5,
                end_column: 24,
                start_byte: 0,
                end_byte: 44,
            },
            excerpt: {
                start_line: 4,
                start_column: 0,
                end_line: 5,
                end_column: 24,
                start_byte: 0,
                end_byte: 44,
            },
            text: 'def run(item_id: int) -> str:\n    return fetch(item_id)',
            selection_start: 0,
            selection_end: 44,
        };
        const targetExcerpt: GitSourceExcerpt = {
            ...baseExcerpt,
            side: 'target',
            snapshot_id: 'b'.repeat(40),
            text: 'def run(item_id: int) -> str:\n    return fetch(item_id + 1)',
        };
        vi.spyOn(api, 'getGitSource')
            .mockResolvedValueOnce(baseExcerpt)
            .mockResolvedValueOnce(targetExcerpt);

        render(
            <>
                <GitComparePanel />
                <SourcePanel />
            </>,
        );

        expect(screen.getByText(/Direction:/)).toBeInTheDocument();
        expect(screen.getByText(/aaaaaaaa/)).toBeInTheDocument();
        expect(screen.getByText(/bbbbbbbb/)).toBeInTheDocument();
        expect(screen.getByText(/Traversal bounds reached/)).toBeInTheDocument();
        expect(screen.getByText(/app\/movable\.py:1 → app\/relocated\.py:1/)).toBeInTheDocument();
        expect(screen.getByText('Base Graph')).toBeInTheDocument();
        expect(screen.getByText(/never predicts definite runtime breakage/)).toBeInTheDocument();

        // Filter by Removed
        fireEvent.change(screen.getByLabelText('Filter by change type'), {
            target: { value: 'removed' },
        });
        expect(screen.getByText('legacy_helper')).toBeInTheDocument();
        expect(screen.queryByText('keep_me')).not.toBeInTheDocument();

        // Reset filter and open Base source on modified `run`
        fireEvent.change(screen.getByLabelText('Filter by change type'), {
            target: { value: 'all' },
        });
        const viewBaseButtons = screen.getAllByRole('button', { name: 'View Base' });
        fireEvent.click(viewBaseButtons[2]);

        await waitFor(() => {
            expect(screen.getByText('Comparison Source')).toBeInTheDocument();
            expect(screen.getByText('Side: Base')).toBeInTheDocument();
        });

        // Switch from Base to Target inside SourcePanel
        fireEvent.click(screen.getByRole('button', { name: 'Target' }));
        await waitFor(() => {
            expect(screen.getByText('Side: Target')).toBeInTheDocument();
            expect(
                screen.getByRole('group', { name: 'Source excerpt' }),
            ).toHaveTextContent('item_id + 1');
        });
    });

    it('distinguishes empty diff, unavailable Git, and stale working tree states', () => {
        // 1. Unavailable Git
        useGitCompareStore.setState({
            isOpen: true,
            projects: [{ id: 'plain', name: 'plain', root_path: '/tmp/plain' }],
            selectedProject: 'plain',
            refsError: {
                status: 422,
                code: 'not_git_repository',
                message: 'Selected project is not inside a Git repository.',
                retryable: false,
                kind: 'unavailable_git',
            },
        });
        const { rerender } = render(<GitComparePanel />);
        expect(screen.getByRole('alert')).toHaveTextContent(
            'Selected project is not inside a Git repository.',
        );

        // 2. Empty diff
        useGitCompareStore.setState({
            refsError: null,
            refs: makeRefs(),
            result: makeCompare({
                summary: {
                    symbols_added: 0,
                    symbols_removed: 0,
                    symbols_modified: 0,
                    symbols_moved: 0,
                    symbols_renamed: 0,
                    symbols_location_changed: 0,
                    edges_added: 0,
                    edges_removed: 0,
                    edges_modified: 0,
                    unresolved_became_unresolved: 0,
                    unresolved_newly_resolved: 0,
                    unresolved_added_unresolved: 0,
                    unresolved_removed_unresolved: 0,
                    rename_ambiguous_count: 0,
                    impacted_base_count: 0,
                    impacted_target_count: 0,
                    affected_tests_base_count: 0,
                    affected_tests_target_count: 0,
                    impact_partial_base: false,
                    impact_partial_target: false,
                    partial: false,
                },
                symbol_changes: [],
                relationship_changes: [],
                impact_results: [],
                truncated: false,
                partial: false,
            }),
        });
        rerender(<GitComparePanel />);
        expect(
            screen.getByText('No structural or dependency changes found between these endpoints.'),
        ).toBeInTheDocument();

        // 3. Stale working tree banner with refresh button
        useGitCompareStore.setState({
            isWorkingTreeStale: true,
            staleMessage: 'Working tree changed since this comparison ran.',
        });
        rerender(<GitComparePanel />);
        expect(
            screen.getByText('Working tree changed since this comparison ran.'),
        ).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Refresh comparison' })).toBeInTheDocument();
    });

    it('pages high-degree impact evidence beyond 100 callers and opens source for caller 125', async () => {
        const makeCallerItem = (j: number) => ({
            side: 'base' as const,
            id: `cmp::test_core.py::test_${String(j).padStart(3, '0')}`,
            name: `test_${String(j).padStart(3, '0')}`,
            type: 'function' as const,
            depth: 1,
            relationship_types: ['CALLS'],
            path: [
                {
                    source_id: `cmp::test_core.py::test_${String(j).padStart(3, '0')}`,
                    target_id: 'cmp::test_core.py::core',
                    relationship_type: 'CALLS',
                    traversal: 'forward' as const,
                },
            ],
            reason: 'Calls core (depth 1)',
            confidence: 'confirmed',
        });

        const page1Incoming = Array.from({ length: 100 }, (_, i) => makeCallerItem(i));
        const page2Incoming = Array.from({ length: 25 }, (_, i) => makeCallerItem(100 + i));

        const baseSummary = {
            symbols_added: 0,
            symbols_removed: 0,
            symbols_modified: 1,
            symbols_moved: 0,
            symbols_renamed: 0,
            symbols_location_changed: 0,
            edges_added: 0,
            edges_removed: 0,
            edges_modified: 0,
            unresolved_became_unresolved: 0,
            unresolved_newly_resolved: 0,
            unresolved_added_unresolved: 0,
            unresolved_removed_unresolved: 0,
            rename_ambiguous_count: 0,
            impacted_base_count: 125,
            impacted_target_count: 125,
            affected_tests_base_count: 125,
            affected_tests_target_count: 125,
            impact_partial_base: false,
            impact_partial_target: false,
            partial: false,
        };

        const page1 = makeCompare({
            comparison_id: 'cmp-high-deg',
            summary: baseSummary,
            symbol_changes: [
                {
                    change_type: 'modified',
                    kind: 'function',
                    id: 'cmp::test_core.py::core',
                    before_id: 'cmp::test_core.py::core',
                    after_id: 'cmp::test_core.py::core',
                    name: 'core',
                    before_name: 'core',
                    after_name: 'core',
                    before_path: 'test_core.py',
                    after_path: 'test_core.py',
                    content_changed: true,
                    path_changed: false,
                    side_availability: 'both',
                },
            ],
            relationship_changes: [],
            impact_results: [
                {
                    subject_id: 'cmp::test_core.py::core',
                    change_type: 'modified',
                    side: 'base',
                    total_incoming: 125,
                    total_outgoing: 0,
                    total_affected_tests: 125,
                    has_more_incoming: true,
                    has_more_outgoing: false,
                    has_more_affected_tests: true,
                    truncated: false,
                    partial: false,
                    incoming: page1Incoming,
                    outgoing: [],
                    affected_tests: page1Incoming,
                },
            ],
            total_symbol_changes: 1,
            total_relationship_changes: 0,
            total_impact_results: 1,
            has_more_impact_evidence: true,
            evidence_limit: 100,
            evidence_offset: 0,
            truncated: false,
            partial: false,
        });

        const page2 = makeCompare({
            ...page1,
            impact_results: [
                {
                    ...page1.impact_results[0],
                    has_more_incoming: false,
                    has_more_affected_tests: false,
                    incoming: page2Incoming,
                    affected_tests: page2Incoming,
                },
            ],
            has_more_impact_evidence: false,
            evidence_offset: 100,
        });

        const compareSpy = vi.spyOn(api, 'compareGit').mockResolvedValueOnce(page2);
        const sourceSpy = vi.spyOn(api, 'getGitSource').mockResolvedValueOnce({
            comparison_id: 'cmp-high-deg',
            project: 'cmp',
            side: 'base',
            snapshot_id: 'a'.repeat(40),
            node_id: 'cmp::test_core.py::test_124',
            relative_path: 'test_core.py',
            language: 'python',
            content_hash: 'h'.repeat(64),
            definition: { start_line: 250, start_column: 0, end_line: 251, end_column: 17, start_byte: 0, end_byte: 34 },
            excerpt: { start_line: 250, start_column: 0, end_line: 251, end_column: 17, start_byte: 0, end_byte: 34 },
            text: 'def test_124():\n    return core()',
            selection_start: 0,
            selection_end: 34,
        });

        useGitCompareStore.setState({
            isOpen: true,
            projects: [{ id: 'cmp', name: 'cmp', root_path: '/tmp/cmp' }],
            selectedProject: 'cmp',
            refs: makeRefs(),
            mode: 'commits',
            baseSelector: 'a'.repeat(40),
            targetSelector: 'b'.repeat(40),
            result: page1,
            evidenceOffset: 0,
        });

        render(
            <>
                <GitComparePanel />
                <SourcePanel />
            </>,
        );

        expect(screen.getAllByText('125 / 125')).toHaveLength(2);
        expect(screen.getByText('Incoming dependents (1–100 of 125):')).toBeInTheDocument();
        expect(screen.queryByText(/Partial results/)).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Next impact evidence' }));

        await waitFor(() => {
            expect(compareSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    comparison_id: 'cmp-high-deg',
                    evidence_offset: 100,
                    evidence_limit: 100,
                }),
                expect.any(AbortSignal),
            );
            expect(screen.getByText('Incoming dependents (101–125 of 125):')).toBeInTheDocument();
        });

        const caller124Buttons = screen.getAllByRole('button', { name: 'test_core.py::test_124' });
        fireEvent.click(caller124Buttons[0]);

        await waitFor(() => {
            expect(sourceSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    comparison_id: 'cmp-high-deg',
                    node_id: 'cmp::test_core.py::test_124',
                    side: 'base',
                }),
                expect.any(AbortSignal),
            );
            expect(screen.getByRole('group', { name: 'Source excerpt' })).toHaveTextContent(
                'def test_124()',
            );
        });
    });

    it('labels removed and added unresolved references neutrally and never displays a deleted reference as resolved', () => {
        useGitCompareStore.setState({
            isOpen: true,
            projects: [{ id: 'cmp', name: 'cmp', root_path: '/tmp/cmp' }],
            selectedProject: 'cmp',
            refs: makeRefs(),
            result: makeCompare({
                summary: {
                    symbols_added: 0,
                    symbols_removed: 0,
                    symbols_modified: 1,
                    symbols_moved: 0,
                    symbols_renamed: 0,
                    symbols_location_changed: 0,
                    edges_added: 0,
                    edges_removed: 0,
                    edges_modified: 0,
                    unresolved_became_unresolved: 0,
                    unresolved_newly_resolved: 0,
                    unresolved_added_unresolved: 0,
                    unresolved_removed_unresolved: 0,
                    unresolved_added_unresolved: 1,
                    unresolved_removed_unresolved: 1,
                    rename_ambiguous_count: 0,
                    impacted_base_count: 0,
                    impacted_target_count: 0,
                    affected_tests_base_count: 0,
                    affected_tests_target_count: 0,
                    impact_partial_base: false,
                    impact_partial_target: false,
                    partial: false,
                },
                symbol_changes: [],
                relationship_changes: [],
                unresolved_changes: [
                    {
                        change_type: 'removed_unresolved',
                        ref_type: 'call',
                        source_id: 'cmp::test_core.py::f',
                        before_source_id: 'cmp::test_core.py::f',
                        after_source_id: null,
                        reference_name: 'missing',
                        relative_path: 'test_core.py',
                        before_path: 'test_core.py',
                        after_path: null,
                        line_number: 2,
                        before_line_number: 2,
                        after_line_number: null,
                        side_availability: 'base',
                    },
                    {
                        change_type: 'added_unresolved',
                        ref_type: 'call',
                        source_id: 'cmp::test_core.py::g',
                        before_source_id: null,
                        after_source_id: 'cmp::test_core.py::g',
                        reference_name: 'new_missing',
                        relative_path: 'test_core.py',
                        before_path: null,
                        after_path: 'test_core.py',
                        line_number: 5,
                        before_line_number: null,
                        after_line_number: 5,
                        side_availability: 'target',
                    },
                ],
                total_symbol_changes: 0,
                total_relationship_changes: 0,
                total_unresolved_changes: 2,
                total_impact_results: 0,
                impact_results: [],
                truncated: false,
                partial: false,
            }),
        });

        render(<GitComparePanel />);

        const unresolvedSection = within(
            screen.getByRole('region', { name: 'Unresolved reference changes' }),
        );
        expect(unresolvedSection.getByText('Unresolved References (2 / 2)')).toBeInTheDocument();
        expect(unresolvedSection.getByText('Removed unresolved')).toBeInTheDocument();
        expect(unresolvedSection.getByText('Added unresolved')).toBeInTheDocument();
        expect(unresolvedSection.queryByText('Newly resolved')).not.toBeInTheDocument();
        expect(unresolvedSection.queryByText(/fixed/i)).not.toBeInTheDocument();
        expect(unresolvedSection.getByText(/\(test_core\.py:2\)/)).toBeInTheDocument();

        fireEvent.change(screen.getByLabelText('Filter by change type'), {
            target: { value: 'removed_unresolved' },
        });
        expect(unresolvedSection.getByText('Unresolved References (1 / 2)')).toBeInTheDocument();
        expect(unresolvedSection.getByText('missing')).toBeInTheDocument();
        expect(unresolvedSection.queryByText('new_missing')).not.toBeInTheDocument();
    });
});
