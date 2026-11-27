"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { promisify } = require("node:util");
const { DatabaseSync } = require("node:sqlite");
const nodemailer = require("nodemailer");

function loadLocalEnv() {
  const envPath = path.join(__dirname, ".env");
  if (!fs.existsSync(envPath)) return;
  const content = fs.readFileSync(envPath, "utf8").replace(/^\uFEFF/, "");
  content.split(/\r?\n/).forEach((line) => {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) return;
    const separator = trimmed.indexOf("=");
    if (separator < 1) return;
    const key = trimmed.slice(0, separator).trim();
    let value = trimmed.slice(separator + 1).trim();
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) value = value.slice(1, -1);
    if (process.env[key] === undefined) process.env[key] = value;
  });
}

loadLocalEnv();

if (process.env.NODE_ENV === "production") {
  throw new Error("This WeatherGo server is a local development server, not a production deployment.");
}

const HOST = "127.0.0.1";
const PORT = Number(process.env.PORT) || 8000;
const SESSION_TTL = 8 * 60 * 60 * 1000;
const VERIFICATION_TTL = 10 * 60 * 1000;
const VERIFICATION_RESEND_COOLDOWN = 60 * 1000;
const MAX_VERIFICATION_ATTEMPTS = 8;
const DATA_DIR = path.join(__dirname, "data");
fs.mkdirSync(DATA_DIR, { recursive: true });

const db = new DatabaseSync(process.env.WEATHERGO_DB_PATH || path.join(DATA_DIR, "weathergo.sqlite"));
db.exec("PRAGMA foreign_keys = ON;");
db.exec(`
  CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL CHECK(length(username) BETWEEN 1 AND 60),
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user', 'admin')),
    is_verified INTEGER NOT NULL DEFAULT 0 CHECK(is_verified IN (0, 1)),
    verification_salt TEXT,
    verification_hash TEXT,
    verification_expires_at INTEGER,
    verification_sent_at INTEGER,
    verification_attempts INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
  );
  CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
`);
const userColumns = new Set(db.prepare("PRAGMA table_info(users)").all().map((column) => column.name));
if (!userColumns.has("verification_sent_at")) db.exec("ALTER TABLE users ADD COLUMN verification_sent_at INTEGER");
if (!userColumns.has("verification_attempts")) db.exec("ALTER TABLE users ADD COLUMN verification_attempts INTEGER NOT NULL DEFAULT 0");

const scryptAsync = promisify(crypto.scrypt);
const sessions = new Map();
const smtpHost = process.env.SMTP_HOST || "";
const smtpPort = Number(process.env.SMTP_PORT) || 587;
const smtpSecure = String(process.env.SMTP_SECURE || "false").toLowerCase() === "true";
const smtpUser = process.env.SMTP_USER || "";
const smtpPassword = process.env.SMTP_PASS || "";
const smtpFrom = process.env.SMTP_FROM || "";
const mailTransporter = smtpHost && smtpUser && smtpPassword && smtpFrom
  ? nodemailer.createTransport({
    host: smtpHost,
    port: smtpPort,
    secure: smtpSecure,
    requireTLS: !smtpSecure,
    auth: { user: smtpUser, pass: smtpPassword },
    maxRecipients: 1,
    connectionTimeout: 10000,
    greetingTimeout: 10000,
    socketTimeout: 20000
  })
  : null;

function sendJson(response, status, data, extraHeaders) {
  response.writeHead(status, Object.assign({
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"
  }, extraHeaders || {}));
  response.end(JSON.stringify(data));
}

function makeSessionCookie(token, maxAge) {
  return "weathergo_session=" + token + "; HttpOnly; SameSite=Strict; Path=/; Max-Age=" + maxAge;
}

function setSession(response, userId) {
  const token = crypto.randomBytes(32).toString("base64url");
  sessions.set(token, { userId, expiresAt: Date.now() + SESSION_TTL });
  response.setHeader("Set-Cookie", makeSessionCookie(token, Math.floor(SESSION_TTL / 1000)));
}

function clearSession(request, response) {
  const token = readCookie(request, "weathergo_session");
  if (token) sessions.delete(token);
  response.setHeader("Set-Cookie", makeSessionCookie("", 0));
}

