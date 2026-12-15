/**
 * Graph Types Validation Tests
 */

import { describe, it, expect } from 'vitest';
import {
    isValidNodeType,
    isValidRelationshipType,
    isValidApiNode,
    isValidSearchResponse,
    isValidRootNodesResponse,
    isValidChildrenResponse,
    isValidAncestorsResponse,
    isValidSearchResult,
    isValidEdgeType,
    isValidGitUnresolvedChangeType,
    isValidGitUnresolvedChangeItem,
    parseApiNode,
    parseSearchResponse,
    parseRootNodesResponse,
    RELATIONSHIP_TYPE_VALUES,
    EDGE_TYPE_VALUES,
    GIT_UNRESOLVED_CHANGE_TYPES,
} from '../graph.types';
import { ApiNode, SearchResponse, RootNodesResponse, RelationshipType, EdgeType } from '../graph.types';

describe('isValidNodeType', () => {
    it('should return true for valid node types', () => {
        expect(isValidNodeType('package')).toBe(true);
        expect(isValidNodeType('module')).toBe(true);
        expect(isValidNodeType('class')).toBe(true);
        expect(isValidNodeType('function')).toBe(true);
        expect(isValidNodeType('variable')).toBe(true);
        expect(isValidNodeType('unknown')).toBe(true);
    });

    it('should return false for invalid node types', () => {
        expect(isValidNodeType('invalid')).toBe(false);
        expect(isValidNodeType('')).toBe(false);
        expect(isValidNodeType('PACKAGE')).toBe(false);
        expect(isValidNodeType(123 as unknown)).toBe(false);
        expect(isValidNodeType(null)).toBe(false);
        expect(isValidNodeType(undefined)).toBe(false);
        expect(isValidNodeType({}) as unknown).toBe(false);
        expect(isValidNodeType([]) as unknown).toBe(false);
    });
});

describe('isValidRelationshipType', () => {
    it('should return true for valid relationship types (lowercase, backend-aligned)', () => {
        expect(isValidRelationshipType('contains')).toBe(true);
        expect(isValidRelationshipType('imports')).toBe(true);
        expect(isValidRelationshipType('calls')).toBe(true);
        expect(isValidRelationshipType('instantiates')).toBe(true);
        expect(isValidRelationshipType('inherits')).toBe(true);
        expect(isValidRelationshipType('decorates')).toBe(true);
        expect(isValidRelationshipType('defines')).toBe(true);
        expect(isValidRelationshipType('uses')).toBe(true);
    });

    it('should return false for invalid relationship types', () => {
        expect(isValidRelationshipType('CONTAINS')).toBe(false);
        expect(isValidRelationshipType('invalid')).toBe(false);
        expect(isValidRelationshipType('')).toBe(false);
        expect(isValidRelationshipType(123 as unknown)).toBe(false);
    });
});

describe('isValidApiNode', () => {
    it('should return true for valid ApiNode', () => {
        const validNode: unknown = {
            id: 'test-id',
            name: 'TestNode',
            type: 'class',
            qualified_name: 'pkg.TestNode',
            line_number: 42,
            docstring: 'A test node',
            child_count: 5,
            is_async: true,
            is_method: false,
            is_abstract: true,
            complexity: 10,
            return_type: 'string',
            type_hint: 'str',
        };
        expect(isValidApiNode(validNode)).toBe(true);
    });

    it('should return true for minimal valid ApiNode', () => {
        const minimalNode: unknown = {
            id: 'test-id',
            name: 'TestNode',
            type: 'function',
            child_count: 0,
        };
        expect(isValidApiNode(minimalNode)).toBe(true);
    });

    it('should return false for invalid ApiNode', () => {
        expect(isValidApiNode(null)).toBe(false);
        expect(isValidApiNode(undefined)).toBe(false);
        expect(isValidApiNode('string' as unknown)).toBe(false);
        expect(isValidApiNode(123 as unknown)).toBe(false);
        expect(isValidApiNode({})).toBe(false);
        expect(isValidApiNode({ id: 123 })).toBe(false);
        expect(isValidApiNode({ id: 'test', name: 123 })).toBe(false);
        expect(isValidApiNode({ id: 'test', name: 'test', type: 'invalid' })).toBe(false);
        expect(isValidApiNode({ id: 'test', name: 'test', type: 'class', child_count: 'five' })).toBe(false);
    });

    it('should accept backend null optional fields (real /graph/root payload)', () => {
        // The FastAPI NodeResponse serializes absent optionals as null.
        const backendNode: unknown = {
            id: 'e2e-live::demo_pkg',
            name: 'demo_pkg',
            type: 'package',
            qualified_name: 'demo_pkg',
            line_number: null,
            docstring: 'Demo package.',
            child_count: 5,
            is_async: null,
            is_method: null,
            is_abstract: null,
            complexity: null,
            return_type: null,
            type_hint: null,
        };
        expect(isValidApiNode(backendNode)).toBe(true);
    });
});

