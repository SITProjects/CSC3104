"""Train a small OCR model from scratch on the GPU, for the IdleCloud pytorch-gpu job type.

The model reads one line of printed text. It is a CRNN: a convolutional
network turns the line image into a sequence of features, a two-way LSTM reads
that sequence, and CTC loss lines the characters it predicts up with the text
without needing to know where each one is. It starts from random weights and
draws its own training lines, so nothing is downloaded and it needs only
PyTorch and numpy: it runs on the platform's GPU image as it is.

Upload it as a "Python with PyTorch (GPU)" job and run:
    python train_ocr.py
It trains on lines it draws: random words, numbers and symbols in six vector
fonts (the public-domain Hershey fonts: sans, serif and italic), in different
sizes and weights, slanted, rotated, blurred and speckled like poor scans.
Options:
    --steps 20000       training steps
    --batch-size 64     lines per step
    --lr 1e-3           peak learning rate (warm-up, then cosine decay)
    --data lines.zip    also train on your own labelled lines: a ZIP of line
                        images (PNG; other formats need Pillow) with a
                        metadata.jsonl or metadata.csv giving each file_name
                        its text
    --eval-every 1000   steps between measurements of the error rate
    --save-seconds 300  how often to save a checkpoint
    --allow-cpu         run without a GPU (slow; for testing)

To read text with a trained model, upload model.pt with the images and run:
    python train_ocr.py --read model.pt page.png
It splits each image into lines of text, reads them and writes <image>.txt.
It leaves out what isn't text (logos, pictures, signatures, ruled lines),
lines it isn't sure of (--min-confidence 0.5) and lines of mostly symbols.
<image>.lines.json lists every line it found, with its confidence and why
any was left out; --keep-all keeps them all.
Reading is light enough for the CPU job type ("Python with PyTorch (CPU)").

What it does, all logged:
  1. Draws a fixed set of validation lines and builds the model, or carries
     on from $CHECKPOINT_DIR if the job was moved here.
  2. Trains: a background thread draws each batch of lines on the CPU while
     the GPU trains on the one before, and every --eval-every steps it
     measures the character error rate (CER) on the validation lines.
  3. Saves the model, optimizer and step to $CHECKPOINT_DIR every
     --save-seconds, so a moved job carries on where it stopped, on whichever
     GPU (NVIDIA or AMD) it lands on.

Results go to $OUTPUT_DIR:
    model.pt       the trained model and its character set, for --read
    metrics.json   the loss and CER during training, speed and GPU memory
    samples.png    16 validation lines as the model sees them; samples.jsonl
                   has their text and what the model read

A model trained only on drawn lines reads clean printed text in fonts like
these best. For other fonts, handwriting or photos, add your own labelled
lines with --data. The default 4096 MiB of memory is enough, and the model is
small: metrics.json records the GPU memory it used.
"""

import argparse
import base64
import csv
import io
import itertools
import json
import lzma
import math
import os
import posixpath
import queue
import random
import struct
import sys
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

HEIGHT, WIDTH = 32, 512  # the model's input: one line of text, in grey levels
ASCII = "".join(chr(code) for code in range(32, 127))  # printable ASCII; class 0 is CTC's blank
MAX_TEXT = 60  # characters per drawn line, well under the 128 steps the model outputs
FONT_NAMES = ["futural", "futuram", "rowmans", "rowmand", "timesr", "timesi"]
CAP = 24  # capital height of the drawn glyphs, in pixels; lines are drawn at twice the model's size
SCALE = CAP / 21  # pixels per Hershey unit: Hershey capitals are 21 units tall (y -12 to 9)
WEIGHTS = (1.4, 2.0, 2.8)  # stroke widths in pixels: light, regular and bold
PAD = 4
CANVAS_H = 48  # a line of glyphs: y -16 to 16 units, plus padding
CANVAS_W = 1536
BASE_ROW = PAD + 25 * SCALE  # the baseline (y = 9) in the canvas
PEN_START = 8.0  # where the first character starts in the canvas
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
METADATA_FILES = ("metadata.jsonl", "metadata.csv", "labels.jsonl", "labels.csv")
IMAGE_KEYS = ("file_name", "image", "file")
TEXT_KEYS = ("text", "label", "transcription")
# --read leaves out bands of ink that aren't text, measured against the page's usual line height
TALL_BAND = 3.0  # taller than this many usual lines: a logo, picture or signature
THIN_BAND = 0.3  # thinner than this: a ruled line or specks (a line of x-height letters is about 0.4)
SOLID_BAND = 0.6  # more of its box inked than this: a solid block, not letters

OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "output"))
CHECKPOINT_DIR = Path(os.environ.get("CHECKPOINT_DIR", "checkpoint"))
CHECKPOINT = CHECKPOINT_DIR / "train_ocr.pt"
# {"step": N} here is shown on the job page as "saved 2 min ago, step N"
STEP_FILE = CHECKPOINT_DIR / "idlecloud.json"

WORD_TEXT = (
    "the of and to in is for on that with as by this from at be are or an it your all we will can has more "
    "not new one data year time page total date number name order invoice amount price account report "
    "table section student course module project result system network cloud server storage compute node "
    "task job worker queue memory disk cost energy campus lab library office room building street road city "
    "state country phone email please note payment due received thank you customer service support item "
    "quantity unit tax discount subtotal balance credit card cash change paid first second third final "
    "review summary figure chapter appendix version update status pending complete failed active closed "
    "open approved signed university faculty lecture tutorial assignment exam grade score week month day "
    "morning evening north south east west company limited street avenue level block unit floor gate "
    "model training batch step epoch loss accuracy error value input output file image text line letter"
)
WORDS = WORD_TEXT.split()
FIELDS = ["Invoice No", "Date", "Total", "Amount Due", "Name", "Student ID", "Phone", "Ref", "Qty", "Room", "Tel"]
SYMBOLS = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"


@dataclass(frozen=True)
class Glyph:
    bitmap: np.ndarray  # uint8 ink, CANVAS_H rows
    offset: int  # pixels from the pen position to the bitmap's left edge
    advance: float  # pixels the pen moves on after it


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def write_whole(path: Path, data: bytes) -> None:
    """Writes a new file, then renames it, so an upload never holds half a file."""
    partial = path.with_name(path.name + ".tmp")
    partial.write_bytes(data)
    os.replace(partial, path)


def report_progress(percent: float) -> None:
    """Moves the job page's progress bar (0 to 100): the runner reads $PROGRESS_FILE."""
    path = os.environ.get("PROGRESS_FILE")
    if path:
        write_whole(Path(path), f"{max(0.0, min(100.0, percent)):.1f}\n".encode())


# ---- Fonts and drawing lines -------------------------------------------------


def load_fonts() -> dict[str, list]:
    """
    The embedded Hershey fonts: for each printable ASCII character, its left
    and right edges and its strokes, as lists of (x, y) points in font units
    (y grows downwards, the baseline is y = 9).
    """
    raw = json.loads(lzma.decompress(base64.b85decode("".join(FONT_DATA.split()))))
    fonts = {}
    for name in FONT_NAMES:
        glyphs = []
        for line in raw[name].split("\n"):
            body = line[3:]  # after the vertex count; each coordinate is a letter, "R" being 0
            left, right = ord(body[0]) - 82, ord(body[1]) - 82
            strokes, stroke = [], []
            for i in range(2, len(body), 2):
                if body[i : i + 2] == " R":  # pen up
                    if stroke:
                        strokes.append(stroke)
                    stroke = []
                else:
                    stroke.append((ord(body[i]) - 82, ord(body[i + 1]) - 82))
            if stroke:
                strokes.append(stroke)
            glyphs.append((left, right, strokes))
        fonts[name] = glyphs
    return fonts


def rasterize(segments: list[tuple], left: float, width: int, stroke: float) -> np.ndarray:
    """Draws line segments (in font units, x from left) as anti-aliased strokes of the given width."""
    image = np.zeros((CANVAS_H, width), np.uint8)
    if not segments:
        return image
    seg = np.array(segments, np.float32)
    ax, bx = (seg[:, 0] - left) * SCALE, (seg[:, 2] - left) * SCALE
    ay, by = PAD + (seg[:, 1] + 16) * SCALE, PAD + (seg[:, 3] + 16) * SCALE
    py, px = np.mgrid[0:CANVAS_H, 0:width].astype(np.float32) + 0.5
    px, py = px[..., None], py[..., None]
    dx, dy = bx - ax, by - ay
    along = np.clip(((px - ax) * dx + (py - ay) * dy) / np.maximum(dx * dx + dy * dy, 1e-6), 0, 1)
    distance = np.hypot(px - (ax + along * dx), py - (ay + along * dy)).min(axis=-1)
    return (np.clip(stroke / 2 + 0.5 - distance, 0, 1) * 255).astype(np.uint8)


