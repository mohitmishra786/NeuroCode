import type {
  AnalysisMode,
  AnalysisSnapshotState,
  EvidenceGroupKey,
  ImpactAnalysisResponse,
  ImpactNodeItem,
  WsMessage,
} from "./types.js";

export function deduplicateItems(
  existing: readonly ImpactNodeItem[],
  incoming: readonly ImpactNodeItem[]
): ImpactNodeItem[] {
  const map = new Map<string, ImpactNodeItem>();
  for (const item of existing) {
    if (!map.has(item.id)) {
      map.set(item.id, item);
    }
  }
  for (const item of incoming) {
    if (!map.has(item.id)) {
      map.set(item.id, item);
    }
  }
  return Array.from(map.values());
}

export class RevisionMismatchError extends Error {
  readonly expectedRevision: number;
  readonly observedRevision: number;

  constructor(expectedRevision: number, observedRevision: number) {
    super(
      `Project indexed at revision ${observedRevision} (current view shows revision ${expectedRevision}). Refresh to load consistent results.`
    );
    this.name = "RevisionMismatchError";
    this.expectedRevision = expectedRevision;
    this.observedRevision = observedRevision;
  }
}

export type ViewMessageState =
  | { kind: "idle"; text: string }
  | { kind: "loading"; text: string }
  | { kind: "untrusted"; text: string }
  | { kind: "offline"; text: string }
  | { kind: "unindexed"; text: string }
  | { kind: "error"; text: string; retryable?: boolean };

export class ImpactSessionStore {
  private generation = 0;
  private activeAbort: AbortController | null = null;
  private snapshot: AnalysisSnapshotState | null = null;
  private viewState: ViewMessageState = {
    kind: "idle",
    text: "Place cursor inside a Python symbol and run 'NeuroCode: Analyze Active Python Symbol'.",
  };
  private knownProjectRevisions = new Map<string, number>();

  get currentGeneration(): number {
    return this.generation;
  }

  get currentSnapshot(): AnalysisSnapshotState | null {
    return this.snapshot;
  }

  get currentViewState(): ViewMessageState {
    return this.viewState;
  }

  getKnownRevision(projectId: string): number | undefined {
    return this.knownProjectRevisions.get(projectId);
  }

  beginRequest(loadingText: string): { token: number; signal: AbortSignal } {
    this.cancelInFlight();
    this.generation += 1;
    this.activeAbort = new AbortController();
    this.viewState = { kind: "loading", text: loadingText };
    return { token: this.generation, signal: this.activeAbort.signal };
  }

  isCurrentToken(token: number): boolean {
    return token === this.generation;
  }

  cancelInFlight(): void {
    if (this.activeAbort) {
      this.activeAbort.abort();
      this.activeAbort = null;
    }
  }

  invalidateContext(): void {
    this.generation += 1;
    this.cancelInFlight();
  }

  setViewMessage(state: ViewMessageState, clearSnapshot = false): void {
    if (clearSnapshot) {
      this.snapshot = null;
    }
    this.viewState = state;
  }

  clear(): void {
    this.invalidateContext();
    this.snapshot = null;
    this.viewState = {
      kind: "idle",
      text: "Impact results cleared. Run 'NeuroCode: Analyze Active Python Symbol' to inspect a symbol.",
    };
  }

  applyInitialResult(
    token: number,
    state: AnalysisSnapshotState
  ): boolean {
    if (!this.isCurrentToken(token)) {
      return false;
    }
    this.snapshot = {
      ...state,
      directCallers: deduplicateItems([], state.directCallers),
      indirectDependents: deduplicateItems([], state.indirectDependents),
      callees: deduplicateItems([], state.callees),
      affectedTests: deduplicateItems([], state.affectedTests),
    };
    this.knownProjectRevisions.set(state.project, state.revision);
    this.viewState = { kind: "idle", text: "" };
    return true;
  }

