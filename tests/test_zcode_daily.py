import unittest
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import zcode_daily
import zcode_login


def fake(payload, status_code=200, content=b""):
    class FakeResponse:
        def __init__(self):
            self._payload = payload
            self.status_code = status_code
            self.content = content

        def json(self):
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload
    return FakeResponse()


def ok(plans=None):
    return fake({"code": 0, "data": {"plans": plans or []}})


def plan(plan_id="p1", priority=0, **overrides):
    row = {"plan_id": plan_id, "name": "套餐 " + plan_id, "priority": priority,
           "entitlements": [{"show_name": "额度", "unit_type": "credits", "grant_units": 1000,
                             "period": "daily"}]}
    row.update(overrides)
    return row


MARKETING = {"code": 0, "data": {"deliveries": [{
    "campaign_id": "camp-9",
    "priority": 7,
    "action": {"type": "claim_zcode_plan", "args": {"plan_id": "p-marketing"}},
    "zcode_plan": {"plan_id": "p-marketing", "name": "活动套餐"},
}]}}


class PlanSourceTests(unittest.TestCase):
    def test_billing_and_marketing_are_merged(self):
        with patch.object(zcode_daily, "preview", return_value=ok([plan("p-billing")])), \
                patch.object(zcode_daily, "request", return_value=fake(MARKETING)):
            billing = zcode_daily.query_billing_plans("jwt", "mid")
            marketing = zcode_daily.query_marketing_plans("jwt", "mid")
        self.assertEqual([p["plan_id"] for p in billing["plans"]], ["p-billing"])
        self.assertEqual([p["plan_id"] for p in marketing["plans"]], ["p-marketing"])
        self.assertEqual(marketing["plans"][0]["campaign_ids"], ["camp-9"])

    def test_marketing_only_exposes_plan_ids_named_by_a_claim_action(self):
        payload = {"code": 0, "data": {"deliveries": [{
            "campaign_id": "c1",
            "zcode_plan": {"plan_id": "p-not-claimable", "name": "展示用"},
        }]}}
        plans, error = zcode_daily.parse_marketing_plans(payload)
        self.assertEqual((plans, error), ([], ""))

    def test_missing_deliveries_is_an_error(self):
        _plans, error = zcode_daily.parse_marketing_plans({"code": 0, "data": {}})
        self.assertIn("失败", error)

    def test_expired_login_is_reported(self):
        with patch.object(zcode_daily, "preview", return_value=fake({}, 401)):
            self.assertIn("zcode_login.py", zcode_daily.query_billing_plans("jwt", "mid")["error"])

    def test_same_plan_from_both_sources_keeps_the_higher_priority(self):
        merged = zcode_daily.merge_plan_sources(
            [zcode_daily._normalize_plan(plan("p1", 1), "billing")],
            [zcode_daily._normalize_plan(plan("p1", 5), "marketing")])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["priority"], 5)
        self.assertEqual(merged[0]["sources"], ["billing", "marketing"])


