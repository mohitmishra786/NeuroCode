/**
 * Git Comparison Panel Component
 *
 * Lets engineers compare branches, commits, merge-base vs target, or a ref
 * against the live working tree without modifying the repository or live graph.
 */

import { useMemo } from 'react';
import { useGitCompareStore } from '@/stores/gitCompareStore';
import {
    GitComparisonMode,
    GitRelationshipChangeItem,
    GitSymbolChangeItem,
    GitSymbolChangeType,
    GitUnresolvedChangeItem,
    GitUnresolvedChangeType,
    IMPACT_RELATIONSHIP_TYPES,
    ImpactEdge,
    SideImpactPathItem,
} from '@/types/graph.types';

function shortId(id: string): string {
    const parts = id.split('::');
    return parts.length > 1 ? parts.slice(1).join('::') : id;
}

function shortHash(value?: string | null): string {
    if (!value) return '—';
    return value.slice(0, 8);
}

function changeBadgeMeta(type: GitSymbolChangeType): {
    label: string;
    symbol: string;
    className: string;
} {
    switch (type) {
        case 'added':
            return { label: 'Added', symbol: '+', className: 'git-badge-added' };
        case 'removed':
            return { label: 'Removed', symbol: '−', className: 'git-badge-removed' };
        case 'modified':
            return { label: 'Modified', symbol: '~', className: 'git-badge-modified' };
        case 'moved':
            return { label: 'Moved', symbol: '→', className: 'git-badge-moved' };
        case 'renamed':
            return { label: 'Renamed', symbol: '⇄', className: 'git-badge-renamed' };
        case 'location_changed':
            return { label: 'Line shift', symbol: '↕', className: 'git-badge-shifted' };
    }
}

function unresolvedBadgeMeta(type: GitUnresolvedChangeType): {
    label: string;
    className: string;
    sideLabel: string;
} {
    switch (type) {
        case 'became_unresolved':
            return { label: 'Became unresolved', className: 'git-badge-removed', sideLabel: 'Both' };
        case 'newly_resolved':
            return { label: 'Newly resolved', className: 'git-badge-added', sideLabel: 'Both' };
        case 'added_unresolved':
            return { label: 'Added unresolved', className: 'git-badge-modified', sideLabel: 'Target' };
        case 'removed_unresolved':
            return { label: 'Removed unresolved', className: 'git-badge-shifted', sideLabel: 'Base' };
    }
}

function ChangeTypeIcon({ type }: { readonly type: GitSymbolChangeType }) {
    const meta = changeBadgeMeta(type);
    return (
        <span className={`git-badge ${meta.className}`}>
            <svg
                viewBox="0 0 16 16"
                width="12"
                height="12"
                aria-hidden="true"
                className="git-badge-icon"
            >
                <circle cx="8" cy="8" r="7" fill="currentColor" opacity="0.18" />
            </svg>
            <span aria-hidden="true">{meta.symbol}</span>
            <span>{meta.label}</span>
        </span>
    );
}

function formatSpan(path?: string | null, startLine?: number | null): string | null {
    if (!path && startLine == null) return null;
    if (path && typeof startLine === 'number') return `${path}:${startLine}`;
    return path ?? `line ${startLine}`;
}

function edgeArrow(edge: ImpactEdge): string {
    return edge.traversal === 'reverse'
        ? `←[${edge.relationship_type}]—`
        : `—[${edge.relationship_type}]→`;
}

interface PathStep {
    readonly id: string;
    arrowAfter?: string;
}

function walkImpactPath(path: readonly ImpactEdge[]): PathStep[] {
    const steps: PathStep[] = [];
    for (const edge of path) {
        const reverse = edge.traversal === 'reverse';
        const start = reverse ? edge.target_id : edge.source_id;
        const end = reverse ? edge.source_id : edge.target_id;
        const arrow = edgeArrow(edge);
        const previous = steps[steps.length - 1];
        if (!previous || previous.id !== start) {
            steps.push({ id: start, arrowAfter: arrow });
        } else {
            previous.arrowAfter = arrow;
        }
        steps.push({ id: end });
    }
    return steps;
}

