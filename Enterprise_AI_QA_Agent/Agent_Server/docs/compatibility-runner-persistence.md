# 兼容性 Runner 状态持久化

`CompatibilityRunnerService` 使用配置的 `data_dir/compatibility/runner_state.json` 保存 Runner、任务和工件索引。临时文件写入后替换正式文件，替换成功才推进内存中的已提交快照。HTTP 请求只有在本次变更成功保存后才返回成功。

写入、序列化或替换失败时，服务恢复上次已提交的 Runner、任务和工件索引，记录 `compatibility_runner_state_save_failed`，API 返回 **503** 和固定错误正文。上传索引提交失败沿用已有工件补偿删除；补偿失败记录 `compatibility_artifact_cleanup_failed`，原始提交错误仍返回给调用方。临时文件清理失败也单独记录，不删除目录或正式文件。

503 表示状态未能安全读取、校验或提交，不是工具尚未执行的证明；重新提交结果与重新执行工具是不同操作。工具已有外部副作用时，需要对账并保留原结果，不应因为收到 503 就重跑工具。新版 CLI 已保存确定的待提交报告，使用领取身份与幂等回执重传；未知执行/旧协议上传结果仍需核查。

缺失状态文件允许初始化空服务。存在但无法读取、JSON/编码损坏、未知 schema、集合格式或记录不合法、重复身份的文件会触发 `CompatibilityRunnerStateError`，阻止初始化并保留原文件。日志仅记录类型、系统错误号及数量，不复制结果、元数据或验证失败的输入值。恢复前应保留原文件，核验备份及外部任务实际状态；服务不会自动清空损坏文件或把无法确认的执行结果标成成功。

该实现仍是单服务实例的 JSON 存储：没有新增跨进程锁、数据库事务或掉电持久化保证。内存保留一份已提交 JSON 值用于撤销失败保存，历史保留/大目录容量和多个进程共享同一路径仍需单独治理。

派发入队在原服务锁内先核对整批身份，再插入或保存。批内 task_id 重复、跨 dispatch 复用已有 task_id，以及同 dispatch 改变任务集合、plan_id/version、environment_id、case_ids、Runner selector、mode_calls 或所提供的业务 metadata，均抛出固定 ValueError，留下 `compatibility_dispatch_identity_conflict` 和 reason_code；冲突不写文件或插入批次前缀。原 dispatcher 的 product、product_access_manifest、environment、cases 即使在重放中省略也必须一致。JSON 规范化比较保留布尔、整数和浮点的区别，plan_version 取派发本身，不接受 task metadata 覆盖。

相同原定义可在 queued、completed、recovery_required 状态下只读返回原任务，不重置结果、领取或时间，不保存 JSON；输入和初次／重放返回值均为深拷贝。Runner 新增的 executor 等观察 metadata 不要求重放重新提供。这里比较的是现有任务中保留的定义与上述 metadata，并未新增不可变的任意历史 metadata 档案；报告可写 metadata 与正式冻结来源的边界仍需另外验收。同身份重放不是外部副作用对账、重试或正式用例通过证明，原单实例 JSON 限制保持。

Runner 报告不能替换或补造派发所属的 plan_version、product、product_access_manifest、environment、cases。提交和 journal 对账共用 `runner_task_report_metadata`：原来源保持原值／原缺省，executor 等观察仍可保存；被忽略字段留 `compatibility_report_dispatch_metadata_ignored` 的身份、原因和数量日志，不打印正文。报告回执仍摘要完整原请求，不能删掉被忽略字段后另造回执；同领取同报告仍幂等，不同报告仍拒绝。旧任务不补造来源；旧服务曾保存的来源覆盖记录不会被重写，新读者将其与原 journal 比较为 drifted。对账按规范化 JSON 保留布尔／整数／浮点差别，非有限值不能作为确认依据。此规则保护五项原生派发输入，不是任意自定义 metadata 历史保护或正式 RunItem 身份／领域裁决证明。

正式治理工具上下文同时具有原 case_action_binding、tool_job_id、tool_key、call_id 时，唯一兼容 runtime 在入队前为每个 task 保存 `metadata.case_action_origin`：上述三项工具身份与原绑定完整 JSON。派发输出、ToolJob输出及JSON任务使用同一来源，覆盖项目／Run／Item／attempt／Session／Turn／固定项phase和上下文／原调用摘要；同名模型参数和公开 context_bundle 不产生此引用。该字段与五项原生输入共用报告保护、同派发重放校验；Runner不能覆盖或给旧任务补造。缺治理身份的直接／交互／历史路径保持缺省，正式绑定但缺工具身份记录 `compatibility_case_dispatch_origin_unavailable`，不猜测或回填Job。引用用于与原Job对照，不是执行权、不可伪造签名、最终Runner报告或正式裁决；独立矩阵结果求值与裁决仍待实现。

正式固定项声明 compatibility_plan 时，Assessment 的三个既有入口共用领域检查 `method="server_compatibility"`。当前原工具只入队、报告仍为 not_assessed，所以检查明确保留 `status="not_run"`、`actual=null`、`reason="runner_matrix_not_assessed"`，保存原矩阵与SHA及实际工具观察引用；模型省略checks、仅比较回显计划或提交passed布尔均不能代替领域裁决。模型静态比较的真实结果仍保留；有检查而未全执行时，原聚合器的Verification为partial，正式声称passed的条目为blocked。结果读者验证原检查，需求执行写入拒绝把未裁决矩阵当执行证据。当前没有正向矩阵裁决器，已接线的异步只读观察不授予领域通过；该待验要求不是新的队列、审批或自动重试机制。

原兼容工具新增 `get_dispatch_result`，输入为原 `origin_tool_job_id` 和 `dispatch_id`，沿原治理工具及审批策略执行。仅原固定执行上下文可读：ToolJob须是同Session／Turn／attempt／固定项的兼容派发，原CaseActionBinding除本次调用摘要外一致，原计划／有效选择仍匹配冻结源；JSON任务集合与原Job的runner_queue全量一致，每项原身份、定义和受保护来源严格相等。正式工具装配注入原ToolJobService，HTTP计划入口不能用公开context_bundle构造绑定。无归属／漂移返回明确source_mismatch；缺必要服务显式报错。

