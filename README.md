Rajagiri Hub

A unified, dark-glass Windows desktop application that brings all essential Rajagiri campus services—Wi-Fi, Fedena ERP, Moodle LMS, College Mail, and Academic Calendar—into a single fast, local workspace.

Built with Python, Flask, and pywebview (Edge WebView2).

Features

Rajagiri Wi-Fi Gateway

One-click login and logout for the campus Sophos captive portal (172.16.0.20:8090).

Best Net / Auto-Switch: Benchmarks Rajagiri vs Rajagiri 2 and automatically switches when speeds drop below your chosen threshold.

Background Keep-Alive heartbeat and live telemetry (SSID, signal strength, ping, uptime, and quick speed test).

Fedena ERP Attendance Agent

Silent background attendance sync with subject-wise percentages.

Automatic 75% safe-skip / classes-needed calculation and OD tracking.

One-click portal launcher with auto-fill login.

Moodle LMS & Notes Vault

Syncs upcoming assignment deadlines and enrolled courses in the background.

Browse course modules, download notes locally into organized subject folders, and watch class videos directly inside the app.

College Mail Agent

Background WebView2 Mail Agent that fetches and categorizes daily campus emails (Today / Yesterday views).

Full in-app email reader with quick links, attachments, and one-click + Calendar scheduling.

Supports Google 2FA / Phone Prompt verification and strict account isolation when switching users.

Academic Calendar

Monthly calendar view with color-coded indicators for Moodle submissions, exams, holidays, and milestones.

Automatically merges synced Moodle assignment deadlines into the upcoming schedule.

Privacy & Local Security

Encrypted Credentials Vault: Credentials are stored locally in SQLite and encrypted using Windows DPAPI inside %LOCALAPPDATA%\RajagiriHub.

Local API Guard: All /api/* endpoints are locked to 127.0.0.1 / localhost and protected with a per-session X-Hub-Token.

Selective Setup: Connect Rajagiri Wi-Fi first, then add Fedena, Moodle, or College Mail whenever you want.

Tech Stack

Backend: Python 3, Flask, Werkzeug

Desktop Shell: pywebview (Microsoft Edge WebView2)

Frontend: HTML5, CSS3 (Dark Glassmorphism with Obsidian, Arctic Slate, and Emerald Matte themes), Vanilla JavaScript

Storage & Security: SQLite + Windows DPAPI encryption

Getting Started

Prerequisites

Windows 10 / 11 (with Microsoft Edge WebView2 Runtime installed)

Python 3.10+

Installation

Clone the repository

git clone https://github.com/kevinveliyathil/rajagiri-hub.git
cd rajagiri-hub


Create and activate a virtual environment

python -m venv .venv
.\.venv\Scripts\Activate.ps1


Install dependencies

.\.venv\Scripts\python.exe -m pip install -r requirements.txt


Run Rajagiri Hub

.\.venv\Scripts\python.exe app.py


Launch Modes & Shortcuts

Normal Launch: python app.py (or pythonw.exe app.py for windowless console launch via a Desktop shortcut).

Silent Pre-Warm (Startup): pythonw.exe app.py --background starts the app hidden so clicking the shortcut wakes it instantly.

Clean Quit: python app.py --quit cleanly shuts down the background server and WebView2 windows.

Project Structure

rajagiri_hub/
├── app.py                  # Flask server, pywebview shell, and sync orchestrator
├── database.py             # Encrypted SQLite credentials vault and settings
├── wifi_engine.py          # Campus Wi-Fi detection, Sophos auth, speed test & switching
├── fedena_engine.py        # Fedena ERP HTTP sync and attendance calculator
├── moodle_engine.py        # Moodle LMS sync, module parser, notes downloader & video resolver
├── mail_engine.py          # Daily mail cache, parser, and WebView2 Gmail scripts
├── academic_calendar.py    # Calendar events and Moodle deadline integration
├── templates/
│   └── index.html          # Single-file dark-glass UI
└── requirements.txt        # Python dependencies


Disclaimer

This is an independent, student-built desktop utility created to streamline access to campus portals. All credentials and cached data remain strictly on your local machine.
