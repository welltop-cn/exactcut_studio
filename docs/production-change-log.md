# 线上变更记录索引

线上变更包括应用发布、运行配置调整、凭据更新、回滚。应用 commit 不足以表示全部线上状态，必须同时查阅后续配置记录。

## 发布准备历史

- 2026-11-07：候选 `824cfb5` 修复前一轮门禁阻塞，校正旧界面/草稿测试，限定分段 PSNR 输入帧范围并补充损坏回退测试。本地完整 2555 passed，Linux 标准完整 2148 passed，Linux 浏览器补验 668 passed，均无失败；跳过与覆盖边界见专项记录。候选已封存，准备阶段只读 `check-switch` 通过；随后已于 12:09 正式发布，见下方线上记录。详见[阻塞修复记录](verification/release-blocker-fixes-824cfb5-2026-11-07.md)。

- 2026-11-06：固定 main `2554630`，参考 `8216c27..489c5dd` 人工清单并纳入之后的编辑修复。已构建独立 Linux 候选，但完整回归发现失败，**未执行 publish，生产仍为 `8216c27`**。详见[候选准备及阻塞记录](verification/release-preparation-2554630-2026-11-06.md)。准备记录不能当作线上发布记录。

## 已核实记录

时间统一为北京时间（Asia/Shanghai）。本索引于 2026-11-03 建立；以下是本次核实的最近变更，不代表此前所有发布均已补录。历史记录继续保留在 `docs/archive/verification/`，未核实的历史变更不推断为已发布。

