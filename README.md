# Kubernetes 备份恢复服务（控制器 / 子资源归主、幂等重试、冲突隔离）

把一份 Kubernetes 备份里的控制器（属主）和它们的子资源恢复到“新集群”。
服务用 **FastAPI** 接收同一命名空间的对象 JSON，按属主关系拓扑恢复：
先拿到属主在目标集群的**新 UID**，再创建子资源并把 `ownerReferences.uid`
改写成新 UID。

内置一个**持久化的本地模拟目标集群**：创建对象时签发新 UID，可注入
“创建已落库、回执丢失”故障。所有工单、对象状态、新 UID 和模拟目标数据都在
SQLite（Compose 中为挂载卷 `/data/restore.db`），**重启不丢、可继续恢复**。

---

## 1. 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 **http://localhost:8000/docs** ，所有接口都能在 Swagger UI 里直接
“Try it out”提交和查询。健康检查：<http://localhost:8000/healthz>。

### 本地 Python（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python scripts/e2e_check.py        # 真机 uvicorn + 重启 + 全链路断言
python -m pytest tests/ -q        # 18 个单元/接口测试
```

数据库路径由 `RESTORE_DB_PATH` 控制，默认 `./data/restore.db`，
Compose 固定为 `/data/restore.db`（命名卷 `restore-data`）。

---

## 2. 在 `/docs` 里三分钟验证两个重点

页面：`POST /api/restore-jobs` → Try it out，请求体下拉框自带三个示例。

### A. 丢回执 → 重试原单认回对象

1. 选择示例 **`lost-receipt-demo`**（单号 `restore-demo-0001`，其中对
   `ReplicaSet/web-7d9f6b8c5` 注入一次“丢回执”），Execute。
   - 工单状态 `incomplete`；
   - ReplicaSet = `receipt_lost`（目标其实已创建，UID 已签发但调用方没收到）；
   - Pod = `waiting_owner`（属主 UID 未确认，绝不提前创建）；
   - Deployment、ConfigMap 等独立分支 = `created`。
2. 调用 **`POST /api/restore-jobs/restore-demo-0001/retry`**。
   - ReplicaSet 变成 **`adopted`** 并补回真实新 UID，`attempts` 仍为 `1`
     （只创建过一次，重试没有重复创建）；
   - Pod 随后 `created`，其 `ownerReferences[0].uid` 等于 ReplicaSet 的新 UID。
3. `GET /api/restore-jobs/restore-demo-0001` 按单号查每个对象的状态/新 UID；
   `GET /api/target/objects?namespace=shop` 查看目标侧完整对象和改写结果。

等价 curl（仓库自带示例文件）：

```bash
curl -s -X POST localhost:8000/api/restore-jobs \
  -H 'Content-Type: application/json' \
  --data @examples/restore-request-demo.json | python -m json.tool

curl -s -X POST localhost:8000/api/restore-jobs/restore-demo-0001/retry \
  | python -m json.tool
```

### B. 同类同名“来自别处” → 冲突并跳过该对象及其后代

1. `POST /api/target/objects`，用示例 **foreign**（或
   `examples/foreign-object.json`）种入一个外来的
   `ConfigMap/shared-config`（UID `foreign-fixed-uid`）。
2. `POST /api/restore-jobs` 选择 **`collision-demo`**
   （单号 `restore-collision-0001`：`shared-config → shared-child`，
   外加独立的 `independent-config`）。
   - `shared-config` = **`conflict`**，信息含目标侧现有 UID/来源；
   - `shared-child` = **`skipped_conflict`**（后代整棵跳过，不落目标）；
   - `independent-config` = `created`，独立分支照常恢复；
   - 工单状态 `completed_with_conflicts`。

```bash
curl -s -X POST localhost:8000/api/target/objects \
  -H 'Content-Type: application/json' --data @examples/foreign-object.json
curl -s -X POST localhost:8000/api/restore-jobs \
  -H 'Content-Type: application/json' --data @examples/collision-request.json
