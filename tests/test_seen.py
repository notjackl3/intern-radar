"""Tests for the seen.json keys.

The same req is often listed by two sources with two ids (a Workday board and
the Simplify sweep). Keyed on the id alone, it was alerted once under each:
"Edge AI Engineering Intern" at Motorola went out on 10 Dec as a Simplify row
and again on 19 Dec as a Workday row.

    python tests/test_seen.py
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from collector.main import seen_keys  # noqa: E402

URL = ("https://motorolasolutions.wd5.myworkdayjobs.com/Careers/job/"
       "Plantation-FL/Edge-AI-Engineering-Intern_R12345")


def record(*jobs):
    """What main() writes to seen.json after a run that matched `jobs`."""
    return set().union(*(seen_keys(j) for j in jobs))


def is_new(job, seen):
    return not (seen_keys(job) & seen)


def test_same_url_under_another_source_is_not_new():
    simplify = {"id": "5fe1bdb6642ca3b8", "source": "simplify", "url": URL}
    workday = {"id": "869365b03593dbe7", "source": "workday", "url": URL}
    assert not is_new(workday, record(simplify))
    assert not is_new(simplify, record(workday))


def test_query_string_does_not_make_a_new_url():
    """Same normalisation as the dedupe in filters.apply_filters."""
    a = {"id": "a", "url": URL + "?utm_source=Simplify"}
    b = {"id": "b", "url": URL}
    assert not is_new(b, record(a))


def test_a_different_url_is_still_new():
    a = {"id": "a", "url": URL}
    b = {"id": "b", "url": URL.replace("R12345", "R67890")}
    assert is_new(b, record(a))


def test_no_url_falls_back_to_the_id():
    a = {"id": "a", "url": ""}
    b = {"id": "b"}
    assert seen_keys(a) == {"a"} and seen_keys(b) == {"b"}
    assert is_new(b, record(a))
    assert not is_new(a, record(a))


def test_an_old_seen_file_keeps_working():
    """seen.json written before this change holds bare ids only."""
    a = {"id": "a", "url": URL}
    assert not is_new(a, {"a"})
    assert is_new({"id": "b", "url": URL}, {"a"})


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in tests:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"all {len(tests)} seen tests passed")
