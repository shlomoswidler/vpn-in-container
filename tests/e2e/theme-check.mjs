// Checks the firefox image's cursor theme against the image's own noVNC decoder, before
// any Firefox starts: the theme the image's XCURSOR_THEME names is viewer-cursor, its files
// are the ones tests/fixtures/viewer-cursor-theme.mjs lists, and the last row of each file's
// picture decodes, with the image's core/util/cursor-keyword.js, to the keyword listed for it.
// Every CSS cursor keyword Firefox asks for, and every name Openbox asks for on its window
// frames, then shows as the viewer's native cursor (the e2e scenarios check that live).
// Prints one ok or FAIL line per check and exits 1 if any failed.
// Usage: node theme-check.mjs DECODER_JS XCURSOR_THEME_FILE THEME_DIR

import { readFileSync, readdirSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

import { THEME_KEYWORDS, firstImage } from '../fixtures/viewer-cursor-theme.mjs';

const [decoderPath, themeFile, themeDir] = process.argv.slice(2);
if (!themeDir) {
    process.stderr.write('usage: node theme-check.mjs DECODER_JS XCURSOR_THEME_FILE THEME_DIR\n');
    process.exit(2);
}
const { decodeCursorKeyword } = await import(pathToFileURL(resolve(decoderPath)).href);

let failed = 0;
function report(ok, message) {
    process.stdout.write(`${ok ? 'ok   ' : 'FAIL '} ${message}\n`);
    if (!ok) {
        failed++;
    }
}

const theme = readFileSync(themeFile, 'utf8').trim();
report(theme === 'viewer-cursor', `the image's XCURSOR_THEME is ${JSON.stringify(theme)} ` +
    '(expected "viewer-cursor")');

const cursors = join(themeDir, 'cursors');
const files = readdirSync(cursors).sort();
const listed = Object.keys(THEME_KEYWORDS).sort();
const extra = files.filter(file => !(file in THEME_KEYWORDS));
const missing = listed.filter(file => !files.includes(file));
report(extra.length === 0 && missing.length === 0,
    `the theme has the ${listed.length} files listed in tests/fixtures/viewer-cursor-theme.mjs` +
    (extra.length ? `; not listed: ${extra.join(' ')}` : '') +
    (missing.length ? `; missing: ${missing.join(' ')}` : ''));

const wrong = [];
for (const file of files.filter(name => name in THEME_KEYWORDS)) {
    let name;
    try {
        const { rgba, w, h } = firstImage(join(cursors, file));
        name = decodeCursorKeyword(rgba, w, h);
    } catch (err) {
        name = `unreadable (${err.message})`;
    }
    if (name !== THEME_KEYWORDS[file]) {
        wrong.push(`${file}: ${name} (expected ${THEME_KEYWORDS[file]})`);
    }
}
report(wrong.length === 0,
    'each theme file\'s last row names its keyword, read by the image\'s decoder' +
    (wrong.length ? `: ${wrong.join('; ')}` : ''));

process.exit(failed ? 1 : 0);
