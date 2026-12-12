import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  getValueAnalysis,
  getValueAnalysisMatch,
  getAiDiagnosis,
  getAiDiagnosisEvidence,
  generateAiDiagnosis,
  getAiDiagnosisDay,
  getAiDiagnosisStats,
  AiDiagnosisStats,
  generateAiDiagnosisBatch,
  getAiDiagnosisStatus,
  AiBatchStatus,
  computeValueAnalysis,
  getPredictionLabelStats,
  getPredictionLabelMatches,
  ValueAnalysisResponse,
  ValueAnalysisItem,
  ValueMarket,
  ValueRiskFlag,
  MarketValue,
  ValuePrediction,
  PredictionLabelStatsResponse,
  PredictionLabelStat,
  PredictionLabelMatchesResponse,
  PredictionLabelMatch,
} from "../api/client";
import ValueHistory from "./ValueHistory";
import ValueParlay from "./ValueParlay";
import { useToast } from "../components/Toast";

const SIDE_ZH: Record<string, string> = { home: "主胜", draw: "平", away: "客胜" };
const HHAD_ZH: Record<string, string> = { home: "让胜", draw: "让平", away: "让负" };

const RISK_BADGE: Record<string, string> = {
  低: "bg-emerald-50 text-emerald-700 border-emerald-200",
  中: "bg-amber-50 text-amber-700 border-amber-200",
  高: "bg-red-50 text-red-700 border-red-200",
};

// 整体「冷门风险系数」徽标语义：高=正路高(绿)、中=冷门风险中(黄)、低=冷门风险低(绿)
const OVERALL_RISK_LABEL: Record<string, string> = {
  高: "正路高",
  中: "冷门风险中",
  低: "冷门风险低",
};
const OVERALL_RISK_BADGE: Record<string, string> = {
  高: "bg-emerald-50 text-emerald-700 border-emerald-200",
  中: "bg-amber-50 text-amber-700 border-amber-200",
  低: "bg-emerald-50 text-emerald-700 border-emerald-200",
};

const VERDICT_BADGE: Record<string, string> = {
  有价值: "bg-emerald-100 text-emerald-800",
  中性: "bg-gray-100 text-gray-600",
  无价值: "bg-gray-100 text-gray-500",
  大球偏贵: "bg-amber-100 text-amber-700",
  小球偏贵: "bg-amber-100 text-amber-700",
  仅风险: "bg-gray-100 text-gray-500",
  无基准: "bg-gray-100 text-gray-400",
};

function RiskBadge({ level }: { level: string }) {
  return (
    <span className={`inline-block px-2 py-0.5 rounded text-xs font-medium border ${OVERALL_RISK_BADGE[level] ?? OVERALL_RISK_BADGE["中"]}`}>
      {OVERALL_RISK_LABEL[level] ?? `冷门风险·${level}`}
    </span>
  );
}

function VerdictBadge({ verdict }: { verdict: string }) {
  return (
    <span className={`inline-block px-2 py-0.5 rounded text-xs font-semibold ${VERDICT_BADGE[verdict] ?? "bg-gray-100 text-gray-600"}`}>
      {verdict}
    </span>
  );
}

function beijingToday(): string {
  const now = new Date();
  const bj = new Date(now.getTime() + (now.getTimezoneOffset() + 480) * 60000);
  return bj.toISOString().slice(0, 10);
}

const fmtPct = (p: number | null | undefined) => (p == null ? "—" : `${(p * 100).toFixed(1)}%`);
const rateColor = (rate: number | null | undefined) =>
  rate == null ? "text-ink-muted" : rate >= 0.7 ? "text-emerald-600" : rate < 0.5 ? "text-red-500" : "text-ink-muted";
const fmtEv = (ev: number | null | undefined) => (ev == null ? "—" : `${ev >= 0 ? "+" : ""}${(ev * 100).toFixed(1)}%`);
const fmtPp = (pp: number | null | undefined) => (pp == null ? "—" : `${pp >= 0 ? "+" : ""}${(pp * 100).toFixed(1)}pp`);

function sideZh(s: string | undefined | null): string {
  return (s && SIDE_ZH[s]) || s || "";
}

// 比赛周期：优先取 match_num 的「周X」前缀，缺失则用开赛日期
function matchday(item: ValueAnalysisItem): string {
  const m = item.match_num?.match(/^(周[一二三四五六日])/);
  if (m) return m[1];
  return item.kickoff?.slice(0, 10) ?? "未分组";
}

// 视角二（Buchdahl 视角）简要结论
function viewpoint2(item: ValueAnalysisItem): string {
  const a = item.analysis;
  if (!a) return "无竞彩盘口，无法分析。";
  const s = a.risk_summary;
  const v = a.markets["1x2"]?.value;
  const side = sideZh(v?.best_side);
  if (v?.verdict === "有价值" && side && v.best_ev != null) {
    return `有价值：${side} EV ${fmtEv(v.best_ev)}；但整体风险${s.overall_risk}，冷门端方差大，单场不可依赖，需大样本验证。`;
  }
  return `无价值：市场近有效，抽水已吃掉 edge；整体风险${s.overall_risk}。`;
}

