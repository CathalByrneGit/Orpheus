"""The with-and-without-the-wiki comparison.

What has to hold for the number to mean anything: both arms get the same budget;
neither can read a document the reader may not; a flag is only claimed if the line
that raises it survived the budget; a question with nothing to find is refused
rather than scored; and the shipped demo gives the same answer every time, with the
case it *loses* still in it.
"""

from __future__ import annotations

import json

import pytest

from orpheus import ontology_eval as ev
from orpheus.cli import cli
from orpheus.store import Store
from orpheus.utils import OrpheusError
from orpheus.visibility import Reader


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("eval")
    store = Store(tmp / "demo.sqlite", mode="write")
    ev.build_demo(store, tmp / "storage")
    yield store, Reader(store, {"actor_id": "act_eval", "is_admin": True})
    store.close()


def _write(tmp_path, payload):
    path = tmp_path / "q.json"
    path.write_text(json.dumps(payload))
    return path


# -- question files --------------------------------------------------------

def test_a_list_or_an_object_of_questions_loads(tmp_path):
    q = [{"id": "a", "question": "Q?", "gold": ["x"]}]
    assert ev.load_questions(_write(tmp_path, q))["questions"] == q
    named = ev.load_questions(_write(tmp_path, {"name": "N", "questions": q}))
    assert named["name"] == "N"


@pytest.mark.parametrize("bad,why", [
    ([{"id": "a", "question": "Q?", "gold": []}], "gold"),
    ([{"id": "a", "question": "Q?", "gold": ["  "]}], "gold"),
    ([{"id": "a", "question": "Q?"}], "gold"),
    ([{"question": "Q?", "gold": ["x"]}], "id"),
    ([{"id": "a", "gold": ["x"]}], "question"),
    ([{"id": "a", "question": "Q", "gold": ["x"]}] * 2, "twice"),
    ([{"id": "a", "question": "Q", "gold": ["x"], "match": "most"}], "match"),
    ([{"id": "a", "question": "Q", "gold": ["x"], "expect_flag": "weird"}], "expect_flag"),
    (["nope"], "object"),
    ([], "no questions"),
    ({"questions": []}, "no questions"),
])
def test_a_bad_question_file_says_what_is_wrong(tmp_path, bad, why):
    with pytest.raises(OrpheusError, match=why):
        ev.load_questions(_write(tmp_path, bad))


def test_a_missing_or_broken_file_is_a_message_not_a_traceback(tmp_path):
    with pytest.raises(OrpheusError, match="No question file"):
        ev.load_questions(tmp_path / "nope.json")
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(OrpheusError, match="not valid JSON"):
        ev.load_questions(tmp_path / "bad.json")


def test_a_question_with_no_answer_in_the_corpus_is_refused_not_scored(tmp_path):
    with pytest.raises(OrpheusError, match="needs an answerer|abstain|answerer"):
        ev.load_questions(_write(tmp_path, [{"id": "a", "question": "Q?", "gold": []}]))


# -- scoring ---------------------------------------------------------------

@pytest.mark.parametrize("context,gold,match,expected", [
    ("The value is EUR 310,000.", ["310,000"], "all", True),
    ("The value is EUR 310000.", ["310,000"], "all", True),
    ("value 310,000 and 250,000", ["310,000", "250,000"], "all", True),
    ("value 310,000 only", ["310,000", "250,000"], "all", False),
    ("value 310,000 only", ["310,000", "250,000"], "any", True),
    ("KMG 77120", ["kmg 77120"], "all", True),
    ("number 14482991", ["482991"], "all", False),         # not inside another number
    ("nothing relevant", ["482991"], "all", False),
    ("", ["x"], "all", False),
    ("anything", [""], "all", False),
])
def test_an_answer_is_found_as_whole_words_ignoring_case_and_thousands_commas(
        context, gold, match, expected):
    assert ev.answered(context, gold, match) is expected


def test_a_flag_question_is_only_scored_when_it_expects_one():
    ctx = {"text": "x", "flags": ["disputed"], "chars": 1, "items": []}
    assert ev.score_question({"gold": ["x"]}, ctx)["flag_ok"] is None
    assert ev.score_question({"gold": ["x"], "expect_flag": "disputed"}, ctx)["flag_ok"] is True
    assert ev.score_question({"gold": ["x"], "expect_flag": "unconfirmed"}, ctx)["flag_ok"] is False


