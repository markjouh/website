#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow>=11.3", "pillow-heif>=0.18"]
# ///
"""Build the /photos/ gallery.

    uv run tools/photos.py                  add or update everything in photos-src/
    uv run tools/photos.py --remove SLUG    unpublish a photo
    uv run tools/photos.py --list           show the sets and their rows

Full-resolution exports go in photos-src/ (gitignored). Each one becomes a few
web-sized copies with all metadata stripped, plus an entry in photos/photos.json.
The copies are made in photos/img/ (also gitignored: a local workspace) and
uploaded to the Cloudflare R2 bucket behind photos.markjouh.com, which is
where the page loads them from. Nothing but text is committed to the repo.
The page is regenerated from photos.json, so photos-src/ can be emptied once
a photo is published.

photos.json has two parts, both meant to be edited by hand:

  "photos"  one entry per photo. "title", "alt" and "place" are yours; the
            rest is rewritten from the file whenever it is in photos-src/.

  "sets"    the arrangement, top of the page first. A set is a group of
            photos under one heading line: its "place", then the dates
            worked out from the photos in it. Each set also gets a
            number at the end of the tab bar. "rows" says which
            photos sit side by side, e.g. [["a"], ["b", "c"]] is one large
            photo above a pair.

A newly added photo joins the set nearest to it in time (or starts a new one)
as a row of its own, ready to be moved.

Replacing a published photo (a new crop or edit exported under the same file
name) keeps its entry and bumps its "v", which is added to its addresses as
?v=2, ?v=3 and so on. Browsers and Cloudflare keep a file for a day, so
without a new address they would go on showing the old picture.

Needs exiftool on the PATH (brew install exiftool), and for uploads Node's
npx plus a one-time `npx wrangler@4 login` to the Cloudflare account.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageCms, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "photos-src"
SITE = ROOT / "photos"
IMG = SITE / "img"                        # local workspace for the web-sized copies
PAGE = SITE / "index.html"
MANIFEST = SITE / "photos.json"

BUCKET = "markjouh-photos"                # the R2 bucket the copies are uploaded to
IMAGES = "https://photos.markjouh.com"    # the bucket's public address
WRANGLER = ["npx", "--yes", "wrangler@4"]
# How long browsers and Cloudflare's edge may keep a copy. Deleting a file from
# the bucket does not clear copies already cached, so this is also how long a
# removed photo can linger; a day keeps that short.
CACHE = "public, max-age=86400"

# Long-edge sizes in pixels, from thumbnail to full screen. JPEG is the
# fallback for browsers without AVIF and the target of the plain link, so it
# skips the largest size.
AVIF_SIZES = [480, 960, 1600, 2400]
JPEG_SIZES = [480, 960, 1600]
AVIF_QUALITY = 65
JPEG_QUALITY = 84

# A new photo joins an existing set if it was taken within this many days of one in it.
SET_WINDOW_DAYS = 45

# Layout numbers shared with photos.css, used to tell the browser how wide
# each photo is drawn so it can pick the right file.
PAGE_GUTTER = 40      # body padding, both sides
COLUMN = 680          # the site's column: body max-width in styles.css, less the padding

READABLE = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif"}
RAW = {".cr3", ".cr2", ".crw", ".dng", ".nef", ".arw", ".raf", ".orf", ".rw2"}

EXIF_TAGS = [
    "DateTimeOriginal", "CreateDate", "Make", "Model", "LensModel", "FocalLength",
    "FocalLengthIn35mmFormat", "FNumber", "ExposureTime", "ISO", "Title", "ObjectName",
    "Description", "Caption-Abstract", "ImageDescription",
]

SRGB = ImageCms.createProfile("sRGB")


# ---------- sizes ----------

def sizes_for(long_edge: int, targets: list[int]) -> list[int]:
    """The targets that fit, plus the source's own size if it falls short of the largest."""
    fit = [t for t in targets if t <= long_edge]
    if not fit or (long_edge < targets[-1] and long_edge > fit[-1] * 1.15):
        fit.append(long_edge)
    return fit


