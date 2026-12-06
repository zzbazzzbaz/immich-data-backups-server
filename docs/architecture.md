# Immich 异地冷备服务代码架构设计 (Architecture)

## 1. 总体架构概览

服务采用 **Python 3.14** 模块化单进程架构，基于 `pydantic` 与 `pydantic-settings` 构建强类型数据模型与配置校验，打包为多架构（`linux/amd64`、`linux/arm64`）轻量 Docker 镜像，编译内置 C 扩展加速的 `crcmod` 以实现 GB/s 级流式 `CRC64-ECMA` 校验。

```mermaid
flowchart TD
    subgraph Host["宿主机 (macOS / Linux)"]
        MediaVol["外置盘 /Volumes/.../data/immich<br/>(:ro 只读挂载)"]
        ComposeFile["/Users/.../immich/docker-compose.yml<br/>(:ro 只读挂载)"]
        StateVol["本地持久化目录 ./state<br/>(:rw 读写挂载)"]
    end

    subgraph Container["Docker 容器: immich_backup"]
        CLI["__main__.py CLI 入口<br/>(daemon / run-once / reconcile / status / check)"]
        Scheduler["scheduler.py<br/>时区感知调度器 (03:00)"]
        Runner["runner.py<br/>备份编排器 + flock 互斥锁"]
        Preflight["preflight.py<br/>哨兵校验 (.immich-volume / .immich)"]
        MediaSync["media_sync.py<br/>相册增量引擎 + 空库自愈对账"]
        DbSync["db_sync.py<br/>DB gzip 校验 + 先传后删滚动保留"]
        Scanner["scanner.py<br/>目录扫描 + 垃圾/静默期过滤"]
        CRC["crc64.py<br/>流式 CRC64-ECMA (C 扩展)"]
        StateDB[("state.py<br/>SQLite 账本 state.db")]
        OSSClient["oss_client.py<br/>OSS SDK 封装 (直传/续传/防覆盖/列举)"]
    end

    subgraph AliyunOSS["阿里云 OSS 私有存储桶"]
        ColdMedia["media/*<br/>(DeepColdArchive 只增不删)"]
        StdDB["db-backups/YYYY-MM-DD/*<br/>(Standard 最新 14 份)"]
    end

    CLI --> Scheduler --> Runner
    CLI --> Runner
    MediaVol -.->|":ro"| Preflight
    MediaVol -.->|":ro"| Scanner
    MediaVol -.->|":ro"| DbSync
    ComposeFile -.->|":ro"| DbSync
    StateVol <--> StateDB

    Runner --> Preflight
    Runner --> MediaSync
    Runner --> DbSync
    MediaSync --> Scanner
    MediaSync --> CRC
    MediaSync <--> StateDB
    MediaSync --> OSSClient
    DbSync --> CRC
    DbSync <--> StateDB
    DbSync --> OSSClient
    OSSClient --> ColdMedia
    OSSClient --> StdDB
```

---

## 2. 目录与模块划分

```text
immich-data-backups-server/
├── .github/workflows/
│   └── docker-publish.yml          # CI: 单元测试 + Buildx 构建多架构镜像推送至 GHCR
├── docs/
│   ├── spec.md                     # 产品与技术规格说明书
│   └── architecture.md             # 代码架构与内部机制设计（本文档）
├── src/immich_backup/
│   ├── __init__.py                 # 版本元数据
│   ├── __main__.py                 # 命令行子命令路由与日志初始化
│   ├── config.py                   # 环境变量解析、类型转换与边界校验
│   ├── crc64.py                    # 流式 CRC64-ECMA 计算器（启动时校验 C 扩展）
│   ├── lock.py                     # 基于 fcntl.flock 的进程互斥文件锁
│   ├── preflight.py                # 外置盘挂载与 Immich 哨兵文件完整性检查
│   ├── state.py                    # SQLite 持久化层（WAL 模式，单文件级事务提交）
│   ├── oss_client.py               # 阿里云 oss2 传输适配器（重试、限速、断点续传、元数据查询）
│   ├── scanner.py                  # 相册源目录遍历、垃圾文件名排除、静默期过滤
│   ├── media_sync.py               # 相册源数据同步状态机与空库 ListObjectsV2 对账
│   ├── db_sync.py                  # 数据库备份筛选、流式 gzip 校验、上传与保底清理
│   ├── runner.py                   # 单轮备份全链路编排、异常收敛与 last_run.json 落盘
│   └── scheduler.py                # 抗休眠时钟漂移的时区感知守护调度循环
├── tests/                          # Pytest 单元与组件集成测试套件
├── Dockerfile                      # 多阶段构建（builder 编译 crcmod C 扩展 -> slim 运行时）
└── pyproject.toml                  # 包定义、依赖与 pytest 配置
```

---

## 3. 各核心模块职责与设计细节