# -- the without arm -------------------------------------------------------

def test_plain_text_quotes_the_passages_that_hold_the_question_words(demo):
    store, viewer = demo
    got = ev.retrieve_without(store, "What is the registered number of Kestrel Medical Group?", viewer)
    assert "KMG 77120" in got["text"] and got["flags"] == []
    assert all(i["text"].startswith("[") for i in got["items"])


def test_plain_text_never_exceeds_its_budget(demo):
    store, viewer = demo
    for budget in (100, 250, 1200):
        got = ev.retrieve_without(store, "Which documents mention Ardmore Digital Ltd?", viewer, budget)
        assert got["chars"] <= budget, (budget, got["chars"])


def test_plain_text_finds_nothing_for_words_no_document_contains(demo):
    store, viewer = demo
    assert ev.retrieve_without(store, "zebra quartz marmalade", viewer)["items"] == []
    assert ev.retrieve_without(store, "???", viewer)["items"] == []
    assert ev.retrieve_without(store, "", viewer)["items"] == []


def test_a_reader_cannot_be_quoted_a_document_they_may_not_see(demo):
    store, _ = demo
    stranger = Reader(store, {"actor_id": "act_nobody", "is_admin": False})
    assert ev.retrieve_without(store, "Kestrel Medical Group registered number", stranger)["items"] == []
    assert ev.retrieve_with(store, "Kestrel Medical Group registered number", stranger)["items"] == []


# -- the with arm ----------------------------------------------------------

def test_the_wiki_arm_renders_a_page_with_its_evidence_and_state(demo):
    store, viewer = demo
    got = ev.retrieve_with(store, "What is the registered number of Kestrel Medical Group?", viewer)
    assert "Kestrel Medical Group PLC (Company; page confirmed" in got["text"]
    assert "KMG 77120" in got["text"] and "found in:" in got["text"]
    assert "[nda-ardmore-kestrel, supply-agreement-kestrel; checked]" in got["text"]


def test_a_name_written_two_ways_is_one_page(demo):
    store, viewer = demo
    got = ev.retrieve_with(store, "What is the company number of Ardmore Digital?", viewer)
    assert "482991" in got["text"] and "also written: Ardmore Digital Ltd" in got["text"]


def test_a_conflict_between_documents_is_flagged_and_both_values_are_shown(demo):
    store, viewer = demo
    got = ev.retrieve_with(store, "What is the value of contract HSE/2023/0117?", viewer)
    assert "disputed" in got["flags"] and "DISPUTED" in got["text"]
    assert "250000" in got["text"] and "310000" in got["text"]


def test_a_page_nobody_has_confirmed_says_so(demo):
    store, viewer = demo
    got = ev.retrieve_with(store, "Where is Orchard Supplies based?", viewer)
    assert "unconfirmed" in got["flags"] and "page unconfirmed" in got["text"]


def test_a_flag_is_not_claimed_when_the_line_that_raises_it_was_cut(demo):
    store, viewer = demo
    got = ev.retrieve_with(store, "What is the address of Ardmore Digital Ltd?", viewer, budget=110)
    assert "DISPUTED" not in got["text"] and "disputed" not in got["flags"]


def test_the_wiki_arm_never_exceeds_its_budget_either(demo):
    store, viewer = demo
    for budget in (100, 250, 1200):
        got = ev.retrieve_with(store, "Which documents mention Ardmore Digital Ltd?", viewer, budget)
        assert got["chars"] <= budget, (budget, got["chars"])


@pytest.mark.parametrize("question", ["", "???", "the of and", "x", "a b c d e f g h i j k l m n o p"])
def test_odd_questions_are_survivable(demo, question):
    store, viewer = demo
    assert ev.retrieve_with(store, question, viewer)["items"] is not None
    assert ev.retrieve_without(store, question, viewer)["items"] is not None


def test_a_question_naming_nothing_in_the_wiki_retrieves_nothing(demo):
    store, viewer = demo
    assert ev.retrieve_with(store, "What does Zanzibar Holdings do?", viewer)["items"] == []


