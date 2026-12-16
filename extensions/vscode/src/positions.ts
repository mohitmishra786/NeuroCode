import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";

export function sha256Hex(bytes: Uint8Array | Buffer): string {
  return createHash("sha256").update(bytes).digest("hex");
}

export function normalizeFsPath(rawPath: string): string {
  const resolved = path.resolve(rawPath);
  try {
    return fs.realpathSync.native(resolved);
  } catch {
    return resolved;
  }
}

export function isPathInsideRoot(targetPath: string, rootPath: string): boolean {
  const normTarget = normalizeFsPath(targetPath);
  const normRoot = normalizeFsPath(rootPath);
  const rel = path.relative(normRoot, normTarget);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

export function toPosixRelativePath(rootPath: string, filePath: string): string | null {
  const normTarget = normalizeFsPath(filePath);
  const normRoot = normalizeFsPath(rootPath);
  const rel = path.relative(normRoot, normTarget);
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
    return null;
  }
  return rel.split(path.sep).join("/");
}

/**
 * Split UTF-16 JS text into lines (matching VS Code 0-based line indexing, stripping trailing \r).
 */
export function splitEditorLines(text: string): string[] {
  const normalized = text.replace(/\r\n/g, "\n");
  return normalized.split("\n").map((line) => (line.endsWith("\r") ? line.slice(0, -1) : line));
}

/**
 * Convert a 0-based UTF-8 byte column within one editor line string to a 0-based UTF-16 code unit offset.
 */
export function utf8ColumnToUtf16(lineText: string, utf8ColumnBytes: number): number {
  if (utf8ColumnBytes <= 0) {
    return 0;
  }
  const utf8Line = Buffer.from(lineText, "utf8");
  const clamped = Math.min(utf8ColumnBytes, utf8Line.length);
  return utf8Line.subarray(0, clamped).toString("utf8").length;
}

/**
 * Convert a 1-based line + 0-based UTF-8 byte column span into a 0-based UTF-16 range.
 */
export function sourceRangeToUtf16Range(
  fileText: string,
  startLine1Based: number,
  startColumnUtf8Bytes: number,
  endLine1Based: number,
  endColumnUtf8Bytes: number
): { startLine: number; startCharacter: number; endLine: number; endCharacter: number } | null {
  const lines = splitEditorLines(fileText);
  const startLine = startLine1Based - 1;
  const endLine = endLine1Based - 1;
  if (startLine < 0 || endLine < startLine || endLine >= lines.length) {
    return null;
  }
  const startText = lines[startLine];
  const endText = lines[endLine];
  if (startText === undefined || endText === undefined) {
    return null;
  }
  return {
    startLine,
    startCharacter: utf8ColumnToUtf16(startText, startColumnUtf8Bytes),
    endLine,
    endCharacter: utf8ColumnToUtf16(endText, endColumnUtf8Bytes),
  };
}