def build_atlas() -> list[list[dict[str, Glyph]]]:
    """Every character of every font in every weight, drawn once: atlas[font][weight][char]."""
    fonts = load_fonts()
    atlas = []
    for name in FONT_NAMES:
        weights = []
        for stroke in WEIGHTS:
            glyphs = {}
            for char, (left, right, strokes) in zip(ASCII, fonts[name], strict=False):
                xs = [x for points in strokes for x, _ in points]
                low, high = min([left, *xs]) - 2, max([right, *xs]) + 2
                # a stroke of one point is a dot: a segment from the point to itself
                segments = [
                    (*a, *b)
                    for points in strokes
                    for a, b in (itertools.pairwise(points) if len(points) > 1 else [(points[0], points[0])])
                ]
                bitmap = rasterize(segments, low, math.ceil((high - low) * SCALE) + 1, stroke)
                glyphs[char] = Glyph(bitmap, round((low - left) * SCALE), (right - left) * SCALE)
            weights.append(glyphs)
        atlas.append(weights)
    return atlas


def random_piece(rng: random.Random, case: str) -> str:
    """A word, a number or a few symbols, as found on documents."""
    roll = rng.random()
    if roll < 0.6:
        word = rng.choice(WORDS)
        word = word.upper() if case == "upper" else word.capitalize() if case == "title" or rng.random() < 0.1 else word
        if rng.random() < 0.15:
            word += rng.choice(".,;:!?")
        if rng.random() < 0.04:
            opening, closing = rng.choice(["()", "[]", '""', "''", "<>", "{}"])
            word = opening + word + closing
        return word
    if roll < 0.9:
        kind = rng.randrange(9)
        if kind == 0:
            return str(rng.randint(0, 10 ** rng.randint(1, 6)))
        if kind == 1:
            return f"${rng.randint(0, 99999):,}.{rng.randint(0, 99):02d}"
        if kind == 2:
            return f"{rng.randint(1, 31):02d}/{rng.randint(1, 12):02d}/{rng.randint(1990, 2035)}"
        if kind == 3:
            return f"{rng.randint(1990, 2035)}-{rng.randint(1, 12):02d}-{rng.randint(1, 31):02d}"
        if kind == 4:
            return f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}"
        if kind == 5:
            return f"{rng.uniform(0, 100):.{rng.randint(1, 3)}f}" + rng.choice(["", "%", " kg", " km"])
        if kind == 6:
            return f"+{rng.randint(1, 99)} {rng.randint(1000, 9999)} {rng.randint(1000, 9999)}"
        if kind == 7:
            return f"{rng.choice(WORDS)}.{rng.choice(WORDS)}@{rng.choice(['example.com', 'sit.edu.sg', 'mail.org'])}"
        return f"{rng.choice(['INV', 'ID', 'REF', 'A', 'SN'])}-{rng.randint(100, 99999)}"
    if roll < 0.95:
        return f"{rng.choice(FIELDS)}:"
    # rare characters, so every printable one turns up
    return "".join(rng.choice(ASCII[1:] if rng.random() < 0.5 else SYMBOLS) for _ in range(rng.randint(1, 6)))


def random_text(rng: random.Random, glyphs: dict[str, Glyph], limit: float, tracking: float) -> str:
    """Pieces of text until the line is as long as limit pixels or MAX_TEXT characters."""
    case = rng.choices(["sentence", "title", "upper"], weights=[0.7, 0.15, 0.15])[0]

    def width(text: str) -> float:
        return sum(glyphs[c].advance for c in text) + tracking * max(0, len(text) - 1)

    text = ""
    for _ in range(40):
        piece = random_piece(rng, case)
        candidate = f"{text} {piece}" if text else piece
        if len(candidate) > MAX_TEXT or width(candidate) > limit:
            break
        text = candidate
    if not text:  # the first piece was too long: as much of it as fits
        piece = random_piece(rng, case)
        while len(piece) > 1 and (len(piece) > MAX_TEXT or width(piece) > limit):
            piece = piece[:-1]
        text = piece
    if case == "sentence" and text[0].isalpha():
        text = text[0].upper() + text[1:]
    return text


def draw_text(canvas: np.ndarray, glyphs: dict[str, Glyph], text: str, tracking: float) -> None:
    """Draws text into canvas (CANVAS_H x CANVAS_W ink), from PEN_START on the baseline."""
    x = PEN_START
    for char in text:
        glyph = glyphs[char]
        start = round(x) + glyph.offset
        end = min(start + glyph.bitmap.shape[1], CANVAS_W)
        if start < end:
            np.maximum(canvas[:, start:end], glyph.bitmap[:, : end - start], out=canvas[:, start:end])
        x += glyph.advance + tracking


def look(rng: random.Random) -> list[float]:
    """Random scan conditions: paper and ink levels, blur, noise, uneven light."""
    return [
        rng.uniform(0.72, 1.0),  # paper brightness
        rng.uniform(0.35, 0.95),  # contrast: paper minus ink
        rng.choice([0.0, 0.0, 0.0, 0.5, 0.8, 1.1]),  # blur sigma, pixels
        rng.uniform(0.0, 0.07) if rng.random() < 0.7 else 0.0,  # noise
        rng.uniform(0.0, 0.1),  # uneven background
    ]


def make_batch(atlas, seed: str, step: int, size: int, real: list | None = None, real_count: int = 0) -> dict:
    """
    The lines for one step: drawn lines as glyph canvases with how to place
    them, and real lines (from --data) as they are. It depends only on seed and
    step, so a moved job trains on the same batches.
    """
    rng = random.Random(f"{seed}:{step}")
    drawn = size - real_count
    canvases = np.zeros((drawn, CANVAS_H, CANVAS_W), np.uint8)
    params, texts = [], []
    for index in range(drawn):
        glyphs = atlas[rng.randrange(len(atlas))][rng.choices(range(len(WEIGHTS)), weights=[0.3, 0.45, 0.25])[0]]
        cap = rng.uniform(8, 16)  # capital height in the model's input, pixels
        scale, stretch = 2 * cap / CAP, rng.uniform(0.85, 1.15)
        left = rng.uniform(4, 48)  # in the drawing at twice the input size
        tracking = rng.uniform(-0.5, 2.5)
        fits = min(CANVAS_W - 2 * PEN_START, (2 * WIDTH - left - 12) / (scale * stretch))
        text = random_text(rng, glyphs, fits * rng.uniform(0.3, 1.0), tracking)
        draw_text(canvases[index], glyphs, text, tracking)
        texts.append(text)
        params.append(
            [scale, stretch, rng.uniform(-0.12, 0.25), math.radians(rng.uniform(-1.5, 1.5)), left, rng.uniform(38, 50)]
            + look(rng)
        )
    real_lines = np.zeros((real_count, HEIGHT, WIDTH), np.uint8)
    for index in range(real_count):
        ink, text = real[rng.randrange(len(real))]
        real_lines[index] = ink
        texts.append(text)
        params.append([0.0] * 6 + look(rng))
    return {
        "canvases": canvases,
        "real": real_lines,
        "params": np.array(params, np.float32).reshape(size, 11),
        "texts": texts,
        "noise_seed": rng.getrandbits(62),
    }


def place(canvases: torch.Tensor, params: torch.Tensor) -> torch.Tensor:
    """
    Scales, stretches, slants, rotates and positions the drawn glyph canvases
    into lines at twice the model's size, then halves them, which smooths the
    edges: (n, 1, HEIGHT, WIDTH) ink, 0 to 1.
    """
    n, device = len(canvases), canvases.device
    scale, stretch, shear, angle, left, base = params[:, :6].T
    zeros, ones = torch.zeros_like(scale), torch.ones_like(scale)
    sizing = torch.stack([scale * stretch, zeros, zeros, scale], 1).view(n, 2, 2)
    slant = torch.stack([ones, -shear, zeros, ones], 1).view(n, 2, 2)
    turn = torch.stack([angle.cos(), -angle.sin(), angle.sin(), angle.cos()], 1).view(n, 2, 2)
    forward = turn @ slant @ sizing
    # its inverse, from the output back to the canvas, written out: a 2x2 needs no solver library
    a, b, c, d = forward[:, 0, 0], forward[:, 0, 1], forward[:, 1, 0], forward[:, 1, 1]
    inverse = torch.stack([d, -b, -c, a], 1).view(n, 2, 2) / (a * d - b * c).view(n, 1, 1)
    out_w, out_h = 2 * WIDTH, 2 * HEIGHT
    # affine_grid maps output coordinates in [-1, 1] to input ones: in pixels,
    # canvas = inverse (output - (left, base)) + (PEN_START, BASE_ROW)
    to_out = torch.tensor([[out_w / 2, 0], [0, out_h / 2]], device=device)
    out_shift = torch.tensor([(out_w - 1) / 2, (out_h - 1) / 2], device=device)
    to_in = torch.tensor([[2 / CANVAS_W, 0], [0, 2 / CANVAS_H]], device=device)
    in_shift = torch.tensor([1 / CANVAS_W - 1, 1 / CANVAS_H - 1], device=device)
    anchor_in = torch.tensor([PEN_START, BASE_ROW], device=device)
    linear = to_in @ inverse @ to_out
    anchor_out = torch.stack([left, base], 1)
    canvas_point = (inverse @ (out_shift - anchor_out).unsqueeze(2)).squeeze(2) + anchor_in
    offset = (to_in @ canvas_point.unsqueeze(2)).squeeze(2)
    theta = torch.cat([linear, (offset + in_shift).unsqueeze(2)], 2)
    grid = F.affine_grid(theta, (n, 1, out_h, out_w), align_corners=False)
    ink = F.grid_sample(canvases.float().div(255).unsqueeze(1), grid, align_corners=False)
    return F.avg_pool2d(ink, 2)


