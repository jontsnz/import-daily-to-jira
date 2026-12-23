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
import logging
import csv
import datetime
from collections import defaultdict
from jira import JIRA, JIRAError
import sys
import os
import yaml

logging.basicConfig(
    format='%(asctime)s %(levelname)-8s %(message)s',
    level=logging.INFO)
logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILE = "config.yaml"
DEFAULT_SOURCE_FOLDER = "temp"
# How far --check looks back for a processed week before giving up
MAX_LOOKBACK_WEEKS = 12

def read_source_data_from_file(source_file: str) -> list:
    """Read the CSV file straight from Daily
    """
    logger.info("Processing source file: %s", source_file)
    with open(source_file, newline='', encoding='utf-8') as csvfile:
        csv_reader = csv.reader(csvfile, delimiter=',', quotechar='"')
        data = [row for row in csv_reader]

    # Skip the rows starting with #
    data = [row for row in data if not row[0].startswith('#')]

    # show the jobs
    # for row in data[1:]:
    #     jobno = row[0].upper().replace('-','').split(' ')[0]
    #     logger.info(f"Job: {jobno} ==> {row[0]}")
    return data

def parse_minutes(value) -> float:
    """Parse a minutes cell, which may be an int ("27"), a decimal ("27.00") or blank
    """
    if isinstance(value, (int, float)):
        return value
    value = value.strip()
    return float(value) if value else 0.0

def consolidate_data(data: list) -> list:
    """ Consolidate the data by jobno
    """
        
    # build a dictionary of jobnos containing a list of jobs that match
    job_dict = {}
    for i in range(1, len(data)):
        row = data[i]
        jobno = build_jobno(row[0])
        if jobno in job_dict:
            job_dict[jobno].append(i)
        else:
            job_dict[jobno] = [i]

    # show the job_dicts
    # for jobno, jobs in job_dict.items():
    #     logger.info(f"Job: {jobno} ==> {jobs}")
        
    # build a new data array combining the cells for each jobno
    consolidated_data = [data[0]]
    for jobno, jobs in job_dict.items():
        new_row = [jobno]
        for i in range(1, len(data[0])):
            new_row.append(round(sum(parse_minutes(data[j][i]) for j in jobs)))
        consolidated_data.append(new_row)

    return consolidated_data
    
def build_jobno(desc: str) -> str:
    jobno = desc.upper().replace('-','').split(' ')[0]
    # find the index of the first digit in jobno
    for i in range(len(jobno)):
        if jobno[i].isdigit():
            proj =  jobno[:i]
            seq = jobno[i:]
            jobno = proj + '-' + seq
            break
    return jobno

def build_daily_totals(data: list) -> list:
    # sum the mins for each day (column)
    daily_totals = [0.0] * len(data[0])
    for row in data[1:]:
        for i in range(1, len(row)):
            daily_totals[i] += parse_minutes(row[i])
        
    # display the column headers
    total_mins = 0
    for i in range(1, len(data[0])):
        total_mins += daily_totals[i]
        # logger.info(f"{i}: {data[0][i]}: {daily_totals[i]} mins")
    logger.info(f"Total mins: {total_mins} for {len(data[0])-1} days and {len(data)-1} jobs")
    logger.info("=====================================")

    return daily_totals

def display_data(data: list) -> None:
    """ show jobs by day, where there are mins > 0
    """
    start_col = 1
    end_col = len(data[0])
    logger.info(f"Jobs by day from {data[0][start_col]} to {data[0][end_col-1]}")
    for i in range(start_col, end_col):
        work_date = data[0][i]
        worklog_date = datetime.datetime.strptime(work_date, '%d/%m/%Y').strftime('%Y-%m-%dT%H:%M:%S.000+0000')
        logger.info(f"{worklog_date}")
        for j in range(1, len(data)):
            row = data[j]
            if parse_minutes(row[i]) > 0:
                # display padding row[0] to 20 space
                job_no = row[0]
                mins_worked = row[i]
                logger.info(f" {job_no:14} {mins_worked} mins")
    return
    
