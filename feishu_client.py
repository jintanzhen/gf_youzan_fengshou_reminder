# -*- coding: utf-8 -*-
"""飞书开放平台最小客户端：认证、wiki 解析、电子表格读取/追加。"""
from __future__ import annotations

import os
import time
from typing import Any

import requests

BASE = "https://open.feishu.cn/open-apis"


def _scalar(v):
    """飞书单元格可能是富文本/链接对象，统一转为标量字符串或原始值。"""
    if isinstance(v, dict):
        for key in ("text", "link", "value", "name"):
            if v.get(key) is not None:
                return str(v[key])
        return str(v)
    if isinstance(v, list):
        parts = []
        for item in v:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("link") or ""))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts) if parts else None
    return v


class FeishuClient:
    def __init__(self, app_id: str, app_secret: str, timeout: int = 60):
        self.app_id = app_id
        self.app_secret = app_secret
        self.timeout = timeout
        self._token: str | None = None
        self._expire_at: float = 0.0
        self._session = requests.Session()

    # ---------- 认证 ----------
    def _get_token(self) -> str:
        """获取 tenant_access_token，提前 5 分钟过期以规避边界问题。"""
        if self._token and time.time() < self._expire_at:
            return self._token
        resp = self._session.post(
            f"{BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"获取 tenant_access_token 失败: {data.get('code')} {data.get('msg')}")
        self._token = data["tenant_access_token"]
        self._expire_at = time.time() + int(data.get("expire", 7200)) - 300
        return self._token

    # ---------- 通用请求 ----------
    def _request(self, method: str, url: str, *, retries: int = 4, **kwargs) -> dict:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self._get_token()}"
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                resp = self._session.request(method, url, headers=headers,
                                             timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:          # 网络异常
                last_err = exc
                time.sleep(2 ** attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                time.sleep(2 ** attempt)
                continue
            body: dict[str, Any] = resp.json()
            if body.get("code") != 0:
                raise RuntimeError(f"飞书 API 错误 code={body.get('code')}: "
                                   f"{body.get('msg')} (url={url})")
            return body.get("data", body)
        raise RuntimeError(f"请求重试 {retries} 次仍失败: {last_err}")

    # ---------- wiki 解析 ----------
    def resolve_wiki_node(self, wiki_token: str) -> str:
        """解析知识库 wiki 节点，返回其底层文档（电子表格）的 obj_token。"""
        data = self._request("GET", f"{BASE}/wiki/v2/spaces/get_node",
                             params={"token": wiki_token})
        node = data.get("node") or {}
        obj_token = node.get("obj_token")
        if not obj_token:
            raise RuntimeError(f"解析 wiki 节点失败，返回: {data}")
        return obj_token

    # ---------- 电子表格 ----------
    def list_sheets(self, spreadsheet_token: str) -> list[dict]:
        """返回 [{sheet_id, title, row_count, column_count}, ...]"""
        data = self._request(
            "GET", f"{BASE}/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query")
        items = data.get("sheets") or data.get("items") or []
        out = []
        for it in items:
            grid = it.get("grid_properties", {}) or {}
            out.append({"sheet_id": it.get("sheet_id"),
                        "title": it.get("title"),
                        "row_count": grid.get("row_count") or it.get("row_count") or 0,
                        "column_count": grid.get("column_count") or it.get("column_count") or 0})
        return out

    def find_sheet(self, spreadsheet_token: str, keyword: str) -> dict:
        """按 sheet 名关键词（忽略空格）定位唯一 sheet。"""
        norm = lambda s: (s or "").replace(" ", "").replace("　", "")
        hits = [s for s in self.list_sheets(spreadsheet_token) if norm(keyword) in norm(s["title"])]
        if not hits:
            titles = [s["title"] for s in self.list_sheets(spreadsheet_token)]
            raise LookupError(f"未找到包含「{keyword}」的 sheet，现有: {titles}")
        return hits[0]

    def get_sheet_by_id(self, spreadsheet_token: str, sheet_id: str) -> dict:
        for s in self.list_sheets(spreadsheet_token):
            if s["sheet_id"] == sheet_id:
                return s
        raise LookupError(f"未找到 sheet_id={sheet_id}")

    @staticmethod
    def _col_letter(n: int) -> str:
        s = ""
        while n > 0:
            n, r = divmod(n - 1, 26)
            s = chr(65 + r) + s
        return s

    def read_range(self, spreadsheet_token: str, sheet_id: str, rng: str) -> list[list]:
        """读取区间。必须用 FormattedValue 渲染，否则公式列只会返回公式文本。"""
        data = self._request(
            "GET", f"{BASE}/sheets/v2/spreadsheets/{spreadsheet_token}/values/{sheet_id}!{rng}",
            params={"valueRenderOption": "FormattedValue"})
        return (data.get("valueRange") or {}).get("values") or []

    def read_headers(self, spreadsheet_token: str, sheet_id: str,
                     column_count: int = 50) -> list[str]:
        """读取表头行，返回字符串列表。"""
        last_col = self._col_letter(column_count)
        rows = self.read_range(spreadsheet_token, sheet_id, f"A1:{last_col}1")
        if not rows:
            return []
        return [str(_scalar(c)).strip() if c is not None else "" for c in rows[0]]

    def read_column(self, spreadsheet_token: str, sheet_id: str, col_index: int,
                    row_count: int, start_row: int = 2, chunk_rows: int = 3000) -> list:
        """读取单列（col_index 从 1 开始），从 start_row 行开始读（默认跳过第 1 行表头）。"""
        letter = self._col_letter(col_index)
        out: list = []
        for start in range(start_row, row_count + 1, chunk_rows):
            end = min(start + chunk_rows - 1, row_count)
            part = self.read_range(spreadsheet_token, sheet_id, f"{letter}{start}:{letter}{end}")
            for r in part:
                out.append(_scalar(r[0]) if r else None)
        return out

    def append_values(self, spreadsheet_token: str, sheet_id: str,
                      values: list[list], insert_data_option: str = "OVERWRITE") -> dict:
        """向 sheet 末尾追加多行数据（values 为二维数组）。"""
        return self._request(
            "POST", f"{BASE}/sheets/v2/spreadsheets/{spreadsheet_token}/values_append",
            params={"insertDataOption": insert_data_option},
            json={"valueRange": {"range": sheet_id, "values": values}})

    def set_dropdown(self, spreadsheet_token: str, sheet_id: str, rng: str,
                     options: list[str], multiple: bool = False,
                     highlight: bool = False, colors: list[str] | None = None) -> dict:
        """为指定区域设置下拉列表（单选）。rng 形如 'J2:J2000'。"""
        opt = {"multipleValues": multiple}
        if highlight:
            opt["highlightValidData"] = True
            if colors:
                opt["colors"] = colors
        return self._request(
            "POST", f"{BASE}/sheets/v2/spreadsheets/{spreadsheet_token}/dataValidation",
            json={
                "range": f"{sheet_id}!{rng}",
                "dataValidationType": "list",
                "dataValidation": {
                    "conditionValues": options,
                    "options": opt,
                },
            })


def client_from_env() -> FeishuClient:
    # 优先读 .env（源码运行），读不到则用内置兜底凭证（打包 exe 时用）
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass
    app_id = os.getenv("FEISHU_APP_ID") or "cli_aaa07e9c60f85bcf"
    app_secret = os.getenv("FEISHU_APP_SECRET") or "SsJ9GPDIXmwKMuGs8UXffg5gsvCz4aLs"
    if not app_id or not app_secret:
        raise RuntimeError("请配置 FEISHU_APP_ID / FEISHU_APP_SECRET")
    return FeishuClient(app_id, app_secret)
