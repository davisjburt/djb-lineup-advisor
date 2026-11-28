#!/usr/bin/env python3
"""DJB dashboard: a small private, action-first site with live Yahoo data.

One page on the Pi's Tailscale address with sidebar views (switched in the
browser, no reload): Dashboard (tiles, today, moves, categories), My team and
Free agents (headshot cards + a detail panel), Categories, League.
The old paths (/lineup, /players, ...) redirect to their view.

Yahoo rules: read-only API calls only, personal use for team DJB only. Data is
cached and refreshed at most every CACHE_MIN minutes, so the API load stays
light. Every move is a suggestion; make changes yourself in the Yahoo app.

    python dashboard.py --serve              # serve on DASH_HOST:DASH_PORT
    python dashboard.py --out page.html [/]  # write one page and exit
"""
import argparse
import datetime as dt
import html
import http.server
import logging
import math
import os
import statistics
import threading
import time
import unicodedata
from collections import Counter
from zoneinfo import ZoneInfo

import requests
import yahoo_fantasy_api as yfa
from yahoo_oauth import OAuth2

from lineup_advisor import (BENCH, ESPN_SCOREBOARD, LEAGUE_ID, NON_STARTING,
                            OAUTH_FILE, OUT_STATUSES, TEAM_ID, plan_lineup,
                            team_code)

HOST = os.environ.get("DASH_HOST")  # default: the Tailscale address, looked up at start
PORT = int(os.environ.get("DASH_PORT", "8090"))
CACHE_MIN = 30         # normal refresh interval
MIN_REFRESH_MIN = 5    # floor for the manual "Refresh" link
TZ = ZoneInfo("America/Chicago")
ET = ZoneInfo("America/New_York")

# Yahoo stat ids for this league's 8 roto categories, in display order.
CATS = [("5", "FG%"), ("8", "FT%"), ("10", "3PTM"), ("12", "PTS"),
        ("15", "REB"), ("16", "AST"), ("17", "ST"), ("18", "BLK")]
CAT_NAMES = [name for _, name in CATS]
PCT = {"FG%": ("FGM/A", "9004003"), "FT%": ("FTM/A", "9007006")}
IL_SLOTS = {"IL", "IL+", "IR"}
ESPN_INJURIES = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"

# Share of a player's games we expect him to play, by injury tag. Out players
# are never suggested as normal adds, only as IL stashes.
AVAILABILITY = {"P": 0.9, "Q": 0.5, "GTD": 0.5, "DTD": 0.6}
RECENT_DROP_HOURS = 30  # a player dropped this recently may still be on waivers

# Thresholds in "player-games": one full day of starters is about 10.
CLOSE_GAMES = 20      # a point is "within reach" inside ~2 days of production
DEFEND_GAMES = 10     # a lead is "under threat" inside ~1 day of the chaser's production
SAFE_GAMES = 40

log = logging.getLogger("dashboard")
esc = html.escape


def tailscale_ip():
    """This machine's Tailscale IPv4, so the site is reachable only over Tailscale."""
    import subprocess
    out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, check=True)
    return out.stdout.split()[0]


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _ma(s):
    """'690/890' -> (690.0, 890.0); anything else -> (None, None)."""
    try:
        m, a = str(s).split("/")
        return float(m), float(a)
    except (ValueError, AttributeError):
        return None, None


# ------------------------------------------------------------------ ESPN
def espn_day(day):
    """{team_code: {opp, home, time, state, detail}} for NBA games on `day`."""
    r = requests.get(ESPN_SCOREBOARD, params={"dates": day.strftime("%Y%m%d")}, timeout=20)
    r.raise_for_status()
    out = {}
    for ev in r.json().get("events", []):
        st = ev.get("status", {}).get("type", {})
        comp = (ev.get("competitions") or [{}])[0]
        sides = comp.get("competitors", [])
        try:
            tip = dt.datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(TZ)
            tip_s = tip.strftime("%-I:%M %p")
        except (KeyError, ValueError):
            tip_s = ""
        for s in sides:
            code = team_code(s.get("team", {}).get("abbreviation"))
            other = next((o for o in sides if o is not s), {})
            if code:
                out[code] = {
                    "opp": team_code(other.get("team", {}).get("abbreviation")) or "?",
                    "home": s.get("homeAway") == "home",
                    "time": tip_s,
                    "state": st.get("state", "pre"),
                    "detail": st.get("shortDetail", ""),
                }
    return out


def norm_name(name):
    """'Nikola Jokić Jr.' -> 'nikola jokic' so Yahoo and ESPN names match."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = "".join(ch if ch.isalnum() or ch == " " else " " for ch in s)
    return " ".join(w for w in s.split() if w not in {"jr", "sr", "ii", "iii", "iv"})


def espn_injuries():
    """{normalized name: {status, ret, note}} from ESPN's public injury list.
    status is "O" or "DTD"; ret is ESPN's estimated return date (or None).
    Yahoo's tags often lag, so this fills gaps. Returns {} if ESPN is down."""
    try:
        r = requests.get(ESPN_INJURIES, timeout=20)
        r.raise_for_status()
        out = {}
        for team in r.json().get("injuries", []):
            for inj in team.get("injuries", []):
                name = norm_name((inj.get("athlete") or {}).get("displayName"))
                raw = (inj.get("status") or "").lower()
                if not name or not raw:
                    continue
                status = "O" if raw.startswith("out") or "suspen" in raw else "DTD"
                ret = None
                try:
                    ret = dt.date.fromisoformat(str((inj.get("details") or {}).get("returnDate"))[:10])
                except ValueError:
                    pass
                out[name] = {"status": status, "ret": ret, "note": inj.get("shortComment") or ""}
        return out
    except Exception:
        log.warning("couldn't load ESPN injuries; using Yahoo tags only", exc_info=True)
        return {}


def eff_status(p, inj):
    """Yahoo's tag, upgraded to ESPN's when ESPN is more severe (e.g. Yahoo Q, ESPN Out)."""
    y = (p.get("status") or "").upper()
    e = (inj.get(norm_name(p.get("name"))) or {}).get("status")
    if y in OUT_STATUSES:
        return y
    if e == "O":
        return "O"
    return y or (e or "")


def schedule(today):
    """Games per team for the rest of this week (today..Sunday) and all of next week."""
    this_days = [today + dt.timedelta(d) for d in range(0, 7 - today.weekday())]
    next_mon = today + dt.timedelta(7 - today.weekday())
    next_days = [next_mon + dt.timedelta(d) for d in range(7)]
    this_wk, next_wk, per_day = {}, {}, {}
    for d in this_days + next_days:
        g = espn_day(d)
        per_day[d] = len(g) // 2
        target = this_wk if d in this_days else next_wk
        for c in g:
            target[c] = target.get(c, 0) + 1
    return this_wk, next_wk, per_day, next_mon


# ------------------------------------------------------------------ Yahoo (read-only)
def yahoo():
    sc = OAuth2(None, None, from_file=OAUTH_FILE, browser_callback=False)
    if not sc.token_is_valid():
        sc.refresh_access_token()
    gm = yfa.Game(sc, "nba")
    lk = f"{gm.game_id()}.l.{LEAGUE_ID}"
    lg = gm.to_league(lk)
    return lg, lg.to_team(f"{lk}.t.{TEAM_ID}"), lk


def standings_table(lg, lk):
    """Roto standings: each team's category totals, points, games played and makes/attempts."""
    j = lg.yhandler.get(f"league/{lk}/standings")
    teams = j["fantasy_content"]["league"][1]["standings"][0]["teams"]
    rows = []
    for k, v in teams.items():
        if k == "count":
            continue
        t = v["team"]
        meta = {}
        for part in t[0]:
            if isinstance(part, dict):
                meta.update(part)
        vals = {str(s["stat"]["stat_id"]): s["stat"]["value"] for s in t[1]["team_stats"]["stats"]}
        pts = {str(s["stat"]["stat_id"]): s["stat"]["value"] for s in t[1]["team_points"]["stats"]}
        rows.append({
            "key": meta.get("team_key", ""), "name": meta.get("name", "?"),
            "rank": int(t[2]["team_standings"].get("rank") or 0),
            "total": float(t[1]["team_points"].get("total") or 0),
            "vals": {name: _num(vals.get(sid)) for sid, name in CATS},
            "pts": {name: _num(pts.get(sid)) for sid, name in CATS},
            "gp": _num(vals.get("0")),
            "ma": {cat: _ma(vals.get(sid)) for cat, (_, sid) in PCT.items()},
        })
    rows.sort(key=lambda r: r["rank"] or 99)
    return rows


def headshots(players_obj):
    """{player_id: headshot URL} from a Yahoo 'players' JSON object.
    The URLs point at Yahoo's own image server; nothing is downloaded or stored."""
    out = {}
    for k, v in (players_obj or {}).items():
        if k == "count":
            continue
        info = {}
        for part in v["player"][0]:
            if isinstance(part, dict):
                info.update(part)
        url = (info.get("headshot") or {}).get("url") or info.get("image_url")
        if url and str(info.get("player_id", "")).isdigit():
            out[int(info["player_id"])] = url
    return out


def roster_headshots(lg, lk):
    j = lg.yhandler.get(f"team/{lk}.t.{TEAM_ID}/roster/players")
    return headshots(j["fantasy_content"]["team"][1]["roster"]["0"]["players"])


def available_players(lg, lk):
    """Top 25 available players by Yahoo's actual rank, with headshots: one API call."""
    j = lg.yhandler.get(f"league/{lk}/players;status=A;sort=AR;count=25/percent_owned")
    _, players = lg._players_from_page(j)
    return players, headshots(j["fantasy_content"]["league"][1]["players"])


def stash_pool(lg, lk):
    """Top 25 available players by Yahoo's overall rank. Injured players drop out
    of the actual-rank list while they sit, so this is where IL stashes show up."""
    try:
        j = lg.yhandler.get(f"league/{lk}/players;status=A;sort=OR;count=25/percent_owned")
        _, players = lg._players_from_page(j)
        return players, headshots(j["fantasy_content"]["league"][1]["players"])
    except Exception:
        log.warning("couldn't load the IL-stash pool", exc_info=True)
        return [], {}


