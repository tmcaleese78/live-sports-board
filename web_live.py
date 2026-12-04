import atexit
import math
import os
import re
import gzip
import json
import time
import hashlib
import smtplib
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from email.message import EmailMessage
from concurrent.futures import ThreadPoolExecutor
import requests
from requests.adapters import HTTPAdapter
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory

app = Flask(__name__)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 604800
_ESPN_SESSION = requests.Session()
_ESPN_ADAPTER = HTTPAdapter(pool_connections=32, pool_maxsize=48)
_ESPN_SESSION.mount("https://", _ESPN_ADAPTER)
_ESPN_SESSION.mount("http://", _ESPN_ADAPTER)
_ESPN_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
})
WEB_HOST = "site.web." + "api." + "espn." + "com"
ALT_HOST = "site." + "api." + "espn." + "com"
HOST = WEB_HOST
_CACHE = {"ts": 0.0, "data": None}
_ROSTER_CACHE = {}
_ROSTER_INJ_BY_LG = {"NFL": {}, "NBA": {}}
_DEPTH_CACHE = {}
_TEAMS_CACHE = {}
_PLAYER_CACHE = {}
_SEASON_CACHE = {}
_PROJ_CACHE = {}
_CHEATSHEET_CACHE = {}
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://decjgnolcxnndpicztun.supabase.co").strip().rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "sb_publishable_3c6v1nK9dALLIork-YqBWg_hK7Vi_jh").strip()

_ANALYTICS_LOCK = threading.Lock()
_ANALYTICS = {
    "started_at": datetime.now(timezone.utc).isoformat(),
    "days": {},
    "hours": {},
    "locations": {},
    "referrers": {},
    "devices": {"mobile": 0, "desktop": 0},
    "scans_total": 0,
    "scans_vision_ok": 0,
    "scans_by_book": {},
    "recent_visits": [],
    "recent_feedback": []
}
_IP_GEO_CACHE = {}
_IP_GEO_LOCK = threading.Lock()
_SB_ANALYTICS_STATE = {"checked": False, "enabled": False, "loaded": False, "last_flush": 0.0, "err": ""}
_SB_LOAD_EVENT = threading.Event()


def _today_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _hour_utc(dt=None):
    d = dt or datetime.now(timezone.utc)
    return d.strftime("%Y-%m-%dT%H:00:00Z")


def _is_public_ip(ip):
    s = str(ip or "").strip()
    if not s or s in ("::1", "localhost") or s.startswith(("127.", "10.", "192.168.", "169.254.", "fc", "fd", "fe80:")):
        return False
    if s.startswith("172."):
        parts = s.split(".")
        if len(parts) == 4 and parts[1].isdigit() and 16 <= int(parts[1]) <= 31:
            return False
    return True


def _serialize_analytics_unlocked():
    return {
        "started_at": _ANALYTICS["started_at"],
        "days": {k: {"views": v["views"], "visitors": list(v["visitors"])[:500]} for k, v in _ANALYTICS["days"].items()},
        "hours": {k: {"views": v["views"], "visitors": list(v["visitors"])[:500]} for k, v in _ANALYTICS["hours"].items()},
        "locations": dict(_ANALYTICS["locations"]),
        "referrers": dict(_ANALYTICS["referrers"]),
        "devices": dict(_ANALYTICS["devices"]),
        "scans_total": _ANALYTICS["scans_total"],
        "scans_vision_ok": _ANALYTICS["scans_vision_ok"],
        "scans_by_book": dict(_ANALYTICS["scans_by_book"]),
        "recent_visits": list(_ANALYTICS["recent_visits"][:100]),
        "recent_feedback": list(_ANALYTICS["recent_feedback"][:25]),
    }


def _sb_admin_headers(svc_key, extra=None):
    k = str(svc_key or "").strip()
    hdrs = {"apikey": k, "User-Agent": "OmniStatPro-Server/1.0"}
    if k and not k.startswith("sb_secret_"):
        hdrs["Authorization"] = f"Bearer {k}"
    if extra:
        hdrs.update(extra)
    return hdrs


def _load_persisted_analytics():
    svc_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not svc_key:
        _SB_ANALYTICS_STATE["loaded"] = True
        _SB_LOAD_EVENT.set()
        return
    try:
        hdrs = _sb_admin_headers(svc_key)
        r = requests.get(f"{SUPABASE_URL}/rest/v1/site_analytics?id=eq.main&select=data", headers=hdrs, timeout=6)
        if r.ok:
            _SB_ANALYTICS_STATE["checked"] = True
            _SB_ANALYTICS_STATE["enabled"] = True
            _SB_ANALYTICS_STATE["err"] = ""
            rows = r.json() or []
            if rows and isinstance(rows[0].get("data"), dict):
                saved = rows[0]["data"]
                with _ANALYTICS_LOCK:
                    if saved.get("started_at"):
                        _ANALYTICS["started_at"] = saved["started_at"]
                    for k, v in (saved.get("days") or {}).items():
                        d = _ANALYTICS["days"].setdefault(k, {"views": 0, "visitors": set()})
                        d["views"] += int(v.get("views") or 0)
                        d["visitors"].update(v.get("visitors") or [])
                    for k, v in (saved.get("hours") or {}).items():
                        h = _ANALYTICS["hours"].setdefault(k, {"views": 0, "visitors": set()})
                        h["views"] += int(v.get("views") or 0)
                        h["visitors"].update(v.get("visitors") or [])
                    for k, v in (saved.get("locations") or {}).items():
                        _ANALYTICS["locations"][k] = _ANALYTICS["locations"].get(k, 0) + int(v or 0)
                    for k, v in (saved.get("referrers") or {}).items():
                        _ANALYTICS["referrers"][k] = _ANALYTICS["referrers"].get(k, 0) + int(v or 0)
                    for k in ("mobile", "desktop"):
                        _ANALYTICS["devices"][k] += int((saved.get("devices") or {}).get(k) or 0)
                    _ANALYTICS["scans_total"] += int(saved.get("scans_total") or 0)
                    _ANALYTICS["scans_vision_ok"] += int(saved.get("scans_vision_ok") or 0)
                    for k, v in (saved.get("scans_by_book") or {}).items():
                        _ANALYTICS["scans_by_book"][k] = _ANALYTICS["scans_by_book"].get(k, 0) + int(v or 0)
                    if saved.get("recent_visits"):
                        _ANALYTICS["recent_visits"] = (list(_ANALYTICS["recent_visits"]) + list(saved["recent_visits"]))[:100]
                    if saved.get("recent_feedback"):
                        _ANALYTICS["recent_feedback"] = (list(_ANALYTICS["recent_feedback"]) + list(saved["recent_feedback"]))[:25]
        else:
            _SB_ANALYTICS_STATE["checked"] = True
            _SB_ANALYTICS_STATE["enabled"] = False
            _SB_ANALYTICS_STATE["err"] = f"HTTP {r.status_code}: {r.text[:140]}"
    except Exception as exc:
        _SB_ANALYTICS_STATE["err"] = str(exc)[:140]
    finally:
        _SB_ANALYTICS_STATE["loaded"] = True
        _SB_LOAD_EVENT.set()


def _flush_analytics_sync():
    svc_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not svc_key:
        return False
    # Never overwrite Supabase before initial load finishes!
    if not _SB_LOAD_EVENT.wait(timeout=4):
        return False
    try:
        with _ANALYTICS_LOCK:
            snap = _serialize_analytics_unlocked()
        hdrs = _sb_admin_headers(svc_key, {
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"
        })
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/site_analytics?on_conflict=id",
            headers=hdrs,
            json={"id": "main", "data": snap, "updated_at": datetime.now(timezone.utc).isoformat()},
            timeout=6
        )
        _SB_ANALYTICS_STATE["checked"] = True
        _SB_ANALYTICS_STATE["enabled"] = bool(r.ok)
        _SB_ANALYTICS_STATE["err"] = "" if r.ok else f"HTTP {r.status_code}: {r.text[:140]}"
        return bool(r.ok)
    except Exception as exc:
        _SB_ANALYTICS_STATE["err"] = str(exc)[:140]
        return False


def _maybe_flush_analytics(force=False):
    svc_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not svc_key:
        return
    now = time.time()
    if not force and _SB_ANALYTICS_STATE["checked"] and not _SB_ANALYTICS_STATE["enabled"] and (now - _SB_ANALYTICS_STATE["last_flush"]) < 120:
        return
    if not force and (now - _SB_ANALYTICS_STATE["last_flush"]) < 5:
        return
    _SB_ANALYTICS_STATE["last_flush"] = now
    threading.Thread(target=_flush_analytics_sync, daemon=True).start()


atexit.register(_flush_analytics_sync)


def _resolve_ip_location(ip):
    if not _is_public_ip(ip):
        return ""
    now = time.time()
    with _IP_GEO_LOCK:
        cached = _IP_GEO_CACHE.get(ip)
        if cached and (now - cached["ts"]) < 86400:
            return cached["loc"]
    loc = ""
    try:
        r = _ESPN_SESSION.get(f"http://ip-api.com/json/{ip}?fields=status,countryCode,region,city", timeout=3).json()
        if r.get("status") == "success":
            parts = [str(r.get("city") or "").strip(), str(r.get("region") or "").strip(), str(r.get("countryCode") or "").strip()]
            loc = ", ".join([p for p in parts if p])
    except Exception:
        pass
    if not loc:
        try:
            r = _ESPN_SESSION.get(f"https://ipwho.is/{ip}", timeout=3).json()
            if r.get("success"):
                parts = [str(r.get("city") or "").strip(), str(r.get("region_code") or r.get("region") or "").strip(), str(r.get("country_code") or "").strip()]
                loc = ", ".join([p for p in parts if p])
        except Exception:
            pass
    with _IP_GEO_LOCK:
        if len(_IP_GEO_CACHE) > 1000:
            _IP_GEO_CACHE.clear()
        _IP_GEO_CACHE[ip] = {"ts": now, "loc": loc}
    return loc


def _record_page_visit():
    ua = str(request.headers.get("User-Agent") or "")
    if re.search(r"bot|crawler|spider|uptimerobot|pingdom|curl|python-requests|health", ua, re.I):
        return
    now_dt = datetime.now(timezone.utc)
    day = now_dt.strftime("%Y-%m-%d")
    hr = _hour_utc(now_dt)
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    vid = hashlib.sha256(f"{day}|{ip}|{ua}".encode("utf-8", "ignore")).hexdigest()[:12]
    is_mobile = bool(re.search(r"mobile|iphone|ipad|android", ua, re.I))

    ref_param = re.sub(r"[^a-zA-Z0-9._-]", "", str(request.args.get("ref") or request.args.get("utm_source") or "").strip())[:40]
    ref_raw = str(request.headers.get("Referer") or "").strip()
    ref_host = f"ref:{ref_param}" if ref_param else "Direct"
    if not ref_param and ref_raw:
        try:
            h = (urlparse(ref_raw).hostname or "").lower().lstrip("www.")
            if h and "omnistatpro" not in h:
                ref_host = h
        except Exception:
            pass

    # Check proxy geo headers first (instant); otherwise resolve coarse location in background
    hdr_city = str(request.headers.get("CF-IPCity") or request.headers.get("X-Vercel-IP-City") or "").strip()
    hdr_reg = str(request.headers.get("CF-Region") or request.headers.get("X-Vercel-IP-Country-Region") or "").strip()
    hdr_cc = str(request.headers.get("CF-IPCountry") or request.headers.get("X-Vercel-IP-Country") or "").strip()
    init_loc = ", ".join([p for p in (hdr_city, hdr_reg, hdr_cc) if p and p.upper() != "XX"])
    need_geo_lookup = False
    if not init_loc and _is_public_ip(ip):
        with _IP_GEO_LOCK:
            cached = _IP_GEO_CACHE.get(ip)
            if cached and (time.time() - cached["ts"]) < 86400:
                init_loc = cached["loc"]
            else:
                need_geo_lookup = True

    visit_rec = {
        "ts": now_dt.isoformat(),
        "location": init_loc or "Unknown",
        "source": ref_host,
        "device": "Mobile" if is_mobile else "Desktop",
        "path": "/?sweat=..." if request.args.get("sweat") else (f"/?ref={ref_param}" if ref_param else "/")
    }

    with _ANALYTICS_LOCK:
        d = _ANALYTICS["days"].setdefault(day, {"views": 0, "visitors": set()})
        d["views"] += 1
        d["visitors"].add(vid)
        if len(_ANALYTICS["days"]) > 35:
            for old_k in sorted(_ANALYTICS["days"].keys())[:-35]:
                _ANALYTICS["days"].pop(old_k, None)

        h_blk = _ANALYTICS["hours"].setdefault(hr, {"views": 0, "visitors": set()})
        h_blk["views"] += 1
        h_blk["visitors"].add(vid)
        if len(_ANALYTICS["hours"]) > 72:
            for old_h in sorted(_ANALYTICS["hours"].keys())[:-72]:
                _ANALYTICS["hours"].pop(old_h, None)

        _ANALYTICS["devices"]["mobile" if is_mobile else "desktop"] += 1
        _ANALYTICS["referrers"][ref_host] = _ANALYTICS["referrers"].get(ref_host, 0) + 1
        if init_loc:
            _ANALYTICS["locations"][init_loc] = _ANALYTICS["locations"].get(init_loc, 0) + 1
        _ANALYTICS["recent_visits"].insert(0, visit_rec)
        _ANALYTICS["recent_visits"] = _ANALYTICS["recent_visits"][:100]

    if need_geo_lookup:
        def _bg_geo():
            loc = _resolve_ip_location(ip)
            if loc:
                with _ANALYTICS_LOCK:
                    visit_rec["location"] = loc
                    _ANALYTICS["locations"][loc] = _ANALYTICS["locations"].get(loc, 0) + 1
            _maybe_flush_analytics()
        threading.Thread(target=_bg_geo, daemon=True).start()
    else:
        _maybe_flush_analytics()


def _record_slip_scan(book, vision_ok):
    bk = str(book or "Other").strip() or "Other"
    with _ANALYTICS_LOCK:
        _ANALYTICS["scans_total"] += 1
        if vision_ok:
            _ANALYTICS["scans_vision_ok"] += 1
        _ANALYTICS["scans_by_book"][bk] = _ANALYTICS["scans_by_book"].get(bk, 0) + 1
    _maybe_flush_analytics()

threading.Thread(target=_load_persisted_analytics, daemon=True).start()

def _to_num(val):
    first_part = next(iter(str(val).split("/")), "")
    s = first_part.replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return 0.0

def _walk_pa(node, pa_by_tm, gp_by_tm):
    if not isinstance(node, dict):
        return
    for entry in node.get("standings", {}).get("entries", []):
        tm = entry.get("team", {})
        ab = tm.get("abbreviation", "")
        st_map = {s.get("name"): s.get("value", 0) for s in entry.get("stats", [])}
        gp = float(st_map.get("gamesPlayed") or (float(st_map.get("wins", 0)) + float(st_map.get("losses", 0))) or 1)
        pa = float(st_map.get("pointsAgainst") or 0)
        if ab:
            gp_by_tm[ab] = max(gp, 1.0)
            if pa > 0:
                pa_by_tm[ab] = pa / max(gp, 1.0)
    for ch in node.get("children", []):
        _walk_pa(ch, pa_by_tm, gp_by_tm)

def _load_team_candidates(args):
    sp, lg_u, t_info = args
    ros = get_roster(sp, t_info["id"])
    picks = []
    if lg_u == "NFL":
        for want_pos, limit in (("QB", 1), ("RB", 2), ("WR", 2), ("TE", 1)):
            cnt = 0
            for r in ros:
                if r.get("is_practice_squad") or r.get("roster_inj_abbr") in ("IR", "OUT", "SUS", "D"):
                    continue
                if r.get("pos") == want_pos and r.get("id"):
                    picks.append({**r, "team": t_info["abbr"], "bg": t_info["bg"], "logo": t_info["logo"]})
                    cnt += 1
                    if cnt >= limit:
                        break
    else:
        for r in ros:
            if r.get("is_practice_squad") or r.get("roster_inj_abbr") in ("IR", "OUT", "SUS", "D"):
                continue
            if r.get("id"):
                picks.append({**r, "team": t_info["abbr"], "bg": t_info["bg"], "logo": t_info["logo"]})
                if len(picks) >= 6:
                    break
    return picks
