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
SOURCE_PRIORITY = os.environ.get("SHORT_TERM_SOURCE_PRIORITY", "em,tx,sina").split(",")


def safe_call(fn, retries=2, wait=5, label="", **kwargs):
    """带退避的重试；东财限流时不疯狂重试"""
    for i in range(retries):
        try:
            return fn(**kwargs)
        except Exception as e:
            msg = str(e)
            print(f"[失败 {i+1}/{retries}] {label or getattr(fn, '__name__', '')}: {msg[:200]}")
            if any(k in msg for k in ["Push2RateLimitError", "502", "403", "banned", "blocked", "频率"]):
                time.sleep(wait + random.uniform(3, 6))
            else:
                time.sleep(wait)
    return None


def get_recent_trade_date():
    if REVIEW_DATE:
        return REVIEW_DATE
    today = dt.date.today()
    # 已按 AkShare 1.20.45+ 改为 calendar_trade_date_hist_sina
    df = safe_call(ak.calendar_trade_date_hist_sina, retries=2, wait=3, label="trade_date")
    if df is not None and not df.empty:
        dates = [str(x) for x in df["trade_date"].tolist() if str(x) <= str(today)]
        if dates:
            return dates[-1].replace("-", "")
    return today.strftime("%Y%m%d")


# ---------- 1. 涨停/炸板/跌停/昨日涨停 ----------
def fetch_pools(date):
    meta = []
    zt = safe_call(ak.stock_zt_pool_em, date=date, retries=3, wait=8, label="zt_pool")
    time.sleep(3)
    zb = safe_call(ak.stock_zt_pool_zbgc_em, date=date, retries=2, wait=8, label="zb_pool")
    time.sleep(3)
    dt_pool = safe_call(ak.stock_zt_pool_dtgc_em, date=date, retries=3, wait=12, label="dt_pool")
    time.sleep(3)
    prev = safe_call(ak.stock_zt_pool_previous_em, date=date, retries=3, wait=12, label="prev_pool")

    if zt is None or zt.empty:
        meta.append({"field": "涨停池", "status": "东财失败，无备用池源，标记为缺失", "source": "none"})
    else:
        meta.append({"field": "涨停池", "status": f"ok({len(zt)}只)", "source": "eastmoney"})

    if zb is None or zb.empty:
        meta.append({"field": "炸板池", "status": "东财失败/为空", "source": "none"})
    else:
        meta.append({"field": "炸板池", "status": f"ok({len(zb)}只)", "source": "eastmoney"})

    if dt_pool is None or dt_pool.empty:
        meta.append({"field": "跌停池", "status": "东财失败/为空", "source": "none"})
    elif "所属行业" not in dt_pool.columns:
        meta.append({"field": "跌停池", "status": "返回列缺失(无所属行业)", "source": "eastmoney"})
    else:
        meta.append({"field": "跌停池", "status": f"ok({len(dt_pool)}只)", "source": "eastmoney"})

    if prev is None or prev.empty:
        meta.append({"field": "昨日涨停池", "status": "东财失败/为空", "source": "none"})
    elif "涨跌幅" not in prev.columns or "昨日连板数" not in prev.columns:
        meta.append({"field": "昨日涨停池", "status": "返回列缺失(涨跌幅/昨日连板数)", "source": "eastmoney"})
    else:
        meta.append({"field": "昨日涨停池", "status": f"ok({len(prev)}只)", "source": "eastmoney"})

    return zt, zb, dt_pool, prev, meta


# ---------- 2. 5日线：东财 → 腾讯降级 ----------
def get_ma5(code, date):
    code = str(code).zfill(6)

    for source in ["em"] + [s for s in SOURCE_PRIORITY if s != "em"]:
        if source == "em":
            try:
                hist = ak.stock_zh_a_hist_em(
                    symbol=code, period="daily",
                    start_date=(dt.date.today() - dt.timedelta(days=25)).strftime("%Y%m%d"),
                    end_date=date, adjust="qfq"
                )
                if hist is not None and len(hist) >= 5:
                    closes = hist["收盘"].astype(float).tolist()
                    ma5 = sum(closes[-5:]) / 5
                    return round(ma5, 2), closes[-1] >= ma5, "eastmoney"
            except Exception as e:
                print("MA5东财失败:", code, str(e)[:120])

        if source == "tx":
            try:
                symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
                hist = ak.stock_zh_a_hist_tx(
                    symbol=symbol,
                    start_date=(dt.date.today() - dt.timedelta(days=25)).strftime("%Y%m%d"),
                    end_date=date, adjust="qfq"
                )
                if hist is not None and len(hist) >= 5:
                    closes = hist["close"].astype(float).tolist()
                    ma5 = sum(closes[-5:]) / 5
                    return round(ma5, 2), closes[-1] >= ma5, "tencent"
            except Exception as e:
                print("MA5腾讯失败:", code, str(e)[:120])

        time.sleep(1.5)

    return None, None, "none"


