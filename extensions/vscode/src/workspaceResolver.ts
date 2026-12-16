import { isPathInsideRoot, normalizeFsPath, toPosixRelativePath } from "./positions.js";
import type { ProjectInfo } from "./types.js";

export interface WorkspaceFolderRef {
  name: string;
  fsPath: string;
  scheme: string;
}

export type WorkspaceResolutionOutcome =
  | {
      status: "ok";
      project: ProjectInfo;
      workspaceFolder: WorkspaceFolderRef;
      relativePath: string;
    }
  | {
      status: "unsupported_scheme";
      reason: string;
    }
  | {
      status: "outside_workspace";
      reason: string;
    }
  | {
      status: "not_indexed";
      reason: string;
      workspaceFolder: WorkspaceFolderRef;
    }
  | {
      status: "cancelled";
      reason: string;
    };

export interface ResolveProjectOptions {
  documentScheme: string;
  documentFsPath: string;
  workspaceFolders: readonly WorkspaceFolderRef[];
  indexedProjects: readonly ProjectInfo[];
  storedSelections: Readonly<Record<string, string>>;
  saveSelection: (folderKey: string, projectId: string) => Promise<void> | void;
  clearSelection: (folderKey: string) => Promise<void> | void;
  promptAmbiguousProject: (
    folder: WorkspaceFolderRef,
    candidates: readonly ProjectInfo[]
  ) => Promise<ProjectInfo | undefined>;
}

export function findContainingWorkspaceFolder(
  documentFsPath: string,
  workspaceFolders: readonly WorkspaceFolderRef[]
): WorkspaceFolderRef | null {
  const localFolders = workspaceFolders
    .filter((f) => f.scheme === "file")
    .map((f) => ({ folder: f, norm: normalizeFsPath(f.fsPath) }));

  const matches = localFolders.filter(({ norm }) => isPathInsideRoot(documentFsPath, norm));
  if (matches.length === 0) {
    return null;
  }
  matches.sort((a, b) => b.norm.length - a.norm.length);
  return matches[0]?.folder ?? null;
}

/**
 * Find indexed projects whose root contains `filePath` and stays compatible with `folder`.
 * Supports an indexed project rooted at a workspace folder ancestor OR a nested sub-project inside it.
 */
export function findMatchingProjectsForFile(
  fileFsPath: string,
  workspaceFolder: WorkspaceFolderRef,
  indexedProjects: readonly ProjectInfo[]
): ProjectInfo[] {
  const normFolder = normalizeFsPath(workspaceFolder.fsPath);
  const matching = indexedProjects.filter((proj) => {
    if (!proj.root_path) {
      return false;
    }
    const normRoot = normalizeFsPath(proj.root_path);
    const fileInProject = isPathInsideRoot(fileFsPath, normRoot);
    if (!fileInProject) {
      return false;
    }
    // Either the indexed root lives inside/at the workspace folder (nested or exact root)
    // or the workspace folder is a sub-folder opened inside the indexed repository.
    return isPathInsideRoot(normRoot, normFolder) || isPathInsideRoot(normFolder, normRoot);
  });

  if (matching.length === 0) {
    return [];
  }

  matching.sort(
    (a, b) => normalizeFsPath(b.root_path).length - normalizeFsPath(a.root_path).length
  );
  const deepestLen = normalizeFsPath(matching[0]!.root_path).length;
  return matching.filter((p) => normalizeFsPath(p.root_path).length === deepestLen);
}

export async function resolveWorkspaceProject(
  opts: ResolveProjectOptions
): Promise<WorkspaceResolutionOutcome> {
  if (opts.documentScheme !== "file") {
    return {
      status: "unsupported_scheme",
      reason: `Unsupported file scheme '${opts.documentScheme}'. Only local files on disk (file://) are supported.`,
    };
  }

  const folder = findContainingWorkspaceFolder(opts.documentFsPath, opts.workspaceFolders);
  if (!folder) {
    return {
      status: "outside_workspace",
      reason: "The active Python file is outside all open local workspace folders.",
    };
  }

  const folderKey = normalizeFsPath(folder.fsPath);
  const candidates = findMatchingProjectsForFile(
    opts.documentFsPath,
    folder,
    opts.indexedProjects
  );

  if (candidates.length === 0) {
    if (opts.storedSelections[folderKey]) {
      await opts.clearSelection(folderKey);
    }
    return {
      status: "not_indexed",
      workspaceFolder: folder,
      reason: `No indexed NeuroCode project covers '${folder.name}'. Index it locally first (for example via neurocode parse or POST /graph/parse).`,
    };
  }

  const storedProjectId = opts.storedSelections[folderKey];
  if (storedProjectId) {
    const stillValid = candidates.find((c) => c.id === storedProjectId);
    if (stillValid) {
      const rel = toPosixRelativePath(stillValid.root_path, opts.documentFsPath);
      if (rel) {
        return {
          status: "ok",
          project: stillValid,
          workspaceFolder: folder,
          relativePath: rel,
        };
      }
    }
    // Stored selection disappeared or relocated away from this file/root: clear before re-resolving.
    await opts.clearSelection(folderKey);
  }

  let chosen: ProjectInfo | undefined;
  if (candidates.length === 1) {
    chosen = candidates[0];
  } else {
    chosen = await opts.promptAmbiguousProject(folder, candidates);
    if (!chosen) {
      return {
        status: "cancelled",
        reason: "Project selection was cancelled.",
      };
    }
    await opts.saveSelection(folderKey, chosen.id);
  }

  if (!chosen) {
    return {
      status: "not_indexed",
      workspaceFolder: folder,
      reason: "No matching indexed project found.",
    };
  }

  const relativePath = toPosixRelativePath(chosen.root_path, opts.documentFsPath);
  if (!relativePath) {
    return {
      status: "not_indexed",
      workspaceFolder: folder,
      reason: "Active file does not have a valid project-relative path inside the indexed root.",
    };
  }

  return {
    status: "ok",
    project: chosen,
    workspaceFolder: folder,
    relativePath,
  };
}
