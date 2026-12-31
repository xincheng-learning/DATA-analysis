# 分析师工作流逐轮评测

A07 的第二轮从 2 月改成 1 月。即使第三轮算对了 1 月扣退款后的金额，第二轮展示的旧图仍会误导当时的会议。这套评测逐轮核对实际交付，保留替换、回归与修复的时间点。[本次运行记录](workflow_lifecycle_run.md)包含正常回放和只替换第二轮图表的对照。

## 运行

在仓库根目录激活已安装 `backend/requirements.txt` 的虚拟环境。可用 Python 3.11 或 3.12，无需启动前端、外部数据库或配置模型密钥。首次运行本地会话需要 `tiktoken` 的 `cl100k_base` 词表，断网环境请预先缓存，可通过 `TIKTOKEN_CACHE_DIR` 指向已校验的缓存目录。

```sh
python -X utf8 scripts/build_analyst_workflow_gold.py --check
python -X utf8 scripts/run_analyst_workflow_eval.py --check --name check-inputs
python -X utf8 scripts/score_analyst_workflow.py --replay review-01 --require-pass
python -X utf8 -m pytest -q backend/tests/test_workflow_lifecycle.py
```

- `--replay review-01` 通过同一记录器调用真实 ASGI 上传、`/ask`、会话历史和导出接口。使用脚本指定路由、指标请求、图表选择和报告措辞，应用负责用户原话校验、定义绑定、计划编译、DuckDB 执行、出图和持久化。脚本不提供结果行或 SQL。模型栏位记录的是受控调用，外部请求为 0。
- 每次使用新名字。打开 `evals/runs/analyst-workflow-v1/review-01/report/lifecycle.md`，同目录的 `lifecycle.json` 保留每项检查、版本、结果 ID、依据签名与查询指纹。`configuration.json` 中的 `sources` 记录应用与记录器的源码哈希，评分报告用 `scoring_sources` 单独标识评分代码。原始记录与本地库位于报告上级目录，均由 Git 忽略。不要提交运行目录、模型配置、密钥或客户数据。
- `--cases A07` 可单独选题。`--require-pass` 要求所选任务每个有效检查每轮均通过，未覆盖任务、未确认和未执行均返回 1。输入无效返回 2。默认只生成诊断报告。
- 已有运行用下列命令只读复评。省略 `--output` 时只打印报告。输出目录必须是新目录。评分不发起模型调用，也不执行记录中的 SQL。

```sh
python -X utf8 scripts/score_analyst_workflow.py --run evals/runs/analyst-workflow-v1/review-01 --cases A07 --output output/review-01-a07
```

原有 `scripts/run_analyst_workflow_eval.py` 仍负责真实提供商运行，要求显式 `--live`、已保存的模型配置和独立的费用授权。其 `--check` 只检查公开题面。旧记录缺少本次新增的版本或执行证据时不能获全分。未接入逐轮规则的任务保留为 `unscored`，不能据这两个场景推断其余六题或外部业务的通过率。

## 每轮怎样核对

[冻结题面与答案](analyst_workflow_gold_v1/README.md)仍是唯一数值标准。运行入口先复核清单、实际 CSV、独立算术和 DuckDB 参考 SQL。Windows 生成的材料与 Python 源码有不同的换行约定，`.gitattributes` 在新检出时还原原始字节。已有工作目录若仍保留旧换行，可用 `git worktree add --detach ../workflow-check HEAD` 在干净目录核验，保留本地改动。

| 任务 | 当轮引入或替换 | 继续核验 |
| --- | --- | --- |
| A07 T1 | 2 月、商品销售额、分地区表和比较图 | 已确认订单范围、明细公式、数据与证据版本 |
| A07 T2 | 2 月替换为 1 月，表格标准换成 `jan_regions` | 仍按地区算原商品销售额并更新图，旧结果标明历史条件 |
| A07 T3 | 展示指标改为扣已结退款后的金额，按 `jan_region_finance` 核对商品、退款和差额 | 仍看 1 月，原商品公式与地区不变，图应展示退款后金额 |
| A05 T1 | 2 月商品、已结退款、退款后金额与净利润可算性 | 按原订单期归属，核对已确认定义及成本缺口 |
| A05 T2 | 总计换成地区明细，继续可算部分 | 2 月和三项金额定义不变，不等待成本资料 |

[评分器](analyst_workflow_scoring.py)从独立的 `SCHEDULES` 读入新增和替换事件，再对照原始 `expected_fact_ids`。同一个指标请求可有不同列别名，按实际绑定的主体、关联键、明细乘积、状态筛选和派生公式映射。按完整行和重复次数与教师比较，不按列位置、总和、SQL 文本或模型自评分判断。核验还包括以下内容。

- 在同一会话逐轮匹配脚本原话、实际回复、上传文件 SHA-256、工作区版本、表版本、定义登记记录与编译计划。追问不能更改已冻结的定义。
- 对照实际查询调用与应用执行轨迹、结果 ID、报告表格、证据卡片引用、完整 CSV 下载和历史快照。历史消息 ID 必须按原顺序保留，旧结果保留原条件与证据签名。未结束的记录不能认证全程通过。图按地区和数值逐点核对，同时检查保存的图与回复一致。
- 报告中的重复调用按同一数据版本、同一 SQL 指纹统计，只去除首尾空白和末尾分号。记录 `SessionDataset.execute` 成功调用的节点与轮次，包含准备阶段。该计数不覆盖直接使用底层连接的查询，也不判断重复是否必要。应用重试、失败节点、跨轮修复单独记录。
- 当前逐轮自动核验覆盖 A05、A07 的单结果固定契约和单序列地区图。A08 有单独的线上数据及导出测试，不计入逐轮分数。复杂工作流、多个候选结果、未映射图型和合法澄清留待复核。文字是否误称净利润、浏览器可读性和业务判断仍按[原验收规则](analyst_workflow_gold_v1/验收规则.md)人工检查。`business_success` 保持 `null`。

## 分数如何阅读

借鉴 [RealCodeBench 第 3.3–3.4 节](https://arxiv.org/html/2612.46964v1#S3.SS4)的逐轮有效需求和最后适用检查思路，[本项目独立实现](workflow_lifecycle.py)采用等权检查。这里用固定脚本、结构化证据和冻结教师，结果不能与论文榜单比较。

- 每轮只检查已披露且尚有效的要求。`superseded` 记录原要求和替代项。变更后的新要求使用新 ID，旧要求不再打分，原来的成绩保留。
- 同一有效 ID 从 `pass` 到 `fail` 记回归，从 `fail` 到 `pass` 记修复。首次即失败后再通过也属于修复。`pending`、`unavailable`、`not_run` 分别表示证据待核、执行不可用、未执行，均无通过信用，也不会伪造回归或修复。
- 每轮分数为通过项占有效项的百分比。`last_turn_success` 只看末轮。`final_success` 要求每一项在最后适用时通过，含后来已替换的旧项。`lifecycle_success` 要求所有轮次的所有适用项都通过。
- 每项最后适用时通过得 F = 100，否则为 0。生命周期分为 F / (1 + m)，m 是该项此前未获通过的轮次数，包含未核验的轮次。先在任务内对各项取均值，再对任务等权平均。任何单项失败都不能被均分抵消。
- `retention` 以首次通过后还有可判定检查的要求为分母，每项只记一次回归。`recovery` 是曾回归要求中最后适用时又通过的比例。分母为零记 `null`。
