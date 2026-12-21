import os
import re
import json
import time
import random
import datetime as dt
import requests
import akshare as ak
import pandas as pd

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "")
REVIEW_DATE = os.environ.get("REVIEW_DATE", "").strip()
TICKFLOW_API_KEY = os.environ.get("TICKFLOW_API_KEY", "")
HITHINK_FINANCE_API_KEY = os.environ.get("HITHINK_FINANCE_API_KEY", "")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def safe_call(fn, retries=2, wait=4, label="", **kwargs):
    for i in range(retries):
        try:
            return fn(**kwargs)
        except Exception as e:
            msg = str(e)
            print(f"[失败 {i+1}/{retries}] {label or getattr(fn, '__name__', '')}: {msg[:220]}")
            if any(k in msg for k in ["RateLimit", "502", "403", "429", "banned", "blocked", "频率", "断开", "Expecting value"]):
                time.sleep(wait + random.uniform(3, 6))
            else:
                time.sleep(wait)
    return None


def safe_ak(names, retries=2, wait=4, label="", **kwargs):
    if isinstance(names, str):
        names = [names]
    for n in names:
        fn = getattr(ak, n, None)
        if fn is None:
            continue
        df = safe_call(fn, retries=retries, wait=wait, label=f"{label or n}({n})", **kwargs)
        if df is not None and not (isinstance(df, pd.DataFrame) and df.empty):
            return df
    return None


def norm_code(x):
    if x is None:
        return ""
    s = str(x).strip()
    if "." in s:
        s = s.split(".")[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else ""


def to_float(x, default=0.0):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return default
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "None", "nan"):
        return default
    try:
        return float(s)
    except Exception:
        return default


def to_money(x):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).strip().replace(",", "")
    if s in ("", "-", "--", "None", "nan"):
        return None
    neg = s.startswith("-")
    s = s.lstrip("+-")
    mult = 1.0
    if "亿" in s:
        mult = 1e8
        s = s.replace("亿", "")
    elif "万" in s:
        mult = 1e4
        s = s.replace("万", "")
    s = s.replace("元", "").replace("股", "").strip()
    try:
        v = float(s) * mult
        return -v if neg else v
    except Exception:
        return None


def parse_boards(x):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return 1
    s = str(x).strip()
    if "/" in s:
        try:
            return int(float(s.split("/")[0]))
        except Exception:
            pass
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else 1


def fmt_time(x):
    s = str(x or "").strip()
    if len(s) == 6 and s.isdigit():
        return f"{s[:2]}:{s[2:4]}:{s[4:]}"
    return s


def fmt_money(v):
    if v is None:
        return "数据缺失"
    av = abs(v)
    if av >= 1e8:
        return f"{v / 1e8:.2f}亿"
    if av >= 1e4:
        return f"{v / 1e4:.2f}万"
    return f"{v:.0f}元"


def get_recent_trade_date():
    if REVIEW_DATE:
        return REVIEW_DATE
    today = dt.date.today()
    df = safe_ak(["calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"], retries=2, wait=3, label="trade_calendar")
    if df is not None and not df.empty and "trade_date" in df.columns:
        dates = [str(x)[:10] for x in df["trade_date"].tolist() if str(x)[:10] <= str(today)]
        if dates:
            return dates[-1].replace("-", "")
    return today.strftime("%Y%m%d")
def fetch_em_pool_direct(pool_type, date):
    endpoints = {
        "limit_up": ("https://push2ex.eastmoney.com/getTopicZTPool", "wz.ztzt"),
        "limit_break": ("https://push2ex.eastmoney.com/getTopicZBPool", "wz.ztzt"),
        "limit_down": ("https://push2ex.eastmoney.com/getTopicDTPool", "wz.ztzt"),
    }
    if pool_type not in endpoints:
        return None
    url, dpt = endpoints[pool_type]
    params = {
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "dpt": dpt,
        "Pageindex": 0,
        "pagesize": 200,
        "sort": "fbt:asc",
        "date": date,
    }
    try:
        r = requests.get(url, params=params, headers={**HEADERS, "Referer": "https://quote.eastmoney.com/"}, timeout=15)
        if r.status_code != 200:
            return None
        data = r.json()
        pool = (data.get("data") or {}).get("pool") or []
        if not pool:
            return None
        rows = []
        for p in pool:
            p_raw = to_float(p.get("p", 0))
            price = p_raw / 1000 if p_raw > 1000 else p_raw
            rows.append({
                "代码": norm_code(p.get("c")),
                "名称": p.get("n", ""),
                "涨跌幅": to_float(p.get("zdp", 0)),
                "最新价": price,
                "成交额": to_float(p.get("amount", 0)),
                "封板资金": to_float(p.get("fund", 0)),
                "首次封板时间": str(p.get("fbt", "")),
                "最后封板时间": str(p.get("lbt", "")),
                "炸板次数": int(to_float(p.get("zbc", 0))),
                "连板数": int(to_float(p.get("lbc", 1), 1)),
                "所属行业": p.get("hybk") or "未知",
            })
        return pd.DataFrame(rows)
    except Exception as e:
        print(f"直连push2ex({pool_type})失败:", str(e)[:120])
        return None


