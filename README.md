# Daily Timesheet Importer

Imports timesheet data exported from Daily (Mac app) into JIRA. 
Any issues which could not be found in JIRA are shown at the end for manual entry.

## Assumptions

The following assumptions have been made:

- You are using [Daily](https://dailytimetracking.com/) to track time.
- You have exported a CSV from Daily using "Export data..." and selected the "Daily" Report in CSV format for a given date range, with Duration in total minutes.
- When you record your entries in Daily, you use the JIRA Issue Key as your first word, either with or without hyphens. eg "JOB-123 eat lunch" or "Job123 cook dinner"
- You don't care what time of the day the work was done - you just want the time logged in JIRA against the right issue on the right day.
- You have a JIRA API key (which you can get from "Manage Account" -> "Security" -> "API token")
- You hate manually transcribing data from one place to another and would rather trust a mindless computer program to do it for you!

### Warning

This importer does not check to see if you've already imported a timesheet, so it's up to you to ensure you don't import the same one twice!

## Usage

Use the ```--live_mode``` flag when you are ready. Defaults to test mode which shows what would have been imported, and any issues that could not be found.

### Example usage:

```bash
python import_timesheet.py  -j <jira_url> -u <jira_user> -t <jira_api_token> -s DailyExportSample.csv
```

Alternatively, you can use a config file to store your JIRA credentials.

### Example usage with config file:

```bash
python import_timesheet.py  -c myconfig.yaml -s DailyExportSample.csv
```

If you don't specify a config file or any JIRA credentials, `config.yaml` in the current directory is used if it exists:

```bash
python import_timesheet.py -s DailyExportSample.csv
```

### Checking for and importing missing weeks

```bash
python import_timesheet.py --check
```

This finds the newest export in the `temp` folder (use `-s` to give a different folder, or a file to start from), then compares each week up to last week with the time you have logged in JIRA. If the newest export hasn't been imported, it looks back up to 12 weeks for the last one that was.

Press Enter after the summary, and it leads you through the weeks that are ready to import, oldest first. For each one it shows a test run, and asks before adding anything to JIRA: `y` imports the week and moves on to the next, `s` skips it and `q` quits.

After each import it shows the total hours to expect for the week, including anything you need to enter by hand, and waits. Once you've finished those entries and confirmed the total in your timesheet tool, press Enter to move on to the next week.

| Status | Meaning |
| --- | --- |
| DONE | Everything that can be imported is in JIRA. A week with no export counts as done if JIRA has any time for it |
| PARTIAL | Some entries are missing, or have less time in JIRA than in the export |
| TO DO | None of the export is in JIRA, or there is no export and no time in JIRA |
| EMPTY | The export has nothing that can be imported |

## Running the tests

```bash
python -m unittest
```

The tests use a fake JIRA, so nothing is read from or added to your real one.

## License

This project is licensed under the terms of the MIT license.