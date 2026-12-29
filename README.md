# 有赞「绿手指丰收卡会员」续费提醒名单生成工具

从有赞商家后台抓取「绿手指丰收卡会员」的已成功订单，按会员有效期自动算出**当天需要续费提醒的客户名单**，匹配对应客服后写入**飞书电子表格**（sheet「到期丰收卡会员提醒」）。

## 业务规则

| 项目 | 规则 |
|---|---|
| 筛选条件 | 商品名称 = 绿手指丰收卡会员；订单状态 = 已成功；下单时间 = 最近一年 |
| 到期时间 | 下单时间 + 12 个月（按自然月，如 `2025-12-29` → `2026-12-29`） |
| 提醒日期 | 到期时间 − 1 天（参考值，实际以「到期时间」为准） |
| 输出对象 | 到期时间在未来 7 天内（含今天）的客户 |
| 去重 | 同一客户（按收货人/提货人手机号）有多笔订单时，取最近一次下单计算 |
| 对应客服 | 用「买家手机」到「订单拉新总表」的「首选联系方式」列匹配「对应客服」 |
| 状态 | 新写入默认「待提醒」；其余「已提醒 / 已续费 / 未续费」由人工后续维护 |
| 幂等 | 按订单号去重，已存在的订单不重复写入 |

输出字段（表头）：`姓名 | 手机号 | 买家手机 | 对应客服 | 订单号 | 下单时间 | 到期时间 | 提醒日期 | 商品 | 状态`。

## 功能特性

- **图形界面**：CustomTkinter 现代化 UI，可调商品名称 / 有效期(月) / 下单范围(天)，带运行日志与结果展示。
- **一键生成**：点「生成续费提醒名单」自动完成 登录 → 抓取 → 计算 → 匹配客服 → 写入飞书。
- **登录态持久化**：首次扫码登录一次，之后无需重复登录。
- **打包为 exe**：双击即可运行，无需安装 Python。

## 使用方式

### 方式一：直接运行 exe（推荐）

1. 双击 `dist\丰收卡续费提醒.exe`；
2. 首次会弹出浏览器窗口，**扫码登录有赞后台一次**（登录态保存在 `%LOCALAPPDATA%\youzan_fengshou_reminder\youzan_profile`，之后不再要求登录）；
3. 点击「生成续费提醒名单」；
4. 结果写入飞书「到期丰收卡会员提醒」sheet，完成后可点「打开飞书表格」查看。

> 依赖本机已安装 Playwright 的 Chromium（`playwright install chromium`）。
> 若把 exe 拷到别的电脑，需在新电脑先装好 Chromium。

### 方式二：源码运行

```bash
cd E:\code\youzan_fengshou_reminder
uv run python app.py
```

## 环境搭建（开发用）

本项目用 [uv](https://github.com/astral-sh/uv) 管理 Python 环境与依赖。

```bash
# 安装依赖（自动创建 .venv，Python 3.12）
uv sync

# 安装 Playwright 浏览器
uv run playwright install chromium
```

依赖清单（见 `pyproject.toml`）：

- `playwright` — 浏览器自动化、有赞登录态与订单接口
- `requests` + `python-dotenv` — 飞书 API 访问与凭证读取
- `customtkinter` — 图形界面
- `pyinstaller`（dev）— 打包 exe

飞书凭证：`.env`（`FEISHU_APP_ID` / `FEISHU_APP_SECRET`），源码运行用；`feishu_client.py` 里也有内置兜底值，保证打包后的 exe 无需 `.env` 也能用。

## 打包为 exe

```bash
uv run pyinstaller --noconfirm --onefile --windowed --name FengshouReminder \
  --collect-all playwright --collect-data customtkinter app.py
```

产物在 `dist\FengshouReminder.exe`，重命名为 `丰收卡续费提醒.exe` 即可。

## 目录结构

```
youzan_fengshou_reminder/
├── app.py                         # GUI 主程序（抓取 + 计算 + 匹配客服 + 写飞书）
├── feishu_client.py               # 飞书客户端（认证、wiki 解析、读写表格）
├── .env                           # 飞书应用凭证
├── youzan_fengshou_reminder.py    # 早期命令行版本（已废弃，可删除）
├── main.py                        # uv init 生成的占位文件（可删除）
├── pyproject.toml / uv.lock       # 项目与依赖定义
├── FengshouReminder.spec          # PyInstaller 打包配置（自动生成）
├── dist/
│   └── 丰收卡续费提醒.exe          # 打包产物
└── build/                         # PyInstaller 中间产物（可删除）
```

## 实现原理

1. **登录**：Playwright 以持久化 profile 打开有赞后台订单页，未登录时等待扫码；
2. **取凭证**：登录后直接从 `.youzan.com` 域 cookie 读取 `access_token` 与 `carmen_csrf_token`；
3. **拉数据**：用凭证调用订单查询接口 `gateway.youzan.com/api/youzan.retail.trademanager.order.list.search/1.0.1`，按 `page_size=50` 分页拉全量（筛选 `goods_title`、`order_state_list=[100]`）；
4. **计算**：按业务规则算出当天需提醒客户；
5. **匹配客服**：读「订单拉新总表」的「首选联系方式」「对应客服」两列，用买家手机匹配对应客服；
6. **写飞书**：按订单号去重后，追加写入「到期丰收卡会员提醒」sheet（状态=待提醒）。

## 注意事项

- 打包后的 exe 需要显式指定浏览器目录（已在 `app.py` 中通过 `PLAYWRIGHT_BROWSERS_PATH` 处理）。
- 飞书写入需要应用具备 `sheets:spreadsheet`（完整读写）权限，且目标表格已授权给应用。
- 有赞后台或飞书表格若改版、字段/列位置变化，可能导致抓取或匹配失败，需相应调整 `app.py` 中的配置。
- 「12 个月」按自然月计算（不是固定 365 天），跨月、闰年由 `add_months` 处理。
