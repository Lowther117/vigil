# Vigil

> **Where things are.** The files you double-click are here at the top. The program itself is in the `app` folder, and anything built lands in `app/dist`. Commands and file names mentioned below are run from, or found in, the `app` folder.

Goes through hours of CCTV footage, finds the bits where something moves, and
saves each one as an MP4. Point it at a folder off the recorder and it reads
every file once, lists each stretch of movement with the time it starts, shows
you the frame with a box round each thing that moved, and exports the ones
you keep. It can also look at each event and keep only the ones with a person
in them. Everything happens on your computer; nothing is uploaded.

It reads the `.264` / `.265` files that cheap recorders write (EseeCloud-type
ones included, and bare H.264 with no timestamps at all) as well as ordinary
video in whatever container and codec ffmpeg can decode, with no converting
first. Whatever goes in, the clips come out as H.264 MP4 that plays anywhere.
Python 3.9+ with Tk; ffmpeg is installed by the scripts and baked into the
built app.

## Which file do I use?

| Want to... | Windows | macOS |
|---|---|---|
| Run from source | `run.bat` | `run.command` |
| Build a standalone app | `build-exe.bat` -> `app\dist\Vigil.exe` | `build-app.command` -> `app/dist/Vigil.app` |
| Check everything works | `Vigil.exe selftest` | `Vigil selftest` |

Both build scripts install what they need themselves (a real Python with Tk,
PyInstaller, ffmpeg through `imageio-ffmpeg`, and for People only
`onnxruntime`, `numpy` and the 20 MB detector file), log to `build-win-log.txt` /
`build-mac-log.txt`, and finish by running the app's self-test. Settings
(`vigil.json`) and the log live beside the exe / next to the .app.

## Using it

1. **Add files** or **Add folder** (every recording under it is listed).
2. **Scan.** Each recording is read once. Measured on a four-core machine
   with no graphics chip helping: an hour of 1080p in about two minutes, an
   hour of 720p in under one.
3. Events are listed as they are found; there is no need to wait for the scan
   to finish. Click one to see the moment with the most movement, with a box
   on each separate thing that was moving. Double-click, or **Play this
   clip**, to watch it, during the scan or after.
4. Untick what you do not want (click the Keep column, or Space) and press
   **Export ticked clips**. Clips land in `Downloads/Vigil/<recording name>/`,
   named with the time they start, e.g. `ch1 00h14m57s.mp4`.

### The settings

| Setting | What it does |
|---|---|
| Sensitivity | What counts as movement. Low wants something big; High picks up small or distant things and will also pick up more rain, insects and headlights. Needs another scan. |
| Raw .264 frame rate | Bare H.264 has no clock in it, so this is how many pictures make a second. If clips play too fast, or an hour of footage shows as 36 minutes, lower it (15 and 12 are common on recorders). Needs another scan. Files that carry their own timing ignore it. |
| People only | Each event is looked at by a detector running on this computer, the Seen column says what it found (person, vehicle, animal, or nothing it knows), and events with no person are hidden. Untick it and they come back; nothing is thrown away. Can be switched on after a scan, which then only looks at the events, not the footage again. |
| Ignore the clock... | Parts of the picture that are changing for a third of the recording or more (the burnt-in clock, a flag, a tree in wind) are left out. Untick it if the thing you are after never stops moving. |
| Keep N s before / after | Extra footage either side of the movement in each clip. |
| One event if less than N s apart | Movement that stops and starts again within this long is one clip, not two. |
| Also one joined video per recording | As well as the clips, one file with all of them end to end. |
| No re-encode | Copies the recorder's video instead of re-compressing it: faster and no quality loss, but a clip can only start on a keyframe, so it may begin a second or two early, and some players dislike what cheap recorders write. Only H.264 and H.265 footage is copied; anything else is re-encoded regardless, and so is any clip whose copy comes out wrong. Leave it off unless exporting is too slow. |

File > Default save folder changes where clips go (a `Vigil` folder is made
inside whichever folder you pick); Reset to Downloads puts it back. Ctrl+D
cycles the theme.

## How it finds movement

ffmpeg decodes the recording and hands back four tiny greyscale pictures a
second, 64 x 36, each pixel the average of that patch of the real picture.
Each is compared with the one from a second earlier. A patch that changed by
more than the sensitivity allows is active. Then:

- a change in overall brightness (exposure drifting, a cloud) is taken out
  before comparing;
- if nearly half the picture changes at once and settles within a couple of
  seconds, that is the lights or the night mode switching, and it is ignored.
  If it carries on, the camera has been moved or covered, and it is kept;
- a single sudden change that does not carry on (a clock digit turning over)
  is ignored;
- patches that are active for a third of the recording or more are ignored.

What is left is grouped into events. Changing the grouping settings re-groups
at once from what the scan already found; only Sensitivity and the frame rate
need the footage read again.

## People only

The detector is YOLOX-Tiny (Megvii, Apache-2.0 licence), a 20 MB file run
through onnxruntime. When it loads, the app times it on the graphics processor
(Core ML on a Mac; DirectML on Windows, which covers NVIDIA, AMD and Intel
cards) against the processor and keeps the graphics processor only if it gives
the same answers and is clearly quicker; anything that fails falls back to the
processor, so no graphics card is needed. On an M1 MacBook Air the detector
took 9 ms a picture on the graphics processor against 27 ms on the processor,
and People only on the 17 events of the test footage took 7.1 s against
11.5 s, with the same result for every event. The choice is written to
`vigil.log`; set `VIGIL_DEVICE=cpu` to keep it on the processor. It is not in this repository: the
launchers and build scripts fetch it once from the YOLOX project's GitHub
releases into `app/models`, the built app carries it inside, and the app
offers to fetch it if it is missing (the download is checked against a known
SHA-256).

