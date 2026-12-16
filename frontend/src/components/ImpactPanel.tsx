/**
 * NeuroCode Change Impact Panel Component
 *
 * Displays bounded static-reachability impact analysis for a selected
 * function, method, class, or module with clickable dependency paths,
 * depth/relationship filters, graph highlighting, and revision freshness.
 */

import { useEffect } from 'react';
import { useTreeStore, NODE_COLORS } from '@/stores/treeStore';
import { useImpactStore } from '@/stores/impactStore';
import { useSourceStore } from '@/stores/sourceStore';
import { useGitCompareStore } from '@/stores/gitCompareStore';
import {
    IMPACT_RELATIONSHIP_TYPES,
    ImpactEdge,
    ImpactModuleSummary,
    ImpactNodeItem,
    ImpactRelationshipType,
    NodeType,
} from '@/types/graph.types';

const ANALYZABLE_TYPES: ReadonlySet<NodeType> = new Set(['function', 'class', 'module']);

function formatLocation(filePath?: string | null, lineNumber?: number | null): string | null {
    if (!filePath && lineNumber == null) return null;
    if (filePath && typeof lineNumber === 'number') return `${filePath}:${lineNumber}`;
    if (filePath) return filePath;
    return `line ${lineNumber}`;
}

function shortNodeLabel(nodeId: string): string {
    const parts = nodeId.split('::');
    if (parts.length <= 1) return nodeId;
    return parts.slice(1).join('::');
}

interface PathStep {
    id: string;
    arrowAfter?: string;
}

function edgeArrow(edge: ImpactEdge): string {
    return edge.traversal === 'reverse'
        ? `←[${edge.relationship_type}]—`
        : `—[${edge.relationship_type}]→`;
}

/** Walk stored edges. A gap starts a new segment instead of inventing a hop. */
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

function pathSequence(steps: readonly PathStep[]): string {
    let text = '';
    for (const step of steps) {
        if (text) text += ' ';
        text += shortNodeLabel(step.id);
        if (step.arrowAfter) text += ` ${step.arrowAfter}`;
    }
    return text;
}

interface ImpactItemRowProps {
    readonly item: ImpactNodeItem;
    readonly isActivePath: boolean;
    readonly onNavigate: (nodeId: string, item: ImpactNodeItem) => void;
    readonly onHighlightPath: (item: ImpactNodeItem) => void;
}

function ImpactItemRow({
    item,
    isActivePath,
    onNavigate,
    onHighlightPath,
}: ImpactItemRowProps) {
    const location = formatLocation(item.file_path, item.line_number);
    const color = NODE_COLORS[item.type] || NODE_COLORS.unknown;

    const pathNodes = walkImpactPath(item.path);
    const sequence = pathSequence(pathNodes);

    return (
        <li
            className={`impact-item ${isActivePath ? 'impact-item-active' : ''}`}
            data-node-id={item.id}
        >
            <div className="impact-item-top">
                <button
                    type="button"
                    className="impact-item-link"
                    onClick={() => onNavigate(item.id, item)}
                    title={`Focus ${item.id}`}
                >
                    <span className="impact-node-dot" style={{ backgroundColor: color }} />
                    <span className="impact-item-name">{item.name}</span>
                </button>
                <div className="impact-item-badges">
                    <span className="impact-badge impact-badge-type">{item.type}</span>
                    <span className="impact-badge impact-badge-depth">d{item.depth}</span>
                    <button
                        type="button"
                        className="impact-source-btn"
                        onClick={() => void useSourceStore.getState().open(item.id)}
                    >
                        View source
                    </button>
                </div>
            </div>

            {location && <div className="impact-item-location">{location}</div>}
            <div className="impact-item-reason">{item.reason}</div>

            {pathNodes.length > 0 && (
                <div className="impact-path" role="group" aria-label={sequence}>
                    <button
                        type="button"
                        className="impact-path-highlight-btn"
                        onClick={() => onHighlightPath(item)}
                        aria-pressed={isActivePath}
                        title="Highlight this path on graph"
                    >
                        Path:
                    </button>
                    <div className="impact-path-steps">
                        {pathNodes.map((step, index) => (
                            <span key={`${step.id}-${index}`} className="impact-path-segment">
                                <button
                                    type="button"
                                    className="impact-path-node"
                                    onClick={() => onNavigate(step.id, item)}
                                    title={step.id}
                                >
                                    {shortNodeLabel(step.id)}
                                </button>
                                {step.arrowAfter && (
                                    <span className="impact-path-edge">{step.arrowAfter}</span>
                                )}
                            </span>
                        ))}
                    </div>
                </div>
            )}
        </li>
    );
}

