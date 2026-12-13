# 模型流式性能观测 v1

对应 v4 §6.2、§11、§12.1–12.2、E；实现与验证见实施记录 §480–491。当前范围为客户端 DTO、原生图四传输及其自动摘要的逐调用观测、可选样本批次与逐级负载的汇总报告、原领域Runner内有限SDK逐级负载、内部handler对原审批／ToolJob journal及已领取评审版本引用的消费，以及正式双租约审批、原Outbox／Redis Worker消费和原领域结果结算；另验证当前受限认知子代理和双根图的并发隔离。正式受控Worker完整性能链／生产路由、全部图分支的完整采集、真实供应商容量和发布验收仍待。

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

只有单次 HTTP 请求、响应 EOF 确认、协议终态确认、原完成分类为 complete/tool_calls、正总时长且原生 output usage 有效且无已知重复时，才计算 `output_tokens_per_second`。缺终态、截断、网络未确认或多物理请求不计算已完成吞吐。多请求时 TTFT/阶段时长置空，不把多个物理尝试合并为一个样本。

Chat 的终止 choice 与后续空 choices 帧若在同一次请求中报告完全相同的非负整数三元组（prompt、completion、total），`limitations` 增加 `repeated_terminal_usage`。观察保留原生末帧输出数，账本保留 SDK 计数，监控与性能报告排除该样本。不能据此推算账单或改写历史资产。配置模型质量捕获在 observation.json 中按原账本顺序给出 `repeated_terminal_usage_by_call`。true 表示结算响应已记录该限制，false 表示该流式观察不含该标志，缺少结算引用或流式观察时为 null。该标志不追溯证明旧版本供应商没有重复报量。命中重复的调用即使在输出上限内也不进入配置验收评分。见实施记录 §1226–1228。

当前限制代码：`http_request_unobserved`、`multiple_http_attempts`、`response_eof_unconfirmed`、`protocol_terminal_unconfirmed`、`response_not_complete`、`response_duration_unavailable`、`output_usage_unavailable`、`text_unobserved`。异常直接抛出而没有 DTO 结果的路径当前不附加性能字典；原预算、unknown 请求及故障证据机制继续负责这些失败。

日志通过既有白名单输出 `model_stream_performance_observed` 的 TTFT、总时长、输出速率、物理请求数和限制数量，不输出正文/密钥/请求参数。详细观测随原 DTO 证据保存，不写入供应商请求。

## 原生图四传输

主调用的 `FrameworkModelCallMiddleware` 与自动摘要的 `governed_summarization` 共用 `observe_framework_model`，按与原intent相同的配置传输绑定独立 `ProviderCallObservation`，不复用可能属于上层DTO或其它请求的observer。该作用域只负责模型副本的cache关闭、官方客户端观测绑定、callbacks及HTTP关闭，覆盖原policy的发送、证据保存和结算；原配置指纹与send权限仍由原policy核对，不新增执行层。通过官方 `merge_configs` 合并模型原callback与一个inline只读callback，后者只观察当前调用的 `chunk.message.text`，过滤reasoning/工具参数，不把其它root/子图调用混入本次计时。

实际观察到HTTP请求及流式chunk、且原response包含唯一 AIMessage 时，通过统一snapshot计算值。Chat沿§480原生usage存在性边界。Responses、Anthropic和Gemini使用原observer已经捕获的完整响应字节，在内存中交给固定版SDK的SSEDecoder／HttpResponse.segments读取，不新增HTTP、不复制SDK生成循环或另写SSE解析器。Anthropic以原_client_params重绑官方异步客户端，保留headers、base URL、重试、timeout及原proxy。非流式、无HTTP替身、没有 AIMessage 或有多条 AIMessage 时省略性能观测。ToolStrategy 附带的本地 ToolMessage 不增加模型回复数，也不贡献文本。工具专属call仍可保留实际usage/EOF事实，但文本TTFT为null。后续模型call另有独立计时。没有更改模型消息、usage标准化、工具执行、图条件回边或checkpoint。

Responses仅终态response.completed／incomplete／failed提供最终usage和完成分类；created、文本、EOF或通用[DONE]均不能代替协议终态。Anthropic使用message_delta原生usage，不把message_start的初始output_tokens=0当作最终计数，且stop_reason与message_stop均须观察到。Gemini使用原usageMetadata.candidatesTokenCount和finishReason，不将标准化output_tokens中叠加的thoughtsTokenCount用于本字段；原预算usage保持不变。

这三个图传输另带 `output_usage_source=captured_native_stream` 和 `native_response_sha256`，后者对应原call.wire_observations中的响应字节摘要。只有单物理请求、完整且未截断的capture才读取原生事实；其它情况usage未知，并保留原计时和限制。流式capture在HTTP解压前，因此先复用固定HTTP客户端的Content-Encoding解码，再交SDK读取；摘要仍指向原捕获字节，gzip与损坏gzip均有覆盖。新增限制为 `native_response_truncated`、`native_stream_decode_failed`。解码失败记录安全事件 `model_native_stream_facts_unavailable`，包含调用身份、传输、错误类型和固定原因，不输出原响应正文或异常消息；观测失败不修改原模型结果。

图性能数据不放入 `AIMessage.response_metadata` 或图state。启用原模型response evidence时，作为原SDK应用envelope的可选附带字段保存：

```json
{
  "observations": {
    "authoritative": false,
    "stream_performance_v1": {"schema_version": 1, "scope": "client_observed_text_stream"}
  }
}
```

此处示例仅展示位置，完整值与DTO字段表相同。原 `data.messages`、structured_response、serializer和原native终态保持原样；已有decoder只验证原身份和读取data，旧原件没有该字段时不补写。观测随原对象SHA约束，使用 `FrameworkModelEvidence.read_response` 和原PG选择的response读取，不能授权图重执、终态投影、预算结算或改变旧回合权限。正式结果和前端未新增逐call字段；性能模式的可选批次汇总见下节。

图日志事件为 `framework_model_stream_performance_observed`，继续使用既有安全白名单和关联身份。自动摘要保持原summarizer API、Prompt、内部调用metadata、purpose=summary及同一根账本；摘要和后续主请求各有自己的HTTP/性能原件。摘要callback不进入原root UI文本增量；非流式摘要仅保存原HTTP证据，不补造TTFT。摘要的独立观测不改变原生完整历史或主响应，也不以模型请求压缩后的历史代替完整native state。全部认知分支及系统级图并发性能验收仍未完成，不把逐call子步作为全图完成。

## 性能报告的可选样本批次

`PerfResultParser` 可读取 `RawMetrics.raw_data.ai_stream_observations_v1`；现有 k6/JMeter默认输出不自动产生这个字段。输入为严格版本化批次：

```json
{
  "schema_version": 1,
  "observation_window_ms": 1000,
  "samples": [
    {"sample_id": "original-binding:original-attempt", "outcome": "complete", "performance": {}}
  ]
}
```

示例中的performance占位，实际必须是上述完整 `stream_performance_v1` 字典；无测量时显式null，不可空字典。outcome是生产者根据真实协议完成/异常事实记录的 `complete/failed/incomplete/unknown`，不能由有无正文或速率反推。样本身份用于本批次去重，不授予结果/恢复权限；内容相同的重复身份只计一次，冲突身份或格式/非有限数/布尔计数明确拒绝。错误诊断只记录 `performance_ai_stream_batch_invalid` 与错误类型，并抑制含原输入的验证异常链。该输入本身不授予执行权限，也没有冻结AI SLA。

窗口由负载生产者用明确批次开始/结束观察提供，须为正毫秒值，或null表示未知。不能从单请求总时长相加、平均请求速率或进程绝对时钟重建窗口；小于已测完整请求时长的窗口标记不一致，不计算吞吐。测量字段须保持固定clock/scope/TTFT边界/分母；原生output与总时长计算的速率还须与原观测一致。

仅outcome=complete且单次HTTP、完整终态/EOF/原生计数/速率均有效的样本进入完成测量集合。工具无文本可有有效输出计数，但不进入TTFT分布。非完整/未知、多请求、缺usage/EOF/终态等样本保留在总数与排除统计中，不伪造0；未知限制码归入固定unrecognized_limitation，不将任意原文本输出到报告。各时间阶段和单请求速率分别记录有效样本数及nearest_rank P50/P95/P99，算法复用项目既有并发测试定义 `sorted[ceil(n*p)-1]`，空集合分位为null。失败率为(明确failed＋incomplete)/独立样本数；存在unknown时为null，缺usage不伪装成执行失败。

新增 `PerfMetrics.ai_stream` 可选汇总。包括schema_version/scope、complete/partial/empty测量状态、独立/重复/各outcome/有效完成计数、error_rate、exclusion_reasons、各阶段分布、`request_output_tokens_per_second` 分布、window及limitations。`completed_output_tokens` 只汇总有效完成样本；`completed_output_tokens_per_second` 为该计数÷批次窗口秒数，明确 `token_throughput_scope=completed_measured_requests`。它不包含失败/未知请求的未确认输出，也不是总生成/账单Token或所有模型的完整系统吞吐；partial状态不能隐去。实测0保留，无有效完成样本为null。

