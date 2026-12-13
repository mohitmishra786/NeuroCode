/**
 * TreeStore incremental graph-update tests (Phase 4).
 *
 * applyGraphUpdate must refresh only affected modules while preserving
 * selection, expanded branches and layout; refreshAfterReconnect must
 * recover missed events the same way.
 */

import { describe, it, expect, beforeEach, vi } from 'vitest';
import { useTreeStore } from './treeStore';
import type { GraphNode } from '@/types/graph.types';

const mocks = vi.hoisted(() => ({
    expandNode: vi.fn(),
    getRootNodes: vi.fn(),
    deleteChildren: vi.fn(),
    deleteNode: vi.fn(),
    clear: vi.fn(),
}));

const rootNodes: GraphNode[] = [
    { id: 'proj::pkg1', name: 'package1', type: 'package', childCount: 3 } as GraphNode,
    { id: 'proj::mod1', name: 'module1', type: 'module', childCount: 5 } as GraphNode,
];

const pkgChildren: GraphNode[] = [
    { id: 'proj::pkg1::cls1', name: 'Class1', type: 'class', childCount: 2 } as GraphNode,
    { id: 'proj::pkg1::fn1', name: 'function1', type: 'function', childCount: 0 } as GraphNode,
];

vi.mock('@/services/api', () => ({
    api: {
        getRootNodes: (...args: unknown[]) => mocks.getRootNodes(...args),
        expandNode: (...args: unknown[]) => mocks.expandNode(...args),
        getNodeAncestors: vi.fn().mockResolvedValue([]),
        search: vi.fn().mockResolvedValue({ results: [] }),
    },
}));

vi.mock('@/services/cache', () => ({
    cache: {
        init: vi.fn().mockResolvedValue(undefined),
        getChildren: vi.fn().mockResolvedValue(null),
        setChildren: vi.fn().mockResolvedValue(undefined),
        setNodes: vi.fn().mockResolvedValue(undefined),
        deleteChildren: (...args: unknown[]) => mocks.deleteChildren(...args),
        deleteNode: (...args: unknown[]) => mocks.deleteNode(...args),
        clear: (...args: unknown[]) => mocks.clear(...args),
    },
}));

async function freshStore() {
    mocks.getRootNodes.mockResolvedValue(rootNodes);
    mocks.expandNode.mockResolvedValue({ children: pkgChildren, outgoing: [] });
    mocks.deleteChildren.mockResolvedValue(undefined);
    mocks.deleteNode.mockResolvedValue(undefined);
    mocks.clear.mockResolvedValue(undefined);
    useTreeStore.getState().reset();
    await useTreeStore.getState().loadRootNodes();
}

describe('applyGraphUpdate', () => {
    beforeEach(freshStore);

    it('re-expands affected branches and preserves selection', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');
        store.selectNode('proj::pkg1::fn1');
        expect(useTreeStore.getState().selectedNodeId).toBe('proj::pkg1::fn1');

        // The server now reports different children for pkg1.
        mocks.expandNode.mockResolvedValue({
            children: [
                ...pkgChildren,
                { id: 'proj::pkg1::fn2', name: 'function2', type: 'function', childCount: 0 } as GraphNode,
            ],
            outgoing: [],
        });

        await useTreeStore.getState().applyGraphUpdate(['proj::pkg1'], 7);

        const after = useTreeStore.getState();
        expect(after.graphRevision).toBe(7);
        // Branch was refreshed with the new child.
        expect(after.expandedIds.has('proj::pkg1')).toBe(true);
        expect(after.nodeCache.has('proj::pkg1::fn2')).toBe(true);
        // Selection survived.
        expect(after.selectedNodeId).toBe('proj::pkg1::fn1');
        // Targeted cache invalidation ran.
        expect(mocks.deleteChildren).toHaveBeenCalledWith('proj::pkg1');
        expect(mocks.deleteChildren).toHaveBeenCalledWith('__root__');
    });

    it('drops selection when the selected node disappears', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');
        store.selectNode('proj::pkg1::fn1');

        mocks.expandNode.mockResolvedValue({
            children: [
                { id: 'proj::pkg1::cls1', name: 'Class1', type: 'class', childCount: 2 } as GraphNode,
            ],
            outgoing: [],
        });

        await useTreeStore.getState().applyGraphUpdate(['proj::pkg1'], 8);

        const after = useTreeStore.getState();
        expect(after.selectedNodeId).toBeNull();
        expect(after.breadcrumbPath).toEqual([]);
    });

    it('leaves unrelated branches untouched', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');
        const nodesBefore = useTreeStore.getState().nodes.map(n => n.id);

        mocks.expandNode.mockClear();
        await useTreeStore.getState().applyGraphUpdate(['proj::mod1'], 9);

        // pkg1 was not affected: no re-expansion of pkg1, its children remain.
        const after = useTreeStore.getState();
        expect(after.nodeCache.has('proj::pkg1::fn1')).toBe(true);
        expect(after.nodes.map(n => n.id)).toEqual(nodesBefore);
    });
});

describe('refreshAfterReconnect', () => {
    beforeEach(freshStore);

    it('recovers missed events while preserving selection and expansions', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');
        store.selectNode('proj::pkg1::fn1');

        mocks.expandNode.mockClear();
        await useTreeStore.getState().refreshAfterReconnect(12);

        const after = useTreeStore.getState();
        expect(after.graphRevision).toBe(12);
        expect(mocks.clear).toHaveBeenCalled();
        // The branch was re-expanded with fresh data.
        expect(mocks.expandNode).toHaveBeenCalledWith('proj::pkg1');
        expect(after.expandedIds.has('proj::pkg1')).toBe(true);
        expect(after.nodeCache.has('proj::pkg1::fn1')).toBe(true);
        // Selection survived the recovery.
        expect(after.selectedNodeId).toBe('proj::pkg1::fn1');
    });
});
