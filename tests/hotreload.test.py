#!/usr/bin/env python3
"""无感刷新回归：清单变化只重排已生效配置并热重载，不重启应用。

背景：以前清单变化后会重启 Clash Verge，实测断网约 4.4 秒。
现在改为合成新配置再热重载（PUT /configs 传 payload），连接不断。
这里用临时目录里的生成配置验证重排逻辑，不触碰真实内核。
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from clashctl import commands, setup_console

setup_console()


def _const(name, fallback=None):
    """模拟 Script.js 里的常量：MAX_POOLS 可被测试改写，其余取默认"""
    return CONST_OVERRIDES.get(name, fallback)


CONST_OVERRIDES = {}


def quiet(func, *args, **kwargs):
    """调用会打印进度的函数，但把输出吞掉，保持测试报告干净"""
    with redirect_stdout(io.StringIO()):
        return func(*args, **kwargs)


# 最小可用的生成配置：两个 url-test 池 + 一个 select 组
GENERATED = """mode: rule
mixed-port: 7897
proxies:
- name: HK fast
- name: HK slow
- name: HK third
- name: TW only
proxy-groups:
- name: 通用
  type: select
  proxies:
  - 香港池
  - 台湾池
- name: 香港池
  type: url-test
  proxies:
  - HK fast
  - HK slow
  - HK third
  url: https://www.gstatic.com/generate_204
- name: 台湾池
  type: url-test
  proxies:
  - TW only
  url: https://www.gstatic.com/generate_204
rules:
- MATCH,通用
"""


class PatchRunningConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.generated = Path(self.tmp.name) / "clash-verge.yaml"
        self.generated.write_text(GENERATED, encoding="utf-8")
        patcher = patch.object(commands.platform, "generated_config",
                               return_value=str(self.generated))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def members_of(text, group):
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.strip() == "- name: " + group:
                cursor = index + 1
                while "proxies:" not in lines[cursor]:
                    cursor += 1
                cursor += 1
                members = []
                while cursor < len(lines) and lines[cursor].startswith("  - "):
                    members.append(lines[cursor][4:].strip())
                    cursor += 1
                return members
        return []

    def test_reorders_when_latency_changes(self):
        """原本最慢的节点变快后应排到池首"""
        items = {
            "HK fast": ("HK", 900),
            "HK slow": ("HK", 500),
            "HK third": ("HK", 100),
            "TW only": ("TW", 200),
        }
        changed, patched = commands.patch_running_config(items)
        self.assertTrue(changed)
        self.assertEqual(self.members_of(patched, "香港池"),
                         ["HK third", "HK slow", "HK fast"])

    def test_keeps_order_when_unchanged(self):
        """清单顺序已正确时不应产生改动"""
        items = {
            "HK fast": ("HK", 100),
            "HK slow": ("HK", 500),
            "HK third": ("HK", 900),
            "TW only": ("TW", 200),
        }
        changed, patched = commands.patch_running_config(items)
        self.assertFalse(changed)
        self.assertEqual(self.members_of(patched, "香港池"),
                         ["HK fast", "HK slow", "HK third"])

    def test_drops_node_missing_from_manifest(self):
        """清单里没有的节点（探测失败）应从池里移除"""
        items = {
            "HK fast": ("HK", 100),
            "HK third": ("HK", 900),
            "TW only": ("TW", 200),
        }
        changed, patched = commands.patch_running_config(items)
        self.assertTrue(changed)
        self.assertNotIn("HK slow", self.members_of(patched, "香港池"))

    def test_preserves_select_groups_and_rules(self):
        """只动 url-test 组，select 组与规则原样保留"""
        items = {
            "HK fast": ("HK", 900),
            "HK slow": ("HK", 100),
            "HK third": ("HK", 500),
            "TW only": ("TW", 200),
        }
        _, patched = commands.patch_running_config(items)
        self.assertIn("- MATCH,通用", patched)
        self.assertEqual(self.members_of(patched, "通用"), ["香港池", "台湾池"])

    def test_pool_can_grow_to_capacity(self):
        """探测恢复的节点要能重新进池，不能只减不增"""
        self.generated.write_text(
            "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n  - HK fast\n"
            "  url: https://x\n", encoding="utf-8")
        items = {"HK fast": ("HK", 300), "HK slow": ("HK", 200), "HK third": ("HK", 100)}
        changed, patched = commands.patch_running_config(items)
        self.assertTrue(changed)
        self.assertEqual(self.members_of(patched, "香港池"),
                         ["HK third", "HK slow", "HK fast"])

    def test_skips_provider_group_without_escaping_block(self):
        """用 use: 的组要整块跳过，不能把下一个组的 proxies 当成自己的"""
        self.generated.write_text(
            "proxy-groups:\n- name: 机场组\n  type: url-test\n  use:\n  - provider1\n"
            "- name: 通用\n  type: select\n  proxies:\n  - DIRECT\n  - REJECT\n",
            encoding="utf-8")
        changed, patched = commands.patch_running_config({"HK fast": ("HK", 100)})
        self.assertFalse(changed)
        self.assertEqual(self.members_of(patched, "通用"), ["DIRECT", "REJECT"])
        self.assertIn("  use:\n  - provider1", patched)

    def test_quotes_names_that_look_like_yaml(self):
        """含 # 或 : 的节点名要加引号，否则会被截断或解析失败"""
        self.generated.write_text(
            "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n  - old\n"
            "  url: https://x\n", encoding="utf-8")
        items = {"HK #2 专线": ("HK", 100), "HK: a[b]": ("HK", 200)}
        _, patched = commands.patch_running_config(items)
        self.assertIn('  - "HK #2 专线"', patched)
        self.assertIn('  - "HK: a[b]"', patched)

    def test_keeps_plain_names_unquoted(self):
        """普通名字不要加引号，保持配置可读"""
        self.generated.write_text(
            "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n  - old\n"
            "  url: https://x\n", encoding="utf-8")
        _, patched = commands.patch_running_config({"韩国 A01 移动+联通 BGP低延迟优化": ("HK", 100)})
        self.assertIn("  - 韩国 A01 移动+联通 BGP低延迟优化\n", patched)

    def test_crlf_config_is_not_rewritten_forever(self):
        """CRLF 配置在内容无变化时不应被判为有改动"""
        self.generated.write_text(
            "proxy-groups:\r\n- name: 香港池\r\n  type: url-test\r\n"
            "  proxies:\r\n  - HK fast\r\n  url: https://x\r\n", encoding="utf-8", newline="")
        changed, _ = commands.patch_running_config({"HK fast": ("HK", 100)})
        self.assertFalse(changed)

    def test_dead_pool_falls_back_to_group_name(self):
        """成员全部失效时用组名反推地区，让恢复的节点能进池"""
        self.generated.write_text(
            "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n"
            "  - gone1\n  - gone2\n  url: https://x\n", encoding="utf-8")
        changed, patched = commands.patch_running_config({"HK new": ("HK", 100)})
        self.assertTrue(changed)
        self.assertEqual(self.members_of(patched, "香港池"), ["HK new"])

    def test_missing_generated_config_returns_empty(self):
        with patch.object(commands.platform, "generated_config",
                          return_value=str(Path(self.tmp.name) / "nope.yaml")):
            changed, patched = quiet(commands.patch_running_config, {"x": ("HK", 1)})
        self.assertFalse(changed)
        self.assertEqual(patched, "")


