"""PulseAudio/PipeWire + GStreamer backend for MetalEQ.

Signal path:
    any app -> [null sink: metal_eq_sink] -> (monitor) -> GStreamer
    pipeline (equalizer-nbands + preamp) -> real output sink

Apps are routed into the equalizer by pointing the PulseAudio default sink
at our null sink (and optionally moving already-running streams onto it).
"""
import json
import math
import os
import re
import subprocess
import sys
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gst

Gst.init(None)

# Real-time scheduling for our audio threads, granted by RealtimeKit (no root
# needed). At normal priority, anything busy on the CPU can delay them past
# their deadline, which is heard as stutter.
RT_PRIORITY = 20  # RealtimeKit's maximum
# RealtimeKit refuses processes that don't cap how long a real-time thread may
# run without sleeping.
RT_TIME_LIMIT_US = 200_000

NULL_SINK_NAME = "metal_eq_sink"
NULL_SINK_DESC = "Equalizer"

# Tag applied to our own output stream's PulseAudio/PipeWire properties so we
# can reliably find and re-pin it to the chosen real device. This matters
# because pulsesink's "device" property occasionally loses a race against our
# own default-sink switch and binds to the (wrong, just-changed) default sink
# instead -- silently looping our output back into our own input.
OUTPUT_STREAM_TAG = "MetalEQOutput"

# PipeWire runs our capture and playback streams (and, through the capture
# link, the virtual sink) on one clock when they share a node.group: the
# output device's. Otherwise the virtual sink keeps its own clock.
NODE_GROUP = "metal_eq"

# Center frequency (Hz) of each band. Using equalizer-nbands (not the fixed
# equalizer-10bands) so these -- and each band's Q/bandwidth -- are real,
# adjustable parametric-EQ properties, not a hardcoded filter bank.
BAND_FREQS = [29, 59, 119, 237, 474, 947, 1889, 3770, 7523, 15011]
# Friendlier labels for the UI (close to the classic 10-band EQ scale)
BAND_LABELS = ["32", "64", "125", "250", "500", "1k", "2k", "4k", "8k", "16k"]

BAND_MIN_DB = -24.0
BAND_MAX_DB = 12.0

# Q (freq / bandwidth_hz): higher = narrower/more surgical, lower = wider/
# more musical. Default of ~1.41 approximates the ~1-octave-wide bands a
# fixed 10-band graphic EQ uses, so the starting sound is unchanged.
BAND_Q_MIN = 0.3
BAND_Q_MAX = 5.0
BAND_Q_DEFAULT = 1.41

PREAMP_MIN_DB = -20.0
PREAMP_MAX_DB = 20.0

# Output gain, applied just before the limiter. Turning it up switches the
# safety limiter on, so a boost makes things louder without clipping.
GAIN_MIN_DB = -12.0
GAIN_MAX_DB = 12.0

# Compressor and limiter come from LSP Plugins (lsp-plugins-lv2), loaded
# through GStreamer's lv2 element (gstreamer1.0-plugins-bad). Without them the
# equalizer still runs, just without these two stages.
COMPRESSOR_ELEMENT = "lsp-plug-in-plugins-lv2-compressor-stereo"
# Single-band brickwall with lookahead. (A multiband limiter and LSP's
# automatic level regulation were both measured: each ducked the mids more
# than this plain one does.)
LIMITER_ELEMENT = "lsp-plug-in-plugins-lv2-limiter-stereo"

