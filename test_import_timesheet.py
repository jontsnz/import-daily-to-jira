"""Tests for import_timesheet.py. They use a fake JIRA, so nothing is read from or added to the real one.

Usage:
    $ python -m unittest
"""

import contextlib
import datetime
import io
import os
import tempfile
import unittest
from unittest import mock

from jira import JIRAError

import import_timesheet as ts
from import_timesheet import Entry

ME = "my-account"
NOV_23, NOV_30, DEC_7, DEC_14 = [datetime.date(2026, 11, 23) + ts.ONE_WEEK * i for i in range(4)]


class FixedDate(datetime.date):
    """Makes last week 14 - 20 Dec 2026
    """
    @classmethod
    def today(cls):
        return cls(2026, 12, 23)


class FakeJira:
    """Has issues AB-1, AB-2 and NEW-1, which was moved from OLD-1. BAD-1 causes a server error
    """
    ISSUES = {"AB-1": "AB-1", "AB-2": "AB-2", "NEW-1": "NEW-1", "OLD-1": "NEW-1"}

    def __init__(self, worklogs=(), add_errors=None):
        self.worklogs = worklogs
        self.add_errors = add_errors or {}
        self.added = []

    def myself(self):
        return {"accountId": ME}

    def issue(self, key, fields=None):
        if key == "BAD-1":
            raise JIRAError("server error", 500)
        if key not in self.ISSUES:
            raise JIRAError("not found", 404)
        return mock.Mock(key=self.ISSUES[key])

    def add_worklog(self, key, timeSpentSeconds, started):
        if key in self.add_errors:
            raise self.add_errors[key]
        self.added.append((key, started, timeSpentSeconds))

    def _get_json(self, path, params):
        # Returns one result per page, to test paging
        if path == "search/jql":
            keys = sorted({worklog[0] for worklog in self.worklogs})
            page = int(params.get("nextPageToken", 0))
            result = {"issues": [{"key": key} for key in keys[page:page + 1]]}
            if page + 1 < len(keys):
                result["nextPageToken"] = str(page + 1)
            return result
        worklogs = [
            {"started": started, "timeSpentSeconds": minutes * 60, "author": {"accountId": author}}
            for key, started, minutes, author in self.worklogs
            if path == f"issue/{key}/worklog"
            and params["startedAfter"] <= self.to_millis(started) < params["startedBefore"]]
        start = params["startAt"]
        return {"worklogs": worklogs[start:start + 1], "total": len(worklogs)}

    @staticmethod
    def to_millis(started):
        return datetime.datetime.strptime(started, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp() * 1000


class TestCase(unittest.TestCase):
    """Runs each test in an empty folder, capturing what is printed and logged
    """
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        os.mkdir("temp")

        self.output = io.StringIO()
        # Fail on any prompt that a test has not given an answer for, rather than waiting for the keyboard
        no_input = mock.patch("builtins.input", side_effect=AssertionError("unexpected prompt"))
        for context in (contextlib.redirect_stdout(self.output), mock.patch.object(ts, "logger"), no_input):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def write_week(self, monday, **minutes):
        """Write an export with time on the Monday only. AB_1=60 means 60 minutes on AB-1
        """
        dates = ",".join(str(monday + datetime.timedelta(days=i)) for i in range(7))
        rows = "".join(f"{job.replace('_', '-')} work,{mins}{',0' * 6}\n" for job, mins in minutes.items())
        return self.write(f"temp/{monday}.csv", f"#Daily\nActivity,{dates}\n{rows}")

    def answer(self, *answers):
        """Answer prompts in order. All of the answers must be used
        """
        patcher = mock.patch("builtins.input", side_effect=answers)
        prompts = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: self.assertEqual(prompts.call_count, len(answers)))

    def assert_exits(self, function, *args):
        with self.assertRaises(SystemExit) as raised:
            function(*args)
        self.assertEqual(raised.exception.code, 1)


class ReadExportTest(TestCase):
    def test_job_numbers(self):
        for description, job in [("JOB-123 eat lunch", "JOB-123"), ("Job123 cook dinner", "JOB-123"),
                                 ("job-7", "JOB-7"), ("Planning day", "PLANNING")]:
            self.assertEqual(ts.build_jobno(description), job)

    def test_combines_rows_for_the_same_job(self):
        path = self.write("a.csv", "#comment\nActivity,2026-12-14,2026-12-15\n"
                                   "AB-1 one,10.4,0\nLunch,,5\nab1 two,10.4,30.00\n")
        self.assertEqual(ts.read_export(path).entries, [
            Entry("AB-1", DEC_14, 21), Entry("AB-1", datetime.date(2026, 12, 15), 30),
            Entry("LUNCH", datetime.date(2026, 12, 15), 5)])

    def test_day_first_dates(self):
        path = self.write("a.csv", ",7/12/2026\nAB-1,10\n")
        self.assertEqual(ts.read_export(path).dates, [DEC_7])

    def test_rejects_other_files(self):
        for text in ("", "a,b\n1,2\n", "Just some text\n"):
            with self.assertRaises((ValueError, IndexError)):
                ts.read_export(self.write("a.csv", text))


