# Interface notes:
# - The builders below (main_menu_inline, quick_reply_keyboard, ...) are the
#   LEGACY interface. They are kept intact for now and will be removed in a
#   separate follow-up only after the new interface is confirmed.
# - The new interface lives in the "NEW INTERFACE (v2)" section at the end of
#   this file. bot.py wires the v2 builders in; the legacy builders stay
#   defined but are no longer the active path.
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from aqi_api import POLLUTANTS, REGIONS
from scheduler import DAY_NAMES, get_user_alerts, get_user_schedules
from storage import get_favorites, get_home_county, get_last_county


def main_menu_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部", callback_data="region:north"),
            InlineKeyboardButton("中部", callback_data="region:central"),
        ],
        [
            InlineKeyboardButton("南部", callback_data="region:south"),
            InlineKeyboardButton("東部與離島", callback_data="region:east_island"),
        ],
        [
            InlineKeyboardButton("全臺總覽", callback_data="overview"),
            InlineKeyboardButton("紅黑榜", callback_data="rank"),
        ],
        [
            InlineKeyboardButton("我的關注", callback_data="favs"),
            InlineKeyboardButton("雙城對比", callback_data="pk_pick1"),
        ],
        [
            InlineKeyboardButton("依污染物查詢", callback_data="pol_menu"),
            InlineKeyboardButton("空品小百科", callback_data="guide:aqi"),
        ],
        [
            InlineKeyboardButton("每週定時通知", callback_data="ntf:list"),
            InlineKeyboardButton("空品惡化預警", callback_data="alt:list"),
        ],
        [
            InlineKeyboardButton("問答對話", callback_data="ai:open"),
        ],
    ])

def ai_chat_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("清除對話紀錄", callback_data="ai:clear"),
            InlineKeyboardButton("結束對話", callback_data="ai:exit"),
        ],
    ])

def notify_list_inline(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_schedules(user_id)
    rows = []
    for s in items:
        sid = s["id"]
        tog_txt = f"暫停 {s['county']} {s['time']}" if s.get("enabled", True) else f"啟用 {s['county']} {s['time']}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"ntf:tog:{sid}"),
            InlineKeyboardButton("刪除", callback_data=f"ntf:del:{sid}"),
        ])
    rows.append([
        InlineKeyboardButton("新增定時通知", callback_data="ntf:new"),
        InlineKeyboardButton("空品惡化預警", callback_data="alt:list"),
    ])
    rows.append([InlineKeyboardButton("主選單", callback_data="menu")])
    return InlineKeyboardMarkup(rows)

def notify_region_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部地區", callback_data="ntf:r:north"),
            InlineKeyboardButton("中部地區", callback_data="ntf:r:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data="ntf:r:south"),
            InlineKeyboardButton("東部與離島", callback_data="ntf:r:east_island"),
        ],
        [InlineKeyboardButton("返回排程清單", callback_data="ntf:list")],
    ])

def notify_counties_inline(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"ntf:c:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data="ntf:new")])
    return InlineKeyboardMarkup(rows)

def notify_days_inline(selected_days: set[int]) -> InlineKeyboardMarkup:
    row1 = [
        InlineKeyboardButton(f"✓ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4)
    ]
    row2 = [
        InlineKeyboardButton(f"✓ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4, 7)
    ]
    return InlineKeyboardMarkup([
        row1,
        row2,
        [
            InlineKeyboardButton("平日 (一~五)", callback_data="ntf:preset:wd"),
            InlineKeyboardButton("每天", callback_data="ntf:preset:all"),
            InlineKeyboardButton("週末 (六日)", callback_data="ntf:preset:we"),
        ],
        [
            InlineKeyboardButton("重選縣市", callback_data="ntf:new"),
            InlineKeyboardButton("下一步：選擇時間", callback_data="ntf:next_time"),
        ],
    ])

def notify_time_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("07:00", callback_data="ntf:t:07:00"),
            InlineKeyboardButton("07:30", callback_data="ntf:t:07:30"),
            InlineKeyboardButton("08:00", callback_data="ntf:t:08:00"),
        ],
        [
            InlineKeyboardButton("12:00", callback_data="ntf:t:12:00"),
            InlineKeyboardButton("17:30", callback_data="ntf:t:17:30"),
            InlineKeyboardButton("21:00", callback_data="ntf:t:21:00"),
        ],
        [InlineKeyboardButton("自行輸入時間（例：07:15）", callback_data="ntf:custom_time")],
        [InlineKeyboardButton("返回排程清單", callback_data="ntf:list")],
    ])

