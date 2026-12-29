import asyncio
import hmac
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import warnings
import webbrowser
from collections import deque
from typing import Any, Deque, Dict, List, Optional

import aiohttp
from aiohttp import web

MISSING_MODULES_ERROR = ""
try:
    from account_engine import (
        AccountStore,
        direct_oauth_ready,
        generate_one_account,
        login_existing_account,
    )
    from craftland_engine import (
        CraftlandBotWorker,
        run_parallel_account_engine,
        verify_account_tcp_auth,
    )
    from proxy_pool import FastProxyPool, ssl_ctx
except Exception as _imp_exc:
    MISSING_MODULES_ERROR = f"{type(_imp_exc).__name__}: {_imp_exc}"
    AccountStore = None  # type: ignore[assignment]
    CraftlandBotWorker = Any  # type: ignore[assignment]
    FastProxyPool = Any  # type: ignore[assignment]
    direct_oauth_ready = None  # type: ignore[assignment]
    generate_one_account = None  # type: ignore[assignment]
    login_existing_account = None  # type: ignore[assignment]
    run_parallel_account_engine = None  # type: ignore[assignment]
    verify_account_tcp_auth = None  # type: ignore[assignment]
    ssl_ctx = None  # type: ignore[assignment]

warnings.filterwarnings("ignore")

if sys.platform == "win32":
    os.system("")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PAYLOADS_FILE = os.path.join(BASE_DIR, "payloads.json")
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "index.html")


def _parse_port() -> int:
    raw = (os.environ.get("PORT") or "").strip()
    if raw.isdigit():
        p = int(raw)
        if 1 <= p <= 65535:
            return p
    return 3334


IS_RAILWAY = bool(
    os.environ.get("RAILWAY_ENVIRONMENT")
    or os.environ.get("RAILWAY_PROJECT_ID")
    or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
)
DEFAULT_PORT = _parse_port()
DEFAULT_HOST = (
    (os.environ.get("HOST") or "").strip()
    or ("0.0.0.0" if (IS_RAILWAY or os.environ.get("PORT")) else "127.0.0.1")
)
PANEL_PASSWORD = (os.environ.get("PANEL_PASSWORD") or "").strip()
AUTH_COOKIE_NAME = "zx_panel_session"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
C = {
    "reset": "\033[0m",
    "green": "\033[1;92m",
    "cyan": "\033[1;96m",
    "white": "\033[1;97m",
    "gray": "\033[90m",
    "gold": "\033[1;93m",
    "red": "\033[1;91m",
}


def clr(text: str, color: str) -> str:
    return f"{C.get(color, '')}{text}{C['reset']}"


def _is_valid_map_code(code: str) -> bool:
    s = str(code or "").strip()
    if s.startswith("#"):
        s = s[1:].strip()
    if s.upper().startswith("FREEFIRE"):
        s = s[8:]
    if "/" in s:
        s = s.split("/", 1)[0]
    s = s.strip()
    return (len(s) == 6 or len(s) >= 24) and s.isalnum()


def _normalize_map_code(code: str) -> str:
    s = str(code or "").strip()
    if s and not s.startswith("#"):
        s = "#" + s
    return s


def _mask_uid(uid: Any) -> str:
    s = str(uid or "").strip()
    if len(s) <= 4:
        return "****"
    return f"{s[:4]}{'*' * max(2, len(s) - 6)}{s[-2:]}"


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except Exception:
        return default


def _clamp_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except Exception:
        return default


def load_config() -> Dict[str, Any]:
    with open(PAYLOADS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: Dict[str, Any]) -> None:
    tmp = PAYLOADS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, PAYLOADS_FILE)


