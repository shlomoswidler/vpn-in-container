// The whole audio path in a real browser: the image's web UI (index.html, ui.js and
// PCMPlayer), served by a running container through tunnel.py, plays what a page in the
// container's Firefox plays (tests/e2e/audio-page.html: 1000 Hz left, 1500 Hz right, a
// click toggling it). A preload script taps every audio node the web UI connects to its
// AudioContext's destination (a splitter and one analyser per channel) and records the
// web UI's WebSockets, so the test sees what would reach the speakers.
//
// First use: before any gesture the web UI opens no audio stream and creates no AudioContext
// (its player creates one only when sound is turned on); a click on the side panel's handle
// leaves audio off (the volume starts at 0);
// a click on the speaker icon turns it on (saved in localStorage, the stream open, the
// context running, the volume at 90 %); a click on the remote
// page, through the VNC canvas, starts the tone, which must come out on the right channels
// at the right frequencies and volume; another click stops it (silence). Returning user,
// after a reload: no stream before a gesture, and the first click anywhere (here the
// handle) turns audio back on; the tone plays again.
//
// Reconnect, while the tone plays: the container restarts (`docker restart`, as when autoheal
// restarts it, or Gluetun with it) and the same tab, never reloaded, reconnects on its own.
// With no click in the tab, audio must come back on (the stream open, the speaker icon on) and
// the tone, started this time from inside the container (xdotool), must play again. Muted:
// after the speaker icon mutes audio that it turned on, a restart and reconnect must leave it
// off, and the tone must stay silent. Both are the image's own web UI's doing (ui.js's
// connectFinished turns sound back on after a reconnect unless the volume is at 0, since
// jlesage/docker-baseimage-gui v4.15.0); the repository's ui.js overlay adds only the warning
// below.
//
// Whenever sound works, the web UI's warning that sound did not start (config/novnc/ui.js,
// checkAudioStarted) must not show: a recorder in the page notes every time it does, and each
// part checks it once the warning's wait has passed (first use; returning through the
// reconnect; muted). web-ui-banner.mjs checks that it does show when sound does not start.
//
// The two restarts run at the same time, in two runs of this script, each with its own
// container, tab and profile. PART reconnect does first use, returning and the reconnect
// case. PART muted turns audio on with the speaker icon as on first use (first use's checks
// are the other part's), then does the muted case; its waits for sound to stay off are sized
// from what the reconnect case measured, which the reconnect part writes to TIMINGS (JSON:
// {"reopenMs", "toneMs"}) and the muted part reads from it. In the muted case the tone starts
// in the container as soon as the tab has reconnected, and both waits run at the same time,
// each as long as it would be alone.
//
// The browser starts at once, while the container boots; the checks start once run.sh writes
// the web UI's URL to READY (browser.mjs's webUiUrl). If it writes "stop" instead, this prints
// nothing.
//
// Prints {"total", "failed", "failures", "cases"}, or {"error"} if the run could not finish.
// Usage: node web-ui-audio.mjs chrome|firefox BINARY PROFILE_DIR PORT READY CONTAINER
//            reconnect|muted TIMINGS

import { execFile } from 'node:child_process';
import { readFile, rename, writeFile } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import { promisify } from 'node:util';

import { launch, waitFor, webUiUrl } from './browser.mjs';

const [kind, binary, profile, port, readyFile, container, part, timingsFile] = process.argv.slice(2);
// The web UI's URL, once run.sh has it (main).
let url;
const run = promisify(execFile);
const LEFT_HZ = 1000;
const RIGHT_HZ = 1500;
// The page's tone (amplitude 0.25) at the volume the speaker icon restores (90 %).
const EXPECTED_RMS = 0.25 * 0.9 / Math.SQRT2;
const AUDIO_PATH = 'websockify-audio';
// How long the muted part waits for the reconnect part's timings.
const TIMINGS_TIMEOUT_MS = 600000;