读取在原RunnerService锁内用 `read_dispatch_snapshot` 深拷贝同一派发，不沿普通list/report的心跳回收路径；不领取、续租、重派、改原Job／Runner状态或JSON。治理调用仍生成本次查询自身的正常ToolJob观察。返回 `scope="compatibility_dispatch_observation_only"`、`execution_authority=false`、`adjudication_status="not_assessed"`、原任务快照和 `runner_terminal`；Runner状态全部终结也只表示交付终结，工具仍partial。结果／工件索引是原Runner观察，未读取工件字节、验明实际目标效果或授予领域通过。四协议的图内第二次工具查询及原generation/repark审批已在同进程真实存储中验证，见实施记录§653；独立Worker、轮询／等待恢复及最终矩阵裁决仍单独验收。原选择解析由派发／读取共用，合法逗号字符串和重复／反序选择保持。

`CompatibilityResultAggregator.unassessed_matrix()` 是当前派发格式的唯一领域未裁决投影；初始工具输出、HTTP报告、只读查询、正式固定矩阵检查与公共Verification均消费它。Runner的completed／failed／cancelled数量继续作为交付事实保存在汇总／证据中，不能成为领域断言的通过／失败数量；公共Verification为not_run、三个断言计数为0，并携带not_assessed／runner_matrix_not_assessed。正式用例仍计入其必验但未执行的矩阵标准，因此保持blocked；legacy适配器同样不因完成计数或工件中的passed文字通过。安全日志记录原tool_job_id和原因，不打印原报告正文。

这不是增加一层恢复门或将任意已有领域断言忽略：当前兼容格式尚未保存经独立求值的矩阵断言，正向领域裁决器仍未实现。后续须从原Runner／固定矩阵证明独立断言并由同一领域聚合器发布事实，不能让各消费方再从任务计数猜测。历史已存Verification不重写；原等待／恢复仍受既有制品和材料契约约束，本变更不自动修复旧分裂记录或升级其恢复权限。

心跳过期、Runner 记录缺失和服务启动恢复发现未完成的 `assigned` 任务时，直接进入 `recovery_required`，原因是 `assignment_outcome_unknown`。任务已派发就可能到达外部执行器，缺少模式调用开始标记不证明未执行。服务器不再因预算尚有余额自动重新入队，也不把中断改成工具成功或失败。

自动待核查保留原 Runner、assignment、任务定义、结果、工件、错误、模式调用执行元数据、已有 `retry_history` 和次数，不归档、不清空、不生成新 assignment。记录 `recovery_source=restart/heartbeat` 与核查时间；缺失 Runner 归入 heartbeat 回收路径。原领取只用于证据关联，不是继续写入或执行许可：权威报告、上传、模式调用开始/完成均拒绝，上传的外部存储 await 后也重新核查。符合原领取引用的迟到报告只可追加独立的非权威观察，仍返回拒绝，规则见下文。其他排队任务仍可领取，重复读取/服务重建不反复改写待核查记录。报告与前端明确提示核查原 Runner 日志、目标状态及副作用，只有显式包含 `recovery_required` 的人工 requeue 才沿原入口归档并重排队；默认仅重跑失败任务不会包含它。该入口不自动查询目标，不证明已经对账或停止外部执行。

原 `orchestration.compatibility_runner_max_automatic_retries` 配置与环境变量 `ORCHESTRATION__COMPATIBILITY_RUNNER_MAX_AUTOMATIC_RETRIES` 继续兼容读取，默认 3、最小 0，不改变设置 schema；上限只保留为历史诊断信息，**任何值都不授权重派未知 assignment**。已有 `automatic_retry_count` 不递增或重置，缺此字段的旧记录保持缺省，不从最近十条历史猜测次数；人工重排队仍按旧格式归档、累计 `retry_count` 并重置兼容计数。原 `automatic_retry_budget_exhausted` 待核查记录仍可读取且保留其原因，不改写成新历史。预算和核查字段归服务器所有，派发元数据/Runner report 不能覆盖；正式 Settings 读取 orchestration，简化平面设置仍受支持。单服务 JSON 并发限制、跨机器 Runner 排他、目标对账与停止回执仍未解决。

自动待核查留下 `compatibility_task_recovery_required_staged`，记录 task、Runner、assignment、原因、来源与兼容计数；该事件表示暂存，持久化失败仍由既有保存错误及回滚日志说明，不冒充已提交。待核查写入被拒绝时留下 `compatibility_task_recovery_write_rejected`。沿现有日志 formatter 的标量白名单输出诊断，不打印任务正文、结果、原始 metadata 或凭据。

每次 poll 领取在任务 metadata 中生成新的 `assignment_id`。本仓库 Runner 注册时声明 `assignment_fencing_version: 1`，报告和上传 JSON 使用顶层 assignment_id，模式调用请求使用同名查询参数；服务器对这些领取强制核对身份，缺失或旧值返回 409，外来报告 metadata 无权修改身份或降级校验。领取身份用于区分执行轮次，不替代 API 鉴权。

上传在外部存储 await 后再次核对开始时捕获的领取身份与待核查状态，换轮或转待核查则拒绝挂入任务并尝试补偿删除。模式桥捕获独立执行 ID 与冻结定义，逐项、进入实际 handler 前和收尾时复核；旧执行不能派发后续项或更新新一轮、待核查及终态任务的元数据。失权返回拒绝，已返回材料另存非权威观察，详见末节。只有人工重排队将原身份记入历史，下一次 poll 产生新值；自动中断保留原身份，不授予新执行权。

旧 Runner 未声明协议时，缺失身份的普通写入继续兼容；显式提供旧身份仍会被拒绝。兼容缺失身份的旧报告无法完全隔离，需升级旧部署的 Runner。即使旧客户端不发送身份，本服务上传的异步提交及模式调用完成仍使用服务器捕获的身份复核。新版 CLI 的恢复阶段见下文；旧客户端和未知副作用仍需单独处置。

携带领取身份的报告保存规范化请求 SHA-256 回执。相同身份、相同内容的再次提交只返回已保存终态，不改文件、心跳、结果或工件索引；旧身份、终态后的不同内容仍返回 409。规范化字段使用请求 DTO，状态别名先按既有规则归一化，JSON 对象键排序；不是只按 summary 判断相同。没有身份的旧报告继续按原终态规则拒绝重复。回执随当前任务持久化，重新排队时清空，不允许下一轮复用。新版 CLI 使用该契约恢复 report_ready 阶段，不重新执行工具或上传日志。