def extract_safe_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    cl = cfg.get("craftland") or {}
    return {
        "region": str(cfg.get("region") or "BD"),
        "map_code": str(cl.get("map_code") or "#K96X81"),
        "account_batch_size": _clamp_int(cfg.get("account_batch_size", 5), 5, 1, 20),
        "parallel_per_account": _clamp_int(cl.get("parallel_per_account", 3), 3, 1, 10),
        "matches_per_account": _clamp_int(cfg.get("matches_per_account", 0), 0, 0, 500),
        "match_duration_sec": _clamp_float(cfg.get("match_duration_sec", 1.0), 1.0, 0.5, 60.0),
        "do_like": bool(cl.get("do_like", True)),
        "like_after_match": bool(cl.get("like_after_match", True)),
        "strict_target_map": bool(cl.get("strict_target_map", True)),
        "use_tcp_proxy_on_ratelimit": bool(cl.get("use_tcp_proxy_on_ratelimit", True)),
        "auto_fetch_live_maps": bool(cl.get("auto_fetch_live_maps", False)),
        "enable_player_move": bool(cl.get("enable_player_move", False)),
        "enable_auto_fire": bool(cl.get("enable_auto_fire", False)),
    }


def apply_safe_config_patch(cfg: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    cl = cfg.setdefault("craftland", {})
    if "map_code" in patch:
        cand = _normalize_map_code(str(patch.get("map_code") or ""))
        if not _is_valid_map_code(cand):
            raise ValueError("Invalid map code. Enter a 6-character code (e.g. #K96X81) or #FREEFIRE... code.")
        cl["map_code"] = cand
        cl["like_target_map"] = cand
    if "account_batch_size" in patch:
        cfg["account_batch_size"] = _clamp_int(patch.get("account_batch_size"), 5, 1, 20)
    if "parallel_per_account" in patch:
        par_n = _clamp_int(patch.get("parallel_per_account"), 3, 1, 10)
        cl["parallel_per_account"] = par_n
        cfg["parallel_match_workers"] = par_n
        cl["max_concurrent_matches"] = max(int(cfg.get("account_batch_size", 5)), int(cfg.get("account_batch_size", 5)) * par_n)
    if "matches_per_account" in patch:
        cfg["matches_per_account"] = _clamp_int(patch.get("matches_per_account"), 0, 0, 500)
    if "match_duration_sec" in patch:
        cfg["match_duration_sec"] = _clamp_float(patch.get("match_duration_sec"), 1.0, 0.5, 60.0)
    for key in (
        "do_like",
        "like_after_match",
        "strict_target_map",
        "use_tcp_proxy_on_ratelimit",
        "auto_fetch_live_maps",
        "enable_player_move",
        "enable_auto_fire",
    ):
        if key in patch:
            cl[key] = bool(patch.get(key))
    return cfg


class WebController:
    def __init__(self) -> None:
        self.logs: Deque[Dict[str, Any]] = deque(maxlen=600)
        self.log_seq = 0
        self.running = False
        self.stopping = False
        self.mode = "new"
        self.map_code = ""
        self.started_at = 0.0
        self.task: Optional[asyncio.Task] = None
        self.stop_ev: Optional[asyncio.Event] = None
        self.workers: List[CraftlandBotWorker] = []
        self.pool: Optional[FastProxyPool] = None
        self.store = AccountStore(BASE_DIR) if AccountStore is not None else None
        self.target_bots = 5
        self.parallel_per_account = 3
        self.matches_per_account = 0
        self.last_summary: Dict[str, int] = {"matches": 0, "likes": 0, "failed": 0}
        self._load_initial_defaults()

    def _load_initial_defaults(self) -> None:
        if os.path.isfile(PAYLOADS_FILE):
            try:
                safe = extract_safe_config(load_config())
                self.map_code = safe["map_code"]
                self.target_bots = safe["account_batch_size"]
                self.parallel_per_account = safe["parallel_per_account"]
                self.matches_per_account = safe["matches_per_account"]
            except Exception:
                pass

    def log(self, msg: str, level: str = "green") -> None:
        clean_msg = ANSI_RE.sub("", str(msg or ""))
        ts = time.strftime("%H:%M:%S")
        self.log_seq += 1
        self.logs.append({
            "seq": self.log_seq,
            "ts": ts,
            "level": level if level in ("green", "cyan", "gold", "red") else "cyan",
            "msg": clean_msg,
        })
        icon = "✓" if level == "green" else ("✕" if level == "red" else ("★" if level == "gold" else "◆"))
        col = C.get(level, C["white"])
        print(f"  {C['gray']}[{ts}]{C['reset']}  {icon}  {col}{clean_msg}{C['reset']}", flush=True)

    def clear_logs(self) -> None:
        self.logs.clear()

    def get_status(self) -> Dict[str, Any]:
        matches_done = sum(w.matches_done for w in self.workers) if self.workers else self.last_summary["matches"]
        likes_done = sum(w.likes_done for w in self.workers) if self.workers else self.last_summary["likes"]
        failed_matches = sum(w.failed_matches for w in self.workers) if self.workers else self.last_summary["failed"]
        saved_count = 0
        ready_count = 0
        if self.store is not None:
            try:
                saved_count = len(self.store.load_all())
                ready_count = len(self.store.load_ready())
            except Exception:
                pass
        proxy_n = self.pool.count() if self.pool is not None else self._count_proxy_lines()
        elapsed = int(time.time() - self.started_at) if self.running and self.started_at > 0 else 0
        return {
            "running": self.running,
            "stopping": self.stopping,
            "state": "STOPPING" if self.stopping else ("RUNNING" if self.running else "READY"),
            "mode": self.mode,
            "map_code": self.map_code,
            "target_bots": self.target_bots,
            "parallel_per_account": self.parallel_per_account,
            "matches_per_account": self.matches_per_account,
            "elapsed_sec": elapsed,
            "bots_active": len(self.workers) if self.running else 0,
            "matches_done": matches_done,
            "likes_done": likes_done,
            "failed_matches": failed_matches,
            "saved_accounts_count": saved_count,
            "ready_count": ready_count,
            "proxy_count": proxy_n,
            "log_seq": self.log_seq,
            "missing_modules": MISSING_MODULES_ERROR,
        }

    def _count_proxy_lines(self) -> int:
        seen = set()
        for fn in ("proxy.txt", "live_proxy.txt"):
            fp = os.path.join(BASE_DIR, fn)
            if os.path.isfile(fp):
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        for ln in f:
                            s = ln.strip()
                            if s and not s.startswith("#"):
                                seen.add(s)
                except Exception:
                    pass
        return len(seen)

    def get_safe_accounts(self) -> List[Dict[str, Any]]:
        if self.store is None:
            return []
        try:
            rows = self.store.load_all()
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for r in reversed(rows[-100:]):
            out.append({
                "name": str(r.get("name") or "BOT"),
                "region": str(r.get("region") or "BD"),
                "uid_masked": _mask_uid(r.get("uid")),
                "proxy_used": str(r.get("proxy_used") or "DIRECT"),
                "matches_played": int(r.get("matches_played") or 0),
                "follow_ready": bool(r.get("follow_ready", False)),
                "created_at": int(r.get("created_at") or 0),
            })
        return out

    def _make_pool(self, cfg: Dict[str, Any]) -> FastProxyPool:
        fg = cfg.get("fast_gen", {})
        return FastProxyPool(
            BASE_DIR,
            cooldown_sec=float(fg.get("proxy_cooldown_sec", 0.04)),
            max_active=int(fg.get("max_active_proxies", 250)),
            refill_below=int(fg.get("refill_below", 10)),
            tcp_concurrency=int(fg.get("tcp_concurrency", 128)),
            probe_concurrency=int(fg.get("probe_concurrency", 64)),
            tcp_timeout=float(fg.get("tcp_check_timeout_sec", 0.50)),
            sample_size=int(fg.get("tcp_sample_size", 400)),
            probe_timeout=float(fg.get("probe_timeout_sec", 1.25)),
            trust_proxy_file=bool(fg.get("trust_proxy_file", True)),
            skip_garena_probe=bool(fg.get("skip_garena_probe", True)),
        )

    async def start(self, mode: str, cfg: Dict[str, Any]) -> None:
        if MISSING_MODULES_ERROR:
            raise RuntimeError(f"Missing required bot module(s): {MISSING_MODULES_ERROR}")
        if self.running:
            raise RuntimeError("Engine is already running.")
        self.mode = "saved" if mode == "saved" else "new"
        cl = cfg.get("craftland") or {}
        self.map_code = str(cl.get("map_code") or "#K96X81")
        self.target_bots = _clamp_int(cfg.get("account_batch_size", 5), 5, 1, 20)
        self.parallel_per_account = _clamp_int(cl.get("parallel_per_account", 3), 3, 1, 10)
        self.matches_per_account = _clamp_int(cfg.get("matches_per_account", 0), 0, 0, 500)
        self.workers = []
        self.last_summary = {"matches": 0, "likes": 0, "failed": 0}
        self.stop_ev = asyncio.Event()
        self.running = True
        self.stopping = False
        self.started_at = time.time()
        self.pool = self._make_pool(cfg)
        self.task = asyncio.create_task(self._run_session(cfg))

    async def stop(self) -> None:
        if not self.running:
            return
        self.stopping = True
        self.log("Stopping active engine session...", "gold")
        if self.stop_ev is not None:
            self.stop_ev.set()
        if self.task is not None and not self.task.done():
            try:
                await asyncio.wait_for(self.task, timeout=6.0)
            except asyncio.TimeoutError:
                self.task.cancel()
                try:
                    await self.task
                except (asyncio.CancelledError, Exception):
                    pass
        self.running = False
        self.stopping = False
        self.log("Session stopped cleanly.", "cyan")

    async def _run_session(self, cfg: Dict[str, Any]) -> None:
        stop_ev = self.stop_ev or asyncio.Event()
        pool = self.pool or self._make_pool(cfg)
        try:
            self.log(
                f"MAP: {self.map_code} | {self.target_bots} BOTS x {self.parallel_per_account} PARALLEL | MODE: {self.mode.upper()}",
                "cyan",
            )
            conn = aiohttp.TCPConnector(family=socket.AF_INET, ssl=ssl_ctx(), limit=256, ttl_dns_cache=300)
            async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=10, connect=2.2)) as session:
                if self.mode == "saved":
                    results = await self._run_saved(session, pool, cfg, stop_ev, target_n=self.target_bots)
                else:
                    results = await self._run_pipelined(session, pool, cfg, stop_ev, target_n=self.target_bots)

            tot_m = sum(r.get("matches", 0) for r in results) if results else sum(w.matches_done for w in self.workers)
            tot_lk = sum(r.get("likes", 0) for r in results) if results else sum(w.likes_done for w in self.workers)
            tot_fl = sum(r.get("failed_matches", 0) for r in results) if results else sum(w.failed_matches for w in self.workers)
            self.last_summary = {"matches": tot_m, "likes": tot_lk, "failed": tot_fl}
            self.log(f"SESSION FINISHED | MATCHES: {tot_m} | LIKES OK: {tot_lk} | FAILED: {tot_fl}", "green")
        except asyncio.CancelledError:
            self.last_summary = {
                "matches": sum(w.matches_done for w in self.workers),
                "likes": sum(w.likes_done for w in self.workers),
                "failed": sum(w.failed_matches for w in self.workers),
            }
            self.log("Engine task cancelled.", "gold")
        except Exception as exc:
            self.log(f"Engine error: {type(exc).__name__}: {exc}", "red")
        finally:
            self.running = False
            self.stopping = False

    async def _run_pipelined(
        self,
        session: aiohttp.ClientSession,
        pool: FastProxyPool,
        cfg: Dict[str, Any],
        stop_ev: asyncio.Event,
        target_n: int = 5,
    ) -> List[Dict[str, int]]:
        fg = cfg.get("fast_gen") or {}
        cl = cfg.get("craftland") or {}
        total_matches = int(cfg.get("matches_per_account", 0))
        max_conc = max(target_n, int(cl.get("max_concurrent_matches", 15)))

        created: List[Dict[str, Any]] = []
        bot_tasks: List[asyncio.Task] = []
        lock = asyncio.Lock()
        done_gen = asyncio.Event()
        sem = asyncio.Semaphore(max_conc)
        bad_skips = [0]
        t0 = time.monotonic()

        total_workers = max(target_n, min(64, int(cfg.get("gen_workers", 24))))
        direct_slots = max(1, min(12, int(fg.get("direct_oauth_workers", 6)))) if bool(fg.get("direct_oauth_burst", True)) else 0

        proxy_ready_ev = asyncio.Event()
        if pool.load_preverified_files() > 0:
            proxy_ready_ev.set()

        async def _tls_prewarm() -> None:
            ml_base = str((cfg.get("major_login") or {}).get("login_base") or "https://loginbp.ggpolarbear.com").rstrip("/")
            urls = ("https://100067.connect.garena.com/", f"{ml_base}/")

            async def _ping(u: str) -> None:
                try:
                    async with session.head(u, timeout=aiohttp.ClientTimeout(total=1.5, connect=1.0)) as r:
                        await r.read()
                except Exception:
                    pass

            await asyncio.gather(*(_ping(u) for u in urls), return_exceptions=True)

        async def _bg_proxy_feeder() -> None:
            try:
                while not done_gen.is_set() and not stop_ev.is_set():
                    if pool.count() < int(fg.get("refill_below", 12)):
                        await pool.pre_generate(
                            session,
                            target_live=int(fg.get("target_live_proxies", 36)),
                            tcp_timeout=float(fg.get("tcp_check_timeout_sec", 0.55)),
                            sample_size=int(fg.get("tcp_sample_size", 450)),
                            probe_timeout=float(fg.get("probe_timeout_sec", 1.3)),
                        )
                    if pool.count() > 0:
                        proxy_ready_ev.set()
                    await asyncio.sleep(0.8)
            except asyncio.CancelledError:
                return
            except Exception:
                proxy_ready_ev.set()

        warm_task = asyncio.create_task(_bg_proxy_feeder())
        prewarm_task = asyncio.create_task(_tls_prewarm())

        async def _gen_worker(wid: int, is_direct_slot: bool) -> None:
            if not is_direct_slot:
                try:
                    await asyncio.wait_for(proxy_ready_ev.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                await asyncio.sleep(min(0.25, (wid - direct_slots) * 0.01))
            elif wid > 0:
                await asyncio.sleep(wid * 0.06)

            while not done_gen.is_set() and not stop_ev.is_set():
                async with lock:
                    if len(created) >= target_n:
                        done_gen.set()
                        return

                use_direct = is_direct_slot and direct_oauth_ready()
                if (not use_direct) and pool.count() == 0:
                    await asyncio.sleep(0.15)
                    continue

                try:
                    acc = await generate_one_account(
                        session,
                        pool,
                        cfg,
                        fixed_proxy=None,
                        force_direct_oauth=use_direct,
                    )
                except asyncio.CancelledError:
                    return
                except Exception:
                    acc = None

                if acc is None:
                    await asyncio.sleep(0.05)
                    continue

                if bool(cl.get("reject_dead_online_on_gen", False)) or bool(cl.get("preflight_tcp_auth", False)):
                    ok_pf, _ = await verify_account_tcp_auth(acc, cfg)
                    if not ok_pf:
                        async with lock:
                            bad_skips[0] += 1
                            sk_n = bad_skips[0]
                        if sk_n <= target_n:
                            continue

                slot_no = 0
                async with lock:
                    if len(created) < target_n:
                        created.append(acc)
                        slot_no = len(created)
                        if slot_no >= target_n:
                            done_gen.set()

                if slot_no > 0:
                    asyncio.create_task(self.store.save_one(acc))
                    el = time.monotonic() - t0
                    self.log(f"GEN {slot_no:02d}/{target_n} | {acc['name']} | {_mask_uid(acc['uid'])} ({el:.1f}s)", "green")
                    wk = CraftlandBotWorker(
                        slot_id=slot_no,
                        acc=acc,
                        cfg=cfg,
                        session=session,
                        pool=pool,
                        log_cb=self.log,
                        save_cfg_cb=save_config,
                        on_ready_cb=self.store.mark_follow_ready,
                    )
                    self.workers.append(wk)
                    bot_tasks.append(asyncio.create_task(run_parallel_account_engine(wk, total_matches, stop_ev, sem)))
                    if slot_no >= target_n:
                        self.log(f"ALL {target_n}/{target_n} ACCOUNTS ACTIVE ({el:.1f}s) | PARALLEL ENGINE LIVE", "gold")
                        return
                else:
                    return

        gen_tasks = [asyncio.create_task(_gen_worker(i, i < direct_slots)) for i in range(total_workers)]

        async def _wait_stop() -> None:
            await stop_ev.wait()
            done_gen.set()

        stop_watcher = asyncio.create_task(_wait_stop())
        try:
            await done_gen.wait()
        finally:
            done_gen.set()
            stop_watcher.cancel()
            for t in gen_tasks + [warm_task, prewarm_task]:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*(gen_tasks + [warm_task, prewarm_task, stop_watcher]), return_exceptions=True)

        if not bot_tasks:
            return []
        res = await asyncio.gather(*bot_tasks, return_exceptions=True)
        return [r for r in res if isinstance(r, dict)]

    async def _run_saved(
        self,
        session: aiohttp.ClientSession,
        pool: FastProxyPool,
        cfg: Dict[str, Any],
        stop_ev: asyncio.Event,
        target_n: int = 5,
    ) -> List[Dict[str, int]]:
        saved = self.store.load_all()
        if not saved:
            self.log("No saved accounts found — switching to New Guest Batch mode.", "gold")
            return await self._run_pipelined(session, pool, cfg, stop_ev, target_n=target_n)
        picked = saved[-target_n:]
        cl = cfg.get("craftland") or {}
        total_matches = int(cfg.get("matches_per_account", 0))
        max_conc = max(len(picked), int(cl.get("max_concurrent_matches", 15)))
        sem = asyncio.Semaphore(max_conc)
        bot_tasks: List[asyncio.Task] = []
        t0 = time.monotonic()

        async def _login_and_launch(slot_no: int, row: Dict[str, Any]) -> None:
            if stop_ev.is_set():
                return
            ref = await login_existing_account(session, pool, cfg, str(row["uid"]), str(row["password"]))
            if not ref:
                self.log(f"LOGIN {slot_no:02d}/{len(picked)} failed for {_mask_uid(row.get('uid'))}", "red")
                return
            await self.store.save_one(ref)
            el = time.monotonic() - t0
            self.log(f"LOGIN {slot_no:02d}/{len(picked)} | {ref['name']} | {_mask_uid(ref['uid'])} ({el:.1f}s)", "green")
            wk = CraftlandBotWorker(
                slot_id=slot_no,
                acc=ref,
                cfg=cfg,
                session=session,
                pool=pool,
                log_cb=self.log,
                save_cfg_cb=save_config,
                on_ready_cb=self.store.mark_follow_ready,
            )
            self.workers.append(wk)
            bot_tasks.append(asyncio.create_task(run_parallel_account_engine(wk, total_matches, stop_ev, sem)))

        await asyncio.gather(*(_login_and_launch(i + 1, r) for i, r in enumerate(picked)), return_exceptions=True)
        if not bot_tasks:
            self.log("No saved accounts logged in — check tokens or use New Guest Batch.", "red")
            return []
        res = await asyncio.gather(*bot_tasks, return_exceptions=True)
        return [r for r in res if isinstance(r, dict)]


