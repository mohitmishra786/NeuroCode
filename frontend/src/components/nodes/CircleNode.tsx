/**
 * CircleNode Component
 *
 * Custom ReactFlow node that displays code elements as circles.
 * Features type-based colors, child count badges, and expand/collapse indicators.
 */

import { memo, useCallback } from 'react';
import { Handle, Position, NodeProps } from 'reactflow';
import { NodeType, isValidNodeType } from '@/types/graph.types';
import { NODE_COLORS, useTreeStore } from '@/stores/treeStore';
import { useImpactStore } from '@/stores/impactStore';

interface CircleNodeData {
    readonly label: string;
    readonly nodeType: NodeType;
    readonly childCount: number;
    readonly isExpanded: boolean;
    readonly isSelected: boolean;
    readonly qualifiedName?: string;
    readonly docstring?: string;
    readonly isAsync?: boolean;
    readonly complexity?: number;
}

function validateNodeType(value: unknown): NodeType {
    if (typeof value !== 'string' || !isValidNodeType(value)) {
        return 'unknown';
    }
    return value;
}

function getOptionalNumber(value: unknown): number | undefined {
    if (typeof value === 'number' && Number.isFinite(value)) {
        return value;
    }
    return undefined;
}

// Alternative text icons for node types
const NodeLetters: Record<NodeType, string> = {
    package: 'P',
    module: 'M',
    class: 'C',
    function: 'F',
    variable: 'V',
    unknown: '?',
};

function CircleNodeComponent({ id, data, selected }: NodeProps<CircleNodeData>) {
    const toggleNode = useTreeStore((state) => state.toggleNode);
    const selectNode = useTreeStore((state) => state.selectNode);
    const isExpanding = useTreeStore((state) => state.isExpanding.has(id));
    const isImpactTarget = useImpactStore(
        (state) => state.analyzedNodeId === id && state.result !== null,
    );
    const isImpactHighlighted = useImpactStore((state) => state.highlightedNodeIds.has(id));
    const isFocusedPathNode = useImpactStore((state) => state.focusedNodeIds.has(id));

    const label = data?.label ?? 'Unknown';
    const validatedNodeType = validateNodeType(data?.nodeType);
    const childCount = typeof data?.childCount === 'number' ? data.childCount : 0;
    const isExpanded = data?.isExpanded ?? false;
    const qualifiedName = data?.qualifiedName;
    const isAsync = data?.isAsync ?? false;
    const complexity = getOptionalNumber(data?.complexity);

    const color = NODE_COLORS[validatedNodeType] || NODE_COLORS.unknown;
    const icon = NodeLetters[validatedNodeType] || '?';
    
    const handleClick = useCallback((e: React.MouseEvent) => {
        e.stopPropagation();
        selectNode(id);
    }, [id, selectNode]);
    
    const handleDoubleClick = useCallback((e: React.MouseEvent) => {
        e.stopPropagation();
        if (childCount > 0) {
            toggleNode(id);
        }
    }, [id, childCount, toggleNode]);
    
    const title = [
        label,
        qualifiedName,
        childCount > 0 ? `${childCount} children — double-click to expand` : null,
        isAsync ? 'async' : null,
        complexity != null ? `complexity ${complexity}` : null,
    ]
        .filter(Boolean)
        .join(' · ');

    return (
        <div
            className={`circle-node ${selected ? 'selected' : ''} ${isExpanded ? 'expanded' : ''} ${isImpactTarget ? 'impact-target' : ''} ${isImpactHighlighted ? 'impact-highlighted' : ''} ${isFocusedPathNode ? 'impact-path-focused' : ''}`}
            onClick={handleClick}
            onDoubleClick={handleDoubleClick}
            onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    selectNode(id);
                }
                if ((e.key === 'Enter' && e.metaKey) || e.key === 'e' || e.key === 'E') {
                    if (childCount > 0) {
                        e.preventDefault();
                        toggleNode(id);
                    }
                }
            }}
            role="button"
            tabIndex={0}
            title={title}
            aria-label={title}
        >
            {/* Target handle at top */}
            <Handle
                type="target"
                position={Position.Top}
                className="circle-node-handle"
            />
            
            {/* Main circle */}
            <div 
                className="circle-node-circle"
                style={{ 
                    backgroundColor: color,
                    boxShadow: selected ? `0 0 0 3px ${color}40, 0 4px 20px ${color}60` : `0 4px 12px ${color}30`,
                }}
            >
                {/* Loading spinner */}
                {isExpanding ? (
                    <div className="circle-node-spinner" />
                ) : (
                    <span className="circle-node-icon">{icon}</span>
                )}
                
                {/* Async badge */}
                {isAsync && (
                    <span className="circle-node-async-badge" title="Async">⚡</span>
                )}
            </div>
            
            {/* Label */}
            <div className="circle-node-label" title={qualifiedName || label}>
                {label}
            </div>
            
            {/* Child count badge */}
            {childCount > 0 && (
                <div 
                    className={`circle-node-badge ${isExpanded ? 'expanded' : ''}`}
                    title={`${childCount} ${childCount === 1 ? 'child' : 'children'}`}
                >
                    {isExpanded ? '−' : childCount > 99 ? '99+' : childCount}
                </div>
            )}
            
            {/* Complexity indicator */}
            {complexity && complexity > 5 && (
                <div 
                    className="circle-node-complexity"
                    title={`Complexity: ${complexity}`}
                    style={{
                        backgroundColor: complexity > 10 ? '#ef4444' : '#f59e0b',
                    }}
                >
                    {complexity}
                </div>
            )}
            
            {/* Source handle at bottom */}
            <Handle
                type="source"
                position={Position.Bottom}
                className="circle-node-handle"
            />
        </div>
    );
}

export const CircleNode = memo(CircleNodeComponent);

export default CircleNode;
