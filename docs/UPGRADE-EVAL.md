# 平台化改造记录：第三步「评测 runner（统一评测入口）」

> 承接 `docs/UPGRADE-BLACKBOARD.md`。同样四问：为什么、怎么做、取舍、提升了什么。

## 1. 为什么做这一步

前两步立起了「运行可追踪」「协作可审计」，但工程上还缺一条**回归线**：改提示词、改成稿流程、换模型之后，没有东西客观回答「这次是变好了还是变坏了」。

现状：
- `evals/compose_eval.py`（成稿质量 12 条）与 `evals/rag_eval.py`（检索 24 条）各自有 `main()`，入口分散；
- 跑一次评测要记住两条命令、各自的参数（`--mode`、`--scope`、`--fail-under`）和报告格式；
- CI 只跑 `pytest`，评测没有挂上去；没有历史报告可对比。

mind-py 把评测做成 `rag_eval / answer_eval / agent_eval / risk_eval` 四个 runner。我们当前只有两条线，先做一个**统一入口**，把编排/汇总/报告收口，评测逻辑本身仍留在各套件里。

## 2. 怎么做

### 2.1 新增 `campus-kb/evals/runner.py`

- 统一入口 `python -m evals.runner`：依次跑 `compose` 与 `rag`，输出汇总；
- 参数：`--only compose|rag`、`--mode hybrid|keyword|semantic`、`--json`、`--fail-under`、`--no-report`；
- **跳过语义**（CI 友好）：
  - 成稿评测：未配置 `DEEPSEEK_API_KEY` → `skipped`，原因写明；
  - 检索评测：没有语料（CI 干净检出）→ `skipped`；
  - 跳过不影响退出码；
- **报告落盘**：`data/eval-reports/<UTC 时间戳>.json`（data 目录已 gitignore），含 `results`（各套件明细）与 `overall`（通过率 / hit@k / ran / skipped），便于跨次对比；
- **失败归因**：成稿套件额外统计 `failReasons`（哪个检查项挂了、挂了几条），比只看通过率更容易定位；
- **可测性**：`run_suite` 允许注入 `run_compose` / `run_rag`，单测不触真实模型或语料。

### 2.2 复用现有评测逻辑

`runner` 不复制判定规则，直接调用：
- `compose_eval.load_cases` / `run_case` / 汇总（`summarize_compose` 基于 `checks` 汇总失败项）；
- `rag_eval.load_cases` / `validate_cases` / `evaluate`。

### 2.3 挂进 CI

`.github/workflows/ci.yml` 的后端 job 在 `pytest` 之后加一步：

```yaml
- name: 评测 runner（无密钥/无语料自动跳过）
  env: { CAMPUS_EMBEDDING: "off", DEEPSEEK_API_KEY: "" }
  run: uv run python -m evals.runner --json --fail-under 0.7 --no-report
```

CI 上两个套件都会跳过并退出 0；本地有语料/密钥时会真正跑并受 `--fail-under` 约束。

## 3. 取舍

| 决策 | 选择 | 放弃的方案 | 理由 |
|---|---|---|---|
| 逻辑归属 | 编排在 runner、判定留在各套件 | 把判定全搬进 runner | 避免两份规则漂移；runner 只做「编排 + 汇总 + 报告」 |
| 无密钥行为 | 跳过（退出 0） | 直接失败 | CI 没有密钥，失败会误报；本地手动跑会明确打印「跳过原因」 |
| 报告格式 | 单个 JSON（results + overall） | 每套件独立文件 | 一次运行一份，方便按时间对比 |
| 默认检索模式 | `keyword` | `hybrid` | CI/本地无 embedding 时 hybrid 会降级，keyword 更稳定；需要时 `--mode hybrid` 显式指定 |
| 阈值单位 | 统一 0–1（`passRate` / `hit@k`） | 百分点 | 与既有 `--fail-under` 语义一致 |

## 4. 提升了什么

1. **一条命令看全局**：`python -m evals.runner` 一次给出成稿通过率、检索 hit@k/MRR、跳过原因与失败归因。
2. **改动可回归**：每次运行落一份带时间戳的报告，对比历史即可判断「这次改造让哪类稿变好/变差」。
3. **CI 有评测位**：不再只跑单测；以后把 `fail-under` 调严即可逐步收紧为门禁。
4. **为后续铺路**：`compose / rag` 的套件结构已固定，下一步加「Agent 评测」「风险评测」只需新增一个 suite 并在 `run_suite` 分发。

## 5. 验证

- 新增 `tests/test_eval_runner.py`（8 项）：成稿汇总与失败归因、检索汇总、总报告与阈值判定（含任一低于阈值即失败）、跳过语义、报告落盘到 `CAMPUS_DATA_DIR`、`run_suite` 注入分发、两个套件的用例读取、检索套件可跑或跳过。
- 实跑：`python -m evals.runner --only rag --mode keyword` → `hit@k=95.8% MRR=0.8403（23/24）`，报告写入 `data/eval-reports/`；模拟 CI（无密钥）→ compose 跳过、rag 跳过/可跑，退出 0。
- 后端全量测试通过（见交付时报数）。

## 6. 下一步

- **输入侧风险闸门**（插在 `_stage_retrieve` 之前）；或
- **前端「运行轨迹」面板**（读 `/api/traces/{runId}` 展示 steps + board）；
- **任务队列**（批量成稿）。
