# Deep Agents 新回合路由与存量执行控制

本说明对应 v4 §14.2 和实施记录 §106，描述当前实现，不是生产灰度或 E4 回滚演练的验收证明。

## 固定版本 saver conformance（v4 H12，实施记录 §312）

`tests/test_framework_saver_conformance.py` 调用官方原样 `validate()`，测试输入为
`checkpointpostgres==3.1.2` 标签的官方源码（revision
`fde3068970679184b68d3d068a92c83c966a4888`，conformance 源码版本 0.0.2）。
不安装该测试包、不更新应用依赖；测试先核对全部17份Python源码的固定摘要，只规范化Git换行。
开启 live PG 后，缺源码或摘要变化会明确失败；未开启时沿既有 live fixture 规则跳过，跳过不能算H12通过。

可在独立参考目录使用 `git clone --depth 1 --filter=blob:none --sparse --branch 'checkpointpostgres==3.1.2' https://github.com/langchain-ai/langgraph.git <参考目录>`，
再 `git -C <参考目录> sparse-checkout set libs/checkpoint-conformance`，核对上述 revision。
在`Agent_Server`设置`RUN_LIVE_POSTGRES_TESTS=1`、`RUN_LIVE_REDIS_TESTS=1`、`PYTHONPATH=$PWD`、
`FRAMEWORK_SAVER_CONFORMANCE_SOURCE_ROOT=<参考目录的绝对路径>`，运行：

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m pytest tests/test_framework_saver_conformance.py tests/test_framework_checkpoint_fencing.py tests/test_framework_delta_replay_order.py -q -rs --tb=short
```

官方存储层要求 put17／put_writes10／get_tuple10／list16／delete_thread5／Delta8，
逐项核对66个实际断言，不能只看官方`FULL`标签。delete_for_runs／copy_thread／prune
是本固定适配器未实现的三种可选扩展，报告为not implemented，不计通过。
负对照真实移除测试实例的Delta读者，证明其余能力仍为`FULL`时项目验收也会拒绝。
每个能力使用新UUID schema，官方删除测试只操作该fixture；运行时owner的删除／setup仍明确禁止，
由同命令的fence模块验证。此结果不替代备份恢复、双制品发布、模式质量或E3/E4验收。

## PostgreSQL 一致归档与空库恢复（v4 H12／§14.3）

`src.cli.framework_postgres_backup` 是显式运维入口，不装配 API／Worker，也不改变执行能力。
`dump` 在只读 REPEATABLE READ 事务中导出 PostgreSQL snapshot，并让官方 `pg_dump --snapshot`
生成全库 custom-format 归档；不筛选最终 checkpoint 或自定义复制业务行。
`restore` 先核字节数／SHA256，再要求显式指定的目标为空库，调用官方
`pg_restore --single-transaction --no-owner --no-acl`；不提供 clean/drop、合并或覆盖现有数据的选项。
空库检查包含表、序列、视图、函数、类型及自定义 schema；数据库由运维在此前准备。

```powershell
# Agent_Server；先设置获准的私有备份目录和已准备的空目标数据库名。
# 默认用已安装的本机 pg_dump/pg_restore；以下仅示例复用现有 bigdata-major 容器。
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_postgres_backup dump --archive "$privateBackupFolder/runtime.dump" --reference "$privateBackupFolder/runtime-reference.json" --docker-container bigdata-major
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_postgres_backup restore --database $emptyRestoreDatabase --archive "$privateBackupFolder/runtime.dump" --reference "$privateBackupFolder/runtime-reference.json" --docker-container bigdata-major
```

`--docker-container` 只执行现有工具，不创建／启动容器；其网络视角中的 PG 配置须指向同一服务器。
容器内端口默认是 5432，可用 `--docker-port` 显式指定；宿主端口映射不会自动当作容器内端口。
本次实际工具和数据库均为18.6。连接凭据沿环境传递，不进入命令参数、reference 或日志；
归档本身是私有恢复数据，包含原业务／owner／attempt 行，不是可提交或可公开的诊断产物。
归档完整发布前先 fsync，发布不覆盖同名文件；失败清理本次临时文件。
reference 记录数据库／服务器版本、snapshot ID、归档字节摘要；它只证明字节身份，不认证不可信 SQL。
命令 stdout/stderr 由库保留，日志仅记录固定操作、退出码和长度，CLI 输出诊断长度与安全错误类型。

恢复保持原审批、消息、Task／Attempt、checkpoint／pending writes、祖先链和序列；
执行资格仍由原 claimant／owner fence 授予，新领取使用新 epoch／attempt，不延长旧租约或重置原终态。
`framework_consistent_backup` 的身份清单仅供前置审计，不能替代全库归档内容或官方图实际物化验证；
固定 saver 的内联 primitive 和 Delta 非快照版本并不要求每个 channel_version 都有 blob。

该入口只覆盖一个 PostgreSQL 数据库。对象存储、MySQL、Redis 队列／资源、外部 Runner、
历史制品／依赖、角色／权限和保留期仍需部署环境的一致恢复协议。恢复验收期间保持 Worker 停止，
完成外部资产核验和切换后才允许消费者连接目标；不能让克隆的源／目标同时消费同一外部执行队列。
当前通过样本是官方框架、真实隔离 PG／Redis、受控模型／工具和新进程只读检查，
尚不代表正式 RunItem／对象资产组合恢复、双制品部署或完整 H12／E4 已验收。

正式 RunItem 的后续验证见 `test_controlled_case_execution_cli.py[database_restore]`
与实施记录 §331：停止本轮原 API／Worker 进程、恢复 PostgreSQL 后，新进程继续原审批，
同时核验保留在原 RustFS 的请求／响应对象和原 Redis 投递。该测试不新增恢复调度或
生产路由；MySQL／Redis／RustFS 自身的备份恢复仍须另验，不能据此启用生产目标。

### 声明对象的私有归档与原 URI 恢复（§332）

`src.cli.framework_object_backup` 是显式运维入口，复用现有 RustFS 客户端。
`dump --objects` 读取私有 JSON 列表，每项使用现有 `FrameworkModelObject` 的
`storage_uri`／`sha256`／`size_bytes`契约。v1保留非空对象；§370的维护v2另支持零字节，
不会放宽模型账本证据的非空要求。它逐个读取并核验原字节，
将原 URI、MIME 和摘要写入私有 manifest，按内容摘要去重 ZIP 成员；fsync 后发布新文件，
同名归档不覆盖，失败不发布部分文件。该声明清单不能充当数据库全部外部引用的自动闭包。

`restore` 先验证归档整体、完整成员清单和所有对象摘要，再调用
`PutObject(IfNoneMatch="*")` 按**原 URI**写入。已有对象返回412后仍须重读比较字节／MIME，
一致才计为已存在；内容冲突、403、409或其它错误明确退出，不退回普通覆盖写。
这一条件由固定现场 botocore 1.43.94 的 S3 模型和
[官方条件写契约](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)确认，
RustFS行为由真实服务测试验证。目标 bucket 须预先准备，入口不创建 bucket 或更改 URI。
部分对象已写入后失败时保留现场，可用原归档重新核验／继续；不自动删除回滚。

```powershell
# 私有目录和声明清单由运维准备；不启动服务。
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_object_backup dump --objects "$privateBackupFolder/objects.json" --archive "$privateBackupFolder/objects.zip" --reference "$privateBackupFolder/objects-reference.json"
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_object_backup restore --archive "$privateBackupFolder/objects.zip" --reference "$privateBackupFolder/objects-reference.json"
```

凭据仍通过既有 Settings／环境取得，不进入清单或reference。对象 ZIP／manifest 本身
包含私有请求响应与原 URI，应与数据库归档按部署权限／保留要求保管；reference只证明字节
完整性，不认证不可信归档。正常执行和Worker没有接入该维护写者或取得新增维护权限。
备份期间必须停写并把PG恢复点、对象归档和原制品一并保留，切换前完整核验；

§370：对象归档的reader兼容v1/v2。显式声明或ToolArtifact读取中存在零字节对象时，原writer
输出v2 reference与内部manifest；全非空输入仍输出v1。两处版本必须一致，v1中不能伪装零字节。
维护 `ObjectBackupItem` 接受size=0且核SHA/size，原模型 `FrameworkModelObject`仍要求size≥1。
零字节是已存在的原内容，不能被当作对象不存在；原条件写、既存字节/MIME比较、只读预检
及失败保留现场规则均不变。使用v2前须提供兼容维护reader；原Worker/模型账本格式不变。
两Session四介质恢复包含一个真实空ToolArtifact；此能力只是领域资产归档前提，API文档
原件/派生/历史资产引用尚未纳入数据库inventory，不能声称领域闭包已经完整。
MySQL／Redis恢复、跨存储原子快照、历史制品安装与完整H12／E4仍是独立出口。

### 声明 Redis 键的原生归档与绝对过期恢复（§333）

`src.cli.framework_redis_backup` 仅用于显式运维。`dump --keys`读取私有JSON键名列表，
在一个只读Lua执行内用原生DUMP和PEXPIRETIME取得所有声明键的值／绝对过期时间；
不存在的键也记录为不存在，不扫描或自动推导namespace。私有ZIP按SHA保存RDB字节，
manifest保留原键、源版本和恢复点，完整fsync后不覆盖发布。

`restore`先核整体与内部成员SHA／大小／清单，再要求**所有声明目标键不存在**。
每个原生RESTORE保持原键，使用ABSTTL、不使用REPLACE；并发新写者由同一Lua中的
存在检查和Redis自身拒绝覆盖保护。已过绝对期限的键保持不存在，不延长旧租约；
未到期的TTL沿用原期限。任一声明键已存在即拒绝，不把不同序列化排序当成合并依据。
版本／RDB校验交给原生RESTORE；传输或原生错误后可能已有合法前项写入，应保留现场检查，
不得自动REPLACE、删除回滚或无条件重试。

现场客户端redis-py 8.1.0、服务Redis 8.8.0实际验证；PEXPIRETIME要求Redis 7+，
[DUMP](https://redis.io/docs/latest/commands/dump/)不含过期时间，
[RESTORE ABSTTL](https://redis.io/docs/latest/commands/restore/)保留绝对期限，
[PEXPIRETIME](https://redis.io/docs/latest/commands/pexpiretime/)读取该期限。
没有根据最新版文档升级SDK或服务。stream的group／PEL保真由真实服务专项核验。

```powershell
# Settings／环境中的Redis URL由运维准备；必须与显式database一致，凭据不放命令参数。
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_redis_backup dump --database 2 --keys "$privateBackupFolder/keys.json" --archive "$privateBackupFolder/redis.zip" --reference "$privateBackupFolder/redis-reference.json"
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_redis_backup restore --database 2 --archive "$privateBackupFolder/redis.zip" --reference "$privateBackupFolder/redis-reference.json"
```

`--database`确认redis-py实际从URL解析的库号，不能覆盖URL后悄悄访问另一个库。
归档含私有消息／租约／token，清单也可能敏感，不进入日志或Git；reference只证明完整性。
恢复前停止声明范围的全部读写者，整体切换仍须协调PG、对象、MySQL、fencing、quota、
cleanup和制品。显式键清单不证明这些引用已完整；运行时Worker没有接入此维护写者，
生产路由和权限保持原契约，完整H12／E4尚须独立验收。

### 声明 MySQL InnoDB 表的原生归档恢复（§334）

`src.cli.framework_mysql_backup`只用于显式维护。`dump --tables`读取私有JSON表名列表，
核对这些原表均为InnoDB后使用现场MySQL 8.0原生`mysqldump --single-transaction`；
原schema、数据、JSON、binary及自增序列由原生工具保存，文件fsync后以不覆盖方式发布。
该快照只包含声明表；表外依赖、PG／Redis／对象／制品的一致点必须另行冻结，不能
把InnoDB单事务扩大成跨存储原子快照。采集期间禁止声明表的并发DDL。

`restore`先核SHA／大小，再检查目标库没有表、视图、routine或event；原生mysql以
binary-mode执行，不使用force。dump不生成DROP TABLE、CREATE DATABASE或全局GTID
设置；并发新建同名表时原生CREATE失败，不覆盖新表。原生退出0后仍重查声明表均存在
且为InnoDB。MySQL DDL会隐式提交，任何失败都可能保留已恢复前项；保留现场与原命令
stdout／stderr，禁止自动清理目标或无条件重试。原生输出／SQL和配置表含私有数据。

部署预先准备仅维护者可读的`--client-options`文件；密码不放命令参数或MYSQL_PWD。
本地工具读取本地文件，选择已有容器时必须是**容器内**可读路径；不创建或启动容器。
Settings显式指定host／port／user／protocol／charset，option file不能悄悄换连接目标。
CLI stdout只给reference／安全计数；库调用者保留原生诊断，不把诊断打印进共享日志。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_mysql_backup dump --database "$sourceDatabase" --tables "$privateBackupFolder/tables.json" --client-options "$privateClientOptions" --archive "$privateBackupFolder/mysql.sql" --reference "$privateBackupFolder/mysql-reference.json"
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_mysql_backup restore --database "$emptyTargetDatabase" --client-options "$privateClientOptions" --archive "$privateBackupFolder/mysql.sql" --reference "$privateBackupFolder/mysql-reference.json"
```

