"""Write a PDF of two black pages, as scanners make them, to standard output.

Page 1 holds a JPEG 2000 picture and page 2 a JBIG2 one.
"""

import io
import struct
import sys

import pymupdf
from PIL import Image, TiffImagePlugin

SIDE = 200


def jpeg2000() -> bytes:
    data = io.BytesIO()
    Image.new("L", (SIDE, SIDE), 0).save(data, "JPEG2000")
    return data.getvalue()


def jbig2() -> bytes:
    """One region coded as in a fax, which JBIG2 allows and Pillow can write."""

    fax = io.BytesIO()
    TiffImagePlugin.WRITE_LIBTIFF = True
    # Ones are white to Pillow and black to JBIG2.
    Image.new("1", (SIDE, SIDE), 1).save(fax, "TIFF", compression="group4")
    fax.seek(0)
    picture = Image.open(fax)
    start, length = picture.tag_v2[273][0], picture.tag_v2[279][0]
    coded = fax.getvalue()[start : start + length]

    def segment(number: int, kind: int, data: bytes) -> bytes:
        return struct.pack(">IBBBI", number, kind, 0, 1, len(data)) + data

    page = segment(0, 48, struct.pack(">IIIIBH", SIDE, SIDE, 0, 0, 0, 0))
    region = struct.pack(">IIIIB", SIDE, SIDE, 0, 0, 0) + b"\x01" + coded
    return page + segment(1, 38, region)


document = pymupdf.open()
for filter_name, data, bits in (
    ("JPXDecode", jpeg2000(), 8),
    ("JBIG2Decode", jbig2(), 1),
):
    page = document.new_page(width=300, height=300)
    picture = document.get_new_xref()
    document.update_object(
        picture,
        f"<</Type/XObject/Subtype/Image/Width {SIDE}/Height {SIDE}"
        f"/ColorSpace/DeviceGray/BitsPerComponent {bits}>>",
    )
    document.update_stream(picture, data, new=True, compress=False)
    document.xref_set_key(picture, "Filter", f"/{filter_name}")
    contents = document.get_new_xref()
    document.update_object(contents, "<<>>")
    document.update_stream(contents, b"q 300 0 0 300 0 0 cm /Scan Do Q")
    document.xref_set_key(page.xref, "Resources", f"<</XObject<</Scan {picture} 0 R>>>>")
    document.xref_set_key(page.xref, "Contents", f"{contents} 0 R")
sys.stdout.buffer.write(document.tobytes())
