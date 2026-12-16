/**
 * Map a source excerpt's UTF-8 byte selection onto display lines.
 * Columns from the API are byte columns. The browser string is UTF-16.
 */

import type { SourceExcerpt } from '@/types/graph.types';

const KEYWORDS = new Set([
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break',
    'class', 'continue', 'def', 'del', 'elif', 'else', 'except', 'finally',
    'for', 'from', 'global', 'if', 'import', 'in', 'is', 'lambda', 'nonlocal',
    'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield',
]);

export interface SourceLine {
    readonly number: number;
    readonly display: string;
    readonly byteStart: number;
}

export interface PaintSpan {
    readonly text: string;
    readonly kind: string;
    readonly selected: boolean;
}

const encoder = new TextEncoder();
const decoder = new TextDecoder();

export function sourceLines(text: string, startLine: number): SourceLine[] {
    const parts = text.split('\n');
    const lines: SourceLine[] = [];
    let byte = 0;
    parts.forEach((part, index) => {
        const display = part.endsWith('\r') ? part.slice(0, -1) : part;
        lines.push({ number: startLine + index, display, byteStart: byte });
        byte += encoder.encode(part).length;
        if (index < parts.length - 1) {
            byte += 1;
        }
    });
    return lines;
}

export function selectedText(text: string, start: number, end: number): string {
    const bytes = encoder.encode(text);
    return decoder.decode(bytes.slice(start, end));
}

export function paintLine(
    display: string,
    byteStart: number,
    selectionStart: number,
    selectionEnd: number,
): PaintSpan[] {
    const spans: PaintSpan[] = [];
    let byte = byteStart;
    for (const token of tokenizeLine(display)) {
        const size = encoder.encode(token.text).length;
        pushSplit(spans, token.text, token.kind, byte, size, selectionStart, selectionEnd);
        byte += size;
    }
    return spans;
}

export function editorHref(
    checkoutRoot: string,
    relativePath: string,
    line: number,
    byteColumn: number,
    lineText: string,
): string | null {
    const root = checkoutRoot.trim().replace(/\/+$/, '');
    if (!root.startsWith('/')) return null;
    if (!relativePath || relativePath.startsWith('/') || relativePath.split('/').includes('..')) {
        return null;
    }
    let column = 1;
    let used = 0;
    for (const char of lineText) {
        if (used >= byteColumn) break;
        const size = encoder.encode(char).length;
        if (used + size > byteColumn) break;
        used += size;
        column += 1;
    }
    return `vscode://file${root}/${relativePath}:${line}:${column}`;
}

function tokenizeLine(line: string): { text: string; kind: string }[] {
    const re =
        /#.*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\d+(?:\.\d+)?|@[\p{L}_][\p{L}\p{N}_]*|[\p{L}_][\p{L}\p{N}_]*|\s+|./gu;
    const tokens: { text: string; kind: string }[] = [];
    for (const match of line.matchAll(re)) {
        const text = match[0];
        let kind = 'plain';
        if (text.startsWith('#')) kind = 'comment';
        else if (text.startsWith('"') || text.startsWith("'")) kind = 'string';
        else if (text.startsWith('@')) kind = 'decorator';
        else if (/^\d/.test(text)) kind = 'number';
        else if (KEYWORDS.has(text)) kind = 'keyword';
        tokens.push({ text, kind });
    }
    return tokens;
}

function pushSplit(
    spans: PaintSpan[],
    text: string,
    kind: string,
    byteStart: number,
    size: number,
    selectionStart: number,
    selectionEnd: number,
): void {
    const tokenEnd = byteStart + size;
    const overlapStart = Math.max(byteStart, selectionStart);
    const overlapEnd = Math.min(tokenEnd, selectionEnd);
    if (selectionEnd <= selectionStart || overlapStart >= overlapEnd) {
        spans.push({ text, kind, selected: false });
        return;
    }
    if (overlapStart === byteStart && overlapEnd === tokenEnd) {
        spans.push({ text, kind, selected: true });
        return;
    }
    let cursor = byteStart;
    let buffer = '';
    let bufferSelected = false;
    let started = false;
    for (const char of text) {
        const len = encoder.encode(char).length;
        const selected = cursor < selectionEnd && cursor + len > selectionStart;
        if (!started) {
            bufferSelected = selected;
            started = true;
        } else if (selected !== bufferSelected && buffer) {
            spans.push({ text: buffer, kind, selected: bufferSelected });
            buffer = '';
            bufferSelected = selected;
        }
        buffer += char;
        cursor += len;
    }
    if (buffer) spans.push({ text: buffer, kind, selected: bufferSelected });
}

export function definitionLineText(
    excerpt: Pick<SourceExcerpt, 'text' | 'excerpt' | 'definition'>,
): string {
    const lines = sourceLines(excerpt.text, excerpt.excerpt.start_line);
    const match = lines.find((line) => line.number === excerpt.definition.start_line);
    return match?.display ?? '';
}
