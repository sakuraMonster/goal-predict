"""价值分析 API —— 用「锐利盘基准 + 去水 + EV」对每日比赛做价值筛选与风险提示。

数据源（均已存在于库，无需新增采集）：
- 竞彩盘口：jczq_play_odds_snapshots（HAD/HHAD/TTG/CRS/HAFU）
- 锐利盘基准：odds_snapshots（bet365 1X2 + SportMonks O/U 多庄家）

价值口径：锐利盘去水概率 = 「真实概率」，EV = 真实概率 × 竞彩赔率 − 1。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.ai.diagnosis import (
    PROMPT_VERSION as AI_PROMPT_VERSION,
    llm_config as ai_llm_config,
    pick_hit,
)
from app.api.market_flow import _sm_ou_rows
from app.db.database import get_db
from app.db.models import (
    AiDiagnosis,
    JczqPlayOddsSnapshot,
    League,
    Match,
    OddsSnapshot,
    Team,
    ValueAnalysisSnapshot,
)
from app.predictor.models.ou_market import ou_market_from_rows
from app.predictor.models.value_analysis import (
    PREDICTION_LABEL_ORDER,
    actual_hhad,
    analyze_match,
    hit_prediction,
    prediction_from_analysis,
    prediction_open_from_analysis,
)

router = APIRouter(prefix="/api/value-analysis", tags=["value_analysis"])

_BEIJING = timezone(timedelta(hours=8))


def _beijing_today() -> str:
    return datetime.now(_BEIJING).strftime("%Y-%m-%d")


def _league_label(m, lname) -> str | None:
    """联赛展示名：优先联赛表名称；缺失时回退竞彩赛事名（如荷兰杯/意大利杯）。"""
    return lname or (getattr(m, "venue", None) or None) or getattr(m, "league_name", None)


async def _jczq_map(db: AsyncSession, match_ids: list[int], desc: bool = True) -> dict[int, JczqPlayOddsSnapshot]:
    """批量取每场竞彩快照：desc=True 取最新、False 取最早。"""
    if not match_ids:
        return {}
    stmt = (
        select(JczqPlayOddsSnapshot)
        .where(JczqPlayOddsSnapshot.match_id.in_(match_ids))
        .distinct(JczqPlayOddsSnapshot.match_id)
        .order_by(
            JczqPlayOddsSnapshot.match_id.asc(),
            JczqPlayOddsSnapshot.snapshot_time.desc() if desc else JczqPlayOddsSnapshot.snapshot_time.asc(),
        )
    )
    rows = (await db.execute(stmt)).scalars().all()
    return {int(s.match_id): s for s in rows}


async def _sharp_1x2_map(db: AsyncSession, match_ids: list[int], desc: bool = True) -> dict[int, dict]:
    """批量取每场锐利盘 1X2（3-way 基准）：Pinnacle 优先，缺失降级 bet365。

    Buchdahl 口径：Pinnacle 是最锐的 3-way 基准（接纳锐利玩家而非封杀），bet365 作为兜底。
    desc=True 取最新快照（尾盘）；desc=False 取最早快照（初盘）。
    """
    if not match_ids:
        return {}

    async def _fetch(bookmaker: str) -> dict[int, dict]:
        stmt = (
            select(OddsSnapshot.match_id, OddsSnapshot.home_win, OddsSnapshot.draw, OddsSnapshot.away_win)
            .where(
                OddsSnapshot.match_id.in_(match_ids),
                OddsSnapshot.bookmaker == bookmaker,
                OddsSnapshot.home_win.is_not(None),
                OddsSnapshot.draw.is_not(None),
                OddsSnapshot.away_win.is_not(None),
            )
            .distinct(OddsSnapshot.match_id)
            .order_by(
                OddsSnapshot.match_id.asc(),
                OddsSnapshot.snapshot_time.desc() if desc else OddsSnapshot.snapshot_time.asc(),
            )
        )
        rows = (await db.execute(stmt)).all()
        return {int(mid): {"home": float(h), "draw": float(d), "away": float(a)} for mid, h, d, a in rows}

    pinnacle = await _fetch("Pinnacle")
    bet365 = await _fetch("bet365")
    # Pinnacle 优先，缺失时用 bet365 兜底
    merged = dict(bet365)
    merged.update(pinnacle)
    return merged


def _jczq_dict(snap: JczqPlayOddsSnapshot) -> dict:
    return {
        "had": {"home": snap.had_home, "draw": snap.had_draw, "away": snap.had_away},
        "hhad": {"line": snap.hhad_line, "home": snap.hhad_home, "draw": snap.hhad_draw, "away": snap.hhad_away},
        "ttg": snap.ttg_odds_json,
        "crs": snap.crs_odds_json,
        "hafu": snap.hafu_odds_json,
    }


async def _query_matches(db, start, end):
    """查询比赛周期内的比赛（含队名/联赛名）。"""
    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")
    m_res = await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(Match.kickoff_time >= start, Match.kickoff_time < end)
        .order_by(Match.kickoff_time.asc(), Match.id.asc())
    )
    return m_res.all()


async def _compute_range_items(db, start, end):
    """现算 [start, end) 内所有比赛的价值分析（不落库），返回 item dict 列表。"""
    mrows = await _query_matches(db, start, end)
    mids = [int(m.id) for m, *_ in mrows]
    latest_jczq = await _jczq_map(db, mids, desc=True)
    earliest_jczq = await _jczq_map(db, mids, desc=False)
    sharp_1x2_map = await _sharp_1x2_map(db, mids, desc=True)
    sharp_1x2_open_map = await _sharp_1x2_map(db, mids, desc=False)
    ou_map = await _sm_ou_rows(db, mids)

    items = []
    for m, hname, aname, lname in mrows:
        mid = int(m.id)
        snap = latest_jczq.get(mid)
        analysis = None
        if snap:
            jczq = _jczq_dict(snap)
            jczq_early = _jczq_dict(earliest_jczq[mid]) if earliest_jczq.get(mid) else None
            s1x2 = sharp_1x2_map.get(mid)
            ou = ou_market_from_rows(ou_map.get(mid) or [])
            analysis = analyze_match(
                jczq=jczq,
                sharp_1x2=s1x2,
                sharp_ou_p_big=ou["p_big"] if ou else None,
                sharp_ou_n_books=ou["n_books"] if ou else None,
                jczq_early=jczq_early,
                sharp_1x2_open=sharp_1x2_open_map.get(mid),
            )
        items.append({
            "match_id": mid,
            "match_num": m.match_num,
            "league": _league_label(m, lname),
            "home": hname or m.home_team_name,
            "away": aname or m.away_team_name,
            "kickoff": m.kickoff_time,
            "status": m.status,
            "matchday_date": (m.kickoff_time - timedelta(hours=12)).date(),
            "analysis": analysis,
        })
    return items


@router.get("")
async def value_analysis(
    date: str | None = Query(None, description="比赛日 YYYY-MM-DD（北京时间），缺省=今天"),
    db: AsyncSession = Depends(get_db),
):
    date = date or _beijing_today()
    try:
        day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return {"error": "date 需为 YYYY-MM-DD 格式"}

    # 比赛周期：当日 12:00 ~ 次日 12:00（竞彩比赛日口径）
    start = day + timedelta(hours=12)
    end = start + timedelta(days=1)
    mrows = await _query_matches(db, start, end)
    mids = [int(m.id) for m, *_ in mrows]

    # 读持久化快照（不再现算）
    snap_map: dict[int, dict] = {}
    if mids:
        s_res = await db.execute(
            select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id.in_(mids))
        )
        for s in s_res.scalars():
            snap_map[int(s.match_id)] = s.analysis_json

    items = []
    computed_count = 0
    for m, hname, aname, lname in mrows:
        mid = int(m.id)
        analysis = snap_map.get(mid)
        computed = mid in snap_map
        if computed:
            computed_count += 1
        items.append({
            "match_id": mid,
            "match_num": m.match_num,
            "league": _league_label(m, lname),
            "home": hname or m.home_team_name,
            "away": aname or m.away_team_name,
            "kickoff": m.kickoff_time.isoformat() if m.kickoff_time else None,
            "status": m.status,
            "analysis": analysis,
            "computed": computed,
        })

    value_match_count = sum(
        1 for it in items if it["analysis"] and it["analysis"]["risk_summary"]["value_markets"]
    )
    return {
        "date": date,
        "total": len(items),
        "computed_count": computed_count,
        "value_match_count": value_match_count,
        "matches": items,
    }


@router.get("/match/{match_id}")
async def value_analysis_match(match_id: int, db: AsyncSession = Depends(get_db)):
    """单场价值分析明细：与当日列表同一结构，供规则明细弹窗按需加载历史场次。"""
    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")
    res = await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(Match.id == match_id)
    )
    row = res.first()
    if not row:
        return {"error": "比赛不存在"}
    m, hname, aname, lname = row
    snap = (await db.execute(
        select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id == match_id)
    )).scalar_one_or_none()
    analysis = snap.analysis_json if snap else None
    return {
        "match_id": int(m.id),
        "match_num": m.match_num,
        "league": _league_label(m, lname),
        "home": hname or m.home_team_name,
        "away": aname or m.away_team_name,
        "kickoff": m.kickoff_time.isoformat() if m.kickoff_time else None,
        "status": m.status,
        "analysis": analysis,
        "computed": analysis is not None,
    }


@router.post("/compute")
async def compute_value_analysis(
    date: str | None = Query(None, description="指定比赛日 YYYY-MM-DD（优先于 days）"),
    days: int | None = Query(None, description="回溯天数，计算近 N 天（1~365）"),
    db: AsyncSession = Depends(get_db),
):
    """计算并持久化价值分析：将指定范围（date 单日 / days 近 N 天 / 默认今天）的结果写入 value_analysis_snapshots。"""
    today = datetime.now(_BEIJING).date()
    if date:
        try:
            d0 = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "date 需为 YYYY-MM-DD 格式"}
        start_day = d0
        end_day = d0
    elif days:
        days = max(1, min(days, 365))
        start_day = today - timedelta(days=days - 1)
        end_day = today
    else:
        start_day = today
        end_day = today

    start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
    end_ts = datetime.combine(end_day, datetime.min.time()) + timedelta(days=1, hours=12)

    items = await _compute_range_items(db, start_ts, end_ts)
    computed = 0
    for it in items:
        if it["analysis"] is None:
            continue
        mid = it["match_id"]
        existing = (await db.execute(
            select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id == mid)
        )).scalar_one_or_none()
        if existing:
            existing.analysis_json = it["analysis"]
            existing.matchday_date = it["matchday_date"]
            existing.computed_at = datetime.utcnow()
        else:
            db.add(ValueAnalysisSnapshot(
                match_id=mid,
                matchday_date=it["matchday_date"],
                analysis_json=it["analysis"],
                computed_at=datetime.utcnow(),
            ))
        computed += 1
    await db.commit()

    return {
        "status": "ok",
        "range": [start_day.isoformat(), end_day.isoformat()],
        "total": len(items),
        "computed": computed,
    }


@router.post("/backfill-prediction")
async def backfill_prediction(
    only_missing: bool = Query(False, description="仅回填缺失 prediction 的快照（已存在则跳过）"),
    db: AsyncSession = Depends(get_db),
):
    """回填预测提取：从已持久化 analysis_json（冻结口径）重建 prediction / prediction_open 并写回。

    预测提取基于冻结在 analysis_json 内的 1X2 best_side / HAD 赔率 / 让球赔率，
    无需回源赔率快照，避免历史漂移。
    """
    rows = (await db.execute(select(ValueAnalysisSnapshot))).scalars().all()
    updated = 0
    with_prediction = 0
    for s in rows:
        analysis = s.analysis_json
        if not isinstance(analysis, dict):
            continue
        if only_missing and analysis.get("prediction") is not None:
            with_prediction += 1
            continue
        pred = prediction_from_analysis(analysis)
        pred_open = prediction_open_from_analysis(analysis)
        new_analysis = dict(analysis)
        new_analysis["prediction"] = pred
        if pred_open is not None:
            new_analysis["prediction_open"] = pred_open
        s.analysis_json = new_analysis
        if pred is not None:
            with_prediction += 1
        updated += 1
    await db.commit()
    return {
        "status": "ok",
        "total": len(rows),
        "updated": updated,
        "with_prediction": with_prediction,
    }


def _actual_outcome(home_score: int, away_score: int) -> str:
    if home_score > away_score:
        return "home"
    if home_score == away_score:
        return "draw"
    return "away"


def _rate(n: int, d: int) -> float | None:
    """命中率：无分母返回 None（避免除零）。"""
    return round(n / d, 4) if d else None


@router.get("/history")
async def value_analysis_history(
    days: int = Query(7, description="回溯天数（默认近 7 天，1~365）"),
    date: str | None = Query(None, description="指定比赛日 YYYY-MM-DD（优先于 days）"),
    mode: str = Query("open", description="预测提取口径：open=初盘（默认），close=尾盘"),
    db: AsyncSession = Depends(get_db),
):
    """价值分析历史命中统计：近 N 天每日「有价值」1X2 方向命中 + 每日预测/命中明细。

    口径与 /api/value-analysis 完全一致（每场取最新快照），仅对已结算场次（有比分）统计。
    命中定义：1X2 = best_side（最大 EV 方向）== 实际胜平负；大小球 = cheap_side 方向 == 实际方向。
    预测提取默认按初盘口径（prediction_open），缺失时按冻结口径重建；mode=close 切回尾盘。
    传入 date 时仅返回该比赛日的数据（覆盖 days）。
    """
    open_mode = (mode == "open")
    today = datetime.now(_BEIJING).date()
    if date:
        try:
            start_day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "date 需为 YYYY-MM-DD 格式"}
        start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
        end_ts = start_ts + timedelta(days=1)
        range_days = [start_day.isoformat(), start_day.isoformat()]
        out_days = None
    else:
        days = max(1, min(days, 365))
        start_day = today - timedelta(days=days - 1)
        start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
        end_ts = datetime.combine(today, datetime.min.time()) + timedelta(days=1, hours=12)
        range_days = [start_day.isoformat(), today.isoformat()]
        out_days = days

    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")

    m_res = await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(
            Match.kickoff_time >= start_ts,
            Match.kickoff_time < end_ts,
            Match.home_score.is_not(None),
            Match.away_score.is_not(None),
        )
        .order_by(Match.kickoff_time.asc(), Match.id.asc())
    )
    mrows = m_res.all()
    mids = [int(m.id) for m, *_ in mrows]

    # 读持久化快照（不再现算）
    snap_map: dict[int, dict] = {}
    if mids:
        s_res = await db.execute(
            select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id.in_(mids))
        )
        for s in s_res.scalars():
            snap_map[int(s.match_id)] = s.analysis_json

    # 读最新竞彩快照的让球线（仅用于预测命中判定，让球线历史稳定）
    jczq_map: dict[int, JczqPlayOddsSnapshot] = await _jczq_map(db, mids, desc=True)

    # AI 诊断（当前模型 + 当前提示词版本）提取的组合
    ai_map: dict[int, str | None] = {}
    if mids:
        ai_rows = (await db.execute(
            select(AiDiagnosis.match_id, AiDiagnosis.pick).where(
                AiDiagnosis.match_id.in_(mids),
                AiDiagnosis.model == ai_llm_config()["model"],
                AiDiagnosis.prompt_version == AI_PROMPT_VERSION,
            )
        )).all()
        ai_map = {int(mid): pick for mid, pick in ai_rows}

    records = []
    for m, hname, aname, lname in mrows:
        mid = int(m.id)
        analysis = snap_map.get(mid)
        if analysis is None:
            continue

        hs, aw = m.home_score, m.away_score
        actual = _actual_outcome(hs, aw)
        actual_over = (hs + aw) > 2.5

        v1 = analysis["markets"].get("1x2", {}).get("value", {})
        best_side = v1.get("best_side")
        verdict = v1.get("verdict")
        best_ev = v1.get("best_ev")
        outcomes = v1.get("outcomes") or {}
        best_fp = outcomes.get(best_side, {}).get("fair_prob") if best_side else None
        hit = (best_side == actual) if best_side else None

        ou_v = analysis["markets"].get("ou", {}).get("value", {})
        ou_cheap = ou_v.get("cheap_side")
        ou_hit = None
        if ou_cheap == "小球":
            ou_hit = not actual_over
        elif ou_cheap == "大球":
            ou_hit = actual_over

        # 预测提取（默认初盘口径）+ 命中判定（预测持久化于 analysis_json；缺漏时按冻结口径重建）
        if open_mode:
            prediction = analysis.get("prediction_open")
            if not isinstance(prediction, dict):
                prediction = prediction_open_from_analysis(analysis)
        else:
            prediction = analysis.get("prediction")
            if not isinstance(prediction, dict):
                prediction = prediction_from_analysis(analysis)
        if not isinstance(prediction, dict):
            prediction = None
        hhad_line = jczq_map.get(mid).hhad_line if jczq_map.get(mid) else None
        diff = hs - aw
        prediction_hit, _ = hit_prediction(prediction, diff, hhad_line)

        matchday = (m.kickoff_time - timedelta(hours=12)).date().isoformat()

        hhad_result = actual_hhad(diff, hhad_line)
        ai_pick = ai_map.get(mid)
        ai_hit = pick_hit(ai_pick, diff, hhad_line)

        records.append({
            "matchday": matchday,
            "match_num": m.match_num,
            "league": _league_label(m, lname),
            "home": hname or m.home_team_name,
            "away": aname or m.away_team_name,
            "kickoff": m.kickoff_time.strftime("%H:%M") if m.kickoff_time else None,
            "score": f"{hs}-{aw}",
            "actual": actual,
            "hhad": hhad_result,
            "hhad_line": hhad_line,
            "verdict": verdict,
            "best_side": best_side,
            "best_ev": round(best_ev, 4) if best_ev is not None else None,
            "best_fp": round(best_fp, 4) if best_fp is not None else None,
            "hit": hit,
            "prediction": prediction,
            "picks": " + ".join(p.get("label", "") for p in (prediction.get("picks") or [])) if prediction else None,
            "prediction_hit": prediction_hit,
            "ai_pick": ai_pick,
            "ai_hit": ai_hit,
            "ou_cheap": ou_cheap,
            "ou_hit": ou_hit,
        })

    # 按比赛日聚合（新→旧）
    daily_map: dict[str, dict] = {}
    for r in records:
        d = daily_map.setdefault(r["matchday"], {
            "matchday": r["matchday"],
            "matches": [],
            "total": 0,
            "all_hit": 0,
            "value_n": 0,
            "value_hit": 0,
            "value_fp_sum": 0.0,
            "pred_n": 0,
            "pred_hit": 0,
            "ai_n": 0,
            "ai_hit": 0,
        })
        d["matches"].append(r)
        if r["best_side"] is not None:
            d["total"] += 1
            if r["hit"]:
                d["all_hit"] += 1
            if r["verdict"] == "有价值":
                d["value_n"] += 1
                if r["hit"]:
                    d["value_hit"] += 1
                if r["best_fp"] is not None:
                    d["value_fp_sum"] += r["best_fp"]
        if r["prediction_hit"] is not None:
            d["pred_n"] += 1
            if r["prediction_hit"]:
                d["pred_hit"] += 1
        if r["ai_hit"] is not None:
            d["ai_n"] += 1
            if r["ai_hit"]:
                d["ai_hit"] += 1

    daily = []
    for matchday in sorted(daily_map, reverse=True):
        d = daily_map[matchday]
        daily.append({
            "matchday": d["matchday"],
            "total": d["total"],
            "all_hit": d["all_hit"],
            "all_rate": _rate(d["all_hit"], d["total"]),
            "value_n": d["value_n"],
            "value_hit": d["value_hit"],
            "value_rate": _rate(d["value_hit"], d["value_n"]),
            "value_avg_fp": round(d["value_fp_sum"] / d["value_n"], 4) if d["value_n"] else None,
            "pred_n": d["pred_n"],
            "pred_hit": d["pred_hit"],
            "pred_rate": _rate(d["pred_hit"], d["pred_n"]),
            "ai_n": d["ai_n"],
            "ai_hit": d["ai_hit"],
            "ai_rate": _rate(d["ai_hit"], d["ai_n"]),
            "matches": d["matches"],
        })

    # 汇总（从 daily_map 取，含未写入响应的中间字段 value_fp_sum）
    dm_vals = daily_map.values()
    total = sum(d["total"] for d in dm_vals)
    all_hit = sum(d["all_hit"] for d in dm_vals)
    value_n = sum(d["value_n"] for d in dm_vals)
    value_hit = sum(d["value_hit"] for d in dm_vals)
    value_fp_sum = sum(d["value_fp_sum"] for d in dm_vals)
    pred_n = sum(d["pred_n"] for d in dm_vals)
    pred_hit = sum(d["pred_hit"] for d in dm_vals)
    ai_n = sum(d["ai_n"] for d in dm_vals)
    ai_hit = sum(d["ai_hit"] for d in dm_vals)
    ou_n = sum(1 for r in records if r["ou_cheap"])
    ou_hit = sum(1 for r in records if r["ou_cheap"] and r["ou_hit"])

    return {
        "days": out_days,
        "mode": "open" if open_mode else "close",
        "range": range_days,
        "summary": {
            "total": total,
            "all_hit": all_hit,
            "all_rate": _rate(all_hit, total),
            "value_n": value_n,
            "value_hit": value_hit,
            "value_rate": _rate(value_hit, value_n),
            "value_avg_fp": round(value_fp_sum / value_n, 4) if value_n else None,
            "pred_n": pred_n,
            "pred_hit": pred_hit,
            "pred_rate": _rate(pred_hit, pred_n),
            "ai_n": ai_n,
            "ai_hit": ai_hit,
            "ai_rate": _rate(ai_hit, ai_n),
            "ou_n": ou_n,
            "ou_hit": ou_hit,
            "ou_rate": _rate(ou_hit, ou_n),
        },
        "daily": daily,
    }


@router.get("/prediction-label-stats")
async def prediction_label_stats(
    days: int = Query(90, description="回溯天数（默认近 90 天，1~365）"),
    mode: str = Query("close", description="口径：close=尾盘，open=初盘"),
    db: AsyncSession = Depends(get_db),
):
    """规则标签命中率统计：近 N 天已结算场次，按预测提取规则标签分组统计命中率。

    命中口径与 /history 的 pred 一致（双选任一命中），赛果更新后本接口现算自动刷新。
    mode=open 时按初盘口径（prediction_open）统计。
    """
    days = max(1, min(days, 365))
    open_mode = (mode == "open")
    today = datetime.now(_BEIJING).date()
    start_day = today - timedelta(days=days - 1)
    start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
    end_ts = datetime.combine(today, datetime.min.time()) + timedelta(days=1, hours=12)

    m_res = await db.execute(
        select(Match.id, Match.home_score, Match.away_score).where(
            Match.kickoff_time >= start_ts,
            Match.kickoff_time < end_ts,
            Match.home_score.is_not(None),
            Match.away_score.is_not(None),
        )
    )
    mrows = m_res.all()
    mids = [int(r.id) for r in mrows]

    snap_map: dict[int, dict] = {}
    if mids:
        s_res = await db.execute(
            select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id.in_(mids))
        )
        for s in s_res.scalars():
            snap_map[int(s.match_id)] = s.analysis_json

    jczq_map: dict[int, JczqPlayOddsSnapshot] = await _jczq_map(db, mids, desc=True)

    label_stats: dict[str, list[int]] = {}
    for r in mrows:
        mid = int(r.id)
        analysis = snap_map.get(mid)
        if not isinstance(analysis, dict):
            continue
        if open_mode:
            prediction = analysis.get("prediction_open")
            if not isinstance(prediction, dict):
                prediction = prediction_open_from_analysis(analysis)
        else:
            prediction = analysis.get("prediction")
            if not isinstance(prediction, dict):
                prediction = prediction_from_analysis(analysis)
        if not isinstance(prediction, dict):
            continue
        hhad_line = jczq_map.get(mid).hhad_line if jczq_map.get(mid) else None
        prediction_hit, _ = hit_prediction(prediction, r.home_score - r.away_score, hhad_line)
        if prediction_hit is None:
            continue
        label = prediction.get("label") or "未知"
        n_hit = label_stats.setdefault(label, [0, 0])
        n_hit[0] += 1
        if prediction_hit:
            n_hit[1] += 1

    labels = []
    for label in PREDICTION_LABEL_ORDER:
        n, hit = label_stats.get(label, [0, 0])
        labels.append({"label": label, "n": n, "hit": hit, "rate": _rate(hit, n)})
    for label in sorted(label_stats):
        if label not in PREDICTION_LABEL_ORDER:
            n, hit = label_stats[label]
            labels.append({"label": label, "n": n, "hit": hit, "rate": _rate(hit, n)})

    total_n = sum(v[0] for v in label_stats.values())
    total_hit = sum(v[1] for v in label_stats.values())

    return {
        "days": days,
        "total_n": total_n,
        "total_hit": total_hit,
        "total_rate": _rate(total_hit, total_n),
        "labels": labels,
    }


@router.get("/prediction-label-matches")
async def prediction_label_matches(
    label: str = Query(..., description="规则标签"),
    days: int = Query(90, description="回溯天数（默认近 90 天，1~365）"),
    mode: str = Query("close", description="口径：close=尾盘，open=初盘"),
    db: AsyncSession = Depends(get_db),
):
    """规则标签下近 N 天赛事明细（含实际赛果）+ 联赛分组统计。

    mode 决定使用 prediction（尾盘）还是 prediction_open（初盘）；
    命中口径与对应档位的 /prediction-label-stats 一致（双选任一命中）。
    返回 leagues 为该规则下按联赛聚合的命中率，供前端按联赛查看/筛选。
    """
    open_mode = (mode == "open")
    days = max(1, min(days, 365))
    today = datetime.now(_BEIJING).date()
    start_day = today - timedelta(days=days - 1)
    start_ts = datetime.combine(start_day, datetime.min.time()) + timedelta(hours=12)
    end_ts = datetime.combine(today, datetime.min.time()) + timedelta(days=1, hours=12)

    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")

    m_res = await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(
            Match.kickoff_time >= start_ts,
            Match.kickoff_time < end_ts,
            Match.home_score.is_not(None),
            Match.away_score.is_not(None),
        )
        .order_by(Match.kickoff_time.desc(), Match.id.desc())
    )
    mrows = m_res.all()
    mids = [int(m.id) for m, *_ in mrows]

    snap_map: dict[int, dict] = {}
    if mids:
        s_res = await db.execute(
            select(ValueAnalysisSnapshot).where(ValueAnalysisSnapshot.match_id.in_(mids))
        )
        for s in s_res.scalars():
            snap_map[int(s.match_id)] = s.analysis_json

    jczq_map: dict[int, JczqPlayOddsSnapshot] = await _jczq_map(db, mids, desc=True)

    matches = []
    league_stats: dict[str, list[int]] = {}
    n = 0
    hit = 0
    for m, hname, aname, lname in mrows:
        mid = int(m.id)
        analysis = snap_map.get(mid)
        if not isinstance(analysis, dict):
            continue
        if open_mode:
            prediction = analysis.get("prediction_open")
            if not isinstance(prediction, dict):
                prediction = prediction_open_from_analysis(analysis)
        else:
            prediction = analysis.get("prediction")
            if not isinstance(prediction, dict):
                prediction = prediction_from_analysis(analysis)
        if not isinstance(prediction, dict):
            continue
        if (prediction.get("label") or "未知") != label:
            continue
        hs, aw = m.home_score, m.away_score
        diff = hs - aw
        hhad_line = jczq_map.get(mid).hhad_line if jczq_map.get(mid) else None
        prediction_hit, _ = hit_prediction(prediction, diff, hhad_line)
        if prediction_hit is None:
            continue
        n += 1
        if prediction_hit:
            hit += 1
        league = _league_label(m, lname)
        lg_n_hit = league_stats.setdefault(league or "未知联赛", [0, 0])
        lg_n_hit[0] += 1
        if prediction_hit:
            lg_n_hit[1] += 1
        matches.append({
            "match_id": mid,
            "matchday": (m.kickoff_time - timedelta(hours=12)).date().isoformat(),
            "match_num": m.match_num,
            "league": league,
            "home": hname or None,
            "away": aname or None,
            "kickoff": m.kickoff_time.strftime("%H:%M") if m.kickoff_time else None,
            "score": f"{hs}-{aw}",
            "actual": _actual_outcome(hs, aw),
            "hhad": actual_hhad(diff, hhad_line),
            "hhad_line": hhad_line,
            "picks": " + ".join(p.get("label", "") for p in (prediction.get("picks") or [])),
            "prediction_hit": prediction_hit,
        })

    return {
        "label": label,
        "days": days,
        "mode": "open" if open_mode else "close",
        "n": n,
        "hit": hit,
        "rate": _rate(hit, n),
        "leagues": [
            {"league": lg, "n": v[0], "hit": v[1], "rate": _rate(v[1], v[0])}
            for lg, v in sorted(league_stats.items(), key=lambda x: (-x[1][0], x[0]))
        ],
        "matches": matches,
    }


# ===========================================================================
# 串关方案（规则 + AI 诊断融合）
#   初盘提取 → 收窄单选(原始收窄命中率) / 双选原样(原始规则命中率)
#   AI 诊断融合：AI 组合与提取一致/收窄加分、部分分歧/方向冲突降权；
#                单选方向被 AI 覆盖的场次优先，冲突场次优先排除（候选不足回退）
#   排除高热门(竞彩最低赔<1.60) → 第三档(日职/日乙/韩K)严格次选 → 两腿不同联赛
#   → 五大优先 → 同率时主导赔率更低(隐含概率更高)优先
#   方案A：1单选+1双选(2注) ROI≥2.0（串≥4.0）；方案B：2单选(1注) ROI≥3.5（串≥3.5）
#   方案C：高置信单选+双选(2注)，S0→S1 梯度（仍需 AI 诊断）：
#     S0 严格：单选规则命中率≥65%、赔率≤2.5、串≥4.0；
#     S1 扩展：命中率≥60%、赔率≤2.8、串≥3.5（S0 无单时才启用）。
# ===========================================================================
_PL_MIN_N = 12
_PL_FAV = 1.60
_PL_ROI_A = 2.0
_PL_ROI_B = 3.5
_PL_ROI_C = 2.0
_PL_C_MAX_ODDS = 2.5
_PL_C_MIN_RATE = 0.65
_PL_ROI_C1 = 1.75
_PL_C1_MAX_ODDS = 2.8
_PL_C1_MIN_RATE = 0.60
_PL_LOW = ("日职", "日乙", "韩K")
_PL_BIG5 = ("英超", "西甲", "意甲", "德甲", "法甲")
_PL_CN = {"home": "主", "draw": "平", "away": "客"}

# AI 诊断组合 → (market, outcome)；按最长优先扫描，避免把「让平」拆成「让+平」
_PL_AI_TOKENS = ("让胜", "让平", "让负", "胜", "平", "负")
_PL_AI_KEY = {
    "让胜": ("hhad", "home"), "让平": ("hhad", "draw"), "让负": ("hhad", "away"),
    "胜": ("had", "home"), "平": ("had", "draw"), "负": ("had", "away"),
}
# 融合调权：inside=AI在提取范围内进一步收窄（最强确认）；outside=部分分歧；conflict=方向相反
_PL_AI_ADJ = {"exact": 0.02, "inside": 0.06, "outside": -0.08, "conflict": -0.25}
_PL_AI_NOTE = {
    "exact": "AI与提取一致",
    "inside": "AI收窄（提取子集）",
    "outside": "AI部分分歧",
    "conflict": "AI与提取冲突",
}


def _pl_f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _pl_pref(league: str | None) -> int:
    lg = league or ""
    if any(x in lg for x in _PL_LOW):
        return 0
    if any(x in lg for x in _PL_BIG5):
        return 2
    return 1


def _pl_pick_hit(pick: dict, diff: int, line) -> bool | None:
    if pick.get("market") == "had":
        act = "home" if diff > 0 else ("draw" if diff == 0 else "away")
        return act == pick.get("outcome")
    if line is None:
        return None
    adj = diff + float(line)
    act = "home" if adj > 0 else ("draw" if adj == 0 else "away")
    return act == pick.get("outcome")


def _pl_ai_keys(ai_pick: str | None) -> list[tuple[str, str]] | None:
    """AI 诊断组合文本（如「让平+让负」）→ [(market, outcome), ...]。"""
    if not ai_pick:
        return None
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(ai_pick):
        for t in _PL_AI_TOKENS:
            if ai_pick.startswith(t, i):
                k = _PL_AI_KEY[t]
                if k not in out:
                    out.append(k)
                i += len(t)
                break
        else:
            i += 1
    return out or None


def _pl_ai_info(lg, m) -> dict:
    """AI 诊断与规则提取的融合信息：一致度、是否覆盖单选方向、融合调权。"""
    ai_pick = lg.get("ai_pick")
    ai_keys = _pl_ai_keys(ai_pick)
    if not ai_keys:
        return {"ai_pick": None, "ai_status": None, "ai_single": None,
                "ai_cover": None, "ai_adjust": 0.0, "ai_note": None}
    leg_keys = set(lg["keys"])
    ai_set = set(ai_keys)
    if ai_set == leg_keys:
        status = "exact"
    elif ai_set < leg_keys:
        status = "inside"
    elif ai_set & leg_keys:
        status = "outside"
    else:
        status = "conflict"
    dom = (m or {}).get("dom")
    covered = [k for k in ai_keys if k in leg_keys]
    # AI 只给出 1 项且在提取范围内 → 直接作为更细的单选
    ai_single = covered[0] if (len(ai_keys) == 1 and covered) else None
    cover = bool(ai_single) or (dom in ai_set)
    adjust = _PL_AI_ADJ.get(status, 0.0)
    if status == "outside" and cover:
        adjust = -0.02
    return {"ai_pick": ai_pick, "ai_status": status, "ai_single": ai_single,
            "ai_cover": cover, "ai_adjust": adjust, "ai_note": _PL_AI_NOTE.get(status)}


def _pl_fused_rate(rate: float, adjust: float) -> float:
    return round(max(0.0, min(1.0, rate + adjust)), 4)


def _pl_extract(analysis: dict):
    if not isinstance(analysis, dict):
        return None
    pred = analysis.get("prediction_open")
    if not isinstance(pred, dict):
        pred = prediction_open_from_analysis(analysis)
    if not isinstance(pred, dict) or not pred.get("picks"):
        return None
    mk = analysis.get("markets") or {}
    had = {k: _pl_f(v) for k, v in ((mk.get("1x2") or {}).get("jczq_odds") or {}).items()}
    hh = {k: _pl_f(v) for k, v in ((mk.get("handicap") or {}).get("jczq_odds") or {}).items()}
    picks = pred["picks"]
    keys, odds = [], []
    for p in picks:
        src = had if p.get("market") == "had" else hh
        o = src.get(p.get("outcome"))
        if o is None or o <= 1.0:
            return None
        keys.append((p["market"], p["outcome"]))
        odds.append(o)
    hv = [x for x in (had.get("home"), had.get("draw"), had.get("away")) if x]
    if not hv:
        # 未开售胜平负（仅让球盘）时，用让球三向最低赔做高热门判定
        hv = [x for x in (hh.get("home"), hh.get("draw"), hh.get("away")) if x]
    return {"label": pred.get("label") or "未知", "mode": pred.get("mode"),
            "keys": keys, "odds": odds,
            "n": len(picks), "fav": min(hv) if hv else None,
            # 全盘口三向赔率：方案C 可能落到预测提取之外的 AI 极端项
            "had_odds": {k: v for k, v in had.items() if v and v > 1.0},
            "hhad_odds": {k: v for k, v in hh.items() if v and v > 1.0}}


def _pl_line_sq():
    return (
        select(JczqPlayOddsSnapshot.hhad_line)
        .where(JczqPlayOddsSnapshot.match_id == Match.id)
        .order_by(JczqPlayOddsSnapshot.snapshot_time.desc())
        .limit(1)
        .correlate(Match)
        .scalar_subquery()
    )


async def _pl_ai_map(db, match_ids: list[int]) -> dict[int, str | None]:
    """当前模型/提示词版本下，每场的 AI 诊断组合（无诊断则不返回）。

    ai_diagnoses 本身是缓存小表（按需生成），直接按版本取全量后再按需过滤，
    避免历史接口传入上千个 match_id 时触发 IN 参数上限。
    """
    if not match_ids:
        return {}
    wanted = set(match_ids)
    rows = (await db.execute(
        select(AiDiagnosis.match_id, AiDiagnosis.pick).where(
            AiDiagnosis.model == ai_llm_config()["model"],
            AiDiagnosis.prompt_version == AI_PROMPT_VERSION,
            AiDiagnosis.pick.is_not(None),
        )
    )).all()
    return {int(mid): pick for mid, pick in rows if int(mid) in wanted}


async def _pl_build_model(db, before_day, window_days: int = 180):
    """按截止日建模：默认取近 window_days 天（不含当天）已结算快照；window_days<=0 表示全部历史。"""
    line_sq = _pl_line_sq()
    conds = [
        Match.home_score.is_not(None),
        Match.away_score.is_not(None),
        ValueAnalysisSnapshot.matchday_date < before_day,
    ]
    if window_days and window_days > 0:
        conds.append(ValueAnalysisSnapshot.matchday_date >= before_day - timedelta(days=window_days))
    res = await db.execute(
        select(ValueAnalysisSnapshot.analysis_json, Match.home_score, Match.away_score, line_sq)
        .join(Match, Match.id == ValueAnalysisSnapshot.match_id)
        .where(*conds)
    )
    st = defaultdict(lambda: {"n": 0, "any": 0, "pk": defaultdict(int),
                              "res_had": defaultdict(int), "res_hhad": defaultdict(int)})
    for a, hs, aw, line in res.all():
        lg = _pl_extract(a)
        if not lg:
            continue
        diff = int(hs) - int(aw)
        ln = _pl_f(line)
        hits = [_pl_pick_hit({"market": k[0], "outcome": k[1]}, diff, ln) for k in lg["keys"]]
        if any(h is None for h in hits):
            continue
        e = st[lg["label"]]
        e["n"] += 1
        e["any"] += int(any(hits))
        for k, h in zip(lg["keys"], hits):
            if h:
                e["pk"][k] += 1
        act = "home" if diff > 0 else ("draw" if diff == 0 else "away")
        e["res_had"][act] += 1
        if ln is not None:
            adj = diff + ln
            e["res_hhad"]["home" if adj > 0 else ("draw" if adj == 0 else "away")] += 1
    model = {}
    for lb, e in st.items():
        n = e["n"]
        dom = max(e["pk"], key=lambda k: e["pk"][k]) if e["pk"] else None
        dh = e["pk"][dom] if dom else 0
        model[lb] = {"n": n, "any_raw": e["any"] / n, "dom": dom, "dom_raw": dh / n,
                     "pk": dict(e["pk"]), "res_had": dict(e["res_had"]), "res_hhad": dict(e["res_hhad"])}
    return model, sum(v["n"] for v in model.values())


async def _pl_day_legs(db, start_ts, end_ts):
    line_sq = _pl_line_sq()
    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")
    res = await db.execute(
        select(Match, HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh,
               ValueAnalysisSnapshot.analysis_json, line_sq)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .outerjoin(ValueAnalysisSnapshot, ValueAnalysisSnapshot.match_id == Match.id)
        .where(Match.kickoff_time >= start_ts, Match.kickoff_time < end_ts)
        .order_by(Match.kickoff_time.asc(), Match.id.asc())
    )
    rows = res.all()
    ai_map = await _pl_ai_map(db, [int(m.id) for m, *_ in rows])
    legs = []
    for m, hname, aname, lname, a, line in rows:
        lg = _pl_extract(a)
        if not lg:
            continue
        hs, aw = m.home_score, m.away_score
        settled = hs is not None and aw is not None
        ln = _pl_f(line)
        actual = hhad = None
        if settled:
            diff = int(hs) - int(aw)
            actual = "home" if diff > 0 else ("draw" if diff == 0 else "away")
            if ln is not None:
                adj = diff + ln
                hhad = "home" if adj > 0 else ("draw" if adj == 0 else "away")
            hits = [_pl_pick_hit({"market": k[0], "outcome": k[1]}, diff, ln) for k in lg["keys"]]
            if any(h is None for h in hits):
                continue
            any_hit = any(hits)
        else:
            hits = [None] * lg["n"]
            any_hit = None
        league = _league_label(m, lname)
        legs.append({
            "match_id": int(m.id), "match_num": m.match_num, "league": league,
            "home": hname or m.home_team_name, "away": aname or m.away_team_name,
            "kickoff": m.kickoff_time.strftime("%H:%M") if m.kickoff_time else None,
            "score": f"{hs}-{aw}" if settled else None,
            "actual": actual, "hhad": hhad,
            "label": lg["label"], "keys": lg["keys"], "odds": lg["odds"],
            "hits": hits, "any": any_hit, "fav": lg["fav"], "n": lg["n"],
            "pref": _pl_pref(league),
            "deep_hhad": lg.get("mode") == "hhad_only",
            "ai_pick": ai_map.get(int(m.id)),
            "had_odds": lg.get("had_odds"), "hhad_odds": lg.get("hhad_odds"),
        })
    return legs


def _pl_single_of(lg, model):
    m = model.get(lg["label"])
    if not m or not m["dom"]:
        return None
    for k, o, h in zip(lg["keys"], lg["odds"], lg["hits"]):
        if k == m["dom"]:
            return k, o, h
    return None


def _pl_pick(legs, model, need_double, target_roi):
    """规则模型 + AI 诊断融合出单（方案A/B）。

    - 单选：优先采用 AI 收窄出的单选项，否则用规则主导项；
    - 融合调权：AI 与提取一致/收窄加分，部分分歧/冲突减分。
    """
    singles, doubles = [], []
    for lg in legs:
        m = model.get(lg["label"])
        if not m or m["n"] < _PL_MIN_N:
            continue
        if lg["fav"] is not None and lg["fav"] < _PL_FAV:
            continue
        deep = bool(lg.get("deep_hhad"))
        info = _pl_ai_info(lg, m)
        s = _pl_single_of(lg, model)
        if info["ai_single"]:
            for k, o, h in zip(lg["keys"], lg["odds"], lg["hits"]):
                if k == info["ai_single"]:
                    s = (k, o, h)
                    break
        if s:
            rate = (m.get("pk") or {}).get(s[0], 0) / max(1, m["n"])
            singles.append({
                "leg": lg, "key": s[0], "odds": s[1], "hit": s[2],
                "rate": rate, "rate_fused": _pl_fused_rate(rate, info["ai_adjust"]),
                "ai_pick": info["ai_pick"], "ai_status": info["ai_status"],
                "ai_cover": info["ai_cover"], "ai_adjust": info["ai_adjust"],
                "pref": lg["pref"], "deep": deep,
            })
        if lg["n"] == 2:
            doubles.append({
                "leg": lg, "rate": m["any_raw"],
                "rate_fused": _pl_fused_rate(m["any_raw"], info["ai_adjust"]),
                "ai_pick": info["ai_pick"], "ai_status": info["ai_status"],
                "ai_adjust": info["ai_adjust"],
                "minodds": min(lg["odds"]), "pref": lg["pref"], "deep": deep,
            })

    def _solve(ss, dd):
        best = None
        if need_double:
            feas = [(s, d) for s in ss for d in dd
                    if s["leg"]["match_id"] != d["leg"]["match_id"]
                    and s["odds"] * d["minodds"] >= target_roi * 2]
            # AI 与规则提取方向冲突的场次先排除；不足时再放开
            nocf = [x for x in feas if x[0]["ai_status"] != "conflict" and x[1]["ai_status"] != "conflict"]
            feas = nocf or feas
            nonlow = [x for x in feas if x[0]["pref"] > 0 and x[1]["pref"] > 0]
            feas = nonlow or feas
            diff = [x for x in feas if x[0]["leg"]["league"] != x[1]["leg"]["league"]]
            use = diff or feas
            for s, d in use:
                sc = (round(s["rate_fused"], 4), round(s["rate"], 4), s["pref"],
                      -round(s["odds"], 4), round(d["rate_fused"], 4), round(d["rate"], 4),
                      d["pref"], -round(d["minodds"], 4))
                if best is None or sc > best[0]:
                    best = (sc, s, d)
        else:
            feas = []
            for i in range(len(ss)):
                for j in range(i + 1, len(ss)):
                    a, b = ss[i], ss[j]
                    if a["leg"]["match_id"] != b["leg"]["match_id"] and a["odds"] * b["odds"] >= target_roi:
                        feas.append((a, b))
            # AI 未覆盖该单选方向（或与提取冲突）的场次先排除；不足时再放开
            nocf = [x for x in feas if x[0]["ai_cover"] is not False and x[1]["ai_cover"] is not False]
            feas = nocf or feas
            nonlow = [x for x in feas if x[0]["pref"] > 0 and x[1]["pref"] > 0]
            feas = nonlow or feas
            diff = [x for x in feas if x[0]["leg"]["league"] != x[1]["leg"]["league"]]
            use = diff or feas
            for a, b in use:
                hi, lo = (a, b) if a["rate_fused"] >= b["rate_fused"] else (b, a)
                sc = (round(lo["rate_fused"], 4), round(hi["rate_fused"], 4),
                      round(lo["rate"], 4), round(hi["rate"], 4),
                      hi["pref"] + lo["pref"], -round(hi["odds"], 4), -round(lo["odds"], 4))
                if best is None or sc > best[0]:
                    best = (sc, a, b)
        return best

    # 深盘让球（竞彩未开售胜平负）仅作兜底：优先只用常规场次组合，不足时才纳入
    best = _solve([s for s in singles if not s["deep"]],
                  [d for d in doubles if not d["deep"]])
    if best is None:
        best = _solve(singles, doubles)
    return best, singles, doubles


def _pl_leg_odds(lg, key):
    """按选项取盘口赔率（可落在预测提取之外）。"""
    src = lg.get("had_odds") if key[0] == "had" else lg.get("hhad_odds")
    o = (src or {}).get(key[1])
    return o if (o and o > 1.0) else None


def _pl_leg_hit(lg, key):
    act = lg.get("actual") if key[0] == "had" else lg.get("hhad")
    return None if act is None else act == key[1]


def _pl_c_single(lg, m):
    """方案C 的逻辑单选（AI 确认档）。

    - 让球口径：AI 组合为「让平 + 一个极端项」时取极端项，默认排除让平；
      极端项允许落在预测提取之外（该场盘口有赔率即可）。
    - 胜平负/混合口径：规则主导项必须在双选内赔率最低（市场首选）才入选。
    - 混合盘口 / 深盘让球 / 纯极端双选（让胜+让负）不做单选。
    """
    ai_keys = _pl_ai_keys(lg.get("ai_pick"))
    if not ai_keys or lg.get("deep_hhad"):
        return None
    keys = list(lg["keys"])
    if len({k[0] for k in keys}) != 1:
        return None
    hhad = [k for k in ai_keys if k[0] == "hhad"]
    if len(ai_keys) == 2 and len(hhad) == 2 and ("hhad", "draw") in hhad:
        return next(k for k in hhad if k != ("hhad", "draw"))
    dom = (m or {}).get("dom")
    if dom not in keys:
        return None
    if keys.index(dom) != min(range(len(keys)), key=lambda i: lg["odds"][i]):
        return None
    return dom


def _pl_pick_c(legs, model, doubles, target_roi=_PL_ROI_C,
               max_odds=_PL_C_MAX_ODDS, min_rate=_PL_C_MIN_RATE):
    """方案C：高置信单选 + 双选（2 注，单选赔率 × 双选最低赔 ≥ 4.0）。

    单选来源同 AI 逻辑确认档，再叠加规则命中率门槛；双选复用方案A 的双选腿。
    返回 (best, singles)。
    """
    singles = []
    for lg in legs:
        m = model.get(lg["label"])
        if not m or m["n"] < _PL_MIN_N:
            continue
        if lg["fav"] is not None and lg["fav"] < _PL_FAV:
            continue
        key = _pl_c_single(lg, m)
        if key is None:
            continue
        odds = _pl_leg_odds(lg, key)
        if odds is None or (max_odds is not None and odds > max_odds):
            continue
        info = _pl_ai_info(lg, m)
        rate = (m.get("pk") or {}).get(key, 0) / max(1, m["n"])
        if rate <= 0:
            # 提取之外的 AI 极端项没有历史占比，用市场隐含兜底
            rate = 1.0 / odds
        if rate < min_rate:
            continue
        singles.append({
            "leg": lg, "key": key, "odds": odds, "hit": _pl_leg_hit(lg, key),
            "rate": round(rate, 4), "rate_fused": round(rate, 4),
            "ai_pick": info["ai_pick"], "ai_status": info["ai_status"],
            "ai_cover": True, "ai_adjust": 0.0,
            "pref": lg["pref"], "deep": False,
        })

    target = target_roi * 2  # 2 注，串关赔率需 ≥ 4.0

    def _solve(dd):
        feas = []
        for s in singles:
            for d in dd:
                if s["leg"]["match_id"] == d["leg"]["match_id"]:
                    continue
                if s["odds"] * d["minodds"] >= target:
                    feas.append((s, d))
        if not feas:
            return None
        nonlow = [x for x in feas if x[0]["pref"] > 0 and x[1]["pref"] > 0]
        feas = nonlow or feas
        diff = [x for x in feas if x[0]["leg"]["league"] != x[1]["leg"]["league"]]
        use = diff or feas
        best = None
        for s, d in use:
            sc = (round(s["rate"], 4), round(d["rate_fused"], 4), s["pref"] + d["pref"],
                  -round(s["odds"], 4))
            if best is None or sc > best[0]:
                best = (sc, s, d)
        return best

    best = _solve([d for d in doubles if not d["deep"]])
    if best is None:
        best = _solve(doubles)
    return best, singles


def _pl_pick_c_ladder(legs, model, doubles):
    """方案C S0→S1 梯度：先严格档，不出单再放宽一档。返回 (best, scenario)。"""
    plan, _ = _pl_pick_c(legs, model, doubles, _PL_ROI_C, _PL_C_MAX_ODDS, _PL_C_MIN_RATE)
    if plan:
        return plan, "S0"
    plan, _ = _pl_pick_c(legs, model, doubles, _PL_ROI_C1, _PL_C1_MAX_ODDS, _PL_C1_MIN_RATE)
    if plan:
        return plan, "S1"
    return None, None


def _pl_meta(m):
    """规则统计元数据：样本量、命中选项分布、实际胜平负/让球分布。"""
    n = (m or {}).get("n") or 0
    nn = max(1, n)
    hit_dist = [{"option": ("胜平负·" if k[0] == "had" else "让球·") + _PL_CN.get(k[1], k[1]),
                 "count": c, "rate": round(c / nn, 4)}
                for k, c in sorted(((m or {}).get("pk") or {}).items(), key=lambda x: -x[1])]
    return {"n": n, "hit_dist": hit_dist,
            "result_had": dict((m or {}).get("res_had") or {}),
            "result_hhad": dict((m or {}).get("res_hhad") or {})}


def _pl_leg_out(lg, model):
    m = model.get(lg["label"]) or {}
    info = _pl_ai_info(lg, m)
    return {
        "match_id": lg["match_id"], "match_num": lg["match_num"], "league": lg["league"],
        "home": lg["home"], "away": lg["away"], "kickoff": lg["kickoff"], "score": lg["score"],
        "rule": lg["label"], "rule_rate": m.get("any_raw"), "narrow_rate": m.get("dom_raw"),
        "narrow_option": (("%s·%s" % ("胜平负" if (m.get("dom") or ("", ""))[0] == "had" else "让球",
                                      _PL_CN.get((m.get("dom") or ("", ""))[1], "")))
                          if m.get("dom") else None),
        "picks": [{"market": k[0], "outcome": k[1],
                   "label": ("胜平负·" if k[0] == "had" else "让球·") + _PL_CN.get(k[1], k[1]),
                   "odds": o} for k, o in zip(lg["keys"], lg["odds"])],
        "ai_pick": info["ai_pick"], "ai_status": info["ai_status"],
        "ai_note": info["ai_note"], "ai_cover": info["ai_cover"],
        "hit": lg["any"],
    }


@router.get("/parlay")
async def value_analysis_parlay(
    date: str | None = Query(None, description="比赛日 YYYY-MM-DD（北京时间），缺省=今天"),
    window_days: int = Query(90, description="命中率统计窗口天数（不含当天）；0=全部历史"),
    db: AsyncSession = Depends(get_db),
):
    """价值分析·串关方案（固化规则每日出单：方案A 单选+双选 / 方案B 双单选）。"""
    day = datetime.now(_BEIJING).date()
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "date 需为 YYYY-MM-DD 格式"}
    window_days = max(0, min(window_days, 730))
    start_ts = datetime.combine(day, datetime.min.time()) + timedelta(hours=12)
    end_ts = start_ts + timedelta(days=1)

    model, model_n = await _pl_build_model(db, day, window_days)
    legs = await _pl_day_legs(db, start_ts, end_ts)
    ai_covered = sum(1 for lg in legs if lg.get("ai_pick"))

    plans = {"A": None, "B": None, "C": None}
    pools = {"singles": [], "doubles": []}
    if legs:
        bA, singles, doubles = _pl_pick(legs, model, True, _PL_ROI_A)
        bB, _, _ = _pl_pick(legs, model, False, _PL_ROI_B)
        bC, c_scenario = _pl_pick_c_ladder(legs, model, doubles)

        def _soleg(x):
            lg = x["leg"]
            return {**_pl_leg_out(lg, model), "hit": x["hit"], "single": {
                "market": x["key"][0], "outcome": x["key"][1],
                "label": ("胜平负·" if x["key"][0] == "had" else "让球·") + _PL_CN.get(x["key"][1], x["key"][1]),
                "odds": x["odds"], "hit": x["hit"], "rate": x["rate"],
                "rate_fused": x.get("rate_fused"), "ai_cover": x.get("ai_cover"),
                "ai_adjust": x.get("ai_adjust"), "ai_pick": x.get("ai_pick"),
                "ai_status": x.get("ai_status")}}

        if bA:
            _, s, d = bA
            sl, dl = s["leg"], d["leg"]
            parlay = s["odds"] * d["minodds"]
            dpay = sum(o for o, h in zip(dl["odds"], dl["hits"]) if h) if dl["any"] else 0.0
            hit = (bool(s["hit"]) and dl["any"]) if (s["hit"] is not None and dl["any"] is not None) else None
            plans["A"] = {
                "target_roi": _PL_ROI_A, "tickets": 2, "parlay_odds": round(parlay, 3),
                "hit_roi": round(parlay / 2, 3),
                "single": _soleg(s),
                "double": _pl_leg_out(dl, model),
                "hit": hit,
                "payout": round((s["odds"] if s["hit"] else 0.0) * dpay, 3) if hit is not None else None,
            }
        if bB:
            _, a, b = bB
            parlay = a["odds"] * b["odds"]
            hit = (bool(a["hit"]) and bool(b["hit"])) if (a["hit"] is not None and b["hit"] is not None) else None
            plans["B"] = {
                "target_roi": _PL_ROI_B, "tickets": 1, "parlay_odds": round(parlay, 3),
                "hit_roi": round(parlay, 3), "leg1": _soleg(a), "leg2": _soleg(b),
                "hit": hit, "payout": round(parlay, 3) if hit else (0.0 if hit is not None else None),
            }
        if bC:
            _, s, d = bC
            sl, dl = s["leg"], d["leg"]
            parlay = s["odds"] * d["minodds"]
            dpay = sum(o for o, h in zip(dl["odds"], dl["hits"]) if h) if dl["any"] else 0.0
            hit = (bool(s["hit"]) and dl["any"]) if (s["hit"] is not None and dl["any"] is not None) else None
            plans["C"] = {
                "scenario": c_scenario,
                "target_roi": _PL_ROI_C if c_scenario == "S0" else _PL_ROI_C1,
                "tickets": 2, "parlay_odds": round(parlay, 3),
                "hit_roi": round(parlay / 2, 3),
                "single": _soleg(s),
                "double": _pl_leg_out(dl, model),
                "hit": hit,
                "payout": round((s["odds"] if s["hit"] else 0.0) * dpay, 3) if hit is not None else None,
            }

        a_sel = plans["A"]["single"]["match_id"] if plans["A"] else None
        a_dbl = plans["A"]["double"]["match_id"] if plans["A"] else None
        b_sel = {plans["B"]["leg1"]["match_id"], plans["B"]["leg2"]["match_id"]} if plans["B"] else set()
        c_sel = ({plans["C"]["single"]["match_id"], plans["C"]["double"]["match_id"]}
                 if plans["C"] else set())
        a_single_odds = bA[1]["odds"] if bA else None

        def _s_item(s):
            lg = s["leg"]
            m = model.get(lg["label"]) or {}
            return {
                "match_id": lg["match_id"], "match_num": lg["match_num"], "league": lg["league"],
                "home": lg["home"], "away": lg["away"], "rule": lg["label"],
                "option": ("胜平负·" if s["key"][0] == "had" else "让球·") + _PL_CN.get(s["key"][1], s["key"][1]),
                "odds": s["odds"], "rate": round(s["rate"], 4),
                "rate_fused": s.get("rate_fused"),
                "ai_pick": s.get("ai_pick"), "ai_status": s.get("ai_status"),
                "ai_cover": s.get("ai_cover"), "ai_adjust": s.get("ai_adjust"),
                "ai_note": _PL_AI_NOTE.get(s.get("ai_status")) if s.get("ai_status") else None,
                "rule_rate": round(m.get("any_raw", 0), 4), "narrow_rate": round(m.get("dom_raw", 0), 4),
                "picks": [{"market": k[0], "outcome": k[1],
                           "label": ("胜平负·" if k[0] == "had" else "让球·") + _PL_CN.get(k[1], k[1]),
                           "odds": o} for k, o in zip(lg["keys"], lg["odds"])],
                **_pl_meta(m), "pref": s["pref"],
                "deep": bool(s.get("deep")),
                "score": lg.get("score"), "actual": lg.get("actual"), "hhad": lg.get("hhad"),
                "selected_A": lg["match_id"] == a_sel, "selected_B": lg["match_id"] in b_sel,
                "selected_C": lg["match_id"] in c_sel,
                "hit": s["hit"],
            }

        def _d_item(d):
            lg = d["leg"]
            m = model.get(lg["label"]) or {}
            feas = a_single_odds is not None and (d["minodds"] * a_single_odds) >= _PL_ROI_A * 2
            return {
                "match_id": lg["match_id"], "match_num": lg["match_num"], "league": lg["league"],
                "home": lg["home"], "away": lg["away"], "rule": lg["label"],
                "picks": [{"market": k[0], "outcome": k[1],
                           "label": ("胜平负·" if k[0] == "had" else "让球·") + _PL_CN.get(k[1], k[1]),
                           "odds": o} for k, o in zip(lg["keys"], lg["odds"])],
                "rate": round(d["rate"], 4),
                "rate_fused": d.get("rate_fused"),
                "ai_pick": d.get("ai_pick"), "ai_status": d.get("ai_status"),
                "ai_adjust": d.get("ai_adjust"),
                "ai_note": _PL_AI_NOTE.get(d.get("ai_status")) if d.get("ai_status") else None,
                "rule_rate": round(m.get("any_raw", 0), 4),
                "narrow_rate": round(m.get("dom_raw", 0), 4),
                **_pl_meta(m), "min_odds": d["minodds"], "pref": d["pref"],
                "feasible_A": feas, "deep": bool(d.get("deep")),
                "score": lg.get("score"), "actual": lg.get("actual"), "hhad": lg.get("hhad"),
                "selected_A": lg["match_id"] == a_dbl, "hit": lg["any"],
            }

        s_items = sorted((_s_item(s) for s in singles),
                         key=lambda x: (x["deep"], -(x["rate_fused"] if x["rate_fused"] is not None else x["rate"]),
                                        -round(x["rate"], 4), -x["pref"], x["odds"]))
        s_top = list(s_items[:5])
        for mid in ({a_sel} | b_sel | c_sel):
            if mid and all(x["match_id"] != mid for x in s_top):
                cand = next((x for x in s_items if x["match_id"] == mid), None)
                if cand:
                    s_top.append(cand)
        pools["singles"] = s_top

        d_items = sorted(
            (_d_item(d) for d in doubles),
            key=lambda x: (0 if x["feasible_A"] else 1, x["deep"],
                           -(x["rate_fused"] if x["rate_fused"] is not None else x["rate"]),
                           -round(x["rate"], 4), -x["pref"], x["min_odds"]),
        )
        d_top = list(d_items[:5])
        if a_dbl and all(x["match_id"] != a_dbl for x in d_top):
            cand = next((x for x in d_items if x["match_id"] == a_dbl), None)
            if cand:
                d_top.append(cand)
        pools["doubles"] = d_top

    return {
        "date": day.isoformat(),
        "mode": "open",
        "model_n": model_n,
        "ai_covered": ai_covered,
        "computed": len(legs) > 0,
        "rules": {
            "min_n": _PL_MIN_N, "fav_min": _PL_FAV,
            "roi_A": _PL_ROI_A, "roi_B": _PL_ROI_B, "roi_C": _PL_ROI_C,
            "c_max_odds": _PL_C_MAX_ODDS, "c_min_rate": _PL_C_MIN_RATE,
            "roi_C1": _PL_ROI_C1, "c1_max_odds": _PL_C1_MAX_ODDS, "c1_min_rate": _PL_C1_MIN_RATE,
            "window_days": window_days,
            "low_leagues": list(_PL_LOW), "big5": list(_PL_BIG5),
            "ai_adjust": dict(_PL_AI_ADJ),
        },
        "plans": plans,
        "pools": pools,
        "message": None if legs else "当日无价值分析快照；请先在「当日分析」点“计算”。",
    }


async def _pl_legs_range(db, start_day, end_day):
    """加载 [start_day, end_day) 内已结算的腿（含比分/让球线/联赛/赔率），供历史聚合与逐日建模。"""
    line_sq = _pl_line_sq()
    HomeTeam = aliased(Team, name="home_team")
    AwayTeam = aliased(Team, name="away_team")
    res = await db.execute(
        select(ValueAnalysisSnapshot.matchday_date, Match,
               HomeTeam.name_zh, AwayTeam.name_zh, League.name_zh,
               ValueAnalysisSnapshot.analysis_json, line_sq)
        .join(Match, Match.id == ValueAnalysisSnapshot.match_id)
        .outerjoin(HomeTeam, HomeTeam.id == Match.home_team_id)
        .outerjoin(AwayTeam, AwayTeam.id == Match.away_team_id)
        .outerjoin(League, League.id == Match.league_id)
        .where(
            Match.home_score.is_not(None),
            Match.away_score.is_not(None),
            ValueAnalysisSnapshot.matchday_date >= start_day,
            ValueAnalysisSnapshot.matchday_date < end_day,
        )
        .order_by(ValueAnalysisSnapshot.matchday_date.asc(), Match.id.asc())
    )
    rows = res.all()
    ai_map = await _pl_ai_map(db, [int(m.id) for _, m, *_ in rows])
    legs = []
    for md, m, hname, aname, lname, a, line in rows:
        lg = _pl_extract(a)
        if not lg:
            continue
        diff = int(m.home_score) - int(m.away_score)
        ln = _pl_f(line)
        hits = [_pl_pick_hit({"market": k[0], "outcome": k[1]}, diff, ln) for k in lg["keys"]]
        if any(h is None for h in hits):
            continue
        actual = "home" if diff > 0 else ("draw" if diff == 0 else "away")
        hhad = None
        if ln is not None:
            adj = diff + ln
            hhad = "home" if adj > 0 else ("draw" if adj == 0 else "away")
        league = _league_label(m, lname)
        legs.append({
            "d": md.isoformat(), "match_id": int(m.id), "match_num": m.match_num, "league": league,
            "home": hname or m.home_team_name, "away": aname or m.away_team_name,
            "kickoff": m.kickoff_time.strftime("%H:%M") if m.kickoff_time else None,
            "score": f"{m.home_score}-{m.away_score}", "actual": actual, "hhad": hhad,
            "label": lg["label"], "keys": lg["keys"], "odds": lg["odds"],
            "hits": hits, "any": any(hits), "fav": lg["fav"], "n": lg["n"], "pref": _pl_pref(league),
            "ai_pick": ai_map.get(int(m.id)),
            "had_odds": lg.get("had_odds"), "hhad_odds": lg.get("hhad_odds"),
        })
    return legs


def _pl_model_from(legs):
    """内存中按腿构建规则模型（用于历史逐日窗口，避免重复读库）。"""
    st = defaultdict(lambda: {"n": 0, "any": 0, "pk": defaultdict(int)})
    for x in legs:
        e = st[x["label"]]
        e["n"] += 1
        e["any"] += int(x["any"])
        for k, h in zip(x["keys"], x["hits"]):
            if h:
                e["pk"][k] += 1
    model = {}
    for lb, e in st.items():
        n = e["n"]
        dom = max(e["pk"], key=lambda k: e["pk"][k]) if e["pk"] else None
        dh = e["pk"][dom] if dom else 0
        model[lb] = {"n": n, "any_raw": e["any"] / n, "dom": dom, "dom_raw": dh / n,
                     "pk": dict(e["pk"])}
    return model


def _pl_hist_row(ds, bA, bB, bC=None, c_scenario=None):
    row = {"date": ds, "A": None, "B": None, "C": None}

    def _hleg(x, with_hit=False):
        lg = x["leg"]
        d = {
            "match_num": lg["match_num"], "home": lg["home"], "away": lg["away"], "league": lg["league"],
            "rule": lg["label"],
            "option": ("胜平负·" if x["key"][0] == "had" else "让球·") + _PL_CN.get(x["key"][1], x["key"][1]),
            "odds": x["odds"], "ai_pick": x.get("ai_pick"),
            "ai_status": x.get("ai_status"),
        }
        if with_hit:
            d["hit"] = x["hit"]
        return d

    if bA:
        _, s, d = bA
        sl, dl = s["leg"], d["leg"]
        parlay = s["odds"] * d["minodds"]
        dpay = sum(o for o, h in zip(dl["odds"], dl["hits"]) if h) if dl["any"] else 0.0
        hit = bool(s["hit"]) and dl["any"]
        row["A"] = {
            "parlay_odds": round(parlay, 3), "hit_roi": round(parlay / 2, 3),
            "hit": hit, "payout": round((s["odds"] if s["hit"] else 0.0) * dpay, 3),
            "single": _hleg(s),
            "double": {"match_num": dl["match_num"], "home": dl["home"], "away": dl["away"], "league": dl["league"],
                       "rule": dl["label"], "min_odds": d["minodds"],
                       "ai_pick": d.get("ai_pick"), "ai_status": d.get("ai_status")},
        }
    if bB:
        _, a, b = bB
        parlay = a["odds"] * b["odds"]
        hit = bool(a["hit"]) and bool(b["hit"])
        row["B"] = {
            "parlay_odds": round(parlay, 3), "hit_roi": round(parlay, 3),
            "hit": hit, "payout": round(parlay, 3) if hit else 0.0,
            "leg1": _hleg(a, with_hit=True), "leg2": _hleg(b, with_hit=True),
        }
    if bC:
        _, s, d = bC
        sl, dl = s["leg"], d["leg"]
        parlay = s["odds"] * d["minodds"]
        dpay = sum(o for o, h in zip(dl["odds"], dl["hits"]) if h) if dl["any"] else 0.0
        hit = bool(s["hit"]) and dl["any"]
        row["C"] = {
            "scenario": c_scenario,
            "parlay_odds": round(parlay, 3), "hit_roi": round(parlay / 2, 3),
            "hit": hit, "payout": round((s["odds"] if s["hit"] else 0.0) * dpay, 3),
            "single": _hleg(s),
            "double": {"match_num": dl["match_num"], "home": dl["home"], "away": dl["away"], "league": dl["league"],
                       "rule": dl["label"], "min_odds": d["minodds"],
                       "ai_pick": d.get("ai_pick"), "ai_status": d.get("ai_status")},
        }
    return row


@router.get("/parlay/history")
async def value_analysis_parlay_history(
    days: int = Query(14, description="最近多少个比赛日（1~60）"),
    window_days: int = Query(90, description="命中率统计窗口天数（不含当天）；0=全部历史"),
    db: AsyncSession = Depends(get_db),
):
    """串关方案历史：逐日按窗口建模出单（A/B/C）+ 结果。点击某日再调 /parlay 拿候选池详情。"""
    days = max(1, min(days, 60))
    window_days = max(0, min(window_days, 730))
    today = datetime.now(_BEIJING).date()
    legs = await _pl_legs_range(db, datetime(2000, 1, 1).date(), today + timedelta(days=1))
    by_day = defaultdict(list)
    for x in legs:
        by_day[x["d"]].append(x)
    all_days = sorted(by_day.keys())
    sel_days = all_days[-days:]
    items = []
    for ds in reversed(sel_days):
        day = datetime.strptime(ds, "%Y-%m-%d").date()
        if window_days > 0:
            lo = (day - timedelta(days=window_days)).isoformat()
            pool = [x for x in legs if lo <= x["d"] < ds]
        else:
            pool = [x for x in legs if x["d"] < ds]
        model = _pl_model_from(pool)
        daylegs = by_day[ds]
        bA, _, doubles = _pl_pick(daylegs, model, True, _PL_ROI_A)
        bB, _, _ = _pl_pick(daylegs, model, False, _PL_ROI_B)
        bC, c_scenario = _pl_pick_c_ladder(daylegs, model, doubles)
        items.append(_pl_hist_row(ds, bA, bB, bC, c_scenario))
    def _summ(key, tickets):
        d_ = h_ = 0
        to = po = 0.0
        for it in items:
            p = it[key]
            if not p:
                continue
            d_ += 1
            if p["hit"]:
                h_ += 1
            to += tickets
            po += p["payout"] or 0.0
        return {
            "days": d_, "hit": h_, "hit_rate": round(h_ / d_, 4) if d_ else 0.0,
            "tickets": tickets, "turnover": round(to, 3), "payout": round(po, 3),
            "roi": round(po / to, 4) if to else 0.0,
        }

    return {
        "days": days, "window_days": window_days, "count": len(items),
        "summary": {"A": _summ("A", 2), "B": _summ("B", 1), "C": _summ("C", 2)},
        "items": items,
    }
