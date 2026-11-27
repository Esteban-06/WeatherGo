# WeatherGo

WeatherGo pairs a personal digital wardrobe with a local forecast to help make getting dressed a little easier.

## Run the app

Install Python 3.10 or later, then start the app from the repository root:

```powershell
python src\server.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The server creates
`weathergo.sqlite3` in the repository root the first time it runs. The
database is local and should not be committed.

### Configure email verification

Account creation and the guest demo work locally without mail settings. To
enable email codes for account sign-in, configure an SMTP account in the
environment before starting the server:

```powershell
$env:WEATHERGO_SMTP_HOST = "smtp.example.com"
$env:WEATHERGO_SMTP_PORT = "465"
$env:WEATHERGO_SMTP_USE_SSL = "1"
$env:WEATHERGO_SMTP_USERNAME = "your-smtp-username"
$env:WEATHERGO_SMTP_PASSWORD = "your-smtp-password"
$env:WEATHERGO_EMAIL_FROM = "WeatherGo <no-reply@example.com>"
python src\server.py
```

For an SMTP server using STARTTLS, set `WEATHERGO_SMTP_USE_SSL` to `0` and use
its STARTTLS port (commonly `587`). Keep SMTP credentials out of source control.
If mail is not configured or cannot be delivered, account sign-in fails
explicitly rather than displaying or logging the verification code.

New accounts start with a small sample wardrobe; those pieces can be edited or
removed at any time. Account wardrobes, locations, and profile photos are saved
to SQLite. Passwords are stored as salted PBKDF2 hashes. Each account sign-in
requires a six-digit email code that expires after ten minutes.

Choose **Explore the demo** to use the local sample profile without an account.
The demo profile is stored in this browser's local storage.

Weather and city search use the public [Open-Meteo API](https://open-meteo.com/);
the radar is provided by [Windy](https://www.windy.com/). An internet
connection is needed for live weather.

## Run tests

```powershell
python -m unittest discover -s tests
```