def scan(ink: torch.Tensor, params: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    """Turns ink (n, 1, HEIGHT, WIDTH) into a scanned-looking line, scaled to -1 (black) to 1 (white)."""
    n, device = len(ink), ink.device
    paper, contrast, blur, noise, uneven = (column.view(n, 1, 1, 1) for column in params[:, 6:11].T)
    image = paper - contrast * ink
    light = torch.rand((n, 1, 3, 9), generator=generator, device=device) * 2 - 1
    image = image + uneven * F.interpolate(light, size=(HEIGHT, WIDTH), mode="bilinear", align_corners=False)
    taps = torch.arange(-2, 3, device=device, dtype=torch.float32)
    sigma = blur.view(n, 1).clamp_min(1e-3)
    kernel = torch.exp(-(taps.view(1, 5) ** 2) / (2 * sigma**2))
    kernel = kernel / kernel.sum(1, keepdim=True)
    kernel = (kernel.view(n, 5, 1) * kernel.view(n, 1, 5)).unsqueeze(1)  # (n, 1, 5, 5)
    image = F.conv2d(F.pad(image.view(1, n, HEIGHT, WIDTH), (2, 2, 2, 2), mode="replicate"), kernel, groups=n)
    speckle = torch.randn((n, 1, HEIGHT, WIDTH), generator=generator, device=device)
    image = image.view(n, 1, HEIGHT, WIDTH) + noise * speckle
    return image.clamp(0, 1).sub(0.5).div(0.5)


def to_input(batch: dict, device: torch.device) -> torch.Tensor:
    """The model's input for a batch from make_batch, augmented on the device."""
    params = torch.from_numpy(batch["params"]).to(device)
    parts = []
    if len(batch["canvases"]):
        parts.append(place(torch.from_numpy(batch["canvases"]).to(device), params[: len(batch["canvases"])]))
    if len(batch["real"]):
        parts.append(torch.from_numpy(batch["real"]).to(device).float().div(255).unsqueeze(1))
    generator = torch.Generator(device=device)
    generator.manual_seed(batch["noise_seed"])
    return scan(torch.cat(parts), params, generator)


class Batches:
    """Draws batches in a background thread, a few steps ahead of training."""

    def __init__(self, atlas, seed: str, start: int, size: int, real: list, real_count: int) -> None:
        self.queue: queue.Queue = queue.Queue(maxsize=3)
        args = (atlas, seed, start, size, real, real_count)
        threading.Thread(target=self._run, args=args, daemon=True).start()

    def _run(self, atlas, seed, step, size, real, real_count) -> None:
        try:
            while True:
                self.queue.put(make_batch(atlas, seed, step, size, real, real_count))
                step += 1
        except Exception as exc:  # noqa: BLE001 - raised again in the training thread
            self.queue.put(exc)

    def next(self) -> dict:
        batch = self.queue.get()
        if isinstance(batch, Exception):
            raise batch
        return batch


# ---- Images: PNG without Pillow, finding and fitting lines ---------------------


def write_png(path: Path, grey: np.ndarray) -> None:
    """Saves an 8-bit greyscale image as a PNG."""
    height, width = grey.shape
    raw = b"".join(b"\x00" + row.tobytes() for row in np.ascontiguousarray(grey, np.uint8))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + body)


