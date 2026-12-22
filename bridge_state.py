import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

MARKER = re.compile(r"`?\[bridge:([a-f0-9]{32}):([a-f0-9]{32}):(\d{1,2})\]`?\s*$")
START = re.compile(r"^/?discuss(?:\s+(\d{1,6}))?(?:\s*:\s*|\s+|$)(.*)$", re.I | re.S)
STRIP = re.compile(r"(?:<@!?\d+>\s*)?`?\[(?:discuss|bridge):[^\]\n]*\]`?", re.I)
IMPORT_LEGACY_ATTEMPTS_AS_SPENT = "INSERT INTO provider_budget SELECT 'legacy:' || rowid, bot, at, at+86400, 1 FROM request_budget"
PENDING_COLUMNS = {
    "pending_token": "TEXT NOT NULL DEFAULT ''",
    "pending_target": "INTEGER",
    "pending_remaining": "INTEGER",
}


class State:
    def __init__(self, path, config):
        self.path, self.config = str(path), config
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS seen(bot INTEGER, message INTEGER, at REAL,
              PRIMARY KEY(bot,message));
            CREATE TABLE IF NOT EXISTS discussions(id TEXT PRIMARY KEY, channel INTEGER,
              origin INTEGER, remaining INTEGER, target INTEGER, sender INTEGER,
              token TEXT, busy INTEGER, expires REAL, status TEXT);
            CREATE TABLE IF NOT EXISTS request_budget(bot INTEGER, author INTEGER, at REAL);
            CREATE INDEX IF NOT EXISTS request_budget_time ON request_budget(at);
            CREATE TABLE IF NOT EXISTS provider_budget(id TEXT PRIMARY KEY, bot INTEGER,
              at REAL, expires REAL, started INTEGER);
            CREATE INDEX IF NOT EXISTS provider_budget_bot ON provider_budget(bot);
            CREATE TABLE IF NOT EXISTS quota_migrations(name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS deliveries(nonce TEXT PRIMARY KEY, bot INTEGER,
              channel INTEGER, chain TEXT, turn INTEGER, request INTEGER, digest TEXT,
              final INTEGER, status TEXT, message INTEGER, at REAL, next_check REAL,
              checks INTEGER);
            CREATE INDEX IF NOT EXISTS deliveries_open ON deliveries(bot, status);
            """)
            db.execute("BEGIN IMMEDIATE")
            present = {row[1] for row in db.execute("PRAGMA table_info(discussions)")}
            for name, kind in PENDING_COLUMNS.items():
                if name not in present:
                    db.execute(f"ALTER TABLE discussions ADD COLUMN {name} {kind}")
            if db.execute(
                "INSERT OR IGNORE INTO quota_migrations VALUES ('provider-budget-v1')"
            ).rowcount:
                db.execute(IMPORT_LEGACY_ATTEMPTS_AS_SPENT)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def seen(self, bot, message):
        with self.connect() as db:
            db.execute("DELETE FROM seen WHERE at < ?", (time.time() - 86400,))
            db.execute("DELETE FROM discussions WHERE expires < ?", (time.time() - 86400,))
            db.execute("DELETE FROM deliveries WHERE at < ?", (time.time() - 86400,))
            db.execute(
                "DELETE FROM seen WHERE rowid IN (SELECT rowid FROM seen ORDER BY at DESC LIMIT -1 OFFSET 20000)"
            )
            return (
                db.execute(
                    "INSERT OR IGNORE INTO seen VALUES (?,?,?)", (bot, message, time.time())
                ).rowcount
                == 0
            )

    def reserve_request(self, bot, author):
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM request_budget WHERE at < ?", (now - 86400,))
            db.execute(
                "DELETE FROM provider_budget WHERE (started=1 AND at<=?) OR (started=0 AND expires<=?)",
                (now - 86400, now),
            )
            minute = db.execute(
                "SELECT count(*) FROM request_budget WHERE bot=? AND at>?", (bot, now - 60)
            ).fetchone()[0]
            day = db.execute("SELECT count(*) FROM provider_budget WHERE bot=?", (bot,)).fetchone()[
                0
            ]
            user = db.execute(
                "SELECT count(*) FROM request_budget WHERE author=? AND at > ?", (author, now - 60)
            ).fetchone()[0]
            if (
                minute >= self.config["bot_requests_per_minute"]
                or day >= self.config["bot_requests_per_day"]
                or (author is not None and user >= self.config["user_requests_per_minute"])
            ):
                return None
            db.execute("INSERT INTO request_budget VALUES (?,?,?)", (bot, author, now))
            reservation = secrets.token_hex(16)
            db.execute(
                "INSERT INTO provider_budget VALUES (?,?,?,?,0)",
                (reservation, bot, now, now + self.config.get("total_request_seconds", 180) + 25),
            )
            return reservation

    def exhausted(self, bot):
        now = time.time()
        with self.connect() as db:
            minute = db.execute(
                "SELECT count(*) FROM request_budget WHERE bot=? AND at>?", (bot, now - 60)
            ).fetchone()[0]
            day = db.execute(
                "SELECT count(*) FROM provider_budget WHERE bot=? AND "
                "((started=1 AND at>?) OR (started=0 AND expires>?))",
                (bot, now - 86400, now),
            ).fetchone()[0]
        return (
            minute >= self.config["bot_requests_per_minute"]
            or day >= self.config["bot_requests_per_day"]
        )

    def start_request(self, reservation):
        now = time.time()
        with self.connect() as db:
            return (
                db.execute(
                    "UPDATE provider_budget SET started=1, at=? WHERE id=? AND started=0 AND expires>?",
                    (now, reservation, now),
                ).rowcount
                == 1
            )

    def release_request(self, reservation):
        with self.connect() as db:
            db.execute("DELETE FROM provider_budget WHERE id=? AND started=0", (reservation,))

    def start(self, message, bot, turns):
        sid = secrets.token_hex(16)
        with self.connect() as db:
            db.execute(
                "INSERT INTO discussions(id,channel,origin,remaining,target,sender,token,busy,"
                "expires,status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    message.channel.id,
                    message.id,
                    turns,
                    bot,
                    0,
                    "",
                    1,
                    time.time() + self.config["handoff_seconds"],
                    "active",
                ),
            )
        return sid, turns

    def root_message(self, sid):
        with self.connect() as db:
            row = db.execute("SELECT origin FROM discussions WHERE id=?", (sid,)).fetchone()
            if not row:
                raise RuntimeError("Unknown discussion")
            return row[0]

    def claim(self, message, bot):
        match = MARKER.search(message.content or "")
        if not match or not message.author.bot:
            return None
        sid, token, n = match.groups()
        n = int(n)
        if not 1 <= n <= self.config["max_turns"]:
            return None
        if (
            bot not in self.config["enabled_bots"]
            or message.author.id not in self.config["enabled_bots"]
        ):
            return None
        now = time.time()
        expires = now + self.config["handoff_seconds"]
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                """UPDATE discussions SET busy=1, token='', expires=?
                WHERE id=? AND channel=? AND target=? AND sender=? AND token=?
                AND remaining=? AND busy=0 AND expires>? AND status='active' """,
                (expires, sid, message.channel.id, bot, message.author.id, token, n, now),
            ).rowcount
            if not updated:
                updated = db.execute(
                    """UPDATE discussions SET remaining=pending_remaining, target=?, sender=?,
                    token='', pending_token='', pending_target=NULL, pending_remaining=NULL,
                    busy=1, expires=?
                    WHERE id=? AND channel=? AND pending_target=? AND target=?
                    AND pending_token=? AND pending_remaining=? AND busy=1 AND expires>?
                    AND status='active' """,
                    (
                        bot,
                        message.author.id,
                        expires,
                        sid,
                        message.channel.id,
                        bot,
                        message.author.id,
                        token,
                        n,
                        now,
                    ),
                ).rowcount
                if updated:
                    db.execute(
                        "UPDATE deliveries SET status='sent',message=? WHERE chain=? AND bot=? "
                        "AND turn=? AND final=1 AND status='pending'",
                        (message.id, sid, message.author.id, n + 1),
                    )
            return (sid, n) if updated else None

    def prepare(self, sid, bot, target):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM discussions WHERE id=?", (sid,)).fetchone()
            if not row or row["status"] != "active" or not row["busy"] or row["target"] != bot:
                raise RuntimeError("Invalid discussion transition")
            n = row["remaining"] - 1
            if not n or target is None:
                db.execute(
                    "UPDATE discussions SET pending_token='',pending_target=NULL,"
                    "pending_remaining=NULL WHERE id=?",
                    (sid,),
                )
                return None
            if target not in self.config["enabled_bots"] or target == bot:
                raise RuntimeError("Invalid discussion target")
            token = secrets.token_hex(16)
            db.execute(
                "UPDATE discussions SET pending_token=?,pending_target=?,pending_remaining=? "
                "WHERE id=?",
                (token, target, n, sid),
            )
            return f"`[bridge:{sid}:{token}:{n}]`"

    def _commit(self, db, sid, bot, turn):
        row = db.execute("SELECT * FROM discussions WHERE id=?", (sid,)).fetchone()
        if (
            not row
            or row["status"] != "active"
            or not row["busy"]
            or row["target"] != bot
            or row["remaining"] != turn
        ):
            return False
        if not row["pending_token"]:
            db.execute(
                "UPDATE discussions SET status='complete',busy=0,token='' WHERE id=?", (sid,)
            )
            return True
        db.execute(
            """UPDATE discussions SET remaining=pending_remaining,target=pending_target,sender=?,
            token=pending_token,pending_token='',pending_target=NULL,pending_remaining=NULL,
            busy=0,expires=? WHERE id=?""",
            (bot, time.time() + self.config["handoff_seconds"], sid),
        )
        return True

    def commit(self, sid, bot, turn):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._commit(db, sid, bot, turn)

    def fail(self, sid, bot, turn):
        with self.connect() as db:
            db.execute(
                "UPDATE discussions SET status='failed',busy=0,token='',pending_token='' "
                "WHERE id=? AND target=? AND remaining=? AND status='active'",
                (sid, bot, turn),
            )

    def intend(self, nonce, bot, channel, chain, turn, request, digest, final):
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO deliveries VALUES (?,?,?,?,?,?,?,?,'pending',NULL,?,0,0)",
                (nonce, bot, channel, chain, turn, request, digest, int(final), time.time()),
            )

    def delivered(self, nonce, message):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM deliveries WHERE nonce=?", (nonce,)).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE deliveries SET status='sent',message=? WHERE nonce=?", (message, nonce)
            )
            if row["chain"] and row["final"]:
                return self._commit(db, row["chain"], row["bot"], row["turn"])
            return False

    def undelivered(self, nonce):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM deliveries WHERE nonce=?", (nonce,)).fetchone()
            if row is None:
                return False
            db.execute("UPDATE deliveries SET status='missing' WHERE nonce=?", (nonce,))
            return (
                db.execute(
                    "UPDATE discussions SET status='failed',busy=0,token='',pending_token='' "
                    "WHERE id=? AND target=? AND remaining=? AND status='active'",
                    (row["chain"], row["bot"], row["turn"]),
                ).rowcount
                == 1
            )

    def recorded(self, bot, channel):
        with self.connect() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT message FROM deliveries WHERE bot=? AND channel=? "
                    "AND message IS NOT NULL",
                    (bot, channel),
                )
            }

    def unresolved(self, bot, window):
        now = time.time()
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM deliveries WHERE bot=? AND status='pending' AND at<=? "
                "AND next_check<=? ORDER BY at",
                (bot, now - window, now),
            ).fetchall()
            return [dict(row) for row in rows]

    def postpone(self, nonce, delay):
        with self.connect() as db:
            db.execute(
                "UPDATE deliveries SET next_check=?,checks=checks+1 WHERE nonce=?",
                (time.time() + delay, nonce),
            )

    def expired(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id,channel FROM discussions WHERE status='active' AND expires<? "
                "AND id NOT IN (SELECT chain FROM deliveries WHERE status='pending' "
                "AND final=1 AND chain IS NOT NULL)",
                (time.time(),),
            ).fetchall()
            for row in rows:
                db.execute(
                    "UPDATE discussions SET status='expired',token='' WHERE id=?", (row["id"],)
                )
            return [dict(r) for r in rows]
