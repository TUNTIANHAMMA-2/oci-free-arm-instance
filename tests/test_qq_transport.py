"""Official QQ endpoint and acknowledgement contract; no network."""
import unittest
from unittest.mock import patch
from scripts.notifications import QQSender


class QQTransportTests(unittest.TestCase):
    def test_current_official_api_and_proactive_message_receipt(self):
        sender = QQSender({'QQ_APP_ID': 'example', 'QQ_CLIENT_SECRET': 'secret', 'QQ_TARGET_ID': 'ABC123'})
        with patch.object(sender, '_post', side_effect=[{'access_token': 'token'}, {'id': 'message-123'}]) as post:
            self.assertEqual(sender('notification test'), {'message_id': 'message-123'})
        self.assertEqual(post.call_args_list[0].args[0], 'https://api.bot.qq.com/app/getAppAccessToken')
        self.assertEqual(post.call_args_list[1].args[0], 'https://api.bot.qq.com/v2/users/ABC123/messages')
        self.assertEqual(post.call_args_list[1].args[1]['msg_type'], 0)
        self.assertNotIn('msg_id', post.call_args_list[1].args[1])

    def test_absent_message_receipt_is_not_delivery(self):
        sender = QQSender({'QQ_APP_ID': 'example', 'QQ_CLIENT_SECRET': 'secret', 'QQ_TARGET_ID': 'ABC123'})
        with patch.object(sender, '_post', side_effect=[{'access_token': 'token'}, {}]):
            with self.assertRaisesRegex(ValueError, 'qq_receipt_missing'):
                sender('notification test')


if __name__ == '__main__':
    unittest.main()
