/**
 * NeuroCode Tree Store
 *
 * Zustand store for tree-based graph visualization with lazy loading.
 * Designed for ReactFlow with dagre layout.
 */

import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import { Node, Edge, NodeChange, EdgeChange, applyNodeChanges, applyEdgeChanges } from 'reactflow';
import { api } from '@/services/api';
import { cache } from '@/services/cache';
import { GraphNode, EdgeType, NODE_TYPE_CIRCLE } from '@/types/graph.types';
import { ApiError } from '@/types/errors';
import { NODE_COLORS } from '@/constants/nodeColors';

export { NODE_COLORS };

// Tree node with visual properties
export interface TreeNode extends GraphNode {
    parentId?: string;
    depth: number;
    x?: number;
    y?: number;
}

// Build parent-to-children mapping for efficient descendant lookups
function buildParentMap(nodeCache: ReadonlyMap<string, TreeNode>): Map<string, string[]> {
    const parentMap = new Map<string, string[]>();
    for (const [, node] of nodeCache) {
        if (node.parentId) {
            const children = parentMap.get(node.parentId) ?? [];
            children.push(node.id);
            parentMap.set(node.parentId, children);
        }
    }
    return parentMap;
}

// Find all descendants using parent-to-children mapping (O(D) instead of O(D*C))
function findDescendants(nodeId: string, parentMap: Map<string, string[]>): Set<string> {
    const descendants = new Set<string>();
    const queue = [nodeId];

    while (queue.length > 0) {
        const currentId = queue.shift()!;
        const children = parentMap.get(currentId) ?? [];

        for (const childId of children) {
            if (!descendants.has(childId)) {
                descendants.add(childId);
                queue.push(childId);
            }
        }
    }

    return descendants;
}

// Expansion attempt tracking for infinite loop prevention
const expansionAttempts = new Map<string, { count: number; lastAt: number }>();
const MAX_EXPANSION_ATTEMPTS = 3;
const EXPANSION_COOLDOWN_MS = 5000;

// Search request tracking for race condition prevention
let searchRequestId = 0;

// NODE_COLORS re-exported from @/constants/nodeColors (single source of truth)

interface TreeState {
    /**
     * ReactFlow nodes for rendering the graph visualization.
     */
    readonly nodes: readonly Node[];

    /**
     * ReactFlow edges representing relationships between nodes.
     */
    readonly edges: readonly Edge[];

    /**
     * Local cache of all loaded tree nodes, keyed by node ID.
     * Used for efficient node lookups and lazy loading.
     */
    readonly nodeCache: ReadonlyMap<string, TreeNode>;

    /**
     * Set of node IDs that have been expanded to show children.
     */
    readonly expandedIds: ReadonlySet<string>;

    /**
     * Currently selected node ID, or null if no selection.
     */
    readonly selectedNodeId: string | null;

    /**
     * Currently hovered node ID, or null if no hover.
     */
    readonly hoveredNodeId: string | null;

    /**
     * Array of nodes forming the breadcrumb path from root to selected node.
     */
    readonly breadcrumbPath: readonly TreeNode[];

    /**
     * Whether the store is currently loading data.
     */
    readonly isLoading: boolean;

    /**
     * Set of node IDs currently being expanded (for loading indicators).
     */
    readonly isExpanding: ReadonlySet<string>;

    /**
     * Error message if an error occurred, or null if no error.
     */
    readonly error: string | null;

    /**
     * Whether the browser is online and network requests can be made.
     */
    readonly isOnline: boolean;

    /**
     * Last graph revision seen from the backend (null before first contact).
     */
    readonly graphRevision: number | null;

    /**
     * Apply an incremental graph update without resetting the view.
     * @param affectedIds - Canonical module IDs touched by the update
     * @param revision - Committed graph revision
     */
    readonly applyGraphUpdate: (affectedIds: readonly string[], revision: number) => Promise<void>;

    /**
     * Recover after a reconnect with missed events: invalidate all caches
     * and re-expand current branches while preserving selection and layout.
     * @param revision - Latest committed graph revision
     */
    readonly refreshAfterReconnect: (revision: number) => Promise<void>;

    /**
     * Current search query text.
     */
    readonly searchQuery: string;

    /**
     * Array of search results matching the current query.
     */
    readonly searchResults: readonly GraphNode[];

    /**
     * Load root nodes from cache or API.
     * Initializes the node cache and sets up the initial graph state.
     */
    readonly loadRootNodes: () => Promise<void>;

