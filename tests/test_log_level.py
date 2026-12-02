import logging
import os
import unittest
from dchatroom.server import run


class LogLevelTests(unittest.TestCase):
    def test_default_is_quiet_and_env_overrides(self):
        old = os.environ.pop("AGENTCHATTR_LOG_LEVEL", None)
        try:
            self.assertEqual(run._log_level(), logging.WARNING)
            os.environ["AGENTCHATTR_LOG_LEVEL"] = "info"
            self.assertEqual(run._log_level(), logging.INFO)
            os.environ["AGENTCHATTR_LOG_LEVEL"] = "nonsense"
            self.assertEqual(run._log_level(), logging.WARNING)
        finally:
            os.environ.pop("AGENTCHATTR_LOG_LEVEL", None)
            if old is not None:
                os.environ["AGENTCHATTR_LOG_LEVEL"] = old


if __name__ == "__main__":
    unittest.main()
