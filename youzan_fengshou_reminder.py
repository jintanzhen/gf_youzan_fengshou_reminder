# -*- coding: utf-8 -*-
"""
有赞「绿手指丰收卡会员」续费提醒名单 一键生成脚本

业务规则：
  到期时间 = 下单时间 + 12 个月（按自然月）
  提醒日期 = 到期时间 - 1 天
  输出「提醒日期 == 今天」的客户名单（Excel）

使用方式：
  1) 首次运行会弹出浏览器，扫码登录一次（登录态保存在 youzan_profile 目录，之后不用再扫）
  2) 之后每次双击/运行本脚本，即可自动拉取订单并生成名单

依赖安装（首次）：
  pip install playwright openpyxl
  playwright install chromium
"""
import calendar
import datetime as dt
import time
import urllib.parse
from openpyxl import Workbook
from playwright.sync_api import sync_playwright

# ===== 可配置项 =====
GOODS_TITLE = "绿手指丰收卡会员"   # 商品名称关键字
VALID_MONTHS = 12                  # 会员有效期（月）
DAYS_BACK = 365                    # 下单时间范围：最近多少天
USER_DATA_DIR = r".\youzan_profile"  # 登录态持久化目录
OUTPUT_DIR = r"."
ORDER_URL = "https://store.youzan.com/v2/order/query"
API_PATH = "/api/youzan.retail.trademanager.order.list.search/1.0.1"
API_HOST = "https://gateway.youzan.com"
ORDER_STATE_LIST = "[100]"         # 100 = 已成功
# ====================


def add_months(d: dt.datetime, months: int) -> dt.datetime:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def build_api_url(access_token: str, csrf: str, page_no: int, page_size: int,
                  start_ms: int, end_ms: int) -> str:
    q = {
        "access_token": access_token,
        "source": "WEB_BACK_END",
        "idempotent_no": str(int(time.time() * 1000)),
        "retail_source": "WEB-RETAIL-AJAX",
        "page_no": str(page_no),
        "page_size": str(page_size),
        "time_type": "book_time",
        "search_label": "order_nos",
        "goods_title": GOODS_TITLE,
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


def contact_of(o: dict):
    rn = (o.get("receiver_name") or "").strip()
    rt = (o.get("receiver_tel") or "").strip()
    sn = (o.get("self_fetch_user") or "").strip()
    su = (o.get("self_fetch_tel") or "").strip()
    name = rn if rn not in ("", "-") else sn
    phone = rt if rt not in ("", "-") else su
    return name, phone


def flatten(o: dict) -> dict:
    mi = o.get("main_order_info") or {}
    ad = o.get("order_address_info") or {}
    sf = (ad.get("self_fetch_info") or {})
    by = o.get("buyer_info") or {}
    items = []
    for it in (o.get("item_info") or []):
        g = {}
        try:
            g = json.loads(it.get("goods_info") or "{}")
        except Exception:
            pass
        num = it.get("num")
        items.append(f"{g.get('title', '')} x{num / 1000 if num else 0}")
    return {
        "no": mi.get("order_no"),
        "create_time": mi.get("create_time"),
        "state": mi.get("state_desc"),
        "receiver_name": ad.get("receiver_name"),
        "receiver_tel": ad.get("receiver_tel"),
        "self_fetch_user": sf.get("user_name"),
        "self_fetch_tel": sf.get("user_tel"),
        "buyer_name": by.get("name"),
        "buyer_phone": by.get("buyer_phone"),
        "items": "|".join(items),
    }


def main():
    today = dt.date.today()
    start_ms = int(dt.datetime.combine(today - dt.timedelta(days=DAYS_BACK), dt.time.min).timestamp() * 1000)
    end_ms = int(dt.datetime.combine(today + dt.timedelta(days=1), dt.time.min).timestamp() * 1000)

    tokens = {}

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(USER_DATA_DIR, headless=False, args=["--start-maximized"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def on_response(resp):
            if API_PATH in resp.url and "access_token" not in tokens:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(resp.url).query)
                if q.get("access_token") and q.get("carmen_csrf_token"):
                    tokens["access_token"] = q["access_token"][0]
                    tokens["csrf"] = q["carmen_csrf_token"][0]

        page.on("response", on_response)
        page.goto(ORDER_URL, wait_until="domcontentloaded", timeout=60000)

        warned = False
        deadline = time.time() + 900  # 最多等 15 分钟扫码
        while "account.youzan.com" in page.url and time.time() < deadline:
            if not warned:
                print("检测到未登录，请在弹出的浏览器中扫码登录（首次登录一次即可，之后自动记住）……")
                warned = True
            time.sleep(3)

        # 登录后等待订单接口返回，以抓到 access_token / csrf
        deadline = time.time() + 60
        while not tokens and time.time() < deadline:
            time.sleep(1)
        if not tokens:
            page.reload(wait_until="domcontentloaded")
            deadline = time.time() + 60
            while not tokens and time.time() < deadline:
                time.sleep(1)
        if not tokens:
            print("未能获取登录凭证，请确认已登录有赞后台后重试。")
            ctx.close()
            return

        # 翻页拉取全部订单（page_size 最大 50）
        all_orders = []
        page_no = 1
        total = None
        while True:
            url = build_api_url(tokens["access_token"], tokens["csrf"], page_no, 50, start_ms, end_ms)
            try:
                j = ctx.request.get(url).json()
            except Exception as e:
                print("接口请求失败:", e)
                break
            if j.get("code") != 200:
                print("接口错误:", j.get("message"), j.get("code"))
                break
            arr = (j.get("data") or {}).get("data") or []
            total = (j.get("data") or {}).get("total")
            all_orders.extend(arr)
            print(f"  已拉取 {len(all_orders)}/{total}")
            if not arr or len(arr) < 50 or (total and len(all_orders) >= total):
                break
            page_no += 1
        ctx.close()

    # ===== 计算续费提醒名单 =====
    # 先按客户取「最新一次下单」，再据此计算到期/提醒（避免已续费的客户被重复提醒）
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

    best = {}
    for key, (create_dt, f) in latest.items():
        expiry = add_months(create_dt, VALID_MONTHS)
        remind = expiry - dt.timedelta(days=1)
        if remind.date() != today:
            continue
        name, phone = contact_of(f)
        best[key] = (create_dt, {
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

    rows = [r for _, r in sorted(best.values(), key=lambda x: x[1]["下单时间"])]
    print(f"\n当天需提醒客户数：{len(rows)}")

    headers = ["姓名", "手机号", "订单号", "下单时间", "到期时间", "提醒日期", "商品", "买家昵称", "买家手机"]
    wb = Workbook()
    ws = wb.active
    ws.title = "续费提醒名单"
    ws.append(headers)
    for r in rows:
        ws.append([r[h] for h in headers])
    widths = [12, 14, 26, 20, 12, 12, 26, 14, 14]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[chr(64 + i)].width = w

    out = f"{OUTPUT_DIR}\\丰收卡续费提醒_{today.strftime('%Y%m%d')}.xlsx"
    wb.save(out)
    print("已写出:", out)


if __name__ == "__main__":
    main()