| 时间 | 类型 | 应用版本 | 内容 | 详细记录 |
| --- | --- | --- | --- | --- |
| 2026-12-23 15:39 | 应用发布（含宿主机 `linux-ops` 协议升级） | `d221620`（`us-east-20261223-multilingual-v2-d221620`） | 扩展 5 种欧语（`de/es/fr/it/pt`）成片字幕、独立命名与字形归一化，实现按集精确 `NoSuchKey` 英语原片回退（`clean + en-US.srt`）、单次解析防双字幕、原片合集去重统计与 `subtitle-protocol="2"` `0/1/2` 分级回退保护；发布前先升级宿主机 `/srv/exactcut/bin/linux-ops` 并清理历史验证基座。Linux 隔离全量 2706 通过（465 跳过、0 失败，`--validation-workers 2`）、Linux Chromium 原片/多语言 UI 21 通过（0 失败），镜像层血缘零漂移且不含测试工具。配置、挂载与 nginx 不变，内/公网 healthz、容器内 `app.js` 哈希与未登录 401 核验通过，`101805` 容器真实 OSS 只读核验（8 语种单次探测、13 内嵌/30 无字幕/8 语种各 30 集 SRT、`head-episode EP1=44 / EP9=0`）通过，未触发 FBBM/飞书/OSS 写入；回滚前驱保留 `us-east-20261223-originals-srt-f773d1b` | 见下方发布与回滚记录 |
| 2026-12-23 11:27 | 应用发布 | `f773d1b`（`us-east-20261223-originals-srt-f773d1b`） | 原片下载支持无字幕视频与可选多语言 SRT、切换项目停止下载、OSS 列表缩窄与连接释放及 ZIP 显式错误处理；发布前清理漂移验证基座并恢复稳定版 `linux-ops`。本机定向 89/默认单元 1746（1 跳过）/原片 Chromium UI 23 通过；Linux 隔离全量 2647 通过（464 跳过、0 失败）、Linux Chromium 原片 UI 23 通过。配置与挂载不变，公网/内网 healthz、`app.js` 哈希、未登录 401 及 `101689`（60 集无字幕+8 语种各 60 集 SRT+ZIP）/ `101743`（30 集内嵌+0 无字幕/SRT）容器只读核验通过，未触发 FBBM/飞书/OSS 写入；回滚前驱保留 `us-east-20261127-multilingual-62d93fc` | 见下方发布与回滚记录 |
| 2026-11-12 23:34 | 三分支发布、应用告警切换及真实配置验收 | `c37af22` | 重点单条重试、父项目链接和应用告警已合 main 并推送；本机 3041、Linux 2600、Chromium 428+7 通过（有重叠）。真实两项目各两条成片及单条重制通过，成功兄弟文件 SHA/mtime 不变；告警合并真实回执通过，外部探活保留、日志扫描/root feed 关闭。未交付 FBBM/飞书表，原项目不变，临时账号已停用 | [发布与线上验收](verification/production-alerts-hook-2026-11-12.md) |
| 2026-11-11 21:51 | 应用发布及真实配置验收 | `7383715` | F5–F9 下载与坏报告隔离修复；本机 2974、Linux 2533、Chromium 428+7 通过（有重叠）。测试账号复制两个真实项目各两条配置，真实下载切剧号/项目、短文件保护、目录选择准入和 Hook 队列通过；原项目不变，未上传 FBBM 或写飞书表，临时账号已停用，配置不变 | [发布与真实配置验收](verification/production-recovery-download-2026-11-11.md) |
| 2026-11-11 07:14 | 应用发布及生产验收 | `2fb979a` | 四项复盘修复已合 main 并 push；本机 2950、Linux 2520、Chromium 417+7 通过（有重叠）。真实 Hook 编辑/晚回包/删除归属、两条成片 OSS 播放、EP46 完整读取通过；新 4 个 OSS 对象身份核验通过，交付为 0，临时账号已停用。按原清单恢复上轮 8 个测试 OSS 副本，配置不变 | [发布与生产验收](verification/production-followup-2026-11-11.md) |
| 2026-11-10 21:42 | 应用发布及线上测试账号验收 | `e53c40b` | Hook 预览不改草稿、确认冻结有效预览及连续上传回执/CAS 修复；main 已推送，本机 2922、Linux 2502、浏览器 407+7 通过；镜像不含测试工具/夹具，配置不变。线上复制两项目各 2 条成片，预览及播放通过，FBBM/飞书交付为 0；后端自动产生的 8 个测试 OSS 对象已按精确身份清理，上传约束偏差如实记录 | [发布与线上验收](verification/production-hook-publish-2026-11-10.md) |
| 2026-11-08 22:00 | 应用发布 | `aee6fe9` | 合入打码片段外隐藏区域框与 queue 免调度全局锁只读扫描；合 main 前候选 2823/0/10、基线 2811/0/10（通过/失败/跳过），新增失败 0；Linux 2409/0/424、Chromium UI 401/0/8；工程备份及回滚版本保留，配置/gzip 不变，公网版本、首页、queue 只读核验通过 | [晚间合并与发布](verification/production-evening-2026-11-08.md) |
| 2026-11-08 17:28 | nginx 配置（reload） | 保持 `de8d7e7`，应用未重启 | 先备份完整 nginx，仅在 ExactCut HTTPS server 新增指定文本 gzip 6 行；nginx -t 后 reload；batches JSON 1,416,338→178,228 字节（−87.42%），sidebar 76,157→12,612（−83.44%）；首页/JSON/JS gzip、JPEG 不压缩、视频 200 与 Range 206 字节及 healthz 核验通过 | [gzip 配置与核验](verification/nginx-gzip-2026-11-08.md) |
| 2026-11-08 17:19 | 应用发布 | `de8d7e7`（审查原 main `e31abe7` 后补修） | worker 单轮复用/结束项目跳过、请求优化、预取去重与坏任务隔离；补修混合入口预取死锁；本机 2811、Linux 2397、Linux Chromium UI 401 及媒体集成 7 项通过，配置与挂载不变，公网健康/8 个脚本哈希及项目读取通过 | [审查与正式发布](verification/production-main-2026-11-08.md) |
| 2026-11-07 23:32 | 应用发布 | `79b2ca8`（合并 `c631b03`） | 打码时间轴拖动使用播放器本地画面，保留首次后台帧及异常兜底；修正回归夹具后本机 2572 / Linux 2158 通过；健康与公网 8 个 JS 哈希核验通过，三份配置哈希不变 | [本地预览发布记录](verification/production-mosaic-local-frame-2026-11-07.md) |
| 2026-11-07 16:52 | 应用发布 | `4a5bc20` | 修复原片流传中断不续传、纳管项目结束任务抛 `ValueError` 拖垮 worker tick、发布 revision 冲突不自愈；配置与凭据不变；完整回归 2565/2158 通过，健康、静态资源、EP25 原片流读取通过 | [三项缺陷修复与上线](verification/production-error-fixes-4a5bc20-2026-11-07.md) |
| 2026-11-07 16:10 | 只读核对（报错与反馈复验） | 保持 `f40e59f`，未重启 | 近 72 小时日志归档：48 次 publish 409、EP25 上游流传中断未修、worker 心跳 503；EP2 尾帧（旧镜像 FAIL / 当前 PASS）与首屏 21/27 秒→5.5/4.2 秒为原故障数据复验 | [报错与反馈复验](verification/production-errors-review-2026-11-07.md) |
| 2026-11-07 15:49 | 应用发布 | `f40e59f`（含优化 `a58a672`） | 首屏详情与侧栏并行，已初始化工作台恢复避开全局锁；三份配置哈希不变；完整回归及真实 Chrome 验收通过，近期样本中位 7.59→4.98 秒，仍有后端等待 | [首屏优化上线与实测](verification/first-load-production-2026-11-07.md) |
| 2026-11-07 14:05–15:09 | 发布后业务验收与测试 OSS 清理 | 保持 `824cfb5`，未重启 | 真实 Chrome 复制 4 个剧，11 条成片及编辑/恢复/故障重试验证；4 个来源未变；本批 28 个 OSS 对象已删除，5 个测试项目与本地/服务器文件待用户通知删除；未覆盖项明示 | [Chrome 验收与数据清单](verification/production-chrome-acceptance-2026-11-07.md) |
| 2026-11-07 12:09 | 应用发布 | `824cfb5` | main 已同步；分段校验及旧测试阻塞修复后发布，配置哈希不变；健康、静态资源与已有成片 Range 读取通过 | [正式发布记录](archive/verification/production-main-824cfb5-2026-11-07.md) |
| 2026-11-06 11:34 | 监控（告警上下文） | 保持 `8216c27`，未重启 | 更新 deploy 监控脚本：报错告警带完整项目 id、深链与请求路径等排障上下文；不改 crontab／webhook／应用；备份 `prod_monitor.py.20261106113344` | [11 月 6 日监控告警上下文](archive/verification/production-monitor-context-2026-11-06.md) |
| 2026-11-05 12:33（马涛本人 root 执行） | 监控（root cron 日志复制） | 保持 `8216c27`，未重启 | root 每 5 分钟把新增 error/critical 日志行复制到 deploy 可读目录，监控脚本改读该目录；不动应用和源日志；12:33 扫描恢复正常 | [11 月 5 日线上监控上线](archive/verification/production-monitor-2026-11-05.md) |
| 2026-11-05 12:10 | 监控（新增 deploy 用户 cron） | 保持 `8216c27`，未重启 | 新增线上监控脚本，每 5 分钟检查服务存活和资源并推送飞书告警群；报错事件扫描因无日志读权限暂未启用 | [11 月 5 日线上监控上线](archive/verification/production-monitor-2026-11-05.md) |
| 2026-11-02 17:38 | 凭据与连接配置 | 保持 `8216c27` | 同步 OpenAI key/base URL，重启原版本；限额保持 60/5 | [11 月 2 日配置变更](archive/verification/production-config-change-2026-11-02.md) |
| 2026-11-02 17:32 | 运行配置 | 保持 `8216c27` | AI 共享额度 6/1 → 60/5，即时生效 | [11 月 2 日配置变更](archive/verification/production-config-change-2026-11-02.md) |
| 2026-10-31 | 应用发布 | `8216c277f27fd88040944faae77a9e82a15be765` | 下方字幕识别及主动打开时间轴等；前驱 `us-east-20261030-reviewed-ea3db64` | [正式发布及验证](archive/verification/bottom-subtitles-production-2026-10-31.md) |