```

### C. 用错备份 → 按单号撤回，并按属主引用保留仍被依赖的对象

最省事的 /docs 路径（一键造场景）：

1. 打开 **`POST /api/demo/withdrawal-scenario`**（demo 分组）→ **Execute**。
   服务会开一张唯一单号 `withdraw-demo-xxxxxxxxxxxx` 的单子，恢复
   `Deployment/app → ReplicaSet/app-rs → Pod/app-pod` 链、`Secret/db-credentials`、
   `ConfigMap/base-config`，并让 `ConfigMap/lost-config` 丢一次回执（目标其实已建成）；
   随后种入 3 个**单外对象**，用改写后的真实新 UID 建立 ownerReference：
   - `ConfigMap/extra-direct` 直接属主指向 `Deployment/app`；
   - `ConfigMap/ext-top → ConfigMap/ext-base → Secret/db-credentials` 是一条
     “单外 → 单外 → 本单”的属主链。
   响应里直接给出 `job_id`、`preview`（预计删 4 / 保留 2 属主 / 3 阻挡对象）和下一步路径。
2. 复制 `job_id`，打开 **`POST /api/restore-jobs/{job_id}/withdraw`** →
   Try it out，粘入单号，Execute（无请求体）。
   - 工单变 **`withdrawn`**；
   - `withdrawal.deleted_uids` 含 4 个 UID：`app-rs`、`app-pod`、`base-config`，
     以及**丢了回执但按目标来源查到并删除的 `lost-config` 真实 UID**；
   - `retained_owners` 保留 **`Deployment/app`、`Secret/db-credentials`**
     （各带 `blocked_by` 与 `reference_paths`）；RS/Pod 虽是 Deployment 的后代也照删
     ——保留不向下传播；
   - `blocking_objects` 列出 `extra-direct`、`ext-base`、`ext-top`
     （各带 `blocks`），即“阻挡清理的对象”。
3. 用 **`GET /api/restore-jobs/{job_id}/withdrawal`** 按单号随时查
   `deleted_uids / retained_owners / blocking_objects`；
   `GET /api/restore-jobs/{job_id}` 的顶层和 `withdrawal` 字段里也带同样三份结果。
4. `GET /api/target/objects?namespace=wd-xxxxxxxx` 只剩 **5** 个对象：
   2 个保留的本单属主 + 3 个单外对象。
5. 再点 **`POST .../retry`**、重交原单或重启容器：单子始终 `withdrawn`，
   已删对象**不会被重建**。

也可以先 **`GET /api/restore-jobs/{job_id}/withdrawal/preview`** 只分析不执行；
最终删留以点下 `POST .../withdraw` 提交瞬间重新分析的现存引用为准。

手工构造“单外依赖”也很简单：正常恢复后 `GET` 单号拿到某对象的 `target_uid`，
再 `POST /api/target/objects` 种一个带
`metadata.ownerReferences[].uid = <target_uid>` 的对象即可。

---

## 3. HTTP 接口

| 方法 & 路径 | 作用 |
| --- | --- |
| `POST /api/restore-jobs` | 提交恢复单（可自带 `job_id` 单号；同单同体重放等同重试，异重体 409） |
| `GET /api/restore-jobs` | 单号列表 + 状态计数 |
| `GET /api/restore-jobs/{job_id}` | **按单号查各对象状态、属主键、新 UID、尝试次数、说明** |
| `POST /api/restore-jobs/{job_id}/retry` | 重试/继续原单（幂等对账） |
| **`POST /api/restore-jobs/{job_id}/withdraw`** | **按单号撤回**：删本单来源对象，保留单外对象及其属主链仍依赖的本单属主；正在恢复返回 409；删对象+停用单原子生效 |
| **`GET /api/restore-jobs/{job_id}/withdrawal`** | **按单号查 `deleted_uids`、`retained_owners`（含 `blocked_by`/路径）、`blocking_objects`**；未撤回时 404 并在 `detail.preview` 给实时分析 |
| `GET /api/restore-jobs/{job_id}/withdrawal/preview` | 撤回前演练：只做引用分析，不删不停用 |
| `POST /api/demo/withdrawal-scenario` | 一键造好“丢回执 + 3 个单外依赖”的撤回演示场景（/docs 可见） |
| `POST /api/restore` | 宽松入口：单个 K8s 对象 / 对象数组 / `v1/List` / 标准信封 |
| `GET /api/target/objects?namespace=` | 查看模拟目标中的对象（含完整 manifest、新 UID、来源标记） |
| `POST /api/target/objects` | 向模拟目标种入“外来对象”，用于撞名实验 |
| `GET /healthz`、`/docs`、`/redoc` | 健康检查与文档 |

提交信封：

```json
{
  "job_id": "可空，空则生成 restore-xxxxxxxxxxxx",
  "namespace": "shop",
  "auto_run": true,
  "objects": [ { "apiVersion": "...", "kind": "...", "metadata": { ... } } ],
  "faults": [ { "object_key": "ReplicaSet/web-rs", "lose_receipt_times": 1 } ]
}
```

也支持直接把 `examples/backup-list.json` 这样的 `v1/List` POST 到 `/api/restore`。

---

## 4. 实现说明

### 代码结构

```
app/
  main.py      # FastAPI 应用工厂、路由、启动时恢复 stale running 工单
  schemas.py   # Pydantic 模型 + /docs 内置示例（含撤回报告模型）
  service.py   # 开工单、请求哈希、视图组装（视图内嵌撤回报告）
  restore.py   # 校验（多属主/环/命名空间/重名）、拓扑排序、恢复状态机、工单锁
  withdraw.py  # 撤回：来源扫描、ownerReference 引用图分析、两阶段提交、409/回滚
  demo.py      # POST /api/demo/withdrawal-scenario 一键演示场景
  target.py    # 模拟新集群：唯一约束、新 UID、丢回执故障
  db.py        # SQLite 表与事务（jobs/objects/target_objects/fault_rules/withdrawals）
  kube.py      # manifest 清洗、来源注解、ownerReference 改写
  config.py    # 状态常量与 DB 路径
