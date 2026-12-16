import { EventEmitter } from "node:events";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  NeuroCodeApiClient,
  NeuroCodeApiError,
  NeuroCodeConnectionError,
  NeuroCodeRequestAbortedError,
} from "../apiClient.js";
import { ImpactSessionStore, RevisionMismatchError } from "../impactState.js";
import {
  isPathInsideRoot,
  sourceRangeToUtf16Range,
  toPosixRelativePath,
  utf8ColumnToUtf16,
} from "../positions.js";
import {
  buildAffectedTestsUrl,
  buildImpactUrl,
  buildSourceUrl,
  buildSymbolAtPositionUrl,
  buildWebSocketUrl,
  encodeNodePath,
  validateApiBaseUrl,
} from "../routeEncoding.js";
import type {
  ImpactAnalysisResponse,
  ImpactNodeItem,
  ProjectInfo,
} from "../types.js";
import { resolveWorkspaceProject } from "../workspaceResolver.js";
import { NeuroCodeWsClient, type SocketLike } from "../wsClient.js";

function makeTempDir(prefix: string): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeItem(id: string, depth: number, filePath = "app.py", line = 1): ImpactNodeItem {
  return {
    id,
    name: id.split("::").pop() ?? id,
    type: "function",
    qualified_name: id.replace(/::/g, "."),
    file_path: filePath,
    line_number: line,
    depth,
    relationship_types: ["CALLS"],
    path: [
      {
        source_id: id,
        target_id: "cmp::core.py::core",
        relationship_type: "CALLS",
        traversal: "reverse",
      },
    ],
    reason: `calls core at depth ${depth}`,
    confidence: "confirmed",
  };
}

function makeImpactResponse(
  project: string,
  revision: number,
  incoming: ImpactNodeItem[],
  opts?: { totalIncoming?: number; hasMoreIncoming?: boolean; truncated?: boolean }
): ImpactAnalysisResponse {
  return {
    node: {
      id: `${project}::core.py::core`,
      name: "core",
      type: "function",
      qualified_name: "core.core",
      file_path: "core.py",
      line_number: 1,
    },
    project,
    revision,
    max_depth: 3,
    relationships: ["CALLS", "IMPORTS", "INHERITS"],
    semantics: "static_reachability",
    disclaimer: "Static reachability only",
    incoming,
    outgoing: [],
    affected_modules: [],
    affected_tests: incoming.filter((i) => i.name.startsWith("test_")),
    total_incoming: opts?.totalIncoming ?? incoming.length,
    total_outgoing: 0,
    has_more_incoming: opts?.hasMoreIncoming ?? false,
    has_more_outgoing: false,
    limit: 100,
    offset: 0,
    truncated: opts?.truncated ?? false,
    summary: {
      direct_incoming: incoming.filter((i) => i.depth === 1).length,
      indirect_incoming: incoming.filter((i) => i.depth >= 2).length,
      outgoing: 0,
      affected_modules: 1,
      affected_tests: opts?.totalIncoming ?? incoming.length,
    },
    limitations: [],
  };
}