function readCookie(request, name) {
  const cookies = String(request.headers.cookie || "").split(";");
  for (const cookie of cookies) {
    const separator = cookie.indexOf("=");
    if (separator < 0) continue;
    if (cookie.slice(0, separator).trim() === name) {
      try { return decodeURIComponent(cookie.slice(separator + 1).trim()); } catch (_) { return ""; }
    }
  }
  return "";
}

function publicUser(row) {
  return {
    id: Number(row.user_id),
    name: row.username,
    email: row.email,
    role: row.role,
    verified: row.is_verified === 1,
    createdAt: Number(row.created_at)
  };
}

function getSessionUser(request) {
  const token = readCookie(request, "weathergo_session");
  const session = token && sessions.get(token);
  if (!session) return null;
  if (session.expiresAt <= Date.now()) {
    sessions.delete(token);
    return null;
  }
  const row = db.prepare("SELECT user_id, username, email, role, is_verified, created_at FROM users WHERE user_id = ?").get(session.userId);
  if (!row || row.is_verified !== 1) {
    sessions.delete(token);
    return null;
  }
  return publicUser(row);
}

function requireAdmin(request, response) {
  const user = getSessionUser(request);
  if (!user) {
    sendJson(response, 401, { error: "Please sign in to continue." });
    return null;
  }
  if (user.role !== "admin") {
    sendJson(response, 403, { error: "Administrator access is required." });
    return null;
  }
  return user;
}

function normalizeEmail(value) { return String(value || "").trim().toLowerCase(); }
function validEmail(value) { return value.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value); }
function validName(value) { return value.length > 0 && value.length <= 60; }

async function hashSecret(secret, saltHex) {
  const result = await scryptAsync(secret, Buffer.from(saltHex, "hex"), 64);
  return result.toString("hex");
}

function equalHex(left, right) {
  if (typeof left !== "string" || typeof right !== "string" || left.length !== right.length) return false;
  const leftBytes = Buffer.from(left, "hex");
  const rightBytes = Buffer.from(right, "hex");
  return leftBytes.length === rightBytes.length && crypto.timingSafeEqual(leftBytes, rightBytes);
}

async function verifySecret(secret, salt, expectedHash) {
  if (!salt || !expectedHash) return false;
  return equalHex(await hashSecret(secret, salt), expectedHash);
}

function makeVerificationCode() { return crypto.randomInt(0, 1000000).toString().padStart(6, "0"); }

async function sendVerificationEmail(email, code) {
  if (!mailTransporter) throw new Error("SMTP is not configured.");
  await mailTransporter.sendMail({
    from: smtpFrom,
    to: email,
    subject: "Verify your WeatherGo account",
    text: "Your WeatherGo verification code is " + code + ". It expires in 10 minutes. If you did not create this account, you can ignore this email.",
    html: "<div style=\"font-family:Arial,sans-serif;color:#202820;max-width:520px;margin:24px auto;padding:28px;border:1px solid #e9e9e1;border-radius:12px\"><p style=\"color:#638c58;font-size:12px;font-weight:bold;letter-spacing:1px\">WEATHERGO</p><h1 style=\"font-size:24px\">Verify your account</h1><p>Enter this code in WeatherGo to complete your registration:</p><p style=\"font-size:30px;font-weight:bold;letter-spacing:8px;color:#245c43\">" + code + "</p><p>This code expires in 10 minutes. If you did not create this account, you can ignore this email.</p></div>"
  });
}

function issueVerification(rowId) {
  const code = makeVerificationCode();
  const salt = crypto.randomBytes(16).toString("hex");
  const expiresAt = Date.now() + VERIFICATION_TTL;
  return hashSecret(code, salt).then((hash) => {
    db.prepare("UPDATE users SET verification_salt = ?, verification_hash = ?, verification_expires_at = ?, verification_sent_at = ?, verification_attempts = 0 WHERE user_id = ? AND is_verified = 0")
      .run(salt, hash, expiresAt, Date.now(), rowId);
    return { code, expiresAt };
  });
}

