"""AI 诊断 API：把「规则历史结构 + 本场逻辑证据 + 市场定价」打包后交给 LLM，
按固定推理框架输出诊断，结果落库缓存。

路由：
- GET  /api/ai-diagnosis/evidence/{match_id}   查看证据包（调试/透明化）
- GET  /api/ai-diagnosis/day?date=            当日已诊断列表（前端打标记）
- POST /api/ai-diagnosis/batch?date=&force=&rebuild=  当日批量生成（后台任务）
- GET  /api/ai-diagnosis/status               批量进度
- GET  /api/ai-diagnosis/{match_id}           读取缓存
- POST /api/ai-diagnosis/{match_id}?force=    生成/重新生成
"""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from datetime import date as date_cls, datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.ai.diagnosis import (
    PROMPT_VERSION,
    LLMError,
    LLMNotConfigured,
    build_system_prompt,
    chat,
    evidence_block,
    llm_config,
    parse_pick,
    pick_hit,
    render_evidence,
)
from app.api.value_analysis import _pl_f, _pl_legs_range, _pl_line_sq, _query_matches
from app.db.database import async_session, get_db
from app.db.models import (
    AiDiagnosis,
    HeadToHead,
    Injury,
    JczqPlayOddsSnapshot,
    League,
    Match,
    Team,
    ValueAnalysisSnapshot,
)
from app.predictor.models.value_analysis import actual_hhad

router = APIRouter(prefix="/api/ai-diagnosis", tags=["ai_diagnosis"])
_BJ = timezone(timedelta(hours=8))

# 批量任务进度（进程内状态，重启清零；仅用于前端轮询）
_BATCH: dict = {"running": False, "date": None, "total": 0, "done": 0, "failed": 0, "last_error": None}

_MARGIN_KEYS = ["+4及以上", "+3", "+2", "+1", "0", "-1", "-2及以下"]
_HH_CN = {"home": "让胜", "draw": "让平", "away": "让负"}

# 规则样本窗口：默认与界面「近90天」一致；样本不足时自动补到近180天
_WINDOW_PRIMARY = 90
_WINDOW_FALLBACK = 180
_WINDOW_MIN_N = 10


def _beijing_today() -> date_cls:
    return datetime.now(_BJ).date()


def _match_day(m: Match) -> date_cls:
    return (m.kickoff_time - timedelta(hours=12)).date()


def _devig(odds: dict) -> dict | None:
    inv = {k: 1.0 / v for k, v in odds.items() if isinstance(v, (int, float)) and v > 1.0}
    s = sum(inv.values())
    if not s:
        return None
    return {k: round(v / s, 4) for k, v in inv.items()}


async def _load_match(db: AsyncSession, match_id: int):
    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")
    row = (await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(Match.id == match_id)
    )).first()
    return row


def _market_payload(analysis: dict | None, snap: JczqPlayOddsSnapshot | None) -> dict:
    mk = ((analysis or {}).get("markets") or {})
    one = mk.get("1x2") or {}
    v = one.get("value") or {}
    outs = v.get("outcomes") or {}
    fair = {k: outs[k].get("fair_prob") for k in ("home", "draw", "away") if k in outs} or None
    ev = {k: outs[k].get("ev") for k in ("home", "draw", "away") if k in outs} or None
    hh = mk.get("handicap") or {}
    hh_odds = hh.get("jczq_odds") or {}
    ttg = (mk.get("ttg") or {}).get("jczq_odds") or {}
    top_ttg = sorted(((str(k), float(o)) for k, o in ttg.items() if o), key=lambda x: x[1])[:4]

    had_jczq = one.get("jczq_odds")
    had_open = one.get("open_odds")
    had_sharp = one.get("sharp_odds")
    if not had_jczq and snap:
        had_jczq = {"home": snap.had_home, "draw": snap.had_draw, "away": snap.had_away}
    if not hh_odds and snap:
        hh_odds = {"home": snap.hhad_home, "draw": snap.hhad_draw, "away": snap.hhad_away}

    return {
        "had_jczq": had_jczq,
        "had_open": had_open,
        "had_sharp": had_sharp,
        "fair_prob": fair,
        "ev": ev,
        "hhad_jczq": hh_odds,
        "hhad_devig": _devig(hh_odds) if hh_odds else None,
        "ttg": dict(top_ttg),
        "verdict": v.get("verdict"),
        "best_side": v.get("best_side"),
        "best_ev": v.get("best_ev"),
    }


