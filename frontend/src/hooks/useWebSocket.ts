/**
 * useWebSocket Hook
 *
 * Manages WebSocket connection for real-time updates.
 */

import { useEffect, useRef, useCallback, useState } from 'react';
import { useTreeStore } from '@/stores/treeStore';

type MessageHandler = (data: unknown) => void;

interface UseWebSocketOptions {
    url?: string;
    onMessage?: MessageHandler;
    reconnectInterval?: number;
    maxReconnectAttempts?: number;
}

interface WebSocketState {
    isConnected: boolean;
    lastMessage: unknown | null;
    error: string | null;
}

interface WebSocketMessage {
    type: string;
    data?: {
        file?: string;
        node_id?: string;
        changes?: Array<{
            type: 'added' | 'modified' | 'removed';
            node_id: string;
        }>;
    };
    // graph_updated payload fields
    affected_modules?: string[];
    revision?: number;
    // connected payload fields
    projects?: Array<{ id: string; name?: string; revision?: number }>;
}

export function useWebSocket(options: UseWebSocketOptions = {}) {
    const {
        url = 'ws://localhost:8000/ws',
        onMessage,
        reconnectInterval = 3000,
        maxReconnectAttempts = 5,
    } = options;

    const wsRef = useRef<WebSocket | null>(null);
    const reconnectCountRef = useRef(0);
    const reconnectTimeoutRef = useRef<number | null>(null);
    const connectionAttemptRef = useRef(0);

    const [state, setState] = useState<WebSocketState>({
        isConnected: false,
        lastMessage: null,
        error: null,
    });

    const applyGraphUpdate = useTreeStore((s) => s.applyGraphUpdate);
    const refreshAfterReconnect = useTreeStore((s) => s.refreshAfterReconnect);
    const graphRevisionRef = useRef<number | null>(null);

    const connect = useCallback(() => {
        connectionAttemptRef.current += 1;
        const attempt = connectionAttemptRef.current;

        if (wsRef.current?.readyState === WebSocket.OPEN) {
            return;
        }

        try {
            const ws = new WebSocket(url);

            ws.onopen = () => {
                // Only process if this is still the latest connection attempt
                if (attempt !== connectionAttemptRef.current) {
                    ws.close();
                    return;
                }
                
                setState((prev) => ({ ...prev, isConnected: true, error: null }));
                reconnectCountRef.current = 0;
                console.log('[WebSocket] Connected');
            };

            ws.onmessage = (event) => {
                try {
                    const data: WebSocketMessage = JSON.parse(event.data);
                    setState((prev) => ({ ...prev, lastMessage: data }));

                    switch (data.type) {
                        case 'graph_updated': {
                            // Targeted refresh: keep selection, viewport and
                            // expanded branches; only affected modules reload.
                            console.log('[WebSocket] Graph update received:', data);
                            const affected = data.affected_modules ?? [];
                            const revision = data.revision ?? 0;
                            graphRevisionRef.current = revision;
                            applyGraphUpdate(affected, revision);
                            break;
                        }

                        case 'file_changed':
                            // Superseded by graph_updated after commit; kept
                            // for backward compatibility with older servers.
                            break;

                        case 'connected': {
                            // Missed-event recovery: compare the server's
                            // revisions with the last one we handled.
                            const projects = data.projects ?? [];
                            const latest = projects.reduce(
                                (max, p) => Math.max(max, p.revision ?? 0),
                                0,
                            );
                            if (graphRevisionRef.current === null) {
                                // First contact in this session: baseline.
                                if (projects.length > 0) {
                                    graphRevisionRef.current = latest;
                                    useTreeStore.setState({ graphRevision: latest });
                                }
                            } else if (latest > graphRevisionRef.current) {
                                console.log(
                                    `[WebSocket] Missed updates detected (revision ${graphRevisionRef.current} -> ${latest}); recovering`,
                                );
                                graphRevisionRef.current = latest;
                                refreshAfterReconnect(latest);
                            }
                            break;
                        }

                        case 'node_updated':
                            console.log('[WebSocket] Node update:', data.data?.node_id);
                            break;

                        default:
                            console.log('[WebSocket] Unknown message type:', data.type);
                    }

                    onMessage?.(data);
                } catch {
                    // Non-JSON message, ignore
                }
            };

            ws.onerror = () => {
                setState((prev) => ({ ...prev, error: 'WebSocket error' }));
            };

            ws.onclose = () => {
                // Only update state if this is still the latest connection attempt
                if (attempt !== connectionAttemptRef.current) {
                    wsRef.current = null;
                    return;
                }
                
                setState((prev) => ({ ...prev, isConnected: false }));
                wsRef.current = null;
                console.log('[WebSocket] Disconnected');

                if (reconnectCountRef.current < maxReconnectAttempts) {
                    reconnectCountRef.current += 1;
                    console.log(`[WebSocket] Reconnecting (${reconnectCountRef.current}/${maxReconnectAttempts})...`);
                    reconnectTimeoutRef.current = window.setTimeout(connect, reconnectInterval);
                }
            };

            wsRef.current = ws;
        } catch (error) {
            setState((prev) => ({
                ...prev,
                error: error instanceof Error ? error.message : 'Connection failed',
            }));
        }
    }, [url, onMessage, reconnectInterval, maxReconnectAttempts, applyGraphUpdate, refreshAfterReconnect]);

    const disconnect = useCallback(() => {
        if (reconnectTimeoutRef.current) {
            clearTimeout(reconnectTimeoutRef.current);
            reconnectTimeoutRef.current = null;
        }
        reconnectCountRef.current = maxReconnectAttempts;
        wsRef.current?.close();
        wsRef.current = null;
        setState((prev) => ({ ...prev, isConnected: false }));
    }, [maxReconnectAttempts]);

    const send = useCallback((data: unknown) => {
        if (wsRef.current?.readyState === WebSocket.OPEN) {
            wsRef.current.send(JSON.stringify(data));
        }
    }, []);

    useEffect(() => {
        connect();
        return () => disconnect();
    }, [connect, disconnect]);

    return {
        ...state,
        connect,
        disconnect,
        send,
    };
}

export default useWebSocket;