For each event up to twelve pictures are taken. Each is looked at twice over:
once cropped to the part of the frame where the event moved, and once more
for each thing moving at that moment (up to three), cropped close round it
and enlarged. The close look is what finds a distant figure: someone 25
pixels tall in a wide view is too small for the detector as part of the whole
scene, but not once they fill a fifth of what it sees. A parked car elsewhere
in shot does not count. An event is kept if any one picture scores a
person at 0.5 or more, and the looking stops early once one scores 0.7.

How that was settled (version 1.2): measured on eight five-minute clips from
the MEVA public CCTV set, which come with people and vehicles marked by hand,
at full size and shrunk to sub-stream size. The larger YOLOX models (S, 35 MB
and M, 97 MB) were tried in the same test and were 2.5 and 5 times slower
without finding more small figures than Tiny, so Tiny stayed. The close look
did help. Over the 33 events in those clips, the old single look found a
person in 19 at sub-stream size and 23 at full size; the close look found 21
and 24, the gains being people 20 to 70 pixels tall (one went from 0.42 to
0.82), and the one passing car the old look called a person (0.53) fell to
0.21. On large, clear people it changes nothing. It makes the looking about
half as long again on events with nobody in them, and shorter on long events
with people, because it stops at the first certain one. Lowering the pass
mark was tried and dropped, because cars with nobody in view score up to 0.48.

It is still a small model: expect it to miss people who are mostly hidden
(a head over a wall), under about 20 pixels tall, or lit only by infrared at
a distance, and now and then to see one in a coat on a washing line. If a
missed person would matter, leave People only off and use it to sort rather
than to throw away.

## Speed

- The decoder skips its smoothing pass while scanning, since the picture is
  shrunk to 64 x 36 anyway. Measured 1.2x faster on real 1080p H.264 and 2.4x
  on simple pictures, with the same events found.
- Hardware decoding (VideoToolbox on a Mac, D3D11 on Windows) is tried, not
  assumed. For each kind of footage over 40 MB, the first 20 seconds are
  decoded both ways; the graphics chip is used only if it gives the same
  pictures in under 85% of the time. Either way `vigil.log` says what was
  measured. If a hardware scan ever produces nothing, the file is read again
  the ordinary way.
- Exporting is not accelerated: clips are short.

## What it opens

Add files takes any file; Add folder picks up the usual video extensions.
There is no list of supported formats beyond "what ffmpeg decodes". These
were each made from the same test footage, scanned, and a clip exported and
checked to start on the right frame:

| Container | Codec |
|---|---|
| bare `.264` | H.264, and H.265 misnamed as `.264` |
| recorder `.264` (HXVS wrapper) | H.264 with G.711 sound |
| MP4 | H.264, AV1 |
| MKV | H.264 10-bit, H.265 |
| MOV | H.265 |
| AVI | MPEG-4 (Xvid/DivX kind), Motion JPEG |
| MPEG-TS / M2TS | H.264, interlaced H.264 |
| MPG | MPEG-2 |
| WMV | WMV2 |
| WebM | VP9 |
| FLV | Sorenson H.263 |

Dahua-type `.dav` files are read by the same ffmpeg but were not tested: no
sample to hand.

## The recorder files

- **Recorder files with their own timing** (they start with `HXVS` or `HXVT`;
  EseeCloud-type recorders save these as `.264` / `.265`). ffmpeg 8 and later
  reads these directly, with the recorder's timestamps and its sound, so
  times and playback speed are right without any setting.
- **Bare H.264 / H.265.** No timestamps and nothing to jump by. Vigil feeds
  the file to ffmpeg itself, counts the frames and notes where every keyframe
  sits, so a clip three hours in is cut from the nearest keyframe in a second
  or so instead of decoding the three hours before it. Times are frame count
  divided by the frame rate setting.
- A `.264` file that is really H.265 inside is recognised.
- Damaged stretches (a recording cut off by a power loss) are skipped over
  rather than stopping the scan.

## Command line

```
python vigil.py scan FILE_OR_FOLDER... [--sensitivity low|medium|high] [--fps 15] [--export] [--copy] [--join]
python vigil.py selftest
```

`scan` prints each event; `--export` writes the clips to the save folder.

## What it does not do

- Without People only it does not know a person from a cat from a car; it
  finds movement. With it, see the limits under People only above.
- It does not read the recorder's hard disk format. Copy or back up the
  recordings to files first (USB backup on the recorder, or its PC software).
- It was built and tested against footage made to behave like a recorder's
  (bare H.264, bare H.265, and files wrapped the way EseeCloud-type recorders
  wrap them). If a real recording will not scan, the Result column says what
  ffmpeg made of it.

## Files

| File | What it is |
|---|---|
| `vigil.py` | The engine: reading, detection, grouping, export, self-test, command line |
| `vigil_gui.py` | The window |
| `vigil_people.py` | The optional person / vehicle / animal detector |
| `vigil_app.py` | Entry point for the built app (crash log, self-test mode) |
| `theme.py` | The shared theme module, identical in every one of these apps |
| `scrolling.py` | Two-finger trackpad and mouse-wheel scrolling for whatever is under the pointer (shared with my other apps) |
| `ensure_python.ps1` | Finds or installs a real Python on Windows |

## Licence

MIT No Attribution. Do what you like with it.
