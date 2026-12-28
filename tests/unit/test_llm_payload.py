"""无需宿主即可验证的推理字段策略。"""

from tests.offline import OfflineTestCase
from astrbot_plugin_mmx_cli_tool.mmx.llm_payload import ModelBody


class ModelBodyTests(OfflineTestCase):
    def test_model_body_rules(self):
        flash = "minimax-m3.1-flash"
        disabled = {"thinking": {"type": "disabled"}}
        alias = {"reasoning_effort": "max"}
        explicit = {"output_config": {"effort": "xhigh"}}
        generic = {"temperature": 0.3, "metadata": {"user": "u1"}, "max_tokens": 1024}
        for model, extra, level, expected in (
            (flash, {}, "invalid", {"output_config": {"effort": "default"}}),
            (flash, alias, "low", {"output_config": {"effort": "max"}}),
            (flash, {**alias, **explicit}, "low", explicit),
            (flash, {"output_config": {"keep": 1}}, "medium", {"output_config": {"effort": "medium", "keep": 1}}),
            ("minimax-m3", explicit, "max", {"thinking": {"type": "adaptive"}}),
            ("minimax-m3", {**disabled, **alias}, "max", disabled),
            ("custom", {**disabled, **alias, **explicit}, "low", {**disabled, **alias, **explicit}),
        ):
            with self.subTest(model=model, extra=extra):
                raw = {**extra, "safety": "keep-me"}
                body = ModelBody(model, raw, "fixture", self.fail)
                payload = generic.copy()
                if model == flash:
                    payload.update(disabled)
                if model == "minimax-m3":
                    payload.update(explicit)
                body.apply_m3(payload, False, lambda: level)
                self.assertEqual({**payload, **body.extra}, {**generic, **expected, "safety": "keep-me"})
                self.assertEqual(raw, {**extra, "safety": "keep-me"})

    def test_workbench_effort_is_read_per_request(self):
        body = ModelBody("minimax-m3.1-flash", {}, "fixture", self.fail)
        for level in ("default", "low", "medium", "high", "xhigh", "max", "low"):
            payload = {}
            body.apply_m3(payload, False, lambda: level)
            self.assertEqual(payload, {"output_config": {"effort": level}})

    def test_invalid_explicit_effort_warns_and_pins_default(self):
        for extra in (
            {"reasoning_effort": "tok-ultra"},
            {"output_config": {"effort": "tok-ultra"}, "reasoning_effort": "max"},
        ):
            warnings = []
            body = ModelBody("minimax-m3.1-flash", extra, "invalid-effort", warnings.append)
            payload = {}
            body.apply_m3(payload, False, lambda: "high")
            self.assertEqual(payload, {"output_config": {"effort": "default"}})
            self.assertNotIn("reasoning_effort", body.extra)
            message, = warnings
            self.assertIn("invalid-effort", message)
            self.assertIn("已回退 default", message)
            self.assertNotIn("ultra", message)
            self.assertNotIn("tok-", message)
