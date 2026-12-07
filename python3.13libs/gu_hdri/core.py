"""HDRI library layout + read-only access. No DCC / Qt / numpy imports.

Layout (one root holds many libraries):

    <root>/<Library>/full/<name>.exr      original
    <root>/<Library>/low/<name>.exr       small version, used by default
    <root>/<Library>/thumb/<name>.jpg     preview image
    <root>/<Library>/hdri_library.json    metadata (written by gu_hdri.build)

Folders that don't follow this are ignored. The browser never writes
here; run `hython -m gu_hdri.build <root>` to fill in low/thumb/metadata.
"""

import json
import os
import sys

FULL, LOW, THUMB = "full", "low", "thumb"
META_FILE = "hdri_library.json"
META_VERSION = 1
IMAGE_EXTS = (".exr", ".hdr")
THUMB_EXTS = (".jpg", ".jpeg", ".png")

# metadata fields shown by UIs: key, label, unit, format
FIELDS = (
    ("cct", "Temperature", "K", "{:.0f}"),
    ("dynamic_range", "Dynamic Range", "EV", "{:.1f}"),
    ("ev_mean", "Mean", "EV", "{:+.1f}"),
    ("ev_peak", "Peak", "EV", "{:+.1f}"),
    ("sun_ratio", "Key Light", "%", "{:.0f}"),
    ("width", "Width", "px", "{:d}"),
)


def norm_path(path):
    return os.path.normpath(os.path.abspath(path)).replace("\\", "/")


def _files_by_stem(folder, exts):
    """{stem: path} for files in folder with one of exts (first match wins)."""
    out = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for fn in names:
        stem, ext = os.path.splitext(fn)
        if ext.lower() in exts and stem not in out:
            out[stem] = folder + "/" + fn
    return out


# ---------------------------------------------------------------- metadata file

def meta_path(lib_dir):
    return lib_dir + "/" + META_FILE


def load_meta(lib_dir):
    try:
        with open(meta_path(lib_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("version") == META_VERSION:
            return data.get("items", {})
    except (OSError, ValueError):
        pass
    return {}


def save_meta(lib_dir, items):
    path = meta_path(lib_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": META_VERSION, "items": items}, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ---------------------------------------------------------------- items

class Item(object):
    __slots__ = ("name", "library", "lib_dir", "full", "low", "thumb", "meta")

    def __init__(self, name, library, lib_dir):
        self.name = name
        self.library = library
        self.lib_dir = lib_dir
        self.full = None
        self.low = None
        self.thumb = None
        self.meta = None

    def path(self, use_full=False):
        """File to hand to the renderer: low by default, full when asked (falls back to what exists)."""
        if use_full:
            return self.full or self.low
        return self.low or self.full

    def get(self, key, default=None):
        if self.meta is None:
            return default
        value = self.meta.get(key)
        return default if value is None else value


def is_library(path):
    return os.path.isdir(path + "/" + FULL) or os.path.isdir(path + "/" + LOW)


def find_libraries(root):
    root = norm_path(root)
    if is_library(root):              # root itself is a single library
        return [root]
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [root + "/" + n for n in names if not n.startswith((".", "_")) and is_library(root + "/" + n)]


def load_library(lib_dir):
    """Items of one library: everything found in full/ or low/."""
    name = os.path.basename(lib_dir)
    full = _files_by_stem(lib_dir + "/" + FULL, IMAGE_EXTS)
    low = _files_by_stem(lib_dir + "/" + LOW, IMAGE_EXTS)
    thumb = _files_by_stem(lib_dir + "/" + THUMB, THUMB_EXTS)
    meta = load_meta(lib_dir)
    items = []
    for stem in sorted(set(full) | set(low), key=str.lower):
        item = Item(stem, name, lib_dir)
        item.full = full.get(stem)
        item.low = low.get(stem)
        item.thumb = thumb.get(stem)
        record = meta.get(stem)
        item.meta = record.get("meta") if record else None
        items.append(item)
    return items


def scan(roots):
    items = []
    for root in roots:
        for lib_dir in find_libraries(root):
            items += load_library(lib_dir)
    return items


# ---------------------------------------------------------------- user config

def config_dir():
    env = os.environ.get("GU_HDRI_CONFIG")
    if env:
        return env
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "gu_hdri")


class Config(object):
    """Per-user settings shared by every DCC: library roots, use_full."""

    def __init__(self, path=None):
        self.path = path or os.path.join(config_dir(), "config.json")
        self.data = {"roots": [], "use_full": False}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.data.update(json.load(f))
        except (OSError, ValueError):
            pass

    @property
    def roots(self):
        return list(self.data.get("roots", []))

    @roots.setter
    def roots(self, roots):
        self.data["roots"] = [norm_path(r) for r in roots if r]

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)