def alert_list_inline(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_alerts(user_id)
    rows = []
    for a in items:
        aid = a["id"]
        label = f"{a['target']} >={int(a['threshold'])}"
        tog_txt = f"暫停 {label}" if a.get("enabled", True) else f"啟用 {label}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"alt:tog:{aid}"),
            InlineKeyboardButton("刪除", callback_data=f"alt:del:{aid}"),
        ])
    rows.append([
        InlineKeyboardButton("新增縣市預警", callback_data="alt:new_c"),
        InlineKeyboardButton("新增測站預警", callback_data="alt:new_s"),
    ])
    rows.append([
        InlineKeyboardButton("每週定時通知", callback_data="ntf:list"),
        InlineKeyboardButton("主選單", callback_data="menu"),
    ])
    return InlineKeyboardMarkup(rows)

def alert_region_inline(mode: str = "county") -> InlineKeyboardMarkup:
    prefix = "alt:sr" if mode == "station" else "alt:r"
    rows = [
        [
            InlineKeyboardButton("北部地區", callback_data=f"{prefix}:north"),
            InlineKeyboardButton("中部地區", callback_data=f"{prefix}:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"{prefix}:south"),
            InlineKeyboardButton("東部與離島", callback_data=f"{prefix}:east_island"),
        ],
    ]
    if mode == "station":
        rows.append([InlineKeyboardButton("直接輸入測站名稱（例：西屯、板橋）", callback_data="alt:type_s")])
    rows.append([InlineKeyboardButton("返回預警清單", callback_data="alt:list")])
    return InlineKeyboardMarkup(rows)

def alert_counties_inline(rkey: str, mode: str = "county") -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    prefix = "alt:sc" if mode == "station" else "alt:c"
    back_cb = "alt:new_s" if mode == "station" else "alt:new_c"
    rows = [
        [InlineKeyboardButton(c, callback_data=f"{prefix}:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)

def alert_stations_inline(county: str, sites: list[dict]) -> InlineKeyboardMarkup:
    names = sorted({str(s["sitename"]) for s in sites if s.get("sitename")})
    rows = [
        [InlineKeyboardButton(name, callback_data=f"alt:s:{name}") for name in names[i:i + 3]]
        for i in range(0, len(names), 3)
    ]
    rows.append([InlineKeyboardButton("直接輸入測站名稱", callback_data="alt:type_s")])
    rows.append([InlineKeyboardButton("返回區域選單", callback_data="alt:new_s")])
    return InlineKeyboardMarkup(rows)

def alert_threshold_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("51 普通", callback_data="alt:th:51"),
            InlineKeyboardButton("101 橘警", callback_data="alt:th:101"),
        ],
        [
            InlineKeyboardButton("151 紅害", callback_data="alt:th:151"),
            InlineKeyboardButton("201 紫爆", callback_data="alt:th:201"),
        ],
        [InlineKeyboardButton("自行輸入數值（1~500）", callback_data="alt:custom_th")],
        [InlineKeyboardButton("返回預警清單", callback_data="alt:list")],
    ])

def guide_tabs_inline(active: str = "aqi") -> InlineKeyboardMarkup:
    tabs = [
        ("aqi", "AQI 6 級標準"),
        ("pollutants", "6 大污染物"),
        ("tips", "防護與口罩"),
    ]
    tab_row = [
        InlineKeyboardButton(f"✓ {label}" if key == active else label, callback_data=f"guide:{key}")
        for key, label in tabs
    ]
    return InlineKeyboardMarkup([
        tab_row,
        [
            InlineKeyboardButton("查詢污染物", callback_data="pol_menu"),
            InlineKeyboardButton("主選單", callback_data="menu"),
        ],
    ])

def pollutant_menu_inline(
    county: str | None = None,
    station_name: str | None = None,
    active_key: str | None = None,
) -> InlineKeyboardMarkup:
    keys = ["pm25", "pm10", "o3", "no2", "so2", "co"]
    rows = []
    for i in range(0, len(keys), 2):
        row = []
        for k in keys[i:i + 2]:
            label = f"✓ {POLLUTANTS[k]['name']}" if k == active_key else POLLUTANTS[k]["name"]
            if station_name:
                cb = f"pol_s:{k}|{station_name}"
            elif county:
                cb = f"pol_c:{k}|{county}"
            elif active_key is not None:
                cb = f"pol_all:{k}"
            else:
                cb = f"pol_loc:{k}"
            row.append(InlineKeyboardButton(label, callback_data=cb))
        rows.append(row)

    if station_name and county:
        rows.append([
            InlineKeyboardButton("換其他測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"{county} 全部測站", callback_data=f"pol_c:{active_key or 'pm25'}|{county}"),
        ])
    elif county:
        rows.append([
            InlineKeyboardButton("選擇單一測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"返回 {county} 儀表板", callback_data=f"county:{county}"),
        ])
    elif active_key is not None:
        rows.append([
            InlineKeyboardButton("改選縣市／測站", callback_data=f"pol_loc:{active_key}"),
            InlineKeyboardButton("主選單", callback_data="menu"),
        ])
    else:
        rows.append([InlineKeyboardButton("主選單", callback_data="menu")])
    return InlineKeyboardMarkup(rows)

def pollutant_region_inline(pol_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("傳送定位找最近測站", callback_data=f"pol_gps:{pol_key}")],
        [
            InlineKeyboardButton("北部地區", callback_data=f"pol_r:{pol_key}|north"),
            InlineKeyboardButton("中部地區", callback_data=f"pol_r:{pol_key}|central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"pol_r:{pol_key}|south"),
            InlineKeyboardButton("東部與離島", callback_data=f"pol_r:{pol_key}|east_island"),
        ],
        [InlineKeyboardButton("查看全臺 Top 10 排行", callback_data=f"pol_all:{pol_key}")],
        [InlineKeyboardButton("重選污染物", callback_data="pol_menu")],
    ])

def pollutant_counties_inline(pol_key: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pol_cmenu:{pol_key}|{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=f"pol_loc:{pol_key}")])
    return InlineKeyboardMarkup(rows)

def pollutant_stations_inline(pol_key: str, county: str, station_names: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"查看 {county} 全部測站（{len(station_names)} 站）", callback_data=f"pol_c:{pol_key}|{county}")]
    ]
    for i in range(0, len(station_names), 3):
        rows.append([
            InlineKeyboardButton(s, callback_data=f"pol_s:{pol_key}|{s}")
            for s in station_names[i:i + 3]
        ])
    rows.append([InlineKeyboardButton("重選縣市", callback_data=f"pol_loc:{pol_key}")])
    return InlineKeyboardMarkup(rows)