原报告Markdown/HTML增加独立AI观测区，HTTP指标语义不变。没有该批次时ai_stream字段从旧序列化中省略；原JSONB指标、report-only恢复和工件链可保存新汇总，无SQL迁移。前端指标原为Record<string,unknown>，ReportsView继续使用同一Markdown渲染入口，未增加API参数。完整probe可输出baseline观测；partial/empty不能判通过，AI SLA尚未冻结时regression保持inconclusive，HTTP本身已有确定失败仍保持fail。批次验证和测量状态不参与图执行/审批/终态权限判定。

## 原领域Runner的有限SDK负载入口

`PerfRunnerService` 可显式注入原 `model_runtime_service`，调用内部 `execute_ai_stream_load(AIStreamLoadPlan)`。公开工具和原性能模式没有自动调用此入口，k6/JMeter枚举和行为不变。结果为独立 `AIStreamLoadResult(status, raw_metrics)`，不冒用k6/JMeter执行身份。该入口复用原Runner的run semaphore；不是新的Worker、Agent调度器或独立恢复循环。

冻结值包含workload UUID、原非密钥 `ModelInvocationParameters`、SDK／适配器／超时投影、零重试transport options、请求模板和有限stage tuple。模板及runtime字典以JSON字符串隔离调用方的嵌套修改，发送前再次反序列化验证。stage并发数／请求数为正整数，请求数不少于并发数；首阶段并发1，后续严格递增。有限波次最多同时启动该阶段声明的并发数；它是指定请求数的并发试验，不是按秒持续或恒定到达率的容量测试，也不证明最大稳定负载。

必须存在原framework owner；每个样本仍经过原ModelRuntimeService的配置／runtime冻结比较、原根预算与截止时间、无隐藏重试、原证据和账本。冻结值不包含审批证明，不能替代项目目标授权和正式计划审批。逻辑位置固定为 `ai-stream:{workload_id}:{stage_index}:{sample_index}`，原DTO规则再将其与binding关联；批次sample_id加binding前缀。重复同workload不会自动重发或把旧测量放进新窗口；原账本拒绝已存在的位置，本次样本显示unknown并停止。恢复须以后续正式journal和原件读取证明为准，不能换UUID伪装恢复。

每个调用绑定自己的空文本消费者，避免继承父Agent的UI输出；原SDK流和计时仍完整执行。只接受无tools的单响应模板，完成分类沿原 `model_completion_status`：complete→complete，failed／blocked→failed，truncated／incomplete／tool_calls→incomplete，未知协议或抛出异常→unknown。异常日志仅记录binding、逻辑位置与错误类型，不输出请求／响应／异常正文；根账本的unknown／invoking／completed事实不被批次分类改写。

任一波次失败、未知或缺少有效测量时，等待该波次所有调用完成结算，停止剩余波次和更高阶段；已启动的样本全部保留，未启动请求不伪造成已执行失败。取消时取消并等待所有在途SDK任务，传播 `CancelledError`，原账本保留各未知attempt及预留预算。取消不返回伪造完整负载结果，也不重新计算旧窗口。进程强杀后的完整负载窗口／阶段恢复尚未实现。

返回 `raw_metrics.raw_data` 同时包含原 `ai_stream_observations_v1` 和新增内部 `ai_stream_load_v1`。后者记录schema1、冻结plan SHA、workload ID、completed／stopped、planned／attempted样本数及实际进入的阶段；每阶段包含并发数、计划／已尝试请求数、状态、独立窗口和同一汇总器产生的 `ai_stream` 分位／错误率／完成输出吞吐。attempted表示已进入原DTO的样本，可能在HTTP前被预算／配置拒绝，不能当物理请求数；原根账本和wire仍负责真实send证明。批次窗口从取得原run semaphore后至全部波次结算结束，包含阶段间与证据／结算耗时，不包含排队等待semaphore。每阶段也有独立窗口，不累加单请求时长。HTTP TPS／延迟字段继续为null，不能把SDK样本率冒充HTTP引擎指标。

这些内部数据尚未接入正式用例版本／RunItem计划入口／报告阶段明细和进程恢复；既有报告可通过原parser消费本批次的总体AI汇总。内部handler与原ToolJob journal的绑定见下节，不能代替正式模式闭环。

## 内部handler与原审批／工具输出journal

`PerfRunnerService` 显式注入原 `tool_job_service` 后，可将内部 `handle_ai_stream_load(arguments, context)` 注册到**受控实例**。生产ToolRegistry schema和ToolRuntime handler装配没有更改，默认 `performance-test-runner` 仍调用原HTTP模式；新handler不接受模型参数中的“已批准”标志来授予执行权。正常路径由原生HITL、原应用审批投影／决定任务、ToolGovernance和ToolRuntime完成原子领取后进入本handler。

没有正式用例上下文的内部输入仍为 `{"ai_stream_load_plan": AIStreamLoadPlan的完整JSON}`。计划须在创建审批之前冻结，原ToolJob的input_payload、审批scope和原生工具调用绑定同一内容。正式动作必须使用下节的固定版本引用，不能把单独获批的参数当作评审版计划。handler要求原framework owner和原ToolJob ID，沿原服务核对PG运行权，再核对job的工具key／call／session／turn及冻结参数；原CaseActionBinding沿同一business_arguments投影比较。格式错误只记录安全的 `performance_ai_stream_plan_rejected` 类型与job身份，返回固定ValueError并抑制携带原输入的验证异常链。随后只调用上一节同一有限生产者，不另造审批布尔、Runner循环、journal表或恢复分支。日志 `performance_ai_stream_tool_returned` 只输出binding、operation_id=job ID、样本数和状态。

返回原ToolRuntime可处理的completed／partial、原AI汇总metrics、完整raw_metrics及ai_stream_load阶段元数据。completed只表示计划负载已运行且测量完整，不是AI SLA通过；stopped返回partial。原ToolRuntime先在PG写入返回观察，再上传工件／索引并结算；观察hash仍约束上传前的原返回值，上传后的URI与下载展示字段沿原唯一投影处理，不要求两者JSON字节相同。上传后失去交付可恢复原观察为partial，不能重发已完成SDK请求；终态job由原record_from_job读取并生成同一下载链接。

新增工件 `ai_stream_load_json`，UTF-8 JSON中包含schema1、binding_id、tool_job_id、plan_sha256和完整raw_metrics。工件元数据沿原性能引擎证据惯例携带SHA256和字节尺寸，由原ArtifactStorage／ToolArtifact表和下载API保存／消费，不改变公共API或前端的开放artifact_type字符串。下载API对存在的其它session拒绝读取本工件；同尺寸内容变化也必须因原SHA不符返回409。plan SHA只引用已审批输入；工件不复制模型凭据或把诊断计时写回原生AI消息。

这证明在受控注册实例内，已冻结AI输入可经过原审批与工具journal形成可重放结果；已领取评审版本的读取见下节。正式受控Worker的双租约／原子结果结算、默认生产装配、强杀发生于返回观察之前的对账、持续负载／AI SLA与部署切换仍未完成。不能把内部handler本身当成授权，也不能靠改变workload ID恢复未知请求。

## 评审版本与已领取RunItem的负载引用

正式JSON用例的完整 `content_json.ai_stream_load_plan` 保存既有AIStreamLoadPlan；沿原草稿→评审→启用→计划快照→冻结套件／RunItem→原子领取和plan_snapshot_identity进入 `AgentCaseExecutionContext`。本步没有新增用例版本schema、表或计划调度器。原 `build_agent_case_context` 验证版本内容及领取快照身份，handler沿原 `fixed_action_context` 读取该服务器上下文，不能重新查询当前启用版本或让模型复制计划来替代。

正式工具调用的业务参数为：

```json
{
  "ai_stream_load_ref": {
    "schema_version": 1,
    "workload_id": "已评审workload的UUID",
    "plan_sha256": "已评审plan的64位SHA256"
  },
  "_case_action": {"item_key": "所属正式执行项"}
}
```

这里的UUID／SHA字符串是说明占位；实际值必须通过严格格式和版本校验，schema_version不接受布尔值。原ToolRuntime创建CaseActionBinding、在业务参数中去除_case_action后，统一 `resolve_ai_stream_load_plan` 检查固定项目／run／RunItem／计划和上下文SHA，再从绑定执行项的完整content_json读取唯一计划，匹配引用workload与plan SHA。只接受phase=case且具有正式版本的项，不能从其它项、准备步骤、缺失上下文或当前配置猜测负载。正式业务参数只能含引用；即使inline计划与当前版本相同、或inline与引用同时出现，也拒绝，避免两份可相互替换的执行输入。

读取后仍走同一个execute_ai_stream_load，不新增发送／恢复分支。原ToolJob保存并审批短引用及执行项绑定；原运行上下文保存完整已评审计划。原件和ai_stream_load元数据另带可选case_source：project_id、run_id、run_item_id、plan_id、item_key、case_id、case_version_id及context_sha256，供追溯原来源。这些ID／SHA不授予领取或结算权，不包含RunItem租约token。后续新用例版本启用不会修改已领取快照；调用方修改返回来源字典也不会修改原上下文。

