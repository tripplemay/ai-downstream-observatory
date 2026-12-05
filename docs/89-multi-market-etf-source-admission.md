# 三地六只候选 ETF 来源归一化与研究准入验证

核对日期：2026-12-05。本文记录 `CN` / `HK` / `US` 六只候选 ETF 的一手来源核对、交易与交收日历确定性构建、企业行动草稿归一化，以及在本地隔离私有工作区完成的 `research-plan-v3` 端到端准入与双运行时重放验证。本文不构成生产切换、模型采纳、实盘建议或外部 AI 原始行情授权；公开候选清单 [`config/etf-source-candidates.json`](../config/etf-source-candidates.json) 保持 `strategy_input_eligible=false` 与 `live_advice_eligible=false` 不变。

## 1. 港股 `2800.HK` 与港交所/香港结算规则补齐

在既有内地三只 ETF（`510300.SH`、`511010.SH`、`518880.SH`）及美股两只 ETF（`VT.US`、`BND.US`）原件核对基础上，本轮补齐盈富基金（`2800.HK`）与港股交易/交收日历的一手依据：

1. **挂牌身份、柜台隔离与费率口径**：视觉核对盈富基金销售文件及产品资料概要（2026-04-17 版），确认港交所港元柜台代码 `2800`（明确排除人民币柜台 `82800`）、每手买卖单位 `500` 个基金单位、1999-11-12 港交所上市、被动实物复制且非杠杆/非反向、全年经常性开支比率 `0.060%`（基于截至 2025-12-31 年度开支测算，已内含于净值/市价，回测不重复扣减）。同时通过固定 `longport==4.3.7` UTC 隔离子进程执行只读 `static_info` 核对（零行情请求），确认全部六只标的的代码、币种与每手单位一致。
2. **半年度派息与零拆分份额连续性**：将 `trahk_dividends.py` 解析出的 `2021-10-13..2026-10-09` 区间 10 次半年度港元现金分红（`2021H2` `0.54` 至 `2026H1` `0.19` 港元/单位），逐笔对照 2021、2023、2025 年报及 2026 中报财务报表附注分红表，金额与派息日完全一致；同时核对各期附注 5 已发行基金单位变动表，期初/申购/赎回/期末份额呈连续 `...,992,500` 单位滚存，区间内无任何份额拆分或合并。香港层面基金分红预扣税按招募说明书税务章节声明设为零假设，不代表投资者个人税务居民身份、非 CCASS 登记持有人过户处收费或券商代收分红费用的认证。
3. **SEHK 交易时段与 HKSCC CCASS `T+2` 交收日历**：
   - 正常全日市 `16:00 Asia/Hong_Kong` 收盘，除夕/平安夜/新年前夕计划半日市 `12:00 Asia/Hong_Kong` 收盘；收盘价重建可用时点保守设为次日香港零点（`16:00:00.000Z`）。
   - 2024-09-23 恶劣天气不停市（SWT）生效前的台风/黑色暴雨停市按港交所历史公告逐日建模：`2021-10-13`（圆规）、`2023-07-17`（泰利）、`2023-09-01`（苏拉）、`2023-09-08`（黑雨/极端情况）、`2024-09-06`（摩羯）为全日取消交易；`2022-11-02`（尼格）上午正常开市并于 `13:55` 停市，按 `13:55` 提前收盘建模。2024-09-23 起恶劣天气不再导致停市或延迟交收，构建器拒绝该日之后的天气停市输入。
   - 依据香港结算 CCASS 规则（2027-01-29 改革生效前），计划半日市假期前夕属于**非交收日（Non-Settlement Day）**；`T+2` 交收日递推严格跳过周末、香港公众假期、2027-01-29 前的计划半日市及 SWT 前恶劣天气停市日。近期 365 天只读 SDK 日历核对（245 个交易日及 3 个半日市）与五年 59 个日线分片（1,226 个交易日）均与该日历逐日吻合。

## 2. 确定性来源归一化模块与规划复验复用