# Two simple controls drive both:
#   Compressor 0-100 %: 0 = off. Higher = lower threshold and higher ratio,
#     with a fixed 25 ms attack (kick and pick transients get through) and
#     automatic makeup gain that follows the compressor's actual average
#     gain reduction, so turning it up evens the mix out without making it
#     quieter, however hot the EQ makes the signal.
#   Maximizer 0-12 dB: 0 = off. Drives the audio into the limiter: louder,
#     with peaks held at LIMITER_CEILING_DB.
# The limiter only runs while one of them is above 0, as a safety net for the
# gain they add. With both at 0 the sound is exactly as without them.
COMPRESSOR_MAX = 100
MAXIMIZER_MAX_DB = 12.0
# Limiter 0-12: 0 = off; otherwise the ceiling is that many dB below full
# scale. When off, a -1 dB safety ceiling still applies while Compressor or
# Maximizer is in use.
LIMITER_MAX_DB = 12.0
LIMITER_CEILING_DB = -1.0
LIMITER_RELEASE_MS = 20.0
#   Punch 0-100 %: 0 = off. A second compressor with a slow 30 ms attack and
#     fast 60 ms release: the first instant of each kick/snare hit passes
#     untouched while the sustain after it is turned down, so hits stand
#     out. Auto makeup (like the Compressor) keeps the loudness the same.
PUNCH_MAX = 100
#   Vibrance 0-100 %: an exciter. A copy of the presence band
#     (VIBRANCE_BAND_HZ, where guitars bite) is driven into a soft saturator
#     (audiodynamic reacts per sample, so it bends the waveform and creates
#     harmonics); only what lands above VIBRANCE_OUT_HZ -- the new harmonics,
#     not the band itself -- is blended under the original. Since the blend
#     holds nothing the original already has, it can't cancel or boost it:
#     it only adds sparkle and bite. The saturator runs at
#     VIBRANCE_OVERSAMPLE_RATE: at the normal rate its harmonics above 24 kHz
#     would fold back down as unrelated, grainy tones (aliasing).
VIBRANCE_MAX = 100
VIBRANCE_BAND_HZ = (1500, 5000)
VIBRANCE_OUT_HZ = 5000
VIBRANCE_DRIVE = 4.0  # +12 dB into the saturator
VIBRANCE_MAX_MIX = 4.0  # level of the harmonics at 100 % (about +3 dB of air on a dense mix)
VIBRANCE_OVERSAMPLE_RATE = 192000
# Everything is processed at this rate (the output is resampled to the device
# by PulseAudio/PipeWire if it differs).
PROCESS_RATE = 48000
# Auto makeup: averaged over this long, capped at this much, and frozen while
# the input is quieter than AUTO_MAKEUP_SILENCE_DB (pauses between songs).
AUTO_MAKEUP_TIME_S = 3.0
# Loudness is measured before and after each stage over windows this long.
LEVEL_INTERVAL_NS = 50_000_000
AUTO_MAKEUP_MAX_DB = 12.0
AUTO_MAKEUP_SILENCE_DB = -50.0

# Low cut: 4-pole (24 dB/octave) Butterworth high-pass. Settings below
# LOW_CUT_MIN_HZ mean "off" (cutoff 0, which audiocheblimit treats as a true
# pass-through).
LOW_CUT_MIN_HZ = 20
LOW_CUT_MAX_HZ = 150

# Stereo width in percent: 0 = mono, 100 = unchanged, 200 = side signal x2.
WIDTH_MIN = 0
WIDTH_MAX = 200

# Mid/side matrices for the stereo-width stage. audioconvert only reads its
# mix-matrix when the pipeline starts, so the matrices stay fixed and the
# width itself is set live by scaling the mid or side channel in between.
MS_ENCODE_MATRIX = "<<(float)0.5, (float)0.5>, <(float)0.5, (float)-0.5>>"
MS_DECODE_MATRIX = "<<(float)1.0, (float)1.0>, <(float)1.0, (float)-1.0>>"

# Spectrum analyzer: 2048 linear bins (~12 Hz apart at 48 kHz, fine enough
# for the bass), reported ~30 times a second, then folded into
# SPECTRUM_DISPLAY_BINS log-spaced bins between SPECTRUM_MIN_HZ and
# SPECTRUM_MAX_HZ for display.
SPECTRUM_BANDS = 2048
SPECTRUM_INTERVAL_NS = 33_333_333
SPECTRUM_FLOOR_DB = -90
SPECTRUM_MIN_HZ = 20.0
SPECTRUM_MAX_HZ = 20000.0
SPECTRUM_DISPLAY_BINS = 96

# Max extra gain (dB) added to the low bands (32/64/125 Hz) when Bass Boost is
# at 100%, layered on top of whatever the sliders/preset are set to. Scaled
# linearly by the Bass Boost level (0-100).
BASS_BOOST_OFFSETS = [6.0, 4.0, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]

PUNCH_ATTACK_MS = 2.0
PUNCH_THRESHOLD_DB = -12.0  # until the song's loudness has been measured
# The threshold follows the music: this far from its running loudness, so
# the same setting works for loud and quiet songs alike.
PUNCH_THRESHOLD_FROM_LOUDNESS_DB = -5.0
PUNCH_THRESHOLD_TIME_S = 2.0
PUNCH_MAX_RATIO_ADD = 3.0  # ratio 1:1 .. 4:1
PUNCH_RELEASE_MS = 80.0
# The three compressor stages (Vocal Normalize, Punch, Compressor) share one
# design. Each one only *listens* to part of the spectrum (its sidechain is
# filtered), so the EQ's big bass boost can't trigger it and duck the whole
# mix; makeup gain is a separate volume stage that follows the measured
# average reduction, so turning a stage up doesn't make things quieter.
#   key: (attack ms, release ms, detector, sidechain high-pass Hz, low-pass Hz)
STAGES = {
    # Vocal Normalize: listens to the voice range and evens it out slowly.
    "vocal": (10.0, 300.0, "rms", 300, 4000),
    # Punch: slow attack lets the start of each hit through, fast release.
    "punch": (PUNCH_ATTACK_MS, PUNCH_RELEASE_MS, "peak", 150, None),
    # Compressor: glue for the whole mix, deaf to the boosted bass.
    "compressor": (25.0, 150.0, "rms", 150, None),
}
VOCAL_MAX = 100
# Punch is an *upward* expander: hits louder than the threshold are made
# louder still (by the ratio), so drums jump out instead of the rest being
# squashed. Its makeup is then negative, keeping the overall level.
EXPANDER_ELEMENT = "lsp-plug-in-plugins-lv2-expander-stereo"
STAGE_ELEMENTS = {"punch": EXPANDER_ELEMENT}