// Runs in every document before the web UI's scripts (it is passed as source text).
function tapAudio() {
    const taps = [];
    const sockets = [];
    window.__audioTaps = taps;
    window.__sockets = sockets;
    // Every AudioContext the page creates, whether or not anything in it reaches the speakers.
    const created = [];
    window.__contextsCreated = created;
    const NativeAudioContext = window.AudioContext;
    window.AudioContext = class extends NativeAudioContext {
        constructor(...args) {
            super(...args);
            created.push(this);
        }
    };
    // Every change of the web UI's sound-start warning (config/novnc/ui.js, checkAudioStarted)
    // showing or going away: {t (performance.now()), shown}.
    const WARNING = 'Sound did not start. Reload the page, then click in it.';
    const warningChanges = [];
    window.__warning = warningChanges;
    // When the web UI connected (to the VNC server): connectFinished then turns sound back on
    // at once after a reconnect, so ui.js's wait starts then. Page times. (The web UI connects
    // only after DOMContentLoaded, and before it there may be no root element to observe.)
    const connected = [];
    window.__connectedAt = connected;
    document.addEventListener('DOMContentLoaded', () => {
        new MutationObserver(() => {
            const now = document.documentElement.classList.contains('noVNC_connected');
            if (now && (connected.length === 0 || connected[connected.length - 1].off)) {
                connected.push({ t: performance.now() });
            } else if (!now && connected.length > 0 && !connected[connected.length - 1].off) {
                connected[connected.length - 1].off = true;
            }
        }).observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
    });
    document.addEventListener('DOMContentLoaded', () => {
        const status = document.getElementById('noVNC_status');
        let shown = false;
        new MutationObserver(() => {
            const now = status.classList.contains('noVNC_open') &&
                status.classList.contains('noVNC_status_warn') && status.textContent === WARNING;
            if (now !== shown) {
                shown = now;
                warningChanges.push({ t: performance.now(), shown });
            }
        }).observe(status, { attributes: true, attributeFilter: ['class'], childList: true,
            characterData: true, subtree: true });
    });
    const connect = AudioNode.prototype.connect;
    AudioNode.prototype.connect = function (destination, ...rest) {
        if (destination instanceof AudioDestinationNode && !this.__tapped) {
            this.__tapped = true;
            const ctx = this.context;
            const splitter = ctx.createChannelSplitter(2);
            const mute = ctx.createGain();
            mute.gain.value = 0;
            const analysers = [0, 1].map(channel => {
                const analyser = ctx.createAnalyser();
                analyser.fftSize = 32768;
                analyser.smoothingTimeConstant = 0;
                connect.call(splitter, analyser, channel);
                connect.call(analyser, mute);
                return analyser;
            });
            connect.call(this, splitter);
            connect.call(mute, ctx.destination);
            taps.push({ ctx, analysers });
        }
        return connect.call(this, destination, ...rest);
    };
    // Returns a plain WebSocket, not a subclass: noVNC's websock.js checks for send() and
    // the rest among the channel's prototype's own properties.
    const NativeWebSocket = window.WebSocket;
    function RecordedWebSocket(...args) {
        const socket = new NativeWebSocket(...args);
        const entry = { url: String(args[0]), socket, bytes: 0 };
        sockets.push(entry);
        socket.addEventListener('message', event => {
            entry.bytes += event.data.byteLength ?? event.data.length ?? 0;
        });
        return socket;
    }
    RecordedWebSocket.prototype = NativeWebSocket.prototype;
    for (const name of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) {
        RecordedWebSocket[name] = NativeWebSocket[name];
    }
    window.WebSocket = RecordedWebSocket;
    // RMS, spectrum peak (Hz) and share of the energy at HZ (Goertzel) of each channel of
    // the newest tap.
    window.__measure = (leftHz, rightHz) => {
        const tap = taps[taps.length - 1];
        if (!tap) {
            return null;
        }
        const rate = tap.ctx.sampleRate;
        return Object.fromEntries(tap.analysers.map((analyser, i) => {
            const hz = i === 0 ? leftHz : rightHz;
            const samples = new Float32Array(analyser.fftSize);
            analyser.getFloatTimeDomainData(samples);
            const spectrum = new Float32Array(analyser.frequencyBinCount);
            analyser.getFloatFrequencyData(spectrum);
            let peak = 1;
            for (let k = 1; k < spectrum.length; k++) {
                if (spectrum[k] > spectrum[peak]) peak = k;
            }
            let energy = 0;
            for (const x of samples) energy += x * x;
            const coefficient = 2 * Math.cos(2 * Math.PI * hz / rate);
            let s1 = 0, s2 = 0;
            for (const x of samples) {
                const s0 = x + coefficient * s1 - s2;
                s2 = s1;
                s1 = s0;
            }
            const power = s1 * s1 + s2 * s2 - coefficient * s1 * s2;
            return [i === 0 ? 'left' : 'right', {
                rms: Math.sqrt(energy / samples.length),
                peakHz: peak * rate / analyser.fftSize,
                fraction: energy ? 2 * power / (samples.length * energy) : 0,
            }];
        }));
    };
}

