# CLI 参考

所有命令均以 `python -m assay.cli <subcommand>` 运行（在执行 `pip install -e .` 之后也可用
`assay <subcommand>` —— 控制台脚本为 `assay` 和 `assay-data`）。命令从环境 / `.env`
解析配置；只有触及数据的命令才需要 MASSIVE 凭证。

## 数据流水线

| 命令 | 用途 |
|---|---|
| `discover` | 列出 MASSIVE 平面文件（flat-file）前缀（连通性健全性检查） |
| `prepare-nasdaq100 --start S --end E` | 完整准备：股票池 → 公司行为 → 价格。标志：`--skip-universe/-corp-actions/-prices` |
| `universe --index NASDAQ100 --start S --end E` | 构建 `universe_snapshots` |
| `corp-actions --start S --end E [--symbols A,B]` | 获取拆股与分红 |
| `prices --start S --end E [--symbols A,B]` | 下载并归一化日聚合数据 |
| `status` | 显示已导入的行数、日期范围、分区 |
| `verify --start S --end E [--adj split]` | 读取一个 PIT 面板并打印摘要 |

## 因子引擎

| 命令 | 用途 |
|---|---|
| `parse '<expr>'` | 解析一个因子表达式 → 方言、AST、字段、算子（无需数据） |
| `eval '<expr>' --start S --end E [--as-of D] [--adj split] [--index NASDAQ100]` | 在 PIT 面板上评估因子矩阵；打印覆盖率 + 头部/尾部名称 |

## 回测与库（由 SDK 支撑）

| 命令 | 用途 |
|---|---|
| `run '<expr>' --start S --end E [...]` | 完整的打分 `FactorReport` 摘要（rank_ic、rank_icir、衰减、failure_mode、suggestion） |
| `batch <file|exprs...> --start S --end E [--output results.parquet]` | 批量评估（文件中每行一个表达式；`#` 注释被跳过），按 rank_icir 排序 |
| `report <factor_id>` | 漂亮地打印库中保存的一个因子 |
| `library list/get/delete/prune [...]` | 管理因子库（例如 `library list --sort rank_icir --limit 20`） |
| `portfolio '<expr>' --start S --end E [--rebalance monthly] [--weight-method signal_prop] [--market US] [--long-short] [--output pf.json]` | 运行一次组合回测；打印总/年化收益、夏普、最大回撤、换手率、成本拖累 |

## 日内回放

`assay intraday` 在一个美股常规交易时段内比较同一标的的多条仓位表达式。结果乘以 `--max-shares`，并限制在正负该股数以内。`1`、`-1`、`0` 可作为固定多头、空头和空仓基线。每个时段从空仓开始，窗口也从时段内重新计算。

```bash
assay intraday --mode minute --date 2026-05-20 --symbol QQQ \
  --max-shares 10 --cost-bps 1 --drawdown-limit-bps 50 \
  'sign(ts_ema(close,5)-ts_ema(close,20))' 1 0

assay intraday --mode book --date 2026-05-20 --symbol QQQ \
  --book qqq-quotes.parquet --latency-ms 100 --cost-bps 1 \
  'where(book_spread_bps(bid_price,ask_price)<2,sign(ts_mean(book_ofi(bid_price,ask_price,bid_size,ask_size),5)),0)' 0
```

| 模式 | 输入与成交 |
| --- | --- |
| `minute` | 从 `MASSIVE_DATA_DIR` 的本地分钟镜像读取。K 线在收盘时可用，订单按下一根开盘价模拟成交。可用 `--book` 按收盘时点向后匹配盘口，`--quote-age-ms` 默认为 2000。 |
| `book` | 每个盘口快照在可用时间进入表达式。订单在满足延迟条件的下一条快照尝试成交，买入用卖一，卖出用买一，成交量受对应档位展示数量限制。普通订单剩余部分取消。 |

