# 模型流式性能观测 v1

对应 v4 §11、§12.2、E；实现与验证见实施记录 §480–481。当前范围为客户端 DTO 和原生图 Chat Completions 的逐调用观测，不代表性能模式压测报告、其它图传输的完整采集、真实供应商容量或发布验收完成。

## 来源与采集链

本地 `项目借鉴/llm-testing-course/性能测试-AI专项篇.html` 将 TTFT 定义为请求发出到首 Token 到达，区分 Token 吞吐与 HTTP TPS。现有 `ProviderCallObservation` 提供实际 HTTP 请求/响应边界；`ModelRuntimeService._emit_stream_chunk` 是四 SDK 与 LangChain Chat DTO 的共同文本增量入口；原客户端和 `dto_model_usage` 提供各自原生 usage 字段。本实现复用这些边界，不解析另一套 SSE，不改变请求、重试、预算或结果恢复链。

本机固定 `langchain-openai==1.6.2` 的 `_create_usage_metadata` 会将缺失 `completion_tokens` 填为 0。参照现有 `UsagePreservingChatAnthropic` 的边界适配，新增 `UsageObservedChatOpenAI` 仅在原 `_convert_chunk_to_generation_chunk` 转换旁将原 usage 的存在性送入当前 observer，返回同一官方转换结果。计时不把标准化默认零值当作原生计数；没有修改框架消息或标准化预算 usage。

流式调用实际观察到 HTTP 请求时，原 `ModelInvocationResult.response_summary` 增加可选 `stream_performance_v1` 字典。采集在统一 `send()` 返回前完成，因此 owner-bound DTO 的原 response evidence 一并保存该值；恢复读取原件，不重计时、不再次认证/发送、不发文本增量。非流式与无 HTTP 观测的替身调用不生成该字段，旧原件不补造指标。该信息不授予执行、恢复或费用结算权限。

## 字段与单位

所有时间差采用同一 `perf_counter` 单调时钟；不持久化进程绝对时钟值。

| 字段 | 含义 |
| --- | --- |
| `schema_version` / `scope` | `1` / `client_observed_text_stream` |
| `ttft_boundary` | `first_nonempty_text_delta`：SDK 解析出的首个非空文本增量，包含在第一增量中的多个 Token 不可拆分计时；角色、空帧、注释和工具参数不算文本 |
| `request_attempt_count` | HTTP request hook 实际触发次数 |
| `headers_ms` | 最后一次 HTTP 请求 hook 到响应 headers hook；包含客户端和网络影响，不声称是服务端排队时间 |
| `ttft_ms` | HTTP 请求 hook 到首非空文本回调；不使用首字节、响应 headers、完整文本或构造模型的时间 |
| `text_span_ms` | 首文本增量到末文本增量；不是精确的服务端 decode 时间，单增量时可为 0 |
| `response_tail_ms` | 末文本增量到确认的响应读取结束；可包含终态和 usage 传输 |
| `response_total_ms` | HTTP 请求 hook 到响应读取结束；结束未获确认时，可能仅有失败时读取终止的时长，须结合 `limitations` |
| `text_delta_count` | 非空文本回调次数，用于核对轨迹，不能当作 Token 数 |
| `output_tokens` / `output_usage_field` | 供应商原生输出 usage 计数与字段名；原生及 LangChain Chat 为转换前 `completion_tokens`，Responses/Anthropic为 `output_tokens`，Gemini为 `candidatesTokenCount`。不额外叠加 reasoning/thoughts，也不从文本估算 |
| `output_tokens_per_second` | 原生 output_tokens ÷ request-to-response-EOF 秒数；端到端输出速率，不是纯生成阶段速率、系统并发吞吐或 HTTP TPS |
| `token_rate_denominator` | 固定 `request_to_response_eof`，防止不同分母的结果混用 |
| `limitations` | 缺失和不适用事实的显式列表 |

文本回调的下游消费者可能给后续读取带来背压，客户端时间包含这些影响，不宣称供应商纯推理耗时。工具专属或无文本响应不产生文本 TTFT；输出 usage 本身仍可能合法。缺失计数是 `null`，原生零值保留为 `0`，拒绝用布尔值、负数、字符串计数替代整数事实。

## 不完整与多请求