# ---------- 新增：个股主力资金流向 ----------
def fetch_fund_flow():
    """返回 ({code: {'main_inflow': 元, 'main_ratio': %}}, source)"""
    df = safe_call(ak.stock_fund_flow_individual_rank_em, indicator="今日", retries=2, wait=8, label="fund_flow")
    if df is None or df.empty:
        return {}, "none"

    code_col = "代码" if "代码" in df.columns else None
    inflow_col = next((c for c in df.columns if "主力净流入" in str(c) and "净额" in str(c)), None)
    ratio_col = next((c for c in df.columns if "主力净流入" in str(c) and "净占比" in str(c)), None)

    if not code_col or not inflow_col:
        print("资金流接口列名不符:", list(df.columns)[:10])
        return {}, "column_mismatch"

    out = {}
    for _, r in df.iterrows():
        code = str(r.get(code_col, "")).zfill(6)
        try:
            inflow = float(r.get(inflow_col, 0) or 0)
        except Exception:
            inflow = 0.0
        try:
            ratio = float(r.get(ratio_col, 0) or 0) if ratio_col else None
        except Exception:
            ratio = None
        out[code] = {"main_inflow": inflow, "main_ratio": ratio}
    return out, "eastmoney"


# ---------- 3. 概念涨停家数：成分股 ∩ 涨停池，失败用关键词兜底 ----------
def build_concept_rank(zt, date):
    result = []
    failed = []
    if zt is None or zt.empty:
        return result, "涨停池为空，无法计算概念"
    zt_codes = set(str(x).zfill(6) for x in zt["代码"].astype(str).tolist())

    concepts = safe_call(ak.stock_board_concept_name_em, retries=2, wait=8, label="concept_list")
    if concepts is not None and not concepts.empty:
        top = concepts.sort_values(by="涨跌幅", ascending=False).head(15)
        for _, row in top.iterrows():
            name = str(row.get("板块名称", ""))
            cons = safe_call(ak.stock_board_concept_cons_em, symbol=name, retries=2, wait=4, label=f"cons:{name}")
            if cons is None or cons.empty or "代码" not in cons.columns:
                failed.append(name)
                time.sleep(1.5)
                continue
            cons_codes = set(str(x).zfill(6) for x in cons["代码"].astype(str).tolist())
            hit = zt_codes & cons_codes
            if len(hit) >= 2:
                sub = zt[zt["代码"].astype(str).str.zfill(6).isin(hit)]
                max_board = int(sub["连板数"].max()) if "连板数" in sub.columns else 1
                result.append({
                    "name": name,
                    "zt_count": len(hit),
                    "max_board": max_board,
                    "source": "concept_cons∩zt"
                })
            time.sleep(2.0)

        if result:
            result.sort(key=lambda x: (-x["zt_count"], -x["max_board"]))
            return result[:10], f"concept_cons∩zt（东财概念成分，失败{len(failed)}个）"

    kw = {
        "机器人": ["机器人", "减速器", "灵巧手", "伺服", "空心杯", "丝杠", "宇树"],
        "华为算力": ["华为", "昇腾", "鲲鹏", "算力", "CPO", "液冷", "服务器"],
        "消费电子": ["消费电子", "AI眼镜", "AR", "MR"],
        "电力": ["电力", "电网", "特高压", "绿电"],
        "通信": ["通信设备", "光模块", "5G", "卫星"],
    }
    kw_hits = {}
    for _, r in zt.iterrows():
        text = f'{r.get("名称","")} {r.get("所属行业","")}'
        for c, words in kw.items():
            if any(w in text for w in words):
                kw_hits.setdefault(c, []).append(int(r.get("连板数", 1) or 1))
    if kw_hits:
        for c, boards in kw_hits.items():
            result.append({
                "name": c,
                "zt_count": len(boards),
                "max_board": max(boards),
                "source": "keyword_fallback"
            })
        result.sort(key=lambda x: (-x["zt_count"], -x["max_board"]))
        return result[:10], f"keyword_fallback（东财概念成分失败{len(failed)}个，需人工核对）"

    return [], f"概念数据源均不可用（失败{len(failed)}个）"


