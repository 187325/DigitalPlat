# DigitalPlat 自动免费续期脚本

针对 `https://dashboard.digitalplat.org` 的 Python 自动续期工具：复用已保存的登录 cookie；失效时自动拉起本机 Chrome/Edge，填写账号密码、自动点击 Cloudflare Turnstile 并调用登录接口；随后检查账号下所有域名，对 `free_renewal.available == true` 的域名调用免费续期接口，并在续期后重新查询到期日进行验证。

只做**免费 +1 年续期**，不消耗余额、不购买、不转换、不删除域名。

---

## 1. 已确认的接口（逆向结果）

API 前缀：`https://dashboard.digitalplat.org/_panel_api`

| 用途 | 方法与路径 | 说明 |
| --- | --- | --- |
| 获取 CSRF token | `GET /_panel_api/api/security/csrf` | 返回 `{"ok":true,"csrf_token":"..."}`；也可直接读 cookie `panel_csrf_token` |
| 登录 | `POST /_panel_api/api/auth/login` | JSON：`{"email":"...","password":"...","turnstile_token":"..."}`；需要 `X-CSRF-Token`；成功返回 `{"ok":true,"user":{...}}`，并通过 `Set-Cookie` 写入 `panel_session`、`remember_token`、`panel_csrf_token`、`panel_device`、`cf_clearance` 等 cookie |
| 校验会话 | `GET /_panel_api/api/auth/me` | 返回当前 `user`；未登录返回 401 |
| 域名列表 | `GET /_panel_api/api/domains?page=1&per_page=100` | 返回 `{"ok":true,"domains":[...],"pagination":{"page":1,"per_page":100,"total":3,"has_more":false}}` |
| 域名详情 | `GET /_panel_api/api/domains/{domain}` | 返回 `{"ok":true,"domain":{...}}` |
| 续期报价 | `POST /_panel_api/api/domains/{domain}/renewal-quote` | JSON：`{"years":1}`；实测返回 300 分（$3.00/年）的付费续期报价，不产生变更 |
| 免费续期 | `POST /_panel_api/api/domains/{domain}/renew` | JSON：`{"renewal_type":"free","years":1}`；需要 `X-CSRF-Token` 与唯一 `Idempotency-Key`（UUID）；成功返回 `{"ok":true,"domain":{...}}` |

### 免费续期规则

- 前端判断条件：`domain.free_renewal.available === true`。
- 免费续期在到期前 120 天开放，持续到域名进入 pending deletion；一次增加 1 年。
- 前端页面说明：*Free renewal opens 120 days before expiration and remains available until the domain enters pending deletion. It adds one year to your current expiration date.*
- `domain.free_renewal.opens_at` 给出预计开放日期，脚本会打印距离开放还有多少天。
- 任何写操作（POST）必须带 `X-CSRF-Token`；若返回 `code=csrf_failed`，脚本会刷新 token 并使用**同一个** `Idempotency-Key` 重试一次。

### 当前账号实测状态（2026-12-16）

| 域名 | 到期日 | 免费续期可用 | 预计开放 |
| --- | --- | --- | --- |
| `feike.dpdns.org` | 2027-05-06 | 否 | 2027-01-06 |
| `ruizi.dpdns.org` | 2027-12-24 | 否 | 2027-08-26 |
| `tostos.dpdns.org` | 2027-05-07 | 否 | 2027-01-07 |

账号额度 3/4，余额 $0.00，未开启两步验证。

---

## 2. 目录结构

```text
DigitalPlat自动续期/
├─ digitalplat_renew.py      # 主脚本（API 客户端 + 自动登录 + 续期 + 定时任务）
├─ Windows一键部署.bat        # Windows 一键部署入口（自动请求管理员权限）
├─ Windows一键部署.ps1        # Windows 一键部署脚本（环境/依赖/配置/计划任务）
├─ Linux一键部署.sh           # Linux 一键部署脚本（依赖/Chrome/虚拟环境/cron）
├─ config.json               # 账号、调度时间等配置
├─ config.example.json       # 配置模板
├─ requirements.txt          # Python 依赖
├─ tests/test_renewal.py     # 离线单元测试（10 项，不访问真实账号）
├─ data/
│  ├─ cookies.json           # 登录后的 cookie（自动生成，含会话凭证，勿外传）
│  ├─ state.json             # 每个域名最近检查/续期结果
│  ├─ last_login.json        # 最近一次登录摘要（不含密码）
│  └─ chrome_profile/        # 自动登录使用的独立 Chrome 配置目录
├─ logs/renewal.log          # 运行日志（UTF-8）
└─ recon/                    # 仅保留精简的实测结果，可删除
```

