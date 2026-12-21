import os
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


def safe_call(fn, retries=2, wait=5, label="", **kwargs):
    for i in range(retries):
        try:
            return fn(**kwargs)
        except Exception as e:
            msg = str(e)
            print(f"[失败 {i+1}/{retries}] {label or getattr(fn, '__name__', '')}: {msg[:200]}")
            if any(k in msg for k in ["Push2RateLimitError", "502", "403", "429", "banned", "blocked", "频率", "断开"]):
                time.sleep(wait + random.uniform(4, 8))
            else:
                time.sleep(wait)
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
    try:
        if x is None or (isinstance(x, float) and pd.isna(x)):
            return default
        s = str(x).replace(",", "").replace("%", "").strip()
        return float(s)
    except Exception:
        return default


def get_recent_trade_date():
    if REVIEW_DATE:
        return REVIEW_DATE
    today = dt.date.today()
    df = safe_call(ak.calendar_trade_date_hist_sina, retries=3, wait=3, label="trade_calendar")
    if df is not None and not df.empty and "trade_date" in df.columns:
        dates = [str(x)[:10] for x in df["trade_date"].tolist() if str(x)[:10] <= str(today)]
        if dates:
            return dates[-1].replace("-", "")
    return today.strftime("%Y%m%d")


# =========================================================
# 0. 同花顺兜底（可选，配置了 HITHINK_FINANCE_API_KEY 才启用）
# =========================================================
def hithink_date_ms(date_str):
    d = dt.datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return int(d.timestamp() * 1000)


def fetch_hithink_pool(pool_type, date):
    """
    pool_type: limit_up / limit_break / limit_down
    返回对齐东财列名的 DataFrame；失败返回 None。
    注意：同花顺字段名以实际 API 返回为准，这里做兼容映射。
    """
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
            timeout=20
        )
        print(f"同花顺{pool_type}状态:", r.status_code)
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
                "连板数": it.get("continue_day_cnt") or it.get("continue_board_count") or it.get("boards") or 1,
                "封板资金": it.get("max_seal_money") or it.get("seal_money") or 0,
                "炸板次数": it.get("open_times") or it.get("broken_times") or 0,
                "所属行业": it.get("industry") or it.get("industry_name") or "未知",
                "涨跌幅": it.get("price_change_ratio_pct") or it.get("change_pct") or 0,
                "首次封板时间": it.get("first_limit_up_time") or "",
                "最后封板时间": it.get("last_limit_up_time") or "",
            })
        return pd.DataFrame(rows)
    except Exception as e:
        print(f"同花顺{pool_type}异常:", str(e)[:120])
        return None


# =========================================================
# 1. 四个池子：东财为主，同花顺兜底
# =========================================================
def fetch_pools(date):
    meta = []

    def get_pool(label, em_fn, hithink_type):
        df = safe_call(em_fn, date=date, retries=3, wait=7, label=label)
        time.sleep(2)
        if df is not None and not df.empty:
            meta.append({"field": label, "status": f"ok({len(df)}只)", "source": "eastmoney"})
            return df
        hs = fetch_hithink_pool(hithink_type, date)
        if hs is not None and not hs.empty:
            meta.append({"field": label, "status": f"同花顺兜底({len(hs)}只)", "source": "hithink"})
            return hs
        meta.append({"field": label, "status": "东财失败且同花顺无数据/未配置Key", "source": "none"})
        return None

    zt = get_pool("涨停池", ak.stock_zt_pool_em, "limit_up")
    zb = get_pool("炸板池", ak.stock_zt_pool_zbgc_em, "limit_break")
    dt_pool = get_pool("跌停池", ak.stock_zt_pool_dtgc_em, "limit_down")
    prev = get_pool("昨日涨停池", ak.stock_zt_pool_previous_em, None)  # 同花顺不直接提供昨日池，保留东财
    return zt, zb, dt_pool, prev, meta