scripts/e2e_check.py   # 真 uvicorn 进程 + SIGTERM/重启 的端到端断言（含撤回场景）
tests/                 # 38 个 pytest + FastAPI TestClient 用例（其中撤回 20 个）
examples/              # 可直接 @file 提交的 JSON
Dockerfile docker-compose.yml
```

### 校验与顺序

- 所有对象必须能归到唯一一个命名空间（信封 `namespace` 或每个对象的
  `metadata.namespace`，不一致直接 400）。
- 包内属主通过 `ownerReferences[].uid` 匹配备份里的 `metadata.uid`，
  UID 缺失/对不上时退化为 `kind/name` 匹配；**每个对象最多 1 个包内属主**，
  多个返回 400。
- DFS 三色标记做**有环检测**，有环 400 并给出环路径。
- Kahn 拓扑（以输入顺序为稳定次序）保证属主先于后代处理。

### “保留配置 + 更新 ownerReferences”

创建体是原对象的深拷贝：保留 `spec/data/labels/annotations/type/...`，
仅删除源集群下发的 `metadata.uid / resourceVersion / generation /
creationTimestamp / managedFields / selfLink / ...`，然后：

- 写入本单来源注解（幂等认回的依据）：
  - `restore.example.io/job-id = <单号>`
  - `restore.example.io/object-key = Kind/name`
  - `restore.example.io/source-uid = <备份原 UID>`
- 把指向包内属主的 `ownerReferences[].uid` 改成属主在目标的新 UID；
  `name/apiVersion/controller/blockOwnerDeletion` 保持不变。
  包外 ownerReference 原样保留。

### 丢回执后的认回（幂等核心）

模拟目标的 create 顺序是：**唯一性检查 → 签发新 UID → 写 SQLite 并提交 →
（如命中故障）抛出 `ReceiptLost`**。异常刻意不携带 UID，真实模拟“不知道
到底建成没有”。

重试原单时，对每个未确认对象先按 K8s 身份
`(kind, namespace, name)` 查目标：

| 目标中的对象 | 判定 | 处理 |
| --- | --- | --- |
| 不存在 | 未创建 | 构造 manifest 后 create |
| 存在且注解 `job-id/object-key` 与本单一致 | **本单对象** | `adopted`，认回其 UID，不重复 create |
| 存在但无本单来源 / 是别的单号 | **外来对象** | `conflict`，清空待写 UID，整棵后代 `skipped_conflict` |

本地 SQLite 也持久化每个对象的 `status/target_uid/attempts`，所以即使
服务重启，对账逻辑完全一样。目标侧同样持久化在同一个卷里。

### 状态机

对象：`pending →`（无属主或属主已确认）`created`；重试对账可把未知结果
变成 `adopted`。异常分支：`receipt_lost`、`error`（均可重试）、
`waiting_owner`（属主 UID 未确认）、`conflict`、`skipped_conflict`。

工单：`pending | running | incomplete | completed |
completed_with_conflicts`。只要还有 `receipt_lost/error/waiting_owner/
pending` 就判 `incomplete`，提示重试；全部确认后，按是否存在冲突节点判
`completed(_with_conflicts)`。

### 重启与并发

- 每次状态推进都立即提交 SQLite；`docker compose restart` / 进程被杀后，
  `GET` 单号仍可查全部状态和 UID，`retry` 继续即可。
- 启动时把遗留在 `running` 的工单当作“中断于半程”，用后台线程自动跑一轮
  幂等对账（e2e 中用“手动把单子置 running 再重启”验证了自动续跑）。
- 单工单一把进程内非阻塞锁，重复点 retry 不会并发执行，正在跑时返回 409。

### 撤回（withdraw）的实现要点

- **以目标侧创建来源为准**：清理集合来自
  `target_objects.provenance_job = <单号>`（创建时写入的
  `restore.example.io/job-id` 注解落库列），而**不是**工单对象表的状态。
  因此 `receipt_lost`（目标行已提交、调用方没收到 UID）的对象一样会被删，
  报告里给出从目标行查到的真实 UID，并回填到工单对象审计行。
- **引用图只认同命名空间现存 UID**：`analyze_namespace` 只
  `target_list(namespace)`，用每行的 `uid` 建索引，依赖边取自其
  `manifest.metadata.ownerReferences[].uid`；UID 解析不到现存同命名空间对象
  （或属于别的命名空间）就不算依赖。从**每个单外对象**
  （`provenance_job != 本单`，含无来源的外来对象和别的恢复单）向上 BFS，
  沿属主链到达的本单对象全部标 `retained`，并记录
  “阻挡对象 → … → 保留属主”的最短路径；有环用 `prev` 去重兜底。
- **保留不向下传播**：只保留“单外对象沿属主链仍依赖”的祖先；保留属主下面
  的本单 RS/Pod 等后代仍在删除集合里。其余本单对象全部删除。
- **分析不挡其他命名空间，提交以当时引用为准**：
  `GET .../withdrawal/preview`（以及未撤回时 `GET .../withdrawal` 的
  `detail.preview`）只做一次短锁快照读，图遍历在锁外，不拿工单锁；分析期间
  其他命名空间（乃至本单 preview）都能继续。真正
  `POST .../withdraw` 时先抢单工单锁，再在 `store._lock` 内**重新做一次引用
  分析**，据此决定最终删留——preview 之后新出现/消失的引用会被纳入。
- **正在恢复 → 409**：撤回与恢复引擎共用 `_job_lock(job_id)` 非阻塞抢锁；
  锁被持有、或工单持久化状态为 `running` 时直接 409，不动任何数据。
- **删除与停用原子提交**：`Store.apply_withdrawal` 在同一个 SQLite 事务里
  执行目标行 `DELETE`、工单对象状态改写
  （`withdrawn_deleted / withdrawn_retained / withdrawn_discarded`）、
  `jobs.status='withdrawn'` 和 `withdrawals` 报告插入，最后一次 commit；
  任一步异常都 `rollback()`，目标对象与原单保持原状（有用主键冲突注入的
  回滚测试）。
- **停用后不能再创建**：`withdrawn` 是持久化终态。`_run_job` 入口看到它直接
  返回（启动 stale 续跑、直接调 `try_run_job` 的最终防线）；`/retry` 返回
  200 + `withdrawn` 视图但不执行；同体重交在 `open_job` 中跳过执行、原样
  返回停用单（异重体仍 409）；重启后状态与报告都在，启动恢复只捞
  `running`，不会碰 `withdrawn`。已删对象因此不会被“对账重建”。
- **按单号查询**：`GET /api/restore-jobs/{id}/withdrawal` 返回完整报告；
  `GET /api/restore-jobs/{id}` 顶层也冗余了 `deleted_uids`、
  `retained_owners`、`blocking_objects` 和完整 `withdrawal`。为兼容不同调用
  习惯，另提供 `/withdraw`(GET)、`/recall`、`/revoke`、`/cancel`、
  `DELETE /api/restore-jobs/{id}` 以及 `/api/withdrawals/{id}` 等等价别名
  （多数在 /docs 中隐藏，避免干扰主路径）。

---

## 5. 实测结果

### 本交付环境（实际执行）

沙箱是一个无 `docker` CLI / 守护进程、无 `/var/run/docker.sock`、
`CapEff=0`、`unshare -U` 被禁的容器，因此**无法在这里真正执行
`docker compose up --build`**（也无法跑 rootless dockerd）。已做的等价与校验：

- `docker-compose.yml` 通过 PyYAML 解析与结构核对（service/端口/环境变量/
  命名卷）；`Dockerfile` 与依赖面均未改动，新代码都在 `COPY app ./app`
  目录内、未新增第三方依赖；
- 用与 Compose **完全相同的启动命令**
  `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`
  + 文件型 `RESTORE_DB_PATH` 真实起服务，`/healthz=200`、`/docs=200`、
  `/openapi.json` 合法且包含全部撤回路径，并用真实 HTTP 跑通一键演示场景：
  6 个本单来源对象（含 1 个丢回执）+ 3 个单外依赖 → 预览 `删4/留2/阻挡3` →
  撤回后目标命名空间恰剩 5 个对象，retry 不重建。
- `python -m pytest tests/ -q`：**38 passed**（原 18 个全部保持通过 +
  新增 `tests/test_withdraw.py` 20 个）。新增覆盖：
  - 全量删除与 `deleted_uids` 报告；丢回执对象按目标真实 UID 删除并回填；
  - 单外对象直接引用保留属主、外部属主链 `外→外→本单`、引用叶子后向上保留
    整条本单属主链、保留不向下传播；
  - 解析不到的 UID / 跨命名空间 UID 不构成依赖；别的恢复单算单外对象；
  - 别的命名空间恢复与对象不受影响；preview 后新增引用以提交时为准；
  - 持锁 409（且 preview 的 `restore_in_progress=true`）、状态 `running` 409；
  - pending 单可撤回；二次撤回幂等；未知单 404；未撤回 GET 报告 404 带 preview；
  - 撤回后 retry 200/withdrawn 不重建、同体重交不重建（异重体仍 409）、
    **换“进程”同 DB + `resume_stale=True` 重启**后报告仍在且不复活；
  - 注入报告表主键冲突：提交返回 500，目标 3 对象、工单 `completed`、
    对象 `created` 全部原状保留，排除故障后可正常撤回；
  - 一键 demo 端到端；一批路径别名（recall/revoke/cancel/DELETE/withdrawal）。
- `python scripts/e2e_check.py`：真实启动两次 uvicorn（中间 SIGTERM +
  改写 `crash-midpass` 为 `running`），在原有 A/B/C 场景外新增
  **Scenario D 撤回**与重启后断言，输出
  **`ALL E2E CHECKS PASSED`**（含 `/docs` 可访问、丢回执、撞名、撤回删留、
  重启后撤回报告存活且 retry 不复活、stale running 自动恢复）。

> 上面的 pytest/e2e 数字来自本次交付前的真实运行；Python 依赖按
> `requirements-dev.txt` 锁定版本安装（fastapi 0.165.0 / pydantic 2.14.4 /
> httpx 0.28.1 / pytest 9.2.0 等）。

### 在有 Docker 的机器上你应看到

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
# 1) POST /api/demo/withdrawal-scenario -> Execute，复制 job_id
# 2) POST /api/restore-jobs/{job_id}/withdraw   -> Execute
# 3) GET  /api/restore-jobs/{job_id}/withdrawal -> Execute
```