---

## 3. 安装依赖

需要 Python 3.10+ 与本机已安装的 Chrome 或 Edge。

```powershell
py -m pip install -r requirements.txt
```

说明：

- `curl_cffi` 用于模拟 Chrome 指纹并携带 cookie 调用 API。
- `playwright` 通过 CDP 连接本机 Chrome，无需额外执行 `playwright install`。

---

## 4. 使用

```powershell
# 只检查，不发续期请求（推荐先跑）
py -u digitalplat_renew.py --dry-run

# 检查，并在免费续期可用时执行续期（默认行为）
py -u digitalplat_renew.py --once

# 忽略已保存 cookie，强制走浏览器自动登录
py -u digitalplat_renew.py --force-login --dry-run

# 只检查指定域名（可多次传入）
py -u digitalplat_renew.py --dry-run --domain feike.dpdns.org

# 输出纯 JSON（stdout 只有 JSON，日志写入 logs/renewal.log）
py -u digitalplat_renew.py --dry-run --json

# 常驻进程：每天 09:10 检查一次
py -u digitalplat_renew.py --daemon --at 09:10
```

> Windows 下如果直接运行 `py digitalplat_renew.py` 遇到无输出/异常退出码，请加 `-u`，或使用绝对路径的 `python.exe`。

### 自动登录流程

1. 优先读取 `data/cookies.json`，调用 `GET /api/auth/me` 校验；有效则直接复用。
2. cookie 缺失或返回 401 时，启动独立 Chrome（CDP 调试端口 + `data/chrome_profile`）。
3. Playwright 连接 CDP，打开 `/auth/login`，填写邮箱密码。
4. 等待 Turnstile 组件初始化约 25 秒，定位 `challenges.cloudflare.com` iframe，点击复选框（相对 iframe 偏移 `+26, +39`）。
5. 轮询 `window.turnstile.getResponse()` 直到拿到 token。
6. 在页面上下文 `fetch('/_panel_api/api/auth/login')` 提交账号密码与 `turnstile_token`，捕获 `Set-Cookie`。
7. 保存 `digitalplat.org` 相关 cookie 到 `data/cookies.json`，并调用 `/api/auth/me` 再校验一次。
8. 登录失败最多重试 3 次；账号若开启两步验证会明确报错退出。

首次自动登录实测约 70 秒（大部分时间用于等待 Turnstile 初始化）。

### 续期流程

1. `GET /api/domains` 分页拉取全部域名。
2. 对每个域名判断 `free_renewal.available`：
   - `false`：记录跳过，输出开放日期与剩余天数；
   - `true` 且 `--dry-run`：只报告“可续期”，不发 POST；
   - `true` 且非 dry-run：POST `/api/domains/{domain}/renew`，带 `Idempotency-Key`，随后独立调用 `GET /api/domains/{domain}` 确认到期日确实变大。
3. 单个域名失败不会中断其他域名；若途中 401/会话失效，会重新登录并重试整轮一次。
4. 结果写入 `data/state.json` 与 `logs/renewal.log`。

---

## 5. 定时运行

### 方式 0：一键部署脚本（Windows / Linux）

两个脚本都会自动完成：检查/安装 Python 3.10+、检查/安装 Chrome、创建 `.venv` 并安装依赖、生成或补全 `config.json`、注册定时任务（Windows 计划任务 / Linux cron），最后用浏览器执行一次 `--force-login --dry-run` 验证（会打开 Chrome 并自动过 Turnstile，约 1–2 分钟）。

**从 GitHub 直接通过 curl 一键执行**

仓库地址：`https://github.com/187325/DigitalPlat`（分支 `main`）。以下命令会自动把仓库文件下载到 `~/DigitalPlat自动续期`（Windows 为 `$HOME\DigitalPlat自动续期`），缺少项目文件时部署脚本会自行拉取仓库压缩包，因此可以直接 `curl | bash` / `irm | iex` 执行。

Linux（Debian/Ubuntu 优先）：

