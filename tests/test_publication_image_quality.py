"""Quality and privacy checks for the original-image publish path."""
from io import BytesIO
from random import Random
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image, PngImagePlugin

from fat_fish.external_platform.image_publication import (
    image_group_description, normalize_image, prepare_publication_image, unpack_images,
)
from fat_fish.gateway.publication_image import publication_image


def encoded(image, format="PNG", **options):
    out = BytesIO()
    image.save(out, format=format, **options)
    return out.getvalue()


class PublicationImageQualityTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_images_keep_source_bytes_order_and_digest(self):
        first = encoded(Image.new("RGB", (320, 200), "red"))
        second = encoded(Image.new("RGB", (200, 320), "blue"))
        urls = ("https://gchat.qpic.cn/original1", "https://gchat.qpic.cn/original2")
        component = type("Image", (), {})
        parts = []
        for url in urls:
            image = component()
            image.url = url
            image.file = "file:///C:/should-never-be-opened"
            parts.append(image)
        event = SimpleNamespace(get_messages=lambda: parts)
        with patch("fat_fish.gateway.publication_image.fetch_bytes", AsyncMock(side_effect=[first, second])) as fetch:
            result = await publication_image(event, "qq", lambda: True)
        self.assertEqual(unpack_images(result), (first, second))
        self.assertEqual([(a["width"], a["height"]) for a in image_group_description(result)], [(320, 200), (200, 320)])
        self.assertEqual([call.args[0] for call in fetch.await_args_list], list(urls))
        self.assertTrue(fetch.await_args_list[0].kwargs["allow_url"](urls[0]))
        self.assertFalse(fetch.await_args_list[0].kwargs["allow_url"]("https://qpic.cn.other.invalid/a"))

    def test_metadata_and_after_image_bytes_are_removed_without_scaling(self):
        image = Image.new("RGBA", (1400, 950), (12, 34, 56, 128))
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Comment", "private test marker")
        raw = encoded(image, pnginfo=metadata) + b"private test trailer"
        prepared = prepare_publication_image(raw)
        self.assertNotEqual(raw, prepared)
        self.assertNotIn(b"private test", prepared)
        with Image.open(BytesIO(prepared)) as loaded:
            self.assertEqual(loaded.size, image.size)
            self.assertEqual(loaded.tobytes(), image.tobytes())

    def test_jpeg_conversion_retains_full_allowed_resolution_and_orientation(self):
        image = Image.new("RGB", (1500, 1200), (23, 51, 114))
        exif = image.getexif()
        exif[274] = 6
        raw = encoded(image, "JPEG", exif=exif)
        prepared = prepare_publication_image(raw)
        with Image.open(BytesIO(prepared)) as loaded:
            self.assertEqual(loaded.format, "PNG")
            self.assertEqual(loaded.size, (1200, 1500))
            self.assertFalse(loaded.getexif())

    def test_lossless_resize_preserves_more_than_preview_fallback(self):
        pixels = Random(91).randbytes(1450 * 530 * 3)
        raw = encoded(Image.frombytes("RGB", (1450, 530), pixels))
        prepared = prepare_publication_image(raw)
        preview = normalize_image(raw)
        with Image.open(BytesIO(prepared)) as publication, Image.open(BytesIO(preview)) as preview_image:
            self.assertGreater(publication.width, preview_image.width)
            self.assertLessEqual(publication.width, 1600)
        self.assertLessEqual(len(prepared), 1024 * 1024)

    def test_corrupt_or_animated_input_is_rejected(self):
        raw = encoded(Image.new("RGB", (80, 80), "red"), save_all=True,
                      append_images=[Image.new("RGB", (80, 80), "blue")])
        with self.assertRaisesRegex(ValueError, "dimension or frame budget"):
            prepare_publication_image(raw)
        with self.assertRaisesRegex(ValueError, "Invalid publication image"):
            prepare_publication_image(b"invalid PNG")


if __name__ == "__main__":
    unittest.main()