def convert_data_to_work_logs(data: list) -> list:
    work_logs = []
    for i in range(1, len(data[0])):
        # source date could be in format DD/MM/YYYY or YYYY-MM-DD
        worklog_date = data[0][i]
        if '/' in worklog_date:  # DD/MM/YYYY format
            # Convert to YYYY-MM-DDT00:00:00.000+0000 format
            worklog_date = datetime.datetime.strptime(worklog_date, '%d/%m/%Y').strftime('%Y-%m-%dT%H:%M:%S.000+0000')
        elif '-' in worklog_date:  # YYYY-MM-DD format
            # Convert to YYYY-MM-DDT00:00:00.000+0000 format
            worklog_date = datetime.datetime.strptime(worklog_date, '%Y-%m-%d').strftime('%Y-%m-%dT%H:%M:%S.000+0000')
        else:
            logger.error(f"Invalid date format in column header: {data[0][i]}")
            sys.exit(1)
        for j in range(1, len(data)):
            row = data[j]
            if parse_minutes(row[i]) > 0:
                job_no = row[0]
                mins_worked = row[i]
                work_log = {
                    "date_worked": worklog_date,
                    "job_number": job_no,
                    "minutes_worked": mins_worked
                }
                work_logs.append(work_log)
    return work_logs
    
def display_work_logs(work_logs: list) -> None:
    """ show all the work logs
    """
    for work_log in work_logs:
        logger.info(f"{work_log['date_worked']} {work_log['job_number']} {work_log['minutes_worked']} mins")
    return
    
def connect_to_jira(jira_url: str, jira_username: str, jira_api_token: str) -> JIRA:
    """Connect to JIRA
    """

    # Connect to JIRA
    try:
        jira = JIRA(jira_url, basic_auth=(jira_username, jira_api_token), validate=True)
    except Exception as e:
        logger.error(f"Unable to connect to JIRA: {e}")
        sys.exit(1)
    return jira

def import_work_logs(work_logs: list, jira_url: str, username: str, token: str, live_mode: bool) -> None:
    jira = connect_to_jira(jira_url, username, token)
    manual_entry_jobs = {}
    
    logger.info(f"Importing {len(work_logs)} work logs to JIRA...")
    cnt = 0
    total_minutes_worked = 0
    for work_log in work_logs:
        cnt += 1
        worklog_date = work_log['date_worked']
        started_date = datetime.datetime.strptime(worklog_date, '%Y-%m-%dT%H:%M:%S.000+0000')
        issue_key = work_log['job_number']
        minutes_worked = work_log['minutes_worked']
        total_minutes_worked += minutes_worked

        try:
            issue = jira.issue(issue_key)
        except Exception as e:
            if issue_key in manual_entry_jobs:
                manual_entry_jobs[issue_key].append(work_log)
            else:
                manual_entry_jobs[issue_key] = [work_log]
            logger.warning(f"Warning: Could not find issue with key {issue_key}. Skipping...")
            continue

        try:
            # Convert minutes to seconds for JIRA's worklog API
            seconds_worked = minutes_worked * 60
            if live_mode:
                jira.add_worklog(issue, timeSpentSeconds=seconds_worked, started=started_date)
                logger.info(f"{cnt}/{len(work_logs)}: Successfully added work log of {minutes_worked} minutes to issue {issue_key} on {worklog_date}.")
            else:
                logger.info(f"{cnt}/{len(work_logs)}: Would have added work log of {minutes_worked} minutes to issue {issue_key} on {worklog_date}.")                
        except Exception as e:
            logger.warning(f"Error: Could not add work log to issue {issue_key}. Reason: {e}")        
    

    if len(manual_entry_jobs) > 0:
        logger.info("The following jobs need to be entered manually:")
        for key, value in manual_entry_jobs.items():
            logger.info(f" {key}")
            for work_log in value:
                worklog_date = work_log['date_worked']
                fmt_date = datetime.datetime.strptime(worklog_date, '%Y-%m-%dT%H:%M:%S.000+0000').strftime('%d/%m/%Y')
                logger.info(f" - {fmt_date} {work_log['minutes_worked']} mins")

    # Display total hours worked
    total_hours_worked = total_minutes_worked / 60
    logger.info(f"Total hours worked: {total_hours_worked:.2f} hours")
    return
        
def parse_header_date(value: str) -> datetime.date:
    """Parse a column header date, in DD/MM/YYYY or YYYY-MM-DD format
    """
    return datetime.datetime.strptime(value, '%d/%m/%Y' if '/' in value else '%Y-%m-%d').date()


