/**
 * Local source dialog. The graph, search query, and impact analysis stay put.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { definitionLineText, editorHref, paintLine, selectedText, sourceLines } from '@/components/sourceHighlight';
import { useSourceStore } from '@/stores/sourceStore';

export function SourcePanel() {
    const nodeId = useSourceStore((state) => state.nodeId);
    const excerpt = useSourceStore((state) => state.excerpt);
    const gitTarget = useSourceStore((state) => state.gitTarget);
    const gitExcerpt = useSourceStore((state) => state.gitExcerpt);
    const isLoading = useSourceStore((state) => state.isLoading);
    const error = useSourceStore((state) => state.error);
    const isStale = useSourceStore((state) => state.isStale);
    const checkoutRoot = useSourceStore((state) => state.checkoutRoot);
    const close = useSourceStore((state) => state.close);
    const retry = useSourceStore((state) => state.retry);
    const switchGitSide = useSourceStore((state) => state.switchGitSide);
    const setCheckoutRoot = useSourceStore((state) => state.setCheckoutRoot);
    const panelRef = useRef<HTMLDivElement>(null);
    const restoreRef = useRef<HTMLElement | null>(null);
    const [copyStatus, setCopyStatus] = useState('');

    useEffect(() => {
        if (!nodeId) return;
        restoreRef.current = document.activeElement instanceof HTMLElement
            ? document.activeElement
            : null;
        panelRef.current?.focus();
        return () => {
            restoreRef.current?.focus();
        };
    }, [nodeId]);

    const copy = useCallback(async (value: string, label: string) => {
        try {
            await navigator.clipboard.writeText(value);
            setCopyStatus(`Copied ${label}`);
        } catch {
            setCopyStatus('Copy failed');
        }
    }, []);

    if (!nodeId) return null;

    const activeExcerpt = gitExcerpt ?? excerpt;
    const lines = activeExcerpt ? sourceLines(activeExcerpt.text, activeExcerpt.excerpt.start_line) : [];
    const href = activeExcerpt
        ? editorHref(
            checkoutRoot,
            activeExcerpt.relative_path,
            activeExcerpt.definition.start_line,
            activeExcerpt.definition.start_column,
            definitionLineText(activeExcerpt),
        )
        : null;
    const showRetry = Boolean(error?.retryable || isStale);

    return (
        <div
            ref={panelRef}
            className="source-panel"
            role="dialog"
            aria-modal="false"
            aria-labelledby="source-panel-title"
            tabIndex={-1}
            onKeyDown={(event) => {
                if (event.key === 'Escape') {
                    event.stopPropagation();
                    close();
                }
            }}
        >
            <div className="source-panel-header">
                <h2 id="source-panel-title">
                    {gitTarget ? 'Comparison Source' : 'Source'}
                </h2>
                <button type="button" className="source-close" onClick={close}>
                    Close
                </button>
            </div>

            {gitTarget && (
                <div className="source-git-meta" role="group" aria-label="Comparison side">
                    <span className="source-git-badge" data-side={gitTarget.side}>
                        Side: {gitTarget.side === 'base' ? 'Base' : 'Target'}
                    </span>
                    {gitTarget.snapshotId && (
                        <span className="source-git-snapshot" title={gitTarget.snapshotId}>
                            {gitTarget.mode === 'working_tree' && gitTarget.side === 'target'
                                ? `wt:${gitTarget.snapshotId.slice(0, 8)}`
                                : gitTarget.snapshotId.slice(0, 8)}
                        </span>
                    )}
                    {gitTarget.canSwitchSide && (
                        <div className="source-git-switcher">
                            <button
                                type="button"
                                className={`source-side-btn ${gitTarget.side === 'base' ? 'active' : ''}`}
                                aria-pressed={gitTarget.side === 'base'}
                                disabled={!gitTarget.baseNodeId}
                                onClick={() => void switchGitSide('base')}
                            >
                                Base
                            </button>
                            <button
                                type="button"
                                className={`source-side-btn ${gitTarget.side === 'target' ? 'active' : ''}`}
                                aria-pressed={gitTarget.side === 'target'}
                                disabled={!gitTarget.targetNodeId}
                                onClick={() => void switchGitSide('target')}
                            >
                                Target
                            </button>
                        </div>
                    )}
                </div>
            )}

            {isLoading && (
                <p className="source-status" role="status">Loading source…</p>
            )}

            {error && !isLoading && (
                <p className="source-status source-status-error" role="status">
                    {error.message}
                </p>
            )}

            {activeExcerpt && !isLoading && (
                <>
                    <p className="source-path">
                        {activeExcerpt.relative_path}
                        {excerpt && (
                            <span className="source-revision"> rev {excerpt.revision}</span>
                        )}
                        {gitExcerpt && (
                            <span className="source-revision">
                                {' '}
                                {gitExcerpt.side}@{gitExcerpt.snapshot_id.slice(0, 8)}
                            </span>
                        )}
                    </p>
                    <div className="source-actions">
                        <button
                            type="button"
                            onClick={() => void copy(
                                selectedText(
                                    activeExcerpt.text,
                                    activeExcerpt.selection_start,
                                    activeExcerpt.selection_end,
                                ),
                                'selection',
                            )}
                        >
                            Copy selection
                        </button>
                        <button
                            type="button"
                            onClick={() => void copy(activeExcerpt.relative_path, 'path')}
                        >
                            Copy relative path
                        </button>
                        <button
                            type="button"
                            onClick={() => void copy(activeExcerpt.node_id, 'symbol')}
                        >
                            Copy symbol reference
                        </button>
                        {href && (
                            <a className="source-editor" href={href}>
                                Open in editor
                            </a>
                        )}
                    </div>
                    <label className="source-root">
                        Checkout root
                        <input
                            type="text"
                            value={checkoutRoot}
                            spellCheck={false}
                            placeholder="/path/to/checkout"
                            onChange={(event) => setCheckoutRoot(event.target.value)}
                        />
                    </label>
                    <div className="source-code" role="group" aria-label="Source excerpt">
                        {lines.map((line) => (
                            <div key={line.number} className="source-line" data-line={line.number}>
                                <span className="source-gutter">{line.number}</span>
                                <span className="source-text">
                                    {paintLine(
                                        line.display,
                                        line.byteStart,
                                        activeExcerpt.selection_start,
                                        activeExcerpt.selection_end,
                                    ).map((span, index) => (
                                        <span
                                            key={`${line.number}-${index}`}
                                            className={[
                                                span.selected ? 'source-selected' : '',
                                                span.kind !== 'plain' ? `source-token-${span.kind}` : '',
                                            ].filter(Boolean).join(' ')}
                                            data-selected={span.selected ? 'true' : undefined}
                                        >
                                            {span.text}
                                        </span>
                                    ))}
                                </span>
                            </div>
                        ))}
                    </div>
                </>
            )}

            {showRetry && !isLoading && (
                <button type="button" className="source-retry" onClick={() => void retry()}>
                    Refresh source
                </button>
            )}
            {copyStatus && <p className="source-copy-status" role="status">{copyStatus}</p>}
        </div>
    );
}