def _fetch_espn_proj(args):
    p, sp, lg_u, opp_abbr_map, opp_map, pa_by_tm, gp_by_tm, avg_pa = args
    pid = p.get("id", "")
    tm = p.get("team", "")
    pos = p.get("pos", "")
    opp_ab = opp_abbr_map.get(tm, "")
    def_mult = 1.0
    if opp_ab and opp_ab in pa_by_tm and avg_pa > 0:
        raw_m = pa_by_tm[opp_ab] / avg_pa
        def_mult = max(0.88, min(1.14, 1.0 + (raw_m - 1.0) * 0.6))

    ov = fetch_json(f"https://{WEB_HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/overview", 5)
    if not ov:
        return None
    gl = ov.get("gamelog", {})
    base_labels = [str(x).upper() for x in (gl.get("labels") or gl.get("names") or [])]

    if lg_u == "NBA":
        game_rows = []
        for st_type in gl.get("seasonTypes", []):
            for cat in st_type.get("categories", []):
                lbls = [str(x).upper() for x in (cat.get("labels") or cat.get("names") or base_labels)]
                for ev in cat.get("events", []):
                    if ev.get("stats"):
                        game_rows.append((lbls, ev["stats"]))
        recent = game_rows[:6]
        if recent:
            def nba_avg(col):
                nums = [_to_num(r[lbls.index(col)]) for lbls, r in recent if col in lbls and lbls.index(col) < len(r)]
                return (sum(nums) / len(nums)) if nums else 0.0
        else:
            st_blk = ov.get("statistics", {})
            s_lbls = [str(x).upper() for x in (st_blk.get("labels") or st_blk.get("names") or [])]
            splits = st_blk.get("splits", [])
            first_sp = next(iter(splits), {}) if isinstance(splits, list) else {}
            s_vals = first_sp.get("stats", []) if isinstance(first_sp, dict) else []
            def nba_avg(col):
                return _to_num(s_vals[s_lbls.index(col)]) if (col in s_lbls and s_lbls.index(col) < len(s_vals)) else 0.0
        pts = round(nba_avg("PTS") * def_mult, 1)
        reb = round(nba_avg("REB") * def_mult, 1)
        ast = round(nba_avg("AST") * def_mult, 1)
        tpm = round(nba_avg("3PM") * def_mult, 1)
        stl = round(nba_avg("STL") * def_mult, 1)
        blk = round(nba_avg("BLK") * def_mult, 1)
        if (pts + reb + ast) <= 0:
            return None
        stats = {"PTS": pts, "REB": reb, "AST": ast, "3PM": tpm, "STL": stl, "BLK": blk, "PRA": round(pts + reb + ast, 1)}
    else:
        pass_rows, rush_rows, rec_rows = [], [], []
        for st_type in gl.get("seasonTypes", []):
            for cat in st_type.get("categories", []):
                lbls = [str(x).upper() for x in (cat.get("labels") or cat.get("names") or base_labels)]
                cname = str(cat.get("name", "")).lower()
                evs = [ev["stats"] for ev in cat.get("events", []) if ev.get("stats")][:6]
                if not evs or not lbls:
                    continue
                if "pass" in cname or ("CMP" in lbls and "ATT" in lbls):
                    pass_rows.extend((lbls, r) for r in evs)
                elif "rush" in cname or ("CAR" in lbls and "REC" not in lbls):
                    rush_rows.extend((lbls, r) for r in evs)
                elif "receiv" in cname or "REC" in lbls:
                    rec_rows.extend((lbls, r) for r in evs)

        def grp_avg(rows_grp, col_names):
            for cn in col_names:
                nums = [_to_num(r[lbls.index(cn)]) for lbls, r in rows_grp if cn in lbls and lbls.index(cn) < len(r)]
                if nums:
                    return sum(nums) / len(nums)
            return 0.0

        py = round(grp_avg(pass_rows, ["YDS"]) * def_mult, 1) if pos == "QB" else 0.0
        ptd = round(grp_avg(pass_rows, ["TD"]) * def_mult, 1) if pos == "QB" else 0.0
        ry = round(grp_avg(rush_rows, ["RUSH YDS", "YDS"]) * def_mult, 1) if pos in ("QB", "RB") else 0.0
        rtd = round(grp_avg(rush_rows, ["RUSH TD", "TD"]) * def_mult, 1) if pos in ("QB", "RB") else 0.0
        rec = round(grp_avg(rec_rows, ["REC"]) * def_mult, 1) if pos in ("RB", "WR", "TE") else 0.0
        recy = round(grp_avg(rec_rows, ["REC YDS", "YDS"]) * def_mult, 1) if pos in ("RB", "WR", "TE") else 0.0
        rectd = round(grp_avg(rec_rows, ["REC TD", "TD"]) * def_mult, 1) if pos in ("RB", "WR", "TE") else 0.0

        if (py + ry + recy + rec) <= 0:
            st_blk = ov.get("statistics", {})
            s_lbls = [str(x).upper() for x in (st_blk.get("labels") or st_blk.get("names") or [])]
            splits = st_blk.get("splits", [])
            first_sp = next(iter(splits), {}) if isinstance(splits, list) else {}
            s_vals = first_sp.get("stats", []) if isinstance(first_sp, dict) else []
            tm_gp = gp_by_tm.get(tm, 10.0)
            if "GP" in s_lbls and s_lbls.index("GP") < len(s_vals):
                gp_cand = _to_num(s_vals[s_lbls.index("GP")])
                if gp_cand > 0:
                    tm_gp = gp_cand
            def season_pg(col_names):
                for cn in col_names:
                    if cn in s_lbls and s_lbls.index(cn) < len(s_vals):
                        return _to_num(s_vals[s_lbls.index(cn)]) / tm_gp
                return 0.0
            if pos == "QB":
                py = round(season_pg(["YDS"]) * def_mult, 1)
                ptd = round(season_pg(["TD"]) * def_mult, 1)
            elif pos == "RB":
                ry = round(season_pg(["YDS"]) * def_mult, 1)
                rtd = round(season_pg(["TD"]) * def_mult, 1)
            else:
                rec = round(season_pg(["REC"]) * def_mult, 1)
                recy = round(season_pg(["YDS"]) * def_mult, 1)
                rectd = round(season_pg(["TD"]) * def_mult, 1)

        if (py + ry + recy + rec) <= 0:
            return None
        stats = {
            "PASS YDS": py, "PASS TD": ptd, "RUSH YDS": ry, "RUSH TD": rtd,
            "REC": rec, "REC YDS": recy, "REC TD": rectd, "SCRIM YDS": round(ry + recy, 1)
        }

    return {
        "id": pid,
        "name": p.get("name", ""),
        "team": tm,
        "pos": pos,
        "opp": opp_map.get(tm, "Next Game"),
        "bg": p.get("bg", "#1e293b"),
        "logo": p.get("logo", ""),
        "stats": stats
    }
@app.route("/api/projections/<lg>")
def api_projections(lg):
    lg_u = lg.upper()
    if lg_u not in ("NFL", "NBA"):
        return jsonify({"error": "Invalid league"}), 400
    try:
        ck = f"proj_v7:{lg_u}"
        now = time.time()
        if ck in _PROJ_CACHE and (now - _PROJ_CACHE[ck]["ts"]) < 900:
            return jsonify(_PROJ_CACHE[ck]["data"])

        sp = "football/nfl" if lg_u == "NFL" else "basketball/nba"
        payload = get_live_payload(fast=False)
        games = payload.get("games", {}).get(lg_u, [])

        opp_map = {}
        opp_abbr_map = {}
        for g in games:
            aw, hm = g.get("away", ""), g.get("home", "")
            st = g.get("status", "")
            if aw and hm:
                opp_map[aw] = f"@ {hm} ({st})"
                opp_map[hm] = f"vs {aw} ({st})"
                opp_abbr_map[aw] = hm
                opp_abbr_map[hm] = aw

        tms_json = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sp}/teams?limit=40", 6)
        team_objs = []
        for s_item in tms_json.get("sports", []):
            for l_item in s_item.get("leagues", []):
                for t_wrap in l_item.get("teams", []):
                    t = t_wrap.get("team", {})
                    if t.get("id") and t.get("abbreviation"):
                        team_objs.append({
                            "id": str(t["id"]),
                            "abbr": t["abbreviation"],
                            "bg": clean_hex(t.get("color"), "#1e293b"),
                            "logo": next((x.get("href", "") for x in t.get("logos", [])), "")
                        })

        st_data = fetch_json(f"https://{HOST}/apis/v2/sports/{sp}/standings", 6)
        pa_by_tm = {}
        gp_by_tm = {}
        _walk_pa(st_data, pa_by_tm, gp_by_tm)
        avg_pa = (sum(pa_by_tm.values()) / len(pa_by_tm)) if pa_by_tm else 1.0

        with ThreadPoolExecutor(max_workers=16) as pool:
            nested = list(pool.map(_load_team_candidates, [(sp, lg_u, t) for t in team_objs]))
        candidates = [item for sub in nested for item in sub]

        task_args = [(p, sp, lg_u, opp_abbr_map, opp_map, pa_by_tm, gp_by_tm, avg_pa) for p in candidates]
        with ThreadPoolExecutor(max_workers=24) as pool:
            out = [r for r in pool.map(_fetch_espn_proj, task_args) if r is not None]

        res_obj = {"league": lg_u, "players": out}
        _PROJ_CACHE[ck] = {"ts": now, "data": res_obj}
        return jsonify(res_obj)
    except Exception as exc:
        return jsonify({"league": lg_u, "players": [], "err": str(exc)}), 200

def get_roster(sport_path, tid):
    key = f"{sport_path}:{tid}"
    now = time.time()
    cached = _ROSTER_CACHE.get(key)
    if isinstance(cached, dict) and (now - cached.get("ts", 0)) < 1800 and cached.get("items"):
        return cached["items"]
    data = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/teams/{tid}/roster", timeout=5)
    out = list()
    for grp in data.get("athletes", list()):
        if isinstance(grp, dict) and "items" in grp:
            grp_pos = str(grp.get("position") or "").strip()
            items = grp.get("items", list())
        else:
            grp_pos = "active"
            items = [grp]
        grp_l = grp_pos.lower()
        is_ps = "practice" in grp_l
        is_grp_ir = ("injured" in grp_l or "reserve" in grp_l or "pup" in grp_l or "nfi" in grp_l)
        is_grp_sus = ("suspend" in grp_l)
        for a in items:
            if not (isinstance(a, dict) and a.get("displayName")):
                continue
            inj_arr = a.get("injuries") or []
            first_inj = inj_arr[0] if (isinstance(inj_arr, list) and inj_arr and isinstance(inj_arr[0], dict)) else (inj_arr if isinstance(inj_arr, dict) else {})
            raw_inj_st = str(first_inj.get("status") or "").strip()
            st_obj = a.get("status") or {}
            st_type = str(st_obj.get("type") or "").strip().lower()
            st_name = str(st_obj.get("name") or "").strip()
            inj_status = ""
            if raw_inj_st and raw_inj_st.lower() != "active":
                inj_status = raw_inj_st
            elif is_grp_ir:
                inj_status = "Injured Reserve"
            elif is_grp_sus:
                inj_status = "Suspended"
            elif st_type and st_type not in ("active", "day-to-day"):
                inj_status = st_name or st_type
            elif st_type == "day-to-day" and is_grp_ir:
                inj_status = "Injured Reserve"
            inj_abbr, inj_rank = ("", 9)
            if inj_status:
                inj_abbr, inj_rank = _injury_abbr_and_rank(inj_status)
            inj_det = first_inj.get("details") or {}
            inj_type = str(inj_det.get("type") or inj_det.get("location") or inj_det.get("detail") or "").strip()
            inj_date = str(first_inj.get("date") or "")[:10]
            out.append({
                "id": str(a.get("id", "")),
                "name": a["displayName"],
                "pos": a.get("position", {}).get("abbreviation", ""),
                "roster_group": grp_pos,
                "is_practice_squad": is_ps,
                "roster_inj": inj_status,
                "roster_inj_abbr": inj_abbr,
                "roster_inj_rank": inj_rank,
                "roster_inj_type": inj_type,
                "roster_inj_date": inj_date,
            })
    if out:
        _ROSTER_CACHE[key] = {"ts": now, "items": out}
    return out


def _get_depth_ranks(sport_path, team_abbr):
    ab_l = str(team_abbr or "").strip().lower()
    if not ab_l:
        return {}
    ck = f"{sport_path}:{ab_l}"
    now = time.time()
    cached = _DEPTH_CACHE.get(ck)
    if cached and (now - cached["ts"]) < 3600:
        return cached["ranks"]
    ranks = {}
    try:
        dc = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/teams/{ab_l}/depthcharts", timeout=4)
        charts = dc.get("depthchart") or []
        if not charts:
            _DEPTH_CACHE[ck] = {"ts": now, "ranks": ranks}
            return ranks
        if "nfl" in sport_path:
            target = next((c for c in charts if any(k in str(c.get("name", "")).lower() for k in ("offense", "wr", "base"))), charts[0])
        else:
            target = charts[0]
        positions = target.get("positions") or {}
        for slot_key, slot_obj in positions.items():
            aths = (slot_obj or {}).get("athletes") or []
            for idx, ath in enumerate(aths[:4]):
                pid = str(ath.get("id") or "").strip()
                nm_l = str(ath.get("displayName") or "").strip().lower()
                if pid:
                    ranks[f"id:{pid}"] = min(ranks.get(f"id:{pid}", 99), idx)
                if nm_l:
                    ranks[f"nm:{nm_l}"] = min(ranks.get(f"nm:{nm_l}", 99), idx)
    except Exception:
        pass
    _DEPTH_CACHE[ck] = {"ts": now, "ranks": ranks}
    return ranks
    
@app.before_request
def upgrade_to_https():
    if request.headers.get("X-Forwarded-Proto") == "http":
        return redirect(f"https://{request.host}{request.full_path.rstrip('?')}", code=301)

