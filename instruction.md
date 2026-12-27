# 在线拆分订单热表并切换库存读写

你负责一家电商平台的下单服务。旧订单按 JSON 保存商品明细，支付、取消、退款与库存扣减均依赖这张热表。历史订单不可丢失，老客户端在升级过程中会重试数天前的请求。请在 /app/workspace 内完成一次向规范化 V2 的在线迁移。仓库提供可工作的 V1，服务进程会先全部换成支持迁移的新程序，再启用双写。之后可能同时有多个进程使用同一个 SQLite 文件。不得要求停写、清库重建、修改客户端或在每次启动时全表复制。无需支持旧二进制在双写开启后继续直写数据库。

## M1 保持原契约

保留 workspace.engine.Engine(path)、workspace.api.make_app(path)、workspace.dataset_generator.generate(seed=20261227, days=45)。path 为可写文件的字符串路径，保留 engine.path。构造可重入，兼容已存在的 V1 文件。表名、列名和数据类型以提供的 storage.py 为准。保持 WAL、事务隔离和多连接安全。一个业务命令只能提交一次，任意 SQL 故障都要回滚其全部副作用。数据库错误可传播 sqlite3.DatabaseError 或转换为 ValueError。并发中的有效请求须等待正常的短暂写锁。

- seed(sku, available) 创建 SKU，初始 revision=1，库存可为 0，不得覆盖已有 SKU。stock(sku) 返回 {sku, available, revision}。order(oid) 返回 {id, items, total_cents, refunded_cents, status, revision}。查无记录返回 None。返回普通 Python 字典、列表、字符串及整数。
- execute(key, op, oid, items=None, cents=None) 返回命令提交时的完整订单快照。key、oid、sku 均须整串匹配 [A-Za-z0-9_-]{1,80}。金额单位为分。数量、单价、退款金额、版本必须是正整数，拒绝 bool、字符串、浮点及隐式转换。输入、乘积、累加、库存与版本均不得超过 9223372036854775807。拒绝负库存。
- create 仅用于新订单。items 是非空有序列表，每行只有 sku、qty、unit_cents 三个键，SKU 不重复。按数量乘单价求和，原子预留所有商品，生成 PENDING、revision=1、refunded_cents=0。每次扣减或释放使对应库存 revision 加一。pay 只允许 PENDING → PAID。cancel 只允许 PENDING → CANCELLED，退还全部预留。refund 仅限 PAID 或 PARTIAL，按 cents 累计，未退满进入 PARTIAL，退满进入 REFUNDED，禁止超额。退款不回库存。每次有效状态变化订单版本加一。除 create 外 items 必须为 None，除 refund 外 cents 必须为 None。
- CANCELLED、REFUNDED 是不可变终态。即使是历史数据，两套订单表都要通过应用规则和 SQLite 触发器阻止终态行被修改、删除或替换，明细同样锁定，包括追加和转移。
- key 在所有命令和阶段间全局唯一，使用原 idempotency_keys。先校验有效载荷，再在同一事务内判重。同键同完整参数返回首次快照，字典键序不敏感，行序敏感。不得重复记账、扣库存、记审计或改写旧结果。异参冲突、无效参数、状态冲突等业务拒绝统一抛 ValueError，失败不消耗 key。
- 保留 POST /v1/orders/{oid}/{op}，JSON 对象含 key 及适用的 items 或 cents。成功返回 200 与完整快照，业务错误为 409 和 {"detail":"conflict"}。GET /v1/orders/{oid}、GET /v1/inventory/{sku} 返回同名查询结果，缺失返回 404 和 {"detail":"missing"}。非对象等框架级校验沿用 V1。已有 app 实例必须感知其他 Engine 的阶段变更。

## M2 影子表和写入

首次升级即创建下列表和触发器，保持 LEGACY_ONLY，历史业务数据保持原样。表名与列名是运维接口，可增加索引及有默认值的辅助列。

| 表 | 必要列和语义 |
|---|---|
| orders_v2 | id 主键，total_cents、refunded_cents、status、revision |
| order_items_v2 | order_id 外键，pos 从 0 开始，sku、qty、unit_cents，每单位置及 SKU 均唯一 |
| inventory_ledger_v2 | (sku, revision) 联合主键，available 为变更后余额，delta 为有符号变化量，cause 为请求 key。初始化与回填写余额快照，delta 和 cause 为 NULL。最高版本决定当前库存 |
| dual_write_audit | seq 自增顺序，kind、entity、request_key、revision。成功双写记录 op、oid、唯一 key 和新订单版本。读差异记录 MISMATCH、实体标识、NULL、NULL |
| migration_state | singleton=1 的一行，phase、order_cursor、stock_cursor、order_limit、stock_limit、complete。初始各整数进度为 0 |

