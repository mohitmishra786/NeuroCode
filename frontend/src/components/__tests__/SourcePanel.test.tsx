import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { SourcePanel } from '@/components/SourcePanel';
import { NodeInfoPanel } from '@/components/NodeInfoPanel';
import { editorHref, selectedText } from '@/components/sourceHighlight';
import { resetSourceStore, useSourceStore } from '@/stores/sourceStore';
import { useImpactStore } from '@/stores/impactStore';
import { useTreeStore, TreeNode } from '@/stores/treeStore';
import { api } from '@/services/api';
import { ApiError } from '@/types/errors';
import type { SourceExcerpt } from '@/types/graph.types';

const FULL = '# 🚀 marker\r\n'
    + 'NAME = "café"\r\n'
    + '@wrap\r\n'
    + 'def café(\r\n'
    + '\tname: str\r\n'
    + ') -> str:\r\n'
    + '    def inner():\r\n'
    + '        return NAME\r\n'
    + '    return inner()';

const CAFE = '@wrap\r\n'
    + 'def café(\r\n'
    + '\tname: str\r\n'
    + ') -> str:\r\n'
    + '    def inner():\r\n'
    + '        return NAME\r\n'
    + '    return inner()';

function excerptFor(nodeId: string, text = FULL): SourceExcerpt {
    return {
        project: 'one',
        node_id: nodeId,
        revision: 1,
        relative_path: 'spans.py',
        language: 'python',
        content_hash: 'abc',
        definition: {
            start_line: 3,
            start_column: 0,
            end_line: 9,
            end_column: 18,
            start_byte: 31,
            end_byte: 130,
        },
        excerpt: {
            start_line: 1,
            start_column: 0,
            end_line: 9,
            end_column: 18,
            start_byte: 0,
            end_byte: 130,
        },
        text,
        selection_start: 31,
        selection_end: 130,
    };
}

function node(id: string): TreeNode {
    return {
        id,
        name: 'café',
        type: 'function',
        qualifiedName: 'spans.café',
        childCount: 0,
        isExpanded: false,
        depth: 1,
    };
}