@app.after_request
def optimize_response(resp):
    if request.path.startswith("/static/"):
        resp.headers.setdefault("Cache-Control", "public, max-age=604800, immutable")
        return resp
    if (
        resp.status_code == 200
        and not resp.direct_passthrough
        and "gzip" in request.headers.get("Accept-Encoding", "").lower()
        and "Content-Encoding" not in resp.headers
        and any(ct in (resp.content_type or "") for ct in ("application/json", "text/html", "text/css", "javascript"))
    ):
        raw = resp.get_data()
        if len(raw) >= 1024:
            resp.set_data(gzip.compress(raw, compresslevel=5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Content-Length"] = str(len(resp.get_data()))
            vary = resp.headers.get("Vary", "")
            if "Accept-Encoding" not in vary:
                resp.headers["Vary"] = (f"{vary}, Accept-Encoding" if vary else "Accept-Encoding")
    return resp

def fetch_json(url, timeout=6):
    urls = [url]
    if WEB_HOST in url:
        urls.append(url.replace(WEB_HOST, ALT_HOST, 1))
    elif ALT_HOST in url:
        urls.append(url.replace(ALT_HOST, WEB_HOST, 1))
    for u in urls:
        try:
            r = _ESPN_SESSION.get(u, timeout=timeout)
            if r.ok:
                data = r.json()
                if isinstance(data, dict) and data:
                    return data
        except Exception:
            continue
    return {}

def clean_hex(val, fallback):
    s = str(val or "").strip().lstrip("#")
    return f"#{s}" if len(s) == 6 else fallback

_US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "DC": "District of Columbia"
}

_GEO_CACHE = {
    ("orchard park", "NY"): (42.7738, -78.7870), ("buffalo", "NY"): (42.7738, -78.7870),
    ("foxborough", "MA"): (42.0909, -71.2643), ("miami gardens", "FL"): (25.9580, -80.2389),
    ("east rutherford", "NJ"): (40.8135, -74.0745), ("baltimore", "MD"): (39.2780, -76.6227),
    ("cincinnati", "OH"): (39.0955, -84.5161), ("cleveland", "OH"): (41.5061, -81.6995),
    ("pittsburgh", "PA"): (40.4468, -80.0158), ("jacksonville", "FL"): (30.3239, -81.6373),
    ("nashville", "TN"): (36.1665, -86.7713), ("denver", "CO"): (39.7439, -105.0201),
    ("kansas city", "MO"): (39.0489, -94.4839), ("philadelphia", "PA"): (39.9008, -75.1675),
    ("landover", "MD"): (38.9076, -76.8645), ("chicago", "IL"): (41.8623, -87.6167),
    ("green bay", "WI"): (44.5013, -88.0622), ("charlotte", "NC"): (35.2258, -80.8528),
    ("tampa", "FL"): (27.9759, -82.5033), ("santa clara", "CA"): (37.4033, -121.9694),
    ("seattle", "WA"): (47.5952, -122.3316), ("glendale", "AZ"): (33.5276, -112.2626),
    ("inglewood", "CA"): (33.9535, -118.3392), ("arlington", "TX"): (32.7473, -97.0945),
    ("atlanta", "GA"): (33.7554, -84.4008), ("detroit", "MI"): (42.3400, -83.0456),
    ("houston", "TX"): (29.6847, -95.4107), ("indianapolis", "IN"): (39.7601, -86.1639),
    ("las vegas", "NV"): (36.0909, -115.1833), ("minneapolis", "MN"): (44.9736, -93.2575),
    ("new orleans", "LA"): (29.9511, -90.0812), ("london", ""): (51.5560, -0.2796),
    ("munich", ""): (48.2188, 11.6247), ("berlin", ""): (52.5147, 13.2395),
    ("madrid", ""): (40.4530, -3.6883), ("dublin", ""): (53.3607, -6.2512)
}
_WX_CACHE = {}
_WX_WARM_LOCK = threading.Lock()
_WX_WARMING = False

def _wmo_info(code):
    c = int(code or 0)
    if c in (0, 1): return ("☀️", "Clear", False)
    if c == 2: return ("⛅", "Partly Cloudy", False)
    if c == 3: return ("☁️", "Cloudy", False)
    if c in (45, 48): return ("🌫️", "Fog", False)
    if c in (51, 53, 55, 56, 57): return ("🌦️", "Drizzle", True)
    if c in (61, 63, 65, 66, 67, 80, 81, 82): return ("🌧️", "Rain", True)
    if c in (71, 73, 75, 77, 85, 86): return ("❄️", "Snow", True)
    if c in (95, 96, 99): return ("⛈️", "Storm", True)
    return ("🌤️", "", False)

def _espn_wx_icon(desc):
    s = str(desc or "").lower()
    if "snow" in s or "flurr" in s or "sleet" in s: return ("❄️", True)
    if "thunder" in s or "storm" in s: return ("⛈️", True)
    if "rain" in s or "shower" in s or "drizzle" in s: return ("🌧️", True)
    if "fog" in s or "mist" in s: return ("🌫️", False)
    if "partly" in s or "mostly sunny" in s: return ("⛅", False)
    if "cloud" in s or "overcast" in s: return ("☁️", False)
    return ("☀️", False)

def _kickoff_hour_utc(iso_str):
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:00")
    except Exception:
        return ""

def _geocode_city(city, state):
    c_key = (str(city or "").strip().lower(), str(state or "").strip().upper())
    if not c_key[0]:
        return None
    if c_key in _GEO_CACHE:
        return _GEO_CACHE[c_key]
    try:
        r = _ESPN_SESSION.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 8, "language": "en", "format": "json"},
            timeout=5
        ).json()
        results = r.get("results") or []
        st_full = _US_STATES.get(c_key[1], "").lower()
        chosen = None
        if st_full:
            chosen = next((x for x in results if x.get("country_code") == "US" and str(x.get("admin1") or "").lower() == st_full), None)
        if not chosen and c_key[1]:
            chosen = next((x for x in results if x.get("country_code") == "US"), None)
        if not chosen and results:
            chosen = results[0]
        if chosen and chosen.get("latitude") is not None and chosen.get("longitude") is not None:
            coords = (round(float(chosen["latitude"]), 3), round(float(chosen["longitude"]), 3))
            _GEO_CACHE[c_key] = coords
            return coords
    except Exception:
        pass
    _GEO_CACHE[c_key] = None
    return None

def _fetch_open_meteo_batch(jobs):
    """jobs: list of (city, state, hr_utc). Populates _WX_CACHE."""
    if not jobs:
        return False
    now = time.time()
    need_geo = []
    for city, state, _ in jobs:
        ck = (city.strip().lower(), state.strip().upper())
        if ck[0] and ck not in _GEO_CACHE:
            need_geo.append((city, state))
    if need_geo:
        uniq_geo = list({(c.strip().lower(), s.strip().upper()): (c, s) for c, s in need_geo}.values())
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda cs: _geocode_city(cs[0], cs[1]), uniq_geo))

    # Deduplicate by (lat, lon, hr_utc)
    to_fetch = {}
    for city, state, hr_utc in jobs:
        if not hr_utc:
            continue
        ck = (city.strip().lower(), state.strip().upper())
        coords = _GEO_CACHE.get(ck)
        if not coords:
            continue
        wx_key = (ck[0], ck[1], hr_utc)
        cached = _WX_CACHE.get(wx_key)
        if cached and (now - cached["ts"]) < 1800:
            continue
        to_fetch[wx_key] = (coords[0], coords[1], hr_utc)

    if not to_fetch:
        return False

    items = list(to_fetch.items())
    updated = False
    for i in range(0, len(items), 25):
        chunk = items[i:i + 25]
        lats = ",".join(str(v[0]) for _, v in chunk)
        lons = ",".join(str(v[1]) for _, v in chunk)
        try:
            resp = _ESPN_SESSION.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lats,
                    "longitude": lons,
                    "hourly": "temperature_2m,precipitation_probability,weather_code,wind_speed_10m",
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "timezone": "UTC",
                    "past_days": 1,
                    "forecast_days": 8
                },
                timeout=6
            ).json()
            res_list = resp if isinstance(resp, list) else ([resp] if isinstance(resp, dict) and resp.get("hourly") else [])
            for (wx_key, (_, _, hr_utc)), obj in zip(chunk, res_list):
                hr = (obj or {}).get("hourly") or {}
                times = hr.get("time") or []
                if hr_utc not in times:
                    continue
                idx = times.index(hr_utc)
                t_arr = hr.get("temperature_2m") or []
                w_arr = hr.get("wind_speed_10m") or []
                p_arr = hr.get("precipitation_probability") or []
                c_arr = hr.get("weather_code") or []
                temp = round(float(t_arr[idx])) if idx < len(t_arr) and t_arr[idx] is not None else None
                wind = round(float(w_arr[idx])) if idx < len(w_arr) and w_arr[idx] is not None else None
                precip = round(float(p_arr[idx])) if idx < len(p_arr) and p_arr[idx] is not None else 0
                wcode = c_arr[idx] if idx < len(c_arr) and c_arr[idx] is not None else 0
                if temp is None:
                    continue
                icon, desc, code_alert = _wmo_info(wcode)
                is_alert = bool(code_alert or (wind is not None and wind >= 15) or precip >= 40 or temp <= 32)
                parts = [f"{temp}°F"]
                if wind is not None:
                    parts.append(f"{wind} mph")
                if precip >= 20:
                    parts.append(f"{precip}%")
                _WX_CACHE[wx_key] = {
                    "ts": now,
                    "data": {
                        "indoor": False,
                        "icon": icon,
                        "text": " · ".join(parts),
                        "desc": desc,
                        "alert": is_alert
                    }
                }
                updated = True
        except Exception:
            continue
    return updated

def _trigger_weather_warm(jobs):
    global _WX_WARMING
    if not jobs:
        return
    with _WX_WARM_LOCK:
        if _WX_WARMING:
            return
        _WX_WARMING = True
    def _runner():
        global _WX_WARMING
        try:
            if _fetch_open_meteo_batch(jobs):
                _CACHE["ts"] = 0
        finally:
            with _WX_WARM_LOCK:
                _WX_WARMING = False
    threading.Thread(target=_runner, daemon=True).start()

_CFB_CONFS = {
    "1": "ACC",
    "4": "Big 12",
    "5": "Big Ten",
    "8": "SEC",
    "9": "Pac-12",
    "12": "Conference USA",
    "15": "MAC",
    "17": "Mountain West",
    "18": "Independents",
    "37": "Sun Belt",
    "151": "American"
}

def _extract_rank(comp_obj):
    try:
        r = int((comp_obj.get("curatedRank") or {}).get("current") or 0)
        return r if 1 <= r <= 25 else 0
    except Exception:
        return 0

_NBA_B2B_CACHE = {"date": "", "ts": 0.0, "teams": set()}
_BOX_CACHE = {}
_NBA_PREV_FINAL_CACHE = {"date": "", "ts": 0.0, "all_final": False, "games": [], "players": []}


def _nba_slate_date_et():
    # Keep last night's West Coast NBA slate active until 5:00 AM ET (2:00 AM PT)
    return datetime.now(timezone.utc) - timedelta(hours=10)


def _extract_box_pmap(box, lg_code):
    pmap = {}
    for tg in box.get("boxscore", {}).get("players", list()):
        ab = tg.get("team", {}).get("abbreviation", "")
        for cat in tg.get("statistics", list()):
            cname = cat.get("name", "").lower()
            im = {str(x).upper(): i for i, x in enumerate(cat.get("labels", list()))}
            for ath in cat.get("athletes", list()):
                a = ath.get("athlete", {})
                nm = a.get("displayName", "")
                if not nm:
                    continue
                rec = pmap.setdefault((ab, nm), {"id": str(a.get("id", "")), "pos": a.get("position", {}).get("abbreviation", ""), "stats": {}})
                st = ath.get("stats", list())
                gv = lambda k: float(st[im[k]]) if (k in im and im[k] < len(st) and str(st[im[k]]).replace(".", "", 1).isdigit()) else 0.0
                if lg_code == "nfl":
                    if cname == "passing":
                        ca = str(st[im["C/ATT"]]).split("/") if ("C/ATT" in im and im["C/ATT"] < len(st)) else ["0", "0"]
                        comp_v = float(ca[0]) if len(ca) > 0 and ca[0].replace(".", "", 1).isdigit() else 0.0
                        att_v = float(ca[1]) if len(ca) > 1 and ca[1].replace(".", "", 1).isdigit() else 0.0
                        rec["stats"]["COMP"] = comp_v
                        rec["stats"]["PASS COMP"] = comp_v
                        rec["stats"]["PASS ATT"] = att_v
                        rec["stats"]["PASS YDS"] = gv("YDS")
                        rec["stats"]["PASS TD"] = gv("TD")
                    elif cname == "rushing":
                        rec["stats"]["CAR"] = gv("CAR")
                        rec["stats"]["RUSH YDS"] = gv("YDS")
                        rec["stats"]["RUSH TD"] = gv("TD")
                    elif cname == "receiving":
                        rec["stats"]["REC"] = gv("REC")
                        rec["stats"]["TGTS"] = gv("TGTS")
                        rec["stats"]["REC YDS"] = gv("YDS")
                        rec["stats"]["REC TD"] = gv("TD")
                else:
                    pts, reb, ast = gv("PTS"), gv("REB"), gv("AST")
                    stl, blk, to_v, pf_v = gv("STL"), gv("BLK"), gv("TO"), gv("PF")
                    raw_min = str(st[im["MIN"]]) if ("MIN" in im and im["MIN"] < len(st)) else ""
                    m_num = raw_min.split(":")[0] if ":" in raw_min else raw_min
                    min_v = float(m_num) if m_num.replace(".", "", 1).isdigit() else 0.0
                    fg_raw = str(st[im["FG"]]) if ("FG" in im and im["FG"] < len(st)) else ""
                    p3_raw = str(st[im["3PT"]]) if ("3PT" in im and im["3PT"] < len(st)) else ""
                    p3 = p3_raw.split("-") if p3_raw else ["0"]
                    p3m = float(p3[0]) if p3 and p3[0].replace(".", "", 1).isdigit() else 0.0
                    dbl_cats = sum(1 for v in (pts, reb, ast, stl, blk) if v >= 10)
                    fpts = round(pts + 1.2 * reb + 1.5 * ast + 3.0 * stl + 3.0 * blk - to_v, 1)
                    rec["stats"].update({
                        "MIN": min_v, "PF": pf_v,
                        "PTS": pts, "REB": reb, "AST": ast, "3PM": p3m,
                        "STL": stl, "BLK": blk, "STL+BLK": stl + blk, "TO": to_v,
                        "PRA": pts + reb + ast, "PR": pts + reb, "PA": pts + ast, "RA": reb + ast,
                        "FANTASY": fpts,
                        "DD": 1.0 if dbl_cats >= 2 else 0.0,
                        "TD3": 1.0 if dbl_cats >= 3 else 0.0,
                    })
                    rec["min"] = int(round(min_v))
                    rec["pf"] = int(round(pf_v))
                    rec["fg"] = fg_raw.replace("-", "/") if "-" in fg_raw else ""
                    rec["tp"] = p3_raw.replace("-", "/") if "-" in p3_raw else ""
                    rec["dnp"] = bool(ath.get("didNotPlay"))
                    rec["starter"] = bool(ath.get("starter"))
    return pmap


def _merge_box_pmap(eid, pmap):
    now_ts = time.time()
    cached = _BOX_CACHE.get(eid)
    has_any_nonzero = lambda m: any(any((v or 0) != 0 for v in (d.get("stats") or {}).values()) for d in m.values())
    if not pmap or (cached and not has_any_nonzero(pmap) and has_any_nonzero(cached["pmap"])):
        return cached["pmap"] if cached else pmap
    if cached and cached.get("pmap"):
        merged = dict(pmap)
        for k, prev_d in cached["pmap"].items():
            cur_d = merged.get(k)
            prev_nz = any((v or 0) != 0 for v in (prev_d.get("stats") or {}).values())
            if cur_d is None:
                if prev_nz:
                    merged[k] = prev_d
            else:
                cur_nz = any((v or 0) != 0 for v in (cur_d.get("stats") or {}).values())
                if prev_nz and not cur_nz:
                    merged[k] = prev_d
        pmap = merged
    _BOX_CACHE[eid] = {"ts": now_ts, "pmap": pmap}
    if len(_BOX_CACHE) > 250:
        cutoff = now_ts - 36 * 3600
        for old_k in [k for k, v in list(_BOX_CACHE.items()) if v["ts"] < cutoff]:
            _BOX_CACHE.pop(old_k, None)
    return pmap


def _get_nba_b2b_teams():
    # NBA schedules align with US Eastern date; check yesterday's scoreboard (cached 2h)
    yday_str = (_nba_slate_date_et() - timedelta(days=1)).strftime("%Y%m%d")
    now_ts = time.time()
    if _NBA_B2B_CACHE["date"] == yday_str and (now_ts - _NBA_B2B_CACHE["ts"]) < 7200:
        return _NBA_B2B_CACHE["teams"]
    teams = set()
    try:
        sb = fetch_json(f"https://{HOST}/apis/site/v2/sports/basketball/nba/scoreboard?dates={yday_str}", timeout=5)
        for ev in sb.get("events", list()):
            for comp in ev.get("competitions", list()):
                for c in comp.get("competitors", list()):
                    ab = (c.get("team", {}) or {}).get("abbreviation", "")
                    if ab:
                        teams.add(ab)
    except Exception:
        pass
    _NBA_B2B_CACHE["date"] = yday_str
    _NBA_B2B_CACHE["ts"] = now_ts
    _NBA_B2B_CACHE["teams"] = teams
    return teams