class ApplyLiveTests(unittest.TestCase):
    def test_hot_reload_success_message_has_no_restart(self):
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, "cfg: 1\n")), \
                patch.object(commands, "_live_mismatch", return_value=[]), \
                patch.object(commands.api, "current_mode", return_value="rule"), \
                patch.object(commands.api, "reload_config", return_value=(True, 204, "")):
            ok, message = commands.apply_live({})
        self.assertTrue(ok)
        self.assertIn("热重载", message)
        self.assertNotIn("重启", message)

    def test_hot_reload_failure_falls_back(self):
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, "cfg: 1\n")), \
                patch.object(commands, "_live_mismatch", return_value=[]), \
                patch.object(commands.api, "current_mode", return_value="rule"), \
                patch.object(commands.api, "reload_config", return_value=(False, 400, "bad")):
            ok, message = commands.apply_live({})
        self.assertFalse(ok)
        self.assertIn("重启", message)

    def test_empty_patch_never_reloads(self):
        """补丁为空时必须拒绝，不能把空内容推给内核（曾导致生成配置被清空）"""
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, "")), \
                patch.object(commands.api, "reload_config") as reload:
            ok, message = commands.apply_live({})
        self.assertFalse(ok)
        self.assertIn("重启", message)
        reload.assert_not_called()

    def test_whitespace_patch_never_reloads(self):
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, "   \n")), \
                patch.object(commands.api, "reload_config") as reload:
            ok, _ = commands.apply_live({})
        self.assertFalse(ok)
        reload.assert_not_called()

    def test_unreadable_config_reports_restart_needed(self):
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(False, "")):
            ok, message = commands.apply_live({})
        self.assertFalse(ok)
        self.assertIn("重启", message)