function createUser({ name, email, password, role, verified }) {
  const salt = crypto.randomBytes(16).toString("hex");
  return hashSecret(password, salt).then((passwordHash) => {
    const result = db.prepare(`
      INSERT INTO users (username, email, password_salt, password_hash, role, is_verified, created_at)
      VALUES (?, ?, ?, ?, ?, ?, ?)
    `).run(name, email, salt, passwordHash, role, verified ? 1 : 0, Date.now());
    return db.prepare("SELECT user_id, username, email, role, is_verified, created_at FROM users WHERE user_id = ?").get(Number(result.lastInsertRowid));
  });
}

async function ensureFixedAdmin() {
  const fixedEmail = "admin@weathergo.invalid";
  const existingFixed = db.prepare("SELECT user_id FROM users WHERE role = 'admin' AND email = ? COLLATE NOCASE").get(fixedEmail);
  if (existingFixed) return;

  const admins = db.prepare("SELECT user_id FROM users WHERE role = 'admin' ORDER BY user_id").all();
  if (!admins.length) {
    await createUser({ name: "admin", email: fixedEmail, password: "admin", role: "admin", verified: true });
  } else {
    const keepId = Number(admins[0].user_id);
    const salt = crypto.randomBytes(16).toString("hex");
    const passwordHash = await hashSecret("admin", salt);
    db.prepare(`
      UPDATE users
      SET username = 'admin', email = ?, password_salt = ?, password_hash = ?, role = 'admin',
          is_verified = 1, verification_salt = NULL, verification_hash = NULL, verification_expires_at = NULL
      WHERE user_id = ?
    `).run(fixedEmail, salt, passwordHash, keepId);
    db.prepare("UPDATE users SET role = 'user' WHERE role = 'admin' AND user_id <> ?").run(keepId);
  }
  console.log("WeatherGo local admin account is ready. Sign in with username 'admin' and password 'admin'.");
}

async function readJson(request) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request) {
    size += chunk.length;
    if (size > 16384) {
      const error = new Error("Request is too large.");
      error.status = 413;
      throw error;
    }
    chunks.push(chunk);
  }
  if (!chunks.length) return {};
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Request body must be a JSON object.");
    return value;
  } catch (_) {
    const error = new Error("Request body must be valid JSON.");
    error.status = 400;
    throw error;
  }
}

function originIsLocal(request) {
  const origin = request.headers.origin;
  if (!origin) return true;
  try {
    const expected = "http://" + request.headers.host;
    return new URL(origin).origin === expected;
  } catch (_) {
    return false;
  }
}

function validationError(data, includePassword) {
  const name = String(data.name || "").trim();
  const email = normalizeEmail(data.email);
  const password = String(data.password || "");
  if (!validName(name)) return { error: "Enter a name between 1 and 60 characters." };
  if (!validEmail(email)) return { error: "Enter a valid email address." };
  if (includePassword && (password.length < 8 || password.length > 128)) return { error: "Password must be between 8 and 128 characters." };
  return { name, email, password };
}

