"""Connect an API agent to aiChat."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aichat.wrappers.wrapper_api import main


if __name__ == "__main__":
    main()
