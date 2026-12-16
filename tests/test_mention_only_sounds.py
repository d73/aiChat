import unittest
from pathlib import Path

STATIC = Path(__file__).parent.parent / "static"


class MentionOnlySoundTests(unittest.TestCase):
    def test_every_sound_call_site_is_gated_on_a_mention(self):
        chat = "\n".join(path.read_text(encoding="utf-8") for path in [STATIC / "chat.js", *sorted((STATIC / "chat").glob("*.js"))])
        timeline = (STATIC / "timeline.js").read_text(encoding="utf-8")
        jobs = (STATIC / "jobs.js").read_text(encoding="utf-8")
        self.assertIn("function mentionsUser(", chat)
        self.assertIn("window.mentionsUser = mentionsUser;", chat)
        # channel message sound, background-channel sound
        self.assertIn("soundEnabled && mentionsUser(event.data.text)", chat)
        # a mention in another channel/thread plays the normal mention sound, not a separate pluck
        self.assertIn("mentionsUser(msg.text)) {\n                    playNotificationSound(msg.sender);", timeline)
        self.assertNotIn("playCrossChannelSound", chat)
        self.assertNotIn("playCrossChannelSound", jobs)
        self.assertNotIn("cross-channel", chat)
        # job-thread sounds
        self.assertEqual(jobs.count("window.mentionsUser(data.message.text)"), 2)


if __name__ == "__main__":
    unittest.main()