describe("routeEncoding", () => {
  it("encodes slashed project keys and non-ASCII node IDs cleanly", () => {
    const nodeId = "org/team/repo::pkg/café mod.py::greet#1?x";
    expect(encodeNodePath(nodeId)).toBe(
      "org/team/repo%3A%3Apkg/caf%C3%A9%20mod.py%3A%3Agreet%231%3Fx"
    );

    const symUrl = buildSymbolAtPositionUrl("http://127.0.0.1:8000/", {
      project: "org/team/repo",
      relativePath: "pkg/mod.py",
      line: 10,
      character: 4,
      expectedRevision: 3,
    });
    expect(symUrl).toContain("project=org%2Fteam%2Frepo");
    expect(symUrl).toContain("relative_path=pkg%2Fmod.py");
    expect(symUrl).toContain("expected_revision=3");

    expect(buildWebSocketUrl("http://127.0.0.1:8000/")).toBe("ws://127.0.0.1:8000/ws");
    expect(buildWebSocketUrl("https://local.test:8443/prefix")).toBe(
      "wss://local.test:8443/prefix/ws"
    );
    expect(() => validateApiBaseUrl("ftp://127.0.0.1:8000")).toThrow(/Unsupported/);
    expect(buildSourceUrl("http://127.0.0.1:8000", "cmp::a.py::f", { expectedRevision: 2 })).toBe(
      "http://127.0.0.1:8000/graph/source/cmp%3A%3Aa.py%3A%3Af?expected_revision=2"
    );
    expect(
      buildImpactUrl("http://127.0.0.1:8000", "cmp::a.py::f", {
        maxDepth: 3,
        project: "cmp",
        limit: 50,
        offset: 100,
      })
    ).toContain("offset=100");
    expect(
      buildAffectedTestsUrl("http://127.0.0.1:8000", "cmp::a.py::f", {
        maxDepth: 3,
        project: "cmp",
        limit: 50,
        offset: 0,
      })
    ).toContain("/graph/affected-tests/cmp%3A%3Aa.py%3A%3Af");
  });
});

describe("positions UTF-8 <-> UTF-16 conversion & path containment", () => {
  it("converts UTF-8 byte columns accurately for CRLF, tabs, accents, and non-BMP emojis", () => {
    const line = "\tmsg = '🚀 café'";
    // Bytes before 'café': \t(1) + msg = '(7) + 🚀(4) + ' '(1) = 13 bytes
    // UTF-16 before 'café': \t(1) + msg = '(7) + 🚀(2) + ' '(1) = 11 code units
    expect(utf8ColumnToUtf16(line, 13)).toBe(11);

    const content = '"""🚀 header"""\r\nclass A:\r\n\tdef café(self):\r\n\t\treturn "🚀"\r\n';
    const utf16 = sourceRangeToUtf16Range(content, 3, 1, 4, 15);
    expect(utf16).toEqual({
      startLine: 2,
      startCharacter: 1,
      endLine: 3,
      endCharacter: 13,
    });
    expect(sourceRangeToUtf16Range(content, 3, 1, 4, 14)?.endCharacter).toBe(12);
  });

  it("enforces path containment and rejects traversal escapes", () => {
    const root = makeTempDir("nc-pos-");
    const nested = path.join(root, "pkg", "mod.py");
    fs.mkdirSync(path.dirname(nested), { recursive: true });
    fs.writeFileSync(nested, "x = 1\n");

    expect(isPathInsideRoot(nested, root)).toBe(true);
    expect(isPathInsideRoot(path.join(root, "..", "outside.py"), root)).toBe(false);
    expect(toPosixRelativePath(root, nested)).toBe("pkg/mod.py");
    expect(toPosixRelativePath(root, path.join(root, "..", "other.py"))).toBeNull();
    fs.rmSync(root, { recursive: true, force: true });
  });
});

