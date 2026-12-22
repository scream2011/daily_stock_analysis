# 短线龙头复盘        # 半角 # + 空格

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
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 日线数据缓存：避免模式A/B逐只调用时重复请求同一只票
_DAILY_CACHE = {}


def safe_call(fn, retries=2, wait=4, label="", **kwargs):
    for i in range(retries):
        try:
            return fn(**kwargs)
        except Exception as e:
            msg = str(e)
            print(f"[失败 {i+1}/{retries}] {label or getattr(fn, '__name__', '')}: {msg[:200]}")
            if any(k in msg for k in ["RateLimit", "502", "403", "429", "banned", "频率", "断开", "Expecting value"]):
                time.sleep(wait + random.uniform(3, 5))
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
    s = str(x).strip().split(".")[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits.zfill(6) if digits else ""


def market_of(code):
    """修正：北交所(4/8开头)不再被误判为深市"""
    code = norm_code(code)
    if code.startswith(("6", "9")):
        return "SH"
    if code.startswith(("4", "8")):
        return "BJ"
    return "SZ"


def to_float(x, default=0.0):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return default
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "None", "nan", "<NA>"):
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
    mult = 1e8 if "亿" in s else (1e4 if "万" in s else 1.0)
    s = s.replace("亿", "").replace("万", "").replace("元", "").replace("股", "").strip()
    try:
        v = float(s) * mult
        return -v if neg else v
    except Exception:
        return None


def parse_boards(x):
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return 1
    s = str(x).strip()
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else 1


def fmt_time(x):
    s = str(x or "").strip()
    if len(s) == 6 and s.isdigit():
        return f"{s[:2]}:{s[2:4]}:{s[4:]}"
    return s


def get_trade_date():
    if REVIEW_DATE:
        # 修正：容忍 "2026-12-22" 等带分隔符写法，统一为 YYYYMMDD
        cleaned = re.sub(r"\D", "", REVIEW_DATE)[:8]
        return cleaned if len(cleaned) == 8 else dt.date.today().strftime("%Y%m%d")
    today = dt.date.today()
    df = safe_ak(["calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"], retries=2, wait=3, label="calendar")
    if df is not None and not df.empty and "trade_date" in df.columns:
        dates = [str(x)[:10] for x in df["trade_date"].tolist() if str(x)[:10] <= str(today)]
        if dates:
            return dates[-1].replace("-", "")
    return today.strftime("%Y%m%d")