def scaled(w: int, h: int, long_edge: int) -> tuple[int, int]:
    k = long_edge / max(w, h)
    return max(1, round(w * k)), max(1, round(h * k))


def files_of(slug: str, p: dict) -> list[Path]:
    return [IMG / f"{slug}-{s}.avif" for s in p["avif"]] + \
           [IMG / f"{slug}-{s}.jpg" for s in p["jpg"]]


# ---------- metadata ----------

def read_exif(paths: list[Path]) -> dict[Path, dict]:
    if not paths:
        return {}
    run = subprocess.run(
        ["exiftool", "-json", "-n", *(f"-{t}" for t in EXIF_TAGS), *map(str, paths)],
        capture_output=True, text=True,
    )
    try:
        rows = json.loads(run.stdout or "[]")
    except json.JSONDecodeError:
        sys.exit(f"exiftool gave unreadable output:\n{run.stderr}")
    return {Path(r["SourceFile"]): r for r in rows}


def shutter(t: float) -> str:
    """Shutter speed as a camera shows it: 1/80, 0"4, 2"5, 30"."""
    if t < 0.3:
        return f"1/{round(1 / t)}"
    whole, tenths = divmod(round(t * 10), 10)
    return f'{whole}"{tenths}' if tenths else f'{whole}"'


def text(meta: dict, *tags: str) -> str:
    for tag in tags:
        value = str(meta.get(tag) or "").strip()
        if value:
            return value
    return ""


def number(meta: dict, tag: str) -> float:
    try:
        return float(meta.get(tag) or 0)
    except (TypeError, ValueError):
        return 0.0


def camera_name(make: str, model: str) -> str:
    """Some makers leave their name out of the model ("X100VI"); others don't need it ("iPhone 14 Pro")."""
    make = make.capitalize()
    if not make or make == "Apple" or model.lower().startswith(make.lower()):
        return model
    return f"{make} {model}"


def facts(meta: dict, src: Path) -> dict:
    """What the file says about itself: rewritten on every build."""
    out: dict = {}
    stamp = text(meta, "DateTimeOriginal", "CreateDate")
    try:
        out["date"] = datetime.strptime(stamp[:19], "%Y:%m:%d %H:%M:%S").isoformat()
    except ValueError:
        out["date"] = datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec="seconds")
    out["camera"] = camera_name(text(meta, "Make"), text(meta, "Model"))
    out["lens"] = text(meta, "LensModel")

    # The exposure, each value written the way the camera's own display writes it.
    exposure = {}
    if number(meta, "ExposureTime"):
        exposure["shutter"] = shutter(number(meta, "ExposureTime"))
    if aperture := number(meta, "FNumber"):
        exposure["aperture"] = f"F{aperture:.1f}" if aperture < 10 else f"F{round(aperture)}"
    if number(meta, "ISO"):
        exposure["iso"] = str(round(number(meta, "ISO")))
    focal, equivalent = number(meta, "FocalLength"), number(meta, "FocalLengthIn35mmFormat")
    if focal and focal < 10 and equivalent:
        focal = equivalent  # a phone's real focal length ("6.9mm") means little; show the equivalent
    if focal:
        exposure["focal"] = f"{round(focal)}mm"
    out["exposure"] = exposure
    return out


# ---------- encoding ----------

