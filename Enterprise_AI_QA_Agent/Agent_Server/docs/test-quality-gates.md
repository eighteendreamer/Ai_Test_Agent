## v4 D/C、H09/H10：代码审查中断账本（§1038）

`test_code_review_stream_cli.py`与受限包装共用公共`FrameworkTaskControl`契约：首增量时`completed + invoking`，中断事务后必须`completed + unknown`，未知调用为`execution_interrupted`，只允许phase/outcome_code/settled_at变化；原已完成调用、身份/请求/观察与Token预留保持不变。EOF、未释放后缀、5个原对象、重投不重发及后续输入一次仍必跑。受限包装需另跑，不用direct绿色代替。

模型结算仍拒绝结算早于原观察及原观察身份不匹配；错误原因分开显示，不能钳制时间或删除校验。§1038记录原失败、只读时钟采样与当前74项消费者。受控provider证明链路，不构成供应商品质通过。

## v4 A2-2、§10.1：真实浏览器个人裁决（§1036）

`test_framework_operator_browser.py`复用原未知POST响应丢失强杀样本，生产工作台经真实Vite proxy/loopback HTTP/中央个人鉴权/原Session裁决API提交一次，随后运行原重投、篡改、恢复和POST不重发断言。禁止浏览器API响应mock、Pinia状态注入；模型受控。1440/1024/768三视口卡片不越界；无效凭据不回退共享身份、只读个人不能裁决、确认前按钮禁用、凭据不入浏览器存储，页面读取服务器观察摘要。冷启动先等待固定Vue Router的isReady，再挂载可创建Session的App；原URL不得先创建无关会话。人工裁决记录与仍待图恢复的阶段分别显示，原观察始终非权威。

测试使用用户允许自建的临时个人身份，真实PG/Redis/MySQL/目标HTTP与独立Worker；不是正式人员发放、全main部署或供应商验收。最终21项后端/浏览器、86项前端与编译构建结果见§1036；既有警告保留。

## v4 A2-2、§10.1：既有失败会话的工作台入口（§1035）

任务池保留报告入口，新增打开原会话的`/home?session_id=`入口。`sessionOpen.test.ts`与`App.sessionOpen.test.ts`覆盖原ID读取、不新建替代会话、缺失错误、并发导航后旧响应不可覆盖、旧发送/偏好/停止/暂停/继续/回放响应的generation隔离。打开会话只读取原Session/Job/证据与建立事件订阅，不恢复图、不裁决审批。真实浏览器/API的个人裁决仍需另以原强杀未知POST样本验收，不能用这些单元替身关闭产品门。

## v4 A2/C、§11：原审批暂停投影后强杀与继续来源（§1030）

`test_approval_checkpoint_pause_survives_original_worker_kill`恢复原`after_applied/after_snapshot/after_application_commit`三参数及原快照全量不变断言。真实官方图、PG/Redis与独立Worker经原对账/后继/公开resume继续，严格比较全部native messages，保留pending B、原Task/回执/预算/工具效果；篡改原签发、实际暂停producer的attempt/status均拒绝。scope4/5物理前驱与原图producer分别核验，来源解析在继续准入、阶段链、原GraphInput读写与领取端共用；不复制恢复执行分支。

正常自动freeze后，底层材料夹具须用`runtime_result_source`计算封存前来源摘要；显式freeze测试停在真实投影前，缺commit负例显式移除本夹具的暂停parts（legacy负例还移除asset）并保留原snapshot/event，证明裸业务行不能替代提交证明。它们不代替正常路径/独立Worker强杀验收。原失败与当前实际回归结果见实施记录§1030；H07、产品/供应商/制品/跨主机与发布门继续独立验收。

## v4 A2/C、§11：正常审批暂停写者与强杀窗口（§1024）

正常审批执行的 paused runtime result 通过 `_prepare_framework_runtime_result` 接入既有唯一 `freeze_paused`；普通 completed freeze、手动 resume 和审批暂停材料保持作用域分离。真实测试覆盖暂停应用提交、继续归档、后继结果隔离、旧 reader 兼容、冷 Worker、重复暂停，以及继续后的完成结果 `kill_before_asset`/`kill_after_asset`。§1029核对后更正：这两格不等于§1013原审批暂停的 `after_snapshot`/`after_application_commit`，原两格仍待恢复并执行。

已验证：单项正常路径 1 passed／16.15s；两个强杀窗口 2 passed／70.11s；冷 Worker+重复暂停 2 passed／47.54s。该步仍不关闭 H07、A3/B/C/D/E/F、供应商/跨主机/发布验收。

## v4 A2/C、§11：继续时暂停材料归档与后继隔离（§1023）

`test_continued_pause_retains_original_parts_and_isolates_new_result` 在真实暂停应用证明后通过现有 `/resume` 链继续，先原子归档旧 stage/资产/parts 到 `paused_invocations`，再让后继使用自己的结果资产；原快照、事件、审批回执、原 Task/attempt 保持不变。初始红测复现了旧 `paused_runtime_result_asset` 被继续回合误消费导致 stage40 格式冲突，修复后两种审批材料场景通过。

该出口只关闭继续时材料误消费；正常自动 freeze、§1013两个正常写者强杀、H07 和全系统发布门仍保持开放。

# 后端测试分组与执行证据

## v4 A2/C、§11：原暂停资产的部分投影恢复（§1022）

`test_partial_pause_result_only_finalizes_original_material` 从真实v1/v2官方图原输出显式freeze，在asset后/原snapshot后失租，
由原对账/approval_recover链签发scope5 `paused_application_finalization` 与stage44；图/模型/工具/语义分类/Verification执行入口禁止，
唯一finalizer只消费原资产。原历史快照全部保留，原暂停快照全量不变，原manifest材料/待决审批/原生messages/账本/Job不变。
`test_pause_finalizer_reuses_committed_result_without_finalizer_retry` 注入应用已提交但ACK丢失，重入必须只读证明/原件，不能再次调用finalizer；
删除原签发proof时，即使stage还保留作者元组也须拒绝。完成proof不得接受pause JSON/Python对象，reader43在创建对账attempt前延后。
`test_partial_pause_admission_rejects_unproven_original_facts` 检查原Task输入摘要漂移及没有分项回执的裸turn.paused事件不能获准入。
`test_partial_pause_finalizer_rechecks_originals_before_write` 在claim/load核验原输入、冲突snapshot行及原签发变化；不得覆盖冲突行。
`test_pause_finalizer_expiry_uses_only_the_remaining_application_port` 在真实写出分项后/提交后再次失租，分别只允许补finalizer/窄结算，
原Task/attempt终态不重置、快照不改写。冷Worker原测试增加sealed-only路径，禁止native执行，允许原finalizer补唯一结果。
`test_partial_pause_admission_and_publication_rollback_their_grants` 在准入写Outbox后/后继发布后失租，验证stage44/谱系/Task/Outbox/事件完整原子回滚。
stage44/source/proof与归档离线schema同步；历史源码保持其原目录，不声明新格式可部署于旧Worker。
本组仍基于显式freeze，不代替正常写者的§1013两个强杀窗口或后续继续时材料归档/新结果隔离，也不关闭整体系统门。

## v4 A2/C、§11：暂停应用提交后的独立恢复结算（§1019–1021）

`test_original_pause_owner_settles_only_its_committed_paused_result` 与失租识别测试验证：只有freeze而无应用commit不能finish，
原producer活owner可原子paused；失租观察只记录原attempt为recovery_required，保留原Session pause，不表示执行已返回。
`test_committed_pause_recovery_only_settles_a_scoped_successor` 覆盖v1/v2及真实project_id，沿原对账/后继/finish链消费
独立scope4 `paused_application_settlement` 和stage43的 `approval_paused_settlements`，完成scope与原manifest不变；旧42读者领取前延后。
`test_paused_settlement_repeated_expiry_preserves_every_predecessor` 覆盖结算后继及对账Worker再失租，不重置旧Task/attempt。
`test_paused_settlement_publication_and_finish_are_atomic` 验证发布后失租、发布/finish事件后抛错均完整回滚Task/Outbox/谱系/Session。
`test_paused_settlement_rechecks_original_facts_at_each_boundary` 在准入/claim/finish检查原快照、pending、审批决定、Session状态和签发谱系漂移。
`test_paused_settlement_cannot_enter_native_or_application_writers` 检查完成证明读者拒绝pause、旧Worker零新attempt、Session/native/freeze/load无执行写权。
`test_cold_workers_reconcile_and_settle_original_pause_without_execution` 用两个独立spawn Worker，显式禁止图、模型、工具、Verification、orchestration及finalizer，
只消费原DB/原生检查点材料；原messages/快照/pending/预算/Job不变，资源释放。
制品原格式目录须导出归档源码实际声明的 `FrameworkApprovalPausedSettlementProof`；历史源码没有该类型时保持原目录。
当前源码制品archive/restore/同环境probe/冷进程绑定测试不代表正式候选的独立环境安装或跨主机发布验收。
这组仍使用显式封存/提交的真实pause结果，不代替§1013正常写者的部分投影后/应用提交后强杀两窗口，
也未关闭继续时原材料保留、H07、真实供应商/浏览器或E3/F完整系统门。

## v4 A2/C、§11：唯一finalizer的暂停应用提交（§1018）

`test_same_finalizer_commits_paused_result_without_a_completed_proof` 显式封存真实暂停结果后调用原Session finalizer，
生成stage42/parts v2的独立暂停应用证明，保留pending Turn、原快照、待决B与运行中Task；完成证明JSON/Python对象读者均须拒绝该证明。
在原Session事务写完paused commit后注入异常，Session/消息/终态事件/证明须回滚，已提交原事件/快照分项仍可复用完成同一结果。
证明读者从同一事务重读原stage和原件，原pending、快照、事件、Job或调用者proof漂移均拒绝；schema41旧Worker不能领取。
普通Runtime仍未自动选择暂停freeze，恢复/结算权尚待接线；不将显式提交成功当作§1013两个强杀窗口完成。

## v4 A2/C、§11：暂停快照复用唯一分项写入器（§1017）

`test_paused_snapshot_uses_original_part_writer_and_never_overwrites_its_row` 在真实官方图返回、应用投影前捕获原暂停结果，
显式封存后经原 `PostgresSessionStore.save_snapshot` 写入。真实INSERT和精确原行回执同事务提交；写回执后注入异常须一起回滚。
重复写入与再次freeze复用原件、不改变stage；改写候选或已存行漂移必须拒绝，不以UPSERT覆盖原快照。
stage41与 `paused_projection_parts` 将暂停回执和完成结果回执分开，旧stage40读者须拒绝新格式。
同一来源继续复用原批量事件写入器：先记录完整原事件回执再保存快照，重复事件不增行，重签/改写事件拒绝；
写事件回执后注入异常也须回滚，已持久原事件不变。容器至少含一类分项，两类回执必须绑定同一结果摘要。
存储来源适配保留schema3暂停资产，不把它伪装成completed；原快照写入算法与原完成proof scope继续复用/保留。
本步未接正常Session暂停写者、完整暂停应用事务/恢复结算，§1013两个强杀窗口仍需最终接线验收。

## v4 A2/C、§11：显式原暂停材料冻结与stage40读者（§1016）

`test_explicit_pause_material_freeze_is_owned_immutable_and_requires_new_reader` 显式调用原owner冻结端口，
同事务复核原件、owner/fence后保存 `paused_runtime_result_asset`；重复调用严格复用，失租/身份漂移拒绝且不改变stage。
该材料不占用completed结果或commit key；schema40令最高stage39旧读者在领取前拒绝，新catalogue使用schema3原读者与离线格式定义。
原native recovery scope遇到此材料必须拒绝回退执行图。现有正常Runtime/Session入口尚未调用这个写者，
因为暂停分项投影和窄结算消费者尚待实现；不把显式冻结绿色当作§1013强杀窗口完成。

## v4 A2/C、§11：暂停材料的原始存储核验（§1015）

`test_paused_result_reader_authenticates_originals_without_writes` 用真实v1/v2暂停输出，禁止图ainvoke/astream；
两次读取后原Task、stage、事件、Job和模型账本均不变。
`test_paused_result_original_reader_rejects_database_and_native_drift` 在同一回滚事务内分别篡改原root输入/用户消息、
producer attempt、暂停原因、Job/决定回执/待决审批、事件、准备摘要和原生checkpoint；材料重签仍拒绝。
另外篡改显示工具消息、快照工具记录、原Verification规则/预算/用户输入、嵌套pending图状态，均须对照原准备/材料/既有纯投影器拒绝。
此读者限原审批暂停材料；不写入资产、不发布恢复任务、不授权已暂停Session结算，§1013两个恢复窗口仍未关闭。

## v4 A2/C、§11：暂停原始材料的独立读者（§1014）

`test_original_pause_result_has_its_own_strict_material_scope` 从真实官方图/PG/Redis/Session暂停输出取得完整JSON，
分别验证v1模型节点暂停和v2同批审批检查点暂停的scope3材料往返；原completed scope1必须拒绝这些材料，即使重签摘要也不能提升为完成结果。
`test_rehashed_pause_material_rejects_internal_scope_and_projection_drift` 验证状态、待决身份、快照原生messages、pause身份/原因、
原事件后缀/时间、所属Session等确定性矛盾不可通过重签摘要消除。
这是纯材料格式/内部一致性读者，不是原存储权威核验、暂停写入或恢复授权。当前未向message-stage登记新写者，
不得据此宣称§1013两个投影后强杀红测已修复，也不得把完成资产的作用域放宽为暂停。

## v4 A2/C、§11：审批强杀后的暂停意图与继续资格（§1012）

`test_framework_approval_pause_lifecycle.py::test_approval_checkpoint_pause_survives_original_worker_kill`
经真实HTTP控制路由在A工具in-flight时持久请求暂停，在原生返回且A已applied、应用投影尚未保存时强杀Worker。
原对账事务发布审批执行后继时须继承原暂停意图/原因，对账任务自己不能成为暂停执行者；中间UI控制仍为pause_requested。
后继必须paused，同批B仍待定且不能在暂停期间裁决。原A回执、B Job、模型账本和原生framework_messages保持不变，A外部效果仅一次，资源已释放。
真正的继续任务经新的冷Worker只读恢复waiting_approval，模型调用为零；领取前篡改持久对账签发记录必须拒绝，事务回滚后合法路径可继续。
该项不证明暂停投影保存后强杀、所有多次接管窗口或H07长期压力已通过。

## v4 C/H07：资源客户端与续租权一致（§1011）

`test_resource_lease_injected_client` 使用实际Redis15客户端和既有Dispatcher/PG任务链，
备用构造URL指向未使用的loopback端口。多个原轮询间隔后任务仍应完成一次、释放资源，
不能再按备用URL建立后台连接并将合法任务误判为失租。
原租约丢失/owner改变/异常诊断与强杀恢复测试继续必跑；自然短租约样本的单次通过不等于H07长期稳定。

## v4 A2：个人裁决的观察版本与前端消费（§1009）

`test_framework_unsealed_result_reconstruction` 的真实未知 POST 强杀样本校验观察摘要 SHA，
再经 Session HTTP 读回该 SHA 并提交个人裁决；保留共享 token/只读个人权限拒绝、陈旧观察拒绝、
并发单次结算、事务回滚与不得重发原 POST 的原断言。摘要只增加不可授权的版本哈希，不携带 owner/checkpoint/正文。

前端 `ApprovalPanel.adjudication.test.ts` 覆盖个人身份/权限、显式失败结案确认、原摘要参数提交、
凭据不落 Storage、失败不自动重试、切换会话/观察版本清除、迟到响应隔离、相同轮询保留草稿，
以及错误正文回显凭据时不渲染敏感内容。旧/乐观观察摘要暂缺 SHA 时不显示提交表单。
jsdom 组件与真实 PG/Redis/独立 Worker 的后端验证分开报告；没有产品浏览器实测前不宣称端到端界面验收。

## v4 §11：带未决同批审批的安全暂停（§1007）

`test_framework_approval_pause_lifecycle.py::test_public_pause_keeps_sibling_approval_pending_after_inflight_tool`
使用正式 API／SessionService、固定官方图、真实 PG/Redis，先只批准 A，在 A handler in-flight 时请求暂停。
A 只执行一次，B 仍待定；暂停期间不能裁决 B；继续只读审计原 checkpoint/batch，然后仍等待 B。
同进程分支明确禁止图 ainvoke/astream，并验证批次摘要漂移拒绝；fresh spawn Worker 分支要求模型调用为零、资源释放。
之后分别批准／拒绝 B 才完成，继续前后原生 framework_messages 严格相等，原 ToolJob 不变。

§1208 补充客户端契约。对同一 B，暂停后 GET 与继续 202 回执均返回 paused、原审批 ID 和原 framework_binding_id，
is_resumable 从 true 变为 false。工作台持续展示未决项，暂停状态优先，批准与拒绝在卡片和提交入口均不可用。
继续任务完成后 GET 返回 waiting_approval 和原 B，用户才可另行决定。前端组件与 Store 用例分别验证显示和请求，
后端四场验证真实序列化结果，二者没有合并为一次浏览器端到端演练。

§1209 覆盖回执乱序。暂停、中断和继续的成功回执使先前发起的 GET 失效，按原去抖刷新再取持久状态。
若本地已读到更大的 event_count 或 snapshot_count，迟到回执只合并本会话未见事件，不回退投影。
继续请求等待期间只发送一次，失败后允许人工再次提交。runtime.resume_queued、runtime.resumable_snapshot_saved
与 turn.paused 均触发详情和工具数据刷新，事件本身不授予继续或审批权限。

§1210 强杀测试的 Redis 租约和补偿流必须属于同一个随机测试前缀。由 test_agent_task_dispatch.fixture_resources
构造父进程、原 Worker 和恢复 Worker 的租约管理器。终态空窗用例在强杀前读取真实租约核对 cleanup_stream，
退出仍仅按本次前缀清理。默认流中的历史条目不由 fixture 消费或删除。

§1220 受控用例的工具任务和制品表由 test_agent_task_dispatch.harness 在构建预算账本前指定，
工具桥和独立 Worker 使用同一对表，父夹具负责回收。审批等待测试须同时验证账本表名、
实际运行过程计时、持久等待期间不再计时和重投只确认原结果，不能依赖环境内预先存在的默认表。

§1211 工作台实测入口为 test_framework_operator_browser.py::test_workbench_resumes_before_deciding_paused_sibling。
沿用 RUN_LIVE_OPERATOR_BROWSER 与 QA_OPERATOR_UI_NODE。真实浏览器从已持久暂停的 Session 打开，继续 202 前后
保留 B 且禁止裁决，回到待审批后才能显式拒绝。只允许两个指定 POST，原消息不变，B 有应用回执，只有 A 产生工具效果。
应用端使用正式路由与同进程 Dispatcher，非独立队列投递证明。

§1212 原生 task 缺少 subagent_type 时，固定 SDK 在校验前已回调 started。带原生位置的空名称只允许
同一次 started 与 failed 身份逐项相同并闭合，包含开始事件位于本次返回后缀之前的场景。completed、paused、
缺少终结、位置缺失或身份漂移均拒绝。原回调摘要、原始错误 ToolMessage 及全部原生消息保持严格比较。

§1213 工作台重连、切换会话或断开后，旧 EventSource 的排队消息不得更新任何会话游标、去重集合、
活动列表或刷新计划。当前连接重放同一事件仍须正常消费。HTTP 回执可去重，只有当前流能推进重连游标。
useSSEStream 与 sessionEventRefresh 以可控事件源覆盖迟到顺序，真实断线和服务端分页另验。

§1215 对 §1211 入口同时运行 continuous 与 reconnect。后者在原始暂停末帧结束 HTTP 响应，拦住真实
Chromium 的第二次订阅，直到继续操作已由后台处理。订阅须携带该末帧游标，实收事件 ID 须与 PG 原件
逐条同序，包含断线期间的入队和继续事件。两场都须保留未决审批、原生消息和显式裁决，不以轮询更新页面代替事件证明。

新 pause v2 保留官方 fan-out task_path 的 str/int/bool 分量，不字符串化，也不伪造 pause interrupt。
stage39 与冻结 eligibility 是旧 Worker 领取前的格式边界；旧模型节点 pause v1／stage37/38 继续可读。
该组不覆盖新型审批检查点暂停在应用投影前/后强杀的全部恢复窗口，不能外推现有模型节点 pause 强杀矩阵结果。
真实命令、红测、旧测试合同更正和当前结果见原实施记录§1007；CLI 归档验收期间须保持被测源码不变。

## PostgreSQL 备份恢复与 Delta 前置审计（v4 H12／§14.3）

以下容器示例均以事先核实的测试实例为前提。先将应用的 PostgreSQL 主机、端口和库名指向该实例，
再将 `FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT` 设为同一实例在容器内的监听端口。
§1201 使用宿主回环 55439 转到容器内 55440，测试结束后这两个端口即失效。
本机共享开发实例的 5432 不参与集成验收。仅指定容器名时原生客户端默认使用 5432。
测试入口将相同的容器内端口传给原生客户端、备份 CLI 的 `--docker-port` 和
清单采集及恢复 CLI 的 `--postgres-docker-port`。宿主直连客户端仍使用应用的连接设置。

`test_framework_postgres_backup.py` 为每项新建两个隔离数据库，不启停服务。
全库归档样本先经原 SessionService 完成 B、保留 A 待审批，恢复后比较所有用户表的行数／
摘要，并在新 Python 进程只读物化原 checkpoint，再由原 claim／审批链执行 A。
断言 B 的 applied 回执、工具结果、消息及原 Task／Attempt 不变，重复决定仍返回原任务；
恢复本身不调用模型／工具，最终仅有 A 对应的新工具效果及闭合模型调用。
fixture 只清理本次创建且已无连接的数据库，不终止共享会话或清空 Redis。

另验证 snapshot 导出后的两表同事务更新不会混入归档、bytea／identity 序列由 CLI 完整恢复、
损坏摘要和非空表／类型拒绝，以及恢复 COPY 真实违反约束时 schema／函数／数据整笔回滚。
故障注入命令保留两个流、失败临时归档不发布；真实工具正例继续实际运行 pg_dump/pg_restore。
`test_framework_consistent_backup.py` 的官方 Delta 图反例覆盖 primitive 内联与非快照版本无 blob，
不再用手工每版本补 blob 的样本代替合法 Delta 图。

```powershell
# Agent_Server；既有获准服务和匹配服务器版本的 pg_dump/pg_restore 必须已可用。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:RUN_LIVE_REDIS_TESTS='1'
# 本机没有 native 工具时可显式选择已运行的容器，不会创建／启动它。
$env:FRAMEWORK_BACKUP_POSTGRES_CONTAINER='bigdata-major'
$env:FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT=([int]$testPostgresContainerPort).ToString()
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_postgres_backup.py tests/test_framework_consistent_backup.py -q -rs --tb=short
```

本入口未涵盖正式 RunItem、真实供应商／RustFS 对象和 MySQL／Redis／Runner 的跨存储恢复，
也未建立生产保留期／备份位置／RPO／RTO或双制品切换证明；这些仍是 H12／E4 独立出口。
完整消费者的命令、环境、失败与当前结果以实施记录末节为准。

### 正式 RunItem 在待审批点恢复数据库

`test_controlled_case_execution_cli.py` 的 `database_restore` 边界复用正式项目／固定用例／
冻结套件／RunItem／审批 API、TestRun Worker 和 Agent v2 Worker。前两项 POST／GET
已产生效果、第三项 DELETE 待审批时，停止原 API 和所有本轮 Worker，经同一官方
`framework_postgres_backup` 入口归档，再恢复到本轮新建的空数据库。原 Redis DB2 的
队列／PEL、MySQL 配置表、RustFS 对象及已验证的当前源码制品保留原地址。

恢复前后核对全部用户表的行数／摘要、原 Session 持久行及完整公开读模型、
Run／RunItem、Task、原生 checkpoint／blobs／writes、snapshot 和模型账本。
公开读模型仅单独处理每次读取生成的 `observed_at`，持久 Session 行另做严格摘要比较；
messages 及其它原生材料不排除。恢复本身不得新增模型／领域 HTTP 调用；
既有 12 个模型／wire 请求响应对象逐字节核验后，再经原审批与 Worker 执行剩余操作。
最终仍要求单一 passed 结果、POST／GET／DELETE 各一次、五次模型请求和 16 个模型对象，
重复投递不得新增调用或改变原终态。目标消费期间原库冻结，关闭本轮进程且连接归零后，
只清理本轮创建的目标库。

```powershell
# Agent_Server；复用获准的现有服务，不创建容器；不向真实模型供应商请求。
$env:RUN_LIVE_EXECUTION_CLI_TESTS='1'
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:RUN_LIVE_REDIS_TESTS='1'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='redis://127.0.0.1:6379/2'
$env:DATABASE__REDIS_URL='redis://127.0.0.1:6379/2'
$env:QA_LIVE_RUSTFS_ENDPOINT='127.0.0.1:9000'
$env:FRAMEWORK_BACKUP_POSTGRES_CONTAINER='bigdata-major'
$env:FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT=([int]$testPostgresContainerPort).ToString()
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_controlled_case_execution_cli.py tests/test_framework_postgres_backup.py tests/test_framework_consistent_backup.py -q -rs --tb=short
```

这是 PostgreSQL 恢复后对保留外部资源的正式消费验收。真实数据库／对象服务、官方
框架／SDK、独立 API／Worker 和领域 API Runner 实际运行；模型及业务目标为本机受控
HTTP 服务，制品由当前源码的临时 Git 快照构建。它不证明 MySQL／Redis／RustFS 自身恢复、
外部目标／真实供应商质量、独立安装制品、双制品切换、RPO／RTO或完整 H12／E4。

### 已完成正式结果与原模型对象的组合恢复

`test_controlled_case_execution_cli.py[completed_database_restore]` 在唯一正式结果已passed、
原TestRun投递已ACK后，停止全部本轮生产者，归档16个原模型／wire对象和完整PG数据库。
恢复PG到本轮空库后，删除且确认本轮16个对象不可读，再从私有归档按原URI恢复；
重复恢复必须核验已有字节，随后新API读取同一Run／Result、Session、Task及原生材料。
独立Worker重放原Task／Run投递，仍须保持原结果身份与完整终态，模型／领域调用均不增加。
MySQL配置、Redis和源码制品保留原处，这不是其自身恢复或全系统部署演练。

`test_framework_object_backup.py` 同时覆盖重复内容去重、源摘要变化不发布、外部摘要／
内部成员损坏不写入、同名归档和声明冲突、403不fallback、日志可见且不打印正文，以及
真实RustFS条件写／冲突保留和独立运维CLI。只删除本轮唯一bucket中的测试对象。

```powershell
$env:RUN_LIVE_RUSTFS_TESTS='1'
$env:QA_LIVE_RUSTFS_ENDPOINT='127.0.0.1:9000'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_object_backup.py tests/test_artifact_storage_service.py -q -rs --tb=short
# 完整正式链路仍需上段PG／Redis／CLI环境；所有既有边界保持必跑。
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_controlled_case_execution_cli.py tests/test_framework_object_backup.py tests/test_artifact_storage_service.py tests/test_framework_postgres_backup.py tests/test_framework_consistent_backup.py -q -rs --tb=short
```

归档器只处理声明的对象清单，不扫描或证明全部外部引用闭包。当前正式受控样本的领域
证据保存在原PG行，非空RustFS对象为根模型应用／wire证据；不据此宣称真实供应商、
任意非模型资产、完整RustFS服务、MySQL／Redis或外部Runner均已备份恢复。

### manifest 引用与对象包完整性（§358）

`test_framework_backup_manifest.py` 用既有 writer 生成真实 ZIP，分别替换模型 URI、
ToolArtifact URI、同 URI 模型字节和内部成员（重算外层摘要），验证只读入口明确拒绝，
同一闭包的合法包保持通过。`test_framework_backup_restore.py` 的外部对象 fixture 也用
既有 writer 生成有效 archive，不再用任意字节冒充 ZIP；反例证明相同数量的无关对象
在目标预检或恢复开始前拒绝。上述为本地对象服务替身，不代表真实 RustFS 或共同停写。

§361另以§360真实审批 manifest 的脱敏最小样本验证：缺少父 checkpoint、Delta 祖先、
task 或 attempt，即使重算 closure 摘要也不能构造 manifest；完整 v1–v4 仍可读取。
恢复负例直接修改文件及合法摘要，证明错误在目标查询/写入前拒绝且输入文件未变。
这不证明声明清单覆盖所有 binding、领域对象、共享资源或生产停写。

§362的真实PG反例通过既有Task/owner和模型ledger端口写入同Session的前一Turn、当前Turn及
另一Session；相同attempt ID在不同binding下仍须保留各自request/response/upload身份，
只排除另一Session。capture前后各binding的原预算/ledger快照保持一致，无供应商调用。
该测试验证数据库引用发现，不代表这些URI的远端字节已经写入/恢复或全部署引用已齐全。

§363补充远端对象预检：缺失/相同对象通过，字节或content type冲突拒绝；损坏本地包
不触发远端读取，403/NoSuchBucket/500不当成缺失，预检后的并发冲突仍由原条件写拒绝。
manifest负例验证已知对象冲突时四类写入口均未调用，实际日志含 `preflight.objects`。
`test_framework_backup_restore_live.py`先用本轮UUID URI制造真实冲突，再由独立CLI拒绝；
PG/MySQL目标仍为空、Redis声明key仍缺失、冲突原字节及源库不变。移除本轮冲突对象后
继续既有真实四介质恢复、完整native messages和原审批/终态重投，不能以负例代替正链。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_backup_manifest.py tests/test_framework_backup_restore.py -q -rs --tb=short
```

### 数据库范围的引用事实清单（§364）

§364的 `test_framework_database_backup_inventory.py`另验证数据库范围的只读引用发现：
真实PG/Redis中的两Session、三binding（一个queued）、根分叉、子namespace、未绑定及
仅有pending writes的scope；官方saver写入实际checkpoint/blob/write，测试另直接构造
历史未绑定行和ToolArtifact路径行。两binding ledger预算在capture前后不变，所有读取
处于同一只读repeatable-read连接；另一连接中途提交只会被下一次capture看见。
独立CLI写新私有JSON并拒绝覆盖，只输出摘要/计数，不访问模型、RustFS或恢复目标。
该组不证明这些URI远端字节存在/已归档、领域写入链、停写或新清单已接入manifest恢复。

§1204 在同一快照核对每条运行时登记行的绑定 ID、Session、Turn 和 thread。对每条
携带绑定的任务（含排队任务），先核对任务 Session、Turn 和已登记的完整绑定，再生成
保留引用。缺少登记、制品引用不同或行身份冲突时，以 `framework_inventory_binding_mismatch`
记录所属表和身份并拒绝生成清单。只读观察与配对备份共用该规则，不补写登记行。
未绑定的历史 checkpoint 和只有 pending writes 的命名空间仍须保留在清单中。

§1205 的 Memory 保留引用按原写入路径读取来源。嵌入和副本操作以索引列的
`memory_id` 为准，记录中同时存在该字段时必须一致。查询和修复从冻结请求的
`source_observation.memory_id` 取值，同一副本操作的各条引用必须一致。源身份缺失
或冲突时记录 `framework_inventory_memory_identity_invalid`，终止本次采集。
即使 Memory 主表缺失，仍须保留可读的派生引用并标明覆盖不完整。清单读取不发起
嵌入、查询或修复，也不把待处理记录当作已完成的操作。

§365同模块新增真实RustFS往返：UUID对象实际覆盖两Session的模型request和ToolArtifact，
新独立dump命令读取inventory，原独立restore命令恢复四个原URI并逐字节核对，再恢复为
existing=4；原inventory文件和两binding预算/ledger不变。负例覆盖同URI多来源去重、
模型摘要与artifact实物不一致时不发布、外bucket在读取前拒绝。需开启RustFS门，
未开启的该项skip不能算对象实物验收；这仍不是多Session PG/对象共同恢复或manifest消费。

§366的 `test_framework_database_manifest.py`覆盖显式v2、v1序列化兼容、源库/摘要/selected
checkpoint存储身份漂移、目标访问前拒绝及新CLI发布→旧verify入口；默认写者不产出v2。
`test_framework_database_manifest_live.py`在两Session/三binding/五checkpoint scope样本中，
经同一v2 restore CLI恢复PG/MySQL/声明Redis/四对象，比较所有PG表摘要、原checkpoint tuple
和完整持久引用事实（只把每次采集生成的库名/时间/snapshot分开核对）。保留分叉/child/writes
及未绑定事实；不把缺父scope当作获准恢复的执行证明，不调用模型或领域Runner。
正式 `mysql_redis_database_restore` 边界也显式构造v2，继续保留所有原身份/messages/调用次数
及终态重投断言；实际结果见§366，不沿用§363历史结果。其它单库/v1真实恢复路径保持必跑。

§367的 `test_framework_postgres_inventory_backup.py`在真实exporter读取中通过另一连接
提交新的inline制品，断言inventory和native dump恢复均保留原点，在线源库的下一capture
才可见新行；同时核同一backend只读、inventory v2/PG reference快照身份一致。独立配对CLI
实际写出三文件；采集器失败不得运行dump，native失败保留stdout/stderr且不发布部分归档。
多Session和正式v2边界改用同一配对入口；目标库重新capture的v1观察与原v2导出来源分别
核对schema/snapshot，再比较全部持久引用事实，原PG全表和messages断言不变。

§368在同模块新增“inventory读完、closure读取前”另一连接真实提交样本，三个读取者必须
保持同一导出点；原在线源下一次独立closure才可见新行。另验closure读取异常先于native
dump、独立CLI写出四文件及来源等值、v4默认wire不增加新字段、v5缺来源/旧版带来源拒绝、
manifest来源漂移和CLI不完整/输出冲突在Settings前拒绝。两Session及正式恢复helper改为
共同采集，不删除任何原messages/结果/调用次数与全表摘要断言；本轮真实结果见§368。

§370对象模块同时验v1旧非空写者、v2空对象、去重、条件恢复/已有内容冲突、版本降级、内部
成员变化和严格size类型；零字节不得被当作缺失或静默省略。真实RustFS样本先捕获已上传的
零字节ToolArtifact，通过原独立dump/restore CLI恢复，分别保留created/existing原件。两Session
四介质样本一个真实artifact内容改为零字节，保留原四URI/完整PG引用事实及源库不变比较。

§371新增真实PG表族样本，当前记录、历史版本快照、资产表和提交记录的原件/派生件/历史件
必须合并为唯一资产身份；当前资产含零字节时仍保留size=0。对象writer、manifest URI/SHA/
size校验和正式API/Worker恢复消费者均覆盖新增文档资产。目标对象数量由数据库事实决定，
不再把模型账本对象数当作全量资产数。两次夹具身份错误和正式旧`created=12`断言失败均
保留原XML；修正后目标3项、完整受影响组167项、正式边界1项通过。

§372增加真实PG operation表样本：snapshot从`record`读取、task失败工件从`failure_artifact`
读取，断言parse快照与失败工件两种来源都进入inventory且不包含owner/lease字段；错误地按
通用`record`读取真实表的失败证据保留。对象writer/manifest并集覆盖operation URI，旧API、
零字节和模型对象断言继续回归。schema修复后新增目标2项、当前数据库/manifest/object模块
90项通过，正式API/独立Worker边界也重新通过。

§373–374补充生成scope/模块响应/回执/重试，以及影响分析input/call request/response/check result/
manifest/reasoning plan的数据库引用样本。生成对象writer和manifest必须核对URI、SHA、大小；
单元存储替身与真实PG引用读取分别报告，不将静态表夹具当成完整生成Worker或外部供应商验收。

§375本地文件观察用真实PG路径行与真实文件覆盖绝对路径、相对配置根、cwd相对path、空文件、
缺失、目录、越界和外部URI。另验读取期间真实改写、PermissionError及DTO状态/摘要一致性；
独立inventory CLI须输出相同私有事实而不输出正文。RustFS writer对本地path的既有拒绝保留，
因此此组不能算本地文件备份/恢复通过。当前源字节的完整维护回归、所有skip/错误及正式进程
边界另记在实施记录中，不能用历史167/168绿代替当前源码。

§376对象CLI用三种领域来源分别覆盖reference缺失/已存在/同名/父目录缺失，均要求零对象读、
零ZIP发布；合法路径继续逐字节往返。三类另用真实RustFS和独立Python CLI验证缺reference
拒绝和原URI恢复。manifest负例即使重新计算inventory自身SHA，API/operation/generation的
错误SHA或大小也必须各自被拒绝；不得删去消息或模型原件断言来取得绿色。共享投影本身不
证明所有领域引用都已发现，正式API/独立Worker和静态多Session恢复样本分别报告。

```powershell
# 沿已授权的真实PG/Redis配置；不需要启动服务或native dump工具。
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_database_backup_inventory.py -q -rs --tb=short
```


§377新增显式多 bucket 维护边界：默认主 bucket 的旧调用保持不变；API/operation/generation跨 bucket
时必须重复`--bucket`，缺少白名单、重复/非法名称或URI越界必须在对象读取前失败。真实`upload-safe`
RustFS bucket与独立CLI往返已验收；未显式加入时无对象读、无ZIP。该能力不等于运行时权限扩大，
也不等于所有 bucket 的自动发现。

§378新增 Runner 外部持久路径的引用观察：独立样本同时创建服务端 JSON state 和客户端 SQLite
journal，引用读取必须发现本地/远端 artifact，且结果不能包含任务结果、私有正文或 journal
payload。`--runner-state`、`--runner-journal` 可重复传入，`--runner-local-root` 只允许显式根内
的本地文件观察；读取前后身份变化、缺失、越界和不可读均保留状态并清除摘要。具备完整
RustFS URI/SHA/大小的 Runner 引用复用统一对象投影；缺摘要引用在恢复对象投影前失败，不得
静默漏归档。本轮不把 JSON/SQLite 正文、本地文件恢复或外部 Runner 效果误报为已完成。

```powershell
# Agent_Server；仅使用本地临时 JSON/SQLite 与已有单元替身，不启动服务。
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest `
  tests/test_framework_database_backup_inventory.py::test_runner_artifact_references_read_json_state_and_sqlite_journal_without_private_bodies `
  tests/test_framework_database_backup_inventory.py::test_runner_rustfs_reference_is_shared_with_object_projection `
  tests/test_framework_database_backup_inventory.py::test_runner_rustfs_reference_without_digest_cannot_be_projected_for_restore `
  -q --tb=short
```

### 四介质 manifest 恢复与原审批消费（§359）

`test_framework_backup_restore_live.py` 复用现有 UUID PG/MySQL 空库 fixture、官方
Deep Agents/LangGraph、原 ToolArtifact store 和 RedisTaskQueue。B 已执行、A 已受理
但未执行，唯一测试生产者/monitor 停止后，捕获闭包并调用原生 dump/对象 writer；
仅移除本轮显式 Redis key 与一个对象，由新 Python CLI 同时恢复四种介质。核对所有
PG 表、声明 MySQL 表、完整 Redis DUMP/绝对期限/PEL，以及原 ToolArtifact 字节；
独立读进程重新物化完整 native messages，最后由原 dispatcher 消费恢复的 A 投递。
B 回执和源数据库不变，A 只执行一次，终态重放不新增模型或工具调用。

```powershell
# 复用已核实、已运行的服务；不创建容器、bucket 或外部目标。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:RUN_LIVE_REDIS_TESTS='1'
$env:RUN_LIVE_MYSQL_BACKUP_TESTS='1'
$env:RUN_LIVE_RUSTFS_TESTS='1'
$env:DATABASE__REDIS_URL='redis://127.0.0.1:6379/2'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='redis://127.0.0.1:6379/2'
$env:QA_LIVE_RUSTFS_ENDPOINT='127.0.0.1:9000'
$env:FRAMEWORK_BACKUP_POSTGRES_CONTAINER='bigdata-major'
$env:FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT=([int]$testPostgresContainerPort).ToString()
$env:FRAMEWORK_BACKUP_MYSQL_CONTAINER='bigdata-major'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_backup_restore_live.py -q -rs --tb=short
```

最高证据为官方框架＋真实存储＋独立维护/读进程；模型和工具 handler 为替身，后续
dispatcher 在 pytest 进程内运行。MySQL 原生输出和归档均只保存在私有测试目录。
该样本不证明部署级 quiesce、完整共享资源/模型ledger闭包、真实供应商/领域Runner或E4。

### 正式 API／独立 Worker 消费统一 manifest（§360）

`test_controlled_case_execution_cli.py[mysql_redis_database_restore]` 现在由
`framework_manifest_trial.restored_formal_manifest` 捕获精确 source checkpoint／模型对象闭包，
归档同一停写窗口的 PG、5张 MySQL 配置表、显式 Redis key 和 ledger 对象，并调用独立
`src.cli.framework_backup_restore`。测试辅助层先确认全部本轮子进程已退出、Redis清单
仅在自有范围；`test_framework_manifest_trial.py` 证明这两个前置条件不满足时没有I/O。

正式边界继续要求源/目标全部PG表、MySQL配置、原生messages、Run/RunItem、Task/Attempt、
完整Redis DUMP/绝对TTL/PEL和12个原模型对象不变，恢复期间模型/业务调用不增加；
重启新API与独立Worker继续第三审批，最终仍为5次模型请求、POST/GET/DELETE各一次、
唯一passed结果、16个最终对象及终态重投零新增。其余单库/Redis恢复边界保持原路径。

```powershell
# 使用上段真实服务配置，另开启正式CLI测试；不启动Docker或外部目标。
$env:RUN_LIVE_EXECUTION_CLI_TESTS='1'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_manifest_trial.py -q -rs --tb=short
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest 'tests/test_controlled_case_execution_cli.py::test_formal_case_runs_through_production_api_and_agent_v2_cli[mysql_redis_database_restore]' -q -rs --tb=short
```

此处描述验收契约，当前实际结果以实施记录§360为准。模型和业务目标是loopback HTTP，
官方SDK、应用API、领域API Runner和独立Worker是真实实现；不代替真实供应商质量、
全部领域对象/共享资源、生产停写协议或双制品E4。

§393扩展同一个正式恢复参数：通过真实ToolJobStore保存一份历史本地附件及其独立Job，
原API先返回原二进制。停掉全部本轮API/Worker后，辅助层从同快照database inventory
选择present引用并调用原local writer，绑定同一v2 manifest；只移除本测试目录和显式
artifact root双重范围内、摘要匹配的源文件，独立恢复CLI接收原根目录。
新API重启后必须再次HTTP下载200、原字节相等且PG path不变，随后独立Worker继续原审批
并保留原模型/工具次数和终态重投断言。新增历史Job没有本次Run的身份或执行权限，不能
把手工夹具资产当成领域Runner实际生成结果。

正式辅助层的对象归档改为直接消费共享`backup_database_inventory_objects`，模型与
API文档引用保持完整；调用方显式提供本次专属模型桶与配置的upload-safe桶，不能自动
从不可信URI推导白名单。§393保存实际红绿、边界与提交；该测试不证明生产停写或E4。

### 原生 Redis delivery／PEL 与正式审批恢复

`test_framework_redis_backup.py`使用既有获准Redis的UUID专属键，保存原生stream、
多个consumer、ACK／PEL／未读消息、二进制值、绝对TTL及不存在键。恢复后比较完整
DUMP和group cursor，再由原`RedisTaskQueue`领取／ACK剩余消息；不手工重建PEL。
过期键不复活，原目标或并发写入不覆盖，外层／内部损坏不写入；独立CLI额外验证显式
database与URL解析库号不符时在访问前拒绝。fixture仅删除本次精确键，不清库。

另以原`RedisResourceLeaseManager`创建真实逻辑agent租约，原生恢复时保留fencing、
quota和metadata但不复活已过期的租约键；旧owner续租失败，原带fence的retire结清
quota，新领取fencing递增，旧owner不能退休替代者。该样本隔离namespace、无外部资源，
不代表浏览器／容器／远端Runner资源已恢复。

`test_controlled_case_execution_cli.py[redis_database_restore]`复用原待审批PG恢复边界，
增加原TestRun／Agent v2投递、legacy与outbox配置stream／dead letter、原Session热键的
显式归档恢复。全部本轮生产者停止后，先恢复PG空库，再实际移除这些自有Redis键，
按原键恢复，严格比较全DUMP与PEXPIRETIME；原PEL message_id／consumer／交付次数
不变，读取生成的idle只要求自然增加，原始交付时间已由完整DUMP比较覆盖。
新API／独立Worker继续原第三审批，最终仍需原5次模型请求、3项领域效果、16对象，
终态重放不得新增调用。该单Redis边界保留MySQL与RustFS对象原处，
不是全Redis服务或全系统一致恢复验收。

```powershell
$env:RUN_LIVE_REDIS_TESTS='1'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='redis://127.0.0.1:6379/2'
$env:DATABASE__REDIS_URL='redis://127.0.0.1:6379/2'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_redis_backup.py tests/test_redis_task_queue.py tests/test_redis_task_retry.py tests/test_redis_task_worker.py -q -rs --tb=short
# 正式CLI仍需前述真实PG／MySQL／RustFS、release与RUN_LIVE_EXECUTION_CLI_TESTS环境。
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_controlled_case_execution_cli.py tests/test_framework_redis_backup.py tests/test_live_redis_task_delivery.py -q -rs --tb=short
```

### 原生 MySQL 声明表与配置消费者恢复

`test_framework_mysql_backup.py`仅新建UUID自有源／目标库，使用原生MySQL 8.0客户端。
真实`MySQLModelConfigStore`写入原配置并从目标读取，完整原字段、ID、时间、JSON、
NULL、零值、binary及AUTO_INCREMENT不变，源库不变；不发送模型HTTP。
目标占用（含无表routine）、损坏、非InnoDB／缺失声明、并发建表均有负例。
真实SQL错误保留部分恢复目标及原stderr、下一次拒绝重试；native exit0但缺声明表
同样失败。子进程错误双流测试是受控命令样本，不能算原生MySQL自身故障。
独立CLI实际dump／restore并重读同一配置，密码经私有option file传递。

`test_controlled_case_execution_cli.py[mysql_redis_database_restore]`把MySQL、PG、Redis及
RustFS原件接入同一个正式审批暂停点：所有生产者停止后，迁移5张配置表、恢复PG 87张表、
Redis显式声明15键及原PEL，以及原Run ledger引用的12个模型对象。RustFS恢复后按原账本
重读URI与SHA；API／独立Worker继续第三审批并完成原RunItem，5个模型调用、POST／GET／
DELETE效果和16个最终模型对象均核对，终态重放增加调用与效果均为0。fixture精确删除
唯一Session event热键，DB2前后只允许全局agent fencing递增；其余key名／值摘要不变。
这是限定对象与显式Redis键清单的恢复验收，不证明完整引用闭包、所有对象／队列、租约／
quota／cleanup或MySQL权限也随恢复。

```powershell
$env:RUN_LIVE_MYSQL_BACKUP_TESTS='1'
# 仅复用已核实运行、已安装mysql/mysqldump的容器；fixture不会启动服务。
$env:FRAMEWORK_BACKUP_MYSQL_CONTAINER='bigdata-major'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_mysql_backup.py -q -rs --tb=short
```

fixture只移除本次成功创建且无连接的两个数据库，以及本次mode600 option file。
不dump或恢复共享库全表、不备份数据库用户／全局权限／GTID／服务器配置。
配置消费者等价不代表正式API审批跨MySQL恢复或全系统一致恢复已验收。

## 代码审查冻结问题集评分（v4 D／§13.4，实施记录 §313）

`scripts/code_review_quality_gate.py` 是离线评分入口，不调用模型或启动服务。
首组 `tests/fixtures/code_review_quality_v1.json` 固定本项目真实Git源码与SHA256，
覆盖§311的UTF-8采样误拒、分类先整文件读取两个已复现缺陷及修复后对照。
修复后对照只说明两个目录内问题不存在；新有效发现须修订后续数据集，不能自动算误报。
该有限历史回归对不是完整业务项目质量集，合成capture通过不证明真实模型发现能力。

在`Agent_Server`运行，输入均为JSON，captures／adjudications为列表：

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m scripts.code_review_quality_gate --dataset tests/fixtures/code_review_quality_v1.json --captures <本次捕获.json> --adjudications <独立裁决.json> --output-root artifacts/review-quality
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_code_review_quality_gate.py tests/test_quality_gate_reporting.py tests/test_code_review_file_boundaries.py tests/test_framework_structured_result.py -q -rs --tb=short
```

第一条无需外部服务；第二条包含原结构化持久化消费者，需要事先可用且获准的测试PG／Redis，
按原夹具设置`RUN_LIVE_POSTGRES_TESTS=1`、`RUN_LIVE_REDIS_TESTS=1`及`PYTHONPATH=$PWD`。
不要为该命令安装依赖或自动启动服务。输入schema可从脚本中的`Dataset`、`Capture`、
`Adjudication`查看，`digest()`是规范JSON的SHA256（不是缩进后的文件字节hash）。

| 输入 | 必需内容与含义 |
| --- | --- |
| dataset | 数据集／评分版本、逐case真实revision、相对文件范围和原Git blob摘要、已知问题锚点及真实回归来源；格式版本为整数1 |
| capture | 同一数据集摘要和case ID、原`FrameworkCognitiveResult`、model key及配置／Prompt／Skill／工具／环境摘要、runtime版本和来源种类；独立保存调用数／输入输出Token／耗时，未知为null |
| adjudication | 完整capture摘要、rubric版本、评审者标识和已完整评审的声明；每项引用实际输出片段和原引用，独立判断matched_issue／false_positive／valid_out_of_catalog |

裁决输入由独立评审者负责其语义判断，脚本只检查绑定、计数及源码位置，不认证评审者身份或
capture真实性。报告明确`capture_authentication=not_performed`、
`score_basis=supplied_adjudication_bound_to_capture`。模型的evidence_refs仍是建议中的声明，
本评分不将它们升级为可信工具证据、领域结果、应用完成或恢复许可。

有限目录要求已知问题无漏报、误报、重复或错误引用；合法引用区间只需包含对应问题锚点，
不强制恰好单行，越界／目录外路径不读取。新有效问题记partial并要求下一版目录，不能罚为FP。
无capture为not_run；无独立裁决为pending_adjudication；未知指标保留null／partial，
零分母precision／recall为null。语义TP与引用错误分开计数，不能用平均分覆盖确定性错误。

每次在新的UUID目录先写running，之后保存报告和经过验证的dataset／captures／adjudications原件；
报告含run ID、实际评分脚本字节摘要、三份输入的规范摘要和逐case来源／配置／测量。
原件含模型输出与评审内容，仅作本地证据，
不自动提交或外发；摘要报告不复制源码或模型正文。Git读取失败另保留完整command.stdout／stderr。
重跑创建新目录，不覆盖旧报告或旧裁决原件。进程被杀留下running不算通过。
passed／failed／partial分别exit0／1／2，所有报告始终`release_ready=false`。

§313已验证评分器、真实历史缺陷复现和官方图读取／结构化结果消费；模型答案与独立裁决在测试中
均为受控输入，不能据此填写供应商质量分数。正式API／独立CLI capture接线、更多真实业务样本、
独立语义复核、经授权的真实模型／完整工具轨迹与成本性能对比、跨基线容差及模式发布仍待验收。

## 已提交审查结果的只读捕获（v4 D／§12.2、§13.4，实施记录 §314）

`scripts/capture_code_review_quality.py` 从原 message task 的正式 project／Session／Turn
读取已提交的代码审查结果。在同一 PostgreSQL REPEATABLE READ READ ONLY 事务中复用
`require_application_commit`、`validate_runtime_result_binding`、原图准备输入和根模型账本；
不领取任务、不初始化表、不修复资产，也不执行模型、工具或恢复链路。
事务后通过既有对象端口读取原模型 request 对象，并核对其字节数、SHA256 和配置指纹。
缺少提交证明、原件、预先冻结的评测声明或发生漂移时失败，不从最后一条文本推导结果。

测试运行前，在正式 `SendMessageRequest.context.review_quality` 冻结如下声明：

```json
{
  "dataset_sha256": "<digest(dataset)>",
  "case_id": "sample-boundary-before",
  "files": {"src/application/deep_agents/read_only_backend.py": "<冻结源码SHA256>"},
  "environment_sha256": "<本次评测环境声明的摘要>"
}
```

它绑定评测输入，不能授权任务或证明 Worker 部署环境、实际读取的文件内容；
导出时不读取当前项目文件，也不把文件名／模型引用当作可信工具证据。
原 `FrameworkCognitiveResult`、冻结 Prompt／Skill、实际模型 request 工具 schema 集摘要、
模型配置／运行时版本随 capture 保存。调用与 Token 来自原账本，缺失 usage 保留 null；
耗时复用持久执行区间并集，包含执行信封开销，不能当模型延迟或精确 CPU 时间；
未闭合区间不以导出时间补齐。

```powershell
# Agent_Server；仅连接已获准且正在运行的测试资源，不启动任何服务。
$env:PYTHONPATH="$PWD"
& 'E:/MiniConda3/envs/Agent/python.exe' -m scripts.capture_code_review_quality --dataset tests/fixtures/code_review_quality_v1.json --case-id sample-boundary-before --task-id <原message-task-id> --session-id <原session-id> --capture-kind local_synthetic --output-root artifacts/review-captures
```

每次创建唯一目录，先写 running 报告，再保存 captures.json、observation.json 和终态报告。
报告含 run ID 与实际捕获脚本字节摘要；成功 exported／失败分别 exit0／1，始终
`release_ready=false`。捕获原件含模型输出，仅供本地证据，不自动提交或外发。
capture 中可选的 `origin` 保存原任务／结果生产者／提交者／snapshot 和资产摘要；
导出时间及 PG 观察快照单列到 observation，原事实不变时重复导出的 capture 摘要稳定，
能够绑定同一份独立裁决。离线评分器透传 origin，但仍不认证输入文件或评审者。
旧版没有 origin 的 capture 保持可读，生产 API／DTO／数据库 schema 不变。

本节测试经过真实 PG／Redis、正式 Session 执行入口和固定官方 SDK／本地 HTTP 模型；
对象服务使用既有 ArtifactStorageService 加受控 S3 客户端，模型答案预设。
CLI 在同进程线程内验证入口生命周期，不构成独立进程或生产 API 验收。
实际 RustFS、完整 API／独立 CLI 捕获、真实供应商质量与部署环境仍待验证。

## 真实 API 与独立 CLI capture（v4 D／§12.2、§13.4，实施记录 §315）

`tests/test_code_review_quality_capture_cli.py` 将同一冻结历史问题集分别跑成 before／after
两个 case：正式 API 创建 project／Session／message，Agent v2 Worker 进程通过官方 Deep
Agents／SDK 调用本机受控 HTTP 模型，结果写入真实 PostgreSQL／MySQL／Redis 与项目配置的
RustFS `127.0.0.1:9000`。随后停止 API，使用两个独立进程运行
`scripts.capture_code_review_quality`，再使用独立进程运行评分 CLI；捕获和评分进程均不重跑
模型或 Worker。provider answer 是预设协议样本，不能代表真实模型发现质量。

Redis 使用显式分配且运行前为空的逻辑库；本轮实测复用 DB2，未清空项目 DB0。测试只删除
自有 `qa:*` stream/key，并在结束时确认 DB2 为空。RustFS 先确认随机 bucket 不存在，
只使用该 bucket，结束时删除 bucket 内 8 个自有对象并删除 bucket。项目原有 endpoint／
凭据默认生效；`QA_LIVE_RUSTFS_ENDPOINT`、`QA_LIVE_RUSTFS_ACCESS_KEY`、
`QA_LIVE_RUSTFS_SECRET_KEY` 仅作为显式测试覆盖。旧测试中硬编码不可达的 19000 已移除，
不启动新容器。

```powershell
$env:RUN_LIVE_EXECUTION_CLI_TESTS='1'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='redis://127.0.0.1:6379/2'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest `
  tests/test_code_review_quality_capture_cli.py -q -rs --tb=short
# 两个独立 case：分别 1 passed；case0 132.58s，case1 153.40s；无 skip/deselect
```

每个 case 实际两次模型 request、两次 capture、8 个对象删除，Redis 自有 key 清理后为零；
源文件在第一次 capture 后删除，第二次 capture 仍与第一次 capture 完全相同，原数据库全表
快照不变。评分结果为 `partial`／`pending_adjudication`，`release_ready=false`，origin、
测量和正式项目身份原样透传。首次红测 `quality-api-first.xml` 为 **2 failed**，根因为测试
从不带 `include_graph_state` 的 Session detail 读取图状态；改为调用已有 snapshots API 后，
两个独立 case 均通过。配置入口先红 `storage-config-red.xml` **2 failed／3 passed**，
补充 Settings 默认端口与显式覆盖后 `storage-config-green.xml` **5 passed**。

该证据等级为 E3 的目标依赖／代码审查模式链路（真实 PG／MySQL／Redis／RustFS、独立 API／
Worker／capture／评分进程，模型与业务目标仍为本机受控服务），不等同真实供应商质量、
独立部署制品、备份恢复或生产灰度。完整 E3/E4 和其它模式仍需单独验收。

§1219 质量 CLI 仍须分配无其它连接的空 Redis 逻辑库。退出时按本轮独立库对应的租约命名空间、
原 Session 事件和随机质量队列及其死信逐键清理，先核对资源结清。未归属的键须保留并报告；
启动时为空不授予删除后来写入的其它 qa: 键的权限。证据保留 remaining_redis_keys。

§614 将同一执行段提取为 `execute_frozen_review_case`：显式接收模型写入 DTO、
捕获标签、供应商范围声明和审查输入；原合成测试仍逐次核对两次请求、预设答案、
14／6 Token 与未启动 Worker 前零请求。公共段保留原正式 API／独立 Worker、
snapshot 与捕获结果相等、删除自有源码后重复导出相等、原数据库全行不变，以及
独立评分 `partial/pending_adjudication`、`release_ready=false`。模型仅写入本次
UUID 隔离配置表，不选择或修改共享模型；`external_capture` 和范围声明不认证来源。
该接缝本身不会读取或调用配置供应商，也不提供费用上限。实际供应商执行仍需确认
端点和费用，并单独准备绑定捕获 SHA 的独立裁决，不能用此处合成绿色替代。

§615 的 `tests/test_configured_code_review_quality_cli.py` 提供显式配置入口。只读取得
指定 MySQL 模型，核对操作员冻结的 `model_config_fingerprint`，保留传输、能力、
Profile 和上下文长度，将每次输出明确限制为 `min(原值, 2048)` 后写入 UUID 配置表。
原共享模型不修改；源指纹与执行指纹分别保存在不含凭据的
`configured-review-declaration.json`。OAuth 刷新和 DTO 无法表示的配置须另行验收，
不会静默替换；不兼容的 reasoning 预算在执行前明确失败，错误不带凭据记录输入。

§1218 捕获的 observation.json 按原模型账本顺序给出 output_tokens_by_call，和请求对象摘要逐项对应，
没有 usage 的位置保留 null。配置模型验收核对 capture 摘要、次数、输出合计和每次冻结上限，缺失或超限
不进入后续评分。保留供应商及 SDK 原始计数，不据此推算账单。既有 capture v1 和独立裁决格式不变。

该入口沿用每 case 最多 4 次调用、1000000 根 Token 预留和 300 秒，两个固定 case
最多 8 次调用。Token 预留采用现有字节估计，**不提供金额硬上限**；需在实际执行前
确认配置端点、固定源码传输和费用，必要时核实单价／账户额度。固定审查输入不包含
问题目录答案；实际质量仍需绑定捕获 SHA 的独立裁决。默认关闭的节点不能因合成绿色
而打开，不因 `external_capture` 标签认定真实供应商已认证。

```powershell
# 仅在端点与费用已明确授权、Redis URL 已确认专用空库后设置。
$env:RUN_CONFIGURED_CODE_REVIEW_QUALITY_TESTS='1'
$env:RUN_LIVE_EXECUTION_CLI_TESTS='1'
$env:QA_REVIEW_MODEL_KEY='<获准的现有模型key>'
$env:QA_REVIEW_MODEL_CONFIG_SHA256='<获准源配置的model_config_fingerprint>'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='<显式分配的专用空Redis库URL>'
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest `
  tests/test_configured_code_review_quality_cli.py -q -rs --tb=short
```

`tests/test_configured_review_quality_loopback_cli.py` 仅以合成配置和本地 HTTP 验证该
caller／原质量链及实际 wire。它故意使用 `external_capture`，仍必须得到
`capture_authentication=not_performed`、`pending_adjudication` 和
`release_ready=false`，不能作为真实端点或问题发现质量验收。

§616 首次已授权配置实测在 before case 得到 `interrupted`：日志证实三次真实请求／
响应／账本结算、原生图终态读取后 `structured_response=None` 被原统一投影器拒绝，
不是完成的质量捕获。after 因首失败停止而未运行。原清理未保留模型对象原文，故不能
从该次日志推出供应商具体响应、usage 或缺少结构化结果的进一步原因。

原质量 helper 现在在停止自有进程后、清理自有资源前保存
`quality-runtime-evidence/`：原隔离 PostgreSQL 全表／checkpoint／账本行，以及本次
唯一 bucket 的每个模型对象原 bytes、URI、长度和 SHA256；复制前后数据库全行必须
相等。这些副本仅为 `read_only_test_observation`，不授予完成、恢复或重发权限。
本地 `test_code_review_quality_failure_cli.py` 复现 plain stop 导致缺结构化结果的已证
失败形态，要求错误仍被拒绝、真实 wire 的 `tool_choice=required` 保留、证据存续后
自有资源准确清理。该本地响应不是第一次供应商实测原始响应，不以类比代替根因。

§617 单独执行剩余 after case 仍失败，当前配置端点未满足选定的结构化结果契约，
不能进入质量评分或发布。三次实际请求都包含 `required`、cognitive tool schema 和
`max_completion_tokens=2048`；末次原生响应无 tool call、`finish_reason=length`，
含文本／Markdown JSON 和重复工具标记，投影器正确拒绝。末次供应商报告输出 5051
Token（其中 reasoning 3003），原账本保留报告值，不把请求限制解释成端点费用硬限，
不按 2048 截断消耗。该次 wire observation 的 `response_complete=false` 原值保留，
不宣称已证明 HTTP 全流消费；原生响应和已捕获片段的来源分别校验。

`tests/fixtures/configured_review_missing_structured_v1.json` 是这次失败原生消息的
脱敏回归：只移除运行身份，保留内容、终止原因、usage、请求契约和原对象 SHA；
不采纳其中模型问题断言。`test_configured_review_response_replay.py` 用官方框架离线
重放，要求缺结构化结果仍被拒绝、无额外模型重试、报告 usage 不被请求上限改写。
它不是供应商修复或质量通过。两次实测共 6 次请求后已停止付费执行；before 首次响应
未保留的限制继续保留，不能将 after 原件反推为 before 响应。

既有 `tests/test_code_review_execution_cli.py` 的 `complete` 与 `asset_gap` 边界分别验证
正常终态和结果资产缺窗后的独立 recovery-finalizer；既有
`tests/test_code_review_stream_cli.py` 的 `complete` 边界验证原生 provider 前缀持久化、
重放和无重复副作用，`interrupt` 边界另验证中断后的相同终态约束；`queued_followup` 与
`interrupting_followup` 继续验证排队输入和中断中的后续输入不重放旧效果。它们复用同一现有
RustFS／DB2 夹具，测试结束后需核对并清理本次唯一 `qa:*` 键；`after_asset`、
`after_snapshot`、`final_transaction`、`projected` 与 `snapshot_second_loss` 继续覆盖更晚
的结果／snapshot／application 投影恢复窗口。该矩阵仍不覆盖真实供应商或 E4。

`tests/test_code_review_recovery_followup_cli.py` 另验证旧回合已进入恢复排队时提交新输入：
旧回合被取消，新的 Turn 只保留一次当前用户输入，旧工具结果／模型调用不能覆盖新 Turn。
该测试仍属于受控 provider 的 E3 恢复契约，不代表真实供应商或生产灰度。

API 测试模式的正式 `case_execute` CLI 另有独立边界，包含 TestRun／RunItem／审批／
Assessment／领域 API Runner，不能由代码审查 capture 证据替代。

本轮 formal `complete` 的真实红测已保留在实施记录 §323；既有结算契约的三个选定
PG／Redis 测试另行通过，说明“原 Assessment 原件结算、读后重新核租约、真实 Run 锁等待
不能消耗 pre-wait lease”局部内核仍满足既有契约，但不能覆盖 formal 多审批长链的失败。

`settlement_rollback` 也必须看到受控 SQL gate 才能证明回滚窗口；若 final approval
Worker 在到 gate 前已因原 RunItem lease 失活而安全 defer，测试结果保持失败，不能把
“没有写入结果”当作回滚通过。

实施记录§326的审批原件优化仅限同一事务内：结果retention解析history一次，
历史遍历复用已锁定root，每个predecessor的admission／decision／Worker／native／
投影及repark receipt仍完整核验。跨事务原件漂移、messages比较、能力关闭和末尾
lease fence必须保留。新增真实PG回归见`test_controlled_case_approval_result_history.py`
的`test_result_retention_reuses_resolved_history_for_material_read`与
`test_locked_history_reads_root_once_but_validates_every_predecessor`；读取次数只证明
消除了事务内重复工作，不能代替正式API／CLI、回滚／停止、完整漂移反例或性能验收。

§619 的真实 formal 失败另定位到事件集合在同一事务内逐条重写整个 retained checkpoint，
18 条事件持有 owner 行锁使原 RunItem 续租连续锁忙。批投影保持逐事件原意／原件／hash
核验，在锁定 cursor 内累积 receipt，整个集合只写一次 checkpoint；事务末尾仍执行
原 continuation／turn／runtime owner fence。`test_framework_event_batch_projection.py`
同时验证一次原件读取、一次 checkpoint 写入、漂移／回滚／ACK 丢失／取消／并发／
最后三种 lease 失效。计数回归通过后还须重跑原 `settlement_rollback` 全链；不延长
租约或等待、不以批内计数代替完整自然失租样本或全部历史故障验收。

## 正式 case_execute 接线专项（实施记录 §205）

当前固定环境为 `E:\MiniConda3\envs\Agent\python.exe`，不通过 uv 同步或安装依赖。
以下从 `Agent_Server` 执行，只使用已运行的隔离 PostgreSQL／Redis：

```powershell
../scripts/clear_uv_environment.ps1 -ProcessOnly | Out-Null
$env:PYTHONIOENCODING='utf-8'
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:RUN_LIVE_REDIS_TESTS='1'
$env:RUN_LIVE_DOCKER_TESTS='0'
$env:RUN_LIVE_MYSQL_TESTS='0'
$env:RUN_LIVE_PLAN_RUN_CREATION='0'
& E:\MiniConda3\envs\Agent\python.exe -u -m pytest tests/test_controlled_case_dispatch.py -q -rs --tb=short
```

本轮定向实际 29 passed／exit 0：四种官方 SDK 对本机合成 HTTP，正式双归属领取、
工具证据／唯一 finalizer／Assessment／原子结算、writer 关闭只读 ACK、资源等待和
缺能力／缺装配、原资源／双租约监控、真实取消／Redis 换 owner／Worker 总截止。
失权／总截止门设在 executor 进入前，证明取消等待者、pending 与资源收拢，**不是**
已运行 SQL／外部命令停止证明；提交成功后受控丢失调用回复另核只读 ACK、不增效果。
审批等待验证原生结果不被误 ACK／失败或自动重放，尚未授予业务审批继续资格。

这不是完整发布质量门：生产 writer 关闭，无付费模型、真实业务目标、独立正式执行
进程强杀或全 E3／E4 验收。扩大受影响回归的最终真实结果另见 §205，不与该29项重复累加。

最终交付复验4文件实际 **70 passed／exit0，无skip／deselect**：本专项、原仅结算
Dispatcher／独立进程，以及原9个交付窗口和新增真实PG短锁预算用例。此前17文件大组
为753 passed／1 failed／1 skipped，失败故障来源保持断言后修正并纳入上述70项；
未重新完整跑17文件，不称其最终全绿。MySQL生命周期参数仍未验收。

§618 的 `tests/test_restricted_controlled_case_cli.py` 复用原
`test_controlled_case_execution_cli.py` 的完整 `complete` 边界，正式 API／TestRun
Worker／Agent v2 Worker 走同一固定版本、三审批、真实 loopback HTTP 效果、正式结果
与终态重放链。helper 仅接收可选 runtime、对象桶、任务流和显式 stream 观察 URL，
默认行为保持。组合使用两套原锁独立安装、精确源码、原 PG40／MySQL5 预初始化身份、
Redis42＋observer11 和四桶 STS；业务身份不取得 DDL／管理权限，XINFO STREAM 的测试
观察用明确的维护连接。

该专项要求原 source safe 对象和 16 个模型对象逐字节核对、全部业务进程来源／运行
身份、原 PG 结构／checkpoint migration 和 MySQL 预期一次模型写入之外的原件保持。
接缝分段测试不是该完整组合的通过证明；真实命令、红绿、独立安装及撤权证据逐项追加
原实施记录。此处模型及订单目标均为 loopback；真实供应商品质、其余恢复边界、
跨主机和全部其它模式另验，不据此授权发布。

§619 同一受限组合新增原 `settlement_rollback` 边界：最后一次审批已保存 Assessment
与模型／工具事实，在正式结算事件事务阻塞点强杀。自有 SQL 门／精确 backend 终止
显式使用维护身份，业务与原 `case_settle` 后继保持原受限账号，运行权限不扩大。
必须核原 checkpoint／snapshot／native 表／四条模型账本和已判 Assessment 保持，
恢复只补正式结算，终态重复投递不新增模型／HTTP 效果；原 helper 的全部断言保留。
该专项与 `complete` 共用原测试及身份生命周期，默认 maintenance 参数保持原账号。
其余停止／备份恢复边界、全部模式和真实供应商品质仍独立验收。

§621 将同一受限矩阵扩至原 `stop_before_admission`：在正式结算与后继准入的两个
SQL 门分别强杀，原 API 停止后只保持未完成事实。必须消费 `formal-stop-evidence`，
核对 Session interrupted／不可继续、Run／Item running／无 result、原件与 lost 身份
保持、零 `case_settle`，以及两次重复投递后 agent／run 各一条 PEL、零 dead letter。
它继续使用同一固定用例／三审批／三 HTTP 效果、16 对象、九个独立业务入口和原权限
生命周期。此处停止不表示正式测试已完成；完整命令、结果及环境限制见 §621。
队列流尾观测与原正常路径共用显式 `stream_observer_url` 维护观测接缝；运行 ACL42
及 metrics observer11 都不含 `XINFO STREAM`，不得为完成测试给业务身份扩大权限。

§622 的 `test_restricted_controlled_case_restore_cli.py` 复用原 `database_restore` 正式链，
源生产者按既有维护夹具运行，停止全部生产者后完整备份／恢复 PG；恢复后的 API、第三
审批 Worker 和终态 ACK／重投改由原 PG40／MySQL5、Redis42＋observer11 与四桶 STS 身份
执行。原 `restored_runtime_factory` 接缝沿 manifest 同类实现，在原恢复事务之后、API
重启之前选取身份，撤销运行账号后才删除自有目标库。必须保持原 140 条正式断言、全表
恢复摘要、原 native／Session／Task／12 个既存模型对象，再完成剩余 DELETE、16 个模型
对象和唯一正式结果。源生产者受限、MySQL／Redis／对象自身恢复及完整其它窗口另验；
本节点不能代表全介质恢复或源生产者受限组合已经通过。
恢复身份的 key 范围必须包含实际冻结的 v2 流及死信 key；formal 默认 v2 namespace
与 TestRun 前缀不同，不能只从其中一条流推导所有权限。命令仍固定 ACL42／observer11。
原件采集器先读真实 DDL／行以打开空表，再在会话 `information_schema_stats_expiry=0`
下取当前自增计数并恢复原会话值；仍比较计数、完整 DDL、物理 ID 与行 SHA。不得把首次
空表的 NULL 统计映射成 1 或忽略字段，冷表回归见 `test_mysql_runtime_originals.py`。
模型对象验收在源 runtime 的 `yield` 返回后、原 `isolated_runtime` 退出前执行；该原夹具
退出时会删除自有模型对象。完整业务／目标库／受限账号已结束不等于源对象仍在退出后
可读，不得延后到清理之后验证，也不得为验证禁止原清理。

§623 同一恢复 wrapper 新增原 `completed_database_restore` 窗口：源正式结果、三个
HTTP 效果与 TestRun ACK 均完成后，完整恢复 PG，并在本轮专属桶中删除／确认缺失／
按原 URI 恢复 16 个模型对象。重复对象恢复必须核验已有字节。恢复后的四个受限入口
仅为新 API 与原 Task／Run 重投；模型请求为零、目标 PG 全表摘要与进入受限身份时
相等，原 Result ID／Task／Session 摘要保持。源七入口仍为维护夹具，MySQL／Redis
保留原处；此窗口与待审批恢复分别验收，不据此宣称源受限或全介质迁移已完成。

§624 同一 wrapper 扩至原 `redis_database_restore`：第三项待审批时先停全部生产者，
完整恢复 PG，再仅删除本轮显式 Redis 原键并使用原 DUMP／RESTORE 归档恢复。原 helper
严格比较原生值、绝对过期时间及原 Run PEL 的 message／consumer／delivery 身份，恢复后
才进入原受限运行身份。wrapper 另外读回归档长度／SHA、manifest 全键与原记录及每份
native bytes，不向 runtime ACL 增加 DUMP／RESTORE／PEXPIRETIME／管理能力。源五维护
入口、恢复六受限入口，MySQL 与模型对象仍保留；不能据此宣称全介质迁移或源受限。
原启动超时必须保留首异常；只有取得本轮 Session ID 才将其事件键加入清理集合，已知
v2 流和死信始终清理。`test_controlled_case_startup_cleanup_cli.py` 使用真实资源和 API
启动进程，仅注入原 readiness 失败验证异常可见与所有自有资源回收。

§625 同一恢复 wrapper 扩至原 `mysql_redis_database_restore`，复用原一致 manifest 的
维护恢复 CLI，再进入原 PG40／MySQL5、Redis42＋observer11 和四桶 STS 运行身份。
必须验证 manifest 与 closure／全部归档摘要、源与目标五张 MySQL 表、原 Redis PEL、
13 个原对象和原路径历史附件下载，再继续原第三审批与终态幂等。维护恢复 CLI 单列为
第六个维护入口，恢复后的六个业务入口才属受限消费者；源生产者仍为维护夹具。
不得把 schema2 的本轮进程停写证明扩称部署全局停写或 strict retention／E4 已完成。

§626 原正式 helper 在源进程停写后，经 `restore_maintenance_settings` 选取显式
`maintenance_settings` 的 PG／MySQL 与 Redis 身份，保留当前库、表、队列、checkpoint、
冻结策略及其它材料；两个输入均不得改变。待审批与完成态恢复使用同一规则，manifest
恢复后的模型配置读取须绑定目标库。真实受限 PG 专项验证原登录仍无建库／管理权限、
checkpoint 与 pending writes 恢复相等、源保持和目标清理。它只证明维护选择接缝及原
恢复器，源／目标均受限的完整正式进程组合仍须单独验收。

§627 `test_source_and_target_restricted_formal_restore_cli.py` 复用同一恢复 wrapper 的
显式 `source_identity="restricted"`，先运行原三项预初始化消费，再在源 PG40／MySQL5、
Redis42＋observer11 与四桶 STS 身份下完成待审批前的正式链。维护配置仅用于停写后的
备份恢复，目标使用另一组受限身份继续原审批；禁止给源角色新增管理命令或绕过原
API／Worker。必须保留原 140 条正式断言及 wrapper 原件 oracle，核源物理结构／MySQL
原件、两组实际账号不同、11 个正式入口和两组数据库／四个 Redis 身份全部撤销。
本节点只验 `database_restore`，源受限的其余三个恢复窗口仍须分别实跑。

§628 同一源／目标受限 driver 扩为原四恢复窗口。覆盖测试从原 wrapper 的 boundary
参数逐项比较，完整链仍须在同一新双原锁环境串行执行。完成态为源七／目标四业务
入口，待审批 PG／Redis 为源五／目标六，一致 manifest 另有一个维护恢复 CLI；
维护入口不能算作受限业务入口。所有窗口保留原 messages／原件／正式结果／幂等、
源 MySQL 单次 upsert 与物理结构、两组账号／四 Redis 身份和对象撤权断言。

## 原有质量门与历史命令

在 `Agent_Server` 目录使用现有环境运行，不自动安装或升级依赖：

```powershell
uv run --no-sync python scripts/run_test_quality_gate.py --profile diagnostic
uv run --no-sync python scripts/run_test_quality_gate.py --profile postgres-core
uv run --no-sync python scripts/run_test_quality_gate.py --profile session-store
uv run --no-sync python scripts/run_test_quality_gate.py --profile sql-lifecycle
uv run --no-sync python scripts/run_test_quality_gate.py --profile redis-core
uv run --no-sync python scripts/run_test_quality_gate.py --profile browser-core
uv run --no-sync python scripts/run_test_quality_gate.py --profile docker-core
uv run --no-sync python scripts/run_test_quality_gate.py --profile model-hitl
```

| 分组 | 固定测试范围 | 环境与执行含义 |
| --- | --- | --- |
| diagnostic | 当前 `tests/` 的全部可收集用例，包含本机未入 Git 的用例 | 所有声明的 live 开关关闭；仍有未加开关的本机 Redis 用例，不能当作离线套件。跳过/排除/xfail/未执行记 `partial`，不是全部通过。 |
| postgres-core | `test_live_compaction_ownership.py` | 真实 PG/Redis 的压缩领取、续租、所有权与向量写入契约；不代表全部数据库或模型链路。 |
| session-store | `test_session_store_value_contract.py` | 内存与真实 PG 的值隔离、计数、正文、汇总回执、正常备份时间排序/筛选与 UTC 连接契约；项目和会话使用隔离表，未覆盖历史部署时间迁移或完整模型业务。 |
| sql-lifecycle | `test_lifespan_resource_cleanup.py` | 启用 PG/MySQL 开关，只读查询验证正式 lifespan 的池释放、共享所有权及无关配置保留；业务初始化用成功替身，另有受控异常/取消用例，不代表完整业务启动或生产关闭故障复现。 |
| redis-core | `test_live_redis_task_delivery.py`、`test_live_hot_memory_store.py` | 真实 Redis 队列、毒消息、保留和热记忆契约；按既有测试启用 PG 开关，PG 连接也须可用。 |
| browser-core | `test_live_browser_lifecycle.py` | 已安装 Chromium 的生命周期、作用域与边界契约；不代表前端 GUI、Electron 或真实模型端到端。 |
| docker-core | `test_live_resource_leases.py` | 本机 Docker、PG/Redis、测试镜像和资源租约；执行已有集成测试和其测试资源清理。 |
| model-hitl | `test_live_deep_agents_hitl.py` | 已配置模型、应用依赖与本机服务的 HITL；会实际调用模型并启动测试服务，仅在对应验收环境执行。 |

这些是显式核心分组，不是完整发布矩阵。录制、回放、Memgraph、向量重建、容量/soak、真实邮件供应商等需要继续定义和执行独立分组。单组成功不能自动批准发布；所有报告均保留 `release_ready: false`，没有汇总器将它们包装成发布通过。

局部回归使用独立 `targeted` 分组，不允许替换固定分组的测试范围：

```powershell
uv run --no-sync python scripts/run_test_quality_gate.py --profile targeted --target tests/test_integration_route_status.py
```

`targeted` 的 live 开关也全部关闭；测试路径和 pytest node ID可重复传入，但不接受 pytest 选项。没有暗藏的 Gemini、租约或其他排除项。环境分组遇到 skip、xfail、xpass、deselected、未执行或空套件，均不会返回通过；失败和收集错误保留 pytest 非零退出码。`diagnostic` 的部分覆盖允许退出 0，只表示实际执行的断言未失败，报告状态仍为 `partial`；不得把此退出码用作发布审批。

每次在 `artifacts/test-gates/<UTC时间>-<分组>-<唯一ID>/` 保存：

- `report.json`：Git HEAD、工作区是否有变更、平台/Python、已安装依赖版本、非敏感 live 开关、实际 pytest 参数、逐条 setup/call/teardown 结果、跳过原因、收集错误、退出码和所选测试文件哈希。清理失败优先于 call 成功；中断未执行的条目不会变成通过。
- `sources.json`：源码、测试、脚本与 pyproject 的 SHA-256 清单，额外列出未入 Git 的本机测试。不能仅凭 commit 号声称本机结果可由干净 checkout 重现。
- `junit.xml`：pytest 的标准 CI 结果。JSON 不复制失败堆栈、捕获日志、局部变量或凭据；JUnit/控制台失败信息按测试工具原行为输出，归档前遵守项目脱敏规则。

先保存 `running` 元数据，执行结束再写终态；进程被强杀留下 `running`，不能当作成功。重跑创建新目录，不覆盖原失败记录。配置凭据、`.env` 和模型密钥不进入版本清单；运行环境的完整隔离与配置签名仍需后续治理。

CI 可上传整个单次结果目录，并检查对应分组的 `gate_exit_code` 和 `status`。当前没有新增或宣称已运行 GitHub CI：本项目是父 Git 仓库中的子目录，其 `.github/workflows/code-governance.yml` 不位于 Git 根目录，且内容仅做治理扫描；实际托管 CI 的入口、运行器和完整发布矩阵仍待接入。

`scripts/run_code_governance_gate.py` 对接现有治理运行时。工作流上传的 `governance-report.json` 和 `governance-report.md` 只保留门禁结论、策略决策、风险分数、汇总计数和扫描器状态，不发布本机路径、命令、标准错误、源码或发现证据。策略阻断、运行出错或已选择执行的扫描器返回 skipped / failed 时，CLI 退出 1。仅在本地核对提交范围时，不传 `--run-external-scanners`，此时扫描器计数为 0，不能据此确认托管 CI 或外部扫描已通过。

存储时间验证沿用 `storage_utils.ensure_utc_datetime` 的既有约定：无时区时间表示 UTC，带时区时间转换为对应的 UTC 时刻。应用 PostgreSQL 池通过 libpq `options=-c timezone=UTC` 固定连接时区，避免服务器/角色默认时区改变无时区 UTC 的含义；不修改数据库全局配置。内存排序和时间筛选采用同一比较规则，保留已有返回字段格式。此前在非 UTC 连接中写入的历史记录不会被自动纠正，需要结合原始事件来源核查，不能一律平移 8 小时。依据：[PostgreSQL 时区解释](https://www.postgresql.org/docs/current/datatype-datetime.html#DATATYPE-TIMEZONES) 与 [libpq options](https://www.postgresql.org/docs/current/libpq-connect.html#LIBPQ-CONNECT-OPTIONS)。

依据：项目内 `项目借鉴/llm-testing-course/评测工程化与CICD.html` 的数据/标准/基线版本化与结果归档要求；pytest 官方 [公开 hooks/API](https://docs.pytest.org/en/stable/reference/reference.html) 和 [JUnit XML 输出](https://docs.pytest.org/en/stable/how-to/output.html#creating-junitxml-format-files)。不新增报告插件依赖。


前端会话事件的时间消费可以独立重放。先在 agent_web 运行 npm test 和 npm run build，再在 Agent_Server 运行：

```powershell
uv run --no-sync python -m scripts.frontend_time_browser_probe --output artifacts/test-gates/<本次唯一目录>/browser.json
```

探针使用已安装 Chromium，随机 loopback 端口、独立内存 SessionStore、正式 SessionService 创建/历史/SSE 路由和正式构建产物；启动目录/健康/工具任务列表为成功夹具，没有调用真实模型或供应商。UTC、上海、纽约各创建一个正常会话，比较实际 SSE 日志显示与同一事件 HTTP 历史的 UTC 时刻，并记录页面、HTTP、异步循环错误和产物 index SHA-256。异步循环错误保留原输出并使报告 partial/退出 1；成功仍 release_ready:false。用新目录保留每次结果，不覆盖失败记录。冻结的普通 API 样本位于 agent_web/tests/fixtures/session-created-utc.json，组件回归不伪造时间生成逻辑。

## 独立框架 Worker 超时诊断

`tests.framework_worker_diagnostics.framework_worker_process` 是轻量 spawn 入口；原 `tests.test_framework_task_control.framework_worker_process` 继续导出同一函数，参数不变。默认保持 WARNING 日志；无论开关状态都不安装或触碰进程级 watchdog。排查 v4 C/H07 的非稳定强杀／接管超时时，可以在确认本地测试 PG/Redis 可用后显式设置 `QA_FRAMEWORK_WORKER_DIAGNOSTICS=1`：

```powershell
# 工作目录 Agent_Server；只使用已有隔离测试环境，不启动生产服务。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:PYTHONIOENCODING='utf-8'
$previousDiagnostics=$env:QA_FRAMEWORK_WORKER_DIAGNOSTICS
$env:QA_FRAMEWORK_WORKER_DIAGNOSTICS='1'
# 每次选择新的私有日志名，保留原失败，不覆盖或把重跑当成首次全绿。
New-Item -ItemType Directory -Force -Path ../.codex-logs | Out-Null
$log=Join-Path ../.codex-logs ("framework-worker-" + [guid]::NewGuid().ToString('N') + '.log')
try {
  ../.venv-framework-v2/Scripts/python.exe -u -m pytest `
    tests/test_framework_task_control.py tests/test_framework_approval_recovery.py `
    -vv -s -rs --tb=short *> $log
  $result=$LASTEXITCODE
  Get-Content -LiteralPath $log -Encoding UTF8
} finally {
  $env:QA_FRAMEWORK_WORKER_DIAGNOSTICS=$previousDiagnostics
}
exit $result
```

这个开关只被测试子进程 helper 读取，不是生产 Settings 配置，也不会启用模型、目标或生产路由。当前共用该 helper 的原生审批、原结果投影和仅结算 Worker 均可沿原调用使用；其他自建进程入口不会自动获得此诊断。

实施记录 §204 将原无绑定 Agent 测试的 `tests.test_agent_task_dispatch.worker_process` 也接到同一轻量模块：它继续导出兼容别名，实际 target 为 `tests.framework_worker_diagnostics.agent_worker_process`；原执行体保留为 `_run_agent_worker`。仍使用同一开关、同一三个阶段事件和异常传播规则，不改变原父进程15秒期限、强杀位置、队列、领域状态或租约。该接入只补诊断缺口；某次复验通过不证明此前未捕获首因的进程超时已经修复。

启用后：

- 沿现有 `configure_logging` 输出 INFO 生命周期事件，以 task／attempt／worker 关联原领取、执行、原生继续、收尾及资源释放；不新建一套业务 Trace。
- 在子进程函数入口、原重型 fixture 模块导入后、作用域退出时记录 `framework_test_worker_entered`／`framework_test_worker_fixtures_loaded`／`framework_test_worker_exited`。后两者的 `operation_seconds` 均为自进入作用域起的累计耗时，能区分 fixture 导入前后；不是完整解释器启动时间或每个业务操作的精确耗时。
- `error_type` 只记录未处理异常类型，不记录 Settings、绑定、凭据或异常正文；原异常／取消原样传播。退出事件不等于业务成功，强杀不会运行 finally；没有后台采样线程，不终止、取消、重试或延长执行。

P0 审批恢复强杀用例的 `reconcile_after_commit` gate 使用 45 秒父侧观察上限，原因是本机
Windows spawn 的完整框架 fixture 冷导入实测约 8–15 秒，历史窗口最高约 19 秒；该上限只属于
测试 gate，不改变生产租约、Worker 行为或消息断言。若 gate 超时，仍保留子 Worker 存活状态、阶段
日志和原任务事实，不把超时当作业务成功或租约拒绝。

本轮曾试用原生 `faulthandler.dump_traceback_later`，但当前 CPython 3.11.16 在真实 Worker 和独立导入实验中都出现采样期间 `0xC0000005` 崩溃，故已撤掉该路线，不作为诊断命令提供。官方 [CPython #158200](https://github.com/python/cpython/issues/158200) 也报告了采样读取代码元数据时的崩溃风险，但版本／系统与本机不同，不能据此宣称已确定本机原生缺陷的精确根因。旧失败日志保留，见实施记录 §107。

需要单独检查导入链时，使用现有解释器的标准选项，不执行 Worker 或 pytest fixture；每次保留新日志：

```powershell
$log=Join-Path ../.codex-logs ("framework-import-" + [guid]::NewGuid().ToString('N') + '.log')
../.venv-framework-v2/Scripts/python.exe -X importtime -c "from tests.test_framework_task_control import _run_framework_worker; print('fixture_import_completed')" *> $log
$result=$LASTEXITCODE
Get-Content -LiteralPath $log -Encoding UTF8
exit $result
```

`-X importtime` 自身有测量开销，不是生产性能基线，也不代表所有 spawn 阶段。阶段日志不覆盖解释器启动、spawn 准备、轻量模块自身／日志设施导入和参数反序列化，不提供线程栈或完整 asyncio await 树。原父进程期限、租约、强杀点、owner 判定和原生消息断言保持不变。既有 INFO 日志不承诺自动脱敏全部业务上下文，原始输出仅保留在私有证据目录，归档前另行脱敏。没有捕获失败首因前，即使复验通过，也不能宣称历史 C/H07 超时已经修复。

依据：本机 CPython `multiprocessing.spawn._main` 在调用进程 target 前先反序列化进程对象；沿 [Python 3.11 spawn 约定](https://docs.python.org/3.11/library/multiprocessing.html#the-spawn-and-forkserver-start-methods) 将 target 留在轻量模块；[Python 3.11 命令行说明](https://docs.python.org/3.11/using/cmdline.html#cmdoption-X) 与本机 `--help-xoptions` 确认 `-X importtime`。

## 原生 transcript 的 Session metadata 边界（v4 B／§5.2 子集）

`framework_transcript_asset` 是服务端发布且不面向展示的 metadata 字段：公共 Session Create／Update 均拒绝该键（HTTP 400），包括摘要合法的完整资产、空对象和 null；拒绝时不保存其他偏好／metadata，也不追加偏好变更事件。`session_metadata_write_rejected` 日志只包含保留键名，不记录提交的正文或原生 provider 数据。

SessionDetail 使用既有内部字段过滤机制，不返回该字段；读取不删除或改写存储原件，普通 metadata 更新与可信服务端路径仍可用。Session API 契约测试还通过 Runtime 原有新 Turn 入口核对完整原生前缀，保留内容块、工具调用配对、provider 扩展字段与消息身份，不以脱敏后的展示文本重建运行历史。

```powershell
# 工作目录 Agent_Server；先确认现有测试 PG/Redis 可用，不启动服务。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:PYTHONIOENCODING='utf-8'
../.venv-framework-v2/Scripts/python.exe -m pytest `
  tests/test_session_project_binding.py tests/test_session_store_value_contract.py `
  tests/test_deep_agent_runtime_adapter.py tests/test_framework_finalization_projection.py `
  -q -rs --tb=short
```

边界用例采用进程内 ASGI／内存 SessionStore 与合成原生消息；消费方回归另覆盖真实 PostgreSQL／Redis 的既有隔离 fixtures，不能把二者混称真实供应商验证。该项不证明快照、导出、追踪或其他 metadata 字段均完成隐私审计，也不为历史存量资产补发来源证明；覆盖锚点、legacy 夹层与完整跨 Turn 请求仍按 B 阶段单独验收。已保存的原始失败／成功日志不可覆盖，见实施记录 §108。

## 原生 transcript 的完成与协议闭合边界（v4 B／§5.1.1）

只有已完成的 Runtime 结果、完成快照与无 pending 状态才能发布下一 Turn 的原生资产。等待审批、部分审批、可恢复、失败或中断不覆盖已有完成资产；原 Turn 的完整待处理消息仍保存在原 checkpoint／pending_turn 中，不截断工具批次后伪装成可导入历史。

发布和新 Turn 导入通过 `framework_transcript.require_closed_transcript` 复用已有 `native_terminal.require_closed_native_messages`：拒绝待工具、孤儿／重复工具结果、无效调用及缺失调用身份；沿既有规则允许不同已闭合批次复用 call ID。不因资产摘要合法而跳过协议检查，不丢字段、改正文或回退到展示文本来获得通过。导入校验不 invoke 图／模型／工具，也不替代同 Turn 的 checkpoint 继续。

```powershell
# 工作目录 Agent_Server；使用既有隔离测试 PG/Redis，不启动服务。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:PYTHONIOENCODING='utf-8'
../.venv-framework-v2/Scripts/python.exe -m pytest `
  tests/test_deep_agent_runtime_adapter.py tests/test_framework_native_terminal.py tests/test_session_project_binding.py `
  -q -rs --tb=short
../.venv-framework-v2/Scripts/python.exe -m pytest `
  tests/test_framework_approval_graph_input.py tests/test_framework_approval_runtime.py `
  tests/test_framework_message_result_reconstruction.py tests/test_framework_finalization_projection.py `
  -q -rs --tb=short
```

审批生命周期回归运行官方 Deep Agents、真实本地 PostgreSQL／Redis 和受控模型／工具：初次等待、部分审批都保留上一份完成资产，最终批准／拒绝分支收口后才发布完整新资产，并验证下一 Turn 读取的完整原生前缀及工具效果次数。三类结构化日志只记录身份、阶段／原因、数量或异常类型，不记录正文／provider 扩展值；`framework_transcript_published` 仅在 Session 提交成功后记录。

这项修复不改变资产 schema／运行时绑定，不自动修剪或重发历史非法资产；协议不闭合的存量资产需要对账，不能当作完整上下文继续调用。业务覆盖锚点、legacy 夹层、模型协议兼容性和其余 B 阶段出口仍须单独完成。实际红测、夹具修正及验证结果见实施记录 §109。

## 原生 transcript 的业务覆盖与受理边界（v4 B／§5.1.2–4 子集）

`v2.1.0` 是不可变绑定选定的新上下文能力，不是默认路由切换。新版 Worker 同时理解原 `v2.0.0`；`FrameworkWorkerCapabilities.context_transcript_enabled=False` 明确不受理新版本，旧制品原有的严格版本比较也不放行它。旧绑定、旧资产、已冻结请求与恢复记录保留原语义，不通过客户端 context 开关升级格式。无绑定请求中的伪造 `runtime_binding` 不作为执行／发布依据；客户端提供的 `framework_transcript_preparation` 不成为服务端覆盖证明。

新路径由 `FrameworkContextService` 一次产生原生输入、单向展示投影和准备信息：按已受理 `user_message_id` 与所属 Turn 排序，保留晚落库的前驱回答；排除未来输入、queued、工具展示行和不具上下文资格的内容。相同正文但不同身份的消息均保留。已有 schema-2 原生前缀原样导入，只追加其明确覆盖范围后的合法业务消息和当前原身份，不用文本匹配猜覆盖范围。

准备信息随原 graph input／Runtime 结果资产冻结，记录完整业务覆盖映射、原生输入数量／摘要及绑定模型指纹。唯一 finalizer 仍只在完成且协议闭合时发布；schema-2 另外核对原输入前缀未漂移，并把实际业务输出身份映射到本 Turn 原生输出范围。等待审批保留旧资产，同 Turn 继续只读取原 checkpoint／准备信息，不重读 Session 当前档案装配。

claim 前依据真实阶段语义检查资产兼容性：提交时已有 `submitted` 记录，不能用“没有阶段记录”代替新回合判断。尚未提交图的普通消息检查格式／摘要／模型指纹／协议；已冻结图、审批、原结果恢复及 ACK-only 不因 Session 当前档案变化而重新装配。能力不足抛 `TaskDeferred`，保持 queued／attempt 不变；这不等于双制品部署或跨事务竞态已完成验收。

```powershell
# 工作目录 Agent_Server；先确认既有测试 PG/Redis 可用，不启动服务。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:PYTHONIOENCODING='utf-8'
$env:PYTHONUTF8='1'
../.venv-framework-v2/Scripts/python.exe -u -m pytest `
  tests/test_framework_context_transcript.py tests/test_framework_context_runtime.py `
  tests/test_agent_v2_worker_contract.py tests/test_framework_message_stages.py `
  tests/test_runtime_binding_persistence.py tests/test_deep_agent_runtime_adapter.py `
  tests/test_session_project_binding.py tests/test_framework_graph_input_asset.py `
  tests/test_framework_model_policy.py -q -rs --tb=short
../.venv-framework-v2/Scripts/python.exe -u -m pytest `
  tests/test_framework_approval_graph_input.py tests/test_framework_approval_runtime.py `
  tests/test_framework_message_result_reconstruction.py tests/test_framework_finalization_projection.py `
  tests/test_framework_native_terminal.py tests/test_agent_task_dispatch.py -q -rs --tb=short
```

新集成测试使用官方 Deep Agents、官方 OpenAI SDK、本机环回 HTTP、真实 PG／Redis 和受控工具。分别以无原生资产、带合成闭合原生前缀开局，执行两个完整新 Turn；首回合另覆盖逐项批准，校验等待资产不变、原准备信息续用、一次工具效果、真实请求消息顺序与后续原生前缀保留。SDK 测试响应使用唯一 response ID，不拿重复 fixture ID 冒充真实供应商消息身份。它不证明真实供应商接受合成签名，亦不是新版本独立 Worker 强杀或 E3／E4 验收。

schema-1 没有覆盖锚点，旧位置摘要没有身份映射；新路径明确要求迁移，既不猜锚点也不自动删除旧摘要。模型指纹不同明确拒绝；它不替代 provider／transport 的完整协议描述。框架改写已冻结前缀时明确要求摘要覆盖对账，不能继续声明旧映射有效。统一 PromptAssembly、完整摘要迁移／原生摘要对账、跨协议策略、其余隐私输出面和生产接入仍是 B／后续阶段的未完成出口。真实失败及最终验证结果见实施记录 §110。

## 新 Turn 的共享上下文装配（v4 B／§4、§5 子集）

`v2.2.0` 绑定启用 `TurnContextAssembly`；组合根只创建一份服务，legacy 图注册它的四个原节点，新版 Deep Agents 只调用 context → router → permission → prompt 准备链，不调用旧 planner 或顶层模型循环。原生输入继续由 §110 的身份装配负责，平台上下文放入系统 Prompt；当前输入不再经旧 user envelope 重复注入。模型选择漂移、缺少装配服务、缺少已受理投影或选中 Skill 正文均明确失败，不用 metadata／pilot Prompt 兜底。

实际 Prompt、选中 Skill 主正文快照、检索与观察原件、工具可见集合和有序完整 `ToolDescriptor` 随原 graph input 冻结。审批继续与原结果只读重建不重新读取可变 Skill、设置、Registry 工具描述或运行装配链；工具真正执行仍走当前治理与权限检查。`v2.2.0` 不重复启用官方 SkillsMiddleware，当前也不提供动态 Skill/reference 加载及 deferred tool expansion；包装文案不建议调用不存在的 legacy `skill` dispatcher。不能把这一步说成完整 Skills Harness 已完成。

新语义不覆盖 `v2.0.0`／`v2.1.0`。新版可导入合法 2.1 schema-2 原生前缀，2.1 reader 拒绝 2.2 来源；能力关闭的 Worker 在 claim 前拒领，queued／attempt 不变。能力声明不是生产灰度开关。共享节点事件采用 awaited durable ACK，与原 owner-bound SessionEventSink 配合；同步节点工厂的默认调用方式仍保留给既有消费方。新版 context／prompt 事件不输出用户正文或 Prompt 预览，其余隐私面仍待独立审计。

正式项目集成保留真实 UUID FK：先创建专用 project 表，通过真实 ProjectService 创建项目，再建立隔离 Session／task 表；清理顺序先移除依赖表，再只删除 fixture 自建 project 表，不向默认项目表写入。该用例实际发现原结果读取／审批继续／审批收尾的 SQL 原始 Session UUID 与任务 TEXT 身份比较不一致；相关 SQL 读取边界显式投影 `project_id::text`，与既有任务写入端一致，不删除项目检查、不改变数据库 schema。另验证真正改绑其他项目时，普通／审批原结果读取仍被拒绝。

```powershell
# 工作目录 Agent_Server；使用已有 .venv-framework-v2 和已运行的隔离测试 PG/Redis。
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:PYTHONIOENCODING='utf-8'
$env:PYTHONUTF8='1'
../.venv-framework-v2/Scripts/python.exe -u -m pytest `
  tests/test_framework_turn_context.py tests/test_framework_context_runtime.py `
  tests/test_framework_context_transcript.py tests/test_agent_v2_worker_contract.py `
  tests/test_framework_message_stages.py tests/test_runtime_binding_persistence.py `
  tests/test_deep_agent_runtime_adapter.py tests/test_session_project_binding.py `
  tests/test_framework_graph_input_asset.py tests/test_framework_model_policy.py `
  tests/test_prompt_assembly_service.py -q -rs --tb=short
../.venv-framework-v2/Scripts/python.exe -u -m pytest `
  tests/test_framework_approval_graph_input.py tests/test_framework_approval_runtime.py `
  tests/test_framework_approval_continuation.py tests/test_framework_message_result_reconstruction.py `
  tests/test_framework_approval_result_reconstruction.py tests/test_framework_message_asset_gap_recovery.py `
  tests/test_framework_approval_asset_gap_recovery.py tests/test_framework_finalization_projection.py `
  tests/test_framework_native_terminal.py tests/test_agent_task_dispatch.py `
  tests/test_framework_delta_replay_order.py `
  tests/test_framework_approval_recovery.py::test_separate_workers_reconcile_native_result_after_hard_kill_and_finish_sibling `
  -vv -rs --tb=short
```

P0 强杀函数现有两个 decision/pause 参数及三个 reconciliation 参数，共六个 node ID；历史只带 `[reconcile_after_commit]` 的单参数 node ID 已不存在。应先 collect 核实，不能把未找到用例的 collection error 当作测试通过。

§394的P0续租诊断必须分别验证等待和调用耗时：monitor记录`resource_renew_wait_seconds`及
`resource_renew_interval_seconds`，manager保留`lease_renew_reason`与`lease_renew_operation_seconds`。
二者使用同一高分辨率elapsed clock，不能拿粗分辨率monotonic外层0秒与QPC内层毫秒数作包含关系。
`test_monitor_failure_records_delay_before_resource_renew`精确时钟验证长等待/短操作与短等待/长操作；
`test_monitor_records_wait_and_eval_separately_on_real_expiry`使用真实Redis随机namespace、原monitor和Lua，
分别在同一测试事件循环同步阻塞、在EVAL前注入受控异步传输等待，确认PTTL=-2及missing分类和关联字段。
异步等待的计时断言仅允许当前CPython事件循环自身时钟分辨率，不放宽失租、身份和原异常断言。
此样本不施加主机内存压力，也不等于§333原审批失败现场。原始3秒节点通过但未触发拒绝时，P0首因仍未确定。

新版本测试经过真实 Session 入口、官方框架／OpenAI SDK、本机 HTTP、PG／Redis，外部 Memory／Observation／Case／MCP／设置端口与工具为受控样本；包含两个新 Turn、首回合审批、原生前缀不变、冻结描述复用，以及原结果空窗后仅运行唯一 finalizer 和重复交付无额外效果。真实 legacy StateGraph 另验证共享节点及旧 Prompt 契约。既有独立 Worker 强杀回归仍是原 2.0，不证明 2.2 独立 Worker／双制品部署通过。摘要覆盖迁移、provider/transport 来源、完整 Harness、其余隐私面与生产接入仍保留；最终命令、失败归因和证据等级见实施记录 §111。

## Transcript provider／transport 来源契约（v4 B／§5.1.2、§6.1 子集）

v2.2 绑定必须包含非敏感的 `model_provider` 与 `model_transport`。Runtime 初始 state 的来源必须来自实际 `ModelConfigRecord`；`framework_model_protocol` 由服务端覆盖客户端 context，实际配置与绑定不一致时在装配前拒绝。发布的 schema-2/v2.2 原生资产同时保存来源，导入必须比较绑定来源；不得只凭 fingerprint、展示文本或摘要继续。

旧 v2.0/v2.1 绑定仍可缺省这两个字段，序列化时也省略缺失字段，旧 schema-2/v2.1 资产仍按原摘要校验读取；仅 v2.2 资产要求来源完整。新增字段不得改变缺省旧绑定的 fingerprint 或旧资产 digest。

```powershell
# 工作目录 Agent_Server；不启动服务。
$env:PYTHONIOENCODING='utf-8'
../.venv-framework-v2/Scripts/python.exe -m pytest `
  tests/test_framework_context_transcript.py tests/test_framework_turn_context.py `
  tests/test_runtime_binding_contract.py -q -rs --tb=short
# 56 passed，exit 0

# 需真实 PostgreSQL/Redis 与本机环回 SDK fixture 时显式开启：
$env:RUN_LIVE_POSTGRES_TESTS='1'
../.venv-framework-v2/Scripts/python.exe -u -m pytest `
  tests/test_framework_context_runtime.py::test_admitted_context_reaches_sdk_and_next_turn_reuses_the_published_native_asset `
  -q -rs --tb=short
# 8 passed，exit 0
```

该质量门只证明来源字段的冻结、拒绝和受控跨 Turn 消费；不证明真实供应商协议兼容、2.2 独立 Worker 强杀、摘要身份迁移或全量发布。

## Runner local artifact closure (v4 H12 / §395)

Runner JSON/SQLite 中的本地附件引用不能只随 state/journal 字节恢复。database inventory 的
`runner_artifact_references` 在 `status=present` 且摘要完整时，可由 `framework_runner_backup dump`
的显式 `--artifact-inventory` 加入同一 ZIP；manifest v2 会要求其与 Runner archive 成对出现。
archive 成员绑定 artifact_id、basename、SHA/大小，恢复按冻结原 path 写入显式 root；整组 preflight
先拒绝越界、父路径/目标冲突、重复身份和漂移。目标命令覆盖 `.codex-logs/h12-runner-local-red.xml`
的真实红测、Runner+manifest消费者和真实 PG/Redis inventory 观察；这不是独立在线 Runner、跨主机
路径映射或共同停写证明。
dump 与 restore 两端都必须显式传入同一 inventory；restore 目标 root 不覆盖冻结原 path 时，必须在写入前失败，
不能把文件改写到临时 staging 目录后宣称 Runner 引用可用。

## 外部 Runner 文件归档恢复（v4 H12／§14.3 子集）

`framework_runner_backup` 只接受运维者显式提供的 Runner JSON state 和 SQLite journal 文件。JSON 按打开前后设备/inode/大小/mtime/ctime比较并计算SHA；SQLite 使用只读连接和Python 3.11 `Connection.backup()`生成已提交快照，包含WAL中尚未checkpoint的数据，排除未提交事务，不能以主文件stat稳定代替数据库快照。仅私有副本转换为独立主文件并执行`quick_check`；不改原journal模式、不checkpoint或接管原Runner的`.lock`。SQLite锁等待和备份进度使用默认30秒上限，库调用可显式提供正的有限`timeout`。ZIP的schema保持1，manifest只保存来源类别、文件名、成员名、快照SHA/大小，不保存绝对源路径；发布使用同目录临时文件和硬链接。恢复先校验归档整体和每个成员，再写入调用者指定根目录下的 `server_state/` 或 `runner_journal/`，同字节目标可重放，冲突目标拒绝且不覆盖。

CLI 使用 `python -m src.cli.framework_runner_backup dump --state ... --journal ... --archive ... --reference ...` 和 `restore --archive ... --reference ... --destination-root ...`。这是维护侧副本能力，不会停止 Runner、扫描默认目录、修改服务端 JSON/SQLite、恢复 RustFS URI 或赋予 Runtime Worker 新权限；跨存储一致性仍要求外部共同停写和数据库/对象 manifest 另行验证。

统一 `FrameworkBackupManifest` 可选绑定 `runner_archive` 与相对 `runner_archive_file`；`verify_backup_manifest` 在首个目标写入前同时验证 Runner 归档 SHA/大小、manifest 成员和每个文件摘要。字段必须成对出现，缺失或漂移拒绝；这只增加维护 manifest 的只读完整性门，不授予恢复写入权限。

manifest 恢复入口在调用 PostgreSQL/MySQL/Redis/Object 写入前，若声明 Runner 归档则要求显式存在的 `--runner-destination-root`，先只读比较每个 `server_state/`、`runner_journal/` 目标；冲突在 `preflight.runner` 阶段失败并保持其它目标零写入。所有其它介质完成后才写 Runner 文件，结果单独记录为 `runner` stage；没有该字段的历史 manifest 行为不变。

数据库 inventory 的 `local_file_references` 可由维护者显式转为 `local_file_archive`。归档只接受状态为 `present` 且 SHA/大小完整的普通文件，比较打开前后设备/inode/大小/时间并再次核对 inventory 观察；ZIP 内的 manifest 仅保存 artifact ID、源文件名、成员名、SHA/大小。恢复要求 `--local-file-destination-root`，先执行 `preflight.local_files`。带 database inventory 时使用其中冻结的原 path，目标必须在显式授权根内；无 inventory 的历史 manifest 保留 `artifact_id/<source_name>` staging 布局。同字节可重放，冲突拒绝且不覆盖；不改数据库原 path 或下载路由。

manifest CLI 可显式绑定 `--runner-reference/--runner-archive-file` 和 `--local-file-reference/--local-file-archive-file`；引用文件与归档路径必须成对进入 manifest，路径仍按相对文件名规则验证。未提供这些参数的历史 manifest 仍按原 schema/恢复路径处理。

当 v2 database inventory 含 `status=present` 的 `local_file_references` 时，manifest 必须带 local file archive；共享 matcher 逐个比较 artifact ID、SHA-256、大小和原 path 的 basename，漏项、额外项、重复身份或漂移均拒绝。preflight 和实际恢复复用同一目标解析，整组检查根目录、目标冲突、内容不同的重复目标和父路径冲突后才写入。多个身份引用同一路径的相同字节仍合法。`missing`、`outside_root` 等不可归档观察保持可见，实际本地 ToolArtifact 缺完整 present 观察时仍拒绝，不能伪造对象备份成功。

`test_framework_database_manifest_live.py` 在真实 PostgreSQL ToolJobStore 保存行、同快照 inventory/dump、MySQL/Redis/RustFS 和本地 ZIP 上验证独立 CLI：错误根目录时各介质零写入，合法恢复后原 PG path 不变，正式 sessions 下载路由返回原字节。HTTP 消费为进程内 ASGI，恢复 CLI 为独立进程；不代表完整服务部署或任意跨主机路径重映射。相对 path 仍依赖冻结时相同工作目录解析，跨部署目标映射、共同停写和保留期继续独立验收。

`framework_object_backup dump-database-inventory` 现在可用成对 `--local-archive`／`--local-reference` 消费 present 本地引用；缺少成对参数或输出路径冲突在读取对象前拒绝，无本地引用时保持旧返回契约。对象 ZIP 与本地 ZIP 仍是两个独立归档，跨归档的共同停写、发布顺序和恢复点由上层维护流程负责，不能把两个成功返回拼成分布式原子事务。

对象 archive、对象 reference、本地 archive、本地 reference 四类输出路径统一做 realpath 去重；任何跨输出碰撞在 storage reader 和归档 writer 前拒绝，保留原文件不动。

文件恢复必须在生产 INFO 日志级别验收。`created` 是 Python LogRecord 保留属性，不能把恢复返回的字典直接作为日志 extra；Runner／本地文件恢复统一输出既有安全字段 `created_count`／`existing_count`。目标命令为 `python -m pytest tests/test_framework_file_restore_logging.py tests/test_framework_local_file_backup.py -q -rs --tb=short`，验证首次恢复和同字节重放均返回成功且日志可渲染。

Runner归档的SQLite证据必须来自真实`RunnerJournal`，不能用带文件头的字节串替代数据库。`test_framework_runner_backup.py`覆盖库／独立CLI对WAL已提交记录、未提交事务、排他锁超时、损坏源、恢复后的报告补交与未知执行禁重派；`test_framework_backup_restore_live.py`将真实WAL journal与PG/MySQL/Redis/RustFS绑定同一manifest，由独立CLI先拒绝冲突再恢复，并继续原审批。该集成的模型和领域工具仍为受控实现，跨部署共同停写、真实领域Runner和E4仍须另验。

## 规划任务终态与心跳边界（v4 C／§11、§516）

`PlanningTaskHandler` 的活跃监控只覆盖规划 workflow。获得最终 checkpoint 后，先通知原心跳停止并等待已在途续租完成；续租异常继续阻止终态提交。随后调用原 `PostgresPlanningTaskStore.finish`，由其在同一事务内按数据库时钟复核原 attempt／lease、保存原计划并关闭租约。不在已提交的 completed／failed 记录上继续 heartbeat，不吞掉失租异常、不延长租约、不重置 deadline／回合数、不为终态重发模型。新事件 `case_planning_terminal_commit_started` 与 store 原 `case_planning_task_finished` 区分提交开始和成功回执；终态重投递继续走原只读查回与运行修订 finalizer。

目标命令（`E:/MiniConda3/envs/Agent/python.exe`，显式 `RUN_LIVE_CASE_PLANNING_TASKS=1` 及真实 PG／MySQL／RustFS fixture）：`python -m pytest tests/test_planning_terminal_heartbeat.py -q -rs --tb=short`。测试在原30秒租约／10秒心跳下延迟真实终态提交后的Python返回，验证成功和业务失败均不再被误报；另以原在途续租屏障验证未解决续租先于finish，真实失租后由新owner读取原response checkpoint、不重发模型。该专项模型是明确的SequenceModel替身，真实SDK／Redis独立CLI重启、运行修订与终态重复投递由原规划集成组另验；不证明历史三秒自然失租根因或真实供应商质量。

## Checkpoint 池关闭与取消（v4 C／§11、H12／§518）

`DeepAgentCheckpointProvider.close()` 与初始化共用原锁。关闭已经开始后，异步调用方的单次或重复取消必须等待原同步池关闭线程结束；成功后清空原 pool／saver／初始化标志，再传播首次取消。并发重复关闭不重复调用同一池的 close，关闭期间的新 open 等待关闭完成后建立新池。线程关闭失败必须输出仅含 schema、异常类型和取消次数的 `deep_agent_checkpoint_close_failed`，保留句柄供显式清理重试；有取消时仍传播首次取消，没有取消时传播原关闭异常，不记录异常正文或误报成功。

目标命令（Agent Python，显式 `RUN_LIVE_POSTGRES_TESTS=1`／`RUN_LIVE_REDIS_TESTS=1`）：`python -m pytest tests/test_framework_checkpoint_close.py -q -rs --tb=short`。六项以 UUID 专属 schema、真实 PostgreSQL 池、原 owner-bound saver 与线程屏障验证取消、并发重开、注入关闭失败及显式重试，重开后原 checkpoint tuple 严格相等。关闭错误是受控注入，不称作真实数据库故障。固定 psycopg-pool 3.3.1 的 `close()` 不会立即关闭已借出的连接，等它们归还才关闭；此契约不证明活跃图／数据库工作已停止、部署共同停写、备份一致性或完整 E4。

初始化同样遵循唯一 `_settle_pool_operation` 规则（§519）：原锁内先持有 pool／saver，再启动同步 open；open 或 setup 的线程收拢后，初始化取消／失败才能进入原关闭路径。清理期间的重复取消不得取代原初始化失败或首次取消；清理失败保留原句柄供显式 close 重试。成功的 source-only open 仍不执行 DDL，也不授予运行时管理权限。目标测试增加 `tests/test_framework_checkpoint_initialization.py`，覆盖两个真实初始化阶段、重复取消、真实初始化后注入错误、清理错误／取消叠加和重新写读。日志只输出安全标量，生产 ContextFormatter 同步核验 schema／异常类型／取消次数，不输出原异常正文。该验收不声称取消撤销已执行的 schema 迁移，也不删除已创建 schema。

## 独立依赖安装与源码制品（v4 F／§14.1、§17.2，§517／§520）

`tests/test_framework_independent_install.py` 的显式门为 `RUN_OFFLINE_RELEASE_INSTALL=1` 与 `QA_RELEASE_WHEELHOUSE=<完整且已按原锁核验的wheel目录>`。目标命令：`E:/MiniConda3/envs/Agent/python.exe -u -m pytest tests/test_framework_independent_install.py -q -rs --tb=short`。测试始终离线，创建两份短路径、`include-system-site-packages=false` 的临时 venv，各自用原 `requirements.lock`、`--no-index --only-binary=:all: --require-hashes` 安装并 pip check；不复制现有 Agent 的 site-packages。短路径用于避开 Windows ensurepip 解包深层 bundled setuptools egg 的 MAX_PATH，完整子进程双流仍在原测试目录保存。

producer 归档 Git 最近两个实际修改 `Agent_Server/src` 的提交；文档提交不充当另一源码版本。consumer 在独立新进程恢复两制品，逐份运行原完整 `require_installed_release`／Worker capability 校验、main 与两个 CLI 导入，以及官方 Deep Agents 图的合成原生回复；要求全部第三方发行版来自独立 prefix，全部已导入 src 来自恢复目录。原锁字节、两份不同源码身份和完整依赖环境相等均须通过。缺 wheel、哈希错误、环境漂移或导入失败均实际失败，不放宽为“只检查部分锁包”。

该门证明同一 Windows／Python 基础运行时下的两次独立依赖安装和源码制品消费；临时 venv 验收后收尾，已核验 wheelhouse 可保留复验。图使用 FakeMessagesListChatModel，不启动服务、不调用供应商或领域 Runner；main／CLI 导入不等于生命周期启动，不能替代跨主机安装、在线双制品 claim／审批恢复、备份共同停写、部署排空或完整 E4。

`tests/test_framework_independent_lifecycle.py`（§521）进一步在同两份原锁独立环境中运行各自恢复源码的原 `main` 生命周期和原 `run_agent_v2_worker._run`，分别走配置制品和显式CLI制品两种入口，共六次启动／关闭。除原安装门外，还要求 `RUN_LIVE_EXECUTION_CLI_TESTS=1` 与显式 `QA_ISOLATED_RUNTIME_REDIS_URL`，使用已有授权 PG／MySQL／Redis／RustFS 服务；测试只新建本次 UUID 库、配置表和 stream。命令为 `python -u -m pytest tests/test_framework_independent_lifecycle.py -q -rs --tb=short`。

在线子进程以 `-I` 和显式 Settings JSON 运行，不借用原 site-packages 或私有 `.env`；sys.prefix 与全部第三方发行版必须归属本次独立环境，全部 src 必须在原恢复制品。复用 `ai_stream_main_composition_ports.py` 的原组件装配、HTTP历史读者与真实空队列 CLI oracle，不替换 AppContainer／verifier／生产执行器。当前独立环境组合仅验 SDK 与 history 同时启用；新 Turn 开关仍关闭、提交 policy 缺省、原 Task／ToolJob／队列／dead-letter 均为空且无业务上传。该门证明原组件的真实生命周期与资源收尾；没有待审批任务或模型／Runner 调用，不能据此称在线双制品兼容领取、审批接续、全开关矩阵或完整 E4 通过。

已具备独立安装产物时，可显式执行六项 `tests/test_framework_installed_lifecycle.py`，与 fresh 安装门分开计证。要求 `RUN_INSTALLED_RELEASE_LIFECYCLE=1`、`RUN_LIVE_EXECUTION_CLI_TESTS=1`、`QA_RELEASE_INSTALL_EVIDENCE=<原独立安装证据目录>` 和分别指定两份 `QA_RELEASE_PRODUCER_PYTHON`／`QA_RELEASE_CONSUMER_PYTHON`。输入缺失、原锁漂移、环境不存在或实际完整制品核验失败均失败，不回退当前 Agent。每项独立新建服务测试资源并复用相同在线 oracle、实际 prefix／distribution／src 归属检查与零业务任务断言，便于单项重验；这一步不重新安装依赖，也不删除提供者持有的环境。不得把此前中断的 fresh pytest、安装阶段日志或部分在线项拼成一次完整 fresh 绿色；两次安装与后续六项在线结果必须分别报告。

有任务的续接门为 `tests/test_framework_installed_approval.py`（§522–523），显式开启 `RUN_INSTALLED_RELEASE_APPROVAL=1` 与 `RUN_LIVE_EXECUTION_CLI_TESTS=1`，沿用同一安装证据和两个 Python 输入。运行 `python -u -m pytest tests/test_framework_installed_approval.py -q -rs --tb=short`。测试启动器可选择 Python／源码根，缺省仍走原 Agent／工作区；独立制品启动使用 `-I -B`、显式 Settings 和原 `require_installed_release`，逐个核对 prefix、全部第三方发行版及所有已导入 src 的归属，不替换生产执行器或 verifier。独立 producer 从当前真实 HEAD 归档并恢复新制品，consumer 依赖环境不变；历史制品仍保持原字节。新制品依赖清单必须与原独立环境完全相等，不能把源码恢复称作新一轮依赖安装。

该门复用原 `test_ai_stream_production_cli` 全部业务断言：旧制品真实 main／API 创建冻结运行和待审批图，新制品真实 v2 CLI 对旧审批在 claim 前延迟，同一投递由原兼容制品接续，最终比较原生 messages、账本、正式结算、终态 ACK／重复投递、历史入库和真实 App 回执。延迟前后逐表比较本次专属 PG 库的业务及原生 checkpoint／writes 原件，同时比较模型请求数、Redis 原消息及 pending／dead-letter。接续 Worker 关闭新 Turn 并撤除新提交 policy，原已冻结绑定仍须成功消费。SDK 供应商为受控 loopback HTTP；服务和进程真实，尚不证明实供应商、其它模式／协议、跨主机部署、共同停写／排空或完整 E4。

审批／结算延期的 `defer_reason` 必须沿统一 `ContextFormatter` 渲染，不能只存在于进程内 LogRecord extra。`tests/test_framework_defer_logging.py` 使用真实独立制品失败身份经过原 dispatcher／capabilities，并检查原因码、None、非标量脱敏及任意私有 extra 仍不可见；原机器原因码不因生产日志格式化而丢失。测试命令为 `python -m pytest tests/test_framework_defer_logging.py tests/test_framework_file_restore_logging.py tests/test_metrics_core.py tests/test_observability_contracts.py -q -rs --tb=short`；该专项是单元／日志消费验证，独立进程真实性由前述完整门单独验收。

`tests/test_framework_installed_current_approval.py`（§524）进一步以独立 producer 归档当前真实提交，独立 consumer 运行该制品自身的正式批准／拒绝链。显式门及安装输入与前述有任务门相同，命令为 `python -u -m pytest tests/test_framework_installed_current_approval.py -q -rs --tb=short`。原 main 测试仅增加缺省空的待审批观察回调；在原 waiting_approval 已证实、HTTP决定尚未提交时，停止本测试旧 API，在原端口启动同一制品的原 API，配置关闭新 Turn 并撤除两种新提交 policy，保留原执行／历史能力。重启前后的原 Run detail 和全部 PG 表行必须相等，随后由重启后的 HTTP 接受原批准／拒绝决定、真实 CLI 消费同一冻结绑定。

当前制品的两个 API、五个原 CLI 每项均检查真实 prefix、完整发行版／src 归属、原生产 preflight 的 revision／archive SHA，以及实际配置中的新 Turn／两种 policy 布尔事实；不把父进程意图当作子进程配置证据。原 native messages、账本、正式结果、ACK／重复投递及批准分支的历史／App断言均保留。重启仅涉及本测试进程和 UUID 服务资源，既有外部环境不重新安装；它证明同主机当前制品的该回滚窗口，不替代跨主机滚动升级、未知效果清点／旧 Worker 排空或完整 E4。

§525将同一独立制品门扩展为原 `test_framework_chat_models.TRANSPORTS` 四协议×批准／拒绝八项，显式门与命令不变。协议值实际透传原完整main／CLI，逐项读取受控服务捕获的原HTTP请求：Chat Completions、Responses、Anthropic分别要求原`/v1/chat/completions`、`/v1/responses`、`/v1/messages`；Gemini要求原`/v1beta/models/...:generateContent`或`:streamGenerateContent`。结果分别保存transport与实际路径，不能把配置标签或另一协议的绿色当作当前协议通过。八项串行使用各自UUID隔离资源、原固定SDK／原锁；供应商仍为本地受控HTTP，真实供应商质量与其它模式／部署矩阵另验。

独立测试启动器为固定版 Anthropic SDK 显式设置 `ANTHROPIC_CONFIG_DIR` 到本测试工作目录内的空目录，并在每个业务 child 运行前后核对目录归属及为空，保存实际目录事实。其官方凭据预检查即使传入 API key 仍会解析本地配置目录；移除 HOME／USERPROFILE／APPDATA 后不能任由它回退 `Path.home()`。不继承用户真实配置目录或 profile，不伪造凭据／关闭官方认证，也不修改 SDK 或生产客户端。其它运行环境仍按各自部署配置提供系统目录，此测试约束不等于更改生产认证策略。

`tests/test_framework_installed_manifest.py`（§526）的显式门／安装输入沿用独立审批门，另需已安装的原生 PostgreSQL／MySQL 客户端；可用 `FRAMEWORK_BACKUP_POSTGRES_CONTAINER`／`FRAMEWORK_BACKUP_MYSQL_CONTAINER` 指定已有运行容器，不启动服务。命令为 `python -u -m pytest tests/test_framework_installed_manifest.py -vv -x -rs --tb=short`。批准／拒绝两项以原 Chat Completions 受控 SDK 链，在 waiting_approval 时停止本测试全部 API／Worker，按原绑定核对源码制品；从保留的原 ZIP 恢复源码到新目录并执行原 `verify-installed` CLI，随后调用已有 `restored_formal_manifest`。

该测试复用原 PostgreSQL 一致快照／完整 inventory／Delta closure、MySQL 五张配置表、精确列举的测试 Redis stream／pending／session events、原模型证据对象归档和独立 `framework_backup_restore` CLI；PG／MySQL恢复到空 UUID 目标库，Redis／对象仅针对本测试原身份删除后恢复。恢复后逐表／摘要、Redis DUMP／绝对过期时间与原对象字节保持，再在恢复源码与恢复数据库启动原 API，接受原 HTTP 决定并复用原 CLI 结算、消息比较／重复投递与 App 验收。目标消费后源 PG／MySQL保持不变，目标零连接后由原 fixture 收尾。

§1203 的四存储试验从同一 PostgreSQL 快照枚举全部 Session 的事件键，包括父 Session。测试库随机后缀必须与租约命名空间一致，清单还包含该命名空间的 `quota:limits` 与 `fencing:agent`。采集、移除和退出清理前核对未结租约、待清理投递和配额用量。成功消费且进程退出后，只回收源库和恢复库 Session 对应的事件键及上述两个测试计数器，在 `manifest-restore-evidence.json` 的 `redis_trial_state` 记录源 Session 数、合并去重数与实际回收数。消费或队列收尾失败时保留这些派生键用于取证。正式用例与独立制品共用这一规则。仅适用于本次独占的测试库，部署中的共享计数器不在清理范围。

代码 ZIP 与四介质 manifest 在本测试证据中按原 binding 的 release_reference 对应；未给生产 manifest 新增源码归档字段，也不声称已有分布式原子备份。只停止本测试拥有的生产者，不代表共同部署停写、保留期、外部 Runner 状态或跨主机恢复；这些仍是完整 E4／F 的单独出口。维护 CLI 的制品验证由原 restore／verify-installed命令证明，不把只导入 main 的维护进程当作已跑 main lifespan preflight。

§527在同一测试增加 `legacy`／`quiescence` 两种门，形成两决定×两种门四项。原 schema2 路径缺省不变；schema3 路径从本测试实际已退出子进程的 PID／退出码和本次数据库 `claimed`／`running` 任务计数生成停写观测，保留待审批和逻辑 pending 投递。观测文件 SHA 作为既有 `FrameworkBackupQuiescenceEvidence.evidence_id`，sidecar 按原 manifest schema3 记录 SHA；这只证明该 UUID 测试的生产者停止，不推定共同部署已经排空。

schema3 路径在创建目标数据库／删除 Redis／对象之前执行原独立 CLI：严格 manifest 校验和不要求完整保留依赖的 deployment preflight 可通过；原 retention audit 必须如实报告实际缺失覆盖。当前默认 main 未创建资源清理／清理查询及四张按需 Memory 证据表，审计为 `incomplete`；因此带 `--require-retention-complete` 的 deployment 与 restore CLI 必须拒绝，且前后目标库仍不存在、源 PG／MySQL／Redis／对象保持不变。之后仅以 `--require-quiescence` 运行原恢复及审批全链，不能把该绿色称作严格 retention 门通过，也不能手工把 inventory 捕获标志改为 true。缺失证据表的显式维护初始化、部署保留期和未知效果清点继续作为未完成出口。

§528新增显式维护入口 `python -m src.cli.initialize_framework_evidence --postgres-database <现有维护库> --scope all`。`--scope` 必选 `memory`／`resource-cleanup`／`all`，缺省只在 PostgreSQL 只读事务中检查所选证据表是否存在；加 `--execute` 才复用原 store 的定义初始化。Memory 四表在一个事务中创建，沿用原 `initialize_memory_evidence` 短事务锁；源 Memory 表必须已存在，维护入口不会调用普通 `initialize()` 修改源表／索引。cleanup 两表复用 `PostgresResourceCleanupStore.initialize`，不启动 Worker／reaper，也不连接 Redis／模型／Runner。两组各自拥有事务，失败日志记录实际阶段与异常类型，不宣称跨组原子迁移。

真实 PostgreSQL 契约测试为 `RUN_LIVE_POSTGRES_TESTS=1 python -m pytest tests/test_framework_evidence_initialization.py -q -rs --tb=short`。检查默认预览不建表、显式初始化后为空、重复执行表 OID／原行不变、只处理选定范围、保留真实 unknown embedding 回填与 cleanup 回执、Memory 并发首次初始化共用原锁，以及缺少源表时失败且不创建业务表。每项使用本测试 UUID 表并按归属收尾。此维护动作只补齐可审计的表结构，不产生业务证据、不选择保留期限；之后必须重新捕获一致快照与 inventory，再验 strict retention 门，不能改写原缺表快照。

§529在同一独立制品 manifest 验收增加 `retention` 模式，形成两决定×三种门六项。该模式在本测试原 main／Worker 全部退出后，先从当前已提交源码的独立安装环境执行原维护 CLI 的默认预览，再显式初始化；须证明原全部表摘要保持，只增加六张空证据表。随后重新捕获真实 PostgreSQL snapshot／inventory 和原四介质 manifest，原独立 retention audit 须为 `complete` 且保留原待审批 task／approval 身份；原 deployment preflight 带 `--require-retention-complete` 须通过，目标库仍未创建、源 PG／MySQL／Redis／对象不变，然后才由原 restore CLI 带 `--require-quiescence --require-retention-complete` 实际恢复并继续完整审批链。

原 `legacy`／`quiescence` 四项继续执行；后者的缺表 inventory 仍须为 `incomplete` 并在目标写入前拒绝严格恢复，不能用新模式覆盖旧失败快照或削弱负例。新 `complete` 仅指该测试 manifest 已捕获的保留依赖，维护不补写历史业务效果；部署保留时长、未声明 Runner 范围、共同停写／未知效果清点、旧 Worker 排空、真实供应商及完整 E4／F 仍须独立验收。

§530的 `tests/test_framework_installed_manifest_protocols.py` 沿用独立安装与原生备份的显式环境门，命令为 `python -u -m pytest tests/test_framework_installed_manifest_protocols.py -vv -x -rs --tb=short`。它在 Responses／Anthropic／Gemini × 批准／拒绝六项中直接调用原 manifest 验收函数，固定 `retention` 模式，保留原维护预览／执行、真实新快照、双严格门恢复、原生消息比较、正式结果／账本／ACK／replay和批准分支App检查。原函数默认协议仍为 Chat Completions，原六项不改变选择；入口契约测试单独验证默认与四个显式协议的透传，仅计测试装配替身范围。

新增协议每项还须读取受控HTTP服务保存的真实请求路径：Responses为`/v1/responses`，Anthropic为`/v1/messages`，Gemini为`/v1beta/models/...:generateContent`或`:streamGenerateContent`；实际路径与原main的transport及独立manifest结果必须一致。只改配置标签或复用另一协议的绿色不算通过。各项仍是固定官方SDK／本地受控供应商与同主机真实服务，跨主机部署、真实供应商品质和其它模式／Runner另验。

§531的 checkpoint 维护／运行配置为 `DEEP_AGENTS__CHECKPOINT_AUTO_SETUP`，默认 `true` 保持既有开发初始化行为。受限运行账号先由维护账号在相同业务数据库和 `DEEP_AGENTS__CHECKPOINT_SCHEMA` 执行 `python -m src.cli.initialize_framework_checkpoints --postgres-database <现有库> --execute`，再在运行进程配置 `false`。维护 CLI 缺省只核验：四张固定版 checkpoint 表和迁移水位就绪才返回 verified；缺表／落后明确 exit1，不创建 schema，不修复迁移。只有显式 execute 才运行原 pinned Saver.setup；维护凭据来自该进程既有 DATABASE 配置，不增加凭据 fallback。

预初始化运行在原 provider.open 的唯一初始化位置执行只读核验，沿用原池锁、取消收尾和短事务超时；普通执行与恢复不增加另一条分支。核验要求固定版四表存在且迁移水位至少到该固定版最后一项，不拒绝单纯更高的水位，也不把水位检查当作完整 schema／权限审计。source-only Reader 仍保持原无 DDL／无 owner 权限语义，既有 setup／delete_thread 禁止保留。新配置需相应源码支持，不能把它交给不识别此配置的旧制品后宣称受限账号切换已经兼容。

`tests/test_framework_runtime_database_privileges.py` 使用原 UUID 空库 fixture 和新建的随机临时 PostgreSQL 登录角色，只授予 checkpoint 的 SELECT／INSERT／UPDATE、迁移表 SELECT 和两个原 owner 锁表的 SELECT／UPDATE；先核实无 superuser／建库／建角色、数据库或 schema CREATE、checkpoint DELETE／TRUNCATE，再验证原 fenced 写入、官方并行 Delta 图、重开池后的只读历史与零节点重执，以及 SQL 层 DELETE WHERE false 实际拒绝。角色清理核对原 OID、零连接，仅撤销本测试库授权并移除本测试角色，不 DROP OWNED／终止外来连接。缺表／迁移落后／缺数据表、核验取消和维护 CLI 幂等均有对应真实测试。

该组仅证明 checkpoint provider 层的真实账号与能力边界；全 main／Worker 的业务表初始化、HITL 全部账本授权、对象存储凭据和维护账号隔离、部署角色发放／滚动切换仍需另验。不得用这组图／数据库测试代替正式 RunItem／领域 Runner 或完整 E4／F。

§533的业务初始化采用显式组件范围 `DATABASE__POSTGRES_PREINITIALIZED_COMPONENTS`，缺省 `[]` 保留原初始化；当前仅支持 `["resource_quotas"]`，未知组件由配置校验拒绝。维护继续使用原 `ResourceQuotaStore.initialize()` 定义；运行账号选择该组件后，在原初始化调用位置执行只读结构核验。不能跳过 `ResourceQuotaService.initialize()`，因为它还读取原记录并应用 Redis 配额。此配置不代表其它 store 已支持无 DDL 启动，不能用于宣称完整 main／Worker 降权通过。

`tests/test_postgres_schema_lifecycle.py` 使用§531的真实随机 LOGIN 和 UUID 专属数据库／配额表，验证普通及带引号名称、原表OID／结构／行不变、真实Redis配额装载及更新、缺表／列／唯一键拒绝、部分和可延迟唯一键不适用于原 ON CONFLICT、键顺序不同且含 INCLUDE 的等价唯一索引可用，以及真实表锁超时。核验只检查声明的列和唯一键，不代替完整类型／默认值／权限审计；不修结构、不吞异常、不回退DDL。`DATABASE__POSTGRES_SCHEMA_CHECK_TIMEOUT_MS` 缺省30000且必须大于零，仅控制新只读核验的statement／lock timeout。执行命令：`RUN_LIVE_POSTGRES_TESTS=1 RUN_LIVE_REDIS_TESTS=1 DATABASE__REDIS_URL=redis://127.0.0.1:6379/2 FRAMEWORK_BACKUP_POSTGRES_CONTAINER=bigdata-major python -u -m pytest tests/test_postgres_schema_lifecycle.py -q -rs --tb=short`。

§534将同一组件范围扩展到`projects`。项目store在原唯一initialize入口声明原读写列和id／project_key／graph_scope_key三个唯一键，不复制DDL或跳过原ProjectService。共享关系契约区分业务unique_keys与ON CONFLICT所需conflict_keys：项目普通INSERT允许可延迟唯一约束，配额仍要求immediate索引。`tests/test_project_schema_lifecycle.py`以真实受限LOGIN验证原结构／记录不变、原创建／更新／列表／归档／业务冲突及HTTP 409、缺表／列／三个键不修复、合法可延迟唯一性、真实权限异常原样传播和显式配置。运行时仍未支持其余store，完整main／Worker必须继续独立验证。

项目错误翻译只消费SQLAlchemy IntegrityError.orig的UniqueViolation及其结构化constraint_name；不得从含全部INSERT列的异常全文猜测业务字段，权限／SQL错误不能误报为重复项目键。新组件诊断字段沿原ContextFormatter白名单渲染，`tests/test_postgres_schema_logging.py`验证component／mode／relation／reason可见、非标量及任意私有extra仍被隐藏。对应命令：显式沿用上述真实环境，`python -u -m pytest tests/test_project_schema_lifecycle.py tests/test_postgres_schema_lifecycle.py tests/test_postgres_schema_logging.py -q -rs --tb=short`；日志消费方还需回归原defer／file restore／metrics／observability测试。此门不是全系统DDL或授权审计，也不代表新建正式RunItem／领域Runner通过。

§535支持同一列表中的`business_environments`，只改变原环境store初始化调用处，登记／快照两表声明各自原读写列及业务唯一键，原DDL闭包和Service配置初始化保持。`tests/test_business_environment_schema_lifecycle.py`使用真实PG运行LOGIN、UUID项目／登记／快照表与单独UUID MySQL配置表，先由维护账号保存原登记、配置和冻结快照，再验证只读初始化不改原结构／记录；当前配置变化、归档后仍返回原捕获，新的捕获另存新身份；缺快照表／两表record列／两表请求唯一键明确拒绝且不修复。目标地址仅保存为非敏感元数据，不发起目标请求，deployment_status仍为unknown。

该门显式要求`RUN_LIVE_POSTGRES_TESTS=1 RUN_LIVE_MYSQL_TESTS=1 RUN_LIVE_REDIS_TESTS=1`及原loopback DB2／已有容器配置，运行`python -u -m pytest tests/test_business_environment_schema_lifecycle.py -q -rs --tb=short`。MySQL配置表仍由原维护凭据初始化，本步仅验证PG运行权限分离，不得称双数据库均已降权。核验最小列／唯一键不替代外键、完整schema／权限审计；完整main／Worker、其余store和独立制品新配置消费仍须按真实结果验收。扩大回归还需显式开启原`RUN_LIVE_BUSINESS_ENVIRONMENTS=1`运行`tests/test_business_environment.py`，不能保留live项skip后报告该消费方已通过。

§536接入`sessions`组件，原PostgresSessionStore.initialize声明五张表的原读写列、ON CONFLICT键、消息／事件顺序及快照版本唯一键；原DDL和消息顺序迁移默认路径保持。共享关系声明的serial_columns通过pg_get_serial_sequence、原canonical nextval默认值及USAGE或UPDATE能力只读核验，禁止调用nextval探测；不能消耗序列或给未知旧消息回填猜测顺序。

`tests/test_session_schema_lifecycle.py`复用真实PG LOGIN与UUID五表／两序列，以§134实际七行同钟消息样本验证已知与未知顺序、原event／snapshot／approval读回及物理摘要在重复初始化后不变，真实后续写入／审批幂等仍可用；缺表／列／顺序唯一键、常量默认值／序列失去归属／无nextval权限均拒绝且不修复，UPDATE-only序列权限正例可写。命令沿原PG／Redis门和DB2／容器：`python -u -m pytest tests/test_session_schema_lifecycle.py -q -rs --tb=short`。这只核验原serial机制的最小运行契约，不替代全部DDL／外键／权限审计，也不开放checkpoint删除或执行历史未知效果。扩大回归须覆盖原消息顺序、session event delivery、store value contract、官方checkpoint／审批／投影消费者，并如实列明memory参数上原本仅PG适用项的skip。

原`test_session_event_delivery`的独立进程发布入口使用轻量`session_event_process_ports`模块，避免Windows spawn在原15秒接收预算内先导入整份pytest／RuntimeService／模型测试图。`test_session_event_worker_entrypoint.py`以冷启动Python检查入口不加载父测试与重型服务，不能通过增加时限／重试取得绿色；实际PG事件写入、SessionEventSink、双真实HTTP客户端和全部原断言仍由原测试验证。首次真实超时与定点冷导入诊断必须保留，不把后一项通过倒推为首轮失败唯一原因已证实。

§537接入`api_credential_references`组件。原store在唯一initialize位置声明credentials／dispatch inputs／worker results三表的六列与原id ON CONFLICT键，复用共享核验；原DDL、加密codec、所有者／项目／派发关系和不可变内容检查保持。结构ready不等于密钥ready：缺密钥／错误密钥仍由原实际读回拒绝，不迁移或覆盖旧密文。`tests/test_api_credential_schema_lifecycle.py`用真实PG随机LOGIN，私有三表只授SELECT／INSERT；维护先形成原密文、父子关系、冻结输入和结果，再验证只读初始化、重复写原密文不变、错误密钥／跨owner拒绝、三表各缺表／摘要列／主键不修复。随机测试密钥只在内存，证据只留摘要／布尔，不输出私有样本。

目标命令沿原PG／Redis门和DB2／容器：`python -u -m pytest tests/test_api_credential_schema_lifecycle.py -q -rs --tb=short`。跨层还须启用原`RUN_LIVE_API_WORKER_AUTH_STORAGE=1 RUN_LIVE_API_WORKER_RESULT_RECOVERY=1`，使用新证据目录运行原auth refresh／result recovery模块，保留真实loopback HTTP、ToolJob／私有输入／原结果读回与公共输出脱敏断言；controlled launcher不等同独立Agent Worker，结构核验不等同密钥轮换、完整权限审计或全main验收。

§538接入`task_outbox`组件，原PostgresTaskOutbox.initialize在同一helper声明十一列、id唯一键、event_key ON CONFLICT键及原id serial；原DDL／领取／重试／relay算法保持。`tests/test_outbox_schema_lifecycle.py`以真实LOGIN、UUID PG表／sequence和专属Redis stream，先通过原relay形成真实已发布行，再保留原活动领取与待发布行；只读初始化须保留原行／状态／结构／序列和Redis字节，随后原relay只能发布可领取项，终态不得再发，错误relay不得确认、失败backoff不能立即重领。缺表／领取列／两唯一键／serial默认值／归属／权限均拒绝且不修复。

目标命令沿原PG／Redis门和DB2／已有容器：`python -u -m pytest tests/test_outbox_schema_lifecycle.py -q -rs --tb=short`。扩大回归包含原outbox enqueue／relay／multistream、真实live outbox、Redis queue、原Run事务及AgentTask HTTP原子提交／独立进程消费测试，不能用队列替身代替真实relay，不能把测试stream发布等同正式领域任务已执行。fixture的原活动领取和backoff固定为本测试300秒以验证保留，不代表性能／失租验收或修改生产租约配置。

§539接入`agent_tasks`组件，原store声明task／attempt／owner／native interrupt／decision receipt／message stage六关系；共享核验的store-owned conflict target在只读事务中以`EXPLAIN (ANALYZE FALSE, FORMAT JSON) INSERT ... ON CONFLICT ... WHERE ... DO NOTHING`委托PostgreSQL原生索引推断，并检查实际arbiter的immediate属性。不得执行该INSERT、消耗sequence、按索引名或手写谓词归一化猜测等价；表达式只允许源码声明，不接受配置／API SQL。该核验适用于有INSERT能力的任务写store，不扩大source-only checkpoint reader权限，不代替完整schema／额外约束等价审计。

原owner绑定检查提取成同一规则：维护初始化保留旧绑定缺owner时的原回填；运行组件在结构核验的同一只读事务内检查，缺owner或binding不一致必须拒绝，不重绑／改epoch／修历史。`tests/test_agent_task_schema_lifecycle.py`以真实随机LOGIN验证完整初始化前后十二张相关业务表摘要及四sequence不变、原领取保留、新提交幂等与owner捕获，六关系缺列／表／唯一键、任务serial、两部分索引缺失／过窄／不可立即仲裁、owner缺失／漂移均拒绝不修复。改名、带空格点号、换键顺序及等价IN谓词索引应通过；维护回填原路径需继续回归。

目标命令沿原PG／Redis门和DB2／已有容器：`python -u -m pytest tests/test_agent_task_schema_lifecycle.py -q -rs --tb=short`。扩大回归包括旧六组件、原AgentTask独立进程与outbox、runtime binding persistence、官方checkpoint／native approval／continuation／result reconstruction及message stages消费者。新专项的直接v2 submit／claim不执行模型、领域Runner或完整结算，不得将它或规划器核验单独称为全main／Worker／P0全契约通过。

§540接入`framework_model_calls`组件，原唯一initialize声明budget／call／upload三表的原列、预算与上传的ON CONFLICT键及物理attempt唯一键；维护仍执行原DDL闭包，运行只读核验。不得为历史缺预算绑定补造policy、重置预留／消耗、把unknown或invoking改回ready，或把上传意图当作发送许可。结构就绪不表示全部历史codec、外键、权限或对象资产已经验收。

`tests/test_model_call_schema_lifecycle.py`用真实受限LOGIN与UUID库验证四种原调用状态、冻结预算、未知消耗和未绑定request上传意图在重复初始化后保持原值，原已发调用不能再次获取发送许可，未绑定上传仍须对账；新attempt继续使用原预算与单次发送规则。三表各缺表／payload列／主键，以及两种可延迟ON CONFLICT键均只读拒绝不修复。目标命令沿原PG／Redis环境运行`python -u -m pytest tests/test_model_call_schema_lifecycle.py -q -rs --tb=short`。扩大回归覆盖原模型预算、admission／reader、position／transfer、DTO／官方模型loopback传输、证据取消、原结果导入、审批与消息投影；legacy审批预算live参数另需`RUN_LIVE_PLAN_RUN_CREATION=1`及原本地MySQL／RustFS环境。账本中的发送许可和上传意图不等于真实供应商请求或真实对象上传，全main／Worker仍需新制品独立验证。

§541接入`resource_allocations`组件，原Docker分配意图store在唯一initialize声明七列和allocation_id的ON CONFLICT键；共享核验使用原sql.Identifier渲染的表名，保留点号／空格／大小写属于同一名称的既有语义，原DDL与prepare／bind／get方法保持。重复初始化不得重分配原lease、重置container_id／bound_at或改动Redis活动领取；缺表／lease_record列／唯一键及延迟冲突键只读拒绝不修复。

`tests/test_resource_allocation_schema_lifecycle.py`用真实PG受限LOGIN和独立Redis namespace验证普通／特殊表名、原已绑定和未绑定意图、幂等／冲突拒绝、新运行写入和原清理查询。Docker查询端口是受控替身，只返回存在性，不创建／删除实际容器，不能据此宣称真实资源清理验收。目标命令沿原PG／Redis门与DB2运行`python -u -m pytest tests/test_resource_allocation_schema_lifecycle.py -q -rs --tb=short`；扩大回归包含原cleanup query journal／Worker／entrypoint、生命周期与模型账本。原`tests/test_live_resource_leases.py::test_durable_allocation_cannot_be_reassigned`需显式`RUN_LIVE_DOCKER_TESTS=1`，只选此节点验证原PG／Redis意图规则，其代码没有Docker命令，不能以此代表该文件其它实际容器用例已执行。完整main／Worker、browser allocation及其它组件仍独立验收。

§542接入`browser_allocations`组件，原唯一initialize声明九列、allocation_id的immediate conflict键及generation serial，复用已有只读核验和原Identifier名称语义；维护仍执行原DDL／新增列路径。初始化不得消耗generation、补造旧process_scope、重开closed scope或改动原进程集。正常prepare的INSERT ON CONFLICT可能消耗sequence，即使幂等／冲突拒绝也与readiness无写入契约区分；不能为了对齐测试改变原分配算法。

`tests/test_browser_allocation_schema_lifecycle.py`使用真实受限PG LOGIN及独立Redis namespace，验证普通／特殊表名、legacy null／open／closed三类scope、原OID／全行／sequence值及Redis领取在重复初始化后不变，新运行写入和原身份拒绝保持；缺表／scope列／键、延迟conflict键、generation常量默认值／无归属／无序列权限只读拒绝且不修复。scope描述是受控输入，不代表真实Windows Job退出；新专项不启动或结束用户进程。目标命令沿原PG／Redis门与DB2运行`python -u -m pytest tests/test_browser_allocation_schema_lifecycle.py -q -rs --tb=short`。跨层另跑原scope store／迁移、cleanup query／close receipt／closed projection、Windows原生scope和browser lifecycle；后两组须在Windows、既有Chromium缓存及`RUN_LIVE_BROWSER_TESTS=1`下执行，如实区分真实进程／Chromium与故障替身，不能把专项绿色当作完整main／Worker、所有browser行为或正式UI领域Runner通过。

§543接入`compaction_records`组件，原唯一initialize声明十三列和compaction_key的immediate conflict键；维护保留原DDL／水位新增列，运行只读核验不重置completed水位、running领取、failed错误和原memory_ids。正常重领／续租／结算仍由原owner规则执行，不能将completed变成可重新压缩，也不能用初始化补造历史压缩水位。

`tests/test_compaction_schema_lifecycle.py`通过原SessionStore写入真实FlowEvents、原账本begin／complete／fail形成三种状态，以真实受限LOGIN验证重复初始化不变；原CompactionWorker＋真实Redis只修已完成PG记录的热游标，Memory替身若被调用立即失败；失败重领和旧owner拒绝、新运行写入继续使用原规则。缺表／水位列／键和延迟conflict键明确拒绝不修复。目标命令沿原PG／Redis门与DB2运行`python -u -m pytest tests/test_compaction_schema_lifecycle.py -q -rs --tb=short`；扩大回归包括原worker／dispatch／hot memory／context compaction及整个live ownership模块。该模块末四项需真实RedisSearch，执行前只读核实FT.CREATE能力，并按原RedisVectorStore契约使用本地DB0及原fixture的UUID索引／文档前缀，不能以普通Redis替身代替或静默排除；DB2不会因模块存在就支持向量索引。其UUID向量索引不代表跨主机、长稳容量或全副本验收。新专项Memory为拒绝调用替身，无模型或供应商请求，全main／Worker仍须新制品独立验证。

§544接入`vector_rebuild_jobs`组件，原唯一initialize声明十六列和task_id的immediate conflict键；维护保留原DDL，运行只读核验不改变status／attempts／lease／active_index。`tests/test_vector_rebuild_schema_lifecycle.py`使用真实受限LOGIN和原job＋Outbox同连接事务形成queued／claimed／building／failed及三种终态，核对初始化前后原OID／结构／全行、终态handler不重建、活动领取不被其它owner修改，原失败重领和新运行写入可用。预存Outbox与缺job的分歧必须沿原enqueue回滚，不得以初始化修复或另开事务补行。

目标命令沿原PG／Redis门和DB2运行`python -u -m pytest tests/test_vector_rebuild_schema_lifecycle.py -q -rs --tb=short`，三种列／表／键缺失及deferred conflict键只读拒绝不修复；该最小契约不等于完整schema／权限审计。跨层包含原rebuild store／handler／service和outbox回归，原`tests/test_live_vector_rebuild_task_pipeline.py`须另以`RUN_LIVE_VECTOR_REBUILD_PIPELINE_TESTS=1 DATABASE__REDIS_URL=redis://127.0.0.1:6379/0`运行，保留真实PG Outbox／Redis Worker／RedisSearch与最终active断言。该原管线Memory源是受控数据，Worker在同测试进程内运行，不能称独立部署Worker或真实供应商；专项的terminal NoRebuild替身只证明原终态不重执，不证明新索引已构建。

§545接入`embedding_jobs`组件，原唯一initialize声明二十九列及task_id的immediate conflict键，维护保留原DDL／十个证据列的增列路径。运行只读核验不能回填provider／application／replica／completion／settlement证明，不能把recovery_required改为可发送，也不能给原completed重领权限。结构ready不代替历史codec／外键／完整schema和权限审计。

`tests/test_embedding_schema_lifecycle.py`在原UUID数据库、真实受限LOGIN中复用原case／version／vector样本与loopback SDK，分别形成completed、unknown及原settlement-only后继，比较五表OID／结构／全行和原provider请求数；运行初始化与原handler重投不得新增请求、改写原证据，settlement消费仍走原规则且不能进入embedding服务。发送前领取／旧attempt拒绝、新enqueue／Outbox原子性和十个证据列缺失／表缺失／键缺失／deferred键均需真实验证。目标命令沿PG／Redis门和DB2运行`python -u -m pytest tests/test_embedding_schema_lifecycle.py -q -rs --tb=short`。跨层覆盖原effect recovery、provider／application／replica／completion／settlement与loopback SDK，含RedisSearch模块时使用DB0及原UUID前缀；正式4096维管线另须`RUN_LIVE_TEST_CASE_EMBEDDING_TESTS=1`。loopback响应、受控故障及embedding替身必须与真实供应商／领域Runner区分，不据本专项宣称全main／Worker通过。

§546接入`session_resources`组件，原PostgresSessionResourceStore唯一initialize声明十列、id唯一键及(session_id,kind,resource_key)的immediate conflict键；维护保留原DDL，运行只读核验不得清除cleanup journal或重置released／missing／unknown。`tests/test_session_resource_schema_lifecycle.py`用真实受限LOGIN通过原Service形成unknown与completed记录，证明初始化保持原OID／结构／全行，unknown不重放受控回调、manual资源不自动清理，旧generation不能覆盖原released或新allocation登记；新运行写入／状态更新继续使用原规则。缺表／metadata列／两种键及deferred conflict键只读拒绝不修复。

目标命令沿PG／Redis门与DB2运行`python -u -m pytest tests/test_session_resource_schema_lifecycle.py -q -rs --tb=short`；跨层包含原cleanup worker／browser query／close receipt／closed projection与原live browser中matching allocation receipt、old cleanup不关闭replacement两个节点，须显式`RUN_LIVE_BROWSER_TESTS=1`、原Windows／Chromium环境。专项清理是受控回调，不信号实际用户资源；原浏览器节点只控制其UUID fixture，不把本步称为全部资源、完整main／Worker或正式UI Runner验收。

§547接入`api_documents`组件，原PostgresApiDocStore唯一initialize声明目录／versions／assets／submissions四表的原列，目录与asset的id conflict键、版本id及(document_id,version)唯一键和提交(document_id,request_id)唯一键；维护仍保留原DDL，运行只读核验不能回填版本／asset或改写旧submission。`tests/test_api_doc_schema_lifecycle.py`使用真实受限LOGIN和UUID数据库，通过原store形成两版历史与原资产身份，证明初始化和重复请求重放保持原OID／结构／全行，原catalog revision冲突拒绝、新第三版可写、旧版本和跨文档读取边界保持；四表缺表／record列／主键、版本序号键缺失均只读拒绝不修复。

目标命令沿PG／Redis门和DB2运行`python -u -m pytest tests/test_api_doc_schema_lifecycle.py -q -rs --tb=short`；专项asset URI是受控元数据，不进行对象上传。扩大回归须显式`RUN_LIVE_CASE_PLANNING_TESTS=1 RUN_LIVE_UPGRADE_STORAGE_TESTS=1`及原本地MySQL／PG／RustFS配置，运行原API文档version／original asset／catalog／project binding／origin security／dependency HTTP消费者，保留真实对象原字节和版本请求重放断言；内存／JSON store替身和metadata-only专项不得计作真实对象端到端或全main／Worker通过。最小列／键核验不等于全部外键／默认值／类型或历史格式审计。

§548接入`mcp_servers`组件，原PostgresMCPServerStore唯一initialize声明十列和id immediate conflict键，维护继续原旧列转换／DDL；显式预初始化运行只读核验。原main随后调用的`migrate_legacy_integrations`复用同一来源筛选与确定性UUID映射，运行若仍有未迁移MCP来源必须在任何插入前报告maintenance错误；已迁移来源返回0且不覆盖用户后续编辑。默认维护迁移、并发幂等及原管理写入规则保持。

`tests/test_mcp_schema_lifecycle.py`用真实受限LOGIN和UUID数据库比较原OID／结构／全行以及原持久化完整投影；该codec原有UTC无时区归一化及purpose派生description与mutation返回值的差异必须在初始化前读回识别，不能删字段规避。覆盖缺少迁移不写入、维护补迁移后运行核验、管理新增／更新，以及缺表／config／purpose／supported_protocols／id键／deferred conflict键只读拒绝。沿PG／Redis门与DB2执行`python -u -m pytest tests/test_mcp_schema_lifecycle.py -q -rs --tb=short`，扩大原`test_mcp_management_route_status.py`、共享核验／权限／日志／registry／lifespan回归。专项只保存disabled命令或loopback配置元数据，不启动命令或连接外部MCP；不代表真实MCP供应商、完整main／Worker、完整类型／旧格式或权限审计通过。

§549接入`memory`组件，原PostgresVectorMemoryStore唯一initialize声明十六列和id immediate conflict键。原自动维护仍执行extension／vector列归一化和索引维护；预初始化运行在共享只读事务中另核对embedding确为无固定维度的vector，不能转换列、重写表或删除原索引。该检查仅落实原unbounded VECTOR契约，证据journal仍走原独立维护／首次使用规则，本步未声明全证据表预初始化。

`tests/test_memory_schema_lifecycle.py`以真实受限LOGIN写入4096维、3维和无embedding记录，创建pgvector原生部分HNSW表达式索引，比较表／索引OID、relfilenode、结构与全行，并核对原检索／导出、运行新增维度及无新embedding时保留旧向量的写入规则；缺表／三列／id键／deferred键／固定维度／错误类型均必须拒绝且不修复。沿PG／Redis门、DB2执行`python -u -m pytest tests/test_memory_schema_lifecycle.py tests/test_postgres_vector_memory_schema.py -q -rs --tb=short`；原维护单测改用真实DatabaseConfig替代缺少共享配置字段的数据库替身，原DDL归一化断言保持。

跨层回归需覆盖原backfill unknown不重发、向量副本与对账／repair、page及turn Memory投影／强杀恢复、显式证据维护CLI与observation投影；含RedisSearch时使用DB0和原UUID key前缀，显式PG／MYSQL／REDIS门。供应商／embedding故障仍使用原受控响应，4096维专项输入是受控向量，不代表真实embedding供应商。本步不代表完整main／独立部署Worker、全部证据表权限或全系统验收通过。

`test_live_memory_vector_retrieval.py::test_live_authoritative_retrieval_and_redis_outage` 会调用真实 embedding 模型。先按 v4 §17.3 确认端点和费用，仅在获授权的 pytest 进程显式设置 `RUN_LIVE_MEMORY_EMBEDDING_PROVIDER=1`，并同时开启 `RUN_LIVE_POSTGRES_TESTS=1` 和 `RUN_LIVE_REDIS_VECTOR_TESTS=1`。单独配置数据库或在 .env 写入供应商开关均不能授权。现有质量门各组均将此开关置零，跳过项不计入供应商通过数。

本机 E2 可在上述两个存储开关下单独运行同文件的 `test_loopback_sdk_authoritative_retrieval_and_redis_outage` 和 `test_inactive_replica_propagates_one_real_missing_table_error`。前者由固定 SDK 请求 loopback HTTP，模型响应和 embedding 缓存受控，检索与重建使用独立 PG 和 Redis DB0 随机前缀。后者验证 PG 缺表只查询一次。两项都不读取供应商配置，不能抵扣 E3。

§550接入`security_bugs`组件，原PostgresSecurityBugStore唯一initialize声明十一列、bug_id唯一键和fingerprint immediate conflict键；维护继续原DDL，运行核验不能重建漏洞或合并历史。`tests/test_security_bug_schema_lifecycle.py`复用原响应／验证记录样本，经原SecurityBugService形成漏洞与人工fixed状态，真实受限LOGIN初始化后应保持原OID／结构／全行和完整JSON；重复和并发来源仍按原事务合并、保留first_seen／既有证据与retest、同一复现不增加次数，新campaign只增一次，未提供新复测证据不能人工closed。缺表／record／occurrence_count／verification_level／两种键及deferred fingerprint键必须只读拒绝不修复。

沿PG／Redis门和DB2运行`python -u -m pytest tests/test_security_bug_schema_lifecycle.py -q -rs --tb=short`；扩大原`test_security_bug_reproduction_package_api.py`及`test_security_continuous_pentest_upgrade.py`、共享核验／日志／权限／lifespan消费。原API复测只针对其fixture自建loopback HTTP，业务规划／执行器及扫描结果多为原受控替身，不对外扫描，不代表正式安全Runner／外部目标或完整main／Worker通过。Starlette／AnyIO既有弃用警告如出现须如实报告，不过滤或升级依赖换绿；最小列／键核验不等于完整类型／历史记录审计。

§551接入`test_cases`组件，原PostgresTestCaseStore唯一initialize声明目录十列、versions六列及原id／项目case_key／版本序号业务唯一键；维护继续原DDL。运行核验不得回填review、改变active指针或重写历史内容／hash。`tests/test_case_schema_lifecycle.py`复用原retention十二步样本和原version构造／hash，真实受限LOGIN比较三关系OID／结构／全行及完整版本／评审事件；v1启用且v2草稿保持，未评审不能启用，明确启用v2后重放原v1请求不能退回指针，旧内容保持、重复同项目case_key回滚、跨项目同key可写、追加v3不自动启用。缺两表／record列／id及业务序号键须只读拒绝不修复；专项project表只为外键提供UUID引用，不称作正式ProjectService验收。

沿PG／Redis门与DB2执行`python -u -m pytest tests/test_case_schema_lifecycle.py -q -rs --tb=short`；跨层扩大原`test_case_version_reviews.py`、`test_case_plan_run_creation.py`、suite version freeze／run claim及共享核验／权限／lifespan模块，显式`RUN_LIVE_CASE_VERSION_REVIEWS=1 RUN_LIVE_PLAN_RUN_CREATION=1 RUN_LIVE_CASE_PLANNING_TESTS=1`和原PG／MYSQL／REDIS／RustFS本地环境，保留原启用Embedding job／Outbox回滚、不可变冻结版本、新回归run和终态不可重领断言。原规划模型／领域执行器仍受控，不能宣称真实模型或正式Runner；最小结构核验不代替全部外键／类型／历史codec与完整main／Worker验收。

§552接入`case_imports`组件，原PostgresCaseImportStore唯一initialize声明原件五列／批次七列、原id及source(id,project_id)业务唯一键和(project_id,file_hash)／(source_id,preview_hash) immediate conflict键；维护仍执行原DDL，运行不得改原件、冻结预览或批次状态。`tests/test_case_import_schema_lifecycle.py`复用正式retention内容与原用例构造，真实受限LOGIN比较五表OID／结构／全行，覆盖已提交重放／原件与预览去重不写入、跨项目读取、未提交批次与正式草稿原子提交、后到case_key冲突回滚且preview保持，以及缺表／record／主键／conflict键／deferred键拒绝不修复。专项对象URI仅为受控元数据，project表只支撑原外键和FOR SHARE所需状态，不替代正式ProjectService或真实对象上传。

沿PG／Redis门与DB2执行`python -u -m pytest tests/test_case_import_schema_lifecycle.py -q -rs --tb=short`；跨层扩大原import service／parser／process、正式用例及version reviews和共享生命周期／权限／lifespan，显式`RUN_LIVE_CASE_IMPORT_TESTS=1 RUN_LIVE_CASE_VERSION_REVIEWS=1 RUN_LIVE_CASE_PLANNING_TESTS=1`及原本地PG／MYSQL／REDIS／RustFS门，保留Excel原件／两布局、上传ACK丢失／并发输家对象清理、真实解析子进程资源限制／取消／stdout stderr和原版本事务断言。真实介质与内存／受控异常须分开，不据此称完整main／Worker或真实模型／正式Runner通过；最小列／键核验不代替完整外键／类型／历史codec审计。

§553接入`case_vectors`组件，原PostgresTestCaseEmbeddingStore唯一initialize声明十七列与(case_version_id,embedding_version) immediate conflict键，维护DDL不变。`tests/test_case_vector_schema_lifecycle.py`以真实受限LOGIN和正式retention样本，通过原维护upsert准备4096维／2维向量及原生索引；运行重复初始化应保持四表和全部索引OID／relfilenode／结构／全行、完整向量导出、项目隔离及只消费已启用版本。v2草稿向量不得进入检索，沿原评审启用v2后旧v1不再导出；缺表／embedding／content_hash／embedding_dimension／复合键和deferred键均只读拒绝不修复。

目标沿PG／Redis门与DB2执行`python -u -m pytest tests/test_case_vector_schema_lifecycle.py -q -rs --tb=short`；扩大原embedding pipeline／application proof／ANN lifecycle、共享核验／权限／日志／lifespan，真实RedisSearch使用DB0与原UUID前缀；原4096维管线单独显式`RUN_LIVE_TEST_CASE_EMBEDDING_TESTS=1`。本步仅验证初始化和已有向量读取，原写入首次ANN DDL尚是运行／维护边界的待办，必须继续以真实受限LOGIN写入查证；不能将维护账号原upsert或受控query embedding当作新受限写入、真实供应商或完整main／Worker已验。

§554在原`_prepare_ann_index_sync`入口继续复用`case_vectors`配置及共享生命周期。默认维护仍在原独立事务中执行原`_ensure_ann_index`／advisory lock；预初始化运行在只读事务中用原candidate排序表达式执行`EXPLAIN (ANALYZE FALSE,FORMAT JSON)`，只接受计划实际采用本关系valid／ready HNSW索引。核验不执行查询、不按索引名／SQL文本判相等，三种vector／halfvec／binary策略、空索引和等价改名索引均需可用；缺失／不匹配索引在任何UPSERT之前报maintenance错误，失败不写缓存、维护修复后可重试。沿用原每store版本／维度成功缓存，不能据此声称会检测成功缓存后由维护侧并发删除／重建索引；部署仍需冻结维护窗口。

`tests/test_case_vector_index_readiness.py`以真实受限LOGIN核对三种策略写入／原始数值、六类错误索引不写行或污染缓存、修复后重试、原完整应用证明与向量同事务提交及重放不重发loopback SDK。原effect fixture与checkpoint角色fixture使用不同库，专项仅为新随机角色补授前者四张UUID表DML、CONNECT及USAGE，并显式核对无CREATE／DELETE、dispose专属池后撤销，不扩大其它账号权限。原`test_case_embedding_index_lifecycle.py`记录SQL的替身改用DatabaseConfig，原默认维护SQL／并发／失败重试断言不变。

沿PG／Redis门与DB2运行`python -u -m pytest tests/test_case_vector_index_readiness.py tests/test_case_embedding_index_lifecycle.py -q -rs --tb=short`；扩大原source lifecycle／application／compensation／replica／completion／settlement等效果链，含RedisSearch用DB0及原UUID前缀，原4096维管线另跑。该核验只验证原排序查询可使用已维护HNSW，不能代替索引性能／容量／统计质量或全部物理定义审计；真实供应商、跨主机、完整main／独立部署Worker出口仍保留。

§555接入`case_plans`组件，原PostgresCasePlanStore唯一initialize声明四列与id immediate conflict键，维护保留原DDL，运行不能覆盖计划决策／轮次／证据和固定版本。`tests/test_case_plan_schema_lifecycle.py`复用原规划服务／受控SequenceModel和内存正式来源构造完整冻结计划，真实受限LOGIN比较目录及project引用表OID／结构／全行；相同id不同输入仍返回原计划、不写入，跨项目读取None／同id保存拒绝，新id可保存，缺表／record／project_id／created_at／主键／deferred键只读拒绝。来源构造与最小project外键表均非真实供应商／正式项目端到端证据。

沿PG／Redis门与DB2执行`python -u -m pytest tests/test_case_plan_schema_lifecycle.py -q -rs --tb=short`；扩大原planning／planning tasks／plan-run和共享核验／权限／日志／lifespan，显式`RUN_LIVE_CASE_PLANNING_TESTS=1 RUN_LIVE_CASE_PLANNING_TASKS=1 RUN_LIVE_PLAN_RUN_CREATION=1`及本地PG／MYSQL／REDIS／RustFS门，保留独立Worker读取原MySQL配置／loopback HTTP／持久原件、原plan＋task终态原子提交、Redis终态重投和冻结plan创建新运行断言。原实际供应商节点`test_actual_model_selects_dependencies_preserves_negative_and_uses_existing_data`未授权调用，原门保持关闭并单列skip；不能计绿色或据本步宣称完整main／Worker、全部schema权限通过。

§556接入`planning_tasks`组件，原PostgresPlanningTaskStore唯一initialize声明二十一列及id／(project_id,creation_key)业务唯一键，默认维护DDL不变；运行核验不得改seed／checkpoint／attempts或重置deadline、重新领取终态。`tests/test_planning_task_schema_lifecycle.py`用原seed准备方法和原受控计划样本，经真实受限LOGIN核对queued／running响应／completed／failed四状态与四表OID／结构／全行；原ABA attempt迟到heartbeat／checkpoint／finish拒绝，恢复保留原deadline／响应／seed，终态不可重领。任务插入遭Outbox约束拒绝、计划插入遭task终态约束拒绝均须原事务回滚，且新运行提交与同请求重放继续原规则。

沿PG／Redis门与DB2运行`python -u -m pytest tests/test_planning_task_schema_lifecycle.py -q -rs --tb=short`；扩大原planning tasks／stages／effect task receipts、regression／run revision和独立CLI kill、Outbox及共享核验／日志／权限／lifespan。显式对应本地live门，独立进程沿`QA_ISOLATED_RUNTIME_REDIS_URL=redis://127.0.0.1:6379/2`使用现有服务，不因旧skip说明中提及容器便新启容器。专项project仅支撑外键／status行锁，响应取原受控样本，不冒称真实模型或正式领域Runner；原独立进程／loopback HTTP／MySQL／PG／RustFS证据与受控替身分开，完整main／Worker和全schema权限出口保留。

§557在既有PostgresDocumentTaskStore增加task关系声明、PostgresDocumentOperationStore补原snapshot关系，并复用唯一initialize闭包及共享生命周期；仅开放`document_parse`组件。解析task二十三列及id／(project_id,document_id,creation_key)唯一键，snapshot七列及id／task_id唯一键；各领域校验／阶段／恢复不复制。其它继承方未选择新组件时仍原自动维护，比较／影响／增量生成的受限配置尚待各自接入，不能据共享接线宣称已验。

`tests/test_document_parse_schema_lifecycle.py`用原Markdown解析器生成结果、真实受限LOGIN和UUID专属八关系，比较原件／版本／Outbox／task／snapshot物理事实，覆盖四状态与原失败元数据、已保存结果／deadline／ABA owner、旧任务迟到不能替换较新提交的快照，两处原子回滚、缺两表／列／主键／scope键只读拒绝。专项URI仅为受控metadata，未上传对象；project表只支撑外键／status锁，完整对象读取和原子结果不能据此冒称真实对象端到端。

沿PG／Redis门与DB2执行`python -u -m pytest tests/test_document_parse_schema_lifecycle.py -q -rs --tb=short`；扩大原parser／process／config／parse tasks／catalog以及difference／impact／generation继承消费方、共享核验／权限／日志／lifespan。原实际文件证据测试显式给本轮独立`QA_DOCUMENT_PARSER_EVIDENCE_DIR`，原production解析模块另显式`RUN_LIVE_DOCUMENT_PARSE_PRODUCTION=1`和QA_ISOLATED_RUNTIME_REDIS_URL、本地PG／MYSQL／RustFS门，覆盖docx／md／pdf、独立CLI／API重启及终态重放。原真实本地介质与metadata专项／受控模型分开，完整受限main／Worker和全schema权限出口保留。

§558开放`document_diff`配置，直接复用§557共享初始化及`_extra_input_columns`，task核验二十五列（含old_snapshot_id／new_snapshot_id）、原id／项目文档请求键，snapshot沿原七列／两唯一键；没有第二条比较初始化或恢复链路。`tests/test_document_difference_schema_lifecycle.py`先以原解析API保存两份真实解析结果metadata、原版本提交形成不同原件，再经真实受限LOGIN核对四状态／完整固定输入／deadline／ABA owner、失败metadata、迟到结果排序和两处事务回滚；旧／新侧同id被改metadata均拒绝，缺两表／两输入列／snapshot record／请求唯一键只读拒绝。比较使用原deterministic engine；URI仅metadata，真实对象与独立进程另以原消费者验收。

运行PG／Redis门下`python -u -m pytest tests/test_document_difference_schema_lifecycle.py -q -rs --tb=short`，扩大原difference engine／storage／tasks、task pool和impact／generation消费者、共享schema／日志／权限／lifespan。原production比较模块显式`RUN_LIVE_DOCUMENT_DIFFERENCE_PRODUCTION=1`及本地介质门，各参数使用固定parse／difference stream均不存在的显式Redis命名空间；其旧fixture不清这些stream，不能在已有旧投递的共享流上据绿色推断。保留原API重启／独立解析与比较CLI／CPU失败工件／终态重放断言，不以metadata专项代表真实对象或全部受限main／Worker验收。

§559开放`document_impact`，在原PostgresDocumentImpactStore覆写_schema_relations补input_checkpoint及manifest／calls／response checks／reasoning plans四关系，原共享initialize与六表DDL、领域方法保持。task二十五列、snapshot七列及原主键／业务键，calls还核(task_id,call_key)，response checks核(call_id,validator_version)，不能仅核继承两表便报告影响schema已就绪。

`tests/test_document_impact_schema_lifecycle.py`以两原件／原解析比较API、原批次与推理计划构建器形成输入，真实受限LOGIN比较十八关系物理事实和原输入／调用／核验／计划metadata；覆盖四状态、ABA owner和原deadline、调用意图／已存响应／未知不重发、manifest＋phase原子回滚、输入列与四附属关系缺表／record／主键／调用业务键只读拒绝。空case引用表仅支撑原FOR SHARE查询，授SELECT／UPDATE(id)锁权限，无正式用例语义；无对象上传或模型传输，固定预算仅fixture账本metadata，不称真实计费或推理结果。

沿PG／Redis门运行`python -u -m pytest tests/test_document_impact_schema_lifecycle.py -q -rs --tb=short`，扩大原impact tasks／batches／calls／response checks／reasoning、generation／task pool与共享schema／日志／权限／lifespan。原production影响模块另开启`RUN_LIVE_DOCUMENT_IMPACT_PRODUCTION=1`及本地介质门，五原参数全部保留，包括原LangChain adapter和独立进程强杀／unknown不重发；每参数用固定parse／difference／impact及dead-letter键均不存在的显式Redis命名空间，收尾只清本轮拥有的流。真实本地PG／MySQL／RustFS／Redis、独立CLI与loopback受控供应商分开，不冒称真实供应商／正式Runner或完整受限main／Worker已验。

§560以`requirements`组件沿原RequirementStore／CoverageStore／ExecutionStore三个initialize分别声明原关系，原调用顺序和三个create闭包保持；完整RequirementStore.initialize须逐一核验五表，两个确认store直接初始化也只读核验。目录四列／id，版本四列／id及(requirement_id,version)，评审九列／id及(project_id,request_id)、(snapshot_id,rule_id,review_number)，覆盖九列和执行十列均核id及(project_id,request_id)、(requirement_version_id,revision)。

`tests/test_requirement_schema_lifecycle.py`复用原解析比较／影响metadata及调用检查点、真实受限LOGIN和二十三关系，保持显式评审／版本／稳定point身份、历史覆盖／执行确认修订和完整物理事实，同request重放／不同参数拒绝、项目隔离／新版本提交、评审拒绝时目录＋版本＋评审原子回滚，缺五表／record／主键／七业务键只读拒绝。专项无case链接／执行check，不能计为业务设计覆盖／执行通过；原来源与响应为metadata fixture，无模型发送或对象上传，正式场景另由原消费者验证。

沿PG／Redis门运行`python -u -m pytest tests/test_requirement_schema_lifecycle.py -q -rs --tb=short`，扩大原requirement reviews／coverage／execution与generation／business applicability、共享schema／日志／权限／lifespan；原生产场景保持真实原件、固定影响、显式需求版本、覆盖／运行／工具结果引用和历史投影断言。本地受控HTTP与真实供应商／正式领域Runner、默认维护模式与全组件受限main／Worker分开，所有未执行或环境限制须记录，不以schema已接入替代完整验收。

§561以`business_applicability`接入原PostgresBusinessApplicabilityStore唯一initialize，原十一列／id及(project_id,request_id)、(snapshot_id,requirement_version_id,revision)键沿共享生命周期核验，原DDL／表名派生／保存和读取规则不变。`tests/test_business_applicability_schema_lifecycle.py`复用原配置解码、环境登记／PG捕获／需求和评审入口，以真实受限LOGIN和二十六关系保持两固定环境的unknown决定、撤回／修订、完整哈希和原请求，运行可并发幂等追加、归档后重放原记录且拒绝新请求；缺表／record／两固定身份列／主键／两业务键须只读拒绝。

专项配置来源为受控metadata，未写MySQL、发目标HTTP或生成ToolJob观察；只确认unknown范围，不伪造生效／用例失效／部署结论。有实际7／9观察和ToolJob的原适用性消费者、规划／领取／执行准入与动作消费另行回归。沿PG／Redis门运行`python -u -m pytest tests/test_business_applicability_schema_lifecycle.py -q -rs --tb=short`，扩大原领域和共享schema／日志／权限／lifespan；原生产适用性API／独立CLI及固定目标观察、归档／停派发恢复须保持，真实供应商／正式自主Runner与全部受限main／Worker出口继续保留。

§562以`document_case_gen`沿原GenerationTaskStore的groups→共享task→retries顺序分别核验：group六列／id及项目文档请求键，共享task二十五列（含group_id／module_id）和原两键，retry七列／id、task_id和项目文档请求键。原groups／retries闭包及共享task DDL、生成／恢复／重试算法保持，不把三表初始化接线称完整生成验收。

`tests/test_generation_schema_lifecycle.py`复用原普通Markdown解析、document_segments／fixed_generation_snapshot工厂、原group／invocation／response／commit_module／submit_retry及case版本构建，真实受限LOGIN核对十三关系。保留四状态、固定scope／module／response／草稿receipt／父子retry、ABA owner和deadline，已存响应恢复和saved_response重试实际提交草稿但不发送模型；group＋task＋Outbox及draft＋terminal约束拒绝均原子回滚，缺三表／必需列／主键／业务键只读拒绝不修复。authoring／scope／响应URI为明确metadata fixture，草稿来自已存真实失败样本构建，不冒称模型质量或对象上传。

沿PG／Redis门运行`python -u -m pytest tests/test_generation_schema_lifecycle.py -q -rs --tb=short`，扩大原普通分段／流式固定请求、增量生成／任务／覆盖确认与task pool、共享schema／日志／权限／lifespan。原普通生产生成两个streaming参数和增量三格式生产节点须显式本地门／固定流隔离，真实API／CLI／对象／loopback供应商与metadata专项分开；真实供应商／正式Runner／完整受限main／Worker和§561旧无动作协议失败继续保留。

§563以`test_suites`接入原PostgresTestSuiteStore唯一initialize，目录五列／id、条目六列／id及(suite_id,case_id,case_version_id)、(suite_id,position)键沿共享生命周期核验，原_initialize_sync及create／insert_in_cursor／读取／replace不变。`tests/test_suite_schema_lifecycle.py`复用真实受限LOGIN／原case store及真实失败样本payload，先启用固定用例版本、创建套件后再启用新版本，验证初始化保持五关系物理事实、旧套件仍引用旧版本／原顺序、归档／分页／项目过滤及新套件写入；重复position使目录和全部条目同事务回滚，缺两表／必需列／主键／两业务键只读拒绝不修复。

沿PG／Redis门运行`python -u -m pytest tests/test_suite_schema_lifecycle.py -q -rs --tb=short`，扩大原套件版本冻结、计划创建套件／run同事务、run修订／回归／领取以及共享schema／日志／权限／lifespan；独立原CLI生产运行另以显式本地门验证，不以store原始写入代表Service已核正式启用版本。最小project fixture仅为外键，本地受控模型／业务HTTP与真实供应商／正式Runner、默认维护启动与全组件受限main／Worker分开；§561旧协议红色出口继续保留。

§564以`test_runs`沿原PostgresTestRunStore.initialize／initialize_plan_revision_storage两个入口分别核验原四表／修订表。run十一列／id，item十四列／id及(run_id,position)、(run_id,case_id,case_version_id)，Attempt七列／id及(run_item_id,attempt_no)、lease_token，result十一列／id及run_item_id，revision六列／(run_id,revision)及(run_id,idempotency_key)。原两个DDL方法、索引维护、领取／恢复／检查点／结果／修订算法保持；索引升级继续先由原维护入口执行，最小运行结构核验不代表全部类型／外键／性能索引或部署权限验收。

`tests/test_run_schema_lifecycle.py`复用原真实case／suite和受限LOGIN，以原API生成运行、Attempt／检查点／待审批元数据与失败结果，初始化保持十关系物理事实和原记录，继续完成及终态幂等；显式推进原store的now参数验证失租接管保留检查点、旧token拒绝和取消保留已完成结果。五表缺失／关键列／主键及业务唯一键只读拒绝，重复position回滚run＋items，item约束拒绝回滚已插入结果及状态。专项approval ID仅为原generic store元数据、修订表为空，不冒称真实审批／ToolJob准入或实际计划修订验收；后两者由原计划修订／真实强杀和原生产API／独立CLI消费者证明。沿PG／Redis门运行`python -u -m pytest tests/test_run_schema_lifecycle.py -q -rs --tb=short`，扩大原套件／计划run／依赖／生命周期／回归／时长／共享schema与三生产CLI场景，§561旧无协议红色与完整受限main／Worker继续保留。

§565以`tool_jobs`接原PostgresToolJobStore唯一initialize，ToolJob二十列、artifact十三列和各自原ON CONFLICT(id)即时唯一键沿共享只读核验；原DDL／执行权／状态转换／输出观察／效果捕获／制品写入保持。`tests/test_tool_job_schema_lifecycle.py`真实受限LOGIN保持十二原状态、完整输入输出／观察hash／执行token和inline制品物理事实，原saved output继续partial结算、幂等create不替换原Job／终态不可重领，旧token心跳／finish拒绝；缺两表／关键列／主键及延迟主键只读拒绝，原调用方事务两Job写入遭真实CHECK拒绝整体回滚。专项仅存储metadata，无工具handler／HTTP／模型调用或效果意图，不能代替真实动作准入／领域Runner。

沿PG／Redis门运行`python -u -m pytest tests/test_tool_job_schema_lifecycle.py -q -rs --tb=short`，扩大原HTTP输出观察恢复／制品交付失败、心跳、框架ToolJob authority／活动账本及独立Worker强杀、共享schema／权限／lifespan和原生产API／CLI。动作准入／operation／effect／consumption等其它初始化及§561旧协议待审批红色仍独立保留，不将两表接入声称完整受限main／部署Worker通过。

§566以`case_operations`接原PostgresCaseOperations唯一initialize，原四列／operation_id及origin_job_id唯一键沿共享只读核验；原create闭包和索引、操作身份／原Job校验／复用／查证回执规则保持。`tests/test_case_operation_schema_lifecycle.py`使用已存真实replay-provenance-input原Job／绑定／输入／输出／原派发回执，先按当前原算法核身份和回执hash再入真实受限LOGIN库。初始化保持三关系物理事实及原索引／原Job／回执，运行可注册原身份并核原来源，重复操作／来源拒绝不替换，调用方同事务注册遭来源唯一约束拒绝整体回滚；缺表／record／origin_job_id／主键／来源唯一键只读拒绝。样本旧目标URL只作为历史输入存储，不调用handler／模型／目标HTTP；不新增或猜测历史协议。

沿PG／Redis门运行`python -u -m pytest tests/test_case_operation_schema_lifecycle.py -q -rs --tb=short`，扩大原operation实际HTTP／未知不重发／新call复用、查证、效果证据、消费阶段和共享schema／权限／lifespan；原生产logical-operation API／独立CLI节点另验。effect／consumption等其它schema及§561旧无协议待审批失败、完整受限main／部署Worker／真实供应商／正式Runner仍保留。

§567以`case_effect_evidence`接原PostgresCaseEffectEvidence唯一initialize，原三列／origin_job_id唯一键沿共享只读核验；原建表闭包、capture_returned_evidence／capture同事务入口、原哈希／观察／来源与读取规则保持。`tests/test_case_effect_schema_lifecycle.py`沿真实受限LOGIN、原Job／operation／effect四关系，复用原captured_job fixture（真实Job返回及既有测试的显式effect声明，先确认除声明外所有原字段保持），验证完整证据hash／对象／原Job／派发回执及物理事实保留、运行捕获／重复来源拒绝、调用方事务回滚；缺表／三列／主键只读拒绝。此专项不请求旧URL／handler／模型，不改历史协议或把fixture声明冒称真实业务新发送。

沿PG／Redis门运行`python -u -m pytest tests/test_case_effect_schema_lifecycle.py -q -rs --tb=short`，扩大原effect v1／v2、完整来源／cleanup覆盖／消费阶段与共享schema／权限／lifespan，显式开启原live门和全部必填证据目录，原生产cleanup-coverage节点另验。原消费关闭表等后续schema、§561旧无协议红色、完整受限main／部署Worker／正式Runner／真实供应商出口继续保留，不以结构核验替代业务验收。

§568以`case_consumption`接原PostgresCaseConsumption唯一initialize，原四列／run_item_id及closure_job_id唯一键沿共享只读核验；原create闭包、read／prepare／candidate／save和action_finished规则保持。`tests/test_case_consumption_schema_lifecycle.py`读取真实p0-startup-order-consumption-phase/passed关闭记录和八原Job，沿真实Job store／原admission reader和受限LOGIN验证完整关闭hash／三普通Job引用及四关系物理事实保持、原save／重复拒绝／无新记录不写／调用方回滚，缺表／四列／两键只读拒绝。只有run_item外键父表是最小metadata fixture，不执行run claim或重新计算候选，不把该专项当实际消费关闭／正式运行验收。

沿PG／Redis门运行`python -u -m pytest tests/test_case_consumption_schema_lifecycle.py -q -rs --tb=short`，扩大原内部／外部消费者、原图／API／审批／unknown／事务回滚、效果关系与共享schema／权限／lifespan，显式全部live门和独立必填证据根；必要完整生产应用消费另验，未运行的分支和§561旧无协议红色／完整受限main／部署Worker及全部外部出口仍保留。

§569以`smoke_catalog`接原SmokeCatalogStore唯一initialize，五表原列／主键、版本业务唯一键及原ON CONFLICT即时键沿共享只读核验，原DDL和其它业务方法保持。`tests/test_smoke_catalog_schema_lifecycle.py`复用原确定性规划器和原store在真实随机PG库准备两版／审批记录、三种历史状态及回归候选／绑定，核物理事实与完整metadata保持、同时间分页、版本并发冲突／插入碰撞事务回滚、原候选计数和项目归属／解绑；缺五表、代表列／主键／版本业务键、延迟冲突键只读拒绝。最小project仅为外键父表；URI明确为未上传的fixture标识，未执行case或目标HTTP，不冒称真实Runner／RustFS验收。

沿PG／Redis门运行`python -u -m pytest tests/test_smoke_catalog_schema_lifecycle.py -q -rs --tb=short`，扩大原实时版本／审批制品与并发、历史API／显式不可变导入、计划执行准入／项目隔离／模式Skills、共享schema／权限／lifespan消费者；保留原内存替身／真实PG证据区别，完整精确制品受限main及其它schema／部署Worker继续逐项验收，不以历史目录核验替代正式用例运行全链路。

上述扩大组包含真实MySQL连接池生命周期参数，须显式开启`RUN_LIVE_MYSQL_TESTS=1`；不因冒烟目录本身只用PG而遗漏该必跑消费者。缺门导致skip时保留原结果，以新证据目录补齐复验。

§570以`recordings`接原PostgresRecordingStore唯一initialize，原会话16列／id即时键与事件7列／id唯一键、(recording_id,seq)即时键沿共享只读核验，原CREATE／ALTER和其它业务方法保持。`tests/test_recording_schema_lifecycle.py`原样导入真实八事件和completed快照，核物理事实／原payload／终态拒写不变；另建fixture验证并发批幂等、完成后不重开、原作用域内unbound启动恢复、discard保留流水及原业务delete仅影响指定fixture。过期是对三条自有新记录的显式故障注入，不称自然失租首因已验；不请求历史URL／截图，不执行浏览器录制。

沿原PG／Redis门运行`python -u -m pytest tests/test_recording_schema_lifecycle.py -q -rs --tb=short`，扩大原store实时PG／边界并发／API、finish／capture／shutdown／状态与共享schema／权限消费者时显式开启各原live门并保留独立证据目录；实际CDP、本地服务、内存替身和真实供应商分别报告。结构核验不替代录制→正式评审／启用／冻结运行或完整制品／部署验收。

§571以`recording_replay`接原PostgresRecordingReplayStore唯一initialize，原18列／id唯一键和(recording_id,request_id)即时键沿共享只读核验，原DDL／ALTER、请求身份／Outbox同事务及claim／checkpoint／finish原方法保持。`tests/test_recording_replay_schema_lifecycle.py`复用原八事件父表与原Service生成请求hash／Outbox意图；报告为明确标记的存储fixture、不执行历史URL或浏览器。核原三状态／完整报告／派发意图及sequence保持、重复请求与内容冲突、原30秒claim和错owner拒写／终态不重领、Outbox写权限故障下同事务回滚；缺表／原升级列／键和延迟冲突键只读拒绝。

沿PG／Redis门运行`python -u -m pytest tests/test_recording_replay_schema_lifecycle.py -q -rs --tb=short`，扩大原replay service／真实PG与Redis Worker／未知动作边界／本地产品、Outbox／录制／共享schema／权限消费者时显式各原live门，先核固定Redis流为空并保留归属与清理证据。原短租约故障注入不得放宽，真实浏览器／存储fixture／Executor替身分别报告，完整受限制品／部署及其它schema出口继续保留。

§572以`recording_scenes`接原PostgresRecordingSceneStore唯一initialize，原头7列／版本8列、两主键／版本与请求唯一键、头创建即时键沿共享只读核验，原DDL／保存／父版本行锁／完整hash读者保持。`tests/test_recording_scene_schema_lifecycle.py`从真实历史HTTP JSON正文读取V1与V2，原hash／父版本先核再经原store保存，核完整payload／物理事实保持、原幂等与冲突、版本并发／谱系、原hash拒绝时头与版本一起回滚、归档过滤与旧版可读；缺两表／代表列／五键及延迟冲突键只读拒绝。不请求历史URL／截图、不重算或修改原历史证明。

沿原PG／Redis门运行`python -u -m pytest tests/test_recording_scene_schema_lifecycle.py -q -rs --tb=short`，扩大原场景／知识／查询／草稿投影与共享schema／权限／lifespan；完整原本地产品另验实际录制、编辑／丢响应恢复、并发／归档与正式草稿，区分历史样本、替身和本轮真实链路。完整精确受限制品／部署Worker、其它存储权限和全部外部出口继续保留。

§573完整权限分离回归：`tests/test_preinitialized_full_runtime.py`从精确已提交源码归档／核验／恢复，原维护main与checkpoint CLI准备后，以本轮随机DML LOGIN、显式三十九组件与checkpoint_auto_setup=false顺序运行原lifespan／v2 Worker配置入口／显式制品入口。每入口核完整public／checkpoint物理对象OID与列结构／全行摘要不变、原ports均从归档导入、SDK／history可配置而新接入关闭、原空队列和无业务制品；运行账号无schema／database CREATE、checkpoint DELETE／TRUNCATE及superuser／建库／建角色权限。自有角色与UUID流核归属清理，不给运行端维护所有权。

命令`python -u -m pytest tests/test_preinitialized_full_runtime.py -q -rs --tb=short`须显式原EXECUTION_CLI／PG／MySQL／Redis／RustFS门、QA_ISOLATED_RUNTIME_REDIS_URL及本地RustFS配置。保留每个原子进程stdout／stderr和preinitialized-full-runtime.json。这是精确源码归档与当前Python依赖的本地装配／空队列Worker验收；不能替代wheel或镜像部署、跨主机／非空任务恢复、最小MySQL／对象权限、真实供应商／领域Runner和全部E4/F出口。

§574 MySQL模型配置采用`DATABASE__MYSQL_PREINITIALIZED_COMPONENTS=["model_configs"]`显式选择，缺省`[]`保留原维护初始化。运行时核原22列、id／完整model_name唯一键和id自增；拒绝前缀唯一键替代完整业务唯一键。原四项回填条件由维护UPDATE与只读待迁移检查共享；空目录默认项或旧行待迁移时要求维护，运行不写入。`DATABASE__MYSQL_SCHEMA_CHECK_TIMEOUT_SECONDS`缺省30且大于零，仅限制核验metadata锁等待，结束／失败后恢复连接池原session值；不代表任意SQL执行超时或完整类型／权限审计。

`RUN_LIVE_MYSQL_TESTS=1 python -u -m pytest tests/test_mysql_model_schema_lifecycle.py -q -rs --tb=short`用真实UUID数据库与仅单表DML账号，核完整DDL／全行摘要保持、原请求profile／有效模型读取编辑、缺结构／旧数据只读拒绝、原维护修复后可读、真实READ ONLY拒写与真实表锁边界。只证明本模型组件；email／channel／sponsor／application配置、受限完整main／所有Worker、对象权限与部署继续独立验收。跨层同时运行原模型请求profile、路由／embedding、规划Worker清理、SQL游标与lifespan；完整原API启动重启另用原runtime schema inventory门验证当前源码。

§575应用配置新增`application_configs`选择，复用同一MySQL生命周期核原五列／完整(scope_key,config_key)唯一键，原DDL仅在维护默认模式执行。`tests/test_mysql_application_schema_lifecycle.py`真实单表DML账号验证工作台已存设置／双scope／revision保持、条件版本更新与并发唯一胜者、only_if_missing幂等、缺结构／前缀身份拒绝及反序等价完整键、非法payload仍由原读取器明确报错。该组件仅表结构：WorkspaceSettingsService首次迁移／默认配置业务规则保持，不宣称全部MySQL初始化均只读或其它表历史升级已验。原工作台、环境／适用性与共享MySQL／完整API消费者须显式开启live门执行。

§576将原`test_preinitialized_full_runtime.py`三入口扩大为PG＋MySQL同时受限：MySQL随机账号仅本轮五UUID配置表DML、global USAGE，模型／应用配置显式预初始化，其余原store沿原入口。每入口除原PG事实外核五表INNODB_TABLES TABLE_ID／SPACE、SHOW CREATE TABLE及全行SHA保持；这些物理字段来自当前8.0.45服务器只读查证。任何MySQL初始化暗改行或重建表均失败，不用账号管理权限换绿。仍只验精确源码制品／当前依赖、空队列main与两v2 Worker入口，不代替其它MySQL历史迁移、对象最小权限、非空任务／安装部署与跨主机。

§577–578固定环境旧受管动作的发送前确认必须走原PostgresCaseActionAdmission事务及ToolJob CAS，普通图、恢复图与governance共用选择。旧plan／checkpoint／初始environment_admission不得改成新动作协议；无绑定的历史调用不得根据HTTP方法、参数或模型文字猜after／cleanup豁免。只在原Task／RunItem／Attempt／Session／Turn／完整上下文和当前PG环境事实一致时领取，缺生产领域服务必须保留未确认状态；已有started/unknown或可靠返回优先保持／恢复原结果，不重发。

`tests/test_business_environment_action_research.py`保留§561完整真实失败链，两装配分别证明缺服务零发送／pending保持、生产服务下明确invalid后零新增HTTP并沿原Assessment入库；`tests/test_legacy_case_environment_claim.py`验证原合法unknown、末态重放、claim回复和HTTP返回丢失、原output恢复、篡改／过期、实际确认锁等待及不推断after；`tests/test_case_claim_controlled_runtime.py`以官方受控图／真实PG双租约和原任务输入证明现代动作策略可读controlled_case_admission，不能要求伪造legacy检查点。旧路径的新事实仅存Job的`case_environment_check`（原business-environment-restriction-v1收据、phase=action_claim），评测manifest逐原件投影；不伪造case_action_binding／case_action_admission，不把允许领取或denied当业务测试通过。

运行领域组须显式PG／MySQL／Redis／RustFS及DOCUMENT_IMPACT_TASKS／DOCUMENT_DIFFERENCE_TASKS／CASE_PLANNING_TESTS／CASE_PLANNING_TASKS／BUSINESS_ENVIRONMENTS／PLAN_RUN_CREATION门，独立证据目录；扩大原business_environment_admission／restrictions、case_action_binding／admission、operation／effect／consumption、framework_tool_bridge／authority／projection及AgentCaseAssessment消费者。保留初红／装配错误／失败和skip理由、当前源码哈希，不把本地受控模型／handler或单进程端口等同真实供应商／正式部署。该修复不自动迁移历史计划、不授权清理未知外部效果、不开放路由；旧Worker排空／全副本部署及其它E4仍需独立证明。

§579动作领取的初始租约核验不能覆盖后续Job／原逻辑操作行锁和登记写锁等待。普通发送、环境／消费拒绝、逻辑操作三种别名必须在同一事务公共写入出口复核原RunItem和framework owner；登记／CAS／消费关闭／活动记录写入后、提交前再次按数据库clock_timestamp核验，失败整笔回滚，不留新索引或关闭记录。只读的已开始／已知终态／可靠返回恢复保持原规则。新领取收据的checked_at使用等待后的实际核验时刻与原SHA，不修改历史收据或延长租约。

`tests/test_legacy_case_environment_claim.py`用独立PG连接锁原Job、pg_blocking_pids确认实际阻塞、数据库时钟确认过期，覆盖普通允许和明确invalid两分支，要求原pending Job逐字段保持、HTTP零新增；`tests/test_case_operations.py`用相同真实等待覆盖replayed／input_conflict／outcome_unknown三种别名，并用自有操作表SHARE锁阻塞真实登记INSERT，要求Job／索引一并回滚。`tests/test_case_claim_controlled_runtime.py`另验证RunItem仍活跃、仅framework owner在原操作锁等待期间到期时不能写别名；原官方图合法领取正例继续必跑。此专项不代替自然失租首因、外部Runner停止或真实供应商验收。

§580 MySQL渠道配置显式选择`DATABASE__MYSQL_PREINITIALIZED_COMPONENTS=["channel_configs"]`，原MySQLChannelConfigStore.initialize复用共享只读生命周期，核原十一列、id完整唯一键／自增及完整(provider,domain)唯一键。反序等价完整键可用，同名非唯一／前缀键不能作为身份依据；原维护DDL／补列／索引入口保持。空渠道目录合法，不在运行时生成配置、旋转凭据或修补旧列。

`RUN_LIVE_MYSQL_TESTS=1 python -u -m pytest tests/test_mysql_channel_schema_lifecycle.py -q -rs --tb=short`用真实UUID数据库／仅渠道单表DML账号，验证双domain／原密文全行保持、原CRUD和重复身份拒绝、缺表／列／两种完整键／自增只读拒绝、维护补原列后恢复及空目录保持。新配置项须验证原nested环境读取；扩大原channel_config／credential_rotation／gateway_policy、共享MySQL生命周期与工作台／lifespan消费者。外部渠道注册／收发仍为现有受控测试，不发真实消息；此最小结构验收不等于完整类型／外键／索引性能、email／sponsor历史迁移或新精确制品三入口均已通过。

§581原`tests/test_preinitialized_full_runtime.py`扩大为三MySQL预初始化组件，并在原维护后通过原channel store创建feishu／lark两条禁用加密配置。原精确HEAD源码归档／真实独立main／两Worker入口必须返回同一三组件、原渠道ID与disabled公共状态；每入口仍核39个PG组件／原checkpoint及五张MySQL表物理身份、DDL和全行SHA不变，密文与原渠道记录逐字段保持。fixture生成Fernet key只在原子进程环境传递、不写入公共探针；不启动真实外部渠道、不调用供应商或Runner。源制品版本与本测试源码分开记录，不能把当前依赖／空队列入口扩称独立依赖安装／非空恢复／跨主机验收。

§582赞助商配置选择`sponsor_configs`复用同一MySQL只读生命周期，原十列、id／name完整唯一键及id自增必须已准备；空表按原维护seed规则要求defaults_missing，非空全禁用保持合法，不重启用／补默认记录。原维护创建／默认seed和并发幂等逻辑保持，运行只需本组件表SELECT，不用DML权限换绿。

`RUN_LIVE_MYSQL_TESTS=1 python -u -m pytest tests/test_mysql_sponsor_schema_lifecycle.py -q -rs --tb=short`通过真实单表SELECT账号验证原定制记录／disabled记录和原GET /sponsors、重复初始化完整DDL／全行不变、缺结构只读拒绝、空目录拒绝及原维护seed后恢复。扩大原test_sponsor_config.py必须显式RUN_LIVE_UPGRADE_CONFIG_TESTS=1执行真实并发初始化；同时验证其它MySQL生命周期／工作台／lifespan消费。此专项不请求赞助商网站、不验外部资源，也不代表新四组件完整制品入口或email旧结构迁移完成。

§583完整受限制品专项使用四个MySQL预初始化组件，并将sponsor表权限收窄为仅SELECT，其余四配置表保留原DML。原维护后写定制logo／排序与一条disabled赞助商记录，三入口继续核全部PG／MySQL物理对象／DDL／全行不变，保留两禁用加密渠道与原精确制品校验。该组当前依赖／空队列范围保持；不重新运行未改共享探针的profile／独立依赖消费者，不把§581历史结果冒充本源码新验。

§584邮箱配置选择`email_configs`，共享MySQL只读核原十八列、id／config_name完整唯一键和自增；含旧config_json时明确要求维护迁移。原名称补齐、禁用非Agent供应商、owner精确global与单一活跃邮箱规则集中供维护／运行检查共享；运行只报告data_migration_required，不更新原启用／默认状态，不获取迁移锁／创建stage／交换表或补备份。owner按字节比较避免大小写不敏感排序规则掩盖原标准化；无enabled邮箱时保留原disabled-default语义，空目录合法。

`tests/test_mysql_email_schema_lifecycle.py`用真实单表DML／SELECT账号核准备后原件不变／CRUD、缺结构／前缀键／待数据迁移只读拒绝、旧布局及混合config_json拒绝、原维护后恢复／保留backup和合法空目录。扩大`test_config_store_migrations.py`须开RUN_LIVE_UPGRADE_CONFIG_TESTS=1，执行原迁移失败保源／交换后中断／双连接命名锁；原mail服务／模板／webhook／错误分类均按其受控供应商替身运行，不实际发邮件／OAuth／供应商请求。完整五组件制品入口及其它E4/F仍单独验收。

§585原完整受限制品三入口使用五MySQL预初始化组件，email／sponsor仅SELECT，model／application／channel三表DML、global USAGE。原维护后通过原store创建两条禁用Agent邮箱，精确制品main／两个空队列Worker须保留其完整记录和原禁用／默认状态，继续核五表物理／DDL／全行、39PG组件和所有已存配置。禁用邮箱不会触发真实Tencent健康检查；不运行供应商／邮件操作。子进程探针与生产代码本节不改，不借历史独立安装组代表新制品验收。

§586 `STORAGE__RUSTFS_SESSION_TOKEN`为可选短期STS凭据，原S3客户端将原token传给固定boto3 Session.client的aws_session_token，空值保持长期凭据路径；不自动申请／续期／切换账号，不能把token到期当对象缺失。配置repr不包含token，凭据只沿既有部署环境传递，不入证据JSON。

`RUN_LIVE_RUSTFS_TESTS=1 python -u -m pytest tests/test_rustfs_scoped_runtime.py -q -rs --tb=short`在已有RustFS 1.0.0-rc.3／1aae680固定服务中创建自有UUID桶／测试IAM用户与策略，父策略只限该桶，900秒STS session policy进一步限owned前缀。要求原SDK与原服务都允许指定对象、前缀外读／写／删和桶策略读取403，ListBuckets按固定官方过滤语义只返回自有桶；不得把该200误判为全局访问。原文件上传／复制移动／备份／IfNoneMatch恢复和独立CLI验证原件，删除自有父用户／策略后原STS再读403，桶清空删除，凭据不落盘。测试不改现有IAM／策略／桶，不冒称全系统对象最小权限：完整main／各上传桶、multipart／生命周期／跨主机与未知副作用仍独立验收。

§587同一领取事务的公共prepared日志必须使用实际返回Job的原收据SHA／决定，逻辑操作别名不可打印派生前环境决定。ContextFormatter只输出既有标量筛选规则中的tool_job_id／decision／receipt_sha256，不输出整份收据、原payload或租约凭证。`test_case_operations.py::test_actual_alias_admission_log_uses_saved_receipt`用三种真实PG别名核日志和已存回执逐字段相同及原formatter可见，扩大原operation／消费关闭、旧环境／现代动作和日志隐私消费者；日志prepared不是事务已commit证明，不能因此扩大任何恢复权限。

§588 `tests/test_rustfs_execution_cli.py`将§586同一受限STS fixture扩至四个自有预建桶，沿原API文档上传的temp→safe路径和case-receipts路径授对象权限，不授建桶／管理权限。复用`test_execution_worker_cli.py`同一完整业务exercise，不替换AppContainer、原Runner或审批链；保留三审批、API重启、原回执纠正、确切模型调用次数、POST／GET／DELETE和终态重放全部断言。要求原文档与两回执对象SHA匹配、temp／quarantine桶空、四桶外前缀写403，证据文件不含临时凭据，fixture撤权并只清四个新建桶。

本入口须同时显式`RUN_LIVE_RUSTFS_TESTS=1`与`RUN_LIVE_EXECUTION_CLI_TESTS=1`，使用既有本地服务及独立Redis DB／UUID流；扩大原`test_execution_worker_cli.py`三模式、原`test_rustfs_scoped_runtime.py`与artifact／upload security消费者。PG／MySQL仍fixture维护账号，模型仅loopback合成响应，属于当前源码与依赖的原legacy AgentCase业务链；不替代受控v2、精确独立制品／跨主机、multipart／隔离上传分支或全介质同时最小权限。结果须按原命令／源码哈希／JUnit如实追加实施记录，不能沿用§586历史绿色。

§589 `tests/test_rustfs_installed_sdk.py`复用原`run_independent_installs`、`ReleaseProcesses`与原SDK主进程完整exercise。须显式`RUN_OFFLINE_RELEASE_INSTALL=1`及上述两门，`QA_RELEASE_WHEELHOUSE`指向原锁SHA已验的完整wheel缓存；两套全新环境使用`--no-index --require-hashes`，不继承Agent site-packages。当前精确HEAD经独立producer归档，main／两个原Worker的六次进程执行全部核consumer前缀、distribution和归档src来源；批准／拒绝均必跑，不能以空队列替代。

原scoped fixture的可选`object_patterns`仅增加本专项已知framework-models和UUID Session／Turn下performance-test-runner对象路径，默认owned规则保持。所有原ledger请求／响应／wire资产与Runner对象必须沿原服务读取、大小／SHA一致，原native messages／checkpoint／批准或拒绝／终态重放／性能历史断言继续执行；额外核foreign写403和证据无STS凭据。只在自有隔离运行内按原测试开准入，生产路由无变更；不把此专项扩大成真实供应商／其它transport、跨介质非空恢复、跨主机、multipart或全存储同时最小权限。

§590 原`store_uploaded_file`复用固定boto3／s3transfer的multipart与失败取消。部署的父IAM策略及STS session policy除了目标对象Get／Put／Delete外，还需在相同允许对象路径授`s3:AbortMultipartUpload`，否则原SDK清理403会留下未完成上传；不能因原上传异常已向调用方报告就当取消成功。由维护身份预建桶，运行不因该权限获得建桶／桶管理权；本专项运行策略未授ListBucketMultipartUploads，残留只由fixture管理端核验。实际生产IAM需要由部署方按同样路径配置，本测试不会修改既存身份。

`RUN_LIVE_RUSTFS_TESTS=1 python -u -m pytest tests/test_rustfs_multipart_runtime.py -q -rs --tb=short`须实际上传8MiB以上文件，记录Create／两个Part／Complete及ETag和原bytes／SHA；故障在原SDK第二Part参数构建前注入，只对故障边界受控，Create及Abort均真实服务。要求原SDK Abort204、未完成上传0、完整对象不存在、失败本地文件SHA保持；外前缀Abort403且其原上传不变。fixture仅兜底取消本轮自有UUID桶残留并记录数，不能将兜底取消计作SDK成功。扩大原scoped／四桶完整CLI、artifact／object backup及进程消费；非自然网络断连、非进程强杀或跨主机生命周期证明。

§591 `tests/test_rustfs_installed_manifest.py`复用原strict retention独立制品恢复链，原Harness提供同一runtime_factory资源注入，默认原transport／装配不变。须显式RUN_OFFLINE_RELEASE_INSTALL／RUN_LIVE_EXECUTION_CLI_TESTS／RUN_LIVE_RUSTFS_TESTS／RUN_LIVE_MYSQL_BACKUP_TESTS，使用原固定wheelhouse及已运行容器内PG／MySQL工具；不启动服务或连接真实供应商。初始预算配置见下，原租约／物理超时和native messages断言保持。

批准／拒绝均经真实待审批停写点，恢复精确归档src、PG／MySQL非空数据、Redis声明键和原对象包，strict quiescence／完整retention、十五进程独立consumer来源、全行SHA、Redis DUMP／绝对过期／PEL、原URI与对象字节、源PG／MySQL消费后保持、目标无连接清理、原审批及终态重放为必需出口。S3只使用自有四桶路径受限STS；恢复后额外核所有ledger对象大小／SHA、foreign写403与证据无临时凭据。保留实际失败／skip／超时，不以历史manifest或§589绿色替代本次结果；PG／MySQL仍维护账号，不代表全存储最小权限、全局停写或跨主机恢复。

§591首验后Harness改用同一runtime_factory资源边界，ledger对象核验在原fixture删除owned对象前完成，退出后再核全部原URI404。原main／manifest helper增加首次准入的submission_deadline_seconds参数，默认仍300；本专项正向恢复用现有正式CLI的900秒初始窗口，并核原binding创建到持久policy截止恰900秒，恢复不修改或归零截止。首300秒拒绝样本跨截止失败继续保留，原claim／begin在before／last_write跨原deadline的四参数整事务拒绝回归必跑；不能把新初始配置的正例当原截止样本已修复。租约／物理超时和所有原native messages断言保持。

§592 `require_installed_release`须在目录下钻前排除原策略已忽略的隐藏路径、__pycache__和顶层src/data；文件选择和目录剪枝复用同一_source_path，不另加部署例外或核验缓存。所有公开源码／metadata库存、逐文件原字节、symlink／外部路径限制、实际依赖／formats／tools probe保持。`test_framework_release_archive.py::test_installed_verification_does_not_enter_excluded_runtime_directories`用真实归档恢复、四类私有目录和原os.scandir观察证明不会进入，原件SHA不变；增加公开extra.py后仍须明确拒绝。完整release archive／binding／deployment消费者与源码清单一致性必跑，不用时间阈值制造绿色。该遍历修正本身不代表§591原main的50秒readiness失败已消失，须精确制品实测，不延长readiness窗口。

§594 原数据库清单在同一只读REPEATABLE READ快照投影模型调用的(binding_id,attempt_id)、owner_task_id、phase及created／started／settled时刻。新普通捕获写inventory v3，同原生pg_dump导出snapshot配对写v4；必须显式model_call_activity_captured和references，缺表也保留False与空列表。旧v1/2保持原字节、不补造已观察事实；新字段禁止塞回旧版本。manifest对v2和v4均校验PG snapshot身份。部署先更新维护inventory／manifest／restore读者再运行新writer，旧工具会拒绝新清单，不直接用其恢复；这不是runtime Task／checkpoint协议升级。

retention读取新清单返回report v2，列出所有ready／invoking／unknown原复合调用身份及安全阶段，completed不列待保留；不同binding下同attempt_id不得合并。显式未观察模型表时incomplete／model_call_activity_unavailable；旧清单仍report v1，未携带新观察事实。报告complete仅表示当前保留清单覆盖完整，不是Worker可停止或未知请求可重发的证明。清点不会调用供应商、变更ledger或消费任何未知效果。

必跑原`test_framework_database_backup_inventory.py`三phase／复合身份／独立CLI／只读与隐私，`test_framework_database_manifest.py`retention与旧新版本／snapshot负例；扩大native PG配对、真实四介质database manifest、原restore／CLI／deployment和pending approval消费。真实模型状态由原ledger.prepare／start／mark_unknown产生，供应商不调用；不得把受控状态准备当远端请求实际已发送。phase/owner_task事实不含Prompt／wire正文、Token、observer capability或lease凭据。新日志只用原formatter允许的计数与schema字段。旧Worker排空仍须结合原任务／审批／资源／Memory／未知工具及实际进程证据，不能凭本清单归零或删除历史记录宣布完成。

§595 `tests/test_framework_worker_retirement.py`用原两套原锁独立安装和双精确制品，复用原installed_approval七进程完整链：新制品必须在claim前拒绝旧绑定、原PG／Redis／模型次数不变，原制品在关闭后续子进程新准入的配置下完成原审批、native messages／性能Runner／历史和终态重放。待审批时额外以同一只读inventory核旧release归属和queued审批；完成后必须原Task status completed、模型phase全部completed、审批approved、原journal state=delivered且applied_at非空。直接读取原receipt、interrupt与native pending writes，核决策已消费及application中原生结果／ToolJob／output的完整证明，并有原正式passed，而历史Task result_status=waiting_approval保留。展示phase=applied不能当作journal state；最终清单／PG原件在断言前落盘，失败同样保留。

只有原自有旧API／Worker的真实Popen已退出，才在同一端口启动当前制品关闭新准入／两policy为空的待命API和原v2空队列Worker。要求新API读取原完整终态、全部原PG行和Redis stream／PEL不变、各进程源码／依赖来源和关闭状态明确；首次冻结900秒，原helper默认300不变，恢复不续期。该测试不删除旧制品／历史记录，不证明生产全局退役、未知远端效果已结清、所有模式／跨主机或未来迟到旧投递已有兼容消费者；这些必须继续独立验收。

原main helper在完整重放断言后会清理自己的`:sdk-main-v2` stream；待命阶段须先验证该自有清理已发生，再由原RedisTaskQueue.connect建立显式空组并冻结该阶段stream／PEL基线，不能对已删除的group调用XPENDING或冒称其跨阶段一直存在。待命基线核验结束后只清本fixture该唯一stream，全部PG原件前后落盘比较；不触及共享队列。

§1207 加强迟到投递的日志核验。新制品必须对原任务仅记录一次延后，不能确认。
兼容制品必须对同一任务仅确认一次，且同一条结构化事件的 `automatic_replay` 为假。
此断言与真实 PEL、原投递和数据库逐行比较一起使用。两套进程退出后，再按 §1203
的归属与结清规则回收本次测试的 Session 事件及计数器，保留原制品和全部验收文件。

§596接续同一演练，在上述原进程退出及新制品待命全部通过后，从原PG outbox读取完全相同的终态case_approval投递，发布到该fixture显式新建的自有组。当前制品必须按原release不符defer，单条stream原件／PEL及全部PG原件保持；等待Redis实际idle达到原fixture既有值后，仅由原兼容制品的真实v2 CLI reclaim并ACK。必须保留原stream项、PEL归零、无dead letter，全部PG（含checkpoint／receipt／Attempt／ledger）逐行保持；两新增CLI来源与关闭新准入配置核验。模型HTTP服务已随原完整helper关闭，此后只验证原终态阅读／ACK，不授予再次发送能力，不证明真实远端效果取消或自动兼容路由。不得删除旧制品或以空队列证明其未来不再需要。

扩大消费方`test_ai_stream_worker_capabilities.py`时，除原五live门外，必须显式`RUN_LIVE_PLAN_RUN_CREATION=1`；该文件从原controlled_case导入的live标记依赖此门。缺门而skip的八项不能计绿，须保留首记录后，在新证据目录补跑整个能力消费文件；不重跑已通过的其它四文件来掩盖省略。

§597后维护inventory writer写v5（普通只读观察）／v6（同一PG exported snapshot配对），显式approval_application_captured和每份审批的journal_application_captured／原journal_applied_at；缺审批／interrupt／decision表时False，不能推定已应用。只有同快照读取原decision.applied_at，无decision／proof正文、权限凭据或第二应用投影。日志沿原计数／schema白名单。v1–v4原文件仍可读且序列化不添加新字段，也禁止给旧version塞新应用事实；manifest对2／4／6均比较PG snapshot。新writer运行前须先更新维护读者，旧工具会拒绝5／6；runtime Task／checkpoint／审批wire无变化，数据库无迁移。

新清单的retention report v3保留pending／queued／sending及已决定但未观察应用的绑定审批；delivered且applied_at为空仍须保留，已观察真实applied_at才从本审批待保留列表退出。缺应用覆盖须incomplete／approval_application_unavailable；历史report v1／v2维持其版本内容，不能当作已观察应用或可退役证明。批准／拒绝的真实PG／官方图测试必须先有delivered无application的原receipt，再经原settle产生应用时刻，前后清点与PG不变、快照不回写；扩大manifest版本／CLI／原PG dump配对／四介质恢复及独立制品旧绑定演练。报告complete仍仅是清点覆盖，不是应用proof核验、全局退役或删除资产许可。

§598 `test_framework_installed_application_inventory.py`复用原installed_manifest retention完整批准链，两套全新原锁环境／精确已提交维护制品。通过原ReleaseProcesses在恢复源码目录执行v5普通观察、v6同snapshot PG archive＋closure捕获；strict-retention-audit／deployment／restore继续同一独立consumer，report必须v3、pending审批必须保留。恢复原审批完成后同一独立维护CLI再次观察真实应用时刻，与原PG receipt相同；原native messages／模型次数／原件全行与对象字节恢复断言保留。新增三进程应使原十五份来源证明精确增至十八，不替换默认测试的父进程捕获路径；原helper默认行为保持。除原五live门还须RUN_OFFLINE_RELEASE_INSTALL、原wheelhouse及RUN_LIVE_MYSQL_BACKUP_TESTS和已授权native clients，缺任一必需项不能计绿。

§600 `test_restricted_installed_sdk.py`复用原preinitialized_full_runtime授权／三空入口／撤权与原scoped_storage，不复制角色SQL；可选runtime_exercise在两数据库受限身份仍有效时运行原完整独立SDK批准链。PG39组件预初始化、禁止运行DDL／checkpoint删除与truncate，MySQL三表DML／sponsor和email只读、无全局额外权，S3限framework-models和本UUID Session/Turn性能工件；模型／目标仅loopback。原正式passed／四native messages／六本地HTTP／五ledger、六业务进程来源与所有对象SHA必验，PG物理关系OID／列结构及checkpoint迁移不变、MySQL五表物理身份／结构与非model原行不变。凭据不入证据，自有账号／桶／policy必须清理。Redis仍原fixture身份，此子步不声称Redis ACL、跨主机、生产灰度或所有模式同时最小权限完成；其余出口继续必需。

§600组合首红显示39组件不含延迟初始化的PerfMetricsStore，空队列不会触发它的首次历史保存。新增显式`performance_metrics`组件沿原initialize_postgres_component只读核原15列与即时run_id冲突键；缺省`[]`仍原CREATE／ALTER／INDEX维护流程，bool失败与原日志契约保持。必须先由原PerfMetricsStore.initialize完成维护，再给运行账号原DML权限并选择该组件；不能给运行账号表所有权／DDL来获取绿色。原HTTP baseline与SDK历史、source_kind／source_json、跨项目隔离和重复索引／回执丢失均需回归。新真实LOGIN专项核原表OID／结构／全行、等价即时唯一键、缺表／project/source列／缺键／deferrable拒绝，不修改恢复、结果或指标语义。完整权限profile随后须扩大至40组件并由确切提交制品实际复验；该新配置不能反向称旧39组件制品已支持。

根因修复提交后，原preinitialized_full_runtime的当前profile为40组件，维护身份在grant之前从精确归档源码／指定Python运行原PerfMetricsStore.initialize并完整保留stdout／stderr；不放入生产lifespan或扩大运行grant。三默认空入口仍须原物理关系／全行保持，非空组合须重建独立制品再全程验收历史saved回执和所有原断言；首39组件失败记录保留。六业务来源除prefix／源码／distribution还须核原API导入阶段或CLI正常返回阶段。

非空SDK链原样执行一次模型upsert，MySQL SHOW CREATE携带的AUTO_INCREMENT表选项须与真实计数同步推进一次；只允许这一处准确字节替换，其余完整DDL（含id的AUTO_INCREMENT属性）、TABLE_ID／SPACE不变，非model四表连计数与全行SHA完整相等。MySQL原始before/after必须在其比较断言前持久化；不是通用忽略自增计数或忽略整个DDL。`test_mysql_runtime_originals.py`用真实DML身份复现该计数变化，并验证真实列／索引／属性漂移仍拒绝。默认三空入口仍使用完整事实相等，不放宽。

组合证据中的PG列映射必须在database_facts唯一投影处转为普通dict，保留布尔／OID数值类型；禁止default=str将结构变成字符串。`test_preinitialized_runtime_observations.py`使用真实PG验证完整事实JSON往返及物理原件不变，观察层通过后再运行昂贵的独立制品全链。

§600组合专项当前仍为本地未提交、未通过草稿。原SDK链显式PUT项目case-plans/policy，原CasePlanningService.save_policy会在application_config新增该项目的test_case.planning_policy；“非模型四表全部行不变”不能直接作为这条非空业务的最终判据。后续必须按(scope_key,config_key)保留已有行的完整安全指纹，并核唯一预期项目策略及冻结payload／revision；不得跳过application_config整表，也不能仅凭整表hash变化断言只有合法新增。目前仅模型一次计数、PG类型／物理观察和原默认入口等17项已验证，独立组合与全部对象／后续消费出口仍待验。

§601配置观察在唯一mysql_relation_facts追加按scope_key／config_key排序的scoped_rows，含revision、精确payload编码SHA、updated_at及覆盖所有原列的row_sha256，不持久化配置正文。显式application_table／application_insert只允许准确一个新身份：已有每行指纹不变，完整DDL／物理身份／计数保持，新payload SHA／revision与原输入经CasePlanningPolicy序列化的冻结描述相等；缺新增、改删原行、错误scope、额外key、错误payload或revision必须拒绝。默认未指定新增时仍整表完整事实相等。真实DML专项与原HTTP路由／真实PG项目检查是分段验收，HTTP使用ASGI与未调用的模型替身，不冒称独立进程或SDK／Runner；另需RUN_LIVE_CASE_PLANNING_TESTS门，整链独立验收仍须原全部门及两个原锁安装。

§602独立组合把明确原请求的CasePlanningPolicy序列化值与原Run冻结config_snapshot核对，再使用§601逐行契约核项目scope、test_case.planning_policy、revision1与准确payload SHA。原配置行及email／channel／sponsor全行不变，模型只推进原一次upsert计数；全部物理身份／完整DDL保持。最终证据用existing_non_model_mysql_rows_preserved及application_policy_delta_checked表达已有原行保留与有据新增，不再把整表行摘要相等当该非空业务的事实。原PG／messages／Runner／历史／六来源／全部对象SHA／凭据不落证据与清理出口仍完整执行，只有最终整项通过才计组合已验。

§603 `redis_runtime_acl.py`以现有显式loopback测试Redis创建UUID临时用户，固定redis-py8.1.0 API／实际Redis8.8.0，5连接命令＋37应用命令显式白名单，不用宽命令类别或root fallback。`test_redis_scoped_runtime.py`在UUID键模式下调用原队列／Lua转移及归属／reclaim／quarantine／retention、资源lease／fence、热记忆原子compaction与turn、压缩导出；真实越界键／Lua与管理读取／KEYS拒绝。危险管理命令只用admin ACL DRYRUN核精确拒绝字符串，绝不实际执行。删除自有用户后新连接认证失败，原管理账号ACL相等，密码／带凭据URL不持久化；finally仅清自有UUID键。此5项不是完整主进程／独立制品或全部存储同时受限证明；生产lease共享qa前缀及扫描接口仍需独立查证，不能把DB编号或共享资源命名空间当租户隔离。

§604原受限SDK组合增加可选runtime_context，默认isolated_runtime。`test_all_stores_restricted_sdk.py`先原三个prepared入口，再以同一完整原SDK组合／两套原锁独立环境验证Redis非admin身份；业务settings URL与原业务queue同时替换，六独立子进程仍原ReleaseProcesses显式env。运行ACL只有§603原42命令、唯一运行stream及部署共享resource／session／turn必要键，不含任意key／SCAN／KEYS或管理。原helper只声明自身不核Redis，外层WHOAMI／越界拒绝／账号撤销／无凭据持久化分别给证据；维护URL仅在关闭所有运行进程后用于原fixture精确清理。声明同部署四存储运行／维护分离，不能扩称租户、Redis逻辑库、全部模式、扫描管理界面或跨主机隔离。

§604首完整业务1绿仍发现原collector共用runtime URL产生14次权限失败，不能视为观测接入通过。`DATABASE__REDIS_METRICS_URL`可选配置为同一Redis服务的独立只读观测账号，未配置保持原运行URL；显式配置后不可失败回退，原collector仍逐源报错并继续可读stream指标。观察权限为INFO、SLOWLOG LEN/GET和XLEN／XPENDING／XINFO GROUPS，既有采集器不需写键、配置或管理命令；SLOWLOG包含命令参数，应仅供受控观察身份，不输出正文。`test_redis_metrics_identity.py`真实两账号证明运行INFO／SLOWLOG被拒而原memory／slowlog／stream指标完整、观察SET被拒；显式缺权限观察账号即使runtime为admin仍保留两明确错误不回退、其它stream指标正常。配置repr隐藏URL，nested env及原JSON child_environment传递保持；独立全链须使用确切修复制品重验并核无collector权限失败。

§604最终独立全链以精确修复制品、两套本次原锁环境和两个不同Redis账号执行：runtime原42命令，observer只读11命令；原metrics_probe在completed／replayed读取实际API /metrics，必须有Redis memory／slowlog／stream指标且collector错误计数为0，最终原API日志无metrics_collect_failed。观察账号和运行账号分别撤销、新认证拒绝，原admin ACL保持；原完整SDK／审批／native messages／Runner／历史／终态重放、15条原配置与准确新策略、21对象原件／六进程来源仍必验。默认runtime_context与metrics_probe=None消费方亦须独立回归；不执行旧SLOWLOG RESET用例，不扩大为租户／跨主机或所有模式通过。

§605资源占用读者不能要求运行账号SCAN。list_active使用原lease:metadata的成员键候选，原GET实际payload／PTTL仍决定活动内容，项目过滤／排序／public白名单不变，读取不reap／修索引／释放配额。只用到期registry会漏最早336471aef／714f57aaf reaper曾移除成员的活owner，因此须验证metadata为旧quota数组及当前格式均能读原存活key，旧score不误杀、缺key不误报、原件DUMP字节保持。`test_resource_occupancy_acl.py`真实受限身份核原ASGI GET active／pending、敏感token/key不出响应及metadata错误503；不扩大ACL、不加admin／SCAN fallback。原受控dispatch／审批／部分恢复和Redis-only资源生命周期消费者须回归，独立main/API部署另外验收；无metadata的任意裸写键不属于正式writer原件完整性证明范围。

§606在同一四存储独立SDK验收的completed／replayed原metrics_probe增加资源API观察，不替换原业务。`resource_occupancy_acceptance.py`用同一runtime账号产生UUID逻辑agent引用，实际主API核项目过滤、active／cleanup_pending／final计数、TTL和敏感字段投影；读取前后精确原lease／metadata／项目quota字段及自有stream／PEL摘要不变。仅自有引用沿原retire→owned delivery→complete_cleanup→ACK收尾，删自有probe stream，不scan共享prefix、不创建或销毁真实外部资源。新probe先在UUID namespace／原ASGI真实ACL验证，再用精确修复制品和两套本次原锁环境证明独立main可读；原指标零采集错、完整native messages／正式结果／历史／21对象／六来源和撤权门保持。不得把逻辑fixture收尾称为真实浏览器／Docker清理或生产全局排空。

§607–608将原PG40／MySQL五表运行身份提取为单一preinitialized_runtime_identity，默认三empty入口仍复用原grant／revoke及原件不变断言。严格manifest恢复可选restored_runtime_factory只包恢复后的业务API／Worker，维护CLI继续维护权限；运行身份退出顺序必须先停自有进程并关闭pool，再撤权，最后由原manifest清理无连接UUID目标。test_all_stores_restricted_manifest要求两套本次原锁安装、严格retention原审批恢复及四个恢复后进程的实际用户名／40＋5 readiness／禁止checkpoint setup，Redis42运行＋11只读observer及scoped S3不扩大；原native messages／正式结果／历史／全部对象bytes／PEL／源库保持和终态重放断言不可删。source producer仍原维护fixture范围；分段契约绿色不可替代最终组合绿色。禁止执行共享SLOWLOG RESET用例。

§609在原同一all-stores恢复函数增加decision，原默认批准入口保持，拒绝入口仅转发denied以复用全部维护／恢复／身份／原件断言。两节点须同一新模块fixture的本次原锁双环境串行实跑；批准6请求／5 completed ledger／passed并保存历史，拒绝准确3请求／2 completed ledger／blocked、job denied、无sdk_load阶段及无性能历史入口，两者都比较四native messages并验证终态重放、15来源／4受限进程、源库不变与撤权。pytest参数化参数不可兼有默认值；收集失败按error保留，不能计未执行节点通过。不得把拒绝正确阻断称为真实SDK负载执行通过。

§610复用test_code_review_execution_cli原固定文件／隐藏路径隔离、两SDK调用与完整终态重放，不复制恢复链；可选runtime_factory／maintenance_settings／object_bucket／worker_stream／stream_observer_url默认为原行为。维护SQL门与精确阻塞backend终止继续维护身份，运行ACL不得为测试XINFO STREAM或DDL扩权；测试最终stream只读观察用显式维护URL。test_restricted_code_review_cli要求原双独立安装／精确制品、维护与运行进程皆对应consumer环境、同PG40／MySQL5＋Redis42／observer11＋scoped S3，complete及asset_gap原生消息恢复均必跑。强杀后原ledger／资产／snapshot事件不变，原文件SHA与隐藏文件bytes保持，恢复／重放不能进入模型入口；默认原消费者另回归。此为合成模型集成，不能作为真实供应商问题质量基线。

§611受限代码审查矩阵必须覆盖原code_review_execution_cli的七窗口：complete／asset_gap／after_asset／after_snapshot／final_transaction／projected／snapshot_second_loss，覆盖声明用原pytest参数源逐项比较，不得以声明绿色代替真实运行。六恢复窗口都比较六native messages和原proof、两条completed模型账本不变、恢复进程模型入口0；projected只能settling，部分snapshot／事件逐行保持，第二次失租必须有两段连续恢复link、两个原Task摘要不变及late owner拒写。独立来源严格3／5／7进程，权限沿原PG40／MySQL5／Redis42＋observer11／scoped S3，不为观察扩权。七窗口须本次新原锁双环境串行实跑，不用前两窗口历史绿色拼接；仍非真实供应商审查质量或流式取消／后续输入的验收。

§612原code_review_stream_cli只允许可选runtime_factory／object_bucket／worker_stream／stream_observer_url接缝，默认行为原样；test_restricted_code_review_stream_cli复用原complete／interrupt／queued_followup／interrupting_followup四场景，不复制SSE或恢复逻辑。双独立原锁安装与实际consumer来源、同PG40／MySQL5＋Redis42／observer11＋scoped S3必验。prefix须在suffix未释放和图未完成时持久化／SSE可见；取消须真实SDK连接EOF、suffix未释放、completed／invoking账本和原interrupted owner保持、重投不增调用；follow-up须不同绑定／Turn、当前输入一次、旧Task完整行／ledger不变和新旧两投递幂等。XINFO STREAM观察只用显式维护URL，不扩大runtime ACL。原默认四场景另验；loopback EOF和单次延迟不代表真实供应商取消保证或SLA。

§613的queued recovery／新Turn验收复用原code_review_recovery_followup_cli，不能以§612进行中SSE取消代替。原helper只增加可选运行／维护资源边界，SQL门和backend终止维护权限、XINFO STREAM显式维护观察，runtime ACL不扩大。新受限独立组合必须实际完成旧回合snapshot事件前强杀→recovery queued attempt0→interrupt_if_busy新输入→旧recovery cancelled且无Attempt→新Turn完成→三条原投递重放；旧stage／snapshot／ledger须与admission原件逐项相等、三Task完整行不变、新Turn当前user一次且无旧tool／唯一完成事件。8业务ENTRY对应PG40／MySQL5／Redis42＋observer11／S3 scope，4次模型调用／16对象bytes及撤权；默认旧链另跑。仍非真实供应商质量／跨主机／自然失租首因验收。

§637 smoke 结果资产按已保存 URI 读取，不能从 plan_id 拼接固定文件名。同一已审批 plan/version 重新执行，旧 run 的结果 JSON、报告、evidence manifest 和候选清单均须保留原 URI 与原字节；新 run 的四 URI 与旧 run 不相交。`test_live_smoke_run_assets.py` 在真实隔离 PG／受限 RustFS 中通过原 runtime 实际执行 loopback HTTP 500→200，并在服务对象重建后比较原失败目录全行和四份原件；`test_smoke_execution_worker_cli.py` 继续验证原正式 API／Worker／outbox、服务重启、失败创建新回归运行与固定版本身份，比较原 Result 全字段、JSON/manifest 的 run_id 与 case_results、报告全文及旧对象字节。测试使用自有 UUID 桶和既有 scoped_storage 生命周期撤权／清理，不在共享桶中遗留新资产。旧历史 URI 不重写，schema／依赖／生产路由不变；该门不替代受控图接入、供应商质量或强杀恢复验收。

§638 smoke 中“已选择”与“允许执行”分别核验：`execution_eligible=false` 的已选项仍须出现在 case_results／selected_case_count／blocked_cases 中，不能因 `requires_approval=false` 而发起请求。`test_smoke_plan_execution_boundary.py` 的 loopback 正常／不合资格两节点用实际 HTTP 次数证明前者 API/UI 各执行一次、后者只执行合资格 API；不合资格 UI 保留 blocked 且全 run 为 partial。规则复用唯一 `_execute_case` 的既有准入／结果分支；不能过滤阻塞项制造 ready，也不能用截图或模型文字替代执行证据。

§639 `test_smoke_controlled_case.py` 使用正式评审启用版本／冻结套件／真实RunItem、原装配与双所有权、官方图和SDK、原审批／Smoke Runner／Assessment／结算，不用legacy Worker绿色替代。四协议各批准200／批准500／拒绝，原生四messages与最终state全量比较、工具调用配对；两模型调用／20实际Token，八模型证据对象长度和SHA核验。批准一次真实目标请求并读回四资产，拒绝零请求且job denied；HTTP500实际值不可被模型passed覆盖，按当前原Assessment精确要求blocked／not_run。两次ACK后原ledger／job／正式Run完全不变。模型回执只使用实际tool-result传输中的output_reference，拒绝文本不得伪造该引用。UUID五catalog表和受限STS自有桶必须清理撤权。正向矩阵不替代冻结计划漂移负例、独立Worker／强杀／跨主机／供应商质量或E4。

§640 正式受控Smoke的固定用例JSON在content_json.smoke_plan保存完整native计划，CasePlan准备项按原case_operation._verification_source从instructions.smoke_plan读取，不能新增case阶段白名单误拒before／after。原CaseActionBinding／claimed context与catalog有效内容必须一致；原选择规则计算后、审批冻结和目标请求前比较，不能只核对模型参数与catalog互相一致。除status／updated_at／rustfs_uris外全部字段严格保持，含ID／版本／项目／步骤／断言／勾选。`test_smoke_frozen_plan.py` 必跑同ID目标漂移、另plan_id、选择漂移、无绑定和绑定摘要漂移的零请求／known-failed未执行事实，以及启用新版本后仍执行旧claimed版本、真实CasePlan的合法before／after准备项三个正向窗口。`test_smoke_controlled_case.py` 四协议的批准漂移窗口复用原同一正式审批／Runner／结算链，要求零目标请求、job failed／正式blocked、四native messages完整比较、两模型调用及重复ACK不增调用；原12窗口保留。错误明示fixed_smoke_plan_mismatch，Registry说明同步。该门补齐§639固定来源负例，不据此替代多准备项的完整图结算、独立Worker强杀／跨主机／真实供应商或E4。

§641 `test_smoke_controlled_worker_cli.py` 必须走真实生产API／事务outbox／独立Run CLI／初始及审批v2 CLI，固定版本与原claimed内容一致，初始queued attempt0、等待审批目标零请求。Chat独立矩阵覆盖批准200、批准500、拒绝；前者passed，其余按原Assessment精确blocked，拒绝ToolJob denied且started_at为空。独立原生只读reader不得解析模型或取得执行权，四native messages必须与结果资产state／snapshot原件全量一致。每窗口规划1＋图2请求／8模型对象；批准真实目标1次／四Smoke对象，拒绝目标0次。原两投递分别重入新CLI后15张指定业务表完整行摘要／API Run／所有原对象bytes保持、调用次数不增，队列PEL及dead-letter排空。自有PG数据库／MySQL表／Redis stream及受限IAM／STS四桶必须清理；原_smoke_runtime默认授权不扩大，模型前缀仅显式用于新样本。此为当前环境Chat跨进程证据，不等于独立四协议／双安装／强杀／跨主机或供应商质量。

§642 同一Smoke生产CLI函数可选settlement_rollback，默认三窗口保持；原SQL门位于test_run.case_settled前，必须在真实审批Worker模型／Runner及Assessment已保存、正式Result空时捕获checkpoint12／asset／快照／ToolJob及artifact／模型账本／原生四表，再实际强杀并精确清理本次阻塞backend。过期后原CLI只生成case_settle queued attempt0，原producer保持recovery_required／attempt1／execution_owner_expired；新结算CLI只结算原Assessment，最终checkpoint12保留、producer Task／Attempt／owner全行摘要及全部oracle严格不变。初始／失租审批／结算三投递分别新CLI重投，原业务15表、原模型和Smoke对象bytes、3模型请求／1目标请求保持；四native messages与原资产完整比较。角色须实见7个不同PID，临时IAM/STS及四桶撤权清理。该窗口只证明Chat批准200在Assessment后正式结算前强杀，不替代未知效果、资产前强杀、独立四协议或跨主机部署验收。

§643 受控Smoke新回归必须实际运行同一native plan的HTTP500→200，正式/regression入口创建新agent Run和新CasePlan，Run／Item／Attempt／Task／Result／Binding／Session／Turn身份不同、case_version_id相同、regression_source_result_id正确。原单代执行／审批／只读native／对象／ACK验证函数两代复用，不复制恢复或调度；每代四messages全量比较／两completed模型账本／8模型＋4Smoke原件。两代累计规划1次＋图4次、目标2次；旧正式blocked及领域failed/500不能被新passed替换。原完整Run GET、15业务表原行全字段摘要、原thread四native表及原12对象bytes必须保持，新旧对象URI不相交；每代独立命名进程日志和结果JSON，两个Session事件键均清理。默认target状态和原四CLI窗口、四协议同进程矩阵另回归；Chat独立回归不替代独立四协议／版本override重规划／未知效果／跨主机／供应商质量或E4。

§646 正式兼容性用例在 `content_json.compatibility_plan` 冻结完整原生矩阵，owned before/after 准备项沿同一 `_verification_source` 从 `instructions` 读取；同层 `selected_case_ids`／`selected_environment_ids` 冻结执行子集，省略仍表示原全选语义。原 `CaseActionBinding` 的上下文摘要、项目／Run／Item／CasePlan及owned phase必须匹配，实际矩阵全部字段和有效选择在入队前一致；工具审批或 approved_plan 别名不授权替换已领取版本。`test_compatibility_frozen_plan.py` 使用真实评审／启用版本、冻结套件与原子领取的RunItem，要求目标／plan ID／版本／browser／assertion／选择漂移、扩大为全选、缺绑定／摘要漂移均零队列写且明确 `fixed_compatibility_plan_mismatch` 与 input_validation 未执行事实；新版本启用后旧版本、before/after及省略／反序／字符串／重复选择等合法语义必须保持。正例仅生成本地Runner JSON任务并实际重建读回，排队不算领域执行或正式通过；交互计划持久批准、异步报告的正式身份／裁决、在线Runner和完整图/独立Worker仍是单独验收出口。

§647 `test_compatibility_controlled_case.py` 四协议分别运行合法批准入队、批准参数漂移和拒绝，使用原正式CasePlan/RunItem、真实AgentRegistry/ToolRegistry/ToolRuntime handler、官方SDK/LangGraph、逐项审批及原Assessment/settlement。审批前队列必须空；合法批准只生成原冻结环境/用例子集的queued task，漂移/拒绝均零写。模型即使声称passed，零checks的无断言回执须正式blocked/not_run；该条件不证明所有伪造或漏选的check均被自动拒绝。每窗口两模型调用/20实际token、8份对象长度/SHA、四native messages全量比较和工具配对必须保持；原两次ACK后Run/Job/ledger/队列值及JSON原字节不变。使用UUID受限STS自有桶并撤权清理。此为同进程官方图/SDK及真实存储的审批入队证据，不是独立Worker或最终异步Runner矩阵裁决；已存在Runner report HTTP查询尚未接回正式AgentCase。

§648 `test_compatibility_dispatch_identity.py` 使用原临时 JSON 与服务重建，验证派发的同身份不同定义、跨派发 task_id 碰撞、批内重复全部在整批写入前拒绝，内存及文件原字节不变。合法原定义在 queued／completed／recovery_required 均只读复用，重放顺序不重排执行；原报告新增的 executor 观察不能误拒合法重放。输入及两类返回值的嵌套修改不得污染内存，task metadata 不得覆盖 plan_version，规范化须区分 True/1 与 7.0/7；原 dispatcher 四项来源 metadata 被省略亦不可通过。原生命周期测试须使用同 task ID／完整 mode_calls 重放，不把不同定义称为幂等。此门证明原队列身份契约，不证明任意历史 metadata 不可改、报告来自正式 RunItem、真实 Runner 效果或最终断言；正式异步消费仍需独立验收。

§649 同一身份专项增加正式 ASGI report 的 native／缺省旧来源 × fenced／legacy 四窗口：Runner report 不得覆盖或补造五项原生派发来源，普通观察仍保存；服务重建、原 dispatch 重放、完整请求回执的重复报告和不同报告拒绝必须保持。旧来源覆盖即使回执匹配也只能 drifted，True/1、7.0/7及非有限值不能误判一致。服务提交／journal 共用来源与观察的合并规则，生产日志格式器须输出安全原因／数量且不输出来源正文。四协议原生审批、原模式结果恢复、持久化和日志消费者同批回归；ASGI报告是受控协议证据，不是在线Runner／正式异步用例裁决。

§650 原12个兼容性原生审批窗口加入同名伪造参数；四个合法入队窗口必须在JSON任务、原ToolJob的dispatch_plan／runner_queue输出中保存同一case_action_origin，准确指向原ToolJob／call／tool及完整CaseActionBinding，并实际重建服务读回。批准漂移／拒绝仍零入队、四messages全量比较和重复ACK原件保持。身份专项还须拒绝重放时省略原origin；报告四窗口不得替换或为旧任务注入origin，公开dispatch的参数／context_bundle不得伪造正式来源。缺origin不补造历史，引用不授予执行或正式通过权；本门没有验证最终异步结果、矩阵断言覆盖及差异裁决。

§651 原兼容四协议矩阵扩为16窗口，新增echo：真实queued任务/result空时，模型比较固定compatibility_plan.product.entrypoint与原工具回显plan.product.entrypoint，确定性检查应保持passed，不能据此把正式条目判passed。三个Assessment入口按既有服务端SLA机制加计原固定矩阵领域要求；当前原工具／报告无最终裁决，领域检查not_run/actual=null、Verification精确partial、正式条目blocked，零模型检查亦不能省掉该要求。新增14项E0专项覆盖case/before/after×三个入口、completed＋passed布尔、无引用／无工具、坏固定标准及结果读者／需求写入拒绝。原12窗口从零检查变成一条明确未验领域检查；不删除历史零检查结果。原messages、模型账本、两次ACK及撤权清理继续必验。新增方法不可被伪造为passed；此门不含正向矩阵裁决器或异步等待恢复，真实供应商语义评估保持单独未验收。

§652 `test_compatibility_dispatch_result.py` 必须通过原兼容runtime与真实JSON／ASGI报告检查queued、已过期assigned、completed、failed的原结果读取：原队列bytes／任务／派发Job不变，返回深拷贝、无执行权／领域裁决。不同Job／dispatch／Session／Turn／attempt／绑定、缺／增任务、计划／来源／case定义漂移均拒绝且不返回正文；公开HTTP不得构造正式来源。原治理handler必须持久化本次读观察，不能改原派发；逗号字符串与重复反序选择与初派发同语义。原四协议16窗口在8个合法入队窗口追加真实PG原Job读回边界检查，仍保留原messages／账本／ACK。该调用位于原生业务完成后的同上下文边界验证，不是模型第二轮查询／等待恢复的官方图证明；原Runner报告也不是实际目标或断言证明。

§653 `test_compatibility_query_controlled_case.py` 四协议×pending／reported／query_denied／drift，须由第二次实际模型请求读取原工具传输的job_id／dispatch_id，再发get_dispatch_result，沿原generation/repark和两次业务审批继续；不能在图外调用handler替代。reported使用原ASGI register/poll/report产生completed且passed=true的受控观察，仍不授予正式通过；query_denied保留官方拒绝正文且不执行查询，drift明确source_mismatch。三模型调用／30实际token／12模型对象、六条native messages全量相等和两组call配对、原RunItem／attempt及原派发Job保持必验；初始wait／generation repark／最终settlement三条投递各重复ACK两次，原Task／Run／Jobs／ledger／队列bytes不变。平台call_id从实际output_reference读取，不假设等于供应商native ID。原16个单审批窗口须随共享协议fixture回归；合成供应商与ASGI报告不代表在线Runner、独立Worker强杀、异步等待或矩阵断言裁决。

§654 原真实reported汇总的公共Verification误判必须先复现。`test_compatibility_dispatch_result.py` 增加completed／failed／cancelled的原ASGI报告三窗口，同时读取HTTP报告、原派发查询、正式领域检查与公共Verification：它们须共享原聚合器的未裁决投影，实际Runner计数完整保留为观察，不能变成领域断言计数或被passed／assertion_count参数伪造。legacy适配器的确定性handler＋自称passed的JSON工件只能blocked，UI真实checks分支仍passed且Job／工件关联保持。日志原因／数量与私有正文边界须核验。当前源码的四协议reported查询和echo原生窗口、公共确定性投影／资产缺口重建及保留Verification的正式finalizer必须回归；前端报告消费测试／类型检查另列。不得把任务失败计作领域断言失败，也不得据此声明正向矩阵裁决或旧历史自动修复。

§655 `test_compatibility_api_execution.py` 固定API输入须从原生ApiTaskDefinition复用静态字段，拒绝runtime响应／checkpoint和未声明字段，禁止把默认2xx或未执行steps当完整标准；文字要求与原生断言description按序完全映射。既有API模型schema／运行态及旧兼容plan序列化须与修改前源码独立比较。真实评审版本／claimed RunItem的URL、query、header、assertion、timeout漂移入队前拒绝，原版本／运行保持。每选定case×environment的原execute_task调用必须完整；混合／旧计划保留原调用语义。原ASGI模式桥走实际ToolRuntime和loopback HTTP 200／503，每次恰一请求、两原生断言、network观察／原Job／引用工件保持；只读available与重复POST均不增加请求。原API恢复、私有credential及Cookie持久化消费者另列实际结果；不得将服务端API观察升格为Runner浏览器／设备环境或最终矩阵裁决。

§656 `test_compatibility_api_observations.py` 原派发查询须从明确绑定模式工件和其引用的原native Job独立求值固定API断言，不能扫描迟到工件或直接信任Runner／原结果的passed和计数。真实200／503及真实503后受控篡改自称通过窗口须得到精确2／0、0／2计数；缺绑定／Job／网络证据保留not_run，原Session／Turn／call／tool／input／reference／位置／output／工件／实际HTTP来源／返回定义漂移须显式拒绝。终态任务及JSON服务重建可只读观察，原活跃交付恢复查询仍conflict，重复读取和返回值修改不改变原任务／Job／文件或新增HTTP。API行必须标scope、execution_authority=false和environment_verified=false，顶层与全部领域消费者仍not_assessed；共享工件校验需连同原模式恢复及四协议原生第二查询／审批代次回归，不将服务端API事实当浏览器／设备矩阵裁决。

§657 `test_compatibility_api_controlled_case.py` 四协议×200／503／真实503后伪造检查，须复用原query测试的唯一run_native_query审批／代次／Assessment／结算流程。原模式桥须使用同一生产ToolRuntime、ToolRegistry和真实PostgresToolJobStore，Job必须可经新store/service重读；第三次实际官方模型请求消费get_dispatch_result的独立API行，回执只引用原平台call_id及字符串路径索引。200的固定状态比较passed、正式条目blocked；503含伪造通过声明的固定比较failed、正式条目failed。两条服务端矩阵要求仍not_run，每窗口精确3条Verification检查，不能省略领域要求。审批前和派发后目标均零请求，桥后及三投递各两次ACK后均恰一请求；API Job／绑定工件、正式RunItem／attempt、六native messages及12模型对象完整保持。原16个query窗口随共享helper回归；同进程真实API／PG加官方合成SDK不等于独立Runner、浏览器环境或完整矩阵／E3/E4通过。

§658 `test_browser_environment_observation.py`／`test_browser_environment_live.py` 须验证本项目原Python浏览器command=environment仅读取既有作用域，缺会话不启动／导航；SDK类型／版本／viewport和主机OS不由页面JS、当前配置或输入同名字段提供。SDK缺Browser句柄时版本为null，execution_authority必须为真正JSON false，True／0／1均拒绝。真实普通与persistent Chromium须经原PG／Redis allocation核原ID／generation／namespace／host、读取前后allocation全行不变，并通过原ToolRuntime持久输出hash及唯一投影精确重建。关闭后原Windows native scope须closed／active_processes=0并有原清理回执；别的attempt和关闭后的probe不得新建会话。共享启动／取消／关闭／进程作用域／历史和结果重建消费者需回归。新字段只是环境观察，尚不证明固定UI用例的页面效果、完整矩阵或跨主机验收。

§659 `test_compatibility_browser_execution.py`／`test_native_browser_task.py` 固定 UI 输入须拒绝运行态字段，文字标准与全部原生断言按 API→browser 完整映射，旧 JSON 与混合调用保持。真实评审版本／claimed RunItem 的 URL、动作、断言和启动环境漂移须入队前拒绝，原版本及 running 条目不改；Registry `$defs` 引用可解析，无效 browser／viewport 不入队。真实 Chromium／PG／Redis＋loopback 页面须验证按钮成功及失败、fill 空格、wait／scroll 零值与 false／zero／null typed 值、同一页面／原会话／allocation／native 环境、并发隔离、原 Windows scope 关闭和 cleanup 回执、唯一原 Job 投影重建。原 ASGI 模式桥同一 event loop 执行，子 Job 和 lease 必须继承原正式身份，旧无 origin 或 Runner 自报字段不得补造身份／父动作权限；原绑定工件可查且重复执行409不增加请求。API 独立求值与原模式恢复／权限、浏览器生命周期及原生图消费者须回归；本门不等于浏览器独立矩阵裁决。

该步身份修复还须回放 §657 实际保存的旧 API Job／模式桥结果样本：已有正式 origin 但子 Job 的 Session 为空、Turn=dispatch_id；无 `compatibility_mode_scope` 的历史结果继续按旧规则通过，新 `original-case-root-v1` Job 精确核对原 Session、dispatch Turn 和 project／run／item／attempt。不得改写旧记录或因缺新标记而推定旧 Job 执行于新身份；新 Job 根身份漂移必须拒绝。原正式图必须继续精确包含两次直接工具调用和六条完整 native messages，领域子 Job 不得被当作第三次图内调用，不改原材料校验器来放宽清单。

§660 `test_compatibility_browser_observations.py` 真实 Chromium＋原 leased MCP／ToolRuntime／ASGI、原绑定工件和 native Job 必须独立重算三条断言，按钮故障后伪造 status／checks／计数仍失败；原 viewport／session／allocation 与逐项环境要求保持。缺绑定／Job／native 环境／allocation 为明确 not_run；根身份／Session／Turn／call／input／output／工件索引／执行引用与位置、定义／observation 数量、bool index、page／session／allocation 或观察授权漂移须拒绝正文。原 service JSON 重建、返回值修改和重复查询不得更改队列／Job／原件或新增请求。真实 PG Job 与非空工件需经新 store/service 只读重建，不能仅保留内存返回值；scope 与 cleanup 原件应读回。

`test_compatibility_browser_environment.py` 为纯要求比较的替身事实矩阵，须区别已匹配、确定不匹配与证据不足；真实链另验 Runner 自报 OS 与 native OS 冲突、latest 和设备要求不能冒充已核验。品牌 channel、缺版本／viewport、未定义组合 driver 不能误判通过或确定失败；此门不验品牌签名／设备真实性或完整矩阵。共享 API 读者、§657 实际旧样本、原模式权限／恢复、浏览器生命周期、正式四协议查询与前端类型需回归，结果逐组记录，不把之前的12窗口或单进程 PG 冒充当前完整正式UI／独立Worker验收。

原生环境 format／scope／acquisition 标记缺失亦须拒绝，不能借 DTO 默认值构造来源；至少用真实 native 调用后删除 acquisition 的失败样本先复现。原 Job 结果 SHA 和工件索引核验不等于媒体 bytes 全量完整性验收，应分别陈述证据范围。

§661 固定 browser `task.target_url`、API `task.full_url` 及兼容计划选中 case 的 native target 必须进入既有 `ExecutionSafetyPolicy` 候选；选中 typed case 后不能再扫描 legacy product.entrypoint，未选 case、assertion expected／javascript、notes 不是请求目标。loopback／私网和 metadata 地址继续按原 trusted_resource_scope／host 规则阻断，服务器授权范围内的自有页面保持可达；API／browser／legacy compatibility 三个入口及原 command 解析需回归。真实安全门测试至少核未授权零请求和授权页面请求，skip／环境不足单独记录。

§693 `test_controlled_case_sibling_cli.py` 使用真实生产 main、Run/v2 CLI、官方受控图、原治理/API Runner和隔离PG/MySQL/Redis/受限RustFS；模型及A/B两个独立GET目标为自有loopback。先通过服务端父会话授予明确目标范围，公开请求不能自授私网权限。同批A/B先批准B，B实际请求在途时HTTP受理A批准/拒绝；另一独立CLI必须真正消费A的原Stream ID而defer，PEL消费者对应A、A仍queued/attempt0，B原Task/native四表/模型账本不变、零新模型。释放B后保留A原决定与理由，后续CLI串行完成；两个结果分别正式passed/blocked、B各一次、拒绝A零请求。五messages全字段/顺序与原state/snapshot相等，捕获完整双租约的旧B saver两类写入均拒绝且全行原件不变；两completed模型调用/8对象原字节、三终态投递/完整PG原件保持。新场景固定HTTP 60秒、已有20秒执行/资源租约和2秒心跳不因失败调大，不改变共享时钟；这不是自然失租、强杀组合、独立四传输、真实供应商或E4验收。

同节原监控等待admission future的`TaskDeferred`必须保留原异常对象和defer语义，记录`agent_task_monitor_deferred`及安全身份字段，不能误报`agent_task_monitor_wait_failed`。非defer的RuntimeError仍按原操作记录ERROR，取消语义不变；生产竞争Worker必须实际满足上述日志分类且无ERROR/Traceback，不能删除stderr检查来获得通过。

§694 `redis_ack_fault_relay.py`只在测试loopback转发层阻断原CONTROL Lua、单key和精确stream/group/consumer的ACK；原ready/touch、其他consumer和其他Lua需真实穿透，回复原bytes保持，不能伪造ACK成功。以真实Redis长中文/CRLF原消息和PEL核验闸门后，`test_controlled_case_sibling_kill_cli.py`复用§693全部生产链，在B停车提交后、原ACK尚未上行时实际kill B；原B必须completed/attempt1、PEL仍属原B，独立CLI确认B仅ACK且全行原件不变，A仍原投递/决定；再完成A批准/拒绝以及原完整messages/对象/旧owner/终态重投断言。该窗口是已提交停车后丢失ACK，不代表native已完成但停车材料不足的空窗可自动继续，也不证明E4优雅排空。

§695 `controlled_case_settlement_admission_only` schema1与`controlled_case_repark_admission_only` schema2必须由显式版本读者区分，进度准入不能读成最终Assessment。schema2固定root wait/progress/模型账本/pending batch及原任务、owner、RunItem摘要；读者max1延迟schema2，未知格式延迟，已知身份/摘要漂移必须失败。格式可读不授予执行或停车权：当前未实现的reference2需在真实队列领取前延迟，原PEL/payload/retry0/原任务attempt0及全部原件保持、无dead-letter。保留真实progress_reply强杀后原恢复缺口红测；实际准入、Task后继、恢复停车回执、唯一投影及完整强杀链通过之前，不得宣称该缺口已修。

§696 对§695状态作增量核实：schema2 admission 与 `controlled_case_repark_reference_only` 已有当前读者，10个引用codec/capability正负例通过；旧 max-version=1 仍须在解码前拒绝 schema2，未知格式安全延迟，已知身份漂移明确失败。当前 Worker 能解析新引用后，真实恢复链仍因 `controlled_case_repark_writer_available=False` 延迟；必须保留原 delivery PEL/consumer、retry_count=0、零 dead-letter、后继 queued/attempt0、旧 B Task/Attempt/owner、RunItem、Run 与原 native/进度材料，不 claim、不执行图/模型/工具、不提交正式结果。两个真实 `progress_reply` producer 强杀场景的 admission 和 worker 拒领已通过，属于本地 PostgreSQL/Redis 与官方框架链、受控合成工具效果；不能当作停车 receipt、唯一投影或恢复完成。后续 writer 必须复用唯一原生 repark/Session 投影及 outbox 事务，写入可读回的恢复 receipt，并验证已提交停车后 ACK 丢失与 progress 已保存、停车未提交之间强杀两窗口；重复调用只能复用同一 receipt，不能领取/重执行原图或覆盖 RunItem。

§697 `controlled_case_repark_recovery.py` 沿原 progress/repark reader、稳定 `case_settle` 后继和唯一 Recovery repark event 写 admission-only receipt；receipt 精确绑定 root wait、producer/attempt/owner、进度资产、模型账本、pending batch 及 settlement Task/Attempt 回执。停车事务只把原 Session 与 RunItem 投影到 `waiting_approval`，保留已失租 B 的 `recovery_required` Task/Attempt/owner，不写 Assessment、正式 Result 或新 RunItem attempt。重复 `ensure`／ACK 只复用并读取同一 receipt；receipt 缺失时新的 sibling 审批决定必须拒绝。已提交 receipt 后 ACK 前强杀真实 Worker，关闭 writer capability 的独立 reader 只读验明 receipt 并 ACK 原 PEL；随后原 sibling 按原 attempt 续跑，原 B 工具效果不重放。

实际验收：`test_controlled_case_approval_repark_recovery.py` **6 passed**（真实 progress 强杀、停车 writer、无 receipt 拒绝、原 sibling continuation、重复 ensure/ACK、PG commit 后/Redis ACK 前强杀与只读 ACK）；审批提交/claim/正常 repark/reference 跨层首批 **671 passed、2 failed、0 skipped**。两项失败已查明是过期测试契约：一项期待缺失 case runtime 时返回 runtime-kind 错误，实际已由执行端口门先拒绝；另一项仍把现已支持的 schema2 reference 当作未实现格式。只修正这两项测试预期（未来格式样本改用 schema3），对应两个精确用例重跑 **2 passed**，生产代码未按旧预期改变。结算、恢复、审批恢复、真实 Worker/进程消费者 **215 passed／0 failure、skip、deselect**。首轮新负向测试误选了 producer 仍在执行时已受理的 A 决定，得到 `DID NOT RAISE`；保留原失败后改用真实三工具样本中仍 pending 的 C 决定，真实事务前后任务、Run、Approval 与 native checkpoint 均不变，测试通过。

数据库测试使用获准临时网络配置；测试结束后按原备份恢复 PostgreSQL 19 `postgresql.conf`／`pg_hba.conf`，逐字节 SHA256 匹配备份，保留 `postgres:postgres`／640，并重启服务。容器内 `pg_isready`、只读 `psql` 查询通过且 `listen_addresses=localhost`；恢复后的宿主应用连接经 Docker 转发关闭，符合原本 loopback-only 网络边界，因此之后不再从宿主运行需 PG 的测试。两份配置与全部测试原件留在私有 `.codex-logs/`，禁止提交。

目标 Python 文件 `compileall` 通过，`pip check` 为 `No broken requirements found.`，`git diff --check` 退出0（CRLF 提示）；ruff/mypy 未安装，未运行。

§698 `test_controlled_case_approval_repark_recovery.py::test_recovery_parking_transaction_kill_rolls_back_before_original_delivery_reclaims` 必须由真实 `progress_reply` 强杀材料启动：在原 `case_settle` Attempt 1 的 recovery parking transaction 已写入 canonical repark event、提交前杀独立 Worker；核 Task Attempt 1 为 interrupted、无 receipt/repark audit/RunItem/session/native/checkpoint/model ledger/目标效果变化、原 Stream ID 仍在 PEL。原 settlement admission 只能由 Attempt 2 重领，按 `framework_worker_activity.attempt_id` 校验该 Attempt 唯一 claim/return，成功提交一份 receipt 与 repark event 并 ACK 原 delivery；历史 Attempt 1 claim 保持事实记录，不能删除历史或把 Task 跨 Attempt 合并成唯一 claim。writer 与只读 receipt reader 必须同源按 Attempt 过滤；不改 schema、租约或 PEL 协议。审批恢复模块与 settlement 独立进程消费者必须一并回归。此窗口只证明停车事务回滚后的重领/回执，不等于共享时钟根因、多协议、跨主机、真实供应商或 E4 验收。

§699 `test_controlled_case_sibling_cli.py::test_live_b_accepts_a_without_parallel_graph_or_repeated_effect` 固定双独立 GET／原生产 main 与 CLI／真实 PG、MySQL、Redis、受限 RustFS，参数矩阵必须覆盖 `openai_chat_completions` 与 `openai_responses` 各自的 approved／denied。Responses 通过固定官方 ChatOpenAI 使用 `/v1/responses`；第一轮原生 `function_call` 必须带 A/B call_id，后续请求以 `function_call_output` 原生输入对应同一 call_id；不得用 Chat `messages/tool` 伪造 Responses。两传输均保留计划＋两次图调用，路径与请求数逐项核验。B loopback 请求实际在途时，A 原始决定由正式 HTTP 接受、独立 CLI 对原 delivery defer；B 原 Task/native/checkpoint/model ledger 不变；串行收口后通过／拒绝裁决、双租约旧 owner 写拒绝、全部原生 messages 和 state/snapshot 全字段相等、原模型对象字节及终态重复投递均保持。四格各记录自己的原件，不得将 SDK 单测、历史 Chat 窗口或一个 Responses 通过推广为完整传输／审批矩阵；本地供应商与目标仍是合成 loopback，未验真实供应商或 E4。

同模块 `isolated_runtime` 从 `current_database()` 的 `pg_encoding_to_char(encoding)`、`datcollate`、`datctype` 读取基库参数，仍使用 `template0` 创建唯一隔离库，但显式传入并回读核对三项参数。SQL catalog literal 必须拒绝 NUL 并将单引号加倍；`test_postgres_sql_literal_escapes_catalog_text` 覆盖 UTF8、带引号 locale 和 NUL 拒绝。不得默认 `template0` 编码等于应用基库；遇 encoding/locale 差异时不继续启动生产 API。

§700 续 §699：H03 sibling 参数矩阵必须扩展为固定 `TRANSPORTS` 四协议 × A approved/denied 八格，仍使用原生产 main、Run/v2 CLI、官方图、治理/API Runner、真实隔离 PG/MySQL/Redis 与受限 RustFS；模型和 A/B GET 目标仅为本机 loopback 合成服务。Chat Completions／Responses／Anthropic Messages 保留各自原生工具调用与结果形状；Gemini 没有可依赖的业务标签 call ID 时，以 `AIMessage.tool_calls` 的 opaque id 和 `arguments.task.task_id` 建映射，再核对 ToolMessage 使用同一 opaque id，不得把供应商 ID 假定为 `A`／`B`。各格还须保留原五条 native messages 与 state/snapshot 全字段相等、三次模型请求、八个模型原始对象 SHA/字节、双旧 owner 写拒绝、原 sibling in-flight/defer/PEL 事实及终态重复投递零额外效果/模型调用。此矩阵不代替 H03 强杀子场景、自然短租约、真实供应商/Runner、跨主机或 E4。

§701 续 §700：`test_controlled_case_sibling_kill_cli.py` 必须沿用同一 H03 四协议 × A 批准/拒绝矩阵，并显式把 `transport` 传给共享生产链测试，固定 `boundary="before_b_ack"`。B 的原审批 Task 完成并停车后，由测试专用 Redis relay 只阻断该 Stream／Group／Consumer 的原 ACK；实际强杀 B Worker，再由独立 Worker 读回已提交原结果并只确认原 PEL。八格都要核 B Attempt 仍为 1、A 原 Stream ID/决定仍保留、ACK reader 不改原件且不重复模型或目标效果；继续 A 的原决定并保留五条原生消息与 runtime state／snapshot 全字段相等、八个模型原始对象、旧 B saver 写拒绝和终态重投零额外效果。该测试证明的是停车后 ACK 丢失，不覆盖停车材料缺失的 progress 强杀空窗、自然短租约/共享时钟根因、真实供应商/Runner、跨主机或 E4。

§702 续 §696–§701：`test_controlled_case_approval_repark_recovery.py::test_recovery_writer_parks_retained_progress_without_rewriting_expired_producer` 固定覆盖项目 `TRANSPORTS` 四种传输。每格须通过自己的固定官方 SDK 和本机 provider endpoint；在真实 `progress_reply` producer 强杀后，由原 settlement recovery writer 写唯一 parking receipt/event、将原 Session/RunItem 投影到 `waiting_approval` 并 ACK 原 delivery。核对原 B Task/Attempt、原 delivery、官方 checkpoint/native 原件和 Session messages 未被重写，重复 ensure/ACK 复用同一 receipt，无图/模型/工具重执行。此矩阵仅覆盖 retained-progress 后的 recovery-writer 窗口，不代表其它 parking 强杀时序、自然短租约/H07、真实供应商或 E4 部署验收。

§703 续 §696／§702：`test_killed_b_with_retained_progress_admits_only_repark_recovery` 必须保持 Chat 两工具与单工具既有场景，并新增 Responses、Anthropic Messages、Gemini GenerateContent 各一格。每格实际选择对应固定 SDK/provider endpoint，沿原 `progress_reply` producer 强杀事实读取保留进度并创建 admission-only `case_settle` 后继；writer capability 缺失时必须只读拒领，保留原 B Task/Attempt/owner、Run/RunItem/native/checkpoint、Stream ID/PEL，不 claim／执行图、模型、工具或投影正式结果。此矩阵验证的是停车前 admission/read-only boundary，和 §702 writer 四格互补；不代替自然短租约/H07、其它强杀窗口、真实供应商或 E4。

§704 续 §698／§702–§703：`test_recovery_parking_transaction_kill_rolls_back_before_original_delivery_reclaims` 必须覆盖 `TRANSPORTS` 四协议。原 producer 在 `progress_reply` 保存进度后强杀；recovery Attempt 1 在原 parking 事务中写 event/receipt 后、PG commit 前被强杀，必须回滚 parking 写入、保留旧 Attempt 历史与原 Stream delivery/PEL；Attempt 2 只能重领原 settlement admission，按实际 `framework_worker_activity.attempt_id` 对账，提交单一 receipt/event 并 ACK 原 delivery。逐格核原 B/Attempt、原 Run/RunItem/native 原件不被改写、无 Assessment/正式 Result/重复图／模型／工具执行。此窗口不同于 §702 已提交 writer 与 §701 commit 后 ACK 丢失，不代替自然短租约/H07、真实供应商或 E4。

§705 续 §701–§704：`test_recovery_parking_commit_before_redis_ack_is_reconciled_read_only` 覆盖 `TRANSPORTS` 四协议。真实 `progress_reply` producer 强杀后，原 settlement recovery writer 已提交 parking receipt/event 和 `waiting_approval` 投影，但在 Redis ACK 前强杀；原 delivery/PEL 保留。新独立 read-only Worker 必须按已提交的精确 receipt 对账并只 ACK，不取得 repark writer 能力，不改 receipt、Task/Attempt、Run/RunItem/native checkpoint、Session messages，不重执行图／模型／工具或产生正式 Assessment/Result；逐格断言官方 SDK endpoint 与原 Stream ID/PEL 唯一终结。此窗口和 §701 ACK 丢失矩阵相邻但使用原 `case_settle` admission/read-only reader；不代表自然短租约/H07、无 retained progress 的停车窗口、真实供应商或 E4。

§706 续 §695–§705：`test_retained_progress_without_recovery_parking_receipt_rejects_sibling_decision` 覆盖 `TRANSPORTS` 四协议，每格使用含三个待审批工具的原生批次，使一个 sibling 在 B producer 保留 `progress_reply` 后强杀、parking receipt 尚未完成时仍为 pending。提交该 sibling 的批准必须因 `no completed scoped receipt` 被拒；逐格断言原 B Task/Attempt、root wait、approval、Task 集合、Run、业务事实、官方 native checkpoint 与原生 `messages` 均不变，不执行后续模型／工具或创建正式结果。使用 §702–§705 已验证的固定 SDK/provider endpoint 与 `_assert_pending_transport`，这是已有拒绝契约的覆盖扩展，不改变生产路由；不代表无 retained progress、自然短租约/H07、真实供应商或 E4 验收。

§707 续 v4 P0 §8.3、A2-2 §8–§9／§15：`test_official_subagent_original_callbacks_and_stages_survive_asset_gap_kill` 覆盖 `TRANSPORTS` 四协议 × `after_subagent_graph_return`／`after_subagent_event_completion` 两个强杀点。保留正式固定 SDK、本机 loopback provider、真实 PostgreSQL/Redis 与 spawn Worker；核对应 SDK endpoint、三次模型请求、原始 native checkpoint/messages、callback/stage 与投影证明。native messages 严格比较未放宽。初轮 `f707-a22-terminal-matrix` 为 14 tests、6 failed／8 passed／401.15 秒；失败根因均在测试 fixture：Responses／Anthropic 多轮回复复用原生响应身份，SDK 合并后续消息导致严格验证器正确拒绝孤立 ToolMessage；Anthropic SSE fixture 把 `thinking` 当 `tool_use` JSON 处理，遇到混合块时报 `KeyError: text`；Gemini 固定 SDK 实际使用 `streamGenerateContent?alt=sse`，旧断言却期待非流式 endpoint。`f707-response-diagnostic` 的 1 个真实 native capture 保留孤立 ToolMessage；`f707-response-rediagnosed` 在按回复生成唯一响应／message ID 后 1 passed。最小修复仅更新 loopback fixture：逐次唯一 ID、为 thinking/signature 与 tool_use 发正确事件形状、断言 Gemini 实际 SSE endpoint，并将完整失败 messages 写入私有诊断文件；未改生产恢复代码。

修正后四协议终态强杀矩阵 `f707-a22-terminal-matrix-v2` **14 passed／202.11 秒**；11 个结果/恢复/投影消费者模块 `f707-a22-consumers` **415 passed／727.79 秒**；固定 SDK loopback 专项 `f707-sdk-chat-models` **51 passed／31.88 秒**，各最终 JUnit 均 0 failure/error/skip。P0 的 Delta task-path 与 native terminal 严格比较复验最初因 PostgreSQL 连接被关闭产生 9 setup errors；用户确认 PostgreSQL 已启动后，完全相同的 `f707-p0-current` 两项命令 **9 passed／10.33 秒**，messages 仍逐字段比较。固定 Agent Python `compileall -q`、`pip check`（`No broken requirements found.`）和 `git diff --check` 通过；ruff/mypy 未运行。

范围边界：本节只证明固定官方 SDK＋合成本机 provider 的跨协议终态资产空窗测试及其消费者回归；不表示 A2-2 全部材料类型、全部强杀时序、真实供应商、RustFS、领域 Runner、E4 或 A1/A2-3/A3/B/C/D/E/F 已完成。运行原件、失败原件及 messages capture 保留在私有 `.codex-logs/`，不提交。

§708 续 §707：`test_native_terminal_and_settled_response_survive_kill_but_do_not_invent_application_result` 从 Chat-only 扩至 `TRANSPORTS` 四协议 × `after_graph_return`、`after_graph_events`、`after_event_completion` 三个故障时点。保留精确 checkpoint/native state SHA、原 messages、单次模型请求、结算响应、图外原件读取及“缺失事件封口时不补造 Runtime 结果”的原断言；另断言四种 SDK 实际 endpoint。首次直接 gate 因 Docker bridge TCP 有响应但容器 PG 仍为 `listen_addresses=localhost`，12 格均在 fixture setup 报 `server closed the connection unexpectedly`，不算测试失败。按既有用户授权 helper 核原 `postgresql.conf`／`pg_hba.conf` SHA 后临时开放本机测试桥接；首个真实矩阵 4 failed／8 passed／101.73 秒，四失败均止于旧测试 `AIMessage.content == "fixture answer"` 字符串假设：Responses 与 Anthropic 固定 SDK 原样返回 text block list。依据 `result_projection.py::_normalize_messages` 和安装/项目锁定 `langchain-core==1.6.10` 的 `langchain_core/messages/base.py:262` `BaseMessage.text` 源码，最小断言改用 `.text` 读取显示文本；未改生产投影或损失/忽略 native 消息，native state SHA 仍严格核对。修正后的三时点四协议矩阵 `f708-a22-ordinary-terminal-matrix-final` **12 passed／101.86 秒**；完整终态空窗及 SDK fixture 两模块 `f708-a22-terminal-consumers-final` **74 passed／303.05 秒**；JUnit 均 0 failure/error/skip。测试后配置恢复并核对原 SHA、`listen_addresses=localhost`、`pg_isready`，`restore_exit=0`。`compileall`、`pip check`（`No broken requirements found.`）、`git diff --check` 通过；ruff/mypy 未运行。测试辅助和日志只留私有 `.codex-logs/`。

该矩阵补齐普通文本终态在这些故障时点的协议覆盖，不证明 A2-2 其他材料／时序、自然短租约/H07、真实供应商、RustFS、领域 Runner、E4 或完整 A1/A2/A3/B/C/D/E/F。

§709 续 §707–§708：`test_original_subagent_audit_ack_precedes_native_progress_and_survives_worker_kill` 覆盖 `TRANSPORTS` 四协议 × `started`／`completed` 两个 callback ACK 屏障。每格以原固定 SDK 发出 Deep Agents 原生 `task` 调用，由既有真实子代理 callback sink 在原事件持久化确认被拦时强杀独立 Worker；断言该 callback 未提交前 native 图不越过屏障、模型请求数不增加、只保留已提交 callback event、无终态封口／snapshot／结果资产，原 recovery 读者不可取得执行权，并逐格核 SDK 实际 endpoint。依据 → 采用：原 Chat-only 测试中的 `callback-ack-barrier`、运行图 native state/预算/事件快照及 §707 已验证的 `TRANSPORTS/_tool_reply/_provider` → 旧测试不能证明三种其它官方协议同样服从 callback ACK 顺序 → 复用同一 ACK barrier/Worker/recovery oracle，将原生 task-call 参数与唯一 response ID 接入 Responses／Anthropic／Gemini，不复制 callback 或恢复链。它是覆盖扩展，不改变生产行为，因此不伪造新缺陷红测；扩展前 Chat 两格由既有测试模块通过，本步新增三协议六格加原 Chat 两格为 **8 passed／79.35 秒**。`test_framework_terminal_gap.py` 完整模块 **29 passed／328.41 秒**，JUnit 均 0 failure/error/skip。测试运行使用此前授权的哈希保护本机 PG bridge，结束恢复 conf/HBA 原哈希、`listen_addresses=localhost` 与 `pg_isready`，`restore_exit=0`。Agent Python `compileall`、`pip check`（`No broken requirements found.`）与 `git diff --check` 通过；ruff/mypy 未运行。仅证明本机固定 SDK/loopback 与独立 Worker 的两个 callback 屏障，不代表其它 A2-2 故障时点、真实供应商、RustFS、Runner、E4 或全系统完成。

§710 续 §707–§709：`test_normal_worker_result_keeps_prepared_identity_and_stage_version` 从 Chat-only 扩为 `TRANSPORTS` 四 SDK。每格通过实际普通 V2 Worker 执行并完整提交 graph-input identity、assistant message、snapshot、stage、Runtime event completion 与结果资产；使用同一个 `project_deep_agent_result`／`project_completed_turn` 回放原 native checkpoint/event 原件，要求完整 `FrameworkRuntimeResult` 序列化相等、原模型 ledger 和单次请求不增加，且 SDK endpoint 匹配所选 transport。依据 → 采用：原测试自身正常 Worker 与恢复投影双向相等断言、§707–§709 已通过的四协议 loopback fixture → §707–§709 覆盖故障读者与 ACK barrier，却不能替代正常完成路径四 SDK 验收 → 仅加 transport 参数与 endpoint 断言，保持原 Worker/结果生产和唯一投影链。无生产行为改变，不伪造缺陷红测；扩展前 Chat 格由 §709 完整模块 **29 passed** 当前源码覆盖。新增四格 **4 passed／42.76 秒**；全 `test_framework_terminal_gap.py` **32 passed／353.79 秒**，JUnit 0 failure/error/skip。原配置哈希保护的 PG bridge 测试后完整恢复（`restore_exit=0`）；`compileall`、`pip check` 与 `git diff --check` 通过。只证明本机 SDK/loopback 与真实 PostgreSQL/Redis/spawn Worker 的正常完成及原投影一致性，不代表领域 Runner、真实供应商、RustFS、E4 或完整 A2-2/全系统验收。

§711 续 §88／v4 §9.3、§10.1、§15：固定官方 `TRANSPORTS` 四协议下验证结构化 ToolStrategy 的合法／非法原生输出、请求 schema 与 evidence。固定 LangChain `on_llm_end(LLMResult)` 回调捕获同一次模型响应；只有一个完整 2xx HTTP 响应、一次请求、唯一 `AIMessage` 且与 `StructuredOutputValidationError.ai_message` 相同，才沿现有 response evidence 与账本结算，然后继续抛出原校验错误。取消、owner loss、HTTP 失败或不完整/多响应仍保留原 unknown／对账语义。参考固定 SDK `StructuredOutputValidationError.ai_message` 与已有 `FrameworkStreamObservationCallbacks`／`FrameworkModelEvidence` → 解决 ToolStrategy 本地校验异常被误当作 provider send 失败、丢失原响应和 usage → 用同一 observation、`_invoke_intent` 和原证据链完成，不新增重试、恢复或投影分支。TDD：精确红测 `f713-structured-invalid-evidence-red` 四格 **4 failed**（均 `unknown_calls=1`、usage 缺失）；首次宽化后模型策略 **39 passed／1 failed**，原取消边界从 unknown 变 completed；将门收窄为精确异常与消息相等后 `f717-structured-cancel-boundary` **6 passed**。最终联合命令 `.codex-logs/f705_run_readonly_ack_matrix.py f718-structured-model-policy-final tests/test_framework_structured_result.py tests/test_framework_model_policy.py tests/test_model_stream_performance.py` **105 passed／98.34秒**，JUnit 105 tests、0 failure/error/skip，PostgreSQL `restore_exit=0` 且原 conf/HBA SHA 与 localhost listener 恢复。测试使用固定官方 SDK、本机 loopback provider、真实 PostgreSQL/Redis；结果对象写入采用 `_RustFSClient` 测试替身，不代表 RustFS、真实供应商、独立 Worker、领域 Runner 或 E4。`compileall`、`pip check`、`git diff --check` 通过；ruff/mypy 未安装，未运行。

§712 续 §54、§707、§711／v4 §6.3、§7.3、§8.3、§15：P0 Delta task-path 回放顺序与原生 messages 全字段漂移契约当前源码复核，仍使用严格比较；复跑 `test_delta_history_preserves_task_paths_not_hashed_ids` 与 `test_terminal_comparison_preserves_native_identity_blocks_and_metadata` 为 **9 passed／9.43秒**，本轮无比较器改动。审批硬杀原失败参数 `reconcile_after_commit + approved` **1 passed／33.59秒**，完整 `test_separate_workers_reconcile_native_result_after_hard_kill_and_finish_sibling` **6 passed／183.30秒**；均经既有授权哈希保护的 PostgreSQL bridge 执行，`restore_exit=0`、原 conf/HBA SHA、`listen_addresses=localhost` 和 `pg_isready` 复验通过。审批模型预算用例 `test_waiting_and_completed_invocations_preserve_the_same_root_budget` 从 Chat-only 扩为固定 `TRANSPORTS` 四 SDK × approved/denied 八格：继续核对同一个冻结 root budget、两次原生请求、实际 usage/账本结算、审批 sibling 次序与 endpoint。参考原 Runtime 用例、`test_framework_chat_models.py::{TRANSPORTS,_reply,_provider}`、固定版 `langchain_google_genai.chat_models._parse_chat_history` 与 `google.genai._transformers.t_contents` → 确认 Gemini 要求实际 user contents，且 Gemini function-call IDs 为 opaque 身份 → 同一 loopback fixture 为 Session 写入 `context_eligible` 的合成用户消息，审批样本按固定工具参数标签定位 A/B；不假定供应商 call ID、不改生产审批或账本。首次 fixture 红为 4 failed/4 passed（Responses 复用响应身份触发原生孤立 ToolMessage 严格拒绝，Gemini 测试 Session 仅有 SystemMessage），修正身份及 transcript 后出现 opaque ID 标签假设错误，按原参数映射修正；目标矩阵最终 **8 passed／25.88秒**。审批 Runtime／预算策略／四协议 SDK／模型接纳四模块 **201 passed／182.07秒**，JUnit 0 failure/error/skip。实际命令：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f730-a22-approval-budget-matrix-final tests/test_framework_approval_runtime.py::test_waiting_and_completed_invocations_preserve_the_same_root_budget
# 8 passed，0 skip/error；实际四协议官方 SDK→loopback，真实 PG 模型调用账本。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f731-a22-approval-budget-consumers tests/test_framework_approval_runtime.py tests/test_framework_model_policy.py tests/test_framework_chat_models.py tests/test_framework_model_admission.py
# 201 passed，0 skip/error；PostgreSQL 原配置 restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q Agent_Server/tests/test_framework_approval_runtime.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

`compileall`、`pip check`（`No broken requirements found.`）与 `git diff --check` 退出0。证据是固定 SDK、本机 loopback、真实 PG/Redis 模型调用账本和 pytest Runtime Harness；没有独立 Worker、真实供应商、RustFS 或领域 Runner。ruff/mypy 本轮未运行。无生产源码、schema、依赖、公开 API 或路由改动；本小步只关闭四协议审批等待期间根预算续接的覆盖空白，不表示 A2-2 终态资产/恢复已完成，也不替代 P0、自然短租约/H07、E4 或 A1/A2/A3/B/C/D/E/F 其余出口。

§713 续 §710–§712／v4 §9.3、§10.1、§15：将 `test_native_terminal_and_settled_response_survive_kill_but_do_not_invent_application_result` 扩展为合法 `FrameworkCognitiveResult` 结构化空文本 × 固定 `TRANSPORTS` 四协议 × `after_graph_return`／`after_graph_events`／`after_event_completion` 三窗口。复用固定 SDK loopback `structured_tool_reply`、真实 Deep Agents Worker、原 checkpoint／model ledger／event-completion reader 和唯一结果投影，不新增恢复分支；逐格检查 `structured_response`、原生 tool-call 身份、冻结 structured version、根预算及恢复投影，空文本不生成 assistant Session 行，且图外读取不执行模型／工具。依据 `test_framework_structured_result.py::{guidance,structured_tool_reply}`、`RuntimeService` 的结构化选择与 `checkpoint_serializer()` 固定类型 allowlist → 补齐 §710 仅有普通文本的独立 Worker 空窗协议证据 → 仅扩测试矩阵，并给现有 Worker 测试 helper 增加默认关闭的 structured-output 参数。此为覆盖扩展；没有复现生产缺陷，因此不改生产源码。

TDD／诊断：首个单格首次 **1 failed**，原因是新断言对 `HumanMessage` 访问不存在的 `.tool_calls`，尚未验证目标行为；按消息类型实际接口仅检查带 tool calls 的消息后，Chat 目标 **1 passed**，四协议三窗口结构化矩阵 **12 passed／109.06 秒**。终态空窗模块完整回归 **44 passed／473.37 秒**；结构化结果消费者 **46 passed／61.92 秒**。首次宽松 MsgPack 诊断会记录固定类型 warning；核对项目 `checkpoint_serializer()` 显式 allowlist 后，以临时 `LANGGRAPH_STRICT_MSGPACK=true` 跑完整结构化四协议三窗口矩阵 **12 passed／113.09 秒**，验证并非依赖 permissive 未注册类型；没有改变环境持久配置。

实际命令（Agent_Server 工作目录；哈希保护 helper 自动还原临时 PG 测试桥）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f715-structured-terminal-matrix tests/test_framework_terminal_gap.py::test_native_terminal_and_settled_response_survive_kill_but_do_not_invent_application_result -k "True"
# 12 passed，12 deselected／109.06秒；JUnit 无 failure/error/skip，restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f716-structured-terminal-gap-module tests/test_framework_terminal_gap.py
# 44 passed／473.37秒；test_exit=0，restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f717-structured-result-consumers tests/test_framework_structured_result.py
# 46 passed／61.92秒；test_exit=0，restore_exit=0。
# 仅当前 PowerShell 测试进程临时设置严格反序列化：
$env:LANGGRAPH_STRICT_MSGPACK = 'true'
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f719-structured-terminal-strict-msgpack-matrix tests/test_framework_terminal_gap.py::test_native_terminal_and_settled_response_survive_kill_but_do_not_invent_application_result -k "True"
# 12 passed，12 deselected／113.09秒；test_exit=0，restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q Agent_Server/tests/test_framework_application_projection.py Agent_Server/tests/test_framework_terminal_gap.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

`compileall`／`git diff --check` 退出0，`pip check` 输出 `No broken requirements found.`。四协议矩阵及消费者使用锁定官方 SDK、本机 loopback、真实 PostgreSQL／Redis、独立 spawned Worker；事件与模型账本来自本地受控 provider，工具结果不是领域 Runner，模型对象存储不是 RustFS，未请求真实供应商。helper 还由其他测试模块调用；新增参数默认 `False`，本轮普通文本四协议矩阵与全终态模块验证其原行为。PostgreSQL 每次 `restore_exit=0`，conf/HBA SHA 与原值一致，`listen_addresses=localhost`、`pg_isready` 通过。ruff/mypy 未运行。

§714 续 §712／v4 P0 §8.3、A2-2 §6.3／§7.3／§8.3：在 `test_waiting_and_completed_invocations_preserve_the_same_root_budget` 四 SDK × approved/denied 矩阵中捕获生产 `collect_native_terminal` 原件，逐格验证 checkpoint `messages` 按 LangChain 官方格式序列化后，与最终 Runtime `framework_messages` 完全相等，并验证 closed-message 契约和 native terminal proof 全字段身份。没有改生产比较器。测试 hook 首轮 8 格未进入用例（monkeypatch 定位到非实际导入模块）；下一轮严格消息比较均已通过，失败在测试直接比较 Pydantic 对象与 JSON 字典；按 JSON 模型表示比较后目标 **8 passed／25.17秒**。审批 Runtime／model policy／四协议 Chat SDK／model admission 消费者 **201 passed／179.70秒**。实际命令：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f723-p0-approval-native-messages-final tests/test_framework_approval_runtime.py::test_waiting_and_completed_invocations_preserve_the_same_root_budget
# 8 passed，0 failure/error/skip/deselect；官方 SDK 到本机 loopback，真实 PG 模型账本。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f724-p0-approval-native-consumers tests/test_framework_approval_runtime.py tests/test_framework_model_policy.py tests/test_framework_chat_models.py tests/test_framework_model_admission.py
# 201 passed／179.70秒，0 failure/error/skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q tests/test_framework_approval_runtime.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

PostgreSQL helper 最终 `restore_exit=0`，conf/HBA SHA 保持 `267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`／`b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`，`listen_addresses=localhost` 且 `pg_isready` 接受连接。证据是进程内 Runtime、四种固定 SDK／loopback 与真实 PG／Redis 账本；不是独立 Worker、真实供应商、RustFS、领域 Runner 或 E4。ruff/mypy 未运行。

§715 续 §714／v4 P0 §8.3、A2-2 §8–§10／§15：在原审批资产空窗的 owned reconciliation 测试中捕获 `framework_approval_result_reader.collect_native_terminal` 的实际返回，对批准、拒绝、legacy terminal 与冻结预算场景逐个断言官方序列化后的 native checkpoint `messages` 等于原执行 oracle 的 `framework_messages`。这个矩阵使用固定官方 Deep Agents 图、项目测试 `Model`、真实 PostgreSQL／Redis 和原有审批恢复／finalizer；不是官方传输 SDK、独立 Worker、真实供应商、RustFS 或领域 Runner 验收。没有生产源码修改。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f725-a22-approval-native-messages-red tests/test_framework_approval_asset_gap_recovery.py::test_owned_reconciliation_seals_original_and_delivers_only_finalization
# 6 passed／46.33秒，0 failure/error/skip/deselect；JUnit 6 tests。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f726-a22-approval-native-consumers tests/test_framework_approval_asset_gap_recovery.py tests/test_framework_approval_result_reconstruction.py
# 54 passed／341.36秒，0 failure/error/skip/deselect；JUnit 54 tests。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q Agent_Server/tests/test_framework_approval_asset_gap_recovery.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

第一次在仓库根目录执行 compileall 时误用了 `tests/...` 相对路径，Python 输出 `Can't list`；改成仓库根相对路径 `Agent_Server/tests/...` 后退出 0。`pip check` 输出 `No broken requirements found.`；目标与 54 项消费者均通过。PostgreSQL helper `restore_exit=0`，conf/HBA SHA 不变并恢复 `listen_addresses=localhost`。没有复现原生消息漂移，所以本步只加强测试证据，未改生产比较或恢复权限；ruff/mypy 未运行。

§716 续 §715／v4 §9.3、§10.1、§15：在结构化输出 × 审批资产空窗恢复用例中直接核对 `collect_native_terminal` 原件的完整 `messages` 与原执行 transcript，覆盖有／无 `runtime.event_log_completed` 声明两个窗口。目标 **2 passed／20.20秒**；`test_framework_structured_result.py` 与 `test_framework_unsealed_result_reconstruction.py` 消费回归 **112 passed／474.57秒**，0 failure/error/skip/deselect。验证命令（Agent_Server 工作目录）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f727-a22-structured-approval-native-messages tests/test_framework_structured_result.py::test_structured_approval_unsealed_recovery_keeps_original_result
# 2 passed／20.20秒。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f728-a22-structured-approval-consumers tests/test_framework_structured_result.py tests/test_framework_unsealed_result_reconstruction.py
# 112 passed／474.57秒。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q Agent_Server/tests/test_framework_structured_result.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

目标恢复用例使用项目测试 `Model`；完整消费者组另含固定官方四协议 SDK／本机 loopback 的结构化 wire 覆盖、真实 PostgreSQL／Redis。不是真实供应商、RustFS 或领域 Runner/E4 验收。compileall 和 diff check 退出 0，pip 输出 `No broken requirements found.`；PostgreSQL helper `restore_exit=0`，原配置哈希和 localhost listener 已恢复。新增严格断言首轮通过，没有复现生产缺陷，不修改生产恢复／投影代码；ruff/mypy 未运行。

§717 续 §716／v4 P0 §8.3、A2-2 §8–§10／§15：在真实 spawned approval Worker 的 `after_applied` 窗口，原生图已返回且审批工具结果已应用，但 terminal event／event completion／Runtime result asset 尚未生成。父进程用既有 production `read_completed_framework_approval` 只读恢复原 native checkpoint，严格比较 `serialize_messages(native_read.values["messages"])` 与独立 Worker 在图返回时保存的原 `framework_messages` oracle。这个点把本地 SDK／图结果直接通过跨进程强杀和真实恢复 reader 核对；保留完整消息身份／metadata，不从恢复结果重建 oracle。

TDD 与实际验证（Agent_Server 工作目录）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f729-a22-worker-approval-native-messages tests/test_framework_unsealed_result_reconstruction.py::test_unsealed_original_approval_worker_kill_recovers_without_graph_execution[none-None]
# 首轮 1 failed：测试自身 UnboundLocalError，既有函数体后方的条件式 import json 使前置 oracle read 遮蔽名称。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f730-a22-worker-approval-native-messages-final tests/test_framework_unsealed_result_reconstruction.py::test_unsealed_original_approval_worker_kill_recovers_without_graph_execution[none-None]
# 1 passed／41.21秒，0 failure/error/skip。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f731-a22-worker-approval-native-consumers tests/test_framework_unsealed_result_reconstruction.py::test_unsealed_original_approval_worker_kill_recovers_without_graph_execution
# 5 passed／240.71秒，0 failure/error/skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q Agent_Server/tests/test_framework_approval_graph_input.py Agent_Server/tests/test_framework_unsealed_result_reconstruction.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

首轮 1 failed 的栈落在测试 `json` 局部绑定，不是产品原生比较；把 import 提到测试函数入口后，同一强杀样本和完整五种 reconciliation／takeover 时序通过。PG bridge 每轮 `restore_exit=0`，conf/HBA SHA 仍为 `267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`／`b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`，`listen_addresses=localhost`。compileall、diff check 退出 0，pip 输出 `No broken requirements found.`。证据使用固定官方 Deep Agents 图、项目测试 Model、真实 PostgreSQL／Redis与独立 spawned Worker；不是真实模型供应商、RustFS、领域 Runner 或 E4。ruff/mypy 未运行；没有生产源码修复。

§720 续 B／v4 §5.2：Session 备份是显式下载路径，须保留备份内容中的原生 transcript、provider signature 和冻结图状态，同时阻止这些内容进入服务日志；导出下载由真实主应用 API Bearer 门保护。`settings_export_task_create_failed`、`settings_export_failed`、`settings_export_failure_status_write_failed`、`settings_export_stream_failed` 四种异常路径原先均用 `logger.exception`，会把任意异常正文写入 traceback。新增敏感标记故障样本先在四条路径均实际失败；第一次测试构造还误把结构化 `task_id` extra 当格式化文本，修正为直接检查 `LogRecord` 字段后，红因明确为异常正文泄漏；另一次 stream 测试构造缺少 `pytest` 导入而产生 `NameError`，补齐导入后在同一路径复现了正文泄漏。生产修复改用结构化 `logger.error`，保留事件名、task_id、error_type 和 stream session_offset，不记录 exception message／traceback。流式读取还会抛出固定 `RuntimeError("Export stream failed.") from None`，使上层 ASGI 错误记录不带原异常正文，同时保留失败语义。完整备份下载样本保留原生 message、signature 和 graph_state 内容，并断言这些标记不进入成功日志。

实际验证（工作目录 `Agent_Server`；假 Store 和 FakeRedis，不连接真实 PG／Redis）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_settings_data_export.py -q -rs --tb=short
# 10 passed；Starlette TestClient 发出 1 条依赖弃用警告。
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_api_authentication.py -q -rs --tb=short
# 2 passed／13.86 秒；真实主应用无／错误 Bearer 对导出下载路径返回 401。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q src/api/routes/settings.py tests/test_settings_data_export.py tests/test_api_authentication.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

compileall／diff check 退出 0，pip 输出 `No broken requirements found.`。对照 `PostgresSessionStore._bulk_export_sync` 可见其备份包括 Session metadata 与 snapshot graph_state；本步没有对真实数据库执行全量备份，也未验收 PG 序列化、真实 Redis、用户级 Session ACL。导出数据按备份契约完整保留，认证门沿既有全 API Bearer；未更改业务数据、公开 API 或路由。ruff/mypy 未运行。

§721 续 A2-2／v4 §9.2、§10.2、§15：用真实 owner-bound SessionEventSink 与 PostgreSQL 重放同一个精确原事件 ID。`PostgresSessionStore._insert_event_in_transaction` 通过 `ON CONFLICT (id) DO NOTHING` 保留唯一事件行，并在复用时验证原 intent；但 `SessionEventSink.persist()` 把每次成功（新增或复用）的返回都追加进 `_acknowledged_events`，使内存 checkpoint 前缀重复同一 ID，无法满足有序事件材料契约。TDD 红测先真实提交两次同一原事件，确认 PG 只有一行而 ACK 前缀有两项；生产修复只在 PostgreSQL owner 校验成功后按 event ID 将 ACK 前缀聚合一次，重复提交仍经过 owner fence 与原 intent 校验，错误复用继续失败。

实际验证（`Agent_Server`，固定 `E:\MiniConda3\envs\Agent\python.exe`；PG 运行用既有哈希保护 bridge，结束恢复配置）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f733-a22-event-idempotency-red tests/test_framework_live_event_persistence.py::test_bound_sink_ack_prefix_deduplicates_an_exact_event_replay
# 1 failed／6.65秒：PG event 行唯一，ACK 列表出现两份同 ID 原事件。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f734-a22-event-idempotency-green tests/test_framework_live_event_persistence.py::test_bound_sink_ack_prefix_deduplicates_an_exact_event_replay
# 1 passed／7.62秒。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f735-a22-event-ack-consumers tests/test_framework_live_event_persistence.py tests/test_framework_event_completion.py
# 87 passed／66.91秒，0 failure/error/skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f736-a22-event-terminal-gap tests/test_framework_terminal_gap.py
# 44 passed／509.27秒，0 failure/error/skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f737-a22-legacy-event-windows tests/test_session_event_delivery.py::test_runtime_events_are_durable_while_runner_is_still_active tests/test_session_event_delivery.py::test_event_persistence_failure_cancels_runner_and_is_not_silenced tests/test_session_event_delivery.py::test_event_buffer_overflow_defers_suffix_until_final_flush tests/test_session_event_delivery.py::test_event_buffer_overflow_does_not_hide_writer_failure tests/test_session_event_delivery.py::test_plain_event_queue_overflow_still_fails_explicitly tests/test_session_event_delivery.py::test_repeated_cancellation_waits_for_pending_event_write tests/test_session_event_delivery.py::test_event_sequence_cannot_jump_an_uncommitted_writer
# 9 passed、1 skipped／7.82秒；skip 是内存参数化样例明确声明事务排序需要 PostgreSQL。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f738-a22-event-sequence-postgres tests/test_session_event_delivery.py::test_event_sequence_cannot_jump_an_uncommitted_writer[postgres]
# 1 passed／6.18秒，PostgreSQL 参数显式通过。
```

PG bridge 每次 `restore_exit=0`；`postgresql.conf`／`pg_hba.conf` 哈希仍为 `267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`／`b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`，`listen_addresses=localhost`。证据包括真实 PostgreSQL／Redis owner-bound sink、固定官方 Deep Agents 与四协议 loopback、本机独立 Worker 强杀；不是真实供应商、RustFS 或领域 Runner。legacy memory 参数 skip 如上明确保留。compileall、pip check 与 diff check 结果见实施记录 §721；ruff/mypy 未运行。代码、测试、质量门及实施记录的实现提交为 `08d6239d2`。

§722 按 v4 A2-2 §9.2／§10.2／§15 在当前源码复核普通消息结果资产空窗中的 ToolJob 原件消费。`framework_message_result_reader.read_message_originals` 只读取同一 binding 的原始 settled ToolJob，`framework_tool_materials.read_unapproved_tool_materials` 将 checkpoint 原生 ToolMessage 与原 Job 输入、状态、结果和时间核对；对应资产空窗矩阵含成功／失败、较大输出、规划、历史消息及受控 API Job。此处没有发现新缺陷，不新增恢复分支或伪造 TDD 红测；只重跑现有两个完整消费者模块，核对当前 HEAD 的 PG／Redis 结果。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f739-a22-tooljob-asset-gap tests/test_framework_message_result_reconstruction.py tests/test_framework_message_asset_gap_recovery.py
# 46 passed／91.34秒，0 failure/error/skip/deselect；test_exit=0、restore_exit=0。
```

测试使用真实 PostgreSQL／Redis、固定官方 Deep Agents runtime adapter 与项目测试模型／受控 ToolJob handler；没有运行真实供应商、RustFS 或领域 Runner。PG bridge 恢复原 conf/HBA SHA，`listen_addresses=localhost`。该复验仅确认可从原 Native ToolMessage 与 ToolJob 读回既有消息结果，不能证明真实领域外部效果，也不关闭 A2-2 其它材料／窗口、H07 或其它阶段。

§725 续 A2-2／v4 §8.1、§9.2、§10.1–10.2、§15：在正式审批与独立 Worker 链上验证真实 `api-test-runner` 写请求的未知效果。依据位置 → 问题 → 本项目采用方式：`ApiTaskExecutor.execute` 将写请求传输失败标成 `request_outcome=unknown`，`test_api_unknown_write_recovery.py` 验证不重试；审批 `framework_reconcile` 对已启动但未结算 ToolJob 保持 `recovery_required` → 两类契约此前分开测试，没有证明审批图内真实 Runner 在“目标已写入、ToolJob 尚无响应结果”时也不重发 → 复用 §724 的生产 API Runner handler、原审批／独立 Worker 和现有 reconciliation，只扩展本机 loopback fixture：B 先读成功，A 的 POST 在服务端记录 effect 后等待，杀死 Worker 后才释放响应。

测试执行 A2 审批后捕获到 `GET /resources/B`、`POST /resources/A`；本机目标记录 A 的写入，Worker 在收到 HTTP 响应及结算 ToolJob 前被强杀。接管只把原任务和 reconciliation 标成 `recovery_required`；ToolJob 仍是相同的 running 原件、无 `approval_recover` 子任务、审批未 applied，模型调用计数与请求／写入列表不变。目标响应在 Worker 死亡后才释放，精确证明响应与结算未知，而不是成功 ToolJob 的资产空窗。本步未修改生产代码，因为现有保守拒绝重放规则已通过此真实组合验证。

初始测试运行有两个夹具错误，均未进入 Worker／目标效果：f754 缺 `asyncio` 导入、f755 缺 `ApprovalDecisionRequest` 导入；两份失败证据原样留在私有 `.codex-logs/`。修正导入后 f756 目标测试 **1 passed／18.72 秒**；完整受影响审批／Worker 与 API 未知写模块 f757 **151 passed／890.19 秒**，JUnit **0 failure、0 error、0 skip**。随后只加固 Worker 未能启动时的测试清理，f758 最终源码目标格 **1 passed／27.95 秒**。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f754-a22-unknown-api-runner-kill tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 failed：测试函数缺少 asyncio 导入，未启动 Worker。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f755-a22-unknown-api-runner-kill-rediagnosed tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 failed：测试函数缺少 ApprovalDecisionRequest 导入，未进入目标窗口。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f756-a22-unknown-api-runner-kill-second-rediagnosis tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 passed／18.72 秒。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f757-a22-unknown-api-runner-consumers tests/test_framework_unsealed_result_reconstruction.py tests/test_framework_approval_graph_input.py tests/test_framework_task_control.py tests/test_api_unknown_write_recovery.py
# 151 passed／890.19 秒；0 failure/error/skip。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f758-a22-unknown-api-runner-kill-final tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 passed／27.95 秒；在最终测试清理代码后重验目标格。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q tests/test_framework_approval_graph_input.py tests/test_framework_unsealed_result_reconstruction.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

compileall、pip check 与 diff check 结果见本节交付记录；PG bridge `test_exit=0`、`restore_exit=0`，两份配置 SHA 恢复原值 `267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`／`b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`，`listen_addresses=localhost`，服务接受连接。测试为真实 PostgreSQL／Redis、spawn Worker、本机 loopback 与项目 ApiTaskExecutor；不是外部供应商、业务目标、RustFS 或 E4。ruff/mypy 未运行；P0 H07 与 A2-2 其余材料／窗口继续开放。

§726 续 A2-2／v4 §8.1、§9.2、§10.1–10.2、§15：补上“API Runner 写请求已有唯一完成 ToolJob，但 Runtime result asset 尚未封存”的审批独立 Worker 强杀窗口，覆盖未知写分支的对偶。参考 §724 原真实 GET ToolJob 强杀与 §725 POST 已到达但无响应时保留 unknown → 仅前两项不足以证明带业务写效果的**已知结算**在资产前强杀后也只读复用 → 在同一个 `test_original_approval_worker_hard_kill_recovers_only_original_projections`／生产 API Runner handler 与本机 loopback 上令 B GET、A POST 返回真实 201，在 `after_applied` 杀 Worker，复用原 approval result reader 重建。

验证命令及结果（`Agent_Server`；JUnit 保存私有 `.codex-logs/`）：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f759-a22-settled-api-write-asset-gap tests/test_framework_unsealed_result_reconstruction.py::test_settled_api_runner_write_is_reused_after_approval_worker_kill
# 1 passed／66.12 秒；真实 PG／Redis、独立 Worker、loopback GET＋POST。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f760-a22-api-runner-settled-and-unknown-consumers tests/test_framework_unsealed_result_reconstruction.py -k "unsealed_original_approval_worker_kill or api_runner_approval_tooljob or settled_api_runner_write or unknown_api_runner_write"
# pytest 8 passed／366.993 秒，0 failure/error/skip，61 deselected；helper 最终返回 1 是 PostgreSQL HBA 恢复哈希发现运行期间额外改动，见下文。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q tests/test_framework_approval_graph_input.py tests/test_framework_unsealed_result_reconstruction.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
git diff --check
```

在原强杀 helper 开始时两份 PG 配置均为已知原 SHA；结束时 HBA 被发现有两条 helper 未生成的全网段规则，helper 据此拒绝报告成功（pytest `test_exit=0`、restore hash 检查 `restore_exit=3`）。读取测试前核验的 `f700` 原件 SHA 均匹配后，恢复两份 PG 配置原件、明确设回 `postgres:postgres 640` 并重启。最终原 SHA 为 `postgresql.conf=267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`、`pg_hba.conf=b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`；`SHOW listen_addresses=localhost`、容器 `pg_isready` accepting connections、宿主 loopback 5432 TCP 可连。镜像缺少 `ss`，未声称该命令检查成功。compileall／pip check／diff check 均退出 0；证据为本机固定官方图与真实 API Runner／PG／Redis／spawn Worker，不代表外部供应商、Runner 目标、RustFS 或 E4。ruff/mypy 未运行。

§727 A2-2／v4 §7.4、§8.1、§9.2、§10.1–10.2、§15：在 §725 未知审批 POST 被独立 Worker 强杀、目标 effect 已写入但原响应未结算的真实失败样本后，以正式 `ToolRuntimeService.execute` 新建 API Runner GET `/resources/A`，核验目标状态且不改写原 ToolJob／approval task／reconciliation。课程信源 `项目借鉴/llm-testing-course/接口测试-通用篇.html`、`接口测试-实战篇.html` 强调异常、幂等、断言和调用轨迹；`Agent轨迹与协议鲁棒性.html` 要求同时验证工具动作及恢复边界。本步仅验证读回能力，GET 没有被自动关联为原审批裁决。

先红后绿：f761 首次目标运行 **1 failed／41.82秒**，失败点是新 completed GET ToolJob 收到静态 fixture 响应 `status=available`，而该样本的原 POST 已将 A 写为 created。根因是 fixture GET 没有根据 POST effect 读状态；不是生产 API Runner／恢复缺陷。首轮还观察到强杀后的连接重置可能发生在 `end_headers`，原 helper 仅捕获 body write；扩展测试 fixture 的预期断连捕获范围后，保留原目标轨迹并避免测试 server 未处理异常。原始失败输出保存在 `.codex-logs/f761-a22-unknown-write-readback-red*`，不覆盖。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f761-a22-unknown-write-readback-red tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 failed／41.82秒；test_exit=1、restore_exit=0，断言差异为静态 fixture 状态。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f762-a22-unknown-write-readback-green tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill
# 1 passed／21.07秒；test_exit=0、restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f763-a22-unknown-write-readback-consumers tests/test_framework_unsealed_result_reconstruction.py tests/test_framework_approval_graph_input.py tests/test_framework_task_control.py tests/test_api_unknown_write_recovery.py
# 152 passed／1068.49秒，0 failure/error/skip；JUnit 152 tests、0 failures/errors/skips；test_exit=0、restore_exit=0。
E:\MiniConda3\envs\Agent\python.exe -X utf8 .codex-logs/f705_run_readonly_ack_matrix.py f764-a22-future-turn-block-before-reconciliation tests/test_framework_approval_recovery.py::test_future_turn_cannot_replace_the_failed_turn_before_reconciliation
# 1 passed／9.31秒；test_exit=0，但 helper restore_exit=4，监听复验发现 postgresql.auto.conf 覆盖了 localhost；不能将该轮算作环境完整通过。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q tests/test_framework_approval_graph_input.py tests/test_framework_unsealed_result_reconstruction.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
# No broken requirements found.
git diff --check
```

loopback 轨迹确认 `GET B → POST A → GET A`；独立 GET ToolJob completed，回读 `{resource_id: A, status: created}`，写入列表只有一次原 POST。查询前后原 ToolJob、expired task、`recovery_required` reconciliation 与审批 `applied_at=None` 均逐项相等。f764 的 future-turn 拒绝用例通过，说明新用户任务在原故障对账前仍不能 claim；该轮 helper `test_exit=0`，但 `restore_exit=4`，因此单列环境恢复告警。诊断发现 `postgresql.auto.conf` 的 `listen_addresses='*'` 覆盖了已还原主配置，HBA 另含 `0.0.0.0/0` 与 `::/0` 两条 SCRAM 规则。已核验历史 `/tmp/f700-*restore` 副本与预期 SHA 一致，恢复主配置和 HBA、将两文件 owner/mode 还原为 `postgres:postgres`／640，并执行 `ALTER SYSTEM RESET listen_addresses` 后重启。复验 `postgresql.conf`／`pg_hba.conf` SHA256 为原值 `267422eccc480967d61e249ded2cdc9d6ec7dd61a20cff2d0938716c4599fb2a`／`b671597643bd8436bceacd11bca826b73fa19b5f03ff5ec9573189cc8c020a4f`，`SHOW listen_addresses=localhost`，`pg_isready` accepting connections，宿主 `127.0.0.1:5432` 可连；3 秒后 SHA 与监听值仍一致。只删除 auto.conf 的 `listen_addresses` 覆盖并保留其它设置，没有该文件全量修改前哈希可对照。证据使用真实 PostgreSQL／Redis、spawn Worker、项目 API Runner 与本机 loopback，不含真实供应商、外部业务目标、RustFS 或 E4；ruff/mypy 未运行。未知写仍待针对原 ToolJob 的 effect 对账与审批裁决，不可将本只读结果当成已完成。

§728 A2-2／v4 §9.2、§10.1–10.2、§15：在正式 API campaign 两条执行路径验证 checkpoint callback 是执行前置边界。新增三项红测分别覆盖 direct HTTP executor 前、subagent Worker 派发前和 HTTP 成功后的终态 checkpoint：原实现两条 coordinator 都吞掉 callback 异常，三个用例均因缺少预期异常而失败；修复后通过共用错误发射器记录非敏感结构化字段并向调用方传播，direct 路径不会将其当普通 HTTP 错误重试，已知 HTTP 完成结果不被改写。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_api_checkpoint_persistence.py -q -rs --tb=short
# 初次红测：3 failed（checkpoint callback 异常被吞）；修复后 3 passed／1.40 秒。
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_api_checkpoint_persistence.py tests/test_api_unknown_write_recovery.py tests/test_api_task_executor_recovery.py tests/test_api_dependency_admission.py tests/test_api_mode_session_isolation.py -q -rs --tb=short
# 50 passed／19.91 秒，无 failure/error/skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q src/modes/api_testing_mode/checkpoint.py src/modes/api_testing_mode/coordinator.py src/modes/api_testing_mode/subagent_coordinator.py tests/test_api_checkpoint_persistence.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
# No broken requirements found.
git diff --check
```

这些用例为进程内 coordinator 与 loopback fixture，不是 PostgreSQL／Redis、spawn Worker 或供应商验收。父仓库 `.gitignore` 新增该正式测试文件的单文件白名单，未放开整目录。ruff 未运行（环境无模块），mypy 未运行。本步为避免修改共享 `bigdata-major` 没有运行 live PG；缓存 Docker 镜像可在现有共享容器文件层访问 PG19 二进制，但从同镜像创建的新容器缺少对应 `initdb` 路径，失败容器已移除，空卷保留。共享数据库未被本步修改、重启或连接；独立 PostgreSQL 19 实例及其真实集成矩阵仍待。

## §729：审批未知效果的只读目标观察关联（2026-11-23）

v4 §7.4 要求未知外部效果先查询目标／Runner journal 或进入人工对账；§9.2 要求保存恢复必需材料；§10.1–10.2 限定观察证据不能自动授予重放／结算权限。§727 已用真实 API Runner 和独立 Worker 强杀样本证明，后续 GET 能读到已写入的目标状态，但没有持久地把 GET 与原审批、decision receipt、recovery-required task 和原 running ToolJob 关联。根因是单任务 ToolJob 详情中只有独立 GET 事实，审批裁决账本没有只读观察关系；本步只补这份非权威证据，不推断 POST 已正式应用，不释放重派权限。

参考位置 → 问题 → 本项目采用方式：v4 §7.4／§9.2 的“未知效果可查证、观察不等于正式裁决”；`PostgresToolJobStore.append_framework_late_output` 以 `ToolArtifact` 追加迟到输出，且不改 ToolJob 权威结果；`FrameworkApprovalJournal` 保存原生 interrupt 与 delivery/application receipt → 现有链路没有把一个已完成、同路径、无请求体的 API GET 链到原审批身份 → 新增 `FrameworkApprovalObservationJournal`，在一笔 PostgreSQL 事务中严格核对 approved 决定、结构一致的 sending/delivered receipt、两项 recovery-required task、原 running 写 ToolJob 以及独立 completed GET ToolJob；观察以确定性 ID、请求／输出 SHA256、身份字段和 `authoritative=false` 写入观察 ToolJob 的既有 `ToolArtifact` 表，并同步派生 `artifact_count`。相同观察重入复用原记录，身份漂移拒绝。原审批、receipt、原 ToolJob 与 recovery task 均不结算或改写。

### TDD 与验证

先在真实失败轨迹的原测试中补充关联、幂等、状态不变及 ToolJob 详情路由断言：journal 尚不存在时目标用例 **1 failed／24.24 秒**。第一版仅接受 `delivered` 的假设随后在同一真实恢复窗口 **1 failed／24.34 秒**，诊断发现原 receipt 确处于 `sending`（发送请求后、交付回执前）；根因是测试窗口和实现假设的状态不一致。按原 receipt schema/DB 约束接受两种结构一致状态：`sending` 必须尚无 `delivered_at`/proof，`delivered` 必须同时具备两者；二者都必须匹配原 decision/hash 且 `applied_at` 为空。没有放宽 `messages` 契约，也没有把未知状态折算为安全重试。

旧 `.codex-logs/run_f574.py` 与 `f705_run_readonly_ack_matrix.py` 内含共享 `bigdata-major`/Redis 6379 目标以及 PG 配置恢复/重启逻辑；本步检查后明确没有运行。当前测试直接启动 pytest，并在进程级覆盖 `DATABASE__POSTGRES_*` 和 Redis URL；预检断言目标为宿主 `127.0.0.1:55439` 上的独立 PostgreSQL 19 `qa_agent_test` 数据库，以及 `127.0.0.1:56379/15` 独立 Redis 8.10.3。未连接、修改、恢复或重启 `bigdata-major`。§727/§728 关于当时 localhost 配置恢复的记录保留为历史；根据跨聊天协调，当前共享开发实例由原聊天维护为 `listen_addresses='*'`，不在本聊天复验或还原。

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill -q -rs --tb=short
# 最新源码目标格：1 passed／25.96 秒；JUnit 有对应记录，未 skip/deselect。
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_framework_unsealed_result_reconstruction.py -q -rs --tb=short
# f767 完整受影响模块：69 passed／594.14 秒；0 failure/error/skip/deselect，pytest_exit=0。
E:\MiniConda3\envs\Agent\python.exe -m compileall -q src/schemas/framework_approval.py src/runtime/framework_approval_observations.py tests/test_framework_unsealed_result_reconstruction.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
# No broken requirements found.
```

`compileall` 和 `pip check` 均通过；ruff/mypy 在固定环境未安装，未运行。目标测试实际经过项目 `ToolRuntimeService`、API Runner loopback fixture、真实隔离 PostgreSQL／Redis、独立 spawn Worker 与 ToolJob 详情 HTTP route；不是供应商、外部目标或领域 Runner 验收。实现与测试已提交 `b07b49a6c`。剩余：journal 暂无正常 operator/API 操作入口，观察尚未投影到审批进度 DTO，不能据观察裁决未知 POST；下一小步继续补该消费链，并维持 `recovery_required`，随后验收人工对账/正式决定规则。整体 A2-2、P0 H07 与完整 A1/A2/A3/B/C/D/E/F 仍开放。

## §730：审批只读观察进入 Session detail 与 ApprovalPanel

v4 A2-2／§7.4、§9.2、§10.1–10.2、§15；承接 §729 的 `ToolArtifact` 观察关系。正常 Session detail 读取链路复用 `FrameworkApprovalReadModel`，在同一 PostgreSQL 语句快照中校验原审批与独立 observer GET 的身份、原 recovery task 谱系及 request/output SHA256。合法观察以 `authoritative=false` 的最小 DTO 摘要显示在审批面板；观察不改变 `recovery_required`，不结算原 receipt、ToolJob 或任务。真实强杀样本的负例只修改测试创建的 ToolArtifact 摘要，验证篡改内容不会进入 DTO，并要求读模型日志保留拒绝原因。

真实集成测试仅通过显式隔离端口运行。PowerShell 工作目录为 `Agent_Server`；数据库口令只由进程环境提供，不写入文档：

```powershell
$env:DATABASE__POSTGRES_HOST='127.0.0.1'
$env:DATABASE__POSTGRES_PORT='55439'
$env:DATABASE__POSTGRES_DATABASE='qa_agent_test'
$env:DATABASE__REDIS_URL='redis://127.0.0.1:56379/15'
$env:QA_ISOLATED_RUNTIME_REDIS_URL='redis://127.0.0.1:56379/15'
$env:RUN_LIVE_POSTGRES_TESTS='1'
$env:RUN_LIVE_REDIS_TESTS='1'
# DATABASE__POSTGRES_USER / DATABASE__POSTGRES_PASSWORD 取本地隔离测试实例配置，勿写入源码或日志。
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_framework_unsealed_result_reconstruction.py::test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill -q -rs --tb=short
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_framework_approval_progress.py -q -rs --tb=short
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m pytest tests/test_framework_unsealed_result_reconstruction.py -q -rs --tb=short
E:\MiniConda3\envs\Agent\python.exe -m compileall -q src/runtime/framework_approval_observations.py src/runtime/framework_approval_read_model.py src/schemas/approval_progress.py tests/test_framework_unsealed_result_reconstruction.py tests/test_framework_approval_progress.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
```

当前源码结果：目标强杀样本 **1 passed／21.77 秒**；进度消费者模块 **9 passed／19.04 秒**；完整 reconstruction 模块 **69 passed／560.75 秒，0 failure/error/skip/deselect**；`compileall` 通过，`pip check` 为 `No broken requirements found.`。首条未启用 `RUN_LIVE_POSTGRES_TESTS` 的命令 **1 skipped／8.05 秒**，不得计入上述结果。测试次序诊断 **1 failed／21.18 秒**，verbose 复现 **1 failed／26.15 秒**，两次均由负例篡改发生在既有 artifact 持久化／幂等断言之前；移动到所有原始断言之后，目标格重跑通过。

前端使用 `agent_web/package.json` 已有脚本：

```powershell
npm run test -- ApprovalPanel.progress.test.ts
npm run typecheck
npm run build
```

前端面板 **4 passed**，typecheck 通过，build 通过并转换 3314 个模块。`git diff --check` 通过。Python 环境未安装 ruff/mypy，未运行；未安装依赖。

本节诊断期间曾有一次只读默认连接误触共享 `127.0.0.1:5432/QA_Agent` 并收到 `UndefinedTable`；无业务行返回，无写入、DDL、配置变更或服务重启。之后不再访问共享实例，以上测试命令显式使用独立 PostgreSQL 19／Redis。该记录用于追溯实际验证过程，不代表共享库验收。

结论边界：当前只完成审批进度中的非权威观察展示；operator/API 正式对账、未知写效果裁决、A2-2 其它窗口及 P0 H07 和 A1/A2/A3/B/C/D/E/F 全范围仍开放。代码／测试提交 `211830e83`；实施记录与本质量门将在后续文档提交中同步。

## §743：E 性能报告产品链使用逐次隔离 Redis

v4 E／§12.2、§13.1–13.3、§15。复用 `tests.isolated_live_services` 与六个既有性能消费者模块；不改生产 Runner。长寿命 DB11 第二次产品运行出现真实 `resource_pending_reap`，因旧 `qa:lease:metadata` 留有 cleanup-pending 资源而拒绝分配；原失败 JUnit 与 ToolJob 原件在私有 `.codex-logs/f744-k6-report-consumers-*` 保留。没有清理 DB11–15。针对缺少自选 Redis 容器／loopback 端口保护，先补契约测试并实际得到 **1 failed**（忽略 56380，仍返回 56379），再实现明确端口选择和容器映射核对。

固定环境为 `E:\MiniConda3\envs\Agent\python.exe`，工作目录 `Agent_Server`；实际验收使用缓存 Redis digest `sha256:de1068af6f552240dfab67bcc9bfef99bfc60f776bb4580ef077ea4c8c97e848`，无卷容器只绑定 `127.0.0.1:56380`，运行后已停止并自动移除：

```powershell
$env:QA_ISOLATED_REDIS_CONTAINER='aiqa-v4-redis-test-fresh-20261123'
$env:QA_ISOLATED_REDIS_HOST_PORT='56380'
$env:QA_ISOLATED_REDIS_DATABASE='11'
E:\MiniConda3\envs\Agent\python.exe -u -X utf8 -m tests.isolated_live_services -- tests/test_isolated_live_services.py -q -rs --tb=short
# PG19／pgvector 0.8.6、Redis 8.10.3 at 56380/11；15 passed。
$env:RUN_LIVE_PERF_REPORT_PRODUCT='1'
E:\MiniConda3\envs\Agent\python.exe -u -X utf8 -m tests.isolated_live_services -- tests/test_performance_runner.py tests/test_performance_report_builder.py tests/test_performance_report_persistence.py tests/test_performance_report_product.py tests/test_performance_runtime_artifacts.py tests/test_performance_jmeter_adapter.py -q -rs --tb=short --basetemp=.codex-logs/f745-k6-report-fresh-redis-tmp --junitxml=.codex-logs/f745-k6-report-fresh-redis.xml
# 32 passed／89.12 秒，无 skip/deselect/error。
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m compileall -q tests/isolated_live_services.py tests/test_isolated_live_services.py
E:\MiniConda3\envs\Agent\python.exe -m pip check
# No broken requirements found.
```

真实产品链包含 k6、项目性能模式、隔离 PostgreSQL、临时 Redis、RustFS、独立 API、完整前端 build 与 Chromium。9 个正常／错误／排队／取消／inconclusive／重启阶段按原断言通过；两个测试注入的 `controlled teardown failure` 使 k6 exit 107，是预期负例，不是 pytest 失败。实际 ToolJob 与 UI 最新 attempt 一致，下载 metrics 与持久原件相同，API 重启后数据保留，等待取消未增加 engine runs，浏览器无 page errors，重启窗口外无 API error。没有调用 Agent／模型或外部目标。

边界：测试使用本机 RustFS 与随机对象前缀；一次失败的 f744 运行留下的五个 ToolJob URI 已按随机项目／Session 前缀逐个读取确认、精确删除并验证不存在。测试夹具在 `127.0.0.1:3306/QA_Agent` 只创建创建前检查不存在的随机 MySQL 配置表，finally 删除测试所有表；PG 仅连接 55439 专用 PG19，建立并清理随机数据库。共享 PostgreSQL 5432 未连接或操作。此质量门只证明本机产品报告消费链，不是容量基线、真实供应商／AgentCase 或完整 E 阶段验收；逐级加压、AI 流式指标与 H07 等 v4 余项继续开放。

## §744：E 性能项目归属与 k6/API 重启回读

v4 E／§12.2、§13.1–13.3、§15；本地课程 `项目借鉴/llm-testing-course/性能测试-基础篇.html`、`性能测试-通用篇.html` 与 `性能测试-AI专项篇.html` → 当前固定测试计划仅为 1 VU／2 秒，本次只验证项目隔离、既有指标比较和产品/API 重启回读，不根据该低负载合成测试声称容量/SLA通过；没有调用 Agent／付费模型，也没有访问外部目标。

使用固定 Python `E:\MiniConda3\envs\Agent\python.exe`，工作目录 `Agent_Server`。当前源码下执行：

```powershell
$env:QA_ISOLATED_REDIS_CONTAINER='aiqa-v4-redis-test-fresh-project-20261123'
$env:QA_ISOLATED_REDIS_HOST_PORT='56380'
$env:QA_ISOLATED_REDIS_DATABASE='11'
$env:RUN_LIVE_PERF_PROJECT_BASELINE='1'
E:\MiniConda3\envs\Agent\python.exe -u -X utf8 -m tests.isolated_live_services -- tests/test_performance_project_baseline_live.py::test_actual_k6_project_mode_baselines_and_restart -q -rs --tb=short --basetemp=.codex-logs/f746-k6-project-baseline-tmp --junitxml=.codex-logs/f746-k6-project-baseline.xml
# PG19／pgvector 0.8.6、Redis 8.10.3 at 56380/11；1 passed／67.59 秒；JUnit 1 test、0 failure/error/skip。
```

测试使用固定 k6 digest `sha256:5221b620a4f874faff6e32ba597aa667c058391fe4898b1c6f6377f062c6cdec`，一次性 Redis digest `sha256:de1068af6f552240dfab67bcc9bfef99bfc60f776bb4580ef077ea4c8c97e848`，容器仅绑定 `127.0.0.1:56380`，无 volume，结束后已停止并自动移除。测试创建 A/B 两个 Project 与 Session，顺序执行 A baseline、B 无跨项目 baseline、A regression，共 6 次 k6 engine（smoke＋load），每个 run 40 samples／0 错误；A 的后续 P95 delta 为 -5.78%。API 重启后 3 个结果仍关联原 project_id；39 个工件下载的 SHA256／大小核对通过；7 个 cleanup receipt 均 completed。完整证据在私有 `.codex-logs/f746-k6-project-baseline-*`，不提交。

仅执行此文件中的指定 k6 模式测试，没有运行全 `test_performance_project_baseline_live.py` 模块、ramp/capacity suite、正式业务 SLA、吞吐基线、AI 流式指标或供应商／领域 Runner。测试只连接独立 PG19 `127.0.0.1:55439` 和一次性 Redis `127.0.0.1:56380`；共享 `bigdata-major` PostgreSQL／5432 未连接或操作。没有源码行为变更，因此本步为现有 live 测试验收，不新增或伪造 fail-first 测试。

## v4 D/E、§12–13：AgentCase本机目标的服务端授权（§1029）

`adapter_environment`从已保存父Session的resource_scope授予测试自有loopback目标，通过正式creator创建新Run，dispatch/HTTP必须携带原Session身份；不得改写旧Run或削弱生产私网规则。`test_missing_server_target_scope_keeps_loopback_unexecuted`检查无scope仍denied、无Job/审批/HTTP。原失败→新回归运行保留原结果的完整场、预算/快照/回执消费者及公开Outbox→RedisWorker场已分别通过。真实PG/MySQL/RustFS与受控模型/本机HTTP范围见实施记录，不外推独立进程、供应商或整体发布。

## v4 E、§12–13：JMeter缓存版本与清理失败（§1044）

§1397 的 k6 私网目标与六场指标验收共用 `cached_k6_image`，只检查本机 `grafana/k6:2.2.0`。按选中的完整镜像 ID 禁网执行 version，核验 v2.2.0 与 commit/00a9a1b7f5 后再用同一 ID 运行，禁止拉取或设置 latest 别名。指标入口保留 image-version.json 和实际执行命令。生产默认镜像与用户配置不变。

§1395 的性能现场统一通过 `performance_live_fixture.ObservedPerformanceDocker` 记录响应类型、请求体、关联、项目基线、原件、公共 HTTP 及 JMeter 响应、报告和依赖链的 Docker 命令。每条命令保留宿主单调时钟起点、耗时和原超时上限。遇到 DockerCommandTimeout，先把 `timed_out=true`、空退出码及两个部分输出的 UTF-8 字节数写入 docker-commands.json，再原样抛出。原执行证据继续由 Runner 保存。只有成功 create 的容器 ID 能作为退场核对依据。typed-response 的 target-events.json 记录接收时间与响应写完时间，后者缺失表示未观察到写完。相同宿主上可与 start 命令对照，不能据此推断客户端已经读完。所有 create 禁拉取镜像，测试目标仅可发布到本机回环地址。

§1393 补充 JMeter 请求证据契约。计划要求核验响应时，报告必须同时具备仪表盘汇总和本次执行的 result.jtl。明细缺失或为空时记录 `jmeter_jtl`，解析后的 CSV 样本行数与 Total.sampleCount 不符时记录 `jmeter_jtl_sample_count`。两者均进入 missing_checks，冒烟不得通过，探测和回归在没有已证实失败时给出 inconclusive。已证实的失败仍优先。按实际发出的请求核对样本数，不把依赖阻断的请求或 CSV 表头计入。原报告重试入库沿用已分析的裁决，不要求从已精简的状态重算。

三个JMeter live入口复用`performance_live_fixture.cached_jmeter_adapter()`：先inspect生产默认`alpine/jmeter:5.6.3`的已缓存ID，再按该ID运行；create强制`--pull=never`。缺缓存必须失败，不自动下载。Windows建议使用短的绝对`--basetemp`，保留完整报告文件名；本轮长路径263字符曾失败，证据不删除。

当前分别实测：响应/冒烟1绿；报告/重启/拒写恢复1绿；固定5.6.3逐级1→2→3 VU及smoke 1绿；adapter/dependencies/report/parser/evidence与失败清理消费者54绿。依赖live测试仍为1红：第7个正式cleanup receipt因`docker ps -a --no-trunc --format "{{json .}}"`退出1而failed。后续原reconciliation确认目标不存在并释放quota，不将原failed receipt改写为completed。45秒只读80次同命令无失败，仅证明后续窗口未复现，首因仍未证实。完整命令、JUnit及边界见实施记录§1044；不以其它绿色代替本项验收，不外推容量/SLA或供应商质量。

§1045追加：`tests.docker_inventory_observation`仅在依赖场cleanup子进程观察原`subprocess.run`，沿原`src.cli.run_resource_cleanup_worker`执行，命令、返回对象/异常、超时及receipt规则不变；仅保留库存stdout大小/hash、脱敏stderr，不记录其它命令或容器Command字段。观察器合成反例先1红；最终自有UUID数据库消费者106绿、无skip/deselect，原依赖live另1绿／332.03秒，7引擎/7回执/2个fail与pass指标结果，14次库存查询成功、容器均不存在。不能以本场未复现宣称§1044的Docker退出1首因修复；原failed receipt与JUnit保留。

§1047供应商质量入口允许调用方显式传入`max_calls_per_case`，默认保持4；真实剩余授权场以2封顶，配置选择声明与服务端`FrameworkMessageSubmissionPolicy`一致。实际新Key单case两次HTTP 200后第三次在本地预算闸门拒绝，Session interrupted、无结构化capture；2次调用已达到历史授权总上限，禁止再试或fallback解析。该失败保留为供应商E3质量门未通过，不代表本地框架协议或预算契约失败。

§1048当前源码复验了原生消息严格恢复矩阵：approved/denied × none、reconcile_before_commit、reconcile_after_commit 六参数 **6 passed／236.72s**；首次一项控制门超时后单独重跑和完整重跑均通过。messages、state、snapshot、native/tool 配对及终态断言保持严格，不得在后续回归中忽略 messages 或把控制门超时算成业务通过。

§1049复验A3 Memory／资源清理当前消费者 **111 passed／24.72s，无skip**；覆盖回执、未知外部效果、失败重投保护和暂停资源释放。该命令不证明RediSearch DB0、外部Runner或A3总体长时/并发能力。

§1050复验B上下文/transcript与模型预算消费者 **146 passed／80.67s，无skip**；覆盖跨Turn原生消息、legacy夹层、当前输入唯一装配、隐私发布保护、根预算与调用账本。受控provider不代表真实供应商质量或容量。

§1051复验C取消／暂停／流式／Worker activity消费者 **99 passed、1 skipped、1 warning／56.95s**；skip为显式专用PostgreSQL stream fixture门，不能把该组写成无skip通过。

§1052已单独运行该 fixture 的 `[postgres]` 参数：**1 passed／13.72s，1 warning**，PG持久事件与Redis hot facts一致；§1051原始memory skip仍保留，不改写历史JUnit。

§1053 release binding/submission loading 在正确PG/Redis live门下 **119 passed／4245.64s，无skip**；未设门的46绿73skip仅作环境诊断，不可计作完整E/F消费者通过。

## v4 C/E、§10–13：最终收尾事件源复用与兼容性租约回归（§1046）

最终 Session 投影现在复用已有事务内事件集合 writer：原事件逐项校验、单次 receipt、末尾 owner／turn／RunItem fence 保持；同一事务不再因每个 event 重新锁定完整审批历史。真实目标红测先捕获到 3 次 receipt 写入，修复后目标测试保留单次写入证据。受影响事件批量／最终收尾／正式用例／审批最终收尾 **52 passed／240.77s**，暂停三场 **7 passed／120.76s**；未设 live 门的前置命令 **1 passed／51 skipped** 单独保留，不计入绿。

原兼容性 HTTP 503 场首次失败证据：结果为空，日志显示 `original_run_item_lease_inactive`，租约剩余约 `-2.5s`，此前 `agent_task_owner_refresh_contended`。应用路径确认锁持有期间重复读原件是长临界区。修复后同一生产 main／独立 v2 Worker／Runner／真实四存储命令 **1 passed／693.26s**，正式结果为 `failed`，4 次模型请求、目标 1 次、原生消息 6 条、重投新增调用 0，模型对象 12、Runner 对象 1，完整原件与清理断言通过。新日志仍出现 3 次 owner row lock busy（最长约5.49s），但未再造成 RunItem 失租；因此结论是消除本次失败结果并缩短重复投影路径，不是所有锁争用消失。

§1054：原跨浏览器矩阵首次Firefox调用因browser_lease_lost未完成，第二次原生Firefox153.0成功；默认runtime_backend标签不能作为未选Firefox的依据。原validate直接失租现在记录既有原子续租诊断和allocation/resource/fence，无token；日志红测→绿测，错误/清理/TTL不变。附只读观测的原矩阵三场3 passed（2 warnings），消费者6 passed（1 warning）；10个真实原生执行/cleanup覆盖正常、差异和缺证据裁决。后续采样未复现不证明历史失租根因修复；原失败与首因待查保留。

§1055纠正§1047的声明一致性缺陷：实际cap2原已约束服务端，但declaration原件因赋值晚于写盘而记4。目标1红4!=2→契约7绿；赋值前移后，原独立API/Worker/真实四存储与合成loopback CLI显式cap2，1绿154.77s，声明和实际2请求一致，评分仍pending_adjudication。历史declaration=4原件不改。新Key两次原始响应是有效glob/grep→read_file工具调用，第三调用被预算拒绝，不据此称供应商协议失败；真实最终质量仍未验证。费用“无上限”已确认，但原总8次已用满，本节没有新增付费调用。磁盘恢复后§1054四文件原diff一致，已提交80f3dbcdf。

§1056：真实正式跨引擎场暴露启动失租后的裸CancelledError。启动先清理移除了Session，外层再查原因已丢失；现有两个取消处理提取共用_close_failed_session，启动传原句柄，在清理前保留原因。用户取消不变，原receipt唯一。目标1红→生命周期/诊断22绿，真实PG/Redis消费者70绿，录制替身12绿。正式8参数命令最终1绿1红、后6未跑：失败原件保留waiting_resource/browser_lease_lost，不再裸取消；采样显示0.106366宿主秒内RedisTIME前跳4.035587秒，最后续租成功到失效仅0.171652秒，2s TTL环境仍红。私有观察器曾因取消后采样任务未退出而挂teardown，已单独取栈/结束本轮进程、加停止事件并自检；该次不算产品绿色。无共享时钟/配置改动，不靠加TTL或忽略缺证据获取绿。

§1057按原test_framework_independent_install完成当前80f3dbcdf/bc3340ec4真实源码归档的两个干净依赖环境验收：1 passed／477.79s，无skip；全程原锁hash、离线115 wheel、两次pip check、consumer恢复/完整capability/src与distribution来源及官方合成回复通过。临时venv正常移除，源制品/双流保留；不是服务生命周期、供应商、领域Runner或生产灰度。前端原npm build另因历史docs JSON被删除而红（14测试/29导入/27唯一样本），未跳过typecheck，另立§1058处理。

§1058修复前端测试资产依赖已删除历史输出目录的构建红灯：17个测试仅改读取路径，33份自有recorded fixture及manifest/README；31份Git原字节，2份仅投影原测试所读完整PG snapshot并记录双hash/选择规则。原断言/strict不变，历史目录不恢复。14套未加载→199绿；全量先3套红（5业务失败＋1套未加载），补齐fs读取后48绿，最终85套646绿/168.55s；完整npm build含vue-tsc通过、构建stderr空。保留Vue挂载警告与预期负例日志；不是本轮真实模型/PG/浏览器验收。所有源件/快照字段与路径外不变已核，用户历史删除不暂存。


§1059：bound native业务工具首次返回与恢复共用TERMINAL_JOBS；waiting_resource等未终结结果不得生成完成工具消息/推进下一模型轮。等待用固定SDK的GraphBubbleUp控制流保留原Job和已消费决定，真正native任务错误保护不变。真实§1056两字段等待样本先红（模型提前一次）；补合法终态继续时又暴露普通异常ERROR写入并修正。最终七模块213绿，completed空结果与failed原结果补齐两参数2绿，效果均一次、receipt只在终结后applied。官方框架/真实PG/Redis＋受控模型和领域回执，不冒充真实浏览器/供应商；各阶段红绿JUnit与命令见原记录§1059。


§1060按用户授权仅执行`test_security_report_product.py`：它复用原三场header evidence，实际2GET；缓存Kali不pull，真实四存储/独立API重启/built App/Chromium，1 passed98.93s。missing4发现、complete0、unreachable失败无发现；原9工件重启后hash/大小一致、跨Session404，报告partial/需关注，浏览器JSON下载与最终字段一致。3临时容器结束后不存在。主动API重启窗口4个预期500保留，不计作无错误运行。不是安全模型规划/正式Campaign全链或cleanup receipt验收，详细证据与边界见实施记录§1060。


§1061用户另授权的8次已全用：前后固定源码各4次真实HTTP200/有效工具，但都在第5次调用前因calls预算中断，两个CLI命令分别1 failed，capture0；不再用连接正常称质量通过。8份wire均请求max_completion_tokens2048；响应重复两条usage，固定官方SDK离线8/8重现双倍聚合；后例第4次单条usage自报4509输出（账本9018），供应商自报/实际账单不可混同。32原对象hash已核验，原失败和原账本不改，无SDK升级/去重fallback/新付费重试。详细授权/命令/范围见§1061。


§1063在§1059源码修复后重新执行原独立安装入口：当前441bebcc6与前版bc3340ec4两真实Git归档，两干净venv按原hash锁离线安装/pip check，consumer恢复/全能力/导入来源与官方合成图均通过，1 passed571.11s。原115锁包不升级、未启动服务；新归档SHA e8a900e1280d387ea40dbed5a95f01caa51d21fff581505d76b7ab4cba210424。不能用此前§1057制品绿色冒充本版本，也不能用本场import证明E4或真实供应商/领域恢复已验收。


§1065补齐等待结果的owner交接：历史格式的自有租约撤销、当前prepared策略3/schema2的真实SessionService失败退出，各成功/失败/未知三场；加原两参数与2恢复回归，最终10 passed155.08s。10独立替代Worker，原效果一次、无重执，未知不产生继续任务；4已知场snapshot完整messages/native proof与原生返回oracle严格相等。可靠终态由受控原领域在owner失效前提交，非真实Runner迟到接纳/自然2s租约/供应商或生产E4。9次测试装配失败和正确guard拒绝全部保留，不算生产缺陷红；完整命令/范围见原记录§1065。


§1066另获4次协议诊断授权后，流式/非流式×两种Token字段全部请求64，实际各HTTP200/1attempt；wire自报164/171/172/152，两流重复usage→SDK342/304。诊断exit2，不能当作质量通过，也不能从usage自报推定实际生成量/账单；四场可见文本87字符/32行且length。流原件有DONE、无截断但未见HTTP EOF，边界如实保留。原映射/重试/取证消费者11绿，本机4场预检通过；4次授权用尽，不修改共享profile/SDK/旧账本。详细命令与原件hash见原记录§1066。


§1068复用原worker retirement单场验当前8ff不可变制品（src与441相同）/旧bc制品：两原锁离线依赖环境，1 passed969.89s，无skip；原绑定完成后旧6进程退出，当前停新Turn待命，旧精确投递由当前defer/兼容制品终态ACK，11进程证明、6份完整PG快照SHA相同。API预期terminate exit1如实保留，14份子进程stderr无ERROR词/Traceback。迟到ACK阶段无新增模型调用/工具效果；无自动兼容路由/生产退役声明；不是供应商/自然2秒TTL/其它模式质量或全部F。详细命令、归档hash与原件见实施记录§1068。


§1069确认非审批图未完成/Job可信终态的原message恢复返回None，整体真实反例两红保留。新增native_pending仅采集当前头、完整task/state及pending writes的官方codec证据，execution_authority=false，未接入运行时准入/Task/投影；不能直接授予继续权。固定SDK带checkpoint_id不apply pending writes，reader统一latest物化并核对预期头；保留兄弟结果、错误、interrupt和嵌套状态。TDD历史及替身可变对象红均留存，最终新5＋terminal32＋interrupt14共51 passed43.65s；原messages/终态断言不改。下一步必须完成原message_recover安全准入/续跑，不能用本读内核宣称C完成。


§1070将后端旧planning/hash/action wire目标所需的两组原报告记录固定为tests/fixtures/legacy_case_contracts/，来源blob/SHA与选定键见provenance；4历史lease_token一致换成合成UUID，其余选定值逐值相同。消费者仅改Path，不削断言、不恢复用户删除的历史docs。原62 passed/1 failed的FileNotFoundError保留；3个静态旧契约目标实际3 passed13.62s。不是本机服务、原生任务身份草稿或全系统验收。

§1071在正常受管工具派发前，从固定SDK注入ExecutionInfo冻结原graph_task_id和完整调用身份，保存新Job可选framework_native_task；PG整行/输出merge/claim不可改写或为旧Job补造。它不授予恢复权，不改变公共ToolExecutionContext wire；旧Job重复create保持原件。真实缺原件先红，新12及消费方共86 passed317.95s；最新审批/投影/messages等178绿（含根/嵌套位置精确匹配），独立强杀首场3秒租约在距上次续租0.286秒后PTTL=-2，Worker失租退出1，5参数未运行。保留失败，不放宽TTL、不重跑取绿，不宣称P0矩阵通过或普通自动续跑完成。详细命令与step1070原件对应原实施记录§1071；下一步仍为非终态资格/原message_recover续跑/唯一投影。

§1072增加非审批已结算root tools待办只读原件关联：原GraphInput/producer、SDK位置、Job终态/合法空输出、兄弟全量消息、ACK前缀和原模型预算须一致。复用原消息/前缀/工具投影kernel，execution_authority=false，无ensure/claim/Worker消费方或新格式写入。真实PG Job漂移先红，按既有terminal reader把复核移到native I/O完整退出后；Job/事件/模型/producer四类真实PG漂移及14类材料反例全部拒绝，最终五模块126 passed222.43s，无skip。原整体恢复None出口与独立Worker强杀失租失败仍开放，不将reader读出当作恢复完成；详见实施记录§1072和原JUnit/双流。

§1073将原terminal同连接source-only作用域提取复用；pending同步/异步共用完整物化规则，原上层读取现于同一PG事务重读最新头/tasks/pending writes。实际backend相同，外层未提交的write/metadata/new-head变化均拒绝；迟到write真实红收敛，新5及消费者157绿195.19s。直接消费方命令62绿/1失租红405.69s；随后补未执行的冻结输入60绿、原件/事务16绿、准入12绿，全组去重307通过/1失败/5独立Worker未运行。unsealed69节点为63绿/1红/5未运行，不能称该模块或P0矩阵全绿。失租为原3秒参数距上次续租0.063秒PTTL=-2，保留原失败、不调TTL、不重跑取绿。readonly原件不授予继续权，原message_recover准入/claim/原图执行与统一投影尚待接入；详细argv/范围/原件见实施记录§1073。

§1074补齐非审批pending checkpoint前缀之后的原工具事件尾部。两个`tool.execution_requested`必须由原native task/ToolJob身份精确对应，已返回兄弟的`tool.execution_completed`必须由原native ToolMessage投影对应；normal producer与恢复读者共用`execution_logging`事件形状。仅接受原序列、逐步、逐调用一致的原行，并保存原row/intent摘要引用；缺失、重复、改摘要/调用身份、未投影兄弟或其它事件均拒绝，reader仍不获得执行权。真实PG/Redis正例+6负例7 passed，pending/event/终态恢复消费者89 passed；这只修复材料读取，尚未接入`message_recover`准入或原图续跑。不得把待办工具运行器或替身当本地服务/供应商验收。实际命令、初始red和最终JUnit见实施记录§1074。

§1222 正式失败回流时，回归中心、固定切片、重规划及运行修订共用公开摘要。用原失败 ID 和版本核对新计划，校验关联验证 ID、计数、冲突排除及内容脱敏。不得把实际输出、证据原文或元数据透传至模型。独立 Worker 强杀前后逐次检查本机模型收到的请求，并比对原运行、失败内容及终态重投次数。新提交的保护不自动覆盖升级前的冻结任务。

§1223 回归界面保留真实 Chromium 两个入口。按资源标签实际切换和 HTTP 请求验证按需读取，固定失败行进入证据弹窗后检查已脱敏且同 ID 唯一。区分可访问名称、界面禁用状态、启动请求的 mode_key 与服务端新运行身份，丢失提交响应、刷新及原失败不变均须断言。

§1224 旧回归和运行修订任务的原 seed 不可改写。新任务在结果行保存通过关联和去重的 verification_ids，模型输入不传此辅助字段。历史缺少关联 ID 的验证明细不能从自身重建关联，只传原结果身份、状态及公开摘要并记录缺失。实测领取、失租、第二次领取和终态拒绝，不把旧任务的数据库原文当作已脱敏归档。

§1226 Chat 流式计量须分别保存 SDK 用量和本次请求原生末帧的输出计数。终止 choice 和后续空 choices 使用相同的完整三项计数时，标注 repeated_terminal_usage，禁止纳入已确认 Token 吞吐。保留截断、EOF 等独立限制。覆盖普通 SDK、LangChain、官方图、监控、性能报告和原始对象读回，不能改写消息或根预算，不能通过重发获取更好结果。

§1227 正式图流式计量按一次请求内唯一的 AIMessage 判断。ToolStrategy 附带的本地 ToolMessage 不贡献首字、Token 或新的模型调用。四传输均验证原结构化结果、工具配对、原消息、账本与监控，Chat 额外覆盖重复 usage。没有 AIMessage 或存在多个候选时不生成单条流指标，不改变原生终态比较。

§1228 配置审查质量入口在独立评分前复核每次结算响应。按 settled_response_id 唯一选择，使用 FrameworkModelEvidence 按大小、摘要和请求身份读取。observation.json 的 repeated_terminal_usage_by_call 与 output_tokens_by_call 使用相同的账本顺序。未观察到流时保留 null，当前流按原件是否含重复限制给出布尔值。重复报量即使低于上限也拒绝进入评分，原始捕获、限额与实际 SDK 计数保持不变。回归须包括两种配置流、两份非流式冻结源码、缺结构化结果、请求和响应对象损坏、评分前拒绝和自有资源结清。

§1230 AI 流式阶段和结算窗口的分位阈值按该指标有效样本数验收。覆盖有文字与无文字的混合完成、P95/P99 同缺口去重、无 TTFT 要求、明确超标优先、历史合法缺口与误通过的分别核对。原始 Token、总耗时和样本均保留。模型回执不能将缺少观测的 server_sla 改判通过。审批后通过本机 SDK、原始对象读回和重复继续核验无重发、无重复预留。

§1231 如审查捕获提供了 origin，离线评分须在待裁决或计分前核对 origin.source_manifest_sha256。导出和评分均从同一冻结 case 的相对路径及 Git 文件 SHA256 计算规范清单摘要。交换两个版本的来源，即使重新绑定完整捕获裁决也拒绝。旧版没有 origin 的输入仍按原规则评分，不升级为已核实来源。该检查不认证评审者、模型或实际文件读取，release_ready 保持 false。

§1232 流式阶段的首字观测数与完成数分开验证。真实 main 与独立 Worker 经审批执行两阶段各两次的本机负载，第一次有文字、第二次无文字、后两次有文字。核对 server_sla 未执行、正式 blocked、ToolJob 完成、首阶段及其窗口的 TTFT 有效样本缺口。终态重投后不得重发，浏览器保存后同一 Job 的历史记录恰好一条，原指标与 verdict 完全一致。窗口原两场继续按 3 次负载、5 条账本核验。关闭自有进程后，沿数据库清单及结算规则清理测试会话派生键。

§1233 数据库清单在同一快照内核对审批声明、链接列、链接 JSON 的审批和绑定标识以及 owner 的 Session、Turn。原生审批缺声明或链接须拒绝出具清单。未携带现代身份的合法早期链接仍可读取。必须保留不同 Session、Turn、绑定和审批错配的负例，检查日志不含私有字段，回滚后再读原审批且无工具效果。表未覆盖仍保持覆盖标志为假。旧清单只读审计不证明新采集逻辑已运行。

§1234 本地工件 relative_root 对应 ArtifactStorageService 源目录，relative_path 对应进程工作目录。Windows 跨卷时在各自解析基准所在卷创建专属临时工件并登记清理。两种输入必须仍为相对路径，真实字节、摘要、对象和恢复验证继续运行。pytest 证据目录可以位于另一卷。

§1235 代码审查离线对比在 §313 命令中成对追加 `--baseline-report <旧运行目录/report.json> --comparison-policy <预先冻结的策略.json>`。原命令不变。策略 ComparisonPolicy 版本 schema_version=1，baseline_report_sha256 为该报告文件原字节 SHA256，max_increase 必填 model_calls、input_tokens、output_tokens 三个非负整数及 elapsed_seconds 非负有限数。它们是每例相对原值可增加的绝对量，无默认容差。正式容差应在采集前冻结，离线工具无法证明冻结时间。

评分器读取同目录 dataset.json、captures.json、adjudications.json，校验输入摘要、同一数据集和 rubric，复算原评分。成功对比会在新目录按原字节保存 baseline-report.json、comparison-policy.json，策略摘要采用项目 digest 的规范 JSON。上次也带对比时沿用其可复算的单次质量结果。quality_status 单列本次评分，status 同时考虑每例测量上限，超额或当前质量失败为 failed。缺测、缺裁决或每例捕获种类改变不能通过，已知失败优先。报告提供捕获例数、各例状态、配置变化字段、质量计数和测量差值。tool_trace_changed 仅表示原轨迹摘要有变，未知为 null。未独立裁决的质量差值为 null。报告不证明签名、工具语义、金额、评审者或供应商身份，始终 release_ready=false。

§1237 试点模式选择同时约束新消息提交和未绑定 Turn 的运行时入口。配置未提供时沿用 code_review 默认。显式空数组或配置解析后为空时不接收任何新试点模式，记录 deep_agent_pilot_modes_empty。请求上下文不能重开模式。已有有效绑定仍按原运行时与制品能力执行。该选择不能替代紧急停止或全局能力开关。

§1239 默认协作与代码审查共用独立 main、v2 Worker 和流式回放验收。显式 RUN_LIVE_EXECUTION_CLI_TESTS=1，分配空闲 QA_ISOLATED_RUNTIME_REDIS_URL、独立测试 PG、可用的测试 MySQL/RustFS，运行 tests/test_default_collaboration_cli.py 与 tests/test_code_review_stream_cli.py。前者用 default/coordinator，当前会话计数必须经 session-history，无文件工具，排队与主动中断各两回合。断言真实请求、首帧持久化、未结调用保守计量、终态重投不重执、两次 ToolJob 的 Turn 身份与当前会话范围。后者保留只读样本四场。自有桶与流在退出时清理，外部注入资源由外层夹具持有。模型是回环合成服务，不能证明供应商质量或授权生产切换。

§1240 同一绑定下依次批准 B、拒绝 A 时，默认协作必须在试点名单清空和 API 重启后继续处理旧审批。测试入口 test_default_mixed_approvals_keep_original_order_after_worker_restart 使用本机固定 Write-Output 和合成模型。两次等待及最终提交的 turn.completed 载荷须按顺序为 waiting_approval/2、waiting_approval/1、completed/0。只有最后一条是完成终态。GET 审批进度 observed_at 是本次查询时间，决定、送达、应用时间须不变。

原工具投影版本 2、3 的已结审批，在下一次审批冻结图输入时经同事务的 read_prepared_approval_materials 核验。回调、暂停与终态共用已认证原文。JSONB 中对象的键序不能用于重建已发布文本。原件、序位或已发布消息冲突仍须拒绝。回归同时运行 test_framework_approval_graph_input.py 的 test_sibling_approval_preserves_published_download_descriptors 两分支和 test_framework_approval_material_slots.py。

§1241 前端消费 §1240 的三次 turn.completed 时，每次刷新持久状态，只有 session_status=completed 触发完成通知与流程完成。旧事件未携带 session_status 时保留兼容。轨迹在流式输出后进入 waiting_approval 时重新展开，同状态刷新尊重用户开合，turn.resumed 恢复处理中。回归运行 agent_web 下 npm.cmd run test -- src --maxWorkers=3 及 npm.cmd run typecheck。

§1242 人工继续和逐项审批共用 read_invocation_approval_materials。在当前 owner 冻结图输入的同一事务，按原图工具投影版本 2、3 核验 terminal 审批记录与原回执，提交后交回本次执行。waiting_approval 不产生决定。tests/test_framework_approval_pause_lifecycle.py 的两组 test_public_pause 验证已发布附件在继续等待、接收下一决定、模型前继续、二次暂停、资产前强杀并重投时保持原消息，冷进程不得增加已完成工具效果。

§1243 默认协作受限委派运行 tests/test_default_collaboration_cli.py::test_default_delegation_uses_only_the_current_project_scope，环境沿 §1239。同一套开启只读与认知委派的测试设置下，有 project_id 但无本地目录的 default 新回合保留业务治理，不提供文件工具与 task。选定本地目录时按配置提供只读能力，子代理只见 read_file、ls、glob、grep，独立分支共享根调用账本，不产生业务 Worker 任务。已绑定的恢复仍按原 Harness 继续。代码审查仍要求显式可读目录。

§1244 read_invocation_tool_materials 取代 §1242 的审批限定入口。普通工具先于双审批时，必须在原图调用来源、任务位置、ToolJob 输出、工件描述与内联正文、已发布消息及原序位相符时复用。运行 test_framework_approval_result_reconstruction.py 的两条 test_prior_ordinary 与 test_framework_approval_asset_gap_recovery.py 的 test_owned_reconciliation_seals_original_and_delivers_only_finalization。应覆盖批准、拒绝、预算封存、来源或工件漂移、原回执不变及收尾重投，不以展示链接一致替代原件核验。

§1245 tests/test_framework_approval_pause_lifecycle.py::test_pause_keeps_prior_ordinary_original_through_resume 在 §1244 的普通带附件工具后暂停。仍有兄弟审批时不得消费其决定。最后一项完成后可在模型前暂停，继续时重新获取资源。独立 Worker 资产前强杀后校验原件不变、无重复普通工具效果，重复投递不再生成事件。冷启动夹具必须提供原图声明的相同工具，不能跳过拓扑校验。

§1246 冻结图输入中的工具记录限定原前缀。后续普通调用必须有同一绑定的原生消息、执行前来源、已结 ToolJob、工件和本次已确认的请求及结算事件，禁止只按 Job 数量推断。运行 test_framework_approval_result_reconstruction.py 中 test_later_ordinary_tool_uses_terminal_material_beyond_frozen_prefix、test_later_tool_requires_its_request_and_settlement_in_this_invocation、test_assetless_reader_cannot_omit_unprepared_business_job 及 §1244 收尾全组。

§1248 普通回合已结工具与审批共用 read_terminal_tool_materials。附件下载信息、内联正文和完整工件行摘要须在读取前后及封存事务相符。仅保留无原生位置字段、无工具前缀、无工件且输出等于原 Job 的历史普通终态读取；显式空值或外来来源拒绝，待执行任务仍须完整原生位置。运行 test_framework_message_result_reconstruction.py、test_framework_message_asset_gap_recovery.py、test_framework_approval_asset_gap_recovery.py 的 test_seal_rechecks_originals_and_live_owner_after_read 以及 test_framework_unsealed_result_reconstruction.py 的两组普通回合附件参数。

§1250 终态共用 read_terminal_tool_inputs 与 project_terminal_tool_materials，取代 §1248 的 read_terminal_tool_materials。真实治理在执行前拒绝或缺少处理器时允许没有 Job，原请求、非重放结算、时间、原生消息和展示槽位必须完整一致。执行 test_jobless_refusal_survives_approval_asset_gap、test_terminal_jobless_tool_needs_exact_governance_pair、两类资产空窗和未封存恢复的 refused 参数、test_controlled_case_result.py 的 test_preexecution_refusal_is_a_real_result_but_never_external_tool_evidence。核对无新增 Job、外部效果、审批决定或重复收尾。

§1251 暂停结果的每项审批必须对应唯一 Job。按原应用序位核对全部普通记录，包括无 Job 的执行前拒绝。运行 test_framework_approval_pause_lifecycle.py 中 test_pause_keeps_jobless_refusal_through_resume、test_pause_keeps_prior_ordinary_original_through_resume、test_paused_result_original_reader_rejects_database_and_native_drift。待审批、模型前及独立进程资产前强杀后，核同一消息、原请求与拒绝、未决审批及原图继续，不得重复执行。

§1254 开启 QA_RUN_LIVE_RUSTFS_TESTS=1，在已授权的测试服务运行 tests/test_framework_terminal_objects.py。测试只向新建随机桶写入本次 Session／Turn 对象，完成后确认清空自有对象并移除自有桶。普通消息、审批前后工具与已批准工具的终态重建，必须在 Job 和工件行一致后验证实际字节，在进入封存事务前再次核对，事务内比对同一批引用和数据库原件。对象等长变更不能签发后继。沿用待恢复任务已有摘要格式，校验不证明跨存储原子性。

§1255 v4 F §14.1。运行 test_live_redis_task_delivery、test_agent_v2_worker_contract、test_redis_scoped_runtime 及 §1255 所列消费方。首投仍走原 dispatcher。待确认消息已达空闲阈值后，不兼容 v2 制品轮询不得改变原 PEL owner、交付次数或空闲窗口。分页越过不兼容前缀，真实 XCLAIM 仍须拒绝刚续租的消息。兼容读者只收到 Redis 实际交接的原件，坏消息仅由当前持有者隔离。正式用例终态 ACK 与结算须可在停新接入时读取，执行资格仍查 PG。默认非 v2 消费者继续使用 XAUTOCLAIM，不新增 Redis ACL 或流。

§1256 v4 F §14.1–14.3、H12。在 §1249 的独立离线双制品环境运行 test_framework_worker_retirement.py、test_framework_installed_application_inventory.py。保留单次交接并增加常驻双进程。重复投递同一终态原件，首个不兼容进程继续轮询，超过两倍原空闲阈值仍须保持原消费者、一次投递。兼容进程启动后核对双方各一次原任务开始、一次延后、一次只读 ACK、两进程仍在线、原流和数据库不变。父进程不接管或 ACK。保留 resident-worker-handoff.json 与既有单次交接、备份恢复证据，不据本机试验宣告生产全局排空。

§1257 A2-2、C §11、H05/H10/H11。启用 QA_RUN_LIVE_RUSTFS_TESTS=1 并运行 test_framework_terminal_objects.py 与 test_framework_approval_pause_lifecycle.py。暂停材料的读取、封存和收尾加载均需核对审批及普通工具的真实字节。保持描述符、行与长度不变，替换对象后必须拒绝，不得重执行或改写原阶段。对象读取期间用第二连接 NOWAIT 验证 owner 和工件锁已释放，工件行变化必须在最终事务中检出。

§1258 v4 A2-2、C §11、H07/H10/H11。按 §1258 运行 test_framework_terminal_objects.py、test_framework_graph_input_asset.py、test_framework_approval_pause_lifecycle.py 及派发、待恢复与 P0 消费方。已发布审批暂停丢失工具槽位或对象等长变更，首次 /resume 须返回 409。受理后同键请求复用原回执，新归档与冻结图输入前仍须验证真实字节，拒绝时不得新增模型或工具效果。两次同键请求同时读取普通和审批工件，最终只有一个任务及一条 Outbox。

§1259 在 §1258 原公开继续测试中保留 later_copy。已发布快照即使图状态完整相同，后插另一 ID 与更高版本也不得凭原提交证明创建继续任务。核对 409、原任务列表和原阶段不变。

§1260 双审批和人工继续在图输入冻结之前共用对象核验。运行 test_framework_terminal_objects.py::test_approval_reentry_authenticates_objects_before_graph，核对普通工具、已完成 B、真实读取时另一连接变动工件行、完整原件四场。检查实际心跳、即时取锁、B 回执、A 执行次数和图请求次数。按 §1260 复验六个原强杀窗口、原生终态及 Delta。

§1261 原应用提交的 ACK 验证。首次收尾与重入要逐字段比较助手消息及 JSON，核对相同 ID、正文、原时间和元数据，已有阶段、Memory 和调用次数都不变。普通消息 ACK 后继仍不可重新获得结果写权限。见 test_controlled_case_finalization.py 与 test_framework_finalization_projection.py。

§1262 正式用例结果依赖真实 ToolArtifact。开启 QA_RUN_LIVE_RUSTFS_TESTS，按 §1262 运行 test_controlled_case_result_asset.py::test_formal_result_requires_original_tool_object 九场及跨层回归。替换对象不得通过活跃读取、首次封存、再封存、加载或新收尾。对象读取期间另一连接能即时锁定双租约，任一失效均须按原异常拒绝。已有应用提交仍可只读确认原助手消息，模型和工具调用数、原数据库事实和正式结果不变。

§1263 正式后继继续前的原件审计。按 §1263 运行 test_controlled_case_approval_successor.py，B 工件等长替换后，A 的领取、运行准备、开始、首次发送与原图执行均须拒绝。保留历史停车回执，Redis 仍待确认，原生检查点、调用数和租约外业务事实不变。对象读取期间另一个连接变动工件行、owner 或 RunItem 租约须拒绝。原件完整时 B 再 A 各执行一次，并复验真实 Dispatcher、强杀及回执丢失窗口。

§1265 在 §1264 环境运行完整 test_framework_worker_retirement.py。upgrade 与 rollback 必须使用同一对固定源码归档，独立核对原绑定、两个常驻进程的 release_reference 及实际源码。证据的 direction、bound_release、standby_release 标识角色，原有 old_owned_processes 是交接前原绑定进程，resident-current 为待命制品，版本以归档为准。每方向验收审批前延后、实际完成、关闭新接入、迟到投递只读 ACK 与双进程并存。四存储入口仍按 HEAD 单独出具证明。

§1266 清点 Runner 日志和计算备份引用时保持 SQLite 实际文件身份。按 §1266 运行 test_runner_inventory_reads_exact_journal_filename 的四个组合，刻意让同目录存在另一份合法日志，分别核对含 # 和字面 %20 路径的任务、分派、工件及目录摘要。不得写入源文件或把另一日志的事实标为指定来源。

§1268 保留审计用真实 RunnerJournal 和服务端状态源生成未决条目。按 §1268 运行 test_retention_audit_requires_original_unfinished_runner_records。缺恢复文件报告 runner_recovery_files_unavailable，同名错误归档须验证失败，正确归档保持审计可读且不改源文件。严格恢复的负例都在接触目标前失败。

§1271 按实施记录运行 test_isolated_runtime_closes_expired_agent_cleanup_and_own_redis_keys。待 Redis 自然到期，由原 reaper 交付，核对真实 skipped 回执与原任务身份。只清理已结清且归属本次夹具的逻辑 Agent 键，外部绑定和其他命名空间保留。冒烟强杀与共享夹具消费者须复验。

§1273 在 §1271 的过期夹具验收增加 registered 对照，Redis 物理租约须自然失效，原登记须真实存在。停止自有进程后用现有 reaper 生成交付，校验原 skipped 回执与 Redis 键状态。复跑正式 API 的 stop_before_admission，保持原待处理任务和停止证据。

§1274 运行 test_isolated_runtime_releases_only_persisted_session_event_caches，使用真实独立 PG 建立两个 Session，在同一测试 Redis 生成两者及另一无归属 Session 的派生事件。夹具须按停机后持久化 ID 清理 events 与 event_seq，第三份原字节须不变。复跑正式 Main/CLI 的完成和停止场，验收库须回到基线。

§1276 v4 A3/C/E §10–13、H06/H07/H10。沿 §1275 的真实 Chromium 与 PG/Redis 回归，Main 生命周期场通过 isolated_runtime 注入同一测试 Settings，校验实际租约命名空间、浏览器资源连线、健康检查及关闭。执行前后默认 qa:quota:limits 的 DUMP 必须相同，夹具自己的配额键须清理。真实回放 Worker 的 Outbox、ReplayService 和消费队列应使用同一个本次专用流。保留终态重复投递断言，关闭消费者后核对本次流和死信键不存在。

§1278 v4 A3/C/E H06/H10。将 test_recording_graph_store 放在 test_memgraph_resource_cleanup 之前执行。录制图 live 测试删除本场子图后必须经 RecordingGraphStore.close 关闭 Bolt driver，六类 owner 关闭场逐一核对实际连接一条、关闭归零和幂等。历史 nested-frame 原始抓包暂从 Git 取相同字节到独立目录复验，原工作树缺件须保留失败记录。

§1279 v4 E 的图知识正式 ID／旧 scope 两场。用项目目录中正式 project_key 对应行的「详情」入口进入项目，核对该项目的具名图谱节点统计与原概览响应。动作筛选须显示原事件加全局行，维持原输入属性、正式项目隔离、API 重启与 PG 事件全等。测试结束确认每个自有子图节点为零。

§1296 v4 E §12.2、§13.4、§17.2.3。HTTP 性能报告以 run_id 唯一入库。首次保存后，同 ID 只确认原项目、计划、引擎、后端、状态、运行意图、目标、JSONB 指标、裁决、起止时刻及来源一致的重放。任何差异保留首份记录并返回保存失败，沿用 performance_metrics_identity_conflict 日志和原 analyzed 报告重试流程。不得通过覆盖同 ID 将失败改成可选基线。新测量须使用新运行。test_performance_metrics_schema_lifecycle 使用原 k6 依赖缺失结果及受限角色验证并发冲突、完全相同的重试和失败基线隔离。test_ai_stream_history_live 另验 SDK 历史身份不可被 HTTP 写入采用。

§1299 v4 A3/F §10.1、§17.2.5。isolated_runtime 释放测试库前，postgres-finally.json 保留原始 postgres_resource_cleanup_table 行和查询历史，并从同一条 SQL 保存以 task_id 为键的 resource_cleanup_postimages。test_performance_fixture_evidence.py 在释放后以 cleanup_snapshot 还原类型，原 SQL JSON 直接用于 validate_cleanup_result_commit 和 reconcile_cleanup_receipt。完成须匹配原提交，失败和缺失仍为未知，修改时间戳即为漂移。旧导出缺少快照时不能仅按 status 结清、确认交付或释放配额。

§1300 v4 A3/C §10.1、H06/H11。Docker 清理首次执行和只读查询使用同一份持久分配与完整租约。两端已绑定时必须是同一个完整容器 ID。首次执行允许 PG/Redis 尚未完成双写，仍须核对实际清单的 UUID、名称、命名空间与围栏。只读缺失证明要求 PG 已绑定。test_resource_cleanup_query_journal 在首次交付逐项改动十个身份字段，必须保留失败回执、原待清理资源及配额，不能调用 Docker。test_resource_cleanup_entrypoint 覆盖四种绑定组合，真实容器另跑 test_live_resource_leases 的迟到创建、失租、强杀与原回执恢复。

§1301 v4 A3/H06/H11。docker ps -a --no-trunc 的容器清单须完整解析。test_docker_route_error_status.py 验证截断、混入坏行、非对象、短或缺失 ID、名称或标签类型异常不得形成空清单或部分成功。清理失败不结算，GET /api/v1/docker/overview 走现有脱敏 502，保留合法空清单、空标签、CRLF 与 JSON 字符串内的 Unicode 分隔符。日志只记录操作、失败类别、错误类型和退出码。

§1396 清理和孤儿盘点沿用同一解析器。已有容器 ID 时按完整 ID 查询，创建响应丢失时按 qa.allocation_id 查询，孤儿盘点按 qa.lease_namespace 查询。只读取 ID、Names、Labels，避免 Docker 的全量 JSON 格式请求所有容器的可写层大小。服务端过滤仅缩小查询范围。删除前仍需核对原租约、分配记录、名称、标签和绑定，再使用完整 ID。查询失败不重试、不推定目标不存在。管理页保留包含大小的完整清单。以 test_cleanup_inventory_avoids_unrelated_snapshot_usage、原损坏清单反例及 JMeter 依赖现场共同验收。

§1302 v4 A3/F §10.1、§14.3、§17.2.5。test_framework_database_backup_inventory 在同一只读快照用原分配与完整 SQL 后像核对 Docker 清理结果，再移除租约及提交证明。test_framework_database_manifest 验证已绑定不等于已清理。仅唯一、同一目标且核对完成的回执可将该分配排除出保留列表。无绑定、无回执、目标不全、跳过、冲突和漂移均保留。旧清单的脱敏字段不能补证原 SQL，审计输出不授权删除、结算或重投。

§1303 v4 F §14.2–14.3、H12。私有清单 v7 为只读观察，v8 必须与原生 PG 归档同一导出快照，审计 v4 合并已绑定和无绑定任务计数，另报无绑定数、ToolJob 覆盖与保留 ID。任务未知状态及暂停、恢复中、等待审批、未决 Job 和关联审批都要保留。缺表不能等同零条。test_framework_database_manifest 覆盖旧版往返、缺字段、身份重复、跨 Session 审批和快照冲突。审计 complete 只表示观察范围齐全，不证明已排空。旧 v1–6 不补新字段，本节无新格式默认写入。

§1304 v4 F §14.2–14.3、H12。test_framework_postgres_inventory_backup 使用隔离源库和恢复库，按 §1062、§1064 形状创建三个排队消息和一个已批仍等待的工具任务。显式 --include-work-activity 在原有只读事务中采集 v7，配对导出 v8。清点前后全库表摘要必须相同，导出后并发改变源 Job 不能改变恢复结果。CLI 观察、原生 dump 及附带 checkpoint 闭包的导出均核对对应版本。旧命令仍输出 v5/v6，未匹配同会话的审批不可归到 Job。

§1308 v4 E §12.1、H09/H11。tests/fixtures/receipt_contracts/provenance.json 记录历史回执样本的 Git blob、来源摘要、选取路径和文件摘要。路径 -1 表示末条，空路径表示完整 JSON。用历史混合报告验证仅一次纠正，保留错误引用、数字路径、截断、旧序列化与 200/false/0/null 断言。受控 CLI 中的合成错引与原始报告分别验证。

§1309 v4 E §6.2、§10.1、§12.1、H09/H11。test_agent_case_receipt_correction 对首次评估和接手使用同一持久请求与响应。两份原件均须属于原项目、运行、条目、原执行 attempt、纠正调用、阶段和摘要，大小与 SHA256 相符。请求必须无工具，原 trace 与固定图吻合。只有 invoking 的旧调用保留未知，已保存响应不取当前模型配置或重新发送。目标桶依当前对象服务解析，桶变更需核对原件，不自动改写引用。

§1310 v4 A3 §10.1、H06/H11。test_execution_cli_database_cleanup 用真实 Redis 消费组和 PG 回执复现仅有逻辑 Agent 的清理。浏览器流须为空且仅有本轮指定消费组，pending 与 lag 均为零，才可在原 WATCH 事务内一起退出。未决流和来源不明的消费组须保留原键及交付，逻辑 Agent 仍要留下原 SQL 回执。

§1311 v4 E §12.1–12.2、H11。test_case_effect_expected_sources、test_scene_expectation_contract 从 tests/fixtures/expected_sources 读取固定历史文档、用例、场景和候选回执，来源与脱敏变换见 provenance.json。场景使用实际 live-delivery 样本，保留人工预期 2、5、0、false、null 及无预期步骤。不得用实际响应代替人工预期。

§1312 v4 E §12.1、§13.3、H11。统一原文短引用和文档预期的重叠位置计数，使用逐偏移扫描，"11" 在 "111" 中计两个位置。规划 T/V 短引用、文档 expected compiler 和 scene 共享 literal_occurrences。

§1313 v4 C §11、H10。流式 AgentLoop 的显式中断必须与暂停保持不同终态。图操作完成后只发 `turn.interrupted` 与 `runtime.turn_completed`（`termination_reason=interrupted`），不发 `turn.paused`。`test_agent_loop_pause.py::test_stream_turn_emits_interrupt_event_without_misclassifying_it_as_pause` 覆盖该契约。离线 H10 回归 34 过；真实 PG/Redis 复跑在 bigdata-major 的 docker exec 临时 PG 初始化阶段超时，未进入 live 测试，不能据此宣称环境验收通过。

§1314 v4 C §11、A2-2、H04/H10/H11。使用现有 `bigdata-major` 的 Redis DB4 与隔离 PG19 运行 `test_framework_approval_pause_lifecycle.py`，验证审批中暂停、原件封存、继续、冷 Worker、资产前后强杀、兄弟审批保持 pending、重复暂停和拒绝分支。全组 82 过、0 skip、0 deselect。数据库为独立临时目录，结束后正常停机；DB4 三条历史空浏览器流仅只读核对，长度均为 0、TTL 为 -1，未删除。中继 ConnectionResetError 仅出现在客户端主动断开场，未导致测试失败。该结果覆盖审批暂停生命周期，不能代替其它 P0 恢复窗口、各模式 E3 或 F 跨机发布。

§1315 v4 P0 §8.3–9、C §11、H04/H07/H10/H11/H12。开启 `QA_RUN_LIVE_RUSTFS_TESTS=1`，沿现有隔离 PG19/Redis DB4 运行 `test_framework_message_pending_recovery.py`、`test_framework_delta_replay_order.py`、`test_framework_native_terminal.py`。真实 RustFS 对象场不再 skip，覆盖模型调用 pending reservation、祖先 Delta 顺序、native terminal messages、checkpoint/pending 漂移、恢复接管和对象字节变化拒绝。最终 128 过、0 skip、0 deselect，JUnit SHA256 `aa41669f811d325b2199ee0fe6b747aa977280481e1e6aa9d8120c0ed37cf782`。独立 PG19 正常停机，DB4 三条历史空流仍为 XLEN 0、TTL -1。该组关闭了本批 RustFS live 缺口，不能代替 P0 其它图窗口、各模式 E3、跨机发布或供应商质量门。

§1316 v4 P0/A2-2 §8.3–9、H04/H07/H10/H11/H12。沿 §1315 开启真实 RustFS，运行 `test_framework_graph_input_asset.py` 与 `test_framework_approval_recovery.py`，验证冻结图输入摘要、原生暂停继续、独立 Worker 接管、审批决定恢复和兄弟审批顺序。扩大组首次 135 过、1 失败，失败是 `denied-after_applied-reconcile_before_commit` 替换 Worker 在 45 秒窗口内未处理完，保留 JUnit SHA256 `b21300fdb10f101204f7b8db574546fa3bf041a4235a20daa0cc9db96a7939f2` 及 pending 三条消息证据。未修改代码，按 TDD 先保留真实红样本；单独重跑该精确参数后 1 过／88.95 秒，JUnit SHA256 `c4a6b061e774b91840090b1cddba999fb86e42246f7dc1459c88dae9d8997085`。因此本节报告为扩大组 135 过 1 败、失败参数复跑 1 过，不宣称首轮全绿。独立 PG19 正常停机，未接触共享 PG。

§1317 v4 A1/A2-3 §8.3–10、H04/H05/H06/H07/H10/H11/H12。沿现有隔离 PG19、Redis DB4、RustFS live 入口运行应用投影、终态收尾和部分投影恢复三组测试。118 过、0 skip、0 deselect，覆盖暂停应用提交、唯一 finalizer、settlement/finalization 后继、原 owner 失租、资产／快照／事件／消息／验证漂移、提交前后强杀和重复收尾。JUnit SHA256 `ee0901da5dabdfa0368ff566198b1eadfeA1e79d2b38280c5ed2ae8496c99a4b`（文件摘要以命令输出为准）。独立 PG19 正常停机，DB4 三条历史空浏览器流仍为 XLEN 0、TTL -1。该组关闭应用投影链本机 live 出口，不能代替完整 A1/A2/A3 公共矩阵、各模式 E3、F 跨机与供应商门。

§1318 v4 P0/A2-2 H04/H07。审批批准与拒绝各跑无二次强杀、对账提交前和提交后强杀。核对每个强杀消费者的原投递，由禁止重执的独立 Worker 重领，处理数与 pending 身份对应，PEL 和待发布 outbox 均为空。任务、回执、Job、完整消息与快照、事件、调用与效果均不得变化。原参数先发现两条未 ACK，补齐实测后定向 1 过、审批和图输入 136 过，无跳过。§1316 历史超时原因仍待确证。

§1319 v4 C §11/H10。AgentLoop 普通与流式入口在图前后等待暂停查询时收到显式中断，均须在该边界中断，分别执行零次／一次图操作，保留原因和唯一终态。已知中断不阻塞在查询上，查询失败向上传递。定向 10 过，实库消费组 172 过，真实模型读取冻结用例 1 skip，供应商门保留。

§1320 v4 C H07/H10。暂停查询前后的执行 owner 与注册记录必须一致，注销并重新注册同一函数也视为新的注册。迟到结果不得进入图、覆盖或借用后继暂停原因。6 个交错反例通过，扩大 211 过、1 个真实模型用例跳过。官方框架与本地受控模型、独立 Worker、真实存储的范围见实施记录。

§1321 v4 §13.4、§17.3。run_test_quality_gate.py 的每个分组在收集前丢弃继承的 RUN_LIVE_* 与 QA_RUN_LIVE_* 变量，只按 PROFILES 还原已声明的开关。报告只含已知开关，targeted/diagnostic 不继承模型请求权限。对直接执行 pytest 无影响。正式脚本的定向控制回归 50 过，release_ready=false。

§1322 v4 D §13.4。代码审查评分 CLI 在目录、捕获、裁决、基线报告及归档原件、比较策略解析时拒绝任意层重复键。冲突输入应退出 1，保留脱敏失败报告。六场原误判已拒绝，评分及导出 79 过，独立 API／Worker／CLI 与本机模型 5 过。真实供应商和独立人工评分保持待验。

§1323 v4 F §14、H12。本机 147d18f81 与 c6fbe0205 两个源码制品双向交接和两场四存储恢复 14 过。官方内部 66 过，三项未提供的可选管理能力各 1 skip。两组归档摘要一致，确认后 pending=0，原记录及源清单不变。只覆盖本机独立环境，没有启用生产灰度或进行跨主机切换。

§1324 v4 B/C H08/H09/H11。二次摘要须绑定前次原生事件、被覆盖前缀和实际摘要输入，恢复按原检查点顺序和当前回调证明复核。普通摘要的输入哈希保持不变。实际 SDK 历史对照、冷 Worker 与原失败定向通过。扩大 315 过 2 败，根图选择位置和旧读者格式仍待收敛，禁止据此启用新写入。

§1325 v4 C H09/H11。未发送或已结算的根调用在第一次成功前必须核对冻结请求，漂移不能解锁后续调用。子代理继续按原生位置选择。两项实库红测已转绿，模型导入、SDK 位置、子代理及强杀摘要回归 163 过。

§1326 v4 B/C/F。仅原生二次摘要的模型 intent 携带整数 summary_source_version=2，缺省继续使用历史直接输入算法，读者不得按另一算法重试。旧严格读者应在领取前延期，已知坏数据仍按校验失败处理。旧源码对照及独立 PG19.0／pgvector 0.8.7、Redis DB4、冷 Worker、真实 RustFS 和本机受控模型回归 385 过，未开放生产。

§1327 v4 A2/B/C。历史摘要以原生检查点预算中的完整记录为准，不授予重发权。原模型位置只可消费精确结算的响应。首次与二次摘要强杀冷 Worker、自然失租、重投、审批和 P0 终态共 254 过，无跳过。该强杀新增参数使用本机受控 Chat Completions 服务。

§1328 v4 B/C/F。原 298 项参数集逐项核对相等，287 保持通过、9 从失败转通过，2 项仅内存实现跳过，真实 PG 对应参数通过。原五秒心跳超时未再现，未据此判断持锁根因。

§1329 v4 F H12。13eb61d08 与 eaf4bddbd 两对离线安装，双向交接后 PEL 为零、原 PG 行及流条目保留。两场四存储恢复清单通过。外层 14 过，官方内部 66 过、3 个未提供的可选扩展跳过。两制品都可读版本 2，本机测试不覆盖真实跨机与生产存量。

§1330 v4 B/C/F H09/H11/H12。只允许原生任务、来源与未发送证明一致的根摘要使用原槽。恢复链接仅在该处写 pending_summary_attempt_id，原 Stage54/55 及 v5/v6 证明不变，旧 eaf4bddbd 在领取前延期。未消费摘要不能进入主调用。Chat Completions 本地两个强杀窗口通过，跨层 990 过，未发真实供应商请求。

§1331 v4 P0、B/C。四协议本机服务的摘要预留强杀 8 场、Chat 二次摘要 2 场、审批原生比较 6 场和普通对照 6 场通过。二次摘要历史账本及最后主响应必须完整相等。真实 RustFS 与独立进程实测，供应商验收仍保留。

§1332 v4 F H12。eaf4bddbd 与 bcb5a2d84 离线制品升级和回滚均无新增模型调用或执行尝试。待审批和原 ToolJob 两场四存储恢复通过。外层 14 过，官方内部 66 过、3 个未提供的管理扩展跳过。未验证生产自动路由、跨机和存量排空。

§1333 v4 B/C H09/H11。冷进程摘要阈值漂移不得绕过原主模型 ready 或 completed 选择。媒体和历史卸载前按原生位置拒绝，任务待对账。子代理兄弟位置和主调用后续位置仍可正常工作。同一旧检查点新增两条结算保持拒绝。真实强杀 7 过，扩大 265 过，均无跳过。

§1334 v4 B/C H09/H11。已选中原摘要但冷 Worker 未触发时，ready、completed 均须保留 recovery_required 及原 attempt 诊断，不能结算普通 failed。双方向四场强杀、重投与无新增副作用通过，单测 40 过、扩大 269 过，无跳过。

§1335 v4 D §13.4。historical_regression_pair 目录须有两例不同身份、两份不同 Git revision，至少一项已知问题。无效目录评分退出 1，不产生通过分数。合法目录仅捕获一例仍 partial。原 CLI 五个错误通过样本已拒绝，扩大 84 过。

§1336 v4 D §13.4。同次历史对照的 capture_kind、model_key、runtime_version、environment_sha256 不一致时报告 inconsistent_pair_fields，保留逐例数据，整体最高 partial。比较时混合基线同样不能授予通过。逐例 Prompt 和临时端点指纹可不同。四个误过已修复，联合 93 过。两份本机捕获均待独立裁决。

§1337 v4 E/F §13.1。Agent_Server 内运行 `python -X utf8 -m scripts.system_acceptance_inventory --output <新文件> [--evidence-root <历史 JUnit 目录> ...]`。仅核对目录指名文件，matched 仅对应历史摘要与指定函数范围，无目录为 not_checked。八模式均为本次 not_run，另六项 placeholder。实际 pytest 选择为 `python -X utf8 -m pytest <acceptance.target> -v -rs --tb=short`，隔离环境、开关、原命令与授权边界见 history.section。清单不启动任何测试或服务。

§1338 v4 §13.2。收集时跳过的模块不产生运行条目。质量报告用 collection_skips 单列节点，CLI 摘要给数量，系统汇总保留节点，旧报告未知。即使其他用例全过也只能 partial。缺失全部测试或收集错误仍保留 pytest 非零退出。外层 88 过。

§1339 v4 E/A3 UI。真实 Chromium 和 Redis Worker 共享原持久检查点，先验已完成前缀，再按真实未决序号继续。滚动经只读验证后继续，未知点击停止且不重发。失租为持久写后协程取消，非独立进程强杀。两场及扩大 33 过，无 skip/deselect。§1337 历史索引改指本次两场。

§1340 v4 E/F。录制和回放权限及录制草稿时间线使用固定 Git 历史会话和 8 条事件，字节 SHA256 不符即失败。JSON 原文按标签定位并保留完整内容断言，真实丢响应后一次提交、单用例单版本与重新加载通过。扩大 38 过。

§1341 v4 E/F。12 个消费者共用固定 Git 历史原件校验，显式场景草稿路径仍可使用。扩大 92 过，0 skip/deselect。包含受限 PG 版本、CDP 暂停恢复及并发草稿，历史模型证据不计作新供应商调用。

§1342 v4 A3/E。Canvas 坐标定位只读，恢复验证和失败填写的真实点击均须为零。普通点击、双击必须与页面事件对应。Chromium、回放服务及产品扩大 37 过，0 skip/deselect。

§1343 v4 A3/E。两个独立 CLI 之间强杀接管，实际 Chromium 失去填写状态时禁止后续提交，保留原检查点与人工核对理由。仅在页面可验证时继续。46 项回放和产品、8 项界面、3 项索引通过，无 skip/deselect。测试项目准入替身，本机目标。

§1344 v4 E。诊断轮询只认对应项目、录制、任务、请求和摘要，不能使用其他终态填补空页。120 次未找到终态须显示原请求号，过期读取不能回写。前端 27 过及构建通过，使用模拟接口。

§1345 v4 P0/E/F。9c6f0d55f 与 e23ea092b 离线安装、双向交接和两场四存储恢复 14 过。官方 saver 66 过、3 个管理扩展 skip。e72f6ed97 前端 85 文件 703 过，原审批强杀、Delta、原生终态与真实产品 41 过。外层三组无 skip/deselect。本机复验不开放生产。

§1346 v4 E。回放丢响应在服务端 201 后向本机浏览器注入 503。该次 POST 恰一次，核对时 GET 原件全等，刷新不增加业务效果。近期列表缺行只允许用户明确使用原编号重试。完整前端 708、产品与服务 4 过，无 skip/deselect。

§1347 v4 F。配对清单带与不带任务活动都要核对显式隔离端口。修复测试漏传 with_work 后 CLI 参数 9 过，0 skip/deselect。

§1348 v4 D/E/F。在 Agent_Server 使用 `python -X utf8 scripts/run_test_quality_gate.py --profile v4-local --output-root <私有目录>`。必须显式指向独立本机 DATABASE__POSTGRES_HOST、非 5432 的 DATABASE__POSTGRES_PORT、DATABASE__POSTGRES_DATABASE，本机带逻辑库号的 DATABASE__REDIS_URL、QA_ISOLATED_RUNTIME_REDIS_URL、QA_REPLAY_WORKER_SHARED_REDIS_URL。预检独占空库，另备可用的隔离 MySQL、RustFS、Chromium、Firefox 和数据库工具。选择 FRAMEWORK_BACKUP_POSTGRES_CONTAINER 时必须另给独立 FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT。目录可能含测试原件，不提交。核对 7 模式 23 个参数、收集、执行、清理及首尾指纹，安全 not_run，供应商开关关闭，release_ready=false。实测 23 过，API 另 94、报告与端口 25 过，均无 skip/deselect。独立 PG 的 14 次 Session 锁超时另查。

§1349 v4 A2/C/E。正式收尾在同一游标共享一次历史解析。Session 写后要再次核对实际任务、RunItem、Attempt 和执行权，不能用预检前的回执覆盖变化。评估后重读保留。真实 PG 等 166 过，正常 CLI 前后各 1 过，终态重投额外效果 0，无 skip/deselect。

§1350 v4 D/E/F。fb397f9dd 七模式 23 过，无 skip/deselect，安全 not_run。API 七场应用提交前竞争 0、评估前仍有 5 次。e23ea092b ↔ fb397f9dd 离线安装、双向交接和四存储恢复 14 过，官方 saver 内部 66 过、3 管理扩展 skip。严格保留 v3/v4 均过，生产路由仍关闭。

§1351 v4 A3/F。指定 namespace 的重投、查询、结算与审计必须核对原 absence_observation 的 lease_namespace。Docker 和浏览器写入后均复验实际观察。备份缺 bound_at 保留分配。11 项红转绿，扩大 473 过，无 skip/deselect，历史 13 笔中 9 笔缺回执仍 unknown。

§1352 v4 P0/A3/F。06f7ca47c 原审批强杀与严格终态、清理证据、fb397f9dd 双向交接及四存储恢复，85 过无 skip/deselect。官方 saver 内部 66 过、3 项管理扩展 skip。限本机。

§1353 v4 D/E/F。06f7ca47c 运行时 v4-local 23 过，收集和执行无 skip/deselect，源码与产品指纹复核一致。安全 not_run，真实供应商保留，release_ready=false。API 评估前两次租约竞争，六场终态重投均无额外调用和业务效果。

§1354 v4 §13.4。06f7ca47c 两组加图输入、最终投影，共 544 过无 skip/deselect，含 §53 和 §1316 原强杀。前端 708 过，typecheck 和独立目录 build 成功。候选指纹同 §1353。

§1355 v4 A3/C/D。四传输并行断连要求对应分支有唯一 failed，取消不伪造终态，已完成兄弟保留原事件身份。原 233 项中 11 败，本节收敛 8 处断言，16 过、扩大 124 过。两项暂停恢复失租和一项上传前超时仍未结。

§1356 A2/C。阶段 UPDATE 后、事务提交前再次校验原执行权。真实持锁过期须回滚，18 过、扩大 80 过。§1355 三场中上传取消通过，两条短租约停车仍在目标 gate 前超时，保留失败。

§1357 P0/C/F。保留官方 BaseCheckpointSaver 遍历、task_path 和严格消息比较，祖先按物理父链每页最多 32 行，仅单次读取有效。20 个 v2 或 36 个 v4 检查点各 2 次查询，官方内部 66 过 3 扩展跳过，扩大 98 过。原两场均完成停车，另有显式继续时过期 1 败。



§1358 C/A2-3。手动恢复在当前租约确认后立即启动统一心跳，覆盖准入、提交复用与图执行。f1358red 旧准入延迟失租 1 败，最终 f1358live 8 过、f1358manual 3 过、f1358ownership 36 过，首次续租拒绝负例 1 过。
