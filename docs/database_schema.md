# WeatherGo Database Schema

The Python server stores account credentials, sessions, profile settings, and
each user's wardrobe in SQLite. The executable schema is
[`database_schema.sql`](./database_schema.sql); it is applied automatically
when the server starts. Existing databases from the earlier wardrobe-only
schema are upgraded with the additional account and ordering columns.

## Tables

### `users`

Stores a unique username and email address, plus a per-account salt and
PBKDF2-HMAC-SHA256 password hash. Plain-text passwords are never stored.

### `user_profiles`

Stores each user's saved location as JSON and an optional profile photo.
Profile data is keyed to the account and removed if the account is deleted.

### `clothing_items` and `user_clothing_items`

Each clothing item belongs to a user's wardrobe through the join table.
`clothing_items` retains the boolean clothing/weather properties and stores
WeatherGo-specific item attributes (category, color, warmth, weather tags, and
display ID) as JSON in `app_data`. The join table's `position` column preserves
the order shown in the wardrobe.

SQLite represents boolean columns as integers constrained to `0` or `1`.

### `sessions`

Stores only a hash of each random, HTTP-only session token and its expiration.
The browser receives the token in a `SameSite=Strict` cookie.

### `login_challenges`

Stores a hashed one-time sign-in code, a random salt, its expiration, and the
remaining attempt count. Codes expire after ten minutes and are limited to
five attempts.

### `login_rate_limits`

Tracks the latest verification email per account so another code cannot be
requested for 30 seconds, including immediately after a successful sign-in.

## Example query

```sql
SELECT ci.*
FROM clothing_items AS ci
JOIN user_clothing_items AS uci
  ON uci.clothing_item_id = ci.clothing_item_id
WHERE uci.user_id = ?
ORDER BY uci.position;
```
