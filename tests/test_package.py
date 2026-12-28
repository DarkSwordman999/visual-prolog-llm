import ast
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from src.train.package_colab import FILES, package


class Bundle(unittest.TestCase):
    def test_notebook(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "colab.ipynb"
            package(target)
            cells = json.loads(target.read_text("utf8"))["cells"]
            [repository] = [
                cell for cell in cells if "repository" in cell["metadata"].get("tags", [])
            ]
            code = "".join(repository["source"])
        self.assertNotIn("git clone", code)
        self.assertNotIn("vp.train(", code)
        tree = ast.parse(
            "\n".join(line for line in code.splitlines() if not line.startswith("%"))
        )
        payload = max(
            (
                n.value
                for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ),
            key=len,
        )
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(payload))) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(set(archive.namelist()), set(FILES) | {"REVISION"})
            self.assertFalse(any("pfc" in name.lower() for name in archive.namelist()))
            self.assertEqual(
                len(json.loads(archive.read("results/benchmark_v2.json"))), 25
            )