# -- the comparison --------------------------------------------------------

@pytest.fixture(scope="module")
def report():
    return ev.run_demo()


def test_the_demo_gives_the_same_answer_every_time(report):
    again = ev.run_demo()
    assert report["arms"] == again["arms"] and report["questions"] == again["questions"]


def test_the_demo_shows_the_wiki_ahead_on_the_questions_built_to_show_it(report):
    assert report["arms"]["with"]["recall"] > report["arms"]["without"]["recall"]
    assert set(report["only_with"]) >= {"q4", "q7"}
    # Plain text has no review state to report, so it cannot flag anything.
    assert report["arms"]["without"]["flags"] == 0.0
    assert report["arms"]["with"]["flags"] == 1.0


def test_the_demo_keeps_the_question_the_wiki_loses(report):
    """q8 asks who the buyer is; the demo extracted no relations to follow. A
    comparison that cannot show where the wiki loses is an advertisement."""
    assert report["only_without"] == ["q8"]
    row = next(r for r in report["questions"] if r["id"] == "q8")
    assert row["without"]["answered"] and not row["with"]["answered"]


def test_the_wiki_arm_uses_no_more_of_the_budget_on_average(report):
    assert report["arms"]["with"]["mean_chars"] <= report["arms"]["without"]["mean_chars"]


def test_every_question_is_in_one_bucket(report):
    ids = {q["id"] for q in report["questions"]}
    both = ids - set(report["only_with"]) - set(report["only_without"]) - set(report["neither"])
    for q in report["questions"]:
        if q["id"] in both:
            assert q["with"]["answered"] and q["without"]["answered"]


def test_the_report_says_what_it_does_not_measure(report):
    assert "does not say how well a model would use it" in report["caveat"]
    assert "not evidence about any real corpus" in report["note"]


def test_a_budget_too_small_to_hold_an_answer_is_refused(demo):
    store, viewer = demo
    with pytest.raises(OrpheusError, match="budget"):
        ev.run(store, [{"id": "a", "question": "q", "gold": ["x"]}], viewer, budget=50)


# -- the command -----------------------------------------------------------

def test_the_command_runs_the_demo_and_prints_both_arms(capsys):
    assert cli(["eval", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "without wiki" in out and "with wiki" in out and "only without the wiki: q8" in out


def test_the_command_can_emit_json(capsys):
    assert cli(["eval", "--demo", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["arms"]["with"]["flags"] == 1.0


def test_the_command_needs_a_question_file_or_the_demo(capsys):
    assert cli(["eval"]) != 0
    assert "--questions" in capsys.readouterr().err


def test_the_command_measures_a_store_with_a_question_file(tmp_path, capsys):
    db = tmp_path / "mine.sqlite"
    store = Store(db, mode="write")
    ev.build_demo(store, tmp_path / "storage")
    store.close()
    q = _write(tmp_path, [{"id": "a", "question": "Where is Orchard Supplies based?",
                           "gold": ["3 Mill Lane"], "expect_flag": "unconfirmed"}])
    assert cli(["--db", str(db), "eval", "--questions", str(q), "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["arms"]["with"]["recall"] == 1.0 and got["arms"]["with"]["flags"] == 1.0


def test_measuring_as_a_stranger_shows_what_their_agent_would_get(tmp_path, capsys):
    from orpheus.auth import create_actor
    db = tmp_path / "mine.sqlite"
    store = Store(db, mode="write")
    ev.build_demo(store, tmp_path / "storage")
    create_actor(store, "Nobody", actor_id="act_nobody")
    store.conn.commit()
    store.close()
    q = _write(tmp_path, [{"id": "a", "question": "Where is Orchard Supplies based?",
                           "gold": ["3 Mill Lane"]}])
    assert cli(["--db", str(db), "eval", "--questions", str(q), "--json",
                "--actor-id", "act_nobody"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["arms"]["with"]["recall"] == 0.0 and got["arms"]["without"]["recall"] == 0.0
    assert cli(["--db", str(db), "eval", "--questions", str(q), "--actor-id", "act_missing"]) != 0
