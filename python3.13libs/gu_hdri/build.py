"""Fill in missing low / thumb / metadata for HDRI libraries.

    hython -m gu_hdri.build <root> [<root> ...] [--force-thumbs] [--force-meta] [--workers 4]

<root> may be the top folder holding libraries or one library folder.
Only missing or outdated parts are made; full/ is never touched.
Needs OpenImageIO + numpy + Pillow (ship with Houdini 22's Python).
"""

import argparse
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from . import core

ANALYSIS_WIDTH = 1024        # downsampled image used for stats + thumbnail
THUMB_WIDTH = 512
LOW_RATIO = 0.25             # low = full width / 4 ...
LOW_MIN, LOW_MAX = 512, 2048  # ... clamped to this range
LOW_COMPRESSION = "zip"
REC709_LUMA = (0.2126, 0.7152, 0.0722)


# ---------------------------------------------------------------- color

def _srgb_encode(x):
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(np.maximum(x, 0.0031308), 1 / 2.4) - 0.055)


def _aces_fit(x):
    # Narkowicz ACES filmic approximation
    return np.clip((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0)


def rgb_to_cct(rgb):
    """Linear Rec.709 RGB -> correlated color temperature (Kelvin), McCamy."""
    r, g, b = (float(c) for c in rgb)
    X = 0.4124 * r + 0.3576 * g + 0.1805 * b
    Y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    Z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    total = X + Y + Z
    if total <= 0:
        return None
    x, y = X / total, Y / total
    if abs(0.1858 - y) < 1e-6:
        return None
    n = (x - 0.3320) / (0.1858 - y)
    cct = 449.0 * n ** 3 + 3525.0 * n ** 2 + 6823.3 * n + 5520.33
    return float(min(max(cct, 1000.0), 40000.0))


# ---------------------------------------------------------------- image ops

def read_rgb(path):
    import OpenImageIO as oiio

    buf = oiio.ImageBuf(path)
    spec = buf.spec()
    if buf.has_error or spec.width == 0:
        raise IOError("cannot read {}: {}".format(path, buf.geterror()))
    rgb = oiio.ImageBufAlgo.channels(buf, (0, 1, 2) if spec.nchannels >= 3 else (0, 0, 0))
    return rgb


def _resize(rgb, width):
    import OpenImageIO as oiio

    spec = rgb.spec()
    height = max(1, int(round(width * spec.height / float(spec.width))))
    return oiio.ImageBufAlgo.resize(rgb, filtername="box", roi=oiio.ROI(0, width, 0, height, 0, 1, 0, 3))


def write_low(rgb, path):
    import OpenImageIO as oiio

    width = rgb.spec().width
    low_w = int(min(width, max(LOW_MIN, min(LOW_MAX, round(width * LOW_RATIO)))))
    low = _resize(rgb, low_w) if low_w < width else rgb
    low.specmod().attribute("compression", LOW_COMPRESSION)
    low.set_write_format(oiio.HALF)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.exr"
    if not low.write(tmp):
        raise IOError("cannot write {}: {}".format(path, low.geterror()))
    os.replace(tmp, path)


def analyze(rgb):
    """Metadata dict + downsampled float array (for the thumbnail)."""
    import OpenImageIO as oiio

    alg = oiio.ImageBufAlgo
    spec = rgb.spec()
    width, height = spec.width, spec.height

    # exact peak luminance at full res
    stats = alg.computePixelStats(alg.channel_sum(rgb, REC709_LUMA))
    peak = float(stats.max[0]) if stats is not None else float("nan")

    small = _resize(rgb, min(ANALYSIS_WIDTH, width))
    sspec = small.spec()
    arr = small.get_pixels(oiio.FLOAT).reshape(sspec.height, sspec.width, 3)
    arr = np.maximum(np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0), 0.0)
    lum = arr @ np.array(REC709_LUMA, dtype=np.float32)
    if not math.isfinite(peak) or peak <= 0:
        peak = float(lum.max())

    # solid-angle weights for lat-long maps
    aspect = width / float(height)
    latlong = abs(aspect - 2.0) < 0.05
    ah, aw = lum.shape
    if latlong:
        lat = (0.5 - (np.arange(ah) + 0.5) / ah) * math.pi
        weight = np.repeat(np.cos(lat)[:, None], aw, axis=1).astype(np.float32)
    else:
        weight = np.ones((ah, aw), np.float32)
    wsum = float(weight.sum())

    mean_rgb = (arr * weight[..., None]).reshape(-1, 3).sum(0) / wsum
    mean_lum = float((lum * weight).sum() / wsum)

    positive = lum[lum > 0]
    floor = max(float(np.percentile(positive, 1.0)) if positive.size else 0.0, 1e-8)

    # share of energy in the brightest 0.1% of the sphere (sun / key light)
    energy = (lum * weight).ravel()
    total_energy = float(energy.sum())
    k = max(1, int(energy.size * 0.001))
    top = np.partition(energy, energy.size - k)[-k:]

    meta = {
        "width": int(width),
        "height": int(height),
        "latlong": bool(latlong),
        "ev_mean": math.log2(mean_lum) if mean_lum > 0 else None,
        "ev_peak": math.log2(peak) if peak > 0 else None,
        "dynamic_range": math.log2(peak / floor) if peak > 0 else 0.0,
        "sun_ratio": float(top.sum() / total_energy * 100.0) if total_energy > 0 else 0.0,
        "cct": rgb_to_cct(mean_rgb),
        "mean_rgb": [float(c) for c in mean_rgb],
    }
    return meta, arr, weight


