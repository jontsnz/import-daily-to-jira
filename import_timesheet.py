#! /usr/bin/env python
"""Imports timesheet from Daily in Daily Export format and turns into JIRA import format.

Usage - help:
    $ python import_timesheet.py -h
    
Usage:
    $ python import_timesheet.py  -j <jira_url> -u <jira_user> -t <jira_api_token> -s temp/Daily.csv --live_mode

Alternatively you can store your JIRA credentials in a config file and use that:
    $ python import_timesheet.py -c myconfig.yaml -s temp/Daily.csv --live_mode

If no config file or JIRA credentials are specified, config.yaml in the current directory is used if present:
    $ python import_timesheet.py -s temp/Daily.csv --live_mode

To see which weeks still need to be imported, and then import them one at a time (asks before each one):
    $ python import_timesheet.py --check
"""

import argparse
import csv
import datetime
import logging
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import NamedTuple, NoReturn

import yaml
from jira import JIRA, JIRAError

logging.basicConfig(
    format='%(asctime)s %(levelname)-8s %(message)s',
    level=logging.INFO)
logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILE = "config.yaml"
DEFAULT_SOURCE_FOLDER = "temp"
# How far --check looks back for a processed week before giving up
MAX_LOOKBACK_WEEKS = 12
ONE_WEEK = datetime.timedelta(days=7)


class Entry(NamedTuple):
    """Time spent on a job on one day. The job is a JIRA issue key, or another word if it has no issue
    """
    job: str
    date: datetime.date
    minutes: int


class Export(NamedTuple):
    """The contents of a CSV file exported from Daily
    """
    path: str
    dates: list[datetime.date]
    entries: list[Entry]


@dataclass
class Week:
    """A week's exported entries, compared with the time logged in JIRA
    """
    monday: datetime.date
    status: str  # DONE, PARTIAL, TO DO or EMPTY
    note: str
    has_file: bool
    importable: list[Entry]
    manual: list[Entry]
    jira_minutes: float

    @property
    def name(self) -> str:
        return format_range(self.monday, self.monday + datetime.timedelta(days=6))

    @property
    def is_ready(self) -> bool:
        return self.status == "TO DO" and self.has_file


def fail(message: str) -> NoReturn:
    logger.error(message)
    sys.exit(1)


# --- Reading Daily exports ---

def parse_date(value: str) -> datetime.date:
    """Parse a column header date, in DD/MM/YYYY or YYYY-MM-DD format
    """
    return datetime.datetime.strptime(value, '%d/%m/%Y' if '/' in value else '%Y-%m-%d').date()


def parse_minutes(value: str) -> float:
    """Parse a minutes cell, which may be an int ("27"), a decimal ("27.00") or blank
    """
    return float(value.strip() or 0)


def build_jobno(desc: str) -> str:
    """Get the job from the first word of a description, e.g. JOB-123 from "Job123 cook dinner"
    """
    jobno = desc.upper().replace('-', '').split(' ')[0]
    # Put a hyphen before the first digit
    return re.sub(r'(\d)', r'-\1', jobno, count=1)


def read_export(path: str) -> Export:
    """Read a CSV file exported from Daily, combining the rows for each job

    Raises ValueError or IndexError if it is not a valid export.
    """
    with open(path, newline='', encoding='utf-8') as csvfile:
        header, *rows = [row for row in csv.reader(csvfile) if row and not row[0].startswith('#')]
    dates = [parse_date(value) for value in header[1:]]
    if not dates:
        raise ValueError("it has no dates")

    totals = defaultdict(lambda: [0.0] * len(dates))
    for row in rows:
        job_totals = totals[build_jobno(row[0])]
        for i in range(len(dates)):
            job_totals[i] += parse_minutes(row[i + 1])

    entries = [Entry(job, date, round(job_totals[i]))
               for i, date in enumerate(dates) for job, job_totals in totals.items()]
    return Export(path, dates, [entry for entry in entries if entry.minutes > 0])


