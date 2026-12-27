import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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


class TestForwarderUserBotWriteGuard(unittest.IsolatedAsyncioTestCase):
    async def test_allow_userbot_write_false_skips_userbot_copy(self):
        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("invalid media"))
        ub = MagicMock()
        ub.get_messages = AsyncMock(return_value=SimpleNamespace(id=1, media=None, text="hi"))
        ub.send_message = AsyncMock()

        fwd = Forwarder(
            bot=bot,
            userbot=ub,
            config={"allow_userbot_write": False},
            rate_limiter=MagicMock(),
        )
        res = await fwd._try_userbot_read_bot_forward(
            source_chat_id=-1001,
            msg_id=1,
            target_chat_id=-1002,
            mode="copy",
            topic_id=None,
        )
        self.assertIsNone(res)
        ub.send_message.assert_not_awaited()

    async def test_download_cap_skips_oversized_file(self):
        fwd = Forwarder(
            bot=MagicMock(),
            userbot=MagicMock(),
            config={"transfer": {"max_download_size_mb": 100}},
            rate_limiter=MagicMock(),
        )
        big_msg = SimpleNamespace(
            id=42,
            file=SimpleNamespace(size=200 * 1024 * 1024, name="big.mp4", ext=".mp4"),
            media=None,
        )
        path = await fwd.media.download_media_to_path(big_msg, ".")
        self.assertIsNone(path)


if __name__ == "__main__":
    unittest.main()
