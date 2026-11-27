-- WeatherGo account, wardrobe, and sign-in persistence schema
-- SQLite-compatible SQL

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    email TEXT NOT NULL UNIQUE,
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profiles (
    user_id INTEGER PRIMARY KEY,
    location_json TEXT NOT NULL,
    photo_data TEXT,
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS clothing_items (
    clothing_item_id INTEGER PRIMARY KEY,
    clothing_name TEXT NOT NULL,
    is_pant INTEGER NOT NULL DEFAULT 0 CHECK (is_pant IN (0, 1)),
    is_long_sleeve_shirt INTEGER NOT NULL DEFAULT 0 CHECK (is_long_sleeve_shirt IN (0, 1)),
    is_short_sleeve_shirt INTEGER NOT NULL DEFAULT 0 CHECK (is_short_sleeve_shirt IN (0, 1)),
    is_short INTEGER NOT NULL DEFAULT 0 CHECK (is_short IN (0, 1)),
    is_jacket INTEGER NOT NULL DEFAULT 0 CHECK (is_jacket IN (0, 1)),
    is_hoodie INTEGER NOT NULL DEFAULT 0 CHECK (is_hoodie IN (0, 1)),
    is_breathable INTEGER NOT NULL DEFAULT 0 CHECK (is_breathable IN (0, 1)),
    is_warming INTEGER NOT NULL DEFAULT 0 CHECK (is_warming IN (0, 1)),
    is_cooling INTEGER NOT NULL DEFAULT 0 CHECK (is_cooling IN (0, 1)),
    app_data TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS user_clothing_items (
    user_id INTEGER NOT NULL,
    clothing_item_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, clothing_item_id),
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE,
    FOREIGN KEY (clothing_item_id) REFERENCES clothing_items (clothing_item_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS login_challenges (
    challenge_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    code_salt TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS login_rate_limits (
    user_id INTEGER PRIMARY KEY,
    last_sent_at INTEGER NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_user_clothing_items_clothing_item_id
    ON user_clothing_items (clothing_item_id);