def hithink_date_ms(date_str):
    d = dt.datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return int(d.timestamp() * 1000)


def fetch_hithink_pool(pool_type, date):
    if not HITHINK_FINANCE_API_KEY:
        return None
    endpoint_map = {
        "limit_up": "https://fuyao.aicubes.cn/api/a-share/special-data/limit-up-pool",
        "limit_break": "https://fuyao.aicubes.cn/api/a-share/special-data/limit-break-pool",
        "limit_down": "https://fuyao.aicubes.cn/api/a-share/special-data/limit-down-pool",
    }
    url = endpoint_map.get(pool_type)
    if not url:
        return None
    try:
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {HITHINK_FINANCE_API_KEY}", **HEADERS},
            params={"date_ms": hithink_date_ms(date), "page": 1, "size": 200},
            timeout=20,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        items = data.get("item") or data.get("data") or []
        if not items:
            return None
        rows = []
        for it in items:
            rows.append({
                "代码": norm_code(it.get("ticker") or it.get("code") or it.get("stock_code")),
                "名称": it.get("name") or it.get("stock_name", ""),
                "连板数": parse_boards(it.get("continue_day_cnt") or it.get("boards") or 1),
                "封板资金": to_money(it.get("max_seal_money") or it.get("seal_money") or 0) or 0,
                "炸板次数": int(to_float(it.get("open_times") or it.get("broken_times") or 0)),
                "所属行业": it.get("industry") or it.get("industry_name") or "未知",
                "涨跌幅": to_float(it.get("price_change_ratio_pct") or it.get("change_pct") or 0),
                "首次封板时间": str(it.get("first_limit_up_time") or ""),
                "最后封板时间": str(it.get("last_limit_up_time") or ""),
            })
        return pd.DataFrame(rows)
    except Exception as e:
        print(f"同花顺API({pool_type})失败:", str(e)[:120])
        return None


def fetch_pools(date):
    meta = []

    def get_pool(label, ak_names, direct_type, hs_type):
        df = safe_ak(ak_names, date=date, retries=2, wait=6, label=label)
        time.sleep(1.5)
        if df is not None and not df.empty:
            meta.append({"field": label, "status": f"ok({len(df)}只)", "source": "eastmoney_akshare"})
            return df

        df2 = fetch_em_pool_direct(direct_type, date) if direct_type else None
        if df2 is not None and not df2.empty:
            meta.append({"field": label, "status": f"直连兜底({len(df2)}只)", "source": "eastmoney_push2ex"})
            return df2

        df3 = fetch_hithink_pool(hs_type, date) if hs_type else None
        if df3 is not None and not df3.empty:
            meta.append({"field": label, "status": f"同花顺API兜底({len(df3)}只)", "source": "hithink_api"})
            return df3

        meta.append({"field": label, "status": "全部源失败或为空", "source": "none"})
        return None

    zt = get_pool("涨停池", "stock_zt_pool_em", "limit_up", "limit_up")
    zb = get_pool("炸板池", "stock_zt_pool_zbgc_em", "limit_break", "limit_break")
    dt_pool = get_pool("跌停池", "stock_zt_pool_dtgc_em", "limit_down", "limit_down")
    prev = get_pool("昨日涨停池", "stock_zt_pool_previous_em", None, None)
    return zt, zb, dt_pool, prev, meta


def fetch_tickflow_kline(code, date, days=30):
    if not TICKFLOW_API_KEY:
        return None, "none"
    code = norm_code(code)
    symbol = f"{code}.{'SH' if code.startswith(('6', '9')) else 'SZ'}"
    try:
        url = "https://api.tickflow.org/v1/klines"
        headers = {"Authorization": f"Bearer {TICKFLOW_API_KEY}", **HEADERS}
        params = {"symbol": symbol, "period": "1d", "limit": days}
        r = requests.get(url, headers=headers, params=params, timeout=15)
        if r.status_code != 200:
            return None, "none"
        data = r.json().get("data") or r.json().get("klines") or []
        rows = []
        for k in data:
            d = str(k.get("date") or k.get("time") or k.get("ts") or "")[:10].replace("-", "")
            c = k.get("close") or k.get("c")
            if d and c is not None:
                rows.append({"date": d, "close": float(c)})
        if len(rows) >= 5:
            return pd.DataFrame(rows).sort_values("date"), "tickflow"
    except Exception as e:
        print("TickFlow失败:", str(e)[:120])
    return None, "none"


