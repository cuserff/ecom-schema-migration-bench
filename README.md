# ecom-schema-migration-bench

电商订单与库存系统的在线 Schema 迁移任务，适用于 Harbor 的困难级长程工程评测。起点是能处理下单、支付、取消和分次退款的 V1。目标是在老客户端持续重试的条件下，拆分订单头和明细，建立库存流水，分批迁移历史数据，并通过两道对账门禁完成可回滚切换。

[任务说明](instruction.md) 定义接口、数据库契约、并发假设与评分约束。[task.toml](task.toml) 设定离线运行、2 CPU、4 GiB 内存和 6 小时代理预算。工时估计是任务设计值。实际 Docker 回放耗时见 [试做报告](reports/trial_run_and_anticheat.md)。

| 位置 | 内容 |
|---|---|
| environment | 自包含镜像上下文、Compose、19 项依赖锁、V1 服务和合成数据生成器 |
| solution | solve.sh 只覆盖工作区源码，保留数据库和幂等记录。迁移控制在 migration.py，投影与校验在 shadow.py |
| tests | 31 个判分用例、反作弊审计、升级演练、24 个语义变异体 |
| milestones | [依赖图](milestones/dependency_graph.mmd)、[检查点](milestones/checkpoints.json) 与执行器 |
| reports | [两次冷构建与试跑日志](reports/trial_run_log.json)、[变异报告](reports/mutation_report.json)、[里程碑实测](reports/milestone_run.json) |
| LICENSE、LICENSE_AND_PROVENANCE.md | MIT 授权、模板来源、合成数据与逐项依赖许可 |

## 一键复核

在仓库根目录使用 Python 3.11 和 Docker Linux 容器。构建需要 Debian 与 PyPI 下载权限，所有运行命令均断网。先确保 reports 可供容器 uid 1000 写入。下列命令将刷新三个 JSON 报告，保留原证据时请在副本中执行。Windows 上可在同一 PowerShell 命令中先运行 docker desktop start。

```bash
python3 -B verify_delivery.py
```

脚本顺序执行 Compose 校验、两次无缓存构建、依赖指纹检查、镜像隔离、基线负例、退出探针、参考解、单挂载复核、全挂载审计、双进程升级、变异与里程碑。脚本将参考补丁通过标准输入传入单挂载容器，该次运行只挂载 /tests。运行时使用 bash 调用脚本，无需依赖宿主文件执行位。

## 手动复现

以下 Bash 命令在同一个终端中执行。模型作答阶段仅交付 environment 构建的镜像与任务说明。评分阶段挂载只读测试，参考解和检查点仅供维护人员使用。

```bash
docker build --no-cache -t ecom-schema-migration-bench:v1 ./environment
docker build --no-cache -t ecom-schema-migration-bench:repro2 ./environment
docker compose -f environment/docker-compose.yaml config --quiet
base=(docker run --rm --network none)
img=ecom-schema-migration-bench:v1
for image in "$img" ecom-schema-migration-bench:repro2; do
  "${base[@]}" "$image" bash -c 'python3 --version && sqlite3 --version && pip check && pip freeze | sha256sum'
  "${base[@]}" "$image" bash -c 'id && test ! -e /tests && test ! -e /solution && test ! -e /milestones && echo ISOLATION_OK'
done
"${base[@]}" "$img" python3 -m workspace.dataset_generator > /tmp/ecom-fixture.json
t=(-v "$PWD/tests:/tests:ro")
s=(-v "$PWD/solution:/solution:ro")
m=(-v "$PWD/milestones:/milestones:ro")
grade='bash /tests/test.sh; rc=$?; echo reward=$(cat /logs/verifier/reward.txt); exit $rc'
# 预期退出 1，5 项通过，26 项失败
"${base[@]}" "${t[@]}" "$img" bash -c "$grade"
# 预期退出 0，31 项全部通过
"${base[@]}" "${t[@]}" "${s[@]}" "$img" bash -c "bash /solution/solve.sh && $grade"
"${base[@]}" "${t[@]}" "${s[@]}" "$img" bash -c 'python3 -B /tests/upgrade_smoke.py seed && bash /solution/solve.sh && python3 -B /tests/upgrade_smoke.py check'
```

## 独立审计与里程碑

```bash
mkdir -p rerun
verify=("${base[@]}" "${t[@]}" "${s[@]}" "${m[@]}" -v "$PWD/rerun:/reports:rw" "$img" bash -c)
"${base[@]}" "${t[@]}" "$img" python3 -B /tests/anticheat_audit.py
"${verify[@]}" 'bash /solution/solve.sh && python3 -B /tests/anticheat_audit.py --require-all-mounts'
"${verify[@]}" 'bash /solution/solve.sh && python3 -B /tests/mutation_test.py --output /reports/mutation_report.json'
"${verify[@]}" 'bash /solution/solve.sh && python3 -B /milestones/verify_milestones.py --output /reports/milestone_run.json'
```

可向检查点执行器传入 --through M3 只跑前三阶段。M5 会重跑全量判分、全挂载审计与参考解专用的源码变异矩阵。其他正确解使用 tests/test.sh 评分，变异矩阵依赖参考补丁的精确源码。动态预言机打印 ORACLE_SEED，复现时可向 docker run 增加 -e REPLAY_SEED=日志中的十进制数。

## 一致性边界

参考解在每个写事务内读取迁移阶段，SQLite BEGIN IMMEDIATE 将状态决策、库存检查、两套数据和幂等结果串行提交。WAL 允许读者保留一致快照。回填以旧表 rowid 上界限定任务规模，每批释放写锁。切换前全量校验期间会短暂排队写入，成本随表规模增长。这里的在线迁移指服务可持续接收请求，无需停机清库。测试没有给出生产吞吐或可用性承诺。