_RMS_RE = re.compile(r"rms=\(GValueArray\)< ?([^>]*)>")


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _pactl(*args):
    return _run(["pactl", *args])


def _make_audio_threads_realtime():
    """Run the capture/DSP/playback threads at real-time priority. Best effort:
    without it the equalizer still works, it just stutters more under load."""
    try:
        import resource  # Unix only

        _soft, hard = resource.getrlimit(resource.RLIMIT_RTTIME)
        if hard == resource.RLIM_INFINITY or hard > RT_TIME_LIMIT_US:
            resource.setrlimit(
                resource.RLIMIT_RTTIME, (RT_TIME_LIMIT_US, RT_TIME_LIMIT_US)
            )
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        for tid in os.listdir("/proc/self/task"):
            with open(f"/proc/self/task/{tid}/comm") as comm:
                name = comm.read().strip()
            # libpulse's I/O loops and GStreamer's streaming threads
            if name != "threaded-ml" and not name.endswith(":src"):
                continue
            bus.call_sync(
                "org.freedesktop.RealtimeKit1",
                "/org/freedesktop/RealtimeKit1",
                "org.freedesktop.RealtimeKit1",
                "MakeThreadRealtime",
                GLib.Variant("(tu)", (int(tid), RT_PRIORITY)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
    except (ImportError, OSError, ValueError, GLib.Error) as exc:
        print(f"MetalEQ: no real-time audio priority: {exc}", file=sys.stderr)


def _db_to_linear(db_value):
    return 10 ** (float(db_value) / 20.0)


def vocal_settings(percent):
    """(threshold dB, ratio, starting makeup dB) for Vocal Normalize 0-100 %."""
    amount = max(0.0, min(1.0, float(percent) / VOCAL_MAX))
    threshold = -14.0 - 14.0 * amount  # -14 .. -28 dB
    ratio = 1.5 + 2.5 * amount  # 1.5:1 .. 4:1
    makeup = max(0.0, -16.0 - threshold) * (1.0 - 1.0 / ratio)
    return threshold, ratio, makeup


def punch_settings(percent):
    """(threshold dB, ratio, starting makeup dB) for a Punch amount of 0-100 %.
    Upward expansion: ratio > 1 raises what's above the threshold."""
    amount = max(0.0, min(1.0, float(percent) / PUNCH_MAX))
    threshold = PUNCH_THRESHOLD_DB
    ratio = 1.0 + PUNCH_MAX_RATIO_ADD * amount
    return threshold, ratio, 0.0


def compressor_settings(percent):
    """(threshold dB, ratio, starting makeup dB) for a Compressor amount of
    0-100 %. The makeup is only a first guess: update_auto_makeup() then
    tracks what the compressor really takes off."""
    amount = max(0.0, min(1.0, float(percent) / COMPRESSOR_MAX))
    threshold = -6.0 - 18.0 * amount  # -6 .. -24 dB
    ratio = 1.5 + 2.5 * amount  # 1.5:1 .. 4:1
    # Makeup = the reduction a typical loud master (~-12 dBFS RMS) gets.
    makeup = max(0.0, -12.0 - threshold) * (1.0 - 1.0 / ratio)
    return threshold, ratio, makeup


class AudioEngineError(RuntimeError):
    pass


class AudioEngine:
    def __init__(self):
        self.pipeline = None
        self.eq = None
        self.preamp = None
        for key in STAGES:
            setattr(self, key, None)
            setattr(self, f"{key}_makeup", None)
        self.low_cut = None
        self.width_pan = None
        self.width_gain = None
        self.gain = None
        self.spectrum = None
        self.compressor = None
        self.punch = None
        self.vib_amount = None
        self.limiter = None
        self._maximizer_db = 0.0
        self._limiter_db = 0.0
        self._vibrance_percent = 0
        self._gain_db = 0.0
        self._percent = {key: 0 for key in STAGES}
        # Auto makeup per stage: average reduction (dB), None = not yet measured.
        self._avg_reduction_db = {key: None for key in STAGES}
        self._stage_in_power = {}
        self._punch_loudness_db = None
        self._punch_threshold_db = PUNCH_THRESHOLD_DB
        self._spectrum_enabled = True
        self._spectrum_ranges = None
        self._module_id = None
        self._previous_default_sink = None
        self._moved_stream_indices = []
        self.running = False

    # ---------------------------------------------------------------- devices
    @staticmethod
    def list_output_sinks():
        """Return [(name, description)] for real (non-virtual) output sinks."""
        result = _pactl("-f", "json", "list", "sinks")
        if result.returncode != 0:
            return []
        try:
            sinks = json.loads(result.stdout)
        except json.JSONDecodeError:
            return []
        out = []
        for sink in sinks:
            name = sink.get("name", "")
            if name == NULL_SINK_NAME:
                continue
            out.append((name, sink.get("description", name)))
        return out

    @staticmethod
    def get_system_default_sink():
        result = _pactl("get-default-sink")
        name = result.stdout.strip()
        if result.returncode != 0 or not name or name == NULL_SINK_NAME:
            return None
        return name

    @staticmethod
    def recover_stale_state():
        """Clean up after a previous run that didn't exit cleanly: remove
        any orphaned virtual sink, and if the system default sink is still
        pointed at it, fall back to a real output device."""
        AudioEngine._cleanup_stale_null_sink()
        result = _pactl("get-default-sink")
        current = result.stdout.strip()
        if result.returncode == 0 and (not current or current == NULL_SINK_NAME):
            sinks = AudioEngine.list_output_sinks()
            if sinks:
                _pactl("set-default-sink", sinks[0][0])

    @staticmethod
    def _cleanup_stale_null_sink():
        """Unload any leftover null sink module from a previous crashed run."""
        result = _pactl("list", "modules", "short")
        if result.returncode != 0:
            return
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            index, name, argument = parts[0], parts[1], parts[2]
            if name == "module-null-sink" and NULL_SINK_NAME in argument:
                _pactl("unload-module", index)

    # ---------------------------------------------------------------- engine
    def processing_chain(self):
        """GStreamer description of all processing, from float stereo in to
        the spectrum analyzer out. start() wraps it in capture and playback;
        tests can wrap it in a file source and a meter instead."""
        return (
            # Float stereo from here on: nothing clips until the final
            # conversion to the output device's format.
            f"audio/x-raw,format=F32LE,channels=2,rate={PROCESS_RATE} "
            "! audiocheblimit name=low_cut mode=high-pass type=1 poles=4 "
            "ripple=0 cutoff=0 "
            "! equalizer-nbands name=eq num-bands=10 "
            "! volume name=preamp "
            + "".join(
                f"! level name={key}_in interval={LEVEL_INTERVAL_NS} post-messages=false "
                f"! {STAGE_ELEMENTS.get(key, COMPRESSOR_ELEMENT)} name={key} enabled=false "
                f"! level name={key}_out interval={LEVEL_INTERVAL_NS} post-messages=false "
                f"! volume name={key}_makeup volume=1.0 "
                for key in STAGES
                if self.has_dynamics()
            )
            # Vibrance: dry path and an excited copy of the highs, mixed.
            + "! tee name=vib_split "
            "vib_split. ! queue ! vib_mix. "
            "vib_split. ! queue "
            f"! audiocheblimit mode=high-pass type=1 poles=4 ripple=0 cutoff={VIBRANCE_BAND_HZ[0]} "
            f"! audiocheblimit mode=low-pass type=1 poles=4 ripple=0 cutoff={VIBRANCE_BAND_HZ[1]} "
            f"! audioresample ! audio/x-raw,rate={VIBRANCE_OVERSAMPLE_RATE} "
            f"! volume volume={VIBRANCE_DRIVE} "
            "! audiodynamic mode=compressor characteristics=soft-knee "
            "threshold=0.05 ratio=0.2 "
            # Nothing above 20 kHz may survive the trip back down.
            "! audiocheblimit mode=low-pass type=1 poles=8 ripple=0 cutoff=19000 "
            f"! audioresample ! audio/x-raw,rate={PROCESS_RATE} "
            f"! audiocheblimit mode=high-pass type=1 poles=8 ripple=0 cutoff={VIBRANCE_OUT_HZ} "
            "! volume name=vib_amount volume=0 "
            "! vib_mix. "
            "audiomixer name=vib_mix ! audio/x-raw,format=F32LE,channels=2 "
            # Stereo width: L/R -> mid/side, scale one of them, -> L/R.
            + "! audioconvert name=ms_encode ! audio/x-raw,format=F32LE,channels=2 "
            "! audiopanorama name=width_pan method=simple panorama=0 "
            "! volume name=width_gain volume=1.0 "
            "! audioconvert name=ms_decode ! audio/x-raw,format=F32LE,channels=2 "
            "! volume name=gain volume=1.0 "
            + (
                f"! {LIMITER_ELEMENT} name=limiter enabled=false "
                if self.has_dynamics() else ""
            )
            + f"! spectrum name=spectrum bands={SPECTRUM_BANDS} "
            f"interval={SPECTRUM_INTERVAL_NS} threshold={SPECTRUM_FLOOR_DB} "
        ).strip()

    def bind_elements(self, pipeline):
        """Take over a pipeline built around processing_chain(): look up its
        elements and apply every remembered setting to them."""
        self.pipeline = pipeline
        for name in ("eq", "preamp", "low_cut", "width_pan", "width_gain",
                     "gain", "spectrum", "vib_amount", "limiter"):
            setattr(self, name, pipeline.get_by_name(name))
        for key in STAGES:
            setattr(self, key, pipeline.get_by_name(key))
            setattr(self, f"{key}_makeup", pipeline.get_by_name(f"{key}_makeup"))
            for side in ("in", "out"):
                meter = pipeline.get_by_name(f"{key}_{side}")
                setattr(self, f"_{key}_{side}_meter", meter)
        # Before PLAYING, so the limiter guards the very first buffer.
        for key in STAGES:
            self._apply_stage(key)
        self._apply_limiter()
        self.set_vibrance(self._vibrance_percent)
        self.spectrum.set_property("post-messages", self._spectrum_enabled)
        self._spectrum_ranges = None
        Gst.util_set_object_arg(
            pipeline.get_by_name("ms_encode"), "mix-matrix", MS_ENCODE_MATRIX
        )
        Gst.util_set_object_arg(
            pipeline.get_by_name("ms_decode"), "mix-matrix", MS_DECODE_MATRIX
        )
        for i, freq in enumerate(BAND_FREQS):
            band = self.eq.get_child_by_index(i)
            band.set_property("freq", float(freq))
            band.set_property("bandwidth", float(freq) / BAND_Q_DEFAULT)

    def start(self, output_sink_name, route_existing_streams=True):
        if self.running:
            return

        self._cleanup_stale_null_sink()

        result = _pactl(
            "load-module",
            "module-null-sink",
            f"sink_name={NULL_SINK_NAME}",
            f"sink_properties=device.description={NULL_SINK_DESC}",
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise AudioEngineError(
                f"Failed to create virtual sink: {result.stderr.strip()}"
            )
        self._module_id = result.stdout.strip()

        pipeline_desc = (
            f'pulsesrc device="{NULL_SINK_NAME}.monitor" '
            f'stream-properties="props,node.group=(string){NODE_GROUP}" '
            "! audioconvert ! audioresample ! "
            + self.processing_chain()
            + " ! audioconvert "
            f'! pulsesink name=outsink device="{output_sink_name}"'
        )
        try:
            pipeline = Gst.parse_launch(pipeline_desc)
        except Exception as exc:
            self._teardown_null_sink()
            raise AudioEngineError(f"Failed to build pipeline: {exc}") from exc
        self.bind_elements(pipeline)

        outsink = self.pipeline.get_by_name("outsink")
        outsink.set_property(
            "stream-properties",
            Gst.Structure.new_from_string(
                f"props,application.name={OUTPUT_STREAM_TAG},"
                f"node.group=(string){NODE_GROUP}"
            ),
        )
        if "PipeWire" in _pactl("info").stdout:
            # Both streams share one clock there (NODE_GROUP), so there is no
            # drift to correct. The default ("skew") reacts to timing jitter by
            # jumping playback 20 ms back and forth, an audible skip even on an
            # idle machine.
            Gst.util_set_object_arg(outsink, "slave-method", "none")

        state_ret = self.pipeline.set_state(Gst.State.PLAYING)
        if state_ret == Gst.StateChangeReturn.FAILURE:
            self.pipeline.set_state(Gst.State.NULL)
            self._teardown_null_sink()
            self._drop_elements()
            raise AudioEngineError("GStreamer pipeline failed to start.")

        self.running = True

        if route_existing_streams:
            self._route_default_and_streams()

        self._pin_own_stream(output_sink_name)
        # Wait for PLAYING first: the capture ring buffer's thread is only
        # created on the way there.
        self.pipeline.get_state(2 * Gst.SECOND)
        _make_audio_threads_realtime()

    def _pin_own_stream(self, output_sink_name):
        """Find our own tagged output stream and force it onto the real
        device, correcting it if it bound to the wrong (default) sink."""
        for _attempt in range(10):
            result = _pactl("-f", "json", "list", "sink-inputs")
            if result.returncode == 0:
                try:
                    items = json.loads(result.stdout)
                except json.JSONDecodeError:
                    items = []
                for item in items:
                    props = item.get("properties", {})
                    if props.get("application.name") == OUTPUT_STREAM_TAG:
                        _pactl(
                            "move-sink-input", str(item["index"]), output_sink_name
                        )
                        return
            time.sleep(0.1)

    def _route_default_and_streams(self):
        current_default = _pactl("get-default-sink").stdout.strip()
        if current_default and current_default != NULL_SINK_NAME:
            self._previous_default_sink = current_default
        _pactl("set-default-sink", NULL_SINK_NAME)

        result = _pactl("-f", "json", "list", "sink-inputs")
        self._moved_stream_indices = []
        if result.returncode == 0:
            try:
                inputs = json.loads(result.stdout)
            except json.JSONDecodeError:
                inputs = []
            for item in inputs:
                index = item.get("index")
                if index is None:
                    continue
                if item.get("properties", {}).get("application.name") == OUTPUT_STREAM_TAG:
                    continue
                move = _pactl("move-sink-input", str(index), NULL_SINK_NAME)
                if move.returncode == 0:
                    self._moved_stream_indices.append(index)

    def stop(self):
        if not self.running:
            return

        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.NULL)

        if self._previous_default_sink:
            _pactl("set-default-sink", self._previous_default_sink)
            result = _pactl("-f", "json", "list", "sink-inputs")
            if result.returncode == 0:
                try:
                    inputs = json.loads(result.stdout)
                except json.JSONDecodeError:
                    inputs = []
                for item in inputs:
                    if item.get("index") in self._moved_stream_indices:
                        _pactl(
                            "move-sink-input",
                            str(item["index"]),
                            self._previous_default_sink,
                        )

        self._teardown_null_sink()

        self._drop_elements()
        self._previous_default_sink = None
        self._moved_stream_indices = []
        self.running = False

    def _drop_elements(self):
        self.pipeline = None
        self.eq = None
        self.preamp = None
        for key in STAGES:
            setattr(self, key, None)
            setattr(self, f"{key}_makeup", None)
        self.low_cut = None
        self.width_pan = None
        self.width_gain = None
        self.gain = None
        self.spectrum = None
        self.compressor = None
        self.punch = None
        self.vib_amount = None
        self.limiter = None
        self._spectrum_ranges = None

    def _teardown_null_sink(self):
        if self._module_id:
            _pactl("unload-module", self._module_id)
            self._module_id = None

    # ----------------------------------------------------------------- bands
    def set_band(self, index, db_value):
        if self.eq is not None:
            self.eq.get_child_by_index(index).set_property("gain", float(db_value))

    def set_band_q(self, index, q_value):
        if self.eq is not None:
            q_value = max(BAND_Q_MIN, min(BAND_Q_MAX, float(q_value)))
            bandwidth = BAND_FREQS[index] / q_value
            self.eq.get_child_by_index(index).set_property("bandwidth", bandwidth)

    def set_preamp_db(self, db_value):
        if self.preamp is not None:
            linear = 10 ** (float(db_value) / 20.0)
            self.preamp.set_property("volume", linear)

    def set_vocal_normalization(self, level):
        """level: 0-100 %, 0 = off. See STAGES["vocal"]."""
        self._percent["vocal"] = max(0, min(VOCAL_MAX, int(level)))
        self._apply_stage("vocal")
        self._apply_limiter()

    def set_low_cut(self, hz):
        """hz below LOW_CUT_MIN_HZ turns the low cut off."""
        if self.low_cut is not None:
            hz = float(hz)
            cutoff = min(hz, LOW_CUT_MAX_HZ) if hz >= LOW_CUT_MIN_HZ else 0.0
            self.low_cut.set_property("cutoff", cutoff)

    def set_stereo_width(self, percent):
        """percent: 0 = mono, 100 = unchanged, 200 = twice the side signal.
        The mid/side signal runs as left = mid, right = side between the two
        matrices; audiopanorama can only attenuate one channel, so widening
        turns the mid down and makes the level back up with width_gain."""
        if self.width_pan is None:
            return
        width = max(WIDTH_MIN, min(WIDTH_MAX, float(percent))) / 100.0
        if width <= 1.0:
            self.width_pan.set_property("panorama", -(1.0 - width))  # side *= width
            self.width_gain.set_property("volume", 1.0)
        else:
            self.width_pan.set_property("panorama", 1.0 - 1.0 / width)  # mid /= width
            self.width_gain.set_property("volume", width)

    def set_gain_db(self, db_value):
        self._gain_db = max(GAIN_MIN_DB, min(GAIN_MAX_DB, float(db_value)))
        if self.gain is not None:
            self.gain.set_property("volume", _db_to_linear(self._gain_db))
        self._apply_limiter()

    def set_vibrance(self, percent):
        """0-100 %; see VIBRANCE_MAX. Remembered, so it can be set before start()."""
        self._vibrance_percent = max(0, min(VIBRANCE_MAX, int(percent)))
        if self.vib_amount is not None:
            self.vib_amount.set_property(
                "volume", VIBRANCE_MAX_MIX * self._vibrance_percent / VIBRANCE_MAX
            )

    @staticmethod
    def has_dynamics():
        """True if the LSP compressor, expander and limiter are installed."""
        return all(
            Gst.ElementFactory.find(name) is not None
            for name in (COMPRESSOR_ELEMENT, EXPANDER_ELEMENT, LIMITER_ELEMENT)
        )

    def set_dynamics(self, compressor_percent, maximizer_db, limiter_db=0.0, punch_percent=0):
        """See COMPRESSOR_MAX / MAXIMIZER_MAX_DB / LIMITER_MAX_DB / PUNCH_MAX.
        Remembered, so it can be set before start()."""
        self._percent["compressor"] = max(0, min(COMPRESSOR_MAX, int(compressor_percent)))
        self._percent["punch"] = max(0, min(PUNCH_MAX, int(punch_percent)))
        self._maximizer_db = max(0.0, min(MAXIMIZER_MAX_DB, float(maximizer_db)))
        self._limiter_db = max(0.0, min(LIMITER_MAX_DB, float(limiter_db)))
        self._apply_stage("compressor")
        self._apply_stage("punch")
        self._apply_limiter()

    def _apply_stage(self, key):
        element = getattr(self, key, None)
        makeup_volume = getattr(self, f"{key}_makeup", None)
        if element is None:
            return
        percent = self._percent[key]
        settings = {"vocal": vocal_settings, "punch": punch_settings,
                    "compressor": compressor_settings}[key]
        threshold, ratio, makeup = settings(percent)
        if key == "punch":
            threshold = self._punch_threshold_db
        attack_ms, release_ms, detector, hpf_hz, lpf_hz = STAGES[key]
        if self._avg_reduction_db[key] is None:
            # Start the running average from the estimate, not from 0: the
            # first measurement comes before the compressor has done anything.
            if percent > 0 and makeup != 0.0:
                self._avg_reduction_db[key] = makeup
        else:
            makeup = self._avg_reduction_db[key]
        element.set_property("al", _db_to_linear(threshold))
        if element.find_property("cr") is not None:
            element.set_property("cr", ratio)
        else:  # expander
            element.set_property("er", ratio)
            Gst.util_set_object_arg(element, "em", "Up")
        element.set_property("at", attack_ms)
        element.set_property("rt", release_ms)
        Gst.util_set_object_arg(element, "scm", detector)
        element.set_property("scr", 5.0 if detector == "peak" else 10.0)
        # Sidechain filters: 2 = 24 dB/octave, 0 = off.
        Gst.util_set_object_arg(element, "shpm", "2" if hpf_hz else "0")
        if hpf_hz:
            element.set_property("shpf", float(hpf_hz))
        Gst.util_set_object_arg(element, "slpm", "2" if lpf_hz else "0")
        if lpf_hz:
            element.set_property("slpf", float(lpf_hz))
        element.set_property("mk", 1.0)  # makeup is the separate volume stage
        element.set_property("enabled", percent > 0)
        for side in ("in", "out"):
            meter = getattr(self, f"_{key}_{side}_meter", None)
            if meter is not None:
                meter.set_property("post-messages", percent > 0)
        if makeup_volume is not None:
            makeup_volume.set_property(
                "volume",
                _db_to_linear(max(-AUTO_MAKEUP_MAX_DB, min(AUTO_MAKEUP_MAX_DB, makeup)))
                if percent > 0 else 1.0,
            )

    def _apply_limiter(self):
        """Ceiling from Limiter (or the -1 dB safety ceiling), Maximizer drive,
        and on whenever anything upstream can add level."""
        if self.limiter is None:
            return
        lim = self.limiter
        ceiling = _db_to_linear(
            -self._limiter_db if self._limiter_db > 0 else LIMITER_CEILING_DB
        )
        lim.set_property("g-in", _db_to_linear(self._maximizer_db))
        lim.set_property("th", ceiling)
        lim.set_property("rt", LIMITER_RELEASE_MS)
        lim.set_property("alr", False)
        # Only the controls that ask for it switch the limiter on: switching
        # it on for Punch/Compressor too made each of them sound quieter.
        lim.set_property("enabled", (
            self._maximizer_db > 0
            or self._limiter_db > 0
            or self._gain_db > 0
        ))

    def _on_stage_level(self, meter_name, text):
        """Auto makeup: each stage's makeup volume follows (loudness going in)
        - (loudness coming out of the compressor), averaged over a few
        seconds, so a stage changes the *shape* of the sound, not its volume."""
        key, _, side = meter_name.rpartition("_")
        if key not in STAGES or side not in ("in", "out"):
            return
        match = _RMS_RE.search(text)
        values = [float(v) for v in match.group(1).split(",")] if match else []
        powers = [10.0 ** (v / 10.0) for v in values if math.isfinite(v)]
        if not powers:
            return
        power = sum(powers) / len(powers)
        if side == "in":
            self._stage_in_power[key] = power
            if key == "punch" and self._percent[key] > 0:
                self._follow_punch_threshold(power)
            return
        in_power = self._stage_in_power.pop(key, None)
        makeup_volume = getattr(self, f"{key}_makeup", None)
        if (in_power is None or makeup_volume is None or self._percent[key] <= 0
                or in_power < _db_to_linear(2 * AUTO_MAKEUP_SILENCE_DB) or power <= 0):
            return  # silence: keep the last makeup
        loss = 10.0 * math.log10(in_power / power)
        if not math.isfinite(loss):
            return
        avg = self._avg_reduction_db[key]
        step = min(1.0, (LEVEL_INTERVAL_NS / 1e9) / AUTO_MAKEUP_TIME_S)
        avg = loss if avg is None else avg + (loss - avg) * step
        self._avg_reduction_db[key] = avg
        makeup_volume.set_property(
            "volume", _db_to_linear(max(-AUTO_MAKEUP_MAX_DB, min(AUTO_MAKEUP_MAX_DB, avg))))

    def _follow_punch_threshold(self, power):
        if power < _db_to_linear(2 * AUTO_MAKEUP_SILENCE_DB):
            return
        db = 10.0 * math.log10(power)
        avg = self._punch_loudness_db
        step = min(1.0, (LEVEL_INTERVAL_NS / 1e9) / PUNCH_THRESHOLD_TIME_S)
        avg = db if avg is None else avg + (db - avg) * step
        self._punch_loudness_db = avg
        threshold = min(0.0, avg + PUNCH_THRESHOLD_FROM_LOUDNESS_DB)
        # Rewritten only on a real change: each write nudges LSP's state.
        if self.punch is not None and abs(threshold - self._punch_threshold_db) >= 1.0:
            self._punch_threshold_db = threshold
            self.punch.set_property("al", _db_to_linear(threshold))

    def update_auto_makeup(self, dt):
        """Kept for callers; auto makeup now runs from poll()'s level reports."""

    def set_spectrum_enabled(self, enabled):
        """Turn the analyzer's messages off while nobody is looking."""
        self._spectrum_enabled = bool(enabled)
        if self.spectrum is not None:
            self.spectrum.set_property("post-messages", self._spectrum_enabled)

    def poll(self):
        """Drain the GStreamer bus. Returns (error, spectrum): error is a
        string or None; spectrum is None or SPECTRUM_DISPLAY_BINS dB values
        (log-spaced from SPECTRUM_MIN_HZ to SPECTRUM_MAX_HZ) from the most
        recent analyzer report."""
        if self.pipeline is None:
            return None, None
        bus = self.pipeline.get_bus()
        error = None
        spectrum_text = None
        while True:
            msg = bus.pop()
            if msg is None:
                break
            if msg.type == Gst.MessageType.ERROR and error is None:
                err, _debug = msg.parse_error()
                error = str(err)
            elif msg.type == Gst.MessageType.ELEMENT:
                structure = msg.get_structure()
                if structure is None:
                    continue
                if structure.get_name() == "spectrum":
                    spectrum_text = structure.to_string()
                elif structure.get_name() == "level":
                    self._on_stage_level(msg.src.get_name(), structure.to_string())
        spectrum = self._fold_spectrum(spectrum_text) if spectrum_text else None
        return error, spectrum

    def _fold_spectrum(self, text):
        # PyGObject can't read the GstValueList "magnitude" field directly
        # without gst-python, so take it from the serialized structure.
        start = text.find("magnitude=(float){")
        if start < 0:
            return None
        start += len("magnitude=(float){")
        end = text.find("}", start)
        try:
            mags = [float(v) for v in text[start:end].split(",")]
        except ValueError:
            return None
        ranges = self._spectrum_bin_ranges(len(mags))
        if ranges is None:
            return None
        return [max(mags[lo:hi]) for lo, hi in ranges]

    def _spectrum_bin_ranges(self, n_bins):
        """[(lo, hi)] slices of the analyzer's linear bins for each
        log-spaced display bin. Computed once per pipeline."""
        if self._spectrum_ranges is not None and self._spectrum_ranges[0] == n_bins:
            return self._spectrum_ranges[1]
        caps = self.spectrum.get_static_pad("sink").get_current_caps()
        if caps is None:
            return None
        ok, rate = caps.get_structure(0).get_int("rate")
        if not ok or rate <= 0:
            return None
        # Bin i is centred on ((rate / 2) * i + rate / 4) / n_bins Hz.
        hz_per_bin = (rate / 2.0) / n_bins
        offset = (rate / 4.0) / n_bins
        ratio = SPECTRUM_MAX_HZ / SPECTRUM_MIN_HZ
        ranges = []
        for k in range(SPECTRUM_DISPLAY_BINS):
            f_lo = SPECTRUM_MIN_HZ * ratio ** (k / SPECTRUM_DISPLAY_BINS)
            f_hi = SPECTRUM_MIN_HZ * ratio ** ((k + 1) / SPECTRUM_DISPLAY_BINS)
            lo = max(0, int(-(-(f_lo - offset) // hz_per_bin)))  # ceil
            hi = min(n_bins, int(-(-(f_hi - offset) // hz_per_bin)))
            if hi <= lo:  # no bin centre falls inside: use the nearest bin
                centre = (f_lo * f_hi) ** 0.5
                lo = max(0, min(n_bins - 1, round((centre - offset) / hz_per_bin)))
                hi = lo + 1
            ranges.append((lo, hi))
        self._spectrum_ranges = (n_bins, ranges)
        return ranges
