import * as vscode from "vscode";

import type { ViewMessageState } from "./impactState.js";
import type {
  AnalysisSnapshotState,
  EvidenceGroupKey,
  ImpactEdge,
  ImpactNodeItem,
} from "./types.js";

export type ImpactTreeNode =
  | { kind: "message"; id: string; label: string; description?: string; icon: string; commandId?: string }
  | { kind: "header"; snapshot: AnalysisSnapshotState }
  | { kind: "banner"; id: string; label: string; description?: string; icon: string; commandId?: string }
  | { kind: "group"; group: EvidenceGroupKey; snapshot: AnalysisSnapshotState }
  | { kind: "item"; group: EvidenceGroupKey; item: ImpactNodeItem; snapshot: AnalysisSnapshotState }
  | { kind: "edge"; edge: ImpactEdge; index: number; parentItem: ImpactNodeItem; snapshot: AnalysisSnapshotState }
  | { kind: "loadMore"; group: EvidenceGroupKey; label: string; description: string; snapshot: AnalysisSnapshotState };

export interface OpenLocationArgs {
  nodeId: string;
  project: string;
  revision: number;
  relativePath?: string | null;
  fallbackLine?: number | null;
}

function getGroupItems(
  snapshot: AnalysisSnapshotState,
  group: EvidenceGroupKey
): readonly ImpactNodeItem[] {
  switch (group) {
    case "directCallers":
      return snapshot.directCallers;
    case "indirectDependents":
      return snapshot.indirectDependents;
    case "callees":
      return snapshot.callees;
    case "affectedTests":
      return snapshot.affectedTests;
  }
}

function groupMeta(
  snapshot: AnalysisSnapshotState,
  group: EvidenceGroupKey
): { label: string; description: string; icon: string; hasMore: boolean; nextLabel: string } {
  switch (group) {
    case "directCallers": {
      const count = snapshot.directCallers.length;
      const totalSuffix = snapshot.incomingHasMore
        ? `${count} loaded (of ${snapshot.incomingTotal} total incoming)`
        : `${count}`;
      return {
        label: "Direct Callers & Dependents (Depth 1)",
        description: totalSuffix,
        icon: "call-incoming",
        hasMore: snapshot.incomingHasMore,
        nextLabel: `Load more incoming dependents (${snapshot.incomingLoadedCount} of ${snapshot.incomingTotal} loaded)`,
      };
    }
    case "indirectDependents": {
      const count = snapshot.indirectDependents.length;
      const totalSuffix = snapshot.incomingHasMore
        ? `${count} loaded (of ${snapshot.incomingTotal} total incoming)`
        : `${count}`;
      return {
        label: "Indirect Dependents (Depth >= 2)",
        description: totalSuffix,
        icon: "references",
        hasMore: snapshot.incomingHasMore && snapshot.maxDepth > 1,
        nextLabel: `Load more indirect dependents (${snapshot.incomingLoadedCount} of ${snapshot.incomingTotal} loaded)`,
      };
    }
    case "callees": {
      const count = snapshot.callees.length;
      return {
        label: "Callees & Outgoing Dependencies",
        description: `${count} of ${snapshot.outgoingTotal}`,
        icon: "call-outgoing",
        hasMore: snapshot.outgoingHasMore,
        nextLabel: `Load more outgoing dependencies (${count} of ${snapshot.outgoingTotal})`,
      };
    }
    case "affectedTests": {
      const count = snapshot.affectedTests.length;
      return {
        label: "Potentially Affected Tests (Naming Heuristic)",
        description: `${count} of ${snapshot.affectedTestsTotal}`,
        icon: "beaker",
        hasMore: snapshot.affectedTestsHasMore,
        nextLabel: `Load more potentially affected tests (${count} of ${snapshot.affectedTestsTotal})`,
      };
    }
  }
}

function visibleGroupsForMode(snapshot: AnalysisSnapshotState): EvidenceGroupKey[] {
  switch (snapshot.mode) {
    case "callers":
      return snapshot.maxDepth > 1
        ? ["directCallers", "indirectDependents"]
        : ["directCallers"];
    case "callees":
      return ["callees"];
    case "affectedTests":
      return ["affectedTests"];
    case "impact":
    default:
      return ["directCallers", "indirectDependents", "callees", "affectedTests"];
  }
}

