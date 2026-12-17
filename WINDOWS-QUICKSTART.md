# LeadLift on Windows

## Update an existing installation

Stop the LeadLift server and worker with Ctrl+C before updating. Extract this ZIP into a separate folder. From Command Prompt, run the updater from the extracted folder and pass the path to your existing installation:

```bat
update-windows.cmd "C:\Users\JoePlayo\Projects\LeadLift\leadlift-v7.1"
```

The updater copies the app and scripts, and puts a backup of the previous code in the existing installation folder. It leaves the existing `.env`, database, and virtual environment in place. Start the server and worker again using the existing folder.

See [COMMUNICATIONS-WINDOWS.md](COMMUNICATIONS-WINDOWS.md) in the extracted ZIP for the SMS and prerecorded voicemail test.

## New installation

Extract the ZIP and open Command Prompt in the folder containing `requirements.txt`. Python 3.11 or 3.12 is required.

```bat
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
if not exist .env copy .env.example .env
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Use `py -3.11` if that is the installed version. Open http://localhost:8000/dashboard/ and register a test workspace. For scoring, add your Groq key to `GROQ_API_KEY` in `.env`. Do not share the key.

Open a second Command Prompt in the same folder and run the worker:

```bat
.venv\Scripts\python.exe -m app.worker
```

The inbox shows whether a worker has recently checked in. Previously failed jobs do not restart automatically. Select those leads and choose Requalify to queue them again.

## Password recovery

To reset an existing account locally, from the installation folder run:

```bat
.venv\Scripts\python.exe -m scripts.reset_password
```

Enter the account email or local admin username and a new password when prompted. Existing sessions for that account will be signed out.

The dashboard's Forgot password email flow requires a verified Postmark sender. Set `PASSWORD_RESET_FROM` and `PASSWORD_RESET_POSTMARK_TOKEN` in your private `.env` and set `APP_BASE_URL` to the address users actually open. Restart the server after changing these settings. Links expire after 30 minutes and can be used once. The local admin username may not be an email address; use the command above for that account.

Email automation and internal staff alerts have additional provider setup described in `docs/V7_1_EMAIL_AUTOMATION.md` and `docs/TEAM_ALERTS.md`.
