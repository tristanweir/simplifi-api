"""Scan outgoing Git changes without printing file content or private paths."""

import argparse
import math
import re
import subprocess
from collections import Counter
from pathlib import PurePosixPath

PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:\.local|\.simplifi|exports|\.venv|\.env(?:\..+)?|tokens?\.json|"
    r".*\.(?:dpapi|har|csv|qfx|ofx|qif|xlsx?|pfx|p12|pem|key|sqlite3?|token\.json|backup\.json|original\.json))(?:/|$)"
)
PATTERNS = {
    "key": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "provider credential": r"\b(?:gh[pousr]_[\w]{25,}|github_pat_[\w]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16}|sk-[\w-]{20,}|xox[baprs]-[\w-]{20,}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,})",
    "auth header": r"(?i)\b(?:Bearer|Basic)\s+[a-z0-9+/_.=-]{16,}",
    "credential assignment": r"""(?i)\b(?:access_?token|refresh_?token|password|api_?key|client_?secret|secret|authorization|cookie)['"]?\s*[:=]\s*['"]?[^\s'"{},()]{12,}""",
    "credential URL": r"(?i)https?://[^\s/:]+:[^\s/@]+@",
    "home directory": r"(?i)(?:[A-Z]:[\\/]+Users[\\/]+|/(?:home|Users)/)[\w.-]+",
    "personal email": r"(?i)\b[\w.+-]+@(?!example\.(?:com|net|org)\b|users\.noreply\.github\.com\b)[\w.-]+\.[a-z]{2,}\b",
    "financial identifier": r"""(?i)\b(?:account|routing|transaction|dataset)[_-]?(?:number|id)?['"]?\s*[:=]\s*['"]?\d{7,}\b""",
}
CHECKS = {label: re.compile(pattern) for label, pattern in PATTERNS.items()}


def classify(path, lines):
    flags = set()
    if PRIVATE.search(path) and PurePosixPath(path).name != ".env.example":
        flags.add("private file")
    for line in lines:
        flags.update(name for name, check in CHECKS.items() if check.search(line))
        for value in re.findall(r"[a-zA-Z0-9+/=_-]{32,}", line):
            if not any(c.isdigit() for c in value):
                continue
            entropy = -sum(
                p * math.log2(p) for p in (n / len(value) for n in Counter(value).values())
            )
            if entropy >= 4.5:
                flags.add("high entropy")
    return flags


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def scan(base, tip):
    """Inspect every new commit, including content removed in later commits."""
    if not all(re.fullmatch("[0-9a-f]{40}", s) for s in (base, tip)):
        raise ValueError("Expected full Git object IDs")
    commits = git("rev-list", tip, "^" + base).splitlines()
    findings = []
    for sha in commits:
        commit = sha.decode()
        flags = classify(
            "", git("log", "-1", "--format=%B", commit).decode(errors="replace").splitlines()
        )
        # A merge can introduce changes during conflict resolution.
        parents = git("rev-list", "--parents", "-1", commit).decode().split()[1:]
        args = [
            "diff-tree",
            "-r",
            "--root",
            "--no-renames",
            "--no-commit-id",
            "--diff-filter=ACMT",
            *parents[:1],
            commit,
        ]
        for path in git(*args, "--name-only", "-z").decode(errors="replace").split("\0"):
            if path:
                flags.update(classify(path, []))
        patch = git(*args, "-p", "--no-ext-diff", "--no-textconv", "-U0").decode(errors="replace")
        # Include added source lines beginning with plus signs as well.
        flags.update(
            classify(
                "",
                (
                    line[1:]
                    for line in patch.splitlines()
                    if line.startswith("+") and not line.startswith("+++ b/")
                ),
            )
        )
        if flags:
            findings.append((commit[:10], sorted(flags)))
    return findings


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("tip")
    args = parser.parse_args()
    for_commit = scan(args.base, args.tip)
    for short_id, labels in for_commit:
        print(short_id, ", ".join(labels))
    raise SystemExit(bool(for_commit))
