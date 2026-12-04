"""AI 诊断：把结构化证据交给 LLM，按固定「规则结构 → 本场逻辑 → 市场行为 → 落点 → 反证」框架输出。

配置（环境变量，均可随时切换）：
- LLM_BASE_URL   默认 https://api.deepseek.com
- LLM_API_KEY    必填，缺省时接口返回「未配置」
- LLM_MODEL      默认 deepseek-chat
- LLM_TEMPERATURE / LLM_MAX_TOKENS / LLM_TIMEOUT

本模块只负责「提示词 + 证据文本化 + HTTP 调用」，不直接访问数据库。
"""
from __future__ import annotations

import os
import re

import httpx

PROMPT_VERSION = "v9"

SYSTEM_PROMPT = """你是「竞彩足球价值分析」的诊断助手。系统会在你的输出前自动附上「一、赛前信息」（表格与盘口数据，已由系统生成，数字准确）。你只需要按下面固定结构输出「二、按你的框架推」和「三、落点」，不要重复或改写赛前信息。

【硬性口径（不得违背）】
1. 竞彩让球为三项：让胜 / 让平 / 让负。
   主让 1 球时：让胜 = 主队净胜 2 球及以上；让平 = 主队净胜 1 球；让负 = 平局或主队输球。
   客让 1 球时方向相反（让胜 = 客队净胜 2+，让负 = 平局或主队赢球）。
2. 「让负」不等于「直接负」，它包含平局；必要时做分解（如「让负 10 场 = 平局 6 场 + 主负 4 场」）。
3. 「让胜+让平」= 主队赢球；「让平+让负」= 主队赢 1 球或不胜。两者相差的部分正是「主队净胜 2 球以上的大胜」。
4. 先判断方向（谁更可能打出），再判断幅度（大胜 / 小胜 / 不胜）。
5. 只能使用证据包中的数字与事实，缺什么就写「证据不足」，不得编造。
6. 赛前口径：证据不含赛果，也不要假设赛果。

【写作要求】
- 严格按下方标题与顺序，不增删小节、不改标题文字。
- 每条判断都要落到数字或具体比分，不写「状态不错」「实力较强」这类空话。
- 允许引用数字，但不要整段复述赛前信息表格。
- 正文（二、三两部分）700~1100 字，中文，不使用 emoji。

【输出格式（严格照抄）】
## 二、按你的框架推

1. 规则结构
（2~4 句：样本量 n 与让球分布、让负的赛果分解、组合覆盖，以及这条规则的基线特征）

2. 本场逻辑
- 方向：
- 对手是否崩盘型：
- 反证：
- 主队自身：

3. 市场行为
- 竞彩 vs 锐利盘：
- 让球三项：
- 组合覆盖对比：

## 三、落点
- 方向：（一句话：主队占优 / 均势 / 客队占优，并点明是「偏主队赢球」还是「偏主队不胜」）
- 幅度：（只填一类：大胜为主 / 小胜为主 / 不胜为主）
- 本场选：（只能填「让平+让负」或「让胜+让平」这一整组，禁止只写单个选项）
判断依据一句话：（不超过 50 字）

PICK:（必须单独一行，只输出 PICK:让平+让负 或 PICK:让胜+让平 两者之一）
"""


class LLMError(RuntimeError):
    """LLM 调用异常。"""


class LLMNotConfigured(LLMError):
    """未配置 API Key。"""


_PICK_RE = re.compile(r"(让胜\s*[+＋]\s*让平|让平\s*[+＋]\s*让负)")


def _norm_pick(raw: str | None) -> str | None:
    m = _PICK_RE.search(raw or "")
    if not m:
        return None
    return re.sub(r"\s+", "", m.group(1).replace("＋", "+"))