def season_avgs(lg, ids):
    if not ids:
        return {}
    return {int(s["player_id"]): s for s in lg.player_stats(ids, "average_season")}


def recent_transactions(lg, count=15):
    """League adds, drops and trades, newest first, flattened for display."""
    out = []
    for tr in lg.transactions("add,drop,trade", count):
        moves = []
        for k, v in (tr.get("players") or {}).items():
            if k == "count":
                continue
            info = {}
            for part in v["player"][0]:
                if isinstance(part, dict):
                    info.update(part)
            td = v["player"][1].get("transaction_data")
            td = td[0] if isinstance(td, list) else (td or {})
            moves.append({
                "player": (info.get("name") or {}).get("full", "?"),
                "nba": info.get("editorial_team_abbr", ""),
                "type": td.get("type", ""),
                "team": td.get("destination_team_name") or td.get("source_team_name") or "",
                "team_key": td.get("destination_team_key") or td.get("source_team_key") or "",
            })
        out.append({"when": dt.datetime.fromtimestamp(int(tr.get("timestamp", 0)), TZ),
                    "type": tr.get("type", ""), "moves": moves})
    return out


# ------------------------------------------------------------------ analysis
def classify_moves(roster, moves, positions):
    """Turn the lineup plan into the moves that actually change who counts today.

    The plan benches every idle starter. Benching one only matters when someone
    else needs his slot, so an idle starter whose slot nobody takes stays put and
    isn't listed. Returns (moves to show, final slot for every player)."""
    cur = {p["player_id"]: p.get("selected_position", BENCH) for p in roster}
    byid = {p["player_id"]: p for p in roster}
    final = dict(cur)
    final.update({m["player_id"]: m["selected_position"] for m in moves})
    cap = {pos: int(info.get("count", 0)) for pos, info in positions.items() if pos not in NON_STARTING}
    used = Counter(pos for pos in final.values() if pos in cap)
    for m in moves:
        pid, old, new = m["player_id"], cur.get(m["player_id"]), m["selected_position"]
        status = (byid[pid].get("status") or "").upper()
        if new == BENCH and old in cap and status not in OUT_STATUSES and used[old] < cap[old]:
            final[pid] = old  # his slot is still free, so leaving him there changes nothing
            used[old] += 1

    out = []
    for pid, new in final.items():
        old = cur[pid]
        if old == new:
            continue
        p = byid[pid]
        status = (p.get("status") or "").upper()
        if old in NON_STARTING and new not in NON_STARTING:
            why = "He has a game today; put him in the lineup"
        elif new == BENCH and status in OUT_STATUSES:
            why = f"Listed {status}; don't start him"
        elif new == BENCH:
            why = "No game today, and a player with a game needs his slot"
        else:
            why = "Position swap that makes room for another starter"
        out.append({"pid": pid, "name": p["name"], "old": old, "new": new, "kind": "do", "why": why})
    return out, final


def player_values(pool, avgs):
    """Per-game value of each player (sum of z-scores over the 8 categories).
    Percentages are weighted by attempts, so a 90% shooter on 1 attempt barely counts."""
    stats = {pid: avgs[pid] for pid in pool if pid in avgs}
    if len(stats) < 3:
        return {}, {}
    per_cat = {}
    for cat in CAT_NAMES:
        if cat in PCT:
            key = PCT[cat][0]
            made = sum((_ma(s.get(key))[0] or 0) for s in stats.values())
            att = sum((_ma(s.get(key))[1] or 0) for s in stats.values())
            base = made / att if att else 0
            raw = {}
            for pid, s in stats.items():
                m, a = _ma(s.get(key))
                raw[pid] = (m - base * a) if m is not None and a else 0.0
        else:
            raw = {pid: (_num(s.get(cat)) or 0.0) for pid, s in stats.items()}
        vals = list(raw.values())
        mu, sd = statistics.mean(vals), (statistics.pstdev(vals) or 1)
        per_cat[cat] = {pid: (v - mu) / sd for pid, v in raw.items()}
    value = {pid: sum(per_cat[c][pid] for c in CAT_NAMES) for pid in stats}
    return value, per_cat


def category_plans(rows, me, roster, avgs, per_cat, wk_this):
    """For each category: where you stand, what it takes to gain or keep a point,
    and which of your players matter most there."""
    plans = []
    my_gp = me["gp"] or 1
    active = [p for p in roster if p.get("selected_position") not in IL_SLOTS]
    for cat in CAT_NAMES:
        mine = me["vals"][cat]
        others = [r for r in rows if r is not me and r["vals"][cat] is not None]
        above = min((r for r in others if mine is not None and r["vals"][cat] > mine),
                    key=lambda r: r["vals"][cat], default=None)
        below = max((r for r in others if mine is not None and r["vals"][cat] < mine),
                    key=lambda r: r["vals"][cat], default=None)
        plan = {"cat": cat, "val": mine, "pts": me["pts"][cat], "above": above, "below": below,
                "all": [r["vals"][cat] for r in others], "status": "hold", "urgency": None,
                "gain": None, "defend": None, "gain_games": None, "defend_games": None}

        # Who on your roster drives this category (per game, active players only).
        lean = sorted(active, key=lambda p: per_cat.get(cat, {}).get(int(p["player_id"]), -9), reverse=True)
        plan["leaders"] = [p for p in lean[:3] if int(p["player_id"]) in avgs]
        plan["drags"] = []

        if cat in PCT:
            key = PCT[cat][0]
            m, a = me["ma"][cat]
            if m is not None and a:
                pct = m / a
                if above:
                    t = above["vals"][cat] + 0.0005
                    best = max((p for p in plan["leaders"]), default=None,
                               key=lambda p: _num(avgs[int(p["player_id"])].get(cat)) or 0)
                    r = _num(avgs[int(best["player_id"])].get(cat)) if best else None
                    plan["gain"] = f'You need +{gap_fmt(above["vals"][cat] - mine, cat)} to pass {above["name"]}'
                    if r and r > t:
                        att_needed = (t * a - m) / (r - t)
                        pa = _ma(avgs[int(best["player_id"])].get(key))[1] or 0
                        games = att_needed / pa if pa else None
                        plan["gain"] += f'. That takes about {att_needed:,.0f} attempts at {best["name"]}\'s {r:.1%}'
                        if games:
                            plan["gain"] += f', {games_txt(games, "from him")}'
                        plan["gain_games"] = games
                if below:
                    floor = below["vals"][cat] - 0.0005
                    drag_list = [p for p in active if int(p["player_id"]) in avgs
                                 and (_num(avgs[int(p["player_id"])].get(cat)) or 1) < pct
                                 and (_ma(avgs[int(p["player_id"])].get(key))[1] or 0) >= 2]
                    drag_list.sort(key=lambda p: per_cat.get(cat, {}).get(int(p["player_id"]), 0))
                    plan["drags"] = drag_list[:2]
                    if drag_list:
                        d = drag_list[0]
                        rd = _num(avgs[int(d["player_id"])].get(cat))
                        pa = _ma(avgs[int(d["player_id"])].get(key))[1] or 0
                        att_lose = (m - floor * a) / (floor - rd) if floor > rd else None
                        games = att_lose / pa if att_lose and pa else None
                        plan["defend_games"] = games
                        plan["defend"] = (f'You lead {below["name"]} by {gap_fmt(mine - below["vals"][cat], cat)}. '
                                          f'{d["name"]} shoots {rd:.1%} on {pa:.1f} attempts a game'
                                          + (f', so {games_txt(games, "from him")} would erase it' if games else "")
                                          + '. When you have a choice, sit him on nights you can spare his other stats')
                    else:
                        plan["defend"] = f'You lead {below["name"]} by {gap_fmt(mine - below["vals"][cat], cat)}'
        else:
            my_rate = (mine or 0) / my_gp
            if above:
                need = above["vals"][cat] - mine
                games = need / my_rate if my_rate else None
                their_rate = above["vals"][cat] / (above["gp"] or 1)
                pace = ("they average more per game, so you catch up by playing more games than them"
                        if their_rate > my_rate else "you average more per game, so you gain on them as games are played")
                plan["gain_games"] = games
                plan["gain"] = (f'You need +{need:,.0f} to pass {above["name"]}: {games_txt(games)} of your average '
                                f'({my_rate:.1f} {cat} per player per game). {pace[:1].upper() + pace[1:]}') if games else \
                               f'You need +{need:,.0f} to pass {above["name"]}'
            if below:
                lead = mine - below["vals"][cat]
                their_rate = below["vals"][cat] / (below["gp"] or 1)
                games = lead / their_rate if their_rate else None
                plan["defend_games"] = games
                fmt = (lambda x: f"{x:.2f}") if max(their_rate, my_rate) < 2 else (lambda x: f"{x:.1f}")
                if their_rate > my_rate:
                    why = (f'They average {fmt(their_rate)} per player per game to your {fmt(my_rate)}, so your edge is volume: '
                           f'{my_gp:.0f} games played to their {below["gp"]:.0f}. Keep every active slot filled')
                else:
                    why = (f'You average {fmt(my_rate)} per player per game to their {fmt(their_rate)}, '
                           f'so it should hold as long as your slots stay filled')
                plan["defend"] = (f'You lead {below["name"]} by {lead:,.0f} {cat}, {games_txt(games)} of their '
                                  f'production. {why}')

        g, d = plan["gain_games"], plan["defend_games"]
        # Whichever swing is closer decides what this category is about right now.
        if g is not None and g <= CLOSE_GAMES and (d is None or g <= d):
            plan["status"], plan["urgency"] = "gain", g
        elif d is not None and d <= DEFEND_GAMES:
            plan["status"], plan["urgency"] = "defend", d
        elif above is None and (d is None or d > SAFE_GAMES):
            plan["status"] = "safe"
        elif g is not None and g > 3 * CLOSE_GAMES and (d is None or d > SAFE_GAMES):
            plan["status"] = "far"
        plans.append(plan)
    return plans