    /**
     * Expand a node to load and display its children.
     * @param nodeId - The ID of the node to expand
     */
    readonly expandNode: (nodeId: string) => Promise<void>;

    /**
     * Collapse a node, hiding its children and descendants.
     * @param nodeId - The ID of the node to collapse
     */
    readonly collapseNode: (nodeId: string) => void;

    /**
     * Toggle the expanded state of a node.
     * @param nodeId - The ID of the node to toggle
     */
    readonly toggleNode: (nodeId: string) => Promise<void>;

    /**
     * Select a node, updating the breadcrumb path.
     * @param nodeId - The ID of the node to select, or null to deselect
     */
    readonly selectNode: (nodeId: string | null) => void;

    /**
     * Set the currently hovered node.
     * @param nodeId - The ID of the node being hovered, or null to clear
     */
    readonly hoverNode: (nodeId: string | null) => void;

    /**
     * Focus on a specific node by loading its ancestors and expanding the path.
     * @param nodeId - The ID of the node to focus on
     */
    readonly focusNode: (nodeId: string) => Promise<void>;

    /**
     * Handle changes to ReactFlow nodes (selection, expansion, etc.).
     * @param changes - Array of node changes from ReactFlow
     */
    readonly onNodesChange: (changes: readonly NodeChange[]) => void;

    /**
     * Handle changes to ReactFlow edges.
     * @param changes - Array of edge changes from ReactFlow
     */
    readonly onEdgesChange: (changes: readonly EdgeChange[]) => void;

    /**
     * Set the current search query.
     * @param query - The search query string
     */
    readonly setSearchQuery: (query: string) => void;

    /**
     * Perform a search for nodes matching the query.
     * @param query - The search query string
     */
    readonly search: (query: string) => Promise<void>;

    /**
     * Navigate to a search result and clear the search.
     * @param nodeId - The ID of the node to navigate to
     */
    readonly navigateToSearchResult: (nodeId: string) => Promise<void>;

    /**
     * Get a node from the cache by ID.
     * @param nodeId - The ID of the node to retrieve
     * @returns The tree node, or undefined if not found
     */
    readonly getNode: (nodeId: string) => TreeNode | undefined;

    /**
     * Check if a node is currently expanded.
     * @param nodeId - The ID of the node to check
     * @returns True if the node is expanded
     */
    readonly isExpanded: (nodeId: string) => boolean;

    /**
     * Reset the store to its initial state, clearing all data.
     */
    readonly reset: () => void;
}

// Convert API node to TreeNode
function toTreeNode(node: GraphNode, parentId?: string, depth: number = 0): TreeNode {
    return {
        ...node,
        parentId,
        depth,
    };
}

// Unique ID generator for cases where backend may return duplicates
let idCounter = 0;
function generateUniqueId(baseId: string): string {
    return `${baseId}_${++idCounter}`;
}

// Check if ID already exists in cache
function isIdUnique(id: string, nodeCache: ReadonlyMap<string, TreeNode>): boolean {
    return !nodeCache.has(id);
}

// Convert TreeNode to ReactFlow Node
function toReactFlowNode(node: TreeNode, isExpanded: boolean, isSelected: boolean): Node {
    return {
        id: node.id,
        type: NODE_TYPE_CIRCLE,
        position: { x: node.x || 0, y: node.y || 0 },
        // Drive React Flow's own selection state so programmatic
        // selection (restore after live updates) is visually identical
        // to a user click.
        selected: isSelected,
        data: {
            label: node.name,
            nodeType: node.type,
            childCount: node.childCount,
            isExpanded,
            isSelected,
            qualifiedName: node.qualifiedName,
            docstring: node.docstring,
            isAsync: node.isAsync,
            complexity: node.complexity,
        },
    };
}

// Edge color mapping for edge types
const EDGE_COLORS: Record<EdgeType, string> = {
    contains: '#64748b',
    calls: '#f59e0b',
    imports: '#6366f1',
    inherits: '#10b981',
};

// Create edge between nodes
function createEdge(sourceId: string, targetId: string, edgeType: EdgeType = 'contains'): Edge {
    const edgeColor = EDGE_COLORS[edgeType];
    return {
        id: `${sourceId}->${targetId}`,
        source: sourceId,
        target: targetId,
        type: 'smoothstep',
        animated: edgeType === 'calls',
        style: {
            stroke: edgeColor,
            strokeWidth: edgeType === 'contains' ? 2 : 1.5,
            strokeDasharray: edgeType === 'imports' ? '5,5' : undefined,
        },
        markerEnd: {
            type: 'arrowclosed',
            color: edgeColor,
        } as Edge['markerEnd'],
        data: { edgeType },
    };
}