// What the web UI's audio state is now.
const STATE = `(() => ({
    audioSockets: window.__sockets.filter(s => s.url.endsWith('/${AUDIO_PATH}'))
        .map(s => ({ url: s.url, readyState: s.socket.readyState, bytes: s.bytes })),
    contexts: window.__audioTaps.map(t => t.ctx.state),
    created: window.__contextsCreated.map(c => c.state),
    enabled: localStorage.getItem('audio_enabled'),
    volume: document.getElementById('noVNC_setting_audio_volume').value,
    icon: document.getElementById('noVNC_audio_button_icon').className,
}))()`;

// How long after sound is turned on the web UI warns if it has not started (ui.js's
// AUDIO_START_TIMEOUT), and how much longer a check for no warning waits (its start is taken
// once sound is seen to be on, after ui.js started its wait, so the margin is at least this).
const AUDIO_START_MS = 5000;
const WARNING_MARGIN_MS = 1000;

// The page's clock (performance.now()), in which the warning's changes are recorded.
function pageNow(session) {
    return session.evaluate('performance.now()');
}

// Waits until the warning could have shown for sound turned on at page time SINCE, then
// resolves to the warning's changes since then (none if it did not show).
async function warningsAfter(session, since) {
    const left = since + AUDIO_START_MS + WARNING_MARGIN_MS - await pageNow(session);
    if (left > 0) {
        await sleep(left);
    }
    return (await session.evaluate('window.__warning')).filter(c => c.t >= since);
}

const cases = [];
function record(name, ok, details) {
    cases.push({ name, ok: Boolean(ok), details });
}

function round(x) {
    return Math.round(x * 10000) / 10000;
}

function rounded(measured) {
    return measured && Object.fromEntries(Object.entries(measured).map(([channel, m]) => [channel, {
        rms: round(m.rms), peakHz: round(m.peakHz), fraction: round(m.fraction),
    }]));
}

function isTone(measured) {
    return Boolean(measured) && [['left', LEFT_HZ], ['right', RIGHT_HZ]].every(([channel, hz]) => {
        const m = measured[channel];
        return Math.abs(m.peakHz - hz) <= 10 && m.fraction >= 0.9 &&
            Math.abs(m.rms - EXPECTED_RMS) <= EXPECTED_RMS * 0.2;
    });
}

function isSilent(measured) {
    return Boolean(measured) && measured.left.rms < 1e-4 && measured.right.rms < 1e-4;
}

// Polls the tap until TEST(measurement) holds, for up to TIMEOUT_MS; the last measurement.
// How long a muted case waits to see that sound stays off: three times what the matching
// reconnect case took to see it come on, at least 5 s, at most the 15 s that case had.
function negativeWaitMs(positiveMs) {
    return Math.min(15000, Math.max(5000, 3 * positiveMs));
}

// Polls PROBE() every INTERVAL_MS until STOP(value) holds, or until WAIT_MS after START, where
// WAIT_MS is a promise of a length: until it resolves, the wait goes on. The last value.
async function watchUntil(probe, stop, start, waitMs, intervalMs) {
    let deadline = Infinity;
    let failed = null;
    waitMs.then(ms => { deadline = start + ms; }, err => { failed = err; });
    for (;;) {
        const value = await probe();
        if (failed) {
            throw failed;
        }
        if (stop(value) || Date.now() > deadline) {
            return value;
        }
        await sleep(intervalMs);
    }
}

