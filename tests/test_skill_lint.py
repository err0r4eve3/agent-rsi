"""skill_lint 的回归：自测夹具是 2026-12-05 盘点时的真实缺陷。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
import skill_lint


class SkillLintTest(unittest.TestCase):
    def test_selftest_catches_historical_defects(self):
        self.assertEqual(skill_lint.selftest(), 0)


if __name__ == "__main__":
    unittest.main()