def games_txt(g, whose=""):
    """'under a game', '1 game', '8 games', optionally 'of his'/'of their' style."""
    n = round(g)
    if g < 0.75:
        return "under a game" + (f" {whose}" if whose else "")
    word = "game" if n == 1 else "games"
    return f"about {n} {word}" + (f" {whose}" if whose else "")


def gap_fmt(v, cat):
    return f"{v:.3f}".lstrip("0") if cat in PCT else f"{v:,.0f}"


def roto_points(values, mine_key):
    """Roto points for `mine_key` in one category: 1 per team you beat plus 1 for
    yourself, with ties split, the way Yahoo scores it (12 is best)."""
    mine = values[mine_key]
    lower = sum(1 for k, v in values.items() if k != mine_key and v < mine)
    ties = sum(1 for k, v in values.items() if k != mine_key and v == mine)
    return 1 + lower + 0.5 * ties


def project(rows, horizon_pg):
    """Every team's category values after `horizon_pg` more player-games at its
    current per-game pace. Percentages project makes and attempts separately."""
    proj = {}
    for r in rows:
        gp = r["gp"] or 1
        t = {}
        for cat in CAT_NAMES:
            if cat in PCT:
                m, a = r["ma"][cat]
                if m is None or not a:
                    t[cat] = (0.0, 0.0)
                else:
                    t[cat] = (m + m / gp * horizon_pg, a + a / gp * horizon_pg)
            else:
                v = r["vals"][cat] or 0
                t[cat] = v + v / gp * horizon_pg
        proj[r["key"]] = t
    return proj


def swap_delta(rows, me, proj, add_avg, add_g, drop_avg, drop_g):
    """Roto points you'd gain or lose per category from swapping one player for
    another over the projection horizon (other teams keep their pace)."""
    deltas = {}
    for cat in CAT_NAMES:
        def value_of(t):
            if cat in PCT:
                m, a = t
                return m / a if a else 0
            return t

        base = {k: value_of(t[cat]) for k, t in proj.items()}
        mt = proj[me["key"]][cat]
        if cat in PCT:
            key = PCT[cat][0]
            am, aa = _ma(add_avg.get(key))
            dm, da = _ma(drop_avg.get(key))
            m = mt[0] + (am or 0) * add_g - (dm or 0) * drop_g
            a = mt[1] + (aa or 0) * add_g - (da or 0) * drop_g
            new = m / a if a else 0
        else:
            new = mt + (_num(add_avg.get(cat)) or 0) * add_g - (_num(drop_avg.get(cat)) or 0) * drop_g
        after = dict(base, **{me["key"]: new})
        deltas[cat] = roto_points(after, me["key"]) - roto_points(base, me["key"])
    return deltas


def waiver_ideas(roster, fa, avgs, value, rows, me, wk_this, wk_next, per_day, today, next_mon, inj):
    """Add/drop pairs ranked by the roto points they're projected to win or lose
    through the end of next week, given your current ranks.

    Every add needs a drop: the 3 bench spots are full and IL slots don't count,
    so players on IL are never suggested as drops. Your five lowest-value non-IL
    players (bench included, whether or not they play today) are the drop
    candidates, and a pickup has to be close to them in long-run value.
    Injured pickups: Out (Yahoo or ESPN) are skipped; Q/GTD/DTD count for only
    part of their games."""
    days = (next_mon - today).days + 7
    horizon_pg = 10 * days  # about 10 player-games a day for every team
    proj = project(rows, horizon_pg)

    def games(p):
        code = team_code(p.get("editorial_team_abbr"))
        return wk_this.get(code, 0) + wk_next.get(code, 0)

    def avail(p):
        return AVAILABILITY.get(eff_status(p, inj), 1.0)

    droppable = sorted((p for p in roster if p.get("selected_position") not in IL_SLOTS
                        and int(p["player_id"]) in value), key=lambda p: value[int(p["player_id"])])[:5]
    pairs = []
    for drop in droppable:
        did = int(drop["player_id"])
        for add in fa:
            aid = int(add["player_id"])
            if aid not in avgs or eff_status(add, inj) in OUT_STATUSES:
                continue
            if value.get(aid, -99) < value[did] - 0.5:
                continue  # don't trade long-run value for a short-term bump
            deltas = swap_delta(rows, me, proj, avgs[aid], games(add) * avail(add),
                                avgs[did], games(drop) * avail(drop))
            net = sum(deltas.values())
            pairs.append((net, value.get(aid, 0) - value[did], add, drop, deltas))
    pairs.sort(key=lambda x: (x[0], x[1]), reverse=True)

    ideas, used = [], set()
    for net, vdiff, add, drop, deltas in pairs:
        if net <= 0 or len(ideas) == 3:
            break
        if add["player_id"] in used or drop["player_id"] in used:
            continue
        used |= {add["player_id"], drop["player_id"]}
        ideas.append({"add": add, "drop": drop, "net": net, "vdiff": vdiff,
                      "ups": {c: v for c, v in deltas.items() if v > 0},
                      "downs": {c: v for c, v in deltas.items() if v < 0},
                      "add_games": games(add), "drop_games": games(drop), "days": days,
                      "add_status": eff_status(add, inj)})
    return ideas


def open_il_slots(roster, positions):
    total_il = sum(int(info.get("count", 0)) for pos, info in positions.items() if pos in IL_SLOTS)
    return max(0, total_il - sum(1 for p in roster if p.get("selected_position") in IL_SLOTS))


def il_stash(pool, avgs, value, inj, open_il):
    """Injured free agents worth parking in an open IL slot (no drop needed).
    Yahoo decides IL eligibility from its own tag, so an ESPN-only Out doesn't count."""
    if not open_il:
        return []
    seen, out = set(), []
    for p in pool:
        pid = int(p["player_id"])
        il_ok = (p.get("status") or "").upper() in {"O", "INJ"} or IL_SLOTS & set(p.get("eligible_positions", []))
        if pid in seen or pid not in avgs or not il_ok:
            continue
        seen.add(pid)
        if value.get(pid, -99) <= 0:
            continue  # only players who'd help once healthy
        e = inj.get(norm_name(p["name"])) or {}
        out.append({"p": p, "value": value[pid], "status": eff_status(p, inj),
                    "ret": e.get("ret"), "note": e.get("note", "")})
    out.sort(key=lambda x: x["value"], reverse=True)
    return out[:3]


def recent_drops(activity, now):
    """{player name: drop time} for players dropped recently enough to still be on waivers."""
    out = {}
    for t in activity:
        if now - t["when"] > dt.timedelta(hours=RECENT_DROP_HOURS):
            continue
        for m in t["moves"]:
            if m["type"] == "drop":
                out.setdefault(m["player"], t["when"])
    return out


# ------------------------------------------------------------------ build (all data, one pass)
def build():
    today = dt.datetime.now(ET).date()
    lg, tm, lk = yahoo()
    roster = tm.roster(day=today)
    positions = lg.positions()
    rows = standings_table(lg, lk)
    me = next((r for r in rows if r["key"].endswith(f".t.{TEAM_ID}")), rows[0])

    games_today = espn_day(today)
    states = {c: g["state"] for c, g in games_today.items()}
    moves, _ = plan_lineup([dict(p) for p in roster], positions, states)
    shown_moves, plan_pos = classify_moves(roster, moves, positions)

    fa, shots = available_players(lg, lk)
    try:
        shots.update(roster_headshots(lg, lk))
    except Exception:  # headshots are a nicety; never fail the page over them
        log.warning("couldn't load roster headshots", exc_info=True)
    stash, stash_shots = stash_pool(lg, lk)
    shots.update(stash_shots)
    inj = espn_injuries()
    wk_this, wk_next, per_day, next_mon = schedule(today)

    ids = list(dict.fromkeys([int(p["player_id"]) for p in roster] + [int(p["player_id"]) for p in fa]
                             + [int(p["player_id"]) for p in stash]))
    avgs = season_avgs(lg, ids)
    value, per_cat = player_values(ids, avgs)
    plans = category_plans(rows, me, roster, avgs, per_cat, wk_this)
    try:
        activity = recent_transactions(lg)
    except Exception:
        log.warning("couldn't load transactions", exc_info=True)
        activity = []

    built = dt.datetime.now(TZ)
    open_il = open_il_slots(roster, positions)
    return {
        "today": today, "built": built, "roster": roster, "positions": positions,
        "rows": rows, "me": me, "games": games_today, "plan_pos": plan_pos,
        "moves": shown_moves, "fa": fa, "shots": shots, "inj": inj,
        "wk_this": wk_this, "wk_next": wk_next, "per_day": per_day, "next_mon": next_mon,
        "avgs": avgs, "value": value, "per_cat": per_cat, "plans": plans,
        "ideas": waiver_ideas(roster, fa, avgs, value, rows, me, wk_this, wk_next, per_day, today, next_mon, inj),
        "open_il": open_il, "stash": il_stash(stash + fa, avgs, value, inj, open_il),
        "drops": recent_drops(activity, built), "activity": activity,
    }


# ------------------------------------------------------------------ rendering helpers
def stat(v, cat):
    v = _num(v)  # Yahoo sends "-" when a player has no stats yet
    if v is None:
        return "–"
    return f"{v:.3f}".lstrip("0") if cat in PCT else f"{v:.1f}"


def total(v, cat):
    v = _num(v)
    if v is None:
        return "–"
    return f"{v:.3f}".lstrip("0") if cat in PCT else f"{v:,.0f}"


def badge(status):
    if not status:
        return ""
    kind = "out" if status in OUT_STATUSES else "q"
    return f'<span class="badge {kind}">{esc(status)}</span>'


def positions_of(p):
    return ", ".join(x for x in p.get("eligible_positions", []) if x not in NON_STARTING)


def player_cell(d, p, extra="", meta=None):
    url = d["shots"].get(int(p["player_id"]))
    img = (f'<img class="hs" src="{esc(url)}" alt="" width="32" height="40" loading="lazy" '
           f'referrerpolicy="no-referrer">' if url else '<span class="hs"></span>')
    meta = meta if meta is not None else f'{esc(p.get("editorial_team_abbr", ""))} · {esc(positions_of(p))}'
    return (f'<div class="pl">{img}<div><span class="name">{esc(p["name"])}</span>{extra}'
            f'<div class="sub">{meta}</div></div></div>')