def _get_nba_prev_final():
    # Keep yesterday's final NBA box scores cached all day so unsettled cards from last night still grade accurately
    yday_str = (_nba_slate_date_et() - timedelta(days=1)).strftime("%Y%m%d")
    now_ts = time.time()
    ttl = 43200 if _NBA_PREV_FINAL_CACHE["all_final"] else 600
    if _NBA_PREV_FINAL_CACHE["date"] == yday_str and (now_ts - _NBA_PREV_FINAL_CACHE["ts"]) < ttl:
        return {"date": yday_str, "games": _NBA_PREV_FINAL_CACHE["games"], "players": _NBA_PREV_FINAL_CACHE["players"]}
    prev_games, prev_players = [], []
    all_final = True
    try:
        sb = fetch_json(f"https://{HOST}/apis/site/v2/sports/basketball/nba/scoreboard?dates={yday_str}", timeout=6)
        box_jobs = []
        for ev in sb.get("events", list()):
            eid = str(ev.get("id", ""))
            comp = next(iter(ev.get("competitions", list())), {})
            comps = comp.get("competitors", list())
            if len(comps) < 2 or not eid:
                continue
            home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
            away = next((c for c in comps if c.get("homeAway") != "home"), comps[-1])
            st_obj = ev.get("status", {}).get("type", {})
            state = st_obj.get("state", "pre")
            if state != "post":
                all_final = False
            status = "Final" if state == "post" else st_obj.get("shortDetail", "Scheduled")
            a_tm, h_tm = away.get("team", {}), home.get("team", {})
            a_ab = a_tm.get("abbreviation") or a_tm.get("shortDisplayName", "")
            h_ab = h_tm.get("abbreviation") or h_tm.get("shortDisplayName", "")
            bg0 = clean_hex(a_tm.get("color"), "#1e293b")
            bg1 = clean_hex(h_tm.get("color"), "#0f172a")
            lg0 = a_tm.get("logo") or next((x.get("href", "") for x in a_tm.get("logos", list())), "")
            lg1 = h_tm.get("logo") or next((x.get("href", "") for x in h_tm.get("logos", list())), "")
            prev_games.append({
                "id": eid, "league": "NBA", "state": state, "status": status, "date": str(ev.get("date", "")),
                "away": a_ab, "away_full": a_tm.get("displayName", a_ab), "ascore": str(away.get("score", "0")),
                "home": h_ab, "home_full": h_tm.get("displayName", h_ab), "hscore": str(home.get("score", "0")),
                "bg0": bg0, "lg0": lg0, "bg1": bg1, "lg1": lg1
            })
            if state != "pre":
                t_meta = {
                    a_ab: {"bg": bg0, "logo": lg0},
                    h_ab: {"bg": bg1, "logo": lg1},
                }
                box_jobs.append({"eid": eid, "meta": t_meta, "status": status, "state": state})
        if box_jobs:
            def _fetch_prev_box(j):
                cached = _BOX_CACHE.get(j["eid"])
                if cached and j["state"] == "post":
                    pm = cached["pmap"]
                else:
                    bx = fetch_json(f"https://{HOST}/apis/site/v2/sports/basketball/nba/summary?event={j['eid']}", timeout=6)
                    pm = _merge_box_pmap(j["eid"], _extract_box_pmap(bx, "nba"))
                return j, pm
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(_fetch_prev_box, box_jobs))
            seen_prev = set()
            for j, pmap in results:
                for (ab, nm), d in pmap.items():
                    if (ab, nm) in seen_prev:
                        continue
                    seen_prev.add((ab, nm))
                    m = j["meta"].get(ab, {"bg": "#1e293b", "logo": ""})
                    prev_players.append({
                        "id": d.get("id", ""), "name": nm, "team": ab, "pos": d.get("pos", ""),
                        "league": "NBA", "status": j["status"], "state": j["state"],
                        "bg": m["bg"], "logo": m["logo"], "stats": d.get("stats", {}),
                        "min": d.get("min", 0), "pf": d.get("pf", 0),
                        "fg": d.get("fg", ""), "tp": d.get("tp", ""),
                        "dnp": d.get("dnp", False), "starter": d.get("starter", False),
                    })
    except Exception:
        all_final = False
    if prev_games or not _NBA_PREV_FINAL_CACHE["games"]:
        _NBA_PREV_FINAL_CACHE.update({
            "date": yday_str, "ts": now_ts, "all_final": bool(all_final and prev_games),
            "games": prev_games, "players": prev_players
        })
    return {"date": yday_str, "games": _NBA_PREV_FINAL_CACHE["games"], "players": _NBA_PREV_FINAL_CACHE["players"]}


