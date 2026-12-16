/**
 * useWebSocket Hook
 *
 * Manages WebSocket connection for real-time updates.
 *
 * Graph revisions are tracked per project: a reconnecting client compares
 * the server's revisions project by project, so an update to a
 * low-revision project is never masked by a high revision elsewhere.
 */

import { useEffect, useRef, useCallback, useState } from 'react';
import { useTreeStore } from '@/stores/treeStore';
import { useImpactStore } from '@/stores/impactStore';
import { useSourceStore } from '@/stores/sourceStore';
import { useGitCompareStore } from '@/stores/gitCompareStore';

type MessageHandler = (data: unknown) => void;

/** Derive the WebSocket URL from the configured API base. */
function defaultWebSocketUrl(): string {
    const base = import.meta.env.VITE_API_URL || 'http://localhost:8000';
    return `${base.replace(/^http/, 'ws')}/ws`;
}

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

export interface WebSocketMessage {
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
    project?: string;
    affected_modules?: string[];
    revision?: number;
    // connected payload fields
    projects?: Array<{ id: string; name?: string; revision?: number }>;
}

/** Per-project revision tracking state. */
export interface RevisionTracker {
    /** Last revision seen per project id. */
    revisions: Record<string, number>;
    /** True once a `connected` handshake was observed. */
    initialized: boolean;
}

export function createRevisionTracker(): RevisionTracker {
    return { revisions: {}, initialized: false };
}

export interface MessageActions {
    applyGraphUpdate: (affected: string[], revision: number) => void | Promise<void>;
    refreshAfterReconnect: () => void | Promise<void>;
    onProjectRevision?: (project: string, revision: number) => void;
    onRevisionsSynced?: (revisions: Record<string, number>) => void;
}

export interface MessageOutcome {
    handled: boolean;
    /** Projects whose server revision advanced past the last seen one. */
    missedProjects: string[];
    /** Highest newly observed revision (for the recovery refresh). */
    latestRevision: number;
}

/**
 * Process one server message against a per-project revision tracker.
 *
 * Rules:
 * - `graph_updated` applies only when its revision is strictly newer
 *   than the last seen revision of the same project; duplicate or
 *   out-of-order messages are ignored.
 * - `connected` baselines every project revision on first contact;
 *   afterwards it reports projects whose server revision is ahead of the
 *   last seen one (missed events) and baselines newly added projects.
 */
export function processServerMessage(
    data: WebSocketMessage,
    tracker: RevisionTracker,
    actions: MessageActions,
): MessageOutcome {
    const outcome: MessageOutcome = {
        handled: false,
        missedProjects: [],
        latestRevision: 0,
    };

    switch (data.type) {
        case 'graph_updated': {
            const project = data.project ?? '';
            const revision = data.revision ?? 0;
            if (!project || revision <= 0) {
                outcome.handled = true;
                return outcome; // malformed or legacy message: ignore
            }
            const known = tracker.revisions[project];
            if (known !== undefined && revision <= known) {
                // Duplicate or out-of-order delivery.
                outcome.handled = true;
                return outcome;
            }
            tracker.revisions[project] = revision;
            outcome.handled = true;
            outcome.latestRevision = revision;
            actions.onProjectRevision?.(project, revision);
            void actions.applyGraphUpdate(data.affected_modules ?? [], revision);
            return outcome;
        }

        case 'connected': {
            const projects = data.projects ?? [];
            if (!tracker.initialized) {
                // First contact: baseline everything, never recover.
                for (const project of projects) {
                    tracker.revisions[project.id] = project.revision ?? 0;
                }
                tracker.initialized = true;
                actions.onRevisionsSynced?.({ ...tracker.revisions });
                outcome.handled = true;
                return outcome;
            }
            const serverIds = new Set(projects.map((p) => p.id));
            let latest = 0;
            for (const project of projects) {
                const serverRevision = project.revision ?? 0;
                const known = tracker.revisions[project.id];
                if (known === undefined) {
                    // Project added while we were away: baseline it; the
                    // explorer only needs a refresh if it is rendered,
                    // which the recovery refresh covers cheaply.
                    tracker.revisions[project.id] = serverRevision;
                    continue;
                }
                if (serverRevision > known) {
                    outcome.missedProjects.push(project.id);
                    latest = Math.max(latest, serverRevision);
                }
                tracker.revisions[project.id] = serverRevision;
            }
            // Projects removed server-side: drop their tracking.
            for (const id of Object.keys(tracker.revisions)) {
                if (!serverIds.has(id)) {
                    delete tracker.revisions[id];
                }
            }
            actions.onRevisionsSynced?.({ ...tracker.revisions });
            if (outcome.missedProjects.length > 0) {
                outcome.latestRevision = latest;
                void actions.refreshAfterReconnect();
            }
            outcome.handled = true;
            return outcome;
        }

        default:
            return outcome;
    }
}

export function useWebSocket(options: UseWebSocketOptions = {}) {
    const {
        url = defaultWebSocketUrl(),
        onMessage,
        reconnectInterval = 3000,
        maxReconnectAttempts = 10,
    } = options;

    const wsRef = useRef<WebSocket | null>(null);
    const reconnectCountRef = useRef(0);
    const reconnectTimeoutRef = useRef<number | null>(null);
    const connectionAttemptRef = useRef(0);
    const trackerRef = useRef<RevisionTracker>(createRevisionTracker());
    const recoveringRef = useRef(false);
    const recoveryPendingRef = useRef(false);

    const [state, setState] = useState<WebSocketState>({
        isConnected: false,
        lastMessage: null,
        error: null,
    });

    const applyGraphUpdate = useTreeStore((s) => s.applyGraphUpdate);
    const refreshAfterReconnect = useTreeStore((s) => s.refreshAfterReconnect);

    const runRecovery = useCallback(async () => {
        if (recoveringRef.current) {
            // A refresh is already in flight; re-check revisions once it
            // completes so updates that landed meanwhile are applied.
            recoveryPendingRef.current = true;
            return;
        }
        recoveringRef.current = true;
        try {
            await refreshAfterReconnect(Math.max(0, ...Object.values(trackerRef.current.revisions)));
        } finally {
            recoveringRef.current = false;
            if (recoveryPendingRef.current) {
                recoveryPendingRef.current = false;
                void runRecovery();
            }
        }
    }, [refreshAfterReconnect]);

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

                    processServerMessage(data, trackerRef.current, {
                        applyGraphUpdate: (affected, revision) =>
                            applyGraphUpdate(affected, revision),
                        refreshAfterReconnect: () => runRecovery(),
                        onProjectRevision: (project, revision) => {
                            useImpactStore.getState().handleProjectRevision(project, revision);
                            useSourceStore.getState().handleProjectRevision(project, revision);
                            useGitCompareStore.getState().handleProjectRevision(project, revision);
                        },
                        onRevisionsSynced: (revisions) =>
                            useImpactStore.getState().syncProjectRevisions(revisions),
                    });

                    switch (data.type) {
                        case 'node_updated':
                            console.log('[WebSocket] Node update:', data.data?.node_id);
                            break;
                        case 'file_changed':
                            // Superseded by graph_updated after commit; kept
                            // for backward compatibility with older servers.
                            break;
                        default:
                            break;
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
    }, [url, onMessage, reconnectInterval, maxReconnectAttempts, applyGraphUpdate, runRecovery]);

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