async function measureUntil(session, test, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
        const measured = await session.evaluate(`window.__measure(${LEFT_HZ}, ${RIGHT_HZ})`);
        if (test(measured) || Date.now() > deadline) {
            return measured;
        }
        await sleep(250);
    }
}

async function clickElement(session, selector) {
    const [x, y] = await session.evaluate(`(() => {
        const r = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
        return [r.left + r.width / 2, r.top + r.height / 2];
    })()`);
    await session.click(x, y);
}

async function connected(session) {
    await session.navigate(url);
    await waitFor(session, 'document.documentElement.classList.contains("noVNC_connected")',
        'the web UI connecting to the VNC server', 60000);
}

// The side panel's state: open or not, where its handle is, and whether the speaker icon
// is fully on screen.
const PANEL = `(() => {
    const handle = document.getElementById('noVNC_control_bar_handle').getBoundingClientRect();
    const icon = document.getElementById('noVNC_audio_button').getBoundingClientRect();
    return {
        open: document.getElementById('noVNC_control_bar').classList.contains('noVNC_open'),
        handleLeft: handle.left,
        iconShown: icon.width > 0 && icon.left >= 0 && icon.right <= innerWidth &&
            icon.top >= 0 && icon.bottom <= innerHeight,
    };
})()`;

// Waits until the side panel has slid fully open (the speaker icon on screen) or closed
// (the handle back at the left edge): a click during the slide misses what it aims at.
async function panelSettled(session, open) {
    const test = open ? 'p.open && p.iconShown' : '!p.open && p.handleLeft <= 1';
    await waitFor(session, `(() => { const p = ${PANEL}; return ${test}; })()`,
        `the side panel ${open ? 'opening' : 'closing'}`, 10000);
    await sleep(300);
}

// Opens or closes the side panel with a click on its handle, unless it already is so.
async function setPanel(session, open) {
    if ((await session.evaluate(PANEL)).open !== open) {
        await clickElement(session, '#noVNC_control_bar_handle');
    }
    await panelSettled(session, open);
}

const AUDIO_ON = `(() => {
    const s = ${STATE};
    return s.audioSockets.some(a => a.readyState === 1) && s.contexts.length > 0 &&
        s.contexts.every(c => c === 'running');
})()`;

function audioOn(state) {
    return state.audioSockets.some(a => a.readyState === 1) && state.contexts.length > 0 &&
        state.contexts.every(c => c === 'running') && state.icon.includes('fa-volume-up');
}

// Clicks the remote page (audio-page.html, through the VNC canvas), which toggles its tone.
async function clickRemotePage(session) {
    await clickElement(session, '#noVNC_container canvas');
}

// Runs a command in the container's X session as the app user (run.sh's in_x); its output.
async function inX(...args) {
    const { stdout } = await run('docker', ['exec', '-u', '1000', '-e', 'DISPLAY=:0', container,
        ...args]);
    return stdout.trim();
}

// The title of the container's Firefox window, or '' while there is none.
async function remoteTitle() {
    try {
        const id = (await inX('xdotool', 'search', '--classname', 'Navigator')).split('\n')[0];
        return id ? await inX('xdotool', 'getwindowname', id) : '';
    } catch {
        return '';
    }
}

// Polls the container's Firefox window title until TEST(title) holds; rejects after TIMEOUT_MS.
async function remoteTitleUntil(test, what, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
        const title = await remoteTitle();
        if (test(title)) {
            return title;
        }
        if (Date.now() > deadline) {
            throw new Error(`${what}: not within ${timeoutMs} ms (title "${title}")`);
        }
        await sleep(500);
    }
}

