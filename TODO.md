# 优化待办清单（TODO）

整理日期：2026-12-02  
当前基线：核心包约 4,750 行（18 个来源，启用 17 个），184 个单元测试全部通过；运行架构为「Linux 云端主跑 16 个来源 + 本机定时仅补 `ccgp`」。

> **合规约束**：所有优化必须严格遵守 [CLAUDE.md](CLAUDE.md) 与 [HANDOFF.md](HANDOFF.md) §6 的硬性规则——不绕过任何反爬措施（验证码、JS 挑战、IP 轮换、接口签名/加密破解），不擅自新增或放宽 `tender_alert/robots.py` 的 `EXCEPTIONS`，坚持按域名礼貌限速，删文件/发信/改定时任务/push 前须先征得用户确认。

## 推荐推进节奏

1. **第一批（稳定性修复）**：解决隐性串行状态污染、云端配置分叉、跨时区偏差、云端日志膨胀与预览误删问题。
2. **第二批（代码解耦）**：拆分 `prior.py` 大文件并消除跨模块私有函数依赖，抽离高校与企事业单位来源的公共基建。
3. **第三批（性能优化）**：在保持单站请求间隔不变的前提下引入跨域名并发抓取，并完善 SQLite 并发与长期按月导出性能。
4. **日常顺手项（工程卫生）**：修复测试转义与日志噪声、补齐轻量配置、按需清理残留空文件。

---

## P1：稳定性修复与隐患消除（建议第一批）

- [x] **修复 `prior.py` 共用 `prior_session` 导致的状态污染**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/http.py`、`tender_alert/prior.py`、`tender_alert/sources/gtht.py`、`tender_alert/__main__.py`
  - **现状问题**：`__main__.py` 为整批待发信公告只创建了一个 `prior_session`，而 `prior.py` 在查东航、国泰海通、中政采时会直接修改 `session.interval`、`session.headers["Accept"]` 和全局 `session.mount("https://", LegacyTLSAdapter())`。同一批只要触发其中一家，后续所有站点都会被动降速到 5 秒、带上 HTML `Accept` 头并全局放开旧 TLS 配置。
  - **改进方案**：
    - 在 `PoliteSession` 增加按域名配置最小间隔的方法（如 `set_host_interval(host, sec)`），不再直接覆盖全局 `session.interval`。
    - `LegacyTLSAdapter` 只挂载到具体站点 origin（如 `gtht.BASE`），参照 `orgs.py` 对 `TRUST_BASE` 的做法，避免挂载整条 `"https://"`。
    - `Accept` 等站点专用请求头按单次请求通过 `headers=...` 传入，不修改共享 `session.headers`。

- [x] **消除云端与本机 `config.toml` 配置分叉**（2026-12-02 已完成：新增 `--exclude-sources` 参数及 `setup-linux.sh --exclude-sources` 支持；待用户确认后同步更新云端 `config.toml` 与 `crontab`）
  - **涉及文件**：`tender_alert/__main__.py`、`deploy/setup-linux.sh`、`deploy/DEPLOY.md`
  - **现状问题**：当前云端需要手工从 `config.toml` 删除 `ccgp`，本机通过 `--sources ccgp --quiet-empty` 运行。以后本地修改关键词或排除词并同步到云端时，`git pull` 容易在 `config.toml` 上冲突。
  - **改进方案**：新增 `--exclude-sources` CLI 参数（或支持不进 git 的 `config.local.toml` 局部覆盖），云端和本机共用同一份 `config.toml`，云端 `crontab` 改为 `./run.sh --exclude-sources ccgp`（或读取本地覆盖）。

- [x] **统一东八区（`UTC+8`）时间基准**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/__main__.py`、`tender_alert/mailer.py`、`tender_alert/store.py`、`tender_alert/prior.py`、`tender_alert/sources/{ccgp,baowu,cosco,shggzy,shggzy_zhcg,shmetro,zfcg_sh}.py`
  - **现状问题**：仅 `shmetro.py` 和 `zfcg_sh.py` 显式使用 `UTC+8`，其余模块直接调用系统本地 `date.today()` / `datetime.now()`，在非东八区环境下运行会出现 `once_a_day`、`已截止` 判定及接口起止日期的跨天偏差。
  - **改进方案**：抽离统一的 `now_cst()` / `today_cst()`（固定 `Asia/Shanghai` / `UTC+8`）供全项目调用，消除对宿主 `TZ` 环境变量的依赖。

- [x] **修复 Linux 云端 `logs/cron.log` 无轮转重复膨胀**（2026-12-02 已完成：新增 `--no-stdout` 并改 cron 为 `>/dev/null 2>> logs/cron.log`；待用户确认后同步更新云端 `crontab`）
  - **涉及文件**：`deploy/setup-linux.sh`、`tender_alert/__main__.py`
  - **现状问题**：`setup-linux.sh` 的 cron 命令将 stdout/stderr 全量追加到 `logs/cron.log`，同时 `__main__.py` 在有 stdout 时既写 5MB 轮转的 `logs/tender-alert.log` 又输出到 stdout，导致同一份日志双写且 `cron.log` 无限增长。
  - **改进方案**：cron 重定向改为仅保留 stderr（如 `>/dev/null 2>> logs/cron.log`），或为 CLI 增加 `--no-stdout` 参数，避免重复写入与长期占盘。

