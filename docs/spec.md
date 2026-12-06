# Immich 异地冷备服务规格说明书 (Specification)

## 1. 背景与目标

### 1.1 问题背景
家庭自托管的 Immich 相册服务将全部媒体数据保存在单块本地物理硬盘上。一旦遭遇物理硬盘坏道、静默位衰减（Bit-rot）、意外损坏或设备丢失，家庭照片与视频将面临不可逆丢失风险。

### 1.2 设计目标
构建一个无人值守、极低存储成本、防误删且具备抗磁盘损坏能力的异地灾备服务，在每天凌晨 **`03:00`**（紧随 Immich 官方内置 `02:00` 数据库导出任务之后）自动将本地**相册源数据**与**数据库/编排配置**备份至阿里云对象存储（OSS）：

- **定位**：异地灾难恢复兜底（Disaster Recovery Last Resort），仅在本地物理盘损毁或丢失时启用解冻恢复。
- **核心原则**：
  1. **只备源数据，不备派生数据**：仅备份原图、原视频、伴生元数据、用户头像及数据库快照，排除可自动重建的缩略图与转码视频。
  2. **冷热分层存储**：相册源数据采用 **深度冷归档（`DeepColdArchive`）** 永久低成本留存；数据库快照采用 **标准存储（`Standard`）** 滚动保留最新 **14 份**，兼顾零提前删除罚金与秒级恢复能力。
  3. **严格只增不删 & 原片防篡改**：云端相册目录禁止删除、禁止覆盖原片，防止本地误删或硬盘坏道产生损坏文件污染云端历史完好备份。
  4. **零侵入只读隔离**：备份容器以只读权限（`:ro`）挂载本地相册卷，且无需挂载宿主机 `docker.sock`。

---

## 2. 备份范围定义

以 Immich 数据根目录（容器内挂载为 `/immich-data`）与编排文件为基础，备份范围划分如下：

| 本地源路径 | 类型 | 是否备份 | 目标 OSS 前缀 | 目标存储类型 | 保留策略 |
| :--- | :--- | :---: | :--- | :--- | :--- |
| `.immich-volume` | 根卷校验标记 | 是 | `media/.immich-volume` | `DeepColdArchive` | 永久保留 |
| `library/` | 归档后的原图/原视频/XMP | 是 | `media/library/...` | `DeepColdArchive` | 只增不删（原片不可变） |
| `upload/` | 未归档上传原文件 | 是 | `media/upload/...` | `DeepColdArchive` | 只增不删（原片不可变） |
| `profile/` | 用户头像与 `.immich` 标记 | 是 | `media/profile/...` | `DeepColdArchive` | 只增不删（允许头像更新） |
| `backups/immich-db-backup-*.sql.gz` | 每日 `02:00` 数据库备份 | 是（取最新） | `db-backups/YYYY-MM-DD/` | `Standard` | 保留最新 **14** 个日期快照 |
| `docker-compose.yml` | Immich 编排配置 | 是 | `db-backups/YYYY-MM-DD/` | `Standard` | 随同日数据库快照保留 **14** 份 |
| `thumbs/` | 缩略图缓存 | **否** | - | - | 恢复后由 Immich 自动重建 |
| `encoded-video/` | 转码视频缓存 | **否** | - | - | 恢复后由 Immich 自动重建 |

### 2.1 忽略与过滤规则
扫描本地文件时强制排除以下文件：
1. **操作系统垃圾与临时文件**：`.DS_Store`、`._*`（AppleDouble）、`.Spotlight-V100`、`.Trashes`、`.fseventsd`、`Thumbs.db`、`*.part`、`*.tmp`。
2. **写入静默期保护（Quiet Period）**：文件最后修改时间 `mtime` 距当前扫描时刻不足 **`300` 秒（5 分钟）** 的文件本轮跳过（避免凌晨恰好有客户端正在上传大体积视频尚未落盘完毕），留待下一轮备份上传。

---

## 3. 阿里云 OSS 存储桶（Bucket）规格

### 3.1 存储桶属性
- **数量**：单一专用私有存储桶。
- **默认存储类型**：`Standard`（由备份客户端在对象级通过 `x-oss-storage-class` 显式指定 `DeepColdArchive` 或 `Standard`）。
- **访问控制（ACL）**：`private`，并开启 **阻止公共访问（Block Public Access）**。
- **数据冗余**：本地冗余存储（`LRS`）。
- **版本控制**：关闭（避免数据库滚动清理时残留历史版本计费）。
- **服务端加密**：开启 OSS 完全托管加密（`SSE-OSS / AES256`）。

### 3.2 Bucket 目录树结构
```text
oss://<bucket-name>/
├── media/                                   # 深度冷归档 | 1:1 映射 /immich-data 相对路径
│   ├── .immich-volume
│   ├── library/
│   │   ├── .immich
│   │   └── <user>/<year>/<month>/<asset>
│   ├── upload/
│   │   ├── .immich
│   │   └── ...
│   └── profile/
│       ├── .immich
│       └── ...
└── db-backups/                              # 标准存储 | 滚动保留最新 14 个日期目录
    └── YYYY-MM-DD/
        ├── immich-db-backup-YYYYMMDDTHHMMSS-*.sql.gz
        └── docker-compose.yml
```

