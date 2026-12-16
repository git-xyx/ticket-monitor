# GitHub Actions 云端定时任务部署（免服务器，关机也能跑）

把监控脚本放到 GitHub 云端，每 5 分钟自动跑一次，你的电脑完全不用开机。免费。

## ⚠️ 先看懂两个关键决策

### 决策 1：仓库必须用「公开（Public）」

GitHub Actions 免费额度：**私有仓库每月 2000 分钟，公开仓库不限时长**。

本方案每 5 分钟跑一次、每天约 204 次，一个月约需 3600 分钟——**私有仓库不够用，会跑到一半被停**。所以要用公开仓库。

**安全吗？安全。** 因为：
- 你的 PushPlus token 存在 **Secrets** 里，是加密的，公开仓库里任何人都看不到明文；
- 车次站点信息存在 **Variables** 里，也看不到敏感内容；
- 别人只能看到脚本源码（源码里没有任何真实 token）。

> 如果车次信息也算隐私、一定要用私有仓库，那就把频率调低到每 15 分钟（`*/15 ...`），月耗降到约 1200 分钟，能塞进免费额度。改 workflow 里的 cron 即可。

### 决策 2：定时有延迟，抢票场景要知情

GitHub 免费定时在**高峰期可能延迟 5~30 分钟甚至偶尔跳过一次**（这是 GitHub 官方明示的，所有免费用户都一样）。所以：
- 适合"提前几天蹲守、有票了尽快知道"；
- **不适合**"放票瞬间秒抢"——那种要付费云服务器 + 常驻脚本。
- 本方案默认只在**北京时间 07:30–24:00** 监控（深夜基本不会放票，省额度）。窗口由 `ACTIVE_WINDOW_START` / `ACTIVE_WINDOW_END` 两个 Variables 控制，主程序按北京时间做守卫，窗口外的触发会直接跳过（不查询、不推送），所以 cron-job.org 那边不用改。想全天跑就把两个变量都设成同一个值（如 `00:00`），或设为 `00:00` 与 `24:00`。

## 部署步骤

### 第 1 步：建仓库

1. 打开 <https://github.com/new>，登录你的 GitHub 账号；
2. 仓库名随便，如 `ticket-monitor`，选 **Public**；
3. 勾选 **Add a README file**（方便后面操作）；
4. 点 Create repository。

### 第 2 步：上传代码

把这个文件夹里的**全部内容**上传到仓库（网页上传或 git push 都行），确认最终结构是：

```
ticket-monitor/
├── .github/workflows/monitor.yml   ← 定时任务配置
├── ticket_monitor.py               ← 主程序
├── config.json                     ← 配置模板（会被云端覆盖，无需改）
├── stations.json                   ← 站点表缓存
├── state.json                      ← 去重状态（首次可没有，程序会自动建）
└── *.md
```

> 网页版上传 `.github` 这种隐藏文件夹：点 "Add file" → "Create new file"，文件名直接输入 `.github/workflows/monitor.yml`，斜杠会自动建目录，然后把 workflow 内容粘进去。

### 第 3 步：设置 Secrets 和 Variables

进仓库 **Settings → Secrets and variables → Actions**：

**先在 "Secrets" 标签 → New repository secret**，加 1 个：

| Name | Value |
|---|---|
| `PUSHPLUS_TOKEN` | 你的 PushPlus token |

**再点 "Variables" 标签 → New repository variable**，按需要添加（带「可选」字样的可不填，用默认值）：