def _rule_stats(pool: list, label: str | None, window_days: int) -> dict:
    if not label:
        return {"label": None, "n": 0, "window_days": window_days}
    legs = [x for x in pool if x["label"] == label]
    n = len(legs)
    if not n:
        return {"label": label, "n": 0, "window_days": window_days}
    had = Counter()
    hhad = Counter()
    margin = Counter()
    hhad_ok = True
    for x in legs:
        hs, aw = (int(v) for v in x["score"].split("-"))
        d = hs - aw
        had["home" if d > 0 else ("draw" if d == 0 else "away")] += 1
        if d >= 4:
            margin["+4及以上"] += 1
        elif d <= -2:
            margin["-2及以下"] += 1
        else:
            margin[f"{d:+d}".replace("+0", "0")] += 1
        if not all(k[0] == "hhad" for k in x["keys"]) or len(x["keys"]) != 2:
            hhad_ok = False
        if hhad_ok:
            hit = {k for k, h in zip(x["keys"], x["hits"]) if h}
            for k in ("home", "draw", "away"):
                if ("hhad", k) in x["keys"]:
                    if ("hhad", k) in hit:
                        hhad[k] += 1
                elif not x["any"]:
                    hhad[k] += 1
    out = {
        "label": label,
        "n": n,
        "window_days": window_days,
        "had": {k: had.get(k, 0) for k in ("home", "draw", "away")},
    }
    if hhad_ok:
        out["hhad"] = {k: hhad.get(k, 0) for k in ("home", "draw", "away")}
        combo = {
            "让胜+让平": hhad.get("home", 0) + hhad.get("draw", 0),
            "让平+让负": hhad.get("draw", 0) + hhad.get("away", 0),
            "让胜+让负": hhad.get("home", 0) + hhad.get("away", 0),
        }
        out["combo"] = {k: {"count": c, "rate": round(c / n, 4)} for k, c in combo.items()}
        # 让负的赛果分解（主让：让负=平+主负；客让：让负=平+主胜），仅在对得上时给出
        aw = hhad.get("away", 0)
        if aw and aw == had["draw"] + had["away"]:
            out["away_breakdown"] = f"让负{aw}场 = 平局{had['draw']}场 + 主负{had['away']}场"
        elif aw and aw == had["draw"] + had["home"]:
            out["away_breakdown"] = f"让负{aw}场 = 平局{had['draw']}场 + 主胜{had['home']}场"
        hm = hhad.get("home", 0)
        if hm and had["home"] - hhad.get("draw", 0) == hm:
            out["home_breakdown"] = (f"让胜{hm}场 = 主胜{had['home']}场扣除净胜1球{hhad.get('draw', 0)}场")
    if margin:
        out["margin"] = {k: margin[k] for k in _MARGIN_KEYS if margin.get(k)}
    return out


async def _rule_odds(db: AsyncSession, legs: list) -> dict:
    mids = [x["match_id"] for x in legs]
    if not mids:
        return {}
    rows = (await db.execute(
        select(ValueAnalysisSnapshot.match_id, ValueAnalysisSnapshot.analysis_json)
        .where(ValueAnalysisSnapshot.match_id.in_(mids))
    )).all()
    agg: dict[str, list[float]] = defaultdict(list)
    for _mid, a in rows:
        odds = (((a or {}).get("markets") or {}).get("handicap") or {}).get("jczq_odds") or {}
        for k in ("home", "draw", "away"):
            val = _pl_f(odds.get(k))
            if val and val > 1.0:
                agg[k].append(val)
    return {
        _HH_CN[k]: {"avg": round(sum(v) / len(v), 2), "min": min(v), "max": max(v), "n": len(v)}
        for k, v in agg.items() if v
    }


