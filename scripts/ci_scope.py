"""Classify changed paths; uncertain comparisons always require the full CI suite."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# 测试读取仓库文档时，要写完整的字面路径，不要分段拼接。
TEST_DOCUMENTS = frozenset(
    {"docs/architecture/agent-spec.md", "docs/architecture/speech-style-spec.md"}
)


def classify_files(files):
    if not isinstance(files, list) or not files:
        return "full"
    scope = "docs"
    for path in files:
        if not isinstance(path, str) or not path.isprintable() or "\\" in path:
            return "full"
        if path in TEST_DOCUMENTS:
            # A later change may still require the full suite.
            scope = "specs"
            continue
        if path.casefold() in TEST_DOCUMENTS:
            return "full"
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return "full"
        if len(parts) > 1 and parts[0] == "docs":
            continue
        if len(parts) == 1 and path.endswith(".md"):
            continue
        return "full"
    return scope


def github_scope(event_name, event_path, root):
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        if event_name == "pull_request":
            pr = event["pull_request"]
            base, head = pr["base"]["sha"], pr["head"]["sha"]
            revisions = [f"{base}...{head}"]
        elif event_name == "push":
            base, head = event["before"], event["after"]
            revisions = [base, head]
        else:
            return "full"
        if not all(
            isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (base, head)
        ):
            return "full"
        # Disable rename detection: moving code into docs must include its deleted source.
        result = subprocess.run(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-only",
                "-z",
                *revisions,
                "--",
            ],
            cwd=root,
            capture_output=True,
            check=True,
            timeout=30,
        )
        raw = result.stdout.decode("utf-8")
        if not raw or not raw.endswith("\0"):
            return "full"
        scope = classify_files(raw[:-1].split("\0"))
        if scope == "specs" and not all((root / doc).is_file() for doc in TEST_DOCUMENTS):
            return "full"
        return scope
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return "full"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--github", action="store_true", help="Compare the fixed event commits")
    args = parser.parse_args()
    if args.github:
        scope = github_scope(
            os.environ.get("GITHUB_EVENT_NAME"), os.environ.get("GITHUB_EVENT_PATH"), Path.cwd()
        )
    else:
        try:
            scope = classify_files(json.load(sys.stdin))
        except (OSError, ValueError):
            scope = "full"
    print(scope)


if __name__ == "__main__":
    main()
