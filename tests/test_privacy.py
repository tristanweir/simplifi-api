"""Only generated, synthetic values are used in privacy tests."""

import subprocess

import pytest
from scripts.scan_changes import classify, scan


@pytest.mark.parametrize(
    "path", [".local/report.html", "old/backup.dpapi", ".env.local", "book.csv", "history.har"]
)
def test_private_file(path):
    assert classify(path, []) == {"private file"}


def test_content_and_safe_examples():
    assert not classify(".env.example", ["name@example.com", "match = tokens.load()"])
    assert classify("src/client.py", ["api_key = " + "x" * 28, "C:" + "/Users/" + "sample"]) == {
        "credential assignment",
        "home directory",
    }
    assert "provider credential" in classify("src.py", ["ghp_" + "y" * 32])
    assert "personal email" in classify("readme.md", ["person" + "@private.invalid"])
    assert "financial identifier" in classify("src.py", ["accountId = " + "1" * 12])


def test_intermediate_commits_still_checked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.email=test@example.org",
                "-c",
                "user.name=Test",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    sample = tmp_path / "fixture.txt"
    sample.write_text("Bearer " + "z" * 30)
    git("add", "fixture.txt")
    git("commit", "-qm", "temporary")
    bad = git("rev-parse", "HEAD")
    sample.write_text("clean")
    git("commit", "-qam", "removed")
    assert scan(base, git("rev-parse", "HEAD")) == [(bad[:10], ["auth header"])]