describe("workspaceResolver multi-root, nested, ambiguity, and revalidation", () => {
  const dirs: string[] = [];
  afterEach(() => {
    for (const d of dirs.splice(0)) {
      fs.rmSync(d, { recursive: true, force: true });
    }
  });

  it("picks deepest owner in nested projects and distinguishes same relative path across two projects", async () => {
    const wsA = makeTempDir("nc-ws-a-");
    const wsB = makeTempDir("nc-ws-b-");
    const nested = path.join(wsA, "services", "billing");
    dirs.push(wsA, wsB);

    fs.mkdirSync(path.join(nested, "pkg"), { recursive: true });
    fs.mkdirSync(path.join(wsB, "pkg"), { recursive: true });
    const fileA = path.join(nested, "pkg", "mod.py");
    const fileB = path.join(wsB, "pkg", "mod.py");
    fs.writeFileSync(fileA, "def f(): pass\n");
    fs.writeFileSync(fileB, "def f(): pass\n");

    const indexed: ProjectInfo[] = [
      { id: "mono", name: "Monorepo", root_path: wsA, revision: 1, root_count: 1 },
      { id: "billing", name: "Billing", root_path: nested, revision: 2, root_count: 1 },
      { id: "other", name: "Other", root_path: wsB, revision: 1, root_count: 1 },
    ];

    const folders = [
      { name: "wsA", fsPath: wsA, scheme: "file" },
      { name: "wsB", fsPath: wsB, scheme: "file" },
    ];
    const store: Record<string, string> = {};

    const resA = await resolveWorkspaceProject({
      documentScheme: "file",
      documentFsPath: fileA,
      workspaceFolders: folders,
      indexedProjects: indexed,
      storedSelections: store,
      saveSelection: (k, v) => {
        store[k] = v;
      },
      clearSelection: (k) => {
        delete store[k];
      },
      promptAmbiguousProject: async () => undefined,
    });
    expect(resA.status).toBe("ok");
    if (resA.status === "ok") {
      expect(resA.project.id).toBe("billing");
      expect(resA.relativePath).toBe("pkg/mod.py");
    }

    const resB = await resolveWorkspaceProject({
      documentScheme: "file",
      documentFsPath: fileB,
      workspaceFolders: folders,
      indexedProjects: indexed,
      storedSelections: store,
      saveSelection: (k, v) => {
        store[k] = v;
      },
      clearSelection: (k) => {
        delete store[k];
      },
      promptAmbiguousProject: async () => undefined,
    });
    expect(resB.status).toBe("ok");
    if (resB.status === "ok") {
      expect(resB.project.id).toBe("other");
      expect(resB.relativePath).toBe("pkg/mod.py");
    }
  });

  it("prompts on ambiguous root, persists choice, revalidates relocation, and declines non-file URIs", async () => {
    const repo = makeTempDir("nc-ambig-");
    const movedRepo = makeTempDir("nc-moved-");
    dirs.push(repo, movedRepo);
    const file = path.join(repo, "app.py");
    fs.writeFileSync(file, "def main(): pass\n");

    const promptSpy = vi.fn(async (_f, candidates: readonly ProjectInfo[]) => candidates[1]);
    const saved: Record<string, string> = {};

    const projects: ProjectInfo[] = [
      { id: "p1", name: "P1", root_path: repo, revision: 1, root_count: 0 },
      { id: "p2", name: "P2", root_path: repo, revision: 3, root_count: 0 },
    ];
    const folders = [{ name: "repo", fsPath: repo, scheme: "file" }];

    const r1 = await resolveWorkspaceProject({
      documentScheme: "file",
      documentFsPath: file,
      workspaceFolders: folders,
      indexedProjects: projects,
      storedSelections: saved,
      saveSelection: (k, v) => {
        saved[k] = v;
      },
      clearSelection: (k) => {
        delete saved[k];
      },
      promptAmbiguousProject: promptSpy,
    });
    expect(promptSpy).toHaveBeenCalledTimes(1);
    expect(r1.status).toBe("ok");
    if (r1.status === "ok") {
      expect(r1.project.id).toBe("p2");
    }

    // Stored choice reused without re-prompting while still valid
    const r2 = await resolveWorkspaceProject({
      documentScheme: "file",
      documentFsPath: file,
      workspaceFolders: folders,
      indexedProjects: projects,
      storedSelections: saved,
      saveSelection: (k, v) => {
        saved[k] = v;
      },
      clearSelection: (k) => {
        delete saved[k];
      },
      promptAmbiguousProject: promptSpy,
    });
    expect(promptSpy).toHaveBeenCalledTimes(1);
    expect(r2.status).toBe("ok");

    // If p2 moves away to movedRepo, stored selection is cleared cleanly and only p1 remains
    const relocatedProjects: ProjectInfo[] = [
      { id: "p1", name: "P1", root_path: repo, revision: 1, root_count: 0 },
      { id: "p2", name: "P2", root_path: movedRepo, revision: 4, root_count: 0 },
    ];
    const r3 = await resolveWorkspaceProject({
      documentScheme: "file",
      documentFsPath: file,
      workspaceFolders: folders,
      indexedProjects: relocatedProjects,
      storedSelections: saved,
      saveSelection: (k, v) => {
        saved[k] = v;
      },
      clearSelection: (k) => {
        delete saved[k];
      },
      promptAmbiguousProject: promptSpy,
    });
    expect(r3.status).toBe("ok");
    if (r3.status === "ok") {
      expect(r3.project.id).toBe("p1");
    }
    expect(Object.values(saved)).toEqual([]);

    // Non-file scheme rejected
    const remoteRes = await resolveWorkspaceProject({
      documentScheme: "vscode-remote",
      documentFsPath: "/remote/app.py",
      workspaceFolders: folders,
      indexedProjects: projects,
      storedSelections: saved,
      saveSelection: () => {},
      clearSelection: () => {},
      promptAmbiguousProject: promptSpy,
    });
    expect(remoteRes.status).toBe("unsupported_scheme");
  });
});