# =========================================================
# 2. 日K多源：东财 → 腾讯 → 新浪 → TickFlow
# =========================================================
def fetch_tickflow_kline(code, date, days=30):
    if not TICKFLOW_API_KEY:
        return None, "none"
    try:
        symbol = f"{code}.{'SH' if code.startswith(('6', '9')) else 'SZ'}"
        # TickFlow REST 兼容写法；若你本地有 tickflow SDK，也可用 SDK 替换
        url = "https://api.tickflow.org/v1/klines"
        headers = {"Authorization": f"Bearer {TICKFLOW_API_KEY}", **HEADERS}
        params = {"symbol": symbol, "period": "1d", "limit": days}
        r = requests.get(url, headers=headers, params=params, timeout=15)
        if r.status_code != 200:
            return None, "none"
        data = r.json().get("data") or []
        if not data:
            return None, "none"
        rows = []
        for k in data:
            d = str(k.get("date") or k.get("time") or k.get("ts") or "")[:10].replace("-", "")
            c = k.get("close") or k.get("c")
            if d and c is not None:
                rows.append({"date": d, "close": float(c)})
        if len(rows) < 5:
            return None, "none"
        return pd.DataFrame(rows).sort_values("date"), "tickflow"
    except Exception as e:
        print("TickFlow日K失败:", str(e)[:120])
        return None, "none"


