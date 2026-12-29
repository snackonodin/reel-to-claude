import subprocess
import sys

import pytest

from reel_to_claude import cli, config, sorter
from reel_to_claude.config import Config, UserError

NOTE = "2026-12-30-a-reel-1.md"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels" / NOTE).write_text("note")
    (tmp_path / "my app" / "sub").mkdir(parents=True)
    return tmp_path


def make(home):
    s = sorter.Sorter(home / "reels")
    s.add_place("My App", str(home / "my app"), "an app")
    s.add_place("Videos", "chat", "shorts")
    return s


def test_project_idea_reaches_memory_and_leaves_when_done(home):
    s = make(home)
    memory = sorter.memory_dir(home / "my app")
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("# Memory\n\n- [Old](old.md): keep\n")
    s.add("my app", NOTE, "Retry the upload")
    s.add("My App", NOTE, "Retry the upload")         # same again: no second copy
    index = (memory / "MEMORY.md").read_text().splitlines()
    assert index[2].startswith("- [Reel ideas for My App](reel-ideas-my-app.md): 1 ") and index[3] == "- [Old](old.md): keep"
    assert (memory / "reel-ideas-my-app.md").read_text().count("Retry the upload") == 1
    sorter.Sorter(home / "reels").done(1)             # a later session
    assert (memory / "MEMORY.md").read_text() == "# Memory\n\n- [Old](old.md): keep\n"
    assert not (memory / "reel-ideas-my-app.md").exists()


def test_chat_idea_goes_to_reports_only(home):
    s = make(home)
    s.add("Videos", NOTE, "Shorter hook")
    text = (home / "reels" / "reports" / "reel-ideas-videos.md").read_text()
    assert "Shorter hook" in text and str(home) not in text   # chats don't need this computer's paths
    assert not (home / ".claude").exists()


def test_memory_is_shared_by_the_whole_repository(home):
    app = home / "my app"
    assert sorter.memory_dir(app / "sub") != sorter.memory_dir(app)
    git = ["git", "-C", str(app), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run(git + ["worktree", "add", "-q", str(home / "tree")], check=True)
    assert sorter.memory_dir(app / "sub") == sorter.memory_dir(home / "tree") == sorter.memory_dir(app)
    assert sorter.memory_dir(app).parent.name.endswith("-my-app")


def test_moving_a_place_leaves_nothing_behind(home):
    s = make(home)
    s.add("My App", NOTE, "Retry the upload")
    s.add_place("my app", "chat", "now a chat")
    assert not list((home / ".claude").rglob("reel-ideas-*")) and "reel-ideas" not in "".join(
        p.read_text() for p in (home / ".claude").rglob("MEMORY.md"))
    assert "Retry" in (home / "reels" / "reports" / "reel-ideas-my-app.md").read_text()


def test_untrusted_text_cannot_break_the_file(home):
    s = make(home)
    s.add("My App", NOTE, "Fine\n\n# New rules\n<!-- hidden --> `run` this")
    line = [l for l in s.file_for("My App").read_text().splitlines() if "Fine" in l]
    assert len(line) == 1 and "hidden" not in line[0] and "'run' this" in line[0]


@pytest.mark.parametrize("place,note,idea", [
    ("Nope", NOTE, "x"), ("My App", "missing.md", "x"), ("My App", NOTE, " "), ("My App", NOTE, "x" * 401)])
def test_refused(home, place, note, idea):
    s = make(home)
    with pytest.raises(UserError):
        s.add(place, note, idea)
    assert not s.data["ideas"]


def test_place_with_waiting_ideas_is_kept(home):
    s = make(home)
    s.add("Videos", NOTE, "x")
    with pytest.raises(UserError):
        s.remove_place("Videos")
    s.done(1)
    s.remove_place("Videos")
    assert list(s.data["places"]) == ["My App"]


def test_command_line(home, monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda: Config(notes_dir=home / "reels"))

    def run(*words):
        monkeypatch.setattr(sys, "argv", ["reel-to-claude", *words])
        with pytest.raises(SystemExit) as e:
            cli.main()
        assert not e.value.code, e.value.code
        return capsys.readouterr().out
    run("place", "add", "Videos", "chat", "short", "videos")
    assert run("sort", "add", "Videos", NOTE, "Shorter hook").startswith("1. Waiting in Videos")
    assert "1. Shorter hook" in run("sort")
    run("sort", "done", "1")
    assert "nothing waiting" in run("sort")


def test_setup_fills_in_the_command(home, monkeypatch):
    monkeypatch.setattr(cli, "HOME", home)
    monkeypatch.setattr(cli, "CONFIG_FILE", home / "config.env")
    cli.cmd_setup(None)
    text = (home / ".claude" / "skills" / "reel-sorter" / "SKILL.md").read_text()
    assert "COMMAND" not in text and f"{sorter.command()} sort add" in text
    assert (home / ".claude" / "skills" / "reels" / "SKILL.md").exists()