这是未生产注册的内部参数契约收敛：无正式上下文的旧内部inline输入保持；正式上下文inline输入现在明确拒绝，不能拿另一次批准绕过评审版本。生产工具schema、旧HTTP CaseExecutionAdapter、默认模式路由均未变化。正式完整Worker仍需通过结果／报告／独立进程验收后方可声明全模式接入。

### 原ToolRuntime的显式领域端口

`ToolRuntimeService(ai_stream_load_runner=原PerfRunnerService)` 是可选实例注入，默认None。原performance-test-runner handler遇到ai_stream_load_ref或ai_stream_load_plan时委托同一个handle_ai_stream_load；端口缺失明确拒绝并记录安全日志，不转入HTTP性能模式。其余旧参数继续由原PerformanceTestingModeRuntime处理。审批、冻结输入、ToolJob原子领取、返回观察、工件交付和终态重放仍只由原工具生命周期负责；端口不授予项目、根预算或RunItem执行权。

生产main未注入此端口，静态工具schema未开放新参数。受控验收实例先将严格短引用schema冻结到原正式准备资产，再由原ControlledCaseRuntime／ControlledCaseExecutor执行；这与修改handler字典后的消息试点分开验证。正式审批继续必须重新领取物理Task owner和原RunItem第二租约，再沿原Session finalizer、Assessment和原子settlement落结果。重复delivery仅读取原settlement，不能重新发负载。

正式样本中的评审断言只核对有限请求完成数，明确不代表TTFT、Token吞吐或持续容量SLA通过。拒绝审批必须零负载调用并将正式结果保留为blocked。阶段报告消费见下文；生产计划编译／注册、完整未知效果对账仍为后续验收出口。

## 阶段指标与共享报告出口

当原RawMetrics含ai_stream_load_v1时，PerfResultParser另产出可选PerfMetrics.ai_stream_load；旧aggregate-only或HTTP数据不补造阶段字段。该投影保留schema_version=1、workload_id、plan_sha256、status、planned_sample_count、attempted_sample_count、原stages与可选case_source，另给出unattempted_sample_count。每阶段保留并发、计划／尝试数、状态、原窗口和同一汇总器生成的ai_stream统计。尝试数是原样本位置数，不推断均已发生HTTP发送；未启动部分不伪造耗时／usage或成功测量。

投影按原Runner有序samples和各阶段attempted_requests切片，用summarize_ai_stream_batch在该原窗口重算，核对原缓存摘要及总计／递增容量／终止状态；sample_id不能跨阶段重复计数。不一致、未来版本、缺原批次或未知私有字段明确拒绝并安全日志，不忽略原阶段、不在读取时执行负载。case_source仅投影原固定来源字段，不授予执行权。JSONB指标存储／通用报告DTO的原开放字典可保留新可选字段，无DDL；旧数据输出不增加空阶段字段。

PerfReportBuilder.build_ai_stream_load直接消费验证后的SDK测量，报告run_id使用原ToolJob.id；正式TestRun／RunItem和评审版本由case_source另行追溯。该入口不构造PerfPlan／PerfRun，也不伪造k6／JMeter、目标URL或引擎退出码。正常测量沿原probe语义给baseline，停止／缺测为inconclusive；原probe的sla_result表示样本有效性，不表示AI阈值通过，报告明确AI SLA未冻结且不能据此判regression pass。项目隔离的SDK历史仓库入口见下文；生产派生写入、冻结SLA和持续容量仍另需实现／验收。

HTTP与SDK报告共用Builder.output，唯一投影产生同样的公开报告字段与performance_report_markdown、performance_report_html、performance_metrics_json。原PerformanceTestingModeRuntime继续负责HTTP报告保存状态与仅保存重试；AI handler在原测量工件后追加这三种报告，沿同一个ToolJob返回观察／交付／终态重放。三种报告按原无filename内联规则存PG，原测量／模型响应保持RustFS，不把metrics_persistence=not_configured冒称PerfMetricsStore已保存。列表仍由原ReportService按最新Job读指标JSON，下载沿原Session工件路由；没有新报告调度／重建恢复分支。Markdown／HTML同时展示计划／尝试／未启动数和逐级TTFT／Token吞吐／分位／错误率及限制，旧HTTP渲染保持。

test_ai_stream_stage_report.py使用§490真实Worker工件的固定版本fixture验证投影／单一报告输出、序列化和故障变体，provenance保存原件SHA／commit／人工用例与Prompt／Skill版本。该fixture包含本地续期屏障耗时，不能用于真实供应商容量基线。test_ai_stream_stage_report_live.py经真实审批／四官方SDK／PG／Redis／RustFS及自有HTTP的正常与503样本，调用原ASGI报告列表／四工件下载、重建reader并以无SDK Runner的终态Job重放；仍是同进程受控供应商，未运行浏览器／部署认证或强杀。原正式Worker测试另核对新报告的固定版本来源及ReportService消费；这些证据不关闭完整E3／E4。

## 验证边界与后续出口

`test_model_stream_performance.py` 验证可重复时钟、原生零值/缺失、工具无文本、多请求、未确认终态/EOF。`test_model_stream_performance_http.py` 使用固定官方 SDK 和自有延迟 HTTP/SSE 服务，验证四传输、LangChain Chat、并发隔离与非流式兼容；Gemini 前导帧按本机 SDK 行为采用合法空 candidates，而非 SDK 无法解析的 SSE 注释。`test_model_stream_performance_persistence.py` 使用真实 PG/Redis/RustFS，验证原件保存与两次恢复不发送、不重计时。

`test_framework_stream_performance.py` 使用真实官方图/SDK、本地HTTP、PG/Redis/RustFS，核对四传输独立父observer、工具专属后续call、缺usage/显式0/缺终态、Gemini思考计数、非流式兼容、原 `data.messages` 与实际 `framework_messages` 完全一致，以及关闭saver后读取原件不发新请求。自动摘要八参数覆盖四传输×流式/非流式，核对两次独立调用/原件、根预算20 Token、UI仅主响应，以及“完整固定身份历史＋原主响应”的全部native消息逐字段相等，不忽略历史AI消息。`test_native_stream_performance_facts.py` 用相同协议样本验证固定SDK读取、截断/缺EOF/多请求/损坏capture的未知结果及安全诊断。callback并发单测只证明两个捕获observer隔离，不替代完整多图/子代理并发验收。

`test_framework_branch_stream_performance.py` 进一步运行真实官方图/SDK和PG/Redis/RustFS：四协议各派发两个当前配置的 `code-review-researcher` 分支，本地HTTP屏障要求两个子请求同时在途，返回不同正文和3／5输出Token，核对四次调用根账本42 Token、两个不同分支身份、原件及UI只包含主正文。主图保留固定输入、两条原AI响应及两条正确配对ToolMessage，原AI字段与response原件逐字段相等；不把子代理正文从原生ToolMessage中删除。另以两套独立session/binding/checkpoint/账本同时执行两个根图，跨四协议组合核对不同正文/计数/原件不串流，读取原件不重发。屏障证明指定两个请求重叠，不是定时sleep推断，也不是多Worker或真实供应商容量测试。当前尚未组合验证子分支摘要、规划工具与子代理全部轨迹及并发故障恢复，不能将这八项作为全部认知图验收完成。

`test_ai_stream_metrics.py` 验证批次分位/独立窗口、去重冲突、零值/未知/不完整、数值/格式/隐私边界和报告判定。`test_ai_stream_metrics_live.py` 将四真实官方SDK的loopback流式结果，从原RustFS response交给原性能模式分析/报告入口，再保存真实隔离PG指标并以新runtime只重试原报告保存；后续无模型/负载runner，无新增HTTP/文本/预算。此为报告消费集成，不能冒称已具备AI逐级负载Runner或生产计划审批闭环。

`test_ai_stream_load.py` 在真实PG／Redis／RustFS及四官方SDK的loopback服务上验证1→2阶段并发、三份原响应测量／根预算、重复workload不重发、配置／runtime漂移、HTTP失败、第二阶段截断／缺usage／预算不足，以及第二阶段两在途请求取消。HTTP屏障证明指定请求真实重叠；取消后核对原attempt状态和无遗留负载任务。另有冻结请求隔离与非法阶段输入测试。它不证明正式项目目标授权、审批计划、跨进程负载恢复或真实供应商容量。

`test_ai_stream_load_tool.py` 将上述真实SDK负载置于实际官方图／HITL和应用审批提交／领取／RuntimeService.resume_framework_approval之后，验证PG冻结输入、原生人／AI／工具／AI历史、决定送达／应用证明、原ToolJob返回观察、RustFS工件与全字段终态重放。认知图模型为控制模型，负载目标为自有loopback；审批和工具存储为真实PG，模型负载仍使用官方SDK／原根预算，不称真实供应商或正式业务项目。另覆盖拒绝／漂移零请求、上下文／冻结身份拒绝，以及工件交付OSError后原journal恢复而无新请求。

Job诊断导出仅保留明确的非权限metadata：binding／执行来源ID／活动与返回观察，不导出execution_owner_token；错误隐私测试以单元Jobs替身和无模型runtime检查完整异常链，不冒称真实供应商或审批权限验收。原响应／工件字节和诊断Job投影分别保存，不以脱敏后的诊断快照替代原对象完整性证明。

