import * as assert from "node:assert/strict";
import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";
import * as vscode from "vscode";

interface HostImpactItem {
  id: string;
}

interface HostSnapshot {
  project: string;
  revision: number;
  target: { id: string };
  dirtyAtRequest: boolean;
  staleRevision: number | null;
  incomingTotal: number;
  incomingHasMore: boolean;
  directCallers: HostImpactItem[];
  indirectDependents: HostImpactItem[];
  callees: HostImpactItem[];
  affectedTests: HostImpactItem[];
}

interface NeuroCodeExtensionController {
  getStateSnapshot(): HostSnapshot | null;
  getViewMessage(): string;
  getTreeChildren(element?: unknown): unknown[];
  getSelectedProject(folderPath: string): string | undefined;
}

interface OpenLocationArgs {
  nodeId: string;
  project: string;
  revision: number;
}

interface HostConfig {
  apiBaseUrl: string;
  controlUrl: string;
  projARoot: string;
  projBRoot: string;
  untouchedHashes: Record<string, string>;
}

function loadConfig(): HostConfig {
  const cfgPath = process.env.NEUROCODE_HOST_CONFIG;
  assert.ok(cfgPath, "NEUROCODE_HOST_CONFIG env var must be set");
  return JSON.parse(fs.readFileSync(cfgPath, "utf8")) as HostConfig;
}

function sha256File(filePath: string): string {
  return createHash("sha256").update(fs.readFileSync(filePath)).digest("hex");
}

async function waitFor(
  predicate: () => boolean | Promise<boolean>,
  timeoutMs = 15000,
  intervalMs = 150
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) {
      return;
    }
    await new Promise((r) => setTimeout(r, intervalMs));
  }
  throw new Error(`Timed out after ${timeoutMs}ms waiting for condition`);
}