def fetch_em_direct(pool_type, date):
    endpoints = {
        "limit_up": "https://push2ex.eastmoney.com/getTopicZTPool",
        "limit_break": "https://push2ex.eastmoney.com/getTopicZBPool",
        "limit_down": "https://push2ex.eastmoney.com/getTopicDTPool",
    }
    url = endpoints.get(pool_type)
    if not url:
        return None
    params = {
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "dpt": "wz.ztzt",
        "Pageindex": 0,
        "pagesize": 200,
        "sort": "fbt:asc",
        "date": date,
    }
    try:
        r = requests.get(url, params=params, headers={**HEADERS, "Referer": "https://quote.eastmoney.com/"}, timeout=15)
        if r.status_code != 200:
            return None
        payload = r.json() or {}
        pool = (payload.get("data") or {}).get("pool") or []
        if not pool:
            return None
        rows = []
        for p in pool:
            price_raw = to_float(p.get("p", 0))
            # push2ex 价格字段为实际价格的1000倍；amount/fund 单位为元
            last_price = price_raw / 1000 if price_raw > 1000 else price_raw
            rows.append({
                "代码": norm_code(p.get("c")),
                "名称": p.get("n", ""),
                "涨跌幅": to_float(p.get("zdp", 0)),
                "最新价": last_price,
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
        d = dt.datetime.strptime(date, "%Y%m%d").replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {HITHINK_FINANCE_API_KEY}", **HEADERS},
            params={"date_ms": int(d.timestamp() * 1000), "page": 1, "size": 200},
            timeout=20,
        )
        if r.status_code != 200:
            return None
        payload = r.json() or {}  # 修正：只解析一次，避免二次解析异常
        items = payload.get("item") or payload.get("data") or []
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

    def one(label, ak_names, direct_type, hs_type):
        df = safe_ak(ak_names, date=date, retries=2, wait=5, label=label)
        if df is not None and not df.empty:
            meta.append({"field": label, "status": f"ok({len(df)})", "source": "eastmoney"})
            return df
        time.sleep(1.2)  # 修正：仅在需要兜底时等待
        df2 = fetch_em_direct(direct_type, date) if direct_type else None
        if df2 is not None and not df2.empty:
            meta.append({"field": label, "status": f"push2ex({len(df2)})", "source": "eastmoney_push2ex"})
            return df2
        df3 = fetch_hithink_pool(hs_type, date) if hs_type else None
        if df3 is not None and not df3.empty:
            meta.append({"field": label, "status": f"hithink({len(df3)})", "source": "hithink"})
            return df3
        meta.append({"field": label, "status": "缺失", "source": "none"})
        return None

    zt = one("涨停池", "stock_zt_pool_em", "limit_up", "limit_up")
    zb = one("炸板池", "stock_zt_pool_zbgc_em", "limit_break", "limit_break")
    dt_pool = one("跌停池", "stock_zt_pool_dtgc_em", "limit_down", "limit_down")
    prev = one("昨日涨停池", "stock_zt_pool_previous_em", None, None)
    return zt, zb, dt_pool, prev, meta


def fetch_tickflow(code, days=30):
    if not TICKFLOW_API_KEY:
        return None, "none"
    code = norm_code(code)
    symbol = f"{code}.{market_of(code)}"
    try:
        r = requests.get(
            "https://api.tickflow.org/v1/klines",
            headers={"Authorization": f"Bearer {TICKFLOW_API_KEY}", **HEADERS},
            params={"symbol": symbol, "period": "1d", "limit": days},
            timeout=15,
        )
        if r.status_code != 200:
            return None, "none"
        payload = r.json() or {}
        data = payload.get("data") or payload.get("klines") or []
        rows = []
        for k in data:
            d = str(k.get("date") or k.get("time") or k.get("ts") or "")[:10].replace("-", "")
            c = k.get("close") if k.get("close") is not None else k.get("c")
            if d and c is not None:
                rows.append({"date": d, "close": float(c)})
        if len(rows) >= 5:
            return pd.DataFrame(rows).sort_values("date"), "tickflow"
    except Exception as e:
        print("TickFlow失败:", str(e)[:100])
    return None, "none"


def _get_daily_uncached(code, date, days=30):
    """实际取数逻辑，外部通过 get_daily 加缓存"""
    code = norm_code(code)
    # 修正：窗口以复盘日期为基准，而非今天（历史复盘时原写法会取错区间）
    try:
        end_d = dt.datetime.strptime(date, "%Y%m%d").date()
    except Exception:
        end_d = dt.date.today()
    start = (end_d - dt.timedelta(days=days)).strftime("%Y%m%d")
    sym = ("sh" if market_of(code) == "SH" else ("bj" if market_of(code) == "BJ" else "sz")) + code

    try:
        df = safe_ak("stock_zh_a_hist_em", symbol=code, period="daily", start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "收盘" in df.columns:
            dc = "日期" if "日期" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date", "收盘": "close"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "eastmoney"
    except Exception:
        pass
    time.sleep(0.8)
    try:
        df = safe_ak("stock_zh_a_hist_tx", symbol=sym, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "tencent"
    except Exception:
        pass
    time.sleep(0.8)
    try:
        df = safe_ak("stock_zh_a_daily", symbol=sym, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "sina"
    except Exception:
        pass
    return fetch_tickflow(code, days=days)


def get_daily(code, date, days=30):
    key = (norm_code(code), date, days)
    if key not in _DAILY_CACHE:
        _DAILY_CACHE[key] = _get_daily_uncached(code, date, days)
    return _DAILY_CACHE[key]


def enrich(item, date):
    hist, src = get_daily(item["code"], date)
    item["ma5_source"] = src
    if hist is None or len(hist) < 5:
        return item
    closes = hist["close"].tolist()
    ma5 = round(sum(closes[-5:]) / 5, 2)
    item["ma5"] = ma5
    item["above_ma5"] = closes[-1] >= ma5
    item["adjust_days"] = item.get("adjust_days", 1)
    return item


def parse_fund_df(df, source):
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
        if code:
            out[code] = {
                "main_inflow": to_money(r.get(inflow_col)),
                "main_ratio": to_float(r.get(ratio_col)) if ratio_col else None,
                "fund_source": source,
            }
    return out


def fetch_fund():
    df = safe_ak(["stock_fund_flow_individual_rank_em", "stock_individual_fund_flow_rank"], indicator="今日", retries=2, wait=5, label="fund_rank")
    out = parse_fund_df(df, "eastmoney_rank")
    if out:
        return out, "eastmoney_rank", "ok"
    df2 = safe_ak(["stock_fund_flow_individual_ths", "stock_fund_flow_individual"], symbol="即时", retries=2, wait=5, label="fund_ths")
    out2 = parse_fund_df(df2, "ths_immediate")
    if out2:
        return out2, "ths_immediate", "东财排名失败，同花顺即时兜底"
    return {}, "none", "资金流接口均失败"


def fetch_ind_fund(codes):
    out = {}
    for code in codes[:15]:
        code = norm_code(code)
        market = "sh" if market_of(code) == "SH" else "sz"
        df = None
        for kw in [{"symbol": code, "market": market}, {"stock": code, "market": market}]:
            df = safe_ak(["stock_fund_flow_individual_hist_em", "stock_individual_fund_flow"], retries=1, wait=2, label=f"ind_fund:{code}", **kw)
            if df is not None and not df.empty:
                break
        if df is not None and not df.empty:
            col = next((c for c in df.columns if "主力" in str(c) and "净额" in str(c)), None) or next((c for c in df.columns if "净额" in str(c)), None)
            if col:
                v = to_money(df.iloc[-1].get(col))
                if v is not None:
                    out[code] = {"main_inflow": v, "main_ratio": None, "fund_source": "eastmoney_individual"}
        time.sleep(0.6)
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


def classify_concept(name, industry):
    text = f"{name} {industry}"
    return [c for c, words in CONCEPT_KEYWORDS.items() if any(w in text for w in words)]


def concept_names(concepts, n=5):
    """修正：概念名带 '(同花顺)' 后缀时，关键词兜底也能匹配主线"""
    names = set()
    for x in concepts[:n]:
        name = str(x["name"])
        names.add(name)
        names.add(re.sub(r"[（(][^）)]*[）)]$", "", name).strip())
    return names


def build_concepts(zt, zb, dt_pool, date):
    if zt is None or zt.empty:
        return [], "涨停池为空", [], [], []
    zt_codes = set(norm_code(x) for x in zt["代码"].astype(str).tolist())
    stock_rows = []
    for _, r in zt.iterrows():
        stock_rows.append({
            "code": norm_code(r.get("代码")),
            "name": str(r.get("名称", "")),
            "industry": str(r.get("所属行业", "未知")),
            "boards": parse_boards(r.get("连板数", 1)),
        })
    concept_map = {}
    failed = []

    concepts_df = safe_ak("stock_board_concept_name_em", retries=1, wait=4, label="concept_em")
    if concepts_df is not None and not concepts_df.empty and "板块名称" in concepts_df.columns:
        # 修正：涨跌幅列缺失时不再 KeyError
        if "涨跌幅" in concepts_df.columns:
            top = concepts_df.assign(_p=concepts_df["涨跌幅"].map(to_float)).sort_values("_p", ascending=False).head(15)
        else:
            top = concepts_df.head(15)
        for _, row in top.iterrows():
            cname = str(row.get("板块名称", ""))
            cons = safe_ak("stock_board_concept_cons_em", symbol=cname, retries=1, wait=2, label=f"cons_em:{cname}")
            if cons is None or cons.empty or "代码" not in cons.columns:
                failed.append(cname)
                time.sleep(0.6)
                continue
            hit = zt_codes & set(norm_code(x) for x in cons["代码"].astype(str).tolist())
            if len(hit) >= 2:
                sub = [s for s in stock_rows if s["code"] in hit]
                concept_map[cname] = {"name": cname, "zt_count": len(sub), "max_board": max(s["boards"] for s in sub), "stocks": sub, "source": "东财概念成分∩涨停池"}
            time.sleep(0.8)
    else:
        failed.append("东财概念列表失败")

    if len(concept_map) < 3:
        ths_df = safe_ak(["stock_board_concept_name_ths"], retries=1, wait=4, label="concept_ths")
        if ths_df is not None and not ths_df.empty:
            name_col = next((c for c in ths_df.columns if "概念名称" in str(c) or "名称" in str(c)), None)
            if name_col:
                if "涨跌幅" in ths_df.columns:
                    top_ths = ths_df.assign(_p=ths_df["涨跌幅"].map(to_float)).sort_values("_p", ascending=False).head(15)
                else:
                    top_ths = ths_df.head(15)
                for _, row in top_ths.iterrows():
                    cname = str(row.get(name_col, "")).strip()
                    if not cname:
                        continue
                    cons = safe_ak(["stock_board_concept_cons_ths"], symbol=cname, retries=1, wait=2, label=f"cons_ths:{cname}")
                    if cons is None or cons.empty or "代码" not in cons.columns:
                        time.sleep(0.6)
                        continue
                    hit = zt_codes & set(norm_code(x) for x in cons["代码"].astype(str).tolist())
                    if len(hit) >= 2:
                        sub = [s for s in stock_rows if s["code"] in hit]
                        concept_map[f"{cname}(同花顺)"] = {"name": f"{cname}(同花顺)", "zt_count": len(sub), "max_board": max(s["boards"] for s in sub), "stocks": sub, "source": "同花顺概念成分∩涨停池"}
                    time.sleep(0.8)

    kw_map = {}
    for s in stock_rows:
        for c in classify_concept(s["name"], s["industry"]):
            kw_map.setdefault(c, []).append(s)
    for c, arr in kw_map.items():
        if c not in concept_map:
            concept_map[c] = {"name": c, "zt_count": len(arr), "max_board": max(x["boards"] for x in arr), "stocks": arr, "source": "关键词+行业聚合兜底"}
        elif len(arr) > concept_map[c]["zt_count"]:
            concept_map[c].update({"zt_count": len(arr), "max_board": max(x["boards"] for x in arr), "stocks": arr, "source": concept_map[c]["source"] + "+关键词扩充"})

    concept_rank = sorted(concept_map.values(), key=lambda x: (-x["zt_count"], -x["max_board"]))[:12]

    zt_ind = {}
    for s in stock_rows:
        ind = s["industry"]
        zt_ind.setdefault(ind, {"count": 0, "max_board": 0})
        zt_ind[ind]["count"] += 1
        zt_ind[ind]["max_board"] = max(zt_ind[ind]["max_board"], s["boards"])
    ind_rank = [{"industry": k, "count": v["count"], "max_board": v["max_board"]} for k, v in sorted(zt_ind.items(), key=lambda x: (-x[1]["count"], -x[1]["max_board"]))][:12]

    dt_ind, zb_ind = {}, {}
    if dt_pool is not None and not dt_pool.empty and "所属行业" in dt_pool.columns:
        for _, r in dt_pool.iterrows():
            k = str(r.get("所属行业", "未知"))
            dt_ind[k] = dt_ind.get(k, 0) + 1
    if zb is not None and not zb.empty and "所属行业" in zb.columns:
        for _, r in zb.iterrows():
            k = str(r.get("所属行业", "未知"))
            zb_ind[k] = zb_ind.get(k, 0) + 1

    sources = set(x["source"] for x in concept_rank)
    if any("东财" in s for s in sources):
        src_note = "东财概念成分∩涨停池" + ("+兜底" if len(sources) > 1 else "")
    elif any("同花顺" in s for s in sources):
        src_note = "同花顺概念成分∩涨停池+关键词兜底"
    else:
        src_note = "关键词+行业聚合兜底"
    if failed:
        src_note += f"(失败:{';'.join(failed[:3])})"
    return concept_rank, src_note, ind_rank, sorted(dt_ind.items(), key=lambda x: -x[1]), sorted(zb_ind.items(), key=lambda x: -x[1])


def calc_promo(prev, zt_codes):
    if prev is None or prev.empty:
        return {"overall": None, "by_board": {}, "prev_premium": None, "note": "昨日涨停池缺失"}
    try:
        board_col = next((c for c in ["昨日连板数", "连板数"] if c in prev.columns), None)
        pct_col = next((c for c in ["涨跌幅", "今日涨跌幅"] if c in prev.columns), None)
        if not board_col:
            return {"overall": None, "by_board": {}, "prev_premium": None, "note": "缺连板数列"}
        if "代码" not in prev.columns:
            return {"overall": None, "by_board": {}, "prev_premium": None, "note": "缺代码列"}
        df = prev.copy()
        df["code6"] = df["代码"].map(norm_code)
        df["boards"] = df[board_col].map(parse_boards)
        df["is_zt"] = df["code6"].isin(zt_codes)
        high = df[df["boards"] >= 2]
        overall = round(high["is_zt"].sum() / len(high) * 100, 1) if len(high) else None
        by_board = {}
        for b in sorted(df["boards"].unique()):
            sub = df[df["boards"] == b]
            if len(sub):
                p = int(sub["is_zt"].sum())
                by_board[f"{b}进{b+1}"] = {"total": int(len(sub)), "promoted": p, "rate": round(p / len(sub) * 100, 1)}
        # 修正：用 to_float 映射处理带 "%" 的字符串，避免 astype(float) 抛错拖垮整个晋级率
        premium = round(df[pct_col].map(to_float).mean(), 2) if pct_col and len(df) else None
        return {"overall": overall, "by_board": by_board, "prev_premium": premium, "note": f"昨日≥2板{len(high)}只，今日晋级{int(high['is_zt'].sum())}只"}
    except Exception as e:
        return {"overall": None, "by_board": {}, "prev_premium": None, "note": f"晋级计算失败:{e}"}


def build_modes(prev, zt_codes, date, concept_rank, fund_flow, dt_ind):
    break_high, first_yin, big_loss, feedback = [], [], [], []
    if prev is None or prev.empty:
        return break_high, first_yin, big_loss, feedback
    pct_col = next((c for c in ["涨跌幅", "今日涨跌幅"] if c in prev.columns), None)
    board_col = next((c for c in ["昨日连板数", "连板数"] if c in prev.columns), None)
    if not pct_col or not board_col:
        return break_high, first_yin, big_loss, feedback
    filtered_concepts = [x for x in concept_rank if x.get("zt_count", 0) >= 3 and x.get("max_board", 0) >= 2]
    main_concepts = concept_names(filtered_concepts, 5)  # 保留同花顺后缀兼容，同时要求至少3只且最高板≥2
    bad_inds = set(ind for ind, cnt in dt_ind if cnt >= 2)

    for _, r in prev.iterrows():
        code = norm_code(r.get("代码"))
        name = str(r.get("名称", ""))
        ind = str(r.get("所属行业", ""))
        pct = to_float(r.get(pct_col, 0))
        y_boards = parse_boards(r.get(board_col, 0))
        ff = fund_flow.get(code, {})

        # ===== 核心修复：原第530-535行缩进丢失，导致第536行 IndentationError =====
        # 同时修正：不再伪造 pct=10.0 / 0.0（违反"禁止编造数字"），改为打标记后跳过相关判定
        data_conflict = ""
        if code in zt_codes and pct <= -5:
            data_conflict = f"今日在涨停池但昨涨停池涨跌幅={pct}%，已跳过大面/模式判定"
            print(f"[数据冲突] {code} {name} {data_conflict}")
        elif pct <= -99:
            data_conflict = f"昨涨停池涨跌幅={pct}%视为脏数据，已跳过大面/模式判定"
            print(f"[数据异常] {code} {name} {data_conflict}")

        if pct <= -5 and not data_conflict:
            big_loss.append({"code": code, "name": name, "pct": pct, "industry": ind, "main_inflow": ff.get("main_inflow")})
        if y_boards >= 2:
            feedback.append({
                "code": code, "name": name, "yesterday_boards": y_boards,
                "pct_today": pct, "industry": ind, "still_zt": code in zt_codes,
                "data_conflict": data_conflict or None,
            })

        if y_boards >= 2 and code not in zt_codes and not data_conflict:
            item = {"code": code, "name": name, "pct_today": pct, "yesterday_boards": y_boards, "industry": ind, "main_inflow": ff.get("main_inflow"), "adjust_days": 1}
            item = enrich(item, date)
            hits = classify_concept(name, ind)
            in_main = any(c in main_concepts for c in hits)

            reasons, verdict = [], "符合"
            # 修正：原 `pct < -6 or pct <= -9.5` 中后半句是前半句子集，合并为一个条件
            if pct < -6:
                verdict = "不符合"
                reasons.append(f"断板日涨跌幅{pct:.2f}%差于-6%（近跌停）")
            elif pct < -3:
                verdict = "降级观察"
                reasons.append(f"断板日跌幅{pct:.2f}%在-3%~-6%")
            if item.get("above_ma5") is False:
                verdict = "不符合" if pct < -3 else "降级观察"
                reasons.append("跌破5日线")
            elif item.get("above_ma5") is None:
                verdict = "降级观察"
                reasons.append("5日线缺失")
            if ind in bad_inds:
                verdict = "不符合" if pct < -3 else "降级观察"
                reasons.append(f"{ind}跌停集中")
            if verdict == "符合" and not in_main:
                verdict = "降级观察"
                reasons.append("非前5概念主线")
            if verdict == "符合":
                reasons.append(f"断板涨跌幅{pct:.2f}%温和、未破5日线、调整1天、属主线")

            item.update({"concept_hits": hits, "in_mainline": in_main, "mode_a_verdict": verdict, "mode_a_reasons": reasons})
            break_high.append(item)

            if -9 <= pct <= -5:
                b_item = item.copy()
                b_reasons, b_verdict = [], "符合"
                if b_item.get("above_ma5") is False:
                    b_verdict = "不符合"
                    b_reasons.append("跌破5日线")
                elif b_item.get("above_ma5") is None:
                    b_verdict = "降级观察"
                    b_reasons.append("5日线缺失")
                if ind in bad_inds:
                    b_verdict = "降级观察"
                    b_reasons.append(f"{ind}跌停集中")
                if not b_reasons:
                    b_reasons.append(f"首阴跌幅{pct:.2f}%在-5%~-9%且未跌停")
                b_item.update({"mode_b_verdict": b_verdict, "mode_b_reasons": b_reasons})
                first_yin.append(b_item)

    # 修正：原写法仅在整个资金流为空时才兜底；改为只要有个股缺主力资金就补
    missing = [x["code"] for x in break_high + first_yin if x.get("main_inflow") is None]
    if missing:
        fb = fetch_ind_fund(missing)
        for x in break_high + first_yin:
            if x["code"] in fb:
                x["main_inflow"] = fb[x["code"]]["main_inflow"]
    return break_high, first_yin, big_loss, feedback


def build_prompt():
    return """你是A股超短线龙头复盘助手。只根据JSON整理，禁止编造数字。
硬性要求：
1. 数字以JSON为准；缺失写“数据缺失”。
2. 严格区分成交额(amount)与封板资金(seal_money)，不得把成交额当封单。
3. 区分空间身位标(最高连板)与逻辑核心标(成交额/主力资金/容量核心)；背离必须标“高位分歧预警”。
4. 模式A/B逐条写：结论(符合/降级观察/不符合)+原因+次日确认锚点+失效条件；first_yin为空写“无符合模式B标的”并说明原因。
5. 主线优先概念、其次行业；跌停集中/昨日连板大面列入排雷。
6. 只给观察条件、验证信号、失效条件、仓位上限，不给买卖指令。
7. 末尾附“数据来源与校验说明”，转述_meta。

输出结构：
📊 A股短线复盘｜日期
一句话：情绪阶段+赚钱效应扩散/收敛+明天看主线与身位标能否加强
🚨 0️⃣ 今日排雷
- 跌停集中方向
- 昨日连板今日大跌/大面名单
- 炸板集中方向
- 禁止接力/反包方向
1️⃣ 情绪阶段
- 涨停/跌停/炸板率/整体晋级率/昨日涨停溢价
- 分层晋级(promotion_detail.by_board)
- 连板梯队
- 机器初判
- 空间身位标(板数/概念/成交额/封板资金/炸板次数/首末封时间)
- 逻辑核心标(成交额前列+主力净流入)
- 高位分歧预警
2️⃣ 主线定位
- 概念主线(涨停数/最高板/梯队/口径来源/判定)
- 行业辅助(前三行业+最高板)
- 概念与行业一致性
3️⃣ 龙头定位
- 空间身位标封板质量
- 逻辑核心标容量与资金
- 先锋标
- 身位标与逻辑核心分离原因
- 高位分歧预警
4️⃣ 亏钱效应
- 跌停/炸板/昨日涨停今日跌超5%(0只写0只)/高位连板反馈/解读
5️⃣ 模式A/B候选池
- 模式A逐只：身份/断板日涨跌幅/5日线(来源)/调整天数/是否主线/结论+原因/次日锚点/失效条件
- 模式B逐只或说明无符合
6️⃣ 明天验证信号
- 发酵加速/转弱警报/主线延续走弱/亏钱效应收敛扩散/仓位上限
📎 数据来源与校验说明
转述_meta
口径与免责声明
"""


def send_feishu(text):
    if not FEISHU_WEBHOOK_URL:
        print(text)
        return
    parts, cur = [], ""
    for line in text.splitlines(True):
        if len(cur) + len(line) > 2500 and cur:
            parts.append(cur)
            cur = line
        else:
            cur += line
    if cur:
        parts.append(cur)
    total = len(parts)
    for idx, chunk in enumerate(parts, 1):
        prefix = f"【{idx}/{total}】\n" if total > 1 else ""
        try:
            r = requests.post(
                FEISHU_WEBHOOK_URL,
                json={"msg_type": "text", "content": {"text": prefix + chunk}},
                timeout=30,
            )
            print(f"飞书 {idx}/{total}:", r.status_code, r.text[:120])
            time.sleep(1.0)
        except Exception as e:
            print(f"飞书 {idx}/{total} 失败:", e)


def main():
    date = get_trade_date()
    print("复盘日期:", date)
    zt, zb, dt_pool, prev, meta = fetch_pools(date)
    fund_flow, fund_src, fund_note = fetch_fund()
    print("资金流:", fund_src, fund_note, len(fund_flow))

    zt_cnt = len(zt) if zt is not None else None
    zb_cnt = len(zb) if zb is not None else None
    dt_cnt = len(dt_pool) if dt_pool is not None else None
    zb_rate = round(zb_cnt / (zt_cnt + zb_cnt) * 100, 1) if (zt_cnt is not None and zb_cnt is not None and zt_cnt + zb_cnt > 0) else None

    zt_rows, ladders, zt_codes = [], {}, set()
    if zt is not None and not zt.empty:
        for _, r in zt.iterrows():
            code = norm_code(r.get("代码"))
            zt_codes.add(code)
            boards = parse_boards(r.get("连板数", 1))
            ff = fund_flow.get(code, {})
            amount = to_float(r.get("成交额", 0))
            seal = to_float(r.get("封板资金", 0)) or to_float(r.get("封单资金", 0))
            item = {
                "code": code, "name": str(r.get("名称", "")), "industry": str(r.get("所属行业", "未知")),
                "boards": boards, "amount": amount, "amount_yi": round(amount / 1e8, 2) if amount else 0,
                "seal_money": seal, "seal_money_wan": round(seal / 1e4, 2) if seal else 0,
                "seal_ratio": round(seal / amount * 100, 1) if amount else None,
                "first_time": fmt_time(r.get("首次封板时间", "")), "last_time": fmt_time(r.get("最后封板时间", "")),
                "broken_times": int(to_float(r.get("炸板次数", 0))),
                "main_inflow": ff.get("main_inflow"), "main_ratio": ff.get("main_ratio"),
                "concept_hits": classify_concept(str(r.get("名称", "")), str(r.get("所属行业", ""))),
            }
            zt_rows.append(item)
            ladders.setdefault(str(boards), []).append(item["name"])

    concept_rank, concept_src, ind_rank, dt_ind, zb_ind = build_concepts(zt, zb, dt_pool, date)
    promo = calc_promo(prev, zt_codes)
    break_high, first_yin, big_loss, feedback = build_modes(prev, zt_codes, date, concept_rank, fund_flow, dt_ind)

    if fund_src == "none" and any(x.get("main_inflow") is not None for x in break_high + first_yin):
        fund_src = "individual_fallback"

    highest = max([x["boards"] for x in zt_rows], default=0)
    space_leaders = [x for x in zt_rows if x["boards"] == highest]
    capacity = sorted(zt_rows, key=lambda x: -x["amount"])[:8]
    inflow_top = sorted([x for x in zt_rows if x.get("main_inflow") is not None], key=lambda x: -x["main_inflow"])[:8]

    div_warn = []
    if space_leaders:
        main_names = concept_names(concept_rank, 3)  # 修正：与主线的概念名匹配口径一致
        for sl in space_leaders:
            if sl["broken_times"] >= 3 or (sl.get("seal_ratio") is not None and sl["seal_ratio"] < 3):
                div_warn.append(f"身位标{sl['name']}({sl['boards']}板)炸板{sl['broken_times']}次，封单占比{sl.get('seal_ratio')}%")
            if main_names and not any(c in main_names for c in sl["concept_hits"]):
                div_warn.append(f"身位标{sl['name']}未落在前3概念主线{list(main_names)}")

    warns = []
    if zt_cnt is None: warns.append("涨停池未返回")
    if dt_cnt is None: warns.append("跌停池未返回")
    if zb_cnt is None: warns.append("炸板池未返回")
    if prev is None or (hasattr(prev, "empty") and prev.empty): warns.append("昨日涨停池未返回")
    if promo.get("overall") is None and prev is not None: warns.append(f"晋级率缺失:{promo.get('note')}")
    if fund_src == "none": warns.append(f"主力资金流缺失:{fund_note}")
    elif fund_src != "eastmoney_rank": warns.append(f"资金流兜底:{fund_src}({fund_note})")
    if "兜底" in concept_src or "聚合" in concept_src: warns.append(f"概念口径:{concept_src}")

    payload = {
        "date": date, "zt_count": zt_cnt, "dt_count": dt_cnt, "zb_count": zb_cnt, "zb_rate": zb_rate,
        "promotion_detail": promo, "promotion_rate": promo.get("overall"), "ladders": ladders,
        "zt_rows": zt_rows[:80], "space_leaders": space_leaders[:10], "capacity_leaders": capacity, "inflow_leaders": inflow_top,
        "zt_industry_rank": ind_rank, "dt_industry": dt_ind, "zb_industry": zb_ind,
        "big_loss": big_loss, "big_loss_status": "missing" if prev is None else ("none" if not big_loss else "ok"),
        "high_board_feedback": feedback, "break_high": break_high, "first_yin": first_yin,
        "first_yin_note": "无符合模式B标的" if not first_yin else f"首阴候选{len(first_yin)}只",
        "concept_rank": concept_rank, "concept_source": concept_src, "divergence_warnings": div_warn,
        "_meta": {"sources": meta, "concept_source": concept_src, "promotion_note": promo.get("note"),
                  "fund_flow_source": fund_src, "fund_flow_note": fund_note,
                  "tickflow_enabled": bool(TICKFLOW_API_KEY), "hithink_enabled": bool(HITHINK_FINANCE_API_KEY),
                  "integrity_warnings": warns},
    }

    if not DEEPSEEK_API_KEY:
        print("缺少 DEEPSEEK_API_KEY")
        return

    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
        json={"model": "deepseek-chat", "temperature": 0.1,
              "messages": [{"role": "system", "content": build_prompt()},
                           {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]},
        timeout=180,
    )
    if resp.status_code != 200:
        print("DeepSeek失败:", resp.status_code, resp.text[:300])
        return
    try:
        report = resp.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as e:
        print("DeepSeek返回格式异常:", e)
        return
    if not report or not str(report).strip():
        print("DeepSeek返回空内容")
        return
    if warns:
        report = "⚠️ 数据完整性警告：\n" + "\n".join(f"- {w}" for w in warns) + "\n\n" + report
    print(report)
    send_feishu(report)


if __name__ == "__main__":
    main()
