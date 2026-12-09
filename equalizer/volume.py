"""System volume control through pactl: the output device's own volume, and
each playing app's stream volume (PulseAudio and PipeWire alike)."""
import json
import subprocess

from .audio_engine import OUTPUT_STREAM_TAG

VOLUME_MAX = 100  # percent


def _pactl_json(*args):
    result = subprocess.run(
        ["pactl", "-f", "json", *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return []
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return []


def _average_percent(volume):
    """pactl's {"front-left": {"value_percent": "45%", ...}, ...} -> 45."""
    values = []
    for channel in (volume or {}).values():
        try:
            values.append(int(str(channel.get("value_percent", "")).rstrip("%")))
        except ValueError:
            pass
    return round(sum(values) / len(values)) if values else 0


def get_device_volume(sink_name):
    """Volume (percent) of the output device `sink_name`, or None."""
    for sink in _pactl_json("list", "sinks"):
        if sink.get("name") == sink_name:
            return _average_percent(sink.get("volume"))
    return None


def list_app_streams():
    """[(stream index, app name, volume percent)] for everything playing,
    except MetalEQ's own output stream."""
    streams = []
    for item in _pactl_json("list", "sink-inputs"):
        props = item.get("properties", {})
        if props.get("application.name") == OUTPUT_STREAM_TAG:
            continue
        index = item.get("index")
        if index is None:
            continue
        name = (
            props.get("application.name")
            or props.get("media.name")
            or f"Stream {index}"
        )
        streams.append((index, name, _average_percent(item.get("volume"))))
    return streams


def _set(args):
    # Fire and forget: the GUI must not wait on pactl while a slider moves.
    subprocess.Popen(
        ["pactl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )


def set_device_volume(sink_name, percent):
    _set(["set-sink-volume", sink_name, f"{int(percent)}%"])


def set_app_volume(index, percent):
    _set(["set-sink-input-volume", str(index), f"{int(percent)}%"])