class RestructureTests(unittest.TestCase):
    def test_new_region_forces_restart(self):
        """清单里出现新地区且未建满池时，热重载表达不了，要回退重启"""
        with tempfile.TemporaryDirectory() as tmp:
            gen = Path(tmp) / "g.yaml"
            gen.write_text(
                "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n  - HK 1\n",
                encoding="utf-8")
            with patch.object(commands.platform, "generated_config", return_value=str(gen)), \
                    patch.object(commands, "_script_const", side_effect=_const), \
                    patch.object(commands, "_script_list", return_value=["HK"]):
                msg = commands._needs_restructure(
                    {"HK 1": ("HK", 1), "DE 1": ("DE", 2), "DE 2": ("DE", 3), "DE 3": ("DE", 4)})
        self.assertIn("DE", msg)

    def test_pool_cap_suppresses_restructure(self):
        """池已建满时，新地区不会成池，不需要重启"""
        items = {"HK 1": ("HK", 1), "HK 2": ("HK", 2), "HK 3": ("HK", 3),
                 "DE 1": ("DE", 4), "DE 2": ("DE", 5), "DE 3": ("DE", 6)}
        with tempfile.TemporaryDirectory() as tmp:
            gen = Path(tmp) / "g.yaml"
            # 已有一个香港池（3 个成员，与清单一致）
            gen.write_text(
                "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n"
                "  - HK 1\n  - HK 2\n  - HK 3\n", encoding="utf-8")
            with patch.object(commands.platform, "generated_config", return_value=str(gen)), \
                    patch.object(commands, "_script_const", side_effect=_const), \
                    patch.object(commands, "_script_list", return_value=["HK"]):
                CONST_OVERRIDES.clear()
                CONST_OVERRIDES["MAX_POOLS"] = 1
                try:
                    msg = commands._needs_restructure(items)
                finally:
                    CONST_OVERRIDES.clear()
        self.assertEqual(msg, "")


class YamlScalarTests(unittest.TestCase):
    def test_typed_literals_are_quoted(self):
        """YAML 会把这些当成 bool/null/数字，必须加引号保持字符串"""
        for value in ("no", "yes", "true", "false", "null", "~", "123", "1.5", "0"):
            out = commands._yaml_scalar(value)
            self.assertTrue(out.startswith('"'), "%s 应加引号，实际 %s" % (value, out))
            self.assertEqual(commands._unquote_yaml(out), value)

    def test_plain_names_stay_unquoted(self):
        for value in ("HK 1", "韩国 A01 移动+联通 BGP低延迟优化", "VIP6专属 A01"):
            self.assertEqual(commands._yaml_scalar(value), value)

    def test_quoted_round_trip(self):
        for value in ('a"b', 'a\\"b', "HK #2", "a: b", "a[b]", " 前后空格 "):
            self.assertEqual(commands._unquote_yaml(commands._yaml_scalar(value)), value)


class RestructureFalsePositiveTests(unittest.TestCase):
    def test_members_are_parsed_without_double_slice(self):
        """组名不含地区名时，只能靠成员反推；成员被二次切片就会误判为需要重启"""
        items = {"HK 1": ("HK", 100), "HK 2": ("HK", 200), "HK 3": ("HK", 300)}
        with tempfile.TemporaryDirectory() as tmp:
            gen = Path(tmp) / "g.yaml"
            # 组名刻意不含「香港」，堵住 _region_from_name 兜底
            gen.write_text(
                "proxy-groups:\n- name: PoolA\n  type: url-test\n  proxies:\n"
                "  - HK 1\n  - HK 2\n  - HK 3\n", encoding="utf-8")
            with patch.object(commands.platform, "generated_config", return_value=str(gen)), \
                    patch.object(commands, "_script_const", side_effect=_const), \
                    patch.object(commands, "_script_list", return_value=["HK"]):
                self.assertEqual(commands._needs_restructure(items), "")

    def test_matching_config_needs_no_restart(self):
        """配置已与清单一致时不能误判为需要重启（否则每次刷新都会断网）"""
        items = {"HK 1": ("HK", 100), "HK 2": ("HK", 200), "HK 3": ("HK", 300)}
        with tempfile.TemporaryDirectory() as tmp:
            gen = Path(tmp) / "g.yaml"
            gen.write_text(
                "proxy-groups:\n- name: 香港池\n  type: url-test\n  proxies:\n"
                "  - HK 1\n  - HK 2\n  - HK 3\n", encoding="utf-8")
            with patch.object(commands.platform, "generated_config", return_value=str(gen)), \
                    patch.object(commands, "_script_const", side_effect=_const), \
                    patch.object(commands, "_script_list", return_value=["HK"]):
                self.assertEqual(commands._needs_restructure(items), "")