// 1X2 赔率/概率/EV 表格
function MarketTable({ market, oddsMode }: { market: ValueMarket; oddsMode: "close" | "open" }) {
  const outcomes = market.value.outcomes;
  const sharp = oddsMode === "open" ? (market.open_odds ?? {}) : (market.sharp_odds ?? {});
  if (!outcomes) return null;
  // 固定顺序：主胜 → 平 → 客胜（避免 JSONB 持久化后键序被打乱成 away/draw/home）
  const keys = ["home", "draw", "away"].filter((k) => k in outcomes);
  const best = market.value.best_side;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs border-collapse">
        <thead>
          <tr className="text-ink-muted border-b border-border">
            <th className="text-left font-medium py-1 pr-2">选项</th>
            <th className="text-right font-medium py-1 px-2">竞彩赔率</th>
            <th className="text-right font-medium py-1 px-2">竞彩隐含概率</th>
            <th className="text-right font-medium py-1 px-2">锐利盘赔率</th>
            <th className="text-right font-medium py-1 px-2">真实概率</th>
            <th className="text-right font-medium py-1 px-2">EV差值</th>
            <th className="text-right font-medium py-1 px-2">EV</th>
          </tr>
        </thead>
        <tbody>
          {keys.map((k) => {
            const o = outcomes[k];
            const edgePp = o.fair_prob - 1 / o.odds;
            const isBest = k === best;
            return (
              <tr key={k} className={`border-b border-border ${isBest ? "bg-amber-50/50" : ""}`}>
                <td className="py-1 pr-2 font-medium text-ink whitespace-nowrap">
                  {sideZh(k)}{isBest ? " ★" : ""}
                </td>
                <td className="py-1 px-2 text-right text-ink">{o.odds}</td>
                <td className="py-1 px-2 text-right text-ink-muted">{fmtPct(1 / o.odds)}</td>
                <td className="py-1 px-2 text-right text-ink-muted">{sharp[k] ?? "—"}</td>
                <td className="py-1 px-2 text-right text-ink">{fmtPct(o.fair_prob)}</td>
                <td className={`py-1 px-2 text-right font-medium ${edgePp >= 0 ? "text-emerald-600" : "text-red-500"}`}>
                  {fmtPp(edgePp)}
                </td>
                <td className={`py-1 px-2 text-right font-medium ${o.ev >= 0 ? "text-emerald-600" : "text-red-500"}`}>
                  {fmtEv(o.ev)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function MarketRow({ name, value }: { name: string; value: MarketValue }) {
  return (
    <div className="flex items-center gap-3 text-xs flex-wrap">
      <span className="w-16 shrink-0 text-ink-muted">{name}</span>
      <VerdictBadge verdict={value.verdict} />
      {value.cheap_side && value.edge != null && (
        <span className="text-ink-muted">
          相对便宜 <span className="text-ink font-medium">{value.cheap_side}</span>（错价 {(value.edge * 100).toFixed(1)}pp）
        </span>
      )}
      {value.reason && <span className="text-ink-muted">{value.reason}</span>}
    </div>
  );
}

function RiskFlags({ flags }: { flags: ValueRiskFlag[] }) {
  const [open, setOpen] = useState(false);
  if (!flags?.length) return null;
  return (
    <div>
      <button onClick={() => setOpen((v) => !v)} className="text-xs text-moss hover:underline">
        {open ? "收起风险提示 ▴" : `风险提示（${flags.length} 条） ▾`}
      </button>
      {open && (
        <ul className="mt-1.5 space-y-1.5">
          {flags.map((f) => (
            <li key={f.key} className="text-xs flex gap-2 items-start">
              <span className={`shrink-0 mt-0.5 inline-block px-1.5 py-0.5 rounded text-[11px] border ${RISK_BADGE[f.level]}`}>
                {f.level}
              </span>
              <span className="text-ink-muted leading-relaxed">
                <span className="text-ink font-medium">{f.label}：</span>
                {f.desc}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// 轻量 Markdown 渲染（仅支持标题/列表/加粗，避免引入额外依赖）
function renderInline(text: string, key: number) {
  return (
    <span key={key}>
      {text.split(/(\*\*[^*]+\*\*)/g).map((p, i) =>
        p.startsWith("**") && p.endsWith("**") ? (
          <strong key={i} className="font-semibold text-ink">{p.slice(2, -2)}</strong>
        ) : (
          <span key={i}>{p}</span>
        ),
      )}
    </span>
  );
}

function MarkdownLite({ text }: { text: string }) {
  const lines = text.split(/\r?\n/);
  const blocks: any[] = [];
  let i = 0;
  while (i < lines.length) {
    const raw = lines[i];
    const t = raw.trim();
    if (t.startsWith("|")) {
      const tbl: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        tbl.push(lines[i].trim());
        i++;
      }
      const rows = tbl
        .map((r) => r.replace(/^\||\|$/g, "").split("|").map((c) => c.trim()))
        .filter((cells) => !cells.every((c) => /^:?-{2,}:?$/.test(c) || c === ""));
      if (rows.length) {
        const [head, ...body] = rows;
        blocks.push(
          <div key={`t${i}`} className="overflow-x-auto my-1.5">
            <table className="w-full text-[11px] border-collapse">
              <thead>
                <tr className="border-b border-border">
                  {head.map((c, j) => (
                    <th key={j} className="text-left font-medium py-1 pr-2 text-ink-muted whitespace-nowrap">{c}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {body.map((r, ri) => (
                  <tr key={ri} className="border-b border-border/60 last:border-0">
                    {r.map((c, ci) => (
                      <td key={ci} className={`py-1 pr-2 align-top ${ci === 0 ? "text-ink-muted whitespace-nowrap" : "text-ink"}`}>
                        {renderInline(c, ci)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>,
        );
      }
      continue;
    }
    if (!t) {
      blocks.push(<div key={i} className="h-1.5" />);
    } else if (t.startsWith("### ")) {
      blocks.push(<div key={i} className="font-semibold text-ink text-[13px] mt-2">{renderInline(t.slice(4), i)}</div>);
    } else if (t.startsWith("## ")) {
      blocks.push(<div key={i} className="font-semibold text-ink text-[13px] mt-2">{renderInline(t.slice(3), i)}</div>);
    } else if (t.startsWith("# ")) {
      blocks.push(<div key={i} className="font-bold text-ink mt-2">{renderInline(t.slice(2), i)}</div>);
    } else if (/^[-*]\s+/.test(t)) {
      blocks.push(<div key={i} className="pl-3 text-ink-muted">• {renderInline(t.replace(/^[-*]\s+/, ""), i)}</div>);
    } else if (/^\d+\.\s+/.test(t)) {
      blocks.push(<div key={i} className="pl-3 text-ink-muted">{renderInline(t, i)}</div>);
    } else {
      blocks.push(<p key={i} className="text-ink-muted">{renderInline(t, i)}</p>);
    }
    i++;
  }
  return <div className="text-xs leading-relaxed space-y-1">{blocks}</div>;
}

// AI 诊断面板：按需读取缓存 / 生成，prompt 由后端固定（规则结构→本场逻辑→市场行为→落点→反证）
function AiDiagnosisPanel({ matchId, onDiagnosed }: { matchId: number; onDiagnosed?: () => void }) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [content, setContent] = useState<string | null>(null);
  const [meta, setMeta] = useState<{ model?: string; updated_at?: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [showEvidence, setShowEvidence] = useState(false);
  const [evidence, setEvidence] = useState<string | null>(null);
  const [evidenceLoading, setEvidenceLoading] = useState(false);
  const [pick, setPick] = useState<string | null>(null);
  const [hit, setHit] = useState<boolean | null>(null);
  const { toast } = useToast();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const d = await getAiDiagnosis(matchId);
      if (d.status === "ok" && d.content) {
        setContent(d.content);
        setMeta({ model: d.model, updated_at: d.updated_at });
        setPick(d.pick ?? null);
        setHit(d.hit ?? null);
      } else {
        setContent(null);
        setPick(null);
        setHit(null);
      }
    } catch (e: any) {
      setError(e?.response?.data?.detail ?? "读取失败");
    } finally {
      setLoading(false);
      setLoaded(true);
    }
  }, [matchId]);

  const gen = useCallback(async (force: boolean) => {
    setLoading(true);
    setError(null);
    try {
      const d = await generateAiDiagnosis(matchId, force);
      setContent(d.content ?? null);
      setMeta({ model: d.model, updated_at: d.updated_at });
      setPick(d.pick ?? null);
      setHit(d.hit ?? null);
      toast("AI 诊断已生成", "success");
      onDiagnosed?.();
    } catch (e: any) {
      setError(e?.response?.data?.detail ?? "生成失败");
    } finally {
      setLoading(false);
      setLoaded(true);
    }
  }, [matchId, toast, onDiagnosed]);

  const loadEvidence = useCallback(async (force = false) => {
    if (showEvidence && !force) {
      setShowEvidence(false);
      return;
    }
    setShowEvidence(true);
    if (evidence && !force) return;
    setEvidenceLoading(true);
    try {
      const d = await getAiDiagnosisEvidence(matchId);
      const text = (d as any)?.evidence_text;
      setEvidence(typeof text === "string" ? text : JSON.stringify(d, null, 2));
    } catch {
      setEvidence("证据包加载失败");
    } finally {
      setEvidenceLoading(false);
    }
  }, [matchId, showEvidence, evidence]);

  return (
    <div className="border-t border-border pt-2">
      <div className="flex items-center gap-2 flex-wrap">
        <button
          onClick={() => {
            const next = !open;
            setOpen(next);
            if (next && !loaded) load();
          }}
          className="text-xs font-semibold text-moss hover:underline"
        >
          AI 诊断 {open ? "▴" : "▾"}
        </button>
        {meta?.model && <span className="text-[11px] text-ink-muted">{meta.model}</span>}
        {open && (
          <button
            onClick={() => gen(!!content)}
            disabled={loading}
            className="ml-auto text-[11px] px-2 py-0.5 rounded border border-moss/30 text-moss disabled:opacity-50 hover:bg-moss/5"
          >
            {loading ? "生成中…" : content ? "重新生成" : "生成诊断"}
          </button>
        )}
      </div>
      {open && (
        <div className="mt-2">
          <p className="text-[11px] text-ink-muted leading-relaxed mb-1.5">
            口径：规则样本以该场比赛日为锚（近 90 天，样本不足补至 180 天，不含本场及后续比赛）；预测提取口径跟随（胜平负 / 让球 / 混合）。
          </p>
          {(pick || hit != null) && (
            <div className="flex items-center gap-2 text-xs mb-1.5 flex-wrap">
              <span className="text-ink-muted">AI 提取</span>
              <span className="font-semibold px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-600 border border-indigo-200">
                {pick ?? "—"}
              </span>
              {hit === true && <span className="text-emerald-600 font-semibold">命中</span>}
              {hit === false && <span className="text-red-500 font-semibold">未中</span>}
              {hit == null && <span className="text-ink-muted">未结算</span>}
            </div>
          )}
          <div className="flex items-center gap-3 mb-1.5">
            <button onClick={() => loadEvidence(false)} className="text-[11px] text-ink-muted hover:text-moss hover:underline">
              {showEvidence ? "收起原始证据包 ▴" : "查看原始证据包 ▾"}
            </button>
            {showEvidence && (
              <button onClick={() => loadEvidence(true)} className="text-[11px] text-ink-muted hover:text-moss hover:underline">
                刷新
              </button>
            )}
          </div>
          {showEvidence && (
            <pre className="mb-2 text-[11px] leading-relaxed whitespace-pre-wrap bg-slate-50 border border-border rounded px-2 py-1.5 max-h-72 overflow-y-auto text-ink-muted">
              {evidenceLoading ? "加载中…" : evidence}
            </pre>
          )}
          {loading && !content && (
            <p className="text-xs text-ink-muted">AI 正在按「规则基线 → 方向校准 → 幅度校准 → 市场校验 → 组合选择 → 情景推演 → 结论 → 反证」逐步推理…</p>
          )}
          {error && <p className="text-xs text-red-600">{error}</p>}
          {content && (
            <div className="bg-parchment-dark rounded px-3 py-2">
              <MarkdownLite text={content} />
            </div>
          )}
          {!loading && !content && !error && loaded && (
            <p className="text-xs text-ink-muted">尚未生成。点击右上角「生成诊断」。</p>
          )}
        </div>
      )}
    </div>
  );
}

// 单场价值分析明细（左侧卡片展开区与右侧规则明细弹窗共用）
function MatchDetail({ item, prediction, oddsMode, onDiagnosed }: { item: ValueAnalysisItem; prediction: ValuePrediction | null; oddsMode: "close" | "open"; onDiagnosed?: () => void }) {
  const a = item.analysis;
  if (!a) {
    return <p className="text-xs text-ink-muted">该场尚无价值分析结果。</p>;
  }
  const oneX2 = a.markets?.["1x2"];
  const noBenchmark = !oneX2 || oneX2.value?.verdict === "无基准";
  const otherMarkets = Object.entries(a.markets ?? {}).filter(([k]) => k !== "1x2");
  return (
    <div className="space-y-3">
      {/* 预测信息提取 */}
      {prediction && (
        <div className="text-xs rounded px-3 py-2 bg-moss/5 border border-moss/20 flex items-center gap-2 flex-wrap">
          <span className="font-semibold text-ink">预测提取</span>
          <span className="font-semibold text-moss">{prediction.label}</span>
          {prediction.picks.length > 0 && (
            <span className="text-ink-muted">（{prediction.picks.map((p) => p.label).join(" + ")}）</span>
          )}
        </div>
      )}

      {/* 数据源未覆盖提示 */}
      {noBenchmark && (
        <p className="text-xs rounded px-3 py-2 bg-amber-50 border border-amber-200 text-amber-800 leading-relaxed">
          该场缺少锐利盘（Pinnacle/bet365）胜平负基准，无法做价值估值与规则提取；常见于数据源未覆盖的杯赛。
        </p>
      )}

      {/* 视角二结论 */}
      <p className="text-xs bg-parchment-dark rounded px-3 py-2 text-ink leading-relaxed">
        <span className="font-semibold">视角二：</span>
        {viewpoint2(item)}
      </p>

      {/* 1X2 表格 */}
      {oneX2?.value?.outcomes && (
        <div>
          <h4 className="text-xs font-semibold text-ink-muted mb-1.5">胜平负</h4>
          <MarketTable market={oneX2} oddsMode={oddsMode} />
          <RiskFlags flags={oneX2.risk.flags} />
        </div>
      )}

      {/* 其他玩法（紧凑） */}
      {otherMarkets.length > 0 && (
        <div className="space-y-3 border-t border-border pt-2">
          {otherMarkets.map(([k, m]) => (
            <div key={k}>
              <MarketRow name={m.name} value={m.value} />
              <RiskFlags flags={m.risk.flags} />
            </div>
          ))}
        </div>
      )}

      {/* AI 诊断 */}
      <AiDiagnosisPanel matchId={item.match_id} onDiagnosed={onDiagnosed} />
    </div>
  );
}

interface DetailMeta {
  matchday?: string | null;
  score?: string | null;
  actual?: string | null;
  hhad?: string | null;
  picks?: string | null;
  hit?: boolean | null;
}

interface ResultStats {
  had: { home: number; draw: number; away: number };
  hhad: { home: number; draw: number; away: number };
  n?: number | null;
  days?: number | null;
  rate?: number | null;
}

// 该规则近 N 天实际赛果分布（胜平负 / 让球胜平负）
function ResultStatsBox({ stats }: { stats: ResultStats }) {
  const hadTotal = stats.had.home + stats.had.draw + stats.had.away;
  const hhadTotal = stats.hhad.home + stats.hhad.draw + stats.hhad.away;
  const pct = (v: number, t: number) => (t ? `${((v / t) * 100).toFixed(1)}%` : "—");
  const row = (title: string, dist: { home: number; draw: number; away: number }, total: number) => (
    <div className="flex items-center gap-3">
      <span className="w-12 shrink-0 text-ink-muted">{title}</span>
      {([["home", "胜"], ["draw", "平"], ["away", "负"]] as const).map(([k, zh]) => (
        <span key={k} className="text-ink-muted whitespace-nowrap">
          {zh} <b className="text-ink">{dist[k]}</b>
          <span className="text-[11px] text-ink-muted ml-0.5">{pct(dist[k], total)}</span>
        </span>
      ))}
    </div>
  );
  return (
    <div className="bg-parchment-dark rounded px-3 py-2">
      <div className="flex items-center justify-between gap-2 flex-wrap mb-1.5">
        <span className="text-xs font-semibold text-ink">实际赛果统计</span>
        <span className="text-[11px] text-ink-muted">
          近 {stats.days ?? "—"} 天 · 已结算 {stats.n ?? "—"} 场
          {stats.rate != null ? ` · 规则命中 ${fmtPct(stats.rate)}` : ""}
        </span>
      </div>
      <div className="space-y-1 text-xs">
        {row("胜平负", stats.had, hadTotal)}
        {row("让球", stats.hhad, hhadTotal)}
      </div>
    </div>
  );
}

// 弹窗：复用左侧明细，附带实际赛果/命中
function MatchDetailModal({
  item, prediction, oddsMode, meta, resultStats, onClose, onDiagnosed,
}: {
  item: ValueAnalysisItem;
  prediction: ValuePrediction | null;
  oddsMode: "close" | "open";
  meta?: DetailMeta | null;
  resultStats?: ResultStats | null;
  onClose: () => void;
  onDiagnosed?: () => void;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="fixed inset-0 z-50 bg-black/40 overflow-y-auto" onClick={onClose}>
      <div
        className="mx-auto my-8 w-[min(880px,calc(100vw-2rem))] bg-white rounded-lg shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3 px-4 py-3 border-b border-border">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs text-ink-muted">{meta?.matchday ?? item.kickoff?.slice(0, 10) ?? ""}</span>
              <span className="text-xs text-ink-muted">{item.match_num ?? ""}</span>
              <span className="text-xs text-moss">{item.league ?? ""}</span>
              {prediction && (
                <span className="text-xs font-semibold px-2 py-0.5 rounded bg-moss/10 text-moss border border-moss/20">
                  规则：{prediction.label}
                </span>
              )}
            </div>
            <div className="font-semibold text-ink mt-1">
              {item.home} <span className="text-ink-muted font-normal">vs</span> {item.away}
            </div>
            {meta && (meta.score || meta.actual) && (
              <div className="flex items-center gap-3 text-xs mt-1 flex-wrap">
                {meta.score && <span className="text-ink">比分 <b>{meta.score}</b></span>}
                {meta.actual && (
                  <span className="text-ink-muted">
                    实际：{SIDE_ZH[meta.actual]}{meta.hhad ? ` / ${HHAD_ZH[meta.hhad]}` : ""}
                  </span>
                )}
                {meta.picks && <span className="text-ink-muted">{meta.picks}</span>}
                {meta.hit != null && (
                  <span className={meta.hit ? "text-emerald-600 font-semibold" : "text-red-500 font-semibold"}>
                    {meta.hit ? "命中" : "未中"}
                  </span>
                )}
              </div>
            )}
          </div>
          <button onClick={onClose} className="text-ink-muted hover:text-ink shrink-0" title="关闭">✕</button>
        </div>
        <div className="px-4 py-3 space-y-3">
          {resultStats && <ResultStatsBox stats={resultStats} />}
          <MatchDetail item={item} prediction={prediction} oddsMode={oddsMode} onDiagnosed={onDiagnosed} />
        </div>
      </div>
    </div>
  );
}

function MatchCard({ item, labelStat, prediction, oddsMode, hasAi, aiPick, onSelectLabel, onDiagnosed }: { item: ValueAnalysisItem; labelStat?: PredictionLabelStat | null; prediction?: ValuePrediction | null; oddsMode: "close" | "open"; hasAi?: boolean; aiPick?: string | null; onSelectLabel: (label: string) => void; onDiagnosed?: () => void }) {
  const [open, setOpen] = useState(false);
  const a = item.analysis;
  const kickoff = item.kickoff ? item.kickoff.slice(11, 16) : "";
  const oneX2 = a?.markets?.["1x2"];
  const noBenchmark = !!a && (!oneX2 || oneX2.value?.verdict === "无基准");

  return (
    <div className="bg-white border border-border rounded-lg overflow-hidden">
      <button
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between gap-3 px-4 py-3 text-left hover:bg-highlight/30 transition-colors"
      >
        <div className="flex items-center gap-2 min-w-0 flex-wrap">
          <span className="text-xs text-ink-muted shrink-0">{item.match_num ?? ""}</span>
          <span className="text-xs text-moss shrink-0">{item.league ?? ""}</span>
          <span className="font-medium text-ink truncate">
            {item.home} <span className="text-ink-muted">vs</span> {item.away}
          </span>
          <span className="text-xs text-ink-muted shrink-0">{kickoff}</span>
          {oneX2 && <VerdictBadge verdict={oneX2.value.verdict} />}
          {prediction && (
            <span
              role="button"
              tabIndex={0}
              title="查看该规则标签的场次明细"
              onClick={(e) => { e.stopPropagation(); onSelectLabel(prediction.label); }}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  e.stopPropagation();
                  onSelectLabel(prediction.label);
                }
              }}
              className="text-xs font-semibold px-2 py-0.5 rounded bg-moss/10 text-moss border border-moss/20 whitespace-nowrap cursor-pointer hover:bg-moss/20 hover:underline"
            >
              规则：{prediction.label}
            </span>
          )}
          {aiPick ? (
            <span
              title="AI 诊断的提取组合（展开详情查看）"
              className="text-xs font-semibold px-2 py-0.5 rounded bg-indigo-50 text-indigo-600 border border-indigo-200 whitespace-nowrap"
            >
              AI：{aiPick}
            </span>
          ) : hasAi ? (
            <span
              title="已生成 AI 诊断（展开详情查看）"
              className="text-xs px-2 py-0.5 rounded bg-indigo-50 text-indigo-600 border border-indigo-200 whitespace-nowrap"
            >
              AI 已诊断
            </span>
          ) : null}
          {a && !prediction && noBenchmark && (
            <span
              title="数据源未覆盖该赛事（如部分杯赛），缺少锐利盘基准，无法估值"
              className="text-xs px-2 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 whitespace-nowrap"
            >
              无锐利盘基准 · 无法估值
            </span>
          )}
          {oddsMode === "open" && a && !prediction && !noBenchmark && (
            <span className="text-xs text-ink-muted whitespace-nowrap">无初盘预测</span>
          )}
          {prediction && labelStat && (
            <span className="text-xs font-medium px-2 py-0.5 rounded bg-white border border-border whitespace-nowrap">
              命中 {labelStat.hit}/{labelStat.n}{" "}
              <span className={rateColor(labelStat.rate)}>{fmtPct(labelStat.rate)}</span>
            </span>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {item.computed && a ? (
            <RiskBadge level={a.risk_summary.overall_risk} />
          ) : (
            <span className="text-xs text-ink-muted">未计算</span>
          )}
          <span className="text-xs text-ink-muted">{open ? "▴" : "▾"}</span>
        </div>
      </button>

      {open && !item.computed && (
        <div className="px-4 pb-4">
          <p className="text-xs text-ink-muted">该场尚未计算，请点击右上角「计算」按钮。</p>
        </div>
      )}

      {open && a && (
        <div className="px-4 pb-4 border-t border-border pt-3">
          <MatchDetail item={item} prediction={prediction ?? null} oddsMode={oddsMode} onDiagnosed={onDiagnosed} />
        </div>
      )}
    </div>
  );
}

export default function ValueAnalysis() {
  const [tab, setTab] = useState<"day" | "history" | "parlay">("day");
  const [date, setDate] = useState<string>(beijingToday);
  const [data, setData] = useState<ValueAnalysisResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [computing, setComputing] = useState(false);
  const [labelStats, setLabelStats] = useState<PredictionLabelStatsResponse | null>(null);
  const [sortMode, setSortMode] = useState<"default" | "hitrate">("default");
  const [selectedLabel, setSelectedLabel] = useState<string | null>(null);
  const [labelMatches, setLabelMatches] = useState<PredictionLabelMatchesResponse | null>(null);
  const [labelMatchesLoading, setLabelMatchesLoading] = useState(false);
  const [labelLeague, setLabelLeague] = useState<string | null>(null);
  const [oddsMode, setOddsMode] = useState<"close" | "open">("open");
  const [statDays, setStatDays] = useState<number>(90);
  const [aiDay, setAiDay] = useState<Map<number, string | null>>(new Map());
  const [aiStats, setAiStats] = useState<AiDiagnosisStats | null>(null);
  const [aiDayTick, setAiDayTick] = useState(0);
  const [batch, setBatch] = useState<AiBatchStatus | null>(null);
  const aiPollRef = useRef<number | null>(null);
  const [detailItem, setDetailItem] = useState<ValueAnalysisItem | null>(null);
  const [detailMeta, setDetailMeta] = useState<DetailMeta | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const { toast } = useToast();

  const copyLabelName = useCallback(async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制：${text}`, "success");
      return;
    } catch {
      // 剪贴板 API 不可用时的兜底
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      toast(`已复制：${text}`, "success");
    } catch {
      toast("复制失败，请手动选择文本", "error");
    }
  }, [toast]);

  useEffect(() => {
    let alive = true;
    getPredictionLabelStats({ days: statDays, mode: oddsMode })
      .then((d) => { if (alive) setLabelStats(d); })
      .catch(() => {});
    return () => { alive = false; };
  }, [oddsMode, statDays]);

  useEffect(() => {
    if (!selectedLabel) {
      setLabelMatches(null);
      return;
    }
    let alive = true;
    setLabelMatchesLoading(true);
    setLabelLeague(null);
    getPredictionLabelMatches({ label: selectedLabel, days: statDays, mode: oddsMode })
      .then((d) => { if (alive) setLabelMatches(d); })
      .catch(() => { if (alive) setLabelMatches(null); })
      .finally(() => { if (alive) setLabelMatchesLoading(false); });
    return () => { alive = false; };
  }, [selectedLabel, oddsMode, statDays]);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    getValueAnalysis({ date })
      .then((d) => { if (alive) setData(d); })
      .catch((e) => { if (alive) setError(e?.message ?? "加载失败"); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [date]);

  // 当日已诊断场次（卡片打标）
  useEffect(() => {
    if (tab !== "day" || !date) return;
    let alive = true;
    getAiDiagnosisDay({ date })
      .then((d) => { if (alive) setAiDay(new Map(d.items.map((i) => [i.match_id, i.pick ?? null]))); })
      .catch(() => {});
    return () => { alive = false; };
  }, [date, tab, aiDayTick]);

  // AI 诊断命中统计（与规则标签共用天数口径）
  useEffect(() => {
    if (tab !== "day") return;
    let alive = true;
    getAiDiagnosisStats({ days: statDays })
      .then((d) => { if (alive) setAiStats(d); })
      .catch(() => {});
    return () => { alive = false; };
  }, [tab, statDays, aiDayTick]);

  useEffect(() => () => {
    if (aiPollRef.current) window.clearInterval(aiPollRef.current);
  }, []);

  const bumpAiDay = useCallback(() => setAiDayTick((x) => x + 1), []);

  // 一键诊断当日全部（后台任务 + 轮询进度）；rebuild=true 时强制覆盖当日已有诊断
  const handleBatchAi = useCallback(async (rebuild = false) => {
    if (!date) return;
    if (rebuild && !window.confirm(`将重新调用 AI 覆盖 ${date} 当天的已诊断结果，是否继续？`)) return;
    try {
      const r = await generateAiDiagnosisBatch(rebuild ? { date, force: true, rebuild: true } : { date });
      if (!r.running) {
        toast("当日没有需要诊断的场次", "success");
        bumpAiDay();
        return;
      }
      toast(`已排队 ${r.queued} 场，后台${rebuild ? "重测" : "生成"}中…`, "success");
      setBatch({ running: true, date, total: r.queued, done: 0, failed: 0, last_error: null });
      if (aiPollRef.current) window.clearInterval(aiPollRef.current);
      aiPollRef.current = window.setInterval(async () => {
        try {
          const s = await getAiDiagnosisStatus();
          setBatch(s);
          if (!s.running) {
            if (aiPollRef.current) window.clearInterval(aiPollRef.current);
            aiPollRef.current = null;
            bumpAiDay();
            toast(`AI 诊断完成：成功 ${s.done}，失败 ${s.failed}`, s.failed ? "error" : "success");
          }
        } catch {
          // 轮询失败忽略，等待下次
        }
      }, 4000);
    } catch (e: any) {
      toast(e?.response?.data?.detail ?? "批量诊断失败", "error");
    }
  }, [date, toast, bumpAiDay]);

  const handleCompute = async () => {
    setComputing(true);
    setError(null);
    try {
      await computeValueAnalysis({ date });
      const d = await getValueAnalysis({ date });
      setData(d);
    } catch (e: any) {
      setError(e?.message ?? "计算失败");
    } finally {
      setComputing(false);
    }
  };

  // 规则标签 → 命中率统计
  const labelRateMap = useMemo(() => {
    const map = new Map<string, PredictionLabelStat>();
    (labelStats?.labels ?? []).forEach((s) => map.set(s.label, s));
    return map;
  }, [labelStats]);

  // 当前口径（初盘/尾盘）下的预测提取
  const getEffPrediction = useCallback((m: ValueAnalysisItem) => {
    return oddsMode === "open"
      ? (m.analysis?.prediction_open ?? null)
      : (m.analysis?.prediction ?? null);
  }, [oddsMode]);

  // 右侧规则明细 → 弹窗查看该场价值分析（优先复用当日列表已加载数据）
  const openMatchDetail = useCallback(async (mm: PredictionLabelMatch) => {
    const meta: DetailMeta = {
      matchday: mm.matchday, score: mm.score, actual: mm.actual,
      hhad: mm.hhad, picks: mm.picks, hit: mm.prediction_hit,
    };
    const local = data?.matches?.find((x) => x.match_id === mm.match_id);
    if (local) {
      setDetailMeta(meta);
      setDetailItem(local);
      return;
    }
    setDetailLoading(true);
    try {
      const it = await getValueAnalysisMatch(mm.match_id);
      if (!it || ("error" in (it as any))) {
        toast("该场暂无可用的价值分析明细", "error");
        return;
      }
      setDetailMeta(meta);
      setDetailItem(it);
    } catch {
      toast("该场价值分析明细加载失败", "error");
    } finally {
      setDetailLoading(false);
    }
  }, [data, toast]);

  const closeMatchDetail = useCallback(() => {
    setDetailItem(null);
    setDetailMeta(null);
  }, []);

  // 规则标签按优选结果分组（胜 / 负 / 平）
  const labelGroups = useMemo(() => {
    const groups = [
      { key: "home", title: "胜", labels: [] as PredictionLabelStat[] },
      { key: "away", title: "负", labels: [] as PredictionLabelStat[] },
      { key: "draw", title: "平", labels: [] as PredictionLabelStat[] },
    ];
    const other: PredictionLabelStat[] = [];
    (labelStats?.labels ?? []).forEach((s) => {
      if (s.label.endsWith("-胜")) groups[0].labels.push(s);
      else if (s.label.endsWith("-负")) groups[1].labels.push(s);
      else if (s.label.endsWith("-平") || s.label.startsWith("均衡盘-平·")) groups[2].labels.push(s);
      else other.push(s);
    });
    if (other.length) groups.push({ key: "other", title: "其他", labels: other });
    return groups.filter((g) => g.labels.length > 0);
  }, [labelStats]);

  // 选中规则下的联赛筛选（默认全部联赛）
  const filteredLabelMatches = useMemo(() => {
    const list = labelMatches?.matches ?? [];
    return labelLeague ? list.filter((mm) => (mm.league ?? "未知联赛") === labelLeague) : list;
  }, [labelMatches, labelLeague]);

  // 选中规则的实际赛果统计（胜平负 / 让球胜平负），随联赛筛选联动
  const labelMatchesStats = useMemo(() => {
    const had = { home: 0, draw: 0, away: 0 };
    const hhad = { home: 0, draw: 0, away: 0 };
    filteredLabelMatches.forEach((mm) => {
      if (mm.actual in had) had[mm.actual as "home" | "draw" | "away"]++;
      if (mm.hhad) hhad[mm.hhad]++;
    });
    return { had, hhad };
  }, [filteredLabelMatches]);

  // 排序后的比赛列表（default：保持接口 kickoff 顺序；hitrate：按规则命中率降序，无预测置底）
  const sortedMatches = useMemo(() => {
    const list = [...(data?.matches ?? [])];
    if (sortMode === "hitrate") {
      const rateOf = (m: ValueAnalysisItem): number | null => {
        const label = getEffPrediction(m)?.label;
        return label ? (labelRateMap.get(label)?.rate ?? null) : null;
      };
      list.sort((a, b) => (rateOf(b) ?? -1) - (rateOf(a) ?? -1));
    }
    return list;
  }, [data, sortMode, labelRateMap, getEffPrediction]);

  // 按比赛周期分组（保持排序后的顺序）
  const groups = useMemo(() => {
    const map = new Map<string, ValueAnalysisItem[]>();
    sortedMatches.forEach((m) => {
      const day = matchday(m);
      if (!map.has(day)) map.set(day, []);
      map.get(day)!.push(m);
    });
    return Array.from(map.entries());
  }, [sortedMatches]);

  return (
    <div className="max-w-6xl mx-auto px-6 py-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h1 className="text-xl font-bold font-heading text-ink">价值分析</h1>
          <p className="text-xs text-ink-muted mt-1">
            锐利盘基准 · 去水 · EV · 风险提示（价值判定仅 1X2 / 大小球方向；其余玩法仅风险）
          </p>
        </div>
        {tab === "day" && (
          <div className="flex items-center gap-2">
            <input
              type="date"
              value={date}
              onChange={(e) => setDate(e.target.value)}
              className="border border-border rounded px-2 py-1 text-sm text-ink bg-white"
            />
            <button
              onClick={() => handleBatchAi(false)}
              disabled={!!batch?.running}
              title="按固定推理框架为当日每场比赛生成 AI 诊断"
              className="px-3 py-1 rounded text-xs font-medium bg-white border border-moss text-moss disabled:opacity-50 hover:bg-moss/5"
            >
              {batch?.running ? `AI 诊断 ${batch.done}/${batch.total}` : "AI 诊断当日全部"}
            </button>
            <button
              onClick={() => handleBatchAi(true)}
              disabled={!!batch?.running}
              title="重新调用 AI 诊断并覆盖当天已有的诊断结果"
              className="px-3 py-1 rounded text-xs font-medium bg-white border border-amber-500 text-amber-600 disabled:opacity-50 hover:bg-amber-50"
            >
              当日重测
            </button>
            <button
              onClick={handleCompute}
              disabled={computing}
              className="px-3 py-1 rounded text-xs font-medium bg-moss text-white disabled:opacity-50 hover:opacity-90"
            >
              {computing ? "计算中…" : "计算"}
            </button>
          </div>
        )}
      </div>

      <div className="flex gap-1 mb-5 border-b border-border">
        <button
          onClick={() => setTab("day")}
          className={`px-4 py-2 text-sm ${tab === "day" ? "text-moss font-semibold border-b-2 border-moss" : "text-ink-muted hover:text-ink"}`}
        >
          当日分析
        </button>
        <button
          onClick={() => setTab("history")}
          className={`px-4 py-2 text-sm ${tab === "history" ? "text-moss font-semibold border-b-2 border-moss" : "text-ink-muted hover:text-ink"}`}
        >
          历史报告
        </button>
        <button
          onClick={() => setTab("parlay")}
          className={`px-4 py-2 text-sm ${tab === "parlay" ? "text-moss font-semibold border-b-2 border-moss" : "text-ink-muted hover:text-ink"}`}
        >
          串关方案
        </button>
      </div>

      {tab === "day" && (
        <div className="flex gap-6 items-start">
          <div className="flex-1 min-w-0">
            {data && (
            <div className="flex items-center justify-between gap-4 mb-5 text-sm">
              <div className="flex gap-4">
                <div className="bg-white border border-border rounded-lg px-4 py-2">
                  <span className="text-ink-muted">总场次 </span>
                  <span className="font-semibold text-ink">{data.total}</span>
                </div>
                <div className="bg-white border border-border rounded-lg px-4 py-2">
                  <span className="text-ink-muted">有价值场次 </span>
                  <span className={`font-semibold ${data.value_match_count > 0 ? "text-emerald-600" : "text-ink"}`}>
                    {data.value_match_count}
                  </span>
                </div>
                <div className="bg-white border border-border rounded-lg px-4 py-2">
                  <span className="text-ink-muted">已计算 </span>
                  <span className={`font-semibold ${data.computed_count === data.total ? "text-emerald-600" : "text-amber-600"}`}>
                    {data.computed_count} / {data.total}
                  </span>
                </div>
                <div
                  className="bg-white border border-border rounded-lg px-4 py-2"
                  title={aiStats?.by_pick?.map((p) => `${p.pick} ${p.hit}/${p.n}`).join(" ｜ ") || ""}
                >
                  <span className="text-ink-muted">AI 诊断命中 </span>
                  <span className="font-semibold text-ink">
                    {aiStats ? `${aiStats.hit}/${aiStats.n}` : "—"}
                  </span>
                  {aiStats?.rate != null && (
                    <span className={`ml-1 font-semibold ${rateColor(aiStats.rate)}`}>{fmtPct(aiStats.rate)}</span>
                  )}
                  {!!aiStats?.pending && (
                    <span className="ml-1 text-[11px] text-ink-muted">待结算 {aiStats.pending}</span>
                  )}
                </div>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                <select
                  value={statDays}
                  onChange={(e) => setStatDays(Number(e.target.value))}
                  className="border border-border rounded px-2 py-1.5 text-xs text-ink bg-white"
                  title="规则标签命中率统计天数"
                >
                  <option value={90}>近90天</option>
                  <option value={180}>近180天</option>
                </select>
                <div className="inline-flex rounded border border-border overflow-hidden text-xs shrink-0">
                  <button
                    onClick={() => setOddsMode("close")}
                    className={`px-3 py-1.5 ${oddsMode === "close" ? "bg-moss text-white" : "bg-white text-ink-muted hover:bg-highlight/30"}`}
                  >
                    尾盘
                  </button>
                  <button
                    onClick={() => setOddsMode("open")}
                    className={`px-3 py-1.5 ${oddsMode === "open" ? "bg-moss text-white" : "bg-white text-ink-muted hover:bg-highlight/30"}`}
                  >
                    初盘
                  </button>
                </div>
              </div>
            </div>
          )}

          {labelStats && labelStats.labels.length > 0 && (
            <div className="bg-white border border-border rounded-lg p-4 mb-5">
              <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
                <h3 className="text-sm font-semibold text-ink">规则标签命中率</h3>
                <span className="text-xs text-ink-muted">
                  近 {labelStats.days} 天 · {oddsMode === "open" ? "初盘" : "尾盘"} · 合计 {labelStats.total_hit}/{labelStats.total_n}（{fmtPct(labelStats.total_rate)}）
                </span>
              </div>
              <div className="space-y-3">
                {labelGroups.map((g) => (
                  <div key={g.key}>
                    <div className="text-xs font-semibold text-ink-muted mb-1.5">{g.title}</div>
                    <div className="flex flex-wrap gap-2">
                      {g.labels.map((s) => {
                        const isSelected = selectedLabel === s.label;
                        return (
                          <span
                            key={s.label}
                            className={`inline-flex items-stretch rounded border text-xs overflow-hidden transition-colors ${
                              s.n === 0 ? "border-border opacity-50" : isSelected ? "border-moss bg-moss" : "border-moss/20 bg-white"
                            }`}
                          >
                            <button
                              onClick={() => setSelectedLabel(isSelected ? null : s.label)}
                              className={`inline-flex items-center gap-1.5 px-2 py-1 ${isSelected ? "" : "hover:bg-highlight/30"}`}
                            >
                              <span className={`font-medium ${isSelected ? "text-white" : "text-ink"}`}>{s.label}</span>
                              <span className={isSelected ? "text-white/80" : "text-ink-muted"}>{s.hit}/{s.n}</span>
                              <span className={`font-semibold ${isSelected ? "text-white" : rateColor(s.rate)}`}>{fmtPct(s.rate)}</span>
                            </button>
                            <button
                              onClick={(e) => { e.stopPropagation(); copyLabelName(s.label); }}
                              title="复制规则名"
                              className={`px-1.5 border-l text-[11px] leading-none ${
                                isSelected ? "border-white/30 text-white/80 hover:bg-white/10" : "border-border text-ink-muted hover:bg-highlight/40"
                              }`}
                            >
                              ⧉
                            </button>
                          </span>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {loading && <p className="text-sm text-ink-muted">分析中…</p>}
          {error && <p className="text-sm text-red-600">{error}</p>}

          {data && !loading && (
            <div className="space-y-5">
              {data.matches.length > 0 && (
                <div className="flex items-center justify-end">
                  <div className="inline-flex rounded border border-border overflow-hidden text-xs">
                    <button
                      onClick={() => setSortMode("default")}
                      className={`px-3 py-1 ${sortMode === "default" ? "bg-moss text-white" : "bg-white text-ink-muted hover:bg-highlight/30"}`}
                    >
                      默认排序
                    </button>
                    <button
                      onClick={() => setSortMode("hitrate")}
                      className={`px-3 py-1 ${sortMode === "hitrate" ? "bg-moss text-white" : "bg-white text-ink-muted hover:bg-highlight/30"}`}
                    >
                      按命中率排序
                    </button>
                  </div>
                </div>
              )}
              {data.matches.length === 0 && <p className="text-sm text-ink-muted">该日期无比赛。</p>}
              {groups.map(([day, matches]) => (
                <div key={day}>
                  <div className="flex items-center gap-2 mb-2">
                    <h2 className="text-sm font-semibold text-ink">{day}</h2>
                    <span className="text-xs text-ink-muted">{matches.length} 场</span>
                  </div>
                  <div className="space-y-2">
                    {matches.map((m) => {
                      const pred = getEffPrediction(m);
                      return (
                        <MatchCard
                          key={m.match_id}
                          item={m}
                          prediction={pred}
                          labelStat={pred?.label ? labelRateMap.get(pred.label) : null}
                          oddsMode={oddsMode}
                          hasAi={aiDay.has(m.match_id)}
                          aiPick={aiDay.get(m.match_id) ?? null}
                          onSelectLabel={setSelectedLabel}
                          onDiagnosed={bumpAiDay}
                        />
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
          </div>
          {selectedLabel && (
            <aside className="w-80 shrink-0 sticky top-6 bg-white border border-border rounded-lg p-4 max-h-[calc(100vh-3rem)] overflow-y-auto">
              <div className="flex items-center gap-2 mb-2">
                <select
                  value={selectedLabel}
                  onChange={(e) => setSelectedLabel(e.target.value)}
                  className="flex-1 min-w-0 border border-border rounded px-2 py-1.5 text-xs text-ink bg-white"
                >
                  {(labelStats?.labels ?? []).map((s) => (
                    <option key={s.label} value={s.label}>
                      {s.label}（{s.hit}/{s.n}）
                    </option>
                  ))}
                </select>
                <button
                  onClick={() => copyLabelName(selectedLabel)}
                  title="复制规则名"
                  className="text-xs text-ink-muted hover:text-ink shrink-0"
                >
                  ⧉
                </button>
                <button onClick={() => setSelectedLabel(null)} className="text-xs text-ink-muted hover:text-ink shrink-0">✕</button>
              </div>
              {labelMatchesLoading && <p className="text-xs text-ink-muted">加载中…</p>}
              {!labelMatchesLoading && labelMatches && (
                <>
                  <div className="text-xs text-ink-muted mb-3">
                    近 {labelMatches.days} 天 · {labelMatches.mode === "open" ? "初盘" : "尾盘"} · {labelMatches.hit}/{labelMatches.n}（{fmtPct(labelMatches.rate)}）
                  </div>
                  <div className="bg-parchment-dark rounded px-3 py-2 mb-3">
                    <div className="text-xs font-semibold text-ink mb-1">实际赛果统计</div>
                    <div className="flex gap-3 text-xs">
                      <span className="text-ink-muted">胜 <b className="text-ink">{labelMatchesStats.had.home}</b></span>
                      <span className="text-ink-muted">平 <b className="text-ink">{labelMatchesStats.had.draw}</b></span>
                      <span className="text-ink-muted">负 <b className="text-ink">{labelMatchesStats.had.away}</b></span>
                    </div>
                    <div className="flex gap-3 text-xs mt-1 text-ink-muted">
                      <span>让胜 <b>{labelMatchesStats.hhad.home}</b></span>
                      <span>让平 <b>{labelMatchesStats.hhad.draw}</b></span>
                      <span>让负 <b>{labelMatchesStats.hhad.away}</b></span>
                    </div>
                  </div>
                  {(labelMatches.leagues ?? []).length > 0 && (
                    <div className="mb-3">
                      <div className="flex items-center justify-between mb-1">
                        <span className="text-xs font-semibold text-ink">按联赛统计</span>
                        {labelLeague && (
                          <button
                            onClick={() => setLabelLeague(null)}
                            className="text-[11px] text-ink-muted hover:text-moss hover:underline"
                          >
                            显示全部
                          </button>
                        )}
                      </div>
                      <div className="space-y-0.5">
                        {labelMatches.leagues.map((lg) => {
                          const active = labelLeague === lg.league;
                          return (
                            <button
                              key={lg.league}
                              onClick={() => setLabelLeague(active ? null : lg.league)}
                              title={active ? "取消联赛筛选" : `只看 ${lg.league}`}
                              className={`w-full flex items-center gap-2 text-xs rounded px-1.5 py-1 transition-colors ${
                                active ? "bg-moss/10 text-moss" : "text-ink hover:bg-highlight/40"
                              }`}
                            >
                              <span className="flex-1 min-w-0 truncate text-left">{lg.league}</span>
                              <span className="text-ink-muted shrink-0">{lg.hit}/{lg.n}</span>
                              <span className={`font-semibold w-12 text-right shrink-0 ${active ? "text-moss" : rateColor(lg.rate)}`}>
                                {fmtPct(lg.rate)}
                              </span>
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                  {labelLeague && (
                    <div className="text-[11px] text-ink-muted mb-2">
                      已筛选：{labelLeague} · {filteredLabelMatches.length} 场
                    </div>
                  )}
                  {filteredLabelMatches.length === 0 ? (
                    <p className="text-xs text-ink-muted">
                      {labelLeague ? `该联赛近 ${labelMatches.days} 天无已结算场次。` : `该规则近 ${labelMatches.days} 天无已结算场次。`}
                    </p>
                  ) : (
                    <ul className="space-y-2.5">
                      {filteredLabelMatches.map((mm, i) => (
                        <li key={i} className="text-xs border-b border-border pb-2.5 last:border-0 last:pb-0">
                          <button
                            onClick={() => openMatchDetail(mm)}
                            title="查看该场价值分析（EV 明细）"
                            className="w-full text-left rounded px-1 -mx-1 py-0.5 hover:bg-highlight/40 transition-colors"
                          >
                            <div className="flex items-center gap-1 flex-wrap text-ink-muted">
                              <span>{mm.matchday.slice(5)}</span>
                              <span>{mm.match_num ?? ""}</span>
                              <span className="text-moss">{mm.league ?? ""}</span>
                              <span className="ml-auto text-[11px] text-moss/80">EV 明细 ›</span>
                            </div>
                            <div className="font-medium text-ink mt-0.5">
                              {mm.home} vs {mm.away}
                              {mm.kickoff && <span className="text-ink-muted font-normal"> {mm.kickoff}</span>}
                            </div>
                            <div className="flex items-center gap-2 mt-1 flex-wrap">
                              <span className="font-semibold text-ink">{mm.score}</span>
                              <span className={mm.prediction_hit ? "text-emerald-600 font-medium" : "text-red-500 font-medium"}>
                                {mm.prediction_hit ? "命中" : "未中"}
                              </span>
                              <span className="text-ink-muted">{mm.picks}</span>
                            </div>
                            <div className="text-ink-muted mt-0.5">
                              实际：{SIDE_ZH[mm.actual]}{mm.hhad ? ` / ${HHAD_ZH[mm.hhad]}` : ""}
                            </div>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
              {!labelMatchesLoading && !labelMatches && (
                <p className="text-xs text-ink-muted">加载失败。</p>
              )}
            </aside>
          )}
        </div>
      )}

      {tab === "history" && <ValueHistory />}
      {tab === "parlay" && <ValueParlay />}

      {detailLoading && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/20">
          <div className="bg-white rounded-lg shadow px-4 py-2 text-xs text-ink">加载中…</div>
        </div>
      )}
      {detailItem && (
        <MatchDetailModal
          item={detailItem}
          prediction={getEffPrediction(detailItem)}
          oddsMode={oddsMode}
          meta={detailMeta}
          resultStats={{
            had: labelMatchesStats.had,
            hhad: labelMatchesStats.hhad,
            n: labelMatches?.n ?? null,
            days: labelMatches?.days ?? null,
            rate: labelMatches?.rate ?? null,
          }}
          onClose={closeMatchDetail}
          onDiagnosed={bumpAiDay}
        />
      )}
    </div>
  );
}