// Clicks the remote page from inside the container (xdotool, in the middle of the display),
// so that the web UI's tab gets no click: it toggles the page's tone. Resolves to whether the
// page's title then says it is playing (PLAYING true) or stopped (PLAYING false).
async function clickInContainer(playing) {
    const [width, height] = (await inX('xdotool', 'getdisplaygeometry')).split(' ').map(Number);
    await inX('xdotool', 'mousemove', String(Math.round(width / 2)),
        String(Math.round(height / 2)), 'click', '1');
    const expected = playing ? 'audio-playing state=running' : 'audio-stopped';
    return remoteTitleUntil(title => title.includes(expected), `the page ${expected}`, 10000)
        .then(() => true, () => false);
}

// Restarts the container while SESSION shows its web UI, and waits until the same tab has
// reconnected on its own and the container's Firefox shows audio-page.html again. Resolves to
// whether the tab is the same document as before (not reloaded) and connected.
async function restartContainer(session) {
    await session.evaluate('window.__beforeRestart = true');
    // Handled at once: the waits below run while the restart does.
    const restarted = run('docker', ['restart', container]).then(() => null, err => err);
    await waitFor(session, '!document.documentElement.classList.contains("noVNC_connected")',
        'the web UI losing its connection to the restarting container', 60000);
    const error = await restarted;
    if (error) {
        throw new Error(`docker restart ${container}: ${error.message}`);
    }
    await waitFor(session, 'document.documentElement.classList.contains("noVNC_connected")',
        'the web UI reconnecting after the restart', 120000);
    await remoteTitleUntil(title => title.includes('e2e audio page'),
        'the container\'s Firefox showing audio-page.html after the restart', 120000);
    return session.evaluate('window.__beforeRestart === true && ' +
        'document.documentElement.classList.contains("noVNC_connected")');
}

function mutedState(state) {
    return state.enabled === '0' && state.volume === '0' && state.icon.includes('fa-volume-mute') &&
        !state.audioSockets.some(a => a.readyState === 1);
}

// Clicks the speaker icon until audio is muted (a click toggles it), at most twice: the icon
// alone can show muted while the saved setting and the slider still say on.
async function muteWithSpeakerIcon(session) {
    await setPanel(session, true);
    for (let clicks = 0; clicks < 2; clicks++) {
        if (mutedState(await session.evaluate(STATE))) {
            break;
        }
        await clickElement(session, '#noVNC_audio_button');
        await sleep(500);
    }
    await setPanel(session, false);
}

// Hands the reconnect case's timings to the muted part (written whole, then renamed).
async function writeTimings(timings) {
    await writeFile(`${timingsFile}.tmp`, `${JSON.stringify(timings)}\n`);
    await rename(`${timingsFile}.tmp`, timingsFile);
}

// The reconnect case's timings, once the reconnect part has written them; rejects if that part
// wrote {"error"} instead (run.sh does, if it ended without them) or after TIMINGS_TIMEOUT_MS.
async function reconnectTimings() {
    const deadline = Date.now() + TIMINGS_TIMEOUT_MS;
    for (;;) {
        let timings = null;
        try {
            timings = JSON.parse(await readFile(timingsFile, 'utf8'));
        } catch {
            // Not written yet.
        }
        if (timings?.error) {
            throw new Error(`the reconnect case's timings: ${timings.error}`);
        }
        if (Number.isFinite(timings?.reopenMs) && Number.isFinite(timings?.toneMs)) {
            return timings;
        }
        if (Date.now() > deadline) {
            throw new Error(`the reconnect case's timings: not in ${timingsFile} within ` +
                `${TIMINGS_TIMEOUT_MS} ms`);
        }
        await sleep(250);
    }
}

