import { useEffect, useState } from "react";
import {
  getValueAnalysisParlay,
  getValueAnalysisParlayHistory,
  VParlayHistoryResponse,
  VParlayLeg,
  VParlayPoolDouble,
  VParlayPoolSingle,
  VParlayResponse,
} from "../api/client";

function beijingToday(): string {
  const now = new Date();
  const bj = new Date(now.getTime() + (now.getTimezoneOffset() + 480) * 60000);
  return bj.toISOString().slice(0, 10);
}

const fmtPct = (p: number | null | undefined) => (p == null ? "—" : `${(p * 100).toFixed(1)}%`);
const fmtOdds = (o: number | null | undefined) => (o == null ? "—" : o.toFixed(2));

const HIT_BADGE = (hit: boolean | null | undefined) =>
  hit == null ? (
    <span className="inline-block px-2 py-0.5 rounded text-xs bg-gray-100 text-gray-500">待赛</span>
  ) : hit ? (
    <span className="inline-block px-2 py-0.5 rounded text-xs bg-emerald-100 text-emerald-700">命中</span>
  ) : (
    <span className="inline-block px-2 py-0.5 rounded text-xs bg-red-100 text-red-600">未中</span>
  );

const AI_STATUS_STYLE: Record<string, { cls: string; text: string }> = {
  exact: { cls: "bg-emerald-50 text-emerald-700 border-emerald-200", text: "AI一致" },
  inside: { cls: "bg-emerald-50 text-emerald-700 border-emerald-200", text: "AI收窄" },
  outside: { cls: "bg-amber-50 text-amber-700 border-amber-200", text: "AI分歧" },
  conflict: { cls: "bg-red-50 text-red-600 border-red-200", text: "AI冲突" },
};