async def _team_recent(db: AsyncSession, team_id: int, before: datetime, limit: int = 10) -> list[dict]:
    rows = (await db.execute(
        select(Match).where(
            or_(Match.home_team_id == team_id, Match.away_team_id == team_id),
            Match.kickoff_time < before,
            Match.home_score.is_not(None),
        ).order_by(Match.kickoff_time.desc()).limit(limit)
    )).scalars().all()
    out = []
    for x in rows:
        is_home = x.home_team_id == team_id
        gf, ga = (x.home_score, x.away_score) if is_home else (x.away_score, x.home_score)
        out.append({
            "date": x.kickoff_time.strftime("%m-%d"),
            "ha": "主" if is_home else "客",
            "opp": x.away_team_name if is_home else x.home_team_name,
            "score": f"{gf}-{ga}",
            "result": "W" if gf > ga else ("D" if gf == ga else "L"),
            "_home": is_home, "_gf": gf, "_ga": ga, "_league_id": x.league_id,
        })
    return out


def _summary(recent: list[dict]) -> dict | None:
    if not recent:
        return None
    w = sum(1 for x in recent if x["result"] == "W")
    d = sum(1 for x in recent if x["result"] == "D")
    l = sum(1 for x in recent if x["result"] == "L")
    big_w = sum(1 for x in recent if x["_gf"] - x["_ga"] >= 2)
    big_l = sum(1 for x in recent if x["_ga"] - x["_gf"] >= 3)
    return {"w": w, "d": d, "l": l, "big_wins": big_w, "big_losses": big_l,
            "gf_avg": round(sum(x["_gf"] for x in recent) / len(recent), 2),
            "ga_avg": round(sum(x["_ga"] for x in recent) / len(recent), 2),
            "text": f"{w}胜{d}平{l}负，其中净胜2+ {big_w}场、净负3+ {big_l}场"}


def _split(recent: list[dict], home_only: bool, league_id: int | None = None) -> dict | None:
    games = [x for x in recent if x["_home"] is home_only
             and (league_id is None or x.get("_league_id") == league_id)]
    if not games:
        return None
    w = sum(1 for x in games if x["result"] == "W")
    d = sum(1 for x in games if x["result"] == "D")
    l = sum(1 for x in games if x["result"] == "L")
    return {
        "label": ("主场" if home_only else "客场") + ("·同联赛" if league_id is not None else ""),
        "games": len(games),
        "wdl": f"{w}胜{d}平{l}负",
        "gf_avg": round(sum(x["_gf"] for x in games) / len(games), 2),
        "ga_avg": round(sum(x["_ga"] for x in games) / len(games), 2),
        "big_wins": sum(1 for x in games if x["_gf"] - x["_ga"] >= 2),
        "big_losses": sum(1 for x in games if x["_ga"] - x["_gf"] >= 3),
        "max_loss": max((x["_ga"] - x["_gf"] for x in games), default=0),
    }


def _leg_outcome(x: dict) -> str | None:
    """让球口径下这条腿的实际赛果（仅双让球腿可判定）。"""
    if not all(k[0] == "hhad" for k in x["keys"]) or len(x["keys"]) != 2:
        return None
    for k, h in zip(x["keys"], x["hits"]):
        if h:
            return _HH_CN.get(k[1])
    picked = {k[1] for k in x["keys"]}
    missed = ({"home", "draw", "away"} - picked)
    return _HH_CN.get(missed.pop()) if missed else None


async def _get_pool(db: AsyncSession, day: date_cls, window: int, cache: dict | None) -> list:
    key = (day.isoformat(), window)
    if cache is not None and key in cache:
        return cache[key]
    legs = await _pl_legs_range(db, day - timedelta(days=window), day)
    if cache is not None:
        cache[key] = legs
    return legs


def _prediction_info(pred: dict | None) -> dict | None:
    """预测提取摘要：规则标签、盘口口径（had/hhad/mixed）、选项标签。"""
    if not isinstance(pred, dict):
        return None
    picks = pred.get("picks") or []
    markets = {p.get("market") for p in picks if p.get("market")}
    if markets == {"had"}:
        mode = "had"
    elif markets == {"hhad"}:
        mode = "hhad"
    elif markets:
        mode = "mixed"
    else:
        mode = "mixed"
    labels = [p.get("label") for p in picks if p.get("label")]
    if not labels:
        return None
    return {"label": pred.get("label"), "mode": mode, "picks": labels}


