#!/usr/bin/env python3
"""European Handicap underdog selector (CLI only).

Usage:
    python handicap.py --league premierleague --handicap +2 --week current
    python handicap.py --league epl --handicap 2 --week all

Requires FOOTBALL_DATA_API_KEY in .env.

Gate: underdog defends well (≤1.6 gpg last 6) AND favourite rarely thrashes.
Table position / home-away do not block — if the dog can keep it tight, we take it.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from predict_feed import configure_api_from_env, load_dotenv

FOOTBALL_DATA_BASE = "https://api.football-data.org/v4"

# Finished / settled only — in-play stays.
ENDED_STATUSES = frozenset({"FINISHED", "AWARDED"})

LEAGUES = {
    "premierleague": {
        "code": "PL", "name": "Premier League", "tz": "Europe/London",
        "thrash_max": 0.25, "predict_league": "epl",
    },
    "epl": None,  # alias
    "pl": None,
    "championship": {
        "code": "ELC", "name": "Championship", "tz": "Europe/London",
        "thrash_max": 0.25, "predict_league": None,
    },
    "ucl": {
        "code": "CL", "name": "Champions League", "tz": "Europe/London",
        "thrash_max": 0.20, "predict_league": None,
    },
    "cl": None,
}
LEAGUES["epl"] = LEAGUES["premierleague"]
LEAGUES["pl"] = LEAGUES["premierleague"]
LEAGUES["cl"] = LEAGUES["ucl"]

DOG_DEFENSE_MAX_GPG = 1.6  # last 6 matches goals conceded per game
DOG_DEFENSE_GAMES = 6
# If the fav almost never thrashes, dog form can be leakier — still likely to cover +N
FAV_THRASH_SOFT_MAX = 0.10


def is_ended_match(match: dict) -> bool:
    """True only when the match is finished/settled. In-play is kept."""
    status = str(match.get("status") or "").upper()
    if status in ENDED_STATUSES:
        return True
    # Some feeds leave FT score after settle without a clean status
    if status not in ("SCHEDULED", "TIMED", "IN_PLAY", "PAUSED", "LIVE"):
        ft = (match.get("score") or {}).get("fullTime") or {}
        if ft.get("home") is not None and ft.get("away") is not None:
            return True
    return False


@dataclass
class TeamStats:
    id: int
    name: str
    position: Optional[int] = None
    played: int = 0
    thrash_wins: int = 0  # wins by ≥3 goals
    last6_conceded: list = field(default_factory=list)  # goals against, newest last

    @property
    def thrash_rate(self) -> Optional[float]:
        if self.played <= 0:
            return None
        return self.thrash_wins / self.played

    @property
    def defense_gpg(self) -> Optional[float]:
        if not self.last6_conceded:
            return None
        return sum(self.last6_conceded) / len(self.last6_conceded)


@dataclass
class Candidate:
    kickoff: datetime
    home: str
    away: str
    home_id: int
    away_id: int
    fav: str
    dog: str
    fav_id: int
    dog_id: int
    dog_home: bool
    fav_pos: Optional[int]
    dog_pos: Optional[int]
    dog_defense_gpg: Optional[float]
    fav_thrash_rate: Optional[float]
    passed: bool
    steps: dict  # step -> (ok, reason)
    # Predict.fun dog-side spread (Asian half-line closest to EH), if listed
    odds_line: Optional[float] = None  # e.g. 1.5 for dog +1.5
    odds_ask: Optional[float] = None   # Yes-prob / ask 0–1
    odds_decimal: Optional[float] = None
    match_status: str = ""
    fav_source: str = "table"  # "book" (predict.fun ML) | "table"
    fav_ml_ask: Optional[float] = None
    dog_ml_ask: Optional[float] = None


class FootballData:
    def __init__(self, api_key: str):
        self.api_key = api_key.strip()
        self.last_error: Optional[str] = None

    def _get(self, path: str) -> Optional[dict]:
        try:
            resp = requests.get(
                f"{FOOTBALL_DATA_BASE}{path}",
                headers={"X-Auth-Token": self.api_key, "accept": "application/json"},
                timeout=25,
            )
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            return None
        if resp.status_code != 200:
            self.last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            return None
        try:
            return resp.json()
        except Exception as e:
            self.last_error = f"JSON {type(e).__name__}: {e}"
            return None

    def standings(self, code: str) -> list[dict]:
        body = self._get(f"/competitions/{code}/standings")
        if not body:
            return []
        for block in body.get("standings") or []:
            if (block.get("type") or "").upper() == "TOTAL":
                return block.get("table") or []
        tables = body.get("standings") or []
        return (tables[0].get("table") or []) if tables else []

    def matches(
        self,
        code: str,
        date_from: date,
        date_to: date,
        status: str = "SCHEDULED,TIMED,IN_PLAY,PAUSED",
    ) -> list[dict]:
        """Live + not-started only. FINISHED/AWARDED are excluded by status (and again client-side)."""
        body = self._get(
            f"/competitions/{code}/matches"
            f"?dateFrom={date_from.isoformat()}&dateTo={date_to.isoformat()}"
            f"&status={status}"
        )
        rows = list((body or {}).get("matches") or [])
        return [m for m in rows if not is_ended_match(m)]

    def finished_matches(self, code: str, days_back: int = 120) -> list[dict]:
        end = date.today()
        start = end - timedelta(days=days_back)
        body = self._get(
            f"/competitions/{code}/matches"
            f"?dateFrom={start.isoformat()}&dateTo={end.isoformat()}&status=FINISHED"
        )
        return list((body or {}).get("matches") or [])


def week_bounds(tz_name: str, now: Optional[datetime] = None):
    tz = ZoneInfo(tz_name)
    now = now or datetime.now(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    else:
        now = now.astimezone(tz)
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday, monday + timedelta(days=7)


def parse_handicap(raw: str) -> int:
    """Parse '+2', '2', '+1.5' → integer European goals ahead for underdog (floor half-lines)."""
    text = (raw or "").strip().replace(" ", "")
    if not text:
        raise ValueError("empty handicap")
    if text[0] in "+-":
        sign = 1 if text[0] == "+" else -1
        text = text[1:]
    else:
        sign = 1
    value = float(text)
    # European whole-goal focus; half-lines map down (user wants +2 EH style)
    goals = int(abs(value))
    if goals < 1:
        raise ValueError("handicap must be at least 1")
    return sign * goals


def build_team_stats(standings: list[dict], finished: list[dict]) -> dict[int, TeamStats]:
    teams: dict[int, TeamStats] = {}
    for row in standings:
        team = row.get("team") or {}
        tid = team.get("id")
        if tid is None:
            continue
        tid = int(tid)
        teams[tid] = TeamStats(
            id=tid,
            name=str(team.get("name") or f"team-{tid}"),
            position=int(row.get("position") or 0) or None,
        )

    finished_sorted = sorted(finished, key=lambda m: m.get("utcDate") or "")
    for match in finished_sorted:
        score = (match.get("score") or {}).get("fullTime") or {}
        hg, ag = score.get("home"), score.get("away")
        if hg is None or ag is None:
            continue
        try:
            hg, ag = int(hg), int(ag)
        except (TypeError, ValueError):
            continue
        home = match.get("homeTeam") or {}
        away = match.get("awayTeam") or {}
        try:
            hid, aid = int(home.get("id")), int(away.get("id"))
        except (TypeError, ValueError):
            continue
        for tid, name in ((hid, home.get("name")), (aid, away.get("name"))):
            if tid not in teams:
                teams[tid] = TeamStats(id=tid, name=str(name or f"team-{tid}"))
        teams[hid].played += 1
        teams[aid].played += 1
        # thrash = win by ≥3
        if hg - ag >= 3:
            teams[hid].thrash_wins += 1
        if ag - hg >= 3:
            teams[aid].thrash_wins += 1
        # conceded
        teams[hid].last6_conceded.append(ag)
        teams[aid].last6_conceded.append(hg)

    for t in teams.values():
        t.last6_conceded = t.last6_conceded[-DOG_DEFENSE_GAMES:]
    return teams


def step_matchup_note(fav_pos: Optional[int], dog_pos: Optional[int], dog_home: bool) -> str:
    """Informational only — table/home no longer gate the pick."""
    loc = "H" if dog_home else "A"
    return f"dog P{dog_pos} ({loc}) vs fav P{fav_pos}"


def step_dog_defense(gpg: Optional[float]) -> tuple[bool, str]:
    """Dog keep-it-tight signal (can be waived when fav thrash is very low)."""
    if gpg is None:
        return False, "no last-6 conceded data"
    if gpg <= DOG_DEFENSE_MAX_GPG:
        return True, f"concedes {gpg:.2f}/g last {DOG_DEFENSE_GAMES} (≤{DOG_DEFENSE_MAX_GPG})"
    return False, f"concedes {gpg:.2f}/g last {DOG_DEFENSE_GAMES} (>{DOG_DEFENSE_MAX_GPG})"


def step_fav_thrash(rate: Optional[float], max_rate: float) -> tuple[bool, str]:
    """Favourite rarely blows teams out — main ‘can the dog cover?’ signal."""
    if rate is None:
        return False, "no fav thrash data"
    pct = rate * 100
    if rate <= max_rate + 1e-12:
        return True, f"thrash {pct:.0f}% (≤{max_rate*100:.0f}%)"
    return False, f"thrash {pct:.0f}% (>{max_rate*100:.0f}%)"


def defense_waived_by_thrash(thrash_rate: Optional[float]) -> bool:
    """Non-thrashing fav → dog still likely to cover even if a bit leaky."""
    return thrash_rate is not None and thrash_rate <= FAV_THRASH_SOFT_MAX + 1e-12


def classify_match(match: dict, teams: dict[int, TeamStats], cfg: dict) -> Optional[Candidate]:
    home = match.get("homeTeam") or {}
    away = match.get("awayTeam") or {}
    try:
        hid, aid = int(home.get("id")), int(away.get("id"))
    except (TypeError, ValueError):
        return None
    hs, aws = teams.get(hid), teams.get(aid)
    if not hs or not aws or hs.position is None or aws.position is None:
        return None

    raw_ko = match.get("utcDate") or ""
    try:
        kickoff = datetime.fromisoformat(raw_ko.replace("Z", "+00:00"))
    except ValueError:
        return None

    # Provisional fav/dog from table — overwritten by moneyline when available
    if hs.position < aws.position:
        fav, dog, fav_id, dog_id, dog_home = hs, aws, hid, aid, False
    elif aws.position < hs.position:
        fav, dog, fav_id, dog_id, dog_home = aws, hs, aid, hid, True
    else:
        # equal table — still emit; book label may break the tie later
        fav, dog, fav_id, dog_id, dog_home = hs, aws, hid, aid, False

    cand = Candidate(
        kickoff=kickoff,
        home=str(home.get("name") or hs.name),
        away=str(away.get("name") or aws.name),
        home_id=hid,
        away_id=aid,
        fav=fav.name,
        dog=dog.name,
        fav_id=fav_id,
        dog_id=dog_id,
        dog_home=dog_home,
        fav_pos=fav.position,
        dog_pos=dog.position,
        dog_defense_gpg=dog.defense_gpg,
        fav_thrash_rate=fav.thrash_rate,
        passed=False,
        steps={},
        match_status=str(match.get("status") or ""),
        fav_source="table",
    )
    apply_gates(cand, teams, cfg)
    return cand


def apply_gates(c: Candidate, teams: dict[int, TeamStats], cfg: dict) -> None:
    """Recompute defense/thrash gates from current fav/dog assignment.

    Pass if either:
      - dog defends well (≤1.6/g) — thrash can be high; dog still likely to cover, or
      - fav almost never thrashes (≤10%) — even a leakier dog can cover +N
    Hard thrash cap (league thrash_max) only blocks when defense is also weak.
    """
    fav = teams.get(c.fav_id)
    dog = teams.get(c.dog_id)
    if not fav or not dog:
        c.passed = False
        c.steps = {"fav_thrash": (False, "missing team stats")}
        return
    c.fav = fav.name
    c.dog = dog.name
    c.fav_pos = fav.position
    c.dog_pos = dog.position
    c.dog_defense_gpg = dog.defense_gpg
    c.fav_thrash_rate = fav.thrash_rate
    c.dog_home = c.dog_id == c.home_id

    defense = step_dog_defense(dog.defense_gpg)
    thrash = step_fav_thrash(fav.thrash_rate, cfg["thrash_max"])
    thrash_soft = defense_waived_by_thrash(fav.thrash_rate)

    # Leaky dog OK when fav rarely thrashes
    if (not defense[0]) and thrash_soft:
        defense = (
            True,
            f"{defense[1]}; waived — fav thrash ≤{FAV_THRASH_SOFT_MAX * 100:.0f}%",
        )
    # Tight dog OK even when fav thrash is above the hard cap
    if (not thrash[0]) and defense[0]:
        thrash = (
            True,
            f"{thrash[1]}; waived — dog defense ≤{DOG_DEFENSE_MAX_GPG}/g",
        )

    c.steps = {
        "fav_thrash": thrash,
        "dog_defense": defense,
        "note": (True, step_matchup_note(fav.position, dog.position, c.dog_home)),
    }
    # Either path is enough; hard thrash alone never blocks a solid dog
    c.passed = defense[0] or thrash_soft


def _asian_dog_line(eh_goals: int) -> float:
    """Map EH +N to nearest Predict.fun Asian dog line (half-goal). +2 → +1.5."""
    return max(0.5, abs(eh_goals) - 0.5)


def _moneyline_asks_from_cat(cat: dict, home_name: str, away_name: str, normalize_team_key, _outcome_yes_ask):
    """Return (home_ask, away_ask) from SPORTS_MONEYLINE markets, or (None, None)."""
    home_ask = away_ask = None
    hk = normalize_team_key(home_name)
    ak = normalize_team_key(away_name)
    for m in cat.get("markets") or []:
        if m.get("marketType") != "SPORTS_MONEYLINE":
            continue
        title = (m.get("title") or "").strip()
        team = m.get("team") or {}
        team_name = (team.get("name") or title or "").strip()
        if title.lower() == "draw" or team_name.lower() == "draw":
            continue
        ask = _outcome_yes_ask(m)
        if ask is None:
            continue
        tk = normalize_team_key(team_name)
        if tk and tk == hk:
            home_ask = ask
        elif tk and tk == ak:
            away_ask = ask
    return home_ask, away_ask


def attach_predict_book(
    candidates: list[Candidate],
    league_key: str,
    eh_goals: int,
    teams: dict[int, TeamStats],
) -> None:
    """Label fav/dog from predict.fun moneyline (book), then fill dog-spread odds."""
    cfg = LEAGUES.get(league_key) or {}
    predict_key = cfg.get("predict_league")
    if not predict_key or not candidates:
        return
    if not configure_api_from_env():
        return
    try:
        from sports.predict_sports import (
            decimal_odds_from_ask,
            fetch_category,
            fetch_no_ask,
            normalize_team_key,
            resolve_league_tag_id,
            _find_fav_minus_line_market,
            _iter_categories,
            _outcome_yes_ask,
            _teams_from_category,
        )
    except Exception:
        return

    target = _asian_dog_line(eh_goals)
    try:
        tag_id = resolve_league_tag_id(predict_key)
    except Exception:
        return

    index: dict[tuple[str, str], dict] = {}
    for cat in _iter_categories(tag_id):
        slug = (cat.get("slug") or "").strip()
        if not slug or slug.endswith("-more-markets") or slug.endswith("-player-props"):
            continue
        home, away = _teams_from_category(cat)
        if not home or not away:
            continue
        hk = normalize_team_key(home.name)
        ak = normalize_team_key(away.name)
        if hk and ak:
            index[(hk, ak)] = cat

    for c in candidates:
        cat = index.get((normalize_team_key(c.home), normalize_team_key(c.away)))
        if not cat:
            cat = index.get((normalize_team_key(c.away), normalize_team_key(c.home)))
        if not cat:
            continue

        home_ask, away_ask = _moneyline_asks_from_cat(
            cat, c.home, c.away, normalize_team_key, _outcome_yes_ask,
        )
        if home_ask is not None and away_ask is not None and abs(home_ask - away_ask) > 1e-9:
            # Higher Yes ask = market favourite (same rule as sports sim)
            if home_ask > away_ask:
                new_fav_id, new_dog_id = c.home_id, c.away_id
                c.fav_ml_ask, c.dog_ml_ask = home_ask, away_ask
            else:
                new_fav_id, new_dog_id = c.away_id, c.home_id
                c.fav_ml_ask, c.dog_ml_ask = away_ask, home_ask
            if (new_fav_id, new_dog_id) != (c.fav_id, c.dog_id):
                c.fav_id, c.dog_id = new_fav_id, new_dog_id
                apply_gates(c, teams, cfg)
            else:
                # same sides; still refresh names/pos from stats
                apply_gates(c, teams, cfg)
            c.fav_source = "book"

        slug = (cat.get("slug") or "").strip()
        more = fetch_category(f"{slug}-more-markets")
        if not more:
            continue
        fav_abbr = ""
        home_t, away_t = _teams_from_category(cat)
        for side in (home_t, away_t):
            if side and normalize_team_key(side.name) == normalize_team_key(c.fav):
                fav_abbr = side.abbreviation or ""
                break
        spread = _find_fav_minus_line_market(more, c.fav, line=target, fav_abbr=fav_abbr)
        if not spread:
            continue
        ask = fetch_no_ask(spread.market_id)
        if ask is None:
            continue
        c.odds_line = target
        c.odds_ask = ask
        c.odds_decimal = decimal_odds_from_ask(ask)


def select_fixtures(api: FootballData, league_key: str, week: str) -> tuple[list[dict], dict]:
    cfg = LEAGUES[league_key]
    code = cfg["code"]
    tz = cfg["tz"]
    now = datetime.now(ZoneInfo(tz))

    if week == "current":
        start, end = week_bounds(tz, now)
        date_from, date_to = start.date(), (end - timedelta(seconds=1)).date()
    else:
        # all upcoming from today out ~45 days
        date_from = now.date()
        date_to = date_from + timedelta(days=45)

    upcoming = api.matches(code, date_from, date_to)
    finished = api.finished_matches(code)
    standings = api.standings(code)
    return upcoming, {
        "cfg": cfg,
        "teams": build_team_stats(standings, finished),
        "date_from": date_from,
        "date_to": date_to,
    }


def _short_club(name: str) -> str:
    text = (name or "").replace(" FC", "").replace(" AFC", "")
    text = text.replace(" & Hove Albion", "").replace(" Hotspur", "")
    text = text.replace(" Wanderers", "").replace(" United", " Utd")
    return text


def _reject_summary(c: Candidate) -> str:
    """One short reason for the first failed gate."""
    failed = [(k, reason) for k, (ok, reason) in c.steps.items() if k != "note" and not ok]
    if not failed:
        return "—"
    key, _reason = failed[0]
    if key == "dog_defense":
        g = f"{c.dog_defense_gpg:.2f}" if c.dog_defense_gpg is not None else "?"
        return f"defense {g}/g"
    if key == "fav_thrash":
        t = f"{c.fav_thrash_rate * 100:.0f}%" if c.fav_thrash_rate is not None else "?"
        return f"thrash {t}"
    return key


def _fmt_odds(c: Candidate) -> str:
    bits = []
    if c.fav_source == "book" and c.fav_ml_ask is not None and c.dog_ml_ask is not None:
        bits.append(
            f"fav book {int(round(c.fav_ml_ask * 100))}¢ / dog {int(round(c.dog_ml_ask * 100))}¢"
        )
    else:
        bits.append("fav table")
    if c.odds_ask is not None and c.odds_line is not None:
        cents = int(round(c.odds_ask * 100))
        dec = f"{c.odds_decimal:.2f}" if c.odds_decimal else "?"
        bits.append(f"dog +{c.odds_line:g}  {cents}¢  ({dec})")
    else:
        bits.append("spread —")
    return "  ·  ".join(bits)


def _fmt_kickoff(c: Candidate) -> str:
    ko = c.kickoff.astimezone(timezone.utc).strftime("%a %d %b %H:%M")
    st = (c.match_status or "").upper()
    if st in ("IN_PLAY", "PAUSED", "LIVE"):
        return f"{ko}  [live]"
    return ko


def print_report(
    candidates: list[Candidate],
    handicap: int,
    league_key: str,
    week: str,
    meta: dict,
    hide_rejects: bool = False,
):
    cfg = meta["cfg"]
    line = f"+{abs(handicap)}" if handicap > 0 else str(handicap)
    picks = [c for c in candidates if c.passed]
    rejects = [c for c in candidates if not c.passed]

    print(f"{cfg['name']}  ·  underdog {line} EH  ·  {meta['date_from']} → {meta['date_to']}  ·  week={week}")
    print("Fav = predict.fun moneyline when listed, else table position")
    print(
        f"Gate: dog ≤{DOG_DEFENSE_MAX_GPG}/g  OR  fav thrash ≤{FAV_THRASH_SOFT_MAX*100:.0f}%  "
        f"(hard thrash ≤{cfg['thrash_max']*100:.0f}% only when defense is weak)"
    )
    print(f"{len(picks)} suitable  ·  {len(rejects)} rejected  ·  underdog gets the goals (not fav)")
    print()

    print(f"PICKS  (bet underdog {line})")
    print("-" * 64)
    if not picks:
        print("  none")
        print()
    for c in picks:
        loc = "H" if c.dog_home else "A"
        def_g = f"{c.dog_defense_gpg:.2f}" if c.dog_defense_gpg is not None else "?"
        thr = f"{c.fav_thrash_rate * 100:.0f}%" if c.fav_thrash_rate is not None else "?"
        src = "book" if c.fav_source == "book" else "table"
        print(f"  {_fmt_kickoff(c)}")
        print(f"  {_short_club(c.home)} vs {_short_club(c.away)}")
        print(f"  →  {_short_club(c.dog)} ({loc}) {line}  vs  {_short_club(c.fav)} (P{c.fav_pos}, {src})")
        print(f"     dog P{c.dog_pos}  ·  concede {def_g}/g  ·  fav thrash {thr}")
        print(f"     {_fmt_odds(c)}")
        print()

    if hide_rejects:
        return

    print("SKIPPED")
    print("-" * 64)
    if not rejects:
        print("  none")
        print()
        return
    for c in rejects:
        loc = "H" if c.dog_home else "A"
        def_g = f"{c.dog_defense_gpg:.2f}" if c.dog_defense_gpg is not None else "?"
        thr = f"{c.fav_thrash_rate * 100:.0f}%" if c.fav_thrash_rate is not None else "?"
        src = "book" if c.fav_source == "book" else "table"
        print(f"  {_fmt_kickoff(c)}")
        print(f"  {_short_club(c.home)} vs {_short_club(c.away)}")
        print(f"  →  {_short_club(c.dog)} ({loc}) {line}  vs  {_short_club(c.fav)} (P{c.fav_pos}, {src})")
        print(f"     dog P{c.dog_pos}  ·  concede {def_g}/g  ·  fav thrash {thr}")
        print(f"     {_fmt_odds(c)}")
        print(f"     skip: {_reject_summary(c)}")
        print()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="handicap",
        description=(
            "Select European Handicap picks where the UNDERDOG receives +N goals. "
            "Pick when the dog defends well and the fav rarely thrashes."
        ),
    )
    p.add_argument(
        "--league",
        required=True,
        help="premierleague|epl|championship|ucl",
    )
    p.add_argument(
        "--handicap",
        required=True,
        help="Underdog goals ahead, e.g. +2 or +3",
    )
    p.add_argument(
        "--week",
        default="current",
        choices=("current", "all"),
        help="current = this week; all = all upcoming (~45d)",
    )
    p.add_argument(
        "--hide-rejects",
        action="store_true",
        help="Only print suitable matches",
    )
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    load_dotenv()
    key = (os.environ.get("FOOTBALL_DATA_API_KEY") or "").strip()
    if not key:
        print("FOOTBALL_DATA_API_KEY required in .env", file=sys.stderr)
        return 1

    league_key = args.league.strip().lower().replace(" ", "").replace("_", "")
    if league_key not in LEAGUES or LEAGUES[league_key] is None:
        # resolve aliases already set; if still missing:
        if league_key not in LEAGUES:
            print(f"Unknown league {args.league!r}. Use: {', '.join(sorted(k for k,v in LEAGUES.items() if v))}",
                  file=sys.stderr)
            return 1

    try:
        handicap = parse_handicap(args.handicap)
    except ValueError as e:
        print(f"Invalid --handicap: {e}", file=sys.stderr)
        return 1
    if handicap < 0:
        print("Use positive underdog handicap (e.g. +2). Negative = fav laying goals.", file=sys.stderr)
        return 1

    api = FootballData(key)
    try:
        upcoming, meta = select_fixtures(api, league_key, args.week)
    except Exception as e:
        print(f"Failed to load fixtures: {e} ({api.last_error})", file=sys.stderr)
        return 1
    if api.last_error and not upcoming:
        print(f"football-data error: {api.last_error}", file=sys.stderr)
        return 1

    teams = meta["teams"]
    cfg = meta["cfg"]
    candidates = []
    for match in upcoming:
        if is_ended_match(match):
            continue
        c = classify_match(match, teams, cfg)
        if c:
            candidates.append(c)
    candidates.sort(key=lambda c: c.kickoff)
    attach_predict_book(candidates, league_key, abs(handicap), teams)

    print_report(
        candidates, handicap, league_key, args.week, meta,
        hide_rejects=args.hide_rejects,
    )

    if not candidates and not upcoming:
        print("No upcoming matches in window.")
    elif not candidates:
        print("Matches found but none classifiable (missing standings?).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
