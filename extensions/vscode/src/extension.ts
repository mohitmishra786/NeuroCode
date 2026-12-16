import * as fs from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";

import {
  NeuroCodeApiClient,
  NeuroCodeApiError,
  NeuroCodeConnectionError,
  NeuroCodeRequestAbortedError,
} from "./apiClient.js";
import { ImpactSessionStore, RevisionMismatchError } from "./impactState.js";
import { ImpactTreeDataProvider, type OpenLocationArgs } from "./impactTreeProvider.js";
import {
  isPathInsideRoot,
  normalizeFsPath,
  sha256Hex,
  sourceRangeToUtf16Range,
} from "./positions.js";
import type {
  AnalysisMode,
  AnalysisSnapshotState,
  EvidenceGroupKey,
  ProjectInfo,
} from "./types.js";
import {
  findContainingWorkspaceFolder,
  findMatchingProjectsForFile,
  resolveWorkspaceProject,
  type WorkspaceFolderRef,
} from "./workspaceResolver.js";
import { NeuroCodeWsClient } from "./wsClient.js";

const SELECTED_PROJECT_STORAGE_KEY = "neurocode.selectedProjectByFolder";

interface ActiveEditorContext {
  uri: vscode.Uri;
  line: number;
  character: number;
}

export interface NeuroCodeExtensionController {
  getStateSnapshot(): AnalysisSnapshotState | null;
  getViewMessage(): string;
  getTreeChildren(element?: unknown): unknown[];
  getSelectedProject(folderPath: string): string | undefined;
}

