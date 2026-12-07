"""生成通知接口 KEY 并写入运行时配置（config/secrets.yaml）。

- 用 secrets.token_hex(32) → 64 位十六进制随机串（256 bit 熵）
- 幂等：已有 notify_api_key 就不覆盖，除非传 --force
- 保留原文件的行尾风格（CRLF/LF）和 UTF-8 无 BOM
- 该文件是 gitignored 的运行时配置，不进版本库

用法：
    python scripts/gen_notify_key.py            # 生成并写入
    python scripts/gen_notify_key.py --force    # 强制重新生成
    python scripts/gen_notify_key.py --print    # 只打印，不写
"""
from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import env_paths  # noqa: E402

KEY_NAME = "notify_api_key"


def main() -> int:
    ap = argparse.ArgumentParser(description="生成通知接口 KEY")
    ap.add_argument("--force", action="store_true", help="已有 KEY 时强制覆盖")
    ap.add_argument("--print", dest="only_print", action="store_true",
                    help="只打印，不写文件")
    ap.add_argument("--secrets", type=Path, default=None,
                    help="secrets.yaml 路径（默认自动探测）")
    args = ap.parse_args()

    path = args.secrets or env_paths.secrets_path()
    if not path.exists():
        print(f"[FAIL] 找不到 {path}")
        print(f"       {env_paths.describe()}")
        return 1
    print(f"[path] {path}")

    raw = path.read_bytes()
    text = raw.decode("utf-8")
    lines = text.splitlines()
    existing = next(
        (l.split(":", 1)[1].strip().strip('"').strip("'")
         for l in lines if l.startswith(f"{KEY_NAME}:")),
        None,
    )

    if existing and not args.force:
        print(f"[skip] 已有 {KEY_NAME}，不覆盖（要重新生成加 --force）")
        print(f"       {KEY_NAME}: {existing}")
        return 0

    key = secrets.token_hex(32)

    if args.only_print:
        print(key)
        return 0

    nl = "\r\n" if b"\r\n" in raw else "\n"
    if existing:
        new_lines = [
            (f'{KEY_NAME}: "{key}"' if l.startswith(f"{KEY_NAME}:") else l)
            for l in lines
        ]
        new_text = nl.join(new_lines) + nl
    else:
        new_text = text.rstrip("\r\n") + nl + f'{KEY_NAME}: "{key}"' + nl

    path.write_bytes(new_text.encode("utf-8"))

    print(f"[ok] {KEY_NAME} 已写入 {path}")
    print(f"     值: {key}")
    print(f"     长度: {len(key)} 字符（256 bit 熵）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