def encode(src: Path, slug: str, p: dict) -> None:
    """Write every rendition of one photo: upright, sRGB, no metadata."""
    with Image.open(src) as opened:
        im = ImageOps.exif_transpose(opened)
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")

    to_srgb = None
    icc = im.info.get("icc_profile")
    if icc:
        try:
            to_srgb = ImageCms.buildTransform(
                ImageCms.ImageCmsProfile(io.BytesIO(icc)), SRGB, im.mode, "RGB")
        except ImageCms.PyCMSError:
            print(f"  ! {src.name}: unreadable colour profile, treating as sRGB")

    p["w"], p["h"] = im.size
    long_edge = max(im.size)
    p["avif"] = sizes_for(long_edge, AVIF_SIZES)
    p["jpg"] = sizes_for(long_edge, JPEG_SIZES)
    p.pop("tone", None)
    p.pop("hist", None)

    IMG.mkdir(parents=True, exist_ok=True)
    for size in sorted(set(p["avif"]) | set(p["jpg"]), reverse=True):
        out = im.resize(scaled(*im.size, size), Image.Resampling.LANCZOS, reducing_gap=3.0)
        out = ImageCms.applyTransform(out, to_srgb) if to_srgb else out.convert("RGB")
        out.info = {}  # nothing from the original (EXIF, GPS, serials) is carried over
        if size in p["avif"]:
            out.save(IMG / f"{slug}-{size}.avif", "AVIF", quality=AVIF_QUALITY, speed=5)
        if size in p["jpg"]:
            out.save(IMG / f"{slug}-{size}.jpg", "JPEG", quality=JPEG_QUALITY,
                     optimize=True, progressive=True)


def tone(slug: str, p: dict) -> str:
    """The photo's average colour, shown in its place while it loads."""
    if "tone" not in p:
        with Image.open(IMG / f"{slug}-{p['jpg'][0]}.jpg") as im:
            r, g, b = im.convert("RGB").resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        p["tone"] = f"#{r:02x}{g:02x}{b:02x}"
    return p["tone"]


def histogram(slug: str, p: dict) -> list[int]:
    """The photo's brightness histogram in 64 steps from black to white, each 0-100.

    Drawn beside the photo's details in the viewer. Scaled to the tallest
    step away from the two ends, as a camera does, so a block of pure black or
    blown-out white runs off the top rather than flattening everything else.
    """
    if "hist" not in p:
        with Image.open(IMG / f"{slug}-{p['jpg'][0]}.jpg") as im:
            counts = im.convert("L").histogram()
        steps = [sum(counts[i:i + 4]) for i in range(0, 256, 4)]
        top = max(steps[1:-1]) or max(steps) or 1
        p["hist"] = [min(100, round(100 * step / top)) for step in steps]
    return p["hist"]


# ---------- manifest ----------

def load() -> dict:
    if not MANIFEST.exists():
        return {"sets": [], "photos": {}}
    return json.loads(MANIFEST.read_text())


def when(p: dict) -> datetime:
    return datetime.fromisoformat(p["date"])


def members(st: dict) -> list[str]:
    return [slug for row in st["rows"] for slug in row]


def arrange(data: dict) -> None:
    """Drop rows that point at photos no longer published, and place any photo no row mentions."""
    photos, sets = data["photos"], data["sets"]
    for st in sets:
        st["rows"] = [kept for row in st["rows"] if (kept := [s for s in row if s in photos])]
    sets[:] = [st for st in sets if st["rows"]]

    placed = {slug for st in sets for slug in members(st)}
    for slug in sorted(set(photos) - placed, key=lambda s: when(photos[s])):
        taken = when(photos[slug])
        distance = lambda st: min(abs((taken - when(photos[s])).days) for s in members(st))
        nearest = min(sets, key=distance, default=None)
        if nearest and distance(nearest) <= SET_WINDOW_DAYS:
            nearest["rows"].append([slug])
            print(f"  > {slug} added to the set \"{label(nearest, photos)[0]}\" as its own row")
        else:
            latest = lambda st: max(when(photos[s]) for s in members(st))
            at = next((i for i, st in enumerate(sets) if latest(st) < taken), len(sets))
            sets.insert(at, {"place": "", "rows": [[slug]]})
            print(f"  > {slug} started a new set; give it a \"place\" in photos.json")


def save(data: dict) -> None:
    arrange(data)
    out = json.dumps(data, indent=2, ensure_ascii=False)
    # Keep short lists (a row of photos, a list of sizes) on one line.
    scalar = r'(?:"[^"\\\n]*"|\d+)'
    out = re.sub(rf"\[\n\s*({scalar}(?:,\n\s*{scalar})*)\n\s*\]",
                 lambda m: "[" + re.sub(r",\n\s*", ", ", m.group(1)) + "]", out)
    MANIFEST.write_text(out + "\n")