def game_cell(d, code):
    g = d["games"].get(code)
    if not g:
        return '<span class="muted">No game</span>'
    vs = ("vs " if g["home"] else "@ ") + g["opp"]
    if g["state"] == "in":
        return f'<span class="live" title="Game in progress"></span>{esc(vs)} <span class="dim">{esc(g["detail"])}</span>'
    if g["state"] == "post":
        return f'{esc(vs)} <span class="muted">Final</span>'
    return f'{esc(vs)} <span class="dim">{esc(g["time"])}</span>'


def stat_heads():
    return "".join(f'<th class="num">{c}</th>' for c in CAT_NAMES)


def names(players):
    return ", ".join(p["name"] for p in players)


def pts_txt(v):
    return f"{v:+g}".replace("-", "−")


def delta_txt(i):
    parts = [f'{pts_txt(v)} {c}' for c, v in sorted(i["ups"].items(), key=lambda kv: -kv[1])]
    parts += [f'{pts_txt(v)} {c}' for c, v in sorted(i["downs"].items(), key=lambda kv: kv[1])]
    return ", ".join(parts)


def waiver_txt(d, p):
    when = d["drops"].get(p["name"])
    return (f'Dropped {when.strftime("%b %-d, %-I:%M %p")}, so he may still be on waivers. '
            'Check he shows as a free agent first' if when else "")


def stash_txt(d, s):
    a = d["avgs"].get(int(s["p"]["player_id"]), {})
    line = f'{stat(a.get("PTS"), "PTS")} PTS, {stat(a.get("3PTM"), "3PTM")} 3PTM, {stat(a.get("REB"), "REB")} REB a game'
    ret = f'ESPN expects him back around {s["ret"].strftime("%b %-d")}' if s["ret"] else "No return date from ESPN"
    note = s["note"].strip()
    if note and note[-1] not in ".!?":
        note += "."
    return f'{line}. {note + " " if note else ""}{ret}'.strip()


def games_compare(i):
    a, dr, ag, dg = i["add"]["name"], i["drop"]["name"], i["add_games"], i["drop_games"]
    if ag == dg:
        return f'Both have {ag} games through next week'
    return f'{a} has {ag} games through next week, {dr} has {dg}'


# ------------------------------------------------------------------ page
STATUS = {"gain": ("Close", "close"), "defend": ("Protect", "protect"), "safe": ("Safe", "safe"),
          "far": ("Far off", "far"), "hold": ("Hold", "hold")}
GROUPS = {"G": {"PG", "SG", "G"}, "F": {"SF", "PF", "F"}, "C": {"C"}}
VIEWS = [("dashboard", "Dashboard"), ("team", "My team"), ("players", "Free agents"),
         ("categories", "Categories"), ("league", "League")]
ICONS = {  # 24px line icons, one stroke weight
    "dashboard": '<rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/>'
                 '<rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/>',
    "team": '<circle cx="12" cy="12" r="8"/><path d="M4 12h16M12 4c2.5 2.2 3.5 5 3.5 8s-1 5.8-3.5 8M12 4c-2.5 2.2-3.5 5-3.5 8s1 5.8 3.5 8"/>',
    "players": '<circle cx="10" cy="8.5" r="3.5"/><path d="M3.5 19.5c.8-3.4 3.3-5.5 6.5-5.5s5.7 2.1 6.5 5.5M18 8v6M15 11h6"/>',
    "categories": '<path d="M5 20V11M10 20V5M15 20v-7M20 20V8"/>',
    "league": '<path d="M8 4h8v5a4 4 0 0 1-8 0V4zM8 6H5a3 3 0 0 0 3 4M16 6h3a3 3 0 0 1-3 4M12 13v4M8.5 20h7M10 17h4"/>',
    "close": '<path d="M6 6l12 12M18 6L6 18"/>',
}
OLD_PATHS = {"/categories": "categories", "/lineup": "team", "/players": "players",
             "/standings": "league", "/activity": "league"}