| Name | Value 示例 | 说明 |
|---|---|---|
| `FROM_STATION` | `北京南` | 出发站中文名 |
| `TO_STATION` | `上海虹桥` | 到达站中文名 |
| `TRAIN_CODE` | `G531` 或 `G531,D2282,G1616` | 车次号，**支持多个**，逗号分隔（中英文逗号均可）。每个车次独立监控、独立去重；同一天多车次同时有票会合并成一条微信。只填一个就是单车次模式 |
| `DATE_MODE` | `weekday` | 日期模式：`weekday`=自动算（推荐，不用手动改日期）；`fixed`=固定日期。不填默认 `weekday` |
| `TARGET_WEEKDAY` | `5` | 星期几（仅 weekday 模式用）：`1`=周一…`5`=周五…`7`=周日。不填默认 `5`（周五） |
| `WEEKS_AHEAD` | `2` | 监控未来几个（仅 weekday 模式用）：`2`=同时监控未来两个周五，每周自动滚动。不填默认 `2` |
| `DATE` | `2026-12-25` | 固定日期（仅 fixed 模式用，UTC/北京时间同口径的纯日期） |
| `HOLIDAY_SHIFT` | `true` | 节假日调整：目标日落在假期内则改监控节前一天（可选，不填默认 `true`；填 `false` 关闭） |
| `CUSTOM_HOLIDAYS` | `[{"name":"元旦","start":"2027-01-01","end":"2027-01-03"}]` | 自定义节假日 JSON 数组（可选，不填则用内置 2027 全年假期）。写在一行、合法 JSON |
| `SEATS` | `二等座,无座` | 关注的席别，逗号分隔（可选，不填默认二等座+无座） |
| `MIN_TICKETS` | `3` | 余票阈值：数字余票需大于此值才算有票（可选，不填默认 3）。显示"有"字视为票充足直接推送 |
| `NOTIFY_MODE` | `always` | 推送模式（可选，不填默认 `always`）：`always`=每次检测到有票都推，持续有票也每次推，不怕错过；`on_change`=仅在"无票→有票"跳变时推一次，持续有票静默 |
| `ACTIVE_WINDOW_START` | `07:30` | 监控窗口开始（北京时间，可选，不填默认 `07:30`）。窗口外的触发直接跳过，不查询不推送 |
| `ACTIVE_WINDOW_END` | `24:00` | 监控窗口结束（北京时间，可选，不填默认 `24:00`）。支持 `24:00`；也支持跨午夜窗口（如 `22:00` 到 `02:00`）。起止相同视为全天 |

> **自动日期如何滚动**：以北京时间为准，每次运行自动取"未来 2 个周五"（不含今天）。今天周三 12-16 → 自动监控 12-18、12-25；过了这周 → 自动变成 12-25、2027-01-01。**你永远不用改日期**，这套配置一次设好长期有效。
>
> **节假日会自动跳过**：若某个周五落在法定假期内（如元旦 1.1、国庆 10.1），程序自动改监控节前一天（12.31、9.30），假期当天不推。内置 2027 全年假期，也可用 `CUSTOM_HOLIDAYS` 补充。另外车次一旦发车，当天即停止监控，不会盯已经开走的车。

### 第 4 步：开启 Actions 读写权限

**Settings → Actions → General**，拉到最下面 "Workflow permissions"：
- 选 **Read and write permissions**（去重状态要提交回仓库，必须开这个）；
- 勾选 "Allow GitHub Actions to create and approve pull requests"（可选，不影响）。

### 第 5 步：测试

1. 点仓库顶部的 **Actions** 标签；
2. 左侧选 "火车票余票监控"，点右侧 **Run workflow** → 绿按钮 **Run workflow**；
3. 等约 30 秒，点进这次运行看日志；
4. 如果有票且状态跳变，微信会收到推送；去 PushPlus 公众号也能看到历史消息。

看到日志里 `配置注入完成...` 且无红字报错，就通了。之后它会按 cron 自动跑。

## 去重状态是怎么跨次保存的？（原理）

GitHub 每次运行都是一台全新的空机器，本地 `state.json` 不会保留。本方案的做法是：
- 每次运行开始时 `git checkout` 拉取仓库里**上次提交**的 `state.json`；
- 脚本更新状态后，workflow 最后一步把新的 `state.json` **自动 commit + push 回仓库**；
- 于是下次运行又能读到最新状态，"无票→有票才提醒"在云端依然生效。

你会看到仓库里每隔几分钟就有一条 `chore: update ticket monitor state` 的提交，这是正常的（状态没变化时会跳过提交）。

## 常见问题

- **Actions 页面红色报错 "Resource not accessible by integration"**：第 4 步的读写权限没开，回去开成 Read and write。
- **日志提示 "缺少必要配置"**：第 3 步的 Secrets / Variables 没设全，注意 Secret 和 Variable 是两个不同标签，别加错地方。
- **推送报 905**：PushPlus 没实名，去 pushplus.plus 个人中心实名。
- **一直查不到车次**：日期超出预售期，或站名/车次填错。看 Actions 日志里的提示。
- **想改车次/日期**：改 Variables 即可，不用动代码，下一次运行自动生效。
- **想停掉**：Actions 页面右上角 "Disable workflow"，或直接删 workflow 文件。

## 三种部署方式对比（回顾）

| 方式 | 成本 | 稳定性 | 适合 |
|---|---|---|---|
| 自己的服务器/NAS | 已有设备 | ★★★★★ | 有常开设备，要求最高稳定性 |
| 电脑 + 计划任务 | 0 元 | ★★★☆☆ | 电脑常开即可 |
| **GitHub Actions** | 0 元 | ★★★☆☆ | 没服务器、想零成本上云，能接受几分钟延迟 |