function SideImpactRow({
    item,
    onOpenSource,
}: {
    readonly item: SideImpactPathItem;
    readonly onOpenSource: (nodeId: string, side: 'base' | 'target') => void;
}) {
    const steps = walkImpactPath(item.path);
    return (
        <li className="git-impact-row" data-side={item.side} data-node-id={item.id}>
            <div className="git-impact-row-head">
                <button
                    type="button"
                    className="git-link-btn"
                    onClick={() => onOpenSource(item.id, item.side)}
                    title={`Open ${item.side} source for ${item.id}`}
                >
                    {shortId(item.id)}
                </button>
                <span className="git-side-pill" data-side={item.side}>
                    {item.side === 'base' ? 'Base' : 'Target'} · d{item.depth}
                </span>
            </div>
            <div className="git-impact-reason">{item.reason}</div>
            {steps.length > 0 && (
                <div className="git-path-steps" role="group" aria-label={`${item.side} dependency path`}>
                    {steps.map((step, idx) => (
                        <span key={`${step.id}-${idx}`} className="impact-path-segment">
                            <button
                                type="button"
                                className="impact-path-node"
                                onClick={() => onOpenSource(step.id, item.side)}
                                title={`Inspect ${step.id} on ${item.side}`}
                            >
                                {shortId(step.id)}
                            </button>
                            {step.arrowAfter && (
                                <span className="impact-path-edge">{step.arrowAfter}</span>
                            )}
                        </span>
                    ))}
                </div>
            )}
        </li>
    );
}

