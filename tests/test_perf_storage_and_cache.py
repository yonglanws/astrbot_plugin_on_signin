"""Tests for astrbot_plugin_on_signin SQLite indexes/pragmas, cache dedup/LRU, and offload."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from types import ModuleType, SimpleNamespace

from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _load_on_signin_main():
    if "astrbot" not in sys.modules:
        astrbot = ModuleType("astrbot")
        api = ModuleType("astrbot.api")
        api.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        )
        api.AstrBotConfig = dict
        event_mod = ModuleType("astrbot.api.event")
        event_mod.filter = SimpleNamespace(
            EventMessageType=SimpleNamespace(GROUP_MESSAGE=1, PRIVATE_MESSAGE=2, ALL=3),
            event_message_type=lambda *a, **k: (lambda fn: fn),
            command=lambda *a, **k: (lambda fn: fn),
        )
        event_mod.AstrMessageEvent = object
        event_mod.MessageEventResult = object
        star_mod = ModuleType("astrbot.api.star")

        class _Star:
            def __init__(self, context=None):
                self.context = context

        star_mod.Context = object
        star_mod.Star = _Star
        star_mod.register = lambda *a, **k: (lambda cls: cls)
        comp_mod = ModuleType("astrbot.api.message_components")

        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.api.message_components"] = comp_mod

    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_on_signin_perf_test", PLUGIN_DIR / "main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_png_bytes(size=(64, 64), color=(100, 150, 200, 255)) -> bytes:
    buf = io.BytesIO()
    with Image.new("RGBA", size, color) as im:
        im.save(buf, format="PNG")
    return buf.getvalue()


def test_on_signin_db_indexes_pragmas_and_batch_migrate(tmp_path):
    mod = _load_on_signin_main()
    db_path = tmp_path / "signin.db"

    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, ctx_id TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT DEFAULT '', last_checkin TEXT, total_checkins INTEGER DEFAULT 0, max_streak INTEGER DEFAULT 0, current_streak INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(ctx_id, user_id));
        CREATE TABLE checkin_history (id INTEGER PRIMARY KEY AUTOINCREMENT, user_ref INTEGER NOT NULL, checkin_date TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_ref, checkin_date));
        CREATE TABLE daily_signin_state (id INTEGER PRIMARY KEY AUTOINCREMENT, user_ref INTEGER NOT NULL, signin_date TEXT NOT NULL, fortune_level TEXT, UNIQUE(user_ref, signin_date));
        CREATE INDEX idx_user_ctx ON users(ctx_id, user_id);
        CREATE INDEX idx_daily_state_date ON daily_signin_state(user_ref, signin_date);
        """
    )
    raw.commit()
    raw.close()

    db = mod.SigninDatabase(db_path)
    try:
        conn = db._get_conn()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 67108864

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_daily_state_signin_date" in indexes
        assert "idx_checkin_history_user_date" in indexes
        assert "idx_user_ctx" not in indexes
        assert "idx_daily_state_date" not in indexes

        db.migrate_from_json(
            {
                "user_a": {
                    "a": {
                        "username": "Tomori",
                        "last_checkin": "2026-11-28",
                        "checkin_history": ["2026-11-27", "2026-11-28"],
                    }
                }
            }
        )
        assert conn.execute("SELECT total_checkins FROM users WHERE user_id='a'").fetchone()[0] == 2

        # maybe_cleanup caches _last_cleanup_date in memory and preserves thread-local conn on same-day calls
        db.maybe_cleanup(365)
        conn_before = db._get_conn()
        meta_calls = 0
        orig_get_meta = db.get_meta

        def spy_get_meta(key):
            nonlocal meta_calls
            meta_calls += 1
            return orig_get_meta(key)

        db.get_meta = spy_get_meta
        db.maybe_cleanup(365)
        conn_after = db._get_conn()
        assert conn_after is conn_before
        assert meta_calls == 0
    finally:
        db.close()