def icon(name, cls="ic"):
    return (f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def big_shot(url):
    """Yahoo headshot URLs wrap the full-size cutout; use it for cards and the panel."""
    i = (url or "").rfind("https://")
    return url[i:] if i > 0 else url


def img(d, p, cls):
    small = d["shots"].get(int(p["player_id"]))
    if not small:
        return f'<span class="{cls} noimg" aria-hidden="true"></span>'
    return (f'<img class="{cls}" src="{esc(big_shot(small))}" alt="" loading="lazy" referrerpolicy="no-referrer" '
            f'onerror="this.onerror=null;this.src=\'{esc(small)}\'">')


def standing(d):
    me = d["me"]
    rows = sorted(d["rows"], key=lambda r: -r["total"])
    others = [r for r in rows if r is not me]
    place = 1 + sum(1 for r in others if r["total"] > me["total"])
    tied = [r["name"] for r in others if r["total"] == me["total"]]
    if tied:
        head, short = f'Tied for {ordinal(place)} with {", ".join(tied)}', f'Tied {ordinal(place)}'
    elif place == 1 and others:
        head = f'1st, {me["total"] - others[0]["total"]:g} ahead of {others[0]["name"]}'
        short = "1st"
    elif others:
        above = min((r for r in others if r["total"] > me["total"]), key=lambda r: r["total"])
        head, short = f'{ordinal(place)}, {above["total"] - me["total"]:g} behind {above["name"]}', ordinal(place)
    else:
        head = short = ordinal(place)
    top = " · ".join(f'{r["name"]} {r["total"]:g}' for r in rows[:3])
    return head, short, top


def playing_today(d):
    return [p for p in d["roster"] if p.get("selected_position") not in IL_SLOTS
            and team_code(p.get("editorial_team_abbr")) in d["games"]]


def game_txt(d, p):
    g = d["games"].get(team_code(p.get("editorial_team_abbr")))
    if not g:
        return "No game today"
    vs = ("vs " if g["home"] else "@ ") + g["opp"]
    if g["state"] == "in":
        return f'{vs} · live, {g["detail"]}'
    if g["state"] == "post":
        return f'{vs} · final'
    return f'{vs} · {g["time"]}'


def group_of(p):
    pos = set(p.get("eligible_positions", []))
    return " ".join(k for k, v in GROUPS.items() if pos & v)


def tile(label, value, sub="", cls=""):
    return (f'<div class="tile {cls}"><div class="tl">{esc(label)}</div><div class="tv">{value}</div>'
            + (f'<div class="ts">{sub}</div>' if sub else "") + '</div>')


# ------------------------------------------------------------------ cards and panels
def card(d, p, view, extra=""):
    st = eff_status(p, d["inj"])
    il = p.get("selected_position") in IL_SLOTS
    pid = p["player_id"]
    return (f'<button type="button" class="card" data-pid="{pid}" data-pos="{group_of(p)}" '
            f'data-il="{1 if il else 0}" data-inj="{1 if st else 0}" aria-controls="panel-{view}">'
            f'<span class="cimg">{img(d, p, "cphoto")}{badge(st)}</span>'
            f'<span class="cname">{esc(p["name"])}</span>'
            f'<span class="csub">{esc(positions_of(p))} · {esc(p.get("editorial_team_abbr", ""))}</span>'
            f'<span class="cgame">{esc(game_txt(d, p)) if not il else "On IL"}</span>{extra}</button>')


def fit_bars(d, pid):
    rows = []
    for c in CAT_NAMES:
        z = d["per_cat"].get(c, {}).get(pid)
        if z is None:
            continue
        w = min(abs(z), 2.5) / 2.5 * 50
        side = "pos" if z >= 0 else "neg"
        left = 50 if z >= 0 else 50 - w
        rows.append(f'<div class="fit"><span class="fc">{c}</span><span class="fbar"><i class="{side}" '
                    f'style="left:{left:.1f}%;width:{w:.1f}%"></i></span><span class="fz">{z:+.1f}</span></div>')
    if not rows:
        return ""
    v = d["value"].get(pid)
    return (f'<div class="pblock"><div class="pbh"><span>Fit for your team</span>'
            + (f'<b>{v:+.1f}</b>' if v is not None else "") + f'</div>{"".join(rows)}'
            '<p class="foot">How far above (green) or below (red) an average player in this pool he is per game, '
            'by category. Percentages are weighted by attempts.</p></div>')


def panel(d, p, view):
    pid = int(p["player_id"])
    st = eff_status(p, d["inj"])
    e = d["inj"].get(norm_name(p["name"])) or {}
    code = team_code(p.get("editorial_team_abbr"))
    a = d["avgs"].get(pid, {})
    notes = []
    if st:
        ret = f' ESPN expects him back around {e["ret"].strftime("%b %-d")}.' if e.get("ret") else ""
        note = (e.get("note") or "").strip()
        if note and note[-1] not in ".!?":
            note += "."
        notes.append(f'<p class="pnote warn">Listed {esc(st)}. {esc(note)}{ret}</p>')
    if view == "team":
        cur = p.get("selected_position", BENCH)
        new = d["plan_pos"].get(p["player_id"], cur)
        slot = f'{esc(cur)} → <b>{esc(new)}</b> (suggested)' if new != cur else esc(cur)
        notes.append(f'<p class="pnote">Slot today: {slot}</p>')
    else:
        for i in d["ideas"]:
            if i["add"]["player_id"] == p["player_id"]:
                notes.append(f'<p class="pnote act">Best swap: drop <b>{esc(i["drop"]["name"])}</b>, '
                             f'{pts_txt(i["net"])} roto by the end of next week ({esc(delta_txt(i))}).</p>')
        for s in d["stash"]:
            if s["p"]["player_id"] == p["player_id"]:
                notes.append(f'<p class="pnote act">Can go straight into your open IL slot, no drop needed.</p>')
        w = waiver_txt(d, p)
        if w:
            notes.append(f'<p class="pnote warn">{esc(w)}.</p>')
        notes.append(f'<p class="pnote">{p.get("percent_owned", 0)}% owned in Yahoo leagues</p>')
    kv = "".join(f'<div><span>{c}</span><b>{stat(a.get(c), c)}</b></div>' for c in CAT_NAMES)
    return (f'<div class="panel-body" data-pid="{p["player_id"]}" hidden>'
            f'<div class="pphoto">{img(d, p, "pimg")}</div>'
            f'<h2 class="pname">{esc(p["name"])}{badge(st)}</h2>'
            f'<div class="ppos">{esc(positions_of(p))} · {esc(p.get("editorial_team_abbr", ""))}</div>'
            f'<div class="chips"><span class="chip">{esc(game_txt(d, p))}</span>'
            f'<span class="chip">{d["wk_this"].get(code, 0)} games left this week</span>'
            f'<span class="chip">{d["wk_next"].get(code, 0)} next week</span></div>'
            + "".join(notes)
            + f'<div class="pblock"><div class="pbh"><span>Season averages</span></div><div class="kv">{kv}</div></div>'
            + fit_bars(d, pid) + '</div>')


def grid_view(d, view, players, pills, tiles_html, after=""):
    cards = "".join(card(d, p, view) for p in players)
    panels = "".join(panel(d, p, view) for p in players)
    pills_html = "".join(f'<button type="button" class="pill{" on" if i == 0 else ""}" data-f="{f}">{esc(lbl)}</button>'
                         for i, (f, lbl) in enumerate(pills))
    return (f'<div class="tiles">{tiles_html}</div>'
            f'<div class="split"><div class="gridcol"><div class="pills" role="group" aria-label="Filter">{pills_html}</div>'
            f'<div class="grid">{cards}</div><p class="empty" hidden>No players match this filter.</p>{after}</div>'
            f'<aside class="panel" id="panel-{view}" aria-label="Player details">'
            f'<button type="button" class="pclose" aria-label="Close details">{icon("close")}</button>'
            f'{panels}</aside></div>')


# ------------------------------------------------------------------ views
def today_list(d):
    items = []
    if d["moves"]:
        for m in d["moves"]:
            items.append(("todo", f'Move <b>{esc(m["name"])}</b> {esc(m["old"])} → {esc(m["new"])}'
                                  f'<span class="why">{esc(m["why"])}</span>'))
    else:
        playing = playing_today(d)
        if playing:
            active = [p for p in playing if d["plan_pos"].get(p["player_id"], p.get("selected_position"))
                      not in NON_STARTING]
            extra = "" if len(active) == len(playing) else f'. {len(playing) - len(active)} sit for lack of a slot'
            items.append(("ok", f'Lineup set: {len(active)} of {plural(len(playing), "player")} with games '
                                f'{"is" if len(playing) == 1 else "are"} active{extra}'))
        else:
            items.append(("ok", "None of your players have games today"))
    for p in d["roster"]:
        if p.get("selected_position") in IL_SLOTS:
            continue
        st = eff_status(p, d["inj"])
        if st:
            playing = team_code(p.get("editorial_team_abbr")) in d["games"]
            why = ("Keep him out of an active slot" if st in OUT_STATUSES
                   else "Check news before tip-off" if playing else "No game today")
            items.append(("warn", f'<b>{esc(p["name"])}</b> is listed {esc(st)}<span class="why">{why}</span>'))
    me = d["me"]
    rivals = {r["key"] for r in d["rows"] if r is not me and abs(r["rank"] - me["rank"]) <= 3}
    since = d["built"] - dt.timedelta(days=1)
    for t in d["activity"]:
        if t["when"] < since:
            continue
        rm = [m for m in t["moves"] if m["team_key"] in rivals]
        if rm:
            what = ", ".join(f'{"added" if m["type"] == "add" else "dropped" if m["type"] == "drop" else m["type"]} '
                             f'{esc(m["player"])} ({esc(m["nba"])})' for m in rm)
            items.append(("info", f'<b>{esc(rm[0]["team"])}</b> {what}'
                                  f'<span class="why">{t["when"].strftime("%a %-I:%M %p")}</span>'))
    return "".join(f'<li class="{k}"><span class="mark" aria-hidden="true"></span><div>{h}</div></li>' for k, h in items)


def moves_list(d):
    rows = []
    for s in d["stash"]:
        p = s["p"]
        w = waiver_txt(d, p)
        rows.append(
            f'<a class="move" href="#players/{p["player_id"]}">{img(d, p, "mimg")}'
            f'<span class="mt">Add <b>{esc(p["name"])}</b> to IL<span class="why">{esc(stash_txt(d, s))}.'
            f'{" " + esc(w) + "." if w else ""} No drop needed now.</span></span>'
            f'<span class="mv">IL</span></a>')
    for i in d["ideas"]:
        a, dr = i["add"], i["drop"]
        w = waiver_txt(d, a)
        rows.append(
            f'<a class="move" href="#players/{a["player_id"]}">{img(d, a, "mimg")}'
            f'<span class="mt">Add <b>{esc(a["name"])}</b>, drop <b>{esc(dr["name"])}</b>'
            f'<span class="why">{esc(delta_txt(i))}. {esc(games_compare(i))}.'
            f'{" Listed " + esc(i["add_status"]) + ", so his games are discounted." if i["add_status"] else ""}'
            f'{" " + esc(w) + "." if w else ""}</span></span>'
            f'<span class="mv pos">{pts_txt(i["net"])} roto</span></a>')
    if not rows:
        return '<p class="muted pad">No pickup is projected to gain a roto point by the end of next week.</p>'
    return "".join(rows)


def track_html(c):
    vals = [v for v in c["all"] + [c["val"]] if v is not None]
    if not vals or c["val"] is None:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1

    def pos(v):
        return 2 + 96 * (v - lo) / span

    dots = "".join(f'<i style="left:{pos(v):.2f}%"></i>' for v in c["all"])
    label = f'{c["cat"]}: your total {total(c["val"], c["cat"])}. League range {total(lo, c["cat"])} to {total(hi, c["cat"])}'
    return (f'<div class="track-wrap"><span class="end">{total(lo, c["cat"])}</span>'
            f'<div class="track" role="img" aria-label="{esc(label)}">{dots}<b style="left:{pos(c["val"]):.2f}%"></b></div>'
            f'<span class="end">{total(hi, c["cat"])}</span></div>')


def cat_rows(d, detail=True):
    rows = []
    for c in d["plans"]:
        cat = c["cat"]
        label, cls = STATUS[c["status"]]
        if c["val"] is None:
            up, down = "–", ""
        else:
            up = ("Leading the league" if c["above"] is None else
                  f'+{gap_fmt(c["above"]["vals"][cat] - c["val"], cat)} to pass {esc(c["above"]["name"])}')
            down = "" if c["below"] is None else f'{gap_fmt(c["val"] - c["below"]["vals"][cat], cat)} ahead of {esc(c["below"]["name"])}'
        pts = "–" if c["pts"] is None else f'{c["pts"]:g}'
        more = [track_html(c)]
        if c["gain"]:
            more.append(f'<p><span class="lbl">To gain a point</span>{esc(c["gain"])}.</p>')
        if c["defend"]:
            more.append(f'<p><span class="lbl">To keep it</span>{esc(c["defend"])}.</p>')
        if c["leaders"]:
            more.append(f'<p><span class="lbl">Your best sources</span>{esc(names(c["leaders"]))}</p>')
        if c["drags"]:
            more.append(f'<p><span class="lbl">Pulling it down</span>{esc(names(c["drags"]))}</p>')
        fa_help = sorted((p for p in d["fa"] if int(p["player_id"]) in d["per_cat"].get(cat, {})
                          and eff_status(p, d["inj"]) not in OUT_STATUSES),
                         key=lambda p: d["per_cat"][cat][int(p["player_id"])], reverse=True)[:3]
        if fa_help and c["status"] in ("gain", "defend", "hold"):
            more.append(f'<p><span class="lbl">Free agents who help</span>{esc(names(fa_help))}</p>')
        summ = (f'<span class="cat">{esc(cat)}</span><span class="pts">{pts}<span class="of">/{len(d["rows"])}</span></span>'
                f'<span class="gaps"><span>{up}</span><span class="muted">{down}</span></span>'
                f'<span class="tag {cls}">{label}</span>')
        if detail:
            rows.append(f'<details class="crow"><summary>{summ}<span class="chev" aria-hidden="true"></span></summary>'
                        f'<div class="more">{"".join(more)}</div></details>')
        else:
            rows.append(f'<a class="crow flat" href="#categories">{summ}</a>')
    return "".join(rows)


def chase_note(d):
    chase = {}
    for c in d["plans"]:
        if c["above"] is not None and c["gain_games"] is not None and c["gain_games"] <= 1.5 * CLOSE_GAMES:
            chase.setdefault(c["above"]["key"], []).append(c)
    if not chase:
        return ""
    _, cats = max(chase.items(), key=lambda kv: len(kv[1]))
    if len(cats) < 2:
        return ""
    both = "both" if len(cats) == 2 else f"all {len(cats)}"
    return (f'<p class="chase"><b>{esc(cats[0]["above"]["name"])}</b> is just above you in '
            f'{esc(" and ".join(c["cat"] for c in cats))}. Passing them in {both} is worth +{len(cats)} roto points.</p>')


def view_dashboard(d):
    head, short, top = standing(d)
    playing = playing_today(d)
    active = [p for p in playing if d["plan_pos"].get(p["player_id"], p.get("selected_position")) not in NON_STARTING]
    n_moves = len(d["stash"]) + len(d["ideas"])
    close = [c["cat"] for c in d["plans"] if c["status"] == "gain"]
    tiles = (tile("Roto points", f'{d["me"]["total"]:g}', esc(head))
             + tile("Playing today", f'{len(active)}<small>/{len(playing)}</small>',
                    f'{plural(len(d["moves"]), "change")} needed' if d["moves"] else "Lineup set")
             + tile("Points within reach", str(len(close)), esc(", ".join(close)) or "None close")
             + f'<a class="tile accent" href="#moves"><span class="tico">{icon("players")}</span>'
               f'<span><span class="tv sm">{plural(n_moves, "move")}</span>'
               f'<span class="ts">worth making</span></span></a>')
    return (f'<div class="tiles">{tiles}</div><div class="cols">'
            f'<div class="col"><div class="box"><h2>Today</h2><ul class="status">{today_list(d)}</ul></div>'
            f'<div class="box" id="moves"><h2>Moves worth making</h2><div class="moves">{moves_list(d)}</div>'
            '<p class="foot pad">Projections run through the end of next week at every team\'s pace. Drop candidates are '
            'your five lowest-value players off IL, bench included. Make every move in the Yahoo app.</p></div></div>'
            f'<div class="col"><div class="box"><h2>Categories <a class="more-link" href="#categories">Details</a></h2>'
            f'{chase_note(d)}<div class="crows">{cat_rows(d, detail=False)}</div></div></div></div>')


def view_team(d):
    slot_order = {s: i for i, s in enumerate(
        [s for s in d["positions"] if s not in NON_STARTING] + ["BN", "IL", "IL+", "IR", "NA"])}
    roster = sorted(d["roster"], key=lambda p: (slot_order.get(
        d["plan_pos"].get(p["player_id"], p.get("selected_position", BENCH)), 99), p["name"]))
    non_il = [p for p in roster if p.get("selected_position") not in IL_SLOTS]
    il = len(roster) - len(non_il)
    il_cap = sum(int(i.get("count", 0)) for k, i in d["positions"].items() if k in IL_SLOTS)
    playing = playing_today(d)
    tiles = (tile("Roster", f'{len(non_il)}', f'plus {il} of {il_cap} IL')
             + tile("Playing today", str(len(playing)), "players with games")
             + tile("Open IL slots", str(d["open_il"]), "" if d["open_il"] else "IL is full"))
    if d["stash"]:
        s = d["stash"][0]["p"]
        tiles += (f'<a class="tile accent" href="#players/{s["player_id"]}"><span class="tico">{icon("players")}</span>'
                  f'<span><span class="tv sm">Stash {esc(s["name"].split()[-1])}</span>'
                  f'<span class="ts">on IL, no drop needed</span></span></a>')
    nm = d["next_mon"]
    counts = [d["per_day"].get(nm + dt.timedelta(i), 0) for i in range(7)]
    days = "".join(f'<div class="day{" light" if n <= 5 else (" heavy" if n >= 10 else "")}">'
                   f'<span>{(nm + dt.timedelta(i)).strftime("%a")}</span><b>{n}</b></div>' for i, n in enumerate(counts))
    after = (f'<div class="box sched"><h2>Next week, {nm.strftime("%b %-d")} to {(nm + dt.timedelta(6)).strftime("%b %-d")}</h2>'
             f'<div class="days">{days}</div><p class="foot pad">NBA games per night; light nights are the easiest to fill.</p></div>')
    pills = [("all", "All"), ("G", "Guards"), ("F", "Forwards"), ("C", "Centers"), ("il", "IL")]
    return grid_view(d, "team", roster, pills, tiles, after)


def view_players(d):
    pool, seen = [], set()
    for p in [s["p"] for s in d["stash"]] + sorted(d["fa"], key=lambda p: d["value"].get(int(p["player_id"]), -99),
                                                   reverse=True):
        if p["player_id"] not in seen:
            seen.add(p["player_id"])
            pool.append(p)
    best = next((p for p in pool if eff_status(p, d["inj"]) not in OUT_STATUSES), None)
    tiles = (tile("Available", str(len(pool)), "Yahoo's top free agents")
             + tile("Best fit", esc(best["name"].split()[-1]) if best else "–",
                    f'value {d["value"].get(int(best["player_id"]), 0):+.1f}' if best else "", "name")
             + tile("IL stash options", str(len(d["stash"])),
                    f'{plural(d["open_il"], "open slot")}'))
    pills = [("all", "All"), ("G", "Guards"), ("F", "Forwards"), ("C", "Centers"), ("inj", "Injured")]
    return grid_view(d, "players", pool, pills, tiles)


def view_categories(d):
    groups = []
    for status, word in (("gain", "Close"), ("defend", "Protect"), ("safe", "Safe")):
        cs = [c["cat"] for c in d["plans"] if c["status"] == status]
        groups.append(tile(word, str(len(cs)), esc(", ".join(cs)) or "None"))
    head = ('<div class="chead" aria-hidden="true"><span>Cat</span><span>Pts</span><span>Gap</span>'
            '<span>Status</span><span></span></div>')
    return (f'<div class="tiles">{"".join(groups)}</div><div class="box">{chase_note(d)}{head}'
            f'<div class="crows">{cat_rows(d)}</div><p class="foot pad">Tap a category for what it takes. Close and '
            'Protect mean a point could change hands within about two days of games.</p></div>')


def view_league(d):
    me = d["me"]

    def pts(v):
        return "" if v is None else f"{v:g}"

    roto = "".join(f'<tr class="{"me" if r is me else ""}"><td>{r["rank"]}. {esc(r["name"])}</td>'
                   f'<td class="num strong">{r["total"]:g}</td>'
                   + "".join(f'<td class="num">{pts(r["pts"][c])}</td>' for c in CAT_NAMES) + "</tr>" for r in d["rows"])
    totals = "".join(f'<tr class="{"me" if r is me else ""}"><td>{esc(r["name"])}</td><td class="num">{total(r["gp"], "GP")}</td>'
                     + "".join(f'<td class="num">{total(r["vals"][c], c)}</td>' for c in CAT_NAMES) + "</tr>"
                     for r in d["rows"])
    rivals = {r["key"] for r in d["rows"] if r is not me and abs(r["rank"] - me["rank"]) <= 3}
    feed = []
    for t in d["activity"]:
        lines = "".join(f'<div><span class="tx {esc(m["type"])}">{esc(m["type"])}</span> {esc(m["player"])} '
                        f'<span class="muted">{esc(m["nba"])}</span></div>' for m in t["moves"])
        team = next((m["team"] for m in t["moves"] if m["team"]), "")
        rival = '<span class="rival">Rival</span>' if any(m["team_key"] in rivals for m in t["moves"]) else ""
        feed.append(f'<li><div class="when">{t["when"].strftime("%b %-d, %-I:%M %p")}</div>'
                    f'<div class="team">{esc(team)}{rival}</div><div class="txs">{lines}</div></li>')
    feed_html = f'<ul class="feed">{"".join(feed)}</ul>' if feed else '<p class="muted pad">No recent transactions</p>'
    return (f'<div class="box"><h2>Roto points</h2><div class="scroll"><table><thead><tr><th>Team</th>'
            f'<th class="num">Pts</th>{stat_heads()}</tr></thead><tbody>{roto}</tbody></table></div></div>'
            f'<div class="box"><h2>Season totals</h2><div class="scroll"><table><thead><tr><th>Team</th>'
            f'<th class="num">GP</th>{stat_heads()}</tr></thead><tbody>{totals}</tbody></table></div></div>'
            f'<div class="box"><h2>Recent transactions</h2>{feed_html}'
            '<p class="foot pad">Rivals are the teams within 3 places of you.</p></div>')


def render(d, path="/"):
    head, short, top = standing(d)
    views = {"dashboard": view_dashboard, "team": view_team, "players": view_players,
             "categories": view_categories, "league": view_league}
    body = "".join(f'<section class="view" id="v-{k}" data-title="{esc(t)}"{"" if k == "dashboard" else " hidden"}>'
                   f'{views[k](d)}</section>' for k, t in VIEWS)
    nav = "".join(f'<a href="#{k}" data-view="{k}"{" aria-current=page" if k == "dashboard" else ""}>'
                  f'{icon(k)}<span>{esc(t)}</span></a>' for k, t in VIEWS)
    subs = {"%%TEAM%%": esc(d["me"]["name"]), "%%DATE%%": esc(d["today"].strftime("%a, %b %-d")),
            "%%STAND%%": esc(head), "%%SHORT%%": esc(short), "%%PTS%%": f'{d["me"]["total"]:g}', "%%TOP%%": esc(top),
            "%%NOW%%": esc(d["built"].strftime("%-I:%M %p")), "%%CACHE%%": str(CACHE_MIN), "%%NAV%%": nav, "%%BODY%%": body}
    out = PAGE
    for k, v in subs.items():
        out = out.replace(k, v)
    return out


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark"><meta name="theme-color" content="#0e1729">
<title>%%TEAM%% · %%STAND%%</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Geist+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{--bg:#0b1220;--rail:#0e1729;--card:#141f33;--raised:#1c2a43;--photo:#1d3156;--line:rgba(232,236,243,.08);
--line2:rgba(232,236,243,.17);--ink:#e8ecf3;--sec:#b0b9cb;--mut:#8f99ad;--act:#40c9a8;--actink:#04241d;
--actsoft:rgba(64,201,168,.13);--close:#8aabff;--closesoft:rgba(138,171,255,.13);--protect:#f2ab55;
--protectsoft:rgba(242,171,85,.13);--safe:#72d293;--safesoft:rgba(114,210,147,.12);--neg:#f4776f;
--negsoft:rgba(244,119,111,.15);--dot:rgba(232,236,243,.30);color-scheme:dark}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/22px Geist,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
::selection{background:var(--actsoft);color:var(--ink)}
a{color:var(--act);text-underline-offset:3px}
b,.strong{font-weight:600}.muted{color:var(--mut)}
.num,td.num,.pts,.when,.kv b,.fz,.mv,.day b,.track-wrap .end,.tv{font-family:"Geist Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
:focus-visible{outline:2px solid var(--act);outline-offset:2px;border-radius:8px}
[hidden]{display:none!important}
*{scrollbar-color:var(--raised) transparent}

.app{display:grid;grid-template-columns:232px minmax(0,1fr);min-height:100vh}
.rail{position:sticky;top:0;height:100vh;background:var(--rail);border-right:1px solid var(--line);padding:24px 12px 20px;display:flex;flex-direction:column}
.brand{font-size:19px;font-weight:600;letter-spacing:.01em;padding:0 12px 28px}
.rail nav{display:grid;gap:4px}
.rail nav a,.tabbar a{color:var(--sec);text-decoration:none}
.rail nav a{display:flex;align-items:center;gap:12px;padding:12px;border-radius:10px;transition:background-color 150ms,color 150ms}
.rail nav a:hover{background:var(--card);color:var(--ink)}
.rail nav a[aria-current]{background:var(--raised);color:var(--ink);font-weight:500}
[aria-current] .ic{color:var(--act)}
.ic{width:20px;height:20px;flex:none}
.railfoot{margin-top:auto;padding:0 12px;font-size:12px;line-height:18px;color:var(--mut)}

.main{padding:24px 28px 48px;min-width:0;max-width:1360px}
.top{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;margin-bottom:20px}
.top h1{margin:0;font-size:26px;line-height:32px;font-weight:600;letter-spacing:-.01em}
.top .meta{font-size:13px;color:var(--mut);margin-top:2px}
.stand{text-align:right}
.stand .big{white-space:nowrap;display:inline-flex;align-items:baseline;gap:8px;padding:6px 14px;border-radius:999px;background:var(--raised);font-size:15px}
.stand .big b{color:var(--act)}
.stand .stand-sub{display:block;font-size:12px;color:var(--mut);margin-top:6px}

.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 18px;min-width:0}
.tl{font-size:13px;color:var(--mut)}
.tv{font-size:34px;line-height:42px;font-weight:500;margin-top:4px;letter-spacing:-.02em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tv small{font-size:20px;color:var(--mut);font-weight:400}
.tile.name .tv{font-family:Geist,system-ui,sans-serif;font-weight:600;font-size:26px}
.ts{font-size:13px;line-height:18px;color:var(--sec);margin-top:2px}
.tile.accent{display:flex;align-items:center;gap:14px;color:var(--ink);text-decoration:none;transition:border-color 150ms}
.tile.accent:hover{border-color:var(--act)}
.tico{flex:none;display:grid;place-items:center;width:52px;height:52px;border-radius:14px;background:var(--act);color:var(--actink)}
.tico .ic{width:26px;height:26px}
.tv.sm{display:block;font:600 18px/24px Geist,system-ui,sans-serif;margin:0;letter-spacing:0}
.tile.accent .ts{display:block}

.split{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:16px;margin-top:20px;align-items:start}
.pills{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px}
.pill{appearance:none;font:500 12px/16px Geist,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;color:var(--sec);background:transparent;border:1px solid var(--line2);border-radius:999px;padding:10px 18px;cursor:pointer;transition:background-color 150ms,color 150ms,border-color 150ms}
.pill:hover{color:var(--ink);border-color:var(--sec)}
.pill.on{background:var(--raised);color:var(--ink);border-color:var(--act)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(156px,1fr));gap:10px}
.card{appearance:none;font:inherit;color:inherit;text-align:center;display:flex;flex-direction:column;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:0 0 14px;cursor:pointer;overflow:hidden;transition:border-color 150ms,transform 150ms}
.card:hover{border-color:var(--line2)}
.card.sel{border-color:var(--act);box-shadow:0 0 0 1px var(--act)}
.cimg{position:relative;display:block;width:100%;height:136px;background:radial-gradient(110% 85% at 50% 100%,var(--photo) 0%,var(--card) 72%)}
.cphoto{display:block;width:100%;height:100%;object-fit:contain;object-position:50% 100%}
.noimg{display:block;width:100%;height:100%}
.cimg .badge{position:absolute;top:8px;right:8px;margin:0}
.cname{font-weight:600;font-size:14px;line-height:20px;margin-top:10px;padding:0 8px}
.csub{font-size:12px;line-height:16px;color:var(--mut);padding:0 8px}
.cgame{font-size:12px;line-height:16px;color:var(--sec);margin-top:6px;padding:0 8px}
.empty{color:var(--mut);padding:24px 0}

.panel{position:sticky;top:24px;background:var(--card);border:1px solid var(--line);border-radius:16px;max-height:calc(100vh - 48px);overflow-y:auto;overscroll-behavior:contain}
.pclose{display:none}
.pphoto{height:230px;background:radial-gradient(100% 90% at 50% 100%,var(--photo) 0%,var(--card) 75%);border-bottom:1px solid var(--line)}
.pimg{display:block;width:100%;height:100%;object-fit:contain;object-position:50% 100%}
.panel-body{padding-bottom:18px}
.panel-body>*:not(.pphoto){margin-left:18px;margin-right:18px}
.pname{font-size:22px;line-height:28px;font-weight:600;margin-top:16px;margin-bottom:0}
.ppos{color:var(--act);font-size:14px;margin-top:2px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
.chip{font-size:12px;line-height:16px;color:var(--sec);background:var(--raised);border-radius:999px;padding:5px 10px}
.pnote{font-size:13px;line-height:19px;color:var(--sec);margin:10px 0 0}
.pnote.warn{color:var(--protect)}.pnote.act{color:var(--act)}
.pblock{border-top:1px solid var(--line);margin-top:16px;padding-top:14px}
.pbh{display:flex;justify-content:space-between;font-size:13px;color:var(--mut);margin-bottom:10px}
.pbh b{font-family:"Geist Mono",monospace;color:var(--ink)}
.kv{display:grid;grid-template-columns:repeat(4,1fr);gap:10px 8px}
.kv div{display:flex;flex-direction:column}.kv span{font-size:11px;color:var(--mut);letter-spacing:.04em}
.kv b{font-size:15px;font-weight:500}
.fit{display:grid;grid-template-columns:44px 1fr 40px;gap:10px;align-items:center;height:24px}
.fc{font-size:12px;color:var(--sec)}
.fbar{position:relative;height:8px;border-radius:4px;background:var(--raised)}
.fbar::after{content:"";position:absolute;left:50%;top:-3px;bottom:-3px;width:1px;background:var(--line2)}
.fbar i{position:absolute;top:0;bottom:0;border-radius:4px}
.fbar i.pos{background:var(--safe)}.fbar i.neg{background:var(--neg)}
.fz{font-size:12px;color:var(--sec);text-align:right}

.cols{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:16px;margin-top:20px;align-items:start}
.box{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px 18px;margin-bottom:16px}
.box h2{display:flex;justify-content:space-between;align-items:baseline;margin:0 0 8px;font-size:16px;line-height:24px;font-weight:600}
.more-link{font-size:13px;font-weight:500;text-decoration:none}
.foot{font-size:12px;line-height:18px;color:var(--mut);margin:12px 0 0}
.lbl{display:block;font-size:12px;color:var(--mut)}
.why{display:block;font-size:13px;line-height:19px;color:var(--mut);font-weight:400}
.status{list-style:none;margin:0;padding:0}
.status li{display:grid;grid-template-columns:10px 1fr;gap:12px;padding:9px 0;border-top:1px solid var(--line)}
.status li:first-child{border-top:0}
.status .mark{width:8px;height:8px;border-radius:4px;margin-top:7px;background:var(--mut)}
.status .ok .mark{background:var(--safe)}.status .todo .mark{background:var(--act)}.status .warn .mark{background:var(--neg)}
.moves .move{display:grid;grid-template-columns:44px minmax(0,1fr) auto;gap:12px;align-items:center;padding:10px 0;border-top:1px solid var(--line);color:inherit;text-decoration:none}
.moves .move:first-child{border-top:0}
.moves .move:hover .mt{color:var(--act)}
.mimg{width:44px;height:52px;border-radius:10px;background:var(--photo);object-fit:cover;object-position:50% 0}
.mv{font-size:13px;font-weight:500;color:var(--mut)}.mv.pos{color:var(--act)}

.chase{margin:0 0 12px;padding:10px 12px;border-radius:10px;background:var(--closesoft);font-size:14px;line-height:20px}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}
.chead,.crow>summary,.crow.flat{display:grid;grid-template-columns:48px 52px minmax(0,1fr) 92px 12px;gap:12px;align-items:center}
.crow.flat{grid-template-columns:48px 52px minmax(0,1fr) auto;color:inherit;text-decoration:none}
.chead{font-size:12px;color:var(--mut);padding:0 0 6px;border-bottom:1px solid var(--line)}
.crow{border-bottom:1px solid var(--line)}.crows>.crow:last-child{border-bottom:0}
.crow>summary,.crow.flat{padding:10px 0}
.crow .cat{font-weight:600}
.crow .pts{font-size:17px;font-weight:500}.of{font-size:12px;color:var(--mut);font-weight:400}
.gaps{display:flex;flex-direction:column;font-size:13px;line-height:18px;min-width:0}
.tag{justify-self:start;font-size:12px;font-weight:500;line-height:20px;padding:0 8px;border-radius:10px;background:var(--raised);color:var(--sec);white-space:nowrap}
.tag.close{background:var(--closesoft);color:var(--close)}.tag.protect{background:var(--protectsoft);color:var(--protect)}
.tag.safe{background:var(--safesoft);color:var(--safe)}
.crow:hover .cat{color:var(--act)}
.crow .more{padding:0 0 14px 60px;font-size:14px;color:var(--sec)}.more p{margin:8px 0 0}
.chev{width:8px;height:8px;border-right:1.5px solid var(--mut);border-bottom:1.5px solid var(--mut);transform:translateY(-3px) rotate(45deg);transition:transform 180ms cubic-bezier(.22,1,.36,1);justify-self:end}
details[open]>summary>.chev{transform:translateY(1px) rotate(225deg)}
.track-wrap{display:grid;grid-template-columns:auto 1fr auto;gap:10px;align-items:center;margin:4px 0 6px;font-size:11px;color:var(--mut)}
.track{position:relative;height:24px}
.track::before{content:"";position:absolute;left:0;right:0;top:50%;height:1px;background:var(--line2)}
.track i,.track b{position:absolute;top:50%;border-radius:50%;transform:translate(-50%,-50%)}
.track i{width:7px;height:7px;background:var(--dot)}
.track b{width:13px;height:13px;background:var(--act);box-shadow:0 0 0 3px var(--card);z-index:1}

.sched{margin-top:16px}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:6px}
.day{border:1px solid var(--line);border-radius:10px;padding:6px 4px;display:flex;flex-direction:column;align-items:center}
.day span{font-size:12px;color:var(--mut)}.day b{font-size:18px;line-height:26px;font-weight:500}
.day.light{border-color:var(--safe);background:var(--safesoft)}.day.heavy{background:var(--raised)}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;margin:0 -18px;padding:0 18px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{font-size:12px;color:var(--mut);font-weight:400}
th:first-child,td:first-child{position:sticky;left:0;background:var(--card);padding-left:0;z-index:1}
tr:last-child td{border-bottom:0}td.num,th.num{text-align:right}
tr.me td{background:var(--raised);font-weight:600}
.badge{display:inline-block;margin-left:8px;padding:0 5px;border-radius:5px;font:500 11px/16px "Geist Mono",monospace;vertical-align:2px}
.badge.out{background:var(--negsoft);color:var(--neg)}.badge.q{background:var(--protectsoft);color:var(--protect)}
.feed{list-style:none;margin:0;padding:0}
.feed li{display:grid;grid-template-columns:130px 1fr;gap:4px 12px;padding:10px 0;border-bottom:1px solid var(--line);font-size:14px}
.feed li:last-child{border-bottom:0}.feed .when{color:var(--mut);font-size:12px}.feed .team{font-weight:600}.feed .txs{grid-column:2}
.rival{margin-left:8px;font-size:11px;font-weight:500;padding:0 6px;border-radius:8px;background:var(--closesoft);color:var(--close)}
.tx{display:inline-block;width:40px;font:500 11px/16px "Geist Mono",monospace;color:var(--mut)}.tx.add{color:var(--safe)}.tx.drop{color:var(--neg)}
.tabbar,.scrim{display:none}

