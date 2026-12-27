# V3 多模型复杂度路由计划

- 日期：2026-12-27
- 状态：已实施（2026-12-27）：离线测试 49 passed、验收门禁 PASS；真实上游冒烟受外部凭据阻塞（Ollama Cloud 401 Unauthorized / DeepSeek 直连 402 Payment Required）
- 范围：Deepseek-Gateway 路由升级、额度降级链、会话开始提示插件

## 一、简版（设计与功能）

1. **本地模型 URL**：继续由本网关提供 `http://127.0.0.1:9000/v1`，客户端（OpenCode 等）配置单一 `auto` 模型；请求进入网关后按复杂度自动选择执行模型。
2. **两层模型池（仅从 Ollama Cloud 现有模型中选择）**：
   - 低档层：整理、编程等有明确验收标准的工作 → `deepseek-v4.1-flash`（Ollama Cloud）。
   - 高档层：复杂、创造性、无明确验收标准的工作 → 复杂度偏高选 `glm-5.4`，偏低选 `glm-5.3`；`kimi-k3` 作为成本上限内备选。
   - 硬排除：`kimi-k3.1-pro`（永不路由）。
3. **层内档位**：同一模型内按现有打分信号在 `low / high / max` 之间调整 `effort`（档位调整不改变输入 token 前缀，不损伤 prefix cache）。
4. **防抖动**：
   - 模型选择带会话粘性（session 绑定模型）；层间阈值设滞后带（进入高档与退回低档的分数门槛不同）。
   - 升级自由（反馈闭环、分数上穿可升）；确认性降档为配置项 `GATEWAY_ALLOW_DOWNGRADE`，默认关闭。
   - 缓存口径：prompt 缓存按“模型 × 输入前缀”独立保存，切换动作本身不清除缓存；但切到新模型的请求当次命中率为 0，切回时只覆盖离开时刻的前缀。因此防的是来回横跳，不是禁止一次性方向性切换。
5. **额度降级链**：Ollama Cloud 无额度（401/402/429）→ 自动切换到 DeepSeek 直连（用户自己的 DeepSeek key）→ 两者均不可用才拒绝请求并记录。
6. **会话开始提示**：新增 `POST /v1/route/preview` 预览端点；OpenCode 插件在会话启动时调用它，向会话注入“本会话使用模型 X（层/档位/原因）”。实际每个请求的路由结果以响应头与 Dashboard 为准。
7. **响应头**：新增 `X-Gateway-Model`（实际路由到的模型名），保留现有 V1.1/V2 响应头。
8. **可观测与门禁**：路由原因 `routed_reason` 继续可审计（如 `len:l;kw:complex;tier:high;model:glm-5.4`）；Dashboard 增加模型分布；routing 准确率门禁与测试用例扩展。

## 二、详版（实现与路径）

### 阶段 0 · 基线与前提

| 事项 | 路径 / 命令 |
|---|---|
| 备份 OpenCode 全局配置 | `C:\Users\Luzern\.config\opencode\opencode.json` |
| 网关基线门禁 | `D:\MY\My Projects\Deepseek-Gateway`：`python -m pytest -q`、`python scripts/run_acceptance.py`（全绿后动工） |
| 实测 Ollama Cloud 的 OpenAI 兼容端点、认证头、模型名写法 | 作为 V3 的前提；不通则回报降级方案（仅档位路由 + DeepSeek 直连） |
| 改动范围检查 | 仅本仓库；跳过 `D:\MY\PubProj\openhands` |
| 路由分层表落档 | 本文件 + 实施后同步 `README.md` |

### 阶段 1 · 网关 V3