def write_thumb(arr, weight, path, width=THUMB_WIDTH):
    from PIL import Image

    lum = arr @ np.array(REC709_LUMA, dtype=np.float32)
    wsum = float(weight.sum())
    mean_lum = float((lum * weight).sum() / wsum)
    # auto exposure: log-average -> 0.18, dark pixels floored so black studio areas don't blow out the rest
    log_floor = max(mean_lum * 0.05, 1e-8)
    log_avg = math.exp(float((np.log(np.maximum(lum, log_floor)) * weight).sum() / wsum))
    ldr = _srgb_encode(_aces_fit(arr * (0.18 / max(log_avg, 1e-8))))
    img = Image.fromarray((np.clip(ldr, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
    h, w = lum.shape
    tw = min(width, w)
    img = img.resize((tw, max(1, int(round(tw * h / float(w))))), Image.LANCZOS)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    img.save(tmp, "JPEG", quality=90)
    os.replace(tmp, path)


# ---------------------------------------------------------------- build

def _source_stamp(path):
    st = os.stat(path)
    return {"file": os.path.basename(path), "size": st.st_size, "mtime": st.st_mtime}


def build_library(lib_dir, force_thumbs=False, force_meta=False, workers=4, log=print):
    lib_dir = core.norm_path(lib_dir)
    items = core.load_library(lib_dir)
    records = core.load_meta(lib_dir)
    lock = threading.Lock()
    name = os.path.basename(lib_dir)

    def job(item):
        src = item.full or item.low
        stamp = _source_stamp(src)
        record = records.get(item.name)
        need_low = item.low is None
        need_thumb = force_thumbs or item.thumb is None
        need_meta = force_meta or not record or record.get("source") != stamp
        if not (need_low or need_thumb or need_meta):
            return None
        t = time.time()
        rgb = read_rgb(src)
        done = []
        if need_low:
            write_low(rgb, "{}/{}/{}.exr".format(lib_dir, core.LOW, item.name))
            done.append("low")
        meta, arr, weight = analyze(rgb)
        if need_thumb:
            write_thumb(arr, weight, "{}/{}/{}.jpg".format(lib_dir, core.THUMB, item.name))
            done.append("thumb")
        if need_meta:
            with lock:
                records[item.name] = {"meta": meta, "source": stamp}
            done.append("meta")
        return "{:.1f}s {}".format(time.time() - t, "+".join(done))

    todo_count = [0]
    errors = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [(item, pool.submit(job, item)) for item in items]
        for i, (item, fut) in enumerate(futures, 1):
            try:
                result = fut.result()
            except Exception as exc:
                errors.append(item.name)
                log("  [{}/{}] {} ERROR {}".format(i, len(items), item.name, exc))
                continue
            if result:
                todo_count[0] += 1
                log("  [{}/{}] {} {}".format(i, len(items), item.name, result))

    # drop records of removed items
    live = {it.name for it in items}
    records = {k: v for k, v in records.items() if k in live}
    core.save_meta(lib_dir, records)
    log("{}: {} items, {} updated, {} errors".format(name, len(items), todo_count[0], len(errors)))
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gu_hdri.build", description=__doc__.split("\n")[1])
    parser.add_argument("roots", nargs="+")
    parser.add_argument("--force-thumbs", action="store_true", help="remake every thumbnail")
    parser.add_argument("--force-meta", action="store_true", help="recompute every metadata record")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)

    start = time.time()
    errors = []
    for root in args.roots:
        libs = core.find_libraries(root)
        if not libs:
            print("no libraries under {} (expects <lib>/full or <lib>/low)".format(root))
        for lib_dir in libs:
            print("== " + lib_dir)
            errors += build_library(lib_dir, args.force_thumbs, args.force_meta, args.workers)
    print("done in {:.0f}s, {} errors".format(time.time() - start, len(errors)))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