function AiBadge({
  pick,
  status,
  className = "",
}: {
  pick?: string | null;
  status?: string | null;
  className?: string;
}) {
  if (!pick) return null;
  const s = status ? AI_STATUS_STYLE[status] : undefined;
  return (
    <span
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] ${
        s?.cls ?? "bg-indigo-50 text-indigo-600 border-indigo-200"
      } ${className}`}
      title="AI 诊断组合：与规则提取一致/收窄会加分，冲突会降权或排除"
    >
      AI：{pick}{s ? ` · ${s.text}` : ""}
    </span>
  );
}

function LegLine({ leg, kind }: { leg: VParlayLeg; kind: "single" | "double" }) {
  const opt = kind === "single" && leg.single
    ? `${leg.single.label} @${fmtOdds(leg.single.odds)}（收窄 ${fmtPct(leg.single.rate)}）`
    : leg.picks.map((p) => `${p.label}@${fmtOdds(p.odds)}`).join(" + ");
  return (
    <div className="border border-border rounded-lg px-3 py-2 bg-white">
      <div className="flex items-center justify-between gap-2">
        <div className="text-xs text-ink-muted">
          {leg.match_num} · {leg.league}
          {leg.score ? ` · ${leg.score}` : ""}
        </div>
        {HIT_BADGE(leg.hit)}
      </div>
      <div className="text-sm font-semibold text-ink mt-0.5">
        {leg.home} vs {leg.away}
      </div>
      <div className="text-xs mt-1 flex flex-wrap items-center gap-1.5">
        <span className="inline-block px-1.5 py-0.5 rounded bg-moss/10 text-moss">{leg.rule}</span>
        <span className="text-ink">{opt}</span>
        <AiBadge pick={leg.ai_pick} status={leg.ai_status} />
      </div>
      <div className="text-[11px] text-ink-muted mt-1">
        规则命中率 {fmtPct(leg.rule_rate)}
        {kind === "single" && leg.narrow_rate != null ? ` · 收窄命中率 ${fmtPct(leg.narrow_rate)}` : ""}
        {kind === "single" && leg.single?.rate_fused != null && leg.single.rate_fused !== leg.single.rate
          ? ` · 融合 ${fmtPct(leg.single.rate_fused)}`
          : ""}
      </div>
    </div>
  );
}

function PlanCard({
  title,
  targetRoi,
  tickets,
  parlayOdds,
  hitRoi,
  hit,
  payout,
  children,
}: {
  title: string;
  targetRoi: number;
  tickets: number;
  parlayOdds: number;
  hitRoi: number;
  hit: boolean | null;
  payout: number | null;
  children: React.ReactNode;
}) {
  return (
    <div className="bg-white border border-border rounded-xl p-4">
      <div className="flex items-center justify-between mb-3">
        <div className="font-heading font-semibold text-ink">{title}</div>
        <div className="text-xs text-ink-muted">目标 ROI ≥ {targetRoi}（{tickets} 注）</div>
      </div>
      <div className="flex flex-col gap-2">{children}</div>
      <div className="flex flex-wrap items-center gap-4 mt-3 text-sm">
        <div>串关赔率 <span className="font-semibold text-ink">{fmtOdds(parlayOdds)}</span></div>
        <div>命中 ROI <span className="font-semibold text-ink">{hitRoi.toFixed(2)}</span></div>
        <div className="flex items-center gap-1">结果 {HIT_BADGE(hit)}</div>
        {payout != null && payout > 0 && (
          <div className="text-emerald-600 font-semibold">返奖 {payout.toFixed(2)}</div>
        )}
      </div>
    </div>
  );
}

const SIDE_ORDER = ["home", "draw", "away"];
const HAD_ZH: Record<string, string> = { home: "主胜", draw: "平", away: "客胜" };
const HHAD_ZH: Record<string, string> = { home: "让胜", draw: "让平", away: "让负" };

function DistLine({ counts, labels, n }: { counts: Record<string, number>; labels: Record<string, string>; n: number }) {
  const items = SIDE_ORDER.filter((k) => (counts?.[k] ?? 0) > 0).map(
    (k) => `${labels[k]} ${counts[k]}${n > 0 ? `(${Math.round((counts[k] / n) * 100)}%)` : ""}`,
  );
  return <span>{items.length ? items.join(" · ") : "—"}</span>;
}

function HitDistLine({ items }: { items: { option: string; count: number; rate: number }[] }) {
  return (
    <span>
      {items.length
        ? items.map((x) => `${x.option} ${x.count}(${Math.round(x.rate * 100)}%)`).join(" · ")
        : "—"}
    </span>
  );
}

function PoolCard({ item, kind }: { item: VParlayPoolSingle | VParlayPoolDouble; kind: "single" | "double" }) {
  const isSingle = kind === "single";
  const s = item as VParlayPoolSingle;
  const d = item as VParlayPoolDouble;
  return (
    <div className="border border-border rounded-lg p-3 bg-white text-xs">
      <div className="flex items-center justify-between gap-2">
        <div className="text-ink-muted">{item.match_num} · {item.league}</div>
        <div className="flex items-center gap-1">
          {item.selected_A && <span className="px-1.5 py-0.5 rounded bg-moss/10 text-moss font-semibold">A</span>}
          {isSingle && s.selected_B && <span className="px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 font-semibold">B</span>}
          {isSingle && s.selected_C && <span className="px-1.5 py-0.5 rounded bg-indigo-100 text-indigo-700 font-semibold">C</span>}
          {HIT_BADGE(item.hit)}
        </div>
      </div>
      <div className="text-sm font-semibold text-ink mt-0.5">{item.home} vs {item.away}</div>

      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="inline-block px-1.5 py-0.5 rounded bg-moss/10 text-moss">{item.rule}</span>
        {item.deep && <span className="inline-block px-1.5 py-0.5 rounded bg-slate-100 text-slate-600">深盘让球·备用</span>}
        <AiBadge pick={item.ai_pick} status={item.ai_status} />
        <span className="text-ink">提取：{item.picks.map((p) => `${p.label}@${fmtOdds(p.odds)}`).join(" + ")}</span>
      </div>
      <div className="mt-1 text-ink">
        {isSingle ? (
          <>
            收窄单选：<span className="font-semibold text-moss">{s.option}@{fmtOdds(s.odds)}</span>
            {s.ai_cover === true && <span className="ml-2 text-[11px] text-emerald-600">AI支持</span>}
            {s.ai_cover === false && <span className="ml-2 text-[11px] text-red-500">AI未覆盖</span>}
          </>
        ) : (
          <>
            双选（原样）：<span className="text-ink-muted">最低赔 {fmtOdds(d.min_odds)}</span>
            {d.feasible_A === true && <span className="ml-2 text-emerald-600">可组A</span>}
            {d.feasible_A === false && <span className="ml-2 text-red-500">与A单选串关不足</span>}
          </>
        )}
      </div>
      <div className="mt-1 flex flex-wrap gap-x-4 text-ink">
        <span>赛果 <b>{item.score ?? "待赛"}</b></span>
        {item.actual && <span className="text-ink-muted">胜平负 <span className="text-ink">{HAD_ZH[item.actual] ?? item.actual}</span></span>}
        {item.hhad && <span className="text-ink-muted">让球 <span className="text-ink">{HHAD_ZH[item.hhad] ?? item.hhad}</span></span>}
      </div>

      <div className="mt-1 flex flex-wrap gap-x-4">
        <span>规则命中率 <b>{fmtPct(item.rule_rate)}</b></span>
        <span>收窄命中率 <b>{fmtPct(item.narrow_rate)}</b></span>
        {item.rate_fused != null && (
          <span>融合命中率 <b className={item.ai_status === "conflict" ? "text-red-500" : "text-emerald-600"}>{fmtPct(item.rate_fused)}</b></span>
        )}
        <span className="text-ink-muted">样本 {item.n}</span>
      </div>
      <div className="mt-1 text-ink-muted">命中选项分布：<span className="text-ink"><HitDistLine items={item.hit_dist} /></span></div>
      <div className="mt-0.5 text-ink-muted">实际胜平负：<span className="text-ink"><DistLine counts={item.result_had} labels={HAD_ZH} n={item.n} /></span></div>
      <div className="mt-0.5 text-ink-muted">实际让球胜平负：<span className="text-ink"><DistLine counts={item.result_hhad} labels={HHAD_ZH} n={item.n} /></span></div>
    </div>
  );
}

function DetailBody({ data }: { data: VParlayResponse }) {
  const A = data.plans?.A ?? null;
  const B = data.plans?.B ?? null;
  const C = data.plans?.C ?? null;
  if (!data.computed) {
    return <div className="text-sm text-amber-600">{data.message ?? "当日无数据"}</div>;
  }
  return (
    <div className="flex flex-col gap-5">
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {A ? (
          <PlanCard title="方案A · 单选 + 双选" targetRoi={A.target_roi} tickets={A.tickets}
            parlayOdds={A.parlay_odds} hitRoi={A.hit_roi} hit={A.hit} payout={A.payout}>
            <div className="text-xs text-ink-muted">单选腿</div>
            <LegLine leg={A.single} kind="single" />
            <div className="text-xs text-ink-muted">双选腿</div>
            <LegLine leg={A.double} kind="double" />
          </PlanCard>
        ) : (
          <div className="bg-white border border-border rounded-xl p-4 text-sm text-ink-muted">方案A：当日无满足条件的组合</div>
        )}
        {B ? (
          <PlanCard title="方案B · 双单选" targetRoi={B.target_roi} tickets={B.tickets}
            parlayOdds={B.parlay_odds} hitRoi={B.hit_roi} hit={B.hit} payout={B.payout}>
            <LegLine leg={B.leg1} kind="single" />
            <LegLine leg={B.leg2} kind="single" />
          </PlanCard>
        ) : (
          <div className="bg-white border border-border rounded-xl p-4 text-sm text-ink-muted">方案B：当日无满足条件的组合</div>
        )}
        {C ? (
          <PlanCard title={C.scenario === "S1" ? "方案C · 扩展单选 + 双选" : "方案C · 高置信单选 + 双选"}
            targetRoi={C.target_roi} tickets={C.tickets}
            parlayOdds={C.parlay_odds} hitRoi={C.hit_roi} hit={C.hit} payout={C.payout}>
            <div className="text-xs text-ink-muted">
              单选腿（AI确认 · 命中率≥
              {Math.round((C.scenario === "S1" ? data.rules.c1_min_rate : data.rules.c_min_rate) * 100)}%）
            </div>
            <LegLine leg={C.single} kind="single" />
            <div className="text-xs text-ink-muted">双选腿</div>
            <LegLine leg={C.double} kind="double" />
          </PlanCard>
        ) : (
          <div className="bg-white border border-border rounded-xl p-4 text-sm text-ink-muted">
            方案C：当日 S0/S1 均无高置信组合（需 AI 组合确认 + 单选规则命中率≥
            {Math.round((data.rules.c1_min_rate ?? 0.60) * 100)}% + 赔率≤{data.rules.c1_max_odds ?? 2.8}，
            且串关≥{(data.rules.roi_C1 ?? 1.75) * 2}）
          </div>
        )}
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
        <div className="bg-white border border-border rounded-xl p-4">
          <div className="font-heading font-semibold text-ink mb-2">单选腿候选池（按收窄命中率 Top5）</div>
          <div className="flex flex-col gap-2">
            {(data.pools?.singles ?? []).map((s: VParlayPoolSingle, i: number) => (
              <PoolCard key={`${s.match_id}-${i}`} item={s} kind="single" />
            ))}
            {(data.pools?.singles?.length ?? 0) === 0 && <div className="text-xs text-ink-muted">当日无候选</div>}
          </div>
        </div>
        <div className="bg-white border border-border rounded-xl p-4">
          <div className="font-heading font-semibold text-ink mb-2">双选腿候选池（按规则命中率 Top5）</div>
          <div className="flex flex-col gap-2">
            {(data.pools?.doubles ?? []).map((d: VParlayPoolDouble, i: number) => (
              <PoolCard key={`${d.match_id}-${i}`} item={d} kind="double" />
            ))}
            {(data.pools?.doubles?.length ?? 0) === 0 && <div className="text-xs text-ink-muted">当日无候选</div>}
          </div>
        </div>
      </div>

      <div className="text-[11px] text-ink-muted leading-relaxed">
        规则：初盘提取 → 单选腿用原始收窄命中率 / 双选腿用原始规则命中率 → 排除高热门(竞彩最低赔&lt;1.60) →
        第三档联赛(日职/日乙/韩K)严格次选 → 两腿不同联赛优先 → 五大联赛优先 → 同命中率时主导赔率更低（隐含概率更高）优先。
        方案A ROI≥{data.rules.roi_A}（2注，串≥{data.rules.roi_A * 2}），方案B ROI≥{data.rules.roi_B}（1注，串≥{data.rules.roi_B}），
        方案C（2注，S0→S1 梯度）：S0 单选规则命中率≥{Math.round((data.rules.c_min_rate ?? 0.65) * 100)}%、
        赔率≤{data.rules.c_max_odds ?? 2.5}、串≥{data.rules.roi_C * 2}；S0 无单时启用 S1：
        ≥{Math.round((data.rules.c1_min_rate ?? 0.60) * 100)}%、赔率≤{data.rules.c1_max_odds ?? 2.8}、串≥{(data.rules.roi_C1 ?? 1.75) * 2}。
        单选均取 AI 逻辑确认档（让球极端项 / 胜平负双选内市场首选），双选复用方案A。
        <br />
        AI 融合：AI 组合与规则提取一致 +{(data.rules.ai_adjust?.exact ?? 0) * 100}pp、AI 在提取范围内收窄 +
        {(data.rules.ai_adjust?.inside ?? 0) * 100}pp、部分分歧 {(data.rules.ai_adjust?.outside ?? 0) * 100}pp、
        方向冲突 {(data.rules.ai_adjust?.conflict ?? 0) * 100}pp；冲突场次优先排除，候选不足时才回退。
        当日 AI 已诊断 {data.ai_covered} 场。
      </div>
    </div>
  );
}

const WIN_OPTIONS = [
  { v: 90, label: "近90天" },
  { v: 180, label: "近180天" },
  { v: 365, label: "近365天" },
  { v: 0, label: "全部历史" },
];

export default function ValueParlay({ date: dateProp }: { date?: string }) {
  const [view, setView] = useState<"day" | "history">("day");
  const [date, setDate] = useState<string>(dateProp ?? beijingToday);
  const [win, setWin] = useState<number>(90);
  const [data, setData] = useState<VParlayResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [histDays, setHistDays] = useState<number>(14);
  const [history, setHistory] = useState<VParlayHistoryResponse | null>(null);
  const [histLoading, setHistLoading] = useState(false);

  const [detailDate, setDetailDate] = useState<string | null>(null);
  const [detail, setDetail] = useState<VParlayResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  useEffect(() => {
    if (dateProp) setDate(dateProp);
  }, [dateProp]);

  useEffect(() => {
    if (view !== "day") return;
    let alive = true;
    setLoading(true);
    setError(null);
    getValueAnalysisParlay({ date, window_days: win })
      .then((d) => { if (alive) setData(d); })
      .catch((e) => { if (alive) setError(e?.message ?? "加载失败"); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [date, win, view]);

  useEffect(() => {
    if (view !== "history") return;
    let alive = true;
    setHistLoading(true);
    getValueAnalysisParlayHistory({ days: histDays, window_days: win })
      .then((d) => { if (alive) setHistory(d); })
      .catch(() => { if (alive) setHistory(null); })
      .finally(() => { if (alive) setHistLoading(false); });
    return () => { alive = false; };
  }, [view, histDays, win]);

  useEffect(() => {
    if (!detailDate) { setDetail(null); return; }
    let alive = true;
    setDetailLoading(true);
    getValueAnalysisParlay({ date: detailDate, window_days: win })
      .then((d) => { if (alive) setDetail(d); })
      .catch(() => { if (alive) setDetail(null); })
      .finally(() => { if (alive) setDetailLoading(false); });
    return () => { alive = false; };
  }, [detailDate, win]);

  const winSelect = (
    <select
      value={win}
      onChange={(e) => setWin(Number(e.target.value))}
      className="border border-border rounded px-2 py-1 text-sm text-ink bg-white"
      title="命中率统计窗口（不含比赛日当天）"
    >
      {WIN_OPTIONS.map((o) => <option key={o.v} value={o.v}>{o.label}</option>)}
    </select>
  );

  return (
    <div className="flex flex-col gap-4">
      <div className="flex gap-1 border-b border-border">
        <button onClick={() => setView("day")}
          className={`px-3 py-1.5 text-sm ${view === "day" ? "text-moss font-semibold border-b-2 border-moss" : "text-ink-muted hover:text-ink"}`}>
          当日方案
        </button>
        <button onClick={() => setView("history")}
          className={`px-3 py-1.5 text-sm ${view === "history" ? "text-moss font-semibold border-b-2 border-moss" : "text-ink-muted hover:text-ink"}`}>
          历史方案
        </button>
      </div>

      {view === "day" && (
        <div className="flex flex-col gap-4">
          <div className="flex items-center gap-3 flex-wrap">
            <input
              type="date"
              value={date}
              onChange={(e) => setDate(e.target.value)}
              className="border border-border rounded px-2 py-1 text-sm text-ink bg-white"
            />
            {winSelect}
            <span className="text-xs text-ink-muted">
              初盘口径 · 规则样本 {data?.model_n ?? "—"} · 命中率窗口 {data?.rules.window_days ? `近${data.rules.window_days}天` : "全部历史"} · 排除高热门(最低赔&lt;{data?.rules.fav_min ?? "1.60"})
              {data ? ` · AI 已诊断 ${data.ai_covered} 场` : ""}
            </span>
          </div>
          {loading && <div className="text-sm text-ink-muted">加载中…</div>}
          {error && <div className="text-sm text-red-500">{error}</div>}
          {data && <DetailBody data={data} />}
        </div>
      )}

      {view === "history" && (
        <div className="flex flex-col gap-3">
          <div className="flex items-center gap-3 flex-wrap">
            <select
              value={histDays}
              onChange={(e) => setHistDays(Number(e.target.value))}
              className="border border-border rounded px-2 py-1 text-sm text-ink bg-white"
            >
              <option value={7}>近7个比赛日</option>
              <option value={14}>近14个比赛日</option>
              <option value={30}>近30个比赛日</option>
            </select>
            {winSelect}
            <span className="text-xs text-ink-muted">共 {history?.count ?? 0} 天 · 点击某日查看候选池详情</span>
          </div>

          {history && (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              {([
                { k: "A", title: "方案A 汇总（单选+双选 · 2注）", s: history.summary.A },
                { k: "B", title: "方案B 汇总（双单选 · 1注）", s: history.summary.B },
                { k: "C", title: "方案C 汇总（高置信单选+双选 · 2注）", s: history.summary.C },
              ] as const).map(({ k, title, s }) => (
                <div key={k} className="bg-white border border-border rounded-xl p-3">
                  <div className="font-heading font-semibold text-ink text-sm mb-1">{title}</div>
                  <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs">
                    <span>出单 <b className="text-ink">{s.days}</b> 天</span>
                    <span>命中 <b className="text-ink">{s.hit}</b> / {s.days}（<b className="text-ink">{fmtPct(s.hit_rate)}</b>）</span>
                    <span>总注数 <b className="text-ink">{s.turnover}</b></span>
                    <span>返奖 <b className="text-emerald-600">{s.payout.toFixed(2)}</b></span>
                    <span>全周期ROI <b className={s.roi >= 1 ? "text-emerald-600" : "text-red-500"}>{s.roi.toFixed(3)}</b></span>
                  </div>
                </div>
              ))}
            </div>
          )}

          {histLoading && <div className="text-sm text-ink-muted">加载中…</div>}
          {history && (
            <div className="bg-white border border-border rounded-xl overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-ink-muted border-b border-border">
                    <th className="text-left py-2 px-2 whitespace-nowrap">日期</th>
                    <th className="text-left py-2 px-2">方案A（单选+双选）</th>
                    <th className="text-left py-2 px-2">方案B（双单选）</th>
                    <th className="text-left py-2 px-2">方案C（AI共识）</th>
                  </tr>
                </thead>
                <tbody>
                  {history.items.map((it) => (
                    <tr key={it.date} onClick={() => setDetailDate(it.date)}
                      className="border-b border-border/60 cursor-pointer hover:bg-moss/5 align-top">
                      <td className="py-2 px-2 whitespace-nowrap font-medium text-ink">{it.date}</td>
                      <td className="py-2 px-2">
                        {it.A ? (
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            <span className="text-moss">{it.A.single.option}@{fmtOdds(it.A.single.odds)}</span>
                            <span className="text-ink-muted">+</span>
                            <span>{it.A.double.rule}（双选@{fmtOdds(it.A.double.min_odds)}）</span>
                            <span>串 {fmtOdds(it.A.parlay_odds)}</span>
                            {HIT_BADGE(it.A.hit)}
                            {it.A.payout > 0 && <span className="text-emerald-600">返{it.A.payout.toFixed(2)}</span>}
                          </div>
                        ) : <span className="text-ink-muted">无</span>}
                      </td>
                      <td className="py-2 px-2">
                        {it.B ? (
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            <span className="text-moss">{it.B.leg1.option}@{fmtOdds(it.B.leg1.odds)}</span>
                            <span className="text-ink-muted">+</span>
                            <span className="text-moss">{it.B.leg2.option}@{fmtOdds(it.B.leg2.odds)}</span>
                            <span>串 {fmtOdds(it.B.parlay_odds)}</span>
                            {HIT_BADGE(it.B.hit)}
                            {it.B.payout > 0 && <span className="text-emerald-600">返{it.B.payout.toFixed(2)}</span>}
                          </div>
                        ) : <span className="text-ink-muted">无</span>}
                      </td>
                      <td className="py-2 px-2">
                        {it.C ? (
                          <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            {it.C.scenario && (
                              <span className="px-1 py-0.5 rounded bg-slate-100 text-slate-600 text-[10px]">{it.C.scenario}</span>
                            )}
                            <span className="text-indigo-600">{it.C.single.option}@{fmtOdds(it.C.single.odds)}</span>
                            <span className="text-ink-muted">+</span>
                            <span>{it.C.double.rule}（双选@{fmtOdds(it.C.double.min_odds)}）</span>
                            <span>串 {fmtOdds(it.C.parlay_odds)}</span>
                            {HIT_BADGE(it.C.hit)}
                            {it.C.payout > 0 && <span className="text-emerald-600">返{it.C.payout.toFixed(2)}</span>}
                          </div>
                        ) : <span className="text-ink-muted">无</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {detailDate && (
        <div className="fixed inset-0 z-50 bg-black/40 flex items-start justify-center overflow-y-auto p-4"
          onClick={() => setDetailDate(null)}>
          <div className="bg-gray-50 rounded-xl w-full max-w-6xl p-4 my-6" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between mb-3">
              <div className="font-heading font-semibold text-ink">串关详情 · {detailDate}</div>
              <button onClick={() => setDetailDate(null)} className="text-ink-muted hover:text-ink text-sm">关闭 ✕</button>
            </div>
            {detailLoading && <div className="text-sm text-ink-muted">加载中…</div>}
            {!detailLoading && detail && <DetailBody data={detail} />}
            {!detailLoading && !detail && <div className="text-sm text-red-500">加载失败</div>}
          </div>
        </div>
      )}
    </div>
  );
}