def pk_step1_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("北部地區", callback_data="pk_r1:north"),
            InlineKeyboardButton("中部地區", callback_data="pk_r1:central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data="pk_r1:south"),
            InlineKeyboardButton("東部與離島", callback_data="pk_r1:east_island"),
        ],
        [
            InlineKeyboardButton("臺北 vs 高雄", callback_data="pk:臺北市|高雄市"),
            InlineKeyboardButton("臺北 vs 臺中", callback_data="pk:臺北市|臺中市"),
        ],
        [InlineKeyboardButton("返回主選單", callback_data="menu")],
    ])

def pk_region1_inline(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk_pick2:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append([InlineKeyboardButton("重新選擇區域", callback_data="pk_pick1")])
    return InlineKeyboardMarkup(rows)

def pk_step2_inline(city1: str) -> InlineKeyboardMarkup:
    hot_opponents = [c for c in ["臺北市", "臺中市", "高雄市", "臺南市", "新北市", "花蓮縣"] if c != city1][:3]
    rows = [
        [InlineKeyboardButton(f"對比 {opp}", callback_data=f"pk:{city1}|{opp}") for opp in hot_opponents],
        [
            InlineKeyboardButton("北部地區", callback_data=f"pk_r2:{city1}|north"),
            InlineKeyboardButton("中部地區", callback_data=f"pk_r2:{city1}|central"),
        ],
        [
            InlineKeyboardButton("南部地區", callback_data=f"pk_r2:{city1}|south"),
            InlineKeyboardButton("東部與離島", callback_data=f"pk_r2:{city1}|east_island"),
        ],
        [InlineKeyboardButton("重選第 1 個縣市", callback_data="pk_pick1")],
    ]
    return InlineKeyboardMarkup(rows)

def pk_region2_inline(city1: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    candidates = [c for c in counties if c != city1]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk:{city1}|{c}") for c in candidates[i:i + 3]]
        for i in range(0, len(candidates), 3)
    ]
    rows.append([InlineKeyboardButton("返回區域選單", callback_data=f"pk_pick2:{city1}")])
    return InlineKeyboardMarkup(rows)

def quick_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("傳送定位找最近測站", request_location=True), "污染物查詢"],
            ["臺中市", "臺北市", "我的關注", "紅黑榜"],
        ],
        resize_keyboard=True,
    )