def parse_scoreboard(sport_path, lg_code, fast=False):
    sb_url = f"https://{HOST}/apis/site/v2/sports/{sport_path}/scoreboard"
    if lg_code == "cfb":
        sb_url += "?groups=80&limit=200"
    sb = fetch_json(sb_url, timeout=6)
    b2b_teams = _get_nba_b2b_teams() if lg_code == "nba" else set()
    events = list(sb.get("events", list()))
    if lg_code == "nba":
        slate_day_et = _nba_slate_date_et().strftime("%Y%m%d")
        sb_day = str((sb.get("day") or {}).get("date") or "").replace("-", "")
        if not events or (sb_day and sb_day < slate_day_et and all(ev.get("status", {}).get("type", {}).get("state") == "post" for ev in events)):
            sb_today = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/scoreboard?dates={slate_day_et}", timeout=6)
            today_evs = list(sb_today.get("events", list()))
            if today_evs:
                events = today_evs
    if lg_code == "nfl" and events and all(
        ev.get("status", {}).get("type", {}).get("state") == "post" for ev in events
    ):
        wk = sb.get("week", {}).get("number")
        st_type = sb.get("season", {}).get("type")
        if wk and st_type:
            nxt = fetch_json(
                f"https://{HOST}/apis/site/v2/sports/{sport_path}/scoreboard?week={int(wk) + 1}&seasontype={st_type}",
                timeout=6,
            )
            events.extend(nxt.get("events", list()))
    games, players = list(), list()
    seen_p = set()
    box_tasks, roster_tasks = list(), list()
    wx_missing_jobs = list()
    for ev in events:
        eid = ev.get("id", "")
        comp = next(iter(ev.get("competitions", list())), {})
        comps = comp.get("competitors", list())
        if len(comps) < 2:
            continue
        first_c = next(iter(comps), {})
        last_c = next(reversed(comps), {})
        home = next((c for c in comps if c.get("homeAway") == "home"), first_c)
        away = next((c for c in comps if c.get("homeAway") != "home"), last_c)
        st_obj = ev.get("status", {}).get("type", {})
        state = st_obj.get("state", "pre")
        status = "Final" if state == "post" else st_obj.get("shortDetail", "Scheduled")
        a_tm, h_tm = away.get("team", {}), home.get("team", {})
        a_name = a_tm.get("abbreviation") or a_tm.get("shortDisplayName", "") if lg_code != "cfb" else a_tm.get("shortDisplayName", a_tm.get("displayName", ""))
        h_name = h_tm.get("abbreviation") or h_tm.get("shortDisplayName", "") if lg_code != "cfb" else h_tm.get("shortDisplayName", h_tm.get("displayName", ""))
        a_full = a_tm.get("displayName", a_name)
        h_full = h_tm.get("displayName", h_name)
        a_rec = next((r.get("summary", "") for r in away.get("records", list()) if r.get("type") == "total"), "")
        h_rec = next((r.get("summary", "") for r in home.get("records", list()) if r.get("type") == "total"), "")
        bcasts = [n for b in comp.get("broadcasts", list()) for n in b.get("names", list()) if n]
        tv = next(iter(bcasts), "")
        odds_obj = next(iter(comp.get("odds", list())), {})
        odds_txt = str(odds_obj.get("details", "") or "")
        ou = odds_obj.get("overUnder", "")
        if ou:
            odds_txt = f"{odds_txt} | O/U {ou}".strip(" |")
        poss_id = str(comp.get("situation", {}).get("possession", ""))
        bg0 = clean_hex(a_tm.get("color"), "#1e293b")
        bg1 = clean_hex(h_tm.get("color"), "#0f172a")
        lg0 = a_tm.get("logo") or next((x.get("href", "") for x in a_tm.get("logos", list())), "")
        lg1 = h_tm.get("logo") or next((x.get("href", "") for x in h_tm.get("logos", list())), "")
        sort_rank = 0 if state == "in" else (1 if state == "pre" else 2)
        a_rank = _extract_rank(away) if lg_code == "cfb" else 0
        h_rank = _extract_rank(home) if lg_code == "cfb" else 0
        top_rank = min([r for r in (a_rank, h_rank) if r > 0], default=99)
        confs = []
        if lg_code == "cfb":
            c_set = set()
            for tm_x in (a_tm, h_tm):
                cid = str(tm_x.get("conferenceId") or "").strip()
                if cid in _CFB_CONFS:
                    c_set.add(_CFB_CONFS[cid])
            grp_obj = comp.get("groups") or {}
            g_id = str(grp_obj.get("id") or "").strip()
            if g_id in _CFB_CONFS:
                c_set.add(_CFB_CONFS[g_id])
            elif grp_obj.get("shortName"):
                sn = str(grp_obj.get("shortName")).strip()
                if sn and sn.upper() not in ("FBS", "TOP 25"):
                    c_set.add(sn)
            confs = sorted(c_set)

        wx_obj = None
        wx_job_key = None
        if lg_code in ("nfl", "cfb"):
            venue = comp.get("venue") or {}
            v_name = str(venue.get("fullName") or "")
            is_indoor = bool(venue.get("indoor")) or ("dome" in v_name.lower())
            if is_indoor:
                wx_obj = {"indoor": True, "icon": "🏟️", "text": "Dome", "desc": v_name or "Indoor Stadium", "alert": False}
            else:
                addr = venue.get("address") or {}
                city = str(addr.get("city") or "").strip()
                st_ab = str(addr.get("state") or "").strip().upper()
                hr_utc = _kickoff_hour_utc(ev.get("date", ""))
                if city and hr_utc:
                    wx_job_key = (city.lower(), st_ab, hr_utc)
                    cached_wx = _WX_CACHE.get(wx_job_key)
                    if cached_wx and (time.time() - cached_wx["ts"]) < 1800:
                        wx_obj = cached_wx["data"]
                    else:
                        wx_missing_jobs.append((city, st_ab, hr_utc))
                if not wx_obj:
                    ewx = ev.get("weather") or comp.get("weather") or {}
                    e_temp = ewx.get("temperature")
                    e_desc = str(ewx.get("displayValue") or "").strip()
                    if e_temp is not None or e_desc:
                        e_ico, e_al = _espn_wx_icon(e_desc)
                        try:
                            t_int = round(float(e_temp)) if e_temp is not None else None
                        except Exception:
                            t_int = None
                        e_txt = " · ".join([x for x in [f"{t_int}°F" if t_int is not None else "", e_desc] if x])
                        wx_obj = {"indoor": False, "icon": e_ico, "text": e_txt, "desc": e_desc, "alert": bool(e_al or (t_int is not None and t_int <= 32))}

        games.append({
            "rank": sort_rank, "top_rank": top_rank, "date": str(ev.get("date", "")),
            "id": eid, "league": lg_code.upper(), "state": state, "status": status,
            "tv": tv, "odds": odds_txt, "wx": wx_obj, "_wx_key": wx_job_key, "confs": confs,
            "away": a_name, "away_full": a_full, "arank": a_rank, "arec": a_rec, "ascore": str(away.get("score", "0")), "aposs": (poss_id == str(away.get("id", "")) and state == "in"),
            "home": h_name, "home_full": h_full, "hrank": h_rank, "hrec": h_rec, "hscore": str(home.get("score", "0")), "hposs": (poss_id == str(home.get("id", "")) and state == "in"),
            "ab2b": (a_name in b2b_teams) if lg_code == "nba" else False,
            "hb2b": (h_name in b2b_teams) if lg_code == "nba" else False,
            "bg0": bg0, "fg0": "#ffffff", "lg0": lg0,
            "bg1": bg1, "fg1": "#ffffff", "lg1": lg1
        })
        if fast or lg_code not in ("nfl", "nba") or not eid:
            continue
        team_meta = {}
        for c in comps:
            t = c.get("team", {})
            ab = t.get("abbreviation", "")
            meta = {"bg": clean_hex(t.get("color"), "#1e293b"), "logo": t.get("logo") or next((x.get("href", "") for x in t.get("logos", list())), ""), "tid": t.get("id", "")}
            team_meta[ab] = meta
            roster_tasks.append({"ab": ab, "meta": meta, "status": status, "state": state})
        if state != "pre":
            box_tasks.append({"eid": eid, "team_meta": team_meta, "status": status, "state": state})
    if wx_missing_jobs:
        if not fast and lg_code == "nfl":
            _fetch_open_meteo_batch(wx_missing_jobs)
            for gm in games:
                wk = gm.get("_wx_key")
                if wk and wk in _WX_CACHE:
                    gm["wx"] = _WX_CACHE[wk]["data"]
        else:
            _trigger_weather_warm(wx_missing_jobs)
    for gm in games:
        gm.pop("_wx_key", None)
    if fast:
        games.sort(key=lambda g: (g["rank"], g.get("top_rank", 99), g["date"]))
        return games, []
    if lg_code in ("nfl", "nba"):
        loaded_abs = {r["ab"] for r in roster_tasks}
        all_tms = _TEAMS_CACHE.get(sport_path)
        if not all_tms:
            tms = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/teams?limit=40", timeout=5)
            parsed_tms = []
            for s_item in tms.get("sports", []):
                for l_item in s_item.get("leagues", []):
                    for sp_t in l_item.get("teams", []):
                        t = sp_t.get("team", {})
                        ab = t.get("abbreviation", "")
                        if ab and t.get("id"):
                            parsed_tms.append({
                                "ab": ab,
                                "meta": {
                                    "bg": clean_hex(t.get("color"), "#1e293b"),
                                    "logo": t.get("logo") or next((x.get("href", "") for x in t.get("logos", [])), ""),
                                    "tid": str(t.get("id", ""))
                                }
                            })
            if parsed_tms:
                _TEAMS_CACHE[sport_path] = parsed_tms
                all_tms = parsed_tms
        off_lbl = "Bye Week" if lg_code == "nfl" else "Off Day"
        for tm_item in (all_tms or []):
            if tm_item["ab"] not in loaded_abs:
                roster_tasks.append({"ab": tm_item["ab"], "meta": tm_item["meta"], "status": off_lbl, "state": "pre"})
    with ThreadPoolExecutor(max_workers=12) as pool:
        boxes = list(pool.map(lambda t: {"eid": t["eid"], "box": fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/summary?event={t['eid']}", timeout=6), "meta": t["team_meta"], "status": t["status"], "state": t["state"]}, box_tasks))
        rosters = list(pool.map(lambda r: {"ab": r["ab"], "meta": r["meta"], "rlist": get_roster(sport_path, r["meta"]["tid"]), "status": r["status"], "state": r["state"]}, roster_tasks))
    for item in boxes:
        eid, box, team_meta, status, state = item["eid"], item["box"], item["meta"], item["status"], item["state"]
        pmap = _merge_box_pmap(eid, _extract_box_pmap(box, lg_code))
        for (ab, nm), d in pmap.items():
            if (ab, nm) in seen_p:
                continue
            seen_p.add((ab, nm))
            if lg_code == "nfl":
                d["stats"]["SCRIM YDS"] = d["stats"].get("RUSH YDS", 0.0) + d["stats"].get("REC YDS", 0.0)
                d["stats"]["RUSH ATT"] = d["stats"].get("CAR", 0.0)
                d["stats"]["TD"] = d["stats"].get("RUSH TD", 0.0) + d["stats"].get("REC TD", 0.0)
                d["stats"]["REC TGTS"] = d["stats"].get("TGTS", 0.0)
            m = team_meta.get(ab, {"bg": "#1e293b", "logo": ""})
            p_obj = {"id": d.get("id", ""), "name": nm, "team": ab, "pos": d["pos"], "league": lg_code.upper(), "status": status, "state": state, "bg": m["bg"], "logo": m["logo"], "stats": d["stats"]}
            if lg_code == "nba":
                p_obj.update({
                    "min": d.get("min", 0), "pf": d.get("pf", 0),
                    "fg": d.get("fg", ""), "tp": d.get("tp", ""),
                    "dnp": d.get("dnp", False), "starter": d.get("starter", False),
                })
            players.append(p_obj)
    roster_inj_map = {}
    for r in rosters:
        ab, m, status, state = r["ab"], r["meta"], r["status"], r["state"]
        for p in r["rlist"]:
            nm, pos = p["name"], p["pos"]
            pid = p.get("id", "")
            r_inj_abbr = p.get("roster_inj_abbr", "")
            if r_inj_abbr and lg_code in ("nfl", "nba"):
                ikey = pid or f"{ab}:{nm.lower()}"
                roster_inj_map[ikey] = {
                    "id": pid,
                    "name": nm,
                    "team": ab,
                    "team_name": ab,
                    "logo": m.get("logo", ""),
                    "pos": pos,
                    "league": lg_code.upper(),
                    "status": p.get("roster_inj", r_inj_abbr),
                    "abbr": r_inj_abbr,
                    "rank": p.get("roster_inj_rank", 1),
                    "type": p.get("roster_inj_type", ""),
                    "comment": f"Listed as {p.get('roster_inj', r_inj_abbr)} on active {lg_code.upper()} roster.",
                    "advice": "",
                    "date": p.get("roster_inj_date", ""),
                    "updated_at": p.get("roster_inj_date", ""),
                    "return_date": "",
                }
            if (lg_code == "nfl" and pos not in ("QB", "RB", "WR", "TE")) or (ab, nm) in seen_p:
                continue
            seen_p.add((ab, nm))
            players.append({
                "id": pid, "name": nm, "team": ab, "pos": pos,
                "league": lg_code.upper(), "status": status, "state": state,
                "bg": m["bg"], "logo": m["logo"], "stats": {},
                "roster_inj": r_inj_abbr,
                "practice": bool(p.get("is_practice_squad")),
            })
    if lg_code in ("nfl", "nba") and roster_inj_map:
        _ROSTER_INJ_BY_LG[lg_code.upper()] = roster_inj_map
    games.sort(key=lambda g: (g["rank"], g.get("top_rank", 99), g["date"]))
    return games, players

_INJURY_CACHE = {"ts": 0.0, "data": {"NFL": [], "NBA": []}}

def _injury_abbr_and_rank(status_str):
    s = str(status_str or "").strip().lower()
    if not s:
        return ("INJ", 5)
    if "injured reserve" in s or s == "ir" or "pup" in s or "nfi" in s or "reserve" in s:
        return ("IR", 0)
    if "suspend" in s:
        return ("SUS", 1)
    if "out" in s or "inactive" in s:
        return ("OUT", 1)
    if "doubtful" in s:
        return ("D", 2)
    if "questionable" in s:
        return ("Q", 3)
    if "day-to-day" in s or "day to day" in s or "dtd" in s:
        return ("DTD", 4)
    if "probable" in s:
        return ("P", 5)
    return (re.sub(r"[^A-Za-z]", "", status_str).upper()[:3] or "INJ", 5)

def fetch_league_injuries(sport_path, lg_code):
    data = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sport_path}/injuries", timeout=6)
    groups = data.get("injuries") or data.get("items") or []
    out = []
    seen = set()
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        tm_obj = grp.get("team") or {}
        t_name = str(grp.get("displayName") or tm_obj.get("displayName") or tm_obj.get("shortDisplayName") or "").strip()
        t_abbr = str(tm_obj.get("abbreviation") or "").strip()
        t_logo = next((x.get("href", "") for x in tm_obj.get("logos", []) if isinstance(x, dict)), tm_obj.get("logo", ""))
        for inj in (grp.get("injuries") or []):
            if not isinstance(inj, dict):
                continue
            ath = inj.get("athlete") or {}
            nm = str(ath.get("displayName") or ath.get("fullName") or "").strip()
            if not nm:
                continue
            pid = str(ath.get("id") or "").strip()
            ath_tm = ath.get("team") or {}
            ab = t_abbr or str(ath_tm.get("abbreviation") or "").strip()
            lg_logo = t_logo or next((x.get("href", "") for x in ath_tm.get("logos", []) if isinstance(x, dict)), ath_tm.get("logo", ""))
            pos = str((ath.get("position") or {}).get("abbreviation") or "").strip()
            status = str(inj.get("status") or (inj.get("type") or {}).get("description") or "").strip()
            if not status or status.lower() == "active":
                continue
            abbr, rank = _injury_abbr_and_rank(status)
            det = inj.get("details") or {}
            inj_type = str(det.get("type") or det.get("location") or det.get("detail") or "").strip()
            short_c = str(inj.get("shortComment") or "").strip()
            long_c = str(inj.get("longComment") or "").strip()
            if short_c and long_c and long_c.startswith(short_c):
                long_c = long_c[len(short_c):].strip()
            comment = short_c or long_c
            advice = long_c if (short_c and long_c and long_c != short_c) else ""
            raw_dt = str(inj.get("date") or "").strip()
            dt = raw_dt[:10]
            ret_dt = str(det.get("returnDate") or "")[:10]
            dedup = pid or f"{ab}:{nm.lower()}"
            if dedup in seen:
                continue
            seen.add(dedup)
            out.append({
                "id": pid,
                "name": nm,
                "team": ab or t_name,
                "team_name": t_name or ab,
                "logo": lg_logo,
                "pos": pos,
                "league": lg_code.upper(),
                "status": status,
                "abbr": abbr,
                "rank": rank,
                "type": inj_type,
                "comment": comment,
                "advice": advice,
                "date": dt,
                "updated_at": raw_dt,
                "return_date": ret_dt
            })
    out.sort(key=lambda x: (x["rank"], x["team"], x["name"]))
    return out

def _compact_injuries(full_data):
    out = {}
    for lg, items in (full_data or {}).items():
        out[lg] = [{k: v for k, v in x.items() if k != "advice"} for x in (items or [])]
    return out

def _merge_roster_injuries(payload):
    merged = {}
    for lg in ("NFL", "NBA"):
        base = list((payload or {}).get(lg, []) or [])
        seen_ids = {str(x.get("id") or "").strip() for x in base if x.get("id")}
        seen_nms = {str(x.get("name") or "").strip().lower() for x in base if x.get("name")}
        for rec in (_ROSTER_INJ_BY_LG.get(lg) or {}).values():
            rid = str(rec.get("id") or "").strip()
            rnm = str(rec.get("name") or "").strip().lower()
            if (rid and rid in seen_ids) or (rnm and rnm in seen_nms):
                continue
            if rid:
                seen_ids.add(rid)
            if rnm:
                seen_nms.add(rnm)
            base.append(rec)
        base.sort(key=lambda x: (x.get("rank", 5), str(x.get("team") or ""), str(x.get("name") or "")))
        merged[lg] = base
    return merged

def get_injuries_payload(force=False, compact=False):
    now = time.time()
    if not force and (now - _INJURY_CACHE["ts"]) < 120 and (_INJURY_CACHE["data"].get("NFL") or _INJURY_CACHE["data"].get("NBA")):
        full = _merge_roster_injuries(_INJURY_CACHE["data"])
        return _compact_injuries(full) if compact else full
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_nfl = pool.submit(fetch_league_injuries, "football/nfl", "nfl")
        f_nba = pool.submit(fetch_league_injuries, "basketball/nba", "nba")
        nfl_inj = f_nfl.result()
        nba_inj = f_nba.result()
    payload = {
        "NFL": nfl_inj if nfl_inj else _INJURY_CACHE["data"].get("NFL", []),
        "NBA": nba_inj if nba_inj else _INJURY_CACHE["data"].get("NBA", [])
    }
    _INJURY_CACHE["ts"] = now
    _INJURY_CACHE["data"] = payload
    full = _merge_roster_injuries(payload)
    return _compact_injuries(full) if compact else full

def get_live_payload(fast=False):
    now = time.time()
    if _CACHE["data"] and (now - _CACHE["ts"]) < 20:
        return _CACHE["data"]
    if fast and not _CACHE["data"]:
        threading.Thread(target=get_live_payload, kwargs={"fast": False}, daemon=True).start()
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_nfl = pool.submit(parse_scoreboard, "football/nfl", "nfl", True)
            f_nba = pool.submit(parse_scoreboard, "basketball/nba", "nba", True)
            f_cfb = pool.submit(parse_scoreboard, "football/college-football", "cfb", True)
            nfl_g, _ = f_nfl.result()
            nba_g, _ = f_nba.result()
            cfb_g, _ = f_cfb.result()
        return {"games": {"NFL": nfl_g, "NBA": nba_g, "CFB": cfb_g}, "players": {"NFL": [], "NBA": []}, "injuries": _compact_injuries(_INJURY_CACHE["data"]), "partial": True}
    with ThreadPoolExecutor(max_workers=5) as pool:
        f_nfl = pool.submit(parse_scoreboard, "football/nfl", "nfl", False)
        f_nba = pool.submit(parse_scoreboard, "basketball/nba", "nba", False)
        f_cfb = pool.submit(parse_scoreboard, "football/college-football", "cfb", False)
        f_inj = pool.submit(get_injuries_payload, False, True)
        f_prev_nba = pool.submit(_get_nba_prev_final)
        nfl_g, nfl_p = f_nfl.result()
        nba_g, nba_p = f_nba.result()
        cfb_g, _ = f_cfb.result()
        inj_data = f_inj.result()
        prev_nba = f_prev_nba.result()
    inj_data = _compact_injuries(_merge_roster_injuries(_INJURY_CACHE["data"] or inj_data))
    prev = _CACHE["data"] if (_CACHE["data"] and (now - _CACHE["ts"]) < 900) else None
    if prev:
        pg = prev.get("games", {})
        pp = prev.get("players", {})
        if not nfl_g and pg.get("NFL"):
            nfl_g, nfl_p = pg["NFL"], pp.get("NFL", nfl_p)
        if not nba_g and pg.get("NBA"):
            nba_g, nba_p = pg["NBA"], pp.get("NBA", nba_p)
        if not cfb_g and pg.get("CFB"):
            cfb_g = pg["CFB"]
    payload = {
        "games": {"NFL": nfl_g, "NBA": nba_g, "CFB": cfb_g},
        "players": {"NFL": nfl_p, "NBA": nba_p},
        "prev_games": {"NBA": prev_nba.get("games", [])},
        "prev_players": {"NBA": prev_nba.get("players", [])},
        "injuries": inj_data
    }
    _CACHE["ts"], _CACHE["data"] = now, payload
    return payload

@app.route("/api/boxscore/<lg>/<eid>")
def api_boxscore(lg, eid):
    paths = {"nfl": "football/nfl", "nba": "basketball/nba", "cfb": "football/college-football"}
    sp = paths.get(lg.lower())
    if not sp:
        return jsonify({"error": "Invalid league"}), 400
    data = fetch_json(f"https://{HOST}/apis/site/v2/sports/{sp}/summary?event={eid}", timeout=8)
    hdr = next(iter(data.get("header", {}).get("competitions", list())), {})
    teams = list()
    for c in hdr.get("competitors", list()):
        t = c.get("team", {})
        ls = [str(x.get("displayValue", "-")) for x in c.get("linescores", list())]
        teams.append({
            "name": t.get("displayName", t.get("shortDisplayName", "")),
            "abbr": t.get("abbreviation", ""),
            "logo": next((x.get("href", "") for x in t.get("logos", list())), t.get("logo", "")),
            "score": str(c.get("score", "0")),
            "lines": ls,
            "homeAway": c.get("homeAway", "")
        })
    teams.sort(key=lambda x: 0 if x["homeAway"] == "away" else 1)
    team_stats = list()
    for tg in data.get("boxscore", {}).get("teams", list()):
        ab = tg.get("team", {}).get("abbreviation", "")
        st = [{"label": s.get("label", ""), "val": s.get("displayValue", "")} for s in tg.get("statistics", list())]
        team_stats.append({"abbr": ab, "stats": st})
    player_groups = list()
    for tg in data.get("boxscore", {}).get("players", list()):
        t_name = tg.get("team", {}).get("displayName", "")
        cats = list()
        for cat in tg.get("statistics", list()):
            labels = list(cat.get("labels", list()))
            rows = list()
            for ath in cat.get("athletes", list()):
                nm = ath.get("athlete", {}).get("displayName", "")
                if nm:
                    rows.append({"name": nm, "stats": list(ath.get("stats", list()))})
            if rows:
                cats.append({"name": cat.get("text") or cat.get("name", ""), "labels": labels, "rows": rows})
        if cats:
            player_groups.append({"team": t_name, "cats": cats})
    st_txt = hdr.get("status", {}).get("type", {}).get("shortDetail", "")
    return jsonify({"status": st_txt, "teams": teams, "team_stats": team_stats, "players": player_groups})
_PLAYER_CACHE = {}

@app.route("/api/player/<lg>/<pid>")
def api_player(lg, pid):
    paths = {"nfl": "football/nfl", "nba": "basketball/nba"}
    sp = paths.get(lg.lower())
    if not sp or not pid:
        return jsonify({"error": "Invalid player"}), 400
    ck = f"v6:{lg.lower()}:{pid}"
    now = time.time()
    if ck in _PLAYER_CACHE and (now - _PLAYER_CACHE[ck]["ts"]) < 900:
        return jsonify(_PLAYER_CACHE[ck]["data"])

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_bio = pool.submit(fetch_json, f"https://{HOST}/apis/common/v3/sports/{sp}/athletes/{pid}", 6)
        f_ov = pool.submit(fetch_json, f"https://{WEB_HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/overview", 6)
        f_gl = pool.submit(fetch_json, f"https://{WEB_HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/gamelog", 6)
        bio = f_bio.result()
        ov = f_ov.result()
        gl = f_gl.result()

    if not ov.get("statistics") and not ov.get("gamelog"):
        ov = fetch_json(f"https://{HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/overview", 6) or ov
    if not gl.get("seasonTypes"):
        gl = fetch_json(f"https://{HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/gamelog", 6) or gl

    ath = bio.get("athlete") or ov.get("athlete") or {}
    tm = ath.get("team", {})
    season_stats = []
    st_blk = ov.get("statistics") or bio.get("statistics") or {}
    labels = st_blk.get("labels") or st_blk.get("names") or []
    splits = st_blk.get("splits", [])
    if labels and isinstance(splits, list) and len(splits) > 0:
        first_split = splits[0] if isinstance(splits[0], dict) else {}
        vals = first_split.get("stats", [])
        season_stats = [{"label": labels[i], "val": vals[i]} for i in range(min(len(labels), len(vals)))]

    gl_src = gl if gl.get("seasonTypes") else ov.get("gamelog", {})
    gl_labels = gl_src.get("labels") or gl_src.get("names") or []
    events_map = gl_src.get("events", {})
    games_by_id = {}
    for st_type in gl_src.get("seasonTypes", []):
        for cat in st_type.get("categories", []):
            if not gl_labels:
                gl_labels = cat.get("labels") or cat.get("names") or []
            for ev in cat.get("events", []):
                eid = str(ev.get("eventId", ""))
                if not eid or eid in games_by_id:
                    continue
                meta = events_map.get(eid, {}) if isinstance(events_map, dict) else {}
                opp = meta.get("opponent", {})
                games_by_id[eid] = {
                    "date": str(meta.get("gameDate", ""))[:10],
                    "opp": opp.get("abbreviation", ""),
                    "atVs": meta.get("atVs", "vs"),
                    "result": meta.get("gameResult", ""),
                    "score": meta.get("score", ""),
                    "stats": ev.get("stats", [])
                }
    games_log = sorted(games_by_id.values(), key=lambda x: x["date"], reverse=True)

    inj_list = get_injuries_payload().get(lg.upper(), [])
    ath_name_l = str(ath.get("displayName", "")).strip().lower()
    tm_abbr_u = str(tm.get("abbreviation", "")).strip().upper()
    tm_name_l = str(tm.get("displayName", "")).strip().lower()
    p_inj = next((x for x in inj_list if (pid and x.get("id") == str(pid)) or (ath_name_l and x.get("name", "").lower() == ath_name_l)), None)
    _sev_ord = {"OUT": 0, "IR": 1, "SUS": 1, "D": 2, "Q": 3, "DTD": 4}
    team_injs = [
        {
            "id": x.get("id", ""), "name": x.get("name", ""), "pos": x.get("pos", ""),
            "code": x.get("abbr", ""), "status": x.get("status", ""), "type": x.get("type", "")
        }
        for x in inj_list
        if x is not p_inj
        and str(x.get("abbr") or "").upper() in _sev_ord
        and (
            (tm_abbr_u and str(x.get("team") or "").strip().upper() == tm_abbr_u)
            or (tm_name_l and str(x.get("team_name") or x.get("team") or "").strip().lower() == tm_name_l)
        )
    ]
    team_injs.sort(key=lambda x: (_sev_ord.get(x["code"], 9), x["name"]))

    payload = {
        "id": pid,
        "name": ath.get("displayName", ""),
        "jersey": ath.get("jersey", ""),
        "pos": ath.get("position", {}).get("abbreviation", ""),
        "headshot": ath.get("headshot", {}).get("href", ""),
        "team": tm.get("displayName", ""),
        "abbr": tm.get("abbreviation", ""),
        "bg": clean_hex(tm.get("color"), "#1e293b"),
        "logo": next((x.get("href", "") for x in tm.get("logos", [])), ""),
        "injury": p_inj,
        "team_injuries": team_injs[:8],
        "season": season_stats,
        "gamelog": {"labels": gl_labels, "games": games_log[:10]}
    }
    _PLAYER_CACHE[ck] = {"ts": now, "data": payload}
    return jsonify(payload)

@app.route("/api/injuries")
def api_injuries():
    force = request.args.get("refresh") == "1"
    return jsonify(get_injuries_payload(force=force))


def _parse_odds_nums(odds_str):
    txt = str(odds_str or "")
    ou = None
    m_ou = re.search(r"O/U\s*([0-9]+(?:\.[0-9]+)?)", txt, re.I)
    if m_ou:
        try:
            ou = float(m_ou.group(1))
        except Exception:
            ou = None
    spread = None
    spread_txt = ""
    left = txt.split("|")[0].strip()
    m_sp = re.search(r"([A-Z]{2,4})\s*([+-]?\d+(?:\.\d+)?)", left)
    if m_sp:
        try:
            spread = abs(float(m_sp.group(2)))
            spread_txt = f"{m_sp.group(1)} {m_sp.group(2)}"
        except Exception:
            spread = None
    return ou, spread, spread_txt


def _scan_player_trend(args):
    p, sp, lg_u, opp_txt = args
    pid = str(p.get("id") or "").strip()
    if not pid:
        return None
    try:
        ck = f"{lg_u.lower()}:{pid}"
        cached = _PLAYER_CACHE.get(ck)
        if cached and (time.time() - cached.get("ts", 0)) < 1800:
            gl = (cached.get("data") or {}).get("gamelog") or {}
            lbls = [str(x).upper() for x in (gl.get("labels") or [])]
            norm_rows = [(lbls, g.get("stats") or [], "") for g in (gl.get("games") or []) if g.get("stats")]
        else:
            gl = fetch_json(f"https://{WEB_HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/gamelog", timeout=5)
            if not gl or not gl.get("seasonTypes"):
                ov = fetch_json(f"https://{WEB_HOST}/apis/common/v3/sports/{sp}/athletes/{pid}/overview", timeout=4)
                gl = (ov or {}).get("gamelog") or {}
            base_lbls = [str(x).upper() for x in (gl.get("labels") or gl.get("names") or [])]
            events_map = gl.get("events", {}) if isinstance(gl.get("events"), dict) else {}
            by_eid = {}
            for st_type in gl.get("seasonTypes", []):
                for cat in st_type.get("categories", []):
                    lbls = [str(x).upper() for x in (cat.get("labels") or cat.get("names") or base_lbls)]
                    cname = str(cat.get("name", "")).lower()
                    for ev in cat.get("events", []):
                        st = ev.get("stats")
                        if not st:
                            continue
                        eid = str(ev.get("eventId") or len(by_eid))
                        meta = events_map.get(eid, {}) if isinstance(events_map, dict) else {}
                        dt = str(meta.get("gameDate", ""))[:10]
                        if eid not in by_eid:
                            by_eid[eid] = (dt, lbls, st, cname)
            ordered = sorted(by_eid.values(), key=lambda x: x[0], reverse=True)
            norm_rows = [(x[1], x[2], x[3]) for x in ordered]
        if len(norm_rows) < 3:
            return None

        def _val_from_row(lbls, st, col_names):
            for cn in col_names:
                if cn in lbls:
                    idx = lbls.index(cn)
                    if idx < len(st):
                        raw = str(st[idx]).strip()
                        if "-" in raw and cn in ("3PT", "FG", "FT"):
                            raw = raw.split("-")[0]
                        if ":" in raw and cn == "MIN":
                            raw = raw.split(":")[0]
                        return _to_num(raw)
            return None

        if lg_u == "NBA":
            rows10 = norm_rows[:10]
            pts_list, reb_list, ast_list, tpm_list, pra_list, min_list = [], [], [], [], [], []
            for lbls, st, _ in rows10:
                pv = _val_from_row(lbls, st, ["PTS"])
                rv = _val_from_row(lbls, st, ["REB"])
                av = _val_from_row(lbls, st, ["AST"])
                tv = _val_from_row(lbls, st, ["3PM", "3PT"])
                mv = _val_from_row(lbls, st, ["MIN"])
                if pv is not None:
                    pts_list.append(pv)
                if rv is not None:
                    reb_list.append(rv)
                if av is not None:
                    ast_list.append(av)
                if tv is not None:
                    tpm_list.append(tv)
                if pv is not None and rv is not None and av is not None:
                    pra_list.append(pv + rv + av)
                if mv is not None and mv > 0:
                    min_list.append(mv)
            if len(pts_list) < 3:
                return None
            cands = []
            for sname, arr, min_avg in (
                ("PTS", pts_list, 10.0),
                ("PRA", pra_list, 18.0),
                ("REB", reb_list, 5.5),
                ("AST", ast_list, 4.5),
                ("3PM", tpm_list, 2.0),
            ):
                if len(arr) < 3:
                    continue
                l5 = arr[:5]
                l10 = arr[:10]
                a5 = sum(l5) / len(l5)
                a10 = sum(l10) / len(l10)
                if a5 < min_avg:
                    continue
                line = max(0.5, math.floor(a10) - 0.5)
                if sname == "3PM":
                    line = max(1.5, math.floor(a10) - 0.5)
                h5 = sum(1 for x in l5 if x > line)
                h10 = sum(1 for x in l10 if x > line)
                delta = round(a5 - a10, 1)
                pct5 = h5 / len(l5)
                score = pct5 * 50 + (delta / max(a10, 1.0)) * 35 + (a5 / max(min_avg, 1.0)) * 4
                cands.append((score, sname, line, round(a5, 1), round(a10, 1), h5, len(l5), h10, len(l10), delta))
            if not cands:
                return None
            cands.sort(key=lambda x: x[0], reverse=True)
            best = cands[0]
            min_l5 = round(sum(min_list[:5]) / len(min_list[:5]), 1) if min_list[:5] else 0.0
            min_l10 = round(sum(min_list[:10]) / len(min_list[:10]), 1) if min_list[:10] else 0.0
            note = ""
            if min_l5 and min_l10 and (min_l5 - min_l10) >= 2.0:
                note = f"⏱️ +{round(min_l5 - min_l10, 1)} MIN L5"
            elif best[9] >= 1.5:
                note = f"🔥 +{best[9]} {best[1]} over L5"
            elif best[5] >= 4:
                note = f"🎯 Hit {best[5]}/{best[6]} L5"
            return {
                "id": pid, "name": p.get("name", ""), "team": p.get("team", ""),
                "pos": p.get("pos", ""), "opp": opp_txt, "logo": p.get("logo", ""),
                "bg": p.get("bg", "#1e293b"), "stat": best[1], "line": best[2],
                "l5_avg": best[3], "l10_avg": best[4], "l5_hits": best[5], "l5_n": best[6],
                "l10_hits": best[7], "l10_n": best[8], "delta": best[9],
                "min_l5": min_l5, "min_l10": min_l10, "note": note, "_score": best[0],
            }
        else:
            pos = str(p.get("pos") or "").upper()
            vals = []
            sname = "REC YDS"
            min_avg = 32.0
            if pos == "QB":
                sname, min_avg = "PASS YDS", 160.0
                for lbls, st, _ in norm_rows[:10]:
                    v = _val_from_row(lbls, st, ["PASS YDS", "YDS"])
                    if v is not None and v > 0:
                        vals.append(v)
            elif pos == "RB":
                sname, min_avg = "RUSH YDS", 38.0
                for lbls, st, _ in norm_rows[:10]:
                    v = _val_from_row(lbls, st, ["RUSH YDS", "YDS"])
                    if v is not None:
                        vals.append(v)
            else:
                sname, min_avg = "REC YDS", 32.0
                for lbls, st, _ in norm_rows[:10]:
                    v = _val_from_row(lbls, st, ["REC YDS", "YDS"])
                    if v is not None:
                        vals.append(v)
            if len(vals) < 3:
                return None
            l5 = vals[:5]
            l10 = vals[:10]
            a5 = sum(l5) / len(l5)
            a10 = sum(l10) / len(l10)
            if a5 < min_avg:
                return None
            line = max(9.5, math.floor(a10 * 0.9) - 0.5)
            h5 = sum(1 for x in l5 if x > line)
            h10 = sum(1 for x in l10 if x > line)
            delta = round(a5 - a10, 1)
            score = (h5 / len(l5)) * 50 + (delta / max(a10, 1.0)) * 35 + (a5 / max(min_avg, 1.0)) * 4
            note = f"🔥 +{delta} {sname} L5" if delta >= 8 else (f"🎯 Hit {h5}/{len(l5)} L5" if h5 >= 4 else "")
            return {
                "id": pid, "name": p.get("name", ""), "team": p.get("team", ""),
                "pos": pos, "opp": opp_txt, "logo": p.get("logo", ""),
                "bg": p.get("bg", "#1e293b"), "stat": sname, "line": line,
                "l5_avg": round(a5, 1), "l10_avg": round(a10, 1), "l5_hits": h5, "l5_n": len(l5),
                "l10_hits": h10, "l10_n": len(l10), "delta": delta,
                "min_l5": 0.0, "min_l10": 0.0, "note": note, "_score": score,
            }
    except Exception:
        return None


@app.route("/api/cheatsheet/<lg>")
def api_cheatsheet(lg):
    lg_u = str(lg or "").upper()
    if lg_u not in ("NBA", "NFL"):
        return jsonify({"error": "Invalid league"}), 400
    force = request.args.get("refresh") == "1"
    now = time.time()
    cached = _CHEATSHEET_CACHE.get(lg_u)
    if cached and not force and (now - cached["ts"]) < 1200:
        return jsonify(cached["data"])

    payload = get_live_payload(fast=False)
    games = payload.get("games", {}).get(lg_u, []) or []
    players = payload.get("players", {}).get(lg_u, []) or []
    inj_list = get_injuries_payload().get(lg_u, []) or []

    active_games = [g for g in games if g.get("state") != "post"] or games
    game_spots = []
    opp_by_tm = {}
    team_meta = {}
    full_to_abbr = {}
    slate_teams = set()

    for g in active_games:
        aw = str(g.get("away") or "").upper()
        hm = str(g.get("home") or "").upper()
        aw_f = str(g.get("away_full") or "").strip().lower()
        hm_f = str(g.get("home_full") or "").strip().lower()
        if aw:
            slate_teams.add(aw)
            opp_by_tm[aw] = f"@ {hm}"
            team_meta[aw] = {"logo": g.get("lg0", ""), "bg": g.get("bg0", "#1e293b"), "status": g.get("status", "")}
            if aw_f:
                full_to_abbr[aw_f] = aw
        if hm:
            slate_teams.add(hm)
            opp_by_tm[hm] = f"vs {aw}"
            team_meta[hm] = {"logo": g.get("lg1", ""), "bg": g.get("bg1", "#0f172a"), "status": g.get("status", "")}
            if hm_f:
                full_to_abbr[hm_f] = hm

        ou, spread, spread_txt = _parse_odds_nums(g.get("odds", ""))
        tags = []
        rank_score = 0
        if lg_u == "NBA":
            if ou is not None and ou >= 230:
                tags.append({"label": f"🔥 High Total ({ou})", "tone": "hot"})
                rank_score += 30 + (ou - 230)
            elif ou is not None and ou <= 212:
                tags.append({"label": f"🧊 Low Total ({ou})", "tone": "info"})
                rank_score += 8
            b2b_a = bool(g.get("ab2b") or g.get("b2b_away"))
            b2b_h = bool(g.get("hb2b") or g.get("b2b_home"))
            if b2b_a and not b2b_h:
                tags.append({"label": f"💤 {aw} B2B · Rest Edge {hm}", "tone": "good"})
                rank_score += 24
            elif b2b_h and not b2b_a:
                tags.append({"label": f"💤 {hm} B2B · Rest Edge {aw}", "tone": "good"})
                rank_score += 24
            elif b2b_a and b2b_h:
                tags.append({"label": "⚡ Both on B2B", "tone": "warn"})
                rank_score += 14
            if spread is not None and spread >= 11.5:
                tags.append({"label": f"⚠️ Blowout Risk ({spread_txt})", "tone": "warn"})
                rank_score += 18
        else:
            if ou is not None and ou >= 47.5:
                tags.append({"label": f"🔥 Shootout ({ou})", "tone": "hot"})
                rank_score += 30 + (ou - 47.5)
            elif ou is not None and ou <= 40.5:
                tags.append({"label": f"🧊 Low Total ({ou})", "tone": "info"})
                rank_score += 10
            wx = g.get("wx") or {}
            if wx.get("alert"):
                tags.append({"label": f"{wx.get('icon', '🌬️')} Weather Alert ({wx.get('text', '')})", "tone": "warn"})
                rank_score += 25
            elif wx.get("indoor"):
                tags.append({"label": "🏟️ Dome (Fast Track)", "tone": "good"})
                rank_score += 12
            if spread is not None and spread >= 9.5:
                tags.append({"label": f"⚠️ Heavy Favorite ({spread_txt})", "tone": "warn"})
                rank_score += 12

        game_spots.append({
            "id": g.get("id", ""), "away": aw, "home": hm,
            "lg0": g.get("lg0", ""), "lg1": g.get("lg1", ""),
            "bg0": g.get("bg0", "#1e293b"), "bg1": g.get("bg1", "#0f172a"),
            "status": g.get("status", ""), "state": g.get("state", "pre"),
            "odds": g.get("odds", ""), "ou": ou, "spread": spread,
            "b2b_away": bool(g.get("ab2b") or g.get("b2b_away")),
            "b2b_home": bool(g.get("hb2b") or g.get("b2b_home")),
            "wx": g.get("wx"), "tags": tags, "_rank": rank_score,
        })

    game_spots.sort(key=lambda x: (x["_rank"], x.get("ou") or 0), reverse=True)
    for gs in game_spots:
        gs.pop("_rank", None)

    # Fetch live depth charts for active slate teams in parallel (cached 60 min)
    sp = "basketball/nba" if lg_u == "NBA" else "football/nfl"
    ordered_teams = []
    for gs in game_spots:
        for t_ab in (gs["away"], gs["home"]):
            if t_ab and t_ab not in ordered_teams:
                ordered_teams.append(t_ab)
    depth_by_tm = {}
    if ordered_teams:
        with ThreadPoolExecutor(max_workers=10) as pool:
            d_res = list(pool.map(lambda ab: (ab, _get_depth_ranks(sp, ab)), ordered_teams))
            for ab, rk in d_res:
                depth_by_tm[ab] = rk

    def _depth_rank(tm, p_obj):
        rk = depth_by_tm.get(tm) or {}
        pid = str(p_obj.get("id") or "").strip()
        nm_l = str(p_obj.get("name") or "").strip().lower()
        if pid and f"id:{pid}" in rk:
            return rk[f"id:{pid}"]
        if nm_l and f"nm:{nm_l}" in rk:
            return rk[f"nm:{nm_l}"]
        return 50

    # Strict cross-correlation of ALL injured / IR / Suspended / Questionable / DTD players
    out_codes = {"OUT": 0, "IR": 1, "SUS": 1, "D": 2}
    exclude_codes = {"OUT", "IR", "SUS", "D", "Q", "DTD", "PUP", "NFI"}
    nfl_skill_pos = {"QB", "RB", "WR", "TE"}
    injured_ids = set()
    injured_names = set()
    inj_by_tm = {}

    for x in inj_list:
        cd = str(x.get("abbr") or x.get("code") or "").upper()
        xid = str(x.get("id") or "").strip()
        nm_l = str(x.get("name") or "").strip().lower()
        raw_tm = str(x.get("team") or "").strip()
        raw_tn = str(x.get("team_name") or "").strip().lower()
        ab = raw_tm.upper() if raw_tm.upper() in slate_teams else full_to_abbr.get(raw_tn, full_to_abbr.get(raw_tm.lower(), raw_tm.upper()))
        pos_u = str(x.get("pos") or "").upper()
        if cd in exclude_codes:
            if xid:
                injured_ids.add(xid)
            if nm_l:
                injured_names.add(nm_l)
        if cd in out_codes and ab in slate_teams:
            # For NFL Usage Boosts, only skill-position absences (QB/RB/WR/TE) create prop usage boosts
            if lg_u == "NFL" and pos_u and pos_u not in nfl_skill_pos:
                continue
            inj_by_tm.setdefault(ab, []).append({
                "id": xid, "name": x.get("name", ""),
                "pos": pos_u, "code": cd, "type": x.get("type", ""),
            })

    # Also double-check roster_inj directly on players so ZERO IR/OUT/SUS/Q/Practice-Squad slip through
    players_by_tm = {}
    for p in players:
        tm = str(p.get("team") or "").upper()
        if tm not in slate_teams:
            continue
        if p.get("practice"):
            continue
        r_inj = str(p.get("roster_inj") or "").upper()
        pid = str(p.get("id") or "").strip()
        nm_l = str(p.get("name") or "").strip().lower()
        if r_inj in exclude_codes or (pid and pid in injured_ids) or (nm_l and nm_l in injured_names):
            continue
        players_by_tm.setdefault(tm, []).append(p)

    usage_boosts = []
    for tm, outs in inj_by_tm.items():
        outs.sort(key=lambda o: (out_codes.get(o["code"], 9), o["name"]))
        healthy = list(players_by_tm.get(tm, []))
        if not healthy:
            continue
        if lg_u == "NFL":
            out_pos_set = {o.get("pos", "") for o in outs}
            # Match boosted teammates to the position(s) actually gaining targets/carries
            want_pos_order = []
            if "RB" in out_pos_set:
                want_pos_order.extend(["RB", "WR", "TE", "QB"])
            if "WR" in out_pos_set or "TE" in out_pos_set:
                want_pos_order.extend(["WR", "TE", "RB", "QB"])
            if "QB" in out_pos_set:
                want_pos_order.extend(["QB", "RB", "WR", "TE"])
            if not want_pos_order:
                want_pos_order = ["WR", "RB", "TE", "QB"]
            pos_rank = {}
            for idx_p, pp in enumerate(want_pos_order):
                if pp not in pos_rank:
                    pos_rank[pp] = idx_p
            healthy = sorted(
                [h for h in healthy if str(h.get("pos") or "").upper() in nfl_skill_pos],
                key=lambda h: (
                    _depth_rank(tm, h),
                    pos_rank.get(str(h.get("pos") or "").upper(), 9),
                    h.get("name", ""),
                ),
            )
            # Cap at most 1 QB so we never list backup QBs when skill players are out
            picked_boost = []
            qb_used = 0
            for h in healthy:
                hp = str(h.get("pos") or "").upper()
                if hp == "QB":
                    if "QB" not in out_pos_set or qb_used >= 1:
                        continue
                    qb_used += 1
                picked_boost.append(h)
                if len(picked_boost) >= 3:
                    break
            healthy = picked_boost
        else:
            healthy = sorted(
                healthy,
                key=lambda h: (
                    _depth_rank(tm, h),
                    0 if h.get("starter") else 1,
                    -float((h.get("stats") or {}).get("PTS", 0)),
                    h.get("name", ""),
                ),
            )[:3]
        if not healthy:
            continue
        tm_m = team_meta.get(tm, {"logo": "", "bg": "#1e293b", "status": ""})
        usage_boosts.append({
            "team": tm, "opp": opp_by_tm.get(tm, ""),
            "status": tm_m["status"], "logo": tm_m["logo"], "bg": tm_m["bg"],
            "out_players": outs[:3],
            "boosted": [
                {
                    "id": str(h.get("id") or ""), "name": h.get("name", ""),
                    "pos": h.get("pos", ""), "team": tm,
                    "logo": h.get("logo") or tm_m["logo"], "bg": h.get("bg") or tm_m["bg"],
                }
                for h in healthy if h.get("name")
            ],
        })
    usage_boosts.sort(key=lambda u: len(u["out_players"]), reverse=True)

    # Hot L5/L10 Player Trends (parallel sample up to 24 active healthy depth-chart starters)
    candidates = []
    seen_ids = set()
    per_tm_cap = 4 if len(ordered_teams) <= 8 else 2
    for tm in ordered_teams:
        t_list = list(players_by_tm.get(tm, []))
        if lg_u == "NFL":
            pos_ord = {"QB": 0, "WR": 1, "RB": 2, "TE": 3}
            t_list = sorted(
                [h for h in t_list if str(h.get("pos") or "").upper() in pos_ord],
                key=lambda h: (_depth_rank(tm, h), pos_ord.get(str(h.get("pos") or "").upper(), 9)),
            )
        else:
            t_list = sorted(
                t_list,
                key=lambda h: (_depth_rank(tm, h), 0 if h.get("starter") else 1, -float((h.get("stats") or {}).get("PTS", 0))),
            )
        picked = 0
        for h in t_list:
            pid = str(h.get("id") or "").strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            candidates.append((h, sp, lg_u, opp_by_tm.get(tm, "")))
            picked += 1
            if picked >= per_tm_cap or len(candidates) >= 24:
                break
        if len(candidates) >= 24:
            break

    hot_trends = []
    if candidates:
        with ThreadPoolExecutor(max_workers=10) as pool:
            for res in pool.map(_scan_player_trend, candidates):
                if res:
                    hot_trends.append(res)
    hot_trends.sort(key=lambda x: x.get("_score", 0), reverse=True)
    for ht in hot_trends:
        ht.pop("_score", None)

    out_data = {
        "league": lg_u,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "slate_count": len(active_games),
        "game_spots": game_spots[:10],
        "usage_boosts": usage_boosts[:8],
        "hot_trends": hot_trends[:10],
    }
    _CHEATSHEET_CACHE[lg_u] = {"ts": now, "data": out_data}
    return jsonify(out_data)

@app.route("/api/live")
def api_live():
    is_fast = request.args.get("fast") == "1"
    return jsonify(get_live_payload(fast=is_fast))

threading.Thread(target=get_live_payload, kwargs={"fast": False}, daemon=True).start()

@app.route("/")
def index():
    _record_page_visit()
    return render_template("index.html")

@app.route("/ping")
def ping():
    return "ok", 200

@app.route("/manifest.json")
def pwa_manifest():
    return send_from_directory(os.path.join(app.root_path, "static"), "manifest.json", mimetype="application/manifest+json")

@app.route("/sw.js")
def pwa_sw():
    resp = send_from_directory(os.path.join(app.root_path, "static"), "sw.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    body = request.get_json(silent=True) or {}
    topic = re.sub(r"[\r\n]+", " ", str(body.get("topic") or "General Feedback").strip())[:80]
    sender = re.sub(r"[\r\n]+", " ", str(body.get("email") or "").strip())[:120]
    message = str(body.get("message") or "").strip()[:4000]
    if not message:
        return jsonify({"ok": False, "error": "Please enter a message before sending."}), 400

    to_email = os.environ.get("FEEDBACK_TO_EMAIL", "info@omnistatpro.com").strip() or "info@omnistatpro.com"
    subject = f"[OmniStatPro] {topic}"
    full_body = f"Topic: {topic}\nFrom: {sender or 'Anonymous Visitor'}\n\nMessage:\n{message}\n"
    print(f"[FEEDBACK] {subject} | from={sender or 'anon'} | {message[:300]}", flush=True)
    with _ANALYTICS_LOCK:
        _ANALYTICS["recent_feedback"].insert(0, {
            "ts": datetime.now(timezone.utc).isoformat(),
            "topic": topic,
            "email": sender or "Anonymous",
            "message": message[:500]
        })
        _ANALYTICS["recent_feedback"] = _ANALYTICS["recent_feedback"][:25]
    _maybe_flush_analytics(force=True)

    # 1. Resend HTTP API (if RESEND_API_KEY is configured in Railway)
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    if resend_key:
        try:
            from_addr = os.environ.get("FEEDBACK_FROM_EMAIL", "OmniStatPro <onboarding@resend.dev>").strip()
            r_payload = {"from": from_addr, "to": [to_email], "subject": subject, "text": full_body}
            if sender and "@" in sender:
                r_payload["reply_to"] = sender
            r = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json=r_payload,
                timeout=10,
            )
            if r.ok:
                return jsonify({"ok": True, "sent": True, "to": to_email})
        except Exception as exc:
            print(f"[FEEDBACK] Resend error: {exc}", flush=True)

    # 2. SMTP delivery (if SMTP_HOST, SMTP_USER, SMTP_PASS are configured in Railway)
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    if smtp_host and smtp_user and smtp_pass:
        try:
            smtp_port = int(os.environ.get("SMTP_PORT", "587"))
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = os.environ.get("FEEDBACK_FROM_EMAIL", smtp_user).strip()
            msg["To"] = to_email
            if sender and "@" in sender:
                msg["Reply-To"] = sender
            msg.set_content(full_body)
            if smtp_port == 465:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as srv:
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as srv:
                    srv.starttls()
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            return jsonify({"ok": True, "sent": True, "to": to_email})
        except Exception as exc:
            print(f"[FEEDBACK] SMTP error: {exc}", flush=True)

    return jsonify({"ok": True, "sent": False, "mailto_fallback": True, "to": to_email})


@app.route("/api/admin/overview")
def api_admin_overview():
    auth_hdr = str(request.headers.get("Authorization") or "").strip()
    if not auth_hdr.lower().startswith("bearer "):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    token = auth_hdr.split(" ", 1)[1].strip()
    if not token:
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    # Verify the caller's Supabase JWT server-side
    try:
        u_resp = requests.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON_KEY},
            timeout=8,
        )
        if not u_resp.ok:
            return jsonify({"ok": False, "error": "Invalid session"}), 401
        u_data = u_resp.json()
        caller_email = str(u_data.get("email") or "").strip().lower()
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Auth verification failed: {exc}"}), 401

    allowed_extra = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
    if not (caller_email.endswith("@omnistatpro.com") or caller_email in allowed_extra):
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    # Ensure latest analytics are synced to Supabase when admin opens dashboard
    if os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip():
        _flush_analytics_sync()

    # Build traffic & scan snapshot (including continuous 48h hourly & 30d daily series for line charts)
    now_dt = datetime.now(timezone.utc)
    today = now_dt.strftime("%Y-%m-%d")
    with _ANALYTICS_LOCK:
        days_list = [
            {"date": k, "views": v["views"], "visitors": len(v["visitors"])}
            for k, v in sorted(_ANALYTICS["days"].items(), reverse=True)
        ]
        hourly_48 = []
        for offset in range(47, -1, -1):
            h_dt = datetime.fromtimestamp(now_dt.timestamp() - offset * 3600, tz=timezone.utc)
            hk = _hour_utc(h_dt)
            hb = _ANALYTICS["hours"].get(hk)
            hourly_48.append({"ts": hk, "views": hb["views"] if hb else 0, "visitors": len(hb["visitors"]) if hb else 0})
        daily_30 = []
        for offset in range(29, -1, -1):
            d_dt = datetime.fromtimestamp(now_dt.timestamp() - offset * 86400, tz=timezone.utc)
            dk = d_dt.strftime("%Y-%m-%d")
            db = _ANALYTICS["days"].get(dk)
            daily_30.append({"date": dk, "views": db["views"] if db else 0, "visitors": len(db["visitors"]) if db else 0})

        today_stats = _ANALYTICS["days"].get(today, {"views": 0, "visitors": set()})
        traffic = {
            "started_at": _ANALYTICS["started_at"],
            "persisted": bool(_SB_ANALYTICS_STATE["enabled"]),
            "persist_err": _SB_ANALYTICS_STATE.get("err", ""),
            "today_views": today_stats["views"],
            "today_visitors": len(today_stats["visitors"]),
            "total_views": sum(d["views"] for d in days_list),
            "days": days_list[:30],
            "hourly_48": hourly_48,
            "daily_30": daily_30,
            "locations": sorted(_ANALYTICS["locations"].items(), key=lambda x: x[1], reverse=True)[:15],
            "recent_visits": list(_ANALYTICS["recent_visits"][:60]),
            "devices": dict(_ANALYTICS["devices"]),
            "referrers": sorted(_ANALYTICS["referrers"].items(), key=lambda x: x[1], reverse=True)[:10],
            "scans_total": _ANALYTICS["scans_total"],
            "scans_vision_ok": _ANALYTICS["scans_vision_ok"],
            "scans_by_book": sorted(_ANALYTICS["scans_by_book"].items(), key=lambda x: x[1], reverse=True),
            "recent_feedback": list(_ANALYTICS["recent_feedback"]),
        }

    # Fetch signed-up users & saved card counts using SUPABASE_SERVICE_ROLE_KEY
    svc_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    users_out = []
    users_summary = {"configured": bool(svc_key), "total_users": 0, "new_7d": 0, "total_cards": 0, "active_cards": 0, "settled_cards": 0, "err": ""}
    if svc_key:
        try:
            svc_hdrs = _sb_admin_headers(svc_key)
            ur = requests.get(f"{SUPABASE_URL}/auth/v1/admin/users?page=1&per_page=200", headers=svc_hdrs, timeout=10)
            cr = requests.get(f"{SUPABASE_URL}/rest/v1/user_cards?select=user_id,cards_json,updated_at", headers=svc_hdrs, timeout=10)
            cards_by_uid = {}
            if cr.ok:
                for row in (cr.json() or []):
                    uid = str(row.get("user_id") or "")
                    clist = row.get("cards_json") if isinstance(row.get("cards_json"), list) else []
                    cards_by_uid[uid] = {"cards": clist, "updated_at": row.get("updated_at") or ""}
            if ur.ok:
                raw_users = (ur.json() or {}).get("users") or []
                now_ts = time.time()
                for u in raw_users:
                    uid = str(u.get("id") or "")
                    cinfo = cards_by_uid.get(uid, {"cards": [], "updated_at": ""})
                    clist = cinfo["cards"]
                    settled_cnt = sum(1 for c in clist if isinstance(c, dict) and (c.get("settled") or c.get("archived")))
                    active_cnt = max(0, len(clist) - settled_cnt)
                    books = sorted({str(c.get("book") or "Other").strip() for c in clist if isinstance(c, dict)})
                    created_str = str(u.get("created_at") or "")
                    try:
                        c_dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                        if (now_ts - c_dt.timestamp()) <= 7 * 86400:
                            users_summary["new_7d"] += 1
                    except Exception:
                        pass
                    users_summary["total_cards"] += len(clist)
                    users_summary["active_cards"] += active_cnt
                    users_summary["settled_cards"] += settled_cnt
                    users_out.append({
                        "email": u.get("email") or "",
                        "created_at": created_str,
                        "last_sign_in_at": u.get("last_sign_in_at") or "",
                        "cards_total": len(clist),
                        "cards_active": active_cnt,
                        "cards_settled": settled_cnt,
                        "books": books,
                    })
                users_out.sort(key=lambda x: x["created_at"], reverse=True)
                users_summary["total_users"] = len(users_out)
            else:
                users_summary["err"] = f"Supabase Admin API HTTP {ur.status_code}"
        except Exception as exc:
            users_summary["err"] = str(exc)

    return jsonify({"ok": True, "admin": caller_email, "traffic": traffic, "users_summary": users_summary, "users": users_out})

