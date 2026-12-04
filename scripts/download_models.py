#!/usr/bin/env python3
"""下载 Matting-Flash 所需 BiRefNet 权重与模型代码（默认从魔搭）。

默认源：https://modelscope.cn/models/ReSerendipity/Matting-Flash-BiRefNet
（MIT；HuggingFace ZhengPeng7/BiRefNet 的逐字节镜像，保留 from_pretrained 所需目录结构）。

权重不入库、不随安装包分发；本脚本仅在用户主动执行时联网。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEST = Path(os.environ.get("MATTING_WEIGHTS_DIR", str(PROJECT_ROOT / "weights")))

REPO_ID = "ReSerendipity/Matting-Flash-BiRefNet"
BASE_URL = f"https://modelscope.cn/models/{REPO_ID}/resolve/master"

MODEL_SHA256 = "9ab37426bf4de0567af6b5d21b16151357149139362e6e8992021b8ce356a154"

# 文件名 → 期望字节数（与魔搭镜像逐字节一致；model.safetensors 额外校验 SHA256）
FILES: dict[str, int] = {
    "config.json": 405,
    "BiRefNet_config.py": 298,
    "birefnet.py": 91896,
    "handler.py": 4762,
    "requirements.txt": 149,
    "model.safetensors": 444473596,
}

HF_HINT = (
    "魔搭不可达时，可改用 HuggingFace（需自行安装 huggingface_hub）：\n"
    "  python -c \"from huggingface_hub import snapshot_download; "
    "snapshot_download('ZhengPeng7/BiRefNet', local_dir='weights')\""
)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify(path: Path, name: str) -> None:
    expected_bytes = FILES[name]
    actual_bytes = path.stat().st_size
    if actual_bytes != expected_bytes:
        raise ValueError(f"字节数不匹配：{name} expected={expected_bytes} actual={actual_bytes}")
    if name == "model.safetensors":
        actual = sha256_of(path).lower()
        if actual != MODEL_SHA256:
            raise ValueError(f"SHA256 不匹配：{name} expected={MODEL_SHA256} actual={actual}")


def fetch(name: str, dest: Path) -> None:
    url = f"{BASE_URL}/{name}"
    target = dest / name
    tmp = target.with_suffix(target.suffix + ".part")

    def progress(block: int, block_size: int, total: int) -> None:
        if total > 0:
            pct = min(100, block * block_size * 100 // total)
            print(f"\r  {name} {pct}%", end="", flush=True)

    try:
        urllib.request.urlretrieve(url, tmp, reporthook=progress)
        print()
        verify(tmp, name)
        tmp.replace(target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 Matting-Flash BiRefNet 权重（魔搭）")
    parser.add_argument("--dest", default=str(DEFAULT_DEST), help="权重目录，默认 MATTING_WEIGHTS_DIR 或 weights/")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载并校验")
    parser.add_argument("--check", action="store_true", help="只检查本地文件，不联网")
    args = parser.parse_args()

    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    failed = False

    for name in FILES:
        target = dest / name
        if target.is_file() and not args.force:
            try:
                verify(target, name)
                print(f"[就绪] {target}")
            except Exception as exc:  # noqa: BLE001
                failed = True
                print(f"[异常] {target}：{exc}（用 --force 重下）", file=sys.stderr)
            continue
        if args.check:
            failed = True
            print(f"[缺失] {target}", file=sys.stderr)
            continue

        print(f"[下载] {BASE_URL}/{name}")
        try:
            fetch(name, dest)
            print(f"[完成] {target} ({target.stat().st_size / 1024 / 1024:.1f}MB)")
        except Exception as exc:  # noqa: BLE001
            failed = True
            print(f"[失败] {name}：{exc}", file=sys.stderr)

    if failed:
        print(f"\n{HF_HINT}", file=sys.stderr)
        return 1
    print(f"\n权重目录：{dest}\n提示：权重不入库、不随安装包分发；许可见 docs/MODELS.md。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