实现依据：[MySQL 8.0 mysqldump](https://dev.mysql.com/doc/refman/8.0/en/mysqldump.html)、
[私有option file](https://dev.mysql.com/doc/refman/8.0/en/option-files.html)、
[mysql binary-mode](https://dev.mysql.com/doc/refman/8.0/en/mysql-command-options.html)。
reference是完整性证明，不认证任意SQL来源；这里只恢复受信任的原生归档，运行时Worker
没有接入维护入口。§335的正式API／独立Worker边界已联合验收五张配置表、PG、显式Redis
投递和ledger引用的RustFS原件；仍不包含MySQL用户／权限、其它表、全Redis共享租约／
quota或所有未引用对象。完整跨存储引用发现、统一恢复点、制品切换与E4仍待验。

### 多介质 manifest 的对象闭包核验（§358）

`framework_backup_manifest_verify` 和 `framework_backup_restore` 共用
`verify_backup_manifest`。manifest 构造、发布、读取均复用 capture 的
`assert_backup_closure_complete`：祖先、Delta 或必要 task/attempt、ToolArtifact 路径
身份缺失时，即使重新计算了 closure SHA，也在任何恢复目标访问前拒绝（§361）。
完整的 v1–v4 closure 继续沿原版本规则读取；这只验证声明内部完整性，不能发现未声明资源。
§362的capture在同一个PG只读快照中按Session枚举注册binding，将其身份写入既有
`application_identities.runtime_binding`，再复用原ledger reader收集各Turn的模型/wire/upload
引用。当前source仍决定精确checkpoint/Delta链；这不包含其它Session、其它绑定的checkpoint链
或部署级共享资源，也不能从旧closure推断其已包含所有Session绑定。
除了 closure 和各 archive 的外层 SHA/size，还复用原对象
archive 校验器检查内部成员，再要求 archive 的 URI 集合精确等于 closure 的模型对象与
RustFS ToolArtifact URI 并集。相同数量的其它对象不能替代原引用；模型对象的 SHA/size
还必须与原 ledger closure 一致。ToolArtifact 目前没有持久 SHA，内容完整性由对象包内部
SHA/size保证，不能据此证明采集前的远端历史字节或生产者已停止。验证仍只读、无网络，
失败发生在恢复目标查询或写入之前；不新增格式、对象发现、自动补偿或模型请求。

### 共同 manifest 的维护恢复入口（§356–359）

`src.cli.framework_backup_restore` 要求显式 PostgreSQL/MySQL 目标库、Redis 库号和私有
MySQL option file。它复用 manifest verifier 及原生恢复器，按 PG → MySQL → Redis →
RustFS 消费；目标预检、字节验证和条件写不能代替全范围生产者停写。PG/MySQL 目标必须
为空，Redis 只要求声明的 key 全部不存在；对象按原 URI 条件写且核验已有内容。
§363的 `preflight.objects` 在任何介质恢复写入前读取声明的远端对象：仅确认
`404/NoSuchKey`可视为缺失，既有对象必须与归档SHA/size及content type相同；403、
缺bucket和其它错误保持失败。该步骤使用独立只读探测口，原普通read仍对缺失抛错。
拒绝阶段通过既有 `recovery_phase` 日志字段显示。预检后仍可能出现并发写入，
所以实际restore继续原 `IfNoneMatch='*'` 条件写与写后字节核验；不授予覆盖或删除权限。
MySQL/Redis/Object 后项失败会保留已写前项，入口没有跨介质事务或自动回滚，不能无条件重试。

本机缺 native client 时，可分别用 `--postgres-docker-container` 和
`--mysql-docker-container` 显式选择已运行容器。PG 参数/凭据仍沿既有环境白名单，
`--postgres-docker-port` 默认 5432，用于指定 PostgreSQL 容器内端口；MySQL 密码仍由容器内可读私有 option file 提供；只执行容器中的已安装客户端，不创建
或启动容器，不在命令参数打印密码。

```powershell
# 先由运维停写、准备可信包和空目标，不能用本命令证明停写已完成。
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_backup_restore --manifest "$privateBackupFolder/manifest.json" --postgres-database "$emptyPostgresDatabase" --mysql-database "$emptyMysqlDatabase" --redis-database 2 --mysql-client-options "$privateClientOptions" --postgres-docker-container bigdata-major --mysql-docker-container bigdata-major
```

§359 真实样本只覆盖测试 fixture 中已停止的唯一生产者、UUID 数据库/队列和一项
ToolArtifact；独立恢复 CLI 和独立 checkpoint 读进程通过后，在 pytest 进程复用原
dispatcher 消费原 PEL 审批。尚不是正式 API/独立 Worker、全部模型证据/领域对象、
全 Redis 资源、生产停写协议或 E4 验收。

§360的正式 `mysql_redis_database_restore` 边界要求改由同一manifest恢复CLI消费原
PG/MySQL/Redis/模型对象包，随后新API和独立Worker继续原RunItem审批；scope不再仅是
pytest内dispatcher。辅助上下文复用原UUID空目标和清理约定，在本轮进程全部退出后才
捕获/备份，退出时先关闭本轮消费者、核源数据库未变，再清理已无连接的自有目标。
该停写事实仅约束测试进程集合，不能用作生产全部API、后台worker或外部writer的停写证明。

§393将历史本地ToolArtifact纳入同一正式演练：原API先下载原附件，停止本轮进程后，
database inventory、本地ZIP与对象归档共同进入v2 manifest；辅助层调用共享inventory
对象writer，调用方显式指定模型桶与upload-safe桶。仅测试目录内的冻结源文件被移除，
恢复CLI仍使用已有`--local-file-destination-root`。新独立API按恢复PG原path返回原字节，
独立Agent Worker随后继续原审批，不能因备份恢复重放模型或原工具效果。
该扩展是测试协调及真实消费验收，产品恢复器、路由开关、租约和执行权限没有新增规则。
完整验收结果与限制见实施记录§360，未通过项仍按原发布门关闭。

### 数据库范围的引用事实清单（§364）

§1303–1304 增加可选的 `--include-work-activity`。请先确认维护制品已支持新读者，使用新的私有文件名。
默认观察和配对导出仍写 v5、v6，只清点绑定任务。显式启用后，单独观察写 v7，与 PostgreSQL 归档配对写 v8。
同一游标追加未绑定任务、原会话状态、待处理回合是否匹配、ToolJob 和同会话审批引用。
无论是否选定 checkpoint，配对清单都必须与原生归档使用同一导出快照。CLI 摘要只增加未绑定任务数、
ToolJob 表覆盖标记和条数。不要从未启用本选项的清单推断旧队列为空。

`framework_backup_retention_audit` 对 v7、v8 输出审计 v4，`task_reference_count` 包含两类任务，
`unbound_task_reference_count` 单列未绑定任务数。核对 `preservation_task_ids`、
`preservation_tool_job_ids` 与 `preservation_approval_ids`。缺表记录为不完整，批准后仍等待的 Job、
决策冲突和未知状态须保留。观察齐全不代表存量已排空。该命令不领取任务、调用工具或变更审批。

`src.cli.framework_database_backup_inventory`要求显式源数据库和新私有输出文件。它在同一个
PG `REPEATABLE READ READ ONLY`事务中读取配置表族的所有Session、注册binding、模型
ledger/upload及ToolArtifact路径，并保留配置checkpoint schema内所有thread/namespace的
checkpoint父关系、实际blob行和pending write身份。分叉、子namespace、尚无checkpoint的
queued binding、未绑定及仅有writes的scope不会因不属于一个选定checkpoint而被丢弃。
表存在性、来源表名及未解析父ID都保持可检查；这里没有推断未知记录可恢复，也没有清理它们。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_database_backup_inventory --postgres-database "$sourceDatabase" --output "$privateBackupFolder/database-inventory.json"
```

该清单不选取owner token或lease权限，只在stdout给摘要/计数，文件采用原闭包同一原子且
不覆盖的发布器。`database_snapshot`是`pg_current_snapshot()`观测，不能当作已导出的
`pg_dump --snapshot`令牌；关闭该只读事务后也不能据此声称多介质停写/同点备份。
这是新维护格式v1，不替换原checkpoint closure v1–v4；对象包消费见§365，显式manifest v2
绑定见§366。原manifest v1验收不因此扩大为全数据库所有引用的字节恢复。非配置表族、其它
checkpoint schema、领域/共享资源和保留策略仍需后续显式纳入。

§365的对象维护命令可消费新inventory：`framework_object_backup dump-database-inventory`
通过原模型SHA/size和ToolArtifact路径解析器合并对象，复用原ZIP writer及既有restore命令，
不要求调用者人工挑选一个Session。所有模型URI必须属于当前显式bucket；同URI一致引用
去重，冲突摘要拒绝且不发布，inline正文仍依赖数据库保存。候选upload若从未写到远端，
读取失败会保留错误，不能无声跳过或视为备份成功。ToolArtifact仍无历史持久SHA证明。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_object_backup dump-database-inventory --inventory "$privateBackupFolder/database-inventory.json" --archive "$privateBackupFolder/database-objects.zip" --reference "$privateBackupFolder/database-objects-reference.json"
```

本对象包可由原restore恢复声明URI；inventory和包尚未与PG快照及共同manifest原子绑定，
不能用对象往返替代全数据库审批恢复、制品/共享资源或共同停写验收。

### manifest v2 的数据库引用绑定（§366）

当前维护读者可同时读取v1/v2。默认构造和CLI发布继续为v1，新增inventory字段在v1 JSON中
保持缺省不写；操作方显式传 `--database-inventory`才选择v2，须先部署兼容维护读者。
旧版extra-forbid维护工具不支持v2，不可混用；运行时Worker/API不读该维护格式，生产选路不变。

```powershell
# 在原manifest发布参数上显式增加这两个输入；不推断默认全库范围。
# --database-inventory "$privateBackupFolder/database-inventory.json" --database-inventory-file database-inventory.json
```

v2嵌入清单并绑定其原文件SHA，要求PG源库、checkpoint schema、原Session/binding、选定
checkpoint的完整父链/blob/pending writes与closure一致，原closure模型和制品引用不能被清单遗漏。
外部对象范围改为整个database inventory，仍由唯一verifier核对实际对象包URI集合及所有模型
SHA/size；清单文件漂移在任何目标访问前拒绝。统一restore沿原四介质端口，不新增恢复分支。
清单中其它未绑定/缺父scope仍只是保留事实，v2不会因此授权自动重放或宣称全部记录可恢复。
这些摘要和交叉身份约束不证明PG dump与inventory观察来自同一个已导出snapshot；本轮真实
§366样本仅在本轮唯一生产者停止后采集。§367新增下述配对入口，部署级共同停写/编排
和其它领域/共享资源继续待验。

### inventory 与 PG dump 共用导出快照（§367）

`framework_database_backup_inventory`显式增加 `--postgres-archive`和`--postgres-reference`
时，复用原native PG备份的唯一exporter事务：先在该只读游标采集inventory，再由pg_dump
导入同一个 `pg_export_snapshot()`，直到dump结束才关闭事务。独立只读capture仍为旧v1；
配对入口写inventory v2，保存`postgres_snapshot_id`，manifest读者核对其等于PG reference的
snapshot_id。旧v1观察仍可读，但不能被当作同点证明；新inventory v2需先提供兼容维护工具。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_database_backup_inventory --postgres-database "$sourceDatabase" --output "$privateBackupFolder/database-inventory.json" --postgres-archive "$privateBackupFolder/postgres.dump" --postgres-reference "$privateBackupFolder/postgres-reference.json" --postgres-docker-container bigdata-major
```

原PG CLI及配对CLI共用原生工具选择/凭据环境规则，不启动容器。`--postgres-docker-port` 默认 5432，
只影响 `docker exec` 内的客户端，不改变应用连接的宿主端口。三份输出必须不同且未占用；
无archive时拒绝container参数，不忽略操作方明确选择。采集器异常在dump前拒绝，dump失败
保留原native错误流且不发布归档。文件发布仍依次完成，非跨文件事务；后续发布失败保留
已产生的本轮证据，不自动删文件或重试。此保证只覆盖PG MVCC数据，sequence等非事务状态、
DDL/外部writer、MySQL/Redis/RustFS对象仍需部署停写与各自协议；不宣称全系统原子备份。

### selected closure 与 inventory／PG 共同采集（§368）

配对命令再显式提供完整的 `--checkpoint-source`、`--checkpoint-config`、`--closure-output`
时，沿同一exporter游标依次读取数据库inventory和选定checkpoint closure，最后运行原pg_dump。
closure写显式v5和`postgres_snapshot_id`，manifest要求该ID等于PG reference；配对inventory
仍v2并核同一ID。独立closure采集默认继续v4，空新字段不写入旧JSON；旧v1–v4读者没有
v5能力，操作前先部署兼容维护工具。运行时Worker不读取该维护格式，不增加恢复权限。

四份输出路径必须各异、未占用且父目录存在；缺少任一选择参数或未配对archive，先于
Settings/连接拒绝。source文件使用既有source-only身份，不含owner_token；checkpoint必须
明确具体ID，仍执行原完整父链、Session和引用校验。四文件依次发布，不是文件系统事务；
后项失败保留已产生证据。原三文件命令及standalone capture均保留。

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.framework_database_backup_inventory --postgres-database "$sourceDatabase" --output "$privateBackupFolder/database-inventory.json" --postgres-archive "$privateBackupFolder/postgres.dump" --postgres-reference "$privateBackupFolder/postgres-reference.json" --postgres-docker-container bigdata-major --checkpoint-source "$privateSourceFile" --checkpoint-config "$privateCheckpointFile" --closure-output "$privateBackupFolder/closure.json"
```

此入口只闭合PG MVCC内的三个读取者，不证明全部生产者停写、其他存储共同恢复点、sequence/
DDL一致性、全领域/共享资源引用、保留期或E4；这些部署验收仍独立保留。

### API 文档资产进入数据库引用清单（§371）

`framework_database_backup_inventory`同时读取配置的 `agent_api_docs`、`_versions`、`_assets`
和`_submissions`表中的JSON快照，只保留原件、派生件及历史版本资产的身份、版本归属、URI、
SHA、大小、MIME和原因；正文不写入inventory。相同asset id在当前/历史记录中内容不一致时
拒绝，不按最后一次记录覆盖。表族不存在时沿`table_presence`保留旧wire，旧v1/v2消费者
仍兼容；有资产时维护对象writer把它们作为`ObjectBackupItem`并集送入原ZIP writer，包含
零字节资产时继续使用对象归档v2。manifest对象URI/count/SHA校验扩展到这些引用。

这只覆盖已持久化到四张API文档表的引用；它不自动发现未落库的临时上传、本地文件或外部
Runner副本，也不证明对象字节在PG读取后没有并发变化。仍要求同一PG导出快照、对象读校验、
生产者停写和保留期；运行时Worker/API不读取该维护inventory或取得新的删除/恢复权限。

### 文档操作快照与失败工件进入引用清单（§372）

共享 `PostgresDocumentOperationStore` 的任务表保存 `failure_artifact` 列，快照表保存
`record` JSON；inventory按真实schema分别读取，不把任务表误当作通用record。当前支持
`parse`、`diff`、`impact`三类的`*_tasks`失败工件和`*_snapshots`结果快照，记录操作类型、
来源类型、来源ID、URI、SHA和大小。正文、stdout/stderr及解析输入不写入清单；相同来源
身份发生摘要漂移则拒绝。对象writer与manifest把这些URI并入原API/模型/ToolArtifact并集，
并沿v2零字节规则处理合法空内容。

表不存在时继续只记录presence，不创建表、不影响旧inventory wire；表存在但schema不符合
共享operation store契约则报错而不静默跳过。此引用发现仍不证明任务生产者停写、snapshot
正文与PG导出点以外的对象一致，也不覆盖未落库临时文件或外部Runner副本。

### 生成与影响分析深层资产（§373–374）

数据库inventory同时读取生成组scope、模块checkpoint.response/receipt.response和retry.response，
只输出来源类型/ID、URI、SHA和大小。影响分析另读取任务input_checkpoint、调用request/response、
response check的result、manifest和reasoning plan；核验结果使用call_id加validator_version区分身份。
这些引用仍经原ObjectBackupItem并集和manifest逐对象字节验证，不复制正文、不授予重执行权限。
非空新增字段要求先部署能读取它们的维护工具；无引用时字段省略，旧wire保持原样。

### 本地 ToolArtifact 文件观察（§375）

inventory增加可省略的`local_file_references`，与原`tool_artifact_references.path`并存。
配置根目录与ArtifactStorageService同样以src/为基准；相对文件路径沿原存储端按进程cwd解析。
根目录内普通文件记录SHA/大小（包含零字节）；缺失、非文件、越界、不支持的URI、不可读及读取
期间变化均保留明确状态，后六种状态没有SHA/大小。日志只含artifact_id/status/error_type。
这是文件系统观察，不属于PG MVCC同点证明；同一打开文件和路径前后身份/大小/时间核对也不替代
生产者停写。当前RustFS归档器仍拒绝这些本地path，不能凭present状态宣称已备份或已可恢复。
外部Runner的JSON目录与SQLite journal、未落库临时上传、归档/恢复和保留期仍需后续接入。

### 领域对象的统一投影与CLI输出预检（§376）

`backup_object_references`统一枚举模型、API文档、operation和generation的URI/SHA/大小，
保留重复来源交给原writer核冲突；`backup_external_object_uris`再并入RustFS ToolArtifact路径。
数据库对象writer、manifest计数/逐对象校验、数据库对象CLI预检及正式恢复夹具均消费这组规则。
仅含领域对象时，CLI同样必须在读对象/写ZIP之前拒绝缺失、已占用、同名或父目录不存在的
reference输出。ToolArtifact专用命令仍只选择其原路径范围；没有新增归档格式或运行时权限。


### 多 bucket 领域对象归档白名单（§377）

数据库对象维护入口默认仍只允许配置的主 bucket；需要跨 bucket 的 API/operation/generation 对象时，
运维者必须显式重复传入`--bucket`，writer、ToolArtifact resolver和CLI共用同一允许集合。缺少
额外 bucket、bucket名重复/非法或URI不在集合时，在任何对象读取和ZIP发布前拒绝。manifest继续从
完整URI集合恢复，不把 bucket 名写成隐式当前配置；该白名单只属于维护侧，不能扩大运行时存储权限。

### 外部 Runner 状态与 journal 引用观察（§378）

`framework_database_backup_inventory` 现在可由运维者显式重复传入 `--runner-state`、
`--runner-journal` 和可选的 `--runner-local-root`。前两者分别读取服务端
`runner_state.json` 与客户端 `RunnerJournal` SQLite 的 artifact 元数据；只输出来源文件、
Runner/task/artifact 身份、URI、本地路径以及 SHA/大小/状态，不写入任务结果、JSON 正文或
journal payload。多个来源中同一来源文件的 artifact 身份或摘要冲突会拒绝整次清单。

获准根目录内的本地副本只做打开前后文件身份观察；缺失、越界、不可读或读取期间变化保留
状态且不给伪造摘要。RustFS URI 只有携带完整 SHA/大小时才进入既有 `backup_object_references`
投影；缺摘要的远端 Runner 对象在维护对象归档前明确失败，不会被静默跳过。该入口仍不归档
JSON/SQLite 正文、不恢复本地文件或外部 Runner 副作用，也不扩大运行时 owner 权限；Runner
制品字节归档/恢复、未落库上传、共同停写和保留期继续是后续出口。

## 代码审查只读目录规则（v4 D／§12.2，实施记录 §247–248）

根图与 `code-review-researcher` 共用服务端 `FilesystemPermission`：原 `.env`／`.env.*`、
含 `secret`／`credentials` 名称及 `.pem`／`.key` 路径仍拒绝，并显式增加各模式的 `/**`
后代范围。固定 Deep Agents 0.7.13 按完整路径匹配，没有目录权限继承；四个官方只读工具
仍复用其原权限检查与结果过滤，没有新增文件读取工具或打开写入／执行权限。
执行与只读 schema 装配使用相同规则；schema 装配不解析或读取项目文件。
`framework_filesystem_permissions_configured` 只记录模式数量，不输出文件路径或正文。

§248 将同一服务端路径列表传给原受限项目 backend。在上游 `_resolve_path` 和
`_to_virtual_path` 两个公共路径出口检查请求路径、解析目标及其祖先，用已安装的
wcmatch 增加 `DOTGLOB` 语义，覆盖隐藏目录和根内文件／目录链接与 Windows junction。
发现结果沿用上游过滤；其 Python grep 在打开文件前经过该出口，拒绝内容不会先读入再过滤。
公开隐藏目录和安全链接仍可读取；默认空策略仅用于直接构建 backend 的原消费方，
正式 harness 总是传入自己的拒绝列表，客户端 context 不提供策略覆盖入口。

日志 `framework_filesystem_read_denied` 仅记录 `filesystem_boundary=requested|resolved`，
不输出目录、链接目标或正文。此能力沿用上游本地文件系统边界，没有建立针对并发恶意
改写／硬链接别名的操作系统沙箱；这些场景未验收，完整恢复／流式和模式质量仍有独立出口。
本地官方图与模型替身的文件测试不能代替代码审查模式的真实项目灰度验收。

§311 修复只读文本分类的采样边界：分类只读取前 64 KiB，使用严格 UTF-8 增量解码，
避免将采样末尾尚未完整的中文／emoji 误判为二进制；短读取才作为实际 EOF 检查。
完整文本的严格解码、行号与分页继续交给固定版官方 backend，真正的截断或非法文本仍报错。
原 NUL 拒绝、文件大小／输出窗口限制与路径权限保持原契约。采样拒绝事件
`framework_filesystem_sample_rejected` 仅带 `filesystem_boundary=nul_sample|invalid_utf8_sample`，
不记录项目路径或文件正文。四传输本机 SDK 与受限 researcher 回归不替代真实模型质量集。

### 正式代码审查入口的受控验收（实施记录 §249）

`test_code_review_execution_cli.py` 沿正式 Project／Session／202 消息受理、完整 API lifespan
和独立 `run_agent_v2_worker` 验证文件读取与结构化认知引用；模型仍是 loopback 合成 HTTP。
此完整上下文模式使用原 `code-review-agent`，需要原业务工具治理能力以及文件读取、
checkpoint、结构化输出和可信制品／消息受理策略。装配了业务工具却缺少治理能力时，
Runtime 会在图调用前明确失败；不能用文件开关绕过治理，也不据此开启生产配置。

API 的模型身份使用 `model.key`。普通会话详情保持精简快照；需要核对完整原生消息时，
测试消费已有 snapshots API 的显式 `include_graph_state=true`，并比较同一快照身份。
文件读取结果和 `FrameworkCognitiveResult.evidence_refs` 均保留为认知证据与模型声明，
不自动升格为领域 Runner／Verification 的通过结果。真实模型质量、业务仓库基线、
故障恢复仍需独立验收；实时正文流与首片取消的本地正式链路见下节。

### 主模型实时正文与原持久 SSE（实施记录 §250）

Runtime 把进程内 `on_model_chunk` 回调交给原 adapter；官方 SDK 的执行侧回调直接等待
现有 `SessionAssistantStream`，首片在提交后才确认，后续沿原有合并、背压、fence 和关闭
规则处理。SDK v2 队列事件仍用于图返回值／中断观察，不作为持久 ACK。收到实时正文后，
完成阶段不再重复发送整个答案；未产生 Token 的非流式调用沿原完成后输出一次。

正文选择使用固定 SDK 的根 model 命名空间、官方内部调用标记和 `BaseMessage.text`：
具名子代理、摘要、thinking／reasoning 和工具参数不进入父会话答案流，原生 messages
仍保留完整材料。回调写入失败／失租向原调用者传播，取消关闭 SDK 流，不以进度片段
授予图终态、恢复或工具效果裁决权限。

官方模型工厂将既有 `capabilities.streaming=False` 映射到固定 `BaseChatModel.disable_streaming`，
避免 SDK 事件观察擅自切换到流式传输；四协议正反例均由实际 SDK 到本地 HTTP 验证。
创建日志的 `streaming_enabled` 表示配置能力，实际发送模式仍以原 wire 记录为准。

正式验收在供应商 SSE 首片后设置屏障：Session 客户端必须先收到并从 history 读回同一
完整事件，且模型账本仍为 invoking，才释放后续响应；`Last-Event-ID` 重连不得重复首片。
该证明是本地合成供应商＋真实 API／CLI／数据库链路，不是实际供应商、质量／性能基线、
强杀恢复或 E4。SSE 消费端继续使用原持久事件游标，不新增消息格式或轮询层。


### 首片后的用户显式取消（实施记录 §251）

同一正式测试参数化正常完成与取消：客户端已读回持久首片后，通过原 interrupt API
撤销原 Task／图 owner，再由原监控取消 SDK。测试以供应商 socket EOF 证明在后半段
未放行时连接已关闭；API 返回中断状态本身不替代此物理证据。

取消后保留已提交 delta、interrupted Task 及未决模型账本，本地样本为 completed＋invoking；
不把关闭连接解释为供应商未执行、不把未决调用重置为可重试。原投递由另一独立 CLI
消费后，完整事件、账本、attempt 和 Session 不变，没有新模型请求；5 个保留对象实际
读回核 hash／size。没有新增停止／恢复分支或事件格式。

证据范围为本地合成供应商、只读文件探索和真实数据库／API／CLI；尚未覆盖真实供应商、
领域 Runner 副作用停止、强杀后的结果恢复或 E4，模式灰度仍受原完整验收出口约束。


### 结果资产前强杀与原结果恢复（实施记录 §252）

正式代码审查 CLI 增加 `asset_gap` 变体：在自建测试库首次写入结果资产处用原生 SQL
屏障观察提交边界，确认原图已终态、两模型调用 completed、资产尚不存在后，强杀自有
Worker。Windows 上仍阻塞的单一 backend 仅按已观察 PID／当前测试库／blocker 身份回滚。
测试 SQL 屏障和短租约属于验收夹具；恢复等待实际租约过期，不重置原任务。

只读 oracle 以原冻结 graph input 和 producer 身份构造同一官方 schema。原投递经新
独立 CLI 进入原恢复准入和唯一 finalizer，完整原生 messages／proof 与原两调用账本
保持一致；原 Task 保留 recovery_required／attempt=1，唯一 message_recover 后继沿
finalizing 完成。8 个模型对象实际读回核 hash／size；再投原消息不增加调用、事件或 attempt。
恢复 CLI 的既有读回／finalizer 日志与账本、原生证明共同核验，不单靠日志判断恢复权。

此处覆盖本地合成模型、固定合成项目与真实 API／CLI／存储的资产前故障点，仍需其它
提交／投影／结算故障点、真实业务质量及 E4 独立验收，不能据此开放整个代码审查模式。


### 资产后与 projected 后强杀（实施记录 §253）

同一正式 CLI 验收增加 `after_asset` 与 `projected`：前者在资产已提交、首个 snapshot
INSERT 尚未提交时强杀，后者在应用 stage 已 projected、Task finish 的 completed
UPDATE 尚未提交时强杀。均以自建库的 SQL advisory 等待确认边界；恢复前移除测试屏障，
等待真实租约过期，沿原投递发布唯一恢复后继。

`after_asset` 使用原资产进入 finalizing；`projected` 只进入 settling 的原 finish 事务，
不进入 Session finalizer。两场景均核已提交结果资产字节不变、完整 native messages／proof
与模型账本不变、原失败 Task 整行在后继完成和再次重投后不变；证据仅保存该行 hash。
最终应用事件只完成一次，8 个模型对象读回核 hash／size，队列与独立进程按原夹具收尾。

这些本地合成模型／固定项目的正式入口样本不等于完整 H05／H06；各中间投影、Memory／
清理中途故障、再次失租／并发输入、真实质量及 E4 仍须各自证据。


### 中间 snapshot 与最终事务前强杀（实施记录 §254）

正式 CLI 验收增加 `after_snapshot` 与 `final_transaction`：分别在 `snapshot.saved`
INSERT 前、最终事务的 `turn.completed` INSERT 前设置测试 SQL 屏障。强杀前必须已有
实际 snapshot 行及原 snapshot 投影回执，应用提交证明尚不存在；后者还要求原
`snapshot.saved` 已持久且没有 `turn.completed`，不能把部分投影当作应用完成。

恢复复用原 finalizing 后继和唯一 finalizer。测试逐字段比较原 snapshot 全行、所有已提交
事件原行、snapshot 回执、结果资产、完整 native messages／proof 及模型账本；缺失项
完成后再投原消息，原失败 Task 整行、完整 Session／事件和调用次数保持不变。

这两个只读代码审查样本没有业务 Runner 的非空 Verification／观察结果，因此不据此
宣称这些领域消费已验收；再次接管、非空观察／Verification、派生清理及真实质量仍需证据。


### 恢复后继再次强杀与迟到写入（实施记录 §255）

`snapshot_second_loss` 在原 Worker 的 snapshot 缺口强杀后，令第一个恢复 CLI 在同一
缺失 `snapshot.saved` 写入处再次阻塞并强杀。两次都使用同一测试内 SQL 屏障／观察／
自有 backend 回滚函数，等待实际租约过期，再由原投递准入第二个恢复后继。

测试要求两个失败 Task 整行保持 recovery_required／attempt=1，两个 recovery link 的
predecessor task／attempt 连续；最终仍使用原资产和唯一 finalizer，已提交 snapshot／
事件／回执、完整 native messages／proof、两模型账本与调用次数保持不变。旧恢复 owner
在最终完成后迟到调用原 `resume_finalizing` 写端口，被原 fence 拒绝且最终 stage 不变；
其凭据只在测试进程内使用，证据仅保存失败行 hash。

该样本证明第二次接管和完成后的迟到写入边界，尚不覆盖所有并发后续输入窗口、非空
领域裁决／派生清理、真实供应商质量或 E4。


### 在途流式执行期间的后续输入（实施记录 §256）

正式 stream CLI 增加 `queued_followup` 与 `interrupting_followup`：客户端已持久读回首片、
旧模型仍 invoking 时，通过原 messages API 以 `submit_mode=queued` 受理新输入。前者
保持旧 Task running／interrupt_requested=false；后者使用既有 `interrupt_if_busy=true`
原子撤销旧执行，实际供应商 socket EOF，旧账本仍保留 completed＋invoking。

新 Turn 保持 queued／attempt=0，随后经原 outbox 与独立 CLI 执行，使用独立绑定／预算，
实际 wire 与 native 当前用户均恰一次。排队场景保留旧已完成 native 消息的精确前缀；
中断场景保留用户输入，旧未完成工具轨迹不发布到新 Turn。新旧两账本及终态 Task 整行、
最终 Session／事件在各自投递重放后不变，Redis 无 pending／未消费尾项／dead letter。

该证明来自本地合成供应商、固定项目与真实 API／CLI／存储。受理耗时仅作单次功能观测，
30 秒为测试屏障期限；完整 H07 其它竞态、真实业务质量及 E4 仍需各自验收。

### 已准入恢复后继与中断式后续输入（实施记录 §257）

`test_code_review_recovery_followup_cli.py` 在 `snapshot.saved` 缺口强杀原 CLI，等待实际
租约过期并由原投递准入 `finalizing` 后继。随后原 messages API 以
`submit_mode=queued`、`interrupt_if_busy=true` 受理新 Turn，原控制事务撤销旧 owner，
取消尚未领取的旧恢复后继；后继保持 attempt=0，原失败 Task 保留原终态与 attempt。

旧后继投递先被消费，不调用模型或补旧投影；新 Turn 再经原 outbox／独立 CLI 完成。
旧结果资产、snapshot、stage 和完整模型账本保留，旧未完成工具轨迹不导入新请求。
新当前用户在实际 wire 与 native 均恰一次，三个原投递重放后，三个 Task 整行、两份
完整账本及最终 Session／事件均不变，队列无 pending／未消费尾项／dead letter。

此处是本地合成供应商和固定项目配合真实存储／API／独立 CLI 的特定交错窗口，
没有新增调度或恢复分支。活动恢复 owner 的其它竞态、领域非空结果、派生清理、
真实业务质量及 E4 仍需独立验收，不能据此开放生产模式。

## 只停止新接入

在已经具备兼容运行能力的服务配置中设置：

```dotenv
DEEP_AGENTS__NEW_TURNS_ENABLED=false
```

它只关闭 `RuntimeService` 对**无绑定新请求**的 Deep Agents 选路，使其沿原 legacy 路径执行。默认值为 `true`，因此不改变已有选路行为；运行能力总开关 `DEEP_AGENTS__ENABLED` 仍默认 `false`，不会因为新增配置就启用生产流量。

已有 `runtime_binding` 先按原身份与运行能力校验，再沿原框架路径执行，不受此开关影响。已经进入框架的调用不会被取消，已有待审批回合也不会被切成 legacy 重跑。请求正文或 context 中同名字段不能覆盖服务端配置。

当前正式入口尚未全面开放新 v2 绑定生产。此开关不是底层 `submit_v2` 的全局禁投开关：预先建立绑定的任务仍属绑定执行路径。未来新绑定生产者必须在创建绑定前接入相应选路控制，不能声称本开关已经覆盖所有未来入口。

## 三种职责不能混用

| 控制 | 影响 | 不代表什么 |
| --- | --- | --- |
| `deep_agents.new_turns_enabled` | 无绑定新回合是否可进入 Deep Agents；仍受模式白名单和总能力约束 | 不撤销绑定、不停止在途工具、不清空审批或任务 |
| `deep_agents.enabled` 和 `checkpoint_enabled` | 兼容 Worker 的运行能力、checkpoint 装配及 v2 claim 前准入 | 不是“只停止新接入”；关闭后可能使存量任务无法继续 |
| 既有显式中断入口 | 按原 Session/Task 停止、owner 撤销与未知效果契约处理 | 不等于远端领域 Runner 已停止，也不由本开关触发 |

| `enabled` | `new_turns_enabled` | 无绑定新回合 | 已有 Deep Agents 绑定 |
| --- | --- | --- | --- |
| false | 任意 | legacy | 运行能力不足；不能静默 fallback |
| true | false | legacy | 兼容能力及原 owner/审批校验通过后继续原路径 |
| true | true | 命中模式白名单且 adapter 可用才进入框架 | 兼容能力及原 owner/审批校验通过后继续原路径 |

兼容 v2 Worker 仍要求 `enabled && checkpoint_enabled`，并保留 runtime/version、依赖锁、operation 和持久格式检查。停止新接入时，**不要同时移除排空 Worker 已经具备的这些能力**。身份漂移、不支持的 runtime 或缺失 adapter 仍明确拒绝，不转换为 legacy 文本重放。

## 配置生效与部署边界

- Settings 由现有缓存加载，Runtime 在 lifespan 装配时捕获配置；没有新增热更新 API。修改文件不会自动改变已经运行的对象。测试中修改私有属性只模拟选路变化，不是运维接口。
- 依照既有部署流程让新配置进入实际消费者，同时保留承接存量回合的兼容制品。旧制品可能忽略新字段；只有兼容读者已覆盖对应新流量入口，才能依赖本控制。
- 清点待审批、排队、在途、恢复及未知效果绑定后，才能判断旧 Worker 是否可排空；不要删除记录、重置终态、改写 checkpoint 或盲目重发外部操作来“排空”。
- 本变更没有 DDL、依赖升级、绑定格式或公开 API 变更；未开启生产路由，未提供远端 Runner 停止协议。双制品、备份恢复及真实部署回滚仍待 E4 验收。

## 日志与验证落点

### 可选制品安装预检（v4 §14.1）

`DEEP_AGENTS__RELEASE_STORE` 指向可信本机制品仓库，`DEEP_AGENTS__RELEASE_REFERENCE` 指向该仓库导出保存的引用 JSON。两项同时配置或同时留空，推荐使用绝对路径；不是用户请求字段，不接收客户端 context 覆盖。配置路径的实例文件和制品仍不应提交 Git。

配置后，真实应用 lifespan 在 SQL 池归属、Redis、业务 store、reaper 等资源初始化前，复用 `FrameworkWorkerCapabilities.from_release()` 核对完整引用、安装源码、当前环境和定义；失败只记录错误类型并拒绝启动，不回退到未绑定制品。已导入的本机源码必须本来可信：这是服务启动预检，不是阻止 Python import、热修改、供应链或文件权限攻击的沙箱。

旧程序可能静默忽略新配置字段，必须核实实际安装版本和预检日志，不能把设置了环境变量当作所有初始化读者已升级的证明。

校验成功的能力对象传给原 AgentTaskDispatcher，不修改任何历史绑定，也不创建新绑定。`enabled && checkpoint_enabled` 继续决定运行能力，`new_turns_enabled` 仍独立决定新回合选路，路径配置不自动开启任何开关。留空时应用保持原可选能力为空，不额外要求 legacy 应用安装源码仓库／根锁；v2 CLI 保留原无引用 `from_artifact()` 能力，不把根锁摘要当成实物归档。

v2 CLI 未传显式 `--release-store`／`--release-reference` 时也消费同一配置预检。原成对 CLI 参数仍可选择 Worker 的消费身份；应用 lifespan 仍校验其进程配置的引用，不能靠参数绕过启动校验。两者同时使用时应选择同一引用，且所有声明均必须与安装源码一致。配置只在启动捕获，不提供热更新。

日志 `framework_release_preflight_verified` 带有限标量 `framework_release_revision`／`framework_release_sha256`；未配置为 `framework_release_preflight_unconfigured`，不声称已验证归档；失败为 `framework_release_preflight_failed`／error_type，不渲染路径、原 JSON、异常正文或凭据。

新源码制品的 `release/formats.json` 增加 `message_stage_materials`：复用运行时同一 codec 目录，保存 `source_manifest` 中现有 12 类严格材料的 JSON schema（包括原结果资产、图输入 v1/v2、逐审批图输入映射、投影回执及派生 Memory 材料）。每份 schema 保留自身嵌套定义；安装预检继续比较完整定义，不能仅凭 ZIP 摘要有效就接受缺失／漂移的材料清单。schema 是结构清单，不代替 Python 校验器、业务身份核对或执行权限，也不代表任意自由 metadata 都已版本化。

旧源码未导出这份目录时，归档探针保持旧清单原样，不补造空目录或回写旧制品；旧清单缺失不等于旧读者支持了新格式。现有普通读取、JSON 模式读取和 claim 前格式分类仍走原 reader，无新写入格式／版本上界变化。

**发布限制不变**：所有旧初始化读者升级／隔离前，不得启用引用写者。应用默认不创建消息材料 loader，API 普通消息受理仍走原路径；现在 main 可消费下述显式服务端策略，但本轮没有配置或启用生产实例。源码归档验收复用当前 venv，不等于双制品独立依赖安装、完整后端部署或 E4。

- `tests/test_framework_release_startup.py`：配置、原安装校验 factory、实际 lifespan 的资源前顺序、CLI 配置分支、日志有限输出，以及恢复当前源码快照的新进程预检。新进程的 SQL／业务初始化明确替换为空端口，不是全后端 lifespan 验收。
- `tests/test_framework_release_binding.py`／`test_framework_release_workers.py`：安装源码一致性、历史读者／真实 PG 与 Redis 的既有消费契约；具体结果和限制见实施记录。

### 持久绑定的兼容读取

v2 Worker 未装配能力对象时，在任何持久任务 lookup 前以 `framework_worker_capabilities_unavailable` 保留原投递，不尝试用默认严格读者解码新绑定。一次投递只捕获一份能力对象，lookup、格式核对与 claim 复用它；安装替换能力仅影响后续投递，不是运维紧急停止或撤销已授予 owner 的入口。命令格式解析仍先使用原 codec，legacy 投递不受此能力前置影响。

v2 Dispatcher 的任务读取与 claim 锁内的 task／owner 绑定均使用原 `RuntimeBinding` codec。只有明确注入 Worker 能力的读取才把严格新增字段、未知 runtime kind／model transport 或引用版本分类为 `framework_binding_format_unavailable`，沿原 TaskDeferred 保留 Redis 原投递，不增加 retry／dead letter 或领取副作用。claim 仍按 Session → owner → task 原顺序加锁，并在等待 Session 锁后重新读取；不能靠锁前校验代替事务内核对。

已知约束、摘要／fingerprint、合法格式下的身份不一致仍是原错误，不转为兼容等待；读能力不授予执行或恢复权限。普通 task API／未注入能力的底层调用、其他 owner 写权限端口和初始化读者保留原契约，不能据此认定所有旧初始化读者已升级。固定诊断事件为锁前 `agent_v2_binding_reader_unavailable` 和锁内 `framework_binding_reader_unavailable`，保留任务／Worker 标识，不输出原绑定或异常正文。真实 PG／Redis、失租／终态和锁等待反例见 `tests/test_framework_command_reader_admission.py`。

### 服务端内部的新绑定准备（v4 B／§4、F／§14.1）

`src/runtime/framework_submission_preparation.py::prepare_release_submission()` 接收显式的稳定绑定／Session／Turn 标识、checkpoint namespace、根模型 key、模型配置集合、限额及带时区时间。它先捕获配置，再用原安装 verifier 校验**本执行模块所在源码**与明确给定的真实归档引用，返回 `binding` 和 `model_budget`，交给原 `PostgresAgentTaskStore.submit_v2()` 同连接事务受理；自身不写数据库／队列、不领取或执行、不发模型请求。它不是公共 API，不根据环境或历史记录推断制品、模型或预算，也不检查／代替上层新接入路由授权。

- 新绑定使用现有完整上下文 runtime v2.3.0／state v2、`thread_id=turn_id`；Prompt／Skill 的 `release:<archive_sha256>` 标识已校验、可读取的**归档源码束**，工具 `sha256:<digest>` 对应真实 `release/tools.json`，依赖锁对应真实 `uv.lock`。不是任意版本字符串，也不是完整动态有效 Prompt／Skill、Memory 或检索资产已在 API 受理时冻结；这些仍须沿原 graph-input 唯一装配资产链补齐。
- 新预算格式 v2 的 `model_configurations` 保存与原 `model_invocation_parameters()` 白名单投影一致的语义参数原件，逐 key／fingerprint 校验，含明确 request profile／映射版本／摘要（有 profile 时）。不保存认证字段、endpoint 或 header 原值；endpoint／header 哈希只能核对，**不能还原连接或凭据**。执行仍需从既有配置端口解析当前授权并核对原 fingerprint，不能用快照授予永久调用权。
- 原预算 v1 仍为默认读写格式，省略新增字段，历史 wire 和摘要不自动改变或回填；v2 必须保存完整映射。原受理事务继续一次性保存 binding／owner、预算、task、原消息、stage／outbox，任何失败回滚，幂等请求不能替换已冻结配置或限额。无生产 DDL 或数据迁移。
- 当前能力追加 `model_budget_max_version=2`；call 上界仍 3，upload 仍 1。上界为 1 的预算消费者遇到 v2 沿原 TaskDeferred 保留 Redis 原 PEL，不增加 retry／dead letter／attempt；兼容读者可接续原 message_id。未知嵌套严格字段仍分类为格式不可用，已知摘要／身份／约束错误不伪装成兼容等待。实际旧源码的离线 codec 与实库读能力模拟分别验证，不混称旧源码 Worker 已完成独立部署。
- 失败日志为 `framework_submission_preparation_failed`，只记录固定阶段 `status=models/release/binding` 与 `error_type`，不记录配置／路径／原异常正文；畸形配置的序列化诊断转为受控错误，不向 warnings 输出输入。成功为 `framework_submission_preparation_verified`，仅附既有制品 revision／sha256 标量。

这一步不自动配置新写者或打开生产路由；普通 API 新消息仍走原 legacy 受理。所有初始化读者升级／隔离、完整有效输入冻结、发布与真实部署验收仍是上线前提。运行进程仍依赖可信且生命周期不可变的源码／依赖，不是热更新、ACL 或安全沙箱。

验证落点：`test_framework_model_admission.py`（v1/v2、原子回滚／幂等、原结果材料及官方模型＋本地 HTTP）、`test_framework_model_reader_admission.py`（实库格式／身份错误分类、原 PEL 接续）、`test_framework_release_binding.py`（真实源码归档、内部准备、历史读者与恢复源码新进程）。临时源码仓库只用自身 `.gitattributes` 保留实际锁文件原始字节，不改用户 Git 配置；同一 venv 的恢复源码进程不代表独立依赖安装或完整 E4。

### 显式接入原消息受理事务（v4 §4.1／§14.1）

`AgentTaskDispatcher` 可由受信服务端装配 `framework_submission_preparer(session, execution_request, command)`；该同步端口默认 `None`，main／CLI 不安装同步回调。它返回上面的 `PreparedFrameworkSubmission`，或明确返回 `None` 保留该模式的 legacy 路径；异常不回退。客户端 metadata／context 不得选择、替换或安装端口。`new_turns_enabled=false` 时不调用准备端口，新意图仍走 legacy；重试则继续返回首次已受理任务，不改其已有绑定。正式异步组合与服务端配置见下文。

原 `PostgresAgentTaskStore.submit_prepared_message()` 在既有 Session 行锁内先查同一消息幂等身份，再为首次请求调用准备端口，复用原同连接事务保存绑定／owner、模型预算、消息、stage、任务、事件和 outbox。准备端口必须同步、只读、无执行副作用；可校验已捕获的配置和本机制品，不能在持锁期间调用模型、图、工具、队列、额外 DB／网络或异步服务。此处不提供跨系统事务或撤销外部副作用的保证，也未验收生产并发性能。

- **请求幂等与执行证明分开**：API 重试按原存储 payload 核对请求意图，沿原未加前缀的消息 key 与 legacy 共用首次受理身份；不使用新配置、随机 Turn 或新时间重新决定绑定。任务 `input_hash` 仍复用原 `_v2_input_hash(payload, binding, budget)`，stage／恢复仍逐项核验同一绑定与预算，不新增宽松执行摘要。直接 `submit_v2()` 及其他操作继续使用各自原严格摘要／幂等规则，无 DDL、格式升级或历史回填。
- 并发、提交成功但响应丢失、后续关闭／移除／新增准备端口均不能生成第二个 Turn、替换模型快照或刷新预算 deadline；相同 key 不同 payload 仍 409。原准备失败、身份不符、预算／阶段／事件写入失败均回滚，允许同一请求重新受理，没有自动重跑已执行命令。
- 首次新绑定须由显式的同制品 Worker 能力和原预算 reader 准入；能力缺失／制品不符／旧预算 reader 不可作为写入许可。绑定与预算经原 codec 重验，不能用 `model_copy()` 绕过。该本机检查不证明所有其他旧初始化读者已升级／隔离，仍不能据此开放生产写者。
- 后续编排、上下文装配、graph-input、模型账本、原生终态及应用投影全部沿原 Worker 链；未在 Dispatcher 新造图、finalizer 或恢复分支。消息提交的日志／metric 按实际返回任务的绑定选择流，不能用本次候选 command 把复用的 v2 任务记为 legacy。
- 完整上下文 Prompt 只投影分类得到的路由参数，不把 `mode_intent.parameters.objective` 中的原请求副本再次提升到 system；原分类原件及其其他参数仍在冻结资产中保留，当前用户正文继续只由原生消息身份提供。legacy Prompt 不变，已冻结图输入的恢复不重新渲染。

日志 `agent_message_admission_reused`／`agent_message_admission_committed` 记录有限任务／绑定身份和 schema；`agent_message_preparation_failed`／`agent_message_prepared_values_invalid` 只记错误类型，不输出输入或原异常；关闭新意图为 `agent_message_new_turn_admission_disabled`。验证见 `test_framework_release_binding.py` 的真实 HTTP／PG／Redis、事务回滚、丢响应重试及官方框架＋本地 HTTP 完整上下文用例；证据等级与实际结果见实施记录 §173。普通 headless／Coordinator／审批等入口不因该端口自动迁移，发布门、独立部署与真实领域验收仍保留。

### 在受理事务外读取当前装配材料（v4 §4／§6）

需要查询当前模型配置与制品时，受信组合可改装配异步 `framework_submission_loader(session, execution_request, command)`，与同步 preparer 互斥，默认策略为空时返回 None。`FrameworkReleaseSubmissionLoader` 在工作线程中复用真实 Agent／Model Registry 的选模规则和 `get_runtime_config()`，再调用原 `prepare_release_submission()`；每次新意图读取当前材料，不使用启动缓存。模式集合、namespace、调用／Token 上限和截止时长必须由可信组合提供，没有自行推导的生产限额。未命中模式返回 None，不读取模型或制品。

Dispatcher 先无锁只读查询原 API 消息回执；已有相同请求直接返回，冲突仍 409，不再依赖当前材料源。未命中才读取材料，且不持有 Session 行锁、不写受理事实、不执行模型或工具。材料读取失败后只再查询一次并发提交回执；仍不存在则明确失败，不静默回退 legacy。候选若与原 payload 的显式模型 key 不同，受理前拒绝，避免先返回 202 再被 Worker 的冻结根模型规则拒绝；继承的 Session 偏好不冒充显式输入，仍允许 Registry 原有选择策略。

读取成功不授予受理权：原 `submit_prepared_message()` 在 Session 行锁内重新核对幂等、当前新接入开关、候选能力及全部既有事务约束，只提交胜出的绑定／预算／任务／消息／outbox。并发候选不能替换原材料；关闭开关可丢弃未提交候选，但不撤销已提交绑定。读取期间取消后，即使只读工作线程随后结束，也不产生受理事实。该两阶段边界不是 MySQL／PG 分布式事务，配置在采集期间变化仍以最终捕获并入库的参数原件为准，执行端继续核对当前授权与原指纹。

新增成功／回执复用日志为 `framework_submission_materials_loaded`／`agent_message_loaded_admission_reused`；失败 `agent_message_material_loading_failed` 只附任务身份和错误类型，不输出配置、请求或源异常正文。`test_framework_submission_loading.py` 验证真实 PG 行锁、并发、失败、取消、关闭和重试；`test_framework_release_binding.py` 的 external 参数用真实 Registry 加受控配置存储端口接通原 HTTP→Worker→官方框架与本地合成 HTTP。原装配子步结果见实施记录 §175；后续 main 可选组合见下节，仍不代表 MySQL 实库、付费供应商或完整 main 启动验收。

### main 的可选服务端受理策略（v4 §4／§14.1–14.2）

`deep_agents.message_submission_policy` 默认 None，不因安装依赖、配置制品或开启运行能力就自动创建新绑定。非空时，以下四个限额/namespace字段全部必填，没有内置生产数值；未知字段拒绝，不静默忽略：

| 环境变量（既有 Settings 嵌套规则） | 约束／含义 |
| --- | --- |
| `DEEP_AGENTS__MESSAGE_SUBMISSION_POLICY__CHECKPOINT_NAMESPACE` | 非空且非纯空白，最长 255 字符；逻辑 namespace，不替代物理 PostgreSQL schema |
| `DEEP_AGENTS__MESSAGE_SUBMISSION_POLICY__MAX_CALLS` | 1–100000；原根预算的总调用上限 |
| `DEEP_AGENTS__MESSAGE_SUBMISSION_POLICY__MAX_TOKENS` | 1–1000000000000；原根预算的总 Token 上限 |
| `DEEP_AGENTS__MESSAGE_SUBMISSION_POLICY__DEADLINE_SECONDS` | 有限正数；从任务创建时刻计算原根截止时间，排队／采集不会刷新它 |

同一服务端策略可显式增加整数 `graph_input_reservation_version`：缺省1冻结预算schema2，2冻结schema3。1继续按完整图请求审计归档估算；2只在估算副本排除已由固定SDK证实不发送的顶层ToolMessage.artifact，原归档、SHA、完整messages、调用/Token限额与截止均保留。仅接受整数1/2，拒绝布尔、字符串、浮点、null和未知版本；用环境配置此选择时，在 `DEEP_AGENTS__MESSAGE_SUBMISSION_POLICY` 的JSON对象中使用数值，例如在原四个必填字段之外加入 `"graph_input_reservation_version":2`，不使用会变成字符串的独立版本叶变量。正式用例策略使用同样的JSON规则。

配置工厂→原release准备→原消息受理事务传递该选择，不在受理后修改预算。新预算仍要求完整且匹配的根模型快照；版本不支持时，原能力检查在写入/claim前拒绝或延迟，不领取旧Worker不能读的预算。已有API回执重试先读取原件，不因现时策略切回1而重绑。选择2只适用于新受理，不修改历史预算或已持久预留量，也不启用生产路由。日志公开 `graph_input_reservation_version`／`model_budget_schema_version` 两个标量，不记录模型配置原件。

策略要求 `enabled=true`、`checkpoint_enabled=true` 和原成对制品配置；缺项在 Settings 校验时拒绝。`new_turns_enabled` 独立，可保持 false 以停止新接入而保留配置与存量运行能力。模式集合复用原 `pilot_mode_keys`，不新建第二份白名单；配置并不是该模式质量／兼容部署已验收的证明，发布前仍须完成原发布门。

main 在原 Dispatcher 构造处调用 `FrameworkReleaseSubmissionLoader.from_configuration()`，使用启动预检返回的能力与完整制品引用、当前真实 Agent／Model Registry 和显式策略。未配置返回 None；能力缺失／无引用／不可运行时明确拒绝组合，不猜测源码版本、制品或预算。工厂不读取模型配置、不执行模型、不写数据库，当前材料仍到每个新消息受理前才读取。CLI 复用 main lifespan，没有另一套策略解析。仅移除策略停止生成新绑定，不会取消存量；无绑定执行仍受原 Runtime 路由开关控制。

组合日志 `framework_submission_unconfigured`／`framework_submission_configured`／`framework_submission_configuration_failed` 仅记录既有制品身份或错误类型，不输出路径、策略原件和认证。验证由 `test_framework_submission_configuration.py` 的配置／环境／工厂与 main AST 审计、原生命周期和预检测试、原完整 HTTP external 用例共同覆盖。HTTP 用例使用真实配置预检与同一组合工厂，但应用资源仍手动装配，不冒称完整 main lifespan、MySQL 模型配置链路或 E4 已通过。另有已运行本机 MySQL 的只读 SELECT 1／连接池归属清理验收，不代替配置表或正式受理验收。实际结果和剩余限制见实施记录 §176；没有修改实际 `.env` 或启用生产策略。

### 真实 MySQL 配置到 HTTP 受理的只读验收（v4 §4／§6）

`tests/test_framework_mysql_submission.py` 以 `RUN_LIVE_MYSQL_TESTS=1` 显式启用，另需原真实 PostgreSQL／Redis 测试环境。它不运行完整 main：复用原隔离 app、正式项目夹具、实际源码制品校验、同一 `from_configuration()` 工厂、真实 `ModelRegistry` 与 `MySQLModelConfigStore`，沿原消息 HTTP 路由受理。策略四字段仅写入测试 Settings 副本，不修改实际 `.env` 或开启生产模式。

现有模型表只通过原 `list_all()` SELECT 读取，结果仍由真实数据库及原行转换器产生；测试专用 cursor 只放行该语句并禁止 initialize，不替换记录、不执行 DDL／UPDATE／种子。每次材料读取均核对工作线程、PG Session 行锁可取和受理事实尚未产生。前后比较原 Store 完整记录投影的内存摘要，不输出原记录、凭据、endpoint 或摘要原件；这不是全表物理快照、数据库权限控制或生产 SQL 安全策略。

explicit／auto／Session preference 分支核对正式项目身份、真实配置的非秘密参数原件和指纹、绑定／预算／原输入摘要、v2 outbox 及固定限额／截止时间。HTTP 202 后只核对持久受理，不启动 relay／Worker；账本调用为空，真实 HTTP transport 发送被测试明确禁止。已有回执重试和同 key 冲突不再读取配置源；注入连接端口故障时，新请求受控失败、无额外部分事实，恢复端口后原失败意图可重试。故障注入没有停止／重启真实 MySQL 服务。

实际命令、结果及限制见实施记录 §178。此验收补齐真实模型表到受理的读取边界，不代表该配置的官方模型对象／供应商发送、正式 AgentCase、完整 main、生产发布或 E3/E4 已通过；执行阶段仍必须核对当前授权与冻结指纹。

### 正式项目数据与现有图输入原件（v4 §4.1）

main 将既有 `ProjectService` 注入同一个 `build_turn_context_assembly()`；新完整上下文（v2.2／v2.3）只在上下文节点按 Runtime 已从 Session 写入的正式 `project_id` 读取一次项目正文。原 Session／Worker 的项目存在性和活动状态校验仍独立保留，不把一次正文读取说成整个请求只访问项目库一次。无项目不读取；有项目但服务未组合、记录不存在／已归档、返回身份不符或源异常时明确失败并记录 `framework_project_context_unavailable`，不使用客户端正文或切换 legacy。日志只有 Session／Turn／项目身份与错误类型，不输出原异常和项目正文。

新装配先丢弃请求 context 中的 `project_context`，再用正式来源写入该内部业务资料。只投影 id、project_key、name、description、base_url、graph_scope_key、status、created_at、updated_at、archived_at，不加入 created_by 或自动包含未来新增字段。原 HTTP payload／冻结 ExecutionRequest 仍保留输入证据；它们不是可信项目正文来源。Prompt 复用原转义／不可信内容包装，新增一次 `official_project` 资料段，来源为 `project_registry`，不授予目标权限、不覆盖固定业务环境、工具范围或用例版本。成功日志为 `framework_project_context_loaded`。

同一已装配正文和 Prompt 随原 graph-input 的 context／initial_state 入库，并直接进入实际框架请求。冻结后修改项目不改变该次调用；审批与原生终态后的结果读取／投影继续消费原图输入，不重新读取项目正文。新一次准备读取当时当前资料，没有启动缓存。原有项目活动状态／身份检查继续适用，冻结资料不意味着永久授权或归档后可继续发送。

这里保存的是现有 ProjectRecord 白名单字段的原件，不是新增项目版本表；updated_at 不是伪造的正式版本号。完整原件受既有图输入摘要保护，仅属于通用业务 context／Prompt 内容，不增加恢复权限、持久 schema、能力上界或 DDL。无此资料的历史已冻结图输入仍按原格式读取，不补齐／重渲染；无绑定及 v2.0／v2.1 的旧准备路径不增加项目正文读取。独立组合者若启用带项目的完整上下文，必须提供原项目服务，不能用缺失依赖冒充已接线。

验证位置：`test_framework_project_context.py`、原完整 HTTP 的 `test_framework_release_binding.py`、真实 PG 项目与审批／原件恢复的 `test_framework_context_runtime.py`。main 组合另有 AST 审计，不代替完整资源启动；实际命令、失败记录、结果与证据边界见实施记录 §177。正式用例版本执行、真实 embedding／供应商和领域 Runner 不由这一项目资料子步自动验收。

### 消费受理时的根模型选择（v4 §4／§6）

预算 v2 的非秘密配置原件通过原 `PostgresFrameworkModelCalls.frozen_policy()` 只读加载；`FrameworkModelBudget.root_configuration(binding.model_config_fingerprint)` 必须精确匹配唯一根配置，不以字典首项、角色名称或当前默认猜选。该派生读取不增加 JSON 字段／格式版本，不授予发送、owner 或恢复权限。历史预算 v1 没有配置原件，保留原图前编排选模契约，不推断或回填根身份。

尚未冻结 ExecutionRequest 的普通执行及获准 `orchestrating` 续接，使用仅替换 `model_key` 的临时编排参数，确保新语义准备和最终 ExecutionRequest 消费同一根 key。`auto`／空值不再根据执行时默认或 Session 偏好重选；明确 key 与冻结根配置冲突时，在编排前拒绝，不静默改写用户显式选择。原任务 payload、原消息元数据、source manifest 的请求摘要及完整绑定＋预算执行摘要保持原值。`orchestrating` 仍按原 PreparedSemanticInput 和账本状态复用／接管调用，不重新准备分类输入；`orchestrated` 直接消费已冻结请求，结果投影／ACK-only 不进入新选模读取。

bound Runtime 初始状态只查询 ExecutionRequest 的明确 key，不再回退 Session 偏好或当前默认。配置不可用时保留原 key 和绑定协议元数据并记录 `framework_bound_model_configuration_unavailable`，不能将当前默认当成可用替代；真实模型工厂与共享策略仍负责配置可用性、fingerprint、owner、预算及发送许可校验，快照不包含可恢复凭据／endpoint，不授权离线或永久调用。无绑定路径继续复用原默认 fallback。选模消费成功／失败日志为 `framework_message_model_selection_frozen`／`framework_message_model_selection_rejected`，仅记录任务／绑定身份、预算版本或错误类型，不输出原请求／配置正文。

验证落点：`test_framework_release_binding.py` 原 HTTP→PG／Redis→完整上下文官方框架链路覆盖 explicit／auto／受理后偏好变化；`test_framework_message_stages.py` 核对原 payload／摘要不变与显式冲突拒绝；`test_framework_orchestrating_recovery.py` 覆盖 v2 的 skip／未预留／ready／completed；`test_framework_orchestrated_message_recovery.py` 明确禁止已冻结请求恢复时重新读取选模策略；`test_framework_turn_context.py` 区分 bound 无 fallback 与 unbound 原行为。该消费修复的结果和证据边界见实施记录 §174；后续 main／CLI 默认关闭的可选写者组合见 §176 及本说明对应小节，不以消费修复或可选接线代替生产发布。

### 直接受控图内核（v4 E／§12.1；尚未开放执行路由）

`src/graph/controlled_case.py::build_controlled_case_graph()` 直接构建 `START → model → tools → model／END`，由图持有条件回边，不再依靠图外循环完成该内核的多次模型调用。这里没有替换 legacy 图、正式 AgentCase 的外层执行器或主应用组合。`RuntimeService` 与 `FrameworkWorkerCapabilities` 仍不放行 `langgraph`；测试专用版本 `controlled-kernel-test` 不是发布版本，不能用于生产准入。

调用方必须提供已冻结的 Prompt／输入、已治理的 LangChain 工具、当前执行 owner、同一 owner 捕获的 fenced saver 和共享模型策略，并在原根执行 scope 内以 `durability="sync"` 执行。构建时的 owner／kind／policy／saver 一致性检查不是实时授权证明；原模型、工具及 saver 边界继续检查实际执行权与预算。内核不会自己 claim RunItem／AgentTask、创建业务审批、收尾应用结果或决定 Assessment／Verification。

模型请求复用从原 Deep Agents 模块原样移出的 `src/application/models/framework_model_middleware.py::FrameworkModelCallMiddleware`；旧 import 路径保留为同一个类。主调用、摘要及子代理的原组合不变，没有另一套预算／传输／重试机制。工具扇出复用固定 SDK 的 `Send`／`ToolNode`、原生逐调用 HITL 和消息 reducer；`handle_tool_errors=False` 保证执行权错误外抛，不作为普通工具观察继续请求模型。

官方 `add_messages` 会用相同消息 ID 替换旧消息。真实捕获的重复 Responses ID 样本曾导致 source AI 被替换、ToolMessage 失配；内核在共享策略保存并结算原响应后、进入 reducer 前拒绝与输入重复的 AIMessage.id，保留原 source／工具链和已结算账本，不随机更换身份、不改 reducer、不自动重发。日志为 `controlled_case_graph_composition_rejected`、`controlled_case_graph_built`、`controlled_case_model_returned`／`controlled_case_model_failed`，不记录原消息或配置正文。

`tests/test_controlled_case_graph.py` 验证四种官方模型协议到本地合成 HTTP、真实隔离 PG 根账本／saver、同批 A/B 的逐项审批与严格 native messages 对比、预算回边、未知响应不重发、取消及失租。原应用工具桥的独立参数组复用真实 `ToolGovernanceService`／审批投影／`ToolRuntimeService`／PG ToolJob 和结果原件，handler 仍是测试 callback；审批决议直接写本轮隔离记录，不代表公开审批 HTTP 或正式 RunItem 入口已接通。回执文本不等于领域测试通过，详见实施记录 §179 的真实结果与剩余出口。

### 受控图调用与原生结果边界（v4 E／§12.1；未接正式 RunItem）

`src/application/runtime/controlled_case_adapter.py::ControlledCaseGraphAdapter` 将上述内核组合到原 captured saver／模型策略的 `execution_scope()` 中。初次输入只接受原生 LangChain 消息原件，不能以展示 role/content 字典重建历史；session／turn／namespace／runtime kind 必须匹配捕获的 owner，恢复决议与 native continue 不能同时提交。每次继续或重建都读取同一原根 deadline，不创建新的运行时预算或自动重试。调用方仍须从正式来源准备／冻结输入和工具，本适配器不会把普通请求文本升级为正式用例版本。

`src/application/runtime/framework_graph_invocation.py::invoke_and_audit_framework_graph()` 是从原 Deep Agents 适配器提取的共同调用端口：有 saver 时 sync durability；返回后只在计时器未过期时停用该次 timer；逐项比较返回 interrupt 与原生待办，无 interrupt 时复用原严格 `collect_native_terminal()`，最后捕获原根预算。Deep Agents 的正常／审批／continue 与受控图都调用此端口，原子代理事件流仍委托既有实现，不复制调度、消息 reducer、恢复证明或收尾。已有 Deep Agents 结果投影和异常类型保持兼容。

返回的 `FrameworkGraphOutcome` 只携带原始 values、子代理事件、原生中断、`NativeTerminalRead` 和预算原件。native proof／checkpoint timestamp 不是应用完成、正式测试通过或恢复许可；消息不一致会沿原核验异常拒绝返回结果，不忽略 messages。原生审批材料也不能替代业务决议授权。成功／失败日志为 `controlled_case_graph_outcome_captured`／`controlled_case_graph_invocation_failed`，不记录消息／配置正文，取消继续向外传播。

`tests/test_controlled_case_adapter.py` 覆盖四协议官方 SDK＋本地合成 HTTP＋真实 PG saver／根账本／业务 ToolJob、同一终态继续不重发、原生批准／拒绝与重建、根 deadline／取消、错误输入和原生／返回消息不一致。部分审批、计时器及输入反例为明确替身；这些证据不等于独立进程、真实供应商或正式 AgentCase 验收，实际命令与结果见实施记录 §180。原内部 Python 请求／Outcome 没有公开 API；Deep Agents graph-input 契约不能直接用于受控图恢复。下文受控 codec 是另一个明确版本，只完成内部执行／读取消费，不开放正式 RunItem／AgentTask 受理、RuntimeTurnResult／原件与唯一 finalizer、兼容 Worker／发布制品或 main 选路。

### 受控图 source-only 读取（v4 E／§8.2、§12.1；非恢复准入）

`ControlledCaseGraphAdapter.open_native_reader()` 只用显式的 `RuntimeCheckpointSource` 打开原 `BoundPostgresReader`，不从当前上下文取得 owner，不初始化 checkpoint schema，不解析模型／策略或重新构建业务工具。原 Python 请求仅核对 session／turn／物理 namespace 与 runtime kind；它**不是持久化固定用例原件、版本／制品兼容证明、RunItem 租约或应用恢复授权**。不以本端口存在提前发布新资产格式。

执行图和只读 schema 复用 `src/graph/controlled_case.py` 的同一 `StateGraph(MessagesState)` 拓扑与官方通道物化机制；该固定内核的 Prompt／工具／逐项审批配置不增加状态通道。只读 model／tools 节点均显式拒绝执行，saver 另行拒绝写入、setup 和审批材料消费。正常工具执行仍复用原 `ToolNode`／HITL，不复制 reducer、Delta 恢复或审批引擎。官方 `StateSnapshot` 可以观察中断，原 `collect_pending_tool_interrupts()` 是需要执行权的审批材料端口，仍不对 source-only 读者开放；等待状态不能冒充终态。

`src/application/runtime/framework_native_schema.py::native_graph_schema()` 仅选择原 schema builder。原 `require_native_terminal_original()` 在同一应用连接短事务内通过它重读，沿用原 serializer、namespace 映射、搜索路径恢复及 checkpoint／完整 native state／时间／通道／事件前缀比较，增加 proof 与 source 的精确身份比较。Deep Agents schema 现在明确拒绝 graph-input 与 source 的 runtime kind 不同，即使调用者同步更改嵌套 binding 并重新计算资产摘要，也不能将其解释为受控图。这个选择器不放行 Worker、不签发任何恢复或写入凭证。

`tests/test_controlled_case_native_reader.py` 验证四协议官方 SDK 到本地合成 HTTP、真实隔离 PG 的终态原件失租后重开、原生批准／拒绝后读取、真实业务 ToolJob／结果投影原件保留、只读中断观察和写入拒绝、事务内篡改反例及跨类型拒绝。内存 saver／不可调用节点是独立替身边界；实际命令与结果见实施记录 §181。日志 `controlled_case_native_reader_opened`／`controlled_case_native_reader_failed` 只含绑定／任务身份、epoch 或异常类型，不输出消息、模型配置正文或认证。

### 受控图冻结输入消费（v4 E／§9、§12.1；尚未发布业务写者）

`src/schemas/controlled_case_graph_input.py` 定义独立的 `ControlledCaseGraphInputAsset`，显式整数 schema 1／kind=langgraph，包含完整 RuntimeBinding、trace／model key、原 system prompt、官方 LangChain 原生消息字典、按原顺序的完整工具 schema、可 JSON 持久化的逐工具 HITL 配置及规范摘要。工具 schema 复用原模型中间件的官方 `convert_to_openai_tool()`，决定类型复用固定 SDK 的 `DecisionType`；不另建供应商转换器、消息 reducer 或审批引擎。新冻结边界要求稳定且不同的输入消息 ID，避免官方 add_messages 替换原输入；不随机补 ID。描述 callable 不可持久化，不能悄悄改为当前生成的文本。

`freeze_controlled_graph_input()` 不接受 resume／continue 标志，不保存 owner token 或恢复权限。`parse_controlled_graph_input()` 在每个执行／只读边界重新校验摘要，即使传入已构造的 Pydantic 对象，也不能利用其可变嵌套字典绕过。内容摘要不是签名或授权，资产必须仍来自服务器原件；本对象也没有冒充固定用例、完整有效输入清单、RunItem attempt 或应用结果资产。

`ControlledCaseGraphAdapter.execute_frozen()` 只从原资产重建值，显式传入当前已治理工具并用既有规范 JSON 摘要核对其完整 schema／顺序，避免 Python 相等判断混淆布尔值与数字；工具 iterable 只物化一次。schema 相等不证明 handler 代码／目标授权相等，工具治理、制品与 Runner 执行权继续独立校验。随后进入原 `_execute()`，在解析模型／调用策略前核对完整捕获 binding，不因 session／turn 相同就接受其他版本／Prompt／Skill／工具／制品身份。正常／native resume／continue 共用原图、根策略、预算和 sync saver，不新增第二个循环。决定是调用方独立提供的受治理控制输入，不从资产取得审批交付权或自动恢复资格。

冻结执行将 `controlled_graph_input_sha256` 放入固定 SDK 的 invoke metadata，由官方 checkpoint codec 与原 fenced saver 保存为内容引用。已有 checkpoint 必须引用同一资产；无引用的旧 checkpoint 不得被新资产收编。发现已有 checkpoint 后拒绝再次提交初次输入，只接受显式 resume／continue；没有 checkpoint 的裸资产也不获得继续资格。这是读取原件后的顺序检查，不是正式 case 的原子受理／CAS，不证明并发调用幂等，也不授予审批交付权。

原 `open_native_reader()`／`native_schema()` 现在也消费该对象或其 JSON 字典：先校验完整资产与原 source binding，再打开 source-only provider；不重构工具或解析当前模型。解析使用独立 JSON 副本，provider await 后不重新读取调用者可能修改的 raw 字典。读者入口校验当时最新 checkpoint 的输入引用；schema builder 保持惰性、不执行 IO，其本身不是原件核验证明。同事务原件复核沿原选择器消费同一捕获资产，并检查 proof 指向的精确 checkpoint 引用，而非仅比较资产自身摘要。旧 Python 请求的窄读取接口保留，不将它升级为固定用例证明。日志为 `controlled_case_graph_input_loaded`／`controlled_case_graph_input_rejected`，只记录绑定／turn、资产摘要或错误类型，不输出 Prompt、消息、工具配置或异常正文；执行和读者失败继续使用原拒绝日志。

本步仅为内部受控图 checkpoint metadata 增加上述引用，没有发布既有 message stage、AgentTask、RunItem 或 outbox 的新格式写者，也没有将 Deep Agents codec 偷换为 union。现有 Worker／Runtime 仍拒绝 langgraph；正式 RunItem 输入／上下文封存、AgentTask 自身 attempt 与 RunItem 原执行 attempt 的双归属、专用受理命令、投影和发布兼容能力仍须接通。`tests/test_controlled_case_graph_input.py` 的真实 PG／根账本和四种官方协议只连接本地合成 HTTP，工具为测试 callback；原生批准／拒绝不代表业务审批授权。结果和限制见实施记录 §183。

### 正式用例输入与命令读者（v4 E／§9、§12.1；reader-first）

`src/application/test_runs/controlled_case_preparation.py::prepare_controlled_case_input()` 只构建值：复用原 `execution_attempt()`、领取时计划 pin 校验和 `build_agent_case_context()`，核对调用者／正式条目／最新 attempt 的项目、用例版本、运行状态及租约身份，拒绝缺少原 pin、计划漂移、已有 checkpoint 或 recovered attempt 重新首次冻结。不读取当前计划来补历史 pin，不创建 Session／任务／outbox，不调用模型或工具；观察到租约字段相同不证明此刻仍持有执行权，同事务受理仍须锁定真实行、使用数据库时间并重验。

新 `ControlledCaseTaskInputAsset` 为独立显式整数 schema 1，保存原正式 `AgentCaseExecutionContext`（含目标完整内容、执行说明、来源及已解析依赖）、原 `RunPlanSnapshotIdentity`、独立 `run_item_execution_attempt_id` 和上节受控 `graph_input`，用原规范 JSON 摘要覆盖全部内容。核对唯一正式目标／版本、plan_id 和沿用旧 AgentCase 的 UUID5 `case-run:{run}:{item}:{original_attempt}` Turn 规则。parser 对字典和已构造对象均重新校验、复制深层 JSON，不能把 frozen 模型当成深层不可变。摘要与自洽身份不是签名、正式来源授权或租约；本函数仍接受由服务器装配者提供的图请求，**不证明完整有效输入／Prompt／Skill／Memory 管道已接通**。

原 `AgentTaskCommandV2` 增加内部 `case_execute` 操作及专用 `case_execution_input`，不新增队列或 v3 命令。case 只允许 `agent_turn`／`langgraph`，完整 binding、trace、project／run／item／version reference 必须匹配输入；禁止在公共 `attempt_id` 填入 RunItem attempt，禁止预填 worker／resource，也不接受第二份自由 payload。AgentTask 自身 attempt 仍应由其 claim 独立生成。其他操作不能携带 case 输入；缺省字段不输出 null，原 message wire 保持不变。公开 `AgentTaskRecord` 与前端只同步 operation 读者，不公开输入原件。

原 `FrameworkWorkerCapabilities.require_command_format()` 直接复用严格 codec：新资产／嵌套 graph 的未来版本或额外字段沿原兼容性等待分类，普通摘要损坏仍是验证错误。能力准入仍拒绝 langgraph，旧 Worker stream 仍拒绝 v2，现有 `submit_v2()` message writer 仍拒绝 case 操作；生产尚未装配 case 写者、双租约 CAS／fencing、受控结果 finalizer 或 main 选路。下节新增的是未装配的内部受理端口，不是生产开放。版本制品的命令 JSON schema 会自然包含嵌套新定义，但定义库存不等于制品兼容执行能力。

日志 `controlled_case_input_prepared`／`controlled_case_input_preparation_rejected` 只带标量身份、摘要或 error_type，不输出租约 token、完整 context／Prompt／工具／异常正文；成功摘要复用原 formatter 的 `artifact_id`，拒绝阶段复用固定 `recovery_reason`，不开放任意 extras。新专项 `tests/test_controlled_case_task_input.py` 的正式草稿→评审→启用→冻结计划→领取来源使用真实业务服务与内存存储，规划／对象后端为替身；真实 PG／Redis 组明确模拟未来任务／outbox 行，只验证读者拒领和事实无变化，不是正式 RunItem／AgentTask 同事务受理或实际执行验收。实际结果与剩余出口见实施记录 §185。

### 内部正式用例原子受理（v4 E／§9、§12.1）

`application/test_runs/controlled_case_admission.py::ControlledCaseAdmission.submit()` 接收完整冻结 case 命令、原 RunItem 的 lease token 和 schema 2 模型预算；仅受信服务端调用，**main／CLI／公共路由均未装配**。不会创建 Session、调用模型／图／工具、领取 AgentTask attempt，也不会延长 RunItem 租约。参与者复用原 PostgreSQL Run／Case／Task stores，连接身份用既有 `postgres_url()` 比较（不渲染认证），不把无关 Redis／MySQL 设置差异当成拒绝依据。

事务沿既有 Session → 计划共享投影锁 → RunItem → 原 Attempt 顺序，读取并锁定正式固定版本，复用原领取 pin／归档读者和纯准备器重新构造完整输入，再与原资产摘要核对。保持原合法兼容路径：归档缺失但当前完整快照仍精确匹配 pin 可以复用；归档缺失且当前投影漂移拒绝。取得绑定／模型预算 owner 锁后，**再次以数据库 `clock_timestamp()` 的现场时间检查原 running 租约和预算截止**，然后在同一事务保存 task、完整 input、原 Attempt 关联、绑定／预算、事件和既有 Outbox；任一步失败整笔回滚，不使用事务开始的 `NOW()` 或调用者时间代替现场检查。

`controlled_case_admission` 是新的保留 checkpoint key，原 Attempt 的 schema 1 关联保存正式身份、独立 `run_item_execution_attempt_id`、task、binding、plan pin、输入／提交摘要和数据库时间；严格读者不把继承 checkpoint 的新 Attempt 当作原执行。原内存／PG 通用 checkpoint 写口统一拒绝安装或覆盖此 key，必须走原子写者。其他旧 key 保持原行为，旧 AgentCase 遇到不同执行策略 checkpoint 仍走其既有显式对账分支。没有 DDL、历史回填、运行条目复用或旧失败覆盖。

同一原 Attempt 的并发首次受理由原 Item／Attempt 锁串行化；幂等身份由该原 Attempt 派生，重试核对完整输入／绑定／预算和持久关联，不重新生成或覆盖任何原事实。丢 ACK、Run 取消或原 lease 已过期后可以读取已受理回执，但**回执不是执行授权**。继承原 checkpoint 的新 RunItem attempt 不得重新首次冻结／派发原执行，须按后续独立恢复协议对账；AgentTask 自身 attempt 仍保持 None／0，未来由兼容 Worker 生成。

原完整 `case_execution_input` 形式继续可读，供内部首次受理使用；新增严格、互斥的 `case_execution_reference={run_item_execution_attempt_id,input_sha256}` 用于实际 Outbox／Redis 投递。投递不复制 Prompt、原生消息或业务 JSON；完整原件只在 PostgreSQL task input。非 case 操作不得携带任一形式，原 message wire 不增 null 字段。新参考字段对旧 extra=forbid 读者仍可能不兼容；未装配写者和当前 Worker 拒领测试不等于旧制品滚动部署已验收，不能据此打开写者。

日志 `controlled_case_admission_committed`／`reused`／`failed` 仅保存身份、固定失败阶段和摘要；原 RunItem attempt 用既有 `execution_id` 渲染，不冒充 AgentTask `attempt_id`。事件为通用字符串类型 `test_run.case_admitted`，payload 显式携原 RunItem attempt；不制造用户消息或 message-stage。协程等待者取消不能停止 `to_thread` 中的 SQL，日志 `controlled_case_admission_waiter_cancelled` 明确 `admission_receipt_unknown`，不谎称回滚、不自动重跑命令；重试只核对原持久回执。

`tests/test_controlled_case_admission.py` 的正式草稿／评审／启用、Suite／计划 Run、领取／start、受理和 Outbox 使用真实 PostgreSQL；规划模型、配置和对象后端仍为明确替身。原 Relay 真实发布到隔离 Redis，默认 Worker 两次读取实际 reference-only Outbox 后仍在 claim 前拒绝 langgraph。冷进程只验证导入／codec，不冒称独立执行进程验收。受理验证见实施记录 §186；后续内部引用核对／双租约见下节与 §187。完整服务器上下文装配、实际受控运行与 RuntimeTurnResult／唯一 finalizer、强杀和真实领域链路仍待实现／验收。

### 内部正式用例双租约领取与写入 fence（v4 E／§8、§12.1）

`PostgresAgentTaskStore.claim_controlled_case()` 是未装配的内部执行准入口，复用原 claim／Attempt／事件事务，不创建第二个调度器。仅接受 reference-only 命令；在 Session 锁内严格比较持久 task 身份、完整 case／graph 输入、原 RunItem checkpoint、plan pin、输入／提交摘要和根预算。未知输入／预算格式沿原兼容性等待分类，损坏／漂移不领取；不重新查询、分类或生成当前 Prompt 替换原件。通用 claim 不能绕过该端口直接领取 case。

新增 `FrameworkWorkerCapabilities.controlled_case_available` 默认 false，仅内部 Harness 显式提供 true；`from_artifact`／`from_configuration`／main／CLI 未启用。即使提供此能力，当前 Dispatcher 仍不走专用 case claim／执行／finalizer，不能据此开放生产 Worker。完整领域执行、正式结果投影和滚动制品验收仍待完成。

claim 沿 Session → 同一物理 Run 表的计划共享投影锁 → Item → 原 Attempt → runtime owner → task 的锁顺序，取得现有模型账本兼容读锁后，以数据库现场时间复核原 RunItem lease／deadline，再原子生成独立 AgentTask attempt／token／epoch。原 RunItem attempt、租约、冻结输入和预算不重置、不续期。两项并发只允许一次领取。原 running task 已失去自身 owner 时仍沿原逻辑进入 recovery_required，不重新运行图。

Worker 内存中的 `RuntimeExecutionOwner.controlled_case_lease` 捕获原 RunItem 身份、attempt_no、worker、lease capability 和输入摘要，始终从序列化与 repr 排除；不进入 Redis、checkpoint source、图状态或公开 TaskRecord。剥离这个字段不能继续写正式 case；source 仍只读，不是执行许可。两个 attempt／token／worker 各有独立含义，不相互冒充。

既有 `assert_runtime_owner()` 对正式 case 在同连接取得业务锁，再取 runtime owner 锁，用同一个锁后 DB 时间检查两项 lease。原官方 saver／pending writes、模型账本以及其他调用此 owner 端口的事务共用此规则；不在图运行期间持锁。saver 的 checkpoint-only search_path 下，业务查询及计划锁的 regclass 均明确使用 public 物理表；不换成另一个 advisory 锁资源。双租约 heartbeat 也沿同连接，原子更新 Session／runtime owner／RunItem 的到期时间，任一步失败全部回滚，任一 lease 已失效都不复活。

终态重复投递严格读原受理身份／原件，仅返回没有 runtime_owner 的回执；Run 已取消不应误杀该只读分支，但绝不借此授予执行权。未实现 case 的唯一应用 finalizer 前，通用 finish 禁止将它标成 completed，并留下 `controlled_case_finalizer_required`；失败／取消／对账沿原终态规则。锁等待复用原 SQLSTATE 55P03 → TaskDeferred 分类；协程等待者取消记 `claim_receipt_unknown`，不谎称同步 SQL 已停止，不自动重领。

实际红绿与验证范围见实施记录 §187。真实 PG 正式来源、隔离 Redis、官方 saver、模型账本预留属于本轮范围；没有实际模型 HTTP／领域 Runner、受控图独立 Worker 强杀或正式结果 finalizer 验收。数据库 fence 不能撤销已发送的外部操作，未知效果仍需原 journal／停止回执或人工对账。

### 内部正式 case 的一次性原生执行（v4 E／§9、§12.1）

`ControlledCaseExecutor.execute()` 接受专用 claim 捕获的双租约 owner、调用者已取得的资源 fencing 身份，以及异步 `build_business_tools(prepared)` 工具装配端口。它不是 Dispatcher、重领／续租循环或 finalizer，main／CLI／生产 Worker 均未装配，默认 case capability 仍为 false。正式完成仍被原 `finish(completed)` 拦截。

执行器深拷贝 Worker 对象，保留不可序列化的第二租约、隔离可变 input；先读取严格原件，再复用原 task `begin` 事务。在 Session／原 RunItem／owner／task 锁内，对 case 额外核对持久原输入、captured input、绑定／正式身份、原受理 checkpoint／plan pin 和提交摘要。取得原预算的共享锁后，再以原 owner assertion 复核两项租约和 DB deadline。只有原事务提交 running／Attempt／事件后，才调用工具装配和原 `execute_frozen()`；没有新 DDL、checkpoint 格式或中间 result_payload，也没有伪造 message-stage。

工具装配保留原“running owner 才能读取 gates”的规则，不能提前构造再放宽检查。装配得到的工具仍须与冻结 schema／顺序一致；执行继续走原模型策略、根账本、官方 saver、ToolNode 和业务 ToolJob／权限治理。共享工具事件依据原 binding 标注 `langgraph.tool_governance`／`harness=langgraph`，Deep Agents 的既有值不变，不将 controlled case 伪贴为 Deep Agents 或 DA-E 阶段。事件名和公开 DTO 不变，消费方按原通用事件处理。

执行器复用原 owner-bound `SessionEventSink.run()` 与 `graph_event_scope`，治理事件逐项 await PostgreSQL ACK，失败阻断后续执行，不使用内存溢出后的静默最终补刷。这里只证明已确认的单项事件持久化；没有声明完整事件集合、RuntimeTurnResult、应用提交或正式测试裁决。

返回类型仍是原 `FrameworkGraphOutcome`：原生终态、逐项 interrupt、消息和根预算材料，不是应用结果资产。图返回、等待审批、模型 unknown、工具迟到或协程取消均不自动把 AgentTask／RunItem 置 completed。原 running 意图在重复／并发执行时阻断二次 invocation；失租由原 recovery_required／对账规则处理，没有恢复授权便不能重跑。begin 的 `to_thread` 等待者取消可能仍提交 SQL，固定日志保留 `begin_receipt_unknown`，不谎称回滚；原生只读 reader 不因旧租约失效而丢弃原件，也不授予重执行权。

真实正式来源＋本地合成 HTTP／工具、实际官方框架与 PG／Redis 的验收见实施记录 §188。完整服务器上下文与工具装配、确定性 RuntimeTurnResult 原件、唯一 Session finalizer、Assessment／Verification／证据与正式 RunItem 完成事务、case 审批继续／强杀恢复及领域／真实供应商验收仍待接入，不能据本内部执行出口开放生产。

### 正式 case 的完整上下文准备与冻结消费（内部端口）

`ControlledCaseRuntime.prepare_input()` 复用原 `RuntimeService._build_initial_state()` 与
`TurnContextAssembly` 的 context_builder → router → permission_gate → prompt_assembler，
不运行 legacy 图、不重分类、不新增模型循环。先核正式版本、原 RunItem attempt／plan pin、
专用空 Session、绑定模型和预留投影身份，再冻结真实装配的完整应用 state、Prompt、
原生输入、Skill 内容和工具描述。准备阶段不调用执行模型／业务工具，也不写业务库；
检索与配置端口仍由应用装配；其真实 embedding 等依赖另需环境验收与调用授权，
不能由本测试替身推断已验收或保证不发生外部检索调用。

正式来源使用原 `AgentCaseExecutionContext`，无业务用户行／message-stage／跨 Turn transcript。
原生协议中的 HumanMessage 显式标记 `source=test_run.agent_execution`，身份来自原固定 Turn；
不能把它解释为伪造的持久用户消息或 Session 历史发布。request 中的框架／Deep Agents 保留标记
不授予新格式，原 managed UI 的重复工作流 Skill 排除规则保留，trusted direct security 仍关闭。

新增 task input schema 2，复用 `FrameworkRuntimePreparation` 保存绑定与预留 assistant／snapshot
身份和图前 state；graph input 仍为原 schema 1。摘要同时覆盖准备材料，读者核对正式上下文、
原生来源、Prompt、工具 schema／顺序、审批面、模型协议和原事件身份／时间／顺序。
原 schema 1 保持可读、不得在新应用端口内静默补装配。原受理事务复用同一纯准备函数重构原件，
核当前专用 Session；claim 在原写入前检查 `controlled_case_input_max_version` 和 assembly 能力。
旧格式能力显式不足则 defer，不重写输入、不领取租约；默认 `controlled_case_available=false` 不变。

`ControlledCaseRuntime.execute()` 仍委托 §188 的一次性 executor 和双租约 begin；running 提交后，
用原 `SessionEventSink` 逐项确认冻结准备事件的原 ID／时间，再从冻结 state／描述装配治理工具。
新 Worker 不重新检索项目、Memory、Skill、MCP 或配置来替换原上下文；工具执行仍走现有实时治理。
ACK 失败保留 running 意图且禁止重跑，不能把准备时间冒充执行／数据库写入时间。
schema 2 的 `ControlledCaseRuntimeOutcome` 仍只含应用状态、ToolJob 记录和原生读材料，
不静默升级历史输入。§190 首次引入 task input schema 3，单独冻结结果投影版本、
`current_final_ai_text` 输出契约与 `native_checkpoint.ts` 时间来源；graph input、binding 和命令
envelope 格式不变。旧格式／assembly 能力不足的 Worker 在 claim 前 defer，默认受控能力仍关闭。

schema 3 原生正常结束后，在原 executor 的 owner／sink 作用域内，复用同连接官方原生读者核对
精确 checkpoint、冻结输入、原模型预算／已结算账本、原 ToolJob／工具展示与 runtime slot 和
已 ACK 的有序事件。确定性投影器复用通用 snapshot／RuntimeTurnResult 装配，不贴 DA stage，
不重新检索或执行模型／工具，不从 JSONB 重新拼造工具字符串。snapshot 身份／时间保留执行前
预留值，终态事件身份按冻结规则派生，时间明确是原生 checkpoint 创建时间而非应用提交时间。
原 sink 逐项 ACK 终态事件并持久事件集合声明后，才返回可选 `runtime_result`。

同一原 live 双租约下的 `ControlledCaseResultReader.read()` 可从精确原生读材料与已声明集合重读
同一结果；**不是失租恢复／A2-2 授权**。已知截断／阻止响应不标完成；当前 AI 文本为空时不回退
旧答案，也不假装支持受控图尚未提供的结构化空结果。原生审批等待返回 `runtime_result=None`，
不把它变成业务审批许可。无 Job 的执行前拒绝／失败只复用匹配的治理审计时间和原件，仍无
`output_reference`，不是外部执行证据。模型账本结算不等于缺失的模型响应对象已被导入。

终态事件／集合 ACK 失败、失租或提交后 ACK 丢失均不自动重跑；保留原 running 意图与实际
持久事实。schema 3 的结果与事件集合仍**不是不可变结果资产、Session 最终提交、审批恢复许可或
正式测试裁决**。本端口未安装到 main／CLI／生产 Dispatcher；原 `finish(completed)` 仍要求
尚待接入的唯一应用 finalizer，不得仅凭文本、RuntimeTurnResult 或事件声明完成 RunItem。
唯一 Session finalizer、正式 Assessment／证据与 RunItem 原子完成、业务审批继续、强杀恢复、
真实供应商／embedding／RustFS／领域 Runner 及部署验收仍未完成；不得据此开启生产。
schema 4 的原结果资产留存见下节。真实来源／替身、实际命令和验证限制见实施记录 §189–191。

### 正式 case 原结果资产与 Verification 输入留存（内部端口）

§191 的准备端口生成 task input schema 4，在原完整准备中冻结
`FrameworkVerificationPreparation`（规则版本、原绑定／trace、预留时间与能力快照），
并核对图前 state 中的同一原件；不在图后用最新配置替换。schema 1／2／3 含义不变，
schema 2 只执行、schema 3 只投影，不能静默获得 schema 4 的留存行为。

正常原生终态与事件集合已 ACK 后，原 owner／sink 内调用
`FrameworkRuntimeResults.freeze_controlled_case()`。在同一短事务复核原 live 双租约、
精确 native checkpoint、原任务／输入／预算、模型账本、ToolJob 和事件，核对完整确定性 JSON
投影，复用原 Verification builder 首次生成结果。`ControlledCaseRuntimeResultAsset` schema 2
沿用同一结果资产契约，显式增加正式 run／item／原 RunItem attempt，绝不伪造 message-stage。

原 RunItem attempt 的 checkpoint 从 1 扩为 2，包装原 admission 与结果资产，原 key／
`checkpoint_at`／admission 事实不变；`retained_at` 使用本次实际 DB 留存时间，不冒充图结束时间。
同事务追加稳定身份的 `test_run.case_result_prepared` 审计回执，绑定原资产摘要，
`application_finalized=false`；它不是 completion 事件或业务裁决。claim 前与锁内均检查
`controlled_case_input_max_version=4`／checkpoint strict codec（§191 上限 2，当前上限 4，见后两节），
旧能力或未来格式 defer、不改原件；默认 `controlled_case_available=false` 不变，
本兼容测试不是双制品部署验收。

同一 live 双租约下的 `load_controlled_case()`／重复 freeze 复核原件、资产与原审计回执，
复用已留存 Verification，不重新调用 builder。未知提交、协程等待者取消或 ACK 丢失不得自动
重跑图／模型／工具，也不能声称同步 DB 线程已停止。审批等待仍无 result_asset；
原 `finish(completed)` 仍拒绝。本留存端口不承担 Session 分项写入、正式 Assessment／RunItem 完成、
失租恢复许可、独立 case Worker 强杀或 main／CLI／生产 Dispatcher 接线。

### 正式 case 共享分项写入与原 attempt 回执（内部端口）

§192 为原 snapshot／event／observation writer 增加显式正式来源端口，不复制算法或新增 finalizer。
`FrameworkProjectionWrite.controlled_case_native` 仅传递内存中的精确官方原生读材料，默认 None；
不是持久字段或公开 DTO，不从文本／简化 JSON 重造 native。普通 message 来源仍走原 stage，
原 message-stage schema 8／9／10 写法与最终应用提交不变。

正式来源每次在同一连接锁定原 RunItem／attempt 和 AgentTask 双 owner，读取持久 schema 4 输入，
复用完整 `ControlledCaseResultReader.read_in_transaction()` 复核 native、预算、模型账本、ToolJob、
有序事件集合和原投影，再核留存资产与稳定审计回执。缺 native、失租、输入或任一原件漂移拒绝，
不绕过旧检查。写回前再次用 DB clock 核双租约，原分项行与回执同事务。

原 attempt checkpoint 3 保留 admission／原结果资产／retained_at、原 key 和 checkpoint_at；
只增加 `projection_receipts`，复用现有 snapshot、event、observation asset／commits 类型。
观察资产与回执成对、绑定与原结果摘要严格匹配，未知字段拒读；
§192 的 checkpoint 上限为 3（当前为 4，见下节），旧 reader2／未来格式 defer，不修改原件。
默认 `controlled_case_available=false` 仍不变，未做双制品滚动部署验收。

snapshot 重入核实际行头、完整内容与原回执；数据库合法分配 version 不改冻结意图，DTO 时间仍遵守
既有 UTC-naive 契约，物理 TIMESTAMPTZ 与原 aware 时间一致。runtime event 可核原行后补分项回执，
新生成事件的裸行不可收养；观察沿用一次准备的原资产／请求，无 embedding 调用，已存在行逐项
核内容和回执，缺失／漂移转对账，不覆盖。并发分项在原锁内合并，不丢其他回执。

snapshot 等待者取消仍传播 CancelledError，并记录 `snapshot_write_receipt_unknown`、
`automatic_replay=false`；这不是后台 DB 线程停止或事务回滚证明。提交后 ACK 丢失保留真实事实，
不得自动重跑图／模型／工具。上述分项端口本身只保存部分回执，不证明应用已最终提交，
不创建 message-stage／业务用户行；唯一 finalizer 的正式来源入口见下节。
正式 Assessment／RunItem 完成、业务审批继续、失租恢复／独立进程与 main／生产路由仍待，
不能凭分项回执调用 finish 或判通过。

### 正式 case 唯一 Session finalizer 与应用提交（内部显式接线）

§193 的 `ControlledCaseRuntime(runtime_service=..., session_service=...)` 可显式连接原 SessionService。
仅 schema 4 正常原生终态／原事件集合／结果资产已留存后，在原 executor owner／sink 关闭前，
调用 `finalize_controlled_case_result(owner, native=...)`。默认未传 SessionService 仍只准备结果，
历史 schema 1／2／3、审批等待不静默升级；未装配到 main／CLI／生产 Dispatcher。

该内部端口要求当前捕获的原 live 双 owner，先完整核原件并读应用提交证明；未提交时加载原资产，
进入**现有唯一** `_finalize_runtime_result`，重读原资产、原消息／时间／Verification，
不重跑图、模型、工具或 Verification builder。原消息来源仍要求其真实 user 行，正式来源明确没有，
不伪造 message-stage 或业务 user 行。工具展示与 assistant 原身份／内容、Verification 原结果，
沿同一 Session rebase 和 immutable-message 写法提交，保留并发偏好、排队输入和其他 Turn 消息。

checkpoint 4 继承原 admission／资产／部分回执，增加原 FrameworkProjectionCommit 和
post_commit_memory_intent／plan／可选 execution；原 key／checkpoint_at／retained_at 不变。
证明 scope 仍为 `session_messages_completion_events`，不是正式测试结果或 RunItem 结算。
实际 snapshot／必需事件、消息、Verification、模型／ToolJob 摘要与 owner 均在原最终事务复核，
写 proof 前再次按 DB clock 核双租约，Session 行／消息／completion 事件／proof 同事务。
合法 snapshot version 分配不回写原意图；缺失、漂移或裸行不冒充完整提交。
`controlled_case_checkpoint_max_version=4`，input 上限仍 4，reader3／未来字段／version5 defer；
默认 controlled_case_available=false 不变，本读者测试不代表双制品部署验收。

正常提交沿原纯策略冻结 Memory 意图／计划，原 Memory 执行器复用来源端口与精确 native，
原行／执行回执同事务；没有第二个派生写入算法。Memory／cleanup 仍是提交后独立效果，
失败保留已提交的 Session 和原 unknown 事件，不伪称效果完成。
已有完整应用证明时只读／ACK，不再次调用 finalizer、Verification／观察 builder 或 Memory；
派生 Memory 行后续缺失不会触发自动修复，未知效果不因重入重派。

取消／ACK 丢失保留真实 SQL 事实并记录 application_commit_receipt_unknown，不自动重放；
等待者取消不是后台线程停止证明。事务内日志 application_commit_in_transaction 仅说明已写待提交，
只有最终事务实际返回后才记录应用 finalization 成功。
这里的 Session completion 不等于 case passed：非空 Verification 的 failed 原结果仍保留，
AgentTask／RunItem 仍 running／无正式 result_id，原 finish(completed) 仍拒绝。
正式 Assessment／证据与 RunItem fenced 原子完成、业务审批继续、失租后的正式恢复／只读 Memory
对账与独立 case Worker 强杀、main／逐模式／真实领域／E3/E4 出口尚未完成，不能据此开启生产。

### 正式 case 原 Assessment 留存（v4 E／§12.1；准备，不是结算）

`ControlledCaseRuntime` 仅在显式装配 `session_service` 和 `assessment_service` 时，
于原 executor 的双 owner／事件 sink callback 内，依次完成原结果留存、唯一 Session finalizer、
`ControlledCaseAssessments.freeze(owner, native=...)`。默认不装配评估；无 Session finalizer 的评估装配拒绝。
历史输入、审批等待不自动升级，main／CLI／生产 Dispatcher 未接线，默认 controlled_case_available=false。

原固定用例、模型已保存的完整回执、ToolJob／artifact／操作和 effect inventory，使用原
`AgentCaseAssessmentService` 的同一解析、归属与评估算法；不调用新模型／工具或自动纠正回执。
实际值由原 Job 输出读取，空 checks 不得通过，模型自报 passed 不是正式判定。
读原应用证明与证据、评估前后复核及最终 DB-clock 双租约检查均在同连接事务；
这里冻结证据快照，不证明全计划所有并发操作已经排空，也不授予 consumption completion 权限。

checkpoint 5 继承原 admission／结果／分项／Session proof／Memory 回执，增加严格版本化的
`ControlledCaseAssessmentAsset`，scope=`controlled_case_assessment_preparation_only`。
保留原 Verification 身份、时间、证据及无 lease 的标准 RunItemCompletion 内容/hash；
原 key／checkpoint_at／retained_at 不变。原应用 proof 的 scope/hash 不纳入新增评估。
原件摘要同时保留完整 artifact SQL 行，不能因 DTO 隐藏字段而忽略物理证据漂移。
同一事务写 checkpoint 与稳定 `test_run.case_assessment_prepared` 审计，事件明确 run_item_completed=false。
重入／load 复核原输入、native、账本、结果、应用行、证据、评估及原审计，不再生成 Verification。
缺失／冲突不覆盖，load 不创建；取消／提交后 ACK 丢失记 assessment_write_receipt_unknown，
automatic_replay=false，等待者取消不是 SQL 线程停止证明。

原件校验复用工具首发／回放的纯输出投影（原压缩、下载字段、操作元数据），
不再把投影后输出直接等同原 Job payload；仍逐字段精确比较，不忽略 artifacts／messages。
checkpoint 读者上限为5、input仍4；reader4、未知字段及version6 defer，不重写原件。
schema5下原分项／派生 Memory 回执写入保留评估，完整应用证明的 Session ACK 仍只读。

该端口尚不插入正式 TestCaseResult、不更新 RunItem／attempt／run totals、不完成 AgentTask；
原 finish(completed) 仍拒绝。后续需复用原 RunStore 的 fenced 原子结算，不能把本资产当完成许可。
业务审批继续、失租后的正式恢复、独立 case Worker 强杀、main／逐模式／真实领域与 E3/E4
仍保留为独立验收出口。测试证据与剩余范围见实施记录 §194。

### 正式 case 完成旁路封闭与原 RunStore 事务核（v4 E／§12.1）

原 `complete_item` 和 `complete_denied_approval` 现在均拒绝原 attempt 的
`checkpoint_key=controlled_case_admission`，包括已存在 result 的重复确认分支；
内存与 PG 存储保持一致。识别依据是已有精确保留 key，不解析、降级或覆盖未知 checkpoint。
旧 `agent_case_execution`／其他非受控 key 的合法完成与幂等语义不变。
通用 HTTP 完成接口沿既有 ValueError 映射返回409，不新增请求字段或绕过开关。
拒绝时记录 `controlled_case_result_atomic_writer_required`，reason 为
`controlled_case_atomic_settlement_required`，不把 lease 或原 payload 写入日志。

原 PG 完成路径抽为 `_complete_item_in_transaction`，只使用调用方 cursor，仍执行原幂等、
lease 校验及上述保留检查。原结果／item／attempt／时长／run totals 写入算法统一移入
`_complete_locked_item_in_transaction`，没有复制另一套完成算法。
后者只是与 `_write_item` 同级的内部存储原语：调用方必须持原锁并完成权限核验，
它不是可供 Worker／HTTP 调用的结算端口，不自行创建连接、commit、重试或发起执行。

这一步只封闭两个完成入口的半提交旁路并准备原事务核，不补造既存半结果的结算证明，
也不代表所有历史异常或领取／回收路径已验收。正式双 owner 结算、原子证明和终态只读 ACK
由下面的独立端口承担；业务审批继续及失租恢复仍待实现，不以 Session completed 或原 Assessment
资产替代。该前置修复本身未改变 main／CLI／生产 Worker 装配、checkpoint 版本或默认能力开关。
事务核证据见实施记录 §195。

### 正式 case 原子结算与终态 ACK（v4 E／§12.1；内部显式接线）

`ControlledCaseSettlements.complete` 在同一 PG 短事务锁原 Session、plan、RunItem／attempt、
runtime owner、AgentTask／attempt 与 run；核原输入、原生终态、模型／ToolJob、原结果资产、
应用 proof 和原 Assessment／证据后，按新 DB clock 再核双租约。
复用唯一 `_complete_locked_item_in_transaction` 写 result／item／attempt／时长／run totals，
复用原 task 状态、attempt 结束、owner 结束及 Session lease 清除算法，不串联两个独立提交。
原 failed／blocked 结论不被 Session completed 或模型自报通过覆盖。

原 attempt 的 checkpoint6 追加严格 `ControlledCaseSettlementReceipt` 与稳定
`test_run.case_settled` 审计，保留 admission、原结果、应用提交、Assessment 和派生计划原件。
证明关联原 Assessment 与完整 result／item／attempt／task／task attempt／owner／完成事件行摘要；
attempt 摘要仅归一化自引用的 receipt 外壳，不丢弃原 schema5 内容或物理未知字段。
Worker checkpoint 读者上限5→6，input仍4，默认 `controlled_case_available=false` 不变。
旧读者／未来字段或版本沿原协议 defer，不创建新领取权或降级重写。

`load` 只确认已存在的完整结算；`complete` 重入已有 checkpoint6 也只读 ACK。
它先核真实终态行和完整证明，再复用原输入／原生／应用／评估原件校验。
此窄端口不以过期 owner 冒充 live owner，不重建 Assessment、finalizer、图、模型、工具或 Memory。
缺原件、裸半结果、漂移或未知结算均不自动修复／重跑；取消等待者或提交后 ACK 丢失记录
`settlement_write_receipt_unknown`、`automatic_replay=false`，不声称后台 SQL 已停止。
普通原结果读者、Assessment、分项写者和 generic finish 仍拒绝已终态 owner。

`ControlledCaseRuntime` 仅在显式同时装配 Session、Assessment、settlement 服务时结算；
先等原 executor 的事件 sink 排空关闭，再使用捕获身份调用结算端口，并由该端口重核 DB 权限。
不在仍可写事件的 graph callback 中清 lease，不添加第二套调度或循环。
`settlement_receipt` 是可选内部结果字段；只配置原 Session／Assessment 的已有调用保持原语义。
main／CLI／生产 Dispatcher 未装配；业务审批继续、正式失租恢复与独立 case Worker 强杀仍待验收。
本步真实测试与剩余出口见实施记录 §196；不能等同全系统切换。

### 正式 case 持久交付终态只读确认（v4 E／§12.1；内部端口）

`ControlledCaseSettlements.acknowledge_delivery(delivery, capabilities=...)` 只消费原
reference-only outbox 交付，不需要旧进程的 owner／native Python 对象。
先用原严格 command／binding／input／checkpoint 读者核精确交付身份与制品兼容性，
再锁原 Session、plan／item／attempt、owner／task／attempt、run，并核 checkpoint6、
完整物理终态行摘要与唯一结算审计。没有完整原子结算即拒绝，不能从 Session completed、
schema5 Assessment、单独 result 或原生终态推断结算已成功。

身份读取仅构造不含执行 token 的 `RuntimeCheckpointSource`；通过摘要校验后，使用同连接
`BoundPostgresReader` 精确读取证明指向的原生 checkpoint／完整消息，复用原 native、
冻结输入、账本、ToolJob／artifact、结果资产、application proof 和 Assessment 校验。
原 `require_native_terminal_original` 与新 source-only 读取共享同一物化算法；
普通 live reader 仍前后核双租约，不新增公开 skip-owner 或重建 `RuntimeExecutionOwner`。

制品／运行时／状态版本检查从原 `require` 抽为 `require_runtime_artifact`，
正常 claim 的检查顺序和语义保持；ACK 不需要开启新执行开关，
`controlled_case_available=false`／`deepagents_available=false` 的兼容只读进程也可确认原件。
不兼容版本、未来字段和 reader5 仍 defer，不降级写回；本轮不新增持久格式或 DDL。

该端口不 claim／begin／续租／修复／重新裁决，不补 Memory，不执行图、模型或工具；
缺失、漂移、裸半结果和取消均保留原结果，日志 `settlement_read_unsettled`、
`automatic_replay=false`。调用者取消不证明后台只读 SQL 已停止，更不产生可重跑资格。
已有普通 claim 对 completed task 只返回终态原记录，不授予新 owner。

独立进程验收涵盖原 Assessment 后、结算事务内审计已写但未提交、提交后 ACK 前强杀：
前两者保留 schema5、无 result／结算审计，新的只读进程拒绝补结算；后者保留 schema6，
新进程只凭 settings＋交付重复确认原 receipt，原件摘要不变。本地模型返回空 checks，
正式结论仍 blocked，没有 ToolJob／artifact／工具效果，仅一次本地 HTTP；
这是显式受控服务端口的真实进程／PG／Redis 验收，不是生产 Dispatcher／资源 heartbeat
接入、正式失租后的恢复资格、实际领域 Runner 或真实供应商验收。
main／CLI／生产开关不变；详细红绿与剩余出口见实施记录 §197。

### 正式 case 失租原件与通用回收边界（v4 E／§12.1；恢复前置）

内存／PostgreSQL RunStore 的 `recover_expired`、`recover_all_expired` 只对普通条目
执行原 expire-attempt／重新排队算法。原 attempt 的精确 checkpoint key 为
`controlled_case_admission` 时，保留原 item／attempt 的身份、状态、租约、计时与完整
checkpoint，不解析、升级或丢弃其 payload；旧版本和未知未来格式同样保留。
这不是恢复成功、续租、停止回执或新执行许可，不从过期事实推断模型／工具未发生。

被保留条目不计入 `recovered_count`，同 run 的普通兄弟条目仍可正常回收、领取，
回收失败沿原 SQL 事务回滚。公开恢复响应结构不变；0 仅表示本次没有条目被通用重排，
不能据此宣称正式 case 已恢复。日志 `controlled_case_expiry_requires_reconciliation`
携原 run／item／attempt 身份、`recovery_reason=controlled_case_original_attempt_preserved`、
`automatic_replay=false`，不记录 token 或输入。

保留原件不放宽现有双租约 fence：过期旧 owner 不能写、续租或结算；Session lease
失活后，原 task 的既有失租分类仍返回 `recovery_required`，不创建新执行 attempt。
已由历史通用回收产生的身份漂移不会自动修复，其后继不能继承原 task 执行权。
合法 schema5 Assessment 不因保留而得到结算许可；schema6 仍只按原完整证明 ACK。

本步不增加 task／checkpoint 格式、DDL、恢复后继、Memory 补偿或 main／Worker 装配，
不改变生产开关。正式失租后原件对账与仅结算资格仍是后续出口，不借普通
`message_recover` 的准入伪造 case 的用户消息／阶段。实际验证与剩余项见实施记录 §198。

### 正式 case 失租 Assessment 只读原件（v4 E／§12.1；内部端口）

`ControlledCaseSettlements.read_expired_assessment(delivery, capabilities=...)` 消费原
reference-only 交付，在原 Session→plan／RunItem／attempt→owner／task／task attempt
锁序内核对严格格式、制品、完整交付／冻结输入、原双执行身份和失租分类。
只接受已有 schema5 Assessment、同一原 task／attempt／owner 的
`recovery_required`／`execution_owner_expired`；未准备、仍执行、手工待对账、
已结算、未知格式或身份漂移不自动转换为该读取范围。

读取只使用无 token 的 `RuntimeCheckpointSource`，不重建 `RuntimeExecutionOwner`。
与 schema6 终态 ACK 共用原生终态／完整消息物化、模型账本、ToolJob／artifact、
事件完成、结果资产及留存审计、application commit、原 Assessment／证据／审计校验。
不复制评估器或 finalizer，不只凭原件 ID 或摘要存在便返回成功。
兼容只读制品无需开启新执行开关；旧 reader／未来版本和字段仍 defer，不降级重写。

返回值是原 `ControlledCaseAssessmentAsset`，scope 仍是
`controlled_case_assessment_preparation_only`，不是结算 receipt 或恢复资格。
不 claim／begin／续租／重评／写结果／改终态／补 Memory／创建后继，也不运行模型、
图、工具或 Session finalizer。派生 Memory 当前是否存在不在本端口证明范围内。
新读者也不能把原 asset 传回旧 owner 绕过 live fence；原 ACK 仍要求完整 schema6。

成功日志 `controlled_case_expired_assessment_read`；拒绝／取消记录
`controlled_case_expired_assessment_unsettled`、
`recovery_reason=expired_assessment_originals_unsettled`、`automatic_replay=false`。
取消等待者不证明后台只读线程已结束，不产生可重跑许可。
未增加持久格式、DDL、公开 REST 或生产装配；真实验证与剩余出口见实施记录 §199。

### 正式 case 失租派生 Memory 只读对账（v4 E／§12.1＋A3；内部端口）

`ControlledCaseSettlements.read_expired_memory(delivery, capabilities=...)` 与失租
Assessment 读者共用同一事务内的原交付、schema5、制品兼容、双执行身份、真正失租分类
及 native／result／application／Assessment 原件校验。只构造无 token 的
`RuntimeCheckpointSource`，不复用前一次读取结果作为本次准入，不伪造 message-stage。
未准备、仍执行、手工待对账、已 schema6 结算及不兼容原件不属于此端口范围。

原 message-stage 和正式 RunItem source 复用
`read_source_memory_reconciliation`：从原冻结 plan／execution 读取稳定 request ID、
真实 Memory 完整物理行摘要及该 effect 的原 `session.post_commit_effect_failed` 事件，
沿原算法返回 `completed`／`partial`／`unknown`／`drifted`。回执存在不等于行存在；
裸行、缺行、行变化或执行状态矛盾不冒充已完成；格式／身份不兼容则拒绝，不降级重写。
返回 DTO 的 scope 仍是 `derived_turn_memory_reconciliation_only`，不是持久恢复 proof。

必需观察与派生副本按业务职责区分，不能按是否存于 Memory 服务区分。
共享 `require_application_commit` 现在同时复用原 `require_observation_projections`，
核对列入应用 scope 的必需观察原行及分项回执；缺失／漂移拒绝应用 ACK、Assessment
只读及正式结算／终态 ACK。独立派生 Memory 当前行缺失仍不阻断原应用／结算 ACK，
本端口只把其状态如实报告为 drifted／unknown，不补写、不回滚正式结果。

不构造执行 owner、不 claim／重评／运行图／模型／工具／finalizer／补 embedding，
不补偿、不写结果或终态、不创建恢复后继。兼容只读制品可关闭全部新执行开关。
成功日志 `controlled_case_expired_memory_read` 携 effect、status／reason；
拒绝／取消记录 `controlled_case_expired_memory_unsettled` 和
`recovery_reason=expired_memory_originals_unsettled`，均有 `automatic_replay=false`。
公共物理读者对 unknown／drifted 继续记录 warning。取消等待者不证明后台只读线程停止。

未增加持久格式、DDL、公开 REST／前端契约、main／Worker 装配或生产路由。
实际验证与未完成出口见实施记录 §200；只读对账不等于 A3 补偿或正式仅结算恢复已完成。

#### Memory embedding 配置缺失与外部效果未知的区分（v4 A3／§10.1）

`MySQLModelConfigStore.get_for_application("embedding_retrieval")` 无候选时以
`ModelApplicationConfigMissing`（兼容 `KeyError`）明确表示配置不可用。
`EmbeddingRuntimeService` 只将此类型映射为 `EmbeddingConfigurationUnavailable`，
且发生在 provider client／认证／缓存／`embed()` 之前；存储解析中的其它
`KeyError` 保持原错误。Memory query 使用既有 PostgreSQL 检索降级，Memory 写入保留
原 unembedded 请求，backfill 保留原批次并抛出不可用；均记录 `unavailable`，不把
它描述为已发出的 provider 请求或 `unknown` 效果。

Provider 请求异常、响应形状错误和 Redis 副本写失败仍沿原规则标为 `unknown`，
不得自动重试。现有 formatter 白名单显式渲染固定 `application`、`fallback`、
`request_count` 标量；不输出请求正文、向量或凭据。此分类不配置模型、不授予外部
调用／补偿权限，也不构成完整 A3 operation journal；后者和缺 embedding 行的
稳定身份对账仍待实现。红绿与消费边界见实施记录 §260。

#### Memory embedding 操作回执与未知结果对账（v4 A3／H06／§10.1；stage v30）

§261 在既有不可变 `post_commit_memory_plan` 和 `post_commit_memory_execution` 上，
按 effect 与稳定 request identity 派生 embedding operation ID；只持久化请求摘要，
不重复保存输入正文。provider 调用前以原 owner／attempt 保存 `invoking`，
provider 响应随后以 `completed` 回执保存，向量和模型描述与 operation 绑定；
之后才写 Memory 行。响应已持久化而 Memory 行尚未落库时，恢复复用该向量；
Memory 行与其物理行回执仍在原 PostgreSQL 事务内提交。生命周期日志携带稳定
`operation_id`、attempt 和状态；formatter 只渲染白名单标量，不输出输入正文、向量或异常正文。

provider 异常或调用进程在响应回执前退出时保留 `unknown`，不因超时或缓存缺失重发；
接管的新 attempt 将旧 `invoking` 收敛为 `unknown`。同一有效 owner 的重复 `invoking`
请求拒绝继续执行。配置未提供时记为 `unavailable`，保留既有无向量 Memory fallback。
只读 reconciliation 核对 embedding operation 与 Memory 行证据；`unknown` 仍是对账结果，
不授予重试或补偿权。执行 v1 回执可按历史摘要读取，不会被猜测为 provider 从未调用。

应用提交从一开始即写 message-stage v30；Worker reader 上界同步为 30，v29 reader 在
claim 前拒绝，避免旧代码执行没有 operation receipt 的 embedding 路径。此子步未新增 DDL、
Task、scheduler、API、provider 配置或真实供应商调用，也未声称完整 A3 补偿、vector replica
修复或资源清理完成。红绿、未知效果对账和 stage 消费者回归见实施记录 §261。

#### Turn Memory unknown 行与通用 backfill 隔离（v4 A3／H06／§10.1；§262）

`FrameworkTurnMemoryPlan` v2 表明来源计划使用 provider 操作回执协议；v1 历史计划或
v1 execution 不具备该证明时一律保守记为 `unknown`，不调用 provider。计划版本属于
冻结契约，避免把 message-stage 格式号读取成 `ControlledCaseProjectionSource` 的字段；
受控 RunItem 来源继续用原 checkpoint 和原读取器，不伪造 message stage。

已写入 Memory 行的 Turn Memory 操作，在 PostgreSQL metadata 保存保留的 operation ID
与状态标记，供通用 backfill 从缺向量候选中排除；原 stage／controlled checkpoint
embedding receipt 才是 operation 事实来源，metadata 标记只表示该行暂不得盲补。
普通 Memory／Observation 写入没有 `framework_memory_execution` 时，PostgreSQL store
剥离调用方提供的两个保留字段，避免伪造标记把 legacy 行藏出 backfill。正式 Turn Memory
写入必须先由原 source、plan 与 durable embedding receipt 核对 operation ID、状态和响应。
`MemoryPoint.metadata` 对外隐藏内部标记。

backfill preview 分开返回缺向量总数、可处理数和 withheld 操作数；execute 只枚举无
operation marker 的 legacy 行。unknown Turn Memory 行保留在物理库供原只读 reconciliation，
不会被 backfill 触发 provider 重发。§262 当时未实现普通 legacy backfill 的请求／响应回执，
其后续实现见下面 §264；page Memory、Redis replica 修复、资源清理或 Runner 仍未因此
完成。真实红绿、controlled source 差异与当时剩余验收见实施记录 §262。

§263 补充历史计划的读取边界：唯一 `build_turn_memory_plan` 按已解析的 plan
`schema_version` 重算预期请求与摘要；新写入默认 v2，旧 v1 用原格式校验。
读取不改 plan、application proof 或原 stage 摘要，也不跳过内容比较。已有应用提交的
v1 历史 Turn 仍只允许原有 ACK／仅结算后继；v1 未知 embedding 继续不得重发。
实际兼容回归包含旧格式写入后的当前 reader、原 proof、请求漂移负例和失租后仅结算。
这不是新旧部署制品并存或完整 E4 验收。

#### 普通 Memory backfill 的持久操作回执（v4 A3／H06／§10.1；§264）

`MemoryRuntimeService.backfill_missing_embeddings` 在 provider 前，以 Memory ID 与原
`updated_at` 派生稳定 operation ID，并在同一源行锁事务中写入 invoking。输入摘要绑定
原 summary/content；provider I/O 在事务外。独立 maintenance ledger 为 Memory 表派生的
`emb_ops` 表，首次实际 prepare 按原 runtime initializer 模式建表并使用事务 advisory lock
串行化首次 DDL；只读 preview 不创建该表。这不是 Task、framework owner 或调度层。

完整有限向量及维度描述通过校验后，先持久化 completed response，再调用唯一原向量
UPDATE。源 revision／正文摘要再次校验；向量与 applied 时间／物理行摘要同事务提交。
响应已存而行事务失败或 ACK 丢失时，新 service 复用原响应；已应用回执只校验原物理行，
不覆写漂移。invoking／unknown／unavailable 行从普通候选中排除，preview 的 withheld
计数同时包含 Turn marker 与 maintenance ledger；并发调用只有一个新 invocation。

provider 异常、实际取消、响应数量或有限值不符保留 unknown；明确配置缺失保留
unavailable，均不自动重发。completed response 遇源漂移保留原件，不套到新 revision。
内部 `get_embedding_backfill_operation` 只读原回执，不授予补偿权；目前没有公共 API/UI、
供应商查询或授权重试入口。旧协议的历史未知调用没有这种行级回执，不能据新表缺行
推断旧请求从未发送。旧维护 CLI 不消费新 ledger，禁止将其与新回执写者混跑当作兼容
验收；生产切换、完整部署 migration／backup、双制品与 E4 仍须单独验证。

本步验证使用真实 PostgreSQL、独立 spawn producer 强杀及受控 embedding 替身；无真实
供应商调用。§264 保留首轮 Redis vector_distance=None 的既有消费者失败及后续未再现
结果，未将该异常宣称修复。page Memory、副本／资源／Runner 补偿和完整 A3 仍未完成。

§270 补充物理发送边界：`resolve_embedding_client` 使用的 OpenAI-compatible
embedding 客户端默认 `max_retries=0`，Google 明确 `HttpRetryOptions(attempts=1)`，
后者的次数包含首次发送。首次 408／409／429／5xx 或连接中断不会被 SDK 内第二次
请求掩盖为成功；仍沿原错误和 unknown 回执处理，不新增自动 retry／fallback。
现场 openai 3.14.0 原默认2确实发出3次；google-genai 2.23.0 的原 None 策略实测
只发1次，显式1固定同一行为，不能把“配置了空 retry options 时默认5次”冒称
原 Google 路径已发生重试。现有 Chat／framework 工厂和模型账本策略未改。
验证为官方 SDK＋本地 loopback HTTP、真实 PG 下普通／页面 Memory 重建及原响应应用；
模型配置与 Redis cache 为测试替身，不是供应商端幂等、全链路真实缓存或付费调用验收。

#### Memory Redis 副本的持久意图与精确目标确认（v4 A3／H06／§10.1–10.2；§296）

PostgreSQL Memory embedding 是权威行。每次首次发布或恢复读取该行后，先按行 ID、
source updated_at、向量／metadata 摘要及当前 Redis endpoint/index/key 冻结稳定副本操作，
在源行锁事务内保存 `intent_recorded`。随后只用原向量发布或检查目标；Redis `matches_replica`
核实完整 FLOAT32 向量、声明的检索 metadata 与精确 source revision 后，重新读取 PostgreSQL
行和目标身份，仍一致才将同一操作记为 `verified`。没有 DDL migration；首次真实副本意图
写入时按现有 Memory evidence advisory-lock initializer 创建该 Memory 表派生回执表。

Redis 写入后 ACK 丢失时，原意图保留；恢复先实读相同目标，已精确匹配则只提交确认，
不重发 upsert。相同 revision 但向量／metadata 不同视为损坏并按 PostgreSQL 原行修复。
并发期间原 PostgreSQL source 已被新 revision 取代时，旧目标保持未确认并记录 superseded；
旧 writer 不可覆盖 Redis 的较新 CAS revision，也不能将新目标错记成旧操作完成。
副本写入或确认失败仍向原 post-commit 调用方传播，记录结构化 unknown，不改正式结果、
不重跑图／模型／工具，不新增队列、scheduler 或自动 provider retry。

此回执只证明特定 Memory 行版本到特定 Redis target 的历史确认，不证明当前 Redis 可用、
在线索引已切换或正式测试结果完成。内部回执读取不是 operator reconciliation／补偿授权；
没有恢复 CLI／公共 API、旧未知操作回填或双制品部署验收。真实 PG／Redis 故障矩阵与
尚未覆盖出口以实施记录 §296 为准。

§297 补充事务后像校验：副本意图 INSERT、确认 UPDATE 或复用原件后，在同一源行锁事务
结束前重新解析实际 receipt 并与预期完整对象比较，再核权威 vector source 未变；
数据库触发器改变原件或源行时拒绝并整笔回滚。不能以 UPDATE rowcount 或内存候选值
替代已持久的目标确认；Redis 已发生的效果不随 PG 回滚撤销，原 intent 仍供后续核对。

#### Memory副本的只读运维对账（§298）

§296–297之后新增 `python -m src.cli.reconcile_memory_vector_replica --operation-id <原副本操作ID>`，
补齐上述历史回执的运维查询出口，补偿权限不变。命令仅构造PostgreSQL Memory store，
不初始化表、不加载模型／Redis client、不要求活跃owner。所有catalog、receipt和源行读取
在一个REPEATABLE READ READ ONLY快照内完成；没有Redis目标读取或写入。

报告scope固定为`memory_vector_replica_only`。`receipt_verified`表示原verified回执和当前
快照中的源行／目标内容摘要匹配；`historical_verified`单独保留原回执状态，即使源行漂移
也不将历史确认抹去。`source_matches`仅表示当前PG vector source匹配原receipt。
所有状态都明确`target_checked=false`、`target_status=not_checked`以及
`automatic_replay_allowed=false`，不能用于宣布Redis当前可用、索引已切换或正式测试完成。

intent未确认报告unknown；源版本、向量或metadata变化／源行或表缺失报告drifted；
缺回执报告not_recorded，不推断历史从未发送。自洽重算的target内容摘要仍须匹配原PG源行；
索引列与原JSON不符或原件格式损坏直接拒绝。CLI异常只输出固定失败事件和error_type，
不输出私有traceback、向量、源正文或Redis key。本段默认命令保持PG-only；显式目标查询
见§299，显式原operation补偿见§300，存量unknown及部署演练继续另行实施。
历史只读证据见实施记录§298。

#### 按原Memory副本身份只读检查当前Redis目标（§299）

原CLI显式加`--check-target`时才进入当前目标观察；默认无flag的历史报告结构／PG-only行为
保持§298。原PG对账分类器现在同时在同一只读快照中返回内部receipt／vector source，
历史报告与当前目标诊断共用该分类，不另写恢复规则。内部对象不直接序列化给CLI。

当前目标检查先验证PG原件与source匹配，再用实际配置解析出的Redis连接pool、index、key、
FLOAT32与metadata摘要比对原target。连接pool延迟构造只解析配置，不在身份核对前PING；
身份不符时不向该目标发请求。合法目标复用原`matches_replica`的FT.INFO／HGETALL只读链，
不调用create_index／upsert／activate，不依据receipt中的字符串连接任意端点。

外层报告scope为`memory_vector_replica_target_observation_only`，含原source报告、读取后的
新PG只读source_recheck与target_observed_at。两次PG源行／receipt完全相同且target身份
未变时，目标分别报告matching／not_matching；期间PG原件改变则unknown，target身份改变
则identity_mismatch。连接／超时错误报告unavailable，已存在但契约不符的索引报告incompatible；
普通程序异常与取消继续传播并留安全日志。任何状态均`automatic_replay_allowed=false`。

原intent即使实读匹配也不在此升级verified；历史verified与当前缺key／损坏目标分项保留。
本次观察跨两个PG快照和一次Redis读取，不是跨库原子快照，也不证明读取返回之后目标
持续存在、active index已切换或正式结果完成。显式运维补偿入口见§300；持久目标查询回执、
更多跨进程故障与部署验收继续另行实施；本段CLI只读输出不授予任何写权。

#### 显式补偿原Memory副本operation（§300）

`python -m src.cli.reconcile_memory_vector_replica --operation-id <原副本操作ID> --execute`
只补偿已持久的原source／Redis target，和`--check-target`互斥。无flag仍执行§298只读路径，
默认查询和§299观察不自动进入补偿。执行时重新读取原PG快照，源revision／vector／metadata
及target摘要均须匹配；当前实际配置的endpoint／index／key也须等于原target，不能依据
receipt连接其它端点，不能改用最新Memory源行创建不同operation。

正常发布、框架恢复及显式补偿共用`MemoryRuntimeService._publish_vector_replica`。
补偿把完整原receipt传入既有PG观察事务，在源行／receipt锁下比较；缺journal／缺receipt
不会初始化或补建，原件漂移直接拒绝。§301仅允许完整原件相同的intent→verified确认前进，
复用其它执行者的既有确认而不重写时间；已verified回执的时间改变、状态倒退和intent_at改变
仍拒绝。Redis读取后、写入前再经同一事务端口复核，
各异步效果边界复核target身份。只在目标不匹配时调用原create_index／upsert及revision CAS，
随后精确重读目标、源行并由原事务确认。较新Redis revision不被覆盖，契约不符的索引不重建。

返回`MemoryVectorReplicaRepairResult`，scope固定`memory_vector_replica_only`，列明原operation、
memory_id、源revision、`redis_write_attempted`及`receipt_status=verified`。尝试写入不等同
于CAS实际改写；成功须有最后的精确目标读取和PG原件确认。普通异常与取消保留异常及安全日志，
不转成功或自动重试。Redis已提交但ACK丢失时原intent保持可查，再执行先核对事实；
PG确认已提交后丢失ACK则保留原verified_at，不重写历史确认时间。

本入口没有provider／图／owner恢复、active index切换、Task后继或正式结果结算权；
没有跨库原子性，也未新增持久的逐次repair回执；显式持久query回执见§302。原历史verified不被解释为
每次补偿后的持久当前目标证明，CLI结果仅限本次执行窗口。更多服务重启／并发进程／
双制品与备份恢复、存量unknown、其它资源和完整A3继续保留。证据见实施记录§300。

§301补充并发确认边界：PG行锁内以原receipt定义的单向关系比较，同一operation的两个
补偿可复用第一个确认；不新增恢复分支、全局锁或调度器。其它source／target／原件校验
继续执行，接受前进不授予provider／图调用权。并发相同Redis upsert仍可能发生，依赖
原revision CAS保护较新值，本步不承诺Redis单次执行。只读目标观察仍比较完整两次快照，
读取期间出现intent→verified也报告unknown，不把本规则扩张成只读观察的稳定证明。

#### 持久记录原Memory目标查询（§302）

原CLI增加互斥选项`--record-target-query <稳定查询ID>`与`--read-target-query <查询ID>`。
无flag、--check-target、--execute行为保持原范围。记录查询是显式PG写操作，只有首次有效
请求才初始化当前Memory relation派生的vec_queries表；正常启动／默认查询不建该表。
读取历史只使用PG只读事务，缺表或缺ID返回query=null，不初始化、不构造Redis client。

新请求先冻结原operation、receipt／vector source／target摘要及初始安全PG观察，源行／原件
锁内复核后提交requested记录，再复用原`MemoryVectorReplicaDiagnostics._inspect`唯一
读取链；结果另事务写为recorded。请求快照中的Memory ID／revision／receipt状态等必须
匹配原件，不允许把摘要与其它展示快照拼接。begin／record均复核实际查询后像及同事务
权威原件，触发器改变query、源行或receipt时整笔回滚。不会写Redis或升级副本确认。

同一query ID只返回原历史，requested表示结果未知，不表示查询尚未发送；崩溃、取消或
程序异常后不以该ID重发。PG结果提交后ACK丢失可读取同一recorded原件。并发同ID只有
一个请求获得本次读取资格；新的人工查询需显式新ID，既有ID不得改绑其它operation。
普通程序异常／取消继续传播，连接不可用／索引不兼容沿原诊断分项记录，不转为匹配。

历史wrapper scope为memory_vector_replica_target_query_history_only，record scope为
memory_vector_replica_target_query_only，均automatic_replay_allowed=false。原Memory表、
副本journal或Redis目标丢失后仍可读过去的查询事实；这不证明当前目标存在，不提供原
向量／正文的恢复材料，也不授予repair、provider／图、任务结算或active index切换权。
result仅是两个PG快照与一次Redis读取的有界观察，不是跨库原子证明；持久repair逐次
回执见§303，存量unknown、服务重启／双制品／备份恢复及完整A3继续保留。证据见实施记录§302。

#### 持久记录原Memory副本repair尝试（§303）

CLI增加互斥选项`--record-repair <稳定repair ID>`与PG-only `--read-repair <repair ID>`。
它们分别记录一次显式repair尝试及读取其历史。现有无ID `--execute`与正常Memory发布／
恢复兼容原行为；可追溯运维补偿使用显式`--record-repair`。

显式repair先按原operation读取并校验历史；ID已存在时只回放同一PG repair记录，不读取
Redis、不按当前source／配置重建身份。新ID下先冻结原PG source observation、receipt／
source／target摘要并提交`requested`，随后调用唯一`MemoryRuntimeService._publish_vector_replica`。
结果落库为`completed`（包含原窄scope结果）或`unknown`（只含安全error_type），不持久化
异常文本、向量、正文、Redis key或凭证。`requested`表示是否发生外部效果未知；同ID绝不
自动重发，先对账后若要新一次人工尝试必须给新ID。

query／repair共用`PostgresMemoryVectorReplicaJournal`处理派生表惰性初始化、稳定journal ID、
唯一索引、请求后像、原记录锁定、单向terminal write及结果后像。各operation adapter另按
自身scope核source／receipt与提交前后权威原件，查询仍不授予写权，repair仍复用唯一publisher。
独立事务记录尝试不与Redis构成原子提交；若结果已提交而ACK丢失，同ID读回终态；若进程在
Redis效果或PG副本确认后、repair结果提交前退出，记录保持requested且同ID不再执行。效果后
source／receipt漂移而publisher拒绝确认时，unknown仍可持久记录；completed则必须再次核对
原件。未知效果不可仅因pending自动重派；需新ID的显式新尝试属于新的人工授权事实。

repair结果与历史scope分别为`memory_vector_replica_repair_attempt_only`和
`memory_vector_replica_repair_history_only`，所有状态`automatic_replay_allowed=false`。
结果仍不证明正式测试通过、owner结算、provider／图完成、active index切换或跨库原子性。
原Memory／副本表及Redis目标丢失后保留query／repair历史，不代表当前目标仍存在。
完整A3仍需存量unknown人工／目标对账、更多强杀／并发／备份恢复与Runner覆盖。证据见§303。

§307补齐完成证明绑定：repair completed结果中的operation／Memory ID／源revision必须等于
冻结请求；结果DTO中的verified字样不能替代PG原receipt的verified事实。begin与completed
记录均按既有source→receipt顺序锁定原行；completed提交前后比较完整权威原件，触发器
改写verified_at也拒绝并回滚。unknown继续只记录安全失败事实，不从缺证明推导完成。
共用journal终态写入只能提交原requested对象；终态幂等复用还须核完整request、初始时间、
版本和scope。把unknown／completed对象当pending重写终态或用改过时间的pending复用均拒绝。
既有query格式／CLI参数／schema版本保持相同，合法原requested重复提交仍复用原终态。

#### 用例 embedding job 的发送与对账边界（§271）

原 `PostgresEmbeddingJobStore` 继续负责唯一领取、阶段和租约，不新增调度层。
`begin` 在原行锁内返回包含 attempts 的不可变领取记录；progress／complete／fail
必须带该 expected_attempt。同一 worker ID 再次领取也不能消费旧代次的写权。
三个写入口也在原UPDATE内核对execution_protocol_version=1，协议改变后原callback
不能只凭旧attempt继续回写，不只在begin入口检查版本。
所有租约判定在取得行锁后使用现场时间；embedding／persisted／replicating 按唯一
前驱推进，同一领取不能第二次进入 embedding，也不能越过 persisted 宣称完成。

新领取写 execution_protocol_version=1。原 queued／attempts=0、已证的新协议
claimed 未发送位置和 retryable（仅 claimed 内失败）可首次执行／安全重领。
已进入 embedding／persisted／replicating 后失败或失租，保留 recovery_required、
原 recovery_phase、原版本／维度和错误类型，不盲重发。历史 failed／没有新协议证明的
claimed 也转待对账；未知协议／状态拒绝且不覆写。投递原 source／project／case／
version／hash 与持久 job 不符时，在 provider 前拒绝。

handler 对已持久 recovery_required 的再投递只记录并返回，Redis 只 ACK 原传输；
领域 job 不变为 completed，completed_at 保持空，不创建循环重派。首次错误和取消
仍向调用方传播；记录失败／失权有独立安全日志，不吞异常或输出私有异常正文。
Alembic 20261112_0005 只增加 recovery_phase／execution_protocol_version 两个可空
字段，不回填历史许可，不重写原行，缺 job 表时不建业务表，禁止破坏性降级。
旧 worker 不理解此停机状态，禁止混跑；滚动升级／双制品与生产迁移仍须独立验收。

此步修复 job 盲重领与 job 自身状态写权；尚无用例 provider 完整请求／响应回执及原
向量应用证明。persisted／replicating 中断保持待对账，不能据 job 的版本／维度自动
收养现存向量。向量 SQL 与 Redis 自身提交边界、已知响应补偿、供应商 unknown 查询
仍待后续；本地 HTTP／SDK＋真实 job PG／Redis 队列证据不等于实际用例向量写入或
供应商端到端验收。

#### 用例 embedding provider 的原请求／响应回执（§272）

生产 `EmbeddingTaskHandler` 向原 `index_active_version` 传入同一 job 的领取能力，
不增加Worker或调度器。原模型配置选择抽为 `EmbeddingRuntimeService.resolve_configuration`，
仅选一次、复制并传入原embed_texts；请求明确保存use_cache=True，保留既有缓存复用。
回执记录embedding解析意图与结果，不能据invoking／completed推断本次实际发送了HTTP，
缓存命中也可产生本job的合法完整结果。原独立组件入口仍可无job运行，当前生产代码
仅handler调用该索引方法。

在provider前，同一job行锁下核原source／attempt／worker／协议／现场租约，一次事务
写入provider_operation及embedding阶段。原source含task、case/version、project和内容
hash；请求含原脱敏embedding文本、environment／mode、模型身份／transport／base URL、
auth类型和headers摘要；不保存API key／token／header值。向量／原输入在repr及日志中
隐藏。实际发送使用这份已选配置；内容仍由原_embedding_text唯一生成，不另造文本。

响应必须是一条有限、非零且维度一致的完整向量，模型身份须与原请求相符；先持久化
completed观察，再将已验证响应重建为原EmbeddingBatchResult交给唯一向量写者。
异常／实际取消保留unknown／unavailable且原异常抛出。结果记录只接受原invoking的
同一source／request digest／nonce，完全相同结果可重复保存，冲突／坏格式拒绝。
迟到原响应只修改provider_operation，不续租或改job状态／attempts／业务结果。

发送准备的ACK未知保留原invoking，不推断未发送；响应持久化或ACK失败不继续向量
写入，不把SQL错误改写成新的provider结果。新服务读到原回执也不获得重发／补偿权。
Alembic 20261112_0006只增加provider_operation可空JSONB，不合成旧记录，缺表不创建
业务表，重复迁移保留原件并拒绝破坏性降级。旧worker不认识新回执，禁止混跑；生产
部署／双制品E4尚未验收。

本步是provider事实保存，并非向量应用证明：目前case向量UPSERT和job仍非同事务，
尚无applied行摘要、失租向量提交fencing或completed响应的授权应用出口，不能据
回执completed声称向量／Redis／正式测试已完成。下一步复用原UPSERT补同事务应用
proof，再复用原副本修复链，不重跑provider；历史unknown仍先查询或人工对账。

#### 用例向量的同事务应用证明（§273）

§273补足上一段的正常应用事务。原index_active_version将同一领取能力传给原
PostgresTestCaseEmbeddingStore.upsert；独立组件调用保留原签名的可选参数。
case_embedding_text／environment只从原service提取为共享函数，正常发送与锁内
来源验证使用同一投影，不改变字段、截断、私有值过滤或文本字节。

事务按case→version→job取锁。锁内核case/version索引与record一致、原source身份／
active版本、完整请求文本／environment／mode、原completed响应及当前attempt／
worker／执行协议／现场租约。调用方写请求须完整匹配原响应构造的VectorWrite。
然后执行原唯一UPSERT；核实际存储的所有输入标量及PostgreSQL向量cast后的值，
才计算完整to_jsonb行摘要。同一事务最后写原job的vector_application，并再次在
UPDATE中核现场租约；此时失租，向量与证明全部回滚，不仅拒绝后续progress。

证明独立于provider_operation，绑定其完整原件摘要、operation_id、目标向量表、
物理行摘要与applied时间；不改原响应或job阶段／租约。已有证明的重复应用只核
原行，漂移／缺行不覆写。普通get只读原证明，不能据它断言当前物理行始终未变；
当前写者的重入会重新核行。原ANN预备仍沿原短事务，不将其视为数据应用证明。

Alembic20261112_0007只增加可空vector_application，不回填旧行／合成证明，原
provider JSON格式不变。旧worker不认识这项proof，禁止混跑；生产升级／双制品
尚未验收。此步没有增加known-response维护执行入口或改变recovery_required的
自动领取权限，completed原响应的授权应用和副本补偿仍待后续。Redis发生在PG
提交之后；本地HTTP＋真实PG／Redis测试只证明该组件链，不是实际供应商或完整
正式用例启用／领域测试质量验收。

#### 用例 embedding 的单快照只读对账（§274）

工作目录Agent_Server，`python -m src.cli.reconcile_case_embedding --task-id <原job-id>`
只构造原向量store并调用reconcile_application；不initialize、prepare、领取／续租、
执行模型配置查询或访问Redis。首SQL为REPEATABLE READ READ ONLY，在同一快照
读取job／provider／application原件、case/version源和物理向量。

报告区分not_recorded／unknown／unavailable／response_saved／applied／unproven／
drifted／superseded，另给source_status、response／application存在性和物理行是否
实际核验。缺job／回执不证明未发送，provider completed不等于向量已应用；有向量
无本job的证明仍是unproven。来源已变／合法版本停用和原应用行是否仍吻合分开呈现，
不据当前active状态改写历史事实。未有响应时不能确定目标向量键，row_present为null。

来源身份、投影文本／environment／mode、原JSON／索引、proof与完整行摘要及落库值
比较均复用写者规则；§274将首次提交的postimage核验也用于写者重入和只读观察，
重算行摘要不能把另一个向量或标量升格为原响应。坏原件明确拒绝，CLI只报操作和
error_type，不输出私有输入／向量／URL／nonce或Traceback。

automatic_replay_allowed始终false；过期owner可读报告，但原写权仍受原事务约束。
旧job表没有provider/application列时只观察缺记录，不建列或合成证据。此步没有
增加授权apply／provider查询／重发接口；真实PG单快照、独立CLI、原写者与本地
HTTP测试不代表实际供应商或全部生产部署验收。

#### 已保存 case embedding 响应的受限补偿（§275）

`python -m src.cli.apply_case_embedding_receipt --task-id <原job-id>` 默认仅调用原单快照
对账；`--execute` 读取原completed响应，再交原upsert及同一应用验证／证明事务。
不initialize、调用provider／模型配置／Redis，不生成任务或增加attempt，不重置job
终态。结果返回updated与新的只读observation；applied仅指PG向量，不代表Redis或
正式领域测试完成。

SavedCaseEmbeddingApplication只携带原job与原件，无embed或派发能力。事务仍按
case→version→job取锁，正常owner权与维护权在同一授权入口分别核验。维护须确认
原执行协议／source／attempt／worker／status／recovery_phase未变、租约已失效或
为空、原completed响应与预读原件完全相同，且provider invocation代次与job一致。
只允许中断的embedding／persisted／replicating或这些阶段的recovery_required；
completed job只可验证已有proof，不能补造缺失证明。当前仍有写权的owner拒绝维护。

正常执行和维护共用原UPSERT、source／postimage校验与vector_application。维护
无proof而已有物理行时拒绝收养或覆盖；有proof只校完整行和原响应，漂移／缺行
仍拒绝。最终proof UPDATE还原子核原attempt／worker／协议、完整provider原件与
对应权限谓词；任一不符，向量及proof整笔回滚。维护只新增vector_application，
原job状态、attempts、租约、时间、provider原件和正式用例／版本均不修改。

事务异常、ACK丢失、实际等待者取消均保留application_unconfirmed安全日志并抛出；
to_thread取消不证明SQL已回滚，须用原只读对账查原件。补偿成功／已应用重入日志
记录原task、operation、job状态与实际写入数，不输出原文／向量／nonce或私有异常。
此步不修Redis、不开放unknown重发，也不宣称旧worker混跑、生产迁移或供应商验收。

§265 增加独立只读维护命令，工作目录 `Agent_Server`：

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.reconcile_memory_embeddings --operation-id <原operation-id>
```

命令不调用 initializer／模型配置／provider，只在单一 PostgreSQL `REPEATABLE READ
READ ONLY` snapshot 读取该回执与对应物理行。输出明确区分 not_recorded、unknown、
unavailable、response_saved、applied、drifted，并携带观测时间／snapshot、源 Memory ID／
revision；不输出正文、向量、响应原件或 invocation nonce。无 ledger／无 operation 只表示
not_recorded，不能当作从未发送；applied 必须核原物理摘要，响应存在不代替行已应用。
源缺失／变化、无 applied 回执的已嵌入行和应用后漂移均只报告 drifted；无效原件拒绝，
不修改或补写。所有结果的 automatic_replay_allowed 固定 false；此只读观察不能授权
重试、补偿或覆盖，仍不是供应商侧查询、公开 API/UI 或旧CLI混跑／E4验收。

§266 仅补 Redis 距离缺失诊断：`redis_vector_search_distance_unavailable` 经统一formatter
输出索引operation ID、reply类型、结果数、缺失／null距离数与warning数量；不记录key、
字段值、向量、查询或warning正文。search返回及验证失败行为保持不变，不补默认距离、
不忽略结果或自动重试。§264 原None失败未保存wire，RESP2／3各150次有界删除重建未
再现；四个受控形状测试只证明诊断和隐私，不是该历史wire的根因证明，原失败仍待查。

§267 提供精确 operation ID 的已保存响应补偿，仍从 `Agent_Server` 运行：

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.apply_memory_embedding_receipt --operation-id <原operation-id>
# 明确执行同一已保存响应的应用：在上条命令追加 --execute
```

默认只调用原单快照对账；`--execute` 读取原receipt，再交原 `apply_embedding_backfill`。
只有原行锁事务中的 `require_apply` 可核准：原completed响应精确相等、源revision／摘要
未变且无向量，或已应用的物理行摘要仍一致。向量构造放在此校验之后，invoking／unknown／
unavailable 不访问空response，也不能绕过权威校验。无记录／源漂移／源缺失／原件冲突
拒绝且不初始化ledger。应用仍由原唯一向量UPDATE与applied proof同事务完成；重复／并发
执行只允许一次实际更新，SQL提交后ACK未知也只核原回执。命令无需provider或MySQL模型
配置、不写Redis／新Task／framework stage或正式结果、不调用initializer。它是明确执行
已知响应的维护工具，不提供unknown重试／供应商查询，也不代替部署权限、双制品E4或
完整A3验收。提交前／后两窗口强杀与独立CLI恢复的实际证据见§267。

#### 页面 Memory 的冻结来源与 embedding 回执（v4 A3／H06／§10.1；§268）

`write_page_memory` 内部契约增加必需 `source_call_id`、页面 `source_ordinal` 及可选原
`tool_job_id/source_tool_key`，返回安全的 `PageMemoryWriteResult`。唯一 UI 探索消费方按
原服务端 ToolExecutionContext 的调用身份和页面序号传递，不能以 URL 或随机浏览器会话
名代替同一调用。现有 `ui-page-explorer` 与 `ui-automation-runner` 都可保留各自原工具
身份；如有原 ToolJob，则复用 lock_tool_authority 并核原 Session／Turn／call／tool／running
执行。当前 framework owner 还须匹配源 binding 且有效，不因来源表存在获得执行权限。

按 Session／Turn／call／ordinal 派生固定 Memory ID；`PageMemoryIntent` 保存完整原请求和
版本摘要。由原 `_write_sync` 的 INSERT 与 Memory 表派生 `page_ops` source receipt 同事务
完成，首次 DDL 共用短事务 advisory lock，保留已有 embedding ledger 的原锁键。遇到同一
来源的新正文／元数据、裸行、缺失或漂移原件一律拒绝，不覆盖／重建，不制造第二次来源。
此 source receipt 仅证明初始派生行，后续向量应用仍消费原 embedding operation proof。

页面先持久化未嵌入源行，再与普通 backfill 共用唯一 `_embed_memory_points` 和原 invoking／
response／apply 链路。unknown／invoking／unavailable 不重发；已保存响应复用；已应用后
校原物理hash。当前 owner 失效仍可保留完整 provider 响应观察，但原向量应用事务拒绝该
owner；独立维护方可沿§267原校验应用已知响应，不复活工具／图。没有新增调度层或升级。

UI结果保留原 `memory_write_ids`（只计已提交源行），新增逐页 `memory_projections`，明确
completed／response_saved／unknown／unavailable 及 source_ordinal／embedding operation。
普通异常返回逐页failed／row_committed=null和安全error_type，并留日志，不再静默continue；
取消继续向上传播。探索成功仍只表示结构采集，不是测试通过或全部Memory派生已完成。
Tool descriptor已同步新字段，UI模式的原exploration_result继续保留完整工具输出。

这是同制品内的新来源协议与维护消费。旧页面写者不认识page_ops，旧维护CLI仍可能绕过
新ledger；新旧制品混跑、迁移／备份／权限分离和E4尚未验收，生产开关仍关闭。现有独立
维护命令仅处理已知embedding响应；页面源的专用只读管理见§269，外部unknown查询和其它
派生／清理出口仍待后续。真实PG／进程强杀、受控provider与浏览器证据分开见实施记录§268。

§268 收敛补充：`require_row` 是页面重入、普通backfill准备与显式向量应用共用的源校验。
它在原Memory行锁下只读冻结来源；不反向锁source，避免破坏原source→Memory锁序。
已应用时除核embedding物理proof，还仅逆转原UPDATE允许的向量／metadata／updated_at，
核回原source行hash，禁止用新向量proof收养原字段漂移。普通Memory没有已登记page来源
时沿原协议处理，不把所有legacy行猜成页面来源。invoking登记和向量应用两个事务均复用
同一当前framework owner检查，源行已提交也不能允许过期owner新增provider请求。

§269 页面只读管理命令（工作目录 `Agent_Server`）：

```powershell
& 'E:/MiniConda3/envs/Agent/python.exe' -m src.cli.reconcile_page_memory --memory-id <原Memory-id>
```

原PG store的 `reconcile_page_memory` 在一个REPEATABLE READ READ ONLY快照读取page_ops、
Memory行与embedding ledger，复用同一require_row，不调用prepare、initializer、owner领取、
模型配置或provider。返回各store是否存在、来源调用／序号／工具标识、embedding原状态与
安全观察结果。not_recorded不表示未调用；source_verified仅证明初始源行，不证明provider
未发送。source-only／unknown／unavailable／response_saved／completed／drifted分别可见，
已应用proof不能掩盖冻结源漂移；缺store不创建，坏schema／digest／索引原件拒绝，不修写。
查询无需原owner活跃，观察结果的automatic_replay_allowed恒false，不能用于重试或领取。
输出不含title／URL／selectors／正文／向量／nonce；CLI错误仅输出类型，无私有校验输入。
真实PG完整原件不变、单快照并发、失效owner与独立CLI证据见实施记录§269。这不是provider
侧对账、公共管理API/UI、补偿授权或E4部署验收。

### 正式 case 失租后的仅结算后继准入（v4 E／§12.1；内部显式端口）

`ControlledCaseSettlements.ensure_recovery(delivery, capabilities=...)` 复用 §199–200
的失租 Assessment 原件读者和原 Session／RunItem／attempt／owner／task 锁序。
只有原 `case_execute` 已进入 `recovery_required/execution_owner_expired`、
schema5 原 Assessment、应用提交及必需观察等完整原件仍可核验时，才可准入。
首次写入还核对 Session 无活动租约、非 running／waiting_approval／cancelled，
Run 未 completed／cancelled、原 RunItem／attempt 仍 running 且无 result_id。
不借用 `message_recover`，不伪造用户消息或阶段，不重建执行 owner。

同一原 task／attempt 派生稳定的 `case_settle` 后继，沿已有 AgentTask／v2 outbox
和 `test_run.case_settlement_admitted` 审计同事务写入。其 schema1
`controlled_case_settlement_admission_only` 原件仅保存身份与摘要，绑定原输入、
应用提交、Assessment、原 task／attempt／owner 和 RunItem／attempt 物理事实。
原生产者终态、owner、RunItem 与 checkpoint 不修改；Session 只更新既有事件头。
Redis 只携谱系引用，不复制 Prompt／业务输入／原租约 token。

`controlled_case_settlement_admission_available` 默认 false；
`controlled_case_settlement_max_version` 的格式读者默认支持 1，但**可读不等于可写或可领**。
关闭写者后可核对已存在的同一回执；不兼容格式 TaskDeferred，原件／outbox／审计漂移
则拒绝且不补造。普通 `claim` 明确拒绝 case_settle，Dispatcher 能力检查在领取前 defer。
准入只创建 queued 后继，无 attempt／worker／执行 owner；专用领取与结算见下一节。
准入本身未新增 DDL、公开受理 API 或生产路由，受限 Dispatcher 接线见下节。旧读者不能因 wire 主版本仍为 2
就视为兼容新增 operation／引用字段；须 reader-first 或隔离消费者后才可开放写者。

成功日志 `controlled_case_settlement_admitted/reused`；拒绝日志
`controlled_case_settlement_admission_rejected` 保留错误类型／兼容性原因。
等待者取消记录 `controlled_case_settlement_admission_unknown`，
`recovery_reason=admission_receipt_unknown`，不宣称后台事务已回滚，必须复核原回执。
全部日志带 `automatic_replay=false`。实际红绿、并发／回滚和独立强杀范围见实施记录 §201。

### 正式 case 失租后的专用领取、原子结算与持久 ACK（内部显式端口）

`ControlledCaseSettlementRecovery.claim(delivery, worker_id=..., capabilities=...)`、
`renew(lease, lease_seconds=..., capabilities=...)`、`complete(lease, capabilities=...)`
使用独立的 `ControlledCaseSettlementLease`。它只有后继 Task／Attempt／Session 租约，
不是 `RuntimeExecutionOwner`，不能启动图或调用原通用 begin／finish；token 不序列化。
不接管、重置或覆盖原生产者的 task／attempt／runtime owner，也不重领原 RunItem。
复用原 Task 领取／终态事务核和 RunStore 的唯一完成核，不另建调度器或 finalizer。

领取、续租、结算每次都重新核对原交付、冻结 schema5、完整原件、准入、outbox、审计和
原物理身份；所有可能阻塞的锁／读取之后，用 PostgreSQL `clock_timestamp()` 核最终租约。
并发只产生一个有效租约；失租后仅结束旧后继 Attempt，再新建后继 Attempt，旧 token 不可结算。
后继 Task 不先改成终态再重置；已完成后继不可重领。取消和漂移拒绝，不自动重跑。

唯一事务根据原 application commit 恢复 Session completed／control（保留 scope 外键），
按原 Assessment 写 Result、RunItem／RunItem Attempt 与 totals，完成后继 Task／Attempt、
清该 Session 租约，再在后继既有 `result_payload.case_recovery_settlement_receipt` 写入
schema1 `controlled_case_recovery_settlement_only` 回执及 `test_run.case_recovery_settled`
审计。以上一同提交或回滚；原 schema5 checkpoint 内容不改写，不引入 schema7。
原失败／blocked Assessment 不升级为 passed；Task completed 只表示结算执行已完成。

`acknowledge(delivery, capabilities=...)`、原 `case_execute` 交付的
`ControlledCaseSettlements.acknowledge_delivery`、已有后继的 `ensure` 均只核对已持久化
回执与原件，不领取、不修补、不重新写结果／事件。相同租约重复 complete 也只 ACK，
旧 Attempt 租约不能冒充新 Attempt。ACK 不构造执行 owner、不运行图／模型／工具／
Assessment／Session finalizer；后续合法 Session 活动不被旧回执覆盖。

`controlled_case_settlement_available` 默认 false，领取／续租／结算需显式能力；
`controlled_case_recovery_receipt_max_version` 默认支持 1，只读 ACK 不需要打开写者。
不兼容回执字段／版本／scope defer；缺失或漂移拒绝且不补造。新字段与操作仍须
reader-first 或隔离消费者。普通图执行能力继续拒绝 case_settle；专用 Dispatcher 端口
及 main 受限装配见下节，不等于生产路由、REST 开放或领域 Runner／E3／E4 验收。

成功日志 `controlled_case_recovery_settlement_claim/renew/complete/ack`；拒绝日志
`controlled_case_recovery_settlement_rejected` 带 operation／task、错误类型及兼容原因。
等待者取消记录 `controlled_case_recovery_settlement_unknown`、
`recovery_reason=settlement_transaction_receipt_unknown`；这不证明后台事务已停止或回滚，
必须查询原回执。日志均带 `automatic_replay=false`。验证范围见实施记录 §202。

### 仅结算 Dispatcher／Worker 的受限接线

main 显式注入 `ControlledCaseSettlementRecovery(agent_task_store)`，不打开
`controlled_case_settlement_available`，不新增 CLI 启用参数。没有端口／能力或读者不兼容
时保持 TaskDeferred。只有显式授予专用 writer 的隔离验收才可领取；默认生产写者仍关闭。

`case_settle` 在 durable command／binding 核对后进入专用端口，不经过普通图
capability／claim／begin／finish，不构造 RuntimeExecutionOwner，不运行 Runtime／
模型／工具／Session finalizer。已 completed 的交付只读核对持久回执，不领取或申请资源，
关闭 writer 仍可 ACK 兼容回执。原 Task／Attempt／RuntimeOwner 的完整物理身份保留。

领取后复用原 agent 资源配额、`_monitor` 及清理逻辑。监控同时续 Redis 资源与 scoped
Session 租约，不调用 Runtime.request_interrupt。资源不足通过新内部
`defer(lease, reason=..., capabilities=...)` 原子结束本次 Attempt 为 waiting_resource、
清本次 Session 租约；资源可用后新建 Attempt，不重置原终态或复用已结束 Attempt。
续租／取消／来源漂移／提交回复丢失均不通过通用 finish/fail 改写原件。

真实 `tasks.interrupt` 根据 Task 的权限范围区分停止结算与撤销图 owner：仅结算取消只写
后继 Task／Attempt、Session 控制和审计，记录 owner_revoked=false，并保留原图 owner。
scope／task 身份保存在 Session control，重复取消只读核验；is_resumable=false，不从
共享 binding 反向获得图恢复资格。该历史 scope 不参与图 owner 的历史绑定查找；后来
新排队 Turn 的取消解析自己的 binding，不撤销原生产者。取消后不重领、不自动结算或 ACK 缺失回执。

原控制器先解析当前 Turn／control 绑定（包括重复停止的幂等读取），仅在原绑定
解析无来源时发现历史未结算工作，避免重新写入后来仅排队便已取消的 Turn 控制。
后继尚未准入且原正式 `case_execute/case_approval` 已明确失租时，原控制器在无
pending／active Task、无 pending Turn 且 Session 无活租约的窗口解析未结算来源。
仅同 Session／project、`execution_owner_expired`、物理 Task／Attempt／worker／token
与仍为 recovery_required 的 owner 一致、RunItem 仍 running 且无 result、没有更晚
不同 Turn 已执行的来源可进入同一个 scoped stop。此时只写 Session 控制与原审计，
不改原 Task／Attempt／owner，不创建后继，也不声明外部效果或业务 Run 已取消完成。

停止的持久权限来源是原停止事务原子写入的 `runtime.interrupt_requested` 事件，
按 Session／binding／Turn／`controlled_case_recovery_settlement_only` 及 JSON 布尔
`owner_revoked=false/automatic_resume=false` 精确读取。Session 最新 control 只用于
展示与重复控制，后续 Turn 覆盖它不能撤销早先的绑定级停止。新准入与 pending
结算复用同一个读取规则；已完成回执的 ACK 仍核验原件，不因晚停止重写正式结果。

同一 scope 的 `last_interrupt_task_id` 现也可引用准入前的失租 producer；准入后仍
引用停止的 case_settle。当前控制读者同步支持两者，旧严格控制器不支持新增引用
种类，混合旧控制器部署／E4 尚未验收。默认生产写者仍关闭。实际 ASGI 实库与
独立正式 API／CLI 的红绿、未完成条目和 PEL 残留边界见实施记录 §259。

Worker 仍在 handler 成功确认持久结果后才执行 `ack_owned`。提交回复丢失、ACK 返回0或
Redis 传输失败不撤销已提交结果，后续兼容 reader 只读 ACK。取消 asyncio 等待者不代表
to_thread 内 SQL 已停止；日志 `agent_case_settlement_receipt_unknown` 保留不确定性，
不声称回滚或自动重放。资源清理失败沿原 `agent_task_slot_release_pending` 留待清理。

实现与实际红绿／独立进程窗口见实施记录 §203。main 目前只有静态装配审计及受影响
lifespan 回归，不把它称为完整生产启动或发布验收。通用 Worker 总截止／交付所有权变化
与 SQL 在途的联合窗口仍须后续闭合；本步不改变通用重试／转移策略，也不据此开放 writer。

### 通用 Worker 总截止与仅结算交付的不确定性

后续 §204 将通用 Worker 自己的等待截止与 handler 报告的失败分开：
`redis_task_execution_deadline_unconfirmed` 带原 task／delivery／worker／stream、等待时长和
`recovery_reason=execution_deadline_receipt_unknown`。复用 TaskDeferred 保留原 PEL，
不 ACK／transfer／耗尽后死信；收拢 asyncio 任务不等于停止 to_thread SQL 或远程效果。
指标记 deferred，不记 handler error。handler 自己抛出的 TimeoutError 等异常仍沿原失败策略，
此处没有将全部领域超时改成可恢复成功，也没有禁止正常 reclaim 原 pending。

仅结算在后续投递时依然必须核对持久身份、原件与 scoped 租约；未提交的过期 Attempt
只能新建后继 Attempt，旧 token 被 fence；已提交的结果由兼容 reader 核对并 ACK，
writer 关闭时不领取、不申请资源、不改写 Result／审计或原生产者。
联合故障的实际范围和保留失败见实施记录 §204；生产 writer 继续关闭。

### 正式 case_execute 的显式 Worker 组合（§205，writer 仍关闭）

main 将 `ControlledCaseGraphAdapter`／`ControlledCaseExecutor`／`ControlledCaseRuntime`
接入原 Dispatcher；复用原 model resolver、checkpoint provider、根模型账本、RuntimeService、
SessionService、Assessment 和原子结算，不新建队列／调度器或打开生产开关。
`controlled_case_available` 默认仍为 false，生产正式用例入口的受理／选路不由此开放。

原 v2 durable identity／binding 核对后，case_execute 不经过通用 claim／begin／finish。
首次执行必须在领取前具备完整 schema-4 输入、executor／saver／模型政策、唯一 finalizer／
Assessment／结算端口与所需工具治理；不兼容或缺装配保持 pending，不分配资源。
专用 claim 原子核原 RunItem 执行归属，再复用 agent 配额与原监控，同时续资源和捕获的
Session／RuntimeOwner／原 RunItem 双归属，不调用 legacy Runtime interrupt。
Executor 仍独占 running 意图、一次性原生图与事件 sink；只由原结算回执证明可 ACK。

资源不足仍沿原 defer 结束本次 AgentTask Attempt、清 Session 租约；资源恢复后创建新
AgentTask Attempt，不重置或新建原正式执行 Attempt。失租、取消、图／投影／结算异常或
提交回执丢失不调用通用 finish/fail，不 transfer 或自动重跑。取消等待者不证明 SQL 已停止。
原 `_monitor` 回调统一为内部 `renew_owner`；仅结算保留原 settlement 日志，新执行使用
`agent_case_execution_renew_failed`。日志 `agent_case_execution_receipt_unknown`／
`agent_case_execution_deferred` 保留不确定性与 automatic_replay=false。

终态交付必须通过原 `ControlledCaseSettlements.acknowledge_delivery` 验证原件／回执，
关闭 writer 或缺少当前 executor 仍可只读确认；不重建 owner、不领取、不申请资源。
没有完整回执的终态不裸 ACK。原生审批等待尚未投影为正式业务审批，保持 running／pending，
记录 `framework_case_approval_projection_unavailable`；不宣称完成、不恢复工具或自动续跑。
完整正式业务审批与异常恢复仍是后续出口，不能据此开放生产 writer。

`tests/test_controlled_case_dispatch.py` 验证真实隔离 PG／Redis、原 Worker 和四种固定官方 SDK
对本机 HTTP 的图／工具／结果链路；工具 handler 与上游配置／检索为受控夹具。
main 的组合校验是静态 AST 审计，不能替代真实完整启动、供应商／领域 Runner、独立正式执行
Worker 强杀或 E3／E4 部署验收。最终回归、失败与边界见实施记录 §205。

### 同批原生审批的共享事务投影（§206，非正式停车回执）

绑定 Runtime 先按原治理准备全部候选，再调用 `FrameworkApprovalProjection.project_many`，
在同一个 PostgreSQL 事务保存该批 ToolJob／approval／native link／approval.created；
任一项失败全部回滚。原单条 `project` 委托同一内核，重投保留已有决定和 ToolJob，
不重置终态。空批次是经过 owner 校验的无写入操作，重复业务身份明确拒绝。

`project_many_in_transaction(cur, owner, proposals)` 供调用方组合原事务；不打开连接或提交，
调用方负责事务配置、错误回滚及业务等待／回执。两端口共用原身份与 native checkpoint
校验，在批次开始和全部潜在等待写入之后重验捕获的 owner；正式执行必须保留原 RunItem
第二租约，不能用 JSON 序列化后缺租约的 owner 绕过。线程前冻结候选，取消只表示
`approval_batch_write_receipt_unknown`，SQL 仍可能提交；不自动重跑、交付决定或继续图。
`framework_approval_projected` 只由自持事务端口提交后记录，caller-owned 端口仅记录
`framework_approval_projection_staged`／transaction_committed=false，不是持久完成证明。

本步尚未将正式 `case_execute` 的 native wait 接为业务停车：§205 的自动执行分支仍保持
running／pending 和 `framework_case_approval_projection_unavailable`。专门测试显式调用
共享投影端口，证明正式原件／双租约适用，不代表 Worker 已提交 waiting_approval、暂停预算、
获得 ACK 或后继恢复资格。完整停车事务、决定准入／交付、继续和故障矩阵仍待后续实现。
公共 HTTP／DTO、数据库 schema、依赖、生产开关不变。

### 正式原生审批的完整批次原件与专用范围（§207，仍非业务停车）

正式 `case_execute` 的非空投影批次现在必须在原双租约锁下读取持久 Task 的唯一冻结输入，
对账原 admission／计划／RunItem／执行 Attempt，再通过同一 PostgreSQL 连接上的官方
`get_tuple`／`get_state(subgraphs=True)` 读取最新原生批次。候选顺序可不同，但必须逐字段
覆盖全部当前待审批身份；遗漏、重复、参数／路径／位置漂移、未结 native error、只有
resume 而没有原生工具结果，以及试图拿历史等待冒充最新状态，均不能发布正式审批。
空投影仍是 §206 的 fenced noop，**不是**“没有其他待审批”的证明。

`require_pending_tool_interrupts_original` 只授予 `native_pending_identities_only` 的读取语义。
它复用原共享身份解析核和 `BoundPostgresReader` 的物理 namespace 映射；显式 journal
回调仅在原连接读取 pending writes，不伪造 owner，不放开 source-only saver 的审批／
写入入口，不执行图／模型／工具、不部署 checkpoint 表，也不提交调用方事务。
独立的 source-only 读取即使在过期后成功，也不能获得双归属写权、恢复或 ACK。

审批 `source=test_run_agent_execution`、project/run/item/attempt 范围由锁定的正式原件生成；
其中 attempt 指正式执行 Attempt，不是 AgentTask Attempt。候选和已有 ToolJob 的同组
范围也须匹配。已有审批缺少专用标记或范围漂移时不自动补写／覆盖人工决定，保留原件，
要求显式对账。普通 v2 决定受理还会核对相同 binding 下的持久 `case_execute` 原任务，
不依靠可变 metadata 标记决定路由；旧的未标记正式审批同样被拒绝，不能创建普通决定、
receipt、续跑任务或 outbox。已存在的错误续跑不在本步删除、改写或重新投递。

现有 Session 决定入口／普通审批进度视图仍按既有专用 source 分流；旧正式 RunItem
决定入口要求原 legacy checkpoint，不因新增标记就获得新框架继续权限。本步不接通
Session／RunItem／AgentTask 原子 waiting 状态、预算等待边界、持久停车回执、正式决定
准入／后继或 ACK。§205 自动执行遇到 native wait 仍保持原 running／pending 及
unavailable 语义，生产 writer／默认能力和公共 DTO／数据库 schema 不变。

### 正式原子停车的显式组合（§208，未接 Redis 停车 ACK）

`ControlledCaseApprovalWaits.park` 在同一 PostgreSQL 事务复用 §207 完整批次投影、
原 RunStore waiting 核、AgentTask 返回事件及 Session 元数据写入。要求捕获的双 owner、
原 ContextVar 和已 drain 的事件 sink；核原冻结输入／admission、真实 Worker claim、
原模型账本和全部 Turn ToolJob。未结模型、未知工具尾巴、控制冲突、已有人工作出决定、
已有结果回执或不完整批次不停车，不覆盖原件、不重跑外部操作。

事务将原 RunItem／正式执行 Attempt 置为 waiting_approval，停止其 active 段并开始 waiting 段，
保持原 Attempt 和 admission checkpoint1；Task／Agent Attempt completed 且 result_status=waiting_approval，
通过真实 execution_returned 事件关闭 Worker 活动尾巴，**不表示用例完成或外部进程停止**。
根活动读取同步纳入 case_execute，避免模型返回后漏计仍在运行的正式 Worker；根预算、usage、
原冻结 deadline 和 native checkpoint 不重置／修改。

Task.result_payload 的 controlled_case_approval_wait 保存独立 schema1、scope=
controlled_case_atomic_approval_wait_only 回执：全批 approval／ToolJob／interrupt 身份与 native／link 摘要、
原输入／admission／模型账本摘要、原 Worker claim／return 摘要及停车时间。无租约 token、
原参数、Prompt 或结果正文；不是 completed result asset。原 Item 的单组 approval_id／tool_job_id
只用于已有展示，不能代表全批。Session.pending_turn 保存全批 ID、原 binding 和回执摘要，
Session 置 waiting_approval，原 turn lease 四字段清除；原子审计为 test_run.case_approval_waiting。

全部可能等待的锁后重验双租约；状态与租约被清除后，最后一项写入之后再用新数据库时钟核对
同一组锁下捕获的原到期时间，超期整笔回滚。调用者取消不证明 SQL 已停止，记录
approval_wait_write_receipt_unknown／automatic_replay=false；回执丢失不得自动重复 park。
已返回的失败 ToolJob 沿原 output_observed 事实闭合，不能把应用层合法丰富的最终输出
与原始响应哈希混为一物；仅 failed／cancelled 标签不证明未知外部效果停止。

ControlledCaseRuntime 可显式注入 approval_wait_service，并只在 executor 已 drain／关闭 sink 后
组合上述事务，返回独立 approval_wait_receipt；原 state 仍是准备材料，不冒充 Session 快照或
RuntimeTurnResult。**main／Dispatcher 不安装本端口**，带该可选服务的 require_dispatch_ready 明确
拒绝尚未实现的停车 ACK 组合；默认 native wait 的 unavailable 语义不变，生产开关保持关闭。
普通决定仍被专用范围隔离，既有终态 settlement reader 拒绝把本回执当成用例结算 ACK。
专用只读停车原件复核／Redis ACK、决定准入／双归属后继、恢复和正式停车跨进程强杀仍待实现。
新增内部 Python 回执格式和可选结果字段，无数据库 DDL、公共 HTTP 或依赖变更。

### 正式停车历史原件 ACK 与 Worker 组合（§209，非决定／恢复权限）

本节更新 §208 当时的接线边界：main 现在将同一个 FrameworkApprovalProjection 实例交给
RuntimeService 和 ControlledCaseApprovalWaits，正式 Dispatcher 可识别 approval_wait_receipt。
只有完整执行组合且 Worker 支持 controlled_case_approval_wait_max_version=1 时，才允许首次领取；
默认 controlled_case_available 仍为 false，不因安装读者或 main 接线开放生产 writer。

首次执行完成原子停车后，Dispatcher 还必须调用专用 acknowledge_delivery 复核持久原件，
回执与本次返回一致才能正常返回给原 RedisTaskWorker；只有原 Worker 的 ack_owned 确认投递。
重复投递按持久 Task.result_status 显式分流，不尝试 settlement 失败后 fallback。停车日志使用
wait_sha256／result_status=waiting_approval，不伪装 result_id 或正式用例完成。旧 settlement 读者
仍不接受停车 scope；缺读者、不兼容、原件缺失或漂移保持 pending，不通用 finish／fail 或重跑图。

专用只读核沿原 reference-only delivery、冻结输入和 admission、原 Task／AgentAttempt 身份、
完整 claim／execution_returned 事件摘要、原子停车审计及全批 link／业务身份复核。
模型账本只取 created_at 不晚于原数据库停车时刻的保留调用，并与原根预算、已结记录完整摘要
比较；后来新增调用不成为旧 ACK 的材料。历史 native 按 link 的精确 checkpoint_id／namespace
在调用方同一 PostgreSQL 连接读取，复用官方 get_tuple／get_state、source-only saver、原 interrupt
journal 和来源 AI 核；不读“最新根”代替原件，不放开 saver 的决定／写入端口，不部署表或 invoke。
原件拒绝日志包含 original_stage、Task／binding 和 error_type，不记录 token、参数或响应正文。

旧 ACK 不要求当前 Session 仍 waiting、当前 RuntimeOwner 仍原 epoch、RunItem 未被合法取消，
也不要求历史 interrupt 尚未有后来 resume。它不覆盖人工决定或当前 Job 状态，不把后来的变化
还原成停车时状态。receipt 格式解析本身仍不是 ACK：缺原输入、原审计、原 batch 或历史 native
不能修复或合成。取消等待者不证明 SQL 已停止；提交后回执丢失／Redis ACK 丢失只走原件确认。

真实隔离 PG／Redis 与本机 HTTP 已覆盖首次停车、重复只读、SQL／Redis 回执丢失和取消等待者
后 SQL 仍提交，另有手工隔离后续根／resume／owner 变化及真实 RunStore 取消的历史读取测试。
这些后续材料不构成正式决定受理或恢复授权；本轮未验收正式停车独立进程强杀、真实供应商／
领域 Runner 或完整 main lifespan。普通决定入口仍隔离正式审批，专用决定准入／双归属后继与
继续执行尚待实现。无公共 HTTP／数据库 schema／依赖变更。

### 正式停车独立 Worker 强杀（§210，仍无决定／继续权限）

新增专项沿原 Dispatcher／RedisTaskWorker 验证四个进程窗口：进入停车事务前、最后停车审计
写入后但未提交、实际提交后 Python 回执返回前、原 ack_owned 之前。仅一次性执行子进程领取
正式任务并调用官方图及本机合成 HTTP；父进程只完成正式版本冻结／受理，不预先执行图。
未提交窗口没有半批审批、停车回执或正式结果；提交窗口保留原完整批次，独立只读 Worker
在 writer 关闭时核历史原件并 ACK，原投递再次入队仍只读。旧格式读者保持 pending。

测试同时核对原正式 Attempt、Task 输入／代次、全表与 native 摘要、唯一模型请求／已结账本、
零工具效果和零正式结果。读者的执行／新归属／资源获取误调用会写隔离 Redis 计数，避免
Dispatcher 的延期处理掩盖测试禁用路径。未提交失租仅沿原机制分类 recovery_required，不能
重领原正式条目或凭原生 pending 自动重跑。资源槽使用实际 TTL／reaper 回收，不借用已死
Worker 的资源凭据；SQL 租约到期采用隔离夹具的受控到期，不称为生产长时间失租演练。

这补齐了该正式停车组合的独立进程故障证据，不是实际供应商／领域 Runner、完整 main
lifespan、部署滚动／回滚或正式决定后继续执行验收。默认 writer 未改变；专用决定准入、
双归属后继与继续执行仍待实现。真实测试结果及命令见实施记录 §210。

扩大组实际发现停车提交清除运行租约与监控轮询竞态。正式 Dispatcher 的原 renew 回调现在
只有在续租返回 false 后，才读取持久 Task；必须 completed 且仍为本次 Agent Attempt／代次，
再经既有 Runtime 专用读者核回执、原件和本次 owner epoch／binding，才能设置原 stop Event
结束运行态监控。缺审计／回执／身份漂移仍失败延期，不重续终态租约、不捕获任意异常转成功。
此处只结束监控，不直接 ACK Redis，也不跳过原 execution 返回及正常回执比较；仍需原
Worker ack_owned。确定性回归同时覆盖停车和正式结算的原件完好／审计漂移／回执缺失。

### 正式审批与通用 RunItem 维护的所有权边界（§211）

原子停车后，原 `case_execute` Task 已完成的是本次执行阶段，不是正式用例。通用
`resume_waiting_approval` 不能只恢复 RunItem 租约而不恢复框架所有权，也不能将旧 claimed
记录作为幂等恢复成功返回。PostgreSQL 在原 Item／Attempt 锁内、内存实现的同一互斥区内，
统一依据不可变 `controlled_case_admission` 检查点键拒绝这两条路径；不依赖可变审批 source，
不解码／迁移未知保留版本，不重置原 Task 或原正式 Attempt。普通 legacy／其他检查点键
仍沿原恢复与幂等协议。

通用拒绝审批补偿扫描遇到该保留 Attempt 时，记录
`test_run_denied_approval_dedicated_continuation_required`，不尝试写专用 ToolJob 或正式结果，
继续处理同批普通条目。该日志只说明需要专用继续，不代表已经创建后继或交付拒绝决定。
人的拒绝仍须经过原生交付／结果证明，不能直接等同整个正式条目 blocked。

真实隔离 PG／Redis、本机合成模型 HTTP 及内存样本覆盖等待／旧 claimed、保留格式未知、
普通检查点兼容、混合补偿批次及重复扫描。正式决定受理与双归属继续仍未实现；默认
writer、公共 HTTP／DTO、数据库 schema 和依赖不变。命令、红测与最终结果见实施记录 §211。

### 正式停车决定的内部原子受理（§212，尚无领取／图继续）

`ControlledCaseApprovalSubmission` 仅供显式内部组合，未安装到公共审批路由、main 或默认 Worker。
它复用同连接的停车历史原件核，但新决定还须在 Session → plan／RunItem／原正式 Attempt →
RuntimeOwner 锁内确认当前仍是原完整停车批次、无取消／控制冲突、原生批次仍 pending、
无新增模型活动且所有本批 ToolJob 未开始。历史 ACK 的有效性不授予决定受理权。

同一事务保存人工决定、原 journal queued 回执、`case_approval` Task、identity-only v2 outbox
及两条审计事件。新 schema1 admission scope 仅为 `controlled_case_approval_admission_only`，
不能作为原生交付、RunItem 续租、正式结果或恢复证明。原生产 Task／AgentAttempt、正式
RunItem／Attempt／输入预算、原生 checkpoint 和工具状态不重置。拒绝决定也不直接结算用例。

相同决定重试只核原 admission／journal／outbox／审计并返回原 Task，保留原理由和时间；
反向决定或原件漂移明确失败，不补造丢失事实。取消等待者不证明 SQL 回滚；提交后回执
丢失记录 `decision_admission_receipt_unknown`，不自动重跑，显式相同重试才能确认持久原件。

新增格式读者与执行权限分开：旧格式读者不能受理，普通 Task.claim 明确拒绝 `case_approval`，
默认 Dispatcher 在 claim 前延期；即使正式首次执行 writer 打开也不放行决定后继。前端
AgentTaskRecord operation 类型同步，但公共审批入口与生产 writer 均未切换。
双归属后继领取、逐项原生决定交付、B 执行期间受理 A、继续与强杀恢复仍待后续子步。
本步无数据库 DDL／依赖升级；实际测试及证据范围见实施记录 §212。

### 正式审批后继的双归属领取与启动（§213，尚无原生决定交付）

`ControlledCaseApprovalContinuations` 仅供显式内部组合。新能力
`controlled_case_approval_claim_available` 默认 false，claim 与 begin 均须显式启用；
它不改变普通能力检查，默认 Dispatcher／普通 Task.claim 仍不能执行 `case_approval`。
公共审批路由、main 与生产 writer 没有安装或启用这个组合。

领取在原 Session → plan／RunItem／正式 Attempt → RuntimeOwner 锁序内，重新核对停车、
决定受理、原 outbox、完整 pending/native 批次、未开始 ToolJob、原模型账本与根期限。
只领取尚无执行历史且 journal 仍 queued／未交付的原 Task；同 Session FIFO 串行，其他
Turn 的排队新消息不阻塞当前审批。重复投递、失租 claimed/running 或丢失回执不自动接管、
重领或重跑命令；取消等待者不代表后台 SQL 已回滚。

后继建立新 AgentAttempt 和 owner epoch，同时轮换正式 RunItem／原 Attempt 的当前
worker／lease capability；原正式 Attempt ID、attempt_no、started_at、冻结 admission
checkpoint 和原 `case_execute` Task／AgentAttempt 保留。关系租约列与 JSON 原件同写。
live fence 从持久 admission 找到原 reservation，不信调用方提供的原 Task 提示，任一
租约、owner 代次或捕获身份失效即拒绝。审计只保存前后租约摘要，不输出凭据。

专用 begin 复用 Task 状态事务及 RunStore 时长内核，原子提交正式 Attempt／Task／Session
running 并返回原冻结输入；最后写入后仍核双租约和原根期限。通用 RunStore start／resume、
普通 Task.begin／defer／completed 不能拆开双归属；原普通非保留 Attempt 的启动不变。
新后继纳入原 Worker 活动计费，但未触发图、模型或工具，也不修改 queued 决定回执。

这不是正式审批闭环：逐项原生决定交付、运行期间受理兄弟决定、后继重新停车、后继结果
资产谱系／唯一正式结算、独立进程强杀与真实供应商／领域验收仍待完成。当前初始停车
领取不承诺重新停车后的第二项推进。无公共 DTO／DDL／依赖变更；实测及限制见 §213。

### 正式后继的单项原生决定交付与事实对账（§214）

内部 `ControlledCaseExecutor` 的原 sink／owner scope／图调用边界现在可显式组合
`ControlledCaseApprovalContinuations`。只有独立的
`controlled_case_approval_delivery_available` 和领取能力同时打开，才可启动后继并
交付一个原决定；两项能力默认均关闭。普通 Dispatcher、公共审批路由和 main 未安装
这套组合，首次正式执行能力不隐含后继交付权限。

发送前重新读取完整受理／停车／outbox 原件、捕获的 Task 身份、双租约、当前完整
pending/native 批次、未开始 ToolJob、原模型账本与根期限，同事务写原 journal sending
和 `test_run.case_approval_sending`。最后写入后再次用 DB 时钟检查双租约和根期限。
统一适配器只收到一个 interrupt 的 `Command(resume)`，不发送其他审批，也不自动传
None 再继续。原 Fenced saver 在同事务提交原生 `__resume__` 和 delivered 证据。

sending／回执未知不能再次 prepare 或重跑。显式 `reconcile_delivery` 复用普通审批的
原生决定／ToolJob 读核、journal 和幂等交付审计；必须证实决定已持久消费，ToolJob
效果已知安全，才可保留首次交付证明或恢复缺失投影。原生事实缺失、决定／证明漂移或
已启动但效果未知均失败，不补造事实。对账仍核当前捕获身份与双租约，但不把历史原件、
变化后的 pending 清单或根预算变成新的执行资格；返回 plan 不授权执行图、模型或工具。

当前验证出口是单项原生交付：批准只运行被选中的合成 handler，拒绝不运行 handler；
其余审批保留原身份，批次未闭合不调用下一轮模型。实时权限撤销仍由原工具执行边界治理。
原正式 Attempt、冻结输入／预算／checkpoint 与原生产 Task 不重置。

这不是审批闭环或用例通过：本步不写 applied、不完成后继 Task、不重新停车、不生成
正式结果或结算，也不支持在执行中受理兄弟决定。后继仍 running，需要后续子步完善这些
生命周期和恢复出口；不能据此开启生产。独立进程交付强杀、真实供应商／领域 Runner、
E3／E4 仍待验收。无公共 API／DTO、DDL、依赖或生产选路变化，实测结果见实施记录 §214。

### 正式后继的单项工具结果应用（§215）

内部 `ControlledCaseApprovalContinuations.apply_decision`／`read_tool_projection` 复用现有
delivery＋claim 能力组合，两项仍默认关闭；没有接入默认 Dispatcher、main、公共 HTTP
或首次正式 Runtime 的结果 finalizer。它们不调用图、模型或工具，不完成后继 Task／
RunItem，不授予 replay／继续许可；applied 仅表示这一项已知工具结果的应用事实。

先在同一连接核原正式 admission／停车／outbox、完整捕获身份与当前双租约，再核原
decision／native 消费及已知安全 ToolJob。普通审批的原 `_settle` 结果应用体提取为共享
同事务内核，正式路径调用该核而非伪装普通 approval_resume Task。交付对账、人工拒绝
Job、application proof 与幂等 `approval.decision_applied` 审计在同一事务；最后严格读回
原投影材料，再用 DB 时钟核双租约。原材料缺失、漂移或最终读取期间失租均整体回滚。
普通历史审批保留原有兼容语义，不因正式新路径要求而补造材料。

人工拒绝首次应用须显式提供既有纯同步投影策略；该策略只处理锁内已知事实，不得 I/O、
执行或授权重跑。重复只读原 applied 材料，不重新运行投影器。批准从原 native artifact
读取材料；治理拒绝仍是未执行事实而非成功效果。已过根期限可以核已知历史结果，但不
延长预算或获得执行权。取消等待者／提交后丢回执不证明事务回滚，不自动重跑。

初始正式停车尚未持久化完整应用 waiting state／tool slots；批次排序不是原 UI ordinal。
本步拒绝正例采用单材料夹具显式显示策略，不能作为生产顺序或完整 Runtime 状态恢复
证明。等待 state／slot 原件、正式继续与重新停车、后继结果谱系／唯一正式结算、运行中
受理兄弟决定、独立强杀及 E3／E4 仍待实现或验收。无公共契约、DDL、依赖或生产选路变更，
实际红绿与受影响回归见实施记录 §215。

### 正式初次停车的原应用等待材料（§216）

兼容读者现在理解原 RunItem Attempt checkpoint **7** 和停车 receipt **2**；
`controlled_case_approval_state_available` 独立控制新写入，默认 false，main／CLI／
Dispatcher 未启用它。旧 checkpoint 1／receipt 1 保持原格式，读取时绝不补造历史 state。
旧读者 max checkpoint 6 或 max wait 1 遇到新格式，在取得后继双 owner 前延期。
checkpoint 7 是等待分支，不是 result checkpoint，不授予完成／结算或重跑权限。

显式 Runtime 组合在原事件 sink 已排空后，将原完整 application waiting state、工具槽位、
原生身份／消息、已结算工具材料、根模型账本材料、审批实际行头和 ACK 事件引用保留到
**原正式 Attempt**，不新建表、不重置 Attempt。停车、材料、RunItem／Task 转换及审计同事务，
全部写入后仍核原三项租约截止。公开 Task.result_payload 只保存 receipt 和 state 摘要，
不把完整 state 放进 Task 回执；现有 RunItem checkpoint 的访问边界不在此改变。

复用普通审批的 waiting record、原 ToolJob／artifact 输出读核和 runtime tool message 投影器。
已完成槽位保留捕获时的 completion ordinal／原字符串；**首次新建** waiting 槽位显式按
source-AI tool_calls 顺序追加并持久化。这不是从 UUID、时间戳或 SQL 行序猜历史 UI 顺序。
原始基础消息来自指定 checkpoint，已完成 pending task 的结果单独读取和核验；不将
LangGraph 最新状态自动合入 pending writes 的便捷投影当作不可变历史原件。

历史 `read_state`／receipt ACK 同连接重核生产者、admission、原 Worker 边界、完整批次、
原模型账本、历史 native 和确定性应用投影；不依赖当前可变 pending 清单重建旧 state。
后续单项拒绝／领取或新 task error 不把旧材料改成新结果，也不授权继续执行。材料丢失／
漂移、ACK 事件缺失、重算 envelope 摘要但改了来源／槽位，均拒绝且不自动修复。

本步仅补齐**初次停车材料**：专项实际覆盖混合已完成＋待审批、真实 B 项拒绝使用原
第二槽位、Runtime 显式返回同一材料、原子回滚、失租、取消等待者与丢回执。未实现正式
后继 Runtime 完整继续／重新停车、运行中兄弟决定受理、后继结果谱系和唯一正式结算；
没有新格式独立进程强杀、真实供应商／领域 Runner、E3／E4 或生产开放验收。§215 首次
扩大回归两项账本拒绝仍保留为未确认根因的稳定性风险。命令与真实结果见实施记录 §216。

### 正式审批后继的单项 Runtime 应用（§217；重新停车前）

显式组合的 `ControlledCaseRuntime.execute` 现在识别 `case_approval`，通过既有
`ControlledCaseApprovalContinuations.prepare_runtime` 只读核验 claimed 双 owner、原完整
停车材料和捕获的后继身份，加载原应用 state／slots／已结算工具材料。它不伪造首次
`case_execution_input`，不重新组装上下文，不给历史 receipt 1 补造 state。
此读取不是 begin／resume 许可；原 Executor 仍分别提交专用 begin、核单项 delivery，
然后调用原官方图一次，期间重新检查实际租约和治理权限。

单项决定返回后复用原 apply／工具材料 reader 和普通审批的纯拒绝投影器，保留原 ordinal、
已完成展示字符串及其他 pending 身份；拒绝使用原冻结 hygiene，而非恢复时的新配置。
新增可选内部 `approval_tool_projection` 只表示工具应用材料，不是正式结果或完成证明。
原 `runtime.turn_started` 不重发，沿现有 ACK 事件链追加 `turn.resumed` 和单项应用事件。
批准后授权失效仍可被原治理拒绝，回执未知或等待者取消不自动重跑。

返回值仍是 **pre-repark**：state 为 resuming、无 pending_turn，Task 保持 running，
无新正式 Result／Assessment／settlement。即使原生图已终态，也不调用首次 finalizer
或初次 park；若图产生新审批批次，明确报告需要后继停车，保留原已应用决定，不静默
过滤新批次或伪报等待完成。后继完整状态持久化、重新停车、兄弟运行中受理、后继结果
谱系与唯一正式结算仍待实现；本端口未安装到 main／CLI／Dispatcher／默认生产路由。
无公开 HTTP／DDL／依赖或格式版本变更，checkpoint 7／receipt 2 及新 writer 默认值不变。
实际红绿、冻结后回归与证据限制见实施记录 §217；§215 未定位的账本风险仍保留。

### 正式审批运行中受理兄弟决定（§218）

内部 `ControlledCaseApprovalSubmission.submit` 现在区分原停车受理和已由专用
`case_approval` 后继 claimed／running 的同 Turn 受理；不要求运行中的兄弟 ToolJob
仍未开始。复用原 active-Turn、停车／admission、journal／outbox 和正式租约内核，
只给选定的其他原 pending 项写决定、queued receipt、后继 Task／outbox 和两项审计。
当前执行者的 owner／租约／状态、native、已知工具结果和模型账本不因受理改变。

读取现 owner 的原出站命令后，先核专用 operation、同 binding、Task 身份及原 producer，
再进入既有原件锁核；不跨入外部 Session／原任务。核当前 AgentAttempt／Worker claim
事件、原正式 Attempt、Session／owner／RunItem 截止及根期限，全部写入后再次核验。
同决定复用原受理，相反决定冲突；等待者取消或提交后丢回执不证明未提交，不自动重跑。
日志沿原设施记录 `admission_mode`／`active_task_id`，不返回任何运行凭据。

原生只读端口的可选 `consuming_interrupt_id` 仅用于上述已核验的兄弟观察：允许完整
原批次，或仅减去这一确定已消费兄弟的批次。默认读者仍严格要求完整批次，不接受一般
子集、选定项缺失、外部 identity 或原参数漂移。原 parser 仍拒绝“仅有持久 resume、
没有已结算 native 工具结果”的未知窗口，不借此授予继续、投影或重放权限。

专项验证包括真实阻塞工具期间受理、claimed 后受理再执行原 B、两个决定的交叉组合、
串行领取隔离、原件／租约漂移、并发、事务回滚、丢回执及取消等待者。A 入队不使 B 的
原 claim 失效，但 B 返回后仍是 §217 的 pre-repark，A 仍不能领取；正式后继重新停车、
完整状态谱系、后继结果／唯一结算及独立进程强杀仍待实现或验收。main／CLI／Dispatcher
未安装新路径，writer 默认关闭；无公共 API、DDL、依赖或格式版本变更。实际红绿和
消费者回归见实施记录 §218；§215 未定位的账本风险继续保留。

### 正式后继不可变状态材料（§219；仍不是重新停车）

兼容读者现在理解原 RunItem Attempt checkpoint **8**：完整嵌入原 checkpoint 7，
追加带 parent hash 的后继材料，不覆盖初次停车 state／admission。新内部
`ControlledCaseApprovalProgress.retain`／`read` 只持久化／读核材料；
`controlled_case_approval_progress_available` 独立控制写入，默认 false。
旧 max checkpoint 7 的读者遇到 8 延期；8 仍不是 result checkpoint。
原等待 reader／ACK 同步理解 8，且要求原 receipt 2，不能降级为 receipt 1 绕过原件核验。

写入要求原捕获的 running 双 owner、已排空事件 sink 和实际 delivered＋applied 的单项
决定。复用原 decision／ToolJob 材料 reader、Worker claim、精确 native checkpoint 和
事件引用，从原 state 重算后继 state；不接受调用者提交任意 state。Runtime 与材料端口
共用同一纯投影器，保留原 ordinal、完整展示字符串、messages、根预算和 hygiene。
基础 messages 与官方 pending task results 分别核验，不忽略 B 的已完成 ToolMessage。
写 schema 8、确定性审计及原材料／审计读回核验同事务，最后用 DB clock 复核原 owner／租约；相同重试
返回原 asset／时间／审计，取消等待者或丢回执不证明回滚，不自动重跑工具。

历史读取核整个已保留 suffix 的原 admission／receipt、Worker claim、native／工具材料、
审计引用与确定性 state。按每项自己的审计序号截取历史事件，只选择该项实际保留的
native 结果；后来 A 的 task error 或事件不改写 B 的旧材料。失租或 Run 取消后可只读，
不接管 owner、不续租、不获得执行权。重算 asset 与外层审计 hash 不能替代来源核验。

本步仅支持**原批次仍有待审批兄弟**的材料。Task／正式 Attempt 仍 running、state 仍
resuming，A 即使 queued 也不能领取；没有释放 B 租约、重新停车、receipt 3 或正式结果。
terminal／新审批批次与完整多步 suffix 的执行闭环仍需后续实现；格式支持 hash 链不等于
已验多步继续。main／CLI／Dispatcher 未安装本端口，生产 writer 默认关闭，无公共 HTTP、
DDL 或依赖变更。实际红绿与消费者回归见实施记录 §219；§215 未定位账本风险继续保留。

### 正式后继原子重新停车（§228）

`ControlledCaseApprovalReparks.repark` 消费已保留的schema8后继材料，复用首次停车的
ToolJob活动核验、正式RunItem等待转换、Task／Worker返回内核和Session停车投影。
同事务完成原物理B、闭合其活动时间、将同一正式Attempt设为waiting_approval并释放双租约。
不覆盖初次root回执、schema8的initial_wait或progress材料，不重跑图／模型／工具。

原B的result_payload保存独立 `controlled_case_approval_repark` 回执：schema1、scope为
`controlled_case_atomic_approval_repark_only`，关联root wait hash、progress hash、原B
claim／return、根账本、正式Attempt及剩余兄弟batch。它不是旧wait receipt3或结果资产，
旧root ACK／已queued A的admission保持不变，不能用新停车覆盖旧的决定受理身份。
独立writer `controlled_case_approval_repark_available` 默认false，兼容读者上限
`controlled_case_approval_repark_max_version=1`；上限0延期，不把scope相近的回执混读。

`acknowledge_delivery` 是只读历史核验：同连接复核原outbox／admission、完整后继材料、
原Worker返回、账本和确定性停车审计，不分配owner／续租／执行。丢回复或取消等待者
不证明事务回滚；重试精确捕获的原B返回同一回执，不产生新身份或自动重跑。
最后审计后以最终核验时锁读的三项截止时间再查DB clock，跨租约整笔回滚。
新停车写入还须复核当前Session完整待审批范围和latest native pending batch，
不能用仍可历史读取的旧progress材料证明后来出现原生错误的兄弟仍可停车。

本端口未接入main／CLI／Dispatcher，也未安装A的当前停车领取／Runtime准备入口；
原claim仍不能拿初次root proof跳过B的后继停车核验。下一项领取、terminal／新批次、
完整多步执行、结果谱系／唯一结算及新格式独立进程强杀仍待后续验收，不能将本步
停车回执或27项专项通过当作完整链路已开放。实际扩大回归见实施记录§228。

### 正式后继当前停车串行消费（§229）

在§228的独立停车端口之上，内部 `read_current_approval_wait` 统一读取当前停车
basis，供决定受理、claim、Runtime准备、begin、首次交付和下一次re-park消费。
`controlled_case_approval_successor_available` 独立控制后继消费，默认false；
理解checkpoint8／re-park codec或允许写材料／停车，不会自动开启它。
旧checkpoint读者、旧re-park codec继续在领取或执行前延期。

历史 `_locked`／`_existing` 仍只核原root admission／outbox。当前reader复用完整
progress历史链及各已停车后继的原Worker返回、审计和账本核验，再比较Session发布的
parking hash；不从Session hash猜测资产，也不把schema8直接当执行权。active owner
自己的最后一份retained材料可尚未停车，但更早材料必须已原子停车；历史reader不反调
当前reader，历史ACK不会因owner后来轮换而失效。

A无论在B执行中提前排队，还是B停车后首次受理，仍保存root决定受理身份；claim
核当前完整Session pending／latest native siblings／未启动ToolJob、正式Run与停车owner，
沿原FIFO内核轮换物理AgentAttempt、epoch和双租约，同一正式Attempt和schema8原材料不变。
claim审计同时记录root wait与current wait／state hash及停车producer，便于还原领取来源。
Runtime准备只读精确后继state，保留B结果、原slot／messages、事件前缀、budget／hygiene；
begin与决定交付再次沿同一来源核验，不因准备成功授予后续过期执行权。

活跃兄弟受理在current原件读完后重新读取Session／owner／正式租约截止时间，再取DB
clock做最终核验；原件读前的剩余时间不能覆盖等待耗时。批次尚有C时，A的继续不进入
下轮模型；后续材料保留和停车仍使用原端口，不重放B决定或工具。

该能力未安装main／CLI／Dispatcher或公共HTTP。原批次闭合后的native terminal只表明
图已返回，后继结果谱系／应用结果／Assessment／唯一结算与新批次停车仍未据此开放；
后继独立Worker强杀／双制品部署及真实供应商／领域Runner另需验收。实际测试范围和
未完成出口以实施记录§229为准，不以内部多步链路代替完整正式运行完成。

### 审批后继终态结果材料（§230）

内部Runtime在显式 `controlled_case_approval_result_available=True` 时，复用原结果
reader／纯投影／Verification和资产writer，保留原批次最后一项之后的完整结果材料。
该能力独立默认false，checkpoint兼容读者上限9；显式启用却max8时在begin／决定交付前
延期。格式兼容、successor能力或历史读取均不隐式开启result writer。

checkpoint9保留原root admission、完整checkpoint7／8历史、最后决定admission与
delivered＋applied receipt。结果asset仍属于最后真实物理Task／AgentAttempt／epoch，
source摘要绑定整个审批谱系；正式RunItem Attempt和已完成root／中间任务不改写。
历史wait／progress／re-park读者从9读取原材料，不重新执行、续租或重分配身份。

原生拒绝ToolMessage不携带应用artifact：展示原件只从已应用journal reader取得，
并核对原生来源、工具身份、error状态及完整拒绝内容；批准／普通结果仍要求原artifact。
结果保留parent的原slot／ordinal／展示字符串和事件前缀，完整messages、native终态、
ToolJob、根预算及双租约继续验证。相同freeze／load复用原Verification和审计，
取消等待者／丢ACK不证明回滚，也不授权重跑图／模型／工具；最后审计后仍核租约。

本步**只有结果材料，没有后继Session投影／Assessment／唯一结算**。最后Task与正式
Attempt仍running，不能将图退出设为正式完成；现有首次finalizer拒绝该后继来源，
不把checkpoint9降为旧3–6并丢掉审批历史。main／CLI／Dispatcher、生产路由、新批次
停车及新格式独立Worker／双制品尚未据此开放。实际验证与剩余出口见实施记录§230。

### 已保留审批结果的历史来源读取（§231）

checkpoint9的freeze重入／load不再要求Session保留已消费的`pending_turn`停车标记。
它们复用同一历史root、完整progress原件、每个前序的原子re-park回执和Worker
claim／return、审计与账本读者；所有前序必须已停车，不使用当前准入允许的活跃末尾例外。
最后真实Task admission／applied journal、原生终态、事件／工具／模型事实和结果资产
原件仍须等值核验。摘要或同名Session标记不能替代这些原件。

尚无保留结果时仍走原当前停车核验；已有结果也仍要求显式approval ports、原格式上限、
既有successor／result能力及Session／owner／正式RunItem三项有效租约，历史读取不授予
claim／begin／重执行权。未新增HTTP、DDL、格式或生产开关，也没有安装后继finalizer。
本步只是唯一Session收尾清除旧标记后的读取前置条件；Session投影／Assessment／结算
仍待接入并保留完整谱系，不以模型化的Session字段转换测试冒充实际finalizer验收。

### 审批后继唯一Session收尾（§232）

`finalize_controlled_case_result`显式接收运行时配置好的`controlled_case_reader`，沿现有
`FrameworkProjectionWrite`、应用提交读者和派生Memory writer传递；该端口不序列化，
不通过ContextVar暗中授予能力，也不把物理approval Task伪装为首次case_execute。
投影来源使用该共享reader取得真实producer及原root输入，仍核完整结果、native及三租约。

checkpoint10继承原结果谱系和原分项回执契约；checkpoint11再继承原应用提交／Memory
计划和执行回执契约。每次共享writer推进格式都保留完整7／8历史、最后admission／决定
及原结果asset，不降回3–6。原wait／progress／re-park读者理解10／11中的历史原件，
格式支持不授予新的claim或执行权。

独立`controlled_case_approval_finalization_available`默认false；兼容读者上限11。
显式开启却缺result能力或max小于11时，Runtime在begin／交付前延期；仅注入Session
服务不启用本writer。启用后terminal进入同一`_finalize_runtime_result`，有完整提交时
只核原件并ACK，不重建Verification或补派生Memory。Session完成仍不代表Assessment、
RunItem或最后Task完成，后继正式结算、新批次和独立Worker出口仍待后续实现／验收。

新行为先红后绿，最终专项41项通过；完整72文件2829通过、2项内存后端不适用跳过，
对应PostgreSQL场景实际通过。命令、历史失败与证据边界见实施记录§232；不能以本步
Session收尾代替Assessment／唯一结算或完整v4验收。

### 审批后继正式Assessment准备（§233）

共享`ControlledCaseProjectionSource`显式携带已核验的运行时`original_input`，不序列化，
不从物理approval Task伪造首次执行输入。原`ControlledCaseAssessments`接收同一显式结果
reader，沿既有证据／artifact／固定expected_source评估器创建准备材料，重复读取不重评。
checkpoint12继承11的完整审批谱系、分项与应用证明及原Assessment校验，共享分项写入
继续保留12；历史wait／progress／re-park和结果读者同步理解12，不因此获得执行权。

独立`controlled_case_approval_assessment_available`默认false，checkpoint读者上限12。
开启但缺finalization／result能力或格式不足时在begin／决定交付前延期；仅安装评估服务
不启用该writer。审计／outbox结束后再核真实Session／owner／正式RunItem三租约，跨期
整个Assessment与审计事务回滚。取消等待者或丢回复不表示未提交，原件重读不重评。

Runtime仅在显式启用并完成Session收尾后进入原评估器；Assessment仍为preparation-only，
最后Task与正式Attempt继续running，没有正式result，不误入首次case_execute结算端口。
后继原子结算、失租读取／接管、新批次和新格式独立Worker出口仍待后续接入／验收。
专项35项实际通过；完整73文件2864通过、2项内存后端不适用跳过，对应PG场景通过。
完整消费矩阵、历史失败／中断与实际边界见实施记录§233，不以准备材料代替正式结算。

### 审批后继唯一原子结算与终态ACK（§234）

沿原`ControlledCaseSettlements`事务完成正式result／RunItem／原逻辑Attempt／totals及
最后真实Task／AgentAttempt／owner；只从原admission解析根reservation，不伪造首次Task。
checkpoint13继承12的完整审批谱系和原Settlement校验，实际Attempt摘要仅归一其自引用
settlement外壳，历史材料不删除。共享分项writer继续拒绝已结算格式写入。

`controlled_case_approval_settlement_available`独立默认false，checkpoint读者上限13。
显式开启但缺Assessment／finalization／result或格式不足，在begin／决定交付前延期。
Runtime在原event sink drain后进入同一端口；有Assessment不等于自动获准结算。

最终写入前捕获锁下Session／owner／正式RunItem原截止，全部终态／审计写完后再以
新DB clock检查，跨截止整笔回滚；不在清租约后伪造live owner，不延长租约。reference
终态ACK接收显式原历史结果reader，核完整command／admission／前序停车／实际终态行、
native／账本／应用与Assessment，只读原件，不构造live owner或依赖新结算writer开关。

共享投影source通过同一Reader在一次锁定调用中解析原输入／完整历史并核验原结果，
不重复打开历史链；前后live fence与原件比较保留，无跨事务缓存或“已校验”旁路。

未安装新的公共HTTP／main／CLI／Dispatcher后继生产writer。后继失租读取／结算接管、
新批次和新格式独立Worker强杀等仍待后续验收。最终74文件2913通过、2项内存后端
不适用跳过，对应PG场景通过；完整矩阵、原失败与49项新专项见实施记录§234，不能
把本步原子收尾当成全v4已上线。

### 审批后继失租观察及只读原件（§235）

内部`ControlledCaseApprovalContinuations.observe_expired(delivery, capabilities=...)`
只沿原command／admission／outbox／root wait和Worker journal核对原物理producer，
在全部等待读取之后用DB clock核Session／owner／正式RunItem三租约；任一真实到期才
复用Task状态事务记`recovery_required/execution_owner_expired`并清原Session租约。
`controlled_case_approval_expiry_observation_available`独立默认false，不改上限13。
返回普通`AgentTaskRecord`，不暴露lease／执行owner；合法原观察可只读重入。
`execution_returned=false`只表明未确认Worker返回，不表示外部进程已停止。
Task或Session原控制意图为interrupt／cancel时拒绝覆盖；Session拒绝记录
`controlled_case_approval_expiry_control_rejected`和`recovery_reason=session_stop_intent`。

原`read_expired_assessment`／`read_expired_memory`显式接收`controlled_case_reader`，
审批来源和终态ACK共用原continuation锁定读取，不把approval伪装成首次case_execute。
读取重新核claim／epoch／非returned失租边界及原native／result／application／Assessment，
不隐式观察、不claim／续租／重评／执行或写入；返回scope不变，不授予恢复／结算／补偿权。
Memory仍用原冻结plan／execution及物理行对账算法，不因透传reader便宣布派生效果完成。

新专项44项通过；同75个完整文件以逐文件独立进程串行执行，合计2957通过、2项
内存后端不适用skip，对应PG变体通过。之前两次单进程整组各有1项超时失败，
未宣称该波动已修复；实际红绿、隔离策略和完整证据见实施记录§235。未接通approval恢复admission／
claim／complete，没有新增公共HTTP、DDL、main／CLI／Dispatcher装配或生产开关。
§234终态ACK和首次case原端口仍保留原约束，格式支持不等于新执行许可。

### 审批后继进入原仅结算恢复（§236）

`ControlledCaseSettlements.ensure_recovery(..., controlled_case_reader=...)`及
`ControlledCaseSettlementRecovery(tasks, controlled_case_reader=...)`显式接收原审批
历史reader，后者的ensure／claim／renew／defer／complete／acknowledge共用同一原件来源。
producer command从其真实原outbox读取并核stream／严格格式／identity，不再把物理
case_approval Task重构为case_execute，也不从物理approval Task伪造root输入。

复用原schema1 admission／scoped lease／receipt、Task／outbox和唯一RunStore结算核；
origin仍是失租的最后真实approval producer，root reservation／正式逻辑Attempt保持，
checkpoint12完整谱系不改写。原失败Task／Attempt／runtime owner不重置为completed。
新后继只持Task／Session结算租约，不构造执行owner，不运行图／模型／工具／finalizer。

`controlled_case_approval_settlement_recovery_available`独立默认false；新审批准入需同时
具有原admission writer，领取／续租／资源等待／结算还需原settlement writer。普通
approval settlement开关或格式可读不授予恢复权。已有合法回执的只读ACK不依赖新writer。
首次case仍走同一内核，不隐式安装新reader；main／CLI／生产路由未据此开放。

最终结算写前捕获锁下scoped Session lease原截止，终态／receipt／audit完成后用新DB
clock复核；跨截止整笔回滚，不在清租约后重构live owner，也不延长TTL。结构化日志
`controlled_case_recovery_settlement_deadline_crossed`记录`original_scoped_lease_expired`。
新专项36项通过；79个完整文件逐文件独立进程串行执行，合计3001通过、2项内存
后端不适用skip，对应PG变体通过。补入的8项既有首次case独立进程场景也通过，
不冒充新审批scope强杀验收。真实红绿、扩大清单及剩余生产出口见实施记录§236。

### 审批恢复独立进程与共享监控（§237；验证中）

测试进程显式重建原PG Task／Session／ToolJob、approval history reader及同一恢复服务，
只传Settings／不可变capability配置和原v2 reference，不传活跃owner／native／业务输入。
准入事务内／提交后、恢复领取后／事务内／提交后、真实Redis Worker领取后／事务内／
ACK前均有强杀与新进程对账。关闭writer的独立reader禁止相关Task／RunStore／事件写者，
只核原件、唯一正式result和完整审批谱系；不把恢复Worker强杀冒充原审批执行Worker强杀。

共享Dispatcher monitor把资源heartbeat与PG owner／中断control分为独立局部任务，
不改变TTL／轮询周期／fence。受控case caller先完成Redis admission续租再启动monitor，
首次owner核验立即触发，成功前不放行execute／complete；后续owner核验仍由资源heartbeat
tick驱动。任何非背压异常保持原身份，停止／取消汇合局部协程后退出。
owner刷新55P03记录`agent_task_owner_refresh_contended`／`owner_row_lock_busy`，
不宣称已续租、不授予执行权，下一普通poll重新核验；Redis资源续租独立继续。

§394仅补monitor失败诊断：`resource_renew_interval_seconds`是本次配置计算出的等待周期，
`resource_renew_wait_seconds`是最近一次等待开始到续租实际发起的耗时，包含计划等待和调度延迟。
它与manager的`lease_renew_operation_seconds`按同一resource/worker关联，用于区分调用前延迟和
Redis调用耗时；不是执行证明，不能单凭长等待归因于内存压力或某个同步函数。
monitor的全部纯耗时诊断改用与manager相同的`perf_counter`，避免本机Python 3.11的
GetTickCount64粗分辨率将毫秒调用记为0；asyncio周期、TTL、fence及停止/取消规则不变。
新增字段仍只在失败事件输出，沿原标量白名单，不打印token、payload或异常正文。

结算提交清租约后，只在同Task／Attempt／attempt_no终态且原reference ACK核验成功时
结束monitor，日志`agent_case_settlement_monitor_completed`；单独completed字段不足。
取消Python协程仍不证明to_thread的SQL或外部进程停止，原未知回执／PEL规则不变。
本步实际红绿、103项专项及扩大155文件矩阵见实施记录§237–§238。原矩阵唯一失败
经测试夹具能力配置校准后，admission完整文件59项通过、task-input完整文件54项通过；
其它154文件的原矩阵均exit 0，21项opt-in/不适用skip单列。未重跑修正后155文件整批，
不得宣称一次原子全矩阵通过。main／CLI新审批生产装配、真实供应商／领域Runner和更早图／投影故障窗未据此验收。

### 原路由与恢复验证

#### 可选 Runtime 同批次返回后停车（§239）

显式安装 `ControlledCaseRuntime(approval_repark_service=...)` 并开启已有
`controlled_case_approval_progress_available`、`controlled_case_approval_repark_available`
能力后，同批次仍有原兄弟项的审批 Runtime 返回会在 event sink 排空后，复用原
progress retention 与原子 repark 服务。组合前置检查要求 checkpoint reader 至少8、
repark receipt reader 至少1；端口装配本身不打开writer，未安装/未启用时保留原手动路径。

结果单独返回内部 `approval_repark_receipt`，不复用首次 `approval_wait_receipt` 或正式
`settlement_receipt`；完整state仍是原应用投影，Session/RunItem停车事实以原receipt核验。
retain与repark是两个明确提交边界，不是跨事务exactly-once：progress回复丢失/park回滚
保留原件，显式恢复可只消费该原件；park已提交但回复未知只能经原delivery只读ACK，
不得重跑图/工具/模型。取消Python等待者仍不证明后台SQL已停止。

本步只接现有同批次兄弟停车。新的native审批批次仍明确要求独立代际材料，不能借用
旧root/receipt；main/CLI/Dispatcher尚未安装审批执行生产消费，本说明不授予生产启用权。
真实故障注入、串行后继与最终结果消费、受影响回归及未验证出口见实施记录§239。

#### 可选的新审批批次停车（§240）

**默认关闭，不是生产选路开关。** 新增 `controlled_case_approval_generation_available`，
必须同时显式安装原 repark 端口、打开 progress/repark writer，具有 checkpoint14 与
repark receipt2 reader；不完整的显式装配在 Runtime begin 前拒绝。未开启新能力时，
新批次仍保留原明确拒绝，不借用同批次兄弟停车或首次任务停车。

新批次沿同一个 progress → repark 边界：完整投影审批/ToolJob、留存代际材料后，
复用原停车事务关闭物理 Worker、发布 Session pending、停车原 RunItem。两次提交仍
不是一个整体事务。初始 wait、root admission、正式逻辑 Attempt 不变；决定受理任务
继续绑定 root，批次资格由不可变 history、原生原件及实际停车 receipt 共同证明。

checkpoint14 保存原 initial_wait 和逐项 hash 链：旧同批次 progress1 保持原格式；
新 generation2 保存完整新 native/审批/batch、更新后的根模型账本、全部原工具材料、
事件与应用槽位。只能在上一批最后一个审批结果闭合后新增代际，不重排已分配序号。
新代际及其后同批次停车使用 receipt2；早期 receipt1 仍按其原代际只读核验。
最终 result/projection/application/assessment/settlement9–13 保留嵌套 history14，
旧 max13 reader 必须在领取前拒绝该嵌套格式，不能只看外层版本。

当前等待态、受理、claim、Runtime、结果与结算沿用原 reader/内核，不新增调度层。
reader 支持默认扩为 checkpoint14/repark2，所有 writer 默认值不变。发布离线格式
目录新增 controlled_case_materials；旧源码制品没有该导出时保留原目录，不改历史制品。
无 SQL schema 迁移，不自动迁移既有数据。

留存回复未知或停车事务回滚时，仅能显式读取/消费原代际材料；停车已提交但回复
丢失时只读 ACK，不得重跑图/工具/模型。取消 Python 等待仍不等于后台 SQL 停止。
真实本地框架/PG/Redis、HTTP fixture、故障注入及消费回归范围见实施记录§240；
main/CLI/Dispatcher审批生产装配、真实供应商/领域 Runner、独立强杀不由此获得验收。

#### 源码制品保留已提交 blob 原字节（§241）

源码导出使用有界 `git cat-file --batch` 读取已选择的已提交 blob，不使用可能执行
换行/export 转换的 `git archive`。依赖锁身份仍按原始字节计算，不归一化、不改
uv.lock、Git 配置或既有绑定。对象身份、长度和批次边界必须完整，否则拒绝导出。
旧制品读取/恢复格式不变；源码归档成功不等于依赖环境恢复或生产部署完成。
Windows 真实换行失败样本、原始 blob 红绿及发布消费验证见实施记录§241。

#### 显式装配的审批 producer Worker（§242）

**正式 writer 默认仍关闭；main/lifespan已安装原审批端口（§243-2）。** 在显式装配完整受控 Runtime、
Executor/continuation/repark、Session finalizer/Assessment/settlement 后，Dispatcher
的 `case_approval` 与 `case_execute` 复用同一个 `_handle_controlled_case`，而不是普通
message/approval_resume 循环。专用claim仍核原root/批次/双owner，能力默认值不变。

活跃审批执行必须显式具 claim/delivery/successor/result/finalization/assessment/
settlement/progress/repark能力及相应reader。Executor若配置默认capabilities，必须与本次
Dispatcher准入相同；没有默认值时只消费本次显式投递快照，不从端口装配获得权限。
新批次writer若显式启用，继续要求checkpoint14/repark2。所有
完整装配检查先于资源/owner；工具现场权限、原参数和批准范围仍由原治理执行边界核验。

审批资源准入在原双owner claim前，资源不足只保留queued原任务与原停车态，不调用
通用waiting_resource去撤销审批claim或创建空AgentAttempt。资源取得后使用原monitor
立即续租资源，control分支等待同一原claim返回后先刷新owner再执行；领取等待期间
的资源保活不授予图执行权。停车/结算提交即由原历史reader证明当前Task/Attempt返回。资源
退休、Redis PEL/heartbeat/ACK及取消未知回执继续用已有内核，不新增调度或重派层。

终态投递先走原repark/settlement ACK，不要求新执行writer或Executor在线；结算及
失租入口核验scope后的result9–13历史原件读取不受result创建开关影响。普通live
result load/freeze/read及投影入口仍要求result能力；未留存结果7/8/14仍受writer控制。
失租后progress读取使用完整原Worker journal（包含非returned的recovery_required），
不能截断成claimed/running/completed前缀，也不把保留材料等同已经停车/可继续图。
真实独立进程强杀、B运行期间受理A、单次工具效果/PEL及新批次故障窗见实施记录§242；
测试handler/HTTP仍为本地fixture，不是实际目标或供应商验收。

#### 受控执行贯穿同一投递能力快照（§243）

Dispatcher 把本次准入时捕获的不可变 capabilities 显式传给
`ControlledCaseRuntime.execute(..., capabilities=...)`，Runtime 再传给
`ControlledCaseExecutor.execute(..., capabilities=...)`。准备、begin、原生决定投递、
应用投影及事件排空后的停车/结算共用该对象，不在 await 后重新读取共享默认值。
没有 Dispatcher 的既有内部调用仅在入口捕获 Executor 默认能力一次；参数缺省
不新增 writer 权限。装配不完整或显式能力错配仍在资源/owner 前拒绝。

安装替换能力只影响后续投递；它不是在途停止命令。Session/owner/RunItem live
fence、权限、预算与未知效果检查不变。main/CLI沿§243-2复用此契约安装原端口，
HTTP专用受理仍待接入；端口可用不启用默认关闭的正式writer。

#### main/CLI 复用原审批与历史读取端口（§243-2）

main在同一Task store/FrameworkApprovalProjection上组装wait → submission →
continuation，Runtime/Executor与repark共用这些原对象。Executor不保存进程级默认
capabilities；现有CLI加载能力后仍只安装到Dispatcher，由投递局部值显式传到底。
Session finalizer、Assessment、唯一settlement及既有资源/owner monitor保持原入口。

`ControlledCaseSettlementRecovery(..., controlled_case_reader_factory=...)`按每次
调用的capabilities新建原ControlledCaseResultReader。main用标准库partial只绑定
原Task store/continuation，不绑定或改写capabilities；每个事务仍完整核原件。
既有固定`controlled_case_reader`保持兼容，两种配置互斥，不能隐式选择或覆盖。
工厂异常沿原结算拒绝日志传播，不获得新执行、投影或writer权限。

实际app lifespan及真实CLI空队列测试验证端口与默认关闭；真实本地审批/恢复测试
另外验证显式能力和历史读取。二者不等同main/CLI已执行正式case审批、HTTP受理、
真实供应商/领域Runner或E4部署验收；这些完整出口继续保留。

#### 正式审批回执的 HTTP 与前端契约（§243-3）

`POST /run-items/{item_id}/approval`兼容原`RunItemApprovalPending`及
`TestCaseResultRecord`的200响应；当专用服务返回已有`AgentTaskAccepted`时，
响应为202，OpenAPI同步声明。回执仅暴露原公共Task字段，不携带Worker输入或租约；
202表示决定已受理，不表示工具已执行或结果已保存。此处准备响应消费契约，
不单凭序列化测试宣称ExecutionService已接通专用ControlledCaseApprovalSubmission。

projects.api.ts使用同一响应联合类型。Session工作台正式审批消费返回值后，沿原
普通审批的同一决定投影、observed_at、读修订及事件去重链路合并，不覆盖并发兄弟
决定或较新终态；临时工具消息保持decision_submitted/未终结，等待真实执行结果。
项目运行详情收到Task回执时提示“审批决定已提交，等待执行结果”，保留原pending
和结果提示。实际HTTP受理事务、真实供应商/领域Runner及浏览器端到端验收另列。

#### 正式审批受理复用原事务（§244）

main把同一ControlledCaseApprovalSubmission安装给原continuation和Dispatcher，
TestRunExecutionService在旧run策略之前调用专用入口。按Item查持久case_execute
Task、原Attempt reservation与实际outbox；仅同时无正式Task及保留checkpoint时继续旧处理。
有正式Task或保留checkpoint却缺原件/冲突时可见拒绝，不按可变source标签退回
旧AgentCase或普通approval_resume。source仍受原完整批次校验，缺失不授予续跑。

Dispatcher在首await前捕获同一capabilities用于查源及决定受理，权限不足返回503，
日志保留defer_reason。查询只提供来源提示；原submit仍按Session/Case/owner锁序
核全套原件，复用同一outbox读取并在写决定前FOR SHARE复核原命令，防止查源后
原件丢失。决定/原journal/专用子Task/outbox/审计仍在原事务内原子提交；请求不领
执行lease、不进入Session长执行锁、不调图/工具。相同决定复用原Task，反向决定409。

公共FrameworkApprovalReadModel复用同一SQL快照及阶段投影读取有正式根Task的
case_approval，以原Typed admission/Task/输入/决定身份关联journal；原等待、执行、
应用及需复核阶段一致，协议形状/哈希异常只读显示recovery_required并记录日志，
不修复或重新执行。此公共读模型不提供权限或代替native完整性验证。

main/CLI仍不启用默认关闭的正式writer。HTTP本地真实事务/公共GET、独立实际
lifespan/CLI端口装配与其各自替身/环境证据范围见§244；正式初次admission、
实际main/CLI正式用例执行、真实供应商/领域Runner/对象存储及E3/E4另行验收。

#### 正式初次受理的 Session 原子提交与回执查回（§245-1）

`ControlledCaseAdmission.submit(..., new_session=...)`可接收服务端准备的空闲、
专用新Session草稿；调用前捕获深副本，在原Task/预算/outbox/Attempt事务内复用
现有create_session_in_transaction并保存唯一session.created事件。已有Session
不被覆盖或收养；只有完全匹配的原受理可以幂等返回。候选创建、预算或后续写入
失败时同事务回滚，不留下候选Session或第二套受理流程。省略参数保留原用法。

`find_receipt(item_id, lease_token=..., capabilities=...)`只查原受理，不准备新材料。
先按原Attempt/Task/outbox/输入/预算读取候选，检查显式格式/制品能力，再复用同一
受理核验内核及锁序，在receipt-only范围重核原件；原outbox须FOR SHARE保持一致。
候选后原件丢失时禁止进入首次写路径。它允许原身份在过期/取消后读取原回执，
不授予执行权、不新建Session/Task/owner、不重置结果或刷新预算/lease。

该端口为后续正式初次HTTP/Worker受理的前置，本节未安装新的上层路由或writer。
真实PG原子性、并发/回复丢失/漂移及受影响消费回归范围见§245-1；不等同正式
初次端到端、真实供应商/领域Runner或E3/E4验收。

#### 正式 LangGraph 的材料准备（§245-2）

现有`prepare_release_submission`与`FrameworkReleaseSubmissionLoader`增加显式
`runtime_kind`，默认为deepagents，固定使用原摘要上下文版本；只有服务端显式
选择langgraph时使用既有v2.0.0。调用方不能随意指定runtime版本。两者共用原
模型快照、预算和真实release安装核验，缺失/损坏制品沿原错误路径拒绝。
准备材料不授予case_execute或结算能力；Worker仍须通过原显式能力检查。

from_configuration仍只按原消息配置装配默认Deep Agents loader；此处未增加
正式用例配置、安装首次受理路由或开启任何writer。材料与原消息消费者的实际
验证范围见实施记录§245-2，上层首次受理与main/CLI正式执行继续单独验收。

#### 首次受理内部准备服务（§245-3）

`ControlledCaseSubmission.submit(item_id, lease_token=..., capabilities=...)`
先读经原Admission完整核验的回执；已提交重试不加载当前配置、来源或Skill，
且只读能力不因此获得执行权。首次调用须有显式case writer/格式能力和经既有
启动检查的running原RunItem。服务读取固定版本/原计划，准备未入库的专用
Session，沿同步输入编排、原release loader和Runtime.prepare_input冻结schema4，
最后由原Admission一次提交Session/Task/预算/outbox/Attempt。

父Session只提供既有可信偏好及environment/resource_scope/security_authorization
白名单；不捐赠历史消息、待审批或执行租约。材料/并发受理失败后只读回同原
回执，找不到则可见拒绝。取消不宣称线程事务已回滚。返回公共AgentTaskRecord，
冻结输入留在PG。该服务不启动RunItem、维护执行心跳、调用图/模型/工具或调度。

本节未安装main/ExecutionService/公开API，正式首次HTTP/CLI及领域验收仍待后续。

#### 正式首次准备的原启动回执（§246-1）

现有RunService/RunStore的`start_item(..., formal_initial=True)`仅为服务端正式
首次受理组合提供窄读范围，默认仍为false，公共RunItemLeaseRequest禁止该字段。
当材料加载失败而原条目已running时，显式调用可读回同一有效租约/Attempt、原
开始时间/worker/claimed-plan pin的启动事实；不重置条目或捐赠执行租约。

仅明确无固定环境、无执行checkpoint/正式reservation、无继承或结果的完整事实
可使用此范围。固定目标仍须原BusinessExecutionAdmission完整验证；普通旧Agent
及公开start继续原行为。两store共用纯事实规则，PG继续原锁序。读回原启动不等于
正式受理或执行权限，后续仍须原Admission和Worker双所有权检查。本节未安装新路由。

#### 正式首次受理的原 HTTP 消费链（§246-2）

原Dispatcher可显式安装ControlledCaseSubmission。ExecutionService在首await前
捕获同一端口/能力/新接入标志；先查经原Admission锁内核验的回执，已有原件不受
关闭新接入或当前材料不可用影响。没有原件时，按显式模式选择正式准备，已知旧
Agent checkpoint仍由旧处理验证；未知/继承状态不能因不合法而降级为旧业务结果。

正式新意图继续原start_item环境检查，仅服务端显式使用formal_initial；原心跳和
FIRST_COMPLETED/取消清理监护材料准备及受理。准备异常/defer在旧“业务结果完成”
分支之外传播，不伪造blocked/error结果。并发start或受理冲突后只读回同原受理。

new_turns_enabled仍控制新意图；原Admission在所有可能等待的来源/预算/owner锁、
数据库时钟/lease/deadline校验后、Task INSERT前核同一服务端谓词。候选Session、
事件、owner/预算与outbox同事务回滚；不重复检查SQL、不刷新捕获的能力，不中断
已经受理或在途执行。该谓词不进入Task wire或公共DTO。

`POST /run-items/{item_id}/execute`继续200返回原pending/result；正式公共回执为
202 AgentTaskAccepted，OpenAPI同步，权限/格式/关闭新接入的defer为503并记录原因。
回执的输入/租约不外露，父历史不成为正式输入。当前agent_web没有execute入口消费方，
已有审批使用同一AgentTaskAccepted类型。本节显式HTTP组合的真实PG/Redis/制品与
替身证据见§246-2；main默认装配、真实CLI任务、供应商/领域Runner及E3/E4另行验收。

#### 正式首次受理的 main 装配与独立策略（§246-3）

main现显式构造原ControlledCaseAdmission/Submission，使用同一Run/Case/Task stores、
SessionService和ControlledCaseRuntime，并安装到原Dispatcher/ExecutionService。
无策略时保留原件回执读取，不能从端口存在推定新意图或Worker执行权限。

`deep_agents.controlled_case_submission_policy`默认None；复用现有严格策略类型，
checkpoint_namespace、max_calls、max_tokens、deadline_seconds全部必填，未知字段拒绝。
嵌套环境变量前缀为`DEEP_AGENTS__CONTROLLED_CASE_SUBMISSION_POLICY__`。
可选整数`graph_input_reservation_version`缺省1，显式2选预算schema3；验证、估算边界及JSON环境配置同上消息策略，两个策略各自独立选择。原正式HTTP受理将完整预算与RunItem输入一起冻结，重复回执不重新选择规则。
显式配置必须已有enabled/checkpoint及完整release路径；启动仍先核真实安装制品。
原FrameworkReleaseSubmissionLoader配置工厂显式runtime_kind="langgraph"选此策略，
冻结同一registry/模式/预算，不读取或借用message_submission_policy；默认消息工厂
仍为deepagents。配置日志沿既有格式器公开固定runtime_kind诊断，不输出材料路径。

策略只装配材料来源，不开启任何controlled_case writer，也不改变new_turns_enabled。
所有正式writer工厂默认false，未有显式执行能力时按原契约可见defer；不因策略存在
打开生产路由或新增CLI执行权限。默认与显式策略的真实main/CLI装配证据、单元/替身
边界见§246-3；空队列CLI不等于正式任务执行、供应商/领域Runner或E3/E4通过。

#### 显式正式执行能力（§246-4）

`deep_agents.controlled_case_execution_enabled`默认false，嵌套环境变量为
`DEEP_AGENTS__CONTROLLED_CASE_EXECUTION_ENABLED`。显式true要求已开启checkpoint
运行时、工具治理及完整release配置；不能从材料策略存在或新接入开关推定执行权。
`from_artifact/from_release`继续只构造默认关闭的能力；配置预检先验证真实安装制品，
再通过同一不可变能力应用方法显式开启当前已实现的正式执行/审批/结算/恢复能力。
该方法逐项列举当前能力，不用反射自动授予未来字段，也不提升任何格式读者上界。

配置工厂在制品检查前深捕获配置；原CLI也在首await前捕获一次，配置及命令行制品
两入口采用同一规则。原Dispatcher按投递捕获该不可变能力，执行仍须原所有权、
格式、治理及唯一投影/结算契约；没有新增队列或调度层。

执行能力独立于`new_turns_enabled`和两个材料策略，故关闭新接入或缺新材料策略
仍可保留已有绑定的执行/恢复。此项为启动时能力配置，不是热取消或外部操作停止
回执；默认部署仍关闭，本次不改生产配置。显式能力的真实main/CLI装配与后续正式
Task执行证据须区分，空队列不能代替模型/资产/正式结果链路或E3/E4验收。

关闭新选路时记录 `deep_agent_new_turn_route_disabled`，带 `session_id`、`turn_id` 和 `recovery_reason=new_turn_admission_disabled`；这是路由决定，不是取消/停止回执。

#### 旧正式审批投递的仅结算准入（§258）

原 Dispatcher 对 `running` 的 `case_approval` 投递先经 Runtime 委派到已有
`observe_expired`，再交原 `ControlledCaseSettlementRecovery.ensure`。已持久为
`recovery_required` 的原投递直接复核准入原件，不再要求 executor 或失租观察写者。
此路径使用该投递已捕获的能力，不进入正常执行预检、资源领取或决定交付。失租观察
只记录旧物理 producer 的事实；后继准入独立核对原 Assessment、应用提交、原生
结果及谱系，不能从失租直接获得结算权。旧 running producer 的活租约／停止意图由原
observer 拒绝，缺原件或能力不兼容由对应原端口保留为可见等待；其他取消竞态仍需独立验收。

后继沿既有 `case_settle`／outbox 和 scoped Task 结算内核执行，原失败 Task／Attempt
保持原终态，不重进图／模型／工具／finalizer。重复原投递复核已有准入或结算原件，
不重置原任务。日志 `agent_case_settlement_admission_observed` 仅包含原 Task、后继
Task／状态及 Worker，`automatic_replay=false`；不把该日志当成领域结果或外部停止证明。

此接线保留原默认关闭的正式执行能力，没有新增生产路由或恢复调度层。正式 API／
独立 CLI、领域非空证据和故障样本的实际结果、未通过项及环境边界以实施记录 §258 为准。

#### 正式执行的模型可见工具证据（§246-5）

框架业务工具的新返回内容复用原`build_tool_message()`，同时提供业务`call_id`、
`job_id`及已结算Job的`output_reference`。原生`ToolMessage.tool_call_id`仍为provider
工具调用身份；正式回执的observations/outputs须引用content中的业务证据身份，
不能把provider ID当作Job引用。未结算或无Job时output_reference仍按共享规则为null。
模型只能使用实际收到的工具内容，不需要读取私有handler、数据库或投影artifact。

原模型消息字符串随原生checkpoint/投影材料保存；恢复继续读取原model_content和
runtime_message，不用当前序列化器重写历史、不新增provider别名恢复分支。此处不
改变任何owner、审批或结果结算权限；真实CLI与本地合成模型的证据边界见实施记录。

#### 返回事件集合的同事务投影（§246-6）

唯一Session finalizer将有冻结结果资产的返回事件集合交给
`SessionStore.append_projected_events`。PG在同一事务/cursor内读取并锁定一次原结果
来源，逐项复用原意图、完整实际行、回执校验和同一事件/序列/counter/outbox写者，
最后重新核对原owner及租约。任一项冲突或失租时整批回滚；已提交但ACK未知时，
后续仍须按原件核验，不能凭方法返回、事件ID或进程内缓存获得投影权限。

该端口只复用事务内锁定来源，原事件字符串、时间、关联字段及数据格式保留。
正常与恢复共用同一finalizer和规则，内存后端拒绝投影事务；不带冻结投影资产的
legacy路径仍使用原append_event。新插入事件仅在整批提交后进入既有派生热存储，
重复原件不增加事件计数或再次发布。正式结果的最终事务仍复核全部原分项。

日志沿既有格式记录event_count/inserted_count；异常/取消标记回执未知，保留原件
供后续核验，不自动重派模型或工具。此项没有开启生产执行能力或增加调度层。

正式审批历史读取（实施记录§326）同样只复用当前事务/cursor内已锁定的root。
每个predecessor仍读取并验证自己的admission、decision、Worker、native、投影和
repark receipt；结果retention只解析一次同一history，随后使用同一组已锁定材料。
后续事务重新读取全部原件，仍执行能力检查和末尾dual-owner／数据库时钟fence。
checkpoint、Assessment和completed字段不替代历史原件；没有跨事务缓存或新增恢复分支。

- `tests/test_framework_route_rollback.py`：配置、实际 Runtime 选路、绑定矩阵、在途调用、请求覆盖负例，以及真实 CLI/dispatcher 搭配替身队列的能力准入。main 的接线审计为静态 AST 检查，不替代完整 lifespan。
- `tests/test_framework_approval_runtime.py`：固定官方框架和真实隔离 PostgreSQL/Redis 下，关闭新接入后重建 Runtime，仍保留审批重放、后继、工具效果次数和原消息身份。该开关场景本身不是独立进程部署验收。
- `tests/test_deep_agent_runtime_adapter.py`：原无绑定 pilot 在途审批的批准、拒绝、范围改变与混合批次；官方框架、内存 saver、受控工具，不是实际 CLI 工具或供应商验收。
- `tests/test_agent_v2_worker_contract.py`、`test_runtime_binding_persistence.py`、`test_framework_task_control.py`、`test_framework_approval_recovery.py`：沿既有版本/绑定、停止和恢复契约回归；具体命令、实际结果及证据限制见实施记录 §106。

实现依据是当前 `src/application/runtime/runtime_service.py`、`src/main.py`、`src/cli/run_agent_v2_worker.py` 和 `src/runtime/framework_worker_capabilities.py`。不新增调度层，不把路由权限当成外部执行停止证明。

## Runner journal 快照的恢复边界（§390–391）

维护命令 `src.cli.framework_runner_backup dump --journal ... --archive ... --reference ...` 使用SQLite只读连接和
[Python 3.11 Connection.backup](https://docs.python.org/3.11/library/sqlite3.html#sqlite3.Connection.backup)生成提交快照。
WAL是数据库事实的一部分，不能只复制主文件或用stat稳定证明完整。备份仅在私有staging中生成独立SQLite文件、
核验完整性并将快照SHA/大小写入原schema-1 ZIP；源journal的模式、WAL和Runner锁不主动改变。
快照的物理字节可与源主文件不同，验收必须重新打开恢复库并核对原assignment、execution ID、报告和pending poll。

独立恢复CLI通过manifest的`runner_archive`与`--runner-destination-root`选择显式目标，先预检再按
`runner_journal/<源文件名>`创建副本，既有冲突拒绝；不会自动把副本切换为某个在线Runner的state_file。
恢复后的Runner仍使用原journal规则：已知报告可补交，未知execution留待review，不因备份恢复重新执行。
所有文件恢复成功日志使用`created_count`／`existing_count`，避免INFO级别撞上LogRecord保留属性而误报失败。

单个SQLite快照不证明与服务端JSON、PG/MySQL、Redis、RustFS处在同一分布式恢复点；仍须部署级共同停写、
冻结保留期和目标映射，再完成历史审批及双制品恢复演练。当前真实五类介质测试的模型与工具是受控样本，
不代表真实供应商／领域Runner或E4通过。

## Runner local artifact closure (v4 H12 / §395)

Runner state/journal 中的 `FrameworkRunnerArtifactReference` 也属于恢复闭包：当显式 local root
观察为 `present` 且 SHA/大小完整时，维护者可用 `framework_runner_backup dump --artifact-inventory`
把引用的本地字节加入同一 Runner ZIP。成员只保存安全文件名、artifact_id、SHA/大小，不保存绝对路径；
manifest v2 若 inventory 含 present Runner local artifact，必须同时绑定 Runner archive。
恢复 preflight/写入复用 inventory 冻结原 path，要求 `--runner-destination-root` 覆盖该路径，
并按 artifact_id 绑定 archive 成员；无完整引用、重复身份、basename/摘要漂移或父路径冲突均在写入前拒绝。
没有 inventory 的旧 state/journal archive 行为保持不变。该路径仍是维护侧闭包，不改变在线 Runner
状态切换、未知执行查询或重派权限，也不提供跨主机 rebase。
restore CLI 同样显式接收 `--artifact-inventory`；目标 root 必须覆盖冻结原 path，越界在 preflight 拒绝。

## 本地 ToolArtifact 原路径恢复（§392）

带 database inventory 的 manifest 使用冻结的 `local_file_references` 绑定 ZIP 中每个 artifact 的
ID、SHA/大小和源文件名。对象 writer 将路径一致且观察完整的 present 本地文件交给 local ZIP，
不尝试经 RustFS 读取；manifest 仍强制配对本地归档，缺失/越界/不可读引用不会被静默排除。
无本地观察的旧 closure 对象入口保持严格拒绝。

统一恢复的 `preflight.local_files` 和实际写入使用同一解析：恢复 inventory 原 path，且只允许
落在显式 `--local-file-destination-root` 内。整组核对目标/父路径及字节冲突后再写入，保留
同字节重放；不修改 PG 行或正式下载规则。无 inventory 的历史 manifest 继续原 staging 布局。
ZIP schema 保持1；不新增生产执行权、默认路由或调度层。

原绝对路径要求目标主机具有该授权路径；相对路径要求相同工作目录语义。本能力没有提供跨主机
rebase、在线文件切换或跨存储事务。共同停写、目标映射、保留期及双制品 E4 仍保留为独立出口。

## 共享计时的只读观察（实施记录 §681–682）

从 `Agent_Server` 使用当前固定 Python 环境运行：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m src.cli.runtime_clock_observations `
  --output <既有专用目录中的新文件.jsonl> --duration-seconds 30 --interval-seconds .05 --tolerance-ms 100
```

命令沿原 Settings 连接 Redis 与 PostgreSQL，仅使用 `TIME` 和 `clock_timestamp()` 取样。
§1195 起每次 PostgreSQL 读取各用一个显式只读事务，写文件和等待下个样本前归还连接，
避免跨样本持有事务阻塞检查点并发建索引。每个样本保留完整宿主 monotonic 请求区间、宿主墙上时间和两服务原时间；
原 JSONL 逐条落盘，后续读取失败仍保留已采样原件，错误以类型显式返回。
原文件或 `.summary.json` 同伴已存在时拒绝覆盖。

摘要用相邻完整请求区间给出服务时间增量的上下界，超出上下界及显式容差才记录 forward/backward
观察；网络耗时包含在不确定区间内。100ms 是本命令的观察容差，不是项目发布阈值。
`scope=read_only_clock_observations`，成功退出只表示报告已生成；无异常也只描述该采样窗口，
单点没有比较，不证明时钟健康。不得从异常直接推断哪个组件调时，也不得由报告决定重派、
绕过 fence 或关闭历史失败。此命令不写任何服务数据、时钟源、tick/freq、校时配置或租约，
不接入现有部署 preflight 或应用路由；更改共享主机时间设置仍需相应授权。

## 同一主机的兼容队列共享（实施记录 §683）

`orchestration.compatibility_runner_catalog_mode` 默认 `single_process`，保留历史启动时
将既有 assigned 任务转为 recovery_required 的语义。显式 `shared_local` 用于 API 和独立
Worker 共同访问**同一台主机、本地文件系统、同一 data_dir**的既有兼容目录。
配置环境变量为 `ORCHESTRATION__COMPATIBILITY_RUNNER_CATALOG_MODE=shared_local`。
此项仅选择目录并发访问方式，不启用模式路由、Worker 或外部目标执行。

共享模式复用原 `runner_state.json` schema 1 与所有报告/派发/执行权规则。每个原服务方法
进入现有锁边界时，先取得 SQLite `BEGIN EXCLUSIVE` 本地进程锁，再重新读取原 JSON；
同一锁一直覆盖原方法的读、校验和原子替换。等待锁在线程中执行，有界超时和取消均显式传播，
强杀释放操作系统持有的锁。`runner_state.lock.sqlite3` 只是无业务表的锁文件，不是第二份
任务存储或备份来源。原目录备份与还原仍针对 JSON 和实际引用工件。

另一个服务进程加入无法证明 Runner 已中断，因此共享模式初始化/重读不重写 assigned 状态；
原 Runner 心跳超时、未知效果核查、手工重派及 journal 规则继续生效。已观察目录后来缺失、
损坏或写入失败时显式拒绝，不能用进程旧副本覆盖原件。

启用前须先排空并停止访问该目录的旧模式进程，再以一致模式启动全部参与者；两种模式不可
混用。网络共享文件系统、不同主机、多副本部署和旧进程在线滚动切换不由这个本地锁支持，
仍需单独设计和验收。未修改实际配置，未授权任何生产默认切换。

## 显式交付原 running review 的已知结果（实施记录 §687）

普通 Runner `--once`／常驻循环继续保留 review；`--reconcile-only` 仍仅核对原任务快照，
不修改本地阶段、不上传、不报告。维护者确定要继续交付某个原 assignment 时，可显式运行：

```powershell
E:\MiniConda3\envs\Agent\python.exe -X utf8 -m src.application.compatibility.runner_client `
  --base-url <原服务地址> --runner-id <原Runner身份> --state-file <原SQLite文件> `
  --recover-mode-assignment <原assignment_id>
```

此入口必须使用既有持久journal，且指定entry恰为`review / execution_running`。
缺entry、其它review原因或其它阶段在网络调用前拒绝。它不清空review、不重派任务，
不从最新executor配置获得执行权限。操作只重新注册/心跳原Runner，沿现有唯一原execution
查询与严格原材料校验读取结果；只有当前assignment/任务定义/原结果绑定均一致且返回
available时，才先持久化原报告投影，再复用普通路径的幂等上传、原报告fence与ACK。
未知/冲突继续保留review原因，格式错误或服务错误显式失败，不以fallback执行补齐结果。

本次命令只处理指定assignment，不poll、不执行mode calls、不处理其它entry。
查证后assignment改变仍由原上传/报告fence拒绝。若在已保存executed／uploading_idempotent／
report_ready后中断，沿既有`--once`恢复规则处理其保存阶段；这些阶段不重新进入本显式review
入口。报告/Runner完成不代表领域通过；原Verification/正式用例裁决保持独立。
此命令不会给原`recovery_required`或已换assignment的服务器任务授予交付权限，也不是未知
外部副作用的人工豁免或自动重试开关。

## native running 期间的正式查询（实施记录 §688）

正式图的 `get_dispatch_result` 只消费原派发已绑定的模式证据。native Job 尚在 running、
terminal UPDATE 未提交时，即使原输出观察已有 HTTP 响应，也只能返回 running、
not_assessed 和 API not_run/mode_result_unbound；零断言不能被模型的 passed 覆盖。
该次正式图可结算为 blocked，随后原结果的完成或 Runner 交付不改写它已保存的查询、
Verification 和正式结果。继续测试须使用新运行身份。

本机并发验收使用原 main 首次准备的 ToolJob schema，随后冷 Worker 显式设置既有
`database.postgres_preinitialized_components=["tool_jobs"]`，通过原只读 readiness 后运行。
这复用现有维护／运行分离；automatic 模式仍会执行原 CREATE INDEX IF NOT EXISTS，
实际可等待在途 UPDATE 的关系锁。本项没有改变生产默认配置，也不代表其它组件、
全部部署权限或 E4 已验收。

ToolJob 的普通心跳仍只更新 running 行。心跳与原终态／暂停提交竞争后，CAS 返回空值
时，原监督器只读核对同一 Job；已结束或等待审批／资源／子任务则记录
`tool_job_heartbeat_stopped` 并停止该监督器，不更改原行或扩大执行权限。真缺行、
未解释的 queued／running／resume_requested／retry_requested 拒绝，以及传输／读取
错误仍记录 `tool_job_heartbeat_failed`。该区分处理的是生命周期事实，不把所有空值当作
成功，也不让已结束操作重新 running。

## 原 API 中断与兼容结果查询（实施记录 §689）

API 重启本身不授予 Runner 执行或交付权限。原模式结果及引用已原子绑定时，冷进程
继续校验同 assignment 的原证据，沿唯一 journal/query/交付链恢复；已完成的 native
操作不得重发。若 API 在 native 终态／模式结果绑定前中断，即使已有输出观察，原查询
仍只能 unknown/execution_running，冷 journal 保留 review，不从裸输出拼造模式结果。

本机验收显式启用 shared_local，且只重启自有隔离 API／Runner；未完成窗口还确认
被杀 API 的精确阻塞 PG 后端已经退出，防止以进程退出误称 SQL 已停止。原 native
running 状态、mode reference 和已保存观察保持，不重置为 queued、不自动报告。
这不代表任意外部写操作可重试、所有 ToolJob 超时状态不变或跨主机恢复已验收。

## 原生暂停续接的应用提交与 ACK（实施记录 §924）

`manual_resume` 的应用事务提交早于 message stage 的 `projected` ACK。
同一有效 owner 重入时，只要持久 stage 已包含 `application_projection_commit`，
就经现有 `load_committed_projection` 校验原 commit、结果身份和 owner，再经
`projected_pause_resume` 幂等补 ACK，返回原结果。此路径不重新进入 Runtime 或
finalizer，也不要求最新快照仍为旧的 paused 快照。`projected` 缺 commit 或原 commit
冲突仍由原读者拒绝。此契约仅证明同 owner 的提交后 ACK 空窗，新 owner 失租恢复
仍需单独的恢复准入证明；生产路由与 capability 发布条件仍按原门控制。

实施记录 §925 补齐了已提交结果的失租准入：原 `manual_resume` 已以
`execution_owner_expired` 进入终态且其 owner/Session 无活动租约时，原恢复短事务
校验精确 commit 的 task/attempt/epoch、原件和谱系；若 stage ACK 尚缺，则与既有
`settlement_only` 后继及 outbox 一起原子提交。事务失败时 ACK/后继均回滚。
这只确认已存在的应用提交，不调用 Runtime/finalizer、不改变旧任务终态；缺失或冲突的
commit 不授予该资格。应用 commit 之前的暂停续接失租仍不在此权限内。

§926 在本机隔离 PG19/Redis 下验证上述 commit→ACK 窗口的真实 Worker 强杀：
原投递由新进程重领并发布后继，另一新进程只结算；旧 task 保持失租终态、原 commit
与官方 saver 的 checkpoint tuple 不变。模型使用固定 SDK 本地替身；此证据不等于
真实供应商、自然短租约失效、跨主机或应用 commit 前的恢复验收。

§927 先提供 stage35／`pause_finalizing` 的格式读者：显式绑定原暂停 task/attempt/epoch
及 RuntimeResultAsset 的 source/execution/model/result 摘要。stage34 及更旧 reader
应在读取 stage35 前 defer；未更新的 release 继续保留原格式。该格式暂未由任何
恢复准入 writer 生成，现有 claim 不授予它 finalizer 权限。应用 commit 前的完整
finalization 后继须等原结果谱系读者、claim 和唯一 finalizer 消费完成后另行验收。

§928 在 §927 读者前置之后接通 `pause_finalizing` 准入：原暂停续接 owner 已失租且
RuntimeResultAsset 已冻结、应用 commit 尚缺时，原恢复短事务绑定原 pause task、
attempt/epoch、结果与 source/execution/model 摘要，原子发布 stage35、后继与 outbox。
存在 pending Turn 时必须精确匹配原暂停快照的 binding、turn 和 native pause；claim
重新验证该事实，漂移不获得新 attempt。后继只读取原结果身份并进入既有唯一 finalizer，
不重进 Runtime、模型或工具；再次失租沿同一谱系续接，旧任务终态和原结果不重写。
stage34 reader 在 claim 前 defer。已有应用 commit 继续走 settlement_only；缺原结果
或不相符的暂停事实不授予 finalization 权限。本步隔离服务与模拟失租证据不替代该新增
commit 前窗口的独立进程强杀、真实供应商、跨主机或 H07 全矩阵验收。

§929 补齐上述冻结结果→应用 commit 窗口的本机独立 Worker 强杀：收到原冻结资产、
尚未进入真实 finalizer 时阻塞并 kill；冷进程重领原 PEL 后只发布恢复后继，另一冷进程
只补唯一 finalizer。模型总调用1、finalizer总调用1，原 RuntimeResultAsset 与官方 saver
完整 checkpoint tuple 不变，旧任务保持失租终态，最终 PEL 清空。固定模型为本地替身；
租约撤销仍由测试 fixture 执行，此证据不关闭自然时钟 H07、资产冻结前空窗或跨主机门。

§930 为资产前窗口先提供 stage36／`pause_resume_graph_inputs` 兼容读者。该材料使用
原 pause task/attempt/epoch、已分配的 projection identity 和本次 invocation 初始状态，
并精确保留初始 GraphInput 的其余字段。读者校验末尾 `turn.resumed` 的原 snapshot、
checkpoint、interrupt 和 `native_checkpoint` 边界；stage35 reader 提前 defer。
该读者交付时尚无 writer 或资产前自动封存权限，不把可读准备资产等同完整恢复。

§931 接通执行前 writer：Session 将原 pause owner 的 `on_graph_input` 交给 Runtime；
Runtime 保留初始 GraphInput 的拓扑字段，以本次 projection identity/initial state 形成
新的 prepared 资产，先经原 owner/stage 锁持久化，再绑定 checkpoint sink 并进入图。
同 task 的准备资产只允许精确重入，已完成 source 不可改写。正常结果读取同一 invocation
准备；终态规则在此次执行前按冻结拓扑及实际续接 stage 准备，避免 DA-E1 规则误用于
DA-E4 续接。checkpoint 前缀绑定本次资产摘要/owner/offset；原初始 GraphInput 不覆盖。
历史缺 invocation 准备的记录继续保留原格式读取，不因此获得资产前封存资格。

§932 在 invocation preparation 已持久化、原 RuntimeResultAsset 仍缺失且 pause owner
失租时，恢复准入可返回只读 `RuntimeCheckpointSource`，并绑定 pause continuation 的
task/attempt/epoch；事务不创建 message successor、不改变 stage、不执行图或模型。后续
native source reader 必须读取 `pause_resume_graph_inputs[task_id]` 的本次准备，而非旧
原始 GraphInput；只有读取并二次核对原件后，才可沿既有 `_seal_original` 生成资产和
`finalizing` 后继。该读者/封存消费尚未完成，当前格式不自动授予封存权限。

§933 的 source reader 消费只允许 `manual_resume` 使用同 task 的
`pause_resume_graph_inputs` preparation，并重新校验 pause link 的 task/attempt/epoch；
缺少该 preparation 时直接进入对账，不回退到原始 GraphInput。这样 source-only 读取与
结果资产 freeze 使用同一 invocation identity，普通消息和已有 commit/settlement 路径
继续复用各自原件规则。

§934 source reader 消费已收紧：`_prepared_graph_input` 对 `manual_resume` 必须解析
`pause_resume_graph_inputs[task_id]`，并由 pause link 校验 task/attempt/epoch；缺失或
漂移直接进入 recovery-required。结果资产 freeze、用户消息校验和 source-only 重建
因此共享本次 invocation 的 identity、初始状态和 GraphInput 摘要，不会以原始 pause
GraphInput 作为恢复时 fallback。native 终态读取后的 `_seal_original` 仍待独立验收。

§936 的 pause source reader 不再把 continuation 的 input payload 与原始 message 输入
做普通 `_same_input` 比较；它校验 root parent、project/user-message identity、pause
link predecessor 和本次准备资产。这样 manual_resume 的合法输入包装不会被误判为原消息
漂移，同时仍拒绝 foreign root 或 link 谱系。

§937 已在真实官方 saver checkpoint 上验证 source-only native read：恢复完成的正常
pause Worker 暂存结果后，测试事务临时移除 RuntimeResultAsset、application commit、
Memory/observation 派生项，把 stage 恢复到 stage36/runtime_submitted；
`FrameworkRuntimeResults.read_completed_message` 读取同一 task 的原生 checkpoint、
event completion 和 pause invocation preparation，成功重建原 snapshot/user message，
finally 恢复原 stage。该验证不执行模型、工具或 finalizer 写入。

§938 进一步验证同一 source read 返回材料在 expired owner 事务中被消费：测试将
manual_resume task/owner 置为 `execution_owner_expired`，清理模拟 asset-gap 的应用
snapshot/终态事件，调用 `ensure_framework_message_recovery`；旧 stage36 preparation
与 native result 经 `_seal_original` 原子生成 RuntimeResultAsset，并发布
`pause_finalizing` successor。测试 finally 恢复原 task/owner/stage，未改变共享服务。

§939 在同一 source-seal 样本上 relay `pause_finalizing` successor 到新 Worker；该 Worker
禁止 Runtime execute/resume、模型和工具，只消费既有 finalizer。successor 完成、stage
projected，checkpoint 未被重写，说明 source seal 后的后继可以沿现有冷 Worker/finalizer
链完成应用投影。

§942 在 pause RuntimeResult callback 入口和出口记录结构化 task/binding/control-state
及 `asset_frozen`，用于区分 native event completion、资产冻结和 finalizer 阶段；日志
只提供可观测性，不扩大执行权限。

实施记录 §951 对 stage36 增加资产写入前的真实 OS 强杀验收：生产
`FrameworkRuntimeResults.freeze` 入口前由测试屏障等待，确认 native checkpoint 已完成、
invocation preparation 已存而 RuntimeResultAsset/应用 commit 均不存在，再 kill Worker。
冷 Worker fixture 按正式 main 的装配补齐 `open_native_reader`；原 delivery 只读原生终态并
沿唯一 seal/finalizer 发布及消费后继，不重入 Runtime。测试精确比较恢复结果与只读原件、
checkpoint tuple、model/tool ledger 摘要，模型总调用1，finalizer总调用1。该证据使用共享
bigdata-major PG19/pgvector0.8.7、Redis8.12/RediSearch2.10.20，模型为本地替身，失租仍由
fixture 撤销；不替代 H07 自然短租约、跨主机或连续多次暂停验收。

§952 补齐连续两次原生暂停的资产前恢复：首次续接在模型返回后于 after_model 持久暂停，
第二次续接完成同一原图并在 freeze 前强杀。事件边界取本次 preparation 末尾 turn.resumed，
与 saver 的 invocation_event_offset 共用规则，source 投影只消费已验证的本次事件后缀。
pause 链的第一项锚定消息恢复位置，最新 pause owner 作为恢复 producer；直接前驱仍由
require_pause_resume_link 校验，根消息由 origin_task_id/input/budget/project 校验。格式读取、
恢复准入及后继 claim 共用该锚点，不把每次 pause 的直接 parent 强制当成根消息。
本机两次暂停/第二次资产前强杀的证据不开放当前仍受限的 framework pause API，亦不关闭
H07、跨主机、任意次数/审批混合暂停及整个 H10。

实施记录 §953 在原 `/sessions/{id}/pause` 加入默认关闭的
`DEEP_AGENTS__PAUSE_REQUESTS_ENABLED=false`。开启仅接收运行中 interactive message/manual_resume
的持久暂停请求，且必须已有兼容的 prepared native pause v1 图和有效 owner；不改变旧图拓扑，
不撤销 owner，也不取消 in-flight 模型/工具。Dispatcher 的原持久 probe 在操作完成后的安全
节点读取 pause_requested，原图保存 native checkpoint 后由既有 Worker finally 释放临时资源。
重复暂停保留第一条请求和审计，排队输入、失租、旧图及原件损坏返回冲突。

§1181–1184 的动态子图暂停使用独立写入开关 `DEEP_AGENTS__SUBAGENT_PAUSE_ENABLED=false`。
先部署能读取 Stage61 的兼容 Worker，再为需要该能力的新回合启用。只有同时允许暂停请求、
使用只读文件系统和认知子代理，且具备相应 Deep Agents 执行能力的准备阶段才会冻结
`framework_subagent_pause_version=1`。客户端上下文不能选择版本。已经暂停的回合在关闭写入
后仍按原图继续。v3 暂停位置同时绑定父任务和子图检查点，人工继续前重新核验两级原件。
Stage60 Worker 延后领取。Stage61 的 v8 失租恢复证明仍独立延后，不会自动代替用户继续。

§1186 的 Stage62 用于已接受用户暂停、尚未到达安全点就失租的普通消息。在允许此类
恢复前先部署兼容读者。原消息的 `runtime.pause_requested` 审计通过
`runtime_source_transition` 保存控制字段更新前后完整输入的摘要。具备既有原生待办证明的
`native_continuing` 后继在同一事务继承暂停请求及理由，用 `pause_request_sha256` 绑定
含原 attempt 的审计原件。旧事件缺少证明、来源变化或后继暂停字段漂移时保留对账，不重发。
仅结算和仅投影后继不继承执行意图。普通失租继续直接读取冻结的 GraphInput 和已确认事件，
安全点停车后仍须显式 `/resume`。Stage61 及更早读者应延后领取。此路径不消费 v8 子图中断。

§1188 只在原图冻结子图暂停能力、父子检查点和已确认回调相符、模型及工具原件通过复核后，
由同一个适配器投影器重建 `domain_originals.native_pause_result`。v8 摘要覆盖全部原生消息。
该材料只供核对，不能凭它发布执行任务、提交应用暂停或消费中断。普通工具中断不产生用户暂停材料。

§1189 的 Stage63 允许既有 `message_recover` 在子图已持久暂停、应用尚未写出暂停事件时补写暂停。
须先部署 Stage63 读者。Stage62 及更早的 Worker 延后领取。Stage61/62 中预留的 v8 仍不获得接管资格。
准入和领取均核验原暂停请求、原始消息、冻结图、模型账本、工具及父子检查点；再次失租时仍须匹配
首次受理的完整审计摘要。只有 v8 与该审计同时成立，才由现有暂停投影器和 Session 收尾流程
补写事件与快照。该路径不构建业务工具、不调用模型、不提交图命令。仍由用户显式继续。
已有部分暂停事件、多个活动子图或原件冲突的情况仍需对账。此变更不启用生产开关。

§1191 中，单次同步复核只在同一游标、物理连接、检查点 schema、来源和冻结输入下复用
只读图结构及读者。两轮模型原件核验共用一个对象客户端，退出即关闭。检查点、回调、账本和
对象内容每轮都重读。接管仍依赖原租约自然到期、原件复核及新的合法 owner，租期与心跳不变。

§1192 的 Stage64 扩展到原消息 Worker 在子图暂停回调之后已确认一至三条图事件的情况。
先部署 Stage64 读者，最高 Stage63 的 Worker 在领取前延后。原事件必须依次为
`runtime.pause_applied`、图层 `turn.paused`、`runtime.resumable_snapshot_saved` 的连续前缀。
按原生暂停位置、原冻结输入和同一投影规则重建并核对内容，v8 摘要和签发记录绑定整段原行引用。
已写的事件保留原身份和时间，仅追加缺项。最后一条只说明快照已准备，实际持久化仍走 Session
收尾事务。无应用事件继续使用 Stage63。乱序、重复、来源或签发原件漂移均不授予恢复权。
若接管者又写入新事件后失租，不能以新摘要替代首次授权材料。此路径本身不消费原生中断。

§1193 的 Stage65 为正式 Session 输入提交保留 `source_manifest.submission_source`。
部署顺序为先安装含该材料定义的读者，再允许新版 Session 写者处理新消息。最高 Stage64
的 Worker 领取前延后。原生子图暂停拓扑仍要求 Stage61，消息阶段另受输入材料版本约束。

每次提交冲突后重新取得 Session，绑定写入前的 `before_sha256` 与原编排输入摘要，再将
服务端投影用户消息、模式、模型和控制信息后的 `after_sha256` 与 GraphInput 冻结事务中
重读的 Session 对照。普通恢复核对提交后摘要。若已受理暂停，暂停审计还须从这个摘要开始，
终点须等于当前完整输入。前后任一点漂移均拒绝。已有阶段保留原读取规则，不回填历史摘要。
合成测试中直接冻结图而未经过 Session 输入提交的路径沿用原格式，不能据其推断完整 Worker 已通过。

§1194 的 Stage66 仅在已签发的 v8 暂停事件引用被接管进程扩展后使用。先部署 Stage66 读者，
最高 Stage65 的 Worker 延后领取。没有新增事件的再次失租沿用原阶段。旧链保留原始来源，
不会为旧消息生成提交摘要。正式 Stage65 输入的提交证明仍由原 v8 来源摘要绑定。

原生回调仍归原进程。每次接管只能在已核对的前缀后追加同一投影器的下一项。读取时按签发边界
分别核对实际失租任务、原前任、领取事件、attempt、worker、owner epoch 及顺序。每次都用当前
完整原件和各自的事件边界重新计算历史 v8 摘要。领取时还要求最新引用和摘要完全匹配。
不接受缺失的接管者身份、被改写的历史或额外回调。模型账本冲突进入消息对账分支。接管只补
未确认的暂停投影，继续执行仍需用户显式提交。此格式不改变租约或生产开关。

原 `/resume` 从服务端 snapshot/paused owner/predecessor 只读提取 binding 和原 trace/project/run
scope，投递已有 v2 manual_resume；该读者不授予执行权，原准入事务重新核对所有 snapshot、
pending/native interrupt、输入和 owner 并原子写 task/Outbox。客户端不能指定恢复 owner 或
替换谱系。关闭新暂停开关不阻止已持久暂停的 v2 继续；legacy resume 继续使用原 v1 入口。
生产配置未开启该开关；内部公共路由测试不等同发布/E4、跨主机、审批或正式用例暂停验收。

§954 的 `/resume` 先按 Session 与原 client_request_id（未提供时为 request_id）读取已提交
回执，再为新请求获取当前暂停点。相同输入返回原任务的当前状态，即使 Worker 已领取、
已完成或原任务为 recovery_required；不把后继 completed 改写到原任务。相同键的不同
reason/source 或原 reference/binding/parent/hash 漂移返回409。v1/v2读取、准入和v2领取共用
原哈希规则，没有更换已保存摘要或重置终态。查询miss不赋予执行权；若并发获胜者使当前
暂停点推进，只再次读取该请求回执，未找到时保留原准入错误。新请求仍通过原事务准入，
旧键不会恢复新的暂停点，不增加任务、Outbox、事件、图/模型调用。

§955 把连续暂停/资产前强杀样本升级为同机独立API进程：spawn重建正式Session routes、
Dispatcher和PG task/session store，随机loopback端口通过PID/readiness核验；API的Runtime
执行/继续入口被显式禁止。第一个API提交pause后正常停止，另一个新API在新pause开关关闭
时读取原件并受理resume，含运行中和结算后重复请求。各冷Worker仍走原SDK/PG saver与Redis
交付，完整原生tuple、模型调用数、旧终态和无写入断言保留。该fixture关闭应用lifespan，
不是生产main启动、认证中间件或跨主机验收；不开放生产能力。

§956 新增 `natural_before_asset`，在原消息已持久暂停、首次续接尚未领取时，为该测试的
所有冷Worker配置2秒Turn/资源租约。测试工厂现与main一致，把配置的Turn租约传给
SessionService；不再被默认120秒心跳续长。连续第二次暂停恢复的freeze前OS强杀后，只读
等待原expires_at及Redis TTL自然到期，不调用人工expire、短续期或写到期时间；原任务
由既有claim记录recovery_required，后续source/finalizer完成，模型仍总调用1。自然到期后
及后继完成后，旧owner的checkpoint与pending writes均拒绝，原native tuple及旧终态不变。
只覆盖该同机、受控模型的自然失租窗口，不关闭第二次失租/并发新输入、跨主机或完整H07。
共享环境30秒只读CLI观察仍捕获同一窗口PG/Redis约162ms前跳；不把目标绿测当时钟修复。

§957 在同一natural参数继续验证第二次失租：首个pause_finalizing后继已领取并加载原资产，
在真正调用finalizer前被OS kill；第二次2秒PG/Redis租约自然到期后，原PEL交付由冷Worker
经既有ensure产生下一pause_finalizing后继。两次旧任务均保持原recovery_required终态，
第二后继完成；Runtime执行入口在所有恢复Worker中被禁止。原资产和native tuple全等，
模型总调用1、实际finalizer总调用2（首次暂停及最终完成）、turn.completed唯一。
两次旧owner在各自失租后和最终完成后均不能写checkpoint/pending writes。测试共用自然
到期观察/回收helper，不新增产品恢复规则；跨主机、并发新输入和时钟首因仍待。

§958 将同一双重自然失租样本与独立API新输入组合：首后继finalizer阻塞期间，两次并发
HTTP messages以同一client_message_id只生成一个legacy排队任务/用户消息；第二次失租前后
均由原claim拒绝越过旧pending框架Turn。最终恢复保留原输入对象、queued/context_eligible
标记和无关偏好，详情仍可见该队列。旧回答按冻结资产身份及原应用UTC规范比较全部字段，
不再假定最后一条消息必为旧回答；新消息保持原顺序。旧Turn结算后原Outbox交付新任务，
原claim可领取；旧owner迟到checkpoint/pending writes不改变新任务。该步只证明新任务到
领取，不冒充它执行完成；独立API未装release准入，不能扩大为公共v2新Turn验收。

§959 继续该混合队列样本：原Outbox的legacy消息由现有独立Agent Worker实际领取/执行/
finalize/finish并ACK，原用户消息身份只出现一次，转为completed/context_eligible=true；
最新快照和control.last_turn_id属于该新Turn，旧回答按原asset全字段保留。随后按原
Outbox envelope逐个重投manual_resume、失租message_recover及最终completed后继到v2队列，
三个冷Worker均只消费原终态/回执，不进Runtime/finalizer；Session、最新snapshot、所有
任务/事件和原stage均全等。重建第三个API后的旧resume重试返回旧recovery_required回执
与最新legacy Session，不回写旧状态。legacy Runtime为既有本地替身，该步不代替真实模型
与新release-backed框架Turn的H08完整上下文/签名验收。

§960 补一条release-backed公共受理到独立Worker的H08链：原配置loader受理首个v2.3
框架Turn，完成后公共legacy入口受理中间输入，由冷Worker实际执行项目原StateGraph；
该Turn不改原native transcript。相同release的新binding再经原loader/Outbox受理，由
第二个冷Worker重建正式Deep Agents/PromptAssembly/Context并执行。实际官方Chat SDK的
第二框架请求包含原框架历史、legacy两条消息、当前输入各一次，冻结覆盖身份与业务消息
对应；新Turn重读当前项目/Skill原件，前Turn冻结资产/预算不变。API为真实ASGI路由，
模型端点/检索/模型配置store为本地受控输入，PG/Redis及两个图/Worker为真实；不把该
Chat组合扩大为四协议签名、真实供应商、独立生产API启动或跨主机E3/E4验收。

§961 将同一release-backed公共准入/真实legacy图/冷框架Worker链扩展到Responses、
Anthropic Messages与Gemini GenerateContent，保留原9个准入参数及Chat跨Turn参数身份。
每种协议按其原生messages/input/contents及assistant/model角色逐条比较两个历史回答，
并保留原生前缀、业务覆盖身份、当前输入恰好一次、原预算/资产不变的完整断言。
Responses响应及output item使用独立消息身份，避免固定fixture ID触发add_messages合并。
模型报文来自固定官方SDK到本机合成端点；这组文本历史组合不扩大为工具签名、真实供应商、
MySQL配置store、独立生产API或E3/E4验收。继续复用bigdata-major的PG19/pgvector0.8.7及
Redis/RediSearch，未创建/拉取容器或改动共享配置。

§962 新增四协议external_v3_tools_rebuild组合：首个框架Turn经正式治理桥执行一次本地
safe/knowledge fixture工具，真实ToolJob及工具业务展示消息入库，再接同一legacy与冷框架
Worker链。后续实际SDK报文保留唯一原生工具调用/结果配对，Anthropic thinking签名和Gemini
thoughtSignature逐字段相等；应用ToolMessage artifact不泄漏到provider。首root两次模型调用
20 tokens，后root一次10 tokens；原ToolJob所有字段/attempt、原预算、原stage/任务不变。
工具展示消息仍完整保留并核对原Job完成时间；对话锚点沿正式历史规则排除此展示角色，
原生ToolMessage及完整前缀始终比较，不把展示正文重复拼入模型历史。Chat仅工具调用的
content:null按本机固定SDK格式核对；消息身份不依赖工具展示与回答的时间排序。
该组合使用受控只读handler与本机合成模型响应，不代替真实供应商签名、待审批批次、
独立生产API或跨主机验收，也没有改变项目权限/投影/排序/恢复实现。

§964 复验当前通用审批 recovery 的两个真实独立Worker强杀窗口：approved-after_native
与 denied-after_applied 均经原 reconciliation/successor/finalizer 链一次完成，分别保留
执行效果或拒绝投影。该证据是A2-3/P0前置门，不等同§963 release-backed四协议审批强杀；
后者仍需在同一发布制品/legacy/cold Worker拓扑中单独验收。

§963 将同一release-backed四协议链扩展到双工具原生审批：首轮同时提出 A/B 两个
inspect_value 调用，公共审批接口先批准 B、再拒绝 A；两次决定分别进入真实 v2
Outbox 与独立冷 Worker。批准 B 后 A 仍为 pending，B 只执行一次；拒绝 A 后才形成
completed Session 和闭合 transcript。审批 continuation 复用生产
`FrameworkApprovalContinuation`、原 checkpoint、ToolJob/receipt/journal 和唯一
projection/finalizer，没有为发布测试新增调度或恢复分支。
四种 wire 均按 provider 原生 checkpoint 检查 A/B 调用与 ToolMessage/tool result
配对；Responses 的 function_call 独立项、Chat 的 content:null、Anthropic/Gemini
响应签名与请求边界按固定 SDK 实际格式处理。闭合后再复用 legacy 夹层和后续冷框架
Worker，业务 history 只在原规则下导入，审批 ToolJob 不重复执行。仅使用本机受控
handler/合成模型响应，继续复用bigdata-major，不创建/拉取容器。

§965 在同一release-backed审批链区分两个真实OS强杀窗口：approval task已claim但未进入
Session执行时，Job/receipt仍未执行，原reconciliation可签发approval_recover；工具handler
已经开始但未返回时，Job保持running，reconciliation必须以recovery_required拒绝自动续跑。
两个窗口分别保留测试参数，不以移动强杀位置替代未知效果验收。reconciliation和允许的
successor都经过原Outbox、RedisTaskWorker及独立冷Worker；消费证据核对实际task/operation
和PID，父进程只做观察、OS终止及测试租约处理。Redis记录fixture实际效果次数，未知效果的
重复终态投递不得新建successor或重复调用工具；安全续接仍核对checkpoint全部原生messages
与发布档案相等，并继续原legacy夹层/后续框架Turn。PG过期使用显式零秒续租测试手段，
Redis资源按原TTL自然到期/reaper回收，不把此组合称为PG自然失租或未知外部效果已撤销。

§966 的release-backed审批结果资产空窗位于A拒绝后、原图闭合与事件封存后、结果资产freeze
之前；B获批而A仍等待不属于该终态窗口。测试自有Worker在freeze入口保留真实结果比较oracle
后被OS终止；恢复只读取原持久材料，不能消费oracle。冷reconciler签发application_finalization
窄证明，后继复用唯一finalizer；两种冷进程都禁止图、模型、工具投影、Verification及编排再执行。
重建资产必须与原结果和Verification完整相等，ToolJob/receipt/根预算不变，最后经既有legacy
夹层进入新框架Turn。该测试拓扑仍使用受控模型/工具端口，不授权生产路由或替代供应商验收。

§967 在现有bigdata-major服务执行原四存储恢复CLI测试，不要求新建服务容器。测试新建空库
通过`tests.postgres_test_database`显式继承连接源库的encoding/datcollate/datctype，不能假设
template0与业务源库相同；UUID归属、AUTOCOMMIT、成功创建标志及清理由原fixture负责。
此测试规则不修改共享模板、client_encoding或SQLAlchemy解码。声明的PG/MySQL/Redis、
对象字节与Runner journal恢复后，原B结果/receipt保持，原待审批A才可继续；重复投递不得
重做已完成效果。该验收是测试自有producer停写与UUID材料闭包，不代表全部署quiescence、
独立安装双制品、正式供应商或生产切换已通过。

§968 的受限Redis测试profile统一以`orchestration.resource_lease_namespace`派生原有五类
资源键（lease、fencing、quota limits/usage、cleanup inventory），SDK、manifest和formal
restore共用同一规则。不能从任务stream前缀推导资源范围，也不能写死默认qa；命令白名单、
observer只读及外域拒绝保留。真实Redis目标已证明配置namespace可配额/领取/续租/释放，
旧全局和外域key的HSET经DRYRUN拒绝、SCAN仍拒绝。正式独立manifest的最终正向结果仍待
后续运行；当前跨层probe暴露的repark兼容能力分类错误另列出口，不计为绿色。

§969 同步两个独立main/CLI probe的能力分类：与配置合同一致，16个正式执行available字段
按profile全开或全关，两个repark兼容字段分别明确保持False。不是忽略False或启用历史writer。
当前真实prepared-main/双Worker及case default/configured/execution装配通过，受限Redis
runtime/observer撤权保持；该结果是装配/生命周期合同，不替代尚待复验的独立formal业务恢复。

§972 先部署审批暂停的message-stage37读者：首个pause_resumes前驱若来自原
approval_graph_inputs，快照身份取该调用预留的projection identity，而不是初始message
identity。仍复用原审批codec、binding、pause拓扑和整个snapshot链检查；缺材料/漂移/旧36
格式拒绝。schema与worker reader上限同步37，旧stage可读；尚无生产者写37、公共审批
pause/resume准入仍未开放，读者前置不构成执行/补投影权。真实官方图目标采用受控pause
probe，只证明A/B效果各一次、已应用回执与before_model持久暂停可供格式读取，不代表
公共API、独立Worker或兄弟待审批并存暂停已验收。

§973 在新Turn原始prepared GraphInput中冻结`framework_approval_pause_version=1`：
由既有`deep_agents.pause_requests_enabled`服务端配置捕获，清除请求context中的同名输入；
配对initial_state.context_bundle标记，要求原生pause v1和message-stage37。审批continuation
保留原标记，后续配置变化不能升降级原Turn；历史未标记资产保持原格式下限，旧36 reader
不能消费新37。source-only原生reader识别该非拓扑资格字段；审批材料与原始输入的标记
必须一致。此步仅冻结继续资格，不开放公共审批pause/resume，不修改既有release binding、
任务/决定或投影；公共准入、claim、原调用来源及失租恢复消费者须先共同验证。

§974 完成首个公共审批暂停闭环：仅当正在运行的`approval_resume`任务对应新Turn
冻结的`framework_approval_pause_version=1`、原生pause拓扑和审批GraphInput时，
`/pause`才记录持久请求；message/manual_resume继续使用原准入。审批工具完成后进入
`before_model`原生checkpoint，资源释放，`/resume`从审批调用身份读取同一快照并完成
唯一继续；重复resume按原idempotency返回，不新增工具/审批决定。claim、owner、
snapshot、message-stage和原调用绑定均在事务内复核。旧/未标记审批输入仍拒绝。
该闭环尚未覆盖兄弟审批并存、冷Worker/OS强杀后公共恢复及个人操作者身份。


§990 审批暂停的结果资产后强杀沿同一个message stage主链定位侧分支，
pause_resume_origin_input验证首个审批调用的冻结材料；恢复仍只能以原资产
发布pause_finalizing，复用唯一finalizer。原任务不重领、不重置；晚到原任务及
已完成后继只确认既有事实。真实Outbox/独立Worker强杀、finalizer及ACK-only
已验收；资产前空窗、连续暂停、个人身份及H07不据此宣称通过。


§991 审批/消息暂停快照均须与原projection identity的created_at相同，
按现有ensure_utc_datetime归一UTC后严格比较；审批来源没有时间豁免。
时间漂移拒绝不写入pause link，合法UTC表达继续执行。


§992 新审批暂停的执行消费与原生恢复共用pause_resume_origin_input，
首次invocation冻结invocation_source_task_id并升message-stage38；来源必须为
首个pause前驱的原审批准备。38 reader随制品schemas一同归档，旧37 Worker
在领取前defer。无来源标记的历史pause准备仍按初始message拓扑原样读取，
不补标记/重写资产；同task已冻结invocation优先消费其确切原资产。普通
message暂停保持原36格式。生产开关不变，正式发布仍须按v4发布门执行。


§993 manual_resume终态的source-only reader可携带已应用审批工具原件；
必须通过原审批准备、决定/交付/应用回执及ToolJob认证，普通消息仍不能
冒用审批准备，pending_approvals非空仍拒绝。审批与暂停读者共用材料认证
与唯一投影；认证材料参与native I/O前后及封存事务的原件复核。回执漂移
拒绝不写资产，不invoke图/模型/工具。真实资产前OS强杀、全结果oracle、
冷finalizer与迟到ACK-only已验收；不代表全部暂停时序或v4发布门通过。


§994 连续审批暂停领取按原消息身份、首个paused调用来源与当前paused
前驱分别复核，不能要求已等待审批的原消息又变成paused。原消息digest/
user message始终检查，trace对冻结ExecutionRequest；审批及其后继请求
保留各自原trace。原审批attempt/decision准备、两次checkpoint与关闭新
暂停后的既存继续资格均复核，复用同一原输入resolver和既有调度。
真实两个独立Worker只调用一次模型，原工具/回执不重做，迟到resume幂等。


§995 个人人工身份采用用户选定的本项目凭据。OPERATOR_CREDENTIALS
由服务端逐人配置摘要/subject/权限/启用及UTC期限；默认空，原秘密不入配置。
中央Bearer认证产生不可变operator_principal，客户端actor/X-Actor-Id不能
替代它，共享Bearer不产生个人身份。api.access与framework.approvals.adjudicate
分别判定，权限依赖重新检查期限。GET /auth/me只回本人身份/权限并禁止缓存；
不回摘要。Vite/Electron保留显式个人凭据，包括无效凭据交后端拒绝，不能
回退共享身份。未发放真实密钥/启用配置/开放裁决；正式裁决须后续绑定
原工具/观察/决定及该服务端principal的原子审计事务，当前仍不得重发未知操作。

§1036产品验收补充（保留上文历史状态）：中央个人鉴权、原观察摘要与正式裁决现已通过
本机完整工作台/真实HTTP/PG链路。用自建临时个人身份，按用户最新说明不发放真实人员凭据；
现有开发配置仍保持个人凭据空，不把测试身份写入正式配置。裁决只把原响应丢失操作按失败结案，
不产生Runner成功结果，原未知POST不重发。冷启动在Vue Router isReady后挂载，原会话URL不创建
无关Session；任务池报告入口保留，另有打开原会话入口。卡片在视口内可滚动，提交/换会话清除
个人凭据。正式部署启用仍须按原个人摘要/权限/期限配置及发布门验收，不自动开放新Turn路由。