_VALID_STATS = {
    "PASS YDS", "PASS TD", "PASS ATT", "COMP", "RUSH YDS", "RUSH ATT", "RUSH TD",
    "REC YDS", "REC", "REC TGTS", "REC TD", "SCRIM YDS", "TD",
    "PTS", "REB", "AST", "3PM", "STL", "BLK", "STL+BLK", "TO", "PRA", "PR", "PA", "RA", "FANTASY", "DD", "TD3"
}
_NBA_STATS = {"PTS", "REB", "AST", "3PM", "STL", "BLK", "STL+BLK", "TO", "PRA", "PR", "PA", "RA", "FANTASY", "DD", "TD3"}


def _clean_money_str(val):
    s = re.sub(r"[^0-9.]", "", str(val or "").strip())
    if not s or s.count(".") > 1:
        return ""
    try:
        num = float(s)
        return f"{num:.2f}" if num > 0 else ""
    except ValueError:
        return ""


def _parse_float_opt(val):
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip().replace(",", "").replace("–", "-").replace("—", "-").replace("−", "-")
    s = re.sub(r"\+$", "", s)
    try:
        return float(s)
    except ValueError:
        return None


def _normalize_stat(raw):
    up = re.sub(r"\s+", " ", str(raw or "").strip().upper())
    if up in _VALID_STATS:
        return up
    s = up.lower()
    if re.search(r"triple[-\s]*double|\btd3\b|\btrp\s*dbl\b", s):
        return "TD3"
    if re.search(r"double[-\s]*double|\bdd\b|\bdbl\s*dbl\b", s):
        return "DD"
    if re.search(r"fantasy(?:\s*score|\s*pts|\s*points)?|\bfpts\b", s):
        return "FANTASY"
    if re.search(r"(?:steals?|stl)\s*(?:\+|&|and)\s*(?:blocks?|blk)|(?:blocks?|blk)\s*(?:\+|&|and)\s*(?:steals?|stl)|\bstocks\b", s):
        return "STL+BLK"
    if re.search(r"turnovers?|\bto\b|\btov\b", s):
        return "TO"
    if re.search(r"pts\s*\+\s*rebs?\s*\+\s*asts?|points\s*\+\s*rebounds\s*\+\s*assists|\bpra\b", s):
        return "PRA"
    if re.search(r"(?:pts|points)\s*\+\s*(?:rebs?|rebounds)|\bpr\b", s):
        return "PR"
    if re.search(r"(?:pts|points)\s*\+\s*(?:asts?|assists)|\bpa\b", s):
        return "PA"
    if re.search(r"(?:rebs?|rebounds)\s*\+\s*(?:asts?|assists)|\bra\b", s):
        return "RA"
    if re.search(r"rush(?:ing)?\s*\+\s*rec(?:eiving)?|scrimmage", s):
        return "SCRIM YDS"
    if re.search(r"pass(?:ing)?\s*att(?:empts)?", s):
        return "PASS ATT"
    if re.search(r"pass(?:ing)?\s*comp(?:letions)?|\bcomp\b", s):
        return "COMP"
    if re.search(r"pass(?:ing)?\s*(?:td|touchdown)", s):
        return "PASS TD"
    if re.search(r"rush(?:ing)?\s*(?:td|touchdown)", s):
        return "RUSH TD"
    if re.search(r"rec(?:eiving)?\s*(?:td|touchdown)", s):
        return "REC TD"
    if re.search(r"rush(?:ing)?\s*att(?:empts)?|carries|\bcar\b", s):
        return "RUSH ATT"
    if re.search(r"pass(?:ing)?\s*(?:yards?|yds?)", s):
        return "PASS YDS"
    if re.search(r"rush(?:ing)?\s*(?:yards?|yds?)", s):
        return "RUSH YDS"
    if re.search(r"rec(?:eiving)?\s*(?:yards?|yds?)", s):
        return "REC YDS"
    if re.search(r"rec(?:eiving)?\s*targets?|\btgts?\b|\btargets?\b", s):
        return "REC TGTS"
    if re.search(r"receptions?|catches|\brecs?\b", s):
        return "REC"
    if re.search(r"anytime\s*td|touchdowns?|\btd\b", s):
        return "TD"
    if re.search(r"3-?pt|3pm|3-?point|three\s*pointer|threes", s):
        return "3PM"
    if re.search(r"rebounds?|\brebs?\b", s):
        return "REB"
    if re.search(r"assists?|\basts?\b", s):
        return "AST"
    if re.search(r"steals?|\bstl\b", s):
        return "STL"
    if re.search(r"blocks?|\bblk\b", s):
        return "BLK"
    if re.search(r"points?|\bpts\b", s):
        return "PTS"
    return up if up in _VALID_STATS else ""