export class ImpactTreeDataProvider
  implements vscode.TreeDataProvider<ImpactTreeNode>, vscode.Disposable
{
  private readonly onDidChangeEmitter = new vscode.EventEmitter<ImpactTreeNode | undefined>();
  readonly onDidChangeTreeData = this.onDidChangeEmitter.event;

  private snapshot: AnalysisSnapshotState | null = null;
  private viewMessage: ViewMessageState = {
    kind: "idle",
    text: "Place cursor inside a Python symbol and run 'NeuroCode: Analyze Active Python Symbol'.",
  };

  setState(snapshot: AnalysisSnapshotState | null, viewMessage: ViewMessageState): void {
    this.snapshot = snapshot;
    this.viewMessage = viewMessage;
    this.onDidChangeEmitter.fire(undefined);
  }

  getSnapshot(): AnalysisSnapshotState | null {
    return this.snapshot;
  }

  dispose(): void {
    this.onDidChangeEmitter.dispose();
  }

  getTreeItem(element: ImpactTreeNode): vscode.TreeItem {
    switch (element.kind) {
      case "message": {
        const ti = new vscode.TreeItem(
          element.label,
          vscode.TreeItemCollapsibleState.None
        );
        ti.id = element.id;
        ti.description = element.description;
        ti.iconPath = new vscode.ThemeIcon(element.icon);
        if (element.commandId) {
          ti.command = { command: element.commandId, title: element.label };
        }
        return ti;
      }

      case "header": {
        const target = element.snapshot.target;
        const displayName = target.qualified_name || target.name;
        const ti = new vscode.TreeItem(
          `${target.type}: ${displayName}`,
          vscode.TreeItemCollapsibleState.None
        );
        ti.id = `header:${target.id}:${element.snapshot.revision}`;
        ti.description = `${element.snapshot.project} @ rev ${element.snapshot.revision} · depth ${element.snapshot.maxDepth}`;
        ti.tooltip = `${element.snapshot.disclaimer}\n\nTarget ID: ${target.id}`;
        ti.iconPath = new vscode.ThemeIcon("symbol-method");
        ti.accessibilityInformation = {
          label: `${target.type} ${displayName} in project ${element.snapshot.project} at revision ${element.snapshot.revision} depth ${element.snapshot.maxDepth}`,
          role: "treeitem",
        };
        ti.command = {
          command: "neurocode.openLocation",
          title: "Reveal Analyzed Symbol",
          arguments: [
            {
              nodeId: target.id,
              project: element.snapshot.project,
              revision: element.snapshot.revision,
              relativePath: element.snapshot.relativePath,
              fallbackLine: target.line_number,
            } satisfies OpenLocationArgs,
          ],
        };
        return ti;
      }

      case "banner": {
        const ti = new vscode.TreeItem(
          element.label,
          vscode.TreeItemCollapsibleState.None
        );
        ti.id = element.id;
        ti.description = element.description;
        ti.iconPath = new vscode.ThemeIcon(element.icon);
        if (element.commandId) {
          ti.command = { command: element.commandId, title: element.label };
        }
        return ti;
      }

      case "group": {
        const meta = groupMeta(element.snapshot, element.group);
        const items = getGroupItems(element.snapshot, element.group);
        const collapsible =
          items.length > 0 || meta.hasMore
            ? vscode.TreeItemCollapsibleState.Expanded
            : vscode.TreeItemCollapsibleState.Collapsed;
        const ti = new vscode.TreeItem(meta.label, collapsible);
        ti.id = `group:${element.group}`;
        ti.description = meta.description;
        ti.iconPath = new vscode.ThemeIcon(meta.icon);
        if (element.group === "affectedTests") {
          ti.tooltip = `Heuristic test detection (${element.snapshot.heuristicRule}). Static reachability only; not proof of runtime execution.`;
        }
        return ti;
      }

      case "item": {
        const item = element.item;
        const displayName = item.qualified_name || item.name;
        const relsLabel =
          item.relationship_types.length > 0 ? item.relationship_types.join(", ") : "LINK";
        const fileLoc = item.file_path
          ? item.line_number
            ? `${item.file_path}:${item.line_number}`
            : item.file_path
          : "unknown location";
        const collapsible =
          item.path.length > 0
            ? vscode.TreeItemCollapsibleState.Collapsed
            : vscode.TreeItemCollapsibleState.None;
        const ti = new vscode.TreeItem(displayName, collapsible);
        ti.id = `item:${element.group}:${item.id}`;
        const heuristicTag = element.group === "affectedTests" ? " [heuristic]" : "";
        ti.description = `${relsLabel} · d${item.depth} · ${fileLoc}${heuristicTag}`;
        ti.tooltip = `${displayName} (${item.type})\nRelationships: ${relsLabel}\nDepth: ${item.depth}\nConfidence: ${item.confidence}\nReason: ${item.reason}\nLocation: ${fileLoc}`;
        ti.iconPath = new vscode.ThemeIcon(
          element.group === "affectedTests" ? "beaker" : "symbol-function"
        );
        ti.accessibilityInformation = {
          label: `${displayName}, ${relsLabel}, depth ${item.depth}, ${fileLoc}${heuristicTag}`,
          role: "treeitem",
        };
        ti.command = {
          command: "neurocode.openLocation",
          title: "Open Symbol Location",
          arguments: [
            {
              nodeId: item.id,
              project: element.snapshot.project,
              revision: element.snapshot.revision,
              relativePath: item.file_path,
              fallbackLine: item.line_number,
            } satisfies OpenLocationArgs,
          ],
        };
        return ti;
      }

      case "edge": {
        const e = element.edge;
        const dirNote =
          e.traversal === "reverse" ? " [stored container -> child, walked in reverse]" : "";
        const label = `${e.relationship_type}: ${e.source_id} -> ${e.target_id}`;
        const ti = new vscode.TreeItem(label, vscode.TreeItemCollapsibleState.None);
        ti.id = `edge:${element.parentItem.id}:${element.index}:${e.source_id}:${e.target_id}:${e.relationship_type}`;
        ti.description = `stored direction (${e.traversal})${dirNote}`;
        ti.tooltip = `Stored graph edge: (${e.source_id}) -[:${e.relationship_type}]-> (${e.target_id})\nPath traversal step: ${e.traversal}`;
        ti.iconPath = new vscode.ThemeIcon(
          e.traversal === "reverse" ? "arrow-small-left" : "arrow-small-right"
        );
        const jumpId = e.traversal === "reverse" ? e.source_id : e.target_id;
        ti.command = {
          command: "neurocode.openLocation",
          title: "Open Edge Endpoint",
          arguments: [
            {
              nodeId: jumpId,
              project: element.snapshot.project,
              revision: element.snapshot.revision,
            } satisfies OpenLocationArgs,
          ],
        };
        return ti;
      }

      case "loadMore": {
        const ti = new vscode.TreeItem(
          element.label,
          vscode.TreeItemCollapsibleState.None
        );
        ti.id = `loadMore:${element.group}`;
        ti.description = element.description;
        ti.iconPath = new vscode.ThemeIcon("ellipsis");
        ti.command = {
          command: "neurocode.loadMoreGroup",
          title: element.label,
          arguments: [element.group],
        };
        return ti;
      }
    }
  }

  getChildren(element?: ImpactTreeNode): ImpactTreeNode[] {
    if (!element) {
      if (this.viewMessage.kind !== "idle" && this.viewMessage.text) {
        const iconMap: Record<ViewMessageState["kind"], string> = {
          idle: "info",
          loading: "sync~spin",
          untrusted: "shield",
          offline: "debug-disconnect",
          unindexed: "folder",
          error: "warning",
        };
        const nodes: ImpactTreeNode[] = [
          {
            kind: "message",
            id: `state:${this.viewMessage.kind}`,
            label: this.viewMessage.text,
            icon: iconMap[this.viewMessage.kind],
          },
        ];
        if (!this.snapshot) {
          return nodes;
        }
      }

      if (!this.snapshot) {
        return [
          {
            kind: "message",
            id: "state:empty",
            label: this.viewMessage.text,
            icon: "type-hierarchy-sub",
          },
        ];
      }

      const top: ImpactTreeNode[] = [{ kind: "header", snapshot: this.snapshot }];
      if (this.snapshot.dirtyAtRequest) {
        top.push({
          kind: "banner",
          id: "banner:dirty",
          label: "Unsaved edits in buffer: results reflect the indexed saved version",
          description: "Save file & run Refresh to include edits",
          icon: "warning",
          commandId: "neurocode.refresh",
        });
      }
      if (this.snapshot.staleRevision !== null) {
        const revMsg =
          this.snapshot.staleRevision < 0
            ? "Indexed project removed or unavailable — run Refresh or Select Project"
            : `Stale data: graph moved to rev ${this.snapshot.staleRevision} (showing rev ${this.snapshot.revision})`;
        top.push({
          kind: "banner",
          id: "banner:stale",
          label: revMsg,
          description: "Click to refresh",
          icon: "history",
          commandId: "neurocode.refresh",
        });
      }
      if (this.snapshot.truncated) {
        top.push({
          kind: "banner",
          id: "banner:truncated",
          label: "Incomplete traversal: static graph cap reached (results are partial)",
          description: "Reduce depth or inspect narrower symbol",
          icon: "warning",
        });
      }

      for (const group of visibleGroupsForMode(this.snapshot)) {
        top.push({ kind: "group", group, snapshot: this.snapshot });
      }
      return top;
    }

    if (element.kind === "group") {
      const items = getGroupItems(element.snapshot, element.group);
      const meta = groupMeta(element.snapshot, element.group);
      const children: ImpactTreeNode[] = items.map((item) => ({
        kind: "item",
        group: element.group,
        item,
        snapshot: element.snapshot,
      }));
      if (children.length === 0) {
        children.push({
          kind: "message",
          id: `empty:${element.group}`,
          label:
            element.group === "affectedTests"
              ? `No heuristic affected tests found at rev ${element.snapshot.revision} (depth ${element.snapshot.maxDepth})`
              : `No static matches found at rev ${element.snapshot.revision} (depth ${element.snapshot.maxDepth})`,
          icon: "circle-slash",
        });
      } else if (meta.hasMore) {
        children.push({
          kind: "loadMore",
          group: element.group,
          label: meta.nextLabel,
          description: "Click to fetch next page",
          snapshot: element.snapshot,
        });
      }
      return children;
    }

    if (element.kind === "item") {
      return element.item.path.map((edge, index) => ({
        kind: "edge",
        edge,
        index,
        parentItem: element.item,
        snapshot: element.snapshot,
      }));
    }

    return [];
  }
}