def county_action_buttons(county_name: str, user_id: int) -> InlineKeyboardMarkup:
    is_fav = county_name in get_favorites(user_id)
    fav_label = "取消關注" if is_fav else "加入關注"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("生活情境指數", callback_data=f"scene:{county_name}"),
            InlineKeyboardButton("細部污染物與風場", callback_data=f"detail:{county_name}"),
        ],
        [
            InlineKeyboardButton(fav_label, callback_data=f"fav:{county_name}"),
            InlineKeyboardButton("雙城對比", callback_data=f"pk_pick2:{county_name}"),
        ],
        [
            InlineKeyboardButton("設定此縣市預警", callback_data=f"alt:c:{county_name}"),
            InlineKeyboardButton("立即更新", callback_data=f"refresh:{county_name}"),
        ],
        [
            InlineKeyboardButton("主選單", callback_data="menu"),
        ],
    ])

def admin_panel_inline(maintenance_enabled: bool = False) -> InlineKeyboardMarkup:
    maint_label = "關閉維護模式" if maintenance_enabled else "開啟維護模式"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("使用統計", callback_data="admin:stats"),
            InlineKeyboardButton("近 7 日趨勢", callback_data="admin:trend"),
        ],
        [
            InlineKeyboardButton("系統健康狀態", callback_data="admin:health"),
            InlineKeyboardButton("API 延遲測速", callback_data="admin:ping_api"),
        ],
        [
            InlineKeyboardButton("刷新 API 快取", callback_data="admin:refresh_cache"),
            InlineKeyboardButton("匯出統計 CSV", callback_data="admin:export_stats"),
        ],
        [
            InlineKeyboardButton("測試告警通道", callback_data="admin:test_alert"),
            InlineKeyboardButton("寄送日誌匯總", callback_data="admin:send_logs"),
        ],
        [
            InlineKeyboardButton(maint_label, callback_data="admin:maint_toggle"),
            InlineKeyboardButton("重置統計", callback_data="admin:reset_confirm"),
        ],
        [
            InlineKeyboardButton("全系統自癒檢測", callback_data="admin:heal"),
            InlineKeyboardButton("重啟機器人", callback_data="admin:restart_confirm"),
        ],
    ])


# ---------------------------------------------------------------------------
# NEW INTERFACE (v2) — active path, wired in from bot.py.
# Every v2 screen ends with a consistent back / home row:
#   [‹ 返回 ...] [🏠 主選單]   (callback "menu" always returns to the main menu)
# Personal quick chips (home county / favorites / last county) come first.
# Legacy builders above are kept intact; delete them only after confirmation.
# ---------------------------------------------------------------------------

BACK_LABEL = "‹ 返回"
HOME_LABEL = "🏠 主選單"


def home_row() -> list:
    return [InlineKeyboardButton(HOME_LABEL, callback_data="menu")]


def back_home_row(back_cb: str, back_label: str = BACK_LABEL) -> list:
    return [
        InlineKeyboardButton(back_label, callback_data=back_cb),
        InlineKeyboardButton(HOME_LABEL, callback_data="menu"),
    ]


def _region_rows(prefix: str, sep: str = ":") -> list:
    return [
        [
            InlineKeyboardButton("📍 北部地區", callback_data=f"{prefix}{sep}north"),
            InlineKeyboardButton("📍 中部地區", callback_data=f"{prefix}{sep}central"),
        ],
        [
            InlineKeyboardButton("📍 南部地區", callback_data=f"{prefix}{sep}south"),
            InlineKeyboardButton("📍 東部與離島", callback_data=f"{prefix}{sep}east_island"),
        ],
    ]


def _load_personal(user_id, favorites, home_county, last_county):
    if user_id is None:
        return list(favorites or []), home_county, last_county
    try:
        favs = list(favorites) if favorites is not None else get_favorites(user_id)
    except Exception:
        favs = list(favorites or [])
    if home_county is None:
        try:
            home_county = get_home_county(user_id)
        except Exception:
            home_county = None
    if last_county is None:
        try:
            last_county = get_last_county(user_id)
        except Exception:
            last_county = None
    return favs, home_county, last_county


