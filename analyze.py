"""資料清理、統計與視覺化（第 2～4 週）

用法：
  python analyze.py              # 抓即時資料做分析
  python analyze.py history.csv  # 分析下載的歷史 CSV
"""
import sys

import matplotlib.pyplot as plt
import pandas as pd
from matplotlib import font_manager

from aqi_api import fetch_all

# 中文字型：自動找系統內可用的中文字型，避免亂碼
for f in ["Noto Sans CJK TC", "Microsoft JhengHei", "PingFang TC", "Heiti TC", "Arial Unicode MS"]:
    if any(f in x.name for x in font_manager.fontManager.ttflist):
        plt.rcParams["font.family"] = f
        break
plt.rcParams["axes.unicode_minus"] = False


def load():
    if len(sys.argv) > 1:
        df = pd.read_csv(sys.argv[1])
    else:
        df = pd.DataFrame(fetch_all())
    df.columns = [c.lower() for c in df.columns]
    df = df[["sitename", "county", "aqi", "pm2.5", "publishtime"]].copy()
    # 清理：異常字串（如 "ND"、"-"、空白）轉成 NaN，再刪除
    df["aqi"] = pd.to_numeric(df["aqi"], errors="coerce")
    df["pm2.5"] = pd.to_numeric(df["pm2.5"], errors="coerce")
    df["county"] = df["county"].str.replace("台", "臺")
    print(f"原始筆數：{len(df)}，缺漏值：\n{df.isna().sum()}\n")
    return df.dropna(subset=["aqi", "pm2.5"])


def main():
    df = load()
    stats = (
        df.groupby("county")
        .agg(平均PM25=("pm2.5", "mean"), 最高PM25=("pm2.5", "max"),
             平均AQI=("aqi", "mean"), 最高AQI=("aqi", "max"))
        .round(1)
        .sort_values("平均PM25", ascending=False)
    )
    print(stats)
    stats.to_csv("county_stats.csv", encoding="utf-8-sig")

    # 圖一：各縣市平均 PM2.5 長條圖
    ax = stats["平均PM25"].plot(kind="bar", figsize=(12, 6), color="steelblue")
    ax.set_title("各縣市平均 PM2.5")
    ax.set_xlabel("縣市")
    ax.set_ylabel("PM2.5 (μg/m³)")
    for i, v in enumerate(stats["平均PM25"]):
        ax.text(i, v + 0.3, v, ha="center", fontsize=8)
    plt.tight_layout()
    plt.savefig("chart_county_pm25.png", dpi=150)
    plt.close()

    # 圖二：測站 PM2.5 排行前 15 名
    top = df.nlargest(15, "pm2.5").set_index("sitename")["pm2.5"]
    ax = top.sort_values().plot(kind="barh", figsize=(8, 6), color="tomato")
    ax.set_title("PM2.5 最高的 15 個測站")
    ax.set_xlabel("PM2.5 (μg/m³)")
    plt.tight_layout()
    plt.savefig("chart_top_sites.png", dpi=150)
    print("\n已輸出 county_stats.csv、chart_county_pm25.png、chart_top_sites.png")


if __name__ == "__main__":
    main()
