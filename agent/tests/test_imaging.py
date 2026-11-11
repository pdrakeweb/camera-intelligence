import io

from conftest import jpeg
from PIL import Image

from camera_intel_agent.imaging import ChangeDetector, contact_sheet, fit, load_image


def test_fit_downscales_only():
    big = Image.new("RGB", (4000, 2000))
    assert fit(big, 1280).size == (1280, 640)
    small = Image.new("RGB", (300, 200))
    assert fit(small, 1280) is small


def test_load_image_converts_to_rgb():
    buf = io.BytesIO()
    Image.new("RGBA", (10, 10)).save(buf, format="PNG")
    assert load_image(buf.getvalue()).mode == "RGB"


def test_contact_sheet_layout(gallery):
    data = contact_sheet(
        [("car_a", [gallery / "car-a.jpg"] * 3), ("car_b", [gallery / "car-b.jpg"])],
        tile_px=200,
        max_refs=2,
    )
    img = Image.open(io.BytesIO(data))
    assert img.size == (3 * 200, 150 + 20)  # 3 tiles (max 2 per entry), one row
    assert contact_sheet([("x", [])]) is None


def test_change_detector():
    d = ChangeDetector()
    a = load_image(jpeg((100, 100, 100)))
    b = load_image(jpeg((200, 200, 200)))
    assert d.score(a) == 1.0  # first frame
    assert d.score(a) < 0.01
    assert d.score(b) > 0.3
