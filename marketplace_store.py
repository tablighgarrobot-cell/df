"""Transactional SQLite store for player-name ownership, transfers, listings and notifications.

This module deliberately contains no Telegram dependency so the critical business
rules can be tested without contacting Telegram.
"""
from __future__ import annotations

import secrets
import sqlite3
import unicodedata
import re
from typing import Optional


def player_key(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = value.replace("\u200b", "").replace("\ufeff", "")
    return re.sub(r"\s+", " ", value).strip().casefold()


class Store:
    def __init__(self, connection: sqlite3.Connection):
        self.db = connection
        self.migrate()

    def migrate(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS player_ownership (
                player_key TEXT PRIMARY KEY,
                player TEXT NOT NULL,
                team_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(team_id) REFERENCES teams(id)
            );
            CREATE TABLE IF NOT EXISTS notification_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_type TEXT NOT NULL CHECK(target_type IN ('chat','channel')),
                target_id TEXT NOT NULL,
                body TEXT NOT NULL,
                markup_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_error TEXT,
                related_listing_id INTEGER,
                related_team_id INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                sent_at TEXT,
                FOREIGN KEY(related_listing_id) REFERENCES player_listings(id)
            );
            CREATE INDEX IF NOT EXISTS idx_outbox_pending ON notification_outbox(status, next_attempt_at, id);
            """
        )
        self._ensure_column("deals", "swap_team", "INTEGER")
        self._ensure_column("player_ownership", "updated_at", "TEXT")
        self.db.execute("UPDATE player_ownership SET updated_at=CURRENT_TIMESTAMP WHERE updated_at IS NULL")
        self._ensure_column("notification_outbox", "markup_json", "TEXT")
        self._ensure_column("notification_outbox", "related_team_id", "INTEGER")
        self._ensure_column("player_listings", "request_token", "TEXT")
        self._ensure_column("player_listings", "channel_chat_id", "TEXT")
        self._ensure_column("player_listings", "channel_message_id", "INTEGER")
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_listing_request_token ON player_listings(request_token)")

        # One-time migration from older installations: keep any existing
        # player-name ownership records, then drop the obsolete full-roster table.
        # No roster table is created or queried after this migration.
        legacy_roster_table = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_rosters'"
        ).fetchone()
        if legacy_roster_table:
            self.db.execute(
                "INSERT OR IGNORE INTO player_ownership(player_key,player,team_id,updated_at) "
                "SELECT player_key,player,team_id,COALESCE(updated_at,CURRENT_TIMESTAMP) FROM team_rosters"
            )
            # Keep only names that are part of an actual transfer or sale record.
            # Old set_roster imports could contain hundreds of untouched names;
            # those are not needed and are deleted during this one-time cleanup.
            keep_keys = set()
            deal_columns = {row[1] for row in self.db.execute("PRAGMA table_info(deals)")}
            deal_select = "player" + (", swap_player" if "swap_player" in deal_columns else "")
            for row in self.db.execute(f"SELECT {deal_select} FROM deals"):
                for name in row:
                    if name:
                        keep_keys.add(player_key(name))
            listing_columns = {row[1] for row in self.db.execute("PRAGMA table_info(player_listings)")}
            listing_field = "player_key" if "player_key" in listing_columns else "player"
            for row in self.db.execute(f"SELECT {listing_field} FROM player_listings"):
                if row[0]:
                    keep_keys.add(player_key(row[0]))
            for row in self.db.execute("SELECT player_key FROM player_ownership").fetchall():
                if row["player_key"] not in keep_keys:
                    self.db.execute("DELETE FROM player_ownership WHERE player_key=?", (row["player_key"],))
            self.db.execute("DROP TABLE team_rosters")
        self.db.commit()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def add_team_with_manager(self, name: str, manager_id: int) -> int:
        """Create/reactivate a team and attach its first manager atomically."""
        name = str(name).strip()
        if not name or len(name) > 80 or manager_id <= 0:
            raise ValueError("نام تیم یا شناسه مدیر معتبر نیست")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            assigned = self.db.execute(
                "SELECT team_id FROM team_managers WHERE tg=?", (manager_id,)
            ).fetchone()
            row = self.db.execute("SELECT id,active FROM teams WHERE name=?", (name,)).fetchone()
            if assigned and (row is None or assigned["team_id"] != row["id"]):
                raise ValueError("این مدیر قبلاً به تیم دیگری متصل است")
            legacy_owner = self.db.execute("SELECT id FROM teams WHERE tg=? AND id<>?", (manager_id, row["id"] if row else -1)).fetchone()
            if legacy_owner:
                raise ValueError("این شناسه قبلاً به تیم دیگری اختصاص یافته است")
            if row:
                team_id = row["id"]
                if not row["active"]:
                    self.db.execute("UPDATE teams SET active=1,tg=? WHERE id=?", (manager_id, team_id))
                else:
                    self.db.execute("UPDATE teams SET active=1 WHERE id=?", (team_id,))
            else:
                cur = self.db.execute("INSERT INTO teams(name,tg,active) VALUES(?,?,1)", (name, manager_id))
                team_id = cur.lastrowid
            if not assigned:
                self.db.execute("INSERT INTO team_managers(team_id,tg) VALUES(?,?)", (team_id, manager_id))
            check = self.db.execute(
                "SELECT 1 FROM team_managers WHERE team_id=? AND tg=?", (team_id, manager_id)
            ).fetchone()
            if not check:
                raise RuntimeError("مدیر تیم ثبت نشد؛ تراکنش لغو شد")
            self.db.commit()
            return team_id
        except Exception:
            self.db.rollback()
            raise

    def _open_deal_for_player(self, key: str, exclude_deal_id: Optional[int] = None):
        """Return any open contract reserving a player, whether main or swap player."""
        rows = self.db.execute(
            "SELECT id,player,swap_player FROM deals WHERE status IN ('pending','counter','confirming')"
        ).fetchall()
        for row in rows:
            if exclude_deal_id is not None and row["id"] == exclude_deal_id:
                continue
            if player_key(row["player"]) == key:
                return row
            if row["swap_player"] and player_key(row["swap_player"]) == key:
                return row
        return None

    def _claim_player_in_transaction(self, player: str, team_id: int) -> str:
        """Record one named player for the team currently authorized to claim them.

        This is not a roster: only names involved in an actual transfer, swap or
        sale are stored. An existing owner cannot be overwritten by another team.
        """
        name = str(player or "").strip()
        key = player_key(name)
        if not key or len(name) > 100 or "\n" in name or "\r" in name:
            raise ValueError("نام بازیکن باید بین ۱ تا ۱۰۰ نویسه و در یک خط باشد")
        team = self.db.execute("SELECT id FROM teams WHERE id=? AND active=1", (team_id,)).fetchone()
        if not team:
            raise ValueError("تیم انتخاب‌شده فعال نیست")
        existing = self.db.execute(
            "SELECT team_id,player FROM player_ownership WHERE player_key=?", (key,)
        ).fetchone()
        if existing and existing["team_id"] != team_id:
            raise ValueError(f"بازیکن «{name}» در سامانه متعلق به تیم دیگری ثبت شده است")
        if existing:
            # Keep the latest user-entered display form without changing ownership.
            self.db.execute(
                "UPDATE player_ownership SET player=?,updated_at=CURRENT_TIMESTAMP WHERE player_key=? AND team_id=?",
                (name, key, team_id),
            )
        else:
            self.db.execute(
                "INSERT INTO player_ownership(player_key,player,team_id) VALUES(?,?,?)",
                (key, name, team_id),
            )
        return key

    def claim_player(self, player: str, team_id: int, actor_id: int) -> str:
        """Register a single typed player name after checking team-manager access."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            manager = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id "
                "WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (team_id, actor_id),
            ).fetchone()
            owner = self.db.execute("SELECT 1 FROM owners WHERE tg=?", (actor_id,)).fetchone()
            if not manager and not owner:
                raise ValueError("اجازه ثبت بازیکن برای این تیم را ندارید")
            key = self._claim_player_in_transaction(player, team_id)
            self.db.commit()
            return key
        except Exception:
            self.db.rollback()
            raise

    def create_deal(
        self,
        player: str,
        position: str,
        old_team: int,
        new_team: int,
        amount: int,
        duration: str,
        proposer_id: int,
    ) -> int:
        """Create a transfer proposal and claim the typed name in one transaction."""
        name = str(player or "").strip()
        position = str(position or "").strip()
        duration = str(duration or "").strip()
        if not name or len(name) > 100 or "\n" in name or "\r" in name:
            raise ValueError("نام بازیکن معتبر نیست")
        if not position or len(position) > 40 or not duration or len(duration) > 80:
            raise ValueError("پست یا مدت قرارداد معتبر نیست")
        if not isinstance(amount, int) or amount < 0 or amount > 999_999_999_999:
            raise ValueError("مبلغ قرارداد معتبر نیست")
        if old_team == new_team:
            raise ValueError("تیم مبدأ و مقصد نمی‌توانند یکسان باشند")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = self.db.execute("SELECT id FROM teams WHERE id=? AND active=1", (old_team,)).fetchone()
            new = self.db.execute("SELECT id,tg FROM teams WHERE id=? AND active=1", (new_team,)).fetchone()
            if new:
                # The teams.tg column is a legacy primary-manager field. Prefer a
                # currently linked manager so newly-added/reactivated teams always
                # receive a valid contract turn.
                target_manager = self.db.execute(
                    "SELECT tg FROM team_managers WHERE team_id=? ORDER BY CASE WHEN tg=? THEN 0 ELSE 1 END, tg LIMIT 1",
                    (new_team, new["tg"]),
                ).fetchone()
            else:
                target_manager = None
            manager = self.db.execute(
                "SELECT 1 FROM team_managers WHERE team_id=? AND tg=?", (old_team, proposer_id)
            ).fetchone()
            owner = self.db.execute("SELECT 1 FROM owners WHERE tg=?", (proposer_id,)).fetchone()
            if not old or not new:
                raise ValueError("تیم مبدأ یا مقصد فعال نیست")
            if not target_manager:
                raise ValueError("برای تیم مقصد هنوز مدیر فعالی ثبت نشده است؛ مدیر باید ابتدا ربات را /start کند")
            if not manager and not owner:
                raise ValueError("فقط مدیر تیم مبدأ یا مالک ربات می‌تواند قرارداد ثبت کند")

            key = self._claim_player_in_transaction(name, old_team)
            listing = self.db.execute(
                "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (key,)
            ).fetchone()
            if listing:
                raise ValueError("این بازیکن در بازار فروش آگهی فعال دارد؛ ابتدا آگهی را تعیین تکلیف کنید")
            reserved = self._open_deal_for_player(key)
            if reserved:
                raise ValueError(f"این بازیکن در قرارداد باز شماره {reserved['id']} رزرو شده است")

            cur = self.db.execute(
                "INSERT INTO deals(player,pos,old,new,amount,duration,status,turn,proposer,turn_team) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (name, position, old_team, new_team, amount, duration, "pending", new["tg"], proposer_id, new_team),
            )
            self.db.commit()
            return cur.lastrowid
        except Exception:
            self.db.rollback()
            raise

    def create_listing(self, player: str, seller_team: int, price: int, seller_tg: int) -> int:
        player = str(player or "").strip()
        key = player_key(player)
        if not key or len(player) > 100 or "\n" in player or "\r" in player or price <= 0 or price > 10**12:
            raise ValueError("اطلاعات آگهی معتبر نیست")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            active_manager = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (seller_team, seller_tg),
            ).fetchone()
            if not active_manager:
                raise ValueError("فقط مدیر فعال تیم می‌تواند بازیکن برای فروش ثبت کند")
            key = self._claim_player_in_transaction(player, seller_team)
            open_deal = self._open_deal_for_player(key)
            if open_deal:
                raise ValueError(f"این بازیکن در قرارداد باز شماره {open_deal['id']} قرار دارد")
            duplicate = self.db.execute(
                "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (key,)
            ).fetchone()
            if duplicate:
                raise ValueError(f"این بازیکن در آگهی فعال شماره {duplicate['id']} موجود است")
            cur = self.db.execute(
                "INSERT INTO player_listings(player,player_key,seller_team,price,status) VALUES(?,?,?,?,'active')",
                (player, key, seller_team, price),
            )
            self.db.commit()
            return cur.lastrowid
        except Exception:
            self.db.rollback()
            raise

    def create_purchase_request(self, listing_id: int, buyer_team: int, buyer_tg: int) -> str:
        token = secrets.token_hex(5)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            listing = self.db.execute(
                "SELECT seller_team,status FROM player_listings WHERE id=?", (listing_id,)
            ).fetchone()
            if not listing or listing["status"] != "active":
                raise ValueError("این آگهی دیگر فعال نیست")
            if listing["seller_team"] == buyer_team:
                raise ValueError("تیم نمی‌تواند بازیکن خودش را بخرد")
            listing_player = self.db.execute("SELECT player_key FROM player_listings WHERE id=?", (listing_id,)).fetchone()
            if listing_player and self._open_deal_for_player(listing_player["player_key"]):
                raise ValueError("این بازیکن در قرارداد باز قرار دارد و فعلاً قابل خرید نیست")
            buyer = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (buyer_team, buyer_tg),
            ).fetchone()
            seller = self.db.execute("SELECT id FROM teams WHERE id=? AND active=1", (listing["seller_team"],)).fetchone()
            if not buyer or not seller:
                raise ValueError("تیم خریدار یا فروشنده فعال نیست")
            cur = self.db.execute(
                "UPDATE player_listings SET status='pending',buyer_team=?,buyer_tg=?,request_token=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='active'",
                (buyer_team, buyer_tg, token, listing_id),
            )
            if cur.rowcount != 1:
                raise ValueError("این آگهی هم‌زمان توسط کاربر دیگری درخواست شده است")
            self.db.commit()
            return token
        except Exception:
            self.db.rollback()
            raise

    def _get_pending_request(self, listing_id: int, token: str):
        return self.db.execute(
            "SELECT * FROM player_listings WHERE id=? AND status='pending' AND request_token=?",
            (listing_id, token),
        ).fetchone()

    def approve_purchase(self, listing_id: int, token: str, seller_team: int, seller_tg: int) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            listing = self._get_pending_request(listing_id, token)
            if not listing or listing["seller_team"] != seller_team:
                raise ValueError("درخواست منقضی شده یا متعلق به تیم شما نیست")
            seller = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (seller_team, seller_tg),
            ).fetchone()
            buyer = self.db.execute("SELECT id FROM teams WHERE id=? AND active=1", (listing["buyer_team"],)).fetchone()
            owner = self.db.execute("SELECT team_id FROM player_ownership WHERE player_key=?", (listing["player_key"],)).fetchone()
            if not seller or not buyer or not owner or owner["team_id"] != seller_team:
                raise ValueError("تیم خریدار یا مالکیت بازیکن دیگر معتبر نیست")
            if self._open_deal_for_player(listing["player_key"]):
                raise ValueError("این بازیکن در قرارداد باز قرار دارد؛ درخواست خرید قابل نهایی‌سازی نیست")
            cur = self.db.execute(
                "UPDATE player_listings SET status='sold',updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='pending' AND request_token=? AND seller_team=?",
                (listing_id, token, seller_team),
            )
            if cur.rowcount != 1:
                raise ValueError("درخواست قبلاً پردازش شده است")
            owner_update = self.db.execute(
                "UPDATE player_ownership SET team_id=?,updated_at=CURRENT_TIMESTAMP WHERE player_key=? AND team_id=?",
                (listing["buyer_team"], listing["player_key"], seller_team),
            )
            if owner_update.rowcount != 1:
                raise ValueError("انتقال مالکیت در دیتابیس کامل نشد؛ تراکنش لغو شد")
            self.db.commit()
            return dict(listing)
        except Exception:
            self.db.rollback()
            raise

    def reject_or_withdraw(self, listing_id: int, token: str, *, seller_team: Optional[int] = None, seller_tg: Optional[int] = None, buyer_tg: Optional[int] = None) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            listing = self._get_pending_request(listing_id, token)
            if not listing:
                raise ValueError("این درخواست منقضی شده یا قبلاً پردازش شده است")
            if seller_team is not None and listing["seller_team"] != seller_team:
                raise ValueError("فقط تیم فروشنده می‌تواند درخواست را رد کند")
            if seller_team is not None and seller_tg is not None:
                active_seller = self.db.execute(
                    "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                    (seller_team, seller_tg),
                ).fetchone()
                if not active_seller:
                    raise ValueError("دسترسی مدیر فروشنده دیگر فعال نیست")
            if buyer_tg is not None and listing["buyer_tg"] != buyer_tg:
                raise ValueError("فقط ثبت‌کننده درخواست می‌تواند آن را پس بگیرد")
            cur = self.db.execute(
                "UPDATE player_listings SET status='active',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='pending' AND request_token=?",
                (listing_id, token),
            )
            if cur.rowcount != 1:
                raise ValueError("درخواست هم‌زمان تغییر کرده است")
            self.db.commit()
            return dict(listing)
        except Exception:
            self.db.rollback()
            raise

    def set_swap_offer(self, deal_id: int, actor_id: int, offered_player: str, swap_cash: int) -> dict:
        """Atomically reserve a proposed swap player for the current contract turn."""
        offered_player = str(offered_player or "").strip()
        offered_key = player_key(offered_player)
        if not offered_key or len(offered_player) > 100 or "\n" in offered_player or "\r" in offered_player:
            raise ValueError("نام بازیکن طاق معتبر نیست")
        if not isinstance(swap_cash, int) or swap_cash < 0 or swap_cash > 10**12:
            raise ValueError("مبلغ اضافه معتبر نیست")

        self.db.execute("BEGIN IMMEDIATE")
        try:
            deal = self.db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
            if not deal or deal["status"] not in ("pending", "counter"):
                raise ValueError("قرارداد دیگر امکان دریافت پیشنهاد طاق ندارد")
            swap_team = deal["turn_team"]
            if swap_team not in (deal["old"], deal["new"]):
                raise ValueError("تیم نوبت فعلی قرارداد معتبر نیست")

            owner_turn = (
                deal["turn"] == actor_id
                and self.db.execute("SELECT 1 FROM owners WHERE tg=?", (actor_id,)).fetchone()
            )
            manager_turn = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id "
                "WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (swap_team, actor_id),
            ).fetchone()
            if not owner_turn and not manager_turn:
                raise ValueError("دسترسی شما برای پیشنهاد طاق فعال نیست")

            main_key = player_key(deal["player"])
            if offered_key == main_key:
                raise ValueError("بازیکن طاق نمی‌تواند همان بازیکن اصلی قرارداد باشد")
            conflicting_main = self._open_deal_for_player(main_key, exclude_deal_id=deal_id)
            if conflicting_main:
                raise ValueError(f"بازیکن اصلی در قرارداد باز دیگری با شماره {conflicting_main['id']} رزرو شده است")
            main_listing = self.db.execute(
                "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')",
                (main_key,),
            ).fetchone()
            main_owner = self.db.execute("SELECT team_id FROM player_ownership WHERE player_key=?", (main_key,)).fetchone()
            if main_listing or not main_owner or main_owner["team_id"] != deal["old"]:
                raise ValueError("مالکیت بازیکن اصلی دیگر معتبر نیست یا در بازار قرار دارد")

            self._claim_player_in_transaction(offered_player, swap_team)
            listing = self.db.execute(
                "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')",
                (offered_key,),
            ).fetchone()
            if listing:
                raise ValueError("بازیکن طاق در بازار فروش آگهی فعال دارد")
            conflicting_swap = self._open_deal_for_player(offered_key, exclude_deal_id=deal_id)
            if conflicting_swap:
                raise ValueError(f"بازیکن طاق در قرارداد باز دیگری با شماره {conflicting_swap['id']} رزرو شده است")

            other_team = deal["old"] if swap_team == deal["new"] else deal["new"]
            other = self.db.execute("SELECT tg FROM teams WHERE id=? AND active=1", (other_team,)).fetchone()
            if not other:
                raise ValueError("تیم مقابل فعال نیست")
            updated = self.db.execute(
                "UPDATE deals SET swap_player=?,swap_cash=?,swap_team=?,status='counter',turn=?,turn_team=? "
                "WHERE id=? AND status IN ('pending','counter') AND turn_team=?",
                (offered_player, swap_cash, swap_team, other["tg"], other_team, deal_id, swap_team),
            )
            if updated.rowcount != 1:
                raise ValueError("قرارداد هم‌زمان تغییر کرده است")
            result = self.db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
            self.db.commit()
            return dict(result)
        except Exception:
            self.db.rollback()
            raise

    def finalize_deal(self, deal_id: int, expected_turn_team: int, actor_id: int) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            deal = self.db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
            if not deal or deal["status"] != "confirming" or deal["turn_team"] != expected_turn_team:
                raise ValueError("قرارداد در وضعیت انتظار تأیید شما نیست")
            owner_turn = self.db.execute("SELECT 1 FROM owners WHERE tg=?", (actor_id,)).fetchone() if deal["turn"] == actor_id else None
            manager_turn = self.db.execute(
                "SELECT 1 FROM team_managers tm JOIN teams t ON t.id=tm.team_id WHERE tm.team_id=? AND tm.tg=? AND t.active=1",
                (expected_turn_team, actor_id),
            ).fetchone()
            if not owner_turn and not manager_turn:
                raise ValueError("دسترسی شما برای این مرحله دیگر فعال نیست")

            main_key = player_key(deal["player"])
            conflicting_deal = self._open_deal_for_player(main_key, exclude_deal_id=deal_id)
            if conflicting_deal:
                raise ValueError(f"این بازیکن در قرارداد باز دیگری با شماره {conflicting_deal['id']} رزرو شده است")
            listing = self.db.execute(
                "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (main_key,)
            ).fetchone()
            main_owner = self.db.execute("SELECT team_id FROM player_ownership WHERE player_key=?", (main_key,)).fetchone()
            if listing or not main_owner or main_owner["team_id"] != deal["old"]:
                raise ValueError("مالکیت بازیکن اصلی متعلق به تیم مبدأ نیست یا بازیکن در بازار فعال است")

            if deal["swap_player"]:
                if not deal["swap_team"] or deal["swap_team"] not in (deal["old"], deal["new"]):
                    raise ValueError("تیم ارائه‌دهنده بازیکن طاق مشخص نیست؛ قرارداد را دوباره پیشنهاد دهید")
                swap_key = player_key(deal["swap_player"])
                if swap_key == main_key:
                    raise ValueError("بازیکن طاق نمی‌تواند همان بازیکن اصلی باشد")
                conflicting_swap_deal = self._open_deal_for_player(swap_key, exclude_deal_id=deal_id)
                if conflicting_swap_deal:
                    raise ValueError(f"بازیکن طاق در قرارداد باز دیگری با شماره {conflicting_swap_deal['id']} رزرو شده است")
                swap_listing = self.db.execute(
                    "SELECT id FROM player_listings WHERE player_key=? AND status IN ('active','pending')", (swap_key,)
                ).fetchone()
                swap_owner = self.db.execute("SELECT team_id FROM player_ownership WHERE player_key=?", (swap_key,)).fetchone()
                if swap_listing or not swap_owner or swap_owner["team_id"] != deal["swap_team"]:
                    raise ValueError("مالکیت بازیکن طاق متعلق به تیم پیشنهاددهنده نیست یا در بازار فعال است")
                swap_destination = deal["old"] if deal["swap_team"] == deal["new"] else deal["new"]
                swap_update = self.db.execute(
                    "UPDATE player_ownership SET team_id=?,updated_at=CURRENT_TIMESTAMP WHERE player_key=? AND team_id=?",
                    (swap_destination, swap_key, deal["swap_team"]),
                )
                if swap_update.rowcount != 1:
                    raise ValueError("انتقال بازیکن طاق با مالکیت ثبت‌شده تطبیق ندارد")

            cur = self.db.execute(
                "UPDATE deals SET status='completed' WHERE id=? AND status='confirming' AND turn_team=?",
                (deal_id, expected_turn_team),
            )
            if cur.rowcount != 1:
                raise ValueError("قرارداد هم‌زمان تغییر کرده است")
            owner_update = self.db.execute(
                "UPDATE player_ownership SET team_id=?,updated_at=CURRENT_TIMESTAMP WHERE player_key=? AND team_id=?",
                (deal["new"], main_key, deal["old"]),
            )
            if owner_update.rowcount != 1:
                raise ValueError("انتقال مالکیت بازیکن اصلی کامل نشد؛ همه تغییرات لغو شدند")
            self.db.commit()
            return dict(deal)
        except Exception:
            self.db.rollback()
            raise

    def deactivate_team(self, team_id: int) -> dict:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cur = self.db.execute("UPDATE teams SET active=0 WHERE id=? AND active=1", (team_id,))
            if cur.rowcount != 1:
                raise ValueError("تیم پیدا نشد یا غیرفعال است")
            self.db.execute("DELETE FROM team_managers WHERE team_id=?", (team_id,))
            self.db.execute(
                "UPDATE player_listings SET status='cancelled',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                "WHERE seller_team=? AND status IN ('active','pending')", (team_id,)
            )
            self.db.execute(
                "UPDATE player_listings SET status='active',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                "WHERE buyer_team=? AND status='pending'", (team_id,)
            )
            self.db.execute(
                "UPDATE deals SET status='cancelled' WHERE (old=? OR new=?) AND status IN ('pending','counter','confirming')",
                (team_id, team_id),
            )
            self.db.commit()
            return {"team_id": team_id}
        except Exception:
            self.db.rollback()
            raise

    def remove_manager(self, manager_id: int) -> Optional[int]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT team_id FROM team_managers WHERE tg=?", (manager_id,)).fetchone()
            if not row:
                self.db.rollback()
                return None
            team_id = row["team_id"]
            # A pending purchase initiated by the removed account must not retain
            # an authorization path tied to a manager who no longer belongs to the team.
            self.db.execute(
                "UPDATE player_listings SET status='active',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                "WHERE buyer_tg=? AND status='pending'", (manager_id,)
            )
            self.db.execute("DELETE FROM team_managers WHERE tg=?", (manager_id,))
            remaining = self.db.execute("SELECT COUNT(*) FROM team_managers WHERE team_id=?", (team_id,)).fetchone()[0]
            if remaining == 0:
                self.db.execute("UPDATE teams SET active=0 WHERE id=?", (team_id,))
                self.db.execute(
                    "UPDATE player_listings SET status='cancelled',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                    "WHERE seller_team=? AND status IN ('active','pending')", (team_id,)
                )
                self.db.execute(
                    "UPDATE player_listings SET status='active',buyer_team=NULL,buyer_tg=NULL,request_token=NULL,updated_at=CURRENT_TIMESTAMP "
                    "WHERE buyer_team=? AND status='pending'", (team_id,)
                )
                self.db.execute(
                    "UPDATE deals SET status='cancelled' WHERE (old=? OR new=?) AND status IN ('pending','counter','confirming')",
                    (team_id, team_id),
                )
            else:
                current_primary = self.db.execute("SELECT tg FROM teams WHERE id=?", (team_id,)).fetchone()
                if current_primary and current_primary["tg"] == manager_id:
                    replacement = self.db.execute("SELECT tg FROM team_managers WHERE team_id=? ORDER BY tg LIMIT 1", (team_id,)).fetchone()
                    if replacement:
                        self.db.execute("UPDATE teams SET tg=? WHERE id=?", (replacement["tg"], team_id))
            self.db.commit()
            return team_id
        except Exception:
            self.db.rollback()
            raise

    def enqueue(
        self,
        target_type: str,
        target_id: str,
        body: str,
        related_listing_id: Optional[int] = None,
        markup_json: Optional[str] = None,
        related_team_id: Optional[int] = None,
    ) -> int:
        cur = self.db.execute(
            "INSERT INTO notification_outbox(target_type,target_id,body,related_listing_id,markup_json,related_team_id) "
            "VALUES(?,?,?,?,?,?)",
            (target_type, str(target_id), body, related_listing_id, markup_json, related_team_id),
        )
        self.db.commit()
        return cur.lastrowid
