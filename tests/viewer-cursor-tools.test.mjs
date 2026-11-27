// Unit tests of the scripts that read the firefox image's cursor theme and classify the
// cursors its VNC server sends: tests/fixtures/viewer-cursor-theme.mjs (the theme's table and
// its Xcursor reader), tests/e2e/theme-check.mjs, tests/e2e/decode.mjs and
// tests/browser/make-cases.mjs. The image's own decoder is not in the repo (the e2e and browser
// suites copy it out of the image), so these tests give the scripts a decoder written here:
// it reads the name the way the image's protocol spells it, and nothing more.
// Run: node --test tests/

import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { after, test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { THEME_KEYWORDS, firstImage } from './fixtures/viewer-cursor-theme.mjs';

const TESTS = dirname(fileURLToPath(import.meta.url));
const THEME_CHECK = join(TESTS, 'e2e', 'theme-check.mjs');
const DECODE = join(TESTS, 'e2e', 'decode.mjs');
const MAKE_CASES = join(TESTS, 'browser', 'make-cases.mjs');

const work = mkdtempSync(join(tmpdir(), 'viewer-cursor-tools-'));
after(() => rmSync(work, { recursive: true, force: true }));

// A decoder with the image's interface: the name in the last row after "VCUR" and version 1
// (red bytes, green and blue 0, opaque), up to the first transparent pixel; null for anything
// else.
const DECODER = join(work, 'decoder.js');
writeFileSync(DECODER, `
export function decodeCursorKeyword(rgba, w, h) {
    if (h < 1 || w < 5) {
        return null;
    }
    const row = (h - 1) * w * 4;
    const bytes = [];
    for (let x = 0; x < w && rgba[row + x * 4 + 3] === 255; x++) {
        if (rgba[row + x * 4 + 1] !== 0 || rgba[row + x * 4 + 2] !== 0) {
            return null;
        }
        bytes.push(rgba[row + x * 4]);
    }
    const text = String.fromCharCode(...bytes);
    return text.startsWith('VCUR\\x01') && text.length > 5 ? text.slice(5) : null;
}
`);

// An Xcursor file holding one W x H image (nominal size 24) with hotspot (HOTX, HOTY), from
// R, G, B, A bytes: the file header, one table of contents entry, the image chunk.
function xcursor(w, h, hotx, hoty, rgba) {
    const pos = 16 + 12;
    const buf = Buffer.alloc(pos + 36 + w * h * 4);
    buf.write('Xcur', 0, 'latin1');
    buf.writeUInt32LE(16, 4);
    buf.writeUInt32LE(0x10000, 8);
    buf.writeUInt32LE(1, 12);
    buf.writeUInt32LE(0xfffd0002, 16);
    buf.writeUInt32LE(24, 20);
    buf.writeUInt32LE(pos, 24);
    [36, 0xfffd0002, 24, 1, w, h, hotx, hoty, 0].forEach((value, i) => {
        buf.writeUInt32LE(value, pos + i * 4);
    });
    for (let px = 0; px < w * h; px++) {
        const [r, g, b, a] = rgba.slice(px * 4, px * 4 + 4);
        buf.writeUInt32LE(((a << 24) | (r << 16) | (g << 8) | b) >>> 0, pos + 36 + px * 4);
    }
    return buf;
}

// A W x 2 picture: a gray row, then the name row for NAME.
function named(name, w = 32) {
    const gray = new Array(w).fill([128, 128, 128, 255]).flat();
    const bytes = [0x56, 0x43, 0x55, 0x52, 1, ...[...name].map(c => c.charCodeAt(0))];
    const row = [];
    for (let x = 0; x < w; x++) {
        row.push(...(x < bytes.length ? [bytes[x], 0, 0, 255] : [0, 0, 0, 0]));
    }
    return [...gray, ...row];
}

// A theme directory with a file for each entry of FILES ({file: keyword}); XCURSOR_THEME
// beside it holds THEME.
function makeTheme(label, files, theme = 'viewer-cursor') {
    const dir = join(work, label);
    mkdirSync(join(dir, 'cursors'), { recursive: true });
    for (const [file, keyword] of Object.entries(files)) {
        writeFileSync(join(dir, 'cursors', file), xcursor(32, 2, 3, 1, named(keyword)));
    }
    writeFileSync(join(dir, 'XCURSOR_THEME'), `${theme}\n`);
    return dir;
}

function runNode(script, ...args) {
    return spawnSync(process.execPath, [script, ...args], { encoding: 'utf8' });
}

test('the table lists the 53 files of the image theme, each with a CSS keyword', () => {
    assert.equal(Object.keys(THEME_KEYWORDS).length, 53);
    for (const [file, keyword] of Object.entries(THEME_KEYWORDS)) {
        assert.match(keyword, /^[a-z]+(-[a-z]+)*$/, file);
    }
    // Openbox's frame names map to the two-way resize cursors, fleur to move.
    assert.equal(THEME_KEYWORDS.right_side, 'ew-resize');
    assert.equal(THEME_KEYWORDS.top_left_corner, 'nwse-resize');
    assert.equal(THEME_KEYWORDS.bottom_left_corner, 'nesw-resize');
    assert.equal(THEME_KEYWORDS.fleur, 'move');
});

test('firstImage reads the size, hotspot and R, G, B, A pixels of an Xcursor file', () => {
    const rgba = [1, 2, 3, 255, 10, 20, 30, 0, 200, 100, 50, 128];
    const path = join(work, 'three-pixels');
    writeFileSync(path, xcursor(3, 1, 2, 0, rgba));
    assert.deepEqual(firstImage(path), { w: 3, h: 1, hotx: 2, hoty: 0, rgba });
});

test('firstImage refuses a file that is not an Xcursor file', () => {
    const path = join(work, 'not-xcursor');
    writeFileSync(path, Buffer.alloc(64));
    assert.throws(() => firstImage(path), /not an Xcursor file/);
});

test('theme-check passes the listed theme, each file naming its keyword', () => {
    const dir = makeTheme('good', THEME_KEYWORDS);
    const result = runNode(THEME_CHECK, DECODER, join(dir, 'XCURSOR_THEME'), dir);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.equal(result.stdout.split('\n').filter(line => line.startsWith('ok    ')).length, 3);
    assert.doesNotMatch(result.stdout, /FAIL/);
});

test('theme-check fails on another theme name, a missing or extra file, a wrong keyword', () => {
    const files = { ...THEME_KEYWORDS, xterm: 'text', pointer: 'text' };
    delete files.help;
    const dir = makeTheme('bad', files, 'Adwaita');
    const result = runNode(THEME_CHECK, DECODER, join(dir, 'XCURSOR_THEME'), dir);
    assert.equal(result.status, 1);
    assert.match(result.stdout, /^FAIL {2}the image's XCURSOR_THEME is "Adwaita"/m);
    assert.match(result.stdout, /^FAIL .*not listed: xterm; missing: help$/m);
    assert.match(result.stdout, /^FAIL .*pointer: text \(expected pointer\)$/m);
});

test('theme-check fails on a file its decoder cannot read a name from', () => {
    const dir = makeTheme('unnamed', THEME_KEYWORDS);
    writeFileSync(join(dir, 'cursors', 'wait'), xcursor(1, 1, 0, 0, [0, 0, 0, 255]));
    const result = runNode(THEME_CHECK, DECODER, join(dir, 'XCURSOR_THEME'), dir);
    assert.equal(result.status, 1);
    assert.match(result.stdout, /wait: null \(expected wait\)/);
});

test('theme-check and decode.mjs print usage without their arguments', () => {
    for (const script of [THEME_CHECK, DECODE, MAKE_CASES]) {
        const result = runNode(script);
        assert.equal(result.status, 2, script);
        assert.match(result.stderr, /^usage: /, script);
    }
});

// decode.mjs on a cursor of W x H with pixels RGBA, as rfb_cursor_probe.py writes it.
function decode(w, h, rgba) {
    const path = join(work, `cursor-${w}x${h}.rgba`);
    writeFileSync(path, Buffer.from(rgba));
    return execFileSync(process.execPath, [
        DECODE, DECODER, JSON.stringify({ w, h, hotx: 0, hoty: 0, encoding: 'vmware' }), path,
    ], { encoding: 'utf8' }).trim();
}

test('decode.mjs prints the name the decoder reads', () => {
    assert.equal(decode(32, 2, named('ew-resize')), 'ew-resize');
});

test('decode.mjs reports a name row the decoder rejects as partial-row', () => {
    // "VCUR" and version 1, but no name: the test decoder returns null.
    assert.equal(decode(32, 2, named('')), 'partial-row');
});

test('decode.mjs reports invisible and empty cursors as transparent', () => {
    assert.equal(decode(2, 2, new Array(16).fill(0)), 'transparent');
    assert.equal(decode(0, 0, []), 'transparent');
});

test('decode.mjs reports any other picture as an image of its size', () => {
    assert.equal(decode(3, 2, new Array(6).fill([0, 0, 0, 255]).flat()), 'image:3x2');
    // "VCUR" with green in its first pixel is not the marker.
    const almost = named('text');
    almost[32 * 4 + 1] = 1;
    assert.equal(decode(32, 2, almost), 'image:32x2');
});

test('make-cases writes a case for each theme file, with its listed keyword', async () => {
    const dir = makeTheme('cases', THEME_KEYWORDS);
    const out = join(work, 'cases.js');
    const result = runNode(MAKE_CASES, dir, out);
    assert.equal(result.status, 0, result.stderr);
    const { default: cases } = await import(pathToFileURL(out).href);
    const theme = cases.filter(c => c.name.startsWith('theme: '));
    assert.equal(theme.length, 53);
    for (const c of theme) {
        assert.equal(c.expected, THEME_KEYWORDS[c.name.slice('theme: '.length)], c.name);
        assert.deepEqual(c.rgba, named(c.expected));
    }
    // Every synthetic name row the test decoder can read gives the case's expected name.
    const { decodeCursorKeyword } = await import(pathToFileURL(DECODER).href);
    for (const c of cases.filter(c => c.name.startsWith('row: '))) {
        assert.equal(decodeCursorKeyword(c.rgba, c.w, c.h), c.expected, c.name);
    }
    assert.ok(cases.some(c => c.expected === 'image'));
    assert.ok(cases.some(c => c.expected === 'none' && c.w === 0));
});

test('make-cases fails when the theme files differ from the table', () => {
    const files = { ...THEME_KEYWORDS, xterm: 'text' };
    const dir = makeTheme('cases-bad', files);
    const result = runNode(MAKE_CASES, dir, join(work, 'cases-bad.js'));
    assert.equal(result.status, 1);
    assert.match(result.stderr, /^FAIL {2}the image's theme files are not the ones/);
});