export const useTreeStore = create<TreeState>()(
    persist(
        (set, get) => ({
            nodes: [],
            edges: [],
            nodeCache: new Map(),
            expandedIds: new Set(),
            selectedNodeId: null,
            hoveredNodeId: null,
            breadcrumbPath: [],
            isLoading: false,
            isExpanding: new Set(),
            error: null,
            searchQuery: '',
            searchResults: [],
            isOnline: typeof navigator !== 'undefined' ? navigator.onLine : true,
            graphRevision: null,

    applyGraphUpdate: async (affectedIds: readonly string[], revision: number) => {
        await enqueueLiveUpdate(async () => {
            const { nodeCache, nodes, edges, expandedIds, selectedNodeId } = get();
            set({ graphRevision: revision });

            if (affectedIds.length === 0) return;
            const affected = new Set(affectedIds);

            // 1. Targeted invalidation: the affected modules, their cached
            //    symbol subtrees, and the cached child listings of their
            //    parent packages (a renamed/deleted module must not
            //    reappear from a stale package listing).
            const symbolIds = new Set<string>();
            for (const id of affected) {
                for (const key of nodeCache.keys()) {
                    if (key.startsWith(id + '::')) symbolIds.add(key);
                }
            }
            const parentIds = new Set<string>();
            for (const id of affected) {
                const parent = nodeCache.get(id)?.parentId;
                if (parent) parentIds.add(parent);
            }
            // New files have no nodeCache entry, so their owning package
            // cannot be derived from parentId. Derive ancestor IDs from
            // the affected ID itself: a module added under an expanded
            // package must appear there.
            const ancestorIds = new Set<string>();
            for (const id of affected) {
                const sep = id.lastIndexOf('/');
                let current = id.substring(0, sep);
                while (current.length > 0) {
                    ancestorIds.add(current);
                    const next = current.lastIndexOf('/');
                    current = next > 0 ? current.substring(0, next) : '';
                }
            }
            for (const id of affected) {
                await cache.deleteChildren(id).catch(console.error);
            }
            for (const id of parentIds) {
                await cache.deleteChildren(id).catch(console.error);
            }
            // Ancestor packages derived from new files' IDs also need
            // their cached child listings dropped, or their re-expansion
            // would serve stale children from IndexedDB.
            for (const id of ancestorIds) {
                await cache.deleteChildren(id).catch(console.error);
            }
            for (const id of symbolIds) {
                await cache.deleteNode(id).catch(console.error);
            }
            await cache.deleteChildren('__root__').catch(console.error);

            // 2. Remove the affected subtrees from the local cache and the
            //    rendered graph (the affected modules themselves stay
            //    rendered; their existence is verified below).
            const parentMap = buildParentMap(nodeCache);
            const removeIds = new Set<string>(symbolIds);
            for (const id of affected) {
                for (const childId of findDescendants(id, parentMap)) {
                    removeIds.add(childId);
                }
            }
            const newNodeCache = new Map(nodeCache);
            removeIds.forEach(id => newNodeCache.delete(id));

            const newNodes = nodes.filter(n => !removeIds.has(n.id));
            const newEdges = edges.filter(
                e => !removeIds.has(e.source) && !removeIds.has(e.target),
            );

            const newExpandedIds = new Set(expandedIds);
            const removedExpanded = Array.from(expandedIds).filter(id => removeIds.has(id));
            const affectedExpanded = Array.from(expandedIds).filter(id => affected.has(id));
            const affectedParents = Array.from(expandedIds).filter(
                id => (parentIds.has(id) || ancestorIds.has(id)) && !affected.has(id),
            );
            const reExpandOrder = [
                ...affectedParents,
                ...affectedExpanded,
                ...removedExpanded.filter(id => !affected.has(id)),
            ];
            for (const id of removeIds) newExpandedIds.delete(id);
            for (const id of affected) newExpandedIds.delete(id);
            // Every deliberately re-expanded node leaves the expanded set
            // first: expandNode refuses to run for already-expanded ids.
            for (const id of reExpandOrder) newExpandedIds.delete(id);

            set({
                nodeCache: newNodeCache,
                nodes: newNodes,
                edges: newEdges,
                expandedIds: newExpandedIds,
            });

            // 3. Re-expand with fresh data, parents first (so renamed or
            //    added children appear under their packages), then the
            //    affected modules, then any nested branches that were
            //    expanded below them. Every re-expanded node drops its
            //    currently rendered subtree first — expandNode appends,
            //    so skipping the collapse would duplicate children.
            for (const id of reExpandOrder) {
                expansionAttempts.delete(id); // deliberate refresh, not a loop
                get().collapseNode(id);
                // The node's own outgoing edges (CALLS/IMPORTS from this
                // node) are re-created from the fresh expansion; collapse
                // only removes descendant edges.
                const current = get();
                set({ edges: current.edges.filter(e => e.source !== id) });
                await get().expandNode(id);
            }

            // 4. Existence check for affected modules that are rendered but
            //    were not re-expanded: a renamed or deleted file is pruned
            //    (only on an authoritative 404, never on a network error).
            for (const id of affected) {
                if (!get().nodeCache.has(id)) continue; // never rendered
                if (reExpandOrder.includes(id)) continue; // already fresh
                try {
                    await api.getNode(id);
                } catch (error) {
                    if (!(error instanceof ApiError) || error.status !== 404) continue;
                    // Node no longer exists server-side: prune it.
                    const current = get();
                    const prunedCache = new Map(current.nodeCache);
                    prunedCache.delete(id);
                    set({
                        nodeCache: prunedCache,
                        nodes: current.nodes.filter(n => n.id !== id),
                        edges: current.edges.filter(
                            e => e.source !== id && e.target !== id,
                        ),
                    });
                }
            }

            // 5. Root reconciliation: prune vanished roots (rendering and
            //    cache) and add newly discovered ones.
            await reconcileRoots();

            // 6. Selection survives if the node still exists.
            restoreSelection(selectedNodeId);
        });
    },

    refreshAfterReconnect: async (revision: number) => {
        await enqueueLiveUpdate(async () => {
            const { expandedIds, selectedNodeId, nodes, nodeCache } = get();
            set({ graphRevision: revision });

            // Conservative recovery for missed events: invalidate everything.
            await cache.clear().catch(console.error);

            const previousExpanded = Array.from(expandedIds);
            set({ expandedIds: new Set() });

            // Reload root data while preserving existing positions. The
            // node cache is rebuilt from scratch: keeping stale entries
            // would make every re-expansion allocate duplicate-suffixed
            // IDs and break selection/expand-state restoration.
            try {
                const rootNodes = await api.getRootNodes();
                await cache.setChildren('__root__', rootNodes);
                await cache.setNodes(rootNodes);
                const positions = new Map(nodes.map(n => [n.id, n.position] as const));
                const newNodeCache = new Map<string, TreeNode>();
                rootNodes.forEach((root, index) => {
                    const previous = nodeCache.get(root.id);
                    newNodeCache.set(root.id, {
                        ...root,
                        depth: 0,
                        x: positions.get(root.id)?.x
                            ?? previous?.x
                            ?? (index % 4) * 200,
                        y: positions.get(root.id)?.y
                            ?? previous?.y
                            ?? Math.floor(index / 4) * 150,
                    });
                });
                set({
                    nodeCache: newNodeCache,
                    nodes: Array.from(newNodeCache.values())
                        .filter(n => n.depth === 0)
                        .map(n => toReactFlowNode(
                            n,
                            get().expandedIds.has(n.id),
                            n.id === selectedNodeId,
                        )),
                    edges: [],
                });
            } catch (error) {
                set({ error: error instanceof Error ? error.message : 'Reconnect refresh failed' });
                return;
            }

            // Re-expand previous branches (parents before children).
            for (const id of previousExpanded) {
                expansionAttempts.delete(id); // deliberate refresh
                await get().expandNode(id);
            }

            // Restore selection if it survived.
            restoreSelection(selectedNodeId);
        });
    },

    loadRootNodes: async () => {
        // Check online status before making network requests
        if (typeof navigator !== 'undefined' && !navigator.onLine) {
            set({ 
                isLoading: false, 
                error: 'You are offline. Some features may be unavailable.',
                isOnline: false,
            });
            return;
        }

        set({ isLoading: true, error: null, isOnline: true });
        
        try {
            // Initialize cache
            await cache.init();
            
            // Try to get cached root nodes first
            let rootNodes = await cache.getChildren('__root__');
            
            if (!rootNodes) {
                // Fetch from API if not cached
                rootNodes = await api.getRootNodes();
                // Cache the root nodes
                await cache.setChildren('__root__', rootNodes);
                await cache.setNodes(rootNodes);
            }
            
            const newNodeCache = new Map<string, TreeNode>();
            const nodes: Node[] = [];
            const seenIds = new Set<string>();
            const duplicateIds: string[] = [];
            
            rootNodes.forEach((node, index) => {
                let nodeId = node.id;
                
                // Check for duplicate ID
                if (!isIdUnique(nodeId, newNodeCache)) {
                    if (!seenIds.has(nodeId)) {
                        duplicateIds.push(nodeId);
                    }
                    nodeId = generateUniqueId(node.id);
                }
                
                const treeNode = toTreeNode({ ...node, id: nodeId }, undefined, 0);
                // Initial grid layout for root nodes
                treeNode.x = (index % 4) * 200;
                treeNode.y = Math.floor(index / 4) * 150;
                newNodeCache.set(nodeId, treeNode);
                nodes.push(toReactFlowNode(treeNode, false, false));
                seenIds.add(nodeId);
            });
            
            // Log duplicates for debugging
            if (duplicateIds.length > 0) {
                console.warn('[TreeStore] Duplicate root node IDs detected and fixed:', duplicateIds);
            }
            
            set({
                nodeCache: newNodeCache,
                nodes,
                edges: [],
                isLoading: false,
            });
        } catch (error) {
            set({
                error: error instanceof Error ? error.message : 'Failed to load root nodes',
                isLoading: false,
            });
        }
    },

    expandNode: async (nodeId: string) => {
        const { nodeCache, expandedIds, isExpanding, selectedNodeId } = get();

        // Prevent infinite expansion loops (reset window after cooldown)
        const now = Date.now();
        const attemptMeta = expansionAttempts.get(nodeId);
        if (attemptMeta && now - attemptMeta.lastAt < EXPANSION_COOLDOWN_MS) {
            if (attemptMeta.count >= MAX_EXPANSION_ATTEMPTS) {
                console.warn(`[TreeStore] Expansion blocked for ${nodeId} - too many attempts`);
                return;
            }
            expansionAttempts.set(nodeId, { count: attemptMeta.count + 1, lastAt: now });
        } else {
            expansionAttempts.set(nodeId, { count: 1, lastAt: now });
        }

        if (expandedIds.has(nodeId) || isExpanding.has(nodeId)) {
            return;
        }

        // Check online status before making network requests
        if (typeof navigator !== 'undefined' && !navigator.onLine) {
            const cachedChildren = await cache.getChildren(nodeId);
            if (cachedChildren && cachedChildren.length > 0) {
                set({ isOnline: false, error: 'You are offline. Using cached data.' });
            } else {
                set({
                    isOnline: false,
                    error: 'You are offline and this data is not cached.',
                    isExpanding: new Set([...isExpanding].filter(id => id !== nodeId)),
                });
                return;
            }
        }
        
        // Mark as expanding
        set({ isExpanding: new Set([...isExpanding, nodeId]) });
        
        try {
            // Try to get cached children first
            const cachedChildren = await cache.getChildren(nodeId);
            let result: { children: GraphNode[]; outgoing: Array<{ id: string; edgeType: string }> };
            
            if (cachedChildren && cachedChildren.length > 0) {
                // Use cached data
                result = { children: cachedChildren, outgoing: [] };
            } else {
                // Fetch from API
                result = await api.expandNode(nodeId);
                
                // Cache the children
                if (result.children.length > 0) {
                    await cache.setChildren(nodeId, result.children);
                    await cache.setNodes(result.children);
                }
            }
            
            const parentNode = nodeCache.get(nodeId);
            const parentDepth = parentNode?.depth ?? 0;
            
            if (!result.children.length && !result.outgoing.length) {
                // No children, just mark as expanded
                set(state => ({
                    expandedIds: new Set([...state.expandedIds, nodeId]),
                    isExpanding: new Set([...state.isExpanding].filter(id => id !== nodeId)),
                }));
                return;
            }
            
            const newNodeCache = new Map(nodeCache);
            const newNodes: Node[] = [];
            const newEdges: Edge[] = [];
            
            // Track seen IDs to detect duplicates
            const seenIds = new Set<string>();
            const duplicateIds: string[] = [];

            // Add children (do not shadow parent nodeId)
            const parentId = nodeId;
            result.children.forEach((child, index) => {
                let childId = child.id;

                // Check for duplicate ID
                if (!isIdUnique(childId, newNodeCache)) {
                    if (!seenIds.has(childId)) {
                        duplicateIds.push(childId);
                    }
                    childId = generateUniqueId(child.id);
                }

                const treeNode = toTreeNode({ ...child, id: childId }, parentId, parentDepth + 1);
                const parentX = parentNode?.x ?? 0;
                const parentY = parentNode?.y ?? 0;
                treeNode.x = parentX + (index - result.children.length / 2) * 150;
                treeNode.y = parentY + 120;

                newNodeCache.set(childId, treeNode);
                newNodes.push(toReactFlowNode(treeNode, false, childId === selectedNodeId));
                newEdges.push(createEdge(parentId, childId, 'contains'));
                seenIds.add(childId);
            });

            if (duplicateIds.length > 0) {
                console.warn('[TreeStore] Duplicate node IDs detected and fixed:', duplicateIds);
            }

            // Add outgoing connections (calls, imports, inherits)
            result.outgoing.forEach((connection) => {
                if (newNodeCache.has(connection.id) || nodeCache.has(connection.id)) {
                    const edgeType = connection.edgeType.toLowerCase() as EdgeType;
                    newEdges.push(createEdge(parentId, connection.id, edgeType));
                }
            });

            set(state => ({
                nodeCache: newNodeCache,
                nodes: [...state.nodes, ...newNodes],
                edges: [...state.edges, ...newEdges],
                expandedIds: new Set([...state.expandedIds, parentId]),
                isExpanding: new Set([...state.isExpanding].filter(id => id !== parentId)),
            }));
            
        } catch (error) {
            set(state => ({
                error: error instanceof Error ? error.message : 'Failed to expand node',
                isExpanding: new Set([...state.isExpanding].filter(id => id !== nodeId)),
            }));
        }
    },

    collapseNode: (nodeId: string) => {
        const { expandedIds, nodeCache, selectedNodeId } = get();
        
        if (!expandedIds.has(nodeId)) {
            return;
        }
        
        // Build parent-to-children mapping for efficient descendant lookup
        const parentMap = buildParentMap(nodeCache);
        
        // Find descendants using efficient O(D) algorithm
        const descendantIds = findDescendants(nodeId, parentMap);
        
        // Remove descendants from cache and nodes
        const newNodeCache = new Map(nodeCache);
        descendantIds.forEach(id => newNodeCache.delete(id));
        
        const newExpandedIds = new Set(expandedIds);
        newExpandedIds.delete(nodeId);
        descendantIds.forEach(id => newExpandedIds.delete(id));
        
        // Clear selectedNodeId if the selected node is being removed
        const shouldClearSelection = selectedNodeId !== null && descendantIds.has(selectedNodeId);
        
        set(state => ({
            nodeCache: newNodeCache,
            nodes: state.nodes.filter(n => !descendantIds.has(n.id)),
            edges: state.edges.filter(e => !descendantIds.has(e.target) && !descendantIds.has(e.source)),
            expandedIds: newExpandedIds,
            selectedNodeId: shouldClearSelection ? null : state.selectedNodeId,
        }));
    },

    toggleNode: async (nodeId: string) => {
        const { expandedIds, expandNode, collapseNode } = get();
        if (expandedIds.has(nodeId)) {
            collapseNode(nodeId);
        } else {
            await expandNode(nodeId);
        }
    },

    selectNode: (nodeId: string | null) => {
        const { nodeCache } = get();
        
        // Validate that the node exists if not null
        if (nodeId !== null && !nodeCache.has(nodeId)) {
            console.warn('[TreeStore] Attempted to select non-existent node:', nodeId);
            set({ selectedNodeId: null });
            return;
        }
        
        // Update node selection state
        const updatedNodes = get().nodes.map(node => ({
            ...node,
            data: {
                ...node.data,
                isSelected: node.id === nodeId,
            },
        }));
        
        // Build breadcrumb path - with safety checks
        const breadcrumbPath: TreeNode[] = [];
        if (nodeId) {
            const visitedIds = new Set<string>();
            let currentNode = nodeCache.get(nodeId);
            
            while (currentNode) {
                // Prevent infinite loops from circular references
                if (visitedIds.has(currentNode.id)) {
                    console.warn('[TreeStore] Circular reference detected in breadcrumb path');
                    break;
                }
                visitedIds.add(currentNode.id);
                
                // Safety check for deeply nested paths (cap before pushing)
                if (breadcrumbPath.length >= 1000) {
                    console.warn('[TreeStore] Breadcrumb path exceeds maximum depth');
                    break;
                }

                breadcrumbPath.unshift(currentNode);

                if (!currentNode.parentId) break;
                currentNode = nodeCache.get(currentNode.parentId);
            }
        }
        
        set({
            selectedNodeId: nodeId,
            nodes: updatedNodes,
            breadcrumbPath,
        });
    },

    hoverNode: (nodeId: string | null) => {
        set({ hoveredNodeId: nodeId });
    },

    focusNode: async (nodeId: string) => {
        const { nodeCache, expandNode, selectNode } = get();
        
        // If node is already in cache, just select it
        if (nodeCache.has(nodeId)) {
            selectNode(nodeId);
            return;
        }
        
        // Otherwise, try to load the path to this node
        try {
            const ancestors = await api.getNodeAncestors(nodeId);
            
            // Expand each ancestor in order
            for (const ancestor of ancestors) {
                if (!nodeCache.has(ancestor.id)) {
                    // Node not loaded yet, expand its parent
                    const parentNode = ancestors.find(a => 
                        nodeCache.get(ancestor.id)?.parentId === a.id
                    );
                    if (parentNode) {
                        await expandNode(parentNode.id);
                    }
                }
            }
            
            // Finally, expand the direct parent and select the node
            const directParent = ancestors[ancestors.length - 1];
            if (directParent) {
                await expandNode(directParent.id);
            }
            
            selectNode(nodeId);
        } catch (error) {
            set({
                error: error instanceof Error ? error.message : 'Failed to focus node',
            });
        }
    },

    onNodesChange: (changes: readonly NodeChange[]) => {
        // Pass arrays without extra copy of nodes/edges so React Flow can
        // reuse referential equality where possible (CodeRabbit perf note).
        set(state => ({
            nodes: applyNodeChanges(changes as NodeChange[], state.nodes as Node[]),
        }));
    },

    onEdgesChange: (changes: readonly EdgeChange[]) => {
        set(state => ({
            edges: applyEdgeChanges(changes as EdgeChange[], state.edges as Edge[]),
        }));
    },

    setSearchQuery: (query: string) => {
        set({ searchQuery: query });
    },

    search: async (query: string) => {
        const currentRequestId = ++searchRequestId;
        
        if (!query.trim()) {
            // Only clear if this is the latest request
            if (currentRequestId === searchRequestId) {
                set({ searchResults: [], searchQuery: '' });
            }
            return;
        }
        
        // Check online status for search requests
        if (typeof navigator !== 'undefined' && !navigator.onLine) {
            set({
                searchQuery: query,
                isOnline: false,
                error: 'You are offline. Search results may be outdated.',
            });
            return;
        }
        
        set({ searchQuery: query });
        
        try {
            const response = await api.search(query);
            
            // Only update if this is still the latest request
            if (currentRequestId !== searchRequestId) {
                return;
            }
            
            // Convert SearchResult to GraphNode by adding missing fields
            const results: GraphNode[] = response.results.map(r => ({
                ...r,
                childCount: 0,
                isExpanded: false,
            }));
            set({ searchResults: results });
        } catch (error) {
            // Only handle error if this is still the latest request
            if (currentRequestId !== searchRequestId) {
                return;
            }
            
            console.error('Search failed:', error);
            set({ searchResults: [] });
        }
    },

    navigateToSearchResult: async (nodeId: string) => {
        const { focusNode } = get();
        
        // Cancel any pending search navigation by incrementing the search ID
        ++searchRequestId;
        
        await focusNode(nodeId);
        set({ searchQuery: '', searchResults: [] });
    },

    getNode: (nodeId: string) => {
        return get().nodeCache.get(nodeId);
    },

    isExpanded: (nodeId: string) => {
        return get().expandedIds.has(nodeId);
    },

    reset: () => {
        // Clear local cache as well
        cache.clear().catch(console.error);
        expansionAttempts.clear();
        searchRequestId = 0;

        set({
            nodes: [],
            edges: [],
            nodeCache: new Map(),
            expandedIds: new Set(),
            selectedNodeId: null,
            hoveredNodeId: null,
            breadcrumbPath: [],
            isLoading: false,
            isExpanding: new Set(),
            error: null,
            searchQuery: '',
            searchResults: [],
            graphRevision: null,
            isOnline: typeof navigator !== 'undefined' ? navigator.onLine : true,
        });
    },
}), {
    name: 'neurocode-tree-store',
    storage: createJSONStorage(() => localStorage),
    partialize: (state) => ({
        expandedIds: Array.from(state.expandedIds),
        selectedNodeId: state.selectedNodeId,
        breadcrumbPath: state.breadcrumbPath.map(node => ({
            id: node.id,
            name: node.name,
            type: node.type,
            qualifiedName: node.qualifiedName,
            parentId: node.parentId,
            depth: node.depth,
            childCount: node.childCount,
            isExpanded: node.isExpanded,
        })),
    }),
    merge: (persistedState: unknown, current: TreeState): TreeState => {
        const persisted = (persistedState ?? {}) as Partial<TreeState> & {
            expandedIds?: string[] | Set<string>;
            breadcrumbPath?: TreeNode[];
        };

        const expandedIds = persisted.expandedIds
            ? Array.isArray(persisted.expandedIds)
                ? new Set(persisted.expandedIds)
                : new Set(persisted.expandedIds)
            : current.expandedIds;

        const breadcrumbPath = Array.isArray(persisted.breadcrumbPath)
            ? persisted.breadcrumbPath
            : current.breadcrumbPath;

        return {
            ...current,
            ...persisted,
            expandedIds,
            breadcrumbPath,
        };
    },
}));