class LoadExportsTest(TestCase):
    def test_starts_from_newest_and_skips_other_files(self):
        self.write_week(DEC_7, AB_1=60)
        newest = self.write_week(DEC_14, AB_1=30)
        self.write("temp/other.csv", "a,b\n1,2\n")
        start, days = ts.load_exports("temp")
        self.assertEqual(start.path, newest)
        self.assertEqual(days[DEC_7], [Entry("AB-1", DEC_7, 60)])
        self.assertEqual(len(days), 14)

    def test_starts_from_given_file_but_loads_the_others(self):
        given = self.write_week(DEC_7, AB_1=60)
        self.write_week(DEC_14, AB_1=30)
        start, days = ts.load_exports(given)
        self.assertEqual(start.path, given)
        self.assertIn(DEC_14, days)

    def test_overlapping_exports_are_not_added_together(self):
        self.write("temp/a.csv", ",2026-12-14\nAB-1,10\n")
        self.write("temp/b.csv", ",2026-12-14,2026-12-15\nAB-1,20,0\n")
        self.assertEqual(ts.load_exports("temp")[1][DEC_14], [Entry("AB-1", DEC_14, 20)])

    def test_nothing_to_load(self):
        self.assert_exits(ts.load_exports, "missing")
        self.assert_exits(ts.load_exports, "temp")


class WorklogDateTest(TestCase):
    def test_dates(self):
        for started, day in [("2026-12-14T10:00:00.000+1000", 14),   # Imported, seen from Brisbane
                             ("2026-12-13T19:00:00.000-0500", 14),   # Imported, seen from New York
                             ("2026-12-14T08:00:00.000+1000", 14)]:  # By hand, while still the 13th in UTC
            self.assertEqual(ts.get_worklog_date(started), datetime.date(2026, 12, day))


class FindWeeksTest(TestCase):
    def find(self, *worklogs):
        """Get the status and note for each week, by its Monday
        """
        start, days = ts.load_exports("temp")
        with mock.patch.object(ts.datetime, "date", FixedDate):
            weeks = ts.find_weeks(FakeJira(worklogs), min(start.dates), days)
        ts.print_summary(weeks)
        return {week.monday: (week.status, week.note) for week in weeks}

    def test_done_including_moved_issue(self):
        self.write_week(DEC_14, AB_1=60, OLD_1=30, Lunch=10)
        self.assertEqual(self.find(("AB-1", "2026-12-14T10:00:00.000+1000", 60, ME),
                                   ("NEW-1", "2026-12-14T10:00:00.000+1000", 30, ME)),
                         {DEC_14: ("DONE", "1 with no JIRA issue")})
        self.assertIn("you're up to date", self.output.getvalue())

    def test_partial(self):
        self.write_week(DEC_14, AB_1=60, AB_2=60)
        weeks = self.find(("AB-1", "2026-12-14T00:00:00.000+0000", 60, ME),
                          ("AB-2", "2026-12-14T00:00:00.000+0000", 59, ME),
                          ("AB-1", "2026-12-07T00:00:00.000+0000", 60, ME))
        self.assertEqual(weeks[DEC_14], ("PARTIAL", "1 of 2 entries missing or short"))

    def test_looks_back_to_last_done_week(self):
        for monday in (NOV_23, NOV_30, DEC_7, DEC_14):
            self.write_week(monday, AB_1=60)
        self.assertEqual(self.find(("AB-1", "2026-11-30T00:00:00.000+0000", 60, ME)),
                         {NOV_30: ("DONE", ""), DEC_7: ("TO DO", ""), DEC_14: ("TO DO", "")})
        self.assertIn("Last processed week: 30 Nov - 06 Dec 2026", self.output.getvalue())

    def test_gives_up_looking_back(self):
        self.write_week(DEC_14, AB_1=60)
        self.assertEqual(len(self.find()), 1 + ts.MAX_LOOKBACK_WEEKS)

    def test_later_weeks_without_exports(self):
        self.write_week(NOV_23, Lunch=60)
        self.assertEqual(self.find(("AB-1", "2026-11-30T09:00:00.000+1000", 60, ME),
                                   ("AB-1", "2026-12-07T09:00:00.000+1000", 60, "someone-else")),
                         {NOV_23: ("EMPTY", "nothing to import, 1 with no JIRA issue"),
                          NOV_30: ("DONE", "no file, but JIRA has time"),
                          DEC_7: ("TO DO", "no file"), DEC_14: ("TO DO", "no file")})

    def test_jira_error_is_not_treated_as_a_missing_issue(self):
        self.write_week(DEC_14, BAD_1=60)
        with self.assertRaises(JIRAError):
            self.find()