class ClaimFlowTests(unittest.TestCase):
    def setUp(self):
        self.account = {"jwt": "jwt", "device_mid": "mid", "user_id": "u1", "captcha": ""}
        for target, kwargs in (("report_activation", {"return_value": (False, "已关闭")}),
                               ("query_marketing_plans", {"return_value": zcode_daily._source_result(True, [])})):
            patcher = patch.object(zcode_daily, target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_claim(self, billing, claim_response):
        with patch.object(zcode_daily, "query_billing_plans", return_value=billing), \
                patch.object(zcode_daily, "claim", return_value=claim_response) as claim, \
                patch.object(zcode_daily.time, "sleep"):
            result = zcode_daily.do_claim(self.account)
        return result, claim

    def test_no_plans_is_normal_and_not_pushed(self):
        result, claim = self.run_claim(zcode_daily._source_result(True, []), fake({}))
        self.assertEqual(result, (False, True, "当前没有可领取的套餐"))
        claim.assert_not_called()

    def test_successful_claim(self):
        billing = zcode_daily._source_result(True, [zcode_daily._normalize_plan(plan(), "billing")])
        result, claim = self.run_claim(billing, fake({"code": 0, "data": {"plan": {"plan_id": "p1"}}}))
        self.assertTrue(result[0] and result[1])
        self.assertIn("领取成功", result[2])
        self.assertEqual(claim.call_args.args[1], "p1")

    def test_already_claimed_code_is_treated_as_normal(self):
        billing = zcode_daily._source_result(True, [zcode_daily._normalize_plan(plan(), "billing")])
        result, _claim = self.run_claim(billing, fake({"code": 1003}))
        self.assertEqual(result[:2], (False, True))

    def test_captcha_required_is_a_failure_with_a_hint(self):
        billing = zcode_daily._source_result(True, [zcode_daily._normalize_plan(plan(), "billing")])
        result, _claim = self.run_claim(billing, fake({"code": 3007}))
        self.assertEqual(result[:2], (False, False))
        self.assertIn("X-Aliyun-Captcha-Verify-Param", result[2])

    def test_expired_plan_window_is_not_an_error(self):
        billing = zcode_daily._source_result(
            True, [zcode_daily._normalize_plan(plan(ends_at=1_000_000), "billing")])
        result, claim = self.run_claim(billing, fake({}))
        self.assertEqual(result[:2], (False, True))
        claim.assert_not_called()

    def test_highest_priority_wins(self):
        billing = zcode_daily._source_result(True, [
            zcode_daily._normalize_plan(plan("low", 1), "billing"),
            zcode_daily._normalize_plan(plan("high", 9), "billing")])
        _result, claim = self.run_claim(billing, fake({"code": 1003}))
        self.assertEqual(claim.call_args.args[1], "high")


class BalanceTests(unittest.TestCase):
    @staticmethod
    def bucket(show_name, remaining, unit="token"):
        return {"bucket_id": "b-%s" % show_name, "show_name": show_name, "unit_type": unit,
                "remaining_units": remaining}

    def test_remaining_units_are_summed_across_buckets(self):
        payload = {"code": 0, "data": {"balances": [
            self.bucket("GLM-5.4", 3000000),
            self.bucket("GLM-5.3-Flash", 5000000),
        ]}}
        with patch.object(zcode_daily, "request", return_value=fake(payload)):
            self.assertEqual(zcode_daily.plan_balance("jwt", "mid"), (8000000, "token"))

    def test_no_buckets_gives_a_zero_balance(self):
        payload = {"code": 0, "data": {"balances": []}}
        with patch.object(zcode_daily, "request", return_value=fake(payload)):
            self.assertEqual(zcode_daily.plan_balance("jwt", "mid"), (0, ""))

    def test_balance_is_unknown_when_request_fails(self):
        with patch.object(zcode_daily, "request", side_effect=RuntimeError("down")):
            self.assertIsNone(zcode_daily.plan_balance("jwt", "mid"))

    def test_balance_is_unknown_on_business_error(self):
        with patch.object(zcode_daily, "request", return_value=fake({"code": 3001, "msg": "参数错误"})):
            self.assertIsNone(zcode_daily.plan_balance("jwt", "mid"))

    def test_balance_note_text(self):
        payload = {"code": 0, "data": {"balances": [self.bucket("GLM-5.4", 3000000)]}}
        with patch.object(zcode_daily, "request", return_value=fake(payload)):
            self.assertEqual(zcode_daily.balance_note("jwt", "mid"), (3000000, "当前余额 3000000 token"))
        with patch.object(zcode_daily, "request", side_effect=RuntimeError("down")):
            self.assertEqual(zcode_daily.balance_note("jwt", "mid"), (None, "余额读取失败"))


class AccountAndHelperTests(unittest.TestCase):
    def test_account_line_formats(self):
        jwt = lambda tag: "eyJhbGciOiJIUzI1NiJ9.%s.sig" % tag   # 真实 JWT 的形态
        accounts = zcode_daily.parse_accounts(
            "主号|%s|mid-a\n%s|mid-b\n%s\ncn|%s||cap-1" % (jwt("a" * 30), jwt("b" * 30), jwt("c" * 30), jwt("d" * 30)))
        self.assertEqual([a["note"] for a in accounts], ["主号", "账号2", "账号3", "cn"])
        self.assertEqual(accounts[0]["device_mid"], "mid-a")
        self.assertEqual(accounts[1]["device_mid"], "mid-b")
        self.assertEqual(accounts[3]["captcha"], "cap-1")
        # 没给 device_mid 的账号会派生出一个固定 UUID；给了的原样保留
        self.assertTrue(all(len(accounts[i]["device_mid"]) == 36 for i in (2, 3)))

    def test_device_mid_is_stable_per_user(self):
        first = zcode_daily.stable_device_mid("jwt", "", "user-1")
        self.assertEqual(first, zcode_daily.stable_device_mid("jwt", "", "user-1"))
        self.assertNotEqual(first, zcode_daily.stable_device_mid("jwt", "", "user-2"))
        self.assertEqual(zcode_daily.stable_device_mid("jwt", "given", "user-1"), "given")

    def test_platform_header_on_this_host(self):
        self.assertIn("-", zcode_daily.client_platform())

    def test_interstitial_keeps_parameter_name_and_state(self):
        url = "https://bigmodel.cn/login?appId=x&redirect=https%3A%2F%2Fa%2Fb&state=s1"
        rebuilt = zcode_login.apply_interstitial(url)
        self.assertTrue(rebuilt.startswith("https://bigmodel.cn/login?appId=x&redirect="))
        self.assertTrue(rebuilt.endswith("&state=s1"))
        intl = "https://z.ai/login?redirect_uri=https%3A%2F%2Fa&state=s2"
        self.assertIn("redirect_uri=", zcode_login.apply_interstitial(intl))


class PushResultTests(unittest.TestCase):
    """推送结果要如实写进日志：发送失败不能显示成「未配置推送渠道」。"""

    def _run(self, module, feishu_result, feishu_configured, others):
        import contextlib
        import io as _io
        output = _io.StringIO()
        with patch.dict(module.os.environ, {"FEISHU_WEBHOOK": "https://example.invalid/hook" if feishu_configured else ""}),                 patch.object(module, "notify_feishu", return_value=feishu_result),                 patch.object(module, "notify_pushplus", return_value=False),                 patch.object(module, "notify_bark", return_value=False),                 patch.object(module, "notify_wecom", return_value=False),                 patch.object(module, "notify_dingtalk", return_value=False),                 patch.object(module, "log", side_effect=lambda message: print(message, file=output)),                 contextlib.redirect_stdout(output):
            module.notify_all("标题", "内容")
        return output.getvalue()

    def test_successful_push_is_reported(self):
        text = self._run(zcode_daily, True, True, ())
        self.assertIn("已推送：飞书", text)
        self.assertNotIn("推送失败", text)

    def test_failed_push_is_not_shown_as_unconfigured(self):
        text = self._run(zcode_daily, False, True, ())
        self.assertIn("推送失败：飞书", text)
        self.assertNotIn("未配置推送渠道", text)

    def test_no_channel_configured(self):
        text = self._run(zcode_daily, False, False, ())
        self.assertIn("未配置推送渠道", text)
        self.assertNotIn("推送失败", text)


if __name__ == "__main__":
    unittest.main()
