"""One entry point; environment files are parsed as data, never executed."""

import argparse
import os
import runpy
import sys
from pathlib import Path

ALLOWED = {
    "OPENROUTER_API_KEY",
    "CONNECT_TELEGRAM_TOKEN",
    "CONNECT_TELEGRAM_ALLOWLIST",
    "CONNECT_TELEGRAM_ADMINS",
    "CONNECT_TELEGRAM_PUBLIC",
    "CONNECT_TELEGRAM_DAILY_LIMIT",
}


def load_environment(path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if key.strip() == "GOOGLE_API_KEY":
            continue  # Legacy configuration is ignored; never used as a fallback.
        if not sep or key.strip() not in ALLOWED:
            raise ValueError("Invalid configuration key")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if value:
            os.environ[key.strip()] = value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["demo", "web", "telegram"])
    parser.add_argument(
        "--env-file", type=Path, default=Path(__file__).resolve().parent / ".env"
    )
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Run the application as visionagent, or use launch.py --local")
    if args.mode != "demo":
        load_environment(args.env_file)
    if args.mode == "telegram":
        sys.argv = ["telegram_adapter.py", "--run"]
        runpy.run_module("telegram_adapter", run_name="__main__")
    else:
        if args.mode == "web" and not os.environ.get("OPENROUTER_API_KEY"):
            parser.error("OPENROUTER_API_KEY is required for live questions")
        sys.argv = ["local_web.py", "--port", str(args.port)] + (
            ["--live"] if args.mode == "web" else []
        )
        runpy.run_module("local_web", run_name="__main__")


if __name__ == "__main__":
    main()
