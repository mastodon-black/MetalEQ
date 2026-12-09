"""Persistence for user-defined EQ presets."""
import json
from pathlib import Path

from .audio_engine import (
    BAND_Q_DEFAULT,
    GAIN_MAX_DB,
    GAIN_MIN_DB,
    LOW_CUT_MAX_HZ,
    LOW_CUT_MIN_HZ,
    COMPRESSOR_MAX,
    LIMITER_MAX_DB,
    MAXIMIZER_MAX_DB,
    PUNCH_MAX,
    VIBRANCE_MAX,
    WIDTH_MAX,
    WIDTH_MIN,
)

CONFIG_DIR = Path.home() / ".config" / "linux-equalizer"
PRESETS_FILE = CONFIG_DIR / "presets.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"

FLAT = [0.0] * 10
DEFAULT_PRESET_FALLBACK = "Metal"

# Hand-tuned presets that ship with the app (shown alongside Flat and any
# user presets, but not user-deletable; saving under the same name stores an
# override). Band order: 32, 64, 125, 250, 500, 1k, 2k, 4k, 8k, 16k Hz.
#
# The presets after Metal are gain-staged: "preamp" is minus the largest
# boost of the curve as actually measured through the engine (neighbouring
# bands add up), so a track mastered up to full scale doesn't clip. "fx" uses
# the output stage (keys as in FX_DEFAULTS below); "vocal_norm" and
# "bass_boost" are the Vocal Normalize and Bass Boost %.
BUILTIN_PRESETS = {
    # Modern metal, tuned by ear: deep sub and air boosted, the boxy
    # 250-500 Hz range scooped, levelled vocals, compressed and maximized for
    # a loud, dense wall of sound (the limiter keeps it from clipping).
    "Metal": {
        "bands": [7.8, 2.8, -1.8, -5.2, -7.3, -2.7, -0.1, 2.8, 4.0, 9.0],
        "preamp": 1.9,
        "bass_boost": 26,
        "vocal_norm": 76,
        "fx": {
            "low_cut": 40, "width": 122, "gain": 0.1, "compressor": 46,
            "maximizer": 4.1, "limiter": 0.0, "punch": 34, "vibrance": 24,
        },
    },
    # Doom / sludge / stoner: big, warm low end, smooth (not fizzy) top.
    "Doom & Sludge": {
        "bands": [4.0, 4.5, 3.0, 1.0, -0.5, -1.0, -0.5, 0.0, 0.5, 1.0],
        "preamp": -4.5,
        "fx": {"low_cut": 20, "width": 110},
    },
    # Black metal: lo-fi, thin and harsh recordings get body (125-250 Hz),
    # the 4 kHz fizz tamed, and a wider, more atmospheric image.
    "Black Metal": {
        "bands": [1.5, 3.0, 3.0, 2.0, 0.5, 0.0, -0.5, -2.0, 0.0, 1.5],
        "preamp": -4.0,
        "fx": {"width": 120},
    },
    # Rock: a gentle version of the metal curve, mids left alone.
    "Rock": {
        "bands": [2.5, 2.5, 1.0, -0.5, -1.0, 0.0, 1.0, 2.0, 2.5, 2.0],
        "preamp": -3.5,
        "fx": {"punch": 20},
    },
}

# Name -> bands, for the preset list.
BUILTIN_EXTRA_PRESETS = {name: p["bands"] for name, p in BUILTIN_PRESETS.items()}


def builtin_levels(name):
    """(bass_boost, vocal_norm, preamp dB) of a built-in preset."""
    preset = BUILTIN_PRESETS.get(name, {})
    return (
        int(preset.get("bass_boost", 0)),
        int(preset.get("vocal_norm", 0)),
        float(preset.get("preamp", 0.0)),
    )


# Output-stage settings stored with every preset: low cut (Hz, 0 = off),
# stereo width (%, 100 = unchanged), output gain (dB), compressor (%, 0 = off)
# maximizer (dB, 0 = off), limiter (dB below full scale, 0 = off), punch and
# vibrance (%, 0 = off). The defaults leave the sound untouched.
FX_DEFAULTS = {
    "low_cut": 0, "width": 100, "gain": 0.0,
    "compressor": 0, "maximizer": 0.0, "limiter": 0.0,
    "punch": 0, "vibrance": 0,
}

