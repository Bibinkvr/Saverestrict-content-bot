import unittest
from unittest.mock import AsyncMock, MagicMock

from core.base_component import SyncComponentBase


class TestProgressUI(unittest.IsolatedAsyncioTestCase):
    def test_build_progress_bar(self):
        self.assertEqual(SyncComponentBase._build_progress_bar(0, 100, width=10), "[░░░░░░░░░░] 0.0%")
        self.assertEqual(SyncComponentBase._build_progress_bar(50, 100, width=10), "[█████░░░░░] 50.0%")
        self.assertEqual(SyncComponentBase._build_progress_bar(100, 100, width=10), "[██████████] 100.0%")
        self.assertEqual(SyncComponentBase._build_progress_bar(0, 0, width=10), "[░░░░░░░░░░] 0.0%")

    async def test_upsert_progress_sends_then_edits(self):
        bot = MagicMock()
        sent_msg = MagicMock()
        edited_msg = MagicMock()
        sent_msg.edit = AsyncMock(return_value=edited_msg)
        bot.send_message = AsyncMock(return_value=sent_msg)

        comp = SyncComponentBase(bot=bot, userbot=MagicMock(), db=MagicMock(), config={})
        msg = await comp._upsert_progress(None, 123, None, 10, "step 1")
        self.assertIs(msg, sent_msg)
        bot.send_message.assert_awaited_once()

        msg2 = await comp._upsert_progress(msg, 123, None, 10, "step 2")
        self.assertIs(msg2, edited_msg)
        sent_msg.edit.assert_awaited_once_with("step 2")


if __name__ == "__main__":
    unittest.main()