def read_png(data: bytes) -> np.ndarray:
    """
    An 8-bit PNG (grey, RGB, palette, with or without alpha; not interlaced)
    as greys from 0 (black) to 1 (white), transparent parts on white.
    """
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG: other formats need Pillow, which isn't installed")
    position, chunks, palette, transparency = 8, [], None, None
    while position + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[position : position + 8])
        body = data[position + 8 : position + 8 + length]
        position += 12 + length
        if kind == b"IHDR":
            width, height, depth, color, _, _, interlaced = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = np.frombuffer(body, np.uint8).reshape(-1, 3)
        elif kind == b"tRNS":
            transparency = np.frombuffer(body, np.uint8)
        elif kind == b"IDAT":
            chunks.append(body)
        elif kind == b"IEND":
            break
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if depth != 8 or interlaced or channels is None:
        raise ValueError("only 8-bit, non-interlaced PNGs can be read without Pillow")
    stride = width * channels
    rows = np.frombuffer(zlib.decompress(b"".join(chunks)), np.uint8).reshape(height, stride + 1)
    pixels = np.zeros((height, stride), np.uint8)
    previous = np.zeros(stride, np.int32)
    for y in range(height):
        kind, line = rows[y, 0], rows[y, 1:].astype(np.int32)
        if kind == 1:  # Sub: add the pixel to the left
            line = line.reshape(width, channels).cumsum(0).reshape(-1)
        elif kind == 2:  # Up: add the pixel above
            line = line + previous
        elif kind in (3, 4):  # Average and Paeth depend on the pixel just decoded, so go one by one
            out, up = line.tolist(), previous.tolist()
            for i in range(stride):
                a = out[i - channels] if i >= channels else 0
                b, c = up[i], up[i - channels] if i >= channels else 0
                if kind == 3:
                    out[i] = (out[i] + (a + b) // 2) & 255
                else:
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    out[i] = (out[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            line = np.array(out, np.int32)
        line &= 255
        pixels[y], previous = line, line
    pixels = pixels.reshape(height, width, channels).astype(np.float32) / 255
    alpha = None
    if color == 3:
        index = pixels[..., 0] * 255
        index = index.astype(np.int64)
        if transparency is not None:
            alpha = np.concatenate([transparency, np.full(256, 255, np.uint8)])[index].astype(np.float32) / 255
        pixels = palette[index].astype(np.float32) / 255
    elif color in (4, 6):
        alpha = pixels[..., -1]
        pixels = pixels[..., :-1]
    grey = pixels[..., 0] if pixels.shape[-1] == 1 else pixels @ np.array([0.299, 0.587, 0.114], np.float32)
    return grey if alpha is None else grey * alpha + (1 - alpha)


def read_image(data: bytes) -> np.ndarray:
    """An image as greys from 0 (black) to 1 (white): with Pillow if it is installed, else PNG only."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return read_png(data)
    with Image.open(io.BytesIO(data)) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba)
        return np.asarray(image.convert("L"), np.float32) / 255


def otsu(values: np.ndarray) -> float:
    """The threshold that best splits values (0 to 1) into two groups."""
    histogram = np.histogram(values, bins=256, range=(0, 1))[0].astype(np.float64)
    centres = (np.arange(256) + 0.5) / 256
    weight = histogram.cumsum()
    mean = (histogram * centres).cumsum()
    total, total_mean = weight[-1], mean[-1]
    between = (total_mean * weight - mean * total) ** 2 / np.maximum(weight * (total - weight), 1e-12)
    return float(centres[np.argmax(between)])


def ink_mask(grey: np.ndarray) -> np.ndarray:
    """Where an image has ink: darker than both a fixed level and the image's own split (Otsu)."""
    ink = 1 - grey
    return ink > max(0.25, otsu(ink))


def bands(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Runs of rows with ink, split by blank rows, top to bottom, as (top, bottom, left, right)."""
    rows = mask.sum(1) > max(1, mask.shape[1] // 500)
    lines, top = [], None
    for y, inked in enumerate([*rows, False]):
        if inked and top is None:
            top = y
        elif not inked and top is not None:
            if lines and top - lines[-1][1] <= 1:  # a one-pixel gap doesn't end a line
                top = lines.pop()[0]
            lines.append((top, y))
            top = None
    found = []
    for top, bottom in lines:
        columns = np.flatnonzero(mask[top:bottom].any(0))
        if bottom - top >= 3 and len(columns):
            found.append((top, bottom, int(columns[0]), int(columns[-1]) + 1))
    return found


def find_lines(grey: np.ndarray) -> list[tuple[int, int, int, int]]:
    """
    The lines of text in an image, top to bottom, as (top, bottom, left,
    right): runs of rows with ink, split by blank rows. It suits pages in one
    column; lines that touch are taken as one.
    """
    return bands(ink_mask(grey))


def column_runs(mask: np.ndarray, gap: int) -> list[tuple[int, int]]:
    """Runs of columns with ink, split where more than gap blank columns lie between them."""
    columns = np.flatnonzero(mask.any(0))
    if not len(columns):
        return []
    breaks = np.flatnonzero(np.diff(columns) > gap + 1)
    starts = [columns[0], *columns[breaks + 1]]
    stops = [*columns[breaks] + 1, columns[-1] + 1]
    return [(int(a), int(b)) for a, b in zip(starts, stops, strict=True)]


def not_text(mask: np.ndarray, box: tuple[int, int, int, int], usual: float | None) -> str | None:
    """Why a band of ink isn't a line of text, or None if it may be one. usual: the page's usual line height."""
    top, bottom, left, right = box
    if usual is not None and bottom - top > TALL_BAND * usual:
        return "taller than a line of text: a logo, picture or signature"
    if usual is not None and bottom - top < THIN_BAND * usual:
        return "thinner than a line of text: a ruled line or specks"
    if mask[top:bottom, left:right].mean() > SOLID_BAND:
        return "a solid block of ink"
    return None


def page_lines(grey: np.ndarray) -> list[tuple[tuple[int, int, int, int], str | None]]:
    """
    The bands of ink on a page for --read, top to bottom, each with the reason
    it isn't a line of text, or None. Logos, pictures and signatures stand out
    by height. A band much taller than the page's usual line is first split at
    wide blank columns, so the address beside a logo is still read, and any
    part that is still too tall is left out. So are ruled lines, specks and
    solid blocks.
    """
    mask = ink_mask(grey)
    found = bands(mask)
    # with fewer than 3 bands there is no telling what a usual line is
    usual = float(np.median([bottom - top for top, bottom, _, _ in found])) if len(found) >= 3 else None
    out = []
    for box in found:
        top, bottom = box[0], box[1]
        if usual is None or bottom - top <= TALL_BAND * usual:
            out.append((box, not_text(mask, box, usual)))
            continue
        pieces = []
        for start, stop in column_runs(mask[top:bottom], gap=round(1.5 * usual)):
            for t, b, left, right in bands(mask[top:bottom, start:stop]):
                pieces.append((top + t, top + b, start + left, start + right))
        out += [(piece, not_text(mask, piece, usual)) for piece in pieces or [box]]
    return out


def fit_line(grey: np.ndarray, top: int, bottom: int, left: int, right: int) -> np.ndarray:
    """
    Cuts a line of text out of an image and scales it the way training draws
    lines: capitals about 12 pixels tall and centred like a drawn line, in an
    image HEIGHT tall and as wide as it needs (a multiple of 4).
    """
    tall = bottom - top
    zoom = 12 / (tall / 1.3)  # ink rows span about 1.3 capital heights
    centre = (top + bottom) / 2
    y0, y1 = centre - 17 / zoom, centre + (HEIGHT - 17) / zoom
    x0, x1 = left - tall / 2, right + tall / 2
    # cut, padding with white where the box leaves the image
    rows = np.clip(np.arange(math.floor(y0), math.ceil(y1)), -1, grey.shape[0])
    cols = np.clip(np.arange(math.floor(x0), math.ceil(x1)), -1, grey.shape[1])
    padded = np.pad(grey, 1, constant_values=1.0)
    crop = torch.from_numpy(np.ascontiguousarray(padded[rows + 1][:, cols + 1]))[None, None]
    width = max(32, round(crop.shape[3] * HEIGHT / crop.shape[2] / 4) * 4)
    fitted = F.interpolate(crop, size=(HEIGHT, width), mode="bilinear", antialias=True, align_corners=False)
    return fitted[0, 0].numpy()


# ---- Labelled lines from --data ------------------------------------------------


def read_labelled(source: Path) -> list[tuple[bytes, str, str]]:
    """(image bytes, name, text) for each row of the metadata file in a ZIP or folder."""
    if source.is_dir():
        names = [p.relative_to(source).as_posix() for p in source.glob("**/*") if p.name.lower() in METADATA_FILES]

        def exists(name: str) -> bool:
            return (source / name).is_file()

        def fetch(name: str) -> bytes:
            return (source / name).read_bytes()

    elif zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as archive:
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
        present = set(names)
        exists = present.__contains__

        def fetch(name: str) -> bytes:
            with zipfile.ZipFile(source) as archive:
                return archive.read(name)

    else:
        raise ValueError(f"{source} isn't a ZIP or a folder")
    metadata = sorted(
        (n for n in names if posixpath.basename(n).lower() in METADATA_FILES and "__MACOSX" not in n),
        key=lambda n: (n.count("/"), METADATA_FILES.index(posixpath.basename(n).lower())),
    )
    if not metadata:
        raise ValueError(f"{source} has no metadata.jsonl or metadata.csv")
    text = fetch(metadata[0]).decode("utf-8-sig")  # -sig: Excel starts CSV files with a byte-order mark
    if metadata[0].lower().endswith(".jsonl"):
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
    else:
        records = list(csv.DictReader(io.StringIO(text)))
    base, rows = posixpath.dirname(metadata[0]), []
    for number, record in enumerate(records, 1):
        image = next((record[key] for key in IMAGE_KEYS if record.get(key)), None)
        label = next((record[key] for key in TEXT_KEYS if record.get(key) is not None), None)
        if image is None or label is None:
            raise ValueError(f"row {number} of {metadata[0]} needs a file_name and a text")
        member = posixpath.normpath(posixpath.join(base, str(image)))
        if exists(member):
            rows.append((fetch(member), member, " ".join(str(label).split())))
    log(f"{source}: {len(rows)} labelled line(s), {len(records) - len(rows)} row(s) without their image")
    return rows


def load_data(sources: list[str], seed: int) -> tuple[list, list, str]:
    """
    Labelled lines from --data, fitted like drawn ones: (training, held-out,
    extra characters), each line as (ink uint8 HEIGHT x WIDTH, text).
    """
    lines, skipped = [], 0
    for source in sources:
        for data, name, text in read_labelled(Path(source)):
            try:
                grey = read_image(data)
            except Exception as exc:  # noqa: BLE001 - one bad image shouldn't stop the rest
                log(f"Skipping {name}: {exc}")
                skipped += 1
                continue
            found = find_lines(grey)
            if not text or len(text) > 2 * MAX_TEXT or not found:
                skipped += 1
                continue
            tops, bottoms, lefts, rights = zip(*found, strict=True)
            box = (min(tops), max(bottoms), min(lefts), max(rights))
            line = torch.from_numpy(fit_line(grey, *box))
            if line.shape[1] > WIDTH:  # squeeze a long line to the model's width
                line = F.interpolate(line[None, None], size=(HEIGHT, WIDTH), mode="area")[0, 0]
            ink = np.zeros((HEIGHT, WIDTH), np.uint8)
            ink[:, : line.shape[1]] = ((1 - line.numpy()).clip(0, 1) * 255).astype(np.uint8)
            lines.append((ink, text))
    if skipped:
        log(f"Skipped {skipped} labelled line(s): unreadable, empty or over {2 * MAX_TEXT} characters")
    random.Random(seed).shuffle(lines)
    held_out = min(500, len(lines) // 10)
    extra = "".join(sorted(set("".join(text for _, text in lines)) - set(ASCII)))
    return lines[held_out:], lines[:held_out], extra


# ---- The model -------------------------------------------------------------------


class CRNN(nn.Module):
    """Convolutions down to one row of features per 4 pixels of width, then a two-way LSTM."""

    def __init__(self, classes: int) -> None:
        super().__init__()

        def block(inputs: int, outputs: int) -> list[nn.Module]:
            conv = nn.Conv2d(inputs, outputs, 3, padding=1, bias=False)
            return [conv, nn.BatchNorm2d(outputs), nn.ReLU(inplace=True)]

        self.features = nn.Sequential(
            *block(1, 64), nn.MaxPool2d(2),  # 16 x W/2
            *block(64, 128), nn.MaxPool2d(2),  # 8 x W/4
            *block(128, 256), *block(256, 256), nn.MaxPool2d((2, 1)),  # 4 x W/4
            *block(256, 384), *block(384, 384), nn.MaxPool2d((2, 1)),  # 2 x W/4
            nn.Conv2d(384, 384, (2, 1), bias=False), nn.BatchNorm2d(384), nn.ReLU(inplace=True),  # 1 x W/4
        )  # fmt: skip
        self.rnn = nn.LSTM(384, 256, num_layers=2, bidirectional=True, batch_first=True, dropout=0.1)
        self.head = nn.Linear(512, classes)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(n, 1, HEIGHT, width) -> (n, width / 4, classes) logits."""
        features = self.features(x).squeeze(2).transpose(1, 2)
        return self.head(self.rnn(features)[0])


def decode(indices: list[int], charset: str) -> str:
    """CTC's greedy reading: merge repeats, then drop blanks."""
    out, previous = [], 0
    for index in indices:
        if index != previous and index != 0:
            out.append(charset[index - 1])
        previous = index
    return "".join(out)


def read_line(logits: torch.Tensor, charset: str) -> tuple[str, float]:
    """
    decode() for one line's (steps, classes) logits, with the model's
    confidence: the mean probability it gave the characters it read.
    """
    probability, best = logits.float().softmax(-1).max(-1)
    out, sure, previous = [], [], 0
    for p, index in zip(probability.tolist(), best.tolist(), strict=True):
        if index != previous and index != 0:
            out.append(charset[index - 1])
            sure.append(p)
        previous = index
    return "".join(out), sum(sure) / len(sure) if sure else 0.0


def mostly_symbols(text: str) -> bool:
    """Under 30% of the characters, spaces aside, are letters or digits: rules, borders, dots and noise."""
    chars = [c for c in text if not c.isspace()]
    return sum(c.isalnum() for c in chars) < max(1, 0.3 * len(chars))


def doubt(text: str, confidence: float, min_confidence: float) -> str | None:
    """Why --read should leave out a line it has read, or None to keep it."""
    if not text.strip():
        return "nothing read"
    if confidence < min_confidence:
        return f"unsure: confidence under {min_confidence}"
    if mostly_symbols(text):
        return "mostly symbols, not words or numbers"
    return None


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance: the fewest characters inserted, deleted or changed to turn a into b."""
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


def evaluate(model: nn.Module, images: torch.Tensor, texts: list[str], charset: str) -> tuple[float, float, list[str]]:
    """Character error rate, the share of lines read exactly, and what was read."""
    model.eval()
    readings = []
    with torch.inference_mode():
        for start in range(0, len(images), 128):
            best = model(images[start : start + 128]).argmax(2).tolist()
            readings += [decode(row, charset) for row in best]
    model.train()
    errors = sum(edit_distance(read, text) for read, text in zip(readings, texts, strict=True))
    exact = sum(read == text for read, text in zip(readings, texts, strict=True))
    return errors / max(1, sum(len(t) for t in texts)), exact / max(1, len(texts)), readings


def learning_rate(step: int, steps: int, peak: float) -> float:
    """A linear warm-up over the first 2% of steps, then a cosine decay to a twentieth of the peak."""
    warmup = max(1, steps // 50)
    if step < warmup:
        return peak * (step + 1) / warmup
    progress = (step - warmup) / max(1, steps - warmup)
    return peak * (0.05 + 0.475 * (1 + math.cos(math.pi * progress)))


def describe_device(device: torch.device) -> dict:
    info = {
        "device": str(device),
        "torch": torch.__version__,
        "cuda_build": torch.version.cuda,
        "hip_build": getattr(torch.version, "hip", None),  # set on ROCm (AMD) builds
    }
    if device.type == "cuda":
        props = torch.cuda.get_device_properties(device)
        info.update(
            name=props.name,
            compute_capability=f"{props.major}.{props.minor}",
            memory_gib=round(props.total_memory / 2**30, 1),
        )
    return info


# ---- Training and reading ------------------------------------------------------


def train(args: argparse.Namespace) -> None:
    report_progress(0)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    info = describe_device(device)
    backend = f"HIP {info['hip_build']}" if info["hip_build"] else f"CUDA build {info['cuda_build']}"
    log(f"cuda: {torch.cuda.is_available()}  torch {info['torch']}  {backend}")
    if device.type == "cuda":
        log(f"GPU: {info['name']}, compute capability {info['compute_capability']}, {info['memory_gib']} GiB")
        torch.backends.cudnn.benchmark = True  # every batch has the same shape
        torch.backends.cuda.matmul.allow_tf32 = True
    elif not args.allow_cpu:
        sys.exit("No GPU visible to PyTorch, so this stops here (use --allow-cpu to run on the CPU anyway).")

    # 1. Data: the fonts drawn once, your lines if any, and fixed validation lines
    started = time.perf_counter()
    atlas = build_atlas()
    real_train, real_val, extra = load_data(args.data, args.seed) if args.data else ([], [], "")
    charset = ASCII + extra
    real_count = round(args.batch_size * args.real_fraction) if real_train else 0
    val = [make_batch(atlas, f"{args.seed}:val", i, 64) for i in range(args.val_lines // 64)]
    cpu = torch.device("cpu")
    val_images = torch.cat([to_input(batch, cpu) for batch in val]).to(device)  # the same on every PC
    val_texts = [text for batch in val for text in batch["texts"]]
    if real_val:
        real_images = torch.from_numpy(np.stack([ink for ink, _ in real_val])).float().div(255)
        real_images = (1 - real_images).sub(0.5).div(0.5).unsqueeze(1).to(device)
        real_texts = [text for _, text in real_val]
    log(
        f"Drew {len(FONT_NAMES)} fonts in {len(WEIGHTS)} weights and {len(val_texts)} validation lines in "
        f"{time.perf_counter() - started:.0f} s; {len(real_train)} of your lines to train on, {len(real_val)} held out"
    )

    # 2. The model, and the state saved before if this job was moved here
    settings = {
        "steps": args.steps,
        "batch_size": args.batch_size,
        "lr": args.lr,
        "seed": args.seed,
        "charset": charset,
        "data_lines": len(real_train) + len(real_val),
        "real_count": real_count,
    }
    torch.manual_seed(args.seed)
    model = CRNN(len(charset) + 1).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    step, history = 0, []
    if CHECKPOINT.exists():
        try:
            state = torch.load(CHECKPOINT, map_location=device, weights_only=True)
        except Exception as exc:  # noqa: BLE001 - a broken checkpoint means starting again
            log(f"Ignoring a checkpoint that can't be read: {exc}")
            state = None
        if state and state["settings"] == settings:
            model.load_state_dict(state["model"])
            optimizer.load_state_dict(state["optimizer"])
            step, history = state["step"], state["history"]
            torch.set_rng_state(state["rng_cpu"].cpu())
            log(f"Resumed from the checkpoint at step {step} of {args.steps}")
        elif state:
            log("The checkpoint was saved with other settings, so training starts again")
    resumed_from = step
    log(f"Model: {sum(p.numel() for p in model.parameters()) / 1e6:.1f}M parameters, {len(charset)} characters")

    def save() -> None:
        CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
        state = {
            "settings": settings,
            "step": step,
            "model": model.state_dict(),
            "optimizer": optimizer.state_dict(),
            "history": history,
            "rng_cpu": torch.get_rng_state(),
        }
        partial = CHECKPOINT.with_name(CHECKPOINT.name + ".tmp")
        torch.save(state, partial)
        os.replace(partial, CHECKPOINT)
        write_whole(STEP_FILE, json.dumps({"step": step, "file": CHECKPOINT.name}).encode())

    def measure() -> dict:
        cer, exact, readings = evaluate(model, val_images, val_texts, charset)
        entry = {"step": step, "cer": round(cer, 4), "exact_lines": round(exact, 4)}
        note = f"Step {step}: character error rate {cer:.2%}, {exact:.1%} of validation lines exactly right"
        if real_val:
            real_cer, real_exact, _ = evaluate(model, real_images, real_texts, charset)
            entry.update(cer_yours=round(real_cer, 4), exact_lines_yours=round(real_exact, 4))
            note += f"; on your lines {real_cer:.2%} and {real_exact:.1%}"
        log(note)
        history.append(entry)
        return {"readings": readings, **entry}

    # 3. Training
    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)
    index = {char: i + 1 for i, char in enumerate(charset)}
    batches = Batches(atlas, str(args.seed), step, args.batch_size, real_train, real_count)
    log_every = max(1, min(100, args.steps // 50))
    window, bad_steps, last_save, train_started = [], 0, time.monotonic(), time.perf_counter()
    model.train()
    while step < args.steps:
        if step % args.eval_every == 0 and not any(h.get("step") == step and "cer" in h for h in history):
            measure()
        step_started = time.perf_counter()
        batch = batches.next()
        images = to_input(batch, device)
        targets = torch.tensor([index[c] for text in batch["texts"] for c in text], dtype=torch.long, device=device)
        lengths = torch.tensor([len(text) for text in batch["texts"]], dtype=torch.long)
        for group in optimizer.param_groups:
            group["lr"] = learning_rate(step, args.steps, args.lr)
        logits = model(images)
        steps_out = torch.full((len(images),), logits.shape[1], dtype=torch.long)
        loss = F.ctc_loss(
            logits.float().log_softmax(2).transpose(0, 1), targets, steps_out, lengths, blank=0, zero_infinity=True
        )
        optimizer.zero_grad(set_to_none=True)
        if not math.isfinite(value := loss.item()):  # a step on a NaN loss would spoil the weights
            bad_steps += 1
            log(f"Step {step + 1}: the loss is {value}, so the step is skipped")
            if bad_steps >= 10:
                save()
                sys.exit("Stopped: the loss was NaN or infinite 10 steps in a row. Try a lower --lr.")
            step += 1
            continue
        bad_steps = 0
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
        optimizer.step()
        step += 1
        window.append((value, time.perf_counter() - step_started))
        if step % log_every == 0 or step == args.steps:
            seconds = sum(s for _, s in window) / len(window)
            entry = {
                "step": step,
                "loss": round(sum(v for v, _ in window) / len(window), 4),
                "lr": float(f"{learning_rate(step - 1, args.steps, args.lr):.3g}"),
                "seconds_per_step": round(seconds, 4),
            }
            history.append(entry)
            log(
                f"Step {step}/{args.steps}: loss {entry['loss']:.4f}, lr {entry['lr']:.2e}, "
                f"{1000 * seconds:.0f} ms/step ({args.batch_size / seconds:,.0f} lines/s), "
                f"about {(args.steps - step) * seconds / 60:.0f} min to go"
            )
            window = []
        report_progress(min(99, 100 * step / args.steps))
        if time.monotonic() - last_save >= args.save_seconds:
            save()
            last_save = time.monotonic()
            log(f"Checkpoint saved at step {step}")
    training_seconds = time.perf_counter() - train_started
    final = measure()
    save()

    # 4. Results
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    model_path = OUTPUT_DIR / "model.pt"
    bundle = {"format": "idlecloud-ocr/1", "charset": charset, "height": HEIGHT, "model": model.state_dict()}
    torch.save(bundle, model_path)
    shown = ((val_images[:16, 0].cpu().numpy() * 0.5 + 0.5) * 255).clip(0, 255).astype(np.uint8)
    write_png(OUTPUT_DIR / "samples.png", np.concatenate(list(shown), 0))
    with (OUTPUT_DIR / "samples.jsonl").open("w", encoding="utf-8") as lines:
        for number, (text, read) in enumerate(zip(val_texts[:64], final["readings"][:64], strict=True)):
            lines.write(json.dumps({"line": number, "text": text, "read": read, "right": read == text}) + "\n")
    metrics = {
        "gpu": info,
        "settings": settings,
        "parameters": sum(p.numel() for p in model.parameters()),
        "cer": final["cer"],
        "exact_lines": final["exact_lines"],
        "history": history,
        "this_run": {
            "resumed_from_step": resumed_from,
            "training_seconds": round(training_seconds, 1),
            "steps": args.steps - resumed_from,
        },
    }
    if "cer_yours" in final:
        metrics.update(cer_yours=final["cer_yours"], exact_lines_yours=final["exact_lines_yours"])
    if device.type == "cuda":
        metrics["this_run"]["peak_gpu_memory_mib"] = round(torch.cuda.max_memory_allocated(device) / 2**20)
    (OUTPUT_DIR / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    report_progress(100)
    size = model_path.stat().st_size / 2**20
    log(f"Saved {model_path} ({size:.0f} MiB). Read with it: python train_ocr.py --read model.pt page.png")


def read(args: argparse.Namespace) -> None:
    """
    Reads each image's lines of text with a trained model. The lines it keeps
    go to <image>.txt; every band of ink it found goes to <image>.lines.json,
    with its box, what was read, the confidence and the reason for leaving it
    out, if any.
    """
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    try:
        bundle = torch.load(args.read, map_location=device, weights_only=True)
    except Exception:  # noqa: BLE001 - any file that isn't one of ours
        bundle = None
    if not isinstance(bundle, dict) or bundle.get("format") != "idlecloud-ocr/1":
        sys.exit(f"{args.read} isn't a model saved by train_ocr.py (output/model.pt)")
    charset = bundle["charset"]
    model = CRNN(len(charset) + 1).to(device)
    model.load_state_dict(bundle["model"])
    model.eval()
    paths = [Path(p) for p in args.images] or sorted(
        p for p in Path(".").iterdir() if p.suffix.lower() in IMAGE_SUFFIXES and p.name != "samples.png"
    )
    if not paths:
        sys.exit("No images to read: name them, e.g. python train_ocr.py --read model.pt page.png")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    for path in paths:
        try:
            grey = read_image(path.read_bytes())
        except Exception as exc:  # noqa: BLE001 - one bad image shouldn't stop the rest
            log(f"Skipping {path}: {exc}")
            continue
        lines = []
        with torch.inference_mode():
            for box, reason in page_lines(grey):
                entry = dict(zip(("top", "bottom", "left", "right"), box, strict=True))
                if reason is None or args.keep_all:
                    line = torch.from_numpy(fit_line(grey, *box)).to(device)
                    text, confidence = read_line(model(line.sub(0.5).div(0.5)[None, None])[0], charset)
                    entry.update(text=text, confidence=round(confidence, 3))
                    reason = reason or doubt(text, confidence, args.min_confidence)
                entry["kept"] = reason is None or args.keep_all
                if reason is not None:
                    entry["reason"] = reason
                lines.append(entry)
        texts = [entry["text"] for entry in lines if entry["kept"]]
        (OUTPUT_DIR / f"{path.stem}.txt").write_text("".join(text + "\n" for text in texts), encoding="utf-8")
        report = {"image": path.name, "model": Path(args.read).name, "min_confidence": args.min_confidence,
                  "keep_all": args.keep_all, "lines": lines}
        (OUTPUT_DIR / f"{path.stem}.lines.json").write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n",
                                                            encoding="utf-8")
        left_out = len(lines) - len(texts)
        log(
            f"{path}: {len(texts)} line(s) kept of {len(lines)} found"
            + (f", {left_out} left out (reasons in {path.stem}.lines.json)" if left_out else "")
            + f", written to {OUTPUT_DIR / (path.stem + '.txt')}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("images", nargs="*", help="with --read: images to read (default: those here)")
    parser.add_argument("--read", metavar="MODEL", help="read images with a model saved by training (model.pt)")
    parser.add_argument("--steps", type=int, default=20000, help="training steps")
    parser.add_argument("--batch-size", type=int, default=64, help="lines per step")
    parser.add_argument("--lr", type=float, default=1e-3, help="peak learning rate")
    parser.add_argument("--data", nargs="*", default=[], help="ZIPs or folders of your own labelled lines")
    parser.add_argument("--real-fraction", type=float, default=0.5, help="share of each batch from --data")
    parser.add_argument("--val-lines", type=int, default=512, help="drawn lines to measure the CER on")
    parser.add_argument("--eval-every", type=int, default=1000, help="steps between CER measurements")
    parser.add_argument("--save-seconds", type=float, default=300, help="seconds between checkpoints")
    parser.add_argument(
        "--min-confidence", type=float, default=0.5, help="with --read: leave out lines read with less (0 to 1)"
    )
    parser.add_argument(
        "--keep-all", action="store_true", help="with --read: keep every band of ink, even logos and rules"
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--allow-cpu", action="store_true", help="train on the CPU if there is no GPU")
    args = parser.parse_args()
    if args.images and not args.read:
        parser.error("images are only read with --read MODEL")
    if min(args.steps, args.batch_size, args.eval_every) < 1 or args.val_lines < 64:
        parser.error("--steps, --batch-size and --eval-every must be positive, --val-lines at least 64")
    if not 0 <= args.real_fraction <= 1:
        parser.error("--real-fraction must be between 0 and 1")
    if not 0 <= args.min_confidence <= 1:
        parser.error("--min-confidence must be between 0 and 1")
    return args


def main() -> None:
    args = parse_args()
    if args.read:
        read(args)
    else:
        train(args)


# The Hershey fonts futural, futuram, rowmans, rowmand, timesr and timesi for
# printable ASCII, as JSON, compressed with LZMA and encoded in base 85.
# The Hershey Fonts were originally created by Dr. A. V. Hershey while working
# at the U. S. National Bureau of Standards. The format of the font data was
# originally created by James Hurt, Cognition, Inc. This copy comes from the
# Hershey-Fonts package (PyPI, MIT licence); the font data is public domain.
FONT_DATA = """
{Wp48S^xk9=GL@E0stWa8~^|S5YJf5;BEaH(Om#Nh=|9O9+Rc~62njIMD4|<h2as6@=WD;FIvel0uc0fxKljBK4zi0(J^M!-P@Vu
VDis*+JTy2b+TWU&N@kKoJDBp3SVckg8-y+@4PBLQG^S3*6)-XK#q=Mq+3XM0%38Sd2jZ8F?+<xq8Ha-x8P68KJq+DifyteI7QUw
WOR6;{v4yIbs!FiSjp1qE$<WLZzRB~6Z)R#*ZTtSzY24ANS*AcRPMr(3|nFjeeOs&OQ(2F=3pMxA1$L$0e{-42^E3Fc80Pm_9muh
Fwa~g((vpNI!ySm>GmlKu-4zlH6ts%Sp5-StN$&tye@6HgfVFz$sg4*0>eYMvb_d0g8z1*JzMqP9>I3<y>zuD#J~21`Im`19<ckL
U@G$ih&5+z^RP5}p6#7*K;A$2lSf=Ecf)@NXTxlHjTrUwcgv*%N8T)NKa9IC=3z~h+d#bMpELQ|-E`~qMUyslyXkK#ZKq<%8Wz9d
-Ut|1SjFmklf}4|LYrQ<@6;COJ<ime*;XG<@S1KvyTPB{+`>oB4E_DvExIyf)444siJcbFvtx6!Sb+wQZ{la{%l4!hf~5%XL-OoV
aSm8*A6nGYTg#A_1Do%0YMQa-nWQ+_Umr*eCn;Ctm(X>p5K#6vHeDkuWOGQ|X>k)=)BeX)LbaC2EpU^y9okfq4lW@Im|K?+n?(yE
$#iB?*pM9kaJ|_T-xa{De8;qv0nEKg<b>)Z%zXW@;|%;JKMQRC3omtT)s6r3{>|G8Zu*lO=XM;B5_}9MA50$f5f?>z4r_7XA!%ml
haO=mb^bZy0sL%lbfUQv2_@yqvyILlo_FPjVVzM?V`mQkq*7Y0zg>b8e2ugLecM38BrDOpaC_i!oM1;~R%O~F!;3(AlrZ&Z2iqhe
Z~l6@YT5Ft5KXnM7%20x3S>MYTG_)3s)VRdCglgXcy^p*Q#9gAABcZ7bMw@*OhPF(g2&Mnc+1GiUqI~Jq^Qp0GK?Q<qUbptgNxbM
83p06e{6Iuvuu7C=J`3Xxo=JeFekpcs^J20*YPr;5)7{QVl8;%UoP8TBDbm%Zxxs13()5?+%gLKkHFk}LLG3z)1F6`qRHurG630#
$K_FWLpyW_(u<mdL*<K0EFlL;2qD214nnt+6}Ui^kVA6yFXR~wOd(<xUk5x)Q_x;}Sl@-qwwxj|l!V98BPp*#E$l7}zoPXHVa=@r
HVEW!#0P%NreUBAfS@dXq;d7~jyvt$#GBfWDwSBWz%iT|^)bcJU?%sFIk)Wr|0yBtU%W+-XgUBqduWyvkc|NHsqe3f&c1==fO;GS
#UNHh$NbBFHtnp+jdDOOn)t0Yj!HE1rhY;|C<@hTD0=NBjCgWR-_~wagK4MFDk2m}g&&%eb_}rl1Ie{PGe>Cg{c=c%c)8lHKBqSN
*8(Kcy7sMssKvemQpSikn(xe8e{Wx2-=2wYOksceNx5N3GP*#(=Zb}%*#qv%Hu7Sf_V}jG(y|bpS(~QV2G8WihKWobh*#P@JxmTB
9*{NNKkV>v1x%bn#w~9O?iDr`ORG!_PX>EigA>WqZjnS!HC8OOq=b)zeFGpx-P-TH)&JLLdvdqmB&HNQuJr2It8|Uo0mAlz;np=K
zXoY0<%knEi-YOd^!dqT!_O;zJvoJ9y^=ui;LV2>7IZNY)_YiNOTr~&xWkBeBRhEL$&@{x^S-XI1zl&AJZi2Rz|u8+Ir2Zhqd8Nl
t1PCJ0}w+N(5pOht=XH+Mu7H1RTXZ_+Z18;*1~gsQur>KbRoBX<4ATA?+X9(ut`UcC1+-p$k7GnBn`3CL-`MagZgaX@?(x;`|9hA
MdsOjR8Fm?O}_``3b()|YUoc&;8=|r#s~@Bld{sa(u8|e%?hv_4piB+Z{WD}!?gFB-y~sIp{VahOm7HoHagF%d?ECEGPM98#>tc)
oH6L($E<jp`mF7}oz44T-vV``)0c3R>$vp{(|tU$;OC?*yp<baYid#r)wCFD%mM-S4cMA^X|u9@xk+>RiZtw;hgSr2QI+bSDRxw3
;24Zm8WplHef{Yy4#it>aDy@0FyN-4h*-fyQ^(FR#nx8;?NvAOC9~|7b)aDtiWm`SaU)I*z-@lg-n`?dntzy=3YiZ95SM!{!lI7F
21~opUG%+$J{k|I_x_Q}7DWb-1Md)&ZuORJjyLD*{<euiudbL5Eh6bjmRMfvnUJkPK$)`2hd=#p^CSJz#G8>#`T7Qaw-%<rt)m(e
!vyf38#Ka&+%>b$lk?=#X<_jfw1zUZgmL=Cov4+M>gbd!>P?X`*%vvX0MiF3r`0~LU-c|Kt1p%)8ywQ@j|u@-roLsthpI^<wG>ry
3g1~^PxR?w&AQ5`l1;Rv9^=~@#9NRcq9o~@o7~<ul6X%o*4}4-bEE9UswtT&dkY*<_57n^!xT#k{_#oMUmjExnWVhF<*I#NM@@Fb
A{PqUUH7BoFV}i)rg&-vv^bH2mCzsjrGN`5drL}DaZ}@IS(f~Eo}Upy1w4S~c9o~;?M52xR0e_Pqu<zS{x4-rF1D;?n8KsqPSq0j
7aEa@0$Cuiy<Y)y>KR*Mz;dk_m_&Zv!cT*2t5+GyC$~|hYdp&_x|ZphEIU|joE$=X{*rAbM<4$rK>Dr@wguZCZZJP*><6g&?tVNo
F?A<cL^KyT9F(+cLImd#iZ4-aqvS{FlHB6sMtHz(i(b4?B|A3Tt)lf8{1;-D{%QU&aKTr7)sOLjnVmtQA9u3O|HFG`3NZNwTW7@j
)&+lFpRb07ky%^@Ji|_Bo7JNAn1QOCKV8dH-ecJ;Ut-&Dl7#Do(%s(DW>i*yX4o|AoQCLI*fIhLDl=L#%VrGLz;{DEO3i2{z#4;m
pp@RP06@|lY<(#@Dzy|_Mw7yW;i&4V<>G`Zs?dfs@EWOMe-bWp?JDt{`ESaBiUReS_{CLe|5!VJi`Eq3`f`F$-%R!i&|0x(FeikV
6<mg%96MXP(c*QK4>bV5O2sajZwS|#_Mrcz_d}wgg4&678&|yuN}F*M={jjfUSN74&++PrNJJ6T6({{NnARFreFTP=#%K4lXm7f!
QZ5@?HYD|@@9J>-X2#>)F^p~r{#LD>mcX}(IiYm(L;USaXtyWA67{Hjh3?A$A38wZF9LWDyOUjNeyHPgQ6I;&?v`1_0h&v+Zg@2D
XLTEaiqM;^rs_VqYunw~V&BY6h69Ay6&zD#;T!+R0FePz)Wox;FyqY4@j(M5ebP*?fw(#){0aWs4g&ampn^6?KW!g>_U(h>B25GG
p%X0Vo?7If?>p*cychM7J47eH5aOr?oK!f$H2;8BE7dNvMX}B5-Xfngo?ba}Z$y(*(yqtCXlx5F>8oU@ebmKJOA(V|j^B7Hv&Q|X
)FO?wmq54`K2w7~l59KDn}bk_$C)jWCJ5PaIoGfxQA!d4zmXqJ-)xTG;}5Gh;zclzV#Ot=r$087w&~hPn5iLZ-PsY(qkI;oFr5$_
djQYU`CMp}uiF*SYp52{oTJ{48T$l5!G~|XLDpK*It$CnOpv$JN%?gDx^E*PZ-i~e(XF%yH6DDh8Ndhkw;v*W8UkKGczb&QKcubu
ort07^ehMz?^%{Jxg>1ojt_raO@e|Qi0$$(3C1<9iO|z&3LFVJCub#_=4+NrtpPYb`BF9mFsl^l6ywLPy}#hAw{e#|+178Ah^Uk(
5&VxRT;Y$_b-WDRMi{ui{2uqrE-o4HoyVWQP2WUfd<Z+fe26^pM73{mrfZP|sz)uLA9p3QCe6A6VP{G>p{0tZ++`sYDjJrYiJoYy
m;;26J|E3AH2wQfz>VSGCt54xmCI`R@+c$YIekWSQeX;0pV;p=6xwdrD0q6JjMF<=TqSesNtcUY5+)sDgT{L;7}NGN#n7cC-84(w
E9s6Mf|!lsXME!e)k%&MD-|%=)<{XB>nH<4e<&`}JTqrd#G@bn*4nn=|4DR9W{c-@V$cubi~nTc^M5I@@B88==bd0iouw#7Gmvkm
K$w5k{jO-Kd_U3!XMGi+d?pCE6|+4Xbr2H*ye3t|s1BHy(2+3BC30-Fcn+2MGzIHjZ*#&w;Y6K!x)XLCfzT=tg!QCzmZf2p>{+l2
@vi)#91YuKmE<Xu>Ip$ltUhMclBk6Z;7+$0;7pofnupdzR<ZO^D-${`Cdrt|8D%v0*?D8xIQ$_2JlyrFvG2%`;TNMj_C-1v^n2m2
qd&(@Rul1U+{iQOYwv45y%dFIn2kQF*O*7l!>fbIEo*l4m7|8?KoBhRn@@&Vlb&~9%qKF&hg?SGa5;(&XOj*8Px=E&8COAQ)svV2
#Z5ZyrbIntFu7h^tu6q8BYs_Pm)+ey&5#@Vzng2SA8W)Q$*t9}4q;+o2_2S|&h{&UQ+uaG@r%P(b7kRD2jlCGh~i^0-8eujo{2bh
hg1lQ$>ngmrQR_2J0RE9_*Q+UoN9hoRq7pk^i=3H^1>h=7O=)+7{zlYC58?9ci38gPQOE`RcogFqcB~D29r6o;E|~b>z6m9CY~S-
LH=>HuhlNu3Ma*9jvntkzugs$&uf2j?)-fmMY%Q8=}~1n?<;*S_B|_&*~iN7Mz!iIkaRbWA!!uIg91{Xs1eNdJ$;p}y~y(TYUz}k
;_&?t0JKAWeyJ4DcAA@vb*-&a{Y4X|`3(}0;FgiL5*NI2r8jd1Xl&D~?DF&5PEoE!UkpsuGg$211e}0<nq|+wo|c12{4~v}MgMW$
vvfu;1T}n@ccCYngJSaGbf5eQ5QX0))HYr4W+L;1J-FlH_FQzm%R0|4NM8!y=`d-ga^LjcSr)5lWk^IX17VS49-I@StZA!`fa0Ih
y=G76uN!Baes?^;;dpxwWGzb`GXY#5UFL6yngUtv)K;=xki=`87EZr@1m(8xuz2=@qaA4+-o%Vg(<IT_RF|pDj+d9&RR;cwI*#+5
@tdrA2{`~ppz~0P)|tqCsxH#egma>f{4NWk{KF9s@nwUw?|n1M$#=$lTzm`6UOoaGd{IgT9wZMwV)fbj`4DR`(Inys_brby`@l|x
?d3(Db)#bYowCg|)<tn?`gGEzm>EBeb9!2l%(z<4Eg^oop|gy#S+Vrp!ra>5rSe5U<x7N6j{g*RJS4s=w<a1?od`|L#U_#S&v<iK
IjA_`rqptBmJ>zLx&v8LRreczZ<H<}&b};e?;tU89f<nyby57Jx|XUIIw0Q(3tn?l88u3+7LR+^Z~&TYw@U%m;&9`)C@DoDyULN+
<E>2inD9%|%6g7{DuAcC+sPZ-8KX}|Int(5hSE_!Z22D-<C)fbZn)9YLflAgkwh|F=lNxAQ+@_XKZF01)Lse92CeTe8(J7%Tkhx`
fyB8|Cx>}~95ky#^^#_cUZ$LYisql&8xMspzj#gk2#n$|4KJp#>yyFiLO4gMoufSdwIqMO05AC7xG~J;&6r5rL?&2>nZW?Z)^kI_
IWLj%VA=)&9SROWw~3IVD-1s)W9tEIB_8R7xr<JL^^e_x;iSC;tJTkABXxQIerLhS=6D$==it9Lrl{GDIW5Ew)6Xg+y>@R3w;`UB
6lYxh`IFVmv}@TB$Gja&_)75L$9_~xjQfV*dZ!?&Yx=bfYzTRl1fedAe-Zy`7PHhHMSw=Tb(|`@gQH{tkS+Wv@VgV|Wo#*$tjjt1
;^MA<Dj4GEuX95b73Ap;LasmQwuUdL!8YQCtB*WZxJHt(qkq2;*Xpcostt`BdUHf#Xh|qlvu*LBB`Ti(ORJon1(ETs1$RmolNFHO
fvoFC?m$>57ZGPHNwheq7`&@OKeHwo-Y|NRUW8Eh#BJFF@f$;I-BMf&5?R2W3WreIBt|3LF$z(vFiTH-Q&w^HfY^q{v;a8YE7}_3
VM|<b7AW?D^9BU!R~-ou{|ywg2N&}`_iJwr=0V#|j7=!K_{^30u*z;PVRGi6dZVhAufVv=!2@1%0f~G^z1>a^sgB{MV(oh=(m~WH
P!5R3?|pc6AgK@@W1ODfBt$+`MN?aw;{2|Qe(_R0I%Wgc$Ht?p>jrVu%YX4Nea|ejV8^>yH%!hZipPu97)M*pV){QMPF=4R^f>2R
GLGyuKMiEf9od!A$R0N3W%(0me0s)jV-XV!b*nqJKu&-AlRe^SVTH{Y4y`O;Tf(X;68{ar<IBs2TDWUjFFSpr<x=yDjclK}2fQ&X
G3MILy*l3VzK9G0q!O(}GVK%Zj&4k9a8v`{ixXDKV=`*Y&W9&@*VCnTI{J{fStXy@kO|vS>;DyqKEv4RxYkSo#R7^m-bHDT#|b(P
YQO*elAg<VST>cu^4|7OFOWuFkx>#mB7ENT4C%&5KUB3)FG#uZltmJ@8I6d%udQC5dPlO|cJ<xGEp!f~4G5Bb(=!|BAN!&{-$<|!
;=fS8EAxU}E!R5Cxi)uvtqmLUhwn-+QBStc)&Q#WBQSiO>n9=P#RQBrQ*}_Pdk5`qNzA)<{eXV^$z6H*!~<7S%s27a<h`O;<&if$
Kpo9V>{&7M@^7lJO!8kAHRJoi;vemZwLxOwAsYkA>ojX(*TiSKJ#;=*L$HcF6<Smi{RpI<DE<Wq(l!E{pGrTdSF<f}<s{t9d<h!L
)Cv)_UD%_#e-wmV+=8c05Xj^Z9lh8&FX)`XAEM{ZPO$S%`i;>HxcbzZWg^H^zwgwSXLw!-jHrMo8K*T}2{HAX)}&VCM|XQ8?Nbu5
{DRh{1~(bjAa!N61s6uUp)>NRS(<9estp9}w;ytyZeyd5pCtEzx^YWknKy0}c5wUzEpa5E@U$HQKtFTdGZB;2vMwKEb>@iV^SAOl
UyqWaIo+7aVnK#>Usc(nRp81|eFTgtDtEmDP0*vsrj8z~4G4i-n$iwcRh({nIvd5L9FB#nv6A;>p6rIr`bMWPO1Li}A~Iv4u9#<U
pZ4NO9oB+|tDgYDbVt4z(RN}N4)9Z5`z3!77k5LMNva8sAsst~(tayX6*4<&sfu9|4?&8+BnGMU*T?695wj_%3>#7EdDAvkXy_{!
-`C%rA{DAt-^+^qS{ku)F=}MGN6i7^@#U$RSmvK7myywqQ>UDHMjMR2At|v1^_yHJ;Nu8UwX^!EhO52&)E7K$<zfcRpWwax+~pI<
T3=V7OKNHeP58co<Z=&z+2Z>1XG9=3VJ@-|K<eAxLJa}myM4`&J{W>ZoAni0S~*Tg(QR7fA5TE!Bm#GCdi6eE+a(YT<^Q#}#Wa8U
2FoY!BUs)s&261qE2N|{l#i4YhHJVK{(UKf2Z_~%e*vC$0vw0fwr#@y$Pjoy!c*}DUZ@((d};W`Kq#+p9wr%T+PI2KJj?D!;9388
^9aiECgW5XGD(ZpZWwPf=D}-Ol9^@@EYBj;?ey_X-4>Z_s5wG(f^_eFrh#pENVDFO{iSqOR!EwTc9X;fFD@??Cjx*5tl3Mah36;n
m|UY1RPaG~G;2u;)+cL(O-tv?bpHDHqTPuFE>^2)f=jpW1o)}W>IyH|Tt0#N{P!!$qcil(@I@_N9W{Ysrq<slsMp0|ZkoraXD<n1
o^#=?hXUY-Y+eoFD_|!#sD~IhpW;(`HEP24Nu9Y?<m*Hvj?~K7#O9VavIPcJLHKQghXdOg9Qm-$`RQm{7ny=Th~_|cr15y^P{k68
D^r{|@-2kCCZ7IPLifF5>nM2mPm&d^+cxnQVhx5$;C?(VYIEOD^pyNBCRP7GxSzLJG@$BkeSjMSirT`LB3e6?uyBQQJ<I@+RlAcI
dqJL$F-nXd(JPI#K;D`@6YOt#(7p$oG+7+&O=+Q*K4`5kazTJ8p5Of9^^1u&V#C=tA2}~nS{8ENz5+|e{D6NY*<5T$Z_1HJ2!IZj
9Mme?ML<zU%uc+hk&A2!?qK~s9T(`rZEQWe`^<u3xT&?g-Ci^uZ*|y|t`jWG!jhiqhkY!@1Xnc)#i$_>_Amh)D?NUzU*xAI7pf+}
v+3uQgX7<NJq$dn@h;;D6@*-up}6OYujAr0;P;ln7KBZb+Yyp&-`eZaNQySN__H{gZe}8?hEw&v`<MIjdX6FAx|xUFt2JQj$mVC+
AnGFV?50cHQ1wd-4ZMUWW;P_Px>2&NJ%)t<hX2t0x4rCPM^V8`vrch0{%ds3F%1QpSS#fO%3`*#%W5%j{52dhBNpD!nE!8A4=euV
sDj>y7(8C#<3e+mRUvr*CbZ39K`Bvh6unSLkz~%IKDo)TTQbf4j|6LCIt{VwFCi3{e6I8bsxjL<WD0H)uNB|(ew{HCj%KNErpN??
xGwBwsfV~A-%T7=L58M;)Wf+0fC0ARezc98Yfoo}6<(wjdr3AqT_x*ME<z@0j$(!r>>?;5Y}>B7{LB5Ywmn9<$eSEet+Gj7NVUJk
exql1Cu)Rbz)#5Wd`4Uv!AB3B?K*=>F-UV^CY~b^s=~g8f-ven>lArb$6Wb1w(4k!h=Mvq>cp)ZMk<}OntpC0bR2pZ@4+qO%1F{~
Hj_FqsH0h5x3L&`g)~g&=Lzw5;MrCyJPXcCI$0z0!Pf7*k_QPaQ^DGMLfhvRlWzG#S)qnFuP(V2lhYfEw^7zx!N`3wMq7dGqSiEY
-#Z!SG>Km8Fe;T^*CO{2OtAJVz-Vz_V+V9{XD;()1eD1}GbBvVyIn4e+2uC>l+nSBt10OQ3$c6Qy<&(jP={ev_gWzm^i+fdcp12t
Vo&Q!E=ixv_y{o+E8nn$aHVt+!+@IhZLA8lVHu~vh^}9ZHj~$r+|2)+)Om6YH`KtIgqX?4w5{M2LsT`&f%6m8HEN4A=xKmd`PR;Y
0xh$n%`3m=C6<9S(me0}C0aZ;QXJ@Rb$ISg268%r<%Yv0M5)&=RQJ&7Muf?`YuYz(9jnTKb6<YOKBlT3QX!O@Y@WoZP&SfI_?cHG
>t+kUz4GIh>JQbJHqu0Z00000Oj~6awlT4*00Hea{@Vcnb73(4vBYQl0ssI200dcD
"""

if __name__ == "__main__":
    main()