盘口 Parquet 需要 `ts`、`bid_price`、`ask_price`、`bid_size`、`ask_size`，可附 `symbol` 供筛选。`ts` 是可用时间，以带时区的时间戳或 UTC Unix 纳秒提供。同一标的同一时间只接受一个完整快照。可附从第 2 档起连续的 `bid_size_2`、`ask_size_2` 等列，表达式通过 `bid_depth_2`、`ask_depth_2` 等字段读取累计深度。价差单位为 bp，OFI 依相邻有效观测计算，单位为股。盘口模式的滚动窗口按快照计数，分钟模式按分钟计数。

安装 `assay[intraday]` 后，`--book` 也接受单标的 Databento BBO-1s 或 CBBO-1s DBN 文件。使用 `ts_recv` 作为秒级快照可用时间，盘口质量异常的快照记为缺测，含不可靠接收时间的文件会报错。快照可能复用上一秒的盘口，成交是基于观察价和展示量的代理。[Databento BBO 数据定义](https://databento.com/docs/schemas/bbo) · [质量标记](https://databento.com/docs/conventions/common-fields-enums-types#flags)

报告含净收益、最大回撤、费用、成交股数和时间，以及收盘剩余股数。`--flatten-seconds` 默认在交易所收盘前 60 秒开始平仓，支持半日市。`--trace` 输出逐行信号、仓位和净值，时间戳使用 Unix 纳秒。Python 可通过 `assay.data.intraday` 的 `minute_session` 或 `book_session` 构造面板，再用 `assay.intraday.replay_intraday` 批量回放。

### 逐委托数据回放

`--mode mbo` 读取本地 XNAS.ITCH 单标的单日 DBN。运行需安装 `assay[intraday]`，并在路径中提供 C++17 编译器 `c++`。可选的 `--book` 接受同场所同标的 BBO-1s DBN，用于逐秒核对买卖一价格和数量。JSON 报告记录输入哈希、有效覆盖、完全匹配数和差异类别。

```bash
assay intraday --mode mbo --date 2026-05-20 --symbol QQQ \
  --mbo qqq-mbo.dbn.zst --book qqq-xnas-bbo-1s.dbn.zst \
  --grid-ms 1000 --window-ms 5000 --depth 5 --initial-cash 10000 \
  --max-shares 10 --cost-bps 1 --latency-ms 100 --receipt-latency-ms 100 \
  --features-output qqq-features.parquet --trades-output qqq-trades.parquet \
  --labels-output qqq-labels.parquet \
  'sign(book_ofi_window)' 'sign(trade_imbalance_window)' \
  'book_imbalance(bid_depth_5,ask_depth_5)' 0
```

`book_ofi_window` 按原始簿更新累加 OFI，`trade_imbalance_window` 按逐笔成交统计已知主动方，`trade_direction_coverage` 报告已知方向的成交量占比。三者使用 `--window-ms` 配置的墙钟窗口。`quote_updates_per_sec` 统计盘口变化频率。`bid_price_2`、`bid_size_2`、`bid_orders_2` 和对应卖盘字段读取逐档状态。`book_valid` 表示当前参考盘口满足数据与陈旧度条件。标签另存，表达式的输入字段中没有未来收益。

`bid_add_shares_window`、`ask_add_shares_window` 统计触及或改善买一、卖一的新增展示股数。`bid_cancel_shares_window`、`ask_cancel_shares_window` 统计订单移除前处于买一或卖一的撤单股数，剔除与成交消息配对的减量。字段按同一墙钟窗口汇总。`book_passive_flow(bid_add, ask_add, bid_cancel, ask_cancel)` 以买方新增和卖方撤单为正，按四项总股数归一化。窗口健康但无事件时返回 0，缺测窗口在表达式中保留为缺测。

研究决策使用固定时间网格，最细为 100 毫秒。信号只读取 `--feed-latency-ms` 后已可用的盘口和成交数据。订单在 `--latency-ms` 指定的到达时点按采集时钟上的最近有效簿扫档，手续费按成交额收取。同一档位存续期间，历史展示量扣除模拟已成交量。新挂单仅按新增展示量计入，档位完全消失后重新出现才重置扣减。策略到 `--receipt-latency-ms` 指定的回报时点才看到成交。名义仓位限制 `--max-notional` 默认等于初始资金。新开多仓的成交还受含费用的可用现金限制。

当前执行模型使用单场所展示簿、交易日历和采集时钟代理。报告给出逐单到达、回报、成交、费用和尾盘残仓。Python 入口是 `assay.intraday_mbo.prepare_mbo_session` 和 `replay_mbo_session`。[Databento XNAS.ITCH 规范](https://databento.com/docs/datasets/xnas-itch)

### 被动挂单和停复牌

```bash
assay intraday --mode mbo --execution passive --date 2026-05-20 --symbol QQQ \
  --mbo qqq-mbo.dbn.zst --book qqq-xnas-bbo-1s.dbn.zst \
  --status qqq-status.parquet --max-shares 10 --cost-bps 1 \
  --latency-ms 20 --receipt-latency-ms 25 \
  --maker-ttl-ms 2000 --cancel-latency-ms 100 \
  'sign(book_ofi_window)' 0
```

每条策略同时最多有一笔被动委托。模拟委托在到达时以自己一侧的目标价格排到已有展示单之后，价格已经能立即成交时拒绝挂单。前排撤单或成交只减少排队数量。前排归零后，历史同价后排订单的有效成交才提供模拟成交量，成交股数最多为该事件提供的数量。历史带标识的订单位置和已观察到的成交构成估算依据，隐藏单、跨价成交机会和策略对历史价格路径的影响超出这个模型。[Nasdaq 价格、展示、时间优先规则](https://listingcenter.nasdaq.com/rulebook/nasdaq/rules/nasdaq-equity-4) · [XNAS.ITCH MBO 数据定义](https://databento.com/docs/datasets/xnas-itch)

挂单到期或策略目标改变会发撤单。已发撤单在生效前仍可能部分或全部成交。撤单到达和已在途的撤单回报带各自的时间点，策略等到收到终态回报后才可发新单。尾盘或回撤风控先撤被动单，再用已实现的主动扫档模型尝试退出。两种成交使用同一个 `--cost-bps` 假设。报告记录初始排队量、前排撤单和成交数量、部分成交、撤单竞争、成交回报与剩余仓位。

`--status` 接收同场所同标的 Databento status DBN，或含 `ts`、`state` 的 Parquet。时间戳是带时区时间或 UTC Unix 纳秒，状态取 `trading`、`halted`、`quote_only`、`closed`、`unknown`。Parquet 可附 `symbol`、`venue`、`instrument_id` 和单一 `provenance`。提供状态文件后，只使用该纽约交易日内的记录。首条状态前视为未知，停牌、仅报价等状态阻止主动和被动成交。模拟规则在非交易状态撤去未成交挂单，复牌后从当前盘口重新排队。因子面板的 `trading_state` 编码依次为 0 未知、1 交易、2 停牌、3 仅报价、4 已收盘。省略状态文件时，报告标记日历假设。[Databento 状态数据定义](https://databento.com/docs/schemas/status)

Python 可以把 `status_path` 交给 `assay.intraday_mbo.prepare_mbo_session`，再调用 `assay.intraday_passive.replay_passive_session`。

## QQQ 和 SPY 多日研究

`assay pair-research` 使用同场所 XNAS.ITCH 的 QQQ/SPY 日级档案。输入 manifest 包含 `venue` 和 `sessions`，每个交易日提供 `day`、`QQQ` 和 `SPY`，每只标的填写 `mbo`、`bbo-1s` 和可选 `status` 路径。相对路径以 manifest 所在目录为准。

```bash
assay pair-research --manifest xnas-paired-sessions.json --plan request.json --output pair-run
```

`request.json` 示例

```json
{
  "dates": {
    "development": ["2025-11-26", "2025-11-28"],
    "validation": ["2026-03-09", "2026-03-10"],
    "holdout": ["2026-06-04", "2026-06-05"]
  },
  "mode": "active",
  "execution": {"max_shares": 10, "cost_bps": 1, "latency_ms": 20},
  "market": {"grid_ms": 1000, "window_ms": 5000, "horizon_ms": 5000, "feed_latency_ms": 5},
  "candidates": [
    {"id": "own", "expression": "sign(book_ofi_window)"},
    {"id": "peer", "expression": "sign(peer_book_ofi_window)", "baseline": "own"}
  ]
}
```

表达式的无前缀字段来自成交目标，`peer_` 前缀字段来自同一决策时点已可用的另一只 ETF。所有批次以相同的决策网格、两只 ETF 的盘口有效性和收盘截止时间确定可交易时点。每个候选独立管理现金和仓位，信号缺测只影响该候选。有限的未来标签只用于预测评估。逐日记录时点哈希和样本覆盖，Rank IC 差值只比较实际预测时点相同的日子。回报按日等权，残仓或无信号按候选单独处理。默认要求有效联合 BBO 参考行覆盖至少 98% 的常规时段秒数，并且联合行中至少 99.5% 的买卖一价格和数量完全一致。可在计划设置 `min_joint_fraction` 和 `min_exact_fraction`。

日期必须依次递增且互斥。开发、验证与留出阶段评估预先给定的固定表达式。验证阶段在同一组行情合格日期上按日均净收益选出每只标的的候选并保存 `validation_selection.json`，两只 ETF 都有候选后才开始留出回放。`summary.json` 给出逐日配对增量与验证选定候选的留出指标。候选的残仓或无信号会保留在逐日报告，其他候选仍按自己的有效回放日期汇总。MCP 若按 Rank IC 锁定，候选须覆盖完整预测样本。

`mode` 也接受 `passive`，用 `maker` 设置 `ttl_ms` 和 `cancel_latency_ms`。输出目录保存冻结配置、程序指纹及 `days/` 下的逐日结果。开始时记录三个阶段全部文件的本地身份。以相同计划重新运行会核验文件身份和程序版本并续跑。

外部 Agent 可通过 `python -m assay.mcp.intraday --manifest inputs.json --protocol protocol.json --output study` 在本地发现字段并检查表达式。`assay_intraday_evaluate` 仅跑开发集，允许反复提交候选。同一研究中的基线使用固定的行情时点和标签，其他候选的缺测或残仓只影响自身。`assay_intraday_validate_batch` 将一个已完成的开发批次送入验证并关闭开发；`assay_intraday_lock` 冻结验证选出的候选及其直接对照；`assay_intraday_reveal` 发布这批锁定表达式的留出结果，重试返回同一份结果。`assay_intraday_details` 可分页读取已发布阶段的信号、订单、逐笔成交和成本，留出明细在发布前不可通过 MCP 查询。`&&`、`||` 和 `!(...)` 可用于逻辑条件。仓库里的 `examples/intraday_agent_walkthrough.py` 提供一轮完整的 QQQ/SPY 研究示例。

## Agent 驱动的日内执行

Agent 提交 QQQ、SPY 的目标净持仓，Assay 根据账户持仓、未结订单、行情和风控计算下单量。目标持仓以有符号股数表示，`0` 表示平仓。每只 ETF 同时管理一笔未结单。切换策略时递增 `revision`，原有目标撤销，已成交持仓和未结成交回报继续计入同一账户。

```bash
assay intraday-execute --settings execution.json --journal execution.sqlite < events.jsonl
```

`execution.json` 可从 `{"day":"2026-05-20","mode":"paper"}` 开始。交易日、收盘和提前收盘按纽约常规交易时段计算。配置可设置持仓、总敞口和下单速率上限，报价时效、回撤停单阈值及收盘平仓时间。模拟费率 `fee_ppm` 为成交额的百万分比。若有跨日净持仓，可在下一交易日的配置中以 `opening_positions`、`opening_marks_nanos` 和 `initial_cash_nanos` 导入已核对的余额。

每行一个事件，包含唯一 `id`、`kind` 和单调的 UTC Unix 纳秒 `receive_ns`。价格及现金字段以十亿分之一美元计，`1000000000` 代表 1 美元。以下事件先建立交易状态和报价，再提交 IOC 目标。

```jsonl
{"id":"r1","kind":"activate","receive_ns":1779283800000000000,"strategy":"qqq-spy-agent","revision":1}
{"id":"p1","kind":"phase","receive_ns":1779283800000000000,"symbol":"QQQ","phase":"trading"}
{"id":"q1","kind":"quote","receive_ns":1779283800000000000,"symbol":"QQQ","bid_nanos":700000000000,"ask_nanos":700010000000,"bid_shares":100,"ask_shares":100,"sequence":1}
{"id":"t1","kind":"target","receive_ns":1779283800000000001,"symbol":"QQQ","revision":1,"shares":5,"style":"ioc","valid_until_ns":1779283801000000000}
{"id":"k1","kind":"tick","receive_ns":1779283800030000000}
```

`target` 支持 `ioc`、`post_only` 和可选的 `limit_nanos`、`valid_until_ns`。`cancel_target` 撤销某标的的目标及对应挂单，保留已成交持仓。行情适配器可提交 `phase`、`feed_gap`，及带 `price_nanos`、`shares`、`aggressor` 的 `trade`。复牌和行情缺口恢复均需新报价。调用方应持续注入 `tick`，使行情稀疏时仍能触发时效检查和收盘处理。`kill` 带 `reason`，锁定新单并尝试撤掉未结订单。收盘平仓受行情、订单状态和风险开关约束，剩余仓位保留在日终状态中。

`paper` 用顶层报价和有方向的同价成交估算 IOC、部分成交和被动队列，支持 `--batch-size` 加速离线回放。逐订单队列可用本页的 MBO 回放单独验证。`bridge` 接收外部行情与券商适配器的标准化事件，以单事件事务持久化状态，`poll` 返回带稳定订单 ID 的 `submit`、`cancel`。适配器在 `send_before_ns` 前递交新单，未递交而过期时回报零成交拒单。部署方负责事件源鉴权、账户和券商路由，以及适配器的时钟、交付确认与压测。

券商适配器以 `gateway` 连通事件的 `id` 作为本次连接的 `gateway_id`，补齐回报后，再发送包含 `gateway_id`、`positions`、`cash_nanos`、`open_orders` 的权威 `reconcile`。`fill` 携带 `order_id`、`execution_id`、`shares`、`price_nanos`、`fee_nanos`，也可带 `venue_ns`。`order_status` 携带 `order_id`、`status`，在终态附 `cumulative_filled`。`open_orders` 将客户端订单 ID 映射到未成交股数。将丢失的提交列入 `not_accepted` 前，适配器须先停止旧连接的重试、确认在途发送已结束、补齐历史，再向券商核实该 ID 从未受理。恢复时已确认仍挂在券商的待撤订单可按同一命令 ID 重发。相同事件 ID 的重放返回原响应快照，`replayed` 为真且 `commands` 为空。适配器应用稳定命令 ID 和券商查询防止重复委托。

## 服务器

| 命令 | 用途 |
|---|---|
| `serve-api [--host 0.0.0.0] [--port 8000]` | 运行 FastAPI REST API + WebUI（uvicorn） |
| `serve-mcp [--transport stdio|http|sse] [--port 8001]` | 为 LLM 智能体运行 MCP 服务器 |

## 示例

```bash
# prepare + inspect
python -m assay.cli prepare-nasdaq100 --start 2025-01-01 --end 2026-06-09
python -m assay.cli status

# evaluate
python -m assay.cli parse 'cs_rank(ts_corr(close, volume, 20))'
python -m assay.cli run   'cs_rank(ts_corr(close, volume, 20))' --start 2025-01-02 --end 2026-06-09

# batch from a file
printf 'ts_returns(close, 20)\nts_corr(close, volume, 20)\n' > factors.txt
python -m assay.cli batch factors.txt --start 2025-01-02 --end 2026-06-09 --output out.parquet

# portfolio
python -m assay.cli portfolio 'cs_rank(ts_returns(close, 20))' \
    --start 2025-01-02 --end 2026-06-09 --rebalance monthly --weight-method signal_prop

# serve
python -m assay.cli serve-api --port 8000        # http://localhost:8000
```

在任意子命令前加上 `-v` 可开启调试日志。