2026-12-23 15:39 发布后实读的应用 release 为 `us-east-20261223-multilingual-v2-d221620`，commit `d221620794e629cec649d9c820cb6bef0ce0c235`，镜像 `sha256:d313fca57b2435300960a782de505c100e62c79f7f8203dc442c90f7ec40b49f`（携带 `io.exactcut.subtitle-protocol="2"` 及完整协议标签，不含 `tests`/`pytest`，且 `exactcut-runtime-base:32518233f1690b95` 10 层为运行镜像 16 层与验证基座 13 层的精确前缀）。发布前已同步将宿主机 `/srv/exactcut/bin/linux-ops` 升级至 `d221620` 版本（旧版备份于 `/srv/exactcut/bin/linux-ops.bak-pre-protocol2-20261223`，SHA-256 由 `2949c60f...` 更新为 `8412a8c1...`）以启用 `subtitle-protocol="2"` 的 `0/1/2` 分级守卫。上线后内网与公网 `/home/healthz` 均返回 `status=ok`、`worker_alive=true`、`maintenance=false`，三份生产配置（`runtime.json`、`production.env`、`deployment.json`）SHA-256、容器挂载与 nginx 配置完全未变；容器内 `/app/source/exactcut/web/app.js` SHA-256（`e6193596...`）与 `d221620` 字节一致，未登录访问 `/home/app.js` 与受保护接口返回 401，`/home/login` 返回 200；容器内真实 OSS（`oss2 2.19.1`）只读核验剧 `101805` 通过（`subtitle_languages` 单次 LIST 返回 8 语种、7 非英语各 30 集可用；`load_originals` 返回 13 集内嵌、30 集无字幕与 8 语种各 30 集 SRT；`material_hub.py head-episode 101805 EP1` 返回 exit 44 且 stdout 末行 JSON 含 `"code": "source_not_found"`，`head-episode 101805 EP9` 返回 exit 0）；启动日志无 `error`/`critical`。保留的上一可回滚版本为 `us-east-20261223-originals-srt-f773d1b`（commit `f773d1b378a8c1c3d88157e22b7e9f95ad97b9c5`，镜像 `sha256:47e9c9d4a6e466dd88b8d5249bcf8afe7aa54512b06b13ba2a8662d1f11c0895`，`subtitle-protocol="1"`）：在未产生欧语（`de/es/fr/it/pt`）草稿/批次/任务数据前，可执行 `/srv/exactcut/bin/linux-ops rollback us-east-20261223-originals-srt-f773d1b` 一键回退；一旦产生欧语状态数据，宿主机 `linux-ops` 的 `0/1/2` 分级守卫将严格拦截回退至协议 `<= 1` 的旧镜像。未执行任何外部 FBBM/飞书/OSS 写入。