def load_source_days(source: str) -> tuple:
    """Load the exported entries from every CSV file in a folder, or alongside a given file

    Returns the file to start from (the given file, or the newest in the folder), its first
    and last dates, and a dictionary of date -> {jobno: minutes} covering all of the files.
    """
    if not os.path.exists(source):
        logger.error(f"Source {source} does not exist")
        sys.exit(1)
    folder = source if os.path.isdir(source) else os.path.dirname(source)
    paths = [os.path.join(folder, name) for name in sorted(os.listdir(folder or '.')) if name.lower().endswith('.csv')]

    exports = []
    for path in paths:
        try:
            data = consolidate_data(read_source_data_from_file(path))
            dates = [parse_header_date(value) for value in data[0][1:]]
            exports.append((max(dates), min(dates), path, dates, data[1:]))
        except (ValueError, IndexError) as e:
            logger.warning(f"Skipping {path}, as it is not a readable Daily export: {e}")
    candidates = [export for export in exports if os.path.isdir(source) or export[2] == source]
    if not candidates:
        logger.error(f"No Daily exports found in {source}")
        sys.exit(1)

    # If files overlap, the one with the latest dates wins
    exports.sort(key=lambda export: export[:3])
    days = {}
    for _, _, _, dates, rows in exports:
        for i, date in enumerate(dates, start=1):
            days[date] = {row[0]: row[i] for row in rows if row[i] > 0}
    last_date, first_date, path = max(candidates, key=lambda export: export[:3])[:3]
    return path, first_date, last_date, days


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
    end = monday + datetime.timedelta(days=7)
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
                        and monday <= date < monday + datetime.timedelta(days=7)):
                    minutes[key, date] += worklog["timeSpentSeconds"] / 60
            start_at += len(page["worklogs"])
            if not page["worklogs"] or start_at >= page["total"]:
                break
    return minutes


def find_issue_key(jira: JIRA, jobno: str, cache: dict) -> str | None:
    """Get the current key of an issue (it changes if the issue is moved), or None if it is not in JIRA
    """
    if jobno not in cache:
        try:
            cache[jobno] = jira.issue(jobno, fields="key").key
        except JIRAError as e:
            if e.status_code != 404:
                raise
            cache[jobno] = None
    return cache[jobno]


def check_week(jira: JIRA, account_id: str, monday: datetime.date, days: dict, cache: dict) -> dict:
    """Compare a week's exported entries with the time logged in JIRA
    """
    logged = get_jira_week(jira, account_id, monday)
    dates = [monday + datetime.timedelta(days=i) for i in range(7)]
    has_file = any(date in days for date in dates)
    entries = [(jobno, date, mins) for date in dates for jobno, mins in days.get(date, {}).items()]

    found = missing = 0
    importable = []
    manual = []
    for jobno, date, mins in entries:
        key = jobno if (jobno, date) in logged else find_issue_key(jira, jobno, cache)
        if key is None:
            manual.append((jobno, date, mins))
            continue
        importable.append((key, date, mins))
        if logged.get((key, date), 0) >= mins:
            found += 1
        else:
            missing += 1

    if not has_file:
        status, note = ("DONE", "no file, but JIRA has time") if logged else ("TO DO", "no file")
    elif found + missing == 0:
        status, note = "EMPTY", "nothing to import"
    elif missing == 0:
        status, note = "DONE", ""
    elif found == 0:
        status, note = "TO DO", "JIRA only has other time" if logged else ""
    else:
        status, note = "PARTIAL", f"{missing} of {found + missing} entries missing or short"
    if manual:
        note += f"{', ' if note else ''}{len(manual)} with no JIRA issue"

    return {
        "monday": monday,
        "status": status,
        "note": note,
        "has_file": has_file,
        "importable": importable,
        "manual": manual,
        "file_hours": sum(mins for _, _, mins in entries) / 60,
        "jira_hours": sum(logged.values()) / 60,
    }


def format_range(first: datetime.date, last: datetime.date) -> str:
    return f"{first:%d %b} - {last:%d %b %Y}"


def format_week(monday: datetime.date) -> str:
    return format_range(monday, monday + datetime.timedelta(days=6))


def preview_week(week: dict) -> None:
    """Show what importing a week would add to JIRA, by day
    """
    by_day = defaultdict(list)
    for key, date, mins in week["importable"]:
        by_day[date].append((key, mins))
    for date, entries in sorted(by_day.items()):
        print(f"  {date:%a %d %b}  {sum(mins for _, mins in entries) / 60:>5.1f}h")
        for key, mins in entries:
            print(f"      {key:<14} {mins:>4} mins")
    print_manual_entries(week["manual"])
    hours = sum(mins for _, _, mins in week["importable"]) / 60
    print(f"\n  Would add {len(week['importable'])} entries ({hours:.1f}h) to JIRA. Nothing has been added yet.")
    if week["manual"]:
        print(f"  The week should total {format_minutes(week['file_hours'] * 60)} once you have entered the others by hand.")
    if week["jira_hours"]:
        print(f"  Note: JIRA already has {week['jira_hours']:.1f}h of other time in this week.")