`test_ai_stream_load_download.py` 在同一实际负载／审批后通过原ASGI下载路由读取RustFS原件、用会话HTTP入口创建另一个真实会话验证404，并在导出原字节后只改写本fixture自有工件的同尺寸内容，要求409；原件／损坏件／响应状态均保留。模型response原件不改写。它没有运行部署认证中间件或浏览器，不冒称完整UI／跨用户权限验收。

`test_ai_stream_frozen_case.py` 使用真实PG／MySQL目录、草稿评审启用服务、原计划／套件冻结和RunItem领取，证明四协议中单独获批的5请求计划不能替换评审版3请求；引用可在新版本启用后仍消费已领取旧版，原件case_source与版本／领取快照一致。14种引用／归属／缺源负例通过同一纯解析器验证。规划模型与认知图模型为控制模型，SDK负载与存储真实。本测试把实际领取后构建的上下文交给受控注册的消息审批实例，不是ControlledCaseExecutor双租约Worker，不结算或冒充完成正式RunItem；此边界明确保留。

`test_ai_stream_controlled_case.py` 进一步将实例级严格引用面冻结到原正式输入，四协议各跑批准／拒绝：实际官方图与SDK、真实目录／PG／Redis／MySQL／RustFS，原ControlledCaseRuntime／Executor、双owner、审批停车／提交／新物理owner继续、原Session finalizer／Assessment／原子settlement。批准仅执行领取旧版3请求，即使新5请求版已启用；拒绝零负载且正式blocked。正式断言引用原ToolJob完成样本数，原生人／AI／工具／AI全部字段与应用消息一致，工件来源／阶段计数一致，两次原delivery确认不改变账本、ToolJob或正式结果。另有路由替身单测和实际Responses DTO参数映射的响应器单测，不与真实链证据混称。这里直接调用原Worker端口于同一测试进程，规划、模型配置解析和供应商回复受控；没有Redis独立Worker投递／强杀或真实供应商，阶段报告／冻结AI SLA仍未验收。

`test_ai_stream_case_worker.py` 进一步用原正式admission产生真实PG outbox，再由原relay送入UUID隔离Redis stream，原RedisTaskWorker／Dispatcher完成初次双owner执行、审批停车／ACK、正式审批受理及继续。四协议各覆盖批准、拒绝和正式结算提交后runtime返回边界的ConnectionError；后者保持原pending而非死信／重新执行。关闭所有正式writer开关、禁止Runtime／图／模型／Runner／资源领取后，原Worker仍可重领并只读确认已提交结果，额外初次／审批delivery重复确认也不改变完整PG事实及原checkpoint表hash。批准消费旧版3请求／总5调用50原生Token，拒绝零负载／总2调用20 Token，原Session快照的完整framework_messages与原结果资产一致。

批准样本会暂挂自有HTTP的首个SDK响应，观察原资源租约和原双owner续期均实际成功两次后才释放，证明负载在途时原monitor工作，不调整租约。该人工屏障影响观测TTFT／耗时，仅用于续期契约，不能据此测供应商性能。配置／规划／供应商回复仍受控；真实Redis Worker与SDK都运行在同一测试进程，不冒称独立进程部署、Worker强杀、发送结果未知或返回前强杀恢复。本测试不新增产品调度层、生产注册或发布权限。

这些证据没有覆盖真实供应商性能、完整系统级并发 Token 吞吐、TPOT/逐 Token 到达、正式性能模式AI计划审批／负载生产闭环／冻结SLA、框架图的全部 native stream 路径或 E4。完整方案中的这些出口仍保留，不能用本字段或 loopback 时长宣称阶段完成。

## AI负载独立进程故障验收

`test_ai_stream_case_process.py` 以原PG outbox／Redis投递和正式审批等待为起点，通过新解释器重建原审批Worker／Dispatcher／双owner／图和SDK领域端口。子进程只借用父fixture的UUID隔离表、checkpoint与对象；端口装配不复制调度／恢复规则，清理属于父fixture。测试不加载生产main／CLI，也不开放生产AI schema或writer。

三个故障窗口分别检查：首个SDK负载HTTP已到达但无响应结算；三次SDK负载已完成且原Runner已返回真实测量、ToolRuntime尚未保存返回观察；正式原子结算已提交但Redis ACK未发生。前两者应保留running ToolJob／无返回观察、无正式结果及原pending，不得从模型completed或原件存在推断整个工具可重跑／已完成；首种模型调用仍为invoking，不能把它谎称为已标记unknown。最后一种以原RunItem checkpoint v13 settlement及唯一结果为证明，通用任务result_payload不承担该回执。

新reader不配置供应商或业务Runner，关闭正式writer且禁止领取／执行后，通过原投递链只读确认确切已提交结果，或将未返回操作保留待对账；完整业务／审批／工件／outbox／模型／原生checkpoint事实hash保持不变。原模型调用数／Token、旧评审版本、四条原生消息与应用投影逐字段核对。首种保守计入原Token预留，不能因未获得usage退回预算。新进程重复只读消费不是失租观察、unknown分类或主动对账准入的替代；这些后续出口仍保留。正式结果passed只来自固定有限样本数断言，不能用这些loopback／故障注入时长验收AI容量。

## AI负载失租观察与原结算准入

`test_ai_stream_recovery_process.py` 在前两种真实强杀原件上继续测试：用原DB时钟等到Session／物理owner／正式item原租约失效，不改写过期时间；随后新进程按main.py的既有方式装配完整执行／审批端口、ControlledCaseSettlementRecovery及按本次capabilities创建的ControlledCaseResultReader。仅测试实例显式打开现有失租观察／结算准入能力，生产开关不变；实例仍具有原图／SDK／AI Runner，但对不允许的领取／执行调用设置显式失败哨兵。

第一投递只能将同一物理task／attempt及原owner记录为recovery_required／execution_owner_expired，保留execution_returned=False的一次原事件。正式RunItem与attempt、合法等待checkpoint v7全部字段、审批／决定、ToolJob／工件／返回观察、根模型台账及原生checkpoint不能因此变化。模型invoking不由该任务失租观察器改写为unknown，已结算模型也不退回预算或补造工具结果。

结算准入使用同一原reader：v7是已知等待格式，尚无Runtime结果／Assessment，不能作为结算源。即使实例拥有结算writer资格，也必须可检索地拒绝新case_settle／outbox；pending保留且不进入死信。第二新进程重复投递只核对同一已分类事实并再次拒绝，不能产生第二次失租事件／物理attempt／模型或负载调用。测试同时保留原完整Assessment可合法结算的既有正例，避免把一律拒绝当作恢复正确。

该证据仍由本地受控供应商回复、真实存储与独立测试进程产生，不能代替真实main／CLI部署、实际供应商操作查询、未知工具输出重建或完整图内恢复；没有原ToolJob终态或完整源资产时仍需后续对账，不自动重跑负载。

跨层回归另用原审批失租Memory用例检查合法源资产读取：要求all_rows_verified的正例显式注入既有确定性embedding替身，实际Observation批次与冻结Turn请求逐批核对，PG行和持久嵌入／行回执沿原链。缺embedding配置独立要求embedding_configuration_unavailable且只读不补发；首行回滚时schema2的running execution及已完成embedding回执仍必须保留，不能伪造execution=None。该fixture端口不代表真实embedding供应商验收，不能以修改预期掩盖配置缺失。

## 项目隔离的SDK测量历史仓库

PerfMetricsStore新增save_ai_stream_report(job_id, measurement=原字节, project_id=正式UUID)与list_ai_stream_reports(project_id=..., plan_sha256=..., limit=20)。写入在同一事务只读锁定原Session项目及真实终态ToolJob，不接受caller拼造的Job／环境project／自由文本名。原测量字节必须匹配Job中唯一ai_stream_load_json工件的SHA和大小，文档／绑定／Job／冻结负载引用、case_source及原报告指标／结论须一致；统计与结论复用原Parser／Builder，不重新计时或调用SDK。返回观察保留其原hash引用；它不声称交付后的整个payload仍等于交付前hash，也不授予恢复／正式断言权限。

既有指标表增量添加source_kind TEXT NOT NULL DEFAULT 'http_engine'与source_json JSONB NULL。旧行只补这两个已知默认字段，不重写旧metrics／项目归属，不根据含AI指标猜测历史来源。原HTTP写入／历史／基线明确限于http_engine；旧HTTP writer不能接管SDK主键。SDK记录使用source_kind=ai_stream_sdk、engine=python_sdk、backend=python、target_url=NULL；这是指标仓库的来源分类，不扩展HTTP PerfRun／EngineKey。run_id为原ToolJob.id，plan_id为原负载plan_sha256；正式TestRun／计划／RunItem／版本另由case_source追溯，不混同两种计划／运行身份。source只存Job／Session／Turn／binding、workload／计划摘要、原测量SHA及返回观察hash和可选固定来源，不存请求正文／endpoint／凭据。模型配置追溯原冻结计划，不从测量猜provider或版本。