def clean_fx(value):
    """FX_DEFAULTS with any valid values from the dict `value` (missing or
    malformed fields fall back to their defaults)."""
    fx = dict(FX_DEFAULTS)
    if not isinstance(value, dict):
        return fx
    try:
        low_cut = int(value.get("low_cut", 0))
        fx["low_cut"] = min(LOW_CUT_MAX_HZ, low_cut) if low_cut >= LOW_CUT_MIN_HZ else 0
    except (TypeError, ValueError):
        pass
    try:
        fx["width"] = max(WIDTH_MIN, min(WIDTH_MAX, int(value.get("width", 100))))
    except (TypeError, ValueError):
        pass
    try:
        fx["gain"] = max(GAIN_MIN_DB, min(GAIN_MAX_DB, float(value.get("gain", 0.0))))
    except (TypeError, ValueError):
        pass
    try:
        fx["compressor"] = max(0, min(COMPRESSOR_MAX, int(value.get("compressor", 0))))
    except (TypeError, ValueError):
        pass
    try:
        fx["maximizer"] = max(0.0, min(MAXIMIZER_MAX_DB, float(value.get("maximizer", 0.0))))
    except (TypeError, ValueError):
        pass
    try:
        fx["limiter"] = max(0.0, min(LIMITER_MAX_DB, float(value.get("limiter", 0.0))))
    except (TypeError, ValueError):
        pass
    for key, top in (("punch", PUNCH_MAX), ("vibrance", VIBRANCE_MAX)):
        try:
            fx[key] = max(0, min(top, int(value.get(key, 0))))
        except (TypeError, ValueError):
            pass
    return fx


def builtin_fx(name):
    return clean_fx(BUILTIN_PRESETS.get(name, {}).get("fx", {}))


def load_custom_presets():
    """Return {name: {"bands": [...10 floats...], "q": [...10 floats...],
    "bass_boost": 0-100, "vocal_norm": 0-100, "preamp": dB float,
    "fx": {"low_cut": Hz, "width": %, "gain": dB}}. Presets
    saved before a field existed are read back with it defaulting to its
    neutral value (0, or BAND_Q_DEFAULT for Q)."""
    if not PRESETS_FILE.exists():
        return {}
    try:
        with open(PRESETS_FILE, "r") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {}
    result = {}
    for name, value in data.items():
        if isinstance(value, list) and len(value) == 10:
            result[name] = {
                "bands": value,
                "q": [BAND_Q_DEFAULT] * 10,
                "bass_boost": 0,
                "vocal_norm": 0,
                "preamp": 0.0,
                "fx": clean_fx(None),
            }
        elif isinstance(value, dict) and isinstance(value.get("bands"), list) and len(value["bands"]) == 10:
            q = value.get("q")
            if not (isinstance(q, list) and len(q) == 10):
                q = [BAND_Q_DEFAULT] * 10
            result[name] = {
                "bands": value["bands"],
                "q": [float(x) for x in q],
                "bass_boost": max(0, min(100, int(value.get("bass_boost", 0)))),
                "vocal_norm": max(0, min(100, int(value.get("vocal_norm", 0)))),
                "preamp": float(value.get("preamp", 0.0)),
                "fx": clean_fx(value.get("fx")),
            }
    return result


def save_custom_presets(presets):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(PRESETS_FILE, "w") as fh:
        json.dump(presets, fh, indent=2)


def add_preset(name, bands, bass_boost=0, vocal_norm=0, preamp=0.0, q=None, fx=None):
    presets = load_custom_presets()
    presets[name] = {
        "bands": list(bands),
        "q": list(q) if q is not None else [BAND_Q_DEFAULT] * 10,
        "bass_boost": max(0, min(100, int(bass_boost))),
        "vocal_norm": max(0, min(100, int(vocal_norm))),
        "preamp": float(preamp),
        "fx": clean_fx(fx),
    }
    save_custom_presets(presets)
    return presets


def delete_preset(name):
    presets = load_custom_presets()
    presets.pop(name, None)
    save_custom_presets(presets)
    return presets


def load_settings():
    if not SETTINGS_FILE.exists():
        return {}
    try:
        with open(SETTINGS_FILE, "r") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {}


def save_settings(settings):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS_FILE, "w") as fh:
        json.dump(settings, fh, indent=2)


def get_default_preset():
    return load_settings().get("default_preset", DEFAULT_PRESET_FALLBACK)


def set_default_preset(name):
    settings = load_settings()
    settings["default_preset"] = name
    save_settings(settings)


def get_engine_enabled():
    return bool(load_settings().get("engine_enabled", False))


def set_engine_enabled(enabled):
    settings = load_settings()
    settings["engine_enabled"] = bool(enabled)
    save_settings(settings)
