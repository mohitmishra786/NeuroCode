/**
 * Per-project WebSocket revision tracking tests (Phase 4.5 Task 5).
 *
 * Verifies that reconnect recovery compares revisions per project, so
 * an update to a low-revision project is never masked by a high revision
 * elsewhere (the review's A=100/B=3 -> B=4 example).
 */

import { describe, it, expect, vi } from 'vitest';
import {
    createRevisionTracker,
    processServerMessage,
    type WebSocketMessage,
} from '../useWebSocket';

function actions() {
    return {
        applyGraphUpdate: vi.fn(),
        refreshAfterReconnect: vi.fn(),
    };
}

function connected(projects: Array<{ id: string; revision: number }>): WebSocketMessage {
    return { type: 'connected', projects };
}

function graphUpdated(project: string, revision: number, affected: string[] = []): WebSocketMessage {
    return { type: 'graph_updated', project, revision, affected_modules: affected };
}

describe('processServerMessage revisions', () => {
    it('baselines all project revisions on first contact without recovery', () => {
        const tracker = createRevisionTracker();
        const act = actions();

        const outcome = processServerMessage(
            connected([
                { id: 'proj-a', revision: 100 },
                { id: 'proj-b', revision: 3 },
            ]),
            tracker,
            act,
        );

        expect(outcome.handled).toBe(true);
        expect(outcome.missedProjects).toEqual([]);
        expect(act.refreshAfterReconnect).not.toHaveBeenCalled();
        expect(tracker.revisions).toEqual({ 'proj-a': 100, 'proj-b': 3 });
        expect(tracker.initialized).toBe(true);
    });

    it('detects a missed update on a low-revision project', () => {
        // The review's example: A at 100 masks B unless tracked per project.
        const tracker = createRevisionTracker();
        const act = actions();
        processServerMessage(
            connected([
                { id: 'proj-a', revision: 100 },
                { id: 'proj-b', revision: 3 },
            ]),
            tracker,
            act,
        );
        act.refreshAfterReconnect.mockClear();

        // Missed: project B advanced to 4 while we were disconnected.
        const outcome = processServerMessage(
            connected([
                { id: 'proj-a', revision: 100 },
                { id: 'proj-b', revision: 4 },
            ]),
            tracker,
            act,
        );

        expect(outcome.missedProjects).toEqual(['proj-b']);
        expect(act.refreshAfterReconnect).toHaveBeenCalledTimes(1);
        expect(tracker.revisions['proj-b']).toBe(4);
    });

    it('does not recover when nothing advanced', () => {
        const tracker = createRevisionTracker();
        const act = actions();
        processServerMessage(connected([{ id: 'proj-a', revision: 7 }]), tracker, act);
        act.refreshAfterReconnect.mockClear();

        const outcome = processServerMessage(connected([{ id: 'proj-a', revision: 7 }]), tracker, act);
        expect(outcome.missedProjects).toEqual([]);
        expect(act.refreshAfterReconnect).not.toHaveBeenCalled();
    });

    it('applies graph updates only for strictly newer revisions', () => {
        const tracker = createRevisionTracker();
        const act = actions();

        processServerMessage(graphUpdated('proj-a', 5, ['proj-a::m.py']), tracker, act);
        expect(act.applyGraphUpdate).toHaveBeenCalledWith(['proj-a::m.py'], 5);

        // Duplicate (same revision) is ignored.
        act.applyGraphUpdate.mockClear();
        processServerMessage(graphUpdated('proj-a', 5, ['proj-a::m.py']), tracker, act);
        expect(act.applyGraphUpdate).not.toHaveBeenCalled();

        // Out-of-order (lower revision) is ignored.
        processServerMessage(graphUpdated('proj-a', 4, ['proj-a::m.py']), tracker, act);
        expect(act.applyGraphUpdate).not.toHaveBeenCalled();

        // Newer revision applies.
        processServerMessage(graphUpdated('proj-a', 6, ['proj-a::n.py']), tracker, act);
        expect(act.applyGraphUpdate).toHaveBeenCalledWith(['proj-a::n.py'], 6);
    });

    it('tracks projects independently for graph updates', () => {
        const tracker = createRevisionTracker();
        const act = actions();

        processServerMessage(graphUpdated('proj-a', 50, []), tracker, act);
        processServerMessage(graphUpdated('proj-b', 2, []), tracker, act);

        // B's update at revision 2 must not be masked by A's 50.
        expect(tracker.revisions).toEqual({ 'proj-a': 50, 'proj-b': 2 });
        expect(act.applyGraphUpdate).toHaveBeenCalledTimes(2);
    });

    it('baselines newly added projects and forgets removed ones', () => {
        const tracker = createRevisionTracker();
        const act = actions();
        processServerMessage(connected([{ id: 'proj-a', revision: 9 }]), tracker, act);
        act.refreshAfterReconnect.mockClear();

        // proj-b appears server-side; proj-a disappears.
        const outcome = processServerMessage(connected([{ id: 'proj-b', revision: 1 }]), tracker, act);
        expect(outcome.missedProjects).toEqual([]);
        expect(tracker.revisions).toEqual({ 'proj-b': 1 });
    });

    it('ignores malformed graph updates without a project or revision', () => {
        const tracker = createRevisionTracker();
        const act = actions();

        const outcome = processServerMessage({ type: 'graph_updated' }, tracker, act);
        expect(outcome.handled).toBe(true);
        expect(act.applyGraphUpdate).not.toHaveBeenCalled();
    });
});
