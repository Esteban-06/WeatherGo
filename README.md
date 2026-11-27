# WeatherGo

WeatherGo pairs a personal digital wardrobe with a local forecast to help make getting dressed a little easier.

## Run the app

Install Node.js 22.5 or newer, open a terminal in the project folder, and run:

```powershell
npm install
npm start
```

WeatherGo is configured to send from a Gmail account over SMTP. Create a Google App Password for the sender account, then put the account address in `SMTP_USER` and `SMTP_FROM`, and the App Password in `SMTP_PASS` in `.env`. The App Password requires 2-Step Verification; enter its 16 characters without spaces. `.env` is ignored by Git. The Gmail SMTP settings are `smtp.gmail.com`, port `587`, with `SMTP_SECURE=false` (STARTTLS). Restart the server after changing `.env`.

Open <http://127.0.0.1:8000>. The local administrator sign-in is username `admin` and password `admin`. Create user accounts through **Create an account**. WeatherGo emails each new user a six-digit verification code. The code expires after 10 minutes; resend is limited to once per minute, and eight incorrect attempts invalidate the code. Sign in with the same email and password after verification.

The admin panel lists account name, email, role, verification state, and registration date. It can delete user accounts and their active sessions, but it does not expose passwords, wardrobe contents, or location. The server stores account records in `data/weathergo.sqlite`; passwords are stored as scrypt hashes, and login sessions use HTTP-only cookies. Wardrobe, profile photo, and location remain in the user's browser, keyed to the server account ID, and are not removed remotely when an account is deleted.

Weather and city search use the public [Open-Meteo API](https://open-meteo.com/); the radar is provided by [Windy](https://www.windy.com/). An internet connection is needed for live weather and email. This server binds to `127.0.0.1` and is for local development only. The shared `admin` / `admin` credentials are intentionally weak; anyone who knows them can manage or delete user accounts. Do not expose this server to a network or use it for production.
