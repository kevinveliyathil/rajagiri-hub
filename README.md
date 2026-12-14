

# Rajagiri Hub

An all-in-one, local-first Windows desktop application built for students at Rajagiri College of Social Sciences. It brings campus Wi-Fi management, Fedena attendance, Moodle LMS resources, College Mail, and the Academic Calendar into a single dark-glass desktop window—with credentials encrypted locally via Windows DPAPI.

## Features

- **Rajagiri Wi-Fi Manager:** Auto-connects to campus captive portals, monitors live signal/latency/uptime, runs built-in speed tests, keeps sessions alive, and auto-switches to the faster campus network.
- **Fedena ERP Attendance:** Syncs subject-wise attendance directly in the background, tracks present/total hours, and opens the portal with auto-login when needed.
- **Moodle LMS Sync:** Fetches enrolled courses, upcoming assignment deadlines, course modules, downloadable local notes, and inline lecture video streaming.
- **College Mail Agent:** Syncs today's and yesterday's inbox messages in the background, supports Google 2FA verification prompts when required, and enforces strict account isolation on account switches.
- **Academic Calendar:** Combines custom personal events with synced Moodle assignment deadlines in one monthly view.
- **Encrypted Credentials Vault:** Stores login credentials locally in SQLite encrypted with Windows DPAPI (`CryptProtectData`), paired with a per-session local API token (`X-Hub-Token`) and one-click vault wipe.

## Tech Stack

- **Backend:** Python, Flask, Werkzeug, SQLite
- **Desktop Shell:** `pywebview` (Edge WebView2)
- **Frontend:** HTML, CSS, Vanilla JavaScript (dark glass UI)
- **Security:** Windows DPAPI credential encryption & localhost-only token-guarded APIs

## Project Structure

```text
rajagiri-hub/
├── app.py                  # Flask server, pywebview shell, and sync orchestrator
├── database.py             # SQLite + Windows DPAPI encrypted credentials vault
├── wifi_engine.py          # Campus Wi-Fi detection, captive portal login, speed tests
├── fedena_engine.py        # Fedena ERP attendance scraper and cache
├── moodle_engine.py        # Moodle courses, deadlines, notes, and video resolver
├── mail_engine.py          # Gmail WebView2 scraping helpers and daily cache
├── academic_calendar.py    # Calendar storage and Moodle deadline merger
├── templates/
│   └── index.html          # Single-page dark glass desktop interface
└── requirements.txt        # Python dependencies
Setup & Usage (Windows)
Clone the repository

PowerShell
git clone [https://github.com/kevinveliyathil/rajagiri-hub.git](https://github.com/kevinveliyathil/rajagiri-hub.git)
cd rajagiri-hub
Create a virtual environment and install dependencies

PowerShell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Run the application

PowerShell
.\.venv\Scripts\python.exe app.py
(For silent background launch without a console window, use pythonw.exe app.py or pass --background to pre-warm at Windows startup.)

First-time setup
Enter your campus credentials inside the in-app Setup Wizard / Credentials Vault. All credentials and caches stay strictly on your local machine (%LOCALAPPDATA%\RajagiriHub).

Privacy & Security
Zero cloud servers or external credential storage—all authentication happens directly between your PC and campus portals.

Database files (*.db), WebView2 browser sessions, and local caches are excluded via .gitignore.
