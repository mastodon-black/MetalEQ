# MetalEQ

**A free, system-wide audio equalizer for Linux, designed for metal.**

MetalEQ is a 10-band equalizer with a dark-mode PyQt6 GUI. It's free to use
and runs on Linux, on both PulseAudio and PipeWire (via pipewire-pulse).
Whatever you play, from any app, goes through it.

## Designed for metal

- Ships with a **Metal** preset, selected by default: deep sub and air
  boosted, the boxy 250-500 Hz range scooped, vocals levelled, compressed
  and maximized into a loud, dense wall of sound. Plus Doom & Sludge,
  Black Metal and Rock presets.
- **Bass Boost** adds extra low-end on top of any preset or slider setting.
- **Vocal Normalize** keeps vocals at a steady level (a compressor that
  listens only to the voice range).
- **Punch** makes drum hits jump out (an upward expander that follows each
  song's loudness), **Vibrance** adds harmonic sparkle and bite.
- **Compressor**, **Maximizer** and a lookahead **Limiter**; the compressors
  ignore the boosted bass, so it can't pump the rest of the mix, and keep
  your volume where it was.
- **Low Cut** (24 dB/octave), **Stereo Width**, **Output Gain**, a live
  spectrum analyzer behind the EQ curve, and per-app volume sliders.

## How it works

- Creates a virtual PulseAudio sink (`metal_eq_sink`) and points the
  system default sink at it, moving already-playing streams onto it too.
- A GStreamer pipeline reads that sink's monitor, runs it through a 10-band
  parametric equalizer (`equalizer-nbands`) plus a preamp, the dynamics and
  output stages (LSP Plugins), and outputs to the real output device you
  choose.
- Stopping the equalizer restores your previous default sink and tears down
  the virtual sink.

## Install

```bash
./install.sh
```

On Debian/Ubuntu/Mint this installs the system packages below with `apt`
(asks for sudo only if something needs changing), installs PyQt6, and then
checks that PyQt6, PyGObject and every GStreamer element the engine uses
are present. On other distros it prints what to install and still does the
PyQt6 step. Re-running it is safe.

On PipeWire it also makes sure the audio server runs at real-time priority.
Without that, audio stutters whenever the CPU is busy, with or without
MetalEQ. The installer adds you to the `pipewire` group and gives the running
PipeWire its priority right away; reboot once to make it permanent. To undo
it: `sudo gpasswd -d "$USER" pipewire`, then reboot.

Once everything checks out it also adds **MetalEQ to your app menu** and puts
an **icon on your desktop**. An existing `metal-eq.desktop` that launches a
different copy of MetalEQ is left alone, not overwritten.

On Windows, `install.bat` installs PyQt6 and creates a Desktop and Start menu
shortcut (`make_shortcuts.ps1`). The audio engine
(PulseAudio/PipeWire + GStreamer) is Linux-only.

## Dependencies

These are what `install.sh` sets up; to install them by hand instead:

- Python 3 with [PyGObject](https://pygobject.readthedocs.io/) (`gi`) and
  GStreamer 1.x with the `base` and `good` plugin sets (for
  `equalizer-nbands`, `pulsesrc`/`pulsesink`, `spectrum`, ...), plus `pactl`
  and, for Qt on X11, `libxcb-cursor0`. On Debian/Ubuntu/Mint:

  ```bash
  sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-plugins-base \
      gstreamer1.0-plugins-good pulseaudio-utils libxcb-cursor0 rtkit
  ```

- [LSP Plugins](https://lsp-plug.in/) (LV2, version 1.2 or newer) and
  GStreamer's LV2 host from the `bad` plugin set. These power Vocal Normalize,
  Punch, Compressor, Maximizer and Limiter; without them those sliders are
  greyed out and everything else still works:

  ```bash
  sudo apt install gstreamer1.0-plugins-bad lsp-plugins-lv2
  ```

- RealtimeKit (`rtkit`, above) for real-time audio threads, and on PipeWire
  membership of the `pipewire` group (reboot afterwards):

  ```bash
  sudo usermod -aG pipewire "$USER"
  ```

- PyQt6 (installed to your user site-packages, no venv needed):

  ```bash
  pip install --user --break-system-packages -r requirements.txt
  ```

## Running

Linux:

```bash
./run.sh
```

Windows:

```bat
run.bat
```

or, on either platform:

```bash
python3 main.py
```

1. Pick your real output device from the dropdown.
2. Click the **power button** (top right) so it turns green. Audio from
   every app now flows through the equalizer.
3. Adjust the preamp and 10 band sliders, or pick a preset.
4. Click the power button again to restore normal audio routing. Closing
   the window keeps MetalEQ in the tray; quit from the tray menu (or Ctrl+Q).

## Presets

Built-in presets: `Flat`, `Metal` (the default), `Doom & Sludge`,
`Black Metal` and `Rock`. Each stores
its EQ curve together with its preamp and effect settings; all but Metal
have their preamp set from their measured frequency response, so they don't
clip and play at about the same loudness.

Use **Save As...** to store your own settings as a named preset (saved to
`~/.config/linux-equalizer/presets.json`). Saving under a built-in name
overrides it; **Delete** on it brings the built-in back.