interface ImpactSectionProps {
    readonly title: string;
    readonly badge?: string;
    readonly items: readonly ImpactNodeItem[];
    readonly emptyText?: string;
    readonly activePathItemId: string | null;
    readonly onNavigate: (nodeId: string, item: ImpactNodeItem) => void;
    readonly onHighlightPath: (item: ImpactNodeItem) => void;
}

function ImpactSection({
    title,
    badge,
    items,
    activePathItemId,
    onNavigate,
    onHighlightPath,
}: ImpactSectionProps) {
    if (items.length === 0) return null;

    return (
        <section className="impact-section" aria-label={title}>
            <div className="impact-section-header">
                <h3>
                    {title} <span className="impact-count">({items.length})</span>
                </h3>
                {badge && <span className="impact-heuristic-badge">{badge}</span>}
            </div>
            <ul className="impact-list">
                {items.map((item) => (
                    <ImpactItemRow
                        key={`${title}-${item.id}`}
                        item={item}
                        isActivePath={activePathItemId === item.id}
                        onNavigate={onNavigate}
                        onHighlightPath={onHighlightPath}
                    />
                ))}
            </ul>
        </section>
    );
}

function AffectedModulesSection({
    modules,
    onNavigateModule,
}: {
    readonly modules: readonly ImpactModuleSummary[];
    readonly onNavigateModule: (moduleId: string) => void;
}) {
    if (modules.length === 0) return null;
    return (
        <section className="impact-section" aria-label="Affected Modules">
            <div className="impact-section-header">
                <h3>
                    Affected Modules <span className="impact-count">({modules.length})</span>
                </h3>
            </div>
            <ul className="impact-list">
                {modules.map((mod) => (
                    <li key={mod.id} className="impact-item" data-node-id={mod.id}>
                        <div className="impact-item-top">
                            <button
                                type="button"
                                className="impact-item-link"
                                onClick={() => onNavigateModule(mod.id)}
                                title={mod.id}
                            >
                                <span
                                    className="impact-node-dot"
                                    style={{ backgroundColor: NODE_COLORS.module }}
                                />
                                <span className="impact-item-name">{mod.file_path}</span>
                            </button>
                            <div className="impact-item-badges">
                                <span className="impact-badge impact-badge-depth">
                                    min d{mod.min_depth}
                                </span>
                            </div>
                        </div>
                        <div className="impact-item-reason">{mod.reason}</div>
                    </li>
                ))}
            </ul>
        </section>
    );
}

