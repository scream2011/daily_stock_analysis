import os
import json
import time
import datetime as dt
import requests
import akshare as ak

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "")
REVIEW_DATE = os.environ.get("REVIEW_DATE", "").strip()


def safe_call(fn, retries=3, wait=3, **kwargs):
    for i in range(retries):
        try:
            return fn(**kwargs)
        except Exception as e:
            print(f"接口失败({i+1}/{retries}):", getattr(fn, "__name__", str(fn)), e)
            time.sleep(wait)
    return None


def get_recent_trade_date():
    if REVIEW_DATE:
        return REVIEW_DATE
    today = dt.date.today()
    df = safe_call(ak.tool_trade_date_hist_sina, retries=2, wait=2)
    if df is not None and not df.empty:
        dates = [str(x) for x in df["trade_date"].tolist() if str(x) <= str(today)]
        if dates:
            return dates[-1].replace("-", "")
    return today.strftime("%Y%m%d")


def build_prompt():
    return """你是一个A股超短线龙头复盘助手。只能根据我给你的JSON数据整理报告，禁止编造任何数字。
硬性要求：
1. 所有涨停数、跌停数、连板数、炸板率、涨跌幅、模式条件判断，必须以JSON为准；缺失就写“数据缺失”。
2. 必须严格区分：空间身位标（最高连板）和逻辑核心标（容量核心/主线中军/主力资金方向）。如果二者背离，必须标“高位分歧预警”。
3. 模式A（弱转强反包）和模式B（龙头首阴低吸）候选，必须逐条写：结论（符合/降级观察/不符合）+ 原因 + 次日确认锚点 + 失效条件。
4. 主线优先看概念/题材，其次看行业。跌停集中或昨日连板大面的方向要列入“今日排雷/回避”。
5. 只给观察条件、验证信号、失效条件和仓位上限，不给具体买卖指令。

请严格按以下Markdown结构输出：

📊 A股短线复盘｜日期
一句话：情绪阶段 + 赚钱效应扩散/收敛 + 明天看主线与身位标能否加强

🚨 0️⃣ 今日排雷（回避方向）
- 跌停集中方向（≥2家）
- 昨日连板今日大跌/大面名单
- 炸板集中方向
- 结论：今天禁止接力/禁止反包的方向

1️⃣ 情绪处于什么阶段
- 涨停/跌停/炸板率/晋级率
- 连板梯队：X板：... ｜ 2板：... ｜ 首板N只
- 机器初判：发酵/分歧/退潮/待确认
- 空间身位标：是谁、几板、哪个概念、封板质量
- 逻辑核心标：是谁、成交额、主力方向
- 高位分歧预警：有/无及原因

2️⃣ 主线是什么
【概念主线】
每个概念：涨停家数、最高板、梯队（龙头/中军/补涨）、判定（主线/支线/回避）
【行业辅助】
涨停前三行业 + 判定

3️⃣ 亏钱效应在哪
- 跌停、炸板、昨日涨停今日跌超5%
- 高位连板反馈
- 解读

4️⃣ 模式A / 模式B候选池
【模式A：弱转强反包】
逐只写：身份、断板日涨跌幅、是否在5日线上、调整天数、板块是否主线、结论+原因、次日确认锚点、失效条件
【模式B：龙头首阴低吸】
逐只写：连板数、首阴跌幅、是否破5日线、结论+原因、买点锚点、失效条件

5️⃣ 明天看什么信号验证
- 发酵加速条件
- 转弱警报条件
- 主线延续/走弱条件
- 亏钱效应收敛/扩散条件
- 仓位上限建议
情绪锚点：只作观察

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

    zt = safe_call(ak.stock_zt_pool_em, date=date)
    zb = safe_call(ak.stock_zt_pool_zbgc_em, date=date)
    dt_pool = safe_call(ak.stock_zt_pool_dtgc_em, date=date)
    prev = safe_call(ak.stock_zt_pool_previous_em, date=date)
    concepts_df = safe_call(ak.stock_board_concept_name_em, retries=2, wait=4)

    if concepts_df is None:
        print("概念板块接口暂时不可用，跳过概念排行，使用涨停池行业兜底")

    zt_count = len(zt) if zt is not None else 0
    zb_count = len(zb) if zb is not None else 0
    dt_count = len(dt_pool) if dt_pool is not None else 0
    zb_rate = round(zb_count / (zt_count + zb_count) * 100, 1) if (zt_count + zb_count) else 0

    ladders = {}
    zt_rows = []
    if zt is not None and not zt.empty:
        for _, r in zt.iterrows():
            boards = int(r.get("连板数", 1) or 1)
            item = {
                "code": str(r.get("代码", "")),
                "name": str(r.get("名称", "")),
                "industry": str(r.get("所属行业", "")),
                "boards": boards,
                "amount": float(r.get("成交额", 0) or 0),
                "first_time": str(r.get("首次封板时间", "")),
                "broken_times": int(r.get("炸板次数", 0) or 0),
            }
            zt_rows.append(item)
            ladders.setdefault(str(boards), []).append(item["name"])

    dt_industry = {}
    if dt_pool is not None and not dt_pool.empty:
        for _, r in dt_pool.iterrows():
            ind = str(r.get("所属行业", "未知"))
            dt_industry[ind] = dt_industry.get(ind, 0) + 1

    zb_industry = {}
    if zb is not None and not zb.empty:
        for _, r in zb.iterrows():
            ind = str(r.get("所属行业", "未知"))
            zb_industry[ind] = zb_industry.get(ind, 0) + 1

    big_loss = []
    break_high = []
    first_yin = []
    today_zt_codes = set(x["code"] for x in zt_rows)

    if prev is not None and not prev.empty:
        for _, r in prev.iterrows():
            code = str(r.get("代码", ""))
            name = str(r.get("名称", ""))
            pct = float(r.get("涨跌幅", 0) or 0)
            y_boards = int(r.get("昨日连板数", 0) or 0)
            ind = str(r.get("所属行业", ""))

            if pct <= -5:
                big_loss.append({"code": code, "name": name, "pct": pct, "industry": ind})

            if y_boards >= 2 and code not in today_zt_codes:
                break_high.append({
                    "code": code, "name": name, "pct_today": pct,
                    "yesterday_boards": y_boards, "industry": ind
                })
                if -9 <= pct <= -5:
                    first_yin.append({
                        "code": code, "name": name, "pct_today": pct,
                        "yesterday_boards": y_boards, "industry": ind
                    })

    # 5日线检查（已改为新版接口 stock_zh_a_hist_em）
    for item in break_high + first_yin:
        try:
            hist = ak.stock_zh_a_hist_em(
                symbol=item["code"],
                period="daily",
                start_date=(dt.date.today() - dt.timedelta(days=20)).strftime("%Y%m%d"),
                end_date=date,
                adjust="qfq"
            )
            if hist is not None and not hist.empty:
                closes = hist["收盘"].astype(float).tolist()
                ma5 = sum(closes[-5:]) / min(5, len(closes))
                item["ma5"] = round(ma5, 2)
                item["above_ma5"] = closes[-1] >= ma5
        except Exception as e:
            print("5日线获取失败:", item["code"], e)

    concept_top = []
    if concepts_df is not None and not concepts_df.empty:
        try:
            c2 = concepts_df.sort_values(by="涨跌幅", ascending=False).head(15)
            for _, r in c2.iterrows():
                concept_top.append({
                    "name": str(r.get("板块名称", "")),
                    "pct": float(r.get("涨跌幅", 0) or 0)
                })
        except Exception as e:
            print("概念排序失败:", e)

    zt_industry_rank = {}
    for x in zt_rows:
        zt_industry_rank[x["industry"]] = zt_industry_rank.get(x["industry"], 0) + 1

    payload = {
        "date": date,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate": zb_rate,
        "ladders": ladders,
        "zt_industry_rank": sorted(zt_industry_rank.items(), key=lambda x: -x[1])[:10],
        "dt_industry": sorted(dt_industry.items(), key=lambda x: -x[1]),
        "zb_industry": sorted(zb_industry.items(), key=lambda x: -x[1]),
        "big_loss": big_loss,
        "break_high": break_high,
        "first_yin": first_yin,
        "concept_top": concept_top,
        "note": "概念主线和模式A/B需要结合所属行业、名称、5日线和板块亏钱效应综合判断。"
    }

    if not DEEPSEEK_API_KEY:
        print("缺少 DEEPSEEK_API_KEY")
        return

    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json"
        },
        json={
            "model": "deepseek-chat",
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": build_prompt()},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}
            ]
        },
        timeout=120
    )
    if resp.status_code != 200:
        print("DeepSeek调用失败:", resp.status_code, resp.text[:500])
        return

    report = resp.json()["choices"][0]["message"]["content"]
    print(report)
    send_feishu(report)


if __name__ == "__main__":
    main()