def print_manual_entries(entries: list) -> None:
    if entries:
        print("\n  No JIRA issue, so enter by hand if needed:")
        for jobno, date, mins in entries:
            print(f"      {date:%a %d %b}  {jobno:<14} {mins:>4} mins")


def ask(prompt: str, answers: str) -> str:
    """Ask for one of the given single letter answers. Ctrl-C and end of input count as q
    """
    while True:
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "q"
        if answer in answers.split(","):
            return answer


def import_week(jira: JIRA, week: dict) -> None:
    """Add a week's entries to JIRA, listing any that fail
    """
    entries = week["importable"]
    added = 0
    failed = []
    try:
        for key, date, mins in entries:
            try:
                jira.add_worklog(key, timeSpentSeconds=mins * 60,
                                 started=datetime.datetime.combine(date, datetime.time(0)))
                added += 1
            except Exception as e:
                failed.append((key, date, mins, getattr(e, "text", None) or e))
            print(f"\r  Adding entries: {added + len(failed)}/{len(entries)}", end="", flush=True)
    except KeyboardInterrupt:
        print(f"\n  Interrupted after adding {added} of {len(entries)} entries. The one in progress may also have been added.")
        print("  Add the rest by hand, as importing this week again would duplicate the ones already added.")
        sys.exit(1)
    print(f"\n  Added {added} of {len(entries)} entries.")
    for key, date, mins, error in failed:
        print(f"      FAILED {date:%a %d %b}  {key:<14} {mins:>4} mins: {error}")
    if failed:
        print("  Add the failed entries by hand, as importing this week again would duplicate the rest.")


def format_minutes(minutes: float) -> str:
    hours, mins = divmod(round(minutes), 60)
    return f"{hours}h {mins:02}m"


def confirm_week(week: dict) -> str:
    """Show the total to expect for a week, then wait for the user to confirm it

    Returns an empty string to move on, or q to quit.
    """
    by_day = defaultdict(float)
    for _, date, mins in week["importable"] + week["manual"]:
        by_day[date] += mins
    print(f"\n  Expected total for {format_week(week['monday'])}: {format_minutes(sum(by_day.values()))}")
    for date, mins in sorted(by_day.items()):
        print(f"      {date:%a %d %b}  {format_minutes(mins):>7}")
    if week["jira_hours"]:
        print(f"  Plus {format_minutes(week['jira_hours'] * 60)} that was already in JIRA before this import.")
    return ask("\nPress Enter once you have confirmed the total, to move on (q = quit) ", ",q")


def import_ready_weeks(jira: JIRA, weeks: list) -> None:
    """Lead the user through each week: a test run, a live run if they approve it, then a pause to confirm the total
    """
    count = "is 1 week" if len(weeks) == 1 else f"are {len(weeks)} weeks"
    if ask(f"\nThere {count} ready to import. Press Enter to start (q = quit) ", ",q") == "q":
        return

    imported = 0
    for i, week in enumerate(weeks, start=1):
        name = format_week(week["monday"])
        print(f"\n=== Week {i} of {len(weeks)}: {name} (test run) ===\n")
        preview_week(week)
        answer = ask(f"\nImport {name} into JIRA? (y = yes, s = skip, q = quit) ", "y,s,q")
        if answer == "q":
            break
        if answer == "s":
            continue
        import_week(jira, week)
        imported += 1
        if confirm_week(week) == "q":
            break

    print(f"\nImported {imported} of {len(weeks)} weeks.")