class ImportReadyWeeksTest(TestCase):
    def run_import(self, *answers, add_errors=None):
        """Import two weeks, returning the issue keys that were added
        """
        weeks = [ts.Week(monday, "TO DO", "", True, [Entry(job, monday, 60) for job in jobs],
                         [Entry("LUNCH", monday, 30)], 0)
                 for monday, jobs in ((DEC_7, ("AB-1", "AB-2")), (DEC_14, ("NEW-1",)))]
        jira = FakeJira(add_errors=add_errors)
        self.answer(*answers)
        try:
            ts.import_ready_weeks(jira, weeks)
        finally:
            self.keys = [key for key, _, _ in jira.added]
        return self.keys

    def test_import_both(self):
        self.assertEqual(self.run_import("", "y", "", "y", ""), ["AB-1", "AB-2", "NEW-1"])
        self.assertIn("Expected total for 07 Dec - 13 Dec 2026: 2h 30m", self.output.getvalue())
        self.assertIn("Imported 2 of 2 weeks", self.output.getvalue())

    def test_quit_before_starting(self):
        self.assertEqual(self.run_import("q"), [])

    def test_enter_does_not_approve_an_import(self):
        self.assertEqual(self.run_import("", "", "q"), [])

    def test_skip(self):
        self.assertEqual(self.run_import("", "s", "y", ""), ["NEW-1"])

    def test_quit_when_confirming(self):
        self.assertEqual(self.run_import("", "y", "q"), ["AB-1", "AB-2"])

    def test_ctrl_c_at_prompt(self):
        self.assertEqual(self.run_import("", KeyboardInterrupt), [])

    def test_failed_entry_is_listed(self):
        self.assertEqual(self.run_import("", "y", "q", add_errors={"AB-1": JIRAError("denied", 403)}), ["AB-2"])
        self.assertRegex(self.output.getvalue(), r"FAILED Mon 07 Dec  AB-1 .*denied")

    def test_interrupted_import_stops(self):
        with self.assertRaises(SystemExit):
            self.run_import("", "y", add_errors={"AB-2": KeyboardInterrupt()})
        self.assertEqual(self.keys, ["AB-1"])


class ImportFileTest(TestCase):
    def test_preview_adds_nothing(self):
        jira = FakeJira()
        ts.import_file(jira, self.write_week(DEC_14, AB_1=60), live_mode=False)
        self.assertEqual(jira.added, [])

    def test_live_mode_needs_approval(self):
        path = self.write_week(DEC_14, AB_1=60, OLD_1=30, Lunch=10)
        midnight = datetime.datetime(2026, 12, 14)
        for answer, added in (("q", []), ("y", [("AB-1", midnight, 3600), ("NEW-1", midnight, 1800)])):
            jira = FakeJira()
            self.answer(answer)
            ts.import_file(jira, path, live_mode=True)
            self.assertEqual(jira.added, added)

    def test_jira_error_stops_before_adding_anything(self):
        jira = FakeJira()
        with self.assertRaises(JIRAError):
            ts.import_file(jira, self.write_week(DEC_14, AB_1=60, BAD_1=60), live_mode=True)
        self.assertEqual(jira.added, [])

    def test_unreadable_file(self):
        self.assert_exits(ts.import_file, FakeJira(), "missing.csv", False)


class CredentialsTest(TestCase):
    def write_config(self, path, name):
        self.write(path, f"jira:\n  url: {name}-url\n  login: {name}-login\n  api_token: {name}-token\n")

    def test_default_config_file(self):
        self.assert_exits(ts.get_credentials, None, None, None, None)
        self.write_config("config.yaml", "default")
        self.assertEqual(ts.get_credentials(None, None, None, None), ("default-url", "default-login", "default-token"))

    def test_explicit_details_win_over_default(self):
        self.write_config("config.yaml", "default")
        self.write_config("other.yaml", "other")
        self.assertEqual(ts.get_credentials("other.yaml", None, None, None), ("other-url", "other-login", "other-token"))
        self.assertEqual(ts.get_credentials(None, "a", "b", "c"), ("a", "b", "c"))

    def test_incomplete_details(self):
        self.write_config("config.yaml", "default")
        self.assert_exits(ts.get_credentials, None, "a", None, None)
        self.assert_exits(ts.get_credentials, "missing.yaml", None, None, None)


if __name__ == "__main__":
    unittest.main()
