import unittest

from bot.handler_common import extract_command_args, extract_tg_link


class TestHandlerCommon(unittest.TestCase):
    def test_extract_command_args_with_target_and_flags(self):
        self.assertEqual(
            extract_command_args("/sync https://t.me/src/1 @target_ch --forward"),
            ["https://t.me/src/1", "@target_ch"],
        )
        self.assertEqual(
            extract_command_args("/sync@mybot --forward https://t.me/src/1 -1001234567890"),
            ["https://t.me/src/1", "-1001234567890"],
        )

    def test_extract_command_args_single_arg_or_reply(self):
        self.assertEqual(
            extract_command_args("/monitor https://t.me/c/123/4"),
            ["https://t.me/c/123/4"],
        )
        self.assertEqual(extract_command_args("/takeout"), [])
        self.assertEqual(
            extract_tg_link("/sync https://t.me/src/1 https://t.me/tgt"),
            "https://t.me/src/1",
        )


if __name__ == "__main__":
    unittest.main()