def get_daily_history(code, date, days=30):
    code = norm_code(code)
    if not code:
        return None, "none"
    start = (dt.date.today() - dt.timedelta(days=days)).strftime("%Y%m%d")

    try:
        df = safe_ak("stock_zh_a_hist_em", symbol=code, period="daily", start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "收盘" in df.columns:
            dc = "日期" if "日期" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date", "收盘": "close"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "eastmoney"
    except Exception as e:
        print("日K东财失败:", code, str(e)[:100])
    time.sleep(1.0)

    try:
        symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
        df = safe_ak("stock_zh_a_hist_tx", symbol=symbol, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else ("日期" if "日期" in df.columns else df.columns[0])
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "tencent"
    except Exception as e:
        print("日K腾讯失败:", code, str(e)[:100])
    time.sleep(1.0)

    try:
        symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
        df = safe_ak("stock_zh_a_daily", symbol=symbol, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else ("日期" if "日期" in df.columns else df.columns[0])
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "sina"
    except Exception as e:
        print("日K新浪失败:", code, str(e)[:100])

    return fetch_tickflow_kline(code, date)


def enrich_stock_metrics(item, date):
    hist, src = get_daily_history(item["code"], date)
    item["ma5_source"] = src
    if hist is None or len(hist) < 5:
        return item
    closes = hist["close"].tolist()
    dates = hist["date"].tolist()
    ma5 = round(sum(closes[-5:]) / 5, 2)
    item["ma5"] = ma5
    item["above_ma5"] = closes[-1] >= ma5
    item["latest_close"] = round(closes[-1], 2)
    item["latest_date"] = dates[-1]
    item.setdefault("adjust_days", 1)
    if "pct_today" not in item and len(closes) >= 2 and closes[-2]:
        item["pct_today"] = round((closes[-1] / closes[-2] - 1) * 100, 2)
    return item
def parse_fund_df(df, source_name):
    if df is None or df.empty:
        return {}
    code_col = next((c for c in df.columns if str(c) in ["股票代码", "代码", "证券代码"]), None)
    inflow_col = next((c for c in df.columns if "主力" in str(c) and "净额" in str(c)), None)
    if not inflow_col:
        inflow_col = next((c for c in df.columns if "净额" in str(c)), None)
    ratio_col = next((c for c in df.columns if "净占比" in str(c)), None)
    if not code_col or not inflow_col:
        return {}
    out = {}
    for _, r in df.iterrows():
        code = norm_code(r.get(code_col))
        if not code:
            continue
        out[code] = {
            "main_inflow": to_money(r.get(inflow_col)),
            "main_ratio": to_float(r.get(ratio_col)) if ratio_col else None,
            "fund_source": source_name,
        }
    return out


def fetch_fund_flow():
    df = safe_ak(["stock_fund_flow_individual_rank_em", "stock_individual_fund_flow_rank"], indicator="今日", retries=2, wait=6, label="fund_flow_rank")
    out = parse_fund_df(df, "eastmoney_rank")
    if out:
        return out, "eastmoney_rank", "ok"

    df2 = safe_ak(["stock_fund_flow_individual_ths", "stock_fund_flow_individual"], symbol="即时", retries=2, wait=6, label="fund_flow_ths")
    out2 = parse_fund_df(df2, "ths_immediate")
    if out2:
        return out2, "ths_immediate", "东财排名失败，使用同花顺即时净额兜底（非严格主力口径）"

    return {}, "none", "东财排名与同花顺即时资金流均失败"


def fetch_individual_fund_flow_fallback(codes):
    out = {}
    for code in codes[:15]:
        code = norm_code(code)
        market = "sh" if code.startswith(("6", "9")) else "sz"
        df = None
        for params in [{"symbol": code, "market": market}, {"stock": code, "market": market}]:
            df = safe_ak(["stock_fund_flow_individual_hist_em", "stock_individual_fund_flow"], retries=1, wait=3, label=f"ind_fund:{code}", **params)
            if df is not None and not df.empty:
                break
        if df is not None and not df.empty:
            inflow_col = next((c for c in df.columns if "主力" in str(c) and "净额" in str(c)), None)
            if not inflow_col:
                inflow_col = next((c for c in df.columns if "净额" in str(c)), None)
            if inflow_col:
                val = to_money(df.iloc[-1].get(inflow_col))
                if val is not None:
                    out[code] = {"main_inflow": val, "main_ratio": None, "fund_source": "eastmoney_individual_hist"}
        time.sleep(0.8)
    return out


CONCEPT_KEYWORDS = {
    "软件/IT": ["软件开发", "IT服务", "计算机", "信创", "数据要素", "人工智能", "AI", "互联网", "网络安全", "国产软件", "云计算"],
    "机器人": ["机器人", "减速器", "灵巧手", "伺服", "空心杯", "丝杠", "宇树", "人形"],
    "华为算力": ["华为", "昇腾", "鲲鹏", "算力", "CPO", "液冷", "服务器", "数据中心"],
    "通信": ["通信设备", "通信服务", "光模块", "5G", "卫星", "光纤"],
    "消费电子": ["消费电子", "AI眼镜", "AR", "MR", "手机", "光学光电子", "智能穿戴"],
    "电力/电网": ["电力", "电网", "特高压", "绿电", "电源设备"],
    "半导体": ["半导体", "芯片", "集成电路", "封测"],
    "医药": ["化学制药", "医疗器械", "生物制品", "医疗服务", "中药", "医药"],
    "汽车": ["汽车零部件", "汽车零部", "乘用车", "智能驾驶", "无人驾驶"],
    "地产/基建": ["房地产开发", "房地产服务", "装修建材", "工程建设"],
    "消费/旅游": ["旅游酒店", "旅游", "免税", "零售", "食品饮料", "酿酒"],
    "物流/交运": ["物流", "铁路公路", "航空机场", "港口"],
    "金融": ["证券", "银行", "保险", "多元金融"],
    "有色金属": ["有色金属", "小金属", "贵金属", "稀土"],
}


def classify_concept_by_keyword(name, industry):
    text = f"{name} {industry}"
    return [c for c, words in CONCEPT_KEYWORDS.items() if any(w in text for w in words)]


def build_concept_rank(zt, zb, dt_pool, date):
    if zt is None or zt.empty:
        return [], "涨停池为空", {"zt_industry_rank": [], "avoid": {"dt_industry": [], "zb_industry": []}}

    zt_codes = set(norm_code(x) for x in zt["代码"].astype(str).tolist())
    concept_map = {}
    failed_notes = []

    stock_rows = []
    for _, r in zt.iterrows():
        stock_rows.append({
            "code": norm_code(r.get("代码")),
            "name": str(r.get("名称", "")),
            "industry": str(r.get("所属行业", "未知")),
            "boards": parse_boards(r.get("连板数", 1)),
            "amount": to_float(r.get("成交额", 0)),
            "first_time": fmt_time(r.get("首次封板时间", "")),
        })

    def add_concept(cname, stocks, source):
        if not stocks:
            return
        max_board = max(s["boards"] for s in stocks)
        concept_map[cname] = {
            "name": cname,
            "zt_count": len(stocks),
            "max_board": max_board,
            "stocks": stocks,
            "source": source,
        }

    # 东财概念成分
    concepts_df = safe_ak("stock_board_concept_name_em", retries=1, wait=5, label="concept_list_em")
    if concepts_df is not None and not concepts_df.empty and "板块名称" in concepts_df.columns:
        top = concepts_df.sort_values(by="涨跌幅", ascending=False).head(15)
        for _, row in top.iterrows():
            cname = str(row.get("板块名称", ""))
            cons = safe_ak("stock_board_concept_cons_em", symbol=cname, retries=1, wait=2, label=f"cons_em:{cname}")
            if cons is None or cons.empty or "代码" not in cons.columns:
                failed_notes.append(f"东财成分失败:{cname}")
                time.sleep(0.8)
                continue
            cons_codes = set(norm_code(x) for x in cons["代码"].astype(str).tolist())
            hit = zt_codes & cons_codes
            if len(hit) >= 2:
                sub = [s for s in stock_rows if s["code"] in hit]
                add_concept(cname, sub, "东财概念成分∩涨停池")
            time.sleep(1.0)
    else:
        failed_notes.append("东财概念列表502/为空")

    # 同花顺概念成分兜底
    if len(concept_map) < 3:
        ths_df = safe_ak(["stock_board_concept_name_ths"], retries=1, wait=5, label="concept_list_ths")
        if ths_df is not None and not ths_df.empty:
            name_col = next((c for c in ths_df.columns if "概念名称" in str(c) or "名称" in str(c)), None)
            if name_col:
                if "涨跌幅" in ths_df.columns:
                    ths_top = ths_df.assign(_p=ths_df["涨跌幅"].map(to_float)).sort_values("_p", ascending=False).head(15)
                else:
                    ths_top = ths_df.head(15)
                for _, row in ths_top.iterrows():
                    cname = str(row.get(name_col, "")).strip()
                    if not cname:
                        continue
                    cons = safe_ak(["stock_board_concept_cons_ths"], symbol=cname, retries=1, wait=2, label=f"cons_ths:{cname}")
                    if cons is None or cons.empty or "代码" not in cons.columns:
                        time.sleep(0.8)
                        continue
                    cons_codes = set(norm_code(x) for x in cons["代码"].astype(str).tolist())
                    hit = zt_codes & cons_codes
                    if len(hit) >= 2:
                        sub = [s for s in stock_rows if s["code"] in hit]
                        add_concept(f"{cname}(同花顺)", sub, "同花顺概念成分∩涨停池")
                    time.sleep(1.0)
        else:
            failed_notes.append("同花顺概念列表失败/为空")

    # 关键词+行业聚合兜底
    kw_map = {}
    for s in stock_rows:
        for c in classify_concept_by_keyword(s["name"], s["industry"]):
            kw_map.setdefault(c, []).append(s)
    for c, arr in kw_map.items():
        if c not in concept_map:
            add_concept(c, arr, "关键词+行业聚合兜底")
        elif len(arr) > concept_map[c]["zt_count"]:
            concept_map[c]["zt_count"] = len(arr)
            concept_map[c]["max_board"] = max(x["boards"] for x in arr)
            concept_map[c]["stocks"] = arr
            concept_map[c]["source"] += "+关键词聚合扩充"

    concept_rank = sorted(concept_map.values(), key=lambda x: (-x["zt_count"], -x["max_board"]))[:12]

    zt_industry = {}
    for s in stock_rows:
        ind = s["industry"]
        zt_industry.setdefault(ind, {"count": 0, "max_board": 0})
        zt_industry[ind]["count"] += 1
        zt_industry[ind]["max_board"] = max(zt_industry[ind]["max_board"], s["boards"])
    zt_industry_rank = [
        {"industry": k, "count": v["count"], "max_board": v["max_board"]}
        for k, v in sorted(zt_industry.items(), key=lambda x: (-x[1]["count"], -x[1]["max_board"]))
    ][:12]

    dt_industry = {}
    if dt_pool is not None and not dt_pool.empty and "所属行业" in dt_pool.columns:
        for _, r in dt_pool.iterrows():
            ind = str(r.get("所属行业", "未知"))
            dt_industry[ind] = dt_industry.get(ind, 0) + 1
    zb_industry = {}
    if zb is not None and not zb.empty and "所属行业" in zb.columns:
        for _, r in zb.iterrows():
            ind = str(r.get("所属行业", "未知"))
            zb_industry[ind] = zb_industry.get(ind, 0) + 1

    sources_used = set(x["source"] for x in concept_rank)
    if any("东财" in s for s in sources_used):
        src_note = "东财概念成分∩涨停池" + (" +关键词/同花顺兜底" if len(sources_used) > 1 else "")
    elif any("同花顺" in s for s in sources_used):
        src_note = "同花顺概念成分∩涨停池 + 关键词兜底"
    else:
        src_note = "关键词+行业聚合兜底（东财/同花顺概念接口受限）"
    if failed_notes:
        src_note += f"（部分接口失败：{';'.join(failed_notes[:3])}）"

    return concept_rank, src_note, {
        "zt_industry_rank": zt_industry_rank,
        "avoid": {
            "dt_industry": sorted(dt_industry.items(), key=lambda x: -x[1]),
            "zb_industry": sorted(zb_industry.items(), key=lambda x: -x[1]),
        },
    }


def calc_promotion_detail(prev, zt_codes):
    if prev is None or prev.empty:
        return {"overall": None, "by_board": {}, "prev_premium": None, "note": "昨日涨停池缺失"}
    try:
        board_col = next((c for c in ["昨日连板数", "连板数"] if c in prev.columns), None)
        pct_col = next((c for c in ["涨跌幅", "今日涨跌幅"] if c in prev.columns), None)
        if not board_col:
            return {"overall": None, "by_board": {}, "prev_premium": None, "note": "昨日涨停池缺连板数字段"}
        df = prev.copy()
        df["code6"] = df["代码"].map(norm_code)
        df["boards"] = df[board_col].map(parse_boards)
        df["is_zt_today"] = df["code6"].isin(zt_codes)

        high = df[df["boards"] >= 2]
        overall = round(high["is_zt_today"].sum() / len(high) * 100, 1) if len(high) else None

        by_board = {}
        for b in sorted(df["boards"].unique()):
            if b < 1:
                continue
            sub = df[df["boards"] == b]
            if len(sub):
                promoted = int(sub["is_zt_today"].sum())
                by_board[f"{b}进{b+1}"] = {
                    "total": int(len(sub)),
                    "promoted": promoted,
                    "rate": round(promoted / len(sub) * 100, 1),
                }
        premium = round(df[pct_col].astype(float).mean(), 2) if pct_col else None
        return {
            "overall": overall,
            "by_board": by_board,
            "prev_premium": premium,
            "note": f"昨日≥2板{len(high)}只，今日晋级{int(high['is_zt_today'].sum())}只",
        }
    except Exception as e:
        return {"overall": None, "by_board": {}, "prev_premium": None, "note": f"晋级明细失败: {e}"}
        def build_mode_candidates(prev, zt_codes, date, concept_rank, fund_flow, dt_industry):
    break_high, first_yin, big_loss, high_board_feedback = [], [], [], []
    if prev is None or prev.empty:
        return break_high, first_yin, big_loss, high_board_feedback

    pct_col = next((c for c in ["涨跌幅", "今日涨跌幅"] if c in prev.columns), None)
    board_col = next((c for c in ["昨日连板数", "连板数"] if c in prev.columns), None)
    if not pct_col or not board_col:
        return break_high, first_yin, big_loss, high_board_feedback

    main_concepts = set(x["name"] for x in concept_rank[:5])
    bad_industries = set(ind for ind, cnt in dt_industry if cnt >= 2)

    for _, r in prev.iterrows():
        code = norm_code(r.get("代码"))
        name = str(r.get("名称", ""))
        industry = str(r.get("所属行业", ""))
        pct = to_float(r.get(pct_col, 0))
        y_boards = parse_boards(r.get(board_col, 0))
        ff = fund_flow.get(code, {})

        if pct <= -5:
            big_loss.append({
                "code": code, "name": name, "pct": pct, "industry": industry,
                "main_inflow": ff.get("main_inflow"),
            })

        if y_boards >= 2:
            high_board_feedback.append({
                "code": code, "name": name, "yesterday_boards": y_boards,
                "pct_today": pct, "industry": industry,
                "still_zt": code in zt_codes,
                "main_inflow": ff.get("main_inflow"),
            })

        if y_boards >= 2 and code not in zt_codes:
            item = {
                "code": code, "name": name, "pct_today": pct,
                "yesterday_boards": y_boards, "industry": industry,
                "main_inflow": ff.get("main_inflow"),
                "adjust_days": 1,
            }
            item = enrich_stock_metrics(item, date)

            concept_hits = classify_concept_by_keyword(name, industry)
            in_main = any(c in main_concepts for c in concept_hits)

            reasons = []
            verdict = "符合"
            if pct < -6 or pct <= -9.5:
                verdict = "不符合"
                reasons.append(f"断板日涨跌幅{pct:.2f}%超过-6%或接近跌停")
            elif pct < -3:
                verdict = "降级观察"
                reasons.append(f"断板日跌幅{pct:.2f}%在-3%~-6%之间，不够温和")

            if item.get("above_ma5") is False:
                if verdict == "符合":
                    verdict = "降级观察"
                if pct < -3:
                    verdict = "不符合"
                reasons.append("收盘跌破5日线")
            elif item.get("above_ma5") is None:
                verdict = "降级观察"
                reasons.append("5日线数据缺失，需人工核对")

            if industry in bad_industries:
                verdict = "不符合" if pct < -3 else "降级观察"
                reasons.append(f"所属行业{industry}跌停集中(≥2家)，属排雷方向")

            if verdict == "符合" and not in_main:
                verdict = "降级观察"
                reasons.append("板块不在前5概念主线上")

            if verdict == "符合":
                reasons.append(f"断板日涨跌幅{pct:.2f}%温和，未破5日线，调整1天，板块属主线/次强")

            item["concept_hits"] = concept_hits
            item["in_mainline"] = in_main
            item["mode_a_verdict"] = verdict
            item["mode_a_reasons"] = reasons
            break_high.append(item)

            if -9 <= pct <= -5:
                b_item = item.copy()
                b_reasons = []
                b_verdict = "符合"
                if b_item.get("above_ma5") is False:
                    b_verdict = "不符合"
                    b_reasons.append("跌破5日线")
                elif b_item.get("above_ma5") is None:
                    b_verdict = "降级观察"
                    b_reasons.append("5日线数据缺失")
                if industry in bad_industries:
                    b_verdict = "降级观察"
                    b_reasons.append(f"所属行业{industry}跌停集中")
                if not b_reasons:
                    b_reasons.append(f"首阴跌幅{pct:.2f}%在-5%~-9%区间，未跌停")
                b_item["mode_b_verdict"] = b_verdict
                b_item["mode_b_reasons"] = b_reasons
                first_yin.append(b_item)

    if not fund_flow:
        cand_codes = [x["code"] for x in break_high + first_yin]
        fallback = fetch_individual_fund_flow_fallback(cand_codes)
        for x in break_high + first_yin:
            if x["code"] in fallback:
                x["main_inflow"] = fallback[x["code"]]["main_inflow"]
                x["fund_source"] = fallback[x["code"]].get("fund_source", "individual_fallback")

    return break_high, first_yin, big_loss, high_board_feedback


def build_prompt():
    return """你是A股超短线龙头复盘助手。只能根据我给的JSON整理报告，禁止编造任何数字。
硬性要求：
1. 所有数字以JSON为准；JSON为null或缺失，写“数据缺失”，不得推测。
2. 严格区分 amount（成交额，元）和 seal_money（封板资金，元）；输出换算为亿元/万元，并写明是“成交额”还是“封板资金”，绝不得把成交额写成封单。
3. 必须区分：空间身位标（最高连板）与逻辑核心标（成交额/主力资金/容量核心）。二者背离时必须标“高位分歧预警”。
4. 模式A/B候选逐条写：结论（符合/降级观察/不符合）+原因+次日确认锚点+失效条件。若first_yin为空，写“无符合模式B标的”并说明原因，不得写“数据缺失”。
5. 主线优先概念，其次行业；跌停集中或昨日连板大面方向列入排雷。
6. 只给观察条件、验证信号、失效条件、仓位上限，不给具体买卖指令。
7. 报告末尾附“数据来源与校验说明”，如实转述JSON中的_meta。

严格按以下Markdown结构输出：

📊 A股短线复盘｜日期
一句话：情绪阶段+赚钱效应扩散/收敛+明天看主线与身位标能否加强

🚨 0️⃣ 今日排雷
- 跌停集中方向（≥2家）
- 昨日连板今日大跌/大面名单（若big_loss为空写“0只，无大面”）
- 炸板集中方向
- 结论：禁止接力/禁止反包方向

1️⃣ 情绪阶段
- 涨停/跌停/炸板率/整体晋级率/昨日涨停溢价
- 分层晋级：按promotion_detail.by_board输出
- 连板梯队：X板：...｜2板：...｜首板N只
- 机器初判
- 空间身位标：名称、板数、概念、成交额、封板资金、炸板次数、首封/末封时间
- 逻辑核心标：成交额前列+主力净流入方向（附资金源；缺失写缺失）
- 高位分歧预警

2️⃣ 主线定位
【概念主线】每个概念：涨停家数、最高板、梯队（龙头/中军/补涨）、口径来源、判定（主线/次强/支线/回避）
【行业辅助】前三行业+最高板+判定
【一致性】说明概念与行业口径是否一致

3️⃣ 龙头定位
- 空间身位标（最高连板）：封板质量、是否一字/换手、炸板次数、封单占成交比
- 逻辑核心标（容量/中军）：成交额、主力净流入、是否走弱
- 先锋标：主线板块内最早封板个股
- 身位标与逻辑核心是否分离及原因
- 高位分歧预警

4️⃣ 亏钱效应
- 跌停家数+集中方向
- 炸板家数+集中方向
- 昨日涨停今日跌超5%名单（若0只写0只）
- 高位连板反馈
- 解读

5️⃣ 模式A/B候选池
【模式A】逐只：身份、断板日涨跌幅、5日线（附来源）、调整天数、板块是否主线、结论+原因、次日确认锚点、失效条件
【模式B】逐只或说明无符合

6️⃣ 明天验证信号
- 发酵加速条件
- 转弱警报条件
- 主线延续/走弱条件
- 亏钱效应收敛/扩散条件
- 仓位上限
情绪锚点：只作观察

📎 数据来源与校验说明
转述_meta

口径与免责声明
"""


def send_feishu(text):
    if not FEISHU_WEBHOOK_URL:
        print("未配置飞书Webhook，报告如下:\n", text)
        return
    chunks = [text[i:i + 1500] for i in range(0, len(text), 1500)]
    total = len(chunks)
    for idx, chunk in enumerate(chunks, 1):
        prefix = f"【{idx}/{total}】\n" if total > 1 else ""
        try:
            r = requests.post(
                FEISHU_WEBHOOK_URL,
                json={"msg_type": "text", "content": {"text": prefix + chunk}},
                timeout=30,
            )
            print(f"飞书推送 {idx}/{total} 状态:", r.status_code, r.text[:160])
            time.sleep(1.2)
        except Exception as e:
            print(f"飞书推送 {idx}/{total} 失败:", e)


def main():
    date = get_recent_trade_date()
    print("复盘日期:", date)

    zt, zb, dt_pool, prev, meta = fetch_pools(date)
    fund_flow, fund_flow_source, fund_flow_note = fetch_fund_flow()
    print("资金流来源:", fund_flow_source, fund_flow_note, "数量:", len(fund_flow))

    zt_count = len(zt) if zt is not None else None
    zb_count = len(zb) if zb is not None else None
    dt_count = len(dt_pool) if dt_pool is not None else None
    zb_rate = round(zb_count / (zt_count + zb_count) * 100, 1) if (
        zt_count is not None and zb_count is not None and (zt_count + zb_count) > 0
    ) else None

    zt_rows, ladders, zt_codes = [], {}, set()
    if zt is not None and not zt.empty:
        for _, r in zt.iterrows():
            code = norm_code(r.get("代码"))
            zt_codes.add(code)
            boards = parse_boards(r.get("连板数", 1))
            ff = fund_flow.get(code, {})
            amount = to_float(r.get("成交额", 0))
            seal_money = to_float(r.get("封板资金", 0))
            if seal_money == 0 and r.get("封单资金") is not None:
                seal_money = to_float(r.get("封单资金", 0))
            item = {
                "code": code,
                "name": str(r.get("名称", "")),
                "industry": str(r.get("所属行业", "未知")),
                "boards": boards,
                "amount": amount,
                "amount_yi": round(amount / 1e8, 2) if amount else 0,
                "seal_money": seal_money,
                "seal_money_wan": round(seal_money / 1e4, 2) if seal_money else 0,
                "seal_ratio": round(seal_money / amount * 100, 1) if amount else None,
                "first_time": fmt_time(r.get("首次封板时间", "")),
                "last_time": fmt_time(r.get("最后封板时间", "")),
                "broken_times": int(to_float(r.get("炸板次数", 0))),
                "main_inflow": ff.get("main_inflow"),
                "main_ratio": ff.get("main_ratio"),
                "concept_hits": classify_concept_by_keyword(str(r.get("名称", "")), str(r.get("所属行业", ""))),
            }
            zt_rows.append(item)
            ladders.setdefault(str(boards), []).append(item["name"])

    concept_rank, concept_source, market_ctx = build_concept_rank(zt, zb, dt_pool, date)
    dt_industry = market_ctx["avoid"]["dt_industry"]
    zb_industry = market_ctx["avoid"]["zb_industry"]
    zt_industry_rank = market_ctx["zt_industry_rank"]

    promo_detail = calc_promotion_detail(prev, zt_codes)
    promo_rate = promo_detail.get("overall")
    promo_note = promo_detail.get("note")

    break_high, first_yin, big_loss, high_board_feedback = build_mode_candidates(
        prev, zt_codes, date, concept_rank, fund_flow, dt_industry
    )

    if fund_flow_source == "none" and (break_high or first_yin):
        if any(x.get("main_inflow") is not None for x in break_high + first_yin):
            fund_flow_source = "individual_hist_fallback"

    highest_board = max([x["boards"] for x in zt_rows], default=0)
    space_leaders = [x for x in zt_rows if x["boards"] == highest_board]
    capacity_leaders = sorted(zt_rows, key=lambda x: -x["amount"])[:8]
    inflow_leaders = sorted(
        [x for x in zt_rows if x.get("main_inflow") is not None],
        key=lambda x: -x["main_inflow"]
    )[:8]

    divergence_warnings = []
    if space_leaders:
        main_names = set(c["name"] for c in concept_rank[:3])
        for sl in space_leaders:
            if sl["broken_times"] >= 3 or (sl.get("seal_ratio") is not None and sl["seal_ratio"] < 3):
                divergence_warnings.append(
                    f"空间身位标{sl['name']}({sl['boards']}板)炸板{sl['broken_times']}次，封单占成交比{sl.get('seal_ratio')}%"
                )
            if main_names and not any(c in main_names for c in sl["concept_hits"]):
                divergence_warnings.append(
                    f"空间身位标{sl['name']}属{sl['industry']}/{sl['concept_hits']}，未落在前3概念主线{list(main_names)}"
                )

    integrity_warnings = []
    if zt_count is None:
        integrity_warnings.append("涨停池未返回，情绪与梯队判断不完整")
    if dt_count is None:
        integrity_warnings.append("跌停池未返回，亏钱效应判断不完整")
    if zb_count is None:
        integrity_warnings.append("炸板池未返回，炸板率不可用")
    if prev is None:
        integrity_warnings.append("昨日涨停池未返回，晋级率/大面名单缺失")
    if promo_rate is None and prev is not None:
        integrity_warnings.append(f"晋级率缺失：{promo_note}")
    if fund_flow_source == "none":
        integrity_warnings.append(f"主力资金流缺失：{fund_flow_note}")
    elif fund_flow_source != "eastmoney_rank":
        integrity_warnings.append(f"主力资金流使用兜底口径：{fund_flow_source}（{fund_flow_note}）")
    if "兜底" in concept_source or "聚合" in concept_source:
        integrity_warnings.append(f"概念主线口径：{concept_source}")

    payload = {
        "date": date,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate": zb_rate,
        "promotion_rate": promo_rate,
        "promotion_note": promo_note,
        "promotion_detail": promo_detail,
        "ladders": ladders,
        "zt_rows": zt_rows[:80],
        "space_leaders": space_leaders[:10],
        "capacity_leaders": capacity_leaders,
        "inflow_leaders": inflow_leaders,
        "zt_industry_rank": zt_industry_rank,
        "dt_industry": dt_industry,
        "zb_industry": zb_industry,
        "big_loss": big_loss,
        "big_loss_status": "missing" if prev is None else ("none" if not big_loss else "ok"),
        "high_board_feedback": high_board_feedback,
        "break_high": break_high,
        "first_yin": first_yin,
        "first_yin_note": (
            "无符合模式B标的（昨日断板股涨跌幅均未进入-5%~-9%首阴区间或已破5日线）"
            if not first_yin else f"首阴候选{len(first_yin)}只"
        ),
        "concept_rank": concept_rank,
        "concept_source": concept_source,
        "divergence_warnings": divergence_warnings,
        "_meta": {
            "sources": meta,
            "concept_source": concept_source,
            "promotion_note": promo_note,
            "fund_flow_source": fund_flow_source,
            "fund_flow_note": fund_flow_note,
            "tickflow_enabled": bool(TICKFLOW_API_KEY),
            "hithink_finance_enabled": bool(HITHINK_FINANCE_API_KEY),
            "integrity_warnings": integrity_warnings,
            "warning": "池子：东财→直连push2ex→同花顺API；日K：东财→腾讯→新浪→TickFlow；资金流：东财排名→同花顺即时→个股历史；概念：东财/同花顺成分→关键词行业聚合。",
        },
    }

    if not DEEPSEEK_API_KEY:
        print("缺少 DEEPSEEK_API_KEY")
        return

    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": "deepseek-chat",
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": build_prompt()},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
        },
        timeout=180,
    )
    if resp.status_code != 200:
        print("DeepSeek调用失败:", resp.status_code, resp.text[:500])
        return

    report = resp.json()["choices"][0]["message"]["content"]
    if integrity_warnings:
        report = "⚠️ 数据完整性警告：\n" + "\n".join(f"- {w}" for w in integrity_warnings) + "\n\n" + report

    print(report)
    send_feishu(report)


if __name__ == "__main__":
    main()
        