在 `Agent_Server` 目录运行：

```powershell
uv run --no-sync python scripts/run_test_quality_gate.py --profile targeted --target tests/test_compatibility_runner_persistence.py --target tests/test_compatibility_runner_service.py --target tests/test_compatibility_mode_skills.py
```

持久化用例使用独立临时目录，分别检查坏文件、临时写入失败、替换被拒绝和无法序列化的值。它们是受控健壮性契约，不是生产磁盘事故复现；正常注册、领取、报告、人工重试和上传的既有用例同时验证成功路径。错误前后文件、内存、API 状态及上传补偿均有检查。

领取身份回归通过普通人工重试后同一 Runner 再领取、提交上一轮请求验证隔离，不替换时钟或抛执行异常。CLI 测试以成功 ASGI 传输调用正式路由和服务、使用 dry-run 和空模式调用；另有受控存储等待竞态，不称为真实 RustFS 故障或完整外部执行链路。

依据：项目现有 `MCPServerStore._load_catalog` 的损坏文件明确报错策略、`settings._DataImportBodyLimitRoute` 的路由处理模板，以及本服务既有临时文件替换和上传补偿实现。公共 DTO 字段与 URL 保持不变，新增 503 错误行为。

新版 CLI 默认在当前工作目录 `.compatibility-runner/<服务器与 Runner 身份哈希>.sqlite3` 保存本地事务日志，可用 `--state-file <稳定的本地绝对路径>` 指定。恢复必须使用相同路径、服务器 URL 和 runner_id；更换目录/URL不会自动搬迁日志。SDK 构造函数新增可选 state_file，省略时只保留当前进程状态；调用结束须 close，CLI 在 finally 中关闭。无需新依赖，使用 Python 标准库 sqlite3。

领取批次一次事务入库，逐项记录 queued → executing → executed → uploading（旧协议）/uploading_idempotent（已协商）→ report_ready。执行前提交 executing；得到结果后先保存完整 executed 结果，上传成功后先保存完整报告，再发 report。报告确认成功才删除本地待办。报告响应丢失/503 后，客户端重启原样重传 report_ready，只有服务器当前领取仍允许写入或已有匹配终态回执时才能确认；不会再次执行或上传。服务器重启/过期已将领取转为待核查时返回 409，本地保留 conflict 与原报告，不自动提交或抹除证据。run_once 返回本次确认报告的数量，待核查/冲突不计成功。此前无 dispatcher 的内部续跑队列不在本客户端修复范围内。

恢复 queued 项前查询正式任务列表核对当前 Runner、assigned 状态和领取身份；已换轮或已转待核查则保留 conflict，不执行旧任务。404/409 的报告/上传冲突也保留本地证据和原因。executing 或旧协议 uploading 被中断时，客户端不能证明副作用/远端工件是否已提交，默认转本地 review；唯一新增的自动恢复范围是下文带原内置模式桥标记、且查询核验原结果成功的交付。其他情况保留原结果，不伪造 failed、不重传无幂等身份的上传。review 不影响同批其他任务；同一 task_id 的后续领取也暂停，防止旧部署自动换轮绕过未知结果。review 是本地阶段，不等同于服务器 recovery_required；服务端自动中断治理也不依赖原客户端仍在线或共享同一日志。未知工具副作用对账及证据化人工处置接口仍未完成。核查前应保留数据库与关联证据，不应通过更换日志路径来绕过。

日志身份包含版本，身份不匹配、坏 SQLite 文件或非法阶段拒绝启动并保留原文件。`.sqlite3.lock` 连接持有 SQLite 排他事务至 close/进程退出，同一路径的另一个进程不能操作日志；主数据库仍可逐次提交阶段。不要删运行中的锁文件；只支持有可靠文件锁的本地磁盘，网络共享、多机器同 Runner 身份、多路径启动没有全局排他保证。数据库含任务与完整结果，应放在 Runner 专用私有目录并按部署权限管理。确认成功项从本地移除，未知/冲突项保留，长期归档和容量治理仍需后续实施。

验证包括正式 API 提交后受控丢弃 report/upload 响应、关闭并重新打开客户端、剩余批次恢复，以及两个真实 Python 进程竞争同一日志锁。写入 executing 后正常退出的子进程仅验证阶段持久化和操作系统释放锁，未执行工具，不能称为真实进程崩溃事故。普通人工重试后恢复旧 queued 项验证身份核对；坏文件和不完整批次是受控健壮性契约。未验证掉电、网络盘、真实供应商或长时间运行。

