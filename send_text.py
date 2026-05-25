from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from common import ROOT_DIR
from notifications import send_notifications


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="从 UTF-8 文本文件发送通知，避免终端管道编码损坏中文。")
    parser.add_argument("--file", required=True, help="UTF-8 文本文件路径")
    parser.add_argument("--timeout", type=int, default=15)
    return parser.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = parse_args()
    path = Path(args.file)
    if not path.is_absolute():
        path = ROOT_DIR / path
    message = path.read_text(encoding="utf-8")

    load_dotenv(ROOT_DIR / ".env")
    channels = send_notifications(message, timeout=args.timeout)
    print("SENT_CHANNELS=" + ",".join(channels))
    return 0 if channels else 1


if __name__ == "__main__":
    raise SystemExit(main())