def new_slug(stem: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "photo"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


# ---------- page ----------

def span(dates: list[datetime]) -> str:
    first, last = min(dates), max(dates)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first:%B %Y}"
    if first.year == last.year:
        return f"{first:%b} – {last:%b %Y}"
    return f"{first:%b %Y} – {last:%b %Y}"


def label(st: dict, photos: dict) -> list[str]:
    """A set's label: place (if it has one) and when. The camera is left to the viewer."""
    lines = [st.get("place", ""), span([when(photos[s]) for s in members(st)])]
    return [line for line in lines if line]


def url(slug: str, p: dict, size: int, ext: str) -> str:
    """Where one rendition is served from. A replaced photo's address carries its version."""
    return f"{IMAGES}/{slug}-{size}.{ext}" + (f"?v={p['v']}" if p.get("v") else "")


def srcset(slug: str, p: dict, ext: str) -> str:
    return ", ".join(f"{url(slug, p, s, ext)} {scaled(p['w'], p['h'], s)[0]}w" for s in p[ext])


def drawn_width(share: float, stacks: bool) -> str:
    """The `sizes` value for a photo taking `share` of its row; follows the layout in photos.css."""
    part = f"calc({share * 100:.1f}vw - {round(PAGE_GUTTER * share)}px)"
    phone = f"calc(100vw - {PAGE_GUTTER}px)" if stacks else part
    return (f"(max-width: 640px) {phone}, (max-width: {COLUMN + PAGE_GUTTER}px) {part}, "
            f"{round(COLUMN * share)}px")


def render(data: dict) -> str:
    photos, sets = data["photos"], data["sets"]
    if not sets:
        return '<p class="photo-empty">Nothing here yet.</p>'
    e = lambda s: html.escape(str(s), quote=True)
    ratio = lambda s: photos[s]["w"] / photos[s]["h"]
    out: list[str] = []
    add = lambda depth, line: out.append(" " * (8 + 4 * depth) + line)

    for n, st in enumerate(sets, 1):
        heading, *lines = label(st, photos)
        add(0, f'<section class="set" id="set-{n}" aria-label="{e(heading)}">')
        add(1, '<header class="set-head">')
        add(2, f"<h2>{e(heading)}</h2>")
        if lines:
            add(2, f"<p>{e(' \u00b7 '.join(lines))}</p>")
        add(1, "</header>")
        add(1, '<div class="set-rows">')
        for row in st["rows"]:
            total = sum(ratio(s) for s in row)
            # A pair of uprights stays side by side on a phone; any other row stacks.
            pair = len(row) == 2 and all(ratio(s) < 1 for s in row)
            add(2, f'<div class="photo-row{" photo-pair" if pair else ""}" style="--sum:{total:.4f};--n:{len(row)}">')
            for slug in row:
                p = photos[slug]
                taken = when(p)
                tw, th = scaled(p["w"], p["h"], p["jpg"][0])
                alt = p.get("alt") or p.get("title") or f"Photo, {taken:%B %Y}"
                camera = p.get("camera", "")
                # A phone's "lens" is just the phone's name again; skip it.
                lens = "" if camera and camera in p.get("lens", "") else p.get("lens", "")
                sizes = drawn_width(ratio(slug) / total, stacks=len(row) > 1 and not pair)
                add(3, f'<a class="photo" id="{e(slug)}" href="{e(url(slug, p, p["jpg"][-1], "jpg"))}"'
                       f' style="--ar:{ratio(slug):.4f};--tone:{tone(slug, p)}"'
                       f' data-w="{p["w"]}" data-h="{p["h"]}"'
                       f' data-avif="{e(srcset(slug, p, "avif"))}" data-jpg="{e(srcset(slug, p, "jpg"))}"'
                       f' data-place="{e(p.get("place") or st.get("place", ""))}"'
                       f' data-date="{taken:%b} {taken.day}, {taken.year}" data-time="{taken:%H:%M}"'
                       f' data-camera="{e(camera)}" data-lens="{e(lens)}"'
                       + "".join(f' data-{key}="{e(p.get("exposure", {}).get(key, ""))}"'
                                 for key in ("shutter", "aperture", "iso", "focal")) +
                       f' data-hist="{",".join(map(str, histogram(slug, p)))}">')
                add(4, "<picture>")
                add(5, f'<source type="image/avif" srcset="{e(srcset(slug, p, "avif"))}" sizes="{sizes}">')
                add(5, f'<img src="{e(url(slug, p, p["jpg"][0], "jpg"))}" srcset="{e(srcset(slug, p, "jpg"))}"'
                       f' sizes="{sizes}" width="{tw}" height="{th}" alt="{e(alt)}"'
                       f' loading="lazy" decoding="async">')
                add(4, "</picture>")
                add(3, "</a>")
            add(2, "</div>")
        add(1, "</div>")
        add(0, "</section>")
    return "\n".join(out).lstrip()