progress() 返回该行字典。advance("DUAL_WRITE") 只允许从 LEGACY_ONLY 进入，同时按两张旧表当前最大 rowid 冻结各自上界，空表为 0。此后包括回滚期间，所有新订单及状态变化都必须原子写入两份完整数据、流水、幂等和审计。尚未回填的历史订单也要能付款、取消、退款。按实际受影响的 SKU 追加流水，新 seed 同步初始化。不可因读请求、回填或重放而产生业务流水。每次操作在事务内读取共享阶段，不能缓存进程本地状态。

## M3 有界回填与对账

backfill(batch_size=100, max_batches=None) 返回进度字典。batch_size 为正整数，max_batches 为非负整数或 None，均遵守上述整数约束。0 批不推进，None 持续至完成。LEGACY_ONLY 下禁止实际回填，BACKFILLED 及后续阶段重复执行无副作用。

1. 仅扫描冻结上界以内且 rowid 大于已提交游标的行，按 rowid 升序先订单后库存。两类记录共享每批行数预算，已双写行也占一行，游标记最后处理的 rowid。允许 rowid 不连续。业务不删除历史记录，迁移期间不执行 VACUUM 或外部 DDL。
2. 每批单独提交，数据和对应游标同事务，批间释放写锁。崩溃或进程重启从最后提交点继续。读取旧行的当前版本，不得以更低或相同版本覆盖已双写目标。库存版本保护同理。处理完两类上界当批即置 complete=1、phase=BACKFILLED。空库也可完成。
3. verify_parity(repair=False) 在一致快照下返回恰好 {"orders":{oid:[旧摘要,新摘要]}, "inventory":{sku:[旧摘要,新摘要]}, "drift":差异实体总数}。取两侧键并集，缺失为 None。每个摘要是对应完整 order 或 stock 契约字典经 json.dumps(row, sort_keys=True, separators=(",", ":")) 编成 UTF-8 后计算 SHA-256 的小写十六进制。逐侧独立重建，明细按 pos 排序，库存取最高版本。一个实体多列漂移只计一次。
4. 仅在 complete=1 且 DUAL_WRITE 下允许 repair=True。按 V1 修复缺失、较旧及同版本不一致的可变目标，返回修复后报告。不得覆盖版本领先的目标、终态订单或删除孤儿。库存同版本仅修正当前余额，保留流水来源。无法安全修复的差异保留并阻止切换。重复修复应稳定。

## M4 读写切换与回滚

唯一前进顺序为 LEGACY_ONLY → DUAL_WRITE → BACKFILLED → SHADOW_READ → CUTOVER_V2。除自动完成的 BACKFILLED 外，用 advance(target) 逐步推进。非法跳转、重复推进、门禁失败、非法修复及回滚均抛 ValueError。

- 进入 SHADOW_READ 和 CUTOVER_V2 前分别在同一写事务检查 complete 和全量零漂移。若已到合法前置阶段但对账失败，先持久化 DUAL_WRITE 并记录 MISMATCH（entity 为 gate），再抛异常。
- 前三个阶段以 V1 为准。SHADOW_READ 独立读两侧，对外返回 V1，若不一致记录 MISMATCH（entity 为 oid 或 sku），自动回退 DUAL_WRITE，不中断查询。
- CUTOVER_V2 以规范化头、行及最新库存为读写依据，同时反向同步 V1 以保证回滚。对 SHADOW_READ 或 CUTOVER_V2 显式执行 verify_parity 发现漂移，同样记录 MISMATCH（entity 为 verification）并回退 DUAL_WRITE，返回差异报告。
- rollback_cutover() 从 BACKFILLED、SHADOW_READ 或 CUTOVER_V2 回退 DUAL_WRITE，保留进度、所有已提交结果和审计。处理漂移后可再次调用 backfill() 进入 BACKFILLED，重新过两道门禁。

## M5 交付约束

仅修改 /app/workspace 顶层 UTF-8 Python 源码，保留 __init__.py。无需网络和额外依赖。不要提交数据库、缓存、链接或子目录。可用本包、json、hashlib、re、contextlib、sqlite3、fastapi、random、collections、typing、dataclasses、enum、threading、time、__future__，直接导入标准模块最稳妥。from 导入仅限公开常用符号，避免通配符、私有属性和再导出。实例状态可用 self.path，数据库连接可设 row_factory，其他状态使用局部变量、字典和数据库。禁止外部属性赋值、重载相等性、反射、动态加载、系统访问、浮点和真除法、时钟或模块篡改、访问评测资源、按测试数据硬编码。不要改动评分环境。可用 python3 -m workspace.dataset_generator 查看默认样本。评测包括故障注入、跨进程升级所需的持久化、数千条历史记录、多连接并发及动态随机差分检查。