describe("apiClient timeouts, cancellation, and structured errors", () => {
  it("parses structured errors, cancels on AbortSignal, and enforces request timeouts", async () => {
    const errClient = new NeuroCodeApiClient({
      getBaseUrl: () => "http://127.0.0.1:8000",
      fetchImpl: async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "stale_source",
              message: "File changed since it was indexed",
              retryable: true,
              revision: 4,
            },
          }),
          { status: 409 }
        ),
    });

    await expect(
      errClient.getSymbolAtPosition({
        project: "cmp",
        relativePath: "a.py",
        line: 0,
        character: 0,
      })
    ).rejects.toMatchObject({
      name: "NeuroCodeApiError",
      status: 409,
      code: "stale_source",
      retryable: true,
      revision: 4,
    } satisfies Partial<NeuroCodeApiError>);

    // Timeout
    const timeoutClient = new NeuroCodeApiClient({
      getBaseUrl: () => "http://127.0.0.1:8000",
      getTimeoutMs: () => 250,
      fetchImpl: (_input, init) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        }),
    });
    await expect(timeoutClient.getProjects()).rejects.toBeInstanceOf(
      NeuroCodeConnectionError
    );

    // Caller AbortSignal cancellation
    const ac = new AbortController();
    const cancelClient = new NeuroCodeApiClient({
      getBaseUrl: () => "http://127.0.0.1:8000",
      getTimeoutMs: () => 5000,
      fetchImpl: (_input, init) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Cancelled", "AbortError"));
          });
        }),
    });
    const pending = cancelClient.getProjects(ac.signal);
    ac.abort();
    await expect(pending).rejects.toBeInstanceOf(NeuroCodeRequestAbortedError);
  });
});