2026-12-23 11:27 发布后实读的应用 release 为 `us-east-20261223-originals-srt-f773d1b`，commit `f773d1b378a8c1c3d88157e22b7e9f95ad97b9c5`，镜像 `sha256:47e9c9d4a6e466dd88b8d5249bcf8afe7aa54512b06b13ba2a8662d1f11c0895`（具备完整协议标签且不含测试工具）；内网与公网 `/home/healthz` 均返回 `status=ok`、`worker_alive=true`、`maintenance=false`，三份生产配置（`runtime.json`、`production.env`、`deployment.json`）SHA-256 与容器挂载、nginx 配置完全未变，公网 `/home/app.js` 哈希与 `f773d1b` 字节一致，未登录访问 `/home/api/batches/.../originals/subtitles` 返回 401，启动日志无 `error`/`critical`。保留的上一可回滚版本为 `us-east-20261127-multilingual-62d93fc`（commit `62d93fc50383617a2a3d10a309f0e23d8ff22bae`，镜像 `sha256:15dcad76c9facf4687891a4517c4a2ba6e13a384496869d3b89d37cb4cc69478`），一键回滚命令：`/srv/exactcut/bin/linux-ops rollback us-east-20261127-multilingual-62d93fc`。未执行外部 FBBM/飞书/OSS 写入。

2026-11-07 15:49 发布后实读的应用 release 为 `us-east-20261107-first-load-f40e59f`，commit `f40e59fe4c91e6743f97f497e537ecc2027b91fe`；健康正常、worker 存活、maintenance=false，生产配置保持原值。此前 12:09 发布的 `us-east-20261107-main-824cfb5` 为保留的 previous。此结论对应该次发布后的核验时刻。

## 每次变更的记录要求

1. 操作前明确授权范围、当前版本、预期变更、备份及回退方式。
2. 操作后在 `docs/archive/verification/` 保存独立记录，并更新本索引；失败、回退和部分完成也如实记录。
3. 记录应用 commit/release/镜像；纯配置更新注明应用版本是否保持、是否重启。
4. 配置记录字段及非敏感前后值；凭据只记录字段名、备份位置和比对结论，禁止提交明文密钥、密码或认证头。
5. 分开记录配置生效、服务健康与真实业务验证。没有做的验证必须明确标出。
6. 标明本地同步、提交及 main 合入状态，不能将未提交修改称为已整合。
7. 历史证据与当前线上实读分开说明。回退前重新核对任务和配置，不直接覆盖后续变更，不以恢复旧业务数据库作为默认回退。

## 独立记录模板

```markdown
# YYYY-MM-DD 线上变更：主题

## 授权与范围
- 操作时间／时区：
- 用户授权：
- 类型：代码／配置／凭据／回滚
- 允许修改的内容：

## 变更前后
- 应用 commit／release／镜像：
- 非敏感字段及前后值：
- 凭据字段及验证方式（无明文）：
- 是否重启：

## 执行与回退
- 结果：成功／失败／回退／部分完成
- 备份与操作证据位置：
- 回退条件与方法：

## 验证与限制
- 生效配置、健康、worker、维护状态：
- 业务验证：
- 未覆盖项及剩余问题：

## 本地同步
- 对应文件与提交：
- main 合入状态：
- 配置漂移及待办：
```