export function activate(
  context: vscode.ExtensionContext
): NeuroCodeExtensionController {
  const store = new ImpactSessionStore();
  const treeProvider = new ImpactTreeDataProvider();
  const statusBar = vscode.window.createStatusBarItem(
    vscode.StatusBarAlignment.Left,
    10
  );
  statusBar.command = "neurocode.analyzeActiveSymbol";
  statusBar.text = "$(type-hierarchy-sub) NeuroCode";
  statusBar.tooltip = "NeuroCode Local Impact Analysis";
  statusBar.show();

  const treeView = vscode.window.createTreeView("neurocode.impactView", {
    treeDataProvider: treeProvider,
    showCollapseAll: true,
  });

  const getConfig = () => vscode.workspace.getConfiguration("neurocode");
  const getBaseUrl = () =>
    String(getConfig().get<string>("apiBaseUrl") ?? "http://127.0.0.1:8000");
  const getTimeoutMs = () =>
    Number(getConfig().get<number>("requestTimeoutMs") ?? 5000);
  const getDefaultDepth = () =>
    Math.min(10, Math.max(1, Number(getConfig().get<number>("defaultDepth") ?? 3)));
  const getPageSize = () =>
    Math.min(500, Math.max(10, Number(getConfig().get<number>("pageSize") ?? 100)));

  const api = new NeuroCodeApiClient({
    getBaseUrl,
    getTimeoutMs,
  });

  let lastMode: AnalysisMode = "impact";
  let lastEditorContext: ActiveEditorContext | null = null;
  let lastResolution: { project: ProjectInfo; folder: WorkspaceFolderRef } | null = null;

  const syncUi = (): void => {
    const snap = store.currentSnapshot;
    const msg = store.currentViewState;
    treeProvider.setState(snap, msg);

    if (!vscode.workspace.isTrusted) {
      treeView.message =
        "Workspace is not trusted. Grant Workspace Trust to use NeuroCode.";
      statusBar.text = "$(shield) NeuroCode: Untrusted";
      return;
    }

    if (snap) {
      treeView.message =
        msg.kind === "loading" || msg.kind === "error" ? msg.text : undefined;
      const staleSuffix = snap.staleRevision !== null ? " (stale)" : "";
      const dirtySuffix = snap.dirtyAtRequest ? " *" : "";
      statusBar.text = `$(type-hierarchy-sub) NeuroCode: ${snap.project} r${snap.revision}${dirtySuffix}${staleSuffix}`;
    } else {
      treeView.message = msg.text || undefined;
      if (msg.kind === "offline") {
        statusBar.text = "$(debug-disconnect) NeuroCode: Offline";
      } else if (msg.kind === "loading") {
        statusBar.text = "$(sync~spin) NeuroCode: Analyzing...";
      } else {
        statusBar.text = "$(type-hierarchy-sub) NeuroCode";
      }
    }
  };

  const wsClient = new NeuroCodeWsClient({
    getBaseUrl,
    onMessage: (msg) => {
      const { activeBecameStale } = store.handleWsMessage(msg);
      if (activeBecameStale) {
        syncUi();
      }
    },
  });

  if (vscode.workspace.isTrusted) {
    wsClient.connect();
  }

  const getStoredSelections = (): Record<string, string> => {
    return (
      context.workspaceState.get<Record<string, string>>(
        SELECTED_PROJECT_STORAGE_KEY
      ) ?? {}
    );
  };

  const saveSelection = async (folderKey: string, projectId: string): Promise<void> => {
    const next = { ...getStoredSelections(), [folderKey]: projectId };
    await context.workspaceState.update(SELECTED_PROJECT_STORAGE_KEY, next);
  };

  const clearSelection = async (folderKey: string): Promise<void> => {
    const current = { ...getStoredSelections() };
    delete current[folderKey];
    await context.workspaceState.update(SELECTED_PROJECT_STORAGE_KEY, current);
  };

  const captureActivePythonContext = (): {
    doc: vscode.TextDocument;
    position: vscode.Position;
  } | null => {
    const active = vscode.window.activeTextEditor;
    if (active && active.document.languageId === "python") {
      lastEditorContext = {
        uri: active.document.uri,
        line: active.selection.active.line,
        character: active.selection.active.character,
      };
      return { doc: active.document, position: active.selection.active };
    }
    if (lastEditorContext) {
      const openDoc = vscode.workspace.textDocuments.find(
        (d) => d.uri.toString() === lastEditorContext?.uri.toString()
      );
      if (openDoc && openDoc.languageId === "python") {
        return {
          doc: openDoc,
          position: new vscode.Position(
            lastEditorContext.line,
            lastEditorContext.character
          ),
        };
      }
    }
    return null;
  };

  const getWorkspaceFolderRefs = (): WorkspaceFolderRef[] =>
    (vscode.workspace.workspaceFolders ?? []).map((wf) => ({
      name: wf.name,
      fsPath: wf.uri.fsPath,
      scheme: wf.uri.scheme,
    }));

  const promptAmbiguousProject = async (
    folder: WorkspaceFolderRef,
    candidates: readonly ProjectInfo[]
  ): Promise<ProjectInfo | undefined> => {
    const picked = await vscode.window.showQuickPick(
      candidates.map((c) => ({
        label: c.name,
        description: `${c.id} (rev ${c.revision})`,
        detail: c.root_path,
        project: c,
      })),
      {
        title: `Select Indexed NeuroCode Project for ${folder.name}`,
        placeHolder:
          "Multiple indexed projects match this folder; select one to bind.",
        ignoreFocusOut: true,
      }
    );
    return picked?.project;
  };

  const requireTrustedWorkspace = (): boolean => {
    if (!vscode.workspace.isTrusted) {
      store.setViewMessage(
        {
          kind: "untrusted",
          text: "Workspace Trust is required before NeuroCode resolves workspace files or queries your local API.",
        },
        true
      );
      syncUi();
      void vscode.window.showWarningMessage(
        "NeuroCode requires a trusted workspace before querying your local API."
      );
      return false;
    }
    return true;
  };

  const runAnalysis = async (mode: AnalysisMode): Promise<void> => {
    if (!requireTrustedWorkspace()) {
      return;
    }
    lastMode = mode;

    const targetCtx = captureActivePythonContext();
    if (!targetCtx) {
      void vscode.window.showInformationMessage(
        "Open a Python file and place your cursor on a function, method, class, or variable first."
      );
      return;
    }

    const { doc, position } = targetCtx;
    if (doc.uri.scheme !== "file") {
      store.setViewMessage(
        {
          kind: "error",
          text: `Unsupported document scheme '${doc.uri.scheme}'. Only local file:// Python documents are supported.`,
        },
        true
      );
      syncUi();
      return;
    }

    const dirtyAtRequest = doc.isDirty;
    if (dirtyAtRequest) {
      void vscode.window.showWarningMessage(
        `Unsaved changes in ${path.basename(doc.uri.fsPath)}: NeuroCode analyzes the indexed saved version on disk. Save the file manually and run Refresh once reindexed.`
      );
    }

    const docVersionAtStart = doc.version;
    const { token, signal } = store.beginRequest("Resolving symbol & impact...");
    syncUi();

    try {
      const indexedProjects = await api.getProjects(signal);
      if (!store.isCurrentToken(token)) {
        return;
      }

      const resolution = await resolveWorkspaceProject({
        documentScheme: doc.uri.scheme,
        documentFsPath: doc.uri.fsPath,
        workspaceFolders: getWorkspaceFolderRefs(),
        indexedProjects,
        storedSelections: getStoredSelections(),
        saveSelection,
        clearSelection,
        promptAmbiguousProject,
      });

      if (!store.isCurrentToken(token)) {
        return;
      }

      if (resolution.status !== "ok") {
        if (resolution.status === "not_indexed") {
          store.setViewMessage({ kind: "unindexed", text: resolution.reason }, true);
        } else if (resolution.status === "cancelled") {
          store.setViewMessage({ kind: "idle", text: resolution.reason }, false);
        } else {
          store.setViewMessage({ kind: "error", text: resolution.reason }, true);
        }
        syncUi();
        return;
      }

      lastResolution = {
        project: resolution.project,
        folder: resolution.workspaceFolder,
      };

      const sym = await api.getSymbolAtPosition(
        {
          project: resolution.project.id,
          relativePath: resolution.relativePath,
          line: position.line,
          character: position.character,
        },
        signal
      );

      if (!store.isCurrentToken(token)) {
        return;
      }

      // If document switched or clean buffer changed while awaiting resolution, discard stale lookup.
      if (!dirtyAtRequest && doc.version !== docVersionAtStart) {
        return;
      }

      const depth =
        mode === "callers" || mode === "callees" ? 1 : getDefaultDepth();
      const pageSize = getPageSize();

      if (mode === "impact") {
        const impactResp = await api.getImpact(
          sym.node_id,
          {
            maxDepth: depth,
            project: sym.project,
            limit: pageSize,
            offset: 0,
          },
          signal
        );
        if (!store.isCurrentToken(token)) {
          return;
        }
        if (impactResp.revision !== sym.revision) {
          store.setViewMessage(
            {
              kind: "error",
              text: `Revision changed (${sym.revision} -> ${impactResp.revision}) during analysis. Click Refresh.`,
              retryable: true,
            },
            false
          );
          syncUi();
          return;
        }
        const built = ImpactSessionStore.buildFromImpactResponse(impactResp, {
          mode,
          projectRoot: resolution.project.root_path,
          pageSize,
          fileUri: doc.uri.toString(),
          relativePath: sym.relative_path,
          contentHash: sym.content_hash,
          dirtyAtRequest: doc.isDirty,
        });
        store.applyInitialResult(token, built);
      } else if (mode === "callers") {
        const callersResp = await api.getCallers(
          sym.node_id,
          {
            maxDepth: depth,
            project: sym.project,
            limit: pageSize,
            offset: 0,
          },
          signal
        );
        if (!store.isCurrentToken(token)) {
          return;
        }
        if (callersResp.revision !== sym.revision) {
          store.setViewMessage(
            {
              kind: "error",
              text: `Revision changed (${sym.revision} -> ${callersResp.revision}) during analysis. Click Refresh.`,
              retryable: true,
            },
            false
          );
          syncUi();
          return;
        }
        const built: AnalysisSnapshotState = {
          mode,
          project: callersResp.project,
          projectRoot: resolution.project.root_path,
          revision: callersResp.revision,
          maxDepth: callersResp.max_depth,
          pageSize,
          target: callersResp.node,
          fileUri: doc.uri.toString(),
          relativePath: sym.relative_path,
          contentHash: sym.content_hash,
          dirtyAtRequest: doc.isDirty,
          staleRevision: null,
          truncated: callersResp.truncated,
          disclaimer: callersResp.disclaimer,
          heuristicRule: "",
          incomingLoadedCount: callersResp.callers.length,
          incomingTotal: callersResp.total,
          incomingHasMore: callersResp.has_more,
          outgoingTotal: 0,
          outgoingHasMore: false,
          affectedTestsTotal: 0,
          affectedTestsHasMore: false,
          directCallers: callersResp.callers.filter((i) => i.depth === 1),
          indirectDependents: callersResp.callers.filter((i) => i.depth >= 2),
          callees: [],
          affectedTests: [],
        };
        store.applyInitialResult(token, built);
      } else if (mode === "callees") {
        const calleesResp = await api.getCallees(
          sym.node_id,
          {
            maxDepth: depth,
            project: sym.project,
            limit: pageSize,
            offset: 0,
          },
          signal
        );
        if (!store.isCurrentToken(token)) {
          return;
        }
        if (calleesResp.revision !== sym.revision) {
          store.setViewMessage(
            {
              kind: "error",
              text: `Revision changed (${sym.revision} -> ${calleesResp.revision}) during analysis. Click Refresh.`,
              retryable: true,
            },
            false
          );
          syncUi();
          return;
        }
        const built: AnalysisSnapshotState = {
          mode,
          project: calleesResp.project,
          projectRoot: resolution.project.root_path,
          revision: calleesResp.revision,
          maxDepth: calleesResp.max_depth,
          pageSize,
          target: calleesResp.node,
          fileUri: doc.uri.toString(),
          relativePath: sym.relative_path,
          contentHash: sym.content_hash,
          dirtyAtRequest: doc.isDirty,
          staleRevision: null,
          truncated: calleesResp.truncated,
          disclaimer: calleesResp.disclaimer,
          heuristicRule: "",
          incomingLoadedCount: 0,
          incomingTotal: 0,
          incomingHasMore: false,
          outgoingTotal: calleesResp.total,
          outgoingHasMore: calleesResp.has_more,
          affectedTestsTotal: 0,
          affectedTestsHasMore: false,
          directCallers: [],
          indirectDependents: [],
          callees: calleesResp.callees,
          affectedTests: [],
        };
        store.applyInitialResult(token, built);
      } else {
        const testsResp = await api.getAffectedTests(
          sym.node_id,
          {
            maxDepth: depth,
            project: sym.project,
            limit: pageSize,
            offset: 0,
          },
          signal
        );
        if (!store.isCurrentToken(token)) {
          return;
        }
        if (testsResp.revision !== sym.revision) {
          store.setViewMessage(
            {
              kind: "error",
              text: `Revision changed (${sym.revision} -> ${testsResp.revision}) during analysis. Click Refresh.`,
              retryable: true,
            },
            false
          );
          syncUi();
          return;
        }
        const built: AnalysisSnapshotState = {
          mode,
          project: testsResp.project,
          projectRoot: resolution.project.root_path,
          revision: testsResp.revision,
          maxDepth: testsResp.max_depth,
          pageSize,
          target: testsResp.node,
          fileUri: doc.uri.toString(),
          relativePath: sym.relative_path,
          contentHash: sym.content_hash,
          dirtyAtRequest: doc.isDirty,
          staleRevision: null,
          truncated: testsResp.truncated,
          disclaimer: testsResp.disclaimer,
          heuristicRule: testsResp.heuristic_rule,
          incomingLoadedCount: 0,
          incomingTotal: 0,
          incomingHasMore: false,
          outgoingTotal: 0,
          outgoingHasMore: false,
          affectedTestsTotal: testsResp.total,
          affectedTestsHasMore: testsResp.has_more,
          directCallers: [],
          indirectDependents: [],
          callees: [],
          affectedTests: testsResp.tests,
        };
        store.applyInitialResult(token, built);
      }

      syncUi();
    } catch (err: unknown) {
      if (err instanceof NeuroCodeRequestAbortedError || !store.isCurrentToken(token)) {
        return;
      }
      if (err instanceof NeuroCodeConnectionError) {
        store.setViewMessage(
          {
            kind: "offline",
            text: `${err.message}. Start the local NeuroCode API server (default http://127.0.0.1:8000) or update neurocode.apiBaseUrl.`,
          },
          true
        );
      } else if (err instanceof NeuroCodeApiError) {
        const guidance =
          err.code === "stale_source"
            ? "Indexed bytes differ from disk. Save your file and wait for incremental indexing (or reindex the project), then run Refresh."
            : err.code === "not_found" || err.code === "project_not_found"
              ? `${err.message}. Reindex the workspace locally and run Refresh.`
              : err.message;
        store.setViewMessage(
          { kind: "error", text: guidance, retryable: err.retryable },
          false
        );
      } else {
        const msg = err instanceof Error ? err.message : String(err);
        store.setViewMessage({ kind: "error", text: msg }, false);
      }
      syncUi();
    }
  };

  const handleLoadMoreGroup = async (group: EvidenceGroupKey): Promise<void> => {
    if (!requireTrustedWorkspace()) {
      return;
    }
    const snap = store.currentSnapshot;
    if (!snap) {
      return;
    }
    const { token, signal } = store.beginRequest("Loading next evidence page...");
    syncUi();
    try {
      const pageSize = snap.pageSize;
      if (group === "directCallers" || group === "indirectDependents") {
        if (snap.mode === "callers") {
          const resp = await api.getCallers(
            snap.target.id,
            {
              maxDepth: snap.maxDepth,
              project: snap.project,
              limit: pageSize,
              offset: snap.incomingLoadedCount,
            },
            signal
          );
          store.mergeNextPage(token, group, {
            revision: resp.revision,
            items: resp.callers,
            total: resp.total,
            hasMore: resp.has_more,
            truncated: resp.truncated,
          });
        } else {
          const resp = await api.getImpact(
            snap.target.id,
            {
              maxDepth: snap.maxDepth,
              project: snap.project,
              limit: pageSize,
              offset: snap.incomingLoadedCount,
            },
            signal
          );
          store.mergeNextPage(token, group, {
            revision: resp.revision,
            items: resp.incoming,
            total: resp.total_incoming,
            hasMore: resp.has_more_incoming,
            truncated: resp.truncated,
          });
        }
      } else if (group === "callees") {
        if (snap.mode === "callees") {
          const resp = await api.getCallees(
            snap.target.id,
            {
              maxDepth: snap.maxDepth,
              project: snap.project,
              limit: pageSize,
              offset: snap.callees.length,
            },
            signal
          );
          store.mergeNextPage(token, group, {
            revision: resp.revision,
            items: resp.callees,
            total: resp.total,
            hasMore: resp.has_more,
            truncated: resp.truncated,
          });
        } else {
          const resp = await api.getImpact(
            snap.target.id,
            {
              maxDepth: snap.maxDepth,
              project: snap.project,
              limit: pageSize,
              offset: snap.callees.length,
            },
            signal
          );
          store.mergeNextPage(token, group, {
            revision: resp.revision,
            items: resp.outgoing,
            total: resp.total_outgoing,
            hasMore: resp.has_more_outgoing,
            truncated: resp.truncated,
          });
        }
      } else {
        const resp = await api.getAffectedTests(
          snap.target.id,
          {
            maxDepth: snap.maxDepth,
            project: snap.project,
            limit: pageSize,
            offset: snap.affectedTests.length,
          },
          signal
        );
        store.mergeNextPage(token, group, {
          revision: resp.revision,
          items: resp.tests,
          total: resp.total,
          hasMore: resp.has_more,
          truncated: resp.truncated,
        });
      }
      store.setViewMessage({ kind: "idle", text: "" }, false);
      syncUi();
    } catch (err: unknown) {
      if (err instanceof NeuroCodeRequestAbortedError || !store.isCurrentToken(token)) {
        return;
      }
      if (err instanceof RevisionMismatchError) {
        store.setViewMessage({ kind: "error", text: err.message, retryable: true }, false);
        void vscode.window.showWarningMessage(err.message);
      } else {
        const msg = err instanceof Error ? err.message : String(err);
        store.setViewMessage({ kind: "error", text: msg }, false);
      }
      syncUi();
    }
  };

  const handleOpenLocation = async (rawArgs?: OpenLocationArgs): Promise<void> => {
    if (!requireTrustedWorkspace() || !rawArgs) {
      return;
    }
    const snap = store.currentSnapshot;
    const projectRoot = snap?.projectRoot ?? lastResolution?.project.root_path;
    if (!projectRoot) {
      void vscode.window.showWarningMessage(
        "No active NeuroCode workspace root is bound for source navigation."
      );
      return;
    }

    try {
      const source = await api.getSource(rawArgs.nodeId, {
        expectedRevision: rawArgs.revision,
      });

      if (source.project !== rawArgs.project) {
        void vscode.window.showErrorMessage(
          `Refused navigation: source project '${source.project}' does not match '${rawArgs.project}'.`
        );
        return;
      }

      const targetPath = path.resolve(projectRoot, source.relative_path);
      if (!isPathInsideRoot(targetPath, projectRoot)) {
        void vscode.window.showErrorMessage(
          `Refused navigation: '${source.relative_path}' resolves outside indexed workspace root.`
        );
        return;
      }
      if (!fs.existsSync(targetPath)) {
        void vscode.window.showWarningMessage(
          `Indexed file '${source.relative_path}' does not exist on disk.`
        );
        return;
      }

      const openDoc = vscode.workspace.textDocuments.find(
        (d) =>
          d.uri.scheme === "file" &&
          normalizeFsPath(d.uri.fsPath) === normalizeFsPath(targetPath)
      );
      if (openDoc?.isDirty) {
        void vscode.window.showWarningMessage(
          `Refused range jump in ${path.basename(targetPath)}: buffer has unsaved edits that may shift indexed line numbers. Save first and refresh.`
        );
        await vscode.window.showTextDocument(openDoc, { preserveFocus: false });
        return;
      }

      const diskBytes = fs.readFileSync(targetPath);
      if (sha256Hex(diskBytes) !== source.content_hash) {
        void vscode.window.showWarningMessage(
          `Stale source: ${source.relative_path} on disk no longer matches indexed rev ${source.revision}. Refresh analysis.`
        );
        return;
      }

      const targetUri = vscode.Uri.file(targetPath);
      const doc = await vscode.workspace.openTextDocument(targetUri);
      const utf16 = sourceRangeToUtf16Range(
        doc.getText(),
        source.definition.start_line,
        source.definition.start_column,
        source.definition.end_line,
        source.definition.end_column
      );
      if (!utf16) {
        void vscode.window.showWarningMessage(
          `Stored source coordinates for ${rawArgs.nodeId} exceed document bounds.`
        );
        return;
      }

      const editor = await vscode.window.showTextDocument(doc, {
        preserveFocus: false,
        preview: false,
      });
      const range = new vscode.Range(
        new vscode.Position(utf16.startLine, utf16.startCharacter),
        new vscode.Position(utf16.endLine, utf16.endCharacter)
      );
      editor.selection = new vscode.Selection(range.start, range.start);
      editor.revealRange(range, vscode.TextEditorRevealType.InCenterIfOutsideViewport);
    } catch (err: unknown) {
      if (err instanceof NeuroCodeApiError) {
        if (err.code === "revision_conflict" && err.revision !== undefined && snap) {
          store.handleWsMessage({
            type: "graph_updated",
            project: snap.project,
            revision: err.revision,
          });
          syncUi();
        }
        if (err.code === "unsupported") {
          void vscode.window.showInformationMessage(
            `${rawArgs.nodeId} has no single source file range.`
          );
          return;
        }
        void vscode.window.showWarningMessage(
          `Cannot open verified location (${err.code}): ${err.message}`
        );
        return;
      }
      const msg = err instanceof Error ? err.message : String(err);
      void vscode.window.showErrorMessage(`Failed to open location: ${msg}`);
    }
  };

  const handleSelectProject = async (): Promise<void> => {
    if (!requireTrustedWorkspace()) {
      return;
    }
    const folders = getWorkspaceFolderRefs();
    if (folders.length === 0) {
      void vscode.window.showInformationMessage(
        "Open a local folder in VS Code before selecting a NeuroCode project."
      );
      return;
    }
    let targetFolder: WorkspaceFolderRef | undefined;
    const active = captureActivePythonContext();
    if (active && active.doc.uri.scheme === "file") {
      targetFolder =
        findContainingWorkspaceFolder(active.doc.uri.fsPath, folders) ?? undefined;
    }
    if (!targetFolder) {
      if (folders.length === 1) {
        targetFolder = folders[0];
      } else {
        const pickedFolder = await vscode.window.showQuickPick(
          folders.map((f) => ({ label: f.name, description: f.fsPath, folder: f })),
          { title: "Select Workspace Folder" }
        );
        targetFolder = pickedFolder?.folder;
      }
    }
    if (!targetFolder) {
      return;
    }

    try {
      const projects = await api.getProjects();
      const folderKey = normalizeFsPath(targetFolder.fsPath);
      const matching = active
        ? findMatchingProjectsForFile(active.doc.uri.fsPath, targetFolder, projects)
        : projects.filter((p) => {
            if (!p.root_path) {
              return false;
            }
            return (
              isPathInsideRoot(p.root_path, targetFolder.fsPath) ||
              isPathInsideRoot(targetFolder.fsPath, p.root_path)
            );
          });

      const list = matching.length > 0 ? matching : projects;
      if (list.length === 0) {
        void vscode.window.showInformationMessage(
          "No indexed NeuroCode projects were returned by the local backend."
        );
        return;
      }
      const picked = await promptAmbiguousProject(targetFolder, list);
      if (!picked) {
        return;
      }
      await saveSelection(folderKey, picked.id);
      lastResolution = { project: picked, folder: targetFolder };
      void vscode.window.showInformationMessage(
        `NeuroCode bound folder '${targetFolder.name}' to indexed project '${picked.id}' (rev ${picked.revision}).`
      );
      if (store.currentSnapshot && store.currentSnapshot.project !== picked.id) {
        store.clear();
        syncUi();
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      void vscode.window.showErrorMessage(`Could not list NeuroCode projects: ${msg}`);
    }
  };

  context.subscriptions.push(
    treeView,
    treeProvider,
    statusBar,
    wsClient,
    vscode.commands.registerCommand("neurocode.analyzeActiveSymbol", () =>
      runAnalysis("impact")
    ),
    vscode.commands.registerCommand("neurocode.showCallers", () =>
      runAnalysis("callers")
    ),
    vscode.commands.registerCommand("neurocode.showCallees", () =>
      runAnalysis("callees")
    ),
    vscode.commands.registerCommand("neurocode.showAffectedTests", () =>
      runAnalysis("affectedTests")
    ),
    vscode.commands.registerCommand("neurocode.refresh", () => runAnalysis(lastMode)),
    vscode.commands.registerCommand("neurocode.selectProject", handleSelectProject),
    vscode.commands.registerCommand("neurocode.openLocation", handleOpenLocation),
    vscode.commands.registerCommand("neurocode.loadMoreGroup", handleLoadMoreGroup),
    vscode.commands.registerCommand("neurocode.clearResults", () => {
      store.clear();
      syncUi();
    }),
    vscode.window.onDidChangeActiveTextEditor((editor) => {
      if (editor && editor.document.languageId === "python") {
        lastEditorContext = {
          uri: editor.document.uri,
          line: editor.selection.active.line,
          character: editor.selection.active.character,
        };
      }
      store.cancelInFlight();
    }),
    vscode.workspace.onDidChangeTextDocument((event) => {
      if (
        store.markActiveDirty(
          event.document.isDirty,
          event.document.uri.toString()
        )
      ) {
        syncUi();
      }
    }),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (store.markActiveDirty(doc.isDirty, doc.uri.toString())) {
        syncUi();
      }
    }),
    vscode.workspace.onDidGrantWorkspaceTrust(() => {
      wsClient.connect();
      syncUi();
    }),
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (event.affectsConfiguration("neurocode.apiBaseUrl")) {
        store.invalidateContext();
        wsClient.reconnect();
        syncUi();
      }
    }),
    {
      dispose: () => {
        store.dispose();
      },
    }
  );

  syncUi();

  return {
    getStateSnapshot: () => store.currentSnapshot,
    getViewMessage: () => store.currentViewState.text,
    getTreeChildren: (el?: unknown) =>
      treeProvider.getChildren(el as never),
    getSelectedProject: (folderPath: string) =>
      getStoredSelections()[normalizeFsPath(folderPath)],
  };
}

export function deactivate(): void {
  // All subscriptions, sockets, and abort controllers are disposed via context.subscriptions.
}