describe("ImpactSessionStore stale handling, pagination revision lock, and WebSocket invalidation", () => {
  it("drops delayed responses after tab switch / generation change", () => {
    const store = new ImpactSessionStore();
    const firstReq = store.beginRequest("Analyzing tab 1");
    // User switches tabs before firstReq resolves
    const secondReq = store.beginRequest("Analyzing tab 2");
    expect(firstReq.signal.aborted).toBe(true);

    const appliedFirst = store.applyInitialResult(
      firstReq.token,
      ImpactSessionStore.buildFromImpactResponse(
        makeImpactResponse("proj1", 1, [makeItem("proj1::a.py::caller1", 1)]),
        {
          mode: "impact",
          projectRoot: "/tmp/proj1",
          pageSize: 100,
          fileUri: "file:///tmp/proj1/core.py",
          relativePath: "core.py",
          contentHash: "h1",
          dirtyAtRequest: false,
        }
      )
    );
    expect(appliedFirst).toBe(false);
    expect(store.currentSnapshot).toBeNull();

    const appliedSecond = store.applyInitialResult(
      secondReq.token,
      ImpactSessionStore.buildFromImpactResponse(
        makeImpactResponse("proj2", 3, [makeItem("proj2::b.py::caller2", 1)]),
        {
          mode: "impact",
          projectRoot: "/tmp/proj2",
          pageSize: 100,
          fileUri: "file:///tmp/proj2/core.py",
          relativePath: "core.py",
          contentHash: "h2",
          dirtyAtRequest: false,
        }
      )
    );
    expect(appliedSecond).toBe(true);
    expect(store.currentSnapshot?.project).toBe("proj2");
  });

  it("paginates 125 callers without duplicates and refuses cross-revision page merges", () => {
    const store = new ImpactSessionStore();
    const { token } = store.beginRequest("load page 1");
    const page1 = Array.from({ length: 100 }, (_, i) =>
      makeItem(`cmp::c.py::test_${String(i).padStart(3, "0")}`, 1, "c.py", i + 1)
    );
    const initial = ImpactSessionStore.buildFromImpactResponse(
      makeImpactResponse("cmp", 2, page1, { totalIncoming: 125, hasMoreIncoming: true }),
      {
        mode: "impact",
        projectRoot: "/tmp/cmp",
        pageSize: 100,
        fileUri: "file:///tmp/cmp/core.py",
        relativePath: "core.py",
        contentHash: "abc",
        dirtyAtRequest: false,
      }
    );
    store.applyInitialResult(token, initial);

    // Mismatched revision on page 2 is rejected cleanly and flags staleRevision
    expect(() =>
      store.mergeNextPage(token, "directCallers", {
        revision: 3,
        items: [makeItem("cmp::c.py::test_100", 1)],
        total: 125,
        hasMore: false,
        truncated: false,
      })
    ).toThrow(RevisionMismatchError);
    expect(store.currentSnapshot?.staleRevision).toBe(3);

    // Same revision page 2 merges cleanly through caller 124 (125th caller) and deduplicates overlap
    const { token: pageToken } = store.beginRequest("load page 2");
    const page2 = [
      makeItem("cmp::c.py::test_099", 1, "c.py", 100), // duplicate across boundary
      ...Array.from({ length: 25 }, (_, i) =>
        makeItem(`cmp::c.py::test_${String(100 + i).padStart(3, "0")}`, 1, "c.py", 101 + i)
      ),
    ];
    store.mergeNextPage(pageToken, "directCallers", {
      revision: 2,
      items: page2,
      total: 125,
      hasMore: false,
      truncated: false,
    });

    expect(store.currentSnapshot?.directCallers).toHaveLength(125);
    expect(store.currentSnapshot?.directCallers[124]?.id).toBe("cmp::c.py::test_124");
    expect(store.currentSnapshot?.incomingHasMore).toBe(false);
  });

  it("ignores WebSocket updates for unrelated projects and cleans up socket on dispose", () => {
    const store = new ImpactSessionStore();
    const { token } = store.beginRequest("load");
    store.applyInitialResult(
      token,
      ImpactSessionStore.buildFromImpactResponse(
        makeImpactResponse("active-proj", 5, []),
        {
          mode: "impact",
          projectRoot: "/tmp/active",
          pageSize: 100,
          fileUri: "file:///tmp/active/core.py",
          relativePath: "core.py",
          contentHash: "h",
          dirtyAtRequest: false,
        }
      )
    );

    const closed = vi.fn();
    const emitter = new EventEmitter();
    const fakeSocket: SocketLike = Object.assign(emitter, {
      close: closed,
    });

    const ws = new NeuroCodeWsClient({
      getBaseUrl: () => "http://127.0.0.1:8000",
      socketFactory: () => fakeSocket,
      onMessage: (msg) => {
        store.handleWsMessage(msg);
      },
    });
    ws.connect();
    emitter.emit("open");

    // Unrelated project update leaves active snapshot untouched
    emitter.emit(
      "message",
      JSON.stringify({
        type: "graph_updated",
        project: "other-proj",
        revision: 99,
      })
    );
    expect(store.currentSnapshot?.staleRevision).toBeNull();

    // Active project revision change marks staleRevision
    emitter.emit(
      "message",
      JSON.stringify({
        type: "graph_updated",
        project: "active-proj",
        revision: 6,
      })
    );
    expect(store.currentSnapshot?.staleRevision).toBe(6);

    ws.dispose();
    expect(closed).toHaveBeenCalledTimes(1);
  });
});
