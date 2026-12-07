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

from app.predictor.models.value_analysis import actual_hhad

PROMPT_VERSION = "v13"

MODE_CN = {"had": "胜平负", "hhad": "让球胜平负", "mixed": "胜平负+让球"}
_MODE_ALLOWED = {
    "had": "胜 / 平 / 负",
    "hhad": "让胜 / 让平 / 让负",
    "mixed": "胜 / 平 / 负 / 让胜 / 让平 / 让负",
}
_MODE_EXAMPLE = {"had": "胜+平", "hhad": "让平+让负", "mixed": "平+让负"}

_RULES_HHAD = """2. 让球口径的组合只差一件事（必须严格执行）：
   两组双选都覆盖「让球方赢 1 球」，这是共有交集，绝不能作为二选一依据；
   真正的差别是「让球方净胜 2+」vs「让球方不胜（平或负）」。
   让球线为负 = 主队让球（让球方 = 主队）：净胜2+ → 让胜+让平；不胜 → 让平+让负。
   让球线为正 = 客队让球（让球方 = 客队）：净胜2+ → 让平+让负；不胜 → 让胜+让平。
3. 「让负」不等于「直接负」，它包含平局；必要时做分解（如「让负 10 场 = 平局 6 场 + 主负 4 场」）。
4. 系统已在证据包给出【系统判定】：由固定打分表（大胜分 vs 不胜分）算出并锁定 PICK。
   你必须输出与【系统判定】完全相同的组合，不得更换；正文只负责解释这个判定。
5. 禁止使用「小胜为主 / 赢 1 球 / 主队赢球」这类两组共有的表述作为选择理由。
6. 只能使用证据包中的数字与事实，缺什么就写「证据不足」，不得编造。
7. 赛前口径：证据不含赛果，也不要假设赛果。"""

_RULES_OTHER = """2. 系统已在证据包给出【系统判定】：本场口径与预测提取一致，判定直接沿用预测提取的选项（等价组合）。
   你必须输出与【系统判定】完全相同的组合，不得更换；正文只负责解释这个判定。
3. 禁止用「状态不错」「实力较强」等空话替代数字依据。
4. 只能使用证据包中的数字与事实，缺什么就写「证据不足」，不得编造。
5. 赛前口径：证据不含赛果，也不要假设赛果。"""

_PROMPT_TEMPLATE = """你是「竞彩足球价值分析」的诊断助手。系统会在你的输出前自动附上「一、赛前信息」（表格与盘口数据，已由系统生成，数字准确），其中包含本场「预测提取」的规则、选项与【系统判定】。你只需要按下面固定结构输出「二、按你的框架推」和「三、落点」，不要重复或改写赛前信息。

【硬性口径（不得违背）】
1. 本场诊断口径必须与「预测提取」一致（本场为：{mode_cn}）。
   预测提取是胜平负 → 只能从「胜 / 平 / 负」里解释；
   是让球胜平负 → 只能从「让胜 / 让平 / 让负」里解释；
   混合 → 六项都可解释。禁止跨口径乱用。
{rules_block}

【写作要求】
- 严格按下方标题与顺序，不增删小节、不改标题文字。
- 每条判断都要落到数字或具体比分，不写「状态不错」「实力较强」这类空话。
- 允许引用数字，但不要整段复述赛前信息表格。
- 正文（二、三两部分）700~1100 字，中文，不使用 emoji。

【输出格式（严格照抄）】
## 二、按你的框架推

1. 规则结构
（2~4 句：样本量 n 与胜平负/让球分布、让负或平局的赛果分解、组合覆盖，以及这条规则的基线特征）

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
- 方向：（一句话：主队占优 / 均势 / 客队占优；仅作描述，不要求与组合绑定）
- 幅度：（只填一类：大胜为主 / 小胜为主 / 不胜为主；仅作描述，不得作为选择依据）
- 本场选：直接抄【系统判定】的组合，不得修改
- 判定依据：（引用【系统判定】的大胜分/不胜分，或「跟随预测提取」，并列出 1~2 条关键数字）
判断依据一句话：（不超过 50 字）

PICK:（必须单独一行，且必须等于【系统判定】的组合，如 PICK:{example}）
"""


def build_system_prompt(mode: str = "hhad") -> str:
    """按预测提取的盘口生成提示词：had=胜平负，hhad=让球，mixed=混合。"""
    mode = mode if mode in MODE_CN else "mixed"
    return _PROMPT_TEMPLATE.format(
        mode_cn=MODE_CN[mode],
        rules_block=_RULES_HHAD if mode == "hhad" else _RULES_OTHER,
        allowed=_MODE_ALLOWED[mode],
        example=_MODE_EXAMPLE[mode],
    )


