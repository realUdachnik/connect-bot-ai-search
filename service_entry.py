"""systemd entry; credentials supplied to the unprivileged service by systemd."""

import os
import sys
from pathlib import Path

from run_connect import main

if __name__ == "__main__":
    if os.geteuid() == 0:
        raise SystemExit("Run as visionagent")
    os.umask(0o077)
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        key = (Path(directory) / "openrouter_api_key").read_text().strip()
        os.environ["OPENROUTER_API_KEY"] = key.removeprefix("OPENROUTER_API_KEY=").strip()
    sys.argv = ["run_connect.py", "telegram"]
    main()
