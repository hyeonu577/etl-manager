# ETL Manager

An ETL pipeline that automatically collects course information from Canvas LMS and sends notifications via email, calendar, Todoist, and LINE.

## Features

- **Assignments** — Parses due dates, sends email/calendar/Todoist notifications
- **Lecture videos** — Reads the attendance deadline (학습인정기간) from LearningX, sends email/calendar/Todoist notifications
- **Announcements** — Generates summaries via OpenAI, sends email/LINE/Todoist notifications
- **Files** — Saves new file uploads to the NAS over SFTP, sends email and a Todoist review task
- **Other module items** — Detects Zoom sessions, quizzes, lecture videos with no open deadline, etc., sends email/Todoist notifications

Uses SQLite-based hash checking to prevent duplicate notifications.

New course files are saved to the NAS under `/home/Drive/서울대/대학원/<YYYY년 N학기|여름|겨울>/<course>/`, derived from the Canvas course name (e.g. `2026-2 응용전산물리 (001)` → `2026년 2학기/응용전산물리`). Existing folders are reused even when their spacing or Unicode normalization differs.

- Each saved file gets an email and a Todoist task "… 저장 확인" due today, with the NAS path, eTL link and size.
- If a file with the same name and the same content is already in the course folder (for example the same handout posted to another section), it is not saved again and gets no task. A same-named file with different content is saved as `name (2).ext`; nothing on the NAS is overwritten.
- Files are written to `/home/.etl-upload/` first (outside the Synology Drive folder), checked against the size actually stored on the NAS, and moved into place only when complete. Staging files left by interrupted runs are removed after a day.
- Files over 200 MB, files from courses whose semester cannot be read, and files whose upload failed three runs in a row get a "… 수동 다운로드" task with the eTL link instead.
- The first two failures are only logged. A file that reaches its third failure is reported to the health check as failed (`/fail`) once; if that run stops early, the next run reports it.

Lecture video deadlines are not exposed by the Canvas API, so they are read from the LearningX API with a token issued through a Canvas LTI launch (no extra credentials).

- A deadline is registered once per lecture while it is still ahead and the lecture is unwatched, even if the lecture is not open for viewing yet. A changed deadline is registered again.
- A lecture first seen after its deadline, or already watched, is announced as an ordinary module item instead.
- If LearningX cannot be read for a course, lectures not seen before are announced as ordinary module items, the rest of the run continues, and the run is reported to the health check as failed (`/fail`).

## Structure

```
etl-manager/
├── manager.py       # Main ETL orchestration
├── trash_etl.py     # Canvas / LearningX API wrapper
├── nas.py           # SFTP upload to the NAS
├── nas_path.py      # NAS folder and file naming rules
├── test_*.py        # Unit tests
├── true_email/      # Email sending (submodule)
├── true_line/       # LINE messaging (submodule)
└── true_calendar/   # CalDAV calendar (submodule)
```

## Environment Variables

Set the following variables in a `.env` file:

| Variable | Description |
|---|---|
| `CANVAS_API_URL` | Canvas LMS API URL |
| `CANVAS_API_KEY` | Canvas API key |
| `TODOIST_API_TOKEN` | Todoist API token |
| `OPENAI_API_KEY_ETL` | OpenAI API key (for announcement summaries) |
| `HEALTHCHECK_ETL_MANAGER` | Health check endpoint URL |
| `NAS_HOST` | NAS host for SFTP |
| `NAS_SFTP_PORT` | NAS SFTP port |
| `NAS_HYEONU_ID` | NAS user name |
| `NAS_HYEONU_PASSWORD` | NAS password |
| `NAS_HOST_KEY` | NAS SSH host key, `<type> <base64>` as in `known_hosts` (e.g. from `ssh-keyscan -p <port> <host>`); the connection is refused if the server key differs |

## Dependencies

```
canvasapi
html2text
xxhash
openai
paramiko
todoist-api-python
requests
caldav
icalendar
python-dotenv
```

## Usage

```bash
python manager.py
```

## Tests

```bash
python -m unittest
```
