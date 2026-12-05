"""Listing photos: fetch, pick, downscale and fingerprint them.

The photos show what an ad never mentions; pipeline/ai.PhotoMarkers asks a
vision model about them, and the cover's perceptual hash finds the same
listing on another source.

Nothing is written to disk. Images are downscaled in memory and sent inline as
data URLs, which every OpenAI-compatible vision backend accepts -- remote URLs
are not reliably fetched by all of them, and some portals refuse hotlinking.
"""

import base64
import io
import logging

import httpx

logger = logging.getLogger("dealcourier.realestate.images")

MAX_BYTES = 10 * 1024 * 1024
LONG_EDGE = 1024
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"}


def pick(urls: list[str], count: int) -> list[str]:
    """The cover photo, then evenly spaced through the rest of the gallery.

    Galleries are ordered by the advertiser: exterior and living room first,
    floor plans and the street last. Taking the first N would show the model
    the same flattering angle six times; spacing them covers the whole flat.
    """
    urls = [u for u in urls if u]
    if len(urls) <= count:
        return urls
    if count <= 1:
        return urls[:1]
    rest = urls[1:]
    step = len(rest) / (count - 1)
    return [urls[0]] + [rest[int(i * step)] for i in range(count - 1)]


def fetch(url: str, client: httpx.Client):
    """Download one image and return a Pillow image, or None."""
    from PIL import Image

    try:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    logger.debug(f"Image over {MAX_BYTES} bytes, skipped: {url[:100]}")
                    return None
                chunks.append(chunk)
        image = Image.open(io.BytesIO(b"".join(chunks)))
        image.load()
        return image.convert("RGB")
    except Exception as e:
        logger.debug(f"Image fetch failed for {url[:100]}: {e}")
        return None


def downscale(image):
    image = image.copy()
    image.thumbnail((LONG_EDGE, LONG_EDGE))
    return image


def to_data_url(image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=80, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


def dhash(image, size: int = 8) -> str:
    """64-bit difference hash as 16 hex chars. Robust to resizing and
    recompression, which is exactly what differs between two portals' copies
    of the same photo."""
    small = image.convert("L").resize((size + 1, size))
    pixels = list(small.tobytes())  # mode L: one byte per pixel
    bits = 0
    for row in range(size):
        for col in range(size):
            left = pixels[row * (size + 1) + col]
            right = pixels[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:016x}"


def load_gallery(urls: list[str], count: int) -> list:
    chosen = pick(urls, count)
    images = []
    with httpx.Client(timeout=15, headers=UA, follow_redirects=True) as client:
        for url in chosen:
            image = fetch(url, client)
            if image is not None:
                images.append(image)
    return images