describe('isValidSearchResult', () => {
    it('should return true for valid SearchResult', () => {
        const validResult: unknown = {
            id: 'test-id',
            name: 'TestSearch',
            type: 'function',
            qualified_name: 'pkg.TestSearch',
            line_number: 10,
            docstring: 'Search result',
            score: 0.95,
        };
        expect(isValidSearchResult(validResult)).toBe(true);
    });

    it('should return false for invalid SearchResult', () => {
        expect(isValidSearchResult(null)).toBe(false);
        expect(isValidSearchResult({ id: 'test', name: 'test', type: 'invalid' })).toBe(false);
        expect(isValidSearchResult({ id: 'test', name: 'test', type: 'class', score: 'high' })).toBe(false);
    });
});

describe('isValidSearchResponse', () => {
    it('should return true for valid SearchResponse', () => {
        const validResponse: unknown = {
            query: 'test',
            results: [
                { id: 'r1', name: 'Result1', type: 'class', score: 0.9 },
                { id: 'r2', name: 'Result2', type: 'function', score: 0.8 },
            ],
            total: 2,
        };
        expect(isValidSearchResponse(validResponse)).toBe(true);
    });

    it('should return false for invalid SearchResponse', () => {
        expect(isValidSearchResponse(null)).toBe(false);
        expect(isValidSearchResponse({ query: 'test', results: [], total: 0 })).toBe(true);
        expect(isValidSearchResponse({ query: 123, results: [], total: 0 })).toBe(false);
        expect(isValidSearchResponse({ query: 'test', results: [{ id: 1 }], total: 1 })).toBe(false);
    });
});

describe('isValidRootNodesResponse', () => {
    it('should return true for valid RootNodesResponse', () => {
        const validResponse: unknown = {
            nodes: [
                { id: 'n1', name: 'Node1', type: 'package', child_count: 5 },
                { id: 'n2', name: 'Node2', type: 'module', child_count: 10 },
            ],
            total: 2,
        };
        expect(isValidRootNodesResponse(validResponse)).toBe(true);
    });

    it('should return false for invalid RootNodesResponse', () => {
        expect(isValidRootNodesResponse(null)).toBe(false);
        expect(isValidRootNodesResponse({ nodes: [], total: 0 })).toBe(true);
        expect(isValidRootNodesResponse({ nodes: 'invalid', total: 0 })).toBe(false);
        expect(isValidRootNodesResponse({ nodes: [], total: 'zero' })).toBe(false);
    });
});

describe('isValidChildrenResponse', () => {
    it('should return true for valid ChildrenResponse', () => {
        const validResponse: unknown = {
            parent_id: 'parent-1',
            children: [
                { id: 'c1', name: 'Child1', type: 'class', child_count: 2 },
            ],
            total: 1,
        };
        expect(isValidChildrenResponse(validResponse)).toBe(true);
    });

    it('should return false for invalid ChildrenResponse', () => {
        expect(isValidChildrenResponse(null)).toBe(false);
        expect(isValidChildrenResponse({ parent_id: 'p1', children: [], total: 0 })).toBe(true);
        expect(isValidChildrenResponse({ parent_id: 123, children: [], total: 0 })).toBe(false);
    });
});

describe('isValidAncestorsResponse', () => {
    it('should return true for valid AncestorsResponse', () => {
        const validResponse: unknown = {
            node_id: 'node-1',
            ancestors: [
                { id: 'a1', name: 'Ancestor1', type: 'package', child_count: 5 },
            ],
        };
        expect(isValidAncestorsResponse(validResponse)).toBe(true);
    });

    it('should return false for invalid AncestorsResponse', () => {
        expect(isValidAncestorsResponse(null)).toBe(false);
        expect(isValidAncestorsResponse({ node_id: 'n1', ancestors: [] })).toBe(true);
        expect(isValidAncestorsResponse({ node_id: 123, ancestors: [] })).toBe(false);
    });
});

