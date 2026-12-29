# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the engine reads of a file's bytes without decoding it: an image's size
in pixels, from its header."""

import struct
import zlib

import pytest

from crucible.content_types import image_dimensions


def _png(width: int, height: int) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + header + struct.pack(">I", zlib.crc32(b"IHDR" + header))


# The first bytes of 321 × 123 pictures as an image library writes them: as
# far as the header that holds the size, which is all that is read.
_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912"
    "130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0001108007b014103"
)
_JPEG_PROGRESSIVE = _JPEG.replace(b"\xff\xc0", b"\xff\xc2")
_WEBP_LOSSY = bytes.fromhex("5249464682000000574542505650382076000000300c009d012a41017b00")
_WEBP_LOSSLESS = bytes.fromhex("5249464624000000574542505650384c180000002f40811e100710111150")
_WEBP_EXTENDED = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x0a\x00\x00\x00" + b"\x00\x00\x00\x00" + (320).to_bytes(3, "little") + (122).to_bytes(3, "little")


@pytest.mark.parametrize(
    "data",
    [
        _png(321, 123),
        b"GIF89a" + struct.pack("<HH", 321, 123) + b"\x00" * 6,
        _JPEG,
        _JPEG_PROGRESSIVE,
        _WEBP_LOSSY,
        _WEBP_LOSSLESS,
        _WEBP_EXTENDED,
    ],
    ids=["png", "gif", "jpeg", "jpeg-progressive", "webp-lossy", "webp-lossless", "webp-extended"],
)
def test_the_size_in_pixels_is_read_from_the_header(data: bytes) -> None:
    assert image_dimensions(data) == (321, 123)


def test_a_huge_canvas_is_read_from_a_few_bytes() -> None:
    assert image_dimensions(_png(60000, 60000)) == (60000, 60000)


@pytest.mark.parametrize(
    "data",
    [b"", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff\xe0\x00", _JPEG[:60], b"RIFF\x00\x00\x00\x00WEBPVP8 ", b"%PDF-1.7"],
    ids=["empty", "png-cut", "jpeg-cut", "jpeg-no-frame", "webp-cut", "not-an-image"],
)
def test_a_header_that_does_not_read_gives_no_size(data: bytes) -> None:
    assert image_dimensions(data) is None