SDK行以原Job主键插入；冲突不覆盖，只有全部规范记录一致才确认成功。提交回执丢失后可用相同原件确认，不能因False或异常重新执行负载。记录中的status和起止时间属于原ToolJob交付／生命周期；测量窗口／TTFT／Token统计仍来自原指标，不将Job墙钟冒充SDK耗时。按项目和可选计划摘要查询；SDK baseline标签保留原有限probe观测语义，不是冻结AI SLA，也不会被HTTP get_baseline消费。

本入口当前由受控正式链验收显式调用，尚未接入生产派生写入／公共历史路由。原ToolJob、返回观察和报告工件不修改，原metrics_persistence=not_configured仍按原输出保留；索引存在不等于原报告已被改写为saved，不新增恢复或调度层。旧制品读取新列／新来源的E4兼容仍待验收。

## 原报告服务的显式SDK索引消费

ReportService.index_ai_stream_history(session_id, tool_job_id)从原持久Session／ToolJob读取来源；caller不能传入测量字节、项目或自造报告。Session与Job身份必须匹配，项目取自原Session；原Job必须是performance-test-runner的completed／partial SDK负载，且有唯一RustFS测量引用。明确的来源形态错误返回failed／retryable=False，缺失或跨Session的源返回安全KeyError。当前入口只消费既有SDK测量的RustFS原件，不增加任意本地文件／URL读取或fallback。

原对象读取经ArtifactStorageService.read_object_uri，原SHA／大小／来源与指标核对仍唯一归PerfMetricsStore及§494投影。显式返回ReportHistoryIndexResult，含tool_job_id、source_kind=ai_stream_sdk、status（saved／failed／not_configured）、retryable和可选reason；这是本次派生索引写入回执，既不是原报告的metrics_persistence，也不是查询所有历史状态的接口。只有仓库明确返回True才确认saved。对象读取或写入未确认返回failed／retryable=True／history_index_unconfirmed；可能已提交，重试必须用同一动作重新读原件并确认同一行，不能重发模型或负载。取消继续抛出CancelledError并记录安全动作日志，不转换为saved或普通可重试结果。

该动作只依赖Session／ToolJob／对象／指标仓库，不接收图或Runner；服务重建与并发重复消费复用同一投影和幂等SQL。报告GET仍只读，原Job／报告／返回观察／工件及其metrics_persistence保持原值。默认ReportService和当前containers.py没有装配索引／对象端口，合法来源的显式动作返回not_configured；没有新增公开路由、自动writer、后台调度或生产启用。生产兼容领取／能力路由、对外索引状态消费和完整E4仍需单独验收。

## SDK正式执行能力与制品格式清单

FrameworkWorkerCapabilities追加ai_stream_load_available=False；字段位于既有构造参数之后，保留其原位置语义。它声明Worker具备SDK领域执行端口，不是审批、根预算或目标授权。普通controlled_case执行开关不会顺带开启SDK能力。require_case_tool_execution复用原冻结图的performance-test-runner／ai_stream_load_ref工具面与评审case步骤中的ai_stream_load_plan作正向识别；HTTP参数、其他工具面、单独的无对应SDK面JSON字段不据此要求Runner。数据格式可读不能替代该执行能力。

原prepare_case_claim在queued／waiting_resource／claimed可能产生执行owner的路径检查该规则；原审批continuation在实际queued领取、创建物理Attempt或轮换双owner前检查同一规则。缺能力用TaskDeferred(framework_ai_stream_load_unavailable)保留队列和原库事实；不改原命令／任务类型，不新增调度或fallback。running任务的失租观察以及终态原件／结算ACK沿既有只读规则，不要求SDK执行能力；require_case_input_format及lock_case_delivery仍不因新flag授予或拒绝执行。

现有source-release PROBE按归档源中确实存在的ai_stream_performance_material_schemas导出ai_stream_performance_materials，内容为原AIStreamLoadPlan、AIStreamLoadReference和ReportHistoryIndexResult的JSON schema；只是格式清单，不包含测量／请求值，不另造统计或版本。历史归档没有该模块／函数时保持其原清单，不补写旧归档、不升级manifest或运行时绑定。当前源码探针与真正已提交制品的归档／恢复属于不同证据；当前制品注册、旧Worker对新引用的实际隔离和部署装配须分别验收，不能仅凭新flag或源码探针宣称E4完成。

## 确切源码制品的SDK读取与领取验收

test_ai_stream_release_compatibility.py固定§495（1322142078763c7021247c29e485f8a7a38a4838）与§496（f9df42068902a377f0df4ccd9ddbb475036f5655）两份已提交源码，不随HEAD前移替换历史样本。沿原archive_release／restore_release校验每个源文件／归档摘要、实际环境及JSON schema。两者运行时版本与依赖锁／实际依赖相同，但制品引用不同；旧归档没有新SDK能力字段与格式清单，新归档的SDK能力默认关闭。恢复目录中新解释器以-I／-B导入全部src模块，确认来源在归档内，并用§490原测量fixture完成同一SDK历史投影；不把该fixture的构造Job当成PG来源身份验收。

真实正式链在首次冻结binding前写入已验证的当前已提交生产者制品引用与其实际lock摘要，本轮实际HEAD为§496；后续不修改原绑定／输入。固定§495／§496库存样本保持独立，未来HEAD前移时为实际生产者另建不可变制品，避免把新代码误称旧版或覆盖历史样本。四协议的正式图／SDK／RustFS链在当前工作区执行，其src经from_release确认等于生产者归档；领取／ACK子进程从旧版及生产者恢复目录启动，复用原RedisTaskWorker及原审批continuation／settlement reader。旧制品对新绑定因framework_release_artifact_unavailable延迟领取，新制品无SDK执行端口则因framework_ai_stream_load_unavailable延迟；同一消息／retry_count=0／pending1与PG完整事实保持，无新物理Attempt或dead letter。原显式SDK端口完成后，新制品关闭全部创建／执行能力只读ACK同一投递，重复投递回执相同、PG不写、无新图／SDK调用。

这些是实际源码归档／恢复、同解释器依赖环境、独立进程与真实PG／Redis投递证据；归档子进程没有模型或Runner，仅测试延迟领取与终态ACK。它们不代表归档Runner整链执行、独立依赖安装、真实main／CLI部署、真实供应商／目标、跨库一致备份恢复或完整E4。默认生产registry／装配／开关保持原值；原Turn必须携带正确制品引用，不能据本测试给未绑定历史任务推断制品身份。

## 显式SDK执行配置与原报告索引动作

§498在原有默认关闭行为上增加两个独立配置，取代前文“当前containers没有装配端口／没有公开路由”的现状描述；前述历史验收范围不变。

| 配置 | 默认 | 前置条件与职责 |
| --- | --- | --- |
| `deep_agents.ai_stream_load_enabled` | `false` | 需要原`controlled_case_execution_enabled`及其已验证制品、checkpoint、工具治理；仅装配原PerfRunnerService领域端口和声明SDK执行能力。停止新Turn受理不自动关闭这个执行端口。 |
| `deep_agents.ai_stream_history_enabled` | `false` | 需要实际制品预检与可用RustFS；给原ReportService装配原PerfMetricsStore及对象端口。可在图、checkpoint、SDK执行与新受理全部关闭时保留派生索引写入。 |

环境变量沿现有Settings嵌套规则为`DEEP_AGENTS__AI_STREAM_LOAD_ENABLED`和`DEEP_AGENTS__AI_STREAM_HISTORY_ENABLED`。没有默认配置修改、依赖升级、生产路由开启或自动writer。实际main在原模型根策略安装后，向原ToolRuntimeService提供共享模型、ToolJob和对象端口的SDK Runner；原CLI环境配置与显式制品参数沿同一能力规则。启用SDK时原performance-test-runner的模型可见schema仅增加`ai_stream_load_ref`，完整计划仍从已评审冻结版本解析；普通HTTP性能工具schema和默认registry不变。制品preflight仍校验实际完整源码、环境和格式，不以配置布尔值替代可运行制品。

显式动作`POST /api/v1/reports/sessions/{session_id}/jobs/{tool_job_id}/ai-stream-history`复用原API鉴权与§495来源校验，不接收调用者提供的测量、project_id或替代计划。未配置返回404且不读来源；Session／Job不匹配返回404。来源无效返回`failed/retryable=false`；写入未确认返回HTTP200的`failed/retryable=true`，只有仓库明确确认才返回`saved/retryable=false`。响应使用原ReportHistoryIndexResult，是本次派生索引动作的独立回执。原报告、Job、工件、观察及`metrics_persistence=not_configured`保持原值，GET不写库。重复或确认丢失后的重试重新读取同一原件、确认同一幂等行，不执行图、模型或Runner。

配置单元替身、真实SDK原报告经鉴权ASGI动作、实际main／CLI启动和归档Runner执行是不同证据。§498的实际测试与未完成出口见实施记录；前端回执展示、完整部署／备份／排空／E4和真实供应商仍须分别验收，不能据新增配置或路由宣称完成。

## 恢复源码中的真实装配验收边界