def _personal_chip_rows(favorites, home_county, last_county) -> list:
    chips = []
    if home_county:
        chips.append((f"🏠 {home_county}", f"county:{home_county}"))
    for c in (favorites or [])[:3]:
        if c != home_county:
            chips.append((f"★ {c}", f"county:{c}"))
    if last_county and last_county != home_county and last_county not in (favorites or []):
        chips.append((f"🕐 {last_county}", f"county:{last_county}"))
    rows = [
        [InlineKeyboardButton(label, callback_data=cb) for label, cb in chips[i:i + 2]]
        for i in range(0, len(chips), 2)
    ]
    return rows


def main_menu_inline_v2(user_id: int | None = None, favorites=None, home_county=None, last_county=None) -> InlineKeyboardMarkup:
    favs, home, last = _load_personal(user_id, favorites, home_county, last_county)
    rows = []
    # Section 1 — personal: home county, favorites, most recent county first.
    rows.extend(_personal_chip_rows(favs, home, last))
    # Section 2 — quick checks.
    rows.append([
        InlineKeyboardButton("📊 全臺總覽", callback_data="overview"),
        InlineKeyboardButton("🏆 紅黑榜", callback_data="rank"),
    ])
    rows.append([
        InlineKeyboardButton("★ 我的關注", callback_data="favs"),
        InlineKeyboardButton("⚖️ 雙城對比", callback_data="pk_pick1"),
    ])
    # Section 3 — browse by region.
    rows.append([
        InlineKeyboardButton("📍 北部", callback_data="region:north"),
        InlineKeyboardButton("📍 中部", callback_data="region:central"),
    ])
    rows.append([
        InlineKeyboardButton("📍 南部", callback_data="region:south"),
        InlineKeyboardButton("📍 東部與離島", callback_data="region:east_island"),
    ])
    # Section 4 — pollutant + guide.
    rows.append([
        InlineKeyboardButton("🧪 依污染物查詢", callback_data="pol_menu"),
        InlineKeyboardButton("📖 空品小百科", callback_data="guide:aqi"),
    ])
    # Section 5 — notifications + alerts.
    rows.append([
        InlineKeyboardButton("🔔 每週定時通知", callback_data="ntf:list"),
        InlineKeyboardButton("⚠️ 空品惡化預警", callback_data="alt:list"),
    ])
    # Section 6 — chat.
    rows.append([InlineKeyboardButton("💬 問答對話", callback_data="ai:open")])
    return InlineKeyboardMarkup(rows)


def ai_chat_inline_v2() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🧹 清除對話紀錄", callback_data="ai:clear"),
            InlineKeyboardButton("👋 結束對話", callback_data="ai:exit"),
        ],
        home_row(),
    ])


def home_region_inline() -> InlineKeyboardMarkup:
    rows = _region_rows("home:r")
    rows.append([InlineKeyboardButton("⏭️ 先跳過，直接使用", callback_data="home:skip")])
    rows.append(home_row())
    return InlineKeyboardMarkup(rows)


def home_counties_inline(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"home:c:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append(back_home_row("home:new", "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def notify_list_inline_v2(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_schedules(user_id)
    rows = []
    for s in items:
        sid = s["id"]
        tog_txt = f"⏸️ 暫停 {s['county']} {s['time']}" if s.get("enabled", True) else f"▶️ 啟用 {s['county']} {s['time']}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"ntf:tog:{sid}"),
            InlineKeyboardButton("🗑️ 刪除", callback_data=f"ntf:del:{sid}"),
        ])
    rows.append([
        InlineKeyboardButton("➕ 新增定時通知", callback_data="ntf:new"),
        InlineKeyboardButton("⚠️ 空品惡化預警", callback_data="alt:list"),
    ])
    rows.append(home_row())
    return InlineKeyboardMarkup(rows)


def notify_region_inline_v2() -> InlineKeyboardMarkup:
    rows = _region_rows("ntf:r")
    rows.append(back_home_row("ntf:list", "‹ 返回排程清單"))
    return InlineKeyboardMarkup(rows)