async function reconnectPart(session) {
    // First use.
    await connected(session);
    record('audio controls shown', await session.evaluate(
        '!document.getElementById("noVNC_audio_section").classList.contains("noVNC_hidden")'), {});
    let state = await session.evaluate(STATE);
    // The web UI's player creates its AudioContext when sound is first turned on (its
    // start()), so before a gesture there is none at all, let alone one playing.
    record('first use: no audio stream before a gesture', state.audioSockets.length === 0 &&
        state.created.length === 0 && state.contexts.length === 0, state);
    // The first run shows the side panel for 2 s: start from it closed.
    await panelSettled(session, false);
    // That first click (on the handle) is a gesture, but on first use the volume is 0, so
    // audio stays off until the speaker icon (or the volume slider) turns it on.
    await setPanel(session, true);
    await sleep(1000);
    state = await session.evaluate(STATE);
    record('first use: a click alone leaves audio off', state.audioSockets.length === 0 &&
        state.enabled !== '1' && state.volume === '0' && state.icon.includes('fa-volume-mute'),
        state);
    // Sound is turned on in the click's handler, so ui.js's wait starts after this.
    const firstUseOn = await pageNow(session);
    await clickElement(session, '#noVNC_audio_button');
    await waitFor(session, AUDIO_ON, 'the audio stream opening', 15000).catch(() => {});
    state = await session.evaluate(STATE);
    record('first use: the speaker icon turns audio on', state.enabled === '1' && audioOn(state),
        state);
    let measured = await measureUntil(session, isSilent, 5000);
    record('first use: silence before the page plays', isSilent(measured), rounded(measured));
    await setPanel(session, false);
    await clickRemotePage(session);
    measured = await measureUntil(session, isTone, 15000);
    state = await session.evaluate(STATE);
    record('first use: the page\'s tone plays in the browser', isTone(measured), {
        ...rounded(measured), expectedRms: round(EXPECTED_RMS),
        bytes: state.audioSockets.map(a => a.bytes),
    });
    await clickRemotePage(session);
    measured = await measureUntil(session, isSilent, 10000);
    record('first use: silence after the page stops', isSilent(measured), rounded(measured));
    let warnings = await warningsAfter(session, firstUseOn);
    record('first use: no sound-start warning', warnings.length === 0, { warnings });

    // Returning user: the same profile, so localStorage keeps audio_enabled.
    await connected(session);
    state = await session.evaluate(STATE);
    // Sound is saved as on, but the reloaded page turns it on only at the first gesture.
    record('returning: no audio stream before a gesture', state.enabled === '1' &&
        state.audioSockets.length === 0 && state.created.length === 0 &&
        state.contexts.length === 0, state);
    // Any first click turns it back on: here the side panel's handle (a click on the
    // canvas would also reach the remote page).
    const returningClick = await pageNow(session);
    await clickElement(session, '#noVNC_control_bar_handle');
    await waitFor(session, AUDIO_ON, 'the audio stream opening', 15000).catch(() => {});
    state = await session.evaluate(STATE);
    record('returning: the first click turns audio back on', audioOn(state), state);
    await setPanel(session, false);
    await clickRemotePage(session);
    measured = await measureUntil(session, isTone, 15000);
    record('returning: the page\'s tone plays in the browser', isTone(measured),
        rounded(measured));

    // Reconnect: the container restarts while the tone plays; no click in the tab from here on.
    record('reconnect: the same tab reconnects after the container restarts',
        await restartContainer(session), {});
    let started = Date.now();
    await waitFor(session, AUDIO_ON, 'the audio stream reopening', 15000).catch(() => {});
    const reopenMs = Date.now() - started;
    // When the tab reconnected: sound was turned back on then (connectFinished).
    const reconnectOn = await session.evaluate('window.__connectedAt[window.__connectedAt.length - 1].t');
    state = await session.evaluate(STATE);
    record('reconnect: audio comes back on with no click', state.enabled === '1' &&
        audioOn(state), state);
    measured = await measureUntil(session, isSilent, 5000);
    record('reconnect: silence before the page plays again', isSilent(measured),
        rounded(measured));
    const playing = await clickInContainer(true);
    started = Date.now();
    measured = await measureUntil(session, isTone, 15000);
    const toneMs = Date.now() - started;
    await writeTimings({ reopenMs, toneMs });
    state = await session.evaluate(STATE);
    record('reconnect: the page\'s tone plays again with no click in the tab',
        playing && isTone(measured), {
            playing, ...rounded(measured), expectedRms: round(EXPECTED_RMS),
            bytes: state.audioSockets.map(a => a.bytes),
        });
    const stopped = await clickInContainer(false);
    measured = await measureUntil(session, isSilent, 10000);
    record('reconnect: silence after the page stops', stopped && isSilent(measured),
        { stopped, ...rounded(measured) });
    // In this document, from the returning click through the restart, once the restored sound
    // has had its wait.
    await warningsAfter(session, reconnectOn);
    warnings = (await session.evaluate('window.__warning')).filter(c => c.t >= returningClick);
    record('reconnect: no sound-start warning', warnings.length === 0, { warnings });
}