```bash
curl -fsSL https://raw.githubusercontent.com/187325/DigitalPlat/main/Linux%E4%B8%80%E9%94%AE%E9%83%A8%E7%BD%B2.sh | bash

# 自定义每日运行时间
curl -fsSL https://raw.githubusercontent.com/187325/DigitalPlat/main/Linux%E4%B8%80%E9%94%AE%E9%83%A8%E7%BD%B2.sh | bash -s -- --times "09:10,21:10"

# 非交互提供账号密码（管道执行时推荐）
curl -fsSL https://raw.githubusercontent.com/187325/DigitalPlat/main/Linux%E4%B8%80%E9%94%AE%E9%83%A8%E7%BD%B2.sh | DIGITALPLAT_EMAIL="you@example.com" DIGITALPLAT_PASSWORD="your-password" bash -s -- --skip-test
```

Windows（请以管理员身份打开 PowerShell 后执行）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm 'https://raw.githubusercontent.com/187325/DigitalPlat/main/Windows%E4%B8%80%E9%94%AE%E9%83%A8%E7%BD%B2.ps1' | iex"
```

> 说明：`curl | bash` 模式下账号密码缺失时会从 `/dev/tty` 交互读取，不会占用脚本管道；也可以通过 `DIGITALPLAT_EMAIL` / `DIGITALPLAT_PASSWORD` 环境变量传入。Windows 的 `irm | iex` 方式如需自定义参数（如 `-SkipTest`、`-NoSchedule`、`-Times`），请改为先下载仓库再运行 `Windows一键部署.bat` 或 `Windows一键部署.ps1`。上述命令要求 `main` 分支已包含最新脚本。

**Windows（推荐直接用这个）**

1. 双击 `Windows一键部署.bat`（会弹出 UAC 请求管理员权限）。
2. 若 `config.json` 里已有账号密码则直接复用；没有则按提示输入邮箱和密码（密码不回显、不打印）。
3. 脚本默认每天 `09:10` 和 `21:10` 注册计划任务，任务名 `DigitalPlatAutoRenew`，并运行一次强制登录 dry-run。
4. 也可以从管理员 PowerShell 手动运行并自定义时间：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Windows一键部署.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\Windows一键部署.ps1 -Times "09:10,21:10"
powershell -NoProfile -ExecutionPolicy Bypass -File .\Windows一键部署.ps1 -SkipTest -NoSchedule
```

参数：`-SkipTest` 跳过浏览器验证；`-NoSchedule` 不注册任务；`-Times "HH:mm,HH:mm"` 自定义每日运行时间；`-TaskName` 自定义任务名。也可用环境变量 `DIGITALPLAT_EMAIL` / `DIGITALPLAT_PASSWORD` 非交互提供凭据。脚本会自动回退 pip 镜像（默认源 → `https://pypi.org/simple` → 阿里云 HTTPS），避免系统 pip 配置了不可信的 HTTP 源时安装失败。

**Linux（Debian/Ubuntu 优先，也兼容 dnf/yum/pacman 系）**

建议用有 `sudo` 权限的普通用户执行（不要把整个脚本用 `sudo` 跑，否则虚拟环境和 crontab 会归 root）：

```bash
chmod +x Linux一键部署.sh
./Linux一键部署.sh

# 可选参数
./Linux一键部署.sh --times "09:10,21:10"
./Linux一键部署.sh --skip-test --no-schedule

# 非交互提供凭据
DIGITALPLAT_EMAIL="you@example.com" DIGITALPLAT_PASSWORD="your-password" ./Linux一键部署.sh
```

脚本会通过 `sudo` 安装系统包、Python venv、xvfb 和 Chrome/Chromium，创建 `.venv`，把 cron 条目写入当前用户的 crontab（带 `# digitalplat-auto-renew` 标记，重复运行会替换旧条目而不是叠加），并在 `xvfb-run` 下执行一次浏览器登录 dry-run。注意：cron 使用系统本地时区；如果服务器是 UTC，请把 `--times` 写成对应的 UTC 时间（例如北京时间 09:10/21:10 对应 `01:10,13:10`）。

### 方式 A：Windows 计划任务（手动）

```powershell
# 注册：每天 09:10 执行一次
py -u digitalplat_renew.py --install-task --at 09:10

# 查看
schtasks /Query /TN "DigitalPlatAutoRenew"

# 删除
py -u digitalplat_renew.py --uninstall-task
```

