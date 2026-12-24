"""One-shot repository polling scheduler entrypoint for systemd timers."""
import json
import sys

from . import automation, artifacts, store


def main():
    store.initialize()
    artifacts.initialize()
    automation.initialize()
    results = automation.poll_all_sources()
    print(json.dumps(results, ensure_ascii=False, default=str))
    return 1 if any(item.get("status") == "error" for item in results) else 0


if __name__ == "__main__":
    sys.exit(main())
