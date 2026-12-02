import unittest
from pathlib import Path


class WorkflowScheduleTest(unittest.TestCase):
    def test_workflow_has_morning_fallbacks_and_serializes_live_recovery(self):
        workflow = Path(__file__).parent / ".github" / "workflows" / "auto-charge.yml"
        content = workflow.read_text(encoding="utf-8")

        for cron in ("13 22 * * *", "33 22 * * *"):
            self.assertIn(f"    - cron: '{cron}'", content)

        self.assertIn("cancel-in-progress: false", content)
        self.assertIn("'preview' || 'recovery'", content)
        self.assertIn("python main.py --morning", content)
        self.assertIn("python main.py --dry-run", content)


if __name__ == "__main__":
    unittest.main()