- 任务名由 `config.json` 的 `task_name` 指定（默认 `DigitalPlatAutoRenew`）。
- 任务动作使用当前 Python 解释器的绝对路径执行 `digitalplat_renew.py --once`。
- `schtasks` 创建的是当前用户登录时运行的任务；若机器长期无人登录，请改为在“任务计划程序”中配置“无论用户是否登录都运行”，并确保浏览器可正常启动。
- 当前会话注册时若提示 `Access is denied`，说明进程未提权或被策略限制；请用**管理员身份**打开 PowerShell 重跑 `--install-task`，或直接在“任务计划程序”图形界面创建基本任务（每天 09:10，操作填 `python.exe` 绝对路径，参数 `digitalplat_renew.py --once`，起始于本目录）。
- 注册失败不会影响脚本本身，仍可手动运行或使用下方常驻模式。

### 方式 B：常驻守护进程

```powershell
py -u digitalplat_renew.py --daemon --at 09:10
```

守护进程按本机时间每天执行一轮，Ctrl+C 退出。

### 方式 C：GitHub Actions（可选，仓库已内置 `.github/workflows/renew.yml`）

1. 将仓库推送到 GitHub，不要提交 `config.json`、`data/`、`logs/`、`recon/`（`.gitignore` 已排除）。
2. 在仓库 `Settings -> Secrets and variables -> Actions` 添加 Secrets：
   - `DIGITALPLAT_EMAIL`
   - `DIGITALPLAT_PASSWORD`
3. 默认使用 `ubuntu-latest`，每天 01:10 / 13:10 UTC（北京时间 09:10 / 21:10）强制重新登录并检查续期；可在 Actions 页面手动触发，默认 `dry_run=true`。
4. 如果日志显示 Turnstile 登录失败（GitHub 托管机房 IP 可能被 Cloudflare 重点风控），在仓库 `Variables` 添加 `DIGITALPLAT_RUNNER=self-hosted`，并在自己的 Windows 电脑上注册 GitHub self-hosted runner（需安装 Python 3.10+、Google Chrome、`pip install -r requirements.txt`）。工作流会自动走 Windows 分支，复用本机浏览器环境。

> 注意：官方 Developer API（`https://domain-api.digitalplat.org/api/v1`，Bearer `dp_live_...`）实测只能续期 registered 域名；对当前这几个 `operated` 免费 `.dpdns.org` 域名调用 `POST /api/v1/domains/{domain}/renew` 返回 `404 registered_domain_not_found`，`registry/quotes` 返回 `invalid_registry_operation`。因此本脚本必须走面板登录会话 + `/_panel_api/api/domains/{domain}/renew`，无法用静态 API Key 完全替代浏览器登录。

### 方式 D：Linux 本机 / 服务器（cron 或 systemd timer）

可以，脚本已按 Linux 兼容编写：自动查找 `/usr/bin/google-chrome*` 或 `/usr/bin/chromium*`，非 Windows 使用进程组清理 Chrome；Linux 下自动加 `--disable-dev-shm-usage`，root/容器环境自动加 `--no-sandbox`。`--install-task` 是 Windows 专用，Linux 请用 cron/systemd。

```bash
# Ubuntu/Debian 依赖（Chromium 需要 xvfb 提供显示）
sudo apt-get update
sudo apt-get install -y python3 python3-pip python3-venv xvfb fonts-liberation fonts-noto-cjk \
  google-chrome-stable || true
# 如果仓库里没有 google-chrome-stable，请先按 Google 官方方式安装 Chrome .deb

cd /opt/digitalplat
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

export DIGITALPLAT_EMAIL="you@example.com"
export DIGITALPLAT_PASSWORD="你的密码"
xvfb-run -a -s "-screen 0 1366x950x24" python -u digitalplat_renew.py --force-login --dry-run
```

cron 示例（北京时间每天 09:10 / 21:10；若服务器是 UTC，改为 `10 1,13 * * *`）：

```cron
10 9,21 * * * cd /opt/digitalplat && xvfb-run -a -s "-screen 0 1366x950x24" .venv/bin/python -u digitalplat_renew.py --force-login --once >> logs/cron.log 2>&1
```

> 也可以直接用仓库里的 GitHub Actions Ubuntu 分支，无需自己装环境；但 GitHub 托管 IP 是否被 Turnstile 放行需实际看一次日志。

