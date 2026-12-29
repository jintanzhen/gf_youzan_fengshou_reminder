# -*- coding: utf-8 -*-
"""有赞「绿手指丰收卡会员」续费提醒名单 生成工具（GUI 版）"""
import calendar
import datetime as dt
import json
import os
import queue
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import customtkinter as ctk
from playwright.sync_api import sync_playwright

from feishu_client import client_from_env

# 打包成 exe 后，Playwright 默认会在解压目录下找浏览器；
# 这里显式指向全局浏览器目录（playwright install 的默认位置）。
_local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path(_local_app_data) / "ms-playwright"))

# ===== 配置 =====
ORDER_STATE_LIST = "[100]"   # 100 = 已成功
ORDER_URL = "https://store.youzan.com/v2/order/query?#/?orderStateList=100&timeType=book_time&pageNo=1"
API_PATH = "/api/youzan.retail.trademanager.order.list.search/1.0.1"
API_HOST = "https://gateway.youzan.com"

DEFAULT_GOODS = "绿手指丰收卡会员"
DEFAULT_MONTHS = "12"
DEFAULT_DAYS = "365"
REMIND_DAYS = 7   # 提醒窗口：到期时间在未来 N 天内（含今天）

# ===== 飞书输出配置 =====
FEISHU_TARGET_TOKEN = "AB7SsNyAahT7iTtlRIQczNF3nfd"   # 目标电子表格 token
FEISHU_TARGET_SHEET = "245263"                          # 「到期丰收卡会员提醒」sheet id
FEISHU_SOURCE_TOKEN = "FeYewrVp6iKqXZkTvbdcLbQKnnh"     # 源电子表格 token
FEISHU_SOURCE_SHEET = "655411"                          # 「订单拉新总表（25年11月起）」sheet id
FEISHU_TARGET_URL = "https://le8409eion.feishu.cn/sheets/AB7SsNyAahT7iTtlRIQczNF3nfd"
# 源表：第 2 行是表头，数据从第 3 行开始；首选联系方式=第8列、对应客服=第19列
SOURCE_PHONE_COL = 8
SOURCE_KEFU_COL = 19
SOURCE_DATA_START_ROW = 3
# 目标表输出表头
FEISHU_HEADERS = ["姓名", "手机号", "买家手机", "对应客服", "订单号",
                  "下单时间", "到期时间", "提醒日期", "商品", "状态"]
STATUS_PENDING = "待提醒"
STATUS_OPTIONS = ["待提醒", "已提醒", "已续费", "未续费"]   # 状态下拉选项


def _app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "youzan_fengshou_reminder"


USER_DATA_DIR = _app_data_dir() / "youzan_profile"   # 登录态持久化


def add_months(d: dt.datetime, months: int) -> dt.datetime:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def build_api_url(access_token: str, csrf: str, page_no: int, page_size: int,
                  start_ms: int, end_ms: int, goods_title: str) -> str:
    q = {
        "access_token": access_token,
        "source": "WEB_BACK_END",
        "idempotent_no": str(int(time.time() * 1000)),
        "retail_source": "WEB-RETAIL-AJAX",
        "page_no": str(page_no),
        "page_size": str(page_size),
        "time_type": "book_time",
        "search_label": "order_nos",
        "goods_title": goods_title,
        "shop_kdt_ids": "[]",
        "sort": "0",
        "start_time": str(start_ms),
        "end_time": str(end_ms),
        "order_state_list": ORDER_STATE_LIST,
        "support_product": "true",
        "carmen_csrf_token": csrf,
        "bifrost_csrf_token": csrf,
    }
    return API_HOST + API_PATH + "?" + urllib.parse.urlencode(q)


def contact_of(f: dict):
    rn = (f.get("receiver_name") or "").strip()
    rt = (f.get("receiver_tel") or "").strip()
    sn = (f.get("self_fetch_user") or "").strip()
    su = (f.get("self_fetch_tel") or "").strip()
    name = rn if rn not in ("", "-") else sn
    phone = rt if rt not in ("", "-") else su
    return name, phone


def flatten(o: dict) -> dict:
    mi = o.get("main_order_info") or {}
    ad = o.get("order_address_info") or {}
    sf = ad.get("self_fetch_info") or {}
    by = o.get("buyer_info") or {}
    items = []
    for it in (o.get("item_info") or []):
        g = {}
        try:
            g = json.loads(it.get("goods_info") or "{}")
        except Exception:
            pass
        num = it.get("num")
        items.append(f"{g.get('title', '')} x{num / 1000 if num else 0:g}")
    return {
        "no": mi.get("order_no"),
        "create_time": mi.get("create_time"),
        "receiver_name": ad.get("receiver_name"),
        "receiver_tel": ad.get("receiver_tel"),
        "self_fetch_user": sf.get("user_name"),
        "self_fetch_tel": sf.get("user_tel"),
        "buyer_name": by.get("name"),
        "buyer_phone": by.get("buyer_phone"),
        "items": "|".join(items),
    }