@media (max-width:1100px){.split{grid-template-columns:minmax(0,1fr) 300px}.cols{grid-template-columns:1fr}}
@media (max-width:900px){
.app{grid-template-columns:1fr}.rail{display:none}
.main{padding:18px 14px calc(88px + env(safe-area-inset-bottom))}
.top{align-items:flex-start}.top h1{font-size:22px;line-height:28px}.stand .stand-sub{display:none}
.tiles{grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}.tile{padding:12px}.tl,.ts{font-size:12px;line-height:16px}.tv{font-size:26px;line-height:32px}.tile.name .tv{font-size:18px;line-height:32px}.tv small{font-size:16px}
.tile.accent{grid-column:1/-1}
.split{grid-template-columns:1fr}
.grid{grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}
.panel{position:fixed;left:0;right:0;bottom:0;top:auto;max-height:86vh;border-radius:20px 20px 0 0;border-bottom:0;z-index:40;transform:translateY(105%);transition:transform 240ms cubic-bezier(.22,1,.36,1);padding-bottom:env(safe-area-inset-bottom)}
.panel.open{transform:none;box-shadow:0 -12px 40px rgba(0,0,0,.45)}
.pclose{display:grid;place-items:center;position:sticky;top:10px;margin:10px 10px -46px auto;width:36px;height:36px;border-radius:18px;border:0;background:var(--raised);color:var(--ink);z-index:2;cursor:pointer}
.pclose .ic{width:18px;height:18px}
.scrim{display:block;position:fixed;inset:0;background:rgba(3,7,15,.6);z-index:39}
.tabbar{display:grid;grid-template-columns:repeat(5,1fr);position:fixed;left:0;right:0;bottom:0;z-index:30;background:var(--rail);border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
.tabbar a{display:flex;flex-direction:column;align-items:center;gap:2px;font-size:11px;line-height:14px;padding:6px 0;border-radius:10px}
.tabbar a[aria-current]{color:var(--ink)}
.crow .more{padding-left:0}
.chead,.crow>summary{grid-template-columns:42px 44px minmax(0,1fr) auto 12px;gap:10px}
.crow.flat{grid-template-columns:42px 44px minmax(0,1fr) auto;gap:10px}
.chead span:nth-child(4){visibility:hidden}
.feed li{grid-template-columns:1fr}.feed .txs{grid-column:1}
.days{gap:4px}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<div class="app">
<aside class="rail"><div class="brand">%%TEAM%%</div><nav aria-label="Views">%%NAV%%</nav>
<div class="railfoot">Read-only Yahoo data, refreshed at most every %%CACHE%% minutes. Make every move in the Yahoo app.</div></aside>
<div class="main">
<header class="top"><div><h1 id="vtitle">Dashboard</h1>
<div class="meta">%%DATE%% · updated %%NOW%% · <a href="/refresh">Refresh</a></div></div>
<div class="stand"><span class="big"><b>%%SHORT%%</b>%%PTS%% pts</span><span class="stand-sub">%%TOP%%</span></div></header>
%%BODY%%
</div>
<nav class="tabbar" aria-label="Views">%%NAV%%</nav>
<div class="scrim" hidden></div>
</div>
<script>
(function(){
var mq=matchMedia("(max-width:900px)"),scrim=document.querySelector(".scrim"),title=document.getElementById("vtitle");
function closeSheet(){document.querySelectorAll(".panel.open").forEach(function(p){p.classList.remove("open")});scrim.hidden=true}
function select(view,pid,open){
  var v=document.getElementById("v-"+view);if(!v)return;var panel=v.querySelector(".panel");if(!panel)return;var found=false;
  v.querySelectorAll(".card").forEach(function(c){var on=c.dataset.pid===String(pid);c.classList.toggle("sel",on);c.setAttribute("aria-pressed",on);if(on)found=true});
  if(!found)return;
  panel.querySelectorAll(".panel-body").forEach(function(b){b.hidden=b.dataset.pid!==String(pid)});
  panel.scrollTop=0;
  if(open&&mq.matches){panel.classList.add("open");scrim.hidden=false;panel.querySelector(".pclose").focus()}
}
function route(){
  var parts=location.hash.slice(1).split("/"),view=parts[0]||"dashboard",anchor=null;
  if(!document.getElementById("v-"+view)){anchor=document.getElementById(view);view="dashboard"}
  document.querySelectorAll(".view").forEach(function(v){v.hidden=v.id!=="v-"+view});
  document.querySelectorAll("[data-view]").forEach(function(a){if(a.dataset.view===view)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current")});
  var v=document.getElementById("v-"+view);title.textContent=v.dataset.title;document.title=v.dataset.title+" · %%TEAM%%";
  closeSheet();
  if(parts[1]){select(view,parts[1],true);var c=v.querySelector(".card.sel");if(c)c.scrollIntoView({block:"nearest"})}
  else if(!mq.matches){var cur=v.querySelector(".card.sel")||v.querySelector(".card:not([hidden])");if(cur)select(view,cur.dataset.pid,false)}
  if(anchor)anchor.scrollIntoView();else if(!parts[1])window.scrollTo(0,0);
}
document.addEventListener("click",function(e){
  var c=e.target.closest(".card");
  if(c){var view=c.closest(".view").id.slice(2);select(view,c.dataset.pid,true);history.replaceState(null,"","#"+view+"/"+c.dataset.pid);return}
  var p=e.target.closest(".pill");
  if(p){var v=p.closest(".view"),f=p.dataset.f,n=0;
    v.querySelectorAll(".pill").forEach(function(x){x.classList.toggle("on",x===p);x.setAttribute("aria-pressed",x===p)});
    v.querySelectorAll(".card").forEach(function(k){var show=f==="all"||(f==="il"?k.dataset.il==="1":f==="inj"?k.dataset.inj==="1":k.dataset.pos.split(" ").indexOf(f)>=0);k.hidden=!show;if(show)n++});
    v.querySelector(".empty").hidden=n>0;return}
  if(e.target.closest(".pclose")||e.target===scrim)closeSheet();
});
document.addEventListener("keydown",function(e){if(e.key==="Escape")closeSheet()});
window.addEventListener("hashchange",route);route();
})();
</script>
</body></html>"""


# ------------------------------------------------------------------ server
class Cache:
    def __init__(self):
        self.data, self.at, self.err, self.lock = None, 0.0, None, threading.Lock()

    def _stale(self, force):
        age = time.time() - self.at
        return self.data is None or age > CACHE_MIN * 60 or (force and age > MIN_REFRESH_MIN * 60)

    def get(self, force=False):
        if self._stale(force):
            with self.lock:
                if self._stale(force):  # another request may have just rebuilt it
                    try:
                        self.data, self.at, self.err = build(), time.time(), None
                    except Exception as e:  # keep serving the last good data
                        log.exception("build failed")
                        self.err, self.at = str(e), time.time()
        return self.data


CACHE = Cache()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path.startswith("/refresh"):
            CACHE.get(force=True)
            back = OLD_PATHS.get(path[len("/refresh"):])
            self.send_response(303)
            self.send_header("Location", f"/#{back}" if back else "/")
            self.end_headers()
            return
        if path in OLD_PATHS:  # the old tabs are sections of the one page now
            self.send_response(302)
            self.send_header("Location", f"/#{OLD_PATHS[path]}")
            self.end_headers()
            return
        if path == "/index.html":
            path = "/"
        if path != "/":
            self.send_error(404)
            return
        d = CACHE.get()
        if d is None:
            body = f"<p>Couldn't load data from Yahoo: {esc(CACHE.err or 'unknown error')}</p>"
        else:
            try:
                body = render(d, path)
            except Exception as e:
                log.exception("render failed for %s", path)
                body = f"<p>This page failed to render: {esc(str(e))}</p>"
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)


def main():
    ap = argparse.ArgumentParser(description="DJB dashboard (read-only)")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--out", help="write one page to this file and exit")
    ap.add_argument("path", nargs="?", default="/", help="ignored; there is one page")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("yahoo_oauth", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(render(build(), args.path))
        print("wrote", args.out)
        return
    host = HOST or tailscale_ip()
    srv = http.server.ThreadingHTTPServer((host, PORT), Handler)
    log.info("Serving on http://%s:%d", host, PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
