import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from telethon.tl.types import (
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from core.forwarder import Forwarder
from core.message_logic import (
    classify_media_type,
    is_allowed_media_type,
    resolve_caption,
)


def _make_video_msg(text="orig"):
    doc = SimpleNamespace(
        attributes=[DocumentAttributeVideo(duration=10, w=1280, h=720)],
        mime_type="video/mp4",
    )
    media = MagicMock(spec=MessageMediaDocument)
    media.document = doc
    return SimpleNamespace(media=media, text=text)


def _make_doc_msg(text="orig"):
    doc = SimpleNamespace(attributes=[], mime_type="application/pdf")
    media = MagicMock(spec=MessageMediaDocument)
    media.document = doc
    return SimpleNamespace(media=media, text=text)


def _make_photo_msg(text="orig"):
    media = MagicMock(spec=MessageMediaPhoto)
    return SimpleNamespace(media=media, text=text)


def _make_text_msg(text="hello"):
    return SimpleNamespace(media=None, text=text)


class TestForwardFilter(unittest.TestCase):
    def test_classify_and_allowed_media_type(self):
        v = _make_video_msg()
        d = _make_doc_msg()
        p = _make_photo_msg()
        t = _make_text_msg()

        self.assertEqual(classify_media_type(v), "video")
        self.assertEqual(classify_media_type(d), "document")
        self.assertEqual(classify_media_type(p), "photo")
        self.assertEqual(classify_media_type(t), "text")

        allowed = ["video", "file"]
        self.assertTrue(is_allowed_media_type(v, allowed))
        self.assertTrue(is_allowed_media_type(d, allowed))
        self.assertFalse(is_allowed_media_type(p, allowed))
        self.assertFalse(is_allowed_media_type(t, allowed))
        self.assertTrue(is_allowed_media_type(t, []))

    def test_resolve_caption_modes(self):
        self.assertEqual(resolve_caption("hello", "original", "x"), "hello")
        self.assertEqual(resolve_caption("hello", "none", "x"), "")
        self.assertEqual(resolve_caption("hello", "custom", "my cap"), "my cap")
        self.assertEqual(resolve_caption(None, "custom", ""), "")

    def test_forwarder_uses_filter_caption_config(self):
        fwd = Forwarder(
            bot=MagicMock(),
            userbot=MagicMock(),
            config={
                "forward_filter": {
                    "caption_mode": "custom",
                    "custom_caption": "Custom Tag",
                }
            },
            rate_limiter=MagicMock(),
        )
        self.assertEqual(fwd._format_caption("Original"), "Custom Tag")
        self.assertEqual(fwd.media.caption_mode, "custom")
        self.assertEqual(fwd.media.custom_caption, "Custom Tag")


if __name__ == "__main__":
    unittest.main()