def publish_to_feishu(rows, progress):
    """把名单写入飞书：匹配对应客服、加状态、按订单号去重后追加。返回 (新增条数, 跳过条数)。"""
    client = client_from_env()

    # 1. 读源表「首选联系方式 -> 对应客服」映射
    progress("正在读取客服映射表……")
    src_sheet = client.get_sheet_by_id(FEISHU_SOURCE_TOKEN, FEISHU_SOURCE_SHEET)
    src_rows = int(src_sheet.get("row_count") or 0)
    phones = client.read_column(FEISHU_SOURCE_TOKEN, FEISHU_SOURCE_SHEET,
                                SOURCE_PHONE_COL, src_rows, start_row=SOURCE_DATA_START_ROW)
    kefus = client.read_column(FEISHU_SOURCE_TOKEN, FEISHU_SOURCE_SHEET,
                               SOURCE_KEFU_COL, src_rows, start_row=SOURCE_DATA_START_ROW)
    mapping = {}
    for p, k in zip(phones, kefus):
        p = str(p).strip() if p not in (None, "") else ""
        k = str(k).strip() if k not in (None, "") else ""
        if p:
            mapping[p] = k
    progress(f"客服映射读取完成，共 {len(mapping)} 条")

    # 2. 组装输出行（加对应客服 + 状态）
    out_rows = []
    for r in rows:
        phone = str(r.get("买家手机") or r.get("手机号") or "").strip()
        kefu = mapping.get(phone, "")
        out_rows.append([
            r.get("姓名") or "",
            r.get("手机号") or "",
            r.get("买家手机") or "",
            kefu,
            r.get("订单号") or "",
            r.get("下单时间") or "",
            r.get("到期时间") or "",
            r.get("提醒日期") or "",
            r.get("商品") or "",
            STATUS_PENDING,
        ])

    # 3. 读目标表现有「订单号」，按订单号去重
    dst_sheet = client.get_sheet_by_id(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET)
    dst_headers = client.read_headers(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET,
                                      int(dst_sheet.get("column_count") or 20))
    has_header = any(h for h in dst_headers)
    existing = set()
    if has_header:
        try:
            order_idx = dst_headers.index("订单号") + 1
        except ValueError:
            order_idx = 5
        dst_rows = int(dst_sheet.get("row_count") or 0)
        col_vals = client.read_column(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET,
                                      order_idx, dst_rows, start_row=2)
        existing = {str(x).strip() for x in col_vals if x not in (None, "")}

    new_rows = [r for r in out_rows if (r[4] or "").strip() not in existing]

    # 4. 写表头（若空）+ 追加新行
    if not has_header:
        client.append_values(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET, [FEISHU_HEADERS])
        progress("已写入表头")
    if new_rows:
        client.append_values(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET, new_rows)

    # 5. 设置「状态」列下拉列表（J 列，覆盖到当前 grid 行数）
    try:
        cur = client.get_sheet_by_id(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET)
        grid_rows = max(int(cur.get("row_count") or 0), 200)
        client.set_dropdown(FEISHU_TARGET_TOKEN, FEISHU_TARGET_SHEET,
                            f"J2:J{grid_rows}", STATUS_OPTIONS)
    except Exception as e:  # noqa: BLE001
        progress(f"设置状态下拉列表失败（可忽略）：{e}")

    return len(new_rows), len(rows) - len(new_rows)