def load_exports(source: str) -> tuple[Export, dict[datetime.date, list[Entry]]]:
    """Load every export in a folder, or alongside a given file

    Returns the export to start from (the given file, or the newest in the folder), and the
    entries for each date covered by any of the exports.
    """
    if not os.path.exists(source):
        fail(f"Source {source} does not exist")
    is_folder = os.path.isdir(source)
    folder = source if is_folder else os.path.dirname(source)

    exports = []
    for name in os.listdir(folder or '.'):
        if name.lower().endswith('.csv'):
            path = os.path.join(folder, name)
            try:
                exports.append(read_export(path))
            except (ValueError, IndexError) as e:
                logger.warning(f"Skipping {path}, as it is not a readable Daily export: {e}")
    # Oldest first, so that if exports overlap the one with the latest dates wins
    exports.sort(key=lambda export: (max(export.dates), min(export.dates), export.path))

    candidates = [export for export in exports
                  if is_folder or os.path.basename(export.path) == os.path.basename(source)]
    if not candidates:
        fail(f"No Daily exports found in {source}")

    days = {}
    for export in exports:
        days.update({date: [] for date in export.dates})
        for entry in export.entries:
            days[entry.date].append(entry)
    return candidates[-1], days


# --- Reading from and writing to JIRA ---

def connect_to_jira(jira_url: str, username: str, token: str) -> JIRA:
    try:
        return JIRA(jira_url, basic_auth=(username, token), validate=True)
    except Exception as e:
        fail(f"Unable to connect to JIRA: {e}")


def get_worklog_date(started: str) -> datetime.date:
    """Get the date a JIRA work log is for
    """
    started_date = datetime.datetime.strptime(started, '%Y-%m-%dT%H:%M:%S.%f%z')
    # This script logs time at midnight UTC, which JIRA returns in the user's own timezone
    utc_date = started_date.astimezone(datetime.timezone.utc)
    return utc_date.date() if utc_date.time() == datetime.time(0) else started_date.date()


def get_jira_week(jira: JIRA, account_id: str, monday: datetime.date) -> dict:
    """Get the minutes the user has logged in JIRA in a week, as {(issue key, date): minutes}
    """
    # Search a day either side to allow for timezones. The exact dates are checked below
    start = monday - datetime.timedelta(days=1)
    end = monday + ONE_WEEK
    params = {
        "jql": f'worklogAuthor = currentUser() AND worklogDate >= "{start}" AND worklogDate <= "{end}"',
        "fields": "key",
        "maxResults": 100,
    }
    issue_keys = []
    while True:
        # Called directly as search_issues() uses an endpoint that JIRA Cloud has removed
        page = jira._get_json("search/jql", params=params)
        issue_keys += [issue["key"] for issue in page["issues"]]
        if not page.get("nextPageToken"):
            break
        params["nextPageToken"] = page["nextPageToken"]

    midnight = datetime.datetime.combine(start, datetime.time(0), datetime.timezone.utc)
    after = int(midnight.timestamp() * 1000)
    before = int((midnight + datetime.timedelta(days=9)).timestamp() * 1000)
    minutes = defaultdict(float)
    for key in issue_keys:
        start_at = 0
        while True:
            page = jira._get_json(f"issue/{key}/worklog", params={
                "startedAfter": after, "startedBefore": before, "startAt": start_at, "maxResults": 1000})
            for worklog in page["worklogs"]:
                date = get_worklog_date(worklog["started"])
                if (worklog.get("author", {}).get("accountId") == account_id
                        and monday <= date < monday + ONE_WEEK):
                    minutes[key, date] += worklog["timeSpentSeconds"] / 60
            start_at += len(page["worklogs"])
            if not page["worklogs"] or start_at >= page["total"]:
                break
    return minutes


def find_issue_key(jira: JIRA, job: str, cache: dict[str, str | None]) -> str | None:
    """Get the current key of an issue (it changes if the issue is moved), or None if it is not in JIRA
    """
    if job not in cache:
        cache[job] = None
        if re.fullmatch(r'\w+-\d+', job):
            try:
                cache[job] = jira.issue(job, fields="key").key
            except JIRAError as e:
                if e.status_code != 404:
                    raise
    return cache[job]


def split_entries(jira: JIRA, entries: list[Entry], cache: dict[str, str | None]) -> tuple[list[Entry], list[Entry]]:
    """Split entries into those that can be imported, and those with no JIRA issue
    """
    importable = []
    manual = []
    for entry in entries:
        key = find_issue_key(jira, entry.job, cache)
        if key:
            importable.append(entry._replace(job=key))
        else:
            manual.append(entry)
    return importable, manual