### 3.3 生命周期规则（Bucket Lifecycle）
- **必配规则**：`abort-incomplete-multipart-7d` —— 全桶范围内未完成的分片上传（Multipart Upload）碎片在初始化 **7 天**后自动过期清理。
- **禁止配置规则**：**不得**在 OSS 控制台对 `db-backups/` 设置基于天数的无条件自动过期删除规则（防止本地宿主机长期停机或损坏未及时发现时，OSS 自动删空全部历史数据库备份）。

### 3.4 RAM 最小权限安全模型（物理防删）
备份服务使用独立 RAM 子账号凭证，策略遵循最小权限原则：
- **允许列举**：`oss:ListObjects`、`oss:GetBucketInfo`（作用于 `<bucket>`）。
- **允许写入与元数据查询**：`oss:PutObject`、`oss:GetObject`（`HeadObject` 所需）、`oss:GetObjectMeta`、`oss:AbortMultipartUpload`、`oss:ListMultipartUploads`、`oss:ListParts`（作用于 `<bucket>/media/*` 与 `<bucket>/db-backups/*`）。
- **严格受限的删除权限**：`oss:DeleteObject` **仅授予 `<bucket>/db-backups/*`**，在云端 IAM 层面彻底剥夺对 `media/*` 相册数据的删除能力。

---

## 4. 核心备份策略与防线

### 4.1 准入安全检查（Pre-flight Checks）
每轮任务开始前依次执行：
1. **单实例文件锁（`flock`）**：若上一轮备份（例如首次百 GB 级全量上传）仍在运行，当前调度轮次安全跳过，严禁并发重入。
2. **外置盘挂载哨兵校验**：强制验证 `/immich-data/.immich-volume`、`library/.immich`、`upload/.immich`、`profile/.immich`、`backups/.immich` 全部存在。任一缺失即判定外置存储异常，立即中止任务并以非零状态码记录失败。

### 4.2 三级「云端存在性」判定机制（免解冻）
深度冷归档仅冻结对象数据流（`GetObject` 不可直接读取），对象的路径、大小与 `x-oss-hash-crc64ecma` 始终在线可查（`ListObjectsV2` / `HeadObject` 免解冻）：
1. **第一级（日常零请求）—— 本地 SQLite 状态账本（`state.db`）**：
   - 本地文件 `(rel_path, size, mtime_ns)` 与账本一致时，直接跳过，不发起任何磁盘内容读取或 OSS API 请求。
   - 若仅 `mtime_ns` 变化而 `size` 未变，先流式计算本地 `CRC64-ECMA`：若与账本记录一致，仅更新本地账本 `mtime_ns`，不重传。
2. **第二级（账本丢失自愈）—— OSS 免解冻目录索引对账（Bootstrap Reconcile）**：
   - 当检测到本地 `state.db` 中 `media_files` 表为空时，自动调用 `ListObjectsV2` 列举云端 `media/` 前缀下所有已存在对象的 `Key`、`Size` 与 `ETag` 回填本地账本，防止换机或误删状态库后全量重传百 GB 数据。
3. **第三级（服务端硬防线）—— `x-oss-forbid-overwrite: true`**：
   - 新文件上传与原片上传一律携带 `x-oss-forbid-overwrite: true`。
   - 若云端返回 `FileAlreadyExists`，自动调用免解冻 `HeadObject` 获取云端 `x-oss-hash-crc64ecma` 与文件大小；核验一致后直接补录本地账本。
   - **原片防坏道覆盖**：对于已在账本中的照片/视频原片，若本地文件大小或 `CRC64` 发生突变（疑似本地磁盘坏道损坏），**拒绝覆盖云端完好冷归档文件**并输出告警日志；仅允许 `.xmp` 伴生元数据文件、`.immich*` 标记文件及 `profile/` 头像在内容更新时显式覆盖上传。

### 4.3 端到端数据完整性校验
- 所有文件上传前/上传中流式计算 **CRC64-ECMA（ECMA-182 / XZ 标准，C 扩展加速）**。
- `< 20 MiB` 采用单次 `PutObject`；`>= 20 MiB` 采用分片断点续传（`resumable_upload`，断点保存于 `/state/checkpoints`）。
- 必须核对服务端返回的 `crc64` 与本地计算的 `CRC64` 完全一致后，才单条事务提交写入 `state.db`。单文件网络异常支持指数退避重试（默认 3 次），单文件失败不阻断其余文件备份。

### 4.4 数据库与配置「先新后旧 + 数量兜底」策略
1. **选包校验**：在 `/immich-data/backups/` 下选取最新的 `immich-db-backup-*.sql.gz`，须满足：
   - 修改时间距今不超过 `DB_MAX_AGE_HOURS`（默认 `36` 小时）；
   - 文件大小不小于 `DB_MIN_SIZE_BYTES`（默认 `1 MiB`）；
   - 通过全流式 `gzip` 解压校验（验证压缩流无截断、CRC32 尾部完整）。