### 3.1 `config.py` —— 基于 `pydantic-settings` 的强类型配置
使用 `pydantic_settings.BaseSettings`（`frozen=True`）与 `pydantic.SecretStr` 集中管理所有环境变量，在进程启动阶段完成快速失败（Fail-fast）校验与敏感密钥防泄露掩码：
- 校验 `BACKUP_CRON_TIME` 格式（`HH:MM`）与 `ZoneInfo(TZ)` 有效性。
- 校验 `OSS_TRAFFIC_LIMIT_KBPS`（启用时转换为阿里云要求的 `bits/s` 请求头 `x-oss-traffic-limit`，校验 `819200 <= bits/s <= 838860800`）。

### 3.2 `crc64.py` —— 高吞吐流式完整性校验
- 采用 ECMA-182 反射多项式 `0x142F0E1EBA9EA3693`（`initCrc=0`, `xorOut=0xFFFFFFFFFFFFFFFF`, `rev=True`），与阿里云 OSS 响应头 `x-oss-hash-crc64ecma`（无符号 64 位十进制字符串）完全一致。
- 按 `1 MiB` 块流式读取文件，恒定内存占用（`< 2 MiB`），处理数十 GB 的 4K 视频也不会产生内存峰值。
- 提供 `is_c_extension_enabled()` 检测函数，在容器构建阶段强制断言 C 扩展生效。

### 3.3 `state.py` —— SQLite 本地状态账本
启用 `PRAGMA journal_mode=WAL` 与 `PRAGMA synchronous=NORMAL`，保证掉电安全与写入性能。表结构设计如下：

```sql
-- 1. 已同步至云端的相册源数据文件表
CREATE TABLE IF NOT EXISTS media_files (
    rel_path        TEXT PRIMARY KEY,   -- 相对于 /immich-data 的标准化 POSIX 路径 (如 library/admin/...)
    oss_key         TEXT NOT NULL,      -- 云端完整 Key (如 media/library/admin/...)
    size            INTEGER NOT NULL,   -- 文件字节大小
    mtime_ns        INTEGER NOT NULL,   -- 本地文件 st_mtime_ns (若来自云端对账回填则为 0)
    crc64           TEXT,               -- 64 位无符号十进制 CRC64 字符串 (云端列表回填时可为空，首次命中时按需补齐)
    etag            TEXT,               -- OSS ETag
    storage_class   TEXT NOT NULL,      -- 上传时指定的存储类型
    uploaded_at     TEXT NOT NULL       -- ISO-8601 UTC 时间戳
);

-- 2. 已归档的每日数据库备份记录表
CREATE TABLE IF NOT EXISTS db_backups (
    backup_filename TEXT PRIMARY KEY,   -- 本地文件名 (如 immich-db-backup-20261206T020000-...sql.gz)
    snapshot_date   TEXT NOT NULL,      -- 归档日期目录 (YYYY-MM-DD)
    oss_sql_key     TEXT NOT NULL,      -- 云端 sql.gz 对象 Key
    size            INTEGER NOT NULL,
    crc64           TEXT NOT NULL,
    uploaded_at     TEXT NOT NULL
);

-- 3. 备份任务执行历史表
CREATE TABLE IF NOT EXISTS run_history (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger             TEXT NOT NULL,  -- scheduled | manual | startup
    started_at          TEXT NOT NULL,
    finished_at         TEXT,
    status              TEXT NOT NULL,  -- running | success | partial_failure | failed
    media_scanned       INTEGER DEFAULT 0,
    media_uploaded      INTEGER DEFAULT 0,
    media_skipped       INTEGER DEFAULT 0,
    media_failed        INTEGER DEFAULT 0,
    bytes_uploaded      INTEGER DEFAULT 0,
    db_uploaded         INTEGER DEFAULT 0,
    db_pruned           INTEGER DEFAULT 0,
    error_summary       TEXT
);

-- 4. 调度器状态表 (防止同一自然日重复触发或容器短暂重启漏记)
CREATE TABLE IF NOT EXISTS kv_meta (
    key                 TEXT PRIMARY KEY,
    value               TEXT NOT NULL
);
```

### 3.4 `media_sync.py` —— 相册同步决策状态机

单文件判定流程如下：