def import_entries(jira: JIRA, entries: list[Entry]) -> None:
    """Add entries to JIRA, listing any that fail
    """
    added = 0
    failed = []
    try:
        for entry in entries:
            try:
                jira.add_worklog(entry.job, timeSpentSeconds=entry.minutes * 60,
                                 started=datetime.datetime.combine(entry.date, datetime.time(0)))
                added += 1
            except Exception as e:
                failed.append((entry, getattr(e, "text", None) or e))
            print(f"\r  Adding entries: {added + len(failed)}/{len(entries)}", end="", flush=True)
    except KeyboardInterrupt:
        print(f"\n  Interrupted after adding {added} of {len(entries)} entries. The one in progress may also have been added.")
        print("  Add the rest by hand, as importing them again would duplicate the ones already added.")
        sys.exit(1)
    print(f"\n  Added {added} of {len(entries)} entries.")
    for entry, error in failed:
        print(f"      FAILED {format_entry(entry)}: {error}")
    if failed:
        print("  Add the failed entries by hand, as importing them all again would duplicate the rest.")


# --- Displaying and asking ---

def format_range(first: datetime.date, last: datetime.date) -> str:
    return f"{first:%d %b} - {last:%d %b %Y}"


def format_minutes(minutes: float) -> str:
    hours, mins = divmod(round(minutes), 60)
    return f"{hours}h {mins:02}m"


def format_entry(entry: Entry) -> str:
    return f"{entry.date:%a %d %b}  {entry.job:<14} {entry.minutes:>4} mins"


def total_minutes(entries: list[Entry]) -> int:
    return sum(entry.minutes for entry in entries)


def group_by_day(entries: list[Entry]) -> list[tuple[datetime.date, list[Entry]]]:
    by_day = defaultdict(list)
    for entry in entries:
        by_day[entry.date].append(entry)
    return sorted(by_day.items())


def ask(prompt: str, answers: str) -> str:
    """Ask for one of the given comma separated answers. Ctrl-C and end of input count as q
    """
    while True:
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "q"
        if answer in answers.split(","):
            return answer


def preview_entries(importable: list[Entry], manual: list[Entry]) -> None:
    """Show what an import would add to JIRA, by day, and what has to be entered by hand
    """
    for date, entries in group_by_day(importable):
        print(f"  {date:%a %d %b}  {total_minutes(entries) / 60:>5.1f}h")
        for entry in entries:
            print(f"      {entry.job:<14} {entry.minutes:>4} mins")
    if manual:
        print("\n  No JIRA issue, so enter by hand if needed:")
        for entry in manual:
            print(f"      {format_entry(entry)}")
    print(f"\n  Would add {len(importable)} entries ({total_minutes(importable) / 60:.1f}h) to JIRA. Nothing has been added yet.")
    if manual:
        print(f"  The total should be {format_minutes(total_minutes(importable + manual))} once you have entered the others by hand.")


# --- Importing a single file ---

def import_file(jira: JIRA, path: str, live_mode: bool) -> None:
    """Show what importing a file would do, then import it in live mode if the user approves
    """
    try:
        export = read_export(path)
    except (OSError, ValueError, IndexError) as e:
        fail(f"Unable to read {path} as a Daily export: {e}")

    print(f"\n{path} ({format_range(min(export.dates), max(export.dates))})\n")
    importable, manual = split_entries(jira, export.entries, {})
    preview_entries(importable, manual)
    if live_mode and importable:
        if ask("\nImport these entries into JIRA? (y = yes, q = quit) ", "y,q") == "y":
            import_entries(jira, importable)


# --- Checking for and importing missing weeks ---

