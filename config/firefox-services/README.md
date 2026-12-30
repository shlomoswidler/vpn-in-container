# The firefox image's patched and added files

The firefox service runs the jlesage/firefox image with a few of the image's
own files replaced by patched copies, and one file added to an image
directory. Each depends on the image version pinned in `docker-compose.yml`;
this file says how they are checked and how to update them when that version
changes.

## Upgrading the Firefox image

The image tag is pinned in `docker-compose.yml`. Before changing it for good,
run both integration tests against the new tag. They read the image from
`docker-compose.yml`, so change the tag first:

```bash
tests/e2e/run.sh       # real Firefox + VNC server: cursors, prefs, Openbox, windows, sound
tests/browser/run.sh   # the image's noVNC in headless Chrome and Firefox
```

Both first check the patched and added files below against the new image's
own, and stop with a `FAIL` line naming what to update. They also check what
the service relies on the image for, with no file of the repo's own: its
cursor theme, `viewer-cursor`, whose cursors carry the CSS cursor names the
web UI shows as the viewer's native cursors (`tests/e2e/theme-check.mjs` and
`tests/browser/make-cases.mjs` fail when its files differ from
`tests/fixtures/viewer-cursor-theme.mjs`), and its Openbox configuration (no
top border and no Alt+drag bindings: `tests/openbox_guard.py`, run by e2e
scenario 1a).

### The patched image files: ui.js and kill

The firefox service mounts two patched files ("overlays") over the image's
own: `config/novnc/ui.js` over `/opt/noVNC/app/ui.js` (the web UI: a warning
when sound is on but the browser has not started it, see the main README's
Sound section),
and `config/firefox-services/kill` over `/etc/services.d/app/kill` (the script
that quits Firefox when the container stops). Each would hide whatever a new
image changed in that file. For each, three files in the overlay's directory
(`config/novnc` or `config/firefox-services`) record how the overlay was made:

- `NAME.upstream.sha256`: the checksum of the image's file, with its path under
  its image directory (`/opt/noVNC` or `/etc/services.d/app`). For `ui.js`, the
  base image's (jlesage/docker-baseimage-gui) own web UI; for `kill`,
  jlesage/firefox's own (the same in v26.11.1 through v26.12.2).
- `NAME.patch`: the change, as `diff -u` output. `ui.js.patch` adds
  `checkAudioStarted()` (with `AUDIO_START_TIMEOUT`, 5000 ms, and
  `AUDIO_START_MESSAGE`), called in `updateAudio()` right after it starts the
  player (`player.start()`, which builds the player's AudioContext the first
  time): if sound is still on and the player's AudioContext
  (`player.audioCtx`) is still not running 5 seconds later, a status message
  asks the user to reload the page, and goes away if the context starts after
  all; turning sound off cancels the check. It removes nothing. (Turning sound
  back on after the tab reconnects, which an earlier version of this patch
  added, is in the image's own `ui.js` since jlesage/docker-baseimage-gui
  v4.15.0.)
  `kill.patch` changes only the key the script presses after Escape, and the
  comment that names it: the image's script presses Ctrl+Q, which asks for
  confirmation here (`config/firefox-autoconfig/single-window.cfg`), so on
  `docker stop` the dialog would stay up and Firefox would not quit by itself
  (the script waits 5 seconds for it); the overlay presses Ctrl+Alt+Shift+Q,
  which quits without asking.
- `NAME`: the image's file plus the patch. `kill` must stay executable
  (mode 0755; a unit test checks this).

`tests/browser/run.sh` and `tests/e2e/run.sh` copy the image's own files (at
the paths `python3 -I tests/image_overlays.py --paths` prints: the whole
`/etc/services.d`, and `/opt/noVNC/app/ui.js`) out of a container that is
never started (no mount covers them) and stop with a `FAIL` line if a checksum
is not the recorded one, or if a patch does not turn its file into the overlay
exactly (`tests/image_overlays.py`), or if the image's xrdb service is not the
one `xrdb-sync` is added to (below). The unit tests check the second part
without the image: taking each patch back out of its overlay must give a file
with the recorded checksum. So no overlay can be edited without updating its
patch.

If a new image's file changed, re-apply the patch to it, review the result, and
record the new file. From the repository root, after changing the image in
`docker-compose.yml`, with
`repo=config/novnc image_dir=/opt/noVNC name=ui.js path=app/ui.js` or
`repo=config/firefox-services image_dir=/etc/services.d/app name=kill path=kill`:

```bash
IMAGE=$(docker compose config --format json | python3 -I -c \
    'import json, sys; print(json.load(sys.stdin)["services"]["firefox"]["image"])')
dir=$(mktemp -d)
container=$(docker create "$IMAGE")
docker cp "$container:$image_dir/$path" "$dir/$name"
docker rm "$container"
# What upstream changed: the old file is the overlay with the patch taken back out.
patch -R -s -o "$dir/old-$name" "$repo/$name" "$repo/$name.patch"
diff -u "$dir/old-$name" "$dir/$name"
patch -o "$repo/$name" "$dir/$name" "$repo/$name.patch"
# Resolve any rejected hunk by hand in $repo/$name, then record both files:
diff -u --label "a/$path" --label "b/$path" \
    "$dir/$name" "$repo/$name" > "$repo/$name.patch"
printf '%s  %s\n' "$(shasum -a 256 < "$dir/$name" | cut -d' ' -f1)" "$path" \
    > "$repo/$name.upstream.sha256"
if [ "$name" = kill ]; then chmod 0755 "$repo/$name"; fi
python3 -m unittest discover -s tests && tests/browser/run.sh && tests/e2e/run.sh
```

(`diff` exits 1 when the files differ, which they do.) noVNC is licensed under
the Mozilla Public License 2.0: `config/novnc/ui.js` and its patch stay under
it, as the file's header says.

### A file added to the image: xrdb-sync

The firefox service also mounts `config/firefox-services/xrdb-sync` at
`/etc/services.d/xrdb/sync`, a file the image does not have. It turns on the
`sync` flag of the image's `xrdb` service (which loads the X resources and
exits within milliseconds): the supervisor, cinit, then waits for `xrdb` to
exit before it starts Firefox, instead of checking once, right after starting
it, that it is still running, and stopping the container when it has already
exited (`docker-compose.yml` says more). cinit reads the file as a boolean (`1`
here); it must not be executable, or cinit runs it and reads its output.

There is no image file to patch, so there is no checksum or patch. Instead the
same check stops with a `FAIL` line if the image has no
`/etc/services.d/xrdb/run` (the service was renamed or removed: with no
`/etc/services.d/xrdb` at all, Docker would create one holding only `sync`), or
if it has a `/etc/services.d/xrdb/sync` of its own, which the mount would hide.
In either case, look at the new image's service directory, then move or remove
the mount in `docker-compose.yml` (and its entry in `ADDITIONS` in
`tests/image_overlays.py`), or drop the mount if the image's own `sync` already
does the same.