只有单次 HTTP 请求、响应 EOF 确认、协议终态确认、原完成分类为 complete/tool_calls、正总时长且合法原生 output usage，才计算 `output_tokens_per_second`。缺终态、截断、网络未确认或多物理请求不计算已完成吞吐；观测不改变原响应状态或错误处理。多请求时 TTFT/阶段时长置空，不把多个物理尝试合并为一个样本。

当前限制代码：`http_request_unobserved`、`multiple_http_attempts`、`response_eof_unconfirmed`、`protocol_terminal_unconfirmed`、`response_not_complete`、`response_duration_unavailable`、`output_usage_unavailable`、`text_unobserved`。异常直接抛出而没有 DTO 结果的路径当前不附加性能字典；原预算、unknown 请求及故障证据机制继续负责这些失败。

日志通过既有白名单输出 `model_stream_performance_observed` 的 TTFT、总时长、输出速率、物理请求数和限制数量，不输出正文/密钥/请求参数。详细观测随原 DTO 证据保存，不写入供应商请求。

## 原生图 Chat Completions

每次 `FrameworkModelCallMiddleware` 按与原intent相同的配置传输绑定独立 `ProviderCallObservation`，不复用可能属于上层DTO或其它请求的observer；原配置指纹与send权限仍由原policy核对。通过官方 `merge_configs` 合并模型原callback与一个inline只读callback，后者只观察当前调用的 `chunk.message.text`，过滤reasoning/工具参数，不把其它root/子图调用混入本次计时。

实际观察到HTTP请求及流式chunk、且原response包含单一Chat AI message时，沿§480原生Chat usage存在性边界和统一snapshot计算值。非流式、无HTTP的替身、其它图传输或多message响应不补造该性能观测。工具专属call仍可保留实际usage/EOF事实，但文本TTFT为null；后续模型call另有独立计时。没有更改模型消息、usage标准化、工具执行、图条件回边或checkpoint。

图性能数据不放入 `AIMessage.response_metadata` 或图state。启用原模型response evidence时，作为原SDK应用envelope的可选附带字段保存：

```json
{
  "observations": {
    "authoritative": false,
    "stream_performance_v1": {"schema_version": 1, "scope": "client_observed_text_stream"}
  }
}
```

此处示例仅展示位置，完整值与DTO字段表相同。原 `data.messages`、structured_response、serializer和原native终态保持原样；已有decoder只验证原身份和读取data，旧原件没有该字段时不补写。观测随原对象SHA约束，使用 `FrameworkModelEvidence.read_response` 和原PG选择的response读取，不能授权图重执、终态投影、预算结算或改变旧回合权限。正式结果和前端未新增此字段，性能模式聚合报告仍待。

图日志事件为 `framework_model_stream_performance_observed`，继续使用既有安全白名单和关联身份。当前其它三个图传输的原生输出usage/协议终态、受治理摘要/全认知分支及系统级图并发性能验收尚未完成，不把Chat子步作为全图完成。

## 验证边界与后续出口

`test_model_stream_performance.py` 验证可重复时钟、原生零值/缺失、工具无文本、多请求、未确认终态/EOF。`test_model_stream_performance_http.py` 使用固定官方 SDK 和自有延迟 HTTP/SSE 服务，验证四传输、LangChain Chat、并发隔离与非流式兼容；Gemini 前导帧按本机 SDK 行为采用合法空 candidates，而非 SDK 无法解析的 SSE 注释。`test_model_stream_performance_persistence.py` 使用真实 PG/Redis/RustFS，验证原件保存与两次恢复不发送、不重计时。

`test_framework_stream_performance.py` 使用真实官方图/SDK、本地HTTP、PG/Redis/RustFS，核对独立父observer、工具专属后续call、缺usage/显式0/缺终态、非流式兼容、原 `data.messages` 与实际 `framework_messages` 完全一致，以及关闭saver后读取原件不发新请求。callback并发单测只证明两个捕获observer隔离，不替代完整多图/子代理并发验收。

这些证据没有覆盖真实供应商性能、系统级并发 Token 吞吐、TPOT/逐 Token 到达、性能模式负载采集/聚合报告、框架图的全部 native stream 路径或 E4。完整方案中的这些出口仍保留，不能用本字段或 loopback 时长宣称阶段完成。
