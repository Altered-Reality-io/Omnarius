"""Paper: a spec sheet for one asset, and QR labels to stick on them. The QR code is the
asset's page in Omnarius, so scanning a label on a desk opens the right record."""

from django.urls import reverse
from django.utils.safestring import mark_safe

LABEL_MAX = 300  # per print run
LABEL_SIZES = {  # key: (label, description)
    "sheet": ("Letter sheet", "30 per page, Avery 5160 and the like (2⅝ × 1 in)"),
    "roll": ("Label printer", "One per label, 2¼ × 1¼ in (Dymo 30334, Brother DK and the like)"),
}

try:
    import segno
except ImportError:  # optional: everything else prints without it
    segno = None


def asset_url(request, device):
    return request.build_absolute_uri(reverse("device", args=[device.pk]))


def qr_svg(text):
    """Inline SVG of a QR code for `text`, sized by the page's CSS; None without segno."""
    if segno is None:
        return None
    code = segno.make(text, error="m", micro=False)
    svg = code.svg_inline(scale=1, border=0, omitsize=True, dark="#000")
    return mark_safe(svg)  # segno's own markup; the text is encoded in the modules, not written out