def check_weeks(source: str, jira_url: str, username: str, token: str) -> None:
    """Show the last week processed in JIRA, and the weeks up to last week still to be processed

    Then offer to import the weeks that are ready, if there is someone there to ask.
    """
    # Only show warnings, to keep the output to just the map
    logger.setLevel(logging.WARNING)
    path, first_date, last_date, days = load_source_days(source)

    one_week = datetime.timedelta(days=7)
    today = datetime.date.today()
    last_week = today - datetime.timedelta(days=today.weekday()) - one_week
    first_week = min(first_date - datetime.timedelta(days=first_date.weekday()), last_week)

    jira = connect_to_jira(jira_url, username, token)
    weeks = []
    cache = {}
    try:
        account_id = jira.myself()["accountId"]
        monday = first_week
        while monday <= last_week:
            weeks.append(check_week(jira, account_id, monday, days, cache))
            monday += one_week
        # Look back until there is a processed week
        for _ in range(MAX_LOOKBACK_WEEKS):
            if any(week["status"] == "DONE" for week in weeks):
                break
            weeks.insert(0, check_week(jira, account_id, weeks[0]["monday"] - one_week, days, cache))
    except JIRAError as e:
        logger.error(f"Unable to read time from JIRA: {e.status_code} {e.text}")
        sys.exit(1)

    print(f"\nStarting from: {path} ({format_range(first_date, last_date)})\n")
    print(f"  {'Week':<22}  {'File':>6}  {'JIRA':>6}  Status")
    for week in weeks:
        file_hours = f"{week['file_hours']:.1f}h" if week["has_file"] else "-"
        note = f"  ({week['note']})" if week["note"] else ""
        print(f"  {format_week(week['monday']):<22}  {file_hours:>6}  {week['jira_hours']:>5.1f}h  {week['status']}{note}")

    done = [week for week in weeks if week["status"] == "DONE"]
    to_do = [week for week in weeks if week["status"] in ("TO DO", "PARTIAL")]
    print(f"\nLast processed week: {format_week(done[-1]['monday']) if done else 'none found'}")
    if to_do:
        print("Still to process:")
        for week in to_do:
            if week["status"] == "PARTIAL":
                action = "add the missing entries by hand, as importing again would duplicate the rest"
            else:
                action = "ready to import" if week["has_file"] else "export it from Daily first"
            print(f"  {format_week(week['monday'])}: {action}")
    else:
        print("Still to process: nothing, you're up to date")

    ready = [week for week in to_do if week["status"] == "TO DO" and week["has_file"]]
    if ready and sys.stdin.isatty():
        import_ready_weeks(jira, ready)


def get_credentials(config_file: str | None, jira_url: str | None, username: str | None, token: str | None) -> tuple:
    """Get the JIRA URL, login and API token from the config file or the command line
    """
    # Fall back to the default config file if no config file or credentials were specified
    if (config_file is None and jira_url is None and username is None and token is None
            and os.path.exists(DEFAULT_CONFIG_FILE)):
        logger.info(f"Using default config file: {DEFAULT_CONFIG_FILE}")
        config_file = DEFAULT_CONFIG_FILE

    if config_file is not None:
        if not os.path.exists(config_file):
            logger.error(f"Config file {config_file} does not exist")
            sys.exit(1)
        with open(config_file, "r") as f:
            config_data = yaml.safe_load(f)
            url = config_data['jira']['url']
            login = config_data['jira']['login']
            api_token = config_data['jira']['api_token']
            if (url is None) or (login is None) or (api_token is None):
                logger.error("JIRA URL, username and API token must be specified in config file if config file is provided") 
                sys.exit(1)
    else:
        if (jira_url is None) or (username is None) or (token is None):
            logger.error("JIRA URL, username and API token must be specified if config file is not provided")
            sys.exit(1)
        url = jira_url
        login = username
        api_token = token

    return url, login, api_token


def process(config_file: str | None, source_file: str | None, jira_url: str | None, username: str | None,
            token: str | None, live_mode: bool, check: bool = False):
    """Process the source file and create the JIRA import file
    """
    url, login, api_token = get_credentials(config_file, jira_url, username, token)

    if check:
        check_weeks(source_file or DEFAULT_SOURCE_FOLDER, url, login, api_token)
        return

    data = read_source_data_from_file(source_file)
    consolidated_data = consolidate_data(data)
    # display_data(consolidated_data)
    work_logs = convert_data_to_work_logs(consolidated_data)
    # display_work_logs(work_logs)
    
    if live_mode:
        proceed = input(f"LIVE mode selected. Proceed with importing {len(work_logs)} time entries? (Y/N) ")
        if proceed.lower() != "y":
            logger.info("Exiting...")
            return        

    import_work_logs(work_logs, url, login, api_token, live_mode)
    logger.info("Done")
    return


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
    ap.add_argument("--live_mode", action=argparse.BooleanOptionalAction, default=False, help="import the -s file (otherwise only previews it)")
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


def main(opt):
    process(**vars(opt))


if __name__ == "__main__":
    opt = parse_opt()
    main(opt)