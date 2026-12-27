"""The reader: what it sends, what it keeps, and that it never invents a path."""

from __future__ import annotations

import subprocess

import pytest

from conftest import OK_REPLY
from ownersask import OwnersAsk, Reader, Refused, serve


class Far:
    """the process with the model client, played by a list"""

    def __init__(self):
        self.sent, self.rows, self.answer = [], [], "open shop/colours.py"
        self.status = "ok"

    def __call__(self, request):
        if request["do"] == "rows":
            return self.rows
        self.sent.append(request)
        return {"status": self.status, "answer": self.answer, "confidence": "high", "missing_facts": [], "job_id": "j1"}


@pytest.fixture
def far():
    return Far()


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "colours.py").write_text('"""Colours of a label."""\nCOLOURS = 3\n')
    (folder / "prices.py").write_text('"""Private price colours."""\n')
    for cmd in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", "-C", str(folder), *cmd], check=True)
    return folder


@pytest.fixture
def reader(far, repo):
    return Reader(call=far, clean=lambda t: t.replace("Sample Farm", "<name>"), models=["free", "spare"],
                  roots={"shop": str(repo)}, closed=lambda _root, path: "money" if "price" in path else "",
                  may_log=lambda path: path.endswith(".txt"), command="read.py")


def write(tmp_path, text, name="run.txt"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_only_the_lines_around_a_failure_leave_and_they_are_cleaned(reader, far, tmp_path, capsys):
    text = "\n".join(["PASS a", "FAIL test_colours for Sample Farm"] + [f"plain {i}" for i in range(40)])
    assert reader.main(["log", write(tmp_path, text), "why?"]) == 0
    sent = far.sent[0]
    assert "2: FAIL test_colours for <name>" in sent["context"] and "plain 30" not in sent["context"]
    assert sent["models"] == ["free", "spare"] and sent["ask"].endswith("why?")
    out = capsys.readouterr().out
    assert "open shop/colours.py" in out and "read.py rate j1 good|poor" in out


def test_a_failure_of_a_closed_test_stays_and_is_named(reader, far, tmp_path, capsys):
    text = "FAIL test_price: 1 != 2\n  secret detail" + "\n" * 14 + "FAIL test_colours: x"
    reader.main(["log", write(tmp_path, text)])
    assert "secret detail" not in far.sent[0]["context"] and "test_colours" in far.sent[0]["context"]
    assert "test_price" in capsys.readouterr().out


def test_nothing_is_sent_for_a_green_log_or_one_that_may_not_leave(reader, far, tmp_path):
    assert reader.main(["log", write(tmp_path, "PASS a\n5 passed, 0 failed")]) == 0
    assert reader.main(["log", write(tmp_path, "FAIL x", "chat.log")]) == 2
    link = tmp_path / "link.txt"
    link.symlink_to(tmp_path / "chat.log")
    assert reader.main(["log", str(link)]) == 2
    assert far.sent == []


def test_ten_failed_is_not_read_as_zero_failed(reader):
    assert reader.boil("10 failed")[0] == "1: 10 failed"


def test_a_cleaner_that_cannot_work_stops_the_request(reader, far, tmp_path):
    def broken(_text):
        raise Refused("the list of names cannot be read")

    reader.clean = broken
    assert reader.main(["log", write(tmp_path, "FAIL x")]) == 2
    assert far.sent == []


def test_find_gives_only_the_files_that_exist(reader, far, capsys):
    far.answer = "shop/colours.py: the colours\nshop/made_up.py: sounds right"
    assert reader.main(["find", "where are the colours of a label"]) == 0
    ctx = far.sent[0]["context"]
    assert "Colours of a label" in ctx and "shop/prices.py" in ctx and "Private price" not in ctx
    assert "ignore: shop/made_up.py" in capsys.readouterr().out
    assert reader.main(["find", "zzzzzz"]) == 0 and len(far.sent) == 1
    reader.find_cap = 30
    reader.main(["find", "where are the colours of a label"])
    assert far.sent[1]["context"] == ctx[:30]


def test_draft_sends_the_file_unless_the_host_says_no(reader, far, repo):
    assert reader.main(["draft", "tests", str(repo / "colours.py")]) == 0
    assert "COLOURS = 3" in far.sent[0]["context"]
    reader.may_draft = lambda path: "money" if "price" in path else ""
    assert reader.main(["draft", "docs", str(repo / "prices.py")]) == 2
    assert reader.main(["draft", "poem", str(repo / "colours.py")]) == 2
    reader.cap = 10
    assert reader.main(["draft", "docs", str(repo / "colours.py")]) == 2
    assert len(far.sent) == 1


def test_a_kind_with_poor_answers_is_off_and_no_answer_is_said(reader, far, tmp_path, capsys):
    log = write(tmp_path, "FAIL x")
    far.status = "timed_out"
    assert reader.main(["log", log]) == 4
    far.rows = [{"task_type": "log", "rating": "poor", "created_at": i, "status": "ok"} for i in range(3)]
    assert reader.main(["log", log]) == 2
    assert reader.main(["report"]) == 0
    assert "3 poor · 0 without an answer · OFF" in capsys.readouterr().out


def test_public_text_goes_out_as_it_is(reader, far):
    reader.ask("scan", "q", "Sample Farm", models=["other"], ready=True)
    assert far.sent[0]["context"] == "Sample Farm" and far.sent[0]["models"] == ["other"]


def test_a_dead_line_to_the_model_and_a_wrong_command(reader, tmp_path, capsys):
    def dead(_request):
        raise RuntimeError("no answer")

    reader.call = dead
    assert reader.main(["log", write(tmp_path, "FAIL x")]) == 4
    assert reader.main(["nonsense"]) == 2
    assert "Exit code" in capsys.readouterr().out


def test_reader_and_serve_together(settings, fake, reader, tmp_path, capsys):
    oa = OwnersAsk(settings)
    reader.call = lambda request: serve(oa, request)
    fake.script += [{"status": 500}, {"reply": dict(OK_REPLY, answer="line 1 broke")}]
    assert reader.main(["log", write(tmp_path, "FAIL x"), "--ask", "why"]) == 0
    out = capsys.readouterr().out
    assert "line 1 broke" in out
    job = out.split("rate ")[1].split()[0]
    assert reader.main(["rate", job, "good"]) == 0
    assert capsys.readouterr().out.strip() == "good"
    reader.main(["report"])
    assert capsys.readouterr().out.split() == "log 2 calls · 1 good · 0 poor · 1 without an answer".split()