_PICK_ORDER = {"让胜": 0, "让平": 1, "让负": 2, "胜": 3, "平": 4, "负": 5}


def _join_picks(labels: list[str]) -> str | None:
    legs = [x for x in labels if x in _PICK_ORDER]
    if not legs or len(legs) > 2:
        return None
    return "+".join(sorted(dict.fromkeys(legs), key=lambda t: _PICK_ORDER[t]))


def _decide(ev: dict) -> dict | None:
    """确定性判定：把「净胜2+ vs 不胜」做成固定打分表，锁定组合选择。

    - 胜平负/混合口径且有预测提取：直接跟随预测提取的选项。
    - 让球口径：按 6 项对称打分（大胜分 vs 不胜分）比较；
      平票时优先跟随预测提取（含第三种组合），无预测时才按组合覆盖率择优。
    - 预测提取缺失但有让球线：同样走让球打分兜底，避免退回 LLM 自由生成。
    """
    pred = ev.get("prediction") or {}
    mode = pred.get("mode") or "mixed"
    pred_pick = _join_picks(pred.get("picks") or [])
    if mode != "hhad" and pred_pick:
        return {"pick": pred_pick, "mode": mode, "basis": "跟随预测提取",
                "pred_pick": pred_pick, "agree": True}

    try:
        line = float(ev["match"].get("line"))
    except (TypeError, ValueError):
        line = None
    if not line:
        if not pred_pick:
            return None
        return {"pick": pred_pick, "mode": mode, "basis": "无让球线，跟随预测提取",
                "pred_pick": pred_pick, "agree": True}

    fallback_no_pred = not pred_pick
    if line < 0:  # 主队让球，让球方=主队
        f_home = True
        big_combo, notwin_combo = "让胜+让平", "让平+让负"
        big_out, notwin_out = "home", "away"
        f_split = (ev.get("home_team") or {}).get("split") or {}
        o_split = (ev.get("away_team") or {}).get("split") or {}
        f_sum = (ev.get("home_team") or {}).get("summary") or {}
        o_sum = (ev.get("away_team") or {}).get("summary") or {}
    else:  # 客队让球，让球方=客队
        f_home = False
        big_combo, notwin_combo = "让平+让负", "让胜+让平"
        big_out, notwin_out = "away", "home"
        f_split = (ev.get("away_team") or {}).get("split") or {}
        o_split = (ev.get("home_team") or {}).get("split") or {}
        f_sum = (ev.get("away_team") or {}).get("summary") or {}
        o_sum = (ev.get("home_team") or {}).get("summary") or {}

    big = notwin = 0
    # 1 对手整体崩盘（近10场净负3+）
    if o_sum.get("big_losses", 0) >= 2:
        big += 1
    else:
        notwin += 1
    # 2 对位崩盘（对手在对应主/客场净负3+）
    if o_split.get("big_losses", 0) >= 1:
        big += 1
    else:
        notwin += 1
    # 3 让球方大胜样本（对应主/客场净胜2+）
    if f_split.get("big_wins", 0) >= 3:
        big += 1
    else:
        notwin += 1
    # 4 让球去水概率差 ≥10pp
    dev = (ev.get("market") or {}).get("hhad_devig") or {}
    dp_big, dp_not = dev.get(big_out), dev.get(notwin_out)
    if dp_big is not None and dp_not is not None:
        if dp_big - dp_not >= 0.10:
            big += 1
        elif dp_not - dp_big >= 0.10:
            notwin += 1
    # 5 规则组合覆盖率差 ≥15pp
    combo = (ev.get("rule") or {}).get("combo") or {}
    cr_big = (combo.get(big_combo) or {}).get("rate")
    cr_not = (combo.get(notwin_combo) or {}).get("rate")
    if cr_big is not None and cr_not is not None:
        if cr_big - cr_not >= 0.15:
            big += 1
        elif cr_not - cr_big >= 0.15:
            notwin += 1
    # 6 同规则最近 3 场的决定性赛果
    big_label = _HH_CN[big_out]
    not_label = _HH_CN[notwin_out]
    outs = [x.get("outcome") for x in (ev.get("recent_same_rule") or [])]
    if outs.count(big_label) >= 2:
        big += 1
    elif outs.count(not_label) >= 2:
        notwin += 1

    if big > notwin:
        pick = big_combo
        basis = f"大胜分 {big} > 不胜分 {notwin}"
    elif notwin > big:
        pick = notwin_combo
        basis = f"不胜分 {notwin} > 大胜分 {big}"
    elif pred_pick:
        pick = pred_pick
        basis = f"平票 {big}:{notwin}，跟随预测提取"
    else:
        pick = big_combo if (cr_big or 0) >= (cr_not or 0) else notwin_combo
        basis = f"平票 {big}:{notwin}，按规则组合覆盖率择优"
    if fallback_no_pred:
        basis = "无预测提取，" + basis
    return {
        "pick": pick, "mode": mode, "big": big, "notwin": notwin,
        "f": "主队" if f_home else "客队",
        "big_combo": big_combo, "notwin_combo": notwin_combo,
        "pred_pick": pred_pick, "agree": pick == pred_pick, "basis": basis,
    }