def fill(page: str, name: str, content: str) -> str:
    """Replace what sits between <!-- name:start --> and <!-- name:end -->."""
    start, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
    if start not in page or end not in page:
        sys.exit(f"{PAGE.relative_to(ROOT)} is missing the {start} / {end} markers")
    head, rest = page.split(start, 1)
    return f"{head}{start}{content}{end}{rest.split(end, 1)[1]}"


def write_page(data: dict) -> None:
    photos, sets = data["photos"], data["sets"]
    # The numbers at the end of the tab bar: one per set, jumping to it. The
    # first starts out marked as current; photos.js moves the mark on scroll.
    numbers = "".join(
        f'<a href="#set-{n}" title="{html.escape(" \u00b7 ".join(label(st, photos)))}"'
        f'{" aria-current=\"true\"" if n == 1 else ""}>{n}</a>'
        for n, st in enumerate(sets, 1))
    page = PAGE.read_text()
    page = fill(page, "pager", numbers)
    page = fill(page, "photos", f"\n        {render(data)}\n        ")
    PAGE.write_text(page)


# ---------- hosting ----------

def wrangler(*args: str) -> bool:
    return subprocess.run([*WRANGLER, "r2", "object", *args, "--remote"],
                          capture_output=True, text=True).returncode == 0


def host(data: dict, gone: list[str] = ()) -> None:
    """Bring the bucket in line with the manifest.

    Each photo's entry lists the files already in the bucket ("hosted"), so a
    run only uploads what is missing and deletes what is no longer wanted. An
    upload that fails is simply tried again on the next run.
    """
    jobs = [("delete", None, name) for name in gone]
    for slug, p in data["photos"].items():
        want = [f.name for f in files_of(slug, p)]
        have = p.setdefault("hosted", [])
        jobs += [("put", slug, name) for name in want if name not in have]
        jobs += [("delete", slug, name) for name in have if name not in want]
    if not jobs:
        return
    if not shutil.which("npx"):
        print(f"  ! {len(jobs)} files not synced to R2: npx (Node) is not installed")
        return

    def run(job: tuple) -> bool:
        action, _, name = job
        if action == "delete":
            return wrangler("delete", f"{BUCKET}/{name}")
        if not (IMG / name).exists():
            return False
        kind = "image/avif" if name.endswith(".avif") else "image/jpeg"
        return wrangler("put", f"{BUCKET}/{name}", "--file", str(IMG / name),
                        "--content-type", kind, "--cache-control", CACHE)

    with ThreadPoolExecutor(8) as pool:
        done = list(pool.map(run, jobs))
    for (action, slug, name), ok in zip(jobs, done):
        if ok and slug:
            hosted = data["photos"][slug]["hosted"]
            hosted.append(name) if action == "put" else hosted.remove(name)
    sent = sum(ok for (action, *_), ok in zip(jobs, done) if action == "put")
    cleared = sum(ok for (action, *_), ok in zip(jobs, done) if action == "delete")
    failed = len(jobs) - sum(done)
    print(f"  R2: {sent} uploaded, {cleared} deleted" + (f", {failed} FAILED (run again; is wrangler logged in?)" if failed else ""))


