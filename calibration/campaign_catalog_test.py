import unittest
from unittest.mock import Mock, call

from orchestrator.campaign_catalog import read_catalog


class CampaignCatalogTests(unittest.TestCase):
    def read_with(self, rows):
        client = Mock()
        client.call.side_effect = [
            {"bridge": "1.23.0", "campaign_catalog": 1},
            {"ok": True, "catalog_version": 1, "maps": rows},
        ]
        return client

    def test_loaded_modes_keep_identity_and_lobby_metadata(self):
        rows = [
            {"sid": "Pack/Lobby", "mode": 0, "lobby_sid": "Pack/Lobby", "lobby_role": "lobby"},
            {"sid": "Pack/Group/Submap", "mode": 0, "lobby_sid": "Pack/Lobby", "lobby_role": "member"},
            {"sid": "Pack/Group/Submap", "mode": 1},
            {"sid": "Pack/Group/SubmapD", "mode": 0},
        ]
        client = self.read_with(rows)
        self.assertEqual(read_catalog(client), {"catalog_version": 1, "bridge": "1.23.0", "maps": rows})
        self.assertEqual(client.call.call_args_list, [call("hello"), call("campaign_catalog")])

    def test_old_bridge_does_not_make_a_catalog_request(self):
        client = Mock()
        client.call.return_value = {"bridge": "1.22.1", "checkpoints": True}
        with self.assertRaisesRegex(ValueError, "不支持读取"):
            read_catalog(client)
        client.call.assert_called_once_with("hello")

    def test_empty_catalog_and_duplicate_native_identity_are_rejected(self):
        identity = {"sid": "Pack/Map", "mode": 0}
        for rows, message in (([], "未返回"), ([identity, identity], "重复"), ([{"sid": "Pack/Map", "mode": True}], "无效")):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, message):
                read_catalog(self.read_with(rows))