def notify_counties_inline_v2(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"ntf:c:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append(back_home_row("ntf:new", "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def notify_days_inline_v2(selected_days: set[int]) -> InlineKeyboardMarkup:
    row1 = [
        InlineKeyboardButton(f"✅ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4)
    ]
    row2 = [
        InlineKeyboardButton(f"✅ 週{DAY_NAMES[d]}" if d in selected_days else f"週{DAY_NAMES[d]}", callback_data=f"ntf:d:{d}")
        for d in range(4, 7)
    ]
    return InlineKeyboardMarkup([
        row1,
        row2,
        [
            InlineKeyboardButton("平日 (一~五)", callback_data="ntf:preset:wd"),
            InlineKeyboardButton("每天", callback_data="ntf:preset:all"),
            InlineKeyboardButton("週末 (六日)", callback_data="ntf:preset:we"),
        ],
        [
            InlineKeyboardButton("‹ 重選縣市", callback_data="ntf:new"),
            InlineKeyboardButton("下一步：選擇時間 ›", callback_data="ntf:next_time"),
        ],
        home_row(),
    ])


def notify_time_inline_v2() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("07:00", callback_data="ntf:t:07:00"),
            InlineKeyboardButton("07:30", callback_data="ntf:t:07:30"),
            InlineKeyboardButton("08:00", callback_data="ntf:t:08:00"),
        ],
        [
            InlineKeyboardButton("12:00", callback_data="ntf:t:12:00"),
            InlineKeyboardButton("17:30", callback_data="ntf:t:17:30"),
            InlineKeyboardButton("21:00", callback_data="ntf:t:21:00"),
        ],
        [InlineKeyboardButton("⌨️ 自行輸入時間（例：07:15）", callback_data="ntf:custom_time")],
        back_home_row("ntf:list", "‹ 返回排程清單"),
    ])


def alert_list_inline_v2(user_id: int) -> InlineKeyboardMarkup:
    items = get_user_alerts(user_id)
    rows = []
    for a in items:
        aid = a["id"]
        label = f"{a['target']} >={int(a['threshold'])}"
        tog_txt = f"⏸️ 暫停 {label}" if a.get("enabled", True) else f"▶️ 啟用 {label}"
        rows.append([
            InlineKeyboardButton(tog_txt, callback_data=f"alt:tog:{aid}"),
            InlineKeyboardButton("🗑️ 刪除", callback_data=f"alt:del:{aid}"),
        ])
    rows.append([
        InlineKeyboardButton("➕ 新增縣市預警", callback_data="alt:new_c"),
        InlineKeyboardButton("➕ 新增測站預警", callback_data="alt:new_s"),
    ])
    rows.append([
        InlineKeyboardButton("🔔 每週定時通知", callback_data="ntf:list"),
        InlineKeyboardButton(HOME_LABEL, callback_data="menu"),
    ])
    return InlineKeyboardMarkup(rows)


def alert_region_inline_v2(mode: str = "county") -> InlineKeyboardMarkup:
    prefix = "alt:sr" if mode == "station" else "alt:r"
    rows = _region_rows(prefix)
    if mode == "station":
        rows.append([InlineKeyboardButton("⌨️ 直接輸入測站名稱（例：西屯、板橋）", callback_data="alt:type_s")])
    rows.append(back_home_row("alt:list", "‹ 返回預警清單"))
    return InlineKeyboardMarkup(rows)