| 改动 | 文件 | 内容 |
|---|---|---|
| provider 扩展 | `llm_gateway/providers.py`、`llm_gateway/settings.py` | 新增 `ollama-cloud`（多模型映射）与 `deepseek-direct`；`Provider` 增加逻辑名到上游模型名的映射 |
| 路由两层化 | `llm_gateway/routing.py` | `RouteDecision` 扩展 `tier` / `model`；打分器沿用 V2 多信号；层间阈值加滞后带；`kimi-k3.1-pro` 硬排除 |
| 会话粘性 | `llm_gateway/app.py`、`llm_gateway/storage.py` | session → 模型绑定表（复用 `X-Gateway-Session`）；同会话沿用模型；feedback 闭环只升不降；`GATEWAY_ALLOW_DOWNGRADE` 默认关 |
| 额度降级链 | `llm_gateway/app.py`、`llm_gateway/providers.py` | 上游 401/402/429 → 自动切 `deepseek-direct` 并计量落库 |
| 新端点 | `llm_gateway/app.py` | `POST /v1/route/preview`（供插件会话提示）；响应头新增 `X-Gateway-Model` |
| 测试门禁 | `tests/test_routing.py` 等、`eval/routing_cases.jsonl` | 两层路由用例、粘性/滞后带用例、降级链用例、排除用例；沿用 routing_accuracy ≥ 0.85 门禁 |

### 阶段 2 · OpenCode 接入与会话提示插件

| 事项 | 路径 | 内容 |
|---|---|---|
| 本地网关 provider | `C:\Users\Luzern\.config\opencode\opencode.json` | 新增 OpenAI 兼容 provider，`base_url = http://127.0.0.1:9000/v1`，模型名 `auto` |
| 会话提示插件 | `C:\Users\Luzern\.config\opencode\plugins\model-router-hint\` | 会话启动 hook 调 `/v1/route/preview`，注入“本会话使用模型 X（层/档位/原因）”；先按 OpenCode V2 插件文档确认 hook API 再实现 |

## 三、验收

1. 网关 `pytest` 与 `run_acceptance.py` 全绿；两层路由准确率过门禁。
2. 简单/复杂请求分别落到低档层 deepseek-v4.1-flash 与高档层 glm-5.4 / glm-5.3；`kimi-k3.1-pro` 请求不会出现在上游。
3. 同会话内路由稳定（无阈值抖动），反馈失败后升档不降档。
4. Ollama Cloud 额度不可用时自动切换到 DeepSeek 直连并有记录。
5. 新会话开始出现模型提示，且与 `X-Gateway-Model` 响应头一致。
6. Dashboard 可见模型分布与路由原因。

## 四、已决策

- 路由池仅使用 Ollama Cloud 的模型；无额度时才使用 DeepSeek 直连执行。
- 两层结构：高档层（glm-5.4 / glm-5.3，kimi-k3 备选）、低档层（deepseek-v4.1-flash）。
- 不使用 `kimi-k3.1-pro`（成本过高）。
- 会话开始提示采用 OpenCode 插件注入方案。
- 防抖动策略：会话粘性 + 滞后带 + 升级自由 + 确认性降档默认关。

## 五、实施记录（2026-12-27）

| 事项 | 结果 |
|---|---|
| 代码 | `llm_gateway/settings.py`（Ollama/DeepSeek-direct provider、auto_models）、`routing.py`（`plan_auto_route`/滞后带/排除清单）、`storage.py`（`llm_session_models` 会话粘性表）、`app.py`（auto 路由、额度降级链、`X-Gateway-Model`、`/v1/route/preview`） |
| 测试 | `tests/test_v3_auto_route.py`（8 项）+ `eval/tier_cases.jsonl`（12 条两层路由用例）；全量 `49 passed`；`scripts/run_acceptance.py` 全绿（新增 `auto_tier_routing` 门禁） |
| 本地配置 | `.env` 已配置 `OLLAMA_API_KEY`（本机，不入库）；`.env.example` 增加 V3 变量说明；服务已在 `127.0.0.1:9000` 运行验证 `/health`、`/v1/route/preview` |
| 外部阻塞 | `https://ollama.com/v1` 模型清单可读（30 个模型），但真实推理返回 401 Unauthorized；DeepSeek 直连返回 402 Payment Required（余额不足）。额度/密钥恢复后即可实跑；路由/降级链已用 Mock 测试覆盖 |
| OpenCode 接入 | 全局 `opencode.json` 新增 `local-gateway` provider（`http://127.0.0.1:9000/v1`，模型 `auto`，设为默认 `model`）与 `model-router-hint` 插件（会话首条提示注入预览模型） |
