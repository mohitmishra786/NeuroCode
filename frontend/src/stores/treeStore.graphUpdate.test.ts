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
    getNode: vi.fn(),
    getNodeAncestors: vi.fn(),
    search: vi.fn(),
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
        getNode: (...args: unknown[]) => mocks.getNode(...args),
        getNodeAncestors: (...args: unknown[]) => mocks.getNodeAncestors(...args),
        search: (...args: unknown[]) => mocks.search(...args),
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
    mocks.getNode.mockImplementation(async (id: string) => ({
        id, name: id, type: 'module', childCount: 0,
    }));
    mocks.getNodeAncestors.mockResolvedValue([]);
    mocks.search.mockResolvedValue({ results: [] });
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

describe('live reconciliation scenarios', () => {
    beforeEach(freshStore);

    it('adds newly created root modules to the rendered graph', async () => {
        const before = useTreeStore.getState().nodes.length;

        // The server now reports a brand new root module.
        mocks.getRootNodes.mockResolvedValue([
            ...rootNodes,
            { id: 'proj::fresh.py', name: 'fresh', type: 'module', childCount: 0 } as GraphNode,
        ]);
        await useTreeStore.getState().applyGraphUpdate(['proj::mod1'], 20);

        const after = useTreeStore.getState();
        expect(after.nodes.some(n => n.id === 'proj::fresh.py')).toBe(true);
        expect(after.nodes.length).toBe(before + 1);
        expect(after.nodeCache.has('proj::fresh.py')).toBe(true);
    });

    it('removes deleted roots from rendering and cache', async () => {
        // The server no longer reports mod1.
        mocks.getRootNodes.mockResolvedValue([rootNodes[0]]);
        await useTreeStore.getState().applyGraphUpdate(['proj::mod1'], 21);

        const after = useTreeStore.getState();
        expect(after.nodes.some(n => n.id === 'proj::mod1')).toBe(false);
        expect(after.nodeCache.has('proj::mod1')).toBe(false);
    });

    it('renders a brand-new file under its expanded package (no cache entry)', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');

        // A brand-new module has NO nodeCache entry; its parent must be
        // derived from the affected ID itself and re-expanded.
        mocks.expandNode.mockImplementation(async (id: string) => {
            if (id === 'proj::pkg1') {
                return {
                    children: [
                        { id: 'proj::pkg1::cls1', name: 'Class1', type: 'class', childCount: 2 } as GraphNode,
                        { id: 'proj::pkg1/newfile.py', name: 'newfile', type: 'module', childCount: 0 } as GraphNode,
                    ],
                    outgoing: [],
                };
            }
            return { children: [], outgoing: [] };
        });

        await useTreeStore.getState().applyGraphUpdate(['proj::pkg1/newfile.py'], 26);

        const after = useTreeStore.getState();
        expect(mocks.expandNode).toHaveBeenCalledWith('proj::pkg1');
        expect(after.expandedIds.has('proj::pkg1')).toBe(true);
        expect(after.nodeCache.has('proj::pkg1/newfile.py')).toBe(true);
    });

    it('shows new children under an expanded package after a rename', async () => {        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');

        // A file inside the package was renamed: the affected set contains
        // the old and the new module; the parent listing is refreshed.
        mocks.expandNode.mockImplementation(async (id: string) => {
            if (id === 'proj::pkg1') {
                return {
                    children: [
                        { id: 'proj::pkg1::cls1', name: 'Class1', type: 'class', childCount: 2 } as GraphNode,
                        { id: 'proj::pkg1::renamed.py', name: 'renamed', type: 'module', childCount: 0 } as GraphNode,
                    ],
                    outgoing: [],
                };
            }
            return { children: [], outgoing: [] };
        });
        mocks.getNode.mockImplementation(async (id: string) => {
            if (id === 'proj::pkg1::fn1') {
                const { ApiError } = await import('@/types/errors');
                throw new ApiError(404, 'Node not found');
            }
            return { id, name: id, type: 'module', childCount: 0 };
        });

        await useTreeStore.getState().applyGraphUpdate(
            ['proj::pkg1::fn1', 'proj::pkg1::renamed.py'], 22,
        );

        const after = useTreeStore.getState();
        // No duplicates: the old (deleted) child is gone, the new one shows.
        expect(after.nodes.filter(n => n.id === 'proj::pkg1::fn1')).toEqual([]);
        expect(after.nodes.some(n => n.id === 'proj::pkg1::renamed.py')).toBe(true);
        expect(after.expandedIds.has('proj::pkg1')).toBe(true);
    });

    it('keeps nested expanded branches expanded across a method edit', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');
        // Expand the class under the module (nested level).
        mocks.expandNode.mockImplementation(async (id: string) => {
            if (id === 'proj::pkg1') {
                return {
                    children: [
                        { id: 'proj::pkg1::cls1', name: 'Class1', type: 'class', childCount: 1 } as GraphNode,
                    ],
                    outgoing: [],
                };
            }
            if (id === 'proj::pkg1::cls1') {
                return {
                    children: [
                        { id: 'proj::pkg1::cls1::run', name: 'run', type: 'function', childCount: 0 } as GraphNode,
                    ],
                    outgoing: [],
                };
            }
            return { children: [], outgoing: [] };
        });
        await store.expandNode('proj::pkg1::cls1');
        expect(useTreeStore.getState().expandedIds.has('proj::pkg1::cls1')).toBe(true);

        // The module's file is edited (method changed server-side).
        await useTreeStore.getState().applyGraphUpdate(['proj::pkg1'], 23);

        const after = useTreeStore.getState();
        expect(after.expandedIds.has('proj::pkg1')).toBe(true);
        expect(after.expandedIds.has('proj::pkg1::cls1')).toBe(true);
        expect(after.nodeCache.has('proj::pkg1::cls1::run')).toBe(true);
    });

    it('serializes rapid consecutive updates into a correct final graph', async () => {
        const store = useTreeStore.getState();
        await store.expandNode('proj::pkg1');

        let round = 0;
        mocks.expandNode.mockImplementation(async (id: string) => {
            round += 1;
            return {
                children: [
                    ...pkgChildren,
                    {
                        id: `proj::pkg1::fn${round}`,
                        name: `function${round}`,
                        type: 'function',
                        childCount: 0,
                    } as GraphNode,
                ],
                outgoing: [],
            };
        });

        // Two updates arrive back to back; both must apply in order.
        const first = useTreeStore.getState().applyGraphUpdate(['proj::pkg1'], 24);
        const second = useTreeStore.getState().applyGraphUpdate(['proj::pkg1'], 25);
        await Promise.all([first, second]);

        const after = useTreeStore.getState();
        expect(after.graphRevision).toBe(25);
        // Both added children exist; no partial state survived.
        expect(after.nodeCache.has('proj::pkg1::fn1')).toBe(true);
        expect(after.nodeCache.has('proj::pkg1::fn2')).toBe(true);
    });
});