---

## 6. 配置

`config.json`：

```json
{
  "email": "you@example.com",
  "password": "***",
  "base_url": "https://dashboard.digitalplat.org",
  "schedule_time": "09:10",
  "task_name": "DigitalPlatAutoRenew",
  "data_dir": "data",
  "log_dir": "logs"
}
```

支持环境变量覆盖：

- `DIGITALPLAT_EMAIL`
- `DIGITALPLAT_PASSWORD`
- `DIGITALPLAT_BASE_URL`
- `CHROME_PATH`（指定 Chrome/Edge 可执行文件路径）

安全提醒：`config.json` 当前以明文保存密码，`data/cookies.json` 保存了可直接登录的会话 cookie。不要将目录打包发给他人；如怀疑泄露，请在官网修改密码并退出所有会话。

---

## 7. 返回值

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（`--once`/`--dry-run` 下所有域名均无失败） |
| `1` | 有域名续期失败，或运行期 API/配置错误 |
| `2` | 登录失败、认证失败、配置缺失、依赖缺失 |
| `130` | 用户 Ctrl+C 中断 |

---

## 8. 测试与验证

离线单元测试（mock，不访问真实账号）：

```powershell
py -m unittest discover -s tests -v
```

当前 10 项测试全部通过，覆盖：

- 不可续期时跳过且不发请求；
- 续期请求路径、JSON body、UUID `Idempotency-Key`；
- 续期后二次 GET 校验到期日；
- 单域名失败不影响其他域名；
- 到期日未变化判定为失败；
- `--dry-run` 不产生 POST；
- `--domain` 过滤；
- CSRF 失败时刷新 token 且保持同一 `Idempotency-Key` 重试一次；
- 503 等临时错误自动重试且复用同一 `Idempotency-Key`；
- 401 抛出认证错误。

实测记录（2026-12-16）：

- cookie 复用模式 `--dry-run`：成功读取 3 个域名，均未开放，退出码 0。
- 强制浏览器登录 `--force-login --dry-run`：成功获取 Turnstile token、登录接口 HTTP 200、保存 7 个 cookie、`/api/auth/me` 校验通过。
- 真实 `--once`：3 个域名均未开放，跳过，未调用续期接口，退出码 0。
- `--dry-run --json`：stdout 为合法 JSON。

---

## 9. 限制与排查

- 仅实现**免费续期**；付费/余额续期（300 分/年）未实现，避免误扣费。
- 若账号启用两步验证，自动登录无法完成，脚本会报错退出。
- 页面/接口改版时，需更新选择器、API 路径或 Turnstile iframe 点击偏移。
- 自动登录会打开可见的 Chrome 窗口，请勿在登录期间关闭；运行结束后脚本会自行清理本次启动的 Chrome 进程树。
- 日志文件：`logs/renewal.log`；加 `--verbose` 可输出调试信息。
- 若 cookie 提前失效，脚本会自动尝试重新登录；若登录失败，请先运行一次 `--force-login --dry-run -v` 观察浏览器窗口。

### 稳定性说明（为什么不能承诺“100% 不出问题”）

任何依赖第三方网页、Cloudflare Turnstile、账号状态的自动续期都不可能数学意义上 100% 保证成功。已做的工程加固：

- 请求级：网络异常/HTTP 429/5xx 指数退避重试；POST 始终复用同一个 UUID `Idempotency-Key`，避免响应丢失导致重复提交；CSRF 失效自动刷新重试；单域名失败隔离；续期后二次 GET 验证到期日确实增加。
- 运行级：workflow 内最多 3 次整轮重试（认证失败不盲目重试，避免账号风控）；每天两次检查窗口；手动触发默认 dry-run；支持 `vars.DIGITALPLAT_RUNNER=self-hosted` 使用本机 Chrome。
- 已验证：2026-12-16 本地复用 cookie dry-run 与强制浏览器登录 dry-run 均成功读取 3 个域名，10 项离线单测通过。
- 仍存在的外部风险：Cloudflare 策略变化、站点接口改版、账号新增两步验证、GitHub 托管 IP 被 Turnstile 拦截、机器关机等。因此 GitHub 托管 runner 仅作为备选，**最稳的是本机/自托管 runner + 每日多次检查**；并建议在免费续期窗口开启后观察一次实际续期日志。
