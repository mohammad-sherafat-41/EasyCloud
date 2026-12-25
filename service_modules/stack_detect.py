"""Auto-detect project stack, monorepo subfolder, default port, and workflow template."""
from __future__ import annotations

import json
from pathlib import Path

_STACK_RULES = (
    ("pubspec.yaml", "flutter", 8080, "flutter-android-apk.yml", "android-apk"),
    ("build.gradle.kts", "android", 8080, "android-gradle-apk.yml", "android-apk"),
    ("build.gradle", "android", 8080, "android-gradle-apk.yml", "android-apk"),
    ("next.config.js", "nextjs", 3000, "web-nextjs-deploy.yml", "node-build"),
    ("next.config.mjs", "nextjs", 3000, "web-nextjs-deploy.yml", "node-build"),
    ("next.config.ts", "nextjs", 3000, "web-nextjs-deploy.yml", "node-build"),
    ("compose.yaml", "docker-compose", 3000, "docker-compose-deploy.yml", "docker-deploy"),
    ("docker-compose.yml", "docker-compose", 3000, "docker-compose-deploy.yml", "docker-deploy"),
    ("Dockerfile", "docker", 3000, "docker-compose-deploy.yml", "docker-deploy"),
    ("package.json", "node-api", 3000, "api-node-deploy.yml", "node-build"),
)


def _scan_dir(base: Path, rel_folder: str) -> dict | None:
    for marker, stack, port, wf, preset in _STACK_RULES:
        if (base / marker).is_file():
            if marker == "package.json":
                try:
                    pkg = json.loads((base / marker).read_text(encoding="utf-8", errors="replace"))
                    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                    if "next" in deps:
                        stack, port, wf = "nextjs", 3000, "web-nextjs-deploy.yml"
                except Exception:
                    pass
            return {
                "found": True,
                "stack": stack,
                "folder": rel_folder,
                "port": port,
                "workflow_template": wf,
                "preset_action": preset,
                "marker": marker,
            }
    return None


def detect_project_stack(workdir: str | Path) -> dict:
    root = Path(workdir)
    if not root.is_dir():
        return {
            "found": False,
            "stack": "unknown",
            "folder": ".",
            "port": 3000,
            "workflow_template": "docker-compose-deploy.yml",
            "preset_action": "docker-deploy",
            "matches": [],
        }

    matches: list[dict] = []
    top = _scan_dir(root, ".")
    if top:
        matches.append(top)

    for parent_name in ("apps", "services", "packages"):
        sub_root = root / parent_name
        if sub_root.is_dir():
            for child in sorted(sub_root.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    hit = _scan_dir(child, f"{parent_name}/{child.name}")
                    if hit:
                        matches.append(hit)

    if not matches:
        return {
            "found": False,
            "stack": "unknown",
            "folder": ".",
            "port": 3000,
            "workflow_template": "docker-compose-deploy.yml",
            "preset_action": "docker-deploy",
            "matches": [],
        }

    primary = matches[0]
    return {**primary, "matches": matches}