class OtherGroupTests(unittest.TestCase):
    def test_stale_member_in_other_group_blocks_reload(self):
        """「其他」组有清单外节点时，热重载改不到，必须如实失败"""
        live = {"其他": {"type": "Selector", "all": ["gone", "仍存在", "DIRECT", "REJECT"]}}
        with patch.object(commands.api, "proxies", return_value=live):
            msg = commands._other_group_gap({"仍存在": ("HK", 100)})
        self.assertIn("gone", msg)

    def test_consistent_other_group_allows_reload(self):
        live = {"其他": {"type": "Selector", "all": ["A", "DIRECT", "REJECT"]}}
        with patch.object(commands.api, "proxies", return_value=live):
            self.assertEqual(commands._other_group_gap({"A": ("HK", 100)}), "")

    def test_unreachable_engine_does_not_block(self):
        with patch.object(commands.api, "proxies", side_effect=RuntimeError("down")):
            self.assertEqual(commands._other_group_gap({"A": ("HK", 100)}), "")


class RegionInferenceTests(unittest.TestCase):
    def test_group_name_wins_over_member_votes(self):
        """节点出口漂移时，组名应压过成员投票，避免误判为需要新建池"""
        items = {"HK 1": ("SG", 100), "HK 2": ("SG", 200), "HK 3": ("SG", 300)}
        self.assertEqual(commands._pool_region(["HK 1", "HK 2", "HK 3"], items, "香港池"), "HK")

    def test_region_name_covers_script_table(self):
        """地区名反查应来自 Script.js 的 REGION_NAME，而不是小表"""
        self.assertEqual(commands._region_from_name("菲律宾池"), "PH")

    def test_unknown_name_falls_back_to_votes(self):
        items = {"X 1": ("DE", 100), "X 2": ("DE", 200)}
        self.assertEqual(commands._pool_region(["X 1", "X 2"], items, "PoolA"), "DE")


class ModePreservationTests(unittest.TestCase):
    def test_payload_carries_live_mode(self):
        """整份 PUT 会让缺省项回落到文件值，必须显式带上当前模式"""
        cfg = "mode: rule\nmixed-port: 7897\nproxy-groups: []\n"
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, cfg)), \
                patch.object(commands, "_live_mismatch", return_value=["x"]), \
                patch.object(commands.api, "current_mode", return_value="global"), \
                patch.object(commands.api, "reload_config", return_value=(True, 204, "")) as reload:
            ok, _ = commands.apply_live({})
        self.assertTrue(ok)
        sent = reload.call_args.args[0]
        self.assertIn("mode: global", sent)
        self.assertNotIn("mode: rule", sent)

    def test_rule_mode_kept_as_is(self):
        cfg = "mode: global\nmixed-port: 7897\n"
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, cfg)), \
                patch.object(commands, "_live_mismatch", return_value=["x"]), \
                patch.object(commands.api, "current_mode", return_value="rule"), \
                patch.object(commands.api, "reload_config", return_value=(True, 204, "")) as reload:
            commands.apply_live({})
        self.assertIn("mode: rule", reload.call_args.args[0])

    def test_missing_mode_field_is_added(self):
        cfg = "mixed-port: 7897\n"
        with patch.object(commands, "_needs_restructure", return_value=""), \
                patch.object(commands, "_other_group_gap", return_value=""), \
                patch.object(commands, "patch_running_config", return_value=(True, cfg)), \
                patch.object(commands, "_live_mismatch", return_value=["x"]), \
                patch.object(commands.api, "current_mode", return_value="global"), \
                patch.object(commands.api, "reload_config", return_value=(True, 204, "")) as reload:
            commands.apply_live({})
        sent = reload.call_args.args[0]
        self.assertIn("mode: global", sent)
        self.assertIn("mixed-port: 7897", sent)


class LiveStateTests(unittest.TestCase):
    def test_mismatch_triggers_reload_even_when_file_unchanged(self):
        """运行态与文件不一致时不能因为「文件没变」就跳过重载"""
        patched = ("- name: 香港池\n  type: url-test\n  proxies:\n"
                   "  - HK fast\n  - HK slow\n")
        live = {"香港池": {"type": "URLTest", "all": ["HK slow", "HK fast"]}}
        with patch.object(commands.api, "proxies", return_value=live):
            self.assertEqual(commands._live_mismatch({}, patched), ["香港池"])

    def test_match_reports_no_mismatch(self):
        patched = ("- name: 香港池\n  type: url-test\n  proxies:\n"
                   "  - HK fast\n  - HK slow\n")
        live = {"香港池": {"type": "URLTest", "all": ["HK fast", "HK slow"]}}
        with patch.object(commands.api, "proxies", return_value=live):
            self.assertEqual(commands._live_mismatch({}, patched), [])

    def test_unreachable_engine_does_not_block_reload(self):
        with patch.object(commands.api, "proxies", side_effect=RuntimeError("down")):
            self.assertEqual(commands._live_mismatch({}, "x"), [])


if __name__ == "__main__":
    unittest.main()