def check_week(jira: JIRA, account_id: str, monday: datetime.date, days: dict[datetime.date, list[Entry]],
               cache: dict[str, str | None]) -> Week:
    """Compare a week's exported entries with the time logged in JIRA
    """
    logged = get_jira_week(jira, account_id, monday)
    dates = [monday + datetime.timedelta(days=i) for i in range(7)]
    has_file = any(date in days for date in dates)
    # Issues with time logged are known to exist, so don't need looking up
    cache.update({key: key for key, _ in logged})
    importable, manual = split_entries(jira, [entry for date in dates for entry in days.get(date, [])], cache)
    missing = sum(logged.get((entry.job, entry.date), 0) < entry.minutes for entry in importable)

    if not has_file:
        status, note = ("DONE", "no file, but JIRA has time") if logged else ("TO DO", "no file")
    elif not importable:
        status, note = "EMPTY", "nothing to import"
    elif missing == 0:
        status, note = "DONE", ""
    elif missing == len(importable):
        status, note = "TO DO", "JIRA only has other time" if logged else ""
    else:
        status, note = "PARTIAL", f"{missing} of {len(importable)} entries missing or short"
    if manual:
        note += f"{', ' if note else ''}{len(manual)} with no JIRA issue"

    return Week(monday, status, note, has_file, importable, manual, sum(logged.values()))


def find_weeks(jira: JIRA, first_date: datetime.date, days: dict[datetime.date, list[Entry]]) -> list[Week]:
    """Check each week from the given date up to last week, going back further if none have been processed
    """
    today = datetime.date.today()
    last_week = today - datetime.timedelta(days=today.weekday()) - ONE_WEEK
    monday = min(first_date - datetime.timedelta(days=first_date.weekday()), last_week)

    account_id = jira.myself()["accountId"]
    cache = {}
    weeks = []
    while monday <= last_week:
        weeks.append(check_week(jira, account_id, monday, days, cache))
        monday += ONE_WEEK
    for _ in range(MAX_LOOKBACK_WEEKS):
        if any(week.status == "DONE" for week in weeks):
            break
        weeks.insert(0, check_week(jira, account_id, weeks[0].monday - ONE_WEEK, days, cache))
    return weeks


def print_summary(weeks: list[Week]) -> None:
    """Show the status of each week, the last one processed and those still to be processed
    """
    print(f"  {'Week':<22}  {'File':>6}  {'JIRA':>6}  Status")
    for week in weeks:
        file_hours = f"{total_minutes(week.importable + week.manual) / 60:.1f}h" if week.has_file else "-"
        note = f"  ({week.note})" if week.note else ""
        print(f"  {week.name:<22}  {file_hours:>6}  {week.jira_minutes / 60:>5.1f}h  {week.status}{note}")

    done = [week for week in weeks if week.status == "DONE"]
    to_do = [week for week in weeks if week.status in ("TO DO", "PARTIAL")]
    print(f"\nLast processed week: {done[-1].name if done else 'none found'}")
    if not to_do:
        print("Still to process: nothing, you're up to date")
        return
    print("Still to process:")
    for week in to_do:
        if week.is_ready:
            action = "ready to import"
        elif week.has_file:
            action = "add the missing entries by hand, as importing again would duplicate the rest"
        else:
            action = "export it from Daily first"
        print(f"  {week.name}: {action}")


def confirm_week(week: Week) -> str:
    """Show the total to expect for a week, then wait for the user to confirm it

    Returns an empty string to move on, or q to quit.
    """
    entries = week.importable + week.manual
    print(f"\n  Expected total for {week.name}: {format_minutes(total_minutes(entries))}")
    for date, day_entries in group_by_day(entries):
        print(f"      {date:%a %d %b}  {format_minutes(total_minutes(day_entries)):>7}")
    if week.jira_minutes:
        print(f"  Plus {format_minutes(week.jira_minutes)} that was already in JIRA before this import.")
    return ask("\nPress Enter once you have confirmed the total, to move on (q = quit) ", ",q")


def import_ready_weeks(jira: JIRA, weeks: list[Week]) -> None:
    """Lead the user through each week: a test run, a live run if they approve it, then a pause to confirm the total
    """
    count = "is 1 week" if len(weeks) == 1 else f"are {len(weeks)} weeks"
    if ask(f"\nThere {count} ready to import. Press Enter to start (q = quit) ", ",q") == "q":
        return

    imported = 0
    for i, week in enumerate(weeks, start=1):
        print(f"\n=== Week {i} of {len(weeks)}: {week.name} (test run) ===\n")
        preview_entries(week.importable, week.manual)
        if week.jira_minutes:
            print(f"  Note: JIRA already has {format_minutes(week.jira_minutes)} of other time in this week.")
        answer = ask(f"\nImport {week.name} into JIRA? (y = yes, s = skip, q = quit) ", "y,s,q")
        if answer == "q":
            break
        if answer == "s":
            continue
        import_entries(jira, week.importable)
        imported += 1
        if confirm_week(week) == "q":
            break

    print(f"\nImported {imported} of {len(weeks)} weeks.")


