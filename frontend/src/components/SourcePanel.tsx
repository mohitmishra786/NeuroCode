/**
 * Local source dialog. The graph, search query, and impact analysis stay put.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { definitionLineText, editorHref, paintLine, selectedText, sourceLines } from '@/components/sourceHighlight';
import { useSourceStore } from '@/stores/sourceStore';

export function SourcePanel() {
    const nodeId = useSourceStore((state) => state.nodeId);
    const excerpt = useSourceStore((state) => state.excerpt);
    const isLoading = useSourceStore((state) => state.isLoading);
    const error = useSourceStore((state) => state.error);
    const isStale = useSourceStore((state) => state.isStale);
    const checkoutRoot = useSourceStore((state) => state.checkoutRoot);
    const close = useSourceStore((state) => state.close);
    const retry = useSourceStore((state) => state.retry);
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

    const lines = excerpt ? sourceLines(excerpt.text, excerpt.excerpt.start_line) : [];
    const href = excerpt
        ? editorHref(
            checkoutRoot,
            excerpt.relative_path,
            excerpt.definition.start_line,
            excerpt.definition.start_column,
            definitionLineText(excerpt),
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
                <h2 id="source-panel-title">Source</h2>
                <button type="button" className="source-close" onClick={close}>
                    Close
                </button>
            </div>

            {isLoading && (
                <p className="source-status" role="status">Loading source…</p>
            )}

            {error && !isLoading && (
                <p className="source-status source-status-error" role="status">
                    {error.message}
                </p>
            )}

            {excerpt && !isLoading && (
                <>
                    <p className="source-path">
                        {excerpt.relative_path}
                        <span className="source-revision"> rev {excerpt.revision}</span>
                    </p>
                    <div className="source-actions">
                        <button
                            type="button"
                            onClick={() => void copy(
                                selectedText(excerpt.text, excerpt.selection_start, excerpt.selection_end),
                                'selection',
                            )}
                        >
                            Copy selection
                        </button>
                        <button
                            type="button"
                            onClick={() => void copy(excerpt.relative_path, 'path')}
                        >
                            Copy relative path
                        </button>
                        <button
                            type="button"
                            onClick={() => void copy(excerpt.node_id, 'symbol')}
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
                                        excerpt.selection_start,
                                        excerpt.selection_end,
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