describe('SourcePanel', () => {
    beforeEach(() => {
        resetSourceStore();
        useImpactStore.setState({
            analyzedNodeId: 'one::spans.py::café',
            projectRevisions: { one: 1 },
            result: null,
        });
        useTreeStore.setState({
            selectedNodeId: 'one::spans.py::café',
            expandedIds: new Set(['one::spans.py']),
            searchQuery: 'café',
            nodeCache: new Map([['one::spans.py::café', node('one::spans.py::café')]]),
        });
        vi.restoreAllMocks();
    });

    it('highlights the decorated function, including café and the tab', async () => {
        expect(selectedText(FULL, 31, 130)).toBe(CAFE);
        vi.spyOn(api, 'getSource').mockResolvedValue(excerptFor('one::spans.py::café'));
        render(<SourcePanel />);
        await useSourceStore.getState().open('one::spans.py::café');

        await waitFor(() => {
            expect(screen.getByRole('group', { name: 'Source excerpt' })).toBeInTheDocument();
        });
        const selected = document.querySelectorAll('[data-selected="true"]');
        const visible = Array.from(selected).map((node) => node.textContent ?? '').join('');
        expect(visible.replace(/\s+/g, '')).toContain('@wrap');
        expect(visible).toContain('café');
        expect(visible).toContain('\tname: str');
        const defs = screen.getAllByText('def');
        expect(defs[0].className).toContain('source-token-keyword');
        expect(defs[0].getAttribute('data-selected')).toBe('true');
        const numbers = Array.from(document.querySelectorAll('[data-line]')).map(
            (line) => line.getAttribute('data-line'),
        );
        expect(numbers).toEqual(['1', '2', '3', '4', '5', '6', '7', '8', '9']);
        expect(document.querySelector('[data-line="1"]')?.textContent).toContain('🚀');
        fireEvent.change(screen.getByLabelText('Checkout root'), {
            target: { value: '/checkout' },
        });
        expect(screen.getByRole('link', { name: 'Open in editor' }).getAttribute('href'))
            .toBe('vscode://file/checkout/spans.py:3:1');
    });

    it('drops a late excerpt for a previous symbol', async () => {
        let releaseFirst: (value: SourceExcerpt) => void = () => {};
        const first = new Promise<SourceExcerpt>((resolve) => {
            releaseFirst = resolve;
        });
        vi.spyOn(api, 'getSource')
            .mockImplementationOnce(() => first)
            .mockResolvedValueOnce(excerptFor('one::spans.py::NAME', 'NAME = "café"'));
        render(<SourcePanel />);

        const openingFirst = useSourceStore.getState().open('one::spans.py::café');
        const openingSecond = useSourceStore.getState().open('one::spans.py::NAME');
        await openingSecond;
        expect(document.querySelector('.source-code')?.textContent).toContain('NAME = "café"');

        releaseFirst(excerptFor('one::spans.py::café'));
        await openingFirst;
        expect(useSourceStore.getState().excerpt?.node_id).toBe('one::spans.py::NAME');
        expect(document.querySelector('.source-code')?.textContent).not.toContain('@wrap');
    });

    it('keeps graph, search, and impact state when source opens and closes', async () => {
        vi.spyOn(api, 'getSource').mockResolvedValue(excerptFor('one::spans.py::café'));
        render(
            <>
                <NodeInfoPanel />
                <SourcePanel />
            </>,
        );
        fireEvent.click(screen.getByRole('button', { name: 'View source' }));
        await screen.findByRole('group', { name: 'Source excerpt' });

        expect(useTreeStore.getState().expandedIds.has('one::spans.py')).toBe(true);
        expect(useTreeStore.getState().selectedNodeId).toBe('one::spans.py::café');
        expect(useTreeStore.getState().searchQuery).toBe('café');
        expect(useImpactStore.getState().analyzedNodeId).toBe('one::spans.py::café');

        fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
        expect(useSourceStore.getState().nodeId).toBeNull();
        expect(useTreeStore.getState().searchQuery).toBe('café');
        expect(useImpactStore.getState().analyzedNodeId).toBe('one::spans.py::café');
    });

    it('shows a stale file without the old excerpt and retries', async () => {
        vi.spyOn(api, 'getSource')
            .mockRejectedValueOnce(new ApiError(409, 'File changed since it was indexed', {
                code: 'stale_source',
                retryable: true,
                revision: 1,
            }))
            .mockResolvedValueOnce(excerptFor('one::spans.py::café'));
        render(<SourcePanel />);
        await useSourceStore.getState().open('one::spans.py::café');
        expect(screen.getByText('File changed since it was indexed')).toBeInTheDocument();
        expect(screen.queryByText('@wrap')).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: 'Refresh source' }));
        await screen.findByRole('group', { name: 'Source excerpt' });
        expect(screen.getByText('@wrap')).toBeInTheDocument();
    });

    it('ignores another project and refetches when this project moves', async () => {
        const getSource = vi.spyOn(api, 'getSource')
            .mockResolvedValue(excerptFor('one::spans.py::café'));
        render(<SourcePanel />);
        await useSourceStore.getState().open('one::spans.py::café');
        await screen.findByText('rev 1');

        useSourceStore.getState().handleProjectRevision('other', 9);
        expect(useSourceStore.getState().excerpt?.revision).toBe(1);
        expect(getSource).toHaveBeenCalledTimes(1);

        getSource.mockResolvedValueOnce({
            ...excerptFor('one::spans.py::café'),
            revision: 2,
            text: FULL.replace('return inner()', 'return inner()  # é'),
        });
        useImpactStore.setState({ projectRevisions: { one: 2 } });
        useSourceStore.getState().handleProjectRevision('one', 2);
        await waitFor(() => {
            expect(screen.getByText('rev 2')).toBeInTheDocument();
        });
        expect(screen.getByText(/# é/)).toBeInTheDocument();
    });

    it('builds an editor link only for a safe checkout root', () => {
        expect(editorHref('/checkout', 'spans.py', 3, 0, 'def café('))
            .toBe('vscode://file/checkout/spans.py:3:1');
        expect(editorHref('', 'spans.py', 3, 0, 'def café(')).toBeNull();
        expect(editorHref('/checkout', '../secret.py', 3, 0, 'x')).toBeNull();
        expect(editorHref('relative', 'spans.py', 3, 0, 'x')).toBeNull();
    });

    it('restores focus when the panel closes', async () => {
        vi.spyOn(api, 'getSource').mockResolvedValue(excerptFor('one::spans.py::café'));
        render(
            <>
                <button type="button">Before</button>
                <SourcePanel />
            </>,
        );
        const before = screen.getByRole('button', { name: 'Before' });
        before.focus();
        await useSourceStore.getState().open('one::spans.py::café');
        await waitFor(() => {
            expect(document.activeElement).toBe(screen.getByRole('dialog'));
        });
        fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
        expect(document.activeElement).toBe(before);
    });
});