def create_app(ctrl: WebController) -> web.Application:
    sessions: Dict[str, float] = {}
    session_ttl_sec = 86400.0

    def _is_https(req: web.Request) -> bool:
        proto = (req.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
        return proto == "https" or req.secure

    def _is_authenticated(req: web.Request) -> bool:
        if not PANEL_PASSWORD:
            return True
        tok = req.cookies.get(AUTH_COOKIE_NAME, "")
        if tok:
            exp = sessions.get(tok, 0.0)
            if exp > time.time():
                return True
            sessions.pop(tok, None)
        hdr_key = (req.headers.get("X-Panel-Key") or "").strip()
        if hdr_key and hmac.compare_digest(hdr_key, PANEL_PASSWORD):
            return True
        return False

    @web.middleware
    async def auth_middleware(req: web.Request, handler):
        path = req.path
        if (
            path.startswith("/api/")
            and not path.startswith("/api/auth/")
            and not _is_authenticated(req)
        ):
            return web.json_response({"ok": False, "error": "Unauthorized", "auth_required": True}, status=401)
        return await handler(req)

    app = web.Application(middlewares=[auth_middleware])

    async def health(_req: web.Request) -> web.Response:
        state = "STOPPING" if ctrl.stopping else ("RUNNING" if ctrl.running else "READY")
        return web.json_response({"ok": True, "state": state})

    async def auth_status(req: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "auth_required": bool(PANEL_PASSWORD),
            "authenticated": _is_authenticated(req),
            "is_railway": IS_RAILWAY,
        })

    async def auth_login(req: web.Request) -> web.Response:
        if not PANEL_PASSWORD:
            return web.json_response({"ok": True, "authenticated": True})
        try:
            body = await req.json()
            cand = str((body or {}).get("password") or "").strip()
        except Exception:
            cand = ""
        if not cand or not hmac.compare_digest(cand, PANEL_PASSWORD):
            await asyncio.sleep(0.35)
            return web.json_response({"ok": False, "error": "Wrong access password."}, status=401)
        now_t = time.time()
        expired = [k for k, v in sessions.items() if v <= now_t]
        for k in expired:
            sessions.pop(k, None)
        tok = secrets.token_urlsafe(32)
        sessions[tok] = now_t + session_ttl_sec
        resp = web.json_response({"ok": True, "authenticated": True})
        resp.set_cookie(
            AUTH_COOKIE_NAME,
            tok,
            max_age=int(session_ttl_sec),
            httponly=True,
            samesite="Lax",
            secure=_is_https(req),
            path="/",
        )
        return resp

    async def auth_logout(req: web.Request) -> web.Response:
        tok = req.cookies.get(AUTH_COOKIE_NAME, "")
        if tok:
            sessions.pop(tok, None)
        resp = web.json_response({"ok": True})
        resp.del_cookie(AUTH_COOKIE_NAME, path="/")
        return resp

    async def index(_req: web.Request) -> web.Response:
        if not os.path.isfile(TEMPLATE_FILE):
            return web.Response(text="templates/index.html not found", status=500)
        with open(TEMPLATE_FILE, "r", encoding="utf-8") as f:
            html = f.read()
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    async def api_status(_req: web.Request) -> web.Response:
        return web.json_response(ctrl.get_status())

    async def api_get_config(_req: web.Request) -> web.Response:
        if not os.path.isfile(PAYLOADS_FILE):
            return web.json_response({"ok": False, "error": "payloads.json not found"}, status=404)
        return web.json_response({"ok": True, "config": extract_safe_config(load_config())})

    async def api_set_config(req: web.Request) -> web.Response:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid JSON object")
            cfg = load_config()
            apply_safe_config_patch(cfg, body)
            save_config(cfg)
            ctrl.map_code = str(cfg["craftland"].get("map_code") or "#K96X81")
            ctrl.target_bots = int(cfg.get("account_batch_size", 5))
            ctrl.parallel_per_account = int(cfg["craftland"].get("parallel_per_account", 3))
            ctrl.matches_per_account = int(cfg.get("matches_per_account", 0))
            ctrl.log(f"Config saved (Map: {ctrl.map_code})", "cyan")
            return web.json_response({"ok": True, "config": extract_safe_config(cfg)})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_start(req: web.Request) -> web.Response:
        try:
            body = await req.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid JSON object")
            cfg = load_config()
            apply_safe_config_patch(cfg, body)
            save_config(cfg)
            mode = str(body.get("mode") or "new").lower()
            await ctrl.start(mode, cfg)
            return web.json_response({"ok": True, "status": ctrl.get_status()})
        except RuntimeError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=409)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def api_stop(_req: web.Request) -> web.Response:
        await ctrl.stop()
        return web.json_response({"ok": True, "status": ctrl.get_status()})

    async def api_logs(req: web.Request) -> web.Response:
        since_raw = req.query.get("since", "0")
        try:
            since = int(since_raw)
        except Exception:
            since = 0
        items = [row for row in ctrl.logs if row["seq"] > since]
        return web.json_response({"ok": True, "seq": ctrl.log_seq, "logs": items})

    async def api_logs_clear(_req: web.Request) -> web.Response:
        ctrl.clear_logs()
        return web.json_response({"ok": True})

    async def api_accounts(_req: web.Request) -> web.Response:
        return web.json_response({"ok": True, "accounts": ctrl.get_safe_accounts()})

    async def favicon(_req: web.Request) -> web.Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#0d141d"/>'
            '<path d="M36 10 18 36h13l-3 18 18-26H33l3-18z" fill="#00e5ff"/>'
            '</svg>'
        )
        return web.Response(
            text=svg,
            content_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def on_cleanup(_app: web.Application) -> None:
        await ctrl.stop()

    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/health", health)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_post("/api/auth/login", auth_login)
    app.router.add_post("/api/auth/logout", auth_logout)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/config", api_get_config)
    app.router.add_post("/api/config", api_set_config)
    app.router.add_post("/api/start", api_start)
    app.router.add_post("/api/stop", api_stop)
    app.router.add_get("/api/logs", api_logs)
    app.router.add_post("/api/logs/clear", api_logs_clear)
    app.router.add_get("/api/accounts", api_accounts)
    return app


def _open_browser_later(url: str) -> None:
    def _runner() -> None:
        time.sleep(0.8)
        try:
            webbrowser.open(url, new=2)
        except Exception:
            pass

    threading.Thread(target=_runner, daemon=True).start()


def main() -> None:
    ctrl = WebController()
    public_domain = (os.environ.get("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    url = f"https://{public_domain}" if public_domain else f"http://localhost:{DEFAULT_PORT}"
    no_browser = "--no-browser" in sys.argv[1:] or IS_RAILWAY or bool(os.environ.get("PORT"))
    app = create_app(ctrl)

    print(flush=True)
    print(clr("  ╔══════════════════════════════════════════════╗", "cyan"), flush=True)
    mode_lbl = "RAILWAY WEB PANEL" if IS_RAILWAY else "LOCAL WEB PANEL"
    print(clr(f"  ║     ZX CRAFTLAND PRO · {mode_lbl:<21} ║", "white"), flush=True)
    print(clr(f"  ║   Listen: {DEFAULT_HOST}:{DEFAULT_PORT:<27} ║", "green"), flush=True)
    print(clr(f"  ║   URL: {url[:37]:<37} ║", "cyan"), flush=True)
    print(clr("  ╚══════════════════════════════════════════════╝", "cyan"), flush=True)
    print(flush=True)

    if MISSING_MODULES_ERROR:
        ctrl.log(
            f"Missing sibling bot files ({MISSING_MODULES_ERROR}). Upload account_engine.py, craftland_engine.py, proxy_pool.py, constants.py, proto_utils.py, and payloads.json next to main.py.",
            "red",
        )
    if IS_RAILWAY and not PANEL_PASSWORD:
        ctrl.log("WARNING: Set PANEL_PASSWORD in Railway Variables to lock dashboard access.", "gold")
    ctrl.log(f"Web dashboard ready at {url}", "green")
    if not no_browser:
        _open_browser_later(url)

    web.run_app(
        app,
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        print=lambda msg: print(msg, flush=True),
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n{C['green']}● Closed.{C['reset']}\n")
