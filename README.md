# Immich Data Backups Server (Aliyun OSS Cold Archive)

专为家庭自托管 [Immich](https://immich.app/) 设计的无人值守异地冷备守护服务。每天凌晨 **`03:00`** 自动将相册源数据增量备份至阿里云 OSS **深度冷归档（`DeepColdArchive`）**，并将每日数据库快照与 `docker-compose.yml` 备份至 **标准存储（`Standard`）** 滚动保留最新 **14 份**。

详细设计与规格说明请参阅：
- [产品与技术规格说明书 (`docs/spec.md`)](./docs/spec.md)
- [代码架构与状态机设计 (`docs/architecture.md`)](./docs/architecture.md)

## 核心特性

- **分层存储极致省钱**：100 GB 级家庭相册在深度冷归档每月不到 0.8 元；每日数据库快照在标准存储秒级可取且无 180 天提前删除罚金。
- **三级免解冻存在性校验**：结合本地 SQLite 账本（日常 0 API 请求）、空库 `ListObjectsV2` 自动对账自愈、以及服务端 `x-oss-forbid-overwrite: true` 防覆盖硬拦截，全程无需解冻任何冷归档文件。
- **抗物理盘坏道保护**：原图与原视频严格只增不删、禁止覆盖云端已有原片，防止本地单盘出现坏道后损坏文件污染云端历史完好备份；C 扩展加速 `CRC64-ECMA` 端到端校验。
- **数据库「先新后旧 + 保底 14 份」**：先通过流式 `gzip` 完整性体检并上传新快照，再清理旧快照；宿主机即使长期关机，云端最后 14 份数据库快照也永久保留不被清空。
- **只读零侵入容器隔离**：相册目录以 `:ro` 只读挂载并校验 `.immich-volume` 哨兵文件，无需挂载 `docker.sock`。

## 快速部署

1. 复制 `.env.example` 为 `backup.env` 并填入最小权限 RAM 子账号凭证与私有 Bucket 信息。
2. 参考 `docker-compose.example.yml` 将 `immich-backup` 服务加入你的 Immich `docker-compose.yml`。
3. 启动并验证环境：

```bash
docker compose pull immich-backup
docker compose up -d immich-backup

# 验证外置盘哨兵、C-CRC64 扩展与 OSS 连通性
docker exec immich_backup python -m immich_backup check

# 立即手动触发首次备份（无需等到凌晨 03:00）
docker exec immich_backup python -m immich_backup run-once

# 查看本地账本统计与最近一次执行报告
docker exec immich_backup python -m immich_backup status
```