async function handleApi(request, response, url) {
  const method = request.method || "GET";
  const pathname = url.pathname;

  if (method !== "GET" && !originIsLocal(request)) {
    sendJson(response, 403, { error: "This request did not come from WeatherGo." });
    return;
  }

  if (method === "POST" && pathname === "/api/auth/register") {
    if (!mailTransporter) {
      sendJson(response, 503, { error: "Email verification is not configured. Add SMTP settings to .env and restart WeatherGo." });
      return;
    }
    const data = await readJson(request);
    const checked = validationError(data, true);
    if (checked.error) return sendJson(response, 400, checked);
    if (db.prepare("SELECT user_id FROM users WHERE email = ? COLLATE NOCASE").get(checked.email)) {
      return sendJson(response, 409, { error: "An account with that email already exists." });
    }
    const row = await createUser({ name: checked.name, email: checked.email, password: checked.password, role: "user", verified: false });
    const verification = await issueVerification(Number(row.user_id));
    try {
      await sendVerificationEmail(checked.email, verification.code);
    } catch (error) {
      console.error("WeatherGo could not send a verification email:", error.message);
      db.prepare("DELETE FROM users WHERE user_id = ? AND is_verified = 0").run(Number(row.user_id));
      sendJson(response, 502, { error: "We couldn't send the verification email. Check the SMTP settings and try again." });
      return;
    }
    sendJson(response, 201, { ok: true, expiresAt: verification.expiresAt });
    return;
  }

  if (method === "POST" && pathname === "/api/auth/login") {
    const data = await readJson(request);
    const identifier = String(data.identifier || "").trim();
    const email = normalizeEmail(identifier);
    const password = String(data.password || "");
    const row = db.prepare("SELECT * FROM users WHERE email = ? COLLATE NOCASE OR (role = 'admin' AND username = ? COLLATE NOCASE) LIMIT 1").get(email, identifier);
    if (!row || !(await verifySecret(password, row.password_salt, row.password_hash))) {
      sendJson(response, 401, { error: "Email or password is incorrect." });
      return;
    }
    if (row.is_verified !== 1) {
      sendJson(response, 403, { error: "Verify your account before signing in.", verificationRequired: true });
      return;
    }
    const user = publicUser(row);
    setSession(response, user.id);
    sendJson(response, 200, { ok: true, user });
    return;
  }

  if (method === "POST" && pathname === "/api/auth/verify") {
    const data = await readJson(request);
    const email = normalizeEmail(data.email);
    const code = String(data.code || "").trim();
    const row = db.prepare("SELECT * FROM users WHERE email = ? COLLATE NOCASE AND role = 'user'").get(email);
    if (!row || row.is_verified === 1) {
      sendJson(response, 400, { error: "This verification request is not valid." });
      return;
    }
    if (!row.verification_hash || !row.verification_salt || !row.verification_expires_at) {
      sendJson(response, 400, { error: "There is no active code. Request a new one." });
      return;
    }
    if (Date.now() >= Number(row.verification_expires_at)) {
      sendJson(response, 400, { error: "That code has expired. Request a new code." });
      return;
    }
    if (!/^\d{6}$/.test(code) || !(await verifySecret(code, row.verification_salt, row.verification_hash))) {
      const attempts = Number(row.verification_attempts || 0) + 1;
      if (attempts >= MAX_VERIFICATION_ATTEMPTS) {
        db.prepare("UPDATE users SET verification_attempts = ?, verification_expires_at = ? WHERE user_id = ?").run(attempts, Date.now(), Number(row.user_id));
        sendJson(response, 400, { error: "Too many incorrect attempts. Request a new code." });
      } else {
        db.prepare("UPDATE users SET verification_attempts = ? WHERE user_id = ?").run(attempts, Number(row.user_id));
        sendJson(response, 400, { error: "That code is not correct. Check it and try again." });
      }
      return;
    }
    db.prepare("UPDATE users SET is_verified = 1, verification_salt = NULL, verification_hash = NULL, verification_expires_at = NULL WHERE user_id = ?")
      .run(Number(row.user_id));
    const updated = db.prepare("SELECT user_id, username, email, role, is_verified, created_at FROM users WHERE user_id = ?").get(Number(row.user_id));
    const user = publicUser(updated);
    setSession(response, user.id);
    sendJson(response, 200, { ok: true, user });
    return;
  }

  if (method === "POST" && pathname === "/api/auth/resend-verification") {
    if (!mailTransporter) {
      sendJson(response, 503, { error: "Email verification is not configured. Add SMTP settings to .env and restart WeatherGo." });
      return;
    }
    const data = await readJson(request);
    const email = normalizeEmail(data.email);
    const row = db.prepare("SELECT user_id, is_verified, verification_salt, verification_hash, verification_expires_at, verification_sent_at, verification_attempts FROM users WHERE email = ? COLLATE NOCASE AND role = 'user'").get(email);
    if (!row || row.is_verified === 1) {
      sendJson(response, 400, { error: "This account cannot receive a verification code." });
      return;
    }
    const cooldownRemaining = Number(row.verification_sent_at || 0) + VERIFICATION_RESEND_COOLDOWN - Date.now();
    if (cooldownRemaining > 0) {
      sendJson(response, 429, { error: "Please wait " + Math.ceil(cooldownRemaining / 1000) + " seconds before requesting another code." });
      return;
    }
    const previous = {
      salt: row.verification_salt,
      hash: row.verification_hash,
      expiresAt: row.verification_expires_at,
      sentAt: row.verification_sent_at,
      attempts: row.verification_attempts
    };
    const verification = await issueVerification(Number(row.user_id));
    try {
      await sendVerificationEmail(email, verification.code);
    } catch (error) {
      console.error("WeatherGo could not resend a verification email:", error.message);
      db.prepare("UPDATE users SET verification_salt = ?, verification_hash = ?, verification_expires_at = ?, verification_sent_at = ?, verification_attempts = ? WHERE user_id = ?")
        .run(previous.salt, previous.hash, previous.expiresAt, previous.sentAt, previous.attempts || 0, Number(row.user_id));
      sendJson(response, 502, { error: "We couldn't send a new email. Your previous code is still active; please try again later." });
      return;
    }
    sendJson(response, 200, { ok: true, expiresAt: verification.expiresAt });
    return;
  }

  if (method === "GET" && pathname === "/api/auth/me") {
    const user = getSessionUser(request);
    if (!user) return sendJson(response, 401, { error: "Please sign in." });
    sendJson(response, 200, { user });
    return;
  }

  if (method === "POST" && pathname === "/api/auth/logout") {
    clearSession(request, response);
    sendJson(response, 200, { ok: true });
    return;
  }

  if (method === "GET" && pathname === "/api/admin/accounts") {
    if (!requireAdmin(request, response)) return;
    const users = db.prepare("SELECT user_id, username, email, role, is_verified, created_at FROM users ORDER BY created_at DESC").all();
    sendJson(response, 200, { accounts: users.map(publicUser) });
    return;
  }

  const deleteMatch = pathname.match(/^\/api\/admin\/accounts\/(\d+)$/);
  if (method === "DELETE" && deleteMatch) {
    const admin = requireAdmin(request, response);
    if (!admin) return;
    const id = Number(deleteMatch[1]);
    if (id === admin.id) return sendJson(response, 409, { error: "You cannot delete the administrator account you are using." });
    const target = db.prepare("SELECT role FROM users WHERE user_id = ?").get(id);
    if (!target) return sendJson(response, 404, { error: "That account no longer exists." });
    if (target.role === "admin") return sendJson(response, 403, { error: "Administrator accounts cannot be deleted from this panel." });
    db.prepare("DELETE FROM users WHERE user_id = ?").run(id);
    for (const [token, session] of sessions.entries()) if (session.userId === id) sessions.delete(token);
    sendJson(response, 200, { ok: true });
    return;
  }

  if (pathname.startsWith("/api/")) {
    sendJson(response, 404, { error: "API route not found." });
    return;
  }

  if (method !== "GET" && method !== "HEAD") {
    sendJson(response, 405, { error: "Method not allowed." });
    return;
  }
  const staticFiles = {
    "/": "index.html",
    "/index.html": "index.html",
    "/src/app.js": "src/app.js",
    "/src/styles.css": "src/styles.css"
  };
  const fileName = staticFiles[pathname];
  if (!fileName) {
    response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff" });
    response.end("Not found");
    return;
  }
  const contentTypes = { ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8" };
  response.writeHead(200, { "Content-Type": contentTypes[path.extname(fileName)], "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" });
  if (method === "HEAD") return response.end();
  fs.createReadStream(path.join(__dirname, fileName)).pipe(response);
}

const server = http.createServer((request, response) => {
  const url = new URL(request.url, "http://127.0.0.1:" + PORT);
  Promise.resolve(handleApi(request, response, url)).catch((error) => {
    console.error("WeatherGo request failed:", error);
    if (!response.headersSent) sendJson(response, error.status || 500, { error: error.status ? error.message : "WeatherGo could not complete that request." });
    else response.destroy();
  });
});

ensureFixedAdmin().then(() => {
  if (!mailTransporter) console.warn("SMTP is not configured. Account registration is disabled until .env is configured from .env.example.");
  server.listen(PORT, HOST, () => console.log("WeatherGo is running at http://" + HOST + ":" + PORT));
}).catch((error) => {
  console.error("WeatherGo could not initialize its admin account:", error);
  db.close();
  process.exitCode = 1;
});

function shutdown() {
  server.close(() => {
    db.close();
    process.exit(0);
  });
}
process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);