def check_weeks(jira: JIRA, source: str) -> None:
    """Show which weeks have been processed in JIRA, then offer to import those that are ready
    """
    start, days = load_exports(source)
    weeks = find_weeks(jira, min(start.dates), days)
    print(f"\nStarting from: {start.path} ({format_range(min(start.dates), max(start.dates))})\n")
    print_summary(weeks)

    ready = [week for week in weeks if week.is_ready]
    # Only offer if there is someone there to ask
    if ready and sys.stdin.isatty():
        import_ready_weeks(jira, ready)


# --- Command line ---

def get_credentials(config_file: str | None, jira_url: str | None, username: str | None,
                    token: str | None) -> tuple[str, str, str]:
    """Get the JIRA URL, login and API token from the config file or the command line
    """
    # Fall back to the default config file if no config file or credentials were specified
    if (config_file is None and jira_url is None and username is None and token is None
            and os.path.exists(DEFAULT_CONFIG_FILE)):
        logger.info(f"Using default config file: {DEFAULT_CONFIG_FILE}")
        config_file = DEFAULT_CONFIG_FILE

    if config_file is not None:
        if not os.path.exists(config_file):
            fail(f"Config file {config_file} does not exist")
        with open(config_file, encoding='utf-8') as f:
            config = yaml.safe_load(f)['jira']
        jira_url, username, token = config['url'], config['login'], config['api_token']

    if jira_url is None or username is None or token is None:
        fail(f"JIRA URL, username and API token must all be specified {'in the config file' if config_file else 'if there is no config file'}")
    return jira_url, username, token


def build_parser() -> argparse.ArgumentParser:
    """Build the command line parser. Keep the help to about 12 lines
    """
    ap = argparse.ArgumentParser(
        usage="%(prog)s (-s FILE | --check) [options]",
        add_help=False,
        description="Import a Daily CSV export into JIRA. Nothing is added without your approval.",
        formatter_class=lambda prog: argparse.HelpFormatter(prog, max_help_position=32))
    ap.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    ap.add_argument("-s", "--source_file", metavar="FILE", help="CSV file exported from Daily")
    ap.add_argument("--check", action="store_true",
                    help=f"import missing weeks (-s default: {DEFAULT_SOURCE_FOLDER})")
    ap.add_argument("--live_mode", action=argparse.BooleanOptionalAction, default=False,
                    help="import the -s file (otherwise only previews it)")
    ap.add_argument("-c", "--config_file", metavar="FILE", help=f"JIRA details file (default: {DEFAULT_CONFIG_FILE})")
    ap.add_argument("-j", "--jira_url", metavar="URL", help="JIRA URL (use -j, -u and -t instead of -c)")
    ap.add_argument("-u", "--username", metavar="USER", help="JIRA username")
    ap.add_argument("-t", "--token", metavar="TOKEN", help="JIRA API token")
    return ap


def parse_opt():
    """Parse command line options, showing the full help if none are given
    """
    ap = build_parser()
    if len(sys.argv) == 1:
        ap.print_help()
        sys.exit(0)
    opt = ap.parse_args()
    if opt.check and opt.live_mode:
        ap.error("--check cannot be used with --live_mode")
    if not opt.check and opt.source_file is None:
        ap.error("the following arguments are required: -s/--source_file (or use --check)")
    return opt


def main():
    opt = parse_opt()
    jira = connect_to_jira(*get_credentials(opt.config_file, opt.jira_url, opt.username, opt.token))
    try:
        if opt.check:
            check_weeks(jira, opt.source_file or DEFAULT_SOURCE_FOLDER)
        else:
            import_file(jira, opt.source_file, opt.live_mode)
    except JIRAError as e:
        fail(f"Unable to read from JIRA: {e.status_code} {e.text}")


if __name__ == "__main__":
    main()