// Serialized live-update queue: consecutive graph updates apply strictly
// in arrival order, so a fast follow-up can never overwrite a newer state
// with stale data and every affected branch is reconciled.
let liveUpdateQueue: Promise<void> = Promise.resolve();

function enqueueLiveUpdate(run: () => Promise<void>): Promise<void> {
    const next = liveUpdateQueue.then(run, run);
    liveUpdateQueue = next.then(() => undefined, () => undefined);
    return next;
}

async function reconcileRoots(): Promise<void> {
    try {
        const rootNodes = await api.getRootNodes();
        await cache.setChildren('__root__', rootNodes);
        await cache.setNodes(rootNodes);
        const rootIds = new Set(rootNodes.map(r => r.id));

        const state = useTreeStore.getState();
        const newNodeCache = new Map(state.nodeCache);
        const renderedIds = new Set(state.nodes.map(n => n.id));
        const nextNodes = state.nodes.filter(n => {
            const depth = state.nodeCache.get(n.id)?.depth;
            return depth !== 0 || rootIds.has(n.id);
        });
        let changed = nextNodes.length !== state.nodes.length;

        // Drop vanished roots from the local cache.
        for (const [id, node] of newNodeCache) {
            if (node.depth === 0 && !rootIds.has(id)) {
                newNodeCache.delete(id);
                changed = true;
            }
        }

        // Add newly discovered roots (rendered + positioned).
        let appendIndex = nextNodes.length;
        for (const root of rootNodes) {
            if (renderedIds.has(root.id)) continue;
            const cached = newNodeCache.get(root.id);
            const x = cached?.x ?? (appendIndex % 4) * 200;
            const y = cached?.y ?? Math.floor(appendIndex / 4) * 150;
            appendIndex += 1;
            const treeNode = { ...root, depth: 0, x, y };
            newNodeCache.set(root.id, treeNode);
            nextNodes.push(toReactFlowNode(treeNode, false, root.id === state.selectedNodeId));
            changed = true;
        }

        // Refresh metadata of existing rendered roots (positions kept).
        for (const root of rootNodes) {
            const cached = newNodeCache.get(root.id);
            if (cached && renderedIds.has(root.id)) {
                newNodeCache.set(root.id, { ...root, depth: 0, x: cached.x, y: cached.y });
            }
        }

        if (changed) {
            useTreeStore.setState({ nodeCache: newNodeCache, nodes: nextNodes });
        }
    } catch {
        // Root reconciliation is best-effort; the next full reload recovers.
    }
}

function restoreSelection(selectedNodeId: string | null): void {
    if (selectedNodeId === null) return;
    const state = useTreeStore.getState();
    if (state.nodeCache.has(selectedNodeId)) {
        state.selectNode(selectedNodeId);
    } else {
        useTreeStore.setState({ selectedNodeId: null, breadcrumbPath: [] });
    }
}

// Online/offline event listeners
if (typeof window !== 'undefined') {
    window.addEventListener('online', () => {
        useTreeStore.setState({ isOnline: true, error: null });
    });
    
    window.addEventListener('offline', () => {
        useTreeStore.setState({ isOnline: false, error: 'You have gone offline. Changes will be synced when connection is restored.' });
    });
}

export default useTreeStore;
