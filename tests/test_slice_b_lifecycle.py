"""Slice B lifecycle, multi-thread DB close, LRU cache, and single-parse tests for on_signin."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import importlib.util
import json
import sqlite3
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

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
        "astrbot_plugin_on_signin_slice_b_test", PLUGIN_DIR / "main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_on_signin_db_multithread_close_and_pragmas(tmp_path):
    mod = _load_on_signin_main()
    db = mod.SigninDatabase(tmp_path / "signin.db")

    main_conn = db._get_conn()
    assert main_conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
    assert main_conn.execute("PRAGMA mmap_size").fetchone()[0] == 0

    conns = [main_conn]
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def worker():
        c = db._get_conn()
        with lock:
            conns.append(c)
        barrier.wait()

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(db._connections) == 4
    db.close()
    assert len(db._connections) == 0
    for c in conns:
        closed = False
        try:
            c.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            closed = True
        assert closed


def test_on_signin_master_table_parsed_once_and_image_cache_lru(tmp_path):
    mod = _load_on_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.data_dir = tmp_path
    inst.master_dir = tmp_path / "masterdata"
    inst.master_dir.mkdir()
    inst._sync_lock = threading.Lock()
    inst._sync_state = {"last_sync": None, "running": False}
    inst._stop_event = threading.Event()
    inst._image_cache_max_size = 32
    inst._image_cache = OrderedDict()
    inst._image_cache_lock = threading.Lock()
    inst._test_signin_last = OrderedDict()
    inst._executor = None
    inst._executor_lock = threading.Lock()
    inst._bg_tasks = set()
    inst.sync_state_file = tmp_path / "sync_state.json"

    for fname in mod.MASTERDATA_FILES:
        (inst.master_dir / fname).write_text(json.dumps({"_allData": []}), encoding="utf-8")

    parse_counts: dict[str, int] = {}
    orig_load = mod.MyPlugin._load_master_table

    def counting_load(path):
        parse_counts[path.name] = parse_counts.get(path.name, 0) + 1
        return orig_load(path)

    inst._load_master_table = counting_load
    inst._sync_assets_if_needed = lambda ds: None
    inst._index_cards = lambda: None

    inst._sync_masterdata(force=False)
    for fname in mod.MASTERDATA_FILES:
        assert parse_counts.get(fname) == 1, f"{fname} parsed {parse_counts.get(fname)} times!"

    # Image cache LRU cap == 32
    for i in range(50):
        inst._cache_image_put(f"k{i}", b"data")
    assert len(inst._image_cache) == 32
    assert "k0" not in inst._image_cache
    assert "k49" in inst._image_cache

    # Lazy executor creation + shutdown on terminate
    assert inst._executor is None
    ex = inst._get_executor()
    assert ex is not None
    asyncio.run(inst.terminate())
    assert inst._executor is None
    assert len(inst._image_cache) == 0
