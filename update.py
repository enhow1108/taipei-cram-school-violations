#!/usr/bin/env python3
"""
臺北市政府教育局「立案補習班違規查察名單」自動抓取、解析與增量更新腳本。

功能：
1. 從臺北市政府教育局「補習班查察違規名冊」公告頁面取得 111 年 1 月至今的所有 PDF 下載連結。
2. 支援增量更新：若本機 pdfs/ 已存在且為有效 PDF 則直接跳過，僅下載新公告月份（每次下載間隔 0.3 秒）。
3. 自動修補教育局網站偶發的 Download.ashx 殘缺路徑參數（如 115 年 1 月缺少目錄前綴）。
4. 使用 pdfplumber 解析所有表格欄位，自動濾除背景白框、處理儲存格內折行與跨頁斷行。
5. 匯出 violations.json、violations.csv（UTF-8 BOM），並自動將最新資料內嵌寫回 index.html 的 const DATA = [...]。
6. 結束時印出各月份解析筆數統計與缺漏檢查。
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import warnings
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 抑制 macOS 內建 LibreSSL Python 搭配 urllib3 v2 時的無害警告
warnings.filterwarnings("ignore", message=".*NotOpenSSLWarning.*")
warnings.filterwarnings("ignore", category=Warning, module="urllib3")

import pdfplumber
import requests
from bs4 import BeautifulSoup

# ==================== 基本設定 ====================
BASE_DIR = Path(__file__).resolve().parent
PDF_DIR = BASE_DIR / "pdfs"
JSON_PATH = BASE_DIR / "violations.json"
CSV_PATH = BASE_DIR / "violations.csv"
HTML_PATH = BASE_DIR / "index.html"

SOURCE_URL = "https://www.doe.gov.taipei/News.aspx?n=DE7996D42897B3BD&sms=69B4E6B26379EE4E"
DOE_BASE_URL = "https://www.doe.gov.taipei/"
MIN_ROC_YEAR = 111
DOWNLOAD_DELAY_SEC = 0.3
REQUEST_TIMEOUT = 30

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}

CSV_FIELDNAMES = [
    "公告月份",
    "日期",
    "西元日期",
    "類別",
    "行政區",
    "班名",
    "地址",
    "查核違規情形",
    "改善情形",
    "改善期限",
    "罰鍰金額",
    "罰鍰數值",
    "是否為違規累犯",
]

# 標準 11 欄（序號 + 10 欄位）
STANDARD_HEADERS = [
    "序號",
    "日期",
    "類別",
    "行政區",
    "班名",
    "地址",
    "查核違規情形",
    "改善情形",
    "改善期限",
    "罰鍰金額",
    "是否為違規累犯",
]


# ==================== 網路與連結解析 ====================
def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    return session


def fetch_html(session: requests.Session, url: str) -> Tuple[str, str]:
    """抓取網頁並自動追蹤教育局 CMS 的 JS window.open 轉址。"""
    resp = session.get(url, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    html = resp.text
    final_url = resp.url

    # 教育局單篇文章列表頁常用 <script>window.open('News_Content.aspx?...','_self')</script> 轉址
    redirect_match = re.search(
        r"window\.open\(\s*['\"]([^'\"]*News_Content\.aspx[^'\"]*)['\"]\s*,\s*['\"]_self['\"]\s*\)",
        html,
        re.IGNORECASE,
    )
    if redirect_match:
        target_url = urllib.parse.urljoin(final_url, redirect_match.group(1))
        resp2 = session.get(target_url, timeout=REQUEST_TIMEOUT)
        resp2.raise_for_status()
        resp2.encoding = resp2.apparent_encoding or "utf-8"
        return resp2.text, resp2.url

    return html, final_url


def extract_pdf_links_from_html(html: str, page_url: str) -> List[Dict[str, Any]]:
    """從單一公告內容頁 HTML 解析所有符合條件的月度違規查察名單 PDF 連結。"""
    soup = BeautifulSoup(html, "html.parser")
    found: Dict[Tuple[int, int], Dict[str, Any]] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href:
            continue
        href_lower = href.lower()
        if "download.ashx" not in href_lower and not href_lower.endswith(".pdf"):
            continue

        title = (a.get("data-title") or a.get_text(" ", strip=True) or "").strip()
        # 標題範例：「111年1月立案補習班違規查察名單」、「111年2月立案違規查察名單」
        # 排除純粹標示「未立案」的檔案，保留立案違規查察名單
        if "未立案" in title and "立案補習班" not in title:
            continue

        ym_match = re.search(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月", title)
        if not ym_match:
            continue
        if not any(k in title for k in ("違規", "查察", "立案")):
            continue

        roc_year = int(ym_match.group(1))
        month = int(ym_match.group(2))
        if roc_year < MIN_ROC_YEAR or not (1 <= month <= 12):
            continue

        abs_url = urllib.parse.urljoin(page_url, href)
        key = (roc_year, month)
        # 若同月份重複出現，保留後者（通常較新）
        found[key] = {
            "roc_year": roc_year,
            "month": month,
            "month_label": f"{roc_year}年{month}月",
            "month_code": f"{roc_year}-{month:02d}",
            "filename": f"{roc_year}_{month:02d}.pdf",
            "title": re.sub(r"\s+", " ", title),
            "url": abs_url,
        }

    return [found[k] for k in sorted(found.keys())]


def discover_pdf_links(session: requests.Session) -> List[Dict[str, Any]]:
    """從來源頁面（含多篇文章列表頁的容錯支援）收集所有月度 PDF 連結。"""
    html, page_url = fetch_html(session, SOURCE_URL)
    links = extract_pdf_links_from_html(html, page_url)

    # 若未來教育局將名冊拆分為多篇 News_Content.aspx（不再直接 window.open 轉址），自動逐篇進入抓取
    if not links:
        soup = BeautifulSoup(html, "html.parser")
        article_urls: List[str] = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            text = a.get_text(" ", strip=True)
            if "News_Content.aspx" in href and any(k in text for k in ("違規", "查察", "補習班")):
                full = urllib.parse.urljoin(page_url, href)
                if full not in seen:
                    seen.add(full)
                    article_urls.append(full)

        merged: Dict[Tuple[int, int], Dict[str, Any]] = {}
        for art_url in article_urls:
            time.sleep(DOWNLOAD_DELAY_SEC)
            art_html, art_final = fetch_html(session, art_url)
            for item in extract_pdf_links_from_html(art_html, art_final):
                merged[(item["roc_year"], item["month"])] = item
        links = [merged[k] for k in sorted(merged.keys())]

    return links


def infer_download_prefix(links: List[Dict[str, Any]]) -> Optional[str]:
    """從其他正常的 Download.ashx?u=... 連結推斷共同的上傳目錄前綴（用來修補殘缺連結）。"""
    prefixes: Counter[str] = Counter()
    for item in links:
        parsed = urllib.parse.urlparse(item["url"])
        qs = urllib.parse.parse_qs(parsed.query)
        u_vals = qs.get("u")
        if not u_vals:
            continue
        try:
            decoded = base64.b64decode(u_vals[0]).decode("utf-8", errors="ignore")
        except Exception:
            continue
        if decoded.startswith("/") and "/" in decoded[1:]:
            prefix = decoded.rsplit("/", 1)[0] + "/"
            prefixes[prefix] += 1
    if not prefixes:
        return None
    return prefixes.most_common(1)[0][0]


def build_repaired_urls(url: str, common_prefix: Optional[str]) -> List[str]:
    """若 Download.ashx 的 base64 u= 參數缺少目錄前綴，產生修補後的備援下載網址。"""
    if not common_prefix:
        return []
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    u_vals = qs.get("u")
    if not u_vals:
        return []
    try:
        decoded = base64.b64decode(u_vals[0]).decode("utf-8", errors="strict")
    except Exception:
        return []
    if decoded.startswith("/"):
        return []

    fixed_path = common_prefix + decoded.lstrip("/")
    fixed_u = base64.b64encode(fixed_path.encode("utf-8")).decode("ascii")
    new_qs = {k: v[0] for k, v in qs.items()}
    new_qs["u"] = fixed_u
    repaired_ashx = urllib.parse.urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urllib.parse.urlencode(new_qs),
            parsed.fragment,
        )
    )
    direct_url = f"{parsed.scheme}://{parsed.netloc}{fixed_path}"
    return [repaired_ashx, direct_url]


def is_valid_pdf_file(path: Path) -> bool:
    """檢查本機檔案是否存在且為有效 PDF（非空且檔頭為 %PDF）。"""
    if not path.is_file() or path.stat().st_size < 1024:
        return False
    try:
        with path.open("rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def download_pdf(
    session: requests.Session,
    url: str,
    dest_path: Path,
    common_prefix: Optional[str],
) -> Tuple[bool, str]:
    """下載單份 PDF（含自動修補殘缺網址與重試），採暫存檔原子寫入避免損毀快取。"""
    candidate_urls = [url] + build_repaired_urls(url, common_prefix)
    last_err = ""

    for idx, candidate in enumerate(candidate_urls):
        for attempt in range(2):
            try:
                resp = session.get(candidate, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 200 and resp.content.startswith(b"%PDF-"):
                    tmp_path = dest_path.with_suffix(".pdf.tmp")
                    tmp_path.write_bytes(resp.content)
                    tmp_path.replace(dest_path)
                    note = "修補連結成功" if idx > 0 else "OK"
                    return True, note
                last_err = f"HTTP {resp.status_code} (len={len(resp.content)})"
                # 404 不需重複重試同一網址，直接嘗試下一個備援網址
                if resp.status_code == 404:
                    break
            except requests.RequestException as exc:
                last_err = str(exc)
            time.sleep(0.5)

    return False, last_err or "未知下載錯誤"


# ==================== PDF 表格解析與清理 ====================
def is_grid_object(obj: Dict[str, Any]) -> bool:
    """
    過濾 pdfplumber 物件：移除蓋滿整頁的白色背景矩形，保留真正的黑色細框線，
    避免 extract_tables() 將整頁吞進單一儲存格。
    """
    if obj.get("object_type") == "rect":
        width = abs(obj["x1"] - obj["x0"])
        height = abs(obj["bottom"] - obj["top"])
        if width <= 3.0 or height <= 3.0:
            return True
        if obj.get("stroke") and obj.get("stroking_color") not in (
            None,
            1,
            1.0,
            (1, 1, 1),
            (1.0, 1.0, 1.0),
        ):
            return True
        return False
    return True


def clean_cell_text(value: Optional[str]) -> str:
    """清理儲存格折行：中文折行直接銜接，英文單字之間保留空白。"""
    if not value:
        return ""
    lines = [line.strip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return ""

    result = lines[0]
    for nxt in lines[1:]:
        if re.search(r"[A-Za-z]$", result) and re.match(r"^[A-Za-z]", nxt):
            result += " " + nxt
        else:
            result += nxt
    return re.sub(r"[ \t\u3000]+", " ", result).strip()


def merge_cell_text(prev: str, cont: str) -> str:
    """合併跨頁續行文字。"""
    prev = prev.strip()
    cont = cont.strip()
    if not cont:
        return prev
    if not prev:
        return cont
    if re.search(r"[A-Za-z]$", prev) and re.match(r"^[A-Za-z]", cont):
        return f"{prev} {cont}"
    return prev + cont


def parse_fine_amount(text: str) -> int:
    """
    將罰鍰文字轉為整數（新台幣元）。
    支援格式：'-'、''、'5萬'、'11萬'、'2萬7,000'、'6萬8,000'、'6,000'、'5.5萬'、'50,000元' 等。
    """
    s = re.sub(r"[\s,，元NT$新台幣]+", "", text or "")
    if not s or s in ("-", "－", "—", "無", "免罰"):
        return 0

    # 例：2萬7000、6萬8000、5萬、5.5萬
    m_wan = re.fullmatch(r"(\d+(?:\.\d+)?)萬(?:(\d+(?:\.\d+)?)千)?(\d+)?", s)
    if m_wan:
        total = float(m_wan.group(1)) * 10000
        if m_wan.group(2):
            total += float(m_wan.group(2)) * 1000
        if m_wan.group(3):
            total += int(m_wan.group(3))
        return int(round(total))

    # 例：6000、50000
    m_num = re.fullmatch(r"\d+", s)
    if m_num:
        return int(m_num.group(0))

    # 備援：擷取首個數字 + 萬
    m_any_wan = re.search(r"(\d+(?:\.\d+)?)萬(\d+)?", s)
    if m_any_wan:
        total = float(m_any_wan.group(1)) * 10000
        if m_any_wan.group(2):
            total += int(m_any_wan.group(2))
        return int(round(total))

    m_any_num = re.search(r"\d+", s)
    return int(m_any_num.group(0)) if m_any_num else 0


def parse_roc_date(date_text: str, default_roc_year: int, default_month: int) -> str:
    """將民國日期文字（如 '11月2日' 或 '115年11月2日'）轉為 ISO 西元日期 'YYYY-MM-DD'。"""
    s = re.sub(r"\s+", "", date_text or "")
    m = re.match(r"^(?:(\d{2,3})年)?(\d{1,2})月(\d{1,2})日?$", s)
    if not m:
        m = re.match(r"^(?:(\d{2,3})/)?(\d{1,2})/(\d{1,2})$", s)
    if not m:
        return f"{default_roc_year + 1911:04d}-{default_month:02d}-01"

    roc_year = int(m.group(1)) if m.group(1) else default_roc_year
    month = int(m.group(2))
    day = int(m.group(3))

    # 跨年容錯：若 1 月公告列出 12 月查核日期且未寫年份，年份推回前一年
    if not m.group(1) and default_month <= 2 and month >= 11:
        roc_year -= 1

    ad_year = roc_year + 1911
    try:
        return dt.date(ad_year, month, day).isoformat()
    except ValueError:
        return f"{ad_year:04d}-{month:02d}-{min(day, 28):02d}"


def split_violation_items(violation_text: str) -> List[str]:
    """
    將『查核違規情形』拆分為乾淨的違規項目標籤陣列。
    特別處理歷史資料中的『違規辦理課後照顧、幼兒園業務』，避免誤拆出孤立的『幼兒園業務』。
    """
    if not violation_text:
        return []
    normalized = violation_text.replace("違規辦理課後照顧、幼兒園業務", "違規辦理課後照顧/幼兒園業務")
    items: List[str] = []
    for part in re.split(r"[、,，;；]+", normalized):
        item = part.strip()
        if item and item not in items:
            items.append(item)
    return items


def build_column_map(header_row: List[str]) -> Optional[Dict[str, int]]:
    """從表頭列對應各欄位索引，支援欄位微調與表頭折行。"""
    norm = [re.sub(r"\s+", "", c) for c in header_row]
    joined = "".join(norm)
    if "序號" not in joined or ("班名" not in joined and "行政區" not in joined):
        return None

    col_map: Dict[str, int] = {}
    matchers = [
        ("序號", lambda s: "序號" in s),
        ("日期", lambda s: s == "日期" or ("查" in s and "日期" in s)),
        ("類別", lambda s: "類別" in s),
        ("行政區", lambda s: "行政區" in s),
        ("班名", lambda s: "班名" in s),
        ("地址", lambda s: "地址" in s),
        ("查核違規情形", lambda s: "違規情形" in s or "查核違規" in s),
        ("改善情形", lambda s: "改善情形" in s),
        ("改善期限", lambda s: "改善期限" in s),
        ("罰鍰金額", lambda s: "罰鍰" in s),
        ("是否為違規累犯", lambda s: "累犯" in s),
    ]
    for idx, cell in enumerate(norm):
        for field, fn in matchers:
            if field not in col_map and fn(cell):
                col_map[field] = idx
                break

    if len(col_map) >= 9:
        return col_map
    return None


def parse_pdf(pdf_path: Path, roc_year: int, month: int) -> List[Dict[str, Any]]:
    """解析單一月份 PDF，回傳該月份所有違規紀錄（自動處理跨頁斷行與同頁多表）。"""
    month_label = f"{roc_year}年{month}月"
    month_code = f"{roc_year}-{month:02d}"
    records: List[Dict[str, Any]] = []

    default_col_map = {name: i for i, name in enumerate(STANDARD_HEADERS)}
    active_col_map = dict(default_col_map)

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            filtered_page = page.filter(is_grid_object)
            tables = filtered_page.extract_tables()
            if not tables:
                # 備援：若未來某份 PDF 改用無白框繪圖，改用預設 extract_tables
                tables = page.extract_tables()

            for tbl in tables:
                for raw_row in tbl:
                    cells = [clean_cell_text(c) for c in raw_row]
                    if not any(cells):
                        continue

                    joined_no_space = "".join(cells).replace(" ", "")
                    # 跳過標題列（如「115年11月立案補習班違規查察名單(公告版)」）
                    if "違規查察名單" in joined_no_space and len(cells[0]) > 4:
                        continue

                    # 偵測表頭列
                    detected_map = build_column_map(cells)
                    if detected_map is not None:
                        active_col_map = detected_map
                        continue

                    # 若列數比預期多出空白欄（例如未過濾掉的左側欄），嘗試裁去開頭空欄
                    if len(cells) == len(STANDARD_HEADERS) + 1 and cells[0] == "":
                        cells = cells[1:]

                    def get_col(field: str) -> str:
                        idx = active_col_map.get(field)
                        if idx is None or idx >= len(cells):
                            return ""
                        return cells[idx]

                    seq_val = get_col("序號")
                    date_val = get_col("日期")
                    district_val = get_col("行政區")
                    name_val = get_col("班名")

                    # 判斷是否為跨頁續行（序號、日期、行政區皆為空，且已有前一筆紀錄）
                    if not seq_val and not date_val and not district_val and records:
                        prev = records[-1]
                        for field in (
                            "班名",
                            "地址",
                            "查核違規情形",
                            "改善情形",
                            "改善期限",
                            "罰鍰金額",
                            "是否為違規累犯",
                        ):
                            cont_text = get_col(field)
                            if cont_text and cont_text != "-":
                                prev[field] = merge_cell_text(prev[field], cont_text)
                        # 重新計算衍生欄位
                        prev["違規項目"] = split_violation_items(prev["查核違規情形"])
                        prev["罰鍰數值"] = parse_fine_amount(prev["罰鍰金額"])
                        continue

                    # 跳過非資料列（例如備註列或頁尾說明）
                    if not seq_val.isdigit() and not (date_val and name_val):
                        continue

                    category_val = get_col("類別") or "立案"
                    address_val = get_col("地址")
                    violation_val = get_col("查核違規情形")
                    status_val = get_col("改善情形") or "-"
                    deadline_val = get_col("改善期限") or "-"
                    fine_val = get_col("罰鍰金額") or "-"
                    repeat_val = get_col("是否為違規累犯") or "-"

                    record = {
                        "公告月份": month_label,
                        "月份代碼": month_code,
                        "序號": int(seq_val) if seq_val.isdigit() else len(records) + 1,
                        "日期": date_val,
                        "西元日期": parse_roc_date(date_val, roc_year, month),
                        "類別": category_val,
                        "行政區": district_val,
                        "班名": name_val,
                        "地址": address_val,
                        "查核違規情形": violation_val,
                        "違規項目": split_violation_items(violation_val),
                        "改善情形": status_val,
                        "改善期限": deadline_val,
                        "罰鍰金額": fine_val,
                        "罰鍰數值": parse_fine_amount(fine_val),
                        "是否為違規累犯": repeat_val,
                    }
                    records.append(record)

    return records


# ==================== 匯出與內嵌 ====================
def write_json(records: List[Dict[str, Any]], path: Path) -> None:
    path.write_text(
        json.dumps(records, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def write_csv(records: List[Dict[str, Any]], path: Path) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        for rec in records:
            writer.writerow(rec)


def safe_inline_json(obj: Any) -> str:
    """產生可安全內嵌於 HTML <script> 的 JSON 字串（避免 </script> 提前截斷）。"""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def embed_into_html(records: List[Dict[str, Any]], meta: Dict[str, Any], html_path: Path) -> bool:
    """將最新 JSON 資料內嵌寫回 index.html 的 const DATA = [...] 區塊。"""
    if not html_path.is_file():
        print(f"⚠️ 找不到 {html_path.name}，跳過 HTML 內嵌（請先確認 index.html 存在）。")
        return False

    html = html_path.read_text(encoding="utf-8")
    data_js = safe_inline_json(records)
    meta_js = safe_inline_json(meta)

    marker_pattern = re.compile(
        r"/\*\s*__DATA_START__\s*\*/[\s\S]*?/\*\s*__DATA_END__\s*\*/"
    )
    replacement = (
        "/* __DATA_START__ */\n"
        f"const DATA = {data_js};\n"
        f"const META = {meta_js};\n"
        "/* __DATA_END__ */"
    )

    if marker_pattern.search(html):
        new_html = marker_pattern.sub(lambda _: replacement, html, count=1)
    else:
        # 備援：直接替換 const DATA = [...];
        fallback_pattern = re.compile(r"const\s+DATA\s*=\s*\[[\s\S]*?\];")
        if not fallback_pattern.search(html):
            print(f"⚠️ {html_path.name} 中找不到 DATA 內嵌標記或 `const DATA = [...]`，無法自動更新。")
            return False
        new_html = fallback_pattern.sub(lambda _: f"const DATA = {data_js};", html, count=1)

    html_path.write_text(new_html, encoding="utf-8")
    return True


# ==================== 統計列印 ====================
def iter_expected_months(start: Tuple[int, int], end: Tuple[int, int]) -> List[Tuple[int, int]]:
    months: List[Tuple[int, int]] = []
    y, m = start
    ey, em = end
    while (y, m) <= (ey, em):
        months.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def pad_cjk(text: str, width: int) -> str:
    """依東亞字寬補齊空白，確保終端機中文統計表格對齊。"""
    import unicodedata

    display_w = sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in text)
    return text + " " * max(0, width - display_w)


def print_monthly_summary(
    month_stats: Dict[Tuple[int, int], Dict[str, Any]],
    total_records: int,
    total_fine: int,
) -> None:
    if not month_stats:
        print("\n⚠️ 沒有任何已解析的月份資料。")
        return

    keys = sorted(month_stats.keys())
    expected = iter_expected_months((MIN_ROC_YEAR, 1), keys[-1])

    print("\n" + "=" * 72)
    print("各月份解析筆數統計")
    print("=" * 72)
    print(f"{pad_cjk('公告月份', 12)} {pad_cjk('來源狀態', 12)} {'解析筆數':>6} {'罰鍰合計(元)':>12}  備註")
    print("-" * 72)

    missing_months: List[str] = []
    zero_or_failed: List[str] = []

    for key in expected:
        y, m = key
        label = f"{y}年{m:02d}月"
        info = month_stats.get(key)
        if info is None:
            missing_months.append(label)
            print(f"{pad_cjk(label, 12)} {pad_cjk('網站無檔案', 12)} {0:>8} {0:>16,}  缺漏月份")
            continue

        status = info["status"]
        count = info["count"]
        fine = info["fine"]
        note = info.get("note", "")
        if count == 0 or "失敗" in status:
            zero_or_failed.append(f"{label} ({status})")
        print(f"{pad_cjk(label, 12)} {pad_cjk(status, 12)} {count:>8} {fine:>16,}  {note}")

    print("-" * 72)
    print(
        f"合計：{len(month_stats)} 個月份｜共 {total_records:,} 筆違規紀錄｜"
        f"累計罰鍰 NT$ {total_fine:,}"
    )
    if missing_months:
        print(f"⚠️ 期間內缺漏月份（{len(missing_months)}）：{', '.join(missing_months)}")
    if zero_or_failed:
        print(f"⚠️ 解析 0 筆或失敗月份（{len(zero_or_failed)}）：{', '.join(zero_or_failed)}")
    if not missing_months and not zero_or_failed:
        print("✅ 111年01月至今所有月份皆已完整下載並成功解析，無缺漏或失敗月份！")
    print("=" * 72)


# ==================== 主流程 ====================
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="臺北市立案補習班違規查察名單自動抓取、解析與更新工具"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="強制重新下載所有月份 PDF（忽略本機 pdfs/ 快取）",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="不連線下載，直接重新解析本機 pdfs/ 資料夾內所有 PDF 並更新輸出檔",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    PDF_DIR.mkdir(parents=True, exist_ok=True)

    month_status: Dict[Tuple[int, int], str] = {}
    month_notes: Dict[Tuple[int, int], str] = {}

    if not args.no_download:
        print(f"🔎 正在連線臺北市政府教育局公告頁：\n   {SOURCE_URL}")
        session = create_session()
        try:
            pdf_links = discover_pdf_links(session)
        except Exception as exc:
            print(f"❌ 讀取教育局頁面失敗：{exc}", file=sys.stderr)
            return 1

        print(f"📄 網站共偵測到 {len(pdf_links)} 份（{MIN_ROC_YEAR}年1月至今）月度違規查察名單 PDF。")
        common_prefix = infer_download_prefix(pdf_links)

        downloaded_count = 0
        skipped_count = 0
        failed_count = 0

        for item in pdf_links:
            key = (item["roc_year"], item["month"])
            dest = PDF_DIR / item["filename"]

            if not args.force and is_valid_pdf_file(dest):
                skipped_count += 1
                month_status[key] = "本機快取"
                continue

            print(f"⬇️  下載 {item['month_label']} ({item['filename']})...", end=" ", flush=True)
            ok, msg = download_pdf(session, item["url"], dest, common_prefix)
            if ok:
                downloaded_count += 1
                month_status[key] = "新下載"
                if msg != "OK":
                    month_notes[key] = msg
                print(f"完成 ({msg})")
            else:
                failed_count += 1
                month_status[key] = "下載失敗"
                month_notes[key] = msg
                print(f"失敗：{msg}")

            time.sleep(DOWNLOAD_DELAY_SEC)

        print(
            f"📦 下載完成：新下載 {downloaded_count} 份｜跳過已存在 {skipped_count} 份"
            + (f"｜失敗 {failed_count} 份" if failed_count else "")
        )
    else:
        print("📂 離線模式（--no-download）：直接解析本機 pdfs/ 資料夾。")

    # 收集本機所有有效月份 PDF（即使某月官網曾移除，本機已備份仍會保留）
    local_pdfs: Dict[Tuple[int, int], Path] = {}
    for pdf_path in sorted(PDF_DIR.glob("*.pdf")):
        m = re.fullmatch(r"(\d{2,3})_(\d{1,2})\.pdf", pdf_path.name)
        if not m:
            continue
        y, mo = int(m.group(1)), int(m.group(2))
        if y >= MIN_ROC_YEAR and 1 <= mo <= 12 and is_valid_pdf_file(pdf_path):
            local_pdfs[(y, mo)] = pdf_path

    all_records: List[Dict[str, Any]] = []
    month_stats: Dict[Tuple[int, int], Dict[str, Any]] = {}

    # 先放入失敗月份（若本機沒有檔案）
    for key, st in month_status.items():
        if key not in local_pdfs:
            month_stats[key] = {"status": st, "count": 0, "fine": 0, "note": month_notes.get(key, "")}

    print(f"🛠️  開始使用 pdfplumber 解析 {len(local_pdfs)} 份本機 PDF...")
    for key in sorted(local_pdfs.keys()):
        y, mo = key
        pdf_path = local_pdfs[key]
        try:
            recs = parse_pdf(pdf_path, y, mo)
            fine_sum = sum(r["罰鍰數值"] for r in recs)
            all_records.extend(recs)
            month_stats[key] = {
                "status": month_status.get(key, "本機快取"),
                "count": len(recs),
                "fine": fine_sum,
                "note": month_notes.get(key, ""),
            }
        except Exception as exc:
            month_stats[key] = {
                "status": "解析失敗",
                "count": 0,
                "fine": 0,
                "note": str(exc),
            }
            print(f"❌ 解析 {pdf_path.name} 失敗：{exc}", file=sys.stderr)

    # 依日期新到舊排序（同日依公告月份新到舊、序號小到大）
    all_records.sort(
        key=lambda r: (r["西元日期"], r["月份代碼"], -r["序號"]),
        reverse=True,
    )

    total_fine = sum(r["罰鍰數值"] for r in all_records)
    sorted_keys = sorted(local_pdfs.keys())
    tw_tz = dt.timezone(dt.timedelta(hours=8))
    meta = {
        "updatedAt": dt.datetime.now(tw_tz).strftime("%Y-%m-%d %H:%M"),
        "totalRecords": len(all_records),
        "totalMonths": len(sorted_keys),
        "earliestMonth": f"{sorted_keys[0][0]}年{sorted_keys[0][1]}月" if sorted_keys else "",
        "latestMonth": f"{sorted_keys[-1][0]}年{sorted_keys[-1][1]}月" if sorted_keys else "",
        "sourceUrl": SOURCE_URL,
    }

    write_json(all_records, JSON_PATH)
    write_csv(all_records, CSV_PATH)
    embedded = embed_into_html(all_records, meta, HTML_PATH)

    print_monthly_summary(month_stats, len(all_records), total_fine)
    print(f"\n💾 已輸出：{JSON_PATH.name} ({JSON_PATH.stat().st_size / 1024:.1f} KB)")
    print(f"💾 已輸出：{CSV_PATH.name} ({CSV_PATH.stat().st_size / 1024:.1f} KB，UTF-8 BOM)")
    if embedded:
        print(f"🌐 已自動內嵌最新資料至：{HTML_PATH.name}（可直接雙擊開啟）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