describe('parseApiNode', () => {
    it('should return parsed node for valid input', () => {
        const validNode = {
            id: 'test',
            name: 'Test',
            type: 'class' as const,
            child_count: 5,
        };
        const result = parseApiNode(validNode);
        expect(result).not.toBeNull();
        expect(result?.id).toBe('test');
    });

    it('should return null for invalid input', () => {
        expect(parseApiNode(null)).toBeNull();
        expect(parseApiNode({})).toBeNull();
        expect(parseApiNode({ id: 123 })).toBeNull();
    });
});

describe('parseSearchResponse', () => {
    it('should return parsed response for valid input', () => {
        const validResponse = {
            query: 'test',
            results: [{ id: 'r1', name: 'Result', type: 'class' as const, score: 0.9 }],
            total: 1,
        };
        const result = parseSearchResponse(validResponse);
        expect(result).not.toBeNull();
        expect(result?.query).toBe('test');
    });

    it('should return null for invalid input', () => {
        expect(parseSearchResponse(null)).toBeNull();
        expect(parseSearchResponse({ query: 123 })).toBeNull();
    });
});

describe('parseRootNodesResponse', () => {
    it('should return parsed response for valid input', () => {
        const validResponse = {
            nodes: [{ id: 'n1', name: 'Node', type: 'module' as const, child_count: 0 }],
            total: 1,
        };
        const result = parseRootNodesResponse(validResponse);
        expect(result).not.toBeNull();
        expect(result?.total).toBe(1);
    });

    it('should return null for invalid input', () => {
        expect(parseRootNodesResponse(null)).toBeNull();
        expect(parseRootNodesResponse({ nodes: 'invalid' })).toBeNull();
    });
});

describe('RELATIONSHIP_TYPE_VALUES', () => {
    it('should contain all valid relationship types', () => {
        expect(RELATIONSHIP_TYPE_VALUES).toContain('contains');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('imports');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('calls');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('instantiates');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('inherits');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('decorates');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('defines');
        expect(RELATIONSHIP_TYPE_VALUES).toContain('uses');
        expect(RELATIONSHIP_TYPE_VALUES.length).toBe(8);
    });
});

describe('EDGE_TYPE_VALUES', () => {
    it('should contain all valid edge types', () => {
        expect(EDGE_TYPE_VALUES).toContain('contains');
        expect(EDGE_TYPE_VALUES).toContain('calls');
        expect(EDGE_TYPE_VALUES).toContain('imports');
        expect(EDGE_TYPE_VALUES).toContain('inherits');
        expect(EDGE_TYPE_VALUES.length).toBe(4);
    });
});

describe('GitUnresolvedChange validation', () => {
    it('accepts all four unresolved change categories and rejects unknown ones', () => {
        expect(GIT_UNRESOLVED_CHANGE_TYPES).toEqual([
            'became_unresolved',
            'newly_resolved',
            'added_unresolved',
            'removed_unresolved',
        ]);
        for (const t of GIT_UNRESOLVED_CHANGE_TYPES) {
            expect(isValidGitUnresolvedChangeType(t)).toBe(true);
            expect(
                isValidGitUnresolvedChangeItem({
                    change_type: t,
                    ref_type: 'call',
                    source_id: 'cmp::test_core.py::f',
                    before_source_id: t === 'added_unresolved' ? null : 'cmp::test_core.py::f',
                    after_source_id: t === 'removed_unresolved' ? null : 'cmp::test_core.py::f',
                    reference_name: 'missing',
                    relative_path: 'test_core.py',
                    before_path: t === 'added_unresolved' ? null : 'test_core.py',
                    after_path: t === 'removed_unresolved' ? null : 'test_core.py',
                    line_number: 2,
                    before_line_number: t === 'added_unresolved' ? null : 2,
                    after_line_number: t === 'removed_unresolved' ? null : 2,
                    side_availability:
                        t === 'removed_unresolved'
                            ? 'base'
                            : t === 'added_unresolved'
                              ? 'target'
                              : 'both',
                }),
            ).toBe(true);
        }
        expect(isValidGitUnresolvedChangeType('fixed')).toBe(false);
        expect(
            isValidGitUnresolvedChangeItem({
                change_type: 'fixed',
                ref_type: 'call',
                source_id: 'cmp::test_core.py::f',
                reference_name: 'missing',
                relative_path: 'test_core.py',
                side_availability: 'base',
            }),
        ).toBe(false);
    });
});