def alert_counties_inline_v2(rkey: str, mode: str = "county") -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    prefix = "alt:sc" if mode == "station" else "alt:c"
    back_cb = "alt:new_s" if mode == "station" else "alt:new_c"
    rows = [
        [InlineKeyboardButton(c, callback_data=f"{prefix}:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append(back_home_row(back_cb, "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def alert_stations_inline_v2(county: str, sites: list[dict]) -> InlineKeyboardMarkup:
    names = sorted({str(s["sitename"]) for s in sites if s.get("sitename")})
    rows = [
        [InlineKeyboardButton(name, callback_data=f"alt:s:{name}") for name in names[i:i + 3]]
        for i in range(0, len(names), 3)
    ]
    rows.append([InlineKeyboardButton("⌨️ 直接輸入測站名稱", callback_data="alt:type_s")])
    rows.append(back_home_row("alt:new_s", "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def alert_threshold_inline_v2() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟢 51 普通", callback_data="alt:th:51"),
            InlineKeyboardButton("🟠 101 橘警", callback_data="alt:th:101"),
        ],
        [
            InlineKeyboardButton("🔴 151 紅害", callback_data="alt:th:151"),
            InlineKeyboardButton("🟣 201 紫爆", callback_data="alt:th:201"),
        ],
        [InlineKeyboardButton("⌨️ 自行輸入數值（1~500）", callback_data="alt:custom_th")],
        back_home_row("alt:list", "‹ 返回預警清單"),
    ])


def guide_tabs_inline_v2(active: str = "aqi") -> InlineKeyboardMarkup:
    tabs = [
        ("aqi", "AQI 6 級標準"),
        ("pollutants", "6 大污染物"),
        ("tips", "防護與口罩"),
    ]
    tab_row = [
        InlineKeyboardButton(f"✅ {label}" if key == active else label, callback_data=f"guide:{key}")
        for key, label in tabs
    ]
    return InlineKeyboardMarkup([
        tab_row,
        [
            InlineKeyboardButton("🧪 查詢污染物", callback_data="pol_menu"),
            InlineKeyboardButton(HOME_LABEL, callback_data="menu"),
        ],
    ])


def pollutant_menu_inline_v2(
    county: str | None = None,
    station_name: str | None = None,
    active_key: str | None = None,
) -> InlineKeyboardMarkup:
    keys = ["pm25", "pm10", "o3", "no2", "so2", "co"]
    rows = []
    for i in range(0, len(keys), 2):
        row = []
        for k in keys[i:i + 2]:
            label = f"✅ {POLLUTANTS[k]['name']}" if k == active_key else POLLUTANTS[k]["name"]
            if station_name:
                cb = f"pol_s:{k}|{station_name}"
            elif county:
                cb = f"pol_c:{k}|{county}"
            elif active_key is not None:
                cb = f"pol_all:{k}"
            else:
                cb = f"pol_loc:{k}"
            row.append(InlineKeyboardButton(label, callback_data=cb))
        rows.append(row)

    if station_name and county:
        rows.append([
            InlineKeyboardButton("‹ 換其他測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"{county} 全部測站", callback_data=f"pol_c:{active_key or 'pm25'}|{county}"),
        ])
    elif county:
        rows.append([
            InlineKeyboardButton("‹ 選擇單一測站", callback_data=f"pol_cmenu:{active_key or 'pm25'}|{county}"),
            InlineKeyboardButton(f"‹ 返回 {county} 儀表板", callback_data=f"county:{county}"),
        ])
    elif active_key is not None:
        rows.append([
            InlineKeyboardButton("‹ 改選縣市／測站", callback_data=f"pol_loc:{active_key}"),
            InlineKeyboardButton(HOME_LABEL, callback_data="menu"),
        ])
    else:
        rows.append(home_row())
    if station_name or county:
        rows.append(home_row())
    return InlineKeyboardMarkup(rows)


def pollutant_region_inline_v2(pol_key: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("📍 傳送定位找最近測站", callback_data=f"pol_gps:{pol_key}")],
        *_region_rows(f"pol_r:{pol_key}", sep="|"),
        [InlineKeyboardButton("🏆 查看全臺 Top 10 排行", callback_data=f"pol_all:{pol_key}")],
        back_home_row("pol_menu", "‹ 重選污染物"),
    ]
    return InlineKeyboardMarkup(rows)


def pollutant_counties_inline_v2(pol_key: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pol_cmenu:{pol_key}|{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append(back_home_row(f"pol_loc:{pol_key}", "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def pollutant_stations_inline_v2(pol_key: str, county: str, station_names: list[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"查看 {county} 全部測站（{len(station_names)} 站）", callback_data=f"pol_c:{pol_key}|{county}")]
    ]
    for i in range(0, len(station_names), 3):
        rows.append([
            InlineKeyboardButton(s, callback_data=f"pol_s:{pol_key}|{s}")
            for s in station_names[i:i + 3]
        ])
    rows.append(back_home_row(f"pol_loc:{pol_key}", "‹ 重選縣市"))
    return InlineKeyboardMarkup(rows)


def pk_step1_inline_v2() -> InlineKeyboardMarkup:
    rows = _region_rows("pk_r1")
    rows.append([
        InlineKeyboardButton("⚖️ 臺北 vs 高雄", callback_data="pk:臺北市|高雄市"),
        InlineKeyboardButton("⚖️ 臺北 vs 臺中", callback_data="pk:臺北市|臺中市"),
    ])
    rows.append(home_row())
    return InlineKeyboardMarkup(rows)


def pk_region1_inline_v2(rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk_pick2:{c}") for c in counties[i:i + 3]]
        for i in range(0, len(counties), 3)
    ]
    rows.append(back_home_row("pk_pick1", "‹ 重新選擇區域"))
    return InlineKeyboardMarkup(rows)


def pk_step2_inline_v2(city1: str) -> InlineKeyboardMarkup:
    hot_opponents = [c for c in ["臺北市", "臺中市", "高雄市", "臺南市", "新北市", "花蓮縣"] if c != city1][:3]
    rows = [
        [InlineKeyboardButton(f"⚖️ 對比 {opp}", callback_data=f"pk:{city1}|{opp}") for opp in hot_opponents],
        *_region_rows(f"pk_r2:{city1}", sep="|"),
        back_home_row("pk_pick1", "‹ 重選第 1 個縣市"),
    ]
    return InlineKeyboardMarkup(rows)


def pk_region2_inline_v2(city1: str, rkey: str) -> InlineKeyboardMarkup:
    _, counties = REGIONS[rkey]
    candidates = [c for c in counties if c != city1]
    rows = [
        [InlineKeyboardButton(c, callback_data=f"pk:{city1}|{c}") for c in candidates[i:i + 3]]
        for i in range(0, len(candidates), 3)
    ]
    rows.append(back_home_row(f"pk_pick2:{city1}", "‹ 返回區域選單"))
    return InlineKeyboardMarkup(rows)


def quick_reply_keyboard_v2(user_id: int | None = None, favorites=None, home_county=None, last_county=None) -> ReplyKeyboardMarkup:
    favs, home, last = _load_personal(user_id, favorites, home_county, last_county)
    chips = []
    if home:
        chips.append(home)
    for c in favs:
        if c != home and c not in chips:
            chips.append(c)
    if last and last != home and last not in chips:
        chips.append(last)
    rows = [[KeyboardButton("📍 傳送定位找最近測站", request_location=True), "📊 全臺總覽"]]
    if chips:
        rows.append(chips[:3])
        rows.append(["★ 我的關注", "🏆 紅黑榜", "💬 問答對話"])
    else:
        rows.append(["★ 我的關注", "🏆 紅黑榜"])
        rows.append(["🧪 污染物查詢", "💬 問答對話"])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def county_action_buttons_v2(county_name: str, user_id: int) -> InlineKeyboardMarkup:
    is_fav = county_name in get_favorites(user_id)
    fav_label = "★ 取消關注" if is_fav else "★ 加入關注"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 立即更新", callback_data=f"refresh:{county_name}"),
            InlineKeyboardButton(fav_label, callback_data=f"fav:{county_name}"),
        ],
        [
            InlineKeyboardButton("📊 生活情境指數", callback_data=f"scene:{county_name}"),
            InlineKeyboardButton("🧪 細部污染物與風場", callback_data=f"detail:{county_name}"),
        ],
        [
            InlineKeyboardButton("⚖️ 雙城對比", callback_data=f"pk_pick2:{county_name}"),
            InlineKeyboardButton("🔔 設定此縣市預警", callback_data=f"alt:c:{county_name}"),
        ],
        home_row(),
    ])


def admin_panel_inline_v2(maintenance_enabled: bool = False) -> InlineKeyboardMarkup:
    maint_label = "關閉維護模式" if maintenance_enabled else "開啟維護模式"
    rows = [
        [
            InlineKeyboardButton("📊 使用統計", callback_data="admin:stats"),
            InlineKeyboardButton("📈 近 7 日趨勢", callback_data="admin:trend"),
        ],
        [
            InlineKeyboardButton("💚 系統健康狀態", callback_data="admin:health"),
            InlineKeyboardButton("⏱️ API 延遲測速", callback_data="admin:ping_api"),
        ],
        [
            InlineKeyboardButton("🔄 刷新 API 快取", callback_data="admin:refresh_cache"),
            InlineKeyboardButton("📥 匯出統計 CSV", callback_data="admin:export_stats"),
        ],
        [
            InlineKeyboardButton("🔔 測試告警通道", callback_data="admin:test_alert"),
            InlineKeyboardButton("📧 寄送日誌匯總", callback_data="admin:send_logs"),
        ],
        [
            InlineKeyboardButton(maint_label, callback_data="admin:maint_toggle"),
            InlineKeyboardButton("🗑️ 重置統計", callback_data="admin:reset_confirm"),
        ],
        [
            InlineKeyboardButton("🩺 全系統自癒檢測", callback_data="admin:heal"),
            InlineKeyboardButton("🔁 重啟機器人", callback_data="admin:restart_confirm"),
        ],
        home_row(),
    ]
    return InlineKeyboardMarkup(rows)
