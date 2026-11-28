"""The test modules themselves: a module's `if __name__ == "__main__": unittest.main()` comes last, so running the
file directly runs every test in it (nightly review: tests.test_agent_github_review defined a test class after it,
skipped when run as a script). Run: .venv/bin/python -m unittest tests.test_test_modules"""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEST_FILES = sorted([*(ROOT / "tests").glob("test_*.py"), *(ROOT / "deploy").glob("test_*.py")])


def is_main_guard(node: ast.stmt) -> bool:
    return (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__")


class MainGuardLast(unittest.TestCase):
    def test_nothing_follows_a_modules_main_guard(self):
        self.assertTrue(TEST_FILES)                            # an empty glob is no check
        late = []
        for path in TEST_FILES:
            body = ast.parse(path.read_text(encoding="utf-8")).body
            guards = [i for i, node in enumerate(body) if is_main_guard(node)]
            if guards and guards[-1] != len(body) - 1:
                late.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(late, [])


if __name__ == "__main__":
    unittest.main()