def test_on_signin_no_asset_cache_duplication_no_decode_on_hit_and_lru(tmp_path, monkeypatch):
    mod = _load_on_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.data_dir = tmp_path
    inst.plugin_dir = tmp_path / "plugin"
    inst.assets_dir = tmp_path / "assets"
    inst.cache_dir = tmp_path / "cache"
    inst.master_dir = tmp_path / "masterdata"
    inst.data_file = tmp_path / "signin_data.json"
    inst.download_timeout = 5.0
    inst._sync_state = {"last_sync": "2026-11-28"}

    png = _make_png_bytes()
    local_card = inst.assets_dir / "cards" / "30_member_character.png"
    local_card.parent.mkdir(parents=True, exist_ok=True)
    local_card.write_bytes(png)

    decode_calls = {"count": 0}
    orig_decodes = mod.MyPlugin._decodes

    def spy_decodes(data: bytes) -> bool:
        decode_calls["count"] += 1
        return orig_decodes(data)

    monkeypatch.setattr(inst, "_decodes", spy_decodes)

    # 1. Local asset hit: NO decode on read AND NO duplication into cache/*.bin!
    got = inst._fetch_image(
        "https://example.invalid/card.png",
        "card_30_member_character",
        local_names=["cards/30_member_character"],
        target_subdir="cards",
    )
    assert got == png
    assert decode_calls["count"] == 0
    assert not (inst.cache_dir / "card_30_member_character.bin").exists()

    # 2. Cache hit: NO decode on hit!
    inst.cache_dir.mkdir(parents=True, exist_ok=True)
    (inst.cache_dir / "only_cached.bin").write_bytes(png)
    got_cached = inst._fetch_image(
        "https://example.invalid/other.png", "only_cached", local_names=()
    )
    assert got_cached == png
    assert decode_calls["count"] == 0

    # 3. Network download with target_subdir stores into assets/ and does NOT duplicate to cache/*.bin
    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return png

    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda req, timeout=None: FakeResp())
    got_net = inst._fetch_image(
        "https://example.invalid/new.png",
        "card_99_member_character",
        local_names=("cards/99_member_character",),
        target_subdir="cards",
    )
    assert got_net == png
    assert decode_calls["count"] == 1  # Validated on download/write
    assert (inst.assets_dir / "cards" / "99_member_character.png").exists()
    assert not (inst.cache_dir / "card_99_member_character.bin").exists()

    # 4. Bounded disk cache LRU/TTL cleanup covers cache/ and cache/encoded/
    enc_dir = inst.cache_dir / "encoded"
    enc_dir.mkdir(parents=True, exist_ok=True)
    expired = enc_dir / "expired.txt"
    expired.write_text("data:image/webp;base64,AAA", encoding="utf-8")
    old_ts = time.time() - 40 * 86400
    os.utime(expired, (old_ts, old_ts))

    older = enc_dir / "older.txt"
    newer = enc_dir / "newer.txt"
    older.write_text("x" * 600, encoding="utf-8")
    newer.write_text("y" * 600, encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 100, now - 100))
    os.utime(newer, (now - 2, now - 2))

    # Also remove only_cached.bin or account for its size
    (inst.cache_dir / "only_cached.bin").unlink()
    removed = inst._cleanup_disk_cache(max_bytes=800, ttl_seconds=30 * 86400)
    assert removed == 2
    assert not expired.exists()
    assert not older.exists()
    assert newer.exists()

    # 5. Atomic JSON writes leave no temp files
    inst._ensure_data_file()
    inst._save_sync_state()
    assert json.loads((inst.master_dir / "sync_state.json").read_text(encoding="utf-8")) == {
        "last_sync": "2026-11-28"
    }
    assert list(inst.master_dir.glob("*.tmp")) == []


def test_on_signin_handlers_offload_lightweight_state_and_stop_event(tmp_path):
    mod = _load_on_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.config = {"sign_in_command": "签到"}
    inst.data_dir = tmp_path
    inst.cache_dir = tmp_path / "cache"
    inst.assets_dir = tmp_path / "assets"
    inst.plugin_dir = tmp_path / "plugin"
    inst.download_timeout = 5.0
    inst.history_keep_days = 365
    inst.songs = [
        {"id": 1, "title": "Song1", "artist": "BandA", "jacket": "jkt_1", "scores": {"expert": 25}},
        {"id": 2, "title": "Song2", "artist": "BandB", "jacket": "jkt_2", "scores": {"expert": 26}},
    ]
    inst.cards = [
        {
            "asset_id": 10,
            "character_id": 1,
            "rarity": 4,
            "rarity_name": "SSR",
            "character_name": "Tomori",
            "subtitle": "Sub",
        }
    ]
    inst._cards_by_character = {1: inst.cards}
    inst.decorations = {"ok": "", "yi": "", "ji": ""}
    inst.stickers = {}
    inst.character_name_map = {}
    inst.character_alias_map = {}
    inst._test_signin_last = OrderedDict()
    inst._font_path = tmp_path / "missing.ttf"
    inst._font_cache_ttl = 60.0
    inst._font_cache_lock = threading.Lock()
    inst._font_b64_cache = ""
    inst._font_cache_expire_at = 0.0
    inst._font_evict_handle = None
    inst.db = mod.SigninDatabase(tmp_path / "signin.db")

    prefetch_jackets_seen: list[list[str]] = []

    async def fake_prefetch(asset_id, jackets):
        prefetch_jackets_seen.append(list(jackets))
        return ("CHAR_B64", "BG_B64", "COV1_B64", "COV2_B64")

    inst.prefetch_signin_assets = fake_prefetch

    async def fake_render(*a, **k):
        return "https://example.invalid/rendered.jpg"

    inst.html_render = fake_render

    class FakeEvent:
        def __init__(self, text: str):
            self.message_str = text
            self.stopped = False

        def get_sender_id(self):
            return "u200"

        def get_sender_name(self):
            return "Anon"

        def plain_result(self, text):
            return ("plain", text)

        def image_result(self, url):
            return ("image", url)

        def stop_event(self):
            self.stopped = True

    async def scenario():
        # First signin stores jacket ref with empty song*_cover_base64
        ev1 = FakeEvent("签到")
        res1 = [r async for r in inst.listen_signin(ev1)]
        assert any(r[0] == "image" for r in res1)
        assert ev1.stopped is True

        saved = inst.db.get_daily_state("user_u200", "u200")
        assert saved["song1_jacket"] in ("jkt_1", "jkt_2")
        assert saved["song1_cover_base64"] == ""
        assert saved["song2_cover_base64"] == ""

        # Legacy row with inline cover_base64 is reused without re-fetching its jacket
        with inst.db._get_conn() as conn:
            conn.execute(
                "UPDATE daily_signin_state SET song1_cover_base64 = 'LEGACY_COV1'"
            )
            conn.commit()
        ev2 = FakeEvent("签到")
        res2 = [r async for r in inst.listen_signin(ev2)]
        assert any(r[0] == "image" for r in res2)
        assert ev2.stopped is True
        assert prefetch_jackets_seen[-1][0] == ""  # Legacy cover reused!
        assert prefetch_jackets_seen[-1][1] in ("jkt_1", "jkt_2")

    try:
        asyncio.run(scenario())
    finally:
        inst.db.close()