- [x] **保护 `previews/` 中手工生成的 HTML 报告不被自动清理**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/__main__.py`（`write_preview`）
  - **现状问题**：`write_preview` 按 `out_dir.glob("*.html")` 保留最近 20 个，会把 `previews/2026-11-本月项目往年核查.html`、`previews/prior-preview-20261118.html` 等手工汇总/核查文件纳入清理范围。
  - **改进方案**：清理逻辑改为仅匹配自动生成的时间戳文件名（`YYYYMMDD-HHMMSS.html`），避免误删手工留存文件。

---

## P2：代码解耦与可维护性（建议第二批）

- [x] **拆分 `tender_alert/prior.py`（829 行）并解除对来源私有函数的强耦合**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/prior.py` 及 `tender_alert/sources/{zfcg_sh,shggzy,ceair,airport,gtht,ccgp,sse}.py`
  - **现状问题**：`prior.py` 占核心包近五分之一代码量，混杂了项目匹配、中标人提取、7 个站点的往年抓取器及展示格式化；且直接调用 `zfcg_sh._search`、`zfcg_sh._notice`、`shggzy._query`、`ceair._search`、`airport._search`、`gtht._search`、`ccgp._search`、`sse._parse` 等 `_` 私有函数，修改任意来源内部实现都可能静默破坏往年核查。
  - **改进方案**：
    - 拆分为 `tender_alert/prior/` 子包：`matching.py`（规则与相似度）、`winners.py`（中标人提取）、`collectors.py`（各渠道查询）、`__init__.py`（`lookup_prior` / `enrich_pending` / `format_prior_text` 等对外接口）。
    - 将被跨模块复用的检索与解析函数提升为来源模块的公开函数或统一接口，并保留必要向后兼容导出以确保测试平滑过渡。

- [x] **抽离 `edu.py` 与 `orgs.py` 的公共基建**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/sources/{_common,edu,orgs}.py`、`tender_alert/prior.py`
  - **现状问题**：通用 HTML 列表解析器 `parse_list` 定义在 `edu.py`，却被 `orgs.py` 与 `prior.py` 反向导入；`_source_id` 在 `edu.py` 和 `orgs.py` 完全重复；两者的多子站遍历、`sub_health` 收集与 `>= 1/3` 失败阈值判断逻辑也高度一致。
  - **改进方案**：将 `parse_list`、`_source_id` 以及多子站调度/子健康追踪辅助函数（如 `run_sub_sources()`）下沉至 `sources/_common.py`（或新建 `sources/_html_list.py`）。

---

## P3：运行效率与长期数据扩展（建议第三批）

- [x] **跨域名安全并发抓取**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/__main__.py`、`tender_alert/http.py`、`tender_alert/sources/{edu,orgs}.py`
  - **现状问题**：当前主流程串行遍历 17 个来源，`edu.py`（29 个高校域名）和 `orgs.py`（21 个机构域名）内部也串行请求，全量一轮耗时约 3.5–4 分钟。
  - **改进方案**：由于限速本就按域名独立计时，可在保证 `PoliteSession` 按域名计数与退避线程安全的前提下，使用 `ThreadPoolExecutor(max_workers=4~6)` 并发抓取不同独立域名；SQLite 写入留在主线程汇总；`--record` 录制模式保持串行以保证样本顺序稳定。预期全量运行可压至 1 分钟以内。

- [x] **显式管理 `PoliteSession` 生命周期**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/__main__.py`
  - **现状问题**：`session` 与 `prior_session` 创建后未显式调用 `close()`。
  - **改进方案**：改为 `with PoliteSession(...) as session:` 上下文管理，确保每次任务或每个来源结束后释放底层连接池资源。

- [x] **SQLite 长期性能与并发读写优化**（2026-12-02 已完成）
  - **涉及文件**：`tender_alert/store.py`、`tender_alert/export.py`
  - **现状问题**：未启用 `PRAGMA journal_mode=WAL` 与 `busy_timeout`，定时任务写库与外部导出/查库并发时容易锁库；`archive` 表（约 1.9 万条，按日增约 1,000 条一年将达 35 万+）在 `export_archive_csv` 中使用 `WHERE CASE WHEN ... END = ?` 按月筛选，无法命中 `idx_archive_date` 索引，每次导出都会全表扫描。
  - **改进方案**：
    - `Store.__init__` 对磁盘库启用 `PRAGMA journal_mode=WAL` 和 `PRAGMA busy_timeout=5000`。
    - 将 `export_archive_csv` 的按月过滤改为可走索引的范围条件（`publish_date >= 'YYYY-MM' AND publish_date < 'YYYY-(MM+1)'` 配合异常日期兜底）。
    - 顺手简化 `Store._renormalize()` 中对 `normalize_title(r["title"])` 的二次调用。

---

## 工程卫生与小项清理

- [x] **修复测试转义小瑕疵并收敛测试输出噪声**（2026-12-02 已完成）
  - **涉及文件**：`tests/test_recorded_fixtures.py`、`tests/test_*.py`
  - **改进方案**：修正 `test_recorded_fixtures.py` 第 22 行 `".\run.ps1 ..."` 漏写 `r` 前缀导致的 `\r` 转义；在预期触发异常或限流日志的用例中配合 `self.assertLogs(...)` 验证并收敛终端输出。

- [x] **补充轻量 `pyproject.toml`**（2026-12-02 已完成）
  - **涉及文件**：`pyproject.toml`
  - **改进方案**：仅声明 `requires-python = ">=3.12"` 与代码检查规则（如 `ruff`），不引入额外运行期依赖，便于多个维护 Agent 保持统一格式。

- [x] **清理本地残留空文件与梳理一次性手工产出（删文件前须先向用户确认）**（2026-12-02 已完成）
  - **涉及文件**：`data/tenders.db`（0 字节残留空文件）、`previews/` 与 `exports/` 中的一次性手工分析文件（如 `exports/nov2026_raw.json` 等）
  - **改进方案**：确认无用后在用户同意下清理或归档，保持工作目录整洁。