2. **归档上传**：从备份文件名解析日期（如 `2026-12-06`），将 `.sql.gz` 与挂载的 `docker-compose.yml` 上传至 `db-backups/YYYY-MM-DD/`（`Standard` 存储类型），并校验 `CRC64`。
3. **安全滚动清理**：**仅在今日数据库快照成功上传（或确认今日快照已在云端）之后**，枚举 OSS `db-backups/` 下所有有效日期目录，按日期倒序**固定保留最新的 `14` 个快照目录**，仅清理第 15 个及更早的目录。若宿主机意外停机超过 14 天，云端最后 14 份快照将永久保留不被清空。

---

## 5. 配置项规格（环境变量）

| 环境变量 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `OSS_ENDPOINT` | 是 | `https://oss-cn-hangzhou.aliyuncs.com` | OSS 访问地域 Endpoint |
| `OSS_REGION` | 是 | `cn-hangzhou` | OSS 地域标识 |
| `OSS_BUCKET` | 是 | - | 目标私有 Bucket 名称 |
| `OSS_ACCESS_KEY_ID` | 是 | - | RAM 子账号 AccessKey ID |
| `OSS_ACCESS_KEY_SECRET` | 是 | - | RAM 子账号 AccessKey Secret |
| `IMMICH_DATA_DIR` | 否 | `/immich-data` | 容器内只读挂载的 Immich 数据目录 |
| `IMMICH_COMPOSE_FILE` | 否 | `/immich-config/docker-compose.yml` | 容器内只读挂载的编排文件路径 |
| `STATE_DIR` | 否 | `/state` | SQLite 账本、锁文件与运行状态持久化目录 |
| `TZ` | 否 | `Asia/Shanghai` | 调度时区 |
| `BACKUP_CRON_TIME` | 否 | `03:00` | 每日定时执行时刻（`HH:MM`，24 小时制） |
| `RUN_ON_STARTUP` | 否 | `false` | 容器启动时是否立即触发一轮备份 |
| `MEDIA_PREFIX` | 否 | `media` | 相册源数据在 OSS 上的顶层前缀 |
| `MEDIA_STORAGE_CLASS` | 否 | `DeepColdArchive` | 相册源数据存储类型 |
| `DB_PREFIX` | 否 | `db-backups` | 数据库备份在 OSS 上的顶层前缀 |
| `DB_RETENTION_COUNT` | 否 | `14` | 云端固定保留的最新数据库备份日期份数 |
| `DB_MAX_AGE_HOURS` | 否 | `36` | 允许上传的最新本地数据库备份最大账龄（小时） |
| `DB_MIN_SIZE_BYTES` | 否 | `1048576` | 数据库备份最小合法字节数（默认 1 MiB） |
| `QUIET_PERIOD_SECONDS` | 否 | `300` | 本地新写入文件静默保护期（默认 5 分钟） |
| `MULTIPART_THRESHOLD_MB` | 否 | `20` | 启用分片断点续传的文件大小阈值（MiB） |
| `MULTIPART_PART_SIZE_MB` | 否 | `10` | 分片大小（MiB） |
| `OSS_TRAFFIC_LIMIT_KBPS` | 否 | `0` | 单连接上传带宽上限（KB/s，`0` 表示不限速；OSS 要求 >= 100 KB/s） |
| `UPLOAD_MAX_RETRIES` | 否 | `3` | 单文件上传失败最大重试次数 |

---

## 6. 运维操作与灾难恢复简述

### 6.1 日常运维命令
- **查看常驻日志**：`docker logs -f immich_backup`
- **手动立即执行一轮备份（如首次全量同步）**：`docker exec immich_backup python -m immich_backup run-once`
- **查看本地账本与最近运行摘要**：`docker exec immich_backup python -m immich_backup status`
- **手动强制与云端目录对账**：`docker exec immich_backup python -m immich_backup reconcile`

### 6.2 极端灾难恢复流程（硬盘彻底损毁时）
1. **秒级拉回数据库与编排文件**（标准存储无需解冻）：
   ```bash
   aliyun ossutil cp -r oss://<bucket>/db-backups/<最新日期>/ ./restore-db/
   ```
2. **批量提交相册深度冷归档解冻请求**（标准优先级约 48 小时完成，有效期设 2～3 天即可省临时存储费）：
   ```bash
   aliyun ossutil restore oss://<bucket>/media/ -r --days 3 --tier Standard
   ```
3. **解冻完成后拉回原目录结构并按 Immich 官方流程恢复数据库**：
   ```bash
   aliyun ossutil cp -r oss://<bucket>/media/ /Volumes/ExternalStorageA/data/immich/
   mkdir -p /Volumes/ExternalStorageA/data/immich/{thumbs,encoded-video,backups}
   ```
   随后导入 `.sql.gz` 启动 Immich，后台任务运行「重新生成缩略图与视频转码」即可 100% 还原家庭相册。
