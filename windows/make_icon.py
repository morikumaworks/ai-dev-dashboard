"""Build an ICO containing antialiased RGBA PNGs."""
import math
from pathlib import Path
from struct import pack
import zlib


def chunk(kind, data):
    return pack(">I", len(data)) + kind + data + pack(">I", zlib.crc32(kind + data))


def png(size):
    small = size <= 24
    count = 3 if small else 5
    dots = []
    for i in range(count):
        angle = math.tau * i / count - 1
        dots.append((.61 * math.cos(angle), .61 * math.sin(angle),
                     (255, 190, 113) if not i else (67, 213, 193)))

    def color(x, y):
        radius = math.hypot(x, y)
        if radius > .97:
            return None
        if radius < .22:
            return (146, 247, 226)
        for dx, dy, rgb in dots:
            if math.hypot(x - dx, y - dy) < (.15 if small else .115):
                return rgb
        if abs(radius - .61) < (.055 if small else .032):
            return (65, 153, 157)
        return (20, 33, 42)

    samples = 8 if size <= 48 else 3
    coords = [[2 * (i + (j + .5) / samples) / size - 1 for j in range(samples)]
              for i in range(size)]
    rows = bytearray()
    for ys in coords:
        rows.append(0)
        for xs in coords:
            colors = [c for y in ys for x in xs if (c := color(x, y))]
            if colors:
                rows.extend(round(sum(channel) / len(colors)) for channel in zip(*colors))
                rows.append(round(255 * len(colors) / samples**2))
            else:
                rows.extend(bytes(4))
    header = pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def icon():
    sizes = (16, 24, 32, 48, 256)
    directory = pack("<HHH", 0, 1, len(sizes))
    images = b""
    for size in sizes:
        image = png(size)
        offset = 6 + 16 * len(sizes) + len(images)
        directory += pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(image), offset)
        images += image
    return directory + images


if __name__ == "__main__":
    Path(__file__).with_name("icon.ico").write_bytes(icon())