async def build_evidence(db: AsyncSession, match_id: int, pool_cache: dict | None = None) -> dict | None:
    row = await _load_match(db, match_id)
    if not row:
        return None
    m, hname, aname, lname = row
    day = _match_day(m)
    snap_row = (await db.execute(
        select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id == match_id)
    )).scalar_one_or_none()
    analysis = snap_row.analysis_json if snap_row else None
    jczq = (await db.execute(
        select(JczqPlayOddsSnapshot).where(JczqPlayOddsSnapshot.match_id == match_id)
        .order_by(JczqPlayOddsSnapshot.snapshot_time.desc()).limit(1)
    )).scalar_one_or_none()
    line = jczq.hhad_line if jczq else None

    pred_open = (analysis or {}).get("prediction_open")
    if not isinstance(pred_open, dict):
        pred_open = (analysis or {}).get("prediction")
    pred_info = _prediction_info(pred_open)
    label = pred_info["label"] if pred_info else None

    pool = await _get_pool(db, day, _WINDOW_PRIMARY, pool_cache)
    rule = _rule_stats(pool, label, _WINDOW_PRIMARY)
    if label and rule["n"] < _WINDOW_MIN_N:
        pool = await _get_pool(db, day, _WINDOW_FALLBACK, pool_cache)
        rule = _rule_stats(pool, label, _WINDOW_FALLBACK)
    if label:
        legs = [x for x in pool if x["label"] == label]
        odds = await _rule_odds(db, legs)
        if odds:
            rule["odds"] = odds

    recent_home = await _team_recent(db, m.home_team_id, m.kickoff_time)
    recent_away = await _team_recent(db, m.away_team_id, m.kickoff_time)

    # 同规则最近 3 场（赛前，供类比）
    same_rule = []
    if label:
        legs = sorted([x for x in pool if x["label"] == label], key=lambda y: y["d"])
        for x in legs[-3:][::-1]:
            same_rule.append({
                "date": x["d"], "league": x["league"],
                "home": x["home"], "away": x["away"], "score": x["score"],
                "outcome": _leg_outcome(x),
            })

    h2h_rows = (await db.execute(
        select(HeadToHead).where(
            or_(
                (HeadToHead.home_team_id == m.home_team_id) & (HeadToHead.away_team_id == m.away_team_id),
                (HeadToHead.home_team_id == m.away_team_id) & (HeadToHead.away_team_id == m.home_team_id),
            ),
            HeadToHead.match_date < datetime.combine(day, datetime.min.time()),
        ).order_by(HeadToHead.match_date.desc()).limit(5)
    )).scalars().all()
    name_map = {m.home_team_id: hname or m.home_team_name, m.away_team_id: aname or m.away_team_name}
    h2h = [{
        "date": h.match_date.strftime("%Y-%m-%d"),
        "home": name_map.get(h.home_team_id, str(h.home_team_id)),
        "away": name_map.get(h.away_team_id, str(h.away_team_id)),
        "score": f"{h.home_score}-{h.away_score}",
    } for h in h2h_rows if h.home_score is not None and h.away_score is not None]
    hw = hd = hl = 0
    for h in h2h_rows:
        if h.home_score is None or h.away_score is None:
            continue
        gf, ga = ((h.home_score, h.away_score) if h.home_team_id == m.home_team_id
                  else (h.away_score, h.home_score))
        hw += int(gf > ga)
        hd += int(gf == ga)
        hl += int(gf < ga)
    h2h_record = f"{hw}胜{hd}平{hl}负" if (hw + hd + hl) else None

    inj_rows = (await db.execute(
        select(Injury).where(Injury.team_id.in_([m.home_team_id, m.away_team_id]))
    )).scalars().all()
    inj = defaultdict(list)
    for i in inj_rows:
        inj[i.team_id].append(i.player_name or "未知")

    out = {
        "match": {
            "id": int(m.id),
            "matchday": day.isoformat(),
            "kickoff": m.kickoff_time.strftime("%H:%M") if m.kickoff_time else None,
            "league": lname or m.venue or m.league_name,
            "home": hname or m.home_team_name,
            "away": aname or m.away_team_name,
            "line": line,
            "status": m.status,
        },
        "rule": rule,
        "prediction": pred_info,
        "market": _market_payload(analysis, jczq),
        "home_team": {
            "name": hname or m.home_team_name,
            "recent": [{k: v for k, v in x.items() if not k.startswith("_")} for x in recent_home],
            "summary": _summary(recent_home),
            "split": _split(recent_home, True),
            "split_league": _split(recent_home, True, m.league_id),
        },
        "away_team": {
            "name": aname or m.away_team_name,
            "recent": [{k: v for k, v in x.items() if not k.startswith("_")} for x in recent_away],
            "summary": _summary(recent_away),
            "split": _split(recent_away, False),
            "split_league": _split(recent_away, False, m.league_id),
        },
        "h2h": h2h,
        "h2h_record": h2h_record,
        "recent_same_rule": same_rule,
        "injuries": {
            "home": inj.get(m.home_team_id, []),
            "away": inj.get(m.away_team_id, []),
        },
    }
    out["decision"] = _decide(out)
    return out


