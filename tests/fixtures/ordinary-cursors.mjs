// Ordinary cursor images (no name row) in the R, G, B, A layout noVNC passes to
// Cursor.change(), for tests that check they are drawn as images.

// A 12x19 arrow: black fill, white outline, transparent background, the kind
// of image a classic cursor theme or a web page's custom cursor produces.
export function arrowCursor() {
    const w = 12;
    const h = 19;
    const rgba = new Array(w * h * 4).fill(0);
    const inside = (x, y) => y < 16 && x <= y * 0.7;
    for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
            if (!inside(x, y)) {
                continue;
            }
            const edge = !inside(x - 1, y) || !inside(x + 1, y) ||
                         !inside(x, y - 1) || !inside(x, y + 1);
            const value = edge ? 255 : 0;
            rgba.splice((y * w + x) * 4, 4, value, value, value, 255);
        }
    }
    return { name: 'arrow (image)', w, h, rgba };
}

// Opaque 1-pixel-tall lines: the shape closest to a picture that is only a name row.
export function lineCursors() {
    const line = (name, pixels) => ({
        name, w: pixels.length, h: 1, rgba: pixels.flatMap(rgb => [...rgb, 255]),
    });
    return [
        line('black line', Array(8).fill([0, 0, 0])),
        // A name row ("VCUR", version 1, "A") but for the green of its last pixel.
        line('VCUR line with green', [
            [0x56, 0, 0], [0x43, 0, 0], [0x55, 0, 0], [0x52, 0, 0], [1, 0, 0], [0x41, 1, 0],
        ]),
    ];
}
