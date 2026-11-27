// The firefox image's cursor theme, viewer-cursor (/opt/base/share/icons/viewer-cursor,
// XCURSOR_THEME=viewer-cursor in its /etc/cont-env.d): each cursor is a picture whose last
// row names a CSS cursor keyword, which the image's noVNC sets on the page so the viewer's
// browser draws its own native cursor. The browser harness (tests/browser/make-cases.mjs) and
// the e2e image check (tests/e2e/theme-check.mjs) read the theme copied out of the image.

import { readFileSync } from 'node:fs';

// Each file of the theme, with the keyword its last row names: read from jlesage/firefox
// v26.11.3 (53 files, each one 32x33 picture of nominal size 24, `none` a 9x1 row only).
// A file named for a CSS keyword names that keyword; the others are names X programs ask
// for: GTK's drag-and-drop cursors, Openbox's frame cursors, and X core cursor names.
// The files are regular files, not links, so the table is the only record of the mapping.
// A theme whose files differ from these keys is a new theme to review, not a pass.
export const THEME_KEYWORDS = {
    'alias': 'alias',
    'all-scroll': 'all-scroll',
    'auto': 'auto',
    'bottom_left_corner': 'nesw-resize',
    'bottom_right_corner': 'nwse-resize',
    'bottom_side': 'ns-resize',
    'cell': 'cell',
    'col-resize': 'col-resize',
    'context-menu': 'context-menu',
    'copy': 'copy',
    'crosshair': 'crosshair',
    'default': 'default',
    'dnd-copy': 'copy',
    'dnd-link': 'alias',
    'dnd-move': 'move',
    'dnd-no-drop': 'no-drop',
    'dnd-none': 'no-drop',
    'e-resize': 'e-resize',
    'ew-resize': 'ew-resize',
    'fleur': 'move',
    'grab': 'grab',
    'grabbing': 'grabbing',
    'help': 'help',
    'left_ptr': 'default',
    'left_ptr_watch': 'progress',
    'left_side': 'ew-resize',
    'move': 'move',
    'n-resize': 'n-resize',
    'ne-resize': 'ne-resize',
    'nesw-resize': 'nesw-resize',
    'no-drop': 'no-drop',
    'none': 'none',
    'not-allowed': 'not-allowed',
    'ns-resize': 'ns-resize',
    'nw-resize': 'nw-resize',
    'nwse-resize': 'nwse-resize',
    'pointer': 'pointer',
    'progress': 'progress',
    'right_side': 'ew-resize',
    'row-resize': 'row-resize',
    's-resize': 's-resize',
    'se-resize': 'se-resize',
    'sw-resize': 'sw-resize',
    'text': 'text',
    'top_left_corner': 'nwse-resize',
    'top_right_corner': 'nesw-resize',
    'top_side': 'ns-resize',
    'vertical-text': 'vertical-text',
    'w-resize': 'w-resize',
    'wait': 'wait',
    'watch': 'wait',
    'zoom-in': 'zoom-in',
    'zoom-out': 'zoom-out',
};

// The first image of an Xcursor file, as the R, G, B, A bytes noVNC passes to
// Cursor.change(), with its hotspot.
export function firstImage(path) {
    const buf = readFileSync(path);
    if (buf.toString('latin1', 0, 4) !== 'Xcur') {
        throw new Error(`${path} is not an Xcursor file`);
    }
    // The first table of contents entry: type, subtype (nominal size), position.
    const pos = buf.readUInt32LE(16 + 8);
    const w = buf.readUInt32LE(pos + 16);
    const h = buf.readUInt32LE(pos + 20);
    const hotx = buf.readUInt32LE(pos + 24);
    const hoty = buf.readUInt32LE(pos + 28);
    const rgba = [];
    for (let px = 0; px < w * h; px++) {
        const argb = buf.readUInt32LE(pos + 36 + px * 4);
        rgba.push(argb >>> 16 & 0xff, argb >>> 8 & 0xff, argb & 0xff, argb >>> 24);
    }
    return { w, h, hotx, hoty, rgba };
}