def _normalize_player_name(name):
    clean = re.sub(r"\s+", " ", str(name or "").strip())
    if clean.lower() == "james cook":
        return "James Cook III"
    return clean


def _normalize_parsed_slip(parsed):
    if not isinstance(parsed, dict):
        return {"cost": "", "payout": "", "legs": []}
    cost = _clean_money_str(parsed.get("cost"))
    payout = _clean_money_str(parsed.get("payout"))
    raw_legs = parsed.get("legs")
    if not isinstance(raw_legs, list):
        raw_legs = []

    legs = []
    seen = set()
    for item in raw_legs:
        if not isinstance(item, dict):
            continue
        ltype = str(item.get("type") or "").strip().lower()
        sport = str(item.get("sport") or "").strip().upper()
        if sport not in ("NFL", "NBA", "CFB"):
            sport = ""

        if ltype == "prop" or (not ltype and item.get("player")):
            player = _normalize_player_name(item.get("player"))
            stat = _normalize_stat(item.get("stat"))
            if not player or not stat:
                continue
            if not sport:
                sport = "NBA" if stat in _NBA_STATS else "NFL"
            ou_raw = str(item.get("ou") or "Over").strip().lower()
            ou = "Under" if re.search(r"under|less|lower|down|^u$", ou_raw) else "Over"
            raw_line = str(item.get("raw_line") or "").strip()
            raw_target_str = str(item.get("target") or "").strip()
            target = _parse_float_opt(item.get("target"))
            # Deterministic milestone "+" guard: "30+" ALWAYS means integer 30 (30 or more), NEVER 30.5
            mile_src = raw_line if "+" in raw_line else (raw_target_str if "+" in raw_target_str else "")
            if mile_src and ou == "Over" and not re.search(r"\d\.\d", mile_src):
                m_plus = re.search(r"(\d{1,3})\s*\+", mile_src)
                if m_plus:
                    target = int(m_plus.group(1))
            if stat in ("TD", "DD", "TD3") and (target is None or target <= 0):
                target = 0.5
            if target is None or target <= 0 or target >= 700:
                continue
            if isinstance(target, float) and target.is_integer():
                target = int(target)
            key = ("prop", sport, player.lower(), stat, ou, target)
            if key in seen:
                continue
            seen.add(key)
            legs.append({"type": "prop", "sport": sport, "player": player, "stat": stat, "ou": ou, "target": target})
        elif ltype in ("spread", "ml"):
            team = re.sub(r"\s+", " ", str(item.get("team") or "").strip())
            if not team:
                continue
            if not sport:
                sport = "NFL"
            if ltype == "ml":
                sp_val = 0.0
            else:
                sp_val = _parse_float_opt(item.get("spread"))
                if sp_val is None or abs(sp_val) > 65:
                    continue
            key = (ltype, sport, team.lower(), sp_val)
            if key in seen:
                continue
            seen.add(key)
            legs.append({"type": ltype, "sport": sport, "team": team, "spread": sp_val})
        elif ltype == "total":
            game = re.sub(r"\s+", " ", str(item.get("game") or "").strip())
            total = _parse_float_opt(item.get("total") if item.get("total") is not None else item.get("target"))
            if not game or total is None or total <= 10 or total > 350:
                continue
            if not sport:
                sport = "NBA" if total >= 150 else "NFL"
            ou_raw = str(item.get("ou") or "Over").strip().lower()
            ou = "Under" if re.search(r"under|less|lower|^u$", ou_raw) else "Over"
            key = ("total", sport, game.lower(), ou, total)
            if key in seen:
                continue
            seen.add(key)
            legs.append({"type": "total", "sport": sport, "game": game, "ou": ou, "total": total})

    return {"cost": cost, "payout": payout, "legs": legs}