async def _cached(db: AsyncSession, match_id: int):
    cfg = llm_config()
    return (await db.execute(
        select(AiDiagnosis).where(
            AiDiagnosis.match_id == match_id,
            AiDiagnosis.model == cfg["model"],
            AiDiagnosis.prompt_version == PROMPT_VERSION,
        )
    )).scalar_one_or_none()


def _out(row: AiDiagnosis) -> dict:
    return {
        "status": "ok",
        "match_id": int(row.match_id),
        "model": row.model,
        "prompt_version": row.prompt_version,
        "content": row.content,
        "pick": row.pick,
        "evidence_hash": row.evidence_hash,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def _settle_of(db: AsyncSession, match_id: int):
    """返回 (score, hhad, line, diff)，未结算返回 None。"""
    m = await db.get(Match, match_id)
    if not m or m.home_score is None or m.away_score is None:
        return None
    line = (await db.execute(
        select(JczqPlayOddsSnapshot.hhad_line).where(JczqPlayOddsSnapshot.match_id == match_id)
        .order_by(JczqPlayOddsSnapshot.snapshot_time.desc()).limit(1)
    )).scalar()
    diff = int(m.home_score) - int(m.away_score)
    if line is None:
        return f"{m.home_score}-{m.away_score}", None, None, diff
    hhad = actual_hhad(diff, float(line))
    return f"{m.home_score}-{m.away_score}", hhad, float(line), diff


async def generate_one(
    db: AsyncSession, match_id: int, force: bool = False,
    rebuild: bool = False, pool_cache: dict | None = None,
) -> dict:
    """生成单场诊断。

    确定性约束：同一证据包（evidence_hash 相同）+ 同一模型/提示词版本，默认直接复用已有结果，
    即使 force=True 也不重新采样；只有证据变化或显式 rebuild=True 才真正调用 LLM。
    """
    cfg = llm_config()
    if not cfg["api_key"]:
        raise LLMNotConfigured("未配置 LLM_API_KEY，请在服务器 .env 中填写后重启后端")
    if not force:
        row = await _cached(db, match_id)
        if row:
            return _out(row)
    ev = await build_evidence(db, match_id, pool_cache=pool_cache)
    if ev is None:
        raise HTTPException(status_code=404, detail="比赛不存在")
    text = render_evidence(ev)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    row = await _cached(db, match_id)
    if row and row.evidence_hash == digest and not rebuild:
        return _out(row)
    mode = ((ev.get("prediction") or {}).get("mode")) or "mixed"
    body_raw = await chat(build_system_prompt(mode), text)
    body, pick = parse_pick(body_raw)
    locked = (ev.get("decision") or {}).get("pick")
    if locked:
        pick = locked
    content = evidence_block(ev) + "\n\n" + body
    if row:
        row.content = content
        row.evidence_hash = digest
        row.pick = pick
        row.updated_at = datetime.utcnow()
    else:
        row = AiDiagnosis(
            match_id=match_id, model=cfg["model"], prompt_version=PROMPT_VERSION,
            content=content, evidence_hash=digest, pick=pick,
        )
        db.add(row)
    await db.commit()
    await db.refresh(row)
    return _out(row)


async def _run_batch(ids: list[int], force: bool, rebuild: bool = False) -> None:
    _BATCH.update({"running": True, "total": len(ids), "done": 0, "failed": 0, "last_error": None})
    pool_cache: dict = {}
    try:
        async with async_session() as db:
            for mid in ids:
                try:
                    await generate_one(db, mid, force, rebuild=rebuild, pool_cache=pool_cache)
                    _BATCH["done"] += 1
                except LLMNotConfigured as e:
                    _BATCH["last_error"] = str(e)
                    _BATCH["failed"] += len(ids) - _BATCH["done"]
                    break
                except Exception as e:  # 单场失败不阻断其余
                    _BATCH["failed"] += 1
                    _BATCH["last_error"] = str(e)
    finally:
        _BATCH["running"] = False


@router.get("/evidence/{match_id}")
async def ai_evidence(match_id: int, db: AsyncSession = Depends(get_db)):
    """返回该场的证据包（透明化/调试，不调用 LLM）。"""
    ev = await build_evidence(db, match_id)
    if ev is None:
        raise HTTPException(status_code=404, detail="比赛不存在")
    ev["evidence_text"] = render_evidence(ev)
    return ev


@router.get("/day")
async def ai_day(date: str | None = Query(None), db: AsyncSession = Depends(get_db)):
    """当日已诊断列表（前端打「AI 已诊断」标记）。"""
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date() if date else _beijing_today()
    except ValueError:
        raise HTTPException(status_code=400, detail="date 需为 YYYY-MM-DD")
    start = datetime.combine(day, datetime.min.time()) + timedelta(hours=12)
    end = start + timedelta(days=1)
    mids = [int(m.id) for m, *_ in await _query_matches(db, start, end)]
    cfg = llm_config()
    rows = []
    if mids:
        rows = (await db.execute(
            select(AiDiagnosis).where(
                AiDiagnosis.match_id.in_(mids),
                AiDiagnosis.model == cfg["model"],
                AiDiagnosis.prompt_version == PROMPT_VERSION,
            )
        )).scalars().all()
    return {
        "date": day.isoformat(),
        "model": cfg["model"],
        "items": [{"match_id": int(r.match_id), "pick": r.pick,
                   "updated_at": r.updated_at.isoformat() if r.updated_at else None} for r in rows],
    }


@router.get("/stats")
async def ai_stats(days: int = Query(90, ge=1, le=365), db: AsyncSession = Depends(get_db)):
    """AI 诊断命中统计（仅统计已结算且能解析出组合的场次）。"""
    today = _beijing_today()
    start_day = today - timedelta(days=days - 1)
    start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
    end_ts = datetime.combine(today, datetime.min.time()) + timedelta(days=1, hours=12)
    line_sq = _pl_line_sq()
    cfg = llm_config()
    rows = (await db.execute(
        select(AiDiagnosis, Match.kickoff_time, Match.home_score, Match.away_score, line_sq)
        .join(Match, Match.id == AiDiagnosis.match_id)
        .where(
            AiDiagnosis.model == cfg["model"],
            AiDiagnosis.prompt_version == PROMPT_VERSION,
            AiDiagnosis.pick.is_not(None),
            Match.kickoff_time >= start_ts,
            Match.kickoff_time < end_ts,
        )
    )).all()
    n = hit = pending = 0
    by_pick: dict[str, dict] = defaultdict(lambda: {"n": 0, "hit": 0})
    daily: dict[str, dict] = defaultdict(lambda: {"n": 0, "hit": 0})
    for row, ko, hs, aw, line in rows:
        ln = _pl_f(line)
        if hs is None or aw is None or ln is None:
            pending += 1
            continue
        ok = pick_hit(row.pick, int(hs) - int(aw), ln)
        if ok is None:
            pending += 1
            continue
        n += 1
        hit += int(ok)
        b = by_pick[row.pick]
        b["n"] += 1
        b["hit"] += int(ok)
        d = (ko - timedelta(hours=12)).date().isoformat()
        daily[d]["n"] += 1
        daily[d]["hit"] += int(ok)
    return {
        "days": days,
        "n": n,
        "hit": hit,
        "pending": pending,
        "rate": round(hit / n, 4) if n else None,
        "by_pick": [
            {"pick": k, "n": v["n"], "hit": v["hit"], "rate": round(v["hit"] / v["n"], 4) if v["n"] else None}
            for k, v in sorted(by_pick.items(), key=lambda x: -x[1]["n"])
        ],
        "daily": [{"date": k, "n": v["n"], "hit": v["hit"]} for k, v in sorted(daily.items(), reverse=True)],
    }


@router.post("/batch")
async def ai_batch(
    background: BackgroundTasks,
    date: str | None = Query(None),
    force: bool = Query(False),
    rebuild: bool = Query(False, description="强制重新调用 LLM（忽略证据包哈希），用于当日重测覆盖"),
    limit: int = Query(40, ge=1, le=60),
    db: AsyncSession = Depends(get_db),
):
    """当日批量诊断（后台执行，前端轮询 /status 与 /day）。"""
    if _BATCH["running"]:
        return {"queued": 0, "running": True, **_BATCH}
    if not llm_config()["api_key"]:
        raise HTTPException(status_code=400, detail="未配置 LLM_API_KEY，请在服务器 .env 中填写后重启后端")
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date() if date else _beijing_today()
    except ValueError:
        raise HTTPException(status_code=400, detail="date 需为 YYYY-MM-DD")
    start = datetime.combine(day, datetime.min.time()) + timedelta(hours=12)
    end = start + timedelta(days=1)
    ids = [int(m.id) for m, *_ in await _query_matches(db, start, end)][:limit]
    if not force and not rebuild and ids:
        cfg = llm_config()
        done = set((await db.execute(
            select(AiDiagnosis.match_id).where(
                AiDiagnosis.match_id.in_(ids),
                AiDiagnosis.model == cfg["model"],
                AiDiagnosis.prompt_version == PROMPT_VERSION,
            )
        )).scalars().all())
        ids = [i for i in ids if i not in done]
    if not ids:
        return {"queued": 0, "running": False, "date": day.isoformat()}
    _BATCH.update({"date": day.isoformat()})
    background.add_task(_run_batch, ids, force, rebuild)
    return {"queued": len(ids), "running": True, "date": day.isoformat()}


@router.get("/status")
async def ai_status():
    return dict(_BATCH)


@router.get("/{match_id}")
async def ai_get(match_id: int, db: AsyncSession = Depends(get_db)):
    row = await _cached(db, match_id)
    if not row:
        return {"status": "empty", "match_id": match_id, "model": llm_config()["model"]}
    out = _out(row)
    settle = await _settle_of(db, match_id)
    if settle:
        score, hhad, line, diff = settle
        out.update({"score": score, "hhad": hhad, "line": line,
                    "hit": pick_hit(row.pick, diff, line)})
    return out


@router.post("/{match_id}")
async def ai_generate(
    match_id: int,
    force: bool = Query(False),
    rebuild: bool = Query(False, description="证据未变时也强制重新调用 LLM（默认 False，保证同证据同结果）"),
    db: AsyncSession = Depends(get_db),
):
    try:
        res = await generate_one(db, match_id, force, rebuild=rebuild)
    except LLMNotConfigured as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e))
    settle = await _settle_of(db, match_id)
    if settle:
        score, hhad, line, diff = settle
        res.update({"score": score, "hhad": hhad, "line": line,
                    "hit": pick_hit(res.get("pick"), diff, line)})
    return res
