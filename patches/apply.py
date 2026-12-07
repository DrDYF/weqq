#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重打第三方适配器补丁：让 OneBot 标准画像用独立上传动作发文件。

插件升级会覆盖 profile.py，文件就发不出去，而且只报一句
「OneBot v11 标准模式不支持消息段: file」，很难联想到画像。升级完跑一下。

用法：
    python patches/apply.py             # 检查并按需打补丁
    python patches/apply.py --check     # 只检查，不改
    python patches/apply.py --maiibot "D:\\Github Apps\\MaiBot"

注意：三个画像（napcat / snowluma / onebot_v11）都含 split_file_upload，
必须只在 onebot_v11 那一段里改，否则会把 napcat 画像一起改坏。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

TARGET_REL = Path("plugins") / "maibot-team_snowluma-adapter" / "profile.py"
BLOCK_START = "ONEBOT_V11_PROFILE = ClientProfile("
BLOCK_END = "PROFILE_BY_TYPE"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--maiibot", default=os.environ.get("MAIBOT_HOME", r"D:\Github Apps\MaiBot"))
    parser.add_argument("--check", action="store_true", help="只检查，不改文件")
    args = parser.parse_args()

    path = Path(args.maiibot) / TARGET_REL
    if not path.is_file():
        sys.exit(f"找不到 {path}，确认 --maiibot 指向 MaiBot 目录")

    text = path.read_text(encoding="utf-8")
    if BLOCK_START not in text or BLOCK_END not in text:
        sys.exit(f"[失败] {path} 结构变了，找不到 ONEBOT_V11_PROFILE 段，人工看一眼")

    head, rest = text.split(BLOCK_START, 1)
    block, tail = rest.split(BLOCK_END, 1)

    if "split_file_upload=True" in block:
        print(f"[已打过] {path}")
        return 0
    if "split_file_upload=False" not in block:
        sys.exit("[失败] onebot_v11 段里没有 split_file_upload=False，结构可能变了")

    if args.check:
        print(f"[需重打] {path}")
        return 1

    block = block.replace("split_file_upload=False", "split_file_upload=True", 1)
    path.write_text(head + BLOCK_START + block + BLOCK_END + tail, encoding="utf-8")

    check = path.read_text(encoding="utf-8").split(BLOCK_START, 1)[1].split(BLOCK_END, 1)[0]
    if "split_file_upload=True" not in check:
        sys.exit("[失败] 替换后校验不通过")
    print(f"[已打补丁] {path}")
    print("重启 MaiBot 后生效。验证：发一个文件，日志里应出现 [文件] xxx，file_ref: ...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