新增纯函数模块 [`worker/investor/source_normalization.py`](../worker/investor/source_normalization.py) 与单测 [`tests/investor/test_source_normalization.py`](../tests/investor/test_source_normalization.py)：

- **三地日历构建**：`build_cn_calendar_facts`、`build_hk_calendar_facts`、`build_us_calendar_facts` 统一输出并通过 `validate_facts("calendar", ...)` 校验，且与既有内地（1,823 自然日 / 1,210 交易日）及美股已审阅日历逐字节哈希一致；内地日历在不改历史前缀的前提下支持通过 `calendar_continuation` 延伸至 `2026-12-30`（全部落于 2026 年度上交所休市通知覆盖范围内，不外推未发布的 2027 年通知）。
- **发行人分红草稿构建**：`build_trahk_action_draft` 与 `build_vanguard_action_draft` 全程使用精确 `Decimal` 字符串运算（零二进制浮点数），显式要求税率/预扣假设并检验除权日位于开市日，输出标记 `owner_reviewed=False`、`research_admitted=False`、`live_advice_eligible=False`。
- **跨市场暗窗安全决策时点**：`build_cross_market_decision_times` 默认在 `CN`、`HK`、`US` 全部完成区间内首个可用收盘（`2021-10-15`，因 `2021-10-13..14` 港股台风及重阳节休市）后按 `23:05:00.000Z` 生成日度决策时点，逐点校验不落入任何市场的 `[close_at, available_at)` 未观测暗窗，并精确统计 ECB `HKD`/`USD` 参考汇率在全部决策点的最大观测账龄以约束 `max_fx_age_seconds`。
- **采集规划纯事实校验作用域复用**：[`worker/investor/history_collection.py`](../worker/investor/history_collection.py) 的 `plan_history` 现与 `build_dataset` 一致启用事务内 `_fact_validation_scope(reuse=True)`，仅在单次只读规划内按精确 JSON 字节摘要复用纯结构/语义校验，每次仍完整执行所有者、审计链、有效期、最新版次、收据哈希与原生 SDK 载荷字节重放；`collect_prices` 写入提交前后的实时绑定仍保持独立无缓存校验。

## 3. 本地隔离 `research-plan-v3` 准入与双运行时验证边界

在仓库外凭据与 gitignore 隔离目录支撑的本地私有 SQLite 库（迁移版本 `0073`）中执行完整闭环，未触碰远端生产库、个人真实风险档案或任何真实账本表：

1. **审阅与分片续采**：预冻结三组覆盖全部六只 ETF（成长/防守/分散）的低频年度再平衡候选与同成本基准后，原子入库并批准 18 项来源审阅（`1` 项使用范围、`3` 地日历含 `CN` 日历延续、`6` 项挂牌身份、`6` 项完整分红/拆分覆盖、`2` 项 ECB `HKD`/`USD` 参考汇率），通过官方 `longport==4.3.7` 隔离子进程完成全部 `354` 个日线分片采集与落盘重放（`351` 个 `v1` 投影分片与 `3` 个保留同日完全重复记录证据的 `v2` 投影分片，共 `7,362` 条唯一不复权日收盘价）。
2. **跨语言零信任重放与门禁结论**：准入前由 Python `build_dataset` 与 TypeScript `readInvestorDataSnapshot` 独立重建 `research-dataset-v2` 快照，校验 `dataset_hash`、`catalog_hash`、`6` 只资产、`3,689` 个交易日、`7,362` 条收盘观测、`2,564` 条汇率观测（合计 `9,926` 条观测）及 `102` 条企业行动完全一致；准入后经 Python `core` worker 完成 `research-plan-v3` 计算（`status=calculated`），3 组训练集试验因 `BND.US` 月度除息触发 `v3` 挂单作废零缺口门禁而如实给出 `insufficient_evidence`（`NO_CANDIDATE_WITHIN_CONFIRMED_RISK_BUDGET`），未开启或消耗验证集与保留集预算，亦未事后回调参数。TypeScript `getInvestorState` 零信任只读重放完整通过，十张真实金融账本表全程零写入。