suite("NeuroCode Extension Development Host E2E", () => {
  const cfg = loadConfig();
  let controller: NeuroCodeExtensionController;

  suiteSetup(async () => {
    assert.equal(vscode.workspace.isTrusted, true, "Host workspace must be trusted");
    const ext = vscode.extensions.getExtension<NeuroCodeExtensionController>(
      "neurocode-local.neurocode-local"
    );
    assert.ok(ext, "NeuroCode extension must be discovered in Extension Host");
    controller = await ext.activate();
    assert.equal(ext.isActive, true, "NeuroCode extension must activate");
  });

  test("analyzes nested Unicode method, inspects dependency path chain, and opens affected test", async () => {
    const serviceFile = path.join(cfg.projARoot, "pkg", "service.py");
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(serviceFile));
    const editor = await vscode.window.showTextDocument(doc);
    // Position cursor inside Processor.café body (contains '🚀')
    const text = doc.getText();
    const markerOffset = text.indexOf("return compute(amount)");
    assert.ok(markerOffset >= 0, "Expected return compute(amount) in service.py");
    const pos = doc.positionAt(markerOffset + 2);
    editor.selection = new vscode.Selection(pos, pos);

    await vscode.commands.executeCommand("neurocode.analyzeActiveSymbol");
    const snap = controller.getStateSnapshot();
    assert.ok(snap, "Expected analysis snapshot after analyzeActiveSymbol");
    assert.equal(snap.project, "proj-a");
    assert.equal(snap.revision, 1);
    assert.equal(snap.target.id, "proj-a::pkg/service.py::Processor::café");
    assert.ok(
      snap.callees.some((c) => c.id === "proj-a::core.py::compute"),
      "Expected core.compute in callees"
    );
    assert.ok(
      snap.affectedTests.some((t) => t.id === "proj-a::tests/test_flow.py::test_processor_flow"),
      "Expected test_processor_flow in potentially affected tests"
    );

    // Inspect dependency chain stored direction on tree nodes
    const topChildren = controller.getTreeChildren() as Array<{ kind: string; group?: string; id?: string }>;
    assert.ok(topChildren.some((c) => c.kind === "header"), "Expected header node");
    const testsGroup = topChildren.find(
      (c) => c.kind === "group" && c.group === "affectedTests"
    );
    assert.ok(testsGroup, "Expected affectedTests group");
    const testItems = controller.getTreeChildren(testsGroup) as Array<{
      kind: string;
      item?: { id: string };
    }>;
    const flowTestNode = testItems.find(
      (t) => t.kind === "item" && t.item?.id === "proj-a::tests/test_flow.py::test_processor_flow"
    );
    assert.ok(flowTestNode, "Expected test_processor_flow item node in tree");
    const edgeSteps = controller.getTreeChildren(flowTestNode) as Array<{
      kind: string;
      edge?: { source_id: string; target_id: string; relationship_type: string; traversal: string };
    }>;
    assert.ok(edgeSteps.length >= 1, "Expected expandable dependency path steps");
    assert.ok(
      edgeSteps.some((s) => s.edge?.relationship_type === "CALLS"),
      "Expected CALLS relationship in dependency path chain"
    );

    // Open verified affected test location & verify exact URI and UTF-16 range
    const openArgs: OpenLocationArgs = {
      nodeId: "proj-a::tests/test_flow.py::test_processor_flow",
      project: "proj-a",
      revision: snap.revision,
    };
    await vscode.commands.executeCommand("neurocode.openLocation", openArgs);
    const activeEd = vscode.window.activeTextEditor;
    assert.ok(activeEd, "Expected active editor after openLocation");
    assert.equal(
      fs.realpathSync.native(activeEd.document.uri.fsPath),
      fs.realpathSync.native(path.join(cfg.projARoot, "tests", "test_flow.py"))
    );
    assert.ok(
      activeEd.document.lineAt(activeEd.selection.active.line).text.includes("def test_processor_flow")
    );
  });

  test("pages 125 callers to reach caller 125 on page two and navigates to it", async () => {
    const coreFile = path.join(cfg.projARoot, "core.py");
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(coreFile));
    const editor = await vscode.window.showTextDocument(doc);
    const defOffset = doc.getText().indexOf("return val + 1");
    assert.ok(defOffset >= 0);
    const pos = doc.positionAt(defOffset);
    editor.selection = new vscode.Selection(pos, pos);

    await vscode.commands.executeCommand("neurocode.analyzeActiveSymbol");
    let snap = controller.getStateSnapshot();
    assert.ok(snap);
    assert.equal(snap.target.id, "proj-a::core.py::compute");
    assert.equal(snap.incomingTotal, 125, `Expected 125 incoming, got ${snap.incomingTotal}`);
    assert.equal(snap.incomingHasMore, true);

    await vscode.commands.executeCommand("neurocode.loadMoreGroup", "directCallers");
    snap = controller.getStateSnapshot();
    assert.ok(snap);
    assert.equal(snap.directCallers.length + snap.indirectDependents.length, 125);
    assert.equal(snap.incomingHasMore, false);
    const caller124 = snap.directCallers.find(
      (c) => c.id === "proj-a::callers_batch.py::caller_124"
    );
    assert.ok(caller124, "Expected caller_124 on page two");

    await vscode.commands.executeCommand("neurocode.openLocation", {
      nodeId: caller124.id,
      project: "proj-a",
      revision: snap.revision,
    } satisfies OpenLocationArgs);
    const ed = vscode.window.activeTextEditor;
    assert.ok(ed);
    assert.equal(
      fs.realpathSync.native(ed.document.uri.fsPath),
      fs.realpathSync.native(path.join(cfg.projARoot, "callers_batch.py"))
    );
    assert.ok(ed.document.lineAt(ed.selection.active.line).text.includes("def caller_124"));
  });

  test("handles dirty buffer without silent save, then save/reindex updates via WebSocket", async () => {
    const serviceFile = path.join(cfg.projARoot, "pkg", "service.py");
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(serviceFile));
    const editor = await vscode.window.showTextDocument(doc);

    const pos = doc.positionAt(doc.getText().indexOf("return compute(amount)"));
    editor.selection = new vscode.Selection(pos, pos);

    // Dirty buffer in memory only
    const edited = await editor.edit((eb) => {
      eb.insert(new vscode.Position(doc.lineCount, 0), "\n# dirty unsaved edit\n");
    });
    assert.equal(edited, true);
    assert.equal(doc.isDirty, true);

    await vscode.commands.executeCommand("neurocode.analyzeActiveSymbol");
    assert.equal(doc.isDirty, true, "Extension must never silently save dirty files");
    const dirtySnap = controller.getStateSnapshot();
    assert.ok(dirtySnap);
    assert.equal(dirtySnap.dirtyAtRequest, true);
    const treeChildren = controller.getTreeChildren() as Array<{ kind: string; id?: string }>;
    assert.ok(treeChildren.some((n) => n.id === "banner:dirty"));

    // Save the deliberate fixture edit and wait for watcher + WebSocket stale update
    const saved = await doc.save();
    assert.equal(saved, true);
    await waitFor(
      () => (controller.getStateSnapshot()?.staleRevision ?? 0) >= 2,
      20000
    );

    await vscode.commands.executeCommand("neurocode.refresh");
    const refreshed = controller.getStateSnapshot();
    assert.ok(refreshed);
    assert.ok(refreshed.revision >= 2);
    assert.equal(refreshed.dirtyAtRequest, false);
    assert.equal(refreshed.staleRevision, null);
  });

  test("reflects file removal and refuses opening removed symbol", async () => {
    const coreFile = path.join(cfg.projARoot, "core.py");
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(coreFile));
    const editor = await vscode.window.showTextDocument(doc);
    const pos = doc.positionAt(doc.getText().indexOf("return val + 1"));
    editor.selection = new vscode.Selection(pos, pos);
    await vscode.commands.executeCommand("neurocode.analyzeActiveSymbol");
    const before = controller.getStateSnapshot();
    assert.ok(before);
    const revBefore = before.revision;
    assert.ok(
      before.directCallers.some((c) => c.id === "proj-a::aa_extra_caller.py::temporary_caller")
    );

    // Remove aa_extra_caller.py on disk and wait for watcher reindex
    const extraPath = path.join(cfg.projARoot, "aa_extra_caller.py");
    fs.unlinkSync(extraPath);

    await waitFor(
      () => (controller.getStateSnapshot()?.staleRevision ?? 0) > revBefore,
      20000
    );

    // Attempt to open removed caller at stale revision -> must not open removed file
    await vscode.commands.executeCommand("neurocode.openLocation", {
      nodeId: "proj-a::aa_extra_caller.py::temporary_caller",
      project: "proj-a",
      revision: revBefore,
    } satisfies OpenLocationArgs);
    assert.notEqual(
      vscode.window.activeTextEditor?.document.uri.fsPath,
      extraPath
    );

    await vscode.commands.executeCommand("neurocode.refresh");
    const after = controller.getStateSnapshot();
    assert.ok(after);
    assert.ok(after.revision > revBefore);
    assert.equal(
      after.directCallers.some((c) => c.id === "proj-a::aa_extra_caller.py::temporary_caller"),
      false
    );
  });

  test("recovers across backend restart and switches cleanly to second project", async () => {
    const restartResp = await fetch(`${cfg.controlUrl}/restart-backend`, {
      method: "POST",
    });
    assert.equal(restartResp.status, 200);

    // Switch to projB which shares the identical relative path pkg/service.py
    const serviceB = path.join(cfg.projBRoot, "pkg", "service.py");
    const docB = await vscode.workspace.openTextDocument(vscode.Uri.file(serviceB));
    const editorB = await vscode.window.showTextDocument(docB);
    const posB = docB.positionAt(docB.getText().indexOf("return 202"));
    editorB.selection = new vscode.Selection(posB, posB);

    await vscode.commands.executeCommand("neurocode.analyzeActiveSymbol");
    const snapB = controller.getStateSnapshot();
    assert.ok(snapB);
    assert.equal(snapB.project, "proj-b");
    assert.equal(snapB.target.id, "proj-b::pkg/service.py::run_b");
    assert.ok(
      snapB.directCallers.some((c) => c.id === "proj-b::tests/test_b.py::test_run_b")
    );
    assert.equal(
      snapB.directCallers.some((c) => c.id.startsWith("proj-a::")),
      false
    );
  });

  suiteTeardown(() => {
    for (const [relPath, expectedHash] of Object.entries(cfg.untouchedHashes)) {
      const actualHash = sha256File(relPath);
      assert.equal(
        actualHash,
        expectedHash,
        `Unexpected modification to untouched fixture file: ${relPath}`
      );
    }
  });
});