export function ImpactPanel() {
    const selectedNodeId = useTreeStore((state) => state.selectedNodeId);
    const getNode = useTreeStore((state) => state.getNode);
    const focusNode = useTreeStore((state) => state.focusNode);

    const analyzedNodeId = useImpactStore((state) => state.analyzedNodeId);
    const maxDepth = useImpactStore((state) => state.maxDepth);
    const relationships = useImpactStore((state) => state.relationships);
    const result = useImpactStore((state) => state.result);
    const isLoading = useImpactStore((state) => state.isLoading);
    const error = useImpactStore((state) => state.error);
    const isStale = useImpactStore((state) => state.isStale);
    const staleRevision = useImpactStore((state) => state.staleRevision);
    const activePathItemId = useImpactStore((state) => state.activePathItemId);

    const analyzeImpact = useImpactStore((state) => state.analyzeImpact);
    const setMaxDepth = useImpactStore((state) => state.setMaxDepth);
    const toggleRelationship = useImpactStore((state) => state.toggleRelationship);
    const selectPathItem = useImpactStore((state) => state.selectPathItem);
    const navigateToPathNode = useImpactStore((state) => state.navigateToPathNode);
    const clearAnalysis = useImpactStore((state) => state.clearAnalysis);
    const staleRefreshKey = useImpactStore((state) => state.staleRefreshKey);
    const noteStaleRefresh = useImpactStore((state) => state.noteStaleRefresh);

    const selectedNode = selectedNodeId ? getNode(selectedNodeId) : null;
    const canAnalyzeSelected = Boolean(
        selectedNode && ANALYZABLE_TYPES.has(selectedNode.type),
    );

    // One automatic refresh per analyzed node and learned revision. A refresh
    // that is still behind that revision must not schedule another one.
    const refreshKey =
        analyzedNodeId !== null && staleRevision !== null
            ? `${analyzedNodeId}@${staleRevision}`
            : null;
    const autoRefreshExhausted =
        isStale && !isLoading && refreshKey !== null && staleRefreshKey === refreshKey;

    useEffect(() => {
        if (!isStale || !analyzedNodeId || isLoading || staleRevision === null) return;
        const key = `${analyzedNodeId}@${staleRevision}`;
        if (staleRefreshKey === key) return;
        noteStaleRefresh(key);
        void analyzeImpact(analyzedNodeId);
    }, [
        isStale,
        analyzedNodeId,
        isLoading,
        staleRevision,
        analyzeImpact,
        staleRefreshKey,
        noteStaleRefresh,
    ]);

    const directCallers = result?.incoming.filter((item) => item.depth === 1) ?? [];
    const indirectCallers = result?.incoming.filter((item) => item.depth > 1) ?? [];
    const outgoingDeps = result?.outgoing ?? [];
    const affectedModules = result?.affected_modules ?? [];
    const affectedTests = result?.affected_tests ?? [];

    const hasAnyResults =
        directCallers.length > 0 ||
        indirectCallers.length > 0 ||
        outgoingDeps.length > 0 ||
        affectedModules.length > 0 ||
        affectedTests.length > 0;

    const handleAnalyzeClick = () => {
        if (selectedNode && canAnalyzeSelected) {
            void analyzeImpact(selectedNode.id);
        } else if (analyzedNodeId) {
            void analyzeImpact(analyzedNodeId);
        }
    };

    return (
        <section className="impact-panel" aria-label="Change Impact Analysis">
            <div className="impact-panel-header">
                <div className="impact-panel-title-row">
                    <h2>Impact Analysis</h2>
                    {result && (
                        <span className="impact-revision-badge" title={`Project ${result.project}`}>
                            rev {result.revision}
                        </span>
                    )}
                </div>

                <div className="impact-panel-actions">
                    <button
                        type="button"
                        className="impact-btn impact-btn-primary"
                        disabled={!canAnalyzeSelected || isLoading}
                        onClick={handleAnalyzeClick}
                    >
                        {isLoading
                            ? 'Analyzing…'
                            : analyzedNodeId && selectedNode?.id === analyzedNodeId
                              ? 'Re-analyze impact'
                              : 'Analyze impact'}
                    </button>

                    {(analyzedNodeId || result || error) && (
                        <button
                            type="button"
                            className="impact-btn impact-btn-secondary"
                            onClick={clearAnalysis}
                        >
                            Clear
                        </button>
                    )}
                    {(result?.project || selectedNodeId?.includes('::')) && (
                        <button
                            type="button"
                            className="impact-btn impact-btn-secondary"
                            onClick={() => {
                                const projectKey =
                                    result?.project ??
                                    (selectedNodeId && selectedNodeId.includes('::')
                                        ? selectedNodeId.slice(0, selectedNodeId.indexOf('::'))
                                        : null);
                                void useGitCompareStore.getState().openPanel(projectKey);
                            }}
                        >
                            Compare in Git
                        </button>
                    )}
                </div>
            </div>

            {!selectedNode && !analyzedNodeId && (
                <p className="impact-hint">
                    Select a function, method, class, or module to analyze static change impact.
                </p>
            )}

            {selectedNode && !canAnalyzeSelected && !analyzedNodeId && (
                <p className="impact-hint">
                    Impact analysis applies to functions, methods, classes, and modules (selected:{' '}
                    <code>{selectedNode.type}</code>).
                </p>
            )}

            {(analyzedNodeId || canAnalyzeSelected) && (
                <div className="impact-controls">
                    <div className="impact-control-row">
                        <label htmlFor="impact-depth-select" className="impact-control-label">
                            Depth
                        </label>
                        <select
                            id="impact-depth-select"
                            className="impact-depth-select"
                            value={maxDepth}
                            onChange={(e) => setMaxDepth(Number(e.target.value))}
                        >
                            {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((d) => (
                                <option key={d} value={d}>
                                    {d} {d === 1 ? 'hop' : 'hops'}
                                </option>
                            ))}
                        </select>
                    </div>

                    <div
                        className="impact-rel-filters"
                        role="group"
                        aria-label="Relationship filters"
                    >
                        {IMPACT_RELATIONSHIP_TYPES.map((rel: ImpactRelationshipType) => {
                            const active = relationships.includes(rel);
                            return (
                                <button
                                    key={rel}
                                    type="button"
                                    className={`impact-filter-chip ${active ? 'active' : ''}`}
                                    aria-pressed={active}
                                    onClick={() => toggleRelationship(rel)}
                                >
                                    {rel}
                                </button>
                            );
                        })}
                    </div>
                </div>
            )}

            {autoRefreshExhausted && staleRevision !== null && (
                <div className="impact-banner impact-banner-info" role="status">
                    <p>
                        Graph updated to revision {staleRevision}; analysis is still out of date.
                    </p>
                    {analyzedNodeId && (
                        <button
                            type="button"
                            className="impact-btn impact-btn-secondary"
                            onClick={() => void analyzeImpact(analyzedNodeId)}
                        >
                            Refresh analysis
                        </button>
                    )}
                </div>
            )}

            {isStale && staleRevision !== null && !autoRefreshExhausted && (
                <div className="impact-banner impact-banner-info" role="status">
                    Graph updated to revision {staleRevision}; refreshing analysis…
                </div>
            )}

            {isLoading && (
                <div className="impact-loading" role="status" aria-live="polite">
                    <div className="spinner spinner-sm" />
                    <span>Computing static reachability…</span>
                </div>
            )}

            {error && !isLoading && (
                <div className="impact-banner impact-banner-error" role="alert">
                    <p>{error.message}</p>
                    {analyzedNodeId && (
                        <button
                            type="button"
                            className="impact-btn impact-btn-secondary"
                            onClick={() => void analyzeImpact(analyzedNodeId)}
                        >
                            Retry
                        </button>
                    )}
                </div>
            )}

            {result && !isLoading && (
                <div className="impact-results">
                    <div className="impact-target-summary">
                        <span className="impact-target-label">Target:</span>{' '}
                        <button
                            type="button"
                            className="impact-target-link"
                            onClick={() => void focusNode(result.node.id)}
                            title={result.node.id}
                        >
                            {result.node.qualified_name || result.node.name}
                        </button>
                    </div>

                    <p className="impact-disclaimer">{result.disclaimer}</p>

                    {(result.truncated ||
                        result.has_more_incoming ||
                        result.has_more_outgoing) && (
                        <div className="impact-banner impact-banner-warning" role="status">
                            Results truncated at bounded traversal or page limit (showing{' '}
                            {result.incoming.length}/{result.total_incoming} incoming,{' '}
                            {result.outgoing.length}/{result.total_outgoing} outgoing).
                        </div>
                    )}

                    {!hasAnyResults ? (
                        <div className="impact-empty" role="status">
                            {result.truncated ||
                            result.has_more_incoming ||
                            result.has_more_outgoing ? (
                                <>
                                    Results are partial, so some dependents may be missing.
                                </>
                            ) : (
                                <>
                                    No statically reachable dependents or dependencies found
                                    within depth {result.max_depth} for{' '}
                                    {result.relationships.join(', ')}.
                                </>
                            )}
                        </div>
                    ) : (
                        <div className="impact-sections">
                            <ImpactSection
                                title="Direct Callers / Dependents"
                                items={directCallers}
                                activePathItemId={activePathItemId}
                                onNavigate={(nid, item) => void navigateToPathNode(nid, item)}
                                onHighlightPath={selectPathItem}
                            />
                            <ImpactSection
                                title="Indirect Callers / Dependents"
                                items={indirectCallers}
                                activePathItemId={activePathItemId}
                                onNavigate={(nid, item) => void navigateToPathNode(nid, item)}
                                onHighlightPath={selectPathItem}
                            />
                            <ImpactSection
                                title="Outgoing Dependencies"
                                items={outgoingDeps}
                                activePathItemId={activePathItemId}
                                onNavigate={(nid, item) => void navigateToPathNode(nid, item)}
                                onHighlightPath={selectPathItem}
                            />
                            <AffectedModulesSection
                                modules={affectedModules}
                                onNavigateModule={(moduleId) => void focusNode(moduleId)}
                            />
                            <ImpactSection
                                title="Potentially Affected Tests"
                                badge="Naming heuristic"
                                items={affectedTests}
                                activePathItemId={activePathItemId}
                                onNavigate={(nid, item) => void navigateToPathNode(nid, item)}
                                onHighlightPath={selectPathItem}
                            />
                        </div>
                    )}
                </div>
            )}
        </section>
    );
}

export default ImpactPanel;