def get_daily_history(code, date, days=30):
    code = norm_code(code)
    if not code:
        return None, "none"
    start = (dt.date.today() - dt.timedelta(days=days)).strftime("%Y%m%d")

    # 东财
    try:
        df = ak.stock_zh_a_hist_em(symbol=code, period="daily", start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "收盘" in df.columns:
            out = df.rename(columns={"日期": "date", "收盘": "close"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "eastmoney"
    except Exception as e:
        print("日K东财失败:", code, str(e)[:100])
    time.sleep(1.2)

    # 腾讯
    try:
        symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
        df = ak.stock_zh_a_hist_tx(symbol=symbol, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "tencent"
    except Exception as e:
        print("日K腾讯失败:", code, str(e)[:100])
    time.sleep(1.2)

    # 新浪
    try:
        symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
        df = ak.stock_zh_a_daily(symbol=symbol, start_date=start, end_date=date, adjust="qfq")
        if df is not None and not df.empty and "close" in df.columns:
            dc = "date" if "date" in df.columns else df.columns[0]
            out = df.rename(columns={dc: "date"})[["date", "close"]].copy()
            out["date"] = out["date"].astype(str).str[:10].str.replace("-", "")
            out["close"] = out["close"].astype(float)
            return out.sort_values("date"), "sina"
    except Exception as e:
        print("日K新浪失败:", code, str(e)[:100])

    # TickFlow
    df, src = fetch_tickflow_kline(code, date)
    if df is not None:
        return df, src

    return None, "none"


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


# =========================================================
# 3. 主力资金流
# =========================================================
def fetch_fund_flow():
    df = safe_call(ak.stock_fund_flow_individual_rank_em, indicator="今日", retries=3, wait=8, label="fund_flow_rank")
    if df is None or df.empty:
        return {}, "none", "资金流排名接口失败或为空"
    cols = [str(c) for c in df.columns]
    code_col = next((c for c in df.columns if str(c) in ["股票代码", "代码", "证券代码"]), None)
    inflow_col = next((c for c in df.columns if "主力" in str(c) and "净额" in str(c)), None) or next(
        (c for c in df.columns if "净额" in str(c)), None)
    ratio_col = next((c for c in df.columns if "主力" in str(c) and "净占比" in str(c)), None) or next(
        (c for c in df.columns if "净占比" in str(c)), None)
    if not code_col or not inflow_col:
        return {}, "column_mismatch", f"列名不匹配: {cols[:12]}"
    out = {}
    for _, r in df.iterrows():
        code = norm_code(r.get(code_col))
        if code:
            out[code] = {
                "main_inflow": to_float(r.get(inflow_col)),
                "main_ratio": to_float(r.get(ratio_col)) if ratio_col else None,
            }
    return out, "eastmoney_rank", "ok"


def fetch_individual_fund_flow_fallback(codes):
    out = {}
    for code in codes[:15]:
        market = "sh" if code.startswith(("6", "9")) else "sz"
        try:
            df = ak.stock_individual_fund_flow(stock=code, market=market)
            if df is not None and not df.empty:
                last = df.iloc[-1]
                inflow_col = next((c for c in df.columns if "主力" in str(c) and "净额" in str(c)), None)
                if inflow_col:
                    out[code] = {"main_inflow": to_float(last.get(inflow_col)), "main_ratio": None}
        except Exception as e:
            print("个股资金流失败:", code, str(e)[:100])
        time.sleep(1.0)
    return out


# =========================================================
# 4. 概念/题材定位
# =========================================================
CONCEPT_KEYWORDS = {
    "机器人": ["机器人", "减速器", "灵巧手", "伺服", "空心杯", "丝杠", "宇树", "人形"],
    "华为算力": ["华为", "昇腾", "鲲鹏", "算力", "CPO", "液冷", "服务器", "数据中心"],
    "软件/IT": ["软件开发", "IT服务", "计算机", "信创", "数据要素", "人工智能", "AI", "互联网", "网络安全"],
    "通信": ["通信设备", "通信服务", "光模块", "5G", "卫星", "光纤"],
    "消费电子": ["消费电子", "AI眼镜", "AR", "MR", "手机", "光学光电子", "智能穿戴"],
    "电力/电网": ["电力", "电网", "特高压", "绿电", "电源设备"],
    "半导体": ["半导体", "芯片", "集成电路", "封测"],
    "医药": ["化学制药", "医疗器械", "生物制品", "医疗服务", "中药"],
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
        return [], "涨停池为空，无法计算概念", {"zt_industry_rank": [], "avoid": {"dt_industry": [], "zb_industry": []}}
    zt_codes = set(norm_code(x) for x in zt["代码"].astype(str).tolist())
    concept_map = {}
    failed_concepts = []

    concepts_df = safe_call(ak.stock_board_concept_name_em, retries=2, wait=8, label="concept_list")
    if concepts_df is not None and not concepts_df.empty and "板块名称" in concepts_df.columns:
        top = concepts_df.sort_values(by="涨跌幅", ascending=False).head(20)
        for _, row in top.iterrows():
            cname = str(row.get("板块名称", ""))
            if not cname:
                continue
            cons = safe_call(ak.stock_board_concept_cons_em, symbol=cname, retries=1, wait=3, label=f"cons:{cname}")
            if cons is None or cons.empty or "代码" not in cons.columns:
                failed_concepts.append(cname)
                time.sleep(1.2)
                continue
            cons_codes = set(norm_code(x) for x in cons["代码"].astype(str).tolist())
            hit = zt_codes & cons_codes
            if len(hit) >= 2:
                sub = zt[zt["代码"].map(norm_code).isin(hit)]
                max_board = int(sub["连板数"].fillna(1).astype(int).max()) if "连板数" in sub.columns else 1
                concept_map[cname] = {
                    "name": cname, "zt_count": len(hit), "max_board": max_board,
                    "stocks": sub[["代码", "名称", "连板数"]].to_dict("records"),
                    "source": "东财概念成分∩涨停池"
                }
            time.sleep(1.5)

    kw_map = {}
    for _, r in zt.iterrows():
        code = norm_code(r.get("代码"))
        name = str(r.get("名称", ""))
        industry = str(r.get("所属行业", ""))
        boards = int(to_float(r.get("连板数", 1), 1))
        for c in classify_concept_by_keyword(name, industry):
            kw_map.setdefault(c, []).append({"code": code, "name": name, "boards": boards, "industry": industry})

    for c, arr in kw_map.items():
        if c not in concept_map:
            concept_map[c] = {
                "name": c, "zt_count": len(arr), "max_board": max(x["boards"] for x in arr),
                "stocks": arr, "source": "关键词映射兜底"
            }

    concept_rank = sorted(concept_map.values(), key=lambda x: (-x["zt_count"], -x["max_board"]))[:12]

    zt_industry = {}
    for _, r in zt.iterrows():
        ind = str(r.get("所属行业", "未知"))
        b = int(to_float(r.get("连板数", 1), 1))
        zt_industry.setdefault(ind, {"count": 0, "max_board": 0})
        zt_industry[ind]["count"] += 1
        zt_industry[ind]["max_board"] = max(zt_industry[ind]["max_board"], b)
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

    if concept_rank and any(x["source"].startswith("东财") for x in concept_rank):
        src_note = f"东财概念成分∩涨停池（失败{len(failed_concepts)}个）"
    elif concept_rank:
        src_note = f"关键词兜底（东财概念成分失败{len(failed_concepts)}个，需人工核对）"
    else:
        src_note = "概念数据源均不可用"

    return concept_rank, src_note, {
        "zt_industry_rank": zt_industry_rank,
        "avoid": {
            "dt_industry": sorted(dt_industry.items(), key=lambda x: -x[1]),
            "zb_industry": sorted(zb_industry.items(), key=lambda x: -x[1]),
        }
    }


# =========================================================
# 5. 晋级率 / 昨日溢价
# =========================================================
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
        df["boards"] = df[board_col].fillna(1).astype(int)
        df["is_zt_today"] = df["code6"].isin(zt_codes)
        high = df[df["boards"] >= 2]
        overall = round(high["is_zt_today"].sum() / len(high) * 100, 1) if len(high) else None
        by_board = {}
        for b in sorted(df["boards"].unique()):
            sub = df[df["boards"] == b]
            if len(sub):
                promoted = int(sub["is_zt_today"].sum())
                by_board[f"{b}进{b+1}"] = {
                    "total": int(len(sub)), "promoted": promoted,
                    "rate": round(promoted / len(sub) * 100, 1)
                }
        premium = round(df[pct_col].astype(float).mean(), 2) if pct_col else None
        return {
            "overall": overall, "by_board": by_board, "prev_premium": premium,
            "note": f"昨日≥2板{len(high)}只，今日晋级{int(high['is_zt_today'].sum())}只"
        }
    except Exception as e:
        return {"overall": None, "by_board": {}, "prev_premium": None, "note": f"晋级明细失败: {e}"}


# =========================================================
# 6. 模式A/B候选
# =========================================================
def build_mode_candidates(prev, zt_codes, date, concept_rank, fund_flow, dt_industry):
    break_high, first_yin, big_loss, high_board_feedback = [], [], [], []
    if prev is None or prev.empty:
        return break_high, first_yin, big_loss, high_board_feedback
    pct_col = next((c for c in ["涨跌幅", "今日涨跌幅"] if c in prev.columns), None)
    board_col = next((c for c in ["昨日连板数", "连板数"] if c in prev.columns), None)
    if not pct_col or not board_col:
        return break_high, first_yin, big_loss, high_board_feedback

    main_concepts = set(x["name"] for x in concept_rank[:5])
    for _, r in prev.iterrows():
        code = norm_code(r.get("代码"))
        name = str(r.get("名称", ""))
        industry = str(r.get("所属行业", ""))
        pct = to_float(r.get(pct_col, 0))
        y_boards = int(to_float(r.get(board_col, 0), 0))
        ff = fund_flow.get(code, {})

        if pct <= -5:
            big_loss.append({"code": code, "name": name, "pct": pct, "industry": industry,
                             "main_inflow": ff.get("main_inflow")})
        if y_boards >= 2:
            high_board_feedback.append({
                "code": code, "name": name, "yesterday_boards": y_boards,
                "pct_today": pct, "industry": industry, "still_zt": code in zt_codes
            })
        if y_boards >= 2 and code not in zt_codes:
            item = {
                "code": code, "name": name, "pct_today": pct,
                "yesterday_boards": y_boards, "industry": industry,
                "main_inflow": ff.get("main_inflow"), "adjust_days": 1,
            }
            item = enrich_stock_metrics(item, date)
            reasons, ok = [], True
            if pct < -6:
                ok = False
                reasons.append("断板日跌幅超过-6%")
            if pct < -9.5:
                ok = False
                reasons.append("断板日接近/达到跌停")
            if item.get("above_ma5") is False:
                ok = False
                reasons.append("收盘跌破5日线")
            if item.get("above_ma5") is None:
                reasons.append("5日线数据缺失，需人工核对")
                ok = False
            concept_hits = classify_concept_by_keyword(name, industry)
            in_main = any(c in main_concepts for c in concept_hits)
            if any(ind == industry and cnt >= 2 for ind, cnt in dt_industry):
                ok = False
                reasons.append(f"所属行业{industry}跌停集中(≥2家)")
            item["concept_hits"] = concept_hits
            item["in_mainline"] = in_main
            item["mode_a_form_ok"] = ok
            item["mode_a_reasons"] = reasons
            break_high.append(item)
            if -9 <= pct <= -5:
                first_yin.append(item.copy())

    if not fund_flow:
        fallback_ff = fetch_individual_fund_flow_fallback([x["code"] for x in break_high + first_yin])
        for x in break_high + first_yin:
            if x["code"] in fallback_ff:
                x["main_inflow"] = fallback_ff[x["code"]]["main_inflow"]
    return break_high, first_yin, big_loss, high_board_feedback


# =========================================================
# 7. Prompt
# =========================================================
def build_prompt():
    return """你是一个A股超短线龙头复盘助手。只能根据我给的JSON整理报告，禁止编造任何数字。
硬性要求：
1. 所有数字以JSON为准；JSON为null或缺失，写“数据缺失”，不得推测。
2. 严格区分 amount（成交额，元）和 seal_money（封板资金，元）；输出换算为亿元/万元，并写明是“成交额”还是“封板资金”，绝不得把成交额写成封单。
3. 必须区分：空间身位标（最高连板）与逻辑核心标（成交额/主力资金/业务实锤/容量核心）。二者背离时必须标“高位分歧预警”。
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
- 逻辑核心标：成交额前列+主力净流入方向（缺失写缺失）
- 高位分歧预警

2️⃣ 主线定位
【概念主线】每个概念：涨停家数、最高板、梯队个股、口径来源、判定（主线/次强/支线/回避）
【行业辅助】前三行业+最高板+判定
【一致性】说明概念与行业口径是否一致

3️⃣ 龙头定位
- 空间身位标（最高连板）：封板质量、是否一字/换手、炸板次数、封单占成交比
- 逻辑核心标（容量/中军）：成交额、主力净流入、是否走弱
- 先锋标：板块内最早封板个股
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
    for i in range(0, len(text), 2800):
        chunk = text[i:i + 2800]
        try:
            r = requests.post(FEISHU_WEBHOOK_URL, json={"msg_type": "text", "content": {"text": chunk}}, timeout=30)
            print("飞书推送状态:", r.status_code, r.text[:200])
        except Exception as e:
            print("飞书推送失败:", e)


def main():
    date = get_recent_trade_date()
    print("复盘日期:", date)

    zt, zb, dt_pool, prev, meta = fetch_pools(date)
    fund_flow, fund_flow_source, fund_flow_note = fetch_fund_flow()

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
            boards = int(to_float(r.get("连板数", 1), 1))
            ff = fund_flow.get(code, {})
            amount = to_float(r.get("成交额", 0))
            seal_money = to_float(r.get("封板资金", 0))
            item = {
                "code": code, "name": str(r.get("名称", "")),
                "industry": str(r.get("所属行业", "")), "boards": boards,
                "amount": amount, "amount_yi": round(amount / 1e8, 2) if amount else 0,
                "seal_money": seal_money, "seal_money_wan": round(seal_money / 1e4, 2) if seal_money else 0,
                "seal_ratio": round(seal_money / amount * 100, 1) if amount else None,
                "first_time": str(r.get("首次封板时间", "")),
                "last_time": str(r.get("最后封板时间", "")),
                "broken_times": int(to_float(r.get("炸板次数", 0))),
                "main_inflow": ff.get("main_inflow"), "main_ratio": ff.get("main_ratio"),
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

    if not fund_flow and (break_high or first_yin):
        fund_flow_source = "individual_fallback"
        fund_flow_note = "排名接口失败，已对候选股逐个兜底"

    highest_board = max([x["boards"] for x in zt_rows], default=0)
    space_leaders = [x for x in zt_rows if x["boards"] == highest_board]
    capacity_leaders = sorted(zt_rows, key=lambda x: -x["amount"])[:8]

    integrity_warnings = []
    if zt_count is None:
        integrity_warnings.append("涨停池未返回，情绪与梯队不完整")
    if dt_count is None:
        integrity_warnings.append("跌停池未返回，亏钱效应不完整")
    if zb_count is None:
        integrity_warnings.append("炸板池未返回，炸板率不可用")
    if prev is None:
        integrity_warnings.append("昨日涨停池未返回，晋级率/大面名单缺失")
    if promo_rate is None and prev is not None:
        integrity_warnings.append(f"晋级率缺失：{promo_note}")
    if not fund_flow and fund_flow_source == "none":
        integrity_warnings.append(f"主力资金流缺失：{fund_flow_note}")
    if concept_source.startswith("关键词"):
        integrity_warnings.append(f"概念主线为关键词兜底口径：{concept_source}")
    if not TICKFLOW_API_KEY:
        integrity_warnings.append("未配置 TICKFLOW_API_KEY，日K第四级兜底未启用")
    if not HITHINK_FINANCE_API_KEY:
        integrity_warnings.append("未配置 HITHINK_FINANCE_API_KEY，东财池失败时无同花顺兜底")

    payload = {
        "date": date, "zt_count": zt_count, "dt_count": dt_count, "zb_count": zb_count,
        "zb_rate": zb_rate, "promotion_rate": promo_rate, "promotion_note": promo_note,
        "promotion_detail": promo_detail,
        "ladders": ladders, "zt_rows": zt_rows[:80],
        "space_leaders": space_leaders[:10],
        "capacity_leaders": capacity_leaders,
        "zt_industry_rank": zt_industry_rank,
        "dt_industry": dt_industry, "zb_industry": zb_industry,
        "big_loss": big_loss, "big_loss_status": "missing" if prev is None else ("none" if not big_loss else "ok"),
        "high_board_feedback": high_board_feedback,
        "break_high": break_high, "first_yin": first_yin,
        "first_yin_note": "无符合模式B标的" if not first_yin else f"首阴候选{len(first_yin)}只",
        "concept_rank": concept_rank, "concept_source": concept_source,
        "_meta": {
            "sources": meta, "concept_source": concept_source, "promotion_note": promo_note,
            "fund_flow_source": fund_flow_source, "fund_flow_note": fund_flow_note,
            "tickflow_enabled": bool(TICKFLOW_API_KEY), "hithink_enabled": bool(HITHINK_FINANCE_API_KEY),
            "integrity_warnings": integrity_warnings,
            "warning": "涨停/炸板/跌停池：东财优先，同花顺兜底；日K：东财→腾讯→新浪→TickFlow；概念：东财成分∩涨停池优先，关键词兜底。"
        }
    }

    if not DEEPSEEK_API_KEY:
        print("缺少 DEEPSEEK_API_KEY")
        return

    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": "deepseek-chat", "temperature": 0.1,
            "messages": [{"role": "system", "content": build_prompt()},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
        },
        timeout=180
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
