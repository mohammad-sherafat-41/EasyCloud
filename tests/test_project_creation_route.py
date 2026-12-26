"""Regression guard for the dashboard project-creation API.

The dashboard's POST /api/projects handler must create and persist a project.
This static AST test intentionally avoids importing server.py, whose imports and
runtime configuration are server-specific.
"""
import ast
from pathlib import Path
import unittest


SERVER_FILE = Path(__file__).resolve().parents[1] / "dashboard" / "server.py"


def _find_project_post_handler(source: str) -> ast.If:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "do_POST":
            continue
        for statement in node.body:
            if not isinstance(statement, ast.If):
                continue
            test = statement.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "path"
                and any(
                    isinstance(value, ast.Constant) and value.value == "/api/projects"
                    for value in test.comparators
                )
            ):
                return statement
    raise AssertionError("POST /api/projects handler was not found in Handler.do_POST")


class ProjectCreationRouteTests(unittest.TestCase):
    def test_post_projects_appends_and_persists_created_project(self):
        source = SERVER_FILE.read_text(encoding="utf-8")
        handler = _find_project_post_handler(source)
        calls = [
            node.func.id
            for node in ast.walk(handler)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        attributes = [
            node.attr
            for node in ast.walk(handler)
            if isinstance(node, ast.Attribute)
        ]

        self.assertIn("append", attributes, "new project must be appended to the project collection")
        self.assertIn("save_projects", calls, "new project must be persisted")
        self.assertTrue(
            any(isinstance(node, ast.Return) for node in ast.walk(handler)),
            "handler must return a response after creation",
        )

    def test_project_creation_does_not_only_return_the_existing_project_list(self):
        source = SERVER_FILE.read_text(encoding="utf-8")
        handler = _find_project_post_handler(source)
        returned_names = []
        for node in ast.walk(handler):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Call):
                func = node.value.func
                if isinstance(func, ast.Attribute):
                    returned_names.append(func.attr)
        self.assertNotIn(
            "load_projects",
            returned_names,
            "POST /api/projects must not respond by merely returning the existing project list",
        )


if __name__ == "__main__":
    unittest.main()
