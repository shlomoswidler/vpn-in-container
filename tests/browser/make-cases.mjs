// Writes cases.js for harness.html: cursor images as noVNC would receive them,
// each with the CSS cursor value the image's Cursor.change() is expected to produce.
//   - every file of the image's viewer-cursor theme (THEME_DIR, copied out of the
//     image): the keyword tests/fixtures/viewer-cursor-theme.mjs lists for it. A theme
//     whose files differ from that list fails here (a new image's theme to review).
//   - name rows made here, independently of the image's code: every name the image's
//     decoder accepts, a picture that is only the row, a name that fills its row; and
//     near misses the decoder must reject, which noVNC then draws as a picture ("image")
//   - ordinary images (tests/fixtures/ordinary-cursors.mjs): a url() image cursor
//   - an empty (0x0) cursor: "none"
// Image and empty cases are interleaved with named ones to check that switching
// between named and image cursors works in both directions.
// Usage: node make-cases.mjs THEME_DIR OUT_FILE

import { readdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { arrowCursor, lineCursors } from '../fixtures/ordinary-cursors.mjs';
import { THEME_KEYWORDS, firstImage } from '../fixtures/viewer-cursor-theme.mjs';

const [themeDir, outFile] = process.argv.slice(2);
if (!outFile) {
    process.stderr.write('usage: node make-cases.mjs THEME_DIR OUT_FILE\n');
    process.exit(2);
}

// The names upstream's viewer-cursor protocol carries: the CSS cursor keywords, with
// "auto" and "none".
const NAMES = [
    'auto', 'default', 'none', 'context-menu', 'help', 'pointer', 'progress', 'wait',
    'cell', 'crosshair', 'text', 'vertical-text', 'alias', 'copy', 'move', 'no-drop',
    'not-allowed', 'grab', 'grabbing', 'e-resize', 'n-resize', 'ne-resize', 'nw-resize',
    's-resize', 'se-resize', 'sw-resize', 'w-resize', 'ew-resize', 'ns-resize',
    'nesw-resize', 'nwse-resize', 'col-resize', 'row-resize', 'all-scroll', 'zoom-in',
    'zoom-out',
];

// A name row of width W: "VCUR" and version 1, each as an opaque pixel whose red is the
// byte (green and blue 0), then the name the same way, then transparent black.
function nameRow(name, w, { magic = 'VCUR', version = 1 } = {}) {
    const bytes = [...magic].map(c => c.charCodeAt(0)).concat(version,
        [...name].map(c => c.charCodeAt(0)));
    const row = [];
    for (let x = 0; x < w; x++) {
        row.push(...(x < bytes.length ? [bytes[x], 0, 0, 255] : [0, 0, 0, 0]));
    }
    return row;
}

// A W x (H - 1) opaque gray block, the picture above a name row.
function picture(w, h) {
    return new Array(w * (h - 1)).fill([128, 128, 128, 255]).flat();
}

function named(label, expected, row, w, h) {
    return { name: label, expected, w, h, hotx: 0, hoty: 0, rgba: [...picture(w, h), ...row] };
}

// Pixel I of a row (R, G, B, A offsets 4 * I to 4 * I + 3).
function withPixel(row, i, pixel) {
    const copy = [...row];
    copy.splice(i * 4, 4, ...pixel);
    return copy;
}

const W = 32;
const H = 33;
const synthetic = [
    ...NAMES.map(name => named(`row: ${name}`, name, nameRow(name, W), W, H)),
    named('row only (1 px tall)', 'default', nameRow('default', W), W, 1),
    named('name fills the row', 'nwse-resize', nameRow('nwse-resize', 16), 16, H),
    named('magic VCUS', 'image', nameRow('default', W, { magic: 'VCUS' }), W, H),
    named('version 2', 'image', nameRow('default', W, { version: 2 }), W, H),
    named('name url', 'image', nameRow('url', W), W, H),
    named('name foo', 'image', nameRow('foo', W), W, H),
    named('name -moz-grab', 'image', nameRow('-moz-grab', W), W, H),
    named('green in a name pixel', 'image', withPixel(nameRow('text', W), 6, [0x65, 1, 0, 255]),
        W, H),
    named('blue in a name pixel', 'image', withPixel(nameRow('text', W), 6, [0x65, 0, 1, 255]),
        W, H),
    named('alpha 254 in a magic pixel', 'image',
        withPixel(nameRow('text', W), 1, [0x43, 0, 0, 254]), W, H),
    named('a pixel after the end of the name', 'image',
        withPixel(nameRow('text', W), 12, [0x41, 0, 0, 255]), W, H),
    named('a byte below 0x20 in the name', 'image',
        withPixel(nameRow('text', W), 6, [0x1f, 0, 0, 255]), W, H),
    named('a byte above 0x7e in the name', 'image',
        withPixel(nameRow('text', W), 6, [0x7f, 0, 0, 255]), W, H),
    named('row narrower than 5 px', 'image', nameRow('', 4), 4, H),
    {
        name: 'row at the top', expected: 'image', w: W, h: H, hotx: 0, hoty: 0,
        rgba: [...nameRow('text', W), ...picture(W, H)],
    },
];

const themeCursors = join(themeDir, 'cursors');
const files = readdirSync(themeCursors).sort();
const listed = Object.keys(THEME_KEYWORDS).sort();
if (files.join(' ') !== listed.join(' ')) {
    process.stderr.write('FAIL  the image\'s theme files are not the ones ' +
        'tests/fixtures/viewer-cursor-theme.mjs lists:\n' +
        `  theme:  ${files.join(' ')}\n  listed: ${listed.join(' ')}\n`);
    process.exit(1);
}

const images = [arrowCursor(), ...lineCursors()].map(c => ({ ...c, expected: 'image' }));
const empty = { name: 'empty cursor', expected: 'none', w: 0, h: 0, rgba: [] };

const cases = [];
let nextImage = 0;
const themeCases = files.map(file => ({
    name: `theme: ${file}`, expected: THEME_KEYWORDS[file], ...firstImage(join(themeCursors, file)),
}));
for (const entry of [...themeCases, ...synthetic]) {
    cases.push(entry);
    if (cases.length % 10 === 1) {
        cases.push(images[nextImage++ % images.length]);
    } else if (cases.length % 10 === 5) {
        cases.push(empty);
    }
}

writeFileSync(outFile, `export default ${JSON.stringify(cases)};\n`);
process.stdout.write(`wrote ${cases.length} cases to ${outFile}\n`);