def publish(data: dict, gone: list[str] = ()) -> None:
    save(data)          # also settles the arrangement
    host(data, gone)
    write_page(data)
    save(data)          # rendering fills in any missing tones and histograms


# ---------- commands ----------

def add(force: bool) -> None:
    if not shutil.which("exiftool"):
        sys.exit("exiftool not found (brew install exiftool)")
    data = load()
    photos = data["photos"]
    found = sorted(f for f in SRC.rglob("*") if f.is_file() and not f.name.startswith(".")) \
        if SRC.exists() else []
    for f in found:
        if f.suffix.lower() in RAW:
            print(f"  ! {f.name}: raw file skipped; export it from Photos as a JPEG")
    sources = [f for f in found if f.suffix.lower() in READABLE]
    exif = read_exif(sources)

    built = 0
    for src in sources:
        meta = exif.get(src, {})
        info = facts(meta, src)
        name = str(src.relative_to(SRC))
        slug = next((s for s, q in photos.items()
                     if q["source"] == name and q["date"] == info["date"]), None)
        is_new = slug is None
        if is_new:
            slug = new_slug(src.stem, set(photos))
            photos[slug] = {"source": name, "avif": [], "jpg": []}
        p = photos[slug]
        p.update(info)
        # Words are only taken from the file while the entry has none of its own.
        p["title"] = p.get("title") or text(meta, "Title", "ObjectName")
        p["alt"] = p.get("alt") or text(meta, "Description", "Caption-Abstract", "ImageDescription")
        p.setdefault("place", "")

        # Up to date: every rendition exists, is newer than the source, and
        # matches the sizes configured above.
        fresh = bool(p["avif"]) and all(
            f.exists() and f.stat().st_mtime >= src.stat().st_mtime for f in files_of(slug, p)
        ) and all(p[ext] == sizes_for(max(p["w"], p["h"]), want)
                  for ext, want in (("avif", AVIF_SIZES), ("jpg", JPEG_SIZES)))
        if fresh and not force:
            continue
        old = files_of(slug, p)
        try:
            encode(src, slug, p)
        except Exception as err:  # one unreadable file should not stop the rest
            print(f"  ! {src.name}: {err}")
            if is_new:
                del photos[slug]
            continue
        for stale in set(old) - set(files_of(slug, p)):
            stale.unlink(missing_ok=True)
        # Its files changed, so send them all again; sizes it no longer has are deleted there.
        # If some were already out there, this is a replacement and needs a new address.
        if p.get("hosted"):
            p["v"] = p.get("v", 1) + 1
        current = {f.name for f in files_of(slug, p)}
        p["hosted"] = [name for name in p.get("hosted", []) if name not in current]
        kb = sum(f.stat().st_size for f in files_of(slug, p)) // 1024
        print(f"  + {slug}  {p['w']}x{p['h']}  {kb} KB published")
        built += 1

    publish(data)
    print(f"{built} built, {len(photos)} published in total")


def remove(slugs: list[str]) -> None:
    data = load()
    gone = []
    for slug in slugs:
        p = data["photos"].pop(slug, None)
        if p is None:
            print(f"  ! no photo called {slug}")
            continue
        for f in files_of(slug, p):
            f.unlink(missing_ok=True)
        gone += p.get("hosted", [])
        print(f"  - {slug}")
    publish(data, gone)
    print(f"{len(data['photos'])} published in total")


def show() -> None:
    data = load()
    for st in data["sets"]:
        print(" — ".join(label(st, data["photos"])))
        for row in st["rows"]:
            print("    " + "  +  ".join(row))


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the /photos/ gallery from photos-src/.")
    ap.add_argument("--remove", nargs="+", metavar="SLUG", help="unpublish these photos")
    ap.add_argument("--list", action="store_true", help="show the sets and their rows")
    ap.add_argument("--force", action="store_true", help="re-encode photos that look up to date")
    args = ap.parse_args()
    if args.list:
        show()
    elif args.remove:
        remove(args.remove)
    else:
        add(args.force)


if __name__ == "__main__":
    main()