```mermaid
flowchart TD
    Start(["扫描到候选文件 rel_path"]) --> CheckDB{"在 state.db 中存在?"}
    CheckDB -- "否 (新文件)" --> CalcCRC1["流式计算本地 CRC64"]
    CalcCRC1 --> UploadForbid["上传至 OSS<br/>(x-oss-forbid-overwrite: true)"]
    UploadForbid --> ExistsErr{"返回 FileAlreadyExists?"}
    ExistsErr -- "否 (上传成功)" --> VerifyCRC["校验响应 CRC64 == 本地 CRC64"]
    VerifyCRC --> SaveDB["单条事务写入 state.db"]
    ExistsErr -- "是 (云端已有同名冷文件)" --> HeadMeta["调用免解冻 HeadObject<br/>获取云端 size + crc64"]
    HeadMeta --> MatchRemote{"size 与 crc64 匹配本地?"}
    MatchRemote -- "匹配" --> SaveDB
    MatchRemote -- "不匹配" --> WarnSkip["记录冲突告警并保护性跳过<br/>(绝不覆盖云端冷数据)"]

    CheckDB -- "是 (已备份过)" --> FastCmp{"size == db.size 且<br/>mtime_ns == db.mtime_ns?"}
    FastCmp -- "是" --> QuickSkip(["极速跳过 (0 IO / 0 API)"])
    FastCmp -- "否 (时间戳或大小变化)" --> ReconciledRow{"db.crc64 为空?<br/>(来自空库对账回填)"}
    ReconciledRow -- "是且 size 相等" --> BackfillMeta["HeadObject 拉取云端 crc64<br/>对比本地 CRC64"]
    BackfillMeta --> MatchRemote
    ReconciledRow -- "否或 size 不等" --> CalcCRC2["流式计算本地 CRC64"]
    CalcCRC2 --> SameCRC{"本地 CRC64 == db.crc64?"}
    SameCRC -- "是 (仅时间戳被 touch)" --> TouchDB["仅更新 state.db 的 mtime_ns<br/>(免重传)"]
    SameCRC -- "否 (文件内容真实改变)" --> IsMutable{"属于可变伴生文件?<br/>(.xmp / .immich* / profile/*)"}
    IsMutable -- "是 (微小元数据/头像)" --> UploadAllow["显式允许覆盖上传 + 更新 state.db"]
    IsMutable -- "否 (照片/视频原片)" --> BitRotProtect["触发原片防坏道保护:<br/>拒绝覆盖云端原片并记录告警"]
```

### 3.5 `db_sync.py` —— 数据库体检与保底保留算法
1. **文件挑选**：扫描 `/immich-data/backups/immich-db-backup-*.sql.gz`，按文件名时间戳/修改时间取最新一份。
2. **三重本地体检**：
   - `now - mtime <= DB_MAX_AGE_HOURS * 3600`；
   - `size >= DB_MIN_SIZE_BYTES`；
   - 以 `gzip.open(path, "rb")` 按 `1 MiB` 分块读至 EOF，捕获 `gzip.BadGzipFile` / `EOFError` / `zlib.error`。
3. **幂等上传**：若 `db_backups` 表中已记录该 `backup_filename`，跳过重复上传 `.sql.gz`（若当日 `docker-compose.yml` 尚未上传则补齐）。
4. **保底保留清理算法**：
   - **前置条件**：本轮数据库快照已处于「云端就绪」状态（本轮上传成功或幂等确认已上传）。若本轮本地 DB 体检失败或上传失败，**严禁执行任何云端清理**。
   - 调用 `ListObjectsV2` 提取 `db-backups/` 下所有符合 `YYYY-MM-DD` 格式的快照日期集合 `S`（要求该日期目录下存在 `.sql.gz` 对象才计入有效快照）。
   - 将有效日期升序排序：`keep = sorted(S)[-DB_RETENTION_COUNT:]`。
   - 仅当 `len(S) > DB_RETENTION_COUNT` 时，删除不在 `keep` 集合中的旧日期前缀下的对象。

### 3.6 `scheduler.py` —— 抗虚拟机休眠漂移的守护调度器
在 macOS Docker Desktop / OrbStack 虚拟化环境中，宿主机睡眠会导致传统 `sleep(seconds_until_3am)` 计时器推迟。因此调度器采用**挂钟轮询 + 自然日幂等位**设计：
- 主循环以 `stop_event.wait(timeout=20)` 轮询当前 `ZoneInfo(TZ)` 挂钟时间。
- 当挂钟时间到达或跨过当日 `BACKUP_CRON_TIME`（如 `03:00`），且 `kv_meta['last_scheduled_date'] != today_str` 时，立即记录当日已触发并调用 `runner.run_backup(trigger="scheduled")`。
- 注册 `SIGTERM` 与 `SIGINT` 信号处理器置位 `stop_event`，确保 `docker compose stop` 秒级优雅退出（若正在上传单文件，完成当前文件事务或安全中断后退出）。

---

## 4. Docker 多阶段构建与 CI/CD 流水线

### 4.1 多阶段 `Dockerfile`
- **Stage 1 (`builder`)**：基于 `python:3.14-slim` 安装 `gcc` 与 `python3-dev`，安装项目及 `pydantic`、`pydantic-settings`、`oss2`、`crcmod` 到隔离前缀目录，并执行 `python -c "import crcmod._crcfunext"` **强制验证 C 语言扩展编译成功**（若退化为纯 Python 实现则直接中断镜像构建）。
- **Stage 2 (`runtime`)**：基于纯净 `python:3.14-slim`（仅含 `tzdata`），拷贝编译产物与源码，不包含任何编译器或构建工具，设置 `HEALTHCHECK` 校验守护进程心跳与配置有效性。

### 4.2 GitHub Actions (`docker-publish.yml`)
1. **`test` Job**：在每次 `push` / `pull_request` 时安装依赖、编译 `crcmod` 并运行全套 `pytest` 单元测试。
2. **`build-and-push` Job**：测试通过后，利用 Docker Buildx 跨平台构建 `linux/amd64` 与 `linux/arm64` 多架构镜像，自动推送至 GitHub Container Registry（`ghcr.io/<owner>/<repo>:latest` 及 Git SHA 标签），并通过 `org.opencontainers.image.source` 关联公开仓库实现免登录直接拉取。