def _build_slip_prompt(book, has_crop):
    b_low = str(book or "").lower()
    if "prizepicks" in b_low:
        book_rules = (
            "- PrizePicks: \"$10 to win $50\" -> cost \"10.00\", payout \"50.00\".\n"
            "- Arrow left of each prop number: ↓ or \"Less\" -> \"Under\", ↑ or \"More\" -> \"Over\" (white arrows can point ↓).\n"
            "- Crossed-out original line next to discounted promo (e.g. 302.5 -> 0.5): use 0.5.\n"
            "- Ignore jersey numbers (#8), game times, and multipliers (3x, 6x)."
        )
    elif "underdog" in b_low:
        book_rules = (
            "- Underdog: \"$10 to win $50\" / Entry & Payout -> cost, payout.\n"
            "- \"Higher\"/↑ -> \"Over\"; \"Lower\"/↓ -> \"Under\".\n"
            "- Crossed-out original line next to Gimme promo (0.5): use 0.5. Ignore multipliers (1.25x, 3x, 6x)."
        )
    elif "kalshi" in b_low:
        book_rules = (
            "- Kalshi: COST / Total Cost -> cost; MAX PAYOUT / Payout -> payout (often side-by-side above $ amounts).\n"
            "- Ignore cent prices (62¢), percentages (66%), and contract counts.\n"
            "- Read ALL legs even if the last word is clipped before a % badge (e.g. \"40+ rushing yard 66%\" -> raw_line \"40+\", RUSH YDS, target 40, Over).\n"
            "- MILESTONE \"+\" RULE: \"N+\" (e.g. \"30+\", \"40+\", \"10+\", \"2+\") with Yes -> exact integer N (NO .5! \"30+\" is 30, NEVER 30.5). With No -> Under N-0.5.\n"
            "- Yes/No rules: winner Yes -> ml that team (No -> opponent); \"wins by over X.5\" Yes -> spread -X.5 (No -> opponent +X.5).\n"
            "- Game totals: if text says \"Over X.5\" + Yes -> Over X.5 (No -> Under X.5); if text says \"Under X.5\" + Yes -> Under X.5 (No -> Over X.5); if no Yes/No, use the exact Over/Under shown. Always use full team names in \"game\" (e.g. \"Carolina Panthers @ Tampa Bay Buccaneers\")."
        )
    else:
        book_rules = (
            f"- {book}: Total Wager/Wager/Bought -> cost; Total Payout/Est. Payout/To Pay -> payout.\n"
            "- NEVER use American odds (-110, -115, +145, +250) as target, spread, or total.\n"
            "- CRITICAL MILESTONE \"+\" RULE: For ANY \"N+\" line (like \"30+\", \"25+\", \"20+\", \"15+\", \"10+\", \"6+\", \"4+\", \"2+\"), output raw_line as \"N+\" (e.g. \"30+\"), ou \"Over\", and target as the EXACT WHOLE INTEGER N with NO decimal (\"30+\" -> target 30, \"10+\" -> target 10, \"2+\" -> target 2). NEVER add .5 to a \"+\" line (\"30+\" is NEVER 30.5!).\n"
            "- Only output a .5 decimal when \".5\" is literally printed on the slip (e.g. \"Over 29.5\" -> raw_line \"Over 29.5\", target 29.5).\n"
            "- Anytime TD -> stat \"TD\", Over 0.5; keep +/- sign on spreads.\n"
            "- Ignore duplicate summary header lines, cashout buttons, and live mini-scoreboards."
        )
    return f"""Extract {book} bet slip JSON ONLY (no markdown):
{{"cost":"20.00","payout":"60.00","legs":[{{"type":"prop","sport":"NFL"|"NBA"|"CFB","player":"Full Name","stat":"CODE","ou":"Over"|"Under","raw_line":"30+"|"Over 24.5","target":30}},{{"type":"spread"|"ml","sport":"NFL"|"NBA"|"CFB","team":"Full Team Name","spread":-3.5}},{{"type":"total","sport":"NFL"|"NBA"|"CFB","game":"Full Away Team @ Full Home Team","ou":"Over"|"Under","total":48.5}}]}}
Rules:
- Plain numeric cost/payout (no $ or commas, or "" if absent).
{book_rules}
- Exact stat codes: NFL: PASS YDS, PASS TD, PASS ATT, COMP, RUSH YDS, RUSH ATT, RUSH TD, REC YDS, REC, REC TGTS, REC TD, SCRIM YDS, TD. NBA: PTS, REB, AST, 3PM, STL, BLK, STL+BLK (Stocks), TO (Turnovers), PRA, PR, PA, RA, FANTASY (Fantasy Score), DD (Double-Double -> target 0.5), TD3 (Triple-Double -> target 0.5).
- List James Cook as "James Cook III". Do not duplicate legs."""


_MODEL_COOLDOWN = {}
_GEMINI_SESSION = requests.Session()


@app.route("/api/parse-slip", methods=["POST"])
def api_parse_slip():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return jsonify({"ok": False, "fallback": True, "error": "No GEMINI_API_KEY configured"}), 200

    body = request.get_json(silent=True) or {}
    img_b64 = str(body.get("image_b64") or "").strip()
    mime_type = str(body.get("mime_type") or "image/jpeg").strip()
    crop_b64 = str(body.get("crop_b64") or "").strip()
    crop_mime = str(body.get("crop_mime_type") or "image/jpeg").strip()
    book = str(body.get("book") or "PrizePicks").strip()
    if not img_b64:
        return jsonify({"ok": False, "error": "Missing image data"}), 400

    if "," in img_b64:
        img_b64 = img_b64.split(",", 1)[1]
    if "," in crop_b64:
        crop_b64 = crop_b64.split(",", 1)[1]

    has_crop = bool(crop_b64)
    parts = [
        {"text": _build_slip_prompt(book, has_crop)},
        {"inline_data": {"mime_type": mime_type, "data": img_b64}}
    ]
    if has_crop:
        parts.append({"text": "IMAGE 2 (zoomed right-hand column):"})
        parts.append({"inline_data": {"mime_type": crop_mime, "data": crop_b64}})

    base_gen_cfg = {
        "temperature": 0.0,
        "responseMimeType": "application/json"
    }

    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    all_models = [m for m in (env_model, "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.0-flash") if m]
    now = time.time()
    candidate_models = [m for m in all_models if _MODEL_COOLDOWN.get(m, 0) <= now] or all_models
    last_err = "Gemini API error"

    try:
        raw_res = None
        used_model = ""
        for model_name in candidate_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            t_level = "minimal" if "lite" in model_name else "low"
            payload = {
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                    "thinkingConfig": {"thinkingLevel": t_level}
                }
            }
            try:
                resp = _GEMINI_SESSION.post(url, json=payload, timeout=12)
                raw_res = resp.json()
            except Exception as req_err:
                last_err = str(req_err)
                _MODEL_COOLDOWN[model_name] = time.time() + 120
                raw_res = None
                continue
            if "error" in raw_res and resp.status_code == 400:
                payload["generationConfig"] = base_gen_cfg
                resp = _GEMINI_SESSION.post(url, json=payload, timeout=12)
                raw_res = resp.json()
            if "error" not in raw_res:
                used_model = model_name
                _MODEL_COOLDOWN.pop(model_name, None)
                break
            last_err = str(raw_res["error"].get("message", "Gemini API error"))
            if resp.status_code == 404:
                _MODEL_COOLDOWN[model_name] = time.time() + 3600
            elif resp.status_code in (429, 500, 503):
                _MODEL_COOLDOWN[model_name] = time.time() + 180
            if resp.status_code in (401, 403):
                break

        if not raw_res or "error" in raw_res:
            _record_slip_scan(book, False)
            return jsonify({"ok": False, "fallback": True, "error": last_err}), 200
        cands = raw_res.get("candidates") or []
        res_parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
        txt = next((p.get("text", "") for p in reversed(res_parts) if p.get("text") and not p.get("thought")), "")
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt.strip(), flags=re.I)
        parsed = json.loads(txt)
        cleaned = _normalize_parsed_slip(parsed)
        _record_slip_scan(book, True)
        return jsonify({
            "ok": True,
            "source": "vision",
            "model": used_model,
            "cost": cleaned["cost"],
            "payout": cleaned["payout"],
            "legs": cleaned["legs"]
        })
    except Exception as e:
        _record_slip_scan(book, False)
        return jsonify({"ok": False, "fallback": True, "error": str(e)}), 200