def parse_pick(content: str) -> tuple[str, str | None]:
    """从诊断正文中提取结构化组合，并从正文里移除 PICK 标记行。"""
    text = content or ""
    pick = None
    m = re.search(r"PICK\s*[:：]\s*([^\n]*)", text)
    if m:
        pick = _norm_pick(m.group(1))
        text = re.sub(r"^[ \t]*PICK\s*[:：][^\n]*\n?", "", text, flags=re.M)
    if not pick:
        m2 = re.search(r"本场选[：:]\s*([^\n]+)", text)
        if m2:
            pick = _norm_pick(m2.group(1))
    return text.strip(), pick


def llm_config() -> dict:
    return {
        "base_url": os.getenv("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/"),
        "api_key": os.getenv("LLM_API_KEY", ""),
        "model": os.getenv("LLM_MODEL", "deepseek-chat"),
        "temperature": float(os.getenv("LLM_TEMPERATURE", "0.2")),
        "max_tokens": int(os.getenv("LLM_MAX_TOKENS", "2500")),
        "timeout": float(os.getenv("LLM_TIMEOUT", "90")),
    }


async def chat(system: str, user: str) -> str:
    """调用 OpenAI 兼容的 /chat/completions 接口。"""
    cfg = llm_config()
    if not cfg["api_key"]:
        raise LLMNotConfigured("未配置 LLM_API_KEY，请在服务器 .env 中填写后重启后端")
    async with httpx.AsyncClient(timeout=cfg["timeout"]) as client:
        resp = await client.post(
            f'{cfg["base_url"]}/chat/completions',
            headers={
                "Authorization": f'Bearer {cfg["api_key"]}',
                "Content-Type": "application/json",
            },
            json={
                "model": cfg["model"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": cfg["temperature"],
                "max_tokens": cfg["max_tokens"],
                "stream": False,
            },
        )
    if resp.status_code >= 400:
        raise LLMError(f"LLM 调用失败 HTTP {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    choices = data.get("choices") or []
    content = (choices[0].get("message") or {}).get("content") if choices else None
    if not content:
        raise LLMError("LLM 返回为空")
    return content.strip()


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def render_evidence(ev: dict) -> str:
    """把证据包渲染成紧凑文本（比裸 JSON 省 token，也更利于模型对齐口径）。"""
    lines: list[str] = []
    m = ev["match"]
    lines.append(f"【比赛】{m['matchday']} {m['kickoff'] or ''} {m['league'] or ''} "
                 f"{m['home']}(主) vs {m['away']}(客)  让球盘口={m['line']}")
    if m.get("status"):
        lines.append(f"【状态】{m['status']}（赛前口径，证据不含赛果）")
    lines.append("【口径】规则样本=以该比赛日为锚的窗口（不含本场及后续比赛）；"
                 "近期战绩=赛前全部赛事；交锋=本场之前；净胜球按本队视角。")

    r = ev.get("rule") or {}
    if r.get("n"):
        lines.append(f"\n【规则】{r['label']} 近 {r['window_days']} 天已结算 n={r['n']}")
        lines.append(f"  胜平负: 胜{r['had']['home']}/平{r['had']['draw']}/负{r['had']['away']}")
        if r.get("hhad"):
            lines.append(f"  让球: 让胜{r['hhad']['home']}/让平{r['hhad']['draw']}/让负{r['hhad']['away']}")
            parts = [x for x in (r.get("away_breakdown"), r.get("home_breakdown")) if x]
            if parts:
                lines.append("  分解: " + "；".join(parts))
        if r.get("margin"):
            lines.append("  净胜球: " + "  ".join(f"{k}:{v}" for k, v in r["margin"].items()))
        if r.get("combo"):
            lines.append("  组合覆盖: " + " | ".join(
                f"{k} {v['count']}场({_pct(v['rate'])})" for k, v in r["combo"].items()))
        if r.get("odds"):
            lines.append("  让球赔率(均值): " + " ".join(
                f"{k}={v['avg']}" for k, v in r["odds"].items()))
    else:
        lines.append("\n【规则】该规则在近 180 天无已结算样本")

    mk = ev.get("market") or {}
    lines.append("\n【市场】")
    if mk.get("had_jczq"):
        lines.append(f"  竞彩1X2: 主{mk['had_jczq'].get('home')}/平{mk['had_jczq'].get('draw')}/客{mk['had_jczq'].get('away')}")
    if mk.get("had_open"):
        lines.append(f"  初盘1X2: 主{mk['had_open'].get('home')}/平{mk['had_open'].get('draw')}/客{mk['had_open'].get('away')}")
    if mk.get("had_sharp"):
        lines.append(f"  锐利1X2: 主{mk['had_sharp'].get('home')}/平{mk['had_sharp'].get('draw')}/客{mk['had_sharp'].get('away')}")
    if mk.get("fair_prob"):
        fp = mk["fair_prob"]
        lines.append(f"  去水真实概率: 主{_pct(fp.get('home'))}/平{_pct(fp.get('draw'))}/客{_pct(fp.get('away'))}")
    if mk.get("ev"):
        e = mk["ev"]
        lines.append(f"  EV: 主{_pct(e.get('home'))}/平{_pct(e.get('draw'))}/客{_pct(e.get('away'))}")
    if mk.get("hhad_jczq"):
        lines.append(f"  竞彩让球: 让胜{mk['hhad_jczq'].get('home')}/让平{mk['hhad_jczq'].get('draw')}/让负{mk['hhad_jczq'].get('away')}")
    if mk.get("hhad_devig"):
        hd = mk["hhad_devig"]
        lines.append(f"  让球去水: 让胜{_pct(hd.get('home'))}/让平{_pct(hd.get('draw'))}/让负{_pct(hd.get('away'))}")
    if mk.get("ttg"):
        lines.append("  总进球低赔: " + " ".join(f"{k}球={v}" for k, v in mk["ttg"].items()))
    if mk.get("verdict"):
        lines.append(f"  价值判定: {mk['verdict']} best_side={mk.get('best_side')} best_ev={_pct(mk.get('best_ev'))}")

    for side in ("home_team", "away_team"):
        t = ev.get(side) or {}
        if not t.get("name"):
            continue
        lines.append(f"\n【{'主队' if side == 'home_team' else '客队'}】{t['name']}")
        if t.get("summary"):
            lines.append(f"  近{len(t.get('recent') or [])}场战绩（全部赛事）: {t['summary']['text']}")
        if t.get("recent"):
            lines.append("  比分（由近到远）: " + "；".join(
                f"{x['date']} {x['ha']}vs{x['opp']} {x['score']}({x['result']})" for x in t["recent"]))
        if t.get("split"):
            s = t["split"]
            lines.append(f"  {s['label']}: {s['games']} 场，{s['wdl']}，场均进 {s['gf_avg']} 失 {s['ga_avg']}，"
                         f"净胜2+ {s.get('big_wins', 0)} 场、净负3+ {s.get('big_losses', 0)} 场")
        if t.get("split_league"):
            s = t["split_league"]
            lines.append(f"  {s['label']}: {s['games']} 场，{s['wdl']}，场均进 {s['gf_avg']} 失 {s['ga_avg']}，"
                         f"净胜2+ {s.get('big_wins', 0)} 场、净负3+ {s.get('big_losses', 0)} 场")

    if ev.get("h2h"):
        lines.append("\n【交锋】" + "；".join(
            f"{h['date']} {h['home']} {h['score']} {h['away']}" for h in ev["h2h"]))

    inj = ev.get("injuries") or {}
    lines.append("\n【伤停】主队: " + ("、".join(inj.get("home") or []) or "无记录")
                 + "；客队: " + ("、".join(inj.get("away") or []) or "无记录"))

    if ev.get("recent_same_rule"):
        lines.append("【同规则最近3场】" + "；".join(
            f"{x['date']} {x['home']} {x['score']} {x['away']}（{x.get('outcome') or '未知'}）"
            for x in ev["recent_same_rule"]))
    return "\n".join(lines)


def evidence_block(ev: dict) -> str:
    """代码生成的「一、赛前信息」块（表格 + 盘口要点），结构与会话分析一致。"""
    m = ev["match"]
    h = ev.get("home_team") or {}
    a = ev.get("away_team") or {}
    mk = ev.get("market") or {}
    hn = h.get("name") or "主队"
    an = a.get("name") or "客队"
    hs = h.get("summary") or {}
    as_ = a.get("summary") or {}

    def split_txt(s: dict | None) -> str:
        return f"{s['games']}场 {s['wdl']}，场均进{s['gf_avg']}失{s['ga_avg']}" if s else "—"

    inj = ev.get("injuries") or {}
    lines = [
        "## 一、赛前信息",
        "",
        f"| 项 | {hn}（主） | {an}（客） |",
        "| --- | --- | --- |",
        f"| 近期主场/客场 | 近{len(h.get('recent') or [])}场 {hs.get('text', '—')}；"
        f"主场 {split_txt(h.get('split'))} | 近{len(a.get('recent') or [])}场 {as_.get('text', '—')}；"
        f"客场 {split_txt(a.get('split'))} |",
        f"| 客场防守 | — | 场均失{(a.get('split') or {}).get('ga_avg', '—')}，"
        f"最大净负{(a.get('split') or {}).get('max_loss', 0)}球，"
        f"净负3+ {(a.get('split') or {}).get('big_losses', 0)}场 |",
        f"| 整体画像 | 场均进{hs.get('gf_avg', '—')}失{hs.get('ga_avg', '—')}，"
        f"净胜2+ {hs.get('big_wins', 0)}场 | 场均进{as_.get('gf_avg', '—')}失{as_.get('ga_avg', '—')}，"
        f"净胜2+ {as_.get('big_wins', 0)}场 |",
        f"| 伤停 | {'、'.join(inj.get('home') or []) or '无记录'} | "
        f"{'、'.join(inj.get('away') or []) or '无记录'} |",
        "",
    ]
    if mk.get("had_jczq"):
        o = mk["had_jczq"]
        extra = ""
        if mk.get("had_open") and mk.get("had_sharp"):
            op, sp = mk["had_open"], mk["had_sharp"]
            extra = (f"（初盘 {op.get('home')}/{op.get('draw')}/{op.get('away')}，"
                     f"锐利 {sp.get('home')}/{sp.get('draw')}/{sp.get('away')}）")
        lines.append(f"- 竞彩：主{o.get('home')} / 平{o.get('draw')} / 客{o.get('away')}{extra}")
    if mk.get("fair_prob"):
        fp = mk["fair_prob"]
        evp = mk.get("ev") or {}
        lines.append(f"- 去水公平概率：主{_pct(fp.get('home'))} / 平{_pct(fp.get('draw'))} / 客{_pct(fp.get('away'))}；"
                     f"EV 主{_pct(evp.get('home'))} / 平{_pct(evp.get('draw'))} / 客{_pct(evp.get('away'))}")
    if mk.get("hhad_jczq"):
        o = mk["hhad_jczq"]
        dev = mk.get("hhad_devig") or {}
        dev_txt = (f" → 去水 让胜{_pct(dev.get('home'))}/让平{_pct(dev.get('draw'))}/让负{_pct(dev.get('away'))}"
                   if dev else "")
        lines.append(f"- 让球 {m.get('line')}：让胜{o.get('home')} / 让平{o.get('draw')} / 让负{o.get('away')}{dev_txt}")
    if mk.get("ttg"):
        lines.append("- 总进球：" + "、".join(f"{k}球 {v}" for k, v in mk["ttg"].items()))
    if ev.get("h2h"):
        scores = "、".join(x["score"] for x in ev["h2h"])
        lines.append(f"- 交锋（{hn}主场 vs {an}）：{scores}，{hn} {ev.get('h2h_record') or '—'}")
    if ev.get("recent_same_rule"):
        lines.append("- 同规则最近3场：" + "；".join(
            f"{x['date']} {x['home']} {x['score']} {x['away']}（{x.get('outcome') or '未知'}）"
            for x in ev["recent_same_rule"]))
    return "\n".join(lines)