# ---------- 4. 晋级率本地计算 ----------
def calc_promotion(prev, zt_codes):
    if prev is None or prev.empty:
        return None, "昨日涨停池缺失"
    try:
        prev_high = prev[prev["昨日连板数"].astype(float) >= 2]
        if prev_high.empty:
            return None, "昨日无≥2板"
        promoted = len(set(prev_high["代码"].astype(str).str.zfill(6)) & zt_codes)
        rate = round(promoted / len(prev_high) * 100, 1)
        return rate, f"昨日≥2板{len(prev_high)}只，今日晋级{promoted}只"
    except Exception as e:
        return None, f"晋级率计算失败: {e}"


def build_prompt():
    return """你是一个A股超短线龙头复盘助手。只能根据我给的JSON整理报告，禁止编造任何数字。
硬性要求：
1. 所有数字以JSON为准；JSON为null或缺失，写“数据缺失”，不得推测。
2. 区分空间身位标（最高连板）与逻辑核心标（容量/主力资金/业务实锤）；二者背离必须标“高位分歧预警”。
3. 模式A/B候选逐条写：结论（符合/降级观察/不符合）+原因+次日确认锚点+失效条件。
4. 主线优先概念，其次行业；跌停集中或昨日连板大面方向列入排雷。
5. 只给观察条件、验证信号、失效条件、仓位上限，不给买卖指令。
6. 报告末尾附“数据来源与校验说明”，如实转述JSON中的_meta。
7. 如果 _meta.integrity_warnings 非空，必须在报告最顶部输出“⚠️ 数据完整性警告”，逐条列出后再输出正文。

严格按以下Markdown结构输出：

📊 A股短线复盘｜日期
一句话：情绪阶段+赚钱效应+明天看主线与身位标能否加强

🚨 0️⃣ 今日排雷
- 跌停集中方向（≥2家）
- 昨日连板今日大跌/大面名单
- 炸板集中方向
- 结论：禁止接力/禁止反包方向

1️⃣ 情绪阶段
- 涨停/跌停/炸板率/晋级率
- 连板梯队
- 机器初判
- 空间身位标（附封单/炸板次数/封板时间）
- 逻辑核心标（成交额/主力方向）
- 高位分歧预警

2️⃣ 主线
【概念主线】涨停家数、最高板、梯队、判定、口径来源
【行业辅助】前三行业+判定

3️⃣ 亏钱效应
跌停/炸板/昨日涨停今日跌超5%/高位连板反馈/解读

4️⃣ 模式A/B候选池
【模式A】逐只：身份、断板日涨跌幅、5日线（附来源）、调整天数、板块是否主线、结论+原因、次日锚点、失效条件
【模式B】逐只：连板数、首阴跌幅、5日线、结论+原因、买点锚点、失效条件

5️⃣ 明天验证信号
发酵加速/转弱警报/主线延续走弱/亏钱效应收敛扩散/仓位上限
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
            r = requests.post(
                FEISHU_WEBHOOK_URL,
                json={"msg_type": "text", "content": {"text": chunk}},
                timeout=30
            )
            print("飞书推送状态:", r.status_code, r.text[:200])
        except Exception as e:
            print("飞书推送失败:", e)


def main():
    date = get_recent_trade_date()
    print("复盘日期:", date)

    zt, zb, dt_pool, prev, meta = fetch_pools(date)
    fund_flow, fund_flow_source = fetch_fund_flow()

    zt_count = len(zt) if zt is not None else None
    zb_count = len(zb) if zb is not None else None
    dt_count = len(dt_pool) if dt_pool is not None else None
    zb_rate = round(zb_count / (zt_count + zb_count) * 100, 1) if (
        zt_count is not None and zb_count is not None and (zt_count + zb_count)
    ) else None

    zt_rows = []
    ladders = {}
    zt_codes = set()

    if zt is not None and not zt.empty:
        for _, r in zt.iterrows():
            code = str(r.get("代码", "")).zfill(6)
            zt_codes.add(code)
            boards = int(r.get("连板数", 1) or 1)
            ff = fund_flow.get(code, {})
            item = {
                "code": code,
                "name": str(r.get("名称", "")),
                "industry": str(r.get("所属行业", "")),
                "boards": boards,
                "amount": float(r.get("成交额", 0) or 0),
                "seal_money": float(r.get("封板资金", 0) or 0),
                "first_time": str(r.get("首次封板时间", "")),
                "last_time": str(r.get("最后封板时间", "")),
                "broken_times": int(r.get("炸板次数", 0) or 0),
                "main_inflow": ff.get("main_inflow"),
                "main_ratio": ff.get("main_ratio"),
            }
            zt_rows.append(item)
            ladders.setdefault(str(boards), []).append(item["name"])

    big_loss = []
    break_high = []
    first_yin = []

    if prev is not None and not prev.empty and "涨跌幅" in prev.columns:
        for _, r in prev.iterrows():
            code = str(r.get("代码", "")).zfill(6)
            pct = float(r.get("涨跌幅", 0) or 0)
            y_boards = int(r.get("昨日连板数", 0) or 0)
            ff = fund_flow.get(code, {})

            if pct <= -5:
                big_loss.append({
                    "code": code,
                    "name": str(r.get("名称", "")),
                    "pct": pct,
                    "industry": str(r.get("所属行业", "")),
                    "main_inflow": ff.get("main_inflow"),
                })

            if y_boards >= 2 and code not in zt_codes:
                item = {
                    "code": code,
                    "name": str(r.get("名称", "")),
                    "pct_today": pct,
                    "yesterday_boards": y_boards,
                    "industry": str(r.get("所属行业", "")),
                    "main_inflow": ff.get("main_inflow"),
                    "adjust_days": 1,
                }
                break_high.append(item)
                if -9 <= pct <= -5:
                    first_yin.append(item)

    ma5_meta = []
    for item in break_high + first_yin:
        ma5, above, src = get_ma5(item["code"], date)
        if ma5 is not None:
            item["ma5"] = ma5
            item["above_ma5"] = above
        item["ma5_source"] = src
        ma5_meta.append({"code": item["code"], "source": src})

    promo_rate, promo_note = calc_promotion(prev, zt_codes)
    concept_rank, concept_source = build_concept_rank(zt, date)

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

    zt_industry_rank = {}
    for x in zt_rows:
        zt_industry_rank[x["industry"]] = zt_industry_rank.get(x["industry"], 0) + 1

    integrity_warnings = []
    if zt_count is None:
        integrity_warnings.append("涨停池未返回，情绪与梯队判断不完整")
    if dt_count is None:
        integrity_warnings.append("跌停池未返回，亏钱效应判断不完整（dt_count为null）")
    if zb_count is None:
        integrity_warnings.append("炸板池未返回，炸板率不可用")
    if promo_rate is None:
        integrity_warnings.append(f"晋级率缺失：{promo_note}")
    if prev is None:
        integrity_warnings.append("昨日涨停池未返回，大面/晋级校验缺失")
    if not fund_flow:
        integrity_warnings.append("主力资金流接口未返回，逻辑核心标缺资金方向")
    if concept_source.startswith("keyword_fallback"):
        integrity_warnings.append("概念主线使用了关键词兜底口径，非东财成分交集，需人工核对")

    payload = {
        "date": date,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate": zb_rate,
        "promotion_rate": promo_rate,
        "promotion_note": promo_note,
        "ladders": ladders,
        "zt_rows": zt_rows[:80],
        "dt_industry": sorted(dt_industry.items(), key=lambda x: -x[1]),
        "zb_industry": sorted(zb_industry.items(), key=lambda x: -x[1]),
        "zt_industry_rank": sorted(zt_industry_rank.items(), key=lambda x: -x[1])[:10],
        "big_loss": big_loss,
        "break_high": break_high,
        "first_yin": first_yin,
        "concept_rank": concept_rank,
        "concept_source": concept_source,
        "ma5_meta": ma5_meta[:30],
        "fund_flow_source": fund_flow_source,
        "_meta": {
            "sources": meta,
            "concept_source": concept_source,
            "promotion_note": promo_note,
            "fund_flow_source": fund_flow_source,
            "ma5_source_counts": {
                "eastmoney": sum(1 for x in ma5_meta if x["source"] == "eastmoney"),
                "tencent": sum(1 for x in ma5_meta if x["source"] == "tencent"),
                "none": sum(1 for x in ma5_meta if x["source"] == "none"),
            },
            "integrity_warnings": integrity_warnings,
            "warning": "涨停/跌停/炸板池依赖东财；5日线已做腾讯降级；概念已做成分交集+关键词兜底。"
        }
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
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}
            ]
        },
        timeout=180
    )

    if resp.status_code != 200:
        print("DeepSeek调用失败:", resp.status_code, resp.text[:500])
        return

    report = resp.json()["choices"][0]["message"]["content"]

    if integrity_warnings:
        warn_block = "⚠️ 数据完整性警告：\n" + "\n".join(f"- {w}" for w in integrity_warnings) + "\n\n"
        report = warn_block + report

    print(report)
    send_feishu(report)


if __name__ == "__main__":
    main()