§499的test_ai_stream_main_composition_live.py从真实已提交HEAD归档恢复，独立解释器以-I／-B运行ai_stream_main_composition_ports.py；生产src导入必须全部来自恢复目录，原安装验证器仍核对同一制品、依赖和格式。default／load／history／both四配置分别经过原main lifespan、原CLI `_run`环境配置分支与显式制品参数分支，检查共享原模型策略／ToolJobs／对象、能力／schema及历史端口；没有AppContainer、生命周期或队列替身。新受理与submission policy均关闭；history-only还关闭图／checkpoint／正式执行。CLI真实空队列connect／run_once／close，HTTP只验证空列表、关闭动作及不存在原来源的404，不生成或索引新的业务测量。实际测试结果见§499，不将测试定义本身当成通过结果。

该证据使用同一已安装Python与依赖，覆盖确切恢复源码的装配与生命周期；没有执行归档版SDK负载、真实供应商或业务目标，没有独立安装依赖、修改生产开关或完成跨库备份／灰度／排空。§497固定两历史库存与当前生产者制品仍分开，前移HEAD不能替换固定库存或把新源码标成旧版。

## 报告中心的显式索引与独立回执

§500为ReportListEntry增加可缺省的`ai_stream_history_action`，默认null。只有历史端口已配置、当前正式项目的性能报告已就绪、最新已完成／部分完成Job与原SDK测量artifact同源时才声明动作；内容为原`session_id`、`tool_job_id`和固定`source_kind=ai_stream_sdk`。它是列表动作提示，POST仍按原来源／项目／摘要严格校验；GET不读取对象、不写指标或执行Runner。历史客户端可忽略此新增字段，旧缓存或旧服务没有该字段时前端不显示动作。不能依据SDK风格摘要或原报告的not_configured自行推断当前服务具备写入能力。

报告中心复用原sessions API／HTTP错误处理和鉴权代理，仅点击“保存到性能历史”发起原POST；不提供调用者project、测量、替代Job或计划。独立面板按Session／Job身份隔离，单次请求未结束时阻止重复点击；只有同一Job／source_kind的`saved`且`retryable=false`回执显示“本次已确认保存”。原报告、metrics_persistence、等级、测试结论和缓存报告内容不被改写；回执不进入报告缓存、不充当跨页面的实时索引状态查询。

未确认的写入／网络失败显示可显式重试，重试仍为同一原件；401／403、404／未配置和不可重试的来源拒绝分别显示可见提示。请求失败不输出原异常正文或凭据，不自动重试。切换Session／新Job或离开面板后，旧响应不能污染当前报告。初次打开、GET、刷新及切换报告均不自动索引；保存成功不代表性能SLA或正式用例通过。

§500测试区分HTTP／DOM替身、原真实官方SDK／PG／RustFS原件消费和实际Chromium运行原ReportsView。浏览器仅使用隔离ReportsView host、原Vite鉴权代理与报告API，不代表完整App/main部署、归档Runner执行或真实供应商；最终命令与实际结果见原实施记录。默认生产历史／SDK执行开关仍关闭，完整逐模式E3／E4出口保留。

## 确切归档源码参与正式SDK执行

§501的独立进程以-I／-B先加载恢复目录中的src，再运行工作区提供的外部正式用例验收夹具。源码oracle逐个核对实际src导入位置及其清单大小／SHA，验证原PerfRunnerService类／handler来自恢复目录；父工作区真实导入作为混源阴性样本必须被拒绝。manifest经原verify_release读取，安装能力仍经原from_release／from_configuration校验；恢复目录不额外补写manifest或.env，外部配置沿原独立CLI的child_environment传递。

原冻结正式审批Harness的SDK端口由原显式配置工厂提供，仍使用同一模型根策略／ToolJobs／RustFS及原ToolRuntime handler。批准分支执行原有限SDK负载，原终态ACK与重复确认不重跑；拒绝分支即使具备SDK端口也不能执行负载。批准后还将SDK／图执行关闭、仅保留历史配置，经原ReportService工厂两次确认同一原件索引。真实结果与中间失败见§501，不据测试定义宣称通过。

该范围补充“归档子进程只读／仅装配”的历史证据：生产src在恢复目录，图、SDK与领域Runner实际执行；规划／供应商回复和单审批装配仍为既有验收夹具，依赖为同一已安装环境。没有声称完整生产main／CLI业务链、独立依赖安装、真实供应商／目标或完整E4；工作区测试夹具不属于发行制品，也不改变原冻结绑定／输出或默认开关。


## 真实main／CLI与完整报告App的SDK验收边界

§502新增test_ai_stream_production_cli，使用已提交HEAD的真实归档／预检绑定，在独立测试存储及loopback环境启动原main Uvicorn与原TestRun／Agent v2 CLI。公开API创建正式project_id、用例草稿／评审／启用、计划及冻结运行；原待审批、专用审批入口、ToolJob、模型账本、Assessment与settlement保持唯一生产链，不替换AppContainer／Runner／队列／存储。供应商回复为受控本地OpenAI Chat，不能代替另外三协议的主入口验收或真实供应商质量／SLA。

正式attempt的checkpoint13经原codec验证，原producer身份用于原read_native_terminal_original在同一PG连接只读物化精确终态；完整消息须分别等于原Runtime资产与SessionSnapshot的官方序列化，不忽略messages、时间或元数据。原TestRun终态PEL和审批重复投递经实际CLI仅ACK，不重复调用图／SDK或产生第二份正式结果。批准后的显式历史API与真实生产build／App／router／Chromium消费同一原Job动作，回执独立于原报告；拒绝没有负载／索引动作。命令与实际通过／失败范围以§502为准，不以测试定义本身宣称通过。

根策略预留沿现有保守canonical envelope UTF-8字节算法，不能将max_tokens配置直接理解为供应商收费Token。完整图schema及原ToolJob输出超过100,000预留的新样本使用与既有主入口一致的1,000,000测试profile；它只证明该配置下的行为，不代表10万上限可完成或提示词体积已经优化。开关只在隔离测试进程环境中启用，默认生产值保持false。独立依赖安装、四协议主入口全部组合、真实供应商／目标、冻结AI SLA／持续容量及完整E4仍为独立验收项。


## 原预算拒绝的安全日志字段

§503沿原ContextFormatter安全标量白名单保留`model_attempt_id`与`budget_kind`。原framework_model_budget_rejected仍由PostgresFrameworkModelCalls的准备／发送拒绝路径记录，binding_id连同原模型attempt和calls／tokens／deadline类别可检索；日志不改变预算、拒绝结果或原账本，也不是发送许可或结算证明。其他生产路径已有同名安全字段可由同一formatter呈现，不把任意extra／请求／响应正文或owner凭据扩入白名单。非标量仍显示`<unsupported>`，不格式化对象内容。实际红绿与跨层结果见§503，原§502失败记录保持不变。


## 四协议真实主入口矩阵的证据范围

§504在§502同一test_ai_stream_production_cli扩展OpenAI Chat、OpenAI Responses、Anthropic Messages、Gemini GenerateContent的批准／拒绝组合。每项公开API规划、原正式领取／审批、原图／SDK／领域Runner、原生终态读取／完整消息比较、Assessment／settlement、终态原投递及重复投递均沿原main／CLI。每个批准样本均用真实生产build的完整App显式确认同一Job历史索引；拒绝没有负载或索引动作。不用另外协议的绿色替代本协议，不把图Harness或单独配置预检当成真实主入口。

本地provider按各原生HTTP格式解析system／user／ToolMessage，生成原计划短ref与引用原工具输出call_id的回执；四协议分别保留原官方路径及协议结构。provider不访问内部数据库／原生checkpoint，状态与证据由产品链路产生；回复及业务内容仍受控，不能代表真实供应商、容量／冻结SLA、故障恢复组合或完整E4。§502／§503的历史验收及其提交版本仍独立，最终通过／失败以§504命令和原件为准；生产默认开关不变。

## 原子返回与双owner心跳

§505区分原子等待／再次等待／结算已经提交，与仍在执行的续租。`renew_framework_execution`在原Session行锁内读取同一物理task／session／attempt_id／attempt_no／worker／lease_token和完整runtime_binding；仅匹配行已为`completed`时，记录安全标量事件`framework_execution_renewal_closed`并返回`false`，不写租约或任何业务／原生事实。它只表示没有续租，不能证明成功、授予ACK或重新执行权限。

原Dispatcher收到`false`后，仍须用原同scope回执reader读取完整原件，核对原attempt／owner_epoch／binding_fingerprint后才结束monitor；未知、缺失、漂移或其他attempt的回执不能成为正常完成。未匹配的物理身份与活跃执行继续使用原`assert_runtime_owner`、双租约及锁后新数据库时钟；真实失租仍拒绝，不续活终态，不降级权限日志或新增恢复分支。正常执行和审批返回共用这个心跳入口，公共SessionService的非受控续租路径保持原契约。

§504已通过样本中重复owner拒绝的实际发起者经外部栈观测定位为原heartbeat进入live fence；本条不解释历史自然短租约或其他来源的拒绝。红绿、真实锁竞态、失租负例、跨层和独立main／CLI的实际验证以§505追加记录为准，不能从事件名或测试定义推断完成。

