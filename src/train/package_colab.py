"""Создать переносимый ноутбук с публичными данными из текущей версии Git."""
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
FILES = ["src/train/train_all.py", "src/train/split_data.py", "results/benchmark_v2.json"]
FILES += [f"data/dataset/{name}.jsonl" for name in
          ("algorithms", "github_code", "textbook_code", "textbook_pairs")]


def package(target):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.write(ROOT / name, name)
        archive.writestr("REVISION", revision)
    payload = base64.b64encode(buf.getvalue()).decode("ascii")
    notebook = json.loads((ROOT / "notebooks/colab_one_click.ipynb").read_text("utf8"))
    cell = notebook["cells"][-1]
    code = "".join(cell["source"])
    start = code.index("# BEGIN REPO")
    end = code.index("# END REPO") + len("# END REPO")
    setup = f"""import base64, io, tempfile, zipfile
repo = tempfile.mkdtemp(prefix="vp_colab_")
with zipfile.ZipFile(io.BytesIO(base64.b64decode("{payload}"))) as bundle:
    bundle.extractall(repo)
print("Git {revision}")"""
    code = (code[:start] + setup + code[end:]).replace("/content/visual-prolog-llm/src/", "$repo/src/")
    cell["source"] = code.splitlines(True)
    target.write_text(json.dumps(notebook, ensure_ascii=False, indent=1), encoding="utf8")


if __name__ == "__main__":
    package(Path(sys.argv[1] if len(sys.argv) > 1 else "vp_colab.ipynb"))