SQLite 使用依据：[Python 3.11 sqlite3 文档](https://docs.python.org/3.11/library/sqlite3.html)的事务提交、参数绑定和连接关闭接口，以及 [SQLite 事务说明](https://www.sqlite.org/lang_transaction.html)的 BEGIN EXCLUSIVE。项目参考为服务端持久领取身份/报告回执和正式任务 outbox 的提交顺序；Runner 客户端此前没有独立持久日志实现。

新版工件上传请求新增可选 `upload_id`（1–128 字符），必须与 `assignment_id` 一起提供。缺少领取身份返回 400。服务器按当前任务、领取身份和上传 ID 查持久工件回执；规范化全部请求字段并以解码后内容的 SHA-256 参与摘要。同身份同请求返回原工件，不再次存储或写索引；相同上传 ID 的不同内容/标签/元数据等返回 409。缺省 upload_id 的旧请求保持原行为。报告内嵌工件和上传 metadata 不能覆盖服务器维护的上传回执字段。

上传先校验当前 Runner/领取、查回执；存储 await 后重新核对领取、待核查状态和回执。两个请求同时存储时，只有先提交者挂入任务，另一个返回已有回执并补偿自己的对象；每次对象存储前缀包含该请求的 artifact_id，避免删除已挂接的同名文件。旧对象 URI 无需迁移。回执在终态文件中保留；服务器重启把未完成 assigned 领取保留为待核查，原身份的写入也被拒绝，不因为匹配上传 ID 绕过恢复或身份检查。进程在对象存储成功但索引保存前退出仍可能留下孤儿对象，未声称跨存储原子提交。

新版服务在注册响应 metadata 声明 `artifact_upload_idempotency_version: 1`，客户端只依据服务器声明启用，不把用户 metadata 中同名值发送出去。确认支持后，Runner 日志上传固定使用本次领取内的 `runner-log-v1` ID，并将上传前阶段保存为 uploading_idempotent。响应丢失后，重启先注册协商，再从保存结果重传同请求，得到原工件后持久化最终报告并提交；不会重跑工具。旧服务未声明能力、无领取身份、原日志为 uploading、或当前服务不再支持时保持 review，不推断重传安全。SDK 在处理任务前应 register；回退旧客户端不能读新的幂等上传阶段，将拒绝而非盲重放。

普通相同请求、不同内容冲突、终态文件重载与旧身份拒绝，以及受控上传提交后丢弃响应/客户端重开均有回归。并发存储等待使用隔离替身验证两个不同 URI 及只删除未挂接者，不是一次真实 RustFS 故障验证。未知工具执行、旧协议上传、人工恢复接口、长期证据归档、跨机器 Runner 排他与多进程 JSON 存储仍需后续治理。

新版领取请求增加三个可选查询参数：`request_id`、正整数 `sequence`、`epoch`，三者须一起提供（缺项 400）。limit 仍为 1..20。服务器注册响应声明 `poll_request_idempotency_version: 1`、当前 poll_epoch 和 poll_next_sequence；客户端过滤用户 metadata 中这些服务器字段，收到声明后才启用。SDK 的 poll_tasks 参数和前端 pollCompatibilityRunnerTasks 的可选 receipt 参数已同步。

每个 Runner 保存最新一份冻结批次回执（含空批次），与任务领取一起提交 JSON。相同 epoch/sequence/request_id/limit 返回该冻结响应，不再次派发；心跳过期回收可能另行持久化待核查状态，回执重放本身不创建新领取。同序号不同请求/参数、过期序号、越序或旧 epoch 返回 409。下一请求须为最后序号加一，以顺序号避免被淘汰的旧 ID 重新变成派发请求，不保留无界的请求历史。重注册、heartbeat 不能覆盖回执和代次；回执非法明确返回状态错误并保留原状态。服务重建保留原回执，未完成领取则保持原 assignment 并转待核查；客户端收到冻结旧快照后仍核对当前 assigned 状态与身份，不能借回执重跑旧尝试。正常清理离线 Runner 后重新注册生成新代次，旧请求不用于新 Runner。

客户端发请求前将 UUID、limit、sequence 和 epoch 保存至 SQLite pending_poll。响应收到后，整批 queued 项入库与 pending_poll 移除在同一事务；任何失败保留原 pending_poll，不执行半个批次。响应丢失后客户端重开并注册，继续使用原请求的完整四字段，不能按新注册响应中的下一序号跳过未确认领取。收到整批并成功入库后才推进本地下一序号。旧服务器无能力声明维持原协议，不能恢复早先未返回的领取；若已有新协议 pending_poll 而当前服务不支持，则明确停止并保留日志供核查，不退回无身份请求。

验证：普通重复领取/重注册、同请求文件不变、不同参数冲突、heartbeat 不能覆盖回执、空批次重传、过期请求不能领取新任务、服务重开和离线 Runner 清理重建；另有正式 poll 提交后受控丢弃响应及 SQLite 非法批次事务检查。后两项是受控恢复/健壮性契约，不是生产网络事故。仅支持同 Runner 单个未确认领取、同一稳定本地日志；多机器/多日志同身份会产生序号冲突，服务端多进程 JSON 并发仍不安全。恢复日志不会清理未知执行证据，缺失日志或旧协议的历史领取仍需对账。依据为既有报告/上传回执、本地 RunnerJournal 事务及 `Agent轨迹与协议鲁棒性.html` 的幂等/补偿原则。

## 本地 journal 与服务端报告的只读对账

`CompatibilityRunnerClient.reconcile_journal()` 读取每个本地 entry 对应的 `GET /api/v1/compatibility/tasks/{task_id}/snapshot`。新端口在现有服务锁内读取已提交任务并返回深拷贝，不执行心跳过期回收、不分配新 assignment、不写 JSON。普通 `/tasks` 列表仍保留原有回收行为，**不得作为对账查询的 fallback**。新端口沿用既有 API 访问控制，不扩张 Runner 的写权限。

对账先核对原 task/dispatch/plan/environment、固定用例/模式调用、assignment 与 Runner，再用报告提交路径共享的状态归一化、DTO 摘要、结果投影和 metadata 规则核对原报告。`completed/report_verified` 仅表示本地原报告与服务端当前终态回执及投影匹配；`server_status` 仍明确保留 `completed/failed/cancelled`，失败报告核对成功不等于测试通过。工件仅核对索引归属与结果投影，未读取或验证其实际字节。

本地报告缺失、服务端回执缺失、非终态或 snapshot 404 均保留 `unknown`；原身份、固定定义、回执或结果漂移为 `drifted`。404 也可能来自尚未升级的服务器，不能推断旧任务没有执行。HTTP 503/网络错误原样传播；HTTP 200 的非法正文明确报协议错误，只记录类型，不输出私有输入/结果。查询不删除 entry、不改 phase，不把任何分类变成执行、重试、上传、报告或 ACK 权限。

在 `Agent_Server` 目录使用原服务器 URL、原 Runner 身份和原私有 SQLite 路径运行：

```powershell
../.venv-framework-v2/Scripts/python.exe -m src.application.compatibility.runner_client `
  --base-url <原服务器URL> --runner-id <原Runner身份> `
  --state-file <原SQLite绝对路径> --reconcile-only
```

CLI 不注册、不发心跳、不领取任务；每个 entry 输出一条只含身份/状态/摘要的 JSON。要求日志文件已存在，不能以新空日志替代原证据；`--once` 与 `--reconcile-only` 互斥。仍使用既有本地排他锁，应在原本地客户端释放锁后查询，不要删除锁文件；这不证明远端进程或外部副作用已经停止。SDK 未传 `state_file` 的进程内 journal 仍可调用只读方法，但不能获得跨进程证据。

CLI 沿用原 `_json_request` 传输，本步没有新增 Bearer 凭据配置能力；启用全局 Bearer 认证的环境会将未授权请求以 401 原样拒绝。不能为运行此命令关闭认证、改用普通列表或绕过网关；这些部署仍需通过既有授权 API 调用方式读取 snapshot。

测试包含真实 SQLite/JSON 文件、正式 ASGI API、提交后受控丢弃报告 ACK、以及在 `executing` 提交后真实终止本地 journal 子进程。强杀子进程不执行领域工具，ASGI 传输不代表真实供应商/浏览器/压测/扫描 Runner。新增受控本地文件副作用与结果丢失测试，验证服务重建、心跳过期/Runner 缺失后，另一 Runner 与独立日志不能再次领取该任务，原 journal 仍可只读核对为 unknown；它不是真实领域 Runner 验收。独立迟到报告观察已按下节接入，但外部执行结果查询、观察核验/升格、有依据补偿及停止回执仍未完成；本接口不把这些缺口变成已验收能力。

## 迟到报告：独立的非权威观察

`POST /api/v1/compatibility/runners/{runner_id}/tasks/{task_id}/report` 仍拒绝待核查、已换轮或终态后不同内容的权威写入。若请求精确匹配服务器记录的原 Runner/assignment，则在既有工件集合追加 `type="runner_late_report"`，返回原 **409** 与 `detail`，并增加 `observation` 回执。Runner 注册记录已清理但任务仍保留该原引用时同样只保留观察，仍返回 **404**。不存在的任务/Runner 关联、缺失或未知 assignment 不创建观察；旧客户端不带 assignment 的报告不能据此生成证据。

准入只认当前任务的原领取，或人工 requeue 保存的最近十条 `retry_history.previous_runner_id/previous_assignment_id`；不按 summary、工具名或结果相似度猜测。派发 metadata 和 Runner report 不能注入服务器历史，上传与内嵌工件 metadata 不能伪造 `runner_report_observation` 或 `__content_text`。这不是新增认证机制，领取身份仍不能替代现有 API 鉴权。

回执 scope 固定为 `compatibility_runner_report_observation_only`，`authoritative=false`、`execution_authority=false`；含 task/dispatch/plan/environment、原 Runner/assignment、规范化报告 SHA-256、稳定 artifact_id 和 observed_at。报告沿正式回执的 DTO 及状态归一化规则保存，工件 ID 绑定 task/Runner/assignment/报告摘要。同报告重投复用原回执与时间且不写文件，状态别名或对象键顺序不产生新观察；不同内容追加独立工件，不替换已有观察。最近历史被淘汰后只能查询或复用已存在的同内容观察，不能据此补造新的旧尝试报告。

保存只写独立工件索引，不改任务/Runner、心跳、assignment、任务时间、原结果、错误、模式执行元数据或 `task.artifacts`；因此汇总通过率、正式报告与权威证据数不变。观察在 JSON 原子保存成功后才返回回执，保存失败沿既有规则回滚内存并返回脱敏 503，不伪称证据已入库。工件冲突、回执格式或身份/内容漂移也返回 503，保留原件、不覆盖或静默重建。

查询复用现有出口：

- `GET /api/v1/compatibility/artifacts?task_id={task_id}&artifact_type=runner_late_report`：候选观察工件索引，可再按 dispatch_id/runner_id 过滤；type 仅用于检索，不能代替服务器回执、完整引用与内容校验，也不是权限证明。
- `GET /api/v1/compatibility/artifacts/{artifact_id}/content`：校验完整回执、规范化内容、摘要、原任务绑定及工件引用后返回原报告 JSON。

原报告作为 `storage_backend="inline_text"` 的工件 metadata 存在私有状态文件中，列表 metadata 的 `__content_text` 与 content 端口均可包含未脱敏业务正文；必须沿现有访问控制保护文件、备份与查询结果，不能把它们当作脱敏诊断输出。HTTP 拒绝回执和日志不返回/打印原报告正文。记录 `compatibility_runner_report_observation_committed/reused/invalid` 及身份冲突事件；现有 formatter 仅扩展 artifact_id/task_status 标量诊断，不输出任意 metadata。

**观察回执不是成功报告、ACK、执行/重试/补偿许可或领域测试通过证明。** CLI 收到 404/409 仍将本地完整报告保留为 conflict，不删除 journal，也不因观察而增加 processed 数。真实 CLI + SQLite/JSON/正式 ASGI 路由测试在受控本地效果发生、日志上传及 report_ready 保存后重建服务；报告被留存但不结算，客户端重开不再次执行。该证据不是远端领域 Runner、实际进程停止或 E3 验收。

公开成功 DTO、原 URL 和 JSON schema_version=1 保持不变；观察使用工件原有可选 metadata，旧读者可按旧工件结构读取，但不会因此具备新校验能力。新增错误正文仅附加 observation，原客户端/前端仍依据非 2xx 和 detail 处理，不需要升级为成功 DTO。本步没有新增观察专用 UI、自动核验/升格或调度器，也未证明旧/新版本多进程混写 JSON 安全；仍须保持单服务写入，不能把兼容读取等同滚动部署验收。

## 模式桥：执行代次、临调用校验与独立结果

`POST /api/v1/compatibility/runners/{runner_id}/tasks/{task_id}/mode-calls/execute` 只允许当前 `assigned` 任务开始。空列表也不能在任务终态后取得新执行权。同一批次 running/completed/failed/partial 后仍拒绝再次执行；查询已保存工件不会再次运行工具。

开始时服务器生成 `mode_calls_execution_id`，将 task/dispatch/plan/environment、Runner/assignment、execution ID 及固定 case_ids/runner_selector/mode_calls 的规范化 SHA-256 保存为 `mode_calls_execution_reference`，返回 detached 任务快照。人工 requeue 将这些字段归入原历史并清空，下一次领取/执行产生新身份。客户端派发/报告 metadata 不能写入这两个服务器字段。内部 `finish_mode_call_execution` 的消费方须带入口的 execution_id，不能只凭当前 assignment 收尾。

模式路由在每项前复核；同一引用与调用下标通过服务器 `ToolExecutionContext` 贯穿两处 context 重建，写入原 ToolJob metadata。ToolRuntime 在 ToolJob 等待结束、进入真实 handler 前，再复用同一服务校验当前任务状态、Runner 心跳、原 assignment/执行代次/定义、调用 ID/位置/工具/参数；校验失权不转普通失败记录、不继续 sibling。调用 ID 含 execution ID，新轮次不会复用旧调用 ID。原有保留参数忽略规则继续生效，工具参数或 context_bundle 不能授予服务器模式身份；恢复引用不能移除原 ToolJob 的模式身份来绕过校验。

本校验不构成 JSON、ToolJob 数据库与外部操作的整体事务，也不能撤销已准入的 handler、已发送请求或其内部后续操作。没有实现远端停止/查询回执、强制终止 handler 或跨进程 JSON writer fencing。服务中断后仍沿原规则保留 `recovery_required`，不凭执行预算或空输出自动重派。

批次返回时，在服务锁内再次核对原执行权，并将冻结定义、执行引用、已经返回的 `mode_call_results`、完整桥响应和仅异常类型的 `error_type` 保存为独立 `type="runner_mode_execution"` 工件：

- 原执行仍合法：工件与批次收尾 metadata 同次原子保存，成功响应字段不变；任务仍为 assigned，正式结果仍由 Runner report 提交。模式异常保存已知返回前缀、标记原批次 failed，再返回固定 **500** `Mode call execution failed unexpectedly.`，不回显异常正文。
- 原执行已失权：不执行下一项，不修改 task/Runner/心跳/任务时间/新批次 metadata/正式结果/task.artifacts，只保存独立材料；仍返回 **409**，Runner 记录缺失时为 **404**，附带 observation。即使最后一项返回成功，也不能将收尾拒绝包装成 `ok=true`。
- 回执 scope 固定为 `compatibility_runner_mode_execution_observation_only`，`authoritative=false`、`execution_authority=false`；包含原执行引用、规范化内容摘要、稳定 artifact_id/observed_at。它不是任务报告、ACK、重试许可或领域测试通过证明。冻结定义/返回内容可含业务正文，拒绝回执和日志不输出它们。
- 新工件须对应当前或最近十条服务器历史中的原执行引用。内容相同的迟到保存复用原回执且不写文件，不同内容追加；原引用被历史淘汰后只能查询或复用已经保存的同内容观察。摘要、规范化正文、回执或绑定漂移返回脱敏 **503**，不覆盖原件；保存失败回滚内存，不声称副作用未发生。

查询沿现有 `GET /api/v1/compatibility/artifacts?task_id={task_id}&artifact_type=runner_mode_execution` 及工件 `uri` 的 content 端口；content 会校验完整冻结回执、定义与内容摘要、稳定 ID 和 task/工件绑定。type 只用于检索，不能代替上述校验。独立工件不计入正式报告的证据数或通过率；列表 metadata 的 `__content_text` 与 content 均可能包含未脱敏业务数据，必须保护状态文件、备份和 API 访问。

CLI 遇到模式桥 404/409 仍将原 SQLite entry 保留为 conflict，不报告成功、不上传/报告伪造的失败结果、不 ACK。正式 main + SQLite + ASGI + 受控本地文件效果测试验证重开不再次执行。此证据及真实 ToolRuntime/InMemoryToolJobStore 的临调用测试，不代表真实供应商、领域 Runner、PG/Redis 独立 Worker 或 E3/E4 验收。没有新增观察专用 UI、自动升格或有依据补偿。

## 模式桥：已知结果只读查询与原交付恢复

合法模式批次收尾时，服务器将 `mode_calls_execution_result_artifact_id` 与完成状态、返回条数、完成时间和独立结果工件同次保存。失权保存不能写这个引用。开始新批次和人工 requeue 清空引用，人工历史保留原值；派发与 Runner report 过滤同名外来 metadata。旧版完成记录没有引用时，不扫描工件猜测原结果，也不补造历史引用。

新增只读端口：`GET /api/v1/compatibility/runners/{runner_id}/tasks/{task_id}/mode-calls/execution?assignment_id={原领取身份}`。沿现有 API 访问控制，必须提供非空 assignment_id；它不是认证凭据。服务锁内只读，不执行心跳回收、续租、领取、工具调用或保存。查询不依赖 ToolRuntime；返回 detached 数据。DTO 的版本为 1、scope 为 `compatibility_runner_mode_execution_result_only`，始终 `execution_authority=false`：

| status | reason_code／条件 | 结果与权限 |
| --- | --- | --- |
| available | result_available：当前 assigned、原 Runner/assignment、心跳有效，执行引用/冻结定义、明确绑定工件、收尾状态/计数/时间、原内容/摘要/回执均一致 | 返回原 evidence 和非权威 observation，仅供原内置客户端恢复结果交付；不是执行许可、ACK、任务完成或真实测试通过证明 |
| unknown | execution_not_started / execution_running / execution_result_unbound | 不返回 evidence，不推断工具未执行，不自动重发 |
| conflict | assignment_superseded / task_not_assigned / runner_unavailable / runner_lease_expired | 不返回其他领取或失权结果，不恢复旧轮次 |

缺任务返回 404；引用、内容、摘要、收尾绑定漂移或损坏返回固定 503，保留原状态。服务重启仍将 assigned 转 recovery_required，查询不能复活它；迟到观察仍只用于核查。available 只证明原桥响应已确定返回，不证明 waiting/partial 中的外部效果已结束或停止。

内置 `server-mode-calls` 执行器在实际发送前，将已有冻结任务的 SQLite executing.reason 事务保存为 `mode_calls_execution_v1`；保存失败不发送。此标记绑定内置报告转换职责，不凭重启后的 `--executor` 配置推断原操作；仅直接调用 SDK 的 execute_mode_calls、旧 executing、HTTP smoke 和没有日志的 SDK 调用不自动获得该恢复资格。SQLite 表结构和身份版本不变，旧读者仍把 executing 转 review。

客户端恢复时只 GET 原领取查询，并核对严格 DTO、原 task/dispatch/plan/environment、冻结定义、原结果摘要/回执、调用顺序与聚合语义。available 后，正常执行和恢复共用 `_mode_call_report`，先保存 executed，再沿原上传／report_ready／幂等报告／ACK 链路交付，不再次执行工具。成功响应丢失、原批次异常的已保存失败前缀均走此链路；失败报告不是工具成功。查询后换轮仍被上传／报告的原 assignment 校验拒绝。恢复结果的 SQLite 保存失败只允许再次查询；报告 ACK 丢失继续重投完全相同的原报告。

unknown/conflict、旧服务查询 404/409 保留 review；网络／503／非法成功 DTO 保留原 executing 并显式报错，不 fallback 普通任务列表或执行 POST。正常模式响应的 JSON／传输损坏、身份/顺序/数量/聚合矛盾也保留原标记，不包装成新的 failed 报告。`--reconcile-only` 仍只做原报告对账，不执行这种交付恢复。桥聚合与查询验证共用规则，`waiting_resource`、`waiting_children` 与其他非完成结果计为 partial，不能误报 completed；内置报告仍沿既有规则把 partial 映射为 failed。

验证位于 `tests/test_compatibility_mode_execution_recovery.py`：正式 CLI、真实隔离 JSON/SQLite、ASGI 路由和受控文件效果，覆盖丢应答、异常前缀、类型／身份／绑定漂移、旧版本、换轮、查询失败、SQLite 提交失败、JSON 保存失败、重复报告和只读性质。不是生产网络故障、真实进程强杀、真实供应商／独立 Worker 或领域 Runner E3 验收。未新增观察自动升格、远端停止协议或 UI；前端现有泛型 metadata/工件与非 2xx 处理保持适用。结果查询仍可能返回私有业务正文，须保护 API、状态文件与本地日志。SHA-256 只证明一致性，不替代认证；单服务 JSON 的并发／掉电限制仍保留。

## 固定 API 用例输入

`CompatibilityCase.api_task` 是可选的原生 API 静态定义，复用 `ApiTaskDefinition` 的请求／断言字段；原 `ApiTestTask` 继承该定义并持有运行态，原 API JSON Schema 与序列化保持。省略／null 的 api_task 在序列化时省略，旧计划与派发摘要不增加字段。新字段必须由支持该契约的服务消费；本地实现不授权混合旧制品上线或改变生产路由。

当前固定输入仅支持绝对 HTTP URL 的 GET／HEAD／OPTIONS 自足 read 请求。不得携带响应、status、attempts、checkpoint、worker 或其他未声明字段；不接受依赖、credential auth_ref、输入绑定、认证刷新、锁或写操作，因原单任务端口不提供对应 Campaign 协调。后续这些需求仍须复用原领域机制接入。`assertions` 不能为空，case 的每条文字要求须按顺序精确对应原生 AssertionSpec.description；存在未执行 steps 时拒绝，不能静默忽略文字标准或依赖默认 2xx。

每个选定环境／固定 API case 生成一条原 `api-test-runner(worker_action=execute_task)` 调用，保留 case ID 和环境定义；不为它额外生成草稿／UI 探索。混合计划中原文字用例仍走原调用，仅将固定 API case 追加到原模式桥。同一 reviewed plan 来源检查覆盖 API URL／query／header／assertion／timeout，入队前不允许替换。

`test_compatibility_api_execution.py` 已验证真实 loopback 200／503、原 ASGI 模式桥／ToolRuntime／API executor、原 Job 和带引用结果工件、available 只读查询及重复 POST 零新增请求。API network 观察与断言只证明原请求；桥由服务端执行，不证明 Runner 的浏览器、设备或 OS，也不生成矩阵裁决。报告／正式用例仍保持 not_assessed；矩阵覆盖、环境实际来源、独立重新求值与差异裁决继续单独验收。

## 原派发查询中的独立 API 断言

正式 `get_dispatch_result` 另返回 `api_observations`（旧文字用例为空数组）。从原 dispatch 的同锁快照读取任务与**明确绑定**的模式结果；与活跃交付恢复查询共用 `_bound_mode_evidence` 校验定义、引用、工件内容、SHA、完成状态／时间／数量及响应聚合。终态允许只读证据，不放宽原 `mode-calls/execution` 的 assigned／Runner／租约条件。未绑定或失权观察不扫描、不升格；内容损坏仍沿原状态错误可见。

每个固定 API cell 按原 call_index 找到唯一 execute_task，并读取该工件引用的 native ToolJob。核对原 Session／Turn／call／tool、完整输入、执行引用／位置、持久输出与 returned-output checkpoint；工件同名 JSON 或 Runner 的 passed／计数均不能替代。用冻结 ApiTaskDefinition 核对返回任务，要求原请求 network 来源和响应状态一致，再调用原聚合器复用 API executor 断言引擎独立求值，忽略原结果中的 status／check_results 自称。缺原工件绑定、Job、响应或网络来源返回明确 not_run／零计数；身份、定义、来源或内容漂移显式失败。

每行 scope 为 `compatibility_api_request_assertions_only`，带 task／case／environment 及可用的 execution／artifact／Job ID、实际断言结果和计数；`execution_authority=false`、`environment_verified=false`。passed／failed 仅表示这些 API 请求断言，顶层仍 `adjudication_status=not_assessed`；报告／公共 Verification／正式矩阵检查保持未裁决。现有摘要不能用子级 passed 替代矩阵终态。没有新增自动等待、重试、领取或运行许可；真实环境来源及完整差异裁决仍需接入。

`test_compatibility_api_controlled_case.py` 已将固定 API 接到原四协议正式图：原模式桥使用真实 PG ToolJob，第三次实际官方 SDK 请求消费原查询输出，并引用其独立求值的 HTTP 状态与冻结期望作确定性比较。200 的该比较通过，矩阵要求仍未执行，正式结果 blocked；503（含原生结果伪造通过声明）比较失败，正式结果 failed。每窗口选定 launch×chrome 子集，实际目标请求恰一次，原生六 messages、三个模型调用、12 份模型对象和三条投递各重复 ACK 保持。此为同进程官方框架／合成供应商＋真实 PG／MySQL／Redis／受限 RustFS／loopback API，仍未验收独立 Runner、浏览器／设备环境、异步等待强杀或完整矩阵差异裁决。

## 浏览器原生环境事实

本项目 Python 浏览器运行时新增 `browser-control` 的原 command 端口：`{"action":"command","command":"environment"}`。它只读取**同一原作用域中已存在的会话**，没有会话时明确失败，不启动、导航、点击或执行页面 JavaScript。调用沿原会话锁及租约校验，可能续原租约；它不领取新 allocation，不提供新执行许可。原 CLI help 和 Registry 声明同步；外部第三方 playwright-cli 不因此获得该命令。

返回 `browser_environment`，scope=`native_browser_environment_observation_only`、acquisition=`native_sdk`、execution_authority=false。字段为 SDK BrowserType.name、Browser.version、Page.viewport_size、服务端 platform.system/release，以及原 allocation 的 ID／generation／namespace／逻辑 host_id。`launch_channel` 记录成功启动时的 SDK channel 参数，不作为浏览器产品签名证明。SDK BrowserContext.browser 可为空，此时版本保持 null；viewport 也可为空，不能补造值。观测不是页面 navigator／userAgent、当前配置字符串或调用参数的回显。

环境字段和原 stdout 经既有 MCP／ToolRuntime 输出及原 returned-output checkpoint 保存；无该字段的旧命令输出保持。`result` 仍专用于原 eval 值；下载链接继续由唯一 project_record_output 生成，读取原 Job 时复用同一投影。普通和 persistent Chromium 的真实 PG／Redis 租约测试核对页面／配置伪造不改变原生事实、原 allocation 保持、关闭后的原 native process scope 和清理回执。

当前仅补齐环境事实采集端口，尚未与固定兼容 UI 用例、页面执行证据、完整环境匹配及矩阵差异裁决汇合；字段存在不能使 API、截图或模型声明获得矩阵通过权。新增命令需匹配部署的 Python 运行时读者；本地实现不授权升级旧制品或开启生产路由。

## 固定浏览器用例执行

§659 在原 `CompatibilityCase` 增加可选 `browser_task`：绝对 HTTP URL、显式 actions 和至少一条 JavaScript／operator／expected 断言。静态模型拒绝结果、环境观察、checkpoint 和未声明字段。文字 assertions 按 API→browser 顺序完整映射执行断言；typed case 不接受未执行的 legacy steps。缺省字段从序列化中省略，旧冻结计划 JSON 保持原形。

每个选定 case×environment 生成原 `browser-control(action=execute_task)`，携带冻结 task、browser／viewport 启动参数和原环境／case 引用。无效浏览器或 viewport 在入队前明确拒绝。执行复用原 `_run_browser_automation` 的启动、动作、截图／HTML／transcript 和 finally 关闭链；按真实 ToolJob ID 隔离会话。fill 保留空格，wait=0／scroll=0 不被默认值替换。断言读取原 CLI eval 的 typed result，复用 VerificationService 比较规则；同一会话读取原生环境和 page_url，保存 definition／observations／checks／计数及原 allocation 引用。返回 completed 只表明执行链已收尾，task_result.status 是本页断言结果，均不等于矩阵终态。

原模式桥从服务器冻结的 case_action_origin／CaseActionBinding 继承 Session 和 project／run／item／attempt／plan 身份，领域执行 Turn 继续使用原 dispatch_id；根关联身份不等于原生图循环所有权，不能让子 Job 混入父图直接工具的精确消息清单。完整父 Turn／绑定仍保存在原派发来源；子调用不获得父 CaseActionBinding、case_execution_managed 或额外执行证明。新子 Job 记录 `compatibility_mode_scope=original-case-root-v1`，读者按该格式核原 Session、dispatch Turn 和正式身份；无标记历史 Job 保留旧 Session／Turn 规则，不改写历史。旧无来源任务不从 Runner 报告补造正式身份。原 API 读者共享相同身份投影，根身份漂移亦拒绝。Registry JSON Schema 根 `$defs`、前端类型与静态输入同步；匹配读者部署之前不开放新格式。尚未实现浏览器原件独立求值、完整环境匹配及矩阵裁决，report／query／正式领域要求继续未裁决。

## 原生浏览器断言与环境要求读取

§660 在原 `get_dispatch_result` 增加 `browser_observations`：只从已明确绑定的模式工件定位唯一冻结 browser-control 调用，再读取引用的 native ToolJob。API／browser 共享原 Session、dispatch Turn、根身份、调用、输入、执行引用／位置与 returned-output checkpoint 的核验；browser 的工件索引须数量／身份一致，含下载链接的模型输出用原唯一 `project_record_output` 重建比较，不将 raw payload 与模型投影混比。

定义须与冻结 browser_task 完整相等；逐条 typed observation 要求位置、同一 session、page_url、allocation 对应原生 SDK 环境。无绑定／Job／原生环境或 allocation 明确 not_run；来源、定义、页面关联或原输出漂移拒绝整次读取，不返回正文。原 status／checks／计数与 Runner passed 声明不参与求值，复用原比较器从实际值重新计算所有断言；重复读取及服务重建不执行页面，不改原件。

原环境材料须显式含 implementation_version／scope／acquisition 和真正 JSON false 的 execution_authority；DTO 的生产端默认值不能用来为缺字段的历史材料补造 native 来源。截图／HTML 在此只核原工件索引与模型投影关联，不以其文件内容代替 typed 页面断言，也不声称已重验全部媒体 bytes。

行 scope=`compatibility_native_browser_assertions_only`、execution_authority=false。`environment_status` 为 matched／mismatched／unverifiable，`environment_verified` 只在显式要求全部匹配时为 true；逐字段检查原 provider、SDK engine、精确版本、主机 OS／release、viewport 与声明的 driver。运行端口是本机 Playwright，不能用 Runner 自报 OS 替换主机事实。原生材料没有设备真实性证明；品牌不能只由 channel 参数证明，具体版本也不能证明 latest／stable／current，未定义的组合 driver 标签保留 unverifiable，不武断推成 mismatch。仅比较 EnvironmentSpec 显式字段，不把任意 metadata 解释为可执行要求。此处的 passed 仍只属于页面断言和已列出的环境要求；完整选定矩阵覆盖、差异与领域终态尚需聚合，report／正式检查继续 not_assessed。固定任务目标提取也沿既有执行安全策略：browser `execute_task` 读取 task.target_url，固定 API 读取 task.full_url，兼容执行只读取 selected case 的 native target；legacy plan 仍读取实际 product.entrypoint。不会扫描 assertions、javascript、expected、notes 或未选 case。原 host／IP、trusted resource scope、metadata 阻断规则没有第二套实现。
