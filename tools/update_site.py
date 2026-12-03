#!/usr/bin/env python3
"""Refresh the LiveMacroEval website from the Results pipeline outputs.

Run after the monthly data refresh (see the private Results/UPDATE_PIPELINE.md).
Rewrites docs/data/leaderboard.json and docs/data/series.json. The site
renders every number and every chart from those two files, so this is the only step.

IMPORTANT — this repo is public, the scoring inputs are not.
------------------------------------------------------------
The scoring overlay this reads lives under
`Results/market_surprise_capture_score/**/bloomberg_overlay/`, which the repo's
.gitignore deliberately excludes: it is derived from the Bloomberg ECOS survey
and FirstRateData ES futures bars, neither of which may be redistributed
(see DATA_SOURCES.md). So:

  * the overlay is read from a SEPARATE PRIVATE CHECKOUT, never from this repo;
  * only aggregate scores (point estimate, CI, event count) are written into
    the site — the same numbers the paper reports in Figure 2;
  * no row-level, per-release, or raw vendor value is ever copied here.

Point --results-root at your private Results/ checkout (or set
LIVEMACRO_RESULTS). Run check_release_safety.py before every push.

Usage
-----
    . /home/ruiyi/anaconda3/bin/activate && conda activate livemacro
    python tools/update_site.py --dry-run
    python tools/update_site.py \
        --overlay investing_overlay_0825 --periods-dir investing_overlay_0825_by_quarter \
        --theme-plots market_surprise_capture_score/step_15_5_scoring_by_theme/plots_0825 \
        --betting-dir continuous_returns_20260905/series \
        --window "Target reference periods Nov 2025 - Jul 2026" \
        --last-updated 2026-09-05

Since 2026-09-05 the published numbers carry a 24 h staleness cap everywhere:
the score drops a (model, release) whose latest nowcast is older than a day
(overlay `investing_overlay_0825_cap24h`, built by run_live_scoring_cap.py in
the private checkout), and LiveBetting bets at fixed slots one hour after the
agents' scheduled runs, skipping a slot whose latest nowcast is older than a day
(run_earnings_0905.py). The betting tabs are quarters, like the leaderboard.

The leaderboard's quarter tabs read `--periods-dir`, the by-period sibling of
the overlay written by score_by_period_<MMDD>.py in the private checkout. The
betting charts' quarter tabs are the `months` blocks in series.json (the key
name predates the switch to quarters), derived here from the same
continuous-returns CSVs as the cumulative curves.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

TOOLS = Path(__file__).resolve().parent         # <repo>/tools
REPO = TOOLS.parent                             # <repo>  (public)
SITE = REPO / "docs"                            # the published site

# The private working tree that holds the pipeline outputs and paper figures.
DEFAULT_RESULTS = Path(os.environ.get("LIVEMACRO_RESULTS", "/home/ruiyi/livemacro/Results"))
DEFAULT_FIGURES = Path(os.environ.get("LIVEMACRO_FIGURES", "/home/ruiyi/livemacro/Paper/figures"))

SCORING_SUBPATH = "market_surprise_capture_score/step_15_4_live_scoring"

# code arm -> display name shown on the site
MODEL_LABELS = {
    "gpt-5-search-api": "GPT-5",
    "qwen3-235b-a22b-instruct-2507": "Qwen3-235B",   # scored together with its OpenRouter successor (one model)
    "qwen3-next-80b-a3b-instruct": "Qwen3-80B",
    "arima_aic": "ARIMA",
    "gpt-5-search-api-reasoned": "GPT-5 (reasoned)",
    # Short names, by the model the arm runs now plus its configuration (user
    # decisions 2026-09-20). "w. tool" = Anthropic's financial-services plug-ins,
    # "w. multi-agent" = a Claude Code / Codex multi-agent team; every one of them
    # runs at medium reasoning effort. The page says so once, in a static
    # paragraph under the leaderboard (docs/index.html: it carries a link, and the
    # JSON notes are rendered as plain text).
    "claude-sonnet-4.5-api": "Sonnet 4.5",
    "claude-code-plain": "Sonnet 5",
    # the Claude Code agent arms changed model under one server arm id; the private
    # pipeline splits them at the switch (2026-09-04), so each model is its own arm
    "claude-code-agent": "Sonnet 4.5 w. tool",
    "claude-code-multiagent": "Sonnet 4.5 w. multi-agent",
    "claude-code-agent-sonnet5": "Sonnet 5 w. tool",
    "claude-code-multiagent-sonnet5": "Sonnet 5 w. multi-agent",
    "gpt-6-astra-codex-plain": "GPT-6 Astra",
    "gpt-6-astra-codex-agent": "GPT-6 Astra w. tool",
    "gpt-6-astra-codex-multiagent": "GPT-6 Astra w. multi-agent",
}
# A remark under an arm's name ON THE ALL-QUARTERS BOARD ONLY (user decisions
# 2026-09-20): it marks the arms that no longer run. A quarter tab needs none --
# a retired arm simply is not in the tabs after its last quarter -- but the
# all-quarters board lists every arm that ever ran, so it says which have
# stopped and, for a model line that moved on, what replaced them: the reader
# should see that Sonnet 5 took over from Sonnet 4.5, not that a model vanished.
# arm -> (last target month it nowcast, the model that replaced it or None). The
# replacement is the MODEL only ("Sonnet 5"), not the configuration: the note
# would otherwise repeat the row's own name and run over three lines. It reads
# "retired <month> and replaced by <model>", or "retired <month>".
# GPT-5 had no 2026-09 jobs; its August 2026 target completed with the Aug PCE
# release on 2026-09-30 (added on the 2026-10-01 refresh).
MODEL_NOTES = {
    "gpt-5-search-api": ("Aug 2026", "GPT-6 Astra"),
    "claude-sonnet-4.5-api": ("Aug 2026", "Sonnet 5"),
    "claude-code-agent": ("Aug 2026", "Sonnet 5"),
    "claude-code-multiagent": ("Aug 2026", "Sonnet 5"),
    "qwen3-next-80b-a3b-instruct": ("Jul 2026", None),    # its feed ended 2026-07-27; no successor
    # added 2026-12-03: the two plug-in arms were stopped on 2026-12-02 (owner's
    # decision, to save quota) while nowcasting the Nov 2026 target; no successor
    "claude-code-agent-sonnet5": ("Nov 2026", None),
    "gpt-6-astra-codex-agent": ("Nov 2026", None),
}


def model_note(arm: str) -> str:
    if arm not in MODEL_NOTES:
        return ""
    month, replacement = MODEL_NOTES[arm]
    return f"retired {month} and replaced by {replacement}" if replacement else f"retired {month}"


MODEL_KIND = {"arima_aic": "econ"}          # everything else defaults to "llm"


def _num(text) -> float | None:
    """A score cell as a float, or None when it holds no number.

    The LiveMacro Score (BDRC) needs a realised S&P 500 futures move for each
    release, and the futures bars are bought after the fact, so the newest
    releases always sit past their coverage for a while. An arm -- or a whole
    quarter -- whose every release is in that gap has scored events but an
    EMPTY BDRC cell. That is "no score yet", not zero, and it must neither crash
    the refresh nor reach the JSON as NaN (which browsers refuse to parse)."""
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# arms left off a table because they have no LiveMacro Score yet (printed by main)
UNSCORED: dict[str, set[str]] = {}


def _label(arm: str, table: dict, what: str, table_name: str) -> str:
    """Display name for an arm, or a hard stop.

    These two tables are hand-written because this repo must stand alone, so an
    arm added to the roster since the last refresh used to fall through
    `.get(arm, arm)` and be PUBLISHED UNDER ITS RAW PIPELINE ID. Nothing else
    catches that -- the id is a perfectly valid string everywhere downstream.
    The refresh pipeline fills both tables from its own roster before calling
    main(), so reaching this error means update_site.py was run by hand on data
    holding an arm it has never seen."""
    try:
        return table[arm]
    except KeyError:
        sys.exit(
            f"no {what} for the arm {arm!r}.\n"
            f"Add it to {table_name} in tools/update_site.py (and to DROPPED if it must "
            f"stay off the site),\nor let the refresh pipeline supply it "
            f"(Results/pipeline/7_site/run.py -> install_labels)."
        )


def model_label(arm: str) -> str:
    return _label(arm, MODEL_LABELS, "model label", "MODEL_LABELS")


def betting_label(arm: str) -> str:
    return _label(arm, BETTING_LABELS, "betting label", "BETTING_LABELS")

# GPT-5 (reasoned) is off the site (user decision 2026-09-03). The plug-in arm
# was dropped with it, to match Figure 2 of the paper (an n=11 outlier then); it
# is back since 2026-09-20 (user decision: every configuration of the Claude and
# GPT lines is shown).
DROPPED = {"gpt-5-search-api-reasoned"}

# Who is shown, by scored releases -- releases with an S&P 500 futures move --
# behind the arm's all-quarters LiveMacro Score (user decision 2026-09-20):
#   below MIN_SCORED_RELEASES      nowhere. A new arm's first few releases give a
#                                  score that is mostly noise.
#   from MIN_SCORED_RELEASES       in the quarter tabs (leaderboard and themes).
#   from MIN_SCORED_RELEASES_ALL   also on the ALL-QUARTERS tables, i.e. with more
#                                  than ten: on 2026-09-20 six arms with 6 releases
#                                  each would have taken the top six places of a
#                                  board whose other rows rest on 21 to 103.
# The rule is per arm, not per tab: an arm past the first line is shown in every
# quarter tab it has a score in, like the incumbents at the start of a quarter.
# Below a line the arm is simply not shown there yet; it appears by itself on a
# later refresh. The agent-design card needs MIN_SCORED_RELEASES from its shared
# release set.
MIN_SCORED_RELEASES = 5
MIN_SCORED_RELEASES_ALL = 11
TOO_FEW: dict[str, int] = {}        # arm -> scored releases; under the first line
TOO_FEW_ALL: dict[str, int] = {}    # under the second line only; both filled by main()


def _hidden(arm: str, all_quarters: bool = False) -> bool:
    return arm in DROPPED or arm in TOO_FEW or (all_quarters and arm in TOO_FEW_ALL)


def find_too_few(all_csv: Path, minimum: int, below: int | None = None) -> dict[str, int]:
    """Arms whose all-quarters score rests on fewer than `minimum` scored releases
    (and, with `below`, on at least `below`: the band between the two lines)."""
    out: dict[str, int] = {}
    with all_csv.open() as fh:
        reader = csv.DictReader(fh)
        col = "n_drc_events" if "n_drc_events" in (reader.fieldnames or []) else "n_events"
        for r in reader:
            n = int(_num(r[col]) or 0)
            if n < minimum and (below is None or n >= below):
                out[r["model"]] = n
    return out

# The arms that went live in June 2026 sit in the all-months table like every
# other arm (user decision 2026-09-03: the 0825 window covers their whole live
# span, so nothing is non-overlapping), in the month tabs for the months they
# have events, and simply absent from earlier months.

# Only these columns are ever read out of the overlay. Aggregates only.
COLS = ("model", "n_events", "BDRC_point", "BDRC_ci90_lo", "BDRC_ci90_hi")

FIGURES: list[str] = [
    # Empty since 2026-09-06: every figure on the site is drawn on the page
    # (Figure 1 inline SVG, charts and tables from docs/data/*.json). The list
    # stays as the single source of truth for check_release_safety.py's
    # allowlist; a PNG added here must exist under docs/assets/figures/ AND be
    # copied from --figures-root by this script. The Figure 1 icons under
    # assets/figures/pipeline/ are allowlisted by the checker itself.
]

# ---------------------------------------------------------------- themes ----
# LiveMacro Score restricted to each thematic block. Same BDRC metric as the
# headline table, so the two are directly comparable.
THEME_SUBPATH = "market_surprise_capture_score/step_15_5_scoring_by_theme/plots"
# The paper's Figure 3 was rendered from the pre-0709 backup, which is the
# frozen paper window. Pass --theme-plots to point at a newer run.
PAPER_THEME_PLOTS = "market_surprise_capture_score/_plots_backup_pre0709/step_15_5"

THEMES = [
    ("Production", "Supply & Production"),
    ("Inflation_Consumption_Services", "Demand & Inflation"),
    ("Labor_Market", "Labor Market"),
    ("Housing", "Housing"),
]

# --------------------------------------------------------------- betting ----
# Final cumulative LiveBetting return per model, per prediction market.
BETTING_SUBPATH = "polymarket_return"
PAPER_BETTING_DIR = "feb_mar_continuous_20260523"
BETTING_ANCHOR = "mar-anchor-claude-sonnet-4.5"

BETTING_MARKETS = [
    ("real_gdp_qoq", "Real GDP"),
    ("unemployment_rate", "Unemployment Rate"),
    ("cpi_yoy", "CPI"),
    # The 2026-08-31 run also produces nonfarm_payrolls_change; it is not
    # published (user decision 2026-09-03: no institutional nowcast to compare
    # against). A market whose CSV is absent is skipped with a printed note.
]
# Every market's tabs are quarters (2026-09-05); see _window_of. The Q1 GDP
# market is bet across a "feb" and a "mar" segment (the paper's split of one
# window) and the tab merges them, re-based once at the Feb shared start.
QUARTERLY_MARKETS = {"real_gdp_qoq"}   # kept for reference; _window_of no longer needs it

# Segment tags written by the continuous-returns scripts: three-letter target
# months, plus "q2" for the second-quarter GDP market.
MONTH_ABBR = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# The betting CSVs use their own arm names, distinct from the scoring ones.
BETTING_LABELS = {
    "gpt-5-search-api": "GPT-5",
    "claude-sonnet-4.5": "Sonnet 4.5",
    "qwen3-235b-a22b-instruct-2507": "Qwen3-235B",
    "qwen3-next-80b-a3b-instruct": "Qwen3-80B",
    "claude-code-plain": "Sonnet 5",
    # the Claude Code agent arms changed model under one server arm id; the private
    # pipeline splits them at the switch (2026-09-04), so each model is its own arm
    "claude-code-agent": "Sonnet 4.5 w. tool",
    "claude-code-multiagent": "Sonnet 4.5 w. multi-agent",
    "claude-code-agent-sonnet5": "Sonnet 5 w. tool",
    "claude-code-multiagent-sonnet5": "Sonnet 5 w. multi-agent",
    "gpt-6-astra-codex-plain": "GPT-6 Astra",
    "gpt-6-astra-codex-agent": "GPT-6 Astra w. tool",
    "gpt-6-astra-codex-multiagent": "GPT-6 Astra w. multi-agent",
    "bloomberg-consensus": "Bloomberg ECOS consensus",
    "fed-atlanta": "Atlanta Fed GDPNow",
    "fed-newyork": "NY Fed Staff Nowcast",
    "fed-stlouis": "St. Louis Fed Nowcast",
    "fed-forecast": "Cleveland Fed Nowcast",
    "fed-nowcast": "Chicago Fed CHURN",
}
# An arm joins a market's LiveBetting charts, tabs and table once its bets there
# span at least this many days, first bet to last (user decision 2026-09-20). A
# week of bets is a near-vertical stub at the right edge of a seven-month chart,
# and its "final" return sits in the table next to returns earned over the whole
# window: on 2026-09-20 six arms that had bet on the August CPI market for six
# days (Sep 5-11) would have taken four of the top six places. Held-off arms are
# printed by the run and appear by themselves once they pass the line.
BETTING_MIN_DAYS = 14
BETTING_HELD: dict[str, dict[str, float]] = {}   # market -> arm -> days so far (printed by main)

# Arms never drawn on the LiveBetting charts. Since 2026-11-02 LiveBetting shows
# the plain models only (user decision: "drop the with tool and with multi agent
# in the betting -- just the plain models"): the tool and multi-agent
# configurations are compared on the leaderboard and the agent-design card, and
# on the charts they doubled the line count. The Qwen arms are handled by the
# cutoff below rather than dropped.
BETTING_DROPPED: set[str] = {
    "claude-code-agent", "claude-code-multiagent",                    # Sonnet 4.5 w. tool / w. multi-agent
    "claude-code-agent-sonnet5", "claude-code-multiagent-sonnet5",    # Sonnet 5 w. tool / w. multi-agent
    "gpt-6-astra-codex-agent", "gpt-6-astra-codex-multiagent",        # GPT-6 Astra w. tool / w. multi-agent
}

# Both Qwen arms changed regime on 2026-07-05 -- a synchronised upstream change
# to their job (HAZARD 2 in the private UPDATE_PIPELINE.md) that moved every
# indicator at once. Bets from that date on are not a nowcasting signal: the
# June CPI window returned +2771% from an open-ended bucket, July unemployment
# +569%. So for these arms a window holding ANY bet on or after the cutoff is
# dropped, together with every later window, and the arm's cumulative curve
# ends with its last clean window. Earlier windows stay (user decision
# 2026-09-03: keep the past windows, drop only the broken ones). The betting
# run must therefore INCLUDE Qwen (plot_continuous_0905.py writes its series/
# with Qwen in); note that puts Qwen back into the Feb shared start, which it
# binds. With quarter windows this removes Qwen's Q2 on CPI and GDP (those Q2
# markets ran past 2026-07-05) and keeps it on unemployment.
BETTING_CUTOFF = {
    "qwen3-235b-a22b-instruct-2507": dt.datetime(2026, 7, 5),
    "qwen3-next-80b-a3b-instruct": dt.datetime(2026, 7, 5),
}
# Arms drawn in the quarter tabs but not on the cumulative "All quarters" chart
# (nor in its table): with the cutoff above a Qwen cumulative curve is built from
# its kept windows only, so it would stop with its last clean window while the
# others run on, and its "final" would not be comparable (user decision
# 2026-09-06, reverting the 2026-09-05 trial that showed it truncated). The
# quarter tabs are like-for-like windows, so Qwen stays there. The merged
# Qwen3-235B line (BETTING_RESUMES, below) is added here too while
# BETTING_RESUME_ON_CUMULATIVE is off.
BETTING_CUMULATIVE_HIDDEN: set[str] = set(BETTING_CUTOFF)

# A model and its successor are ONE LiveBetting line on one bankroll (user decision
# 2026-11-02: "first GPT-5 and then GPT-6, with 2 colors in one consecutive line";
# keep the charts to a few lines). Each line lists its members in order with the
# instant (UTC) from which a member's bets are the line's: the predecessor's bets
# before it, the successor's from it on, so where both bet the newer model's bets
# are used. The line is named after its newest member with bets in the view, and
# changes colour where the member changes (the curve's `parts`). A line with a
# single member present is that arm, untouched -- which keeps every drop before
# the September 2026 roster byte-identical. The Jul 5 cut above applies to the
# collaborator's Qwen export only, before the merge: the OpenRouter arm is the same
# model run on the project's servers, so its bets are the line's from Sep 5.
_ET = ZoneInfo("America/New_York")
BETTING_LINES: dict[str, tuple[tuple[str, dt.datetime | None], ...]] = {
    # the plain arms: the API arms retired on 2026-09-05 00:00 ET, when the
    # Codex / Claude Code plain arms started (2026-09-05 04:00 UTC)
    "gpt-6-astra-codex-plain": (("gpt-5-search-api", None),
                                ("gpt-6-astra-codex-plain", dt.datetime(2026, 9, 5, 4))),
    "claude-code-plain": (("claude-sonnet-4.5", None),
                          ("claude-code-plain", dt.datetime(2026, 9, 5, 4))),
    # the agent arms switched model at their 2026-09-04 00:00 ET rows (the private
    # pipeline's ARM_SPLITS instant). Inert while BETTING_DROPPED holds them (a
    # dropped arm's rows are never read); kept so the lines return whole if the
    # agent arms are ever drawn again.
    "claude-code-agent-sonnet5": (("claude-code-agent", None),
                                  ("claude-code-agent-sonnet5", dt.datetime(2026, 9, 4, 4))),
    "claude-code-multiagent-sonnet5": (("claude-code-multiagent", None),
                                       ("claude-code-multiagent-sonnet5", dt.datetime(2026, 9, 4, 4))),
    # one model (the score tables already score it as one arm): the export until
    # its Jul 5 cut, the OpenRouter arm from 2026-09-05
    "qwen3-235b-a22b-2507-openrouter": (("qwen3-235b-a22b-instruct-2507", None),
                                        ("qwen3-235b-a22b-2507-openrouter", dt.datetime(2026, 9, 5, 4))),
}
# the line takes the scored model's name: the score tables merge the two Qwen ids too
BETTING_LABELS.setdefault("qwen3-235b-a22b-2507-openrouter", "Qwen3-235B")
# Members that RESUME a line after an outage -- a stretch with no valid nowcasts
# -- rather than continuing it (user decision 2026-11-02). Qwen3-235B's valid
# results are the collaborator's export before its Jul 5 cut and the project's own
# OpenRouter run from Sep 5; the export ended on Jul 27, so the broken stretch is
# Jul 5 - 27 and the line has nothing valid until Sep 5. Such a member joins a
# market only once ITS OWN bets there span BETTING_MIN_DAYS, like any new arm (the
# line's earlier bets do not count towards it); until then the market shows the
# export alone, off the cumulative chart as before. Once it joins, the line is on
# the cumulative chart too, its outage drawn as a dashed bridge (null values in
# the curve) and named in the caption.
BETTING_RESUMES: set[str] = {"qwen3-235b-a22b-2507-openrouter"}
# ... but OFF on the cumulative chart for now (user, 2026-11-02: "the qwen dash looks
# too long for now"): with two months of OpenRouter bets the dashed outage spans
# most of the chart. A line holding a resuming member stays on the quarter tabs
# only until this is switched on, e.g. once the OpenRouter run is a few quarters
# long; the dashed bridge, the note and the validators are in place for that.
BETTING_RESUME_ON_CUMULATIVE = False
if not BETTING_RESUME_ON_CUMULATIVE:
    for _line, _members in BETTING_LINES.items():
        if any(a in BETTING_RESUMES for a, _t in _members):
            BETTING_CUMULATIVE_HIDDEN.add(_line)


def _et_day(ts: dt.datetime) -> dt.date:
    return ts.replace(tzinfo=dt.timezone.utc).astimezone(_ET).date()


def _line_note(members: list[tuple[str, dt.datetime | None]]) -> str:
    """'GPT-5 until Sep 4, 2026, then GPT-6 Astra' for the members a curve spans;
    'Qwen3-235B resumes Sep 5, 2026; dashed where it has no valid nowcasts' for a
    member that resumes the line after an outage."""
    out = []
    for (a, _t), (b, since) in zip(members, members[1:]):
        la, lb = betting_label(a), betting_label(b)
        if b in BETTING_RESUMES:
            first = _et_day(since)
            out.append(f"{lb} resumes {MONTH_NAMES[first.month - 1]} {first.day}, {first.year}; "
                       f"dashed where it has no valid nowcasts")
            continue
        if la == lb:
            continue
        last = _et_day(since) - dt.timedelta(days=1)
        out.append(f"{la} until {MONTH_NAMES[last.month - 1]} {last.day}, {last.year}, then {lb}")
    return "; ".join(out)


def _merge_line(rows_by_arm: dict[str, list[tuple]], line: str, where: str) -> None:
    """Replace a line's member arms in `rows_by_arm` by the line, in place.

    Rows are (x, segment, cumulative profit, cumulative invested, return %, ts,
    member). Each member keeps only its own rows in [its instant, the next
    member's), and its running totals are re-based so the line's bankroll is one
    continuous sum: profit = profit at the hand-over + the member's own profit
    since. The rows of the first member are returned as they came."""
    present = [(a, t) for a, t in BETTING_LINES[line] if rows_by_arm.get(a)]
    if len(present) < 2:
        return
    merged: list[tuple] = []
    base_p = base_i = 0.0
    for k, (arm, since) in enumerate(present):
        until = present[k + 1][1] if k + 1 < len(present) else None
        rows = sorted(rows_by_arm.pop(arm), key=lambda t: t[0])
        keep = [j for j, r in enumerate(rows)
                if (since is None or r[5] >= since) and (until is None or r[5] < until)]
        if not keep:
            continue
        if keep != list(range(keep[0], keep[-1] + 1)):
            sys.exit(f"{where}: {arm}'s bets in its part of the {line} line are not "
                     f"contiguous on the chart axis")
        ref_p, ref_i = (rows[keep[0] - 1][2], rows[keep[0] - 1][3]) if keep[0] else (0.0, 0.0)
        for j in keep:
            x, seg, p, i, ret, ts, _m = rows[j]
            if base_p == base_i == ref_p == ref_i == 0.0:
                merged.append(rows[j])
                continue
            pp, ii = base_p + (p - ref_p), base_i + (i - ref_i)
            merged.append((x, seg, pp, ii, pp / ii * 100.0, ts, arm))
        base_p, base_i = merged[-1][2], merged[-1][3]
    xs = [r[0] for r in merged]
    if xs != sorted(xs):
        sys.exit(f"{where}: the members of the {line} line interleave on the chart axis")
    rows_by_arm[merged[-1][6]] = merged


def _apply_editorial(path: str) -> None:
    """Pin the editorial settings of an earlier publication.

    Names, the dropped arms and the who-is-shown lines are decisions that change
    over time, while the private pipeline's regression must keep reproducing the
    site exactly as it was published from the 2026-08-25 data. It points
    LIVEMACRO_SITE_EDITORIAL at a JSON holding that era's settings; they are
    applied here, at import, so the gates that import this module
    (validate_months.py) see the same ones. Never set for a real refresh."""
    global MIN_SCORED_RELEASES, MIN_SCORED_RELEASES_ALL, BETTING_MIN_DAYS
    era = json.loads(Path(path).read_text())
    MODEL_LABELS.update(era.get("model_labels", {}))
    BETTING_LABELS.update(era.get("betting_labels", {}))
    if "model_notes" in era:
        MODEL_NOTES.clear()
        MODEL_NOTES.update({k: tuple(v) for k, v in era["model_notes"].items()})
    if "dropped" in era:
        DROPPED.clear()
        DROPPED.update(era["dropped"])
    # an era file without the key predates any LiveBetting drop (the set was empty
    # until 2026-11-02), so the arms it published are all drawn
    BETTING_DROPPED.clear()
    BETTING_DROPPED.update(era.get("betting_dropped", []))
    MIN_SCORED_RELEASES = era.get("min_scored_releases", MIN_SCORED_RELEASES)
    MIN_SCORED_RELEASES_ALL = era.get("min_scored_releases_all", MIN_SCORED_RELEASES_ALL)
    BETTING_MIN_DAYS = era.get("betting_min_days", BETTING_MIN_DAYS)


if os.environ.get("LIVEMACRO_SITE_EDITORIAL"):
    _apply_editorial(os.environ["LIVEMACRO_SITE_EDITORIAL"])


def _is_human(arm: str) -> bool:
    return arm.startswith("fed-") or arm == "bloomberg-consensus"


def read_themes(plots_root: Path, variant: str) -> dict:
    """One row per model, one score per theme. Aggregates only."""
    per_model: dict[str, list] = {}
    for key, _label in THEMES:
        table = plots_root / "plots_bloomberg_no_agent" / variant / key / "metric_ranking_table.csv"
        if not table.exists():
            sys.exit(f"theme table not found:\n  {table}\n"
                     "Pass --theme-plots at the directory holding plots_bloomberg_no_agent/.")
        with table.open() as fh:
            for r in csv.DictReader(fh):
                arm = r["model"]
                if _hidden(arm, all_quarters=True):
                    continue
                v = _num(r["BDRC"])
                if v is None:
                    UNSCORED.setdefault("themes (all quarters)", set()).add(arm)
                    continue
                # "or 0.0" collapses a rounded -0.0 to plain 0.0
                per_model.setdefault(arm, {})[key] = round(v, 3) or 0.0

    rows = []
    for arm, by_theme in per_model.items():
        scores = [by_theme.get(k) for k, _ in THEMES]
        if any(v is None for v in scores):
            continue
        rows.append({
            "name": model_label(arm),
            "kind": MODEL_KIND.get(arm, "llm"),
            "scores": scores,
        })
    # Order by mean score so the strongest all-round model leads.
    rows.sort(key=lambda r: -sum(r["scores"]) / len(r["scores"]))
    return {"columns": [label for _, label in THEMES], "rows": rows}


# ---------------------------------------------------------- agent design ----
# The "Tool and agent design" card: one base model and live protocol under three
# configurations, scored on ONE shared release set so the three are comparable
# with each other. Which configurations the card compares, the names they are
# presented under and the base model the caption names are editorial -- so they
# are declared here (and, for the refresh pipeline, in its config; step 7 checks
# the two agree).
#
# The three are the Claude line's configurations: the plain prompt (the control),
# the same with the financial plug-in, and the multi-agent team. The whole line
# moved from Sonnet 4.5 to Sonnet 5 together on 2026-09-04/05, so the card
# runs over its whole history (user decision 2026-09-20): a row is a SUCCESSION
# of arms -- the control was the API arm claude-sonnet-4.5-api until it retired
# and is claude-code-plain since -- and takes each release from the arm in force
# then. The pipeline writes the shared set (the releases all three reached with
# a fresh nowcast) and the three scores to the overlay's agent_design_bmsc.csv /
# agent_design_events.csv, with each row's succession; the older
# matched_new_arms_* tables are read only when those are absent (the 2026-08-25
# build). Rows are keyed by the arm now in force.
#
# The card is refreshed with everything else, but only when all three rows
# really do share one complete release set with a LiveMacro Score, of at least
# MIN_SCORED_RELEASES; otherwise the refresh STOPS and says so
# (`--keep-agent-design` publishes the card as it stands).
AGENT_DESIGN_BASELINE = "consensus baseline"
# Each row is named in full, and all three carry the SAME sub-label -- the base
# model, word for word as in the caption -- because that is the card's point
# (user decision 2026-09-20). The card has one tab per model line; the first is
# also written to the block's top level, which is what it held before the tabs.
AGENT_DESIGN_STUDIES = [
    {"key": "claude", "label": "Claude Sonnet",
     "rows": [("claude-code-multiagent-sonnet5", "plain prompt + multi-agent team"),
              ("claude-code-agent-sonnet5", "plain prompt + financial plug-in"),
              ("claude-code-plain", "plain prompt (control)")],
     "base_model": "Sonnet 4.5 until Sep 4, 2026, then Sonnet 5"},
    # GPT-6 Astra through Codex, on its own newest results (live since 2026-09-05/07)
    {"key": "codex", "label": "GPT-6 Astra",
     "rows": [("gpt-6-astra-codex-multiagent", "plain prompt + multi-agent team"),
              ("gpt-6-astra-codex-agent", "plain prompt + financial plug-in"),
              ("gpt-6-astra-codex-plain", "plain prompt (control)")],
     "base_model": "GPT-6 Astra"},
]


def agent_design_note(base_model: str) -> str:
    return (f"Same base model ({base_model}) and live protocol, scored on one shared set of "
            "releases reached by all three with a nowcast less than a day old, so the three "
            "configurations are comparable with each other.")


def read_agent_design(overlay_dir: Path) -> dict:
    """The agent-design card: one tab per study of AGENT_DESIGN_STUDIES, and the first
    tab's window / rows / note repeated at the top level."""
    tabs = [dict(key=st["key"], label=st["label"], **_read_agent_study(overlay_dir, st))
            for st in AGENT_DESIGN_STUDIES]
    first = tabs[0]
    return {"window": first["window"], "rows": first["rows"], "note": first["note"], "tabs": tabs}


def _read_agent_study(overlay_dir: Path, study: dict) -> dict:
    """Rows and window for one study, from its coverage-matched tables."""
    study_rows, base_model = study["rows"], study["base_model"]
    bmsc = overlay_dir / f"agent_design_{study['key']}_bmsc.csv"
    events = overlay_dir / f"agent_design_{study['key']}_events.csv"
    for f in (bmsc, events):
        if not f.exists():
            sys.exit(f"agent-design table not found:\n  {f}\n"
                     "It is written by the refresh's scoring step (3c', run_agent_design). "
                     "Pass --keep-agent-design to leave the published block untouched.")
    with bmsc.open() as fh:
        table = {r["model"]: r for r in csv.DictReader(fh)}
    scored = {m: v for m, r in table.items() if (v := _num(r["LiveMacro_BDRC_headline"])) is not None}
    # the card's claim: one shared, complete release set for every row
    sets = {arm: (table[arm].get("n_drc_events_headline"), table[arm].get("complete_headline"))
            for arm, _ in study_rows if arm in table}
    if len(sets) == len(study_rows) and (
            len(set(sets.values())) != 1 or next(iter(sets.values()))[1] != "True"):
        sys.exit("agent design: the three configurations do not share one complete release "
                 f"set in {bmsc.name} ((n events, complete) per arm: {sets}).\n"
                 "The card's claim is one shared set (see AGENT_DESIGN_STUDIES); leave it as published "
                 "(--keep-agent-design) or redefine the comparison.")
    shared = min((int(_num(n) or 0) for n, _ in sets.values()), default=0)
    if sets and shared < MIN_SCORED_RELEASES:
        sys.exit(f"agent design ({study['key']}): the shared release set holds {shared} scored releases, "
                 f"fewer than the {MIN_SCORED_RELEASES} an arm needs to be published (MIN_SCORED_RELEASES). "
                 "Pass --keep-agent-design to leave the card as published until it does.")
    rows = [{"name": AGENT_DESIGN_BASELINE, "score": 0.0,
             "note": "0 by construction", "kind": "human"}]
    for arm, name in study_rows:
        if arm not in scored:
            sys.exit(f"agent design: {arm} has no LiveMacro Score in {bmsc.name}. Either it left "
                     "the roster (update AGENT_DESIGN_STUDIES), or no release of the study's window "
                     "carries a futures move yet (--keep-agent-design publishes the card as it stands).")
        # "or 0.0" collapses a rounded -0.0 to plain 0.0
        rows.append({"name": name, "score": round(scored[arm], 3) or 0.0, "kind": "llm",
                     "model": base_model})
    # the page numbers the rows as a ranking, so they go out best first (the
    # declared order only breaks ties); the reference row leads
    rows[1:] = sorted(rows[1:], key=lambda r: -r["score"])
    rows[1]["best"] = True

    with events.open() as fh:
        used = [r for r in csv.DictReader(fh) if str(r["in_headline_window"]).lower() == "true"
                # dated by the releases the score counts: those with a futures move
                # (column written since drop 1001; older tables have none)
                and str(r.get("has_futures_move", "true")).lower() == "true"]
    if not used:
        sys.exit(f"agent design: no in_headline_window rows in {events.name}")
    lo = min(_parse_ts(r["release_datetime_et"]) for r in used)
    hi = max(_parse_ts(r["release_datetime_et"]) for r in used)
    span = (f"{MONTH_NAMES[lo.month - 1]} {lo.day} – {MONTH_NAMES[hi.month - 1]} {hi.day}, {hi.year}"
            if lo.year == hi.year else
            f"{MONTH_NAMES[lo.month - 1]} {lo.day}, {lo.year} – {MONTH_NAMES[hi.month - 1]} {hi.day}, {hi.year}")
    return {"window": f"Coverage-matched releases, {span}.", "rows": rows,
            "note": agent_design_note(base_model)}


def read_betting(betting_dir: Path) -> list[dict]:
    """Final cumulative return per arm, per market: the last point of each
    published cumulative curve, so the table and the chart cannot disagree."""
    return [{"label": m["label"],
             "rows": [dict({"name": c["name"], "kind": c["kind"], "ret": _final(c)},
                           **({"note": c["note"]} if c.get("note") else {}))
                      for c in m["series"]]}
            for m in read_betting_series(betting_dir)]


# ---------------------------------------------------------------- series ----
# The line charts are drawn on the page from data rather than shipped as PNGs,
# so they carry the site's own palette and type. What goes into series.json is
# deliberately COARSER than the pipeline's own output -- see check_release_safety
# for the caps that enforce it:
#   * betting curves are downsampled to ONE POINT PER DAY of stitched time and
#     rounded to 0.1pp. The underlying series is hourly.
#   * the case-study panels publish a SMOOTHED CURVE, not the raw nowcasts. A
#     Gaussian-kernel smooth of the 12-hourly means is a derived aggregate; the
#     per-hour records themselves stay private.
# Both are already public as PNGs in the paper; this changes precision, not kind.
SERIES_BETTING_STEP_DAYS = 1
CASE_STUDY_SUBPATH = "remove_outlier_and_plot/processed_final_analysis_data"
CASE_STUDY_ARM = "model_gpt-5-search-api"
CASE_STUDY_FILE = "2026-03_core_macroeconomic_conditions.csv"
CASE_STUDY_STEP_H = 12
CASE_STUDY_BANDWIDTH_H = 18.0   # Gaussian sigma, in hours
# Marker drawn on both panels: EVENT_TIME in render_paper_cpi_pce.py.
CASE_STUDY_EVENT = "2026-04-08T10:30"
# Same right edge as the paper's event-study figure. Without it the PCE panel
# runs to 2026-05-03, where a much larger end-April move dwarfs the 8 April
# shift the section is actually about -- the chart would then contradict the
# prose next to it.
CASE_STUDY_CLIP = "2026-04-20"
CASE_STUDY_PANELS = [
    ("cpi_yoy", "March 2026 CPI", "Year-over-year growth (%)"),
    ("pce_price_index_mom", "March 2026 PCE price index", "Month-over-month growth (%)"),
]


def _parse_ts(text: str):
    """Parse the pipeline's timestamp_local, which is mixed-format."""
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _segment_label(tag: str, first_bet: dt.datetime | None) -> tuple[str, str]:
    """('2026-02', 'Feb 2026') for a monthly tag; ('2026-Q2', 'Q2 2026') for 'q2'.

    The year is the bet year, or the one before when the target month is later
    in the calendar than the bet month (a December window bet in January)."""
    t = tag.lower()
    year = first_bet.year if first_bet else 0
    if t.startswith("q") and t[1:].isdigit():
        return f"{year}-Q{t[1:]}", f"Q{t[1:]} {year}"
    mnum = MONTH_ABBR.get(t)
    if mnum is None or not first_bet:
        return tag, tag
    if mnum > first_bet.month:
        year -= 1
    return f"{year}-{mnum:02d}", f"{MONTH_NAMES[mnum - 1]} {year}"


def _window_of(market_key: str, tag: str, first_bet: dt.datetime | None) -> tuple[str, str]:
    """The tab a segment belongs to: the QUARTER of its target month.

    2026-09-05: every market is tabbed by quarter, like the leaderboard (the
    monthly tabs were too volatile to read). A monthly market's Feb+Mar
    segments make Q1, Apr+May+Jun make Q2; a quarterly GDP market is its own
    quarter. The JSON key holding the tabs is still `months` so the release
    gate's schema is unchanged."""
    key, label = _segment_label(tag, first_bet)
    if "-Q" not in key and "-" in key:
        y, m = key.split("-")
        q = (int(m) - 1) // 3 + 1
        return f"{y}-Q{q}", f"Q{q} {y}"
    return key, label


def _curve(arm: str, cell: dict[int, tuple[float, float, str]]) -> dict:
    """One published curve from {day -> (x, value, member arm)}. A day with no
    bet carries the previous value forward: a cumulative return does not move
    without a new bet, so the line stays flat there rather than breaking (the
    breaks the earlier null-for-no-bet rendering drew were read as data gaps).

    A BETTING_LINES line whose curve spans two models also carries `parts` --
    the display name each stretch of `values` belongs to, from index `from` on,
    so the page can change the line's colour at the hand-over -- and a `note`
    naming the hand-over day."""
    days = sorted(cell)
    lo, hi = days[0], days[-1]
    values, owners = [], []
    last, owner = 0.0, cell[lo][2]
    for d in range(lo, hi + 1):
        if d in cell:
            last = round(cell[d][1], 1) or 0.0   # "or 0.0" turns -0.0 into 0.0
            owner = cell[d][2]
        values.append(last)
        owners.append(owner)
    # a member that resumes the line after an outage: the days between the last
    # bet before it and its own first bet hold no valid nowcast, so they are null
    # (the page bridges them with a dashed segment) rather than carried forward
    for j in range(1, len(owners)):
        if owners[j] in BETTING_RESUMES and owners[j - 1] != owners[j]:
            i = max(d for d in cell if d < lo + j) - lo
            for k in range(i + 1, j):
                values[k] = None
    out = {
        # a line's curve is named after the newest model in it: a quarter tab that
        # holds only the predecessor's bets shows the predecessor
        "name": betting_label(owners[-1]),
        "kind": "human" if _is_human(arm) else "llm",
        "start": lo,
        "values": values,
    }
    parts: list[dict] = []
    for i, m in enumerate(owners):
        name = betting_label(m)
        if not parts or parts[-1]["name"] != name:
            parts.append({"name": name, "from": i})
    if len(parts) > 1:
        out["parts"] = parts
    seen = list(dict.fromkeys(owners))
    if arm in BETTING_LINES and len(seen) > 1:
        note = _line_note([(a, t) for a, t in BETTING_LINES[arm] if a in seen])
        if note:
            out["note"] = note
    return out


def _final(curve: dict) -> float:
    return next((v for v in reversed(curve["values"]) if v is not None), 0.0)


def read_betting_series(betting_dir: Path) -> list[dict]:
    """Cumulative-return curves, one point per day of stitched time, plus the
    same bets re-based window by window for the month tabs.

    `stitched_x_days` is the x-axis the paper figure plots, so downsampling on
    it keeps the shape identical while cutting ~1,400 hourly points per market
    to a few dozen. Arms join the chart at their own first bet, so each series
    carries its own `start` offset rather than a shared x grid.

    A tab window is a target month, or a quarter on a quarterly market. Its
    curve re-bases each arm at the window's start:
        return = (profit - profit at window start) / (dollars bet since),
    so the tab shows the return on THAT window's bets alone, and the windows'
    profits and stakes add back up to the cumulative curve. The pipeline's
    stitched series is continuous across segments (each segment's first row is
    the previous last row plus one bet), so an arm's last row before the window
    IS its window-start total. Day 0 is the window's earliest kept bet (the
    shared start, the same instant for every arm), measured in real time; an
    arm that joins later starts at its own first day.
    """
    markets = []
    for key, label in BETTING_MARKETS:
        path = betting_dir / f"continuous_returns_{key}_{BETTING_ANCHOR}.csv"
        if not path.exists():
            print(f"  ! no continuous-returns CSV for {key} in {betting_dir.name}; "
                  "market skipped")
            continue
        rows_by_arm: dict[str, list[tuple]] = {}
        for r in csv.DictReader(path.open()):
            arm = r["model"]
            if arm in BETTING_DROPPED:
                continue
            ts = _parse_ts(r["datetime_utc"])
            if ts is None:
                sys.exit(f"{path.name}: unparseable datetime_utc {r['datetime_utc']!r}")
            rows_by_arm.setdefault(arm, []).append((
                float(r["stitched_x_days"]), r["segment"],
                float(r["cumulative_profit"]), float(r["cumulative_invested"]),
                float(r["cumulative_return_pct"]), ts, arm,
            ))
        # an arm with a cutoff loses the first window holding a bet at or
        # after it, and every window after that (the window is read off the
        # row's own timestamp, so no other arm's rows are needed)
        for arm, cutoff in BETTING_CUTOFF.items():
            rows = rows_by_arm.get(arm)
            if not rows:
                continue
            rows.sort(key=lambda t: t[0])
            wins = [_window_of(key, seg, ts)[0] for _x, seg, _p, _i, _r, ts, _m in rows]
            bad = next((i for i, (row, w) in enumerate(zip(rows, wins))
                        if row[5] >= cutoff), None)
            if bad is not None:
                first_bad = wins[bad]
                keep = [r for r, w in zip(rows, wins)
                        if wins.index(w) < wins.index(first_bad)]
                if keep:
                    rows_by_arm[arm] = keep
                else:
                    del rows_by_arm[arm]
        # a member that resumes a line after an outage joins this market only once
        # its own bets here span BETTING_MIN_DAYS (BETTING_RESUMES)
        for arm in BETTING_RESUMES:
            rows = rows_by_arm.get(arm)
            if rows:
                stamps = [row[5] for row in rows]
                span = (max(stamps) - min(stamps)).total_seconds() / 86400.0
                if span < BETTING_MIN_DAYS:
                    BETTING_HELD.setdefault(label, {})[arm] = round(span, 1)
                    del rows_by_arm[arm]
        # a model and its successor become one line (BETTING_LINES), after the cut
        # above and before the hold-off below, which then applies to the line
        for line in BETTING_LINES:
            _merge_line(rows_by_arm, line, path.name)
        # an arm whose kept bets span less than BETTING_MIN_DAYS is held off this
        # market for now (validate_months applies the same rule to the raw bets)
        for arm in list(rows_by_arm):
            stamps = [row[5] for row in rows_by_arm[arm]]
            span = (max(stamps) - min(stamps)).total_seconds() / 86400.0
            if span < BETTING_MIN_DAYS:
                BETTING_HELD.setdefault(label, {})[arm] = round(span, 1)
                del rows_by_arm[arm]
        # segments in chart order, each mapped to its tab window; a window
        # opens at the earliest kept bet any arm places in it
        seg_lo: dict[str, float] = {}
        seg_first: dict[str, dt.datetime] = {}
        for rows in rows_by_arm.values():
            for x, seg, _p, _i, _ret, ts, _m in rows:
                if seg not in seg_lo or x < seg_lo[seg]:
                    seg_lo[seg] = x
                if seg not in seg_first or ts < seg_first[seg]:
                    seg_first[seg] = ts
        seg_order = sorted(seg_lo, key=seg_lo.get)
        win_of: dict[str, str] = {}
        win_label: dict[str, str] = {}
        win_t0: dict[str, dt.datetime] = {}
        for seg in seg_order:
            wkey, wlabel = _window_of(key, seg, seg_first[seg])
            win_of[seg] = wkey
            win_label.setdefault(wkey, wlabel)
            if wkey not in win_t0 or seg_first[seg] < win_t0[wkey]:
                win_t0[wkey] = seg_first[seg]
        win_order = list(dict.fromkeys(win_of[seg] for seg in seg_order))

        cumulative: list[dict] = []
        by_win: dict[str, list[dict]] = {w: [] for w in win_order}
        day = dt.timedelta(days=SERIES_BETTING_STEP_DAYS)
        for arm, rows in rows_by_arm.items():
            rows.sort(key=lambda t: t[0])
            cell: dict[int, tuple[float, float, str]] = {}
            win_cells: dict[str, dict[int, tuple[float, float, str]]] = {}
            cur = None
            p0 = i0 = last_p = last_i = 0.0
            for x, seg, profit, invested, ret, ts, member in rows:
                d = int(x // SERIES_BETTING_STEP_DAYS)
                # last observation within the day wins
                if d not in cell or x > cell[d][0]:
                    cell[d] = (x, ret, member)
                w = win_of[seg]
                if w != cur:
                    # a new window: re-base on the running totals at its start
                    p0, i0, cur = last_p, last_i, w
                last_p, last_i = profit, invested
                bet = invested - i0
                if bet <= 0:
                    continue
                wret = (profit - p0) / bet * 100.0
                wd = int((ts - win_t0[w]) // day)
                wc = win_cells.setdefault(w, {})
                if wd not in wc or x > wc[wd][0]:
                    wc[wd] = (x, wret, member)
            if arm not in BETTING_CUMULATIVE_HIDDEN:
                cumulative.append(_curve(arm, cell))
            for w, wc in win_cells.items():
                by_win[w].append(_curve(arm, wc))

        cumulative.sort(key=lambda c: -_final(c))
        months = []
        for w in win_order:
            curves = by_win[w]
            if not curves:
                continue
            curves.sort(key=lambda c: -_final(c))
            months.append({"key": w, "label": win_label[w], "series": curves})
        markets.append({"key": key, "label": label,
                        "step_days": SERIES_BETTING_STEP_DAYS,
                        "series": cumulative, "months": months})
    return markets


def _gaussian_smooth(hours: list[float], values: list[float],
                     bandwidth: float) -> list[float]:
    """Kernel-smooth an irregular series. Pure stdlib on purpose: this module is
    imported by check_release_safety.py, which the pre-commit hook runs under the
    system python3, where scipy is not guaranteed."""
    out = []
    for h in hours:
        num = den = 0.0
        for hj, vj in zip(hours, values):
            w = math.exp(-0.5 * ((h - hj) / bandwidth) ** 2)
            num += w * vj
            den += w
        out.append(num / den if den else vj)
    return out


def read_case_study(results_root: Path) -> list[dict]:
    """Smoothed GPT-5 nowcast curves for the two case-study indicators.

    Reads the outlier-filtered mirror (`processed_final_analysis_data/`), bins to
    12-hourly means, then publishes the Gaussian-smoothed curve ONLY. The raw
    per-hour nowcasts are not published.
    """
    path = results_root / CASE_STUDY_SUBPATH / CASE_STUDY_ARM / CASE_STUDY_FILE
    if not path.exists():
        sys.exit(f"case-study CSV not found:\n  {path}\n"
                 "It is produced by remove_outlier_and_plot (Step 3).")
    by_var: dict[str, list[tuple[dt.datetime, float]]] = {}
    for r in csv.DictReader(path.open()):
        v = r.get("variable")
        if v not in {k for k, _l, _u in CASE_STUDY_PANELS}:
            continue
        ts = _parse_ts(r.get("timestamp_local", ""))
        try:
            val = float(r["value"])
        except (TypeError, ValueError):
            continue
        if ts is not None:
            by_var.setdefault(v, []).append((ts, val))

    panels = []
    step = dt.timedelta(hours=CASE_STUDY_STEP_H)
    for key, label, unit in CASE_STUDY_PANELS:
        clip = dt.datetime.strptime(CASE_STUDY_CLIP, "%Y-%m-%d")
        pts = sorted(pt for pt in by_var.get(key, []) if pt[0] <= clip)
        if not pts:
            sys.exit(f"case study: no rows for {key} in {path}")
        t0 = pts[0][0].replace(minute=0, second=0, microsecond=0)
        buckets: dict[int, list[float]] = {}
        for ts, val in pts:
            buckets.setdefault(int((ts - t0) / step), []).append(val)
        idx = sorted(buckets)
        hours = [i * CASE_STUDY_STEP_H for i in idx]
        means = [sum(buckets[i]) / len(buckets[i]) for i in idx]
        smooth = _gaussian_smooth(hours, means, CASE_STUDY_BANDWIDTH_H)
        panels.append({
            "key": key,
            "label": label,
            "unit": unit,
            "start": t0.isoformat(timespec="minutes"),
            "step_hours": CASE_STUDY_STEP_H,
            "event": CASE_STUDY_EVENT,
            "values": [round(v, 3) for v in smooth],
        })
    return panels


def _score_row(r: dict, where: str = "headline") -> dict | None:
    """The published row, or None for an arm with no LiveMacro Score yet (see _num)."""
    if any(_num(r[c]) is None for c in ("BDRC_point", "BDRC_ci90_lo", "BDRC_ci90_hi")):
        UNSCORED.setdefault(where, set()).add(r["model"])
        return None
    # no event count: the site publishes the score and its interval only
    # (user decision 2026-09-03)
    return {
        "name": model_label(r["model"]),
        "kind": MODEL_KIND.get(r["model"], "llm"),
        "score": round(float(r["BDRC_point"]), 3),
        "ci": [round(float(r["BDRC_ci90_lo"]), 3), round(float(r["BDRC_ci90_hi"]), 3)],
        # the standing note (MODEL_NOTES) belongs to the all-quarters board only
        "note": model_note(r["model"]) if where in ("headline", "all quarters") else "",
    }


def _lead(row: dict, text: str) -> None:
    """Mark the leading row, keeping any standing note it carries."""
    row["note"] = f"{text} · {row['note']}" if row["note"] else text


def _consensus_row(label: str) -> dict:
    # The consensus is 0 by construction and is not a row in the CSV.
    return {"name": label, "kind": "human", "score": 0.0,
            "ci": None, "note": "reference, 0 by construction"}


def read_scores(csv_path: Path, consensus_label: str,
                exclude: set[str] = frozenset()) -> list[dict]:
    if not csv_path.exists():
        sys.exit(
            f"scoring CSV not found:\n  {csv_path}\n\n"
            "This file is intentionally NOT in the public repo (see DATA_SOURCES.md).\n"
            "Point --results-root at your private Results/ checkout, e.g.\n"
            "  python tools/update_site.py --results-root /home/ruiyi/livemacro/Results"
        )

    rows = []
    with csv_path.open() as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in COLS if c not in (reader.fieldnames or [])]
        if missing:
            sys.exit(f"{csv_path} is missing expected columns: {missing}")
        for r in reader:
            if _hidden(r["model"], all_quarters=True) or r["model"] in exclude:
                continue
            row = _score_row(r)
            if row:
                rows.append(row)

    rows.sort(key=lambda x: -x["score"])
    if rows:
        _lead(rows[0], "leads the panel")
    rows.insert(0, _consensus_row(consensus_label))
    return rows


def _period_label(key: str) -> str:
    """'2026-Q1' -> 'Q1 2026'; '2026-03' -> 'Mar 2026'."""
    y, rest = key.split("-", 1)
    if rest.startswith("Q"):
        return f"{rest} {y}"
    return f"{MONTH_NAMES[int(rest) - 1]} {y}"


def _months_span(months: list[str]) -> str:
    """['2025-11', '2025-12'] -> 'Nov–Dec 2025'; ['2026-07'] -> 'Jul 2026'."""
    if not months:
        return ""
    def name(m):
        return MONTH_NAMES[int(m.split("-")[1]) - 1]
    y0, y1 = months[0].split("-")[0], months[-1].split("-")[0]
    if len(months) == 1:
        return f"{name(months[0])} {y0}"
    if y0 == y1:
        return f"{name(months[0])}–{name(months[-1])} {y0}"
    return f"{name(months[0])} {y0}–{name(months[-1])} {y1}"


def read_period_scores(period_dir: Path, consensus_label: str,
                       overlay_csv: Path) -> tuple[list[dict], list[dict]]:
    """(period panels, all-period rows) from the by-period sibling of the
    overlay (score_by_period_<MMDD>.py). Same columns and rounding as the
    headline; each panel is the same statistic on the releases whose
    reference month falls in that period. The newest panel is flagged as the
    quarter in progress when it does not yet hold three months, and any short
    panel says which months it covers.

    The all-period rows replace the overlay's own headline table on the site:
    they are identical for every arm except those with outage-frozen
    nowcasts, whose stale events the by-period run drops (metadata.json says
    which). That identity is asserted here, so a by-period run from a
    different overlay cannot be published against this one."""
    meta_path = period_dir / "metadata.json"
    if not meta_path.exists():
        sys.exit(f"by-period metadata not found:\n  {meta_path}\n"
                 "Run score_by_period_<MMDD>.py in the private checkout first, "
                 "or drop --periods-dir.")
    meta = json.loads(meta_path.read_text())
    group = meta.get("group", "quarter")
    csv_path = period_dir / f"final_vs_final_by_{group}_ci.csv"
    if not csv_path.exists():
        sys.exit(f"by-period CSV not found:\n  {csv_path}")
    need = ("model", "period") + COLS[1:]
    by_period: dict[str, list[dict]] = {}
    with csv_path.open() as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in need if c not in (reader.fieldnames or [])]
        if missing:
            sys.exit(f"{csv_path} is missing expected columns: {missing}")
        for r in reader:
            if _hidden(r["model"]):
                continue
            row = _score_row(r, r["period"])
            if row:
                by_period.setdefault(r["period"], []).append(row)

    # the all-period rows, checked against the overlay for every arm the
    # by-period run did not touch
    all_csv = period_dir / "final_vs_final_all_ci.csv"
    if not all_csv.exists():
        sys.exit(f"by-period all-rows CSV not found:\n  {all_csv}")
    stale = set(meta.get("stale_events_dropped", {}))
    overlay = {}
    with overlay_csv.open() as fh:
        for r in csv.DictReader(fh):
            overlay[r["model"]] = r
    all_rows = []
    with all_csv.open() as fh:
        for r in csv.DictReader(fh):
            m = r["model"]
            if m not in stale and m in overlay:
                for k in ("BDRC_point", "n_events"):
                    mine, theirs = _num(r[k]), _num(overlay[m][k])
                    if (mine is None) != (theirs is None) or (
                            mine is not None and abs(mine - theirs) > 1e-9):
                        sys.exit(f"{all_csv.name}: {m} {k}={r[k]} but the overlay says "
                                 f"{overlay[m][k]} -- by-period run and overlay disagree")
            if _hidden(m, all_quarters=True):
                continue
            row = _score_row(r, "all quarters")
            if row:
                all_rows.append(row)
    all_rows.sort(key=lambda x: -x["score"])
    if all_rows:
        _lead(all_rows[0], "leads the panel")
    all_rows.insert(0, _consensus_row(consensus_label))

    months_of = {p["key"]: p["months"] for p in meta.get("periods", [])}
    # a quarter whose every release is past the futures coverage has no scored
    # arm at all: no tab for it yet (it appears once the bars are in)
    keys = sorted(k for k in by_period if by_period[k])
    panels = []
    for i, key in enumerate(keys):
        rows = by_period[key]
        rows.sort(key=lambda x: -x["score"])
        _lead(rows[0], f"leads the {group}")
        rows.insert(0, _consensus_row(consensus_label))
        panel = {"key": key, "label": _period_label(key), "rows": rows}
        months = months_of.get(key, [])
        newest = i == len(keys) - 1
        if group == "quarter" and months and (newest or len(months) < 3):
            panel["covers"] = _months_span(months) + (" so far" if newest and len(months) < 3 else "")
        if newest and (group != "quarter" or len(months) < 3):
            panel["current"] = True
        panels.append(panel)
    return panels, all_rows


def read_period_themes(period_dir: Path, plots_root: Path, variant: str,
                       panels: list[dict]) -> tuple[list[dict], list[dict]]:
    """(theme rows, theme period panels) from the by-period run, which scores
    every theme with the same event rule and stale-event drop as the
    leaderboard. The all-period rows must reproduce the theme pipeline's own
    tables (step 15.5) for every arm the by-period run did not touch; that is
    asserted here. Panels mirror the leaderboard's (key, label, covers,
    current) so the two tab strips read the same."""
    meta = json.loads((period_dir / "metadata.json").read_text())
    group = meta.get("group", "quarter")
    csv_path = period_dir / f"final_vs_final_themes_by_{group}.csv"
    if not csv_path.exists():
        sys.exit(f"by-period theme CSV not found:\n  {csv_path}")
    stale = set(meta.get("stale_events_dropped", {}))
    scores: dict[tuple[str, str], dict[str, float]] = {}   # (period, model) -> theme -> BDRC
    with csv_path.open() as fh:
        for r in csv.DictReader(fh):
            v = _num(r["BDRC_point"])
            if v is None:
                UNSCORED.setdefault(f"themes {r['period']}", set()).add(r["model"])
                continue
            scores.setdefault((r["period"], r["model"]), {})[r["theme"]] = v
    # cross-check against the theme pipeline's tables
    for key, _label in THEMES:
        table = plots_root / "plots_bloomberg_no_agent" / variant / key / "metric_ranking_table.csv"
        if not table.exists():
            sys.exit(f"theme table not found:\n  {table}")
        with table.open() as fh:
            for r in csv.DictReader(fh):
                m = r["model"]
                mine = scores.get(("all", m), {}).get(key)
                if m in stale or mine is None or _num(r["BDRC"]) is None:
                    if m not in stale and (mine is None) != (_num(r["BDRC"]) is None):
                        sys.exit(f"themes: {m}/{key} has a score in only one of the by-period "
                                 f"run ({mine}) and the theme pipeline ({r['BDRC']!r})")
                    continue
                if abs(mine - float(r["BDRC"])) > 1e-6:
                    sys.exit(f"themes: {m}/{key} by-period {mine:.6f} differs from the theme "
                             f"pipeline's {float(r['BDRC']):.6f}")

    def rows_for(period: str) -> list[dict]:
        rows = []
        for (p, m), by_theme in scores.items():
            if p != period or _hidden(m, all_quarters=(period == "all")):
                continue
            vals = [by_theme.get(k) for k, _ in THEMES]
            if any(v is None for v in vals):
                continue
            rows.append({"name": model_label(m), "kind": MODEL_KIND.get(m, "llm"),
                         "scores": [round(v, 3) or 0.0 for v in vals]})
        rows.sort(key=lambda r: -sum(r["scores"]) / len(r["scores"]))
        return rows

    theme_panels = []
    for panel in panels:
        rows = rows_for(panel["key"])
        if not rows:
            continue
        tp = {"key": panel["key"], "label": panel["label"], "rows": rows}
        for k in ("covers", "current"):
            if k in panel:
                tp[k] = panel[k]
        theme_panels.append(tp)
    return rows_for("all"), theme_panels


def main() -> None:
    global MIN_SCORED_RELEASES, MIN_SCORED_RELEASES_ALL, BETTING_MIN_DAYS
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results-root", type=Path, default=DEFAULT_RESULTS,
                    help="private Results/ checkout holding the scoring overlays "
                         "(default: %(default)s, or $LIVEMACRO_RESULTS)")
    ap.add_argument("--figures-root", type=Path, default=DEFAULT_FIGURES,
                    help="private Paper/figures/ directory (default: %(default)s)")
    ap.add_argument("--overlay", default="bloomberg_overlay",
                    help="overlay dir under %s (default: %%(default)s)" % SCORING_SUBPATH)
    ap.add_argument("--window", default=None, help="override the headline window caption")
    ap.add_argument("--periods-dir", default=None,
                    help="by-period sibling of the overlay under %s, written by "
                         "score_by_period_<MMDD>.py; adds the quarter tabs to the "
                         "leaderboard. Omit to publish the all-quarters table only."
                         % SCORING_SUBPATH)
    ap.add_argument("--consensus-label", default="Bloomberg ECOS consensus",
                    help="name of the zero-by-construction reference row (default: "
                         "%(default)s -- the live months score against the Investing.com "
                         "calendar consensus, which is Bloomberg-derived and tracks ECOS "
                         "at 0.997 correlation in surprise units, so it keeps the name)")
    ap.add_argument("--betting-window", default=None,
                    help="override the LiveBetting window caption")
    ap.add_argument("--theme-plots", default=None,
                    help="dir holding plots_bloomberg_no_agent/, relative to --results-root "
                         "(default: the frozen paper backup %s; the live path is %s)"
                         % (PAPER_THEME_PLOTS, THEME_SUBPATH))
    ap.add_argument("--theme-variant", default="final_vs_final",
                    help="scoring variant subdir under the theme plots (default: %(default)s)")
    ap.add_argument("--betting-dir", default=None,
                    help="continuous-returns dir under %s (default: the frozen paper run %s)"
                         % (BETTING_SUBPATH, PAPER_BETTING_DIR))
    ap.add_argument("--skip-themes", action="store_true",
                    help="leave the themes/betting blocks in the JSON untouched")
    ap.add_argument("--keep-agent-design", action="store_true",
                    help="leave the agent-design card as published. By default it is rebuilt from "
                         "the overlay's agent_design_* tables, which refuses unless its three rows "
                         "share one complete release set with a LiveMacro Score")
    ap.add_argument("--min-scored-releases", type=int, default=MIN_SCORED_RELEASES,
                    help="an arm is shown (quarter tabs) once its all-quarters LiveMacro Score "
                         "rests on at least this many scored releases (default: %(default)s)")
    ap.add_argument("--min-scored-releases-all", type=int, default=MIN_SCORED_RELEASES_ALL,
                    help="... and on the all-quarters tables from this many (default: %(default)s)")
    ap.add_argument("--betting-min-days", type=float, default=BETTING_MIN_DAYS,
                    help="an arm joins a market's LiveBetting charts once its bets there span "
                         "this many days (default: %(default)s)")
    ap.add_argument("--skip-series", action="store_true",
                    help="leave docs/data/series.json (the line charts) untouched")
    ap.add_argument("--last-updated", default=None,
                    help="YYYY-MM-DD the RESULTS last moved. Defaults to today, which "
                         "is only right when this run actually refreshed the numbers -- "
                         "a cosmetic or chart-only run should pass the previous value, "
                         "or the page overstates how fresh the data is.")
    ap.add_argument("--next-update", default=None,
                    help="YYYY-MM-DD of the next refresh (default: last_updated + 30 days)")
    ap.add_argument("--skip-figures", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print the JSON, write nothing")
    args = ap.parse_args()

    if args.results_root.resolve() == (REPO / "Results").resolve():
        sys.exit(
            "refusing to read the public repo's own Results/ as the pipeline source.\n"
            "The scoring overlays are withheld from this repo by design; point\n"
            "--results-root at the private checkout instead."
        )

    out = SITE / "data/leaderboard.json"
    data = json.loads(out.read_text())

    csv_path = args.results_root / SCORING_SUBPATH / args.overlay / "bloomberg_final_vs_final_ci.csv"
    # who is shown at all: counted on the table the site publishes (the by-period
    # run's all-quarters rows when there is one, else the overlay's)
    MIN_SCORED_RELEASES = args.min_scored_releases
    MIN_SCORED_RELEASES_ALL = max(args.min_scored_releases_all, MIN_SCORED_RELEASES)
    BETTING_MIN_DAYS = args.betting_min_days
    counted = csv_path
    if args.periods_dir:
        all_csv = args.results_root / SCORING_SUBPATH / args.periods_dir / "final_vs_final_all_ci.csv"
        counted = all_csv if all_csv.exists() else csv_path
    if counted.exists():
        TOO_FEW.clear()
        TOO_FEW.update(find_too_few(counted, MIN_SCORED_RELEASES))
        TOO_FEW_ALL.clear()
        TOO_FEW_ALL.update(find_too_few(counted, MIN_SCORED_RELEASES_ALL, below=MIN_SCORED_RELEASES))
    data["headline"]["rows"] = read_scores(csv_path, args.consensus_label)   # overridden below
    data["headline"].pop("months", None)   # the pre-quarter key, never published again
    if args.periods_dir:
        panels, all_rows = read_period_scores(
            args.results_root / SCORING_SUBPATH / args.periods_dir, args.consensus_label,
            csv_path)
        data["headline"]["periods"] = panels
        data["headline"]["rows"] = all_rows
    else:
        data["headline"].pop("periods", None)
    # Record the overlay by name only. The absolute private path stays out of the
    # published JSON.
    data["headline"]["source"] = f"{SCORING_SUBPATH}/{args.overlay}/ (not redistributed)"
    if args.window:
        data["headline"]["window"] = args.window
    # The all-quarters board does not list every model: a newcomer is in the quarter
    # tabs until it has more than ten scored releases. Say so where the reader looks
    # -- in the table's header -- and name the newcomers under it, so nobody takes the
    # board for the whole roster (user decision 2026-09-20).
    data["headline"].pop("eligibility", None)
    if MIN_SCORED_RELEASES_ALL > 1:
        line = f"Models with more than {MIN_SCORED_RELEASES_ALL - 1} scored releases"
        window = data["headline"]["window"]
        if not window.startswith("Models with more than"):
            data["headline"]["window"] = f"{line} · {window[0].lower() + window[1:]}"
        waiting = sorted(model_label(a) for a in TOO_FEW_ALL if a not in DROPPED)
        data["headline"]["eligibility"] = (
            f"This board lists a model once it has more than {MIN_SCORED_RELEASES_ALL - 1} scored releases."
            + (f" Newer models are in the quarter tabs until then: {', '.join(waiting)}." if waiting else ""))

    if not args.keep_agent_design:
        agent = read_agent_design(csv_path.parent)
        data["agent_design"]["window"] = agent["window"]
        data["agent_design"]["rows"] = agent["rows"]
        data["agent_design"]["note"] = agent["note"]
        data["agent_design"]["tabs"] = agent["tabs"]

    if not args.skip_themes:
        theme_root = args.results_root / (args.theme_plots or PAPER_THEME_PLOTS)
        themes = read_themes(theme_root, args.theme_variant)
        data["themes"]["columns"] = themes["columns"]
        data["themes"]["rows"] = themes["rows"]
        data["themes"].pop("periods", None)
        if args.periods_dir:
            rows, theme_panels = read_period_themes(
                args.results_root / SCORING_SUBPATH / args.periods_dir, theme_root,
                args.theme_variant, data["headline"]["periods"])
            data["themes"]["rows"] = rows
            data["themes"]["periods"] = theme_panels

        betting_dir = args.results_root / BETTING_SUBPATH / (args.betting_dir or PAPER_BETTING_DIR)
        data["betting"]["markets"] = read_betting(betting_dir)
    if args.betting_window:
        data["betting"]["window"] = args.betting_window

    stamp = (dt.date.fromisoformat(args.last_updated) if args.last_updated
             else dt.date.today())
    data["last_updated"] = stamp.isoformat()
    data["next_update"] = args.next_update or (stamp + dt.timedelta(days=30)).isoformat()

    series = None
    if not args.skip_series:
        betting_dir = args.results_root / BETTING_SUBPATH / (args.betting_dir or PAPER_BETTING_DIR)
        series_path = SITE / "data/series.json"
        series = json.loads(series_path.read_text()) if series_path.exists() else {}
        series["_comment"] = (
            "Line-chart data for the site. Deliberately coarser than the pipeline: "
            "betting curves are one point per day of stitched time (the source is "
            "hourly); case-study panels are a Gaussian-smoothed curve, not the raw "
            "nowcasts. Aggregates only -- see tools/check_release_safety.py."
        )
        series["betting"] = {
            "note": data["betting"].get("note", ""),
            "window": data["betting"].get("window", ""),
            "markets": read_betting_series(betting_dir),
        }
        series["case_study"] = {
            "note": "GPT-5 nowcasts, Gaussian-smoothed. The marker is 10:30 ET, "
                    "8 April 2026.",
            "panels": read_case_study(args.results_root),
        }

    if args.dry_run:
        print(json.dumps({k: data[k] for k in ("headline", "themes", "betting")}, indent=2))
        if series is not None:
            print(json.dumps(series, indent=2)[:2000])
        return

    # allow_nan=False: a non-finite number must stop the refresh here, never be
    # written as NaN (browsers refuse to parse it and the page goes blank)
    out.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    print(f"wrote docs/data/leaderboard.json  ({len(data['headline']['rows'])} rows)")
    for table, line, name in ((TOO_FEW, MIN_SCORED_RELEASES, "not shown yet"),
                              (TOO_FEW_ALL, MIN_SCORED_RELEASES_ALL, "quarter tabs only, not on the all-quarters tables yet")):
        held = {a: n for a, n in sorted(table.items()) if a not in DROPPED}
        if held:
            print(f"  {name} (fewer than {line} scored releases): "
                  + ", ".join(f"{a} ({n})" for a, n in held.items()))
    for market, arms in sorted(BETTING_HELD.items()):
        print(f"  LiveBetting {market}: held off until their bets span {BETTING_MIN_DAYS:g} days: "
              + ", ".join(f"{a} ({d:g} d)" for a, d in sorted(arms.items())))
    for where, arms in sorted(UNSCORED.items()):
        print(f"  not shown in {where}: {sorted(arms)} -- no LiveMacro Score there yet (no scored "
              f"release with an S&P 500 futures move; for a theme table, not one in every theme)")

    if series is not None:
        sp = SITE / "data/series.json"
        sp.write_text(json.dumps(series, separators=(",", ":"), allow_nan=False) + "\n")
        mk = series["betting"]["markets"]
        n_cum = sum(len(s["values"]) for m in mk for s in m["series"])
        n_mon = sum(len(s["values"]) for m in mk for mo in m.get("months", [])
                    for s in mo["series"])
        n_case = sum(len(p["values"]) for p in series["case_study"]["panels"])
        print(f"wrote docs/data/series.json  ({sp.stat().st_size} bytes; "
              f"{n_cum} cumulative + {n_mon} month + {n_case} case-study points)")

    if not args.skip_figures:
        dest = SITE / "assets/figures"
        for name in FIGURES:
            src = args.figures_root / name
            if src.exists():
                shutil.copy2(src, dest / name)
            else:
                print(f"  ! missing figure, left as-is: {name}")
        print("refreshed docs/assets/figures/")

    print("\nrunning the release-safety check...")
    sys.stdout.flush()
    rc = subprocess.call([sys.executable, str(TOOLS / "check_release_safety.py")])
    if rc != 0:
        sys.exit("\nrefresh written, but docs/ is NOT safe to publish. Fix the above "
                 "before committing.")
    print(f"\nnext:\n  git add docs && git commit -m 'site: refresh "
          f"{data['last_updated']}' && git push")


if __name__ == "__main__":
    main()
