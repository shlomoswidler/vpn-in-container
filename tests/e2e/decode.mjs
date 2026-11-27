// Classifies a cursor captured by rfb_cursor_probe.py with the image's own noVNC decoder
// (core/util/cursor-keyword.js, copied out of the image to DECODER_JS).
// Usage: node decode.mjs DECODER_JS '<probe JSON>' <rgba file>
// Prints the CSS keyword the cursor's last row names (the image's noVNC then shows the
// viewer's native cursor), "partial-row" for a last row that starts with the name row's
// marker (VCUR) but that the decoder rejects (noVNC would draw it as part of the picture),
// "transparent" for an invisible cursor, or "image:WxH" for an ordinary cursor image.

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const [decoderPath, probeJson, rgbaPath] = process.argv.slice(2);
if (!rgbaPath) {
    process.stderr.write("usage: node decode.mjs DECODER_JS '<probe JSON>' RGBA_FILE\n");
    process.exit(2);
}
const { decodeCursorKeyword } = await import(pathToFileURL(resolve(decoderPath)).href);
const { w, h } = JSON.parse(probeJson);
const rgba = [...readFileSync(rgbaPath)];
// The name row's first four pixels: "VCUR" in red, green and blue 0, opaque.
const MARKER = [0x56, 0x43, 0x55, 0x52];

function startsWithMarker() {
    if (h < 1 || w < MARKER.length) {
        return false;
    }
    const row = (h - 1) * w * 4;
    return MARKER.every((byte, i) => rgba[row + i * 4] === byte && rgba[row + i * 4 + 1] === 0 &&
        rgba[row + i * 4 + 2] === 0 && rgba[row + i * 4 + 3] === 255);
}

function classify() {
    const keyword = decodeCursorKeyword(rgba, w, h);
    if (keyword !== null) {
        return keyword;
    }
    if (startsWithMarker()) {
        return 'partial-row';
    }
    if (rgba.every((byte, i) => i % 4 !== 3 || byte === 0)) {
        return 'transparent';
    }
    return `image:${w}x${h}`;
}

process.stdout.write(`${classify()}\n`);
