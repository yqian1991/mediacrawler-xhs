"""Apply cloud-safe XHS settings to the upstream config at image build time."""
from pathlib import Path
import sys

target = Path(sys.argv[1])
source = target.read_text(encoding="utf-8")

# Append overrides after upstream imports so they take precedence over defaults.
overrides = """

# Railway deployment overrides (maintained by mediacrawler-xhs).
import os as _railway_os
PLATFORM = "xhs"
HEADLESS = True
ENABLE_CDP_MODE = False
CDP_CONNECT_EXISTING = False
AUTO_CLOSE_BROWSER = True
ENABLE_IP_PROXY = False
COOKIES = _railway_os.environ.get("XHS_COOKIES", "")
KEYWORDS = _railway_os.environ.get("XHS_KEYWORDS", KEYWORDS)
CRAWLER_MAX_NOTES_COUNT = int(_railway_os.environ.get("XHS_MAX_NOTES", "10"))
MAX_CONCURRENCY_NUM = 1
ENABLE_GET_COMMENTS = False
ENABLE_GET_SUB_COMMENTS = False
ENABLE_GET_MEDIA = False
CRAWLER_MAX_SLEEP_SEC = 3
SAVE_DATA_OPTION = "jsonl"
SAVE_DATA_PATH = "/data/output"
USER_DATA_DIR = "/data/browser/%s_user_data_dir"
"""

if "Railway deployment overrides (maintained by mediacrawler-xhs)." not in source:
    target.write_text(source.rstrip() + "\n" + overrides, encoding="utf-8")