class LLMError(RuntimeError):
    """LLM 调用异常。"""


class LLMNotConfigured(LLMError):
    """未配置 API Key。"""


_PICK_TOKENS = ("让胜", "让平", "让负", "胜", "平", "负")
_PICK_ORDER = {t: i for i, t in enumerate(_PICK_TOKENS)}
_HAD_TO = {"胜": "home", "平": "draw", "负": "away"}
_HHAD_TO = {"让胜": "home", "让平": "draw", "让负": "away"}


def _tokens_in(text: str) -> list[str]:
    """按最长优先扫描出语义选项（避免把「让平」拆成「让+平」）。"""
    out: list[str] = []
    i = 0
    while i < len(text):
        for t in _PICK_TOKENS:
            if text.startswith(t, i):
                out.append(t)
                i += len(t)
                break
        else:
            i += 1
    return out


def _norm_pick(raw: str | None) -> str | None:
    """把「胜+平」「让负 + 让平」「胜或平」等归一化为 1~2 项的标准组合。

    只保留 1~2 项；超过 2 项视为无效（避免模型把说明文字也混进来）。
    """
    if not raw:
        return None
    text = raw.split("（")[0].split("(")[0]
    toks = _tokens_in(text)
    uniq: list[str] = []
    for t in toks:
        if t not in uniq:
            uniq.append(t)
    if not uniq or len(uniq) > 2:
        return None
    uniq.sort(key=lambda t: _PICK_ORDER[t])
    return "+".join(uniq)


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


def pick_hit(pick: str | None, diff: int, hhad_line) -> bool | None:
    """组合命中判定：任一选项命中即算中（与预测提取 any_hit 口径一致）。

    胜/平/负按实际胜平负判定；让胜/让平/让负按实际让球结果判定。
    无法判定（无让球线且组合只含让球项）时返回 None。
    """
    if not pick:
        return None
    had_actual = "home" if diff > 0 else ("draw" if diff == 0 else "away")
    hhad_actual = actual_hhad(diff, hhad_line)
    judged = False
    for t in pick.split("+"):
        if t in _HAD_TO:
            judged = True
            if had_actual == _HAD_TO[t]:
                return True
        elif t in _HHAD_TO and hhad_actual is not None:
            judged = True
            if hhad_actual == _HHAD_TO[t]:
                return True
    return False if judged else None


def llm_config() -> dict:
    return {
        "base_url": os.getenv("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/"),
        "api_key": os.getenv("LLM_API_KEY", ""),
        "model": os.getenv("LLM_MODEL", "deepseek-chat"),
        "temperature": float(os.getenv("LLM_TEMPERATURE", "0")),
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

    pred = ev.get("prediction") or {}
    if pred.get("label"):
        lines.append(f"【预测提取】规则={pred['label']}；口径={MODE_CN.get(pred.get('mode'), '')}；"
                     f"选项={' + '.join(pred.get('picks') or [])}")

    dec = ev.get("decision") or {}
    if dec.get("pick"):
        if dec.get("big") is not None:
            agree = "一致" if dec.get("agree") else "不一致"
            lines.append(f"【系统判定】让球方={dec.get('f')}；大胜分={dec['big']}，不胜分={dec['notwin']}"
                         f" → 组合={dec['pick']}（依据：{dec.get('basis')}；预测提取={dec.get('pred_pick') or '—'}，{agree}）")
        else:
            lines.append(f"【系统判定】口径={MODE_CN.get(dec.get('mode'), '')}；跟随预测提取 → 组合={dec['pick']}")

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
    pred = ev.get("prediction") or {}
    if pred.get("label"):
        lines.append(f"- 预测提取（{MODE_CN.get(pred.get('mode'), '')}）：规则 {pred['label']}；"
                     f"选项 {' + '.join(pred.get('picks') or [])}")
    dec = ev.get("decision") or {}
    if dec.get("pick"):
        if dec.get("big") is not None:
            lines.append(f"- 系统判定（{dec.get('f')}让球）：大胜分 {dec['big']} vs 不胜分 {dec['notwin']}"
                         f" → {dec['pick']}（{dec.get('basis')}）")
        else:
            lines.append(f"- 系统判定（{MODE_CN.get(dec.get('mode'), '')}）：跟随预测提取 → {dec['pick']}")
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