async function mutedPart(session) {
    // Audio on, as on first use (whose checks the reconnect part records): from the side
    // panel closed, open it and click the speaker icon.
    await connected(session);
    await panelSettled(session, false);
    await setPanel(session, true);
    await clickElement(session, '#noVNC_audio_button');
    await waitFor(session, AUDIO_ON, 'the audio stream opening', 15000);
    let state = await session.evaluate(STATE);
    if (!(state.enabled === '1' && audioOn(state))) {
        throw new Error(`the speaker icon did not turn audio on: ${JSON.stringify(state)}`);
    }

    // Muted: the speaker icon turns audio off before another restart; it must stay off.
    await muteWithSpeakerIcon(session);
    state = await session.evaluate(STATE);
    record('muted: the speaker icon mutes audio before the restart', mutedState(state), state);
    record('muted: the same tab reconnects after the container restarts',
        await restartContainer(session), {});
    const reconnected = Date.now();
    const timings = reconnectTimings();
    // Handled by the waits below (an unhandled rejection would end the run first).
    timings.catch(() => {});
    const [reopen, tone] = await Promise.all([
        // Long enough for audio to have come back on, as it did in the reconnect case: it must
        // not.
        (async () => {
            await watchUntil(() => session.evaluate(AUDIO_ON), on => on, reconnected,
                timings.then(t => negativeWaitMs(t.reopenMs)), 200);
            return session.evaluate(STATE);
        })(),
        // The tone, started in the container now: long enough for it to have played, as in
        // the reconnect case; any sound fails it.
        (async () => {
            const playing = await clickInContainer(true);
            const measured = await watchUntil(
                () => session.evaluate(`window.__measure(${LEFT_HZ}, ${RIGHT_HZ})`),
                m => !isSilent(m), Date.now(), timings.then(t => negativeWaitMs(t.toneMs)), 250);
            return { playing, measured };
        })(),
    ]);
    const { reopenMs, toneMs } = await timings;
    record('muted: audio stays off after the reconnect', mutedState(reopen),
        { ...reopen, waitedMs: negativeWaitMs(reopenMs), reconnectCaseMs: reopenMs });
    record('muted: the page\'s tone stays silent', tone.playing && isSilent(tone.measured), {
        playing: tone.playing, ...rounded(tone.measured), waitedMs: negativeWaitMs(toneMs),
        reconnectCaseMs: toneMs,
    });
    // Sound turned on, muted, and the restart: no warning in this document at any time.
    const warnings = await session.evaluate('window.__warning');
    record('muted: no sound-start warning', warnings.length === 0, { warnings });
    await clickInContainer(false);
}

// Runs PART once run.sh has handed over the web UI's URL; resolves to false if it said stop.
async function main(session) {
    await session.addPreloadScript(tapAudio.toString());
    url = await webUiUrl(readyFile);
    if (url === null) {
        return false;
    }
    if (part === 'reconnect') {
        await reconnectPart(session);
    } else if (part === 'muted') {
        await mutedPart(session);
    } else {
        throw new Error(`unknown part ${part}: reconnect or muted`);
    }
    return true;
}

let session;
try {
    session = await launch(kind, binary, profile, port);
    if (await main(session)) {
        const failures = cases.filter(c => !c.ok).map(c => c.name);
        process.stdout.write(`${JSON.stringify({ total: cases.length, failed: failures.length, failures, cases })}\n`);
    }
} catch (err) {
    process.stdout.write(`${JSON.stringify({ error: err.message, cases })}\n`);
    process.exitCode = 1;
} finally {
    await session?.close();
}