§506在原SDK主入口测试读取已退出的两个原Agent CLI stderr：合法返回不得出现两种live owner拒绝事件，观察到的`framework_execution_renewal_closed`必须对应原task／binding、`completed`和`automatic_replay=false`。安全计数作为`returned_owner_heartbeats`写入该测试私有结果，不新增产品API／DTO。监控可能在下次心跳前取消，日志零条不能替代或否定原数据库／scope证明；完整原生消息、账本、settlement及重复ACK的原断言仍是主oracle。历史日志重放的目标失败与确切新提交的实际main／CLI验收分开报告，不因日志计数或旧版绿色推断全系统完成。

## 冻结的AI逐阶段SLA

§507扩展前述“当前SDK只有probe／尚无AI SLA”的能力边界。`AIStreamLoadPlan.sla`为可选、不可变的`AIStreamSLA`；未设置时不序列化，旧方案指纹、version1测量与probe行为保持。SLA进入原计划指纹、固定用例版本与短引用，不接受批准后的替代阈值，也不从当前活跃新版本重新取值。SLA只描述验收条件，不能授予SDK调用、审批或恢复权限。

SLA schema_version=1要求显式`min_samples_per_stage>=1`及至少一个阈值。可选上限为`max_ttft_p95_ms`、`max_ttft_p99_ms`、`max_response_total_p95_ms`、`max_response_total_p99_ms`、`max_error_rate`；下限为`min_completed_output_tokens_per_second`。时间单位ms、错误率为0–1比例、吞吐为token/s。数值严格、有限且非负；上限等值与下限等值均达标，0和缺失区分，未知字段／版本拒绝。未配置阈值从首次冻结开始省略，不靠后续投影增删字段来凑相等。

原Runner仅在方案携带SLA时将既有`ai_stream_load_v1`容器中的内部测量`schema_version`写为2，并保存完整规范SLA；version1不能带SLA，version2必须带有效SLA。原Parser继续从原样本／原阶段窗口重算统计和核对缓存，不新算一套测量。唯一ReportBuilder对每个阶段分别比较，输出`run_intent=regression`、`SLAResult.scope=ai_stream_stages`及具体阶段指标路径；不会用总体均值掩盖某个高并发阶段。Token吞吐始终为该阶段有效完成输出Token除以原完整观测窗口，保留`completed_measured_requests`范围标签，不当作服务端生成能力、收费Token或每请求速率均值。

有效完成测量数量不足、所需TTFT缺失、unknown／部分测量、停止或未执行阶段均保留缺口，不能pass；可确定的阈值违反优先返回fail，否则缺口为inconclusive。没有SLA仍probe／baseline，HTTP SLA不能变成AI回归证明。原JSON、Markdown、HTML共用同一判定／指标映射，显示被冻结的实际阈值和最少样本；scope缺省不序列化，不改变旧HTTP结果字节形状。

§1230 每个阶段和结算窗口分别使用自己冻结的最少样本数。有效完成数达到下限后，已配置的分位阈值还要求对应指标有足够的有效观测。仅部分完成请求有文字时，TTFT P95 与 P99 共用一个 `ttft_ms.count` 缺口，不能借用无文字请求或其他窗口的样本。无文字完成请求仍可贡献总耗时及有效 Token。完成数本身不足时保留原 `measured_complete_count`，完全没有分位值时保留原具体分位缺口。历史重算拒绝与原裁决矛盾的报告，不更新已有结果。

历史投影沿同一原测量重新调用Parser／Builder，除原Job／对象字节／固定来源／指标外，必须核对原`run_intent`与完整`SLAResult`，不能把调用者改写的pass或意图存成历史。登记的发行格式包含带SLA的load_plan、load_measurement和sla_result；旧制品、独立依赖／真实供应商／持续容量／完整部署的证据仍分开，实际通过范围见§507。正式用例必须引用其固定验收期望和原`SLAResult.passed`，由原deterministic Assessment裁决；模型的passed文本不代替证据比较。

§507的正式 main／CLI／App 证据仍使用受控本地provider和实际PG／MySQL／Redis／RustFS；它证明冻结SLA在原生产装配、审批、SDK阶段、Assessment、结算、重复ACK、历史动作和浏览器显示中的投影一致，不证明真实供应商、持续容量、TTFT SLA上线阈值或完整E4。默认SDK开关继续关闭，SLA缺省保持旧probe／baseline语义；任意模型文本未附固定期望时不应被当作SLA证据，后续需继续补更广的正式用例／质量门覆盖。

## 正式用例的服务端 SLA 裁决（§508）

固定正式用例的 `ai_stream_load_plan.sla` 本身就是验收条件。原 Assessment 的普通、逐项与事务内入口共用 `_assess_loaded_steps`，为该项所有已归属的性能 ToolJob 自动追加 `method=server_sla` 检查，不由模型决定是否引用。模型省略 SLA 检查或用 semantic 声称通过，都不能覆盖原测量失败；旧无 SLA 用例维持原回执语义。

服务端沿原固定动作解析器核对引用／完整上下文，沿原 Parser／ReportBuilder 重算原 `raw_metrics`，并核对计划指纹、冻结阈值、阶段安排、固定来源、完整 metrics／SLAResult／意图和 verdict。没有可用测量或原判定 inconclusive 时不能通过；原投影漂移显式拒绝并记录原因，不向模型请求重做业务。自动使用的 Job 同样进入原 Verification、正式结果证据和工件清单。

原本显式声明的业务检查仍逐项评估；服务端 SLA 通过不代替其它业务断言。没有新增 Runner、恢复分支、发行格式、公共 DTO 或默认启用权限。实际红绿、当前源码 main／CLI 与剩余环境出口以实施记录 §508 为准。

需求正文候选保留 `server_sla` 原检查及其三态、原工具 observations；显式需求关联核对固定版本的 SLA 快照，并沿同一测量投影器重算实际 Job，原检查必须完整相等。未执行／缺测检查不能据以确认需求通过。旧 deterministic/model 核验、固定结果哈希与客户端只提交引用的契约保持。

## 有限持续阶段（§509）

`AIStreamLoadStage.duration_seconds` 为可选、严格正有限数；缺省不序列化，旧冻结方案字节形状和指纹保持。设置后 `requests` 是该阶段可启动的请求上限；原 Runner 在声明的并发位内即时补充已完成请求，不等待整波最慢请求。持续时间进入原方案指纹、评审版本与审批引用；它不增加根调用／Token预算或改变 owner、截止、未知请求与取消权限。

持续阶段仅在到时停止新派发并收齐原在途结果后可 completed；提前耗尽请求上限为 stopped/request_limit_reached，不靠等待补足时长假装完成。不可确认样本立即停止补位，保留其它已启动样本，结束为 sample_unconfirmed；显式取消继续传播并排空所有原 SDK 结算，原 unknown 不能重发。观测窗口包括本次全部原 SDK／治理／证据和收尾耗时，完成输出吞吐仍是有效完成 Token 除以该窗口，不是服务端生成速率或所有模型的系统容量。

只要方案含持续阶段，原 `ai_stream_load_v1` 容器的内部测量使用 schema_version=3，保存完整 `stage_plan`；SLA仍可选。阶段另外保存 `duration_seconds` 和 `termination_reason`。Parser核对冻结阶段、数量上限、持续时间／结束原因／状态及原样本重算结果；未持续到时间的阶段不能 completed，缺阶段不能 pass。未启动计数仍是上限减已尝试；已完成持续阶段的未使用上限不算缺失工作，stopped／缺测仍沿原SLA三态处理。Markdown／HTML显式展示持续时间、请求上限和结束原因。

正常执行、正式 server_sla 与 history共用这些原解析／裁决规则；inline history及正式Assessment还核对原完整stage快照，不能将持续方案降为有限请求报告。新格式进入原发行清单和源制品身份，旧无持续阶段的version1/2与固定归档保持原契约；当前读者可读新旧格式，不代表旧制品能执行或理解version3。短时本地受控供应商验证不等于长时间稳定性、真实供应商极限或完整系统吞吐验收，实际通过范围以实施记录§509为准。

## 冻结结算完成窗口（§510）

`AIStreamSLA.window_seconds` 和 `min_samples_per_window` 可选且必须同时提供。窗口长度须严格正有限数，样本下限须严格正整数；缺省不序列化，旧无窗口SLA形状不变。两者进入原计划／评审／审批指纹，不增加派发权限。开启窗口时原Runner将测量标为schema4，保存完整stage_plan和每个原样本的阶段相对 `started_ms/completed_ms`；时间覆盖原受治理SDK调用与证据结算，不是供应商内部生成时钟。

Parser从原样本和时间位置重算每个阶段的固定不重叠窗口，不接收调用者缓存的windows。窗口从阶段0开始，内部边界上完成的样本归下一窗口，原最后EOF恰在边界时归最后窗口；每个样本计一次。长请求按完整请求耗时进入其结算完成窗口，不能因为请求跨窗口就丢弃TTFT或裁短耗时。窗口吞吐为该窗口内已结算的有效完成输出Token除以窗口宽度，标签 `completed_measured_requests_by_settlement_window`；空窗口输出0，但没有样本不能据此通过，未知／缺usage仍保留。它不表示该窗口内实际生成Token数、TPOT或服务端系统总吞吐。