  static buildFromImpactResponse(
    resp: ImpactAnalysisResponse,
    meta: {
      mode: AnalysisMode;
      projectRoot: string;
      pageSize: number;
      fileUri: string;
      relativePath: string;
      contentHash: string;
      dirtyAtRequest: boolean;
    }
  ): AnalysisSnapshotState {
    const incomingDedup = deduplicateItems([], resp.incoming);
    const directCallers = incomingDedup.filter((i) => i.depth === 1);
    const indirectDependents = incomingDedup.filter((i) => i.depth >= 2);
    const callees = deduplicateItems([], resp.outgoing);
    const affectedTests = deduplicateItems([], resp.affected_tests);
    return {
      mode: meta.mode,
      project: resp.project,
      projectRoot: meta.projectRoot,
      revision: resp.revision,
      maxDepth: resp.max_depth,
      pageSize: meta.pageSize,
      target: resp.node,
      fileUri: meta.fileUri,
      relativePath: meta.relativePath,
      contentHash: meta.contentHash,
      dirtyAtRequest: meta.dirtyAtRequest,
      staleRevision: null,
      truncated: resp.truncated,
      disclaimer: resp.disclaimer,
      heuristicRule:
        "naming_heuristic (test_*.py, *_test.py, or test_* / Test* inside tests/)",
      incomingLoadedCount: incomingDedup.length,
      incomingTotal: resp.total_incoming,
      incomingHasMore: resp.has_more_incoming,
      outgoingTotal: resp.total_outgoing,
      outgoingHasMore: resp.has_more_outgoing,
      affectedTestsTotal: resp.summary.affected_tests,
      affectedTestsHasMore: affectedTests.length < resp.summary.affected_tests,
      directCallers,
      indirectDependents,
      callees,
      affectedTests,
    };
  }

  mergeNextPage(
    token: number,
    group: EvidenceGroupKey,
    payload: {
      revision: number;
      items: ImpactNodeItem[];
      total: number;
      hasMore: boolean;
      truncated: boolean;
      loadedFromIncomingEndpoint?: boolean;
    }
  ): void {
    if (!this.isCurrentToken(token) || !this.snapshot) {
      return;
    }
    if (payload.revision !== this.snapshot.revision) {
      this.snapshot = {
        ...this.snapshot,
        staleRevision: payload.revision,
      };
      throw new RevisionMismatchError(this.snapshot.revision, payload.revision);
    }

    const next = { ...this.snapshot, truncated: this.snapshot.truncated || payload.truncated };
    if (group === "directCallers" || group === "indirectDependents") {
      const mergedIncoming = deduplicateItems(
        [...next.directCallers, ...next.indirectDependents],
        payload.items
      );
      next.directCallers = mergedIncoming.filter((i) => i.depth === 1);
      next.indirectDependents = mergedIncoming.filter((i) => i.depth >= 2);
      next.incomingLoadedCount += payload.items.length;
      next.incomingTotal = payload.total;
      next.incomingHasMore = payload.hasMore;
    } else if (group === "callees") {
      next.callees = deduplicateItems(next.callees, payload.items);
      next.outgoingTotal = payload.total;
      next.outgoingHasMore = payload.hasMore;
    } else if (group === "affectedTests") {
      next.affectedTests = deduplicateItems(next.affectedTests, payload.items);
      next.affectedTestsTotal = payload.total;
      next.affectedTestsHasMore = payload.hasMore;
    }
    this.snapshot = next;
  }

  handleWsMessage(msg: WsMessage): { activeBecameStale: boolean } {
    let activeBecameStale = false;
    if (msg.type === "connected") {
      const seenIds = new Set<string>();
      for (const proj of msg.projects) {
        seenIds.add(proj.id);
        this.knownProjectRevisions.set(proj.id, proj.revision);
        if (
          this.snapshot &&
          proj.id === this.snapshot.project &&
          proj.revision !== this.snapshot.revision
        ) {
          this.snapshot = { ...this.snapshot, staleRevision: proj.revision };
          activeBecameStale = true;
        }
      }
      if (this.snapshot && !seenIds.has(this.snapshot.project)) {
        this.snapshot = { ...this.snapshot, staleRevision: -1 };
        activeBecameStale = true;
      }
      return { activeBecameStale };
    }

    if (msg.type === "graph_updated") {
      this.knownProjectRevisions.set(msg.project, msg.revision);
      if (
        this.snapshot &&
        msg.project === this.snapshot.project &&
        msg.revision !== this.snapshot.revision
      ) {
        this.snapshot = { ...this.snapshot, staleRevision: msg.revision };
        activeBecameStale = true;
      }
    }
    return { activeBecameStale };
  }

  markActiveDirty(isDirty: boolean, fileUri: string): boolean {
    if (!this.snapshot || this.snapshot.fileUri !== fileUri) {
      return false;
    }
    if (this.snapshot.dirtyAtRequest === isDirty) {
      return false;
    }
    this.snapshot = { ...this.snapshot, dirtyAtRequest: isDirty };
    return true;
  }

  dispose(): void {
    this.cancelInFlight();
  }
}