等价的本地 Python 自测（无 Docker 时，CI/本交付即用此方式）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests/ -q          # 38 passed
python scripts/e2e_check.py         # 真 uvicorn + 重启 + 全链路断言，ALL PASS
```

旧的基础实测记录（撤回功能加入前）：

- `python -m pytest tests/ -q`：**18 passed**
  - 正常三层属主链与新 UID/ownerRef 改写；
  - 丢回执 → 重试 `adopted`、不重复创建、子资源拿到新属主 UID；
  - 同单重放幂等；外来同名冲突 + 三级子树跳过 + 独立分支成功；
  - 多属主 / 环 / 命名空间不一致 / 重名 400；异重体同单号 409；
  - 跨“进程”（新建 app/同 DB 文件）状态与 UID 存活、retry 续跑；
  - 启动自动恢复 stale `running` 单；宽松 `/api/restore` 入口。
- `python scripts/e2e_check.py`：真实启动两次 uvicorn（中间 SIGTERM +
  改写一单为 `running` 模拟中途被杀），**全部断言 PASS**，覆盖
  `/docs` 可访问、丢回执、撞名、重启后查询/续跑/自动恢复。

---

## 6. 余项与已知边界

1. **仍未在本沙箱实跑 Docker**：交付环境无 docker 可执行文件/守护进程、
   无 socket、无 capabilities 且禁止 user namespace，无法
   `docker compose up --build`。本次只做了 Compose YAML/规格校验，并用
   **同一条 uvicorn 命令 + 文件 SQLite** 完成真实 HTTP/e2e 验证。
   `Dockerfile` 与 `docker-compose.yml` 沿用标准 python:3.11-slim + 命名卷，
   新模块都在 `COPY app` 目录内、未新增第三方依赖，首次在有 Docker 的机器
   上 `--build` 即会联网安装锁定版本依赖。
2. **单副本假设**：SQLite + 进程内工单锁只支持一个 uvicorn worker/副本
   （Compose 未开多副本）。水平扩展需换 Postgres/etcd 并加工单租约。
3. **目标是本地模拟器**，不是真正的 Kubernetes。接真集群时新增一个
   `KubeTarget`（create/get，正确处理 409 与 timeout/unknown 两类错误）
   即可，编排与状态机不用改；“丢回执”对应真实的超时/连接重置后对账。
4. **命名空间范围**：按需求只处理同一命名空间对象；`Namespace`、CRD、
   ClusterRole 等集群级资源没有做作用域特判。
5. **配置保留策略偏宽**：当前除服务端元数据外原样保留（含 `status`、
   `spec` 中可能不可变/依赖环境的字段）。生产恢复工具通常还要处理
   `status` 子资源、不可变字段清洗、StorageClass/PV 重绑定、webhook/
   CRD/接受顺序、镜像与密钥等。
6. **无鉴权/TLS**，CORS `*`，仅适合内网演示；故障注入接口也未加保护。
7. 故障规则按单号持久化计数（`lose_receipt_times`），目前只能在提交时声明，
   尚未提供运行时修改/全局 chaos 开关接口。