export function GitComparePanel() {
    const isOpen = useGitCompareStore((s) => s.isOpen);
    const projects = useGitCompareStore((s) => s.projects);
    const selectedProject = useGitCompareStore((s) => s.selectedProject);
    const isLoadingProjects = useGitCompareStore((s) => s.isLoadingProjects);
    const refs = useGitCompareStore((s) => s.refs);
    const isLoadingRefs = useGitCompareStore((s) => s.isLoadingRefs);
    const refsError = useGitCompareStore((s) => s.refsError);
    const mode = useGitCompareStore((s) => s.mode);
    const baseSelector = useGitCompareStore((s) => s.baseSelector);
    const targetSelector = useGitCompareStore((s) => s.targetSelector);
    const maxDepth = useGitCompareStore((s) => s.maxDepth);
    const relationships = useGitCompareStore((s) => s.relationships);
    const changeTypeFilter = useGitCompareStore((s) => s.changeTypeFilter);
    const searchFilter = useGitCompareStore((s) => s.searchFilter);
    const result = useGitCompareStore((s) => s.result);
    const isLoadingCompare = useGitCompareStore((s) => s.isLoadingCompare);
    const compareError = useGitCompareStore((s) => s.compareError);
    const isWorkingTreeStale = useGitCompareStore((s) => s.isWorkingTreeStale);
    const staleMessage = useGitCompareStore((s) => s.staleMessage);
    const offset = useGitCompareStore((s) => s.offset);
    const limit = useGitCompareStore((s) => s.limit);
    const evidenceOffset = useGitCompareStore((s) => s.evidenceOffset);

    const closePanel = useGitCompareStore((s) => s.closePanel);
    const selectProject = useGitCompareStore((s) => s.selectProject);
    const setMode = useGitCompareStore((s) => s.setMode);
    const setBaseSelector = useGitCompareStore((s) => s.setBaseSelector);
    const setTargetSelector = useGitCompareStore((s) => s.setTargetSelector);
    const swapSelectors = useGitCompareStore((s) => s.swapSelectors);
    const setMaxDepth = useGitCompareStore((s) => s.setMaxDepth);
    const toggleRelationship = useGitCompareStore((s) => s.toggleRelationship);
    const setChangeTypeFilter = useGitCompareStore((s) => s.setChangeTypeFilter);
    const setSearchFilter = useGitCompareStore((s) => s.setSearchFilter);
    const runComparison = useGitCompareStore((s) => s.runComparison);
    const verifyWorkingTreeFreshness = useGitCompareStore((s) => s.verifyWorkingTreeFreshness);
    const openBoundSource = useGitCompareStore((s) => s.openBoundSource);

    const branchNames = useMemo(
        () => refs?.branches.map((b) => b.name) ?? [],
        [refs],
    );

    const filteredSymbols = useMemo<readonly GitSymbolChangeItem[]>(() => {
        if (!result) return [];
        const q = searchFilter.trim().toLowerCase();
        return result.symbol_changes.filter((item) => {
            if (changeTypeFilter !== 'all' && item.change_type !== changeTypeFilter) {
                return false;
            }
            if (!q) return true;
            return (
                item.id.toLowerCase().includes(q) ||
                item.name.toLowerCase().includes(q) ||
                (item.before_path ?? '').toLowerCase().includes(q) ||
                (item.after_path ?? '').toLowerCase().includes(q)
            );
        });
    }, [result, changeTypeFilter, searchFilter]);

    const filteredRelationships = useMemo<readonly GitRelationshipChangeItem[]>(() => {
        if (!result) return [];
        const q = searchFilter.trim().toLowerCase();
        return result.relationship_changes.filter((edge) => {
            if (
                changeTypeFilter === 'added' ||
                changeTypeFilter === 'removed' ||
                changeTypeFilter === 'modified'
            ) {
                if (edge.change_type !== changeTypeFilter) return false;
            } else if (changeTypeFilter !== 'all') {
                return false;
            }
            if (!q) return true;
            return (
                edge.source_id.toLowerCase().includes(q) ||
                edge.target_id.toLowerCase().includes(q) ||
                edge.relationship_type.toLowerCase().includes(q)
            );
        });
    }, [result, changeTypeFilter, searchFilter]);

    const filteredUnresolved = useMemo<readonly GitUnresolvedChangeItem[]>(() => {
        if (!result) return [];
        const q = searchFilter.trim().toLowerCase();
        return result.unresolved_changes.filter((unres) => {
            if (
                changeTypeFilter === 'became_unresolved' ||
                changeTypeFilter === 'newly_resolved' ||
                changeTypeFilter === 'added_unresolved' ||
                changeTypeFilter === 'removed_unresolved'
            ) {
                if (unres.change_type !== changeTypeFilter) return false;
            } else if (changeTypeFilter !== 'all') {
                return false;
            }
            if (!q) return true;
            return (
                unres.source_id.toLowerCase().includes(q) ||
                unres.reference_name.toLowerCase().includes(q) ||
                unres.relative_path.toLowerCase().includes(q) ||
                (unres.before_path ?? '').toLowerCase().includes(q) ||
                (unres.after_path ?? '').toLowerCase().includes(q)
            );
        });
    }, [result, changeTypeFilter, searchFilter]);

    if (!isOpen) return null;

    const totalChanges = result
        ? result.summary.symbols_added +
          result.summary.symbols_removed +
          result.summary.symbols_modified +
          result.summary.symbols_moved +
          result.summary.symbols_renamed +
          result.summary.symbols_location_changed +
          result.summary.edges_added +
          result.summary.edges_removed +
          result.summary.edges_modified +
          (result.summary.unresolved_became_unresolved ?? 0) +
          (result.summary.unresolved_newly_resolved ?? 0) +
          (result.summary.unresolved_added_unresolved ?? 0) +
          (result.summary.unresolved_removed_unresolved ?? 0)
        : 0;

    const hasMore = Boolean(
        result &&
            (result.has_more_symbols ||
                result.has_more_relationships ||
                result.has_more_unresolved ||
                result.has_more_impact),
    );

    return (
        <section
            className="git-compare-panel"
            aria-label="Git comparison"
            data-testid="git-compare-panel"
        >
            <div className="git-compare-header">
                <h2>Git Comparison</h2>
                <button
                    type="button"
                    className="git-close-btn"
                    onClick={closePanel}
                    aria-label="Close Git comparison"
                >
                    Close
                </button>
            </div>

            <div className="git-controls">
                <div className="git-field">
                    <label htmlFor="git-project-select">Project</label>
                    <select
                        id="git-project-select"
                        value={selectedProject ?? ''}
                        disabled={isLoadingProjects || projects.length === 0}
                        onChange={(e) => void selectProject(e.target.value)}
                    >
                        {projects.length === 0 ? (
                            <option value="">No indexed projects</option>
                        ) : (
                            projects.map((p) => (
                                <option key={p.id} value={p.id}>
                                    {p.name} ({p.id})
                                </option>
                            ))
                        )}
                    </select>
                </div>

                <div className="git-field">
                    <label htmlFor="git-mode-select">Comparison mode</label>
                    <select
                        id="git-mode-select"
                        value={mode}
                        onChange={(e) => setMode(e.target.value as GitComparisonMode)}
                    >
                        <option value="branches">Branches (base → target)</option>
                        <option value="merge_base">Merge-base(base, target) → target</option>
                        <option value="commits">Commits / refs (base → target)</option>
                        <option value="working_tree">Committed ref → working tree</option>
                    </select>
                </div>

                <datalist id="git-refs-datalist">
                    {refs?.head_commit_sha && <option value="HEAD" />}
                    {branchNames.map((name) => (
                        <option key={name} value={name} />
                    ))}
                </datalist>

                <div className="git-endpoints-row">
                    <div className="git-field">
                        <label htmlFor="git-base-input">Base</label>
                        {mode === 'branches' && branchNames.length > 0 ? (
                            <select
                                id="git-base-input"
                                value={baseSelector}
                                onChange={(e) => setBaseSelector(e.target.value)}
                            >
                                {branchNames.map((b) => (
                                    <option key={b} value={b}>
                                        {b}
                                    </option>
                                ))}
                            </select>
                        ) : (
                            <input
                                id="git-base-input"
                                type="text"
                                list="git-refs-datalist"
                                value={baseSelector}
                                placeholder="main or commit SHA"
                                spellCheck={false}
                                onChange={(e) => setBaseSelector(e.target.value)}
                            />
                        )}
                    </div>

                    <button
                        type="button"
                        className="git-swap-btn"
                        onClick={swapSelectors}
                        disabled={mode === 'working_tree'}
                        title="Reverse base and target direction"
                        aria-label="Swap base and target"
                    >
                        ⇄
                    </button>

                    <div className="git-field">
                        <label htmlFor="git-target-input">Target</label>
                        {mode === 'working_tree' ? (
                            <input
                                id="git-target-input"
                                type="text"
                                value="WORKING_TREE (disk)"
                                readOnly
                                aria-readonly="true"
                            />
                        ) : mode === 'branches' && branchNames.length > 0 ? (
                            <select
                                id="git-target-input"
                                value={targetSelector}
                                onChange={(e) => setTargetSelector(e.target.value)}
                            >
                                {branchNames.map((b) => (
                                    <option key={b} value={b}>
                                        {b}
                                    </option>
                                ))}
                            </select>
                        ) : (
                            <input
                                id="git-target-input"
                                type="text"
                                list="git-refs-datalist"
                                value={targetSelector}
                                placeholder="HEAD or commit SHA"
                                spellCheck={false}
                                onChange={(e) => setTargetSelector(e.target.value)}
                            />
                        )}
                    </div>
                </div>

                <div className="git-options-row">
                    <label className="git-depth-label" htmlFor="git-depth-select">
                        Impact depth
                        <select
                            id="git-depth-select"
                            value={maxDepth}
                            onChange={(e) => setMaxDepth(Number(e.target.value))}
                        >
                            {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((d) => (
                                <option key={d} value={d}>
                                    {d}
                                </option>
                            ))}
                        </select>
                    </label>
                    <div className="git-rel-filters" role="group" aria-label="Comparison relationships">
                        {IMPACT_RELATIONSHIP_TYPES.map((rel) => {
                            const checked = relationships.includes(rel);
                            return (
                                <label key={rel} className="impact-rel-chip">
                                    <input
                                        type="checkbox"
                                        checked={checked}
                                        onChange={() => toggleRelationship(rel)}
                                    />
                                    <span>{rel}</span>
                                </label>
                            );
                        })}
                    </div>
                </div>

                <div className="git-actions-row">
                    <button
                        type="button"
                        className="git-run-btn"
                        disabled={!selectedProject || isLoadingCompare || refsError?.kind === 'unavailable_git'}
                        onClick={() => void runComparison()}
                    >
                        {isLoadingCompare ? 'Comparing…' : 'Compare'}
                    </button>
                    {result?.mode === 'working_tree' && (
                        <button
                            type="button"
                            className="git-check-wt-btn"
                            onClick={() => void verifyWorkingTreeFreshness()}
                        >
                            Verify working tree
                        </button>
                    )}
                </div>
            </div>

            {(isLoadingRefs || isLoadingCompare) && (
                <p className="git-status-banner" role="status" aria-live="polite">
                    {isLoadingRefs ? 'Loading Git refs…' : 'Comparing snapshots…'}
                </p>
            )}

            {refsError && !isLoadingRefs && (
                <div className="impact-banner impact-banner-warning" role="alert">
                    <p>{refsError.message}</p>
                </div>
            )}

            {compareError && !isLoadingCompare && (
                <div
                    className={`impact-banner ${
                        compareError.kind === 'stale' ? 'impact-banner-warning' : 'impact-banner-error'
                    }`}
                    role="alert"
                >
                    <p>{compareError.message}</p>
                    {compareError.retryable && (
                        <button
                            type="button"
                            className="impact-btn impact-btn-secondary"
                            onClick={() => void runComparison()}
                        >
                            Refresh comparison
                        </button>
                    )}
                </div>
            )}

            {isWorkingTreeStale && !compareError && (
                <div className="impact-banner impact-banner-warning" role="status" aria-live="polite">
                    <p>{staleMessage ?? 'Working tree changed since this comparison ran.'}</p>
                    <button
                        type="button"
                        className="impact-btn impact-btn-secondary"
                        onClick={() => void runComparison()}
                    >
                        Refresh comparison
                    </button>
                </div>
            )}

            {result && !isLoadingCompare && (
                <div className="git-results">
                    <div className="git-direction-card" role="region" aria-label="Resolved comparison endpoints">
                        <div className="git-direction-line">
                            <strong>Direction:</strong>{' '}
                            <span>
                                {result.base.requested} (<code>{shortHash(result.base.resolved)}</code>)
                            </span>{' '}
                            <span aria-hidden="true">→</span>{' '}
                            <span>
                                {result.target.requested} (
                                <code>
                                    {result.target.kind === 'working_tree'
                                        ? `wt:${shortHash(result.target.resolved)}`
                                        : shortHash(result.target.resolved)}
                                </code>
                                )
                            </span>
                        </div>
                        <div className="git-direction-meta">
                            Mode: {result.mode} · Live graph rev {result.live_revision} · Files:{' '}
                            {result.base.file_count} → {result.target.file_count}
                            {result.summary.rename_ambiguous_count > 0 && (
                                <span> · {result.summary.rename_ambiguous_count} ambiguous rename(s) kept separate</span>
                            )}
                        </div>
                    </div>

                    {(result.partial || result.truncated) && (
                        <div className="impact-banner impact-banner-warning" role="status">
                            <p>
                                <strong>Partial results:</strong> Traversal bounds reached; totals and
                                evidence omit nodes beyond the traversal cap.
                            </p>
                        </div>
                    )}

                    <div className="git-summary-grid" aria-label="Comparison totals">
                        <div className="git-stat">
                            <span className="git-stat-val">+{result.summary.symbols_added}</span>
                            <span className="git-stat-lbl">Added</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">−{result.summary.symbols_removed}</span>
                            <span className="git-stat-lbl">Removed</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">~{result.summary.symbols_modified}</span>
                            <span className="git-stat-lbl">Modified</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">
                                →{result.summary.symbols_moved} / ⇄{result.summary.symbols_renamed}
                            </span>
                            <span className="git-stat-lbl">Moved / Renamed</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">
                                +{result.summary.edges_added} / −{result.summary.edges_removed}
                            </span>
                            <span className="git-stat-lbl">Edges</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">
                                {result.summary.impacted_base_count} / {result.summary.impacted_target_count}
                                {(result.partial || result.summary.partial) && ' (partial)'}
                            </span>
                            <span className="git-stat-lbl">Base / Target impact</span>
                        </div>
                        <div className="git-stat">
                            <span className="git-stat-val">
                                {result.summary.affected_tests_base_count} /{' '}
                                {result.summary.affected_tests_target_count}
                                {(result.partial || result.summary.partial) && ' (partial)'}
                            </span>
                            <span className="git-stat-lbl">Base / Target tests</span>
                        </div>
                    </div>

                    <div className="git-filter-bar">
                        <select
                            id="git-change-filter"
                            aria-label="Filter by change type"
                            value={changeTypeFilter}
                            onChange={(e) =>
                                setChangeTypeFilter(
                                    e.target.value as
                                        | 'all'
                                        | GitSymbolChangeType
                                        | GitUnresolvedChangeType,
                                )
                            }
                        >
                            <option value="all">All changes</option>
                            <option value="added">Added</option>
                            <option value="removed">Removed</option>
                            <option value="modified">Modified</option>
                            <option value="moved">Moved</option>
                            <option value="renamed">Renamed</option>
                            <option value="location_changed">Line shift</option>
                            <option value="became_unresolved">Became unresolved</option>
                            <option value="newly_resolved">Newly resolved</option>
                            <option value="added_unresolved">Added unresolved</option>
                            <option value="removed_unresolved">Removed unresolved</option>
                        </select>
                        <input
                            id="git-search-filter"
                            type="search"
                            aria-label="Filter changes by name or path"
                            placeholder="Filter symbols, paths, edges…"
                            value={searchFilter}
                            onChange={(e) => setSearchFilter(e.target.value)}
                        />
                    </div>

                    {totalChanges === 0 ? (
                        <div className="impact-empty" role="status">
                            No structural or dependency changes found between these endpoints.
                        </div>
                    ) : (
                        <>
                            <section className="git-section" aria-label="Symbol changes">
                                <h3>
                                    Symbols ({filteredSymbols.length} / {result.total_symbol_changes})
                                </h3>
                                {filteredSymbols.length === 0 ? (
                                    <p className="git-empty-sub">No symbols match the active filter.</p>
                                ) : (
                                    <ul className="git-list">
                                        {filteredSymbols.map((sym) => {
                                            const beforeLoc = formatSpan(
                                                sym.before_path,
                                                sym.before_location?.start_line,
                                            );
                                            const afterLoc = formatSpan(
                                                sym.after_path,
                                                sym.after_location?.start_line,
                                            );
                                            const canSwitch = sym.side_availability === 'both';
                                            return (
                                                <li
                                                    key={`${sym.change_type}-${sym.id}`}
                                                    className="git-change-item"
                                                    data-change-type={sym.change_type}
                                                >
                                                    <div className="git-change-head">
                                                        <ChangeTypeIcon type={sym.change_type} />
                                                        <span className="git-kind-pill">{sym.kind}</span>
                                                        <strong className="git-sym-name">
                                                            {sym.before_name && sym.after_name && sym.before_name !== sym.after_name
                                                                ? `${sym.before_name} → ${sym.after_name}`
                                                                : sym.name}
                                                        </strong>
                                                    </div>
                                                    <div className="git-change-paths">
                                                        {beforeLoc && afterLoc && beforeLoc !== afterLoc
                                                            ? `${beforeLoc} → ${afterLoc}`
                                                            : afterLoc ?? beforeLoc ?? shortId(sym.id)}
                                                    </div>
                                                    {sym.match_evidence && (
                                                        <div className="git-evidence">{sym.match_evidence}</div>
                                                    )}
                                                    <div className="git-source-actions">
                                                        {(sym.side_availability === 'base' || canSwitch) &&
                                                            sym.before_id && (
                                                                <button
                                                                    type="button"
                                                                    className="impact-source-btn"
                                                                    onClick={() =>
                                                                        void openBoundSource({
                                                                            side: 'base',
                                                                            baseNodeId: sym.before_id ?? null,
                                                                            targetNodeId: sym.after_id ?? null,
                                                                            canSwitchSide: canSwitch,
                                                                        })
                                                                    }
                                                                >
                                                                    View Base
                                                                </button>
                                                            )}
                                                        {(sym.side_availability === 'target' || canSwitch) &&
                                                            sym.after_id && (
                                                                <button
                                                                    type="button"
                                                                    className="impact-source-btn"
                                                                    onClick={() =>
                                                                        void openBoundSource({
                                                                            side: 'target',
                                                                            baseNodeId: sym.before_id ?? null,
                                                                            targetNodeId: sym.after_id ?? null,
                                                                            canSwitchSide: canSwitch,
                                                                        })
                                                                    }
                                                                >
                                                                    View Target
                                                                </button>
                                                            )}
                                                    </div>
                                                </li>
                                            );
                                        })}
                                    </ul>
                                )}
                            </section>

                            <section className="git-section" aria-label="Dependency changes">
                                <h3>
                                    Relationships ({filteredRelationships.length} /{' '}
                                    {result.total_relationship_changes})
                                </h3>
                                {filteredRelationships.length === 0 ? (
                                    <p className="git-empty-sub">No relationship changes match the active filter.</p>
                                ) : (
                                    <ul className="git-list">
                                        {filteredRelationships.map((edge) => {
                                            const side: 'base' | 'target' =
                                                edge.change_type === 'removed' ? 'base' : 'target';
                                            const srcId =
                                                side === 'base'
                                                    ? edge.before_source_id ?? edge.source_id
                                                    : edge.after_source_id ?? edge.source_id;
                                            const dstId =
                                                side === 'base'
                                                    ? edge.before_target_id ?? edge.target_id
                                                    : edge.after_target_id ?? edge.target_id;
                                            return (
                                                <li
                                                    key={`${edge.change_type}-${edge.relationship_type}-${edge.source_id}-${edge.target_id}`}
                                                    className="git-change-item"
                                                >
                                                    <div className="git-change-head">
                                                        <ChangeTypeIcon type={edge.change_type} />
                                                        <span className="git-kind-pill">
                                                            {edge.relationship_type}
                                                        </span>
                                                        {edge.unchanged_caller_resolution_changed && (
                                                            <span className="git-evidence-pill">
                                                                Unchanged caller resolution changed
                                                            </span>
                                                        )}
                                                    </div>
                                                    <div className="git-edge-dir">
                                                        <button
                                                            type="button"
                                                            className="git-link-btn"
                                                            onClick={() =>
                                                                void openBoundSource({
                                                                    side,
                                                                    baseNodeId: edge.before_source_id ?? null,
                                                                    targetNodeId: edge.after_source_id ?? null,
                                                                    canSwitchSide: edge.side_availability === 'both',
                                                                })
                                                            }
                                                        >
                                                            {shortId(srcId)}
                                                        </button>
                                                        <span aria-hidden="true"> → </span>
                                                        <button
                                                            type="button"
                                                            className="git-link-btn"
                                                            onClick={() =>
                                                                void openBoundSource({
                                                                    side,
                                                                    baseNodeId: edge.before_target_id ?? null,
                                                                    targetNodeId: edge.after_target_id ?? null,
                                                                    canSwitchSide: edge.side_availability === 'both',
                                                                })
                                                            }
                                                        >
                                                            {shortId(dstId)}
                                                        </button>
                                                    </div>
                                                </li>
                                            );
                                        })}
                                    </ul>
                                )}
                            </section>

                            {result.unresolved_changes.length > 0 && (
                                <section className="git-section" aria-label="Unresolved reference changes">
                                    <h3>
                                        Unresolved References ({filteredUnresolved.length} /{' '}
                                        {result.total_unresolved_changes})
                                    </h3>
                                    {filteredUnresolved.length === 0 ? (
                                        <p className="git-empty-sub">
                                            No unresolved reference changes match the active filter.
                                        </p>
                                    ) : (
                                        <ul className="git-list">
                                            {filteredUnresolved.map((unres, idx) => {
                                                const meta = unresolvedBadgeMeta(unres.change_type);
                                                const side: 'base' | 'target' =
                                                    unres.side_availability === 'base'
                                                        ? 'base'
                                                        : 'target';
                                                const canSwitch =
                                                    unres.side_availability === 'both';
                                                const displayPath =
                                                    unres.change_type === 'removed_unresolved'
                                                        ? unres.before_path ?? unres.relative_path
                                                        : unres.relative_path;
                                                const displayLine =
                                                    unres.change_type === 'removed_unresolved'
                                                        ? unres.before_line_number ?? unres.line_number
                                                        : unres.line_number;
                                                return (
                                                    <li
                                                        key={`${unres.change_type}-${unres.ref_type}-${unres.source_id}-${unres.reference_name}-${displayLine ?? 'na'}-${idx}`}
                                                        className="git-change-item"
                                                        data-unresolved-type={unres.change_type}
                                                    >
                                                        <div className="git-change-head">
                                                            <span
                                                                className={`git-badge ${meta.className}`}
                                                            >
                                                                {meta.label}
                                                            </span>
                                                            <span className="git-kind-pill">
                                                                {unres.ref_type}
                                                            </span>
                                                            <span
                                                                className="git-side-pill"
                                                                data-side={side}
                                                            >
                                                                {meta.sideLabel}
                                                            </span>
                                                        </div>
                                                        <div className="git-change-paths">
                                                            <button
                                                                type="button"
                                                                className="git-link-btn"
                                                                onClick={() =>
                                                                    void openBoundSource({
                                                                        side,
                                                                        baseNodeId:
                                                                            unres.before_source_id ??
                                                                            (side === 'base'
                                                                                ? unres.source_id
                                                                                : null),
                                                                        targetNodeId:
                                                                            unres.after_source_id ??
                                                                            (side === 'target'
                                                                                ? unres.source_id
                                                                                : null),
                                                                        canSwitchSide: canSwitch,
                                                                    })
                                                                }
                                                            >
                                                                {shortId(unres.source_id)}
                                                            </button>{' '}
                                                            → <code>{unres.reference_name}</code>
                                                            {displayLine
                                                                ? ` (${displayPath}:${displayLine})`
                                                                : ` (${displayPath})`}
                                                        </div>
                                                    </li>
                                                );
                                            })}
                                        </ul>
                                    )}
                                </section>
                            )}

                            {result.impact_results.length > 0 && (
                                <section className="git-section" aria-label="Impacted dependencies and tests">
                                    <div className="impact-section-header">
                                        <h3>Impacted Dependencies ({result.total_impact_results})</h3>
                                        <span className="impact-heuristic-badge">
                                            {result.detection_method}
                                        </span>
                                    </div>
                                    <p className="impact-disclaimer">{result.disclaimer}</p>
                                    {(evidenceOffset > 0 || result.has_more_impact_evidence) && (
                                        <div className="git-pagination" aria-label="Impact evidence pagination">
                                            <button
                                                type="button"
                                                disabled={evidenceOffset === 0 || isLoadingCompare}
                                                onClick={() =>
                                                    void runComparison({
                                                        evidenceOffset: Math.max(
                                                            0,
                                                            evidenceOffset - result.evidence_limit,
                                                        ),
                                                    })
                                                }
                                            >
                                                Previous impact evidence
                                            </button>
                                            <span>
                                                Evidence {evidenceOffset + 1}–
                                                {evidenceOffset + result.evidence_limit}
                                            </span>
                                            <button
                                                type="button"
                                                disabled={!result.has_more_impact_evidence || isLoadingCompare}
                                                onClick={() =>
                                                    void runComparison({
                                                        evidenceOffset:
                                                            evidenceOffset + result.evidence_limit,
                                                    })
                                                }
                                            >
                                                Next impact evidence
                                            </button>
                                        </div>
                                    )}
                                    <ul className="git-list">
                                        {result.impact_results.map((evalItem) => (
                                            <li
                                                key={`${evalItem.side}-${evalItem.subject_id}`}
                                                className="git-impact-group"
                                            >
                                                <div className="git-impact-group-head">
                                                    <button
                                                        type="button"
                                                        className="git-link-btn"
                                                        onClick={() =>
                                                            void openBoundSource({
                                                                side: evalItem.side,
                                                                baseNodeId:
                                                                    evalItem.side === 'base' ? evalItem.subject_id : null,
                                                                targetNodeId:
                                                                    evalItem.side === 'target' ? evalItem.subject_id : null,
                                                                canSwitchSide: false,
                                                            })
                                                        }
                                                    >
                                                        {shortId(evalItem.subject_id)}
                                                    </button>
                                                    <span className="git-side-pill" data-side={evalItem.side}>
                                                        {evalItem.side === 'base' ? 'Base Graph' : 'Target Graph'}
                                                    </span>
                                                    {(evalItem.partial || evalItem.truncated) && (
                                                        <span className="git-evidence-pill">Partial</span>
                                                    )}
                                                </div>
                                                {evalItem.incoming.length > 0 && (
                                                    <div className="git-tests-block">
                                                        <span className="git-tests-label">
                                                            Incoming dependents (
                                                            {evalItem.total_incoming > evalItem.incoming.length
                                                                ? `${evidenceOffset + 1}–${evidenceOffset + evalItem.incoming.length} of ${evalItem.total_incoming}`
                                                                : evalItem.total_incoming}
                                                            ):
                                                        </span>
                                                        <ul className="git-impact-sublist">
                                                            {evalItem.incoming.map((inc) => (
                                                                <SideImpactRow
                                                                    key={`${evalItem.side}-${evalItem.subject_id}-in-${inc.id}`}
                                                                    item={inc}
                                                                    onOpenSource={(nodeId, side) =>
                                                                        void openBoundSource({
                                                                            side,
                                                                            baseNodeId: side === 'base' ? nodeId : null,
                                                                            targetNodeId: side === 'target' ? nodeId : null,
                                                                            canSwitchSide: false,
                                                                        })
                                                                    }
                                                                />
                                                            ))}
                                                        </ul>
                                                    </div>
                                                )}
                                                {evalItem.outgoing.length > 0 && (
                                                    <div className="git-tests-block">
                                                        <span className="git-tests-label">
                                                            Outgoing dependencies (
                                                            {evalItem.total_outgoing > evalItem.outgoing.length
                                                                ? `${evidenceOffset + 1}–${evidenceOffset + evalItem.outgoing.length} of ${evalItem.total_outgoing}`
                                                                : evalItem.total_outgoing}
                                                            ):
                                                        </span>
                                                        <ul className="git-impact-sublist">
                                                            {evalItem.outgoing.map((outItem) => (
                                                                <SideImpactRow
                                                                    key={`${evalItem.side}-${evalItem.subject_id}-out-${outItem.id}`}
                                                                    item={outItem}
                                                                    onOpenSource={(nodeId, side) =>
                                                                        void openBoundSource({
                                                                            side,
                                                                            baseNodeId: side === 'base' ? nodeId : null,
                                                                            targetNodeId: side === 'target' ? nodeId : null,
                                                                            canSwitchSide: false,
                                                                        })
                                                                    }
                                                                />
                                                            ))}
                                                        </ul>
                                                    </div>
                                                )}
                                                {evalItem.affected_tests.length > 0 && (
                                                    <div className="git-tests-block">
                                                        <span className="git-tests-label">
                                                            Potentially affected tests (naming heuristic,{' '}
                                                            {evalItem.total_affected_tests > evalItem.affected_tests.length
                                                                ? `${evidenceOffset + 1}–${evidenceOffset + evalItem.affected_tests.length} of ${evalItem.total_affected_tests}`
                                                                : evalItem.total_affected_tests}
                                                            ):
                                                        </span>
                                                        <ul className="git-impact-sublist">
                                                            {evalItem.affected_tests.map((tst) => (
                                                                <SideImpactRow
                                                                    key={`${evalItem.side}-${evalItem.subject_id}-test-${tst.id}`}
                                                                    item={tst}
                                                                    onOpenSource={(nodeId, side) =>
                                                                        void openBoundSource({
                                                                            side,
                                                                            baseNodeId: side === 'base' ? nodeId : null,
                                                                            targetNodeId: side === 'target' ? nodeId : null,
                                                                            canSwitchSide: false,
                                                                        })
                                                                    }
                                                                />
                                                            ))}
                                                        </ul>
                                                    </div>
                                                )}
                                            </li>
                                        ))}
                                    </ul>
                                </section>
                            )}
                        </>
                    )}

                    {(offset > 0 || hasMore) && (
                        <div className="git-pagination">
                            <button
                                type="button"
                                disabled={offset === 0 || isLoadingCompare}
                                onClick={() =>
                                    void runComparison({ pageOffset: Math.max(0, offset - limit) })
                                }
                            >
                                Previous page
                            </button>
                            <span>Offset {offset}</span>
                            <button
                                type="button"
                                disabled={!hasMore || isLoadingCompare}
                                onClick={() => void runComparison({ pageOffset: offset + limit })}
                            >
                                Next page
                            </button>
                        </div>
                    )}
                </div>
            )}
        </section>
    );
}