时间必须覆盖全部原样本，身份唯一且相符、非负有限、有序、不越阶段EOF、原HTTP总时长不能超过其受治理调用跨度。小于该原窗口浮点时间可表示精度的窗口配置明确拒绝，不截断或伪造时间。连续空窗口以精确index／window_count／起止压缩，全部窗口数和空缺仍保留；有样本窗口各自独立，报告体积随实际样本和非空窗口增长。没有静默丢弃尾部窗口或长空区间。

唯一ReportBuilder同时判整阶段与每窗口：复用原TTFT／总耗时分位、错误率、完成输出吞吐阈值，每窗口另用冻结的最少样本；任一确定超标仍优先fail，空窗口／不足样本／未知为inconclusive，不能用整阶段平均或P99掩盖短时退化。Markdown／HTML展示结算完成窗口、实际起止、连续空窗口数和原指标。正式server_sla及history仍重算并核对原完整SLAResult／metrics；执行完成的ToolJob可completed而用例因窗口缺证据blocked，两层含义不同。原无窗口schema1–3读者保持，schema4及新字段进入原发行格式身份；实际验收范围见§510，未据短时loopback验证声明长时稳定性或完整系统吞吐。

## 跨进程的已测完成输出指标（§512）

原 `/metrics` 新增四个指标，全部沿原注册表和 `QA_METRICS_MULTIPROCESS_DIR` 聚合，不新增采样／调度／持久计费链：

| 指标 | 含义与标签 |
| --- | --- |
| `qa_model_stream_observations_total` | 实际形成流式观测的数量；`transport`、`source` 和 `outcome=measured/unconfirmed` |
| `qa_model_stream_completed_output_tokens_total` | 有效完成观测的原生输出Token累计量；`transport`、`source` |
| `qa_model_stream_ttft_seconds` | 有效完成观测的首文本延迟直方图，单位秒；`transport`、`source` |
| `qa_model_stream_response_seconds` | 有效完成观测的请求至EOF耗时直方图，单位秒；`transport`、`source` |

`source` 仅 `dto/native_graph`，`transport` 为四种已支持协议，其它值归 `other`。没有模型名、端点、根／用例／用户／消息身份或内容标签。完成资格复用原 `summarize_ai_stream_batch`，缺usage、缺终态、EOF未知、多物理请求、原生解码限制均不得增加完成Token；实测0仍保留measured与0累计值，工具专用／无文本响应不补造TTFT。`unconfirmed` 是观测不完整，不能当全部模型调用错误率；HTTP前失败、未形成观测的异常与非流式调用不补造本指标。

DTO在原SDK返回并生成 `stream_performance_v1` 时记录，原生图在构造原响应信封时记录，主调用、摘要和已接入认知分支使用同一边界。原每次模型调用的ProviderCallObservation只发布一次，其内部可能观察多次HTTP尝试；后者只计一项unconfirmed观测，不冒充物理尝试计数。重复snapshot／原件读取、完成DTO导入或终态ACK不重计；另一个真实调用的observer仍是新的观测，不按逻辑ID全局去重。这些指标在证据上传／权威账本结算之前即可形成，不授予成功、恢复、费用或正式SLA权限，也不改原始消息／字段／指纹。

跨运行吞吐取共同采集窗口中的累计Token增量除以窗口，不能求每请求速率均值或相加各请求耗时。Prometheus查询示例为 `sum by (transport, source) (rate(qa_model_stream_completed_output_tokens_total[5m]))`，遵循[官方先rate后聚合规则](https://prometheus.io/docs/prometheus/latest/querying/functions/#rate)。5分钟仅示例查询窗，不是冻结SLA／长稳验收时长；直方图使用原注册表桶，监控分位是桶估计，不能代替原样本nearest-rank正式报告。

同一共享目录的每个 `/metrics` 返回相同聚合值，必须只抓取该聚合组的一个逻辑端点；将同组多个副本相加会重复计数。跨主机／互不共享目录按独立采集组求rate后聚合，目录与部署生命周期由原机制管理。退出进程已发布计数保留，进程被强杀且尚未发布的增量可能丢失；指标不是事务日志或持久审计，缺失序列不能当零测量或“无未知效果”。原错误日志及数据库／证据仍负责事实核对。

旧Worker不发布这些新指标，新旧版本混跑时可正常合并已有样本，但覆盖范围不完整；必须核对实际Worker版本与流式路径后才可解释为该部署的已测完成输出。未形成观测的调用、未接入路径和未升级Worker不能用0填充，也不能由这组计数反推全部模型调用成功率。

本地多进程SDK、原PG／Redis／RustFS图及生产main／CLI的实际命令和结果见实施记录§512；受控回复的短时并发只验证计数与共同窗口机制，不证明真实供应商最大容量、长时间稳定性、全系统质量门或全部E3/E4/F出口。

## 已发出请求的活动调用（§513）

原HTTP观测作用域新增 `qa_model_calls_active{transport}` gauge，复用原Registry的sum聚合与进程存活核对。首次SDK HTTP request hook执行时加1，这是观测到的发送尝试边界，不证明供应商已收到；同一模型调用的多HTTP尝试不重复增加。作用域退出时减1，正常返回、异常及取消走同一finally。尚未进入HTTP请求hook的调用不计，非流式调用也计；source不设为dto/native_graph，因为该边界在原HTTP层，不能凭SDK配置猜测执行来源。transport沿同一四协议／other映射，不新增用户／模型／端点／调用身份标签。

范围是客户端模型调用的占用：首次HTTP至原观测作用域退出，包含SDK解析、证据与账本结算，EOF不能提前减去。它不是供应商正在生成的请求数、所有已排队任务或负载Runner数，不参与任何限流、领取、重试、取消或调度决定；是否仍有外部未知效果仍依原账本与Runner证明。结束后为0不代表取消已撤回外部请求。

独立Worker通过既有快照发布有间隔，监控瞬时值可能滞后；退出或强杀后的原进程快照会被存活检查排除于活动gauge，不能据此删除原unknown调用或当成“供应商已停止”。完成Token等counter仍沿§512的已发布累计保留规则。同目录只抓一个逻辑聚合端点的约束保持。持续阶段、窗口、审批、终态重投递和实际强杀的验证范围以§513记录为准，短时机制验收不代替长稳／最大容量或完整E3/E4/F。

## 原生错误任务与普通执行入口（§514）

绑定 owner 与 saver 的两种图驱动共用 `invoke_and_audit_framework_graph`。普通执行前以官方 `aget_state(..., subgraphs=True)` 读取原 checkpoint，根或已物化子图中任一任务的 `error` 明确非 null 时，原样保留 checkpoint 并抛现有 `DeepAgentRuntimeError`，说明 retry requires reconciliation。新输入、checkpoint continue 和事件流调用使用同一规则；单纯 `next` 为空不能越过该边界。未绑定旧入口不由此获得持久恢复资格，只读恢复与原生终态读取仍沿既有证明端口执行。

依据是四协议自动摘要真实 HTTP 截断样本：调用账本已是 unknown，但原图继续可能消去错误任务、零新增 HTTP 后把历史 assistant 投影为当前结果。调用级防重放仅在模型再次执行时生效，不能代替图执行前对既存错误事实的检查。该前置检查不调用模型或工具、不重试、不删除错误，不把原异常内容写入日志；固定事件 `framework_graph_execution_requires_reconciliation` 只关联原 binding/task/attempt 及 `recovery_reason=native_task_error`。

在途取消／断连的 unknown 调用保留原预留，无 usage 和完成响应时不增加已完成 Token；已完成兄弟分支继续保留其原响应、usage 与计数，活动指标归零不证明外部效果撤回。§514 的实际命令与证据边界以实施记录为准，受控 loopback／真实 SDK、PG／Redis／RustFS不能称为真实供应商或全模式部署验收。已被历史继续消去错误的旧 checkpoint 不由此重建错误事实，也不能据本条宣称其结果可信；该历史投影出口继续保留。

## 当前回复与历史文本边界（§515）

原生终态的消息协议检查同时覆盖最新用户输入：出现 HumanMessage 后必须再出现 AIMessage，才可视为已有当前回复。该检查复用于异步原生终态读取和同连接原件核验；不依据 `next` 为空、历史 assistant 文本存在或已生成摘要来补造回复。已闭合的工具调用批次和结构化输出 ToolMessage 保留原规则。

正常与恢复共用的 `project_deep_agent_result` 只选择最新用户输入之后的最近一条 assistant；该 assistant 没有文本时不再回退到旧 assistant。普通非结构化结果沿原“no assistant message”错误拒绝无当前文本的完成；已明确选择且验证合法的结构化结果继续允许空文本。全部原生消息、签名、工具配对和 metadata 原样保留，改变的是输出资格，不重写原件或历史运行。真实来源为§514摘要断连后消去错误的三消息原件，脱敏fixture与红绿／消费方范围见§515；本规则不能据消息单独证明完整应用、领域Runner或模型结算。