def run_reminder(progress, goods_title: str, valid_months: int, days_back: int):
    """执行完整流程，返回 (rows, output_path)。progress(str) 回调输出日志。"""
    today = dt.date.today()
    start_ms = int(dt.datetime.combine(today - dt.timedelta(days=days_back), dt.time.min).timestamp() * 1000)
    end_ms = int(dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min).timestamp() * 1000)

    with sync_playwright() as p:
        progress("正在启动浏览器……")
        ctx = p.chromium.launch_persistent_context(
            str(USER_DATA_DIR), headless=False, args=["--start-maximized"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        progress("正在打开有赞后台……")
        page.goto(ORDER_URL, wait_until="domcontentloaded", timeout=60000)

        # 等待登录完成
        if "account.youzan.com" in page.url:
            progress("检测到未登录，请在弹出的浏览器中扫码登录……")
            deadline = time.time() + 900
            while "account.youzan.com" in page.url and time.time() < deadline:
                time.sleep(2)
            if "account.youzan.com" in page.url:
                progress("登录超时，请重新点击生成。")
                ctx.close()
                return [], None

        # 已登录：直接从 cookie 读取 access_token / csrf
        progress("已登录，正在读取登录凭证……")
        access = csrf = None
        for _ in range(30):
            for c in ctx.cookies():
                if c["name"] == "access_token":
                    access = c["value"]
                elif c["name"] == "carmen_csrf_token":
                    csrf = c["value"]
            if access and csrf:
                break
            time.sleep(1)

        if not access or not csrf:
            progress("未能获取登录凭证，请关闭浏览器窗口后重新点击生成。")
            ctx.close()
            return [], None

        all_orders = []
        page_no = 1
        total = None
        while True:
            url = build_api_url(access, csrf, page_no, 50,
                                start_ms, end_ms, goods_title)
            try:
                j = ctx.request.get(url).json()
            except Exception as e:
                progress(f"接口请求失败：{e}")
                break
            if j.get("code") != 200:
                progress(f"接口错误：{j.get('message')} ({j.get('code')})")
                break
            arr = (j.get("data") or {}).get("data") or []
            total = (j.get("data") or {}).get("total")
            all_orders.extend(arr)
            progress(f"正在拉取订单 {len(all_orders)}/{total} ……")
            if not arr or len(arr) < 50 or (total and len(all_orders) >= total):
                break
            page_no += 1
        ctx.close()

    # ===== 计算续费提醒名单 =====
    latest = {}
    for o in all_orders:
        f = flatten(o)
        ct = f.get("create_time")
        if not ct:
            continue
        create_dt = dt.datetime.fromtimestamp(int(ct) / 1000.0)
        name, phone = contact_of(f)
        key = phone or name or f.get("no")
        if key not in latest or create_dt > latest[key][0]:
            latest[key] = (create_dt, f)

    rows = []
    for _key, (create_dt, f) in latest.items():
        expiry = add_months(create_dt, valid_months)
        days_left = (expiry.date() - today).days
        if days_left < 0 or days_left >= REMIND_DAYS:
            continue
        remind = expiry - dt.timedelta(days=1)
        name, phone = contact_of(f)
        rows.append({
            "姓名": name or "",
            "手机号": phone or "",
            "订单号": f.get("no") or "",
            "下单时间": create_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "到期时间": expiry.strftime("%Y-%m-%d"),
            "提醒日期": remind.strftime("%Y-%m-%d"),
            "商品": f.get("items") or "",
            "买家昵称": f.get("buyer_name") or "",
            "买家手机": f.get("buyer_phone") or "",
        })
    rows.sort(key=lambda r: r["下单时间"])

    # ===== 写入飞书 =====
    written, skipped = publish_to_feishu(rows, progress)
    progress(f"已写入飞书 {written} 条（跳过已有 {skipped} 条）")
    return rows, {"written": written, "skipped": skipped, "url": FEISHU_TARGET_URL}


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("有赞 · 丰收卡会员续费提醒")
        self.geometry("680x640")
        self.minsize(640, 600)
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("green")

        self.q = queue.Queue()
        self.worker = None
        self._build_ui()
        self.after(100, self._poll)

    def _build_ui(self):
        pad = {"padx": 18, "pady": 6}

        # 标题
        ctk.CTkLabel(self, text="丰收卡会员 · 续费提醒", font=("Microsoft YaHei", 22, "bold"),
                     text_color="#1f7a3d").pack(anchor="w", **pad)
        ctk.CTkLabel(self, text="根据「绿手指丰收卡会员」订单，生成当天需要续费提醒的客户名单",
                     font=("Microsoft YaHei", 12), text_color="#666666").pack(anchor="w", padx=18)

        # 设置区
        form = ctk.CTkFrame(self, fg_color="transparent")
        form.pack(fill="x", padx=18, pady=(10, 4))
        form.columnconfigure(1, weight=1)

        ctk.CTkLabel(form, text="商品名称", font=("Microsoft YaHei", 13)).grid(row=0, column=0, sticky="w", pady=4)
        self.entry_goods = ctk.CTkEntry(form, font=("Microsoft YaHei", 13))
        self.entry_goods.grid(row=0, column=1, sticky="ew", pady=4, padx=8)
        self.entry_goods.insert(0, DEFAULT_GOODS)

        ctk.CTkLabel(form, text="有效期(月)", font=("Microsoft YaHei", 13)).grid(row=1, column=0, sticky="w", pady=4)
        self.entry_months = ctk.CTkEntry(form, width=100, font=("Microsoft YaHei", 13))
        self.entry_months.grid(row=1, column=1, sticky="w", pady=4, padx=8)
        self.entry_months.insert(0, DEFAULT_MONTHS)

        ctk.CTkLabel(form, text="下单范围(天)", font=("Microsoft YaHei", 13)).grid(row=2, column=0, sticky="w", pady=4)
        self.entry_days = ctk.CTkEntry(form, width=100, font=("Microsoft YaHei", 13))
        self.entry_days.grid(row=2, column=1, sticky="w", pady=4, padx=8)
        self.entry_days.insert(0, DEFAULT_DAYS)

        # 主按钮
        self.btn = ctk.CTkButton(self, text="生成续费提醒名单", height=44,
                                 font=("Microsoft YaHei", 15, "bold"),
                                 command=self.start)
        self.btn.pack(fill="x", padx=18, pady=(8, 4))

        # 日志
        ctk.CTkLabel(self, text="运行日志", font=("Microsoft YaHei", 13, "bold")).pack(anchor="w", padx=18, pady=(6, 0))
        self.logbox = ctk.CTkTextbox(self, height=200, font=("Microsoft YaHei", 12), wrap="word")
        self.logbox.pack(fill="both", expand=True, padx=18, pady=4)
        self.logbox.configure(state="disabled")

        # 结果区
        result = ctk.CTkFrame(self, fg_color="#eef7f0", corner_radius=8)
        result.pack(fill="x", padx=18, pady=8)
        self.result_label = ctk.CTkLabel(result, text="尚未生成", font=("Microsoft YaHei", 14, "bold"),
                                         text_color="#1f7a3d")
        self.result_label.pack(anchor="w", padx=12, pady=(10, 2))
        self.path_label = ctk.CTkLabel(result, text="", font=("Microsoft YaHei", 11), text_color="#555555", wraplength=600)
        self.path_label.pack(anchor="w", padx=12, pady=(0, 2))
        self.open_btn = ctk.CTkButton(result, text="打开飞书表格", width=160, state="disabled",
                                      font=("Microsoft YaHei", 12), command=self.open_flybook)
        self.open_btn.pack(anchor="w", padx=12, pady=(4, 10))

        self._log("就绪。首次使用需在弹出的浏览器中扫码登录一次。")

    def start(self):
        if self.worker and self.worker.is_alive():
            return
        goods = self.entry_goods.get().strip() or DEFAULT_GOODS
        try:
            months = int(self.entry_months.get().strip() or DEFAULT_MONTHS)
        except ValueError:
            months = int(DEFAULT_MONTHS)
        try:
            days = int(self.entry_days.get().strip() or DEFAULT_DAYS)
        except ValueError:
            days = int(DEFAULT_DAYS)

        self.btn.configure(state="disabled", text="正在生成，请稍候……")
        self.result_label.configure(text="正在生成……")
        self.path_label.configure(text="")
        self.open_btn.configure(state="disabled")
        self.worker = threading.Thread(target=self._worker, args=(goods, months, days), daemon=True)
        self.worker.start()

    def _worker(self, goods, months, days):
        try:
            rows, info = run_reminder(self._post, goods, months, days)
            self.q.put(("done", rows, info))
        except Exception as e:  # noqa: BLE001
            self.q.put(("error", str(e)))

    def _post(self, msg):
        self.q.put(("log", msg))

    def _poll(self):
        try:
            while True:
                item = self.q.get_nowait()
                if item[0] == "log":
                    self._log(item[1])
                elif item[0] == "done":
                    self._done(item[1], item[2])
                elif item[0] == "error":
                    self._log(f"发生错误：{item[1]}")
                    self.btn.configure(state="normal", text="生成续费提醒名单")
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _log(self, msg):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _done(self, rows, info):
        self.btn.configure(state="normal", text="生成续费提醒名单")
        n = len(rows)
        written = (info or {}).get("written", 0)
        skipped = (info or {}).get("skipped", 0)
        self.result_label.configure(text=f"当天需提醒客户数：{n} 人")
        self.path_label.configure(text=f"已写入飞书 {written} 条（跳过已有 {skipped} 条）")
        self.open_btn.configure(state="normal" if info else "disabled")
        if n == 0:
            self._log("当天没有需要续费提醒的客户。")
        else:
            self._log(f"完成：已写入飞书 {written} 条，跳过 {skipped} 条。")

    def open_flybook(self):
        if FEISHU_TARGET_URL:
            webbrowser.open(FEISHU_TARGET_URL)


if __name__ == "__main__":
    app = App()
    app.mainloop()
