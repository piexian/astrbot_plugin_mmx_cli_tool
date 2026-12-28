"""验证独立分发的存根与提供方声明一致。"""

import ast
import unittest

from tests.offline import OfflineTestCase
from pathlib import Path


class ServiceProtocolTests(OfflineTestCase):
    def test_standalone_stub_matches_runtime_contract(self):
        root = Path(__file__).resolve().parents[1]
        runtime = ast.parse((root / "service_protocol.py").read_text(encoding="utf-8"))
        stub = ast.parse(
            (root / "contract/minimax/__init__.pyi").read_text(encoding="utf-8")
        )

        # 存根独立分发，不需要宿主装饰器及其导入。
        runtime.body = [
            node
            for node in runtime.body
            if not (
                isinstance(node, ast.ImportFrom) and node.module == "astrbot.api.star"
            )
        ]
        protocol = next(
            node
            for node in runtime.body
            if isinstance(node, ast.ClassDef) and node.name == "MiniMaxProtocol"
        )
        self.assertEqual(
            [ast.unparse(item) for item in protocol.decorator_list],
            ["service_contract('minimax')"],
        )
        protocol.decorator_list.clear()
        self.assertMultiLineEqual(ast.unparse(runtime), ast.unparse(stub))
