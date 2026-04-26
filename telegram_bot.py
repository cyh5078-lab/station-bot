"""
텔레그램 봇 - 역사명 검색 + 즐겨찾기 + 알림 + 통계
====================================================
설치:  pip install -r requirements.txt
실행:  python telegram_bot.py

명령어:
  /start        안내
  /list         전체 역사 목록 (페이지)
  /fav          내 즐겨찾기 목록
  /stats        역사별 조회 통계
  /subscribe    장비 변경 알림 구독
  /unsubscribe  알림 구독 취소
  @봇이름 역사명  인라인 검색
"""

import logging
import os
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

# ── 환경변수 / 설정 ────────────────────────────────────────────────
BOT_TOKEN     = os.getenv("BOT_TOKEN", "8505098286:AAHr021D4GwQ9yOHq28LcxRhwXJSI5V2lI8")
GITHUB_API    = "https://api.github.com/repos/cyh5078-lab/station-data/contents/"
BASE_URL      = "https://cyh5078-lab.github.io/station-data/"
DB_PATH       = os.getenv("DB_PATH", "bot_data.db")
CACHE_TTL     = 3600        # 파일 목록 캐시 (초)
MONITOR_INTERVAL = 1800     # 변경 감지 주기 (초, 30분)
LIST_PAGE     = 20          # /list 페이지당 항목 수
MAX_FAV       = 10          # 즐겨찾기 최대 개수

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── SQLite 초기화 ─────────────────────────────────────────────────

def init_db():
    with sqlite3.connect(DB_PATH) as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS favorites (
                user_id   INTEGER,
                station   TEXT,
                line      TEXT,
                added_at  TEXT,
                PRIMARY KEY (user_id, station, line)
            );
            CREATE TABLE IF NOT EXISTS stats (
                station   TEXT,
                line      TEXT,
                clicks    INTEGER DEFAULT 0,
                PRIMARY KEY (station, line)
            );
            CREATE TABLE IF NOT EXISTS subscribers (
                user_id   INTEGER PRIMARY KEY,
                joined_at TEXT
            );
            CREATE TABLE IF NOT EXISTS file_shas (
                filename  TEXT PRIMARY KEY,
                sha       TEXT
            );
        """)

@contextmanager
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()

# ── GitHub 파일 목록 캐시 ─────────────────────────────────────────

_cache: list = []
_cache_time: float = 0.0


def _parse_filename(raw: str):
    if not raw.endswith("_장비현황.html"):
        return None
    stem  = raw[: -len("_장비현황.html")]
    parts = stem.rsplit("_", 1)
    if len(parts) != 2:
        return None
    station, line = parts
    encoded = urllib.parse.quote(raw, safe="")
    return {
        "name"   : station,
        "line"   : line,
        "display": f"{station} ({line}선)",
        "url"    : BASE_URL + encoded,
        "file"   : raw,
    }


async def fetch_stations(force=False) -> list:
    global _cache, _cache_time
    if not force and _cache and (time.time() - _cache_time < CACHE_TTL):
        return _cache
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(GITHUB_API)
            r.raise_for_status()
            files = r.json()
        result = []
        for f in files:
            if f.get("type") == "file" and f["name"].endswith(".html"):
                p = _parse_filename(f["name"])
                if p:
                    p["sha"] = f.get("sha", "")
                    result.append(p)
        _cache      = sorted(result, key=lambda x: x["name"])
        _cache_time = time.time()
        log.info(f"역사 목록 갱신: {len(_cache)}개")
    except Exception as e:
        log.error(f"GitHub API 오류: {e}")
    return _cache


def search_stations(stations: list, query: str) -> list:
    q = query.strip().replace(" ", "")
    if not q:
        return stations
    return [s for s in stations if q in s["name"].replace(" ", "")]


def station_btn(s: dict) -> list:
    return [InlineKeyboardButton(
        text=f"🗺️ {s['display']}",
        web_app=WebAppInfo(url=s["url"]),
    )]


# ── 통계 기록 ─────────────────────────────────────────────────────

def record_click(station: str, line: str):
    with db() as con:
        con.execute("""
            INSERT INTO stats (station, line, clicks) VALUES (?, ?, 1)
            ON CONFLICT(station, line) DO UPDATE SET clicks = clicks + 1
        """, (station, line))


# ── 메인 키보드 (하단 고정 버튼) ──────────────────────────────────

def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("🔍 역사 검색"), KeyboardButton("📋 전체 목록")],
            [KeyboardButton("⭐ 즐겨찾기"),   KeyboardButton("📊 통계")],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


# ── /start ────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stations = await fetch_stations()
    await update.message.reply_text(
        "🚇 장비현황 검색 봇\n\n"
        f"총 {len(stations)}개 역사 등록\n\n"
        "• 역사명 입력 → 검색\n"
        "• /list → 전체 목록\n"
        "• /fav → 즐겨찾기\n"
        "• /stats → 조회 통계\n"
        "• /subscribe → 변경 알림 구독\n"
        "• @봇이름 역사명 → 인라인 검색",
        reply_markup=main_keyboard(),
    )


# ── /list ─────────────────────────────────────────────────────────

async def _send_list(update_or_query, stations, page):
    total_pages = max(1, (len(stations) + LIST_PAGE - 1) // LIST_PAGE)
    page        = max(1, min(page, total_pages))
    chunk       = stations[(page-1)*LIST_PAGE : page*LIST_PAGE]

    buttons = [station_btn(s) for s in chunk]
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(f"◀ {page-1}p", callback_data=f"list_{page-1}"))
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav.append(InlineKeyboardButton(f"{page+1}p ▶", callback_data=f"list_{page+1}"))
    buttons.append(nav)

    text = f"📋 전체 역사 목록 [{page}/{total_pages}페이지] — 총 {len(stations)}개"
    kb   = InlineKeyboardMarkup(buttons)

    if hasattr(update_or_query, "message"):
        await update_or_query.message.reply_text(text, reply_markup=kb)
    else:
        await update_or_query.edit_message_text(text, reply_markup=kb)


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stations = await fetch_stations()
    page = int(context.args[0]) if context.args and context.args[0].isdigit() else 1
    await _send_list(update, stations, page)


async def cb_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "noop":
        return
    page     = int(q.data.split("_")[1])
    stations = await fetch_stations()
    await _send_list(q, stations, page)


# ── /fav ─────────────────────────────────────────────────────────

async def cmd_fav(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    with db() as con:
        rows = con.execute(
            "SELECT station, line FROM favorites WHERE user_id=? ORDER BY added_at",
            (uid,)
        ).fetchall()

    if not rows:
        await update.message.reply_text(
            "⭐ 즐겨찾기가 비어있습니다.\n\n"
            "역사 검색 후 나타나는 버튼에서 ⭐ 추가하세요."
        )
        return

    buttons = []
    for r in rows:
        s = {"name": r["station"], "line": r["line"],
             "display": f"{r['station']} ({r['line']}선)",
             "url": BASE_URL + urllib.parse.quote(f"{r['station']}_{r['line']}_장비현황.html", safe="")}
        buttons.append([
            InlineKeyboardButton(f"🗺️ {s['display']}", web_app=WebAppInfo(url=s["url"])),
            InlineKeyboardButton("🗑️", callback_data=f"delfav_{r['station']}_{r['line']}"),
        ])

    await update.message.reply_text(
        f"⭐ 내 즐겨찾기 ({len(rows)}/{MAX_FAV}개)",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def cb_addfav(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q   = update.callback_query
    uid = q.from_user.id
    _, station, line = q.data.split("_", 2)

    with db() as con:
        count = con.execute(
            "SELECT COUNT(*) FROM favorites WHERE user_id=?", (uid,)
        ).fetchone()[0]
        if count >= MAX_FAV:
            await q.answer(f"즐겨찾기는 최대 {MAX_FAV}개까지 가능합니다.", show_alert=True)
            return
        con.execute(
            "INSERT OR IGNORE INTO favorites VALUES (?,?,?,?)",
            (uid, station, line, datetime.now().isoformat()),
        )
    await q.answer(f"⭐ {station} 즐겨찾기 추가!")


async def cb_delfav(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q   = update.callback_query
    uid = q.from_user.id
    _, station, line = q.data.split("_", 2)

    with db() as con:
        con.execute(
            "DELETE FROM favorites WHERE user_id=? AND station=? AND line=?",
            (uid, station, line),
        )
    await q.answer(f"🗑️ {station} 즐겨찾기 삭제")
    # 목록 갱신
    await cmd_fav(update, context)


# ── /stats ────────────────────────────────────────────────────────

async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as con:
        rows = con.execute(
            "SELECT station, line, clicks FROM stats ORDER BY clicks DESC LIMIT 15"
        ).fetchall()

    if not rows:
        await update.message.reply_text("📊 아직 조회 기록이 없습니다.")
        return

    total = sum(r["clicks"] for r in rows)
    lines = ["📊 역사별 조회 통계 TOP 15\n"]
    for i, r in enumerate(rows, 1):
        bar = "█" * min(r["clicks"], 20)
        lines.append(f"{i:2}. {r['station']} ({r['line']}선)\n"
                     f"    {bar} {r['clicks']}회")
    lines.append(f"\n총 조회 수: {total}회")
    await update.message.reply_text("\n".join(lines))


# ── /subscribe /unsubscribe ───────────────────────────────────────

async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO subscribers VALUES (?,?)",
            (uid, datetime.now().isoformat()),
        )
    await update.message.reply_text(
        "🔔 장비 변경 알림을 구독했습니다!\n"
        f"GitHub 파일 변경 시 {MONITOR_INTERVAL//60}분 이내에 알려드립니다.\n"
        "취소: /unsubscribe"
    )


async def cmd_unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    with db() as con:
        con.execute("DELETE FROM subscribers WHERE user_id=?", (uid,))
    await update.message.reply_text("🔕 알림 구독을 취소했습니다.")


# ── 변경 감지 모니터링 (JobQueue) ─────────────────────────────────

async def monitor_changes(context: ContextTypes.DEFAULT_TYPE):
    """30분마다 GitHub SHA 비교 → 변경 시 구독자에게 알림"""
    log.info("변경 감지 실행 중...")
    stations = await fetch_stations(force=True)

    changed = []
    with db() as con:
        for s in stations:
            row = con.execute(
                "SELECT sha FROM file_shas WHERE filename=?", (s["file"],)
            ).fetchone()
            old_sha = row["sha"] if row else None
            if old_sha is None:
                # 최초 등록
                con.execute(
                    "INSERT OR REPLACE INTO file_shas VALUES (?,?)",
                    (s["file"], s["sha"]),
                )
            elif old_sha != s["sha"]:
                changed.append(s)
                con.execute(
                    "INSERT OR REPLACE INTO file_shas VALUES (?,?)",
                    (s["file"], s["sha"]),
                )

    if not changed:
        log.info("변경된 파일 없음")
        return

    # 구독자 조회
    with db() as con:
        subs = con.execute("SELECT user_id FROM subscribers").fetchall()

    log.info(f"변경 감지: {len(changed)}개 → {len(subs)}명 알림 전송")

    for s in changed:
        kb = InlineKeyboardMarkup([station_btn(s)])
        text = (
            f"🔔 장비현황 업데이트 감지!\n\n"
            f"역사: {s['display']}\n"
            f"시각: {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        )
        for sub in subs:
            try:
                await context.bot.send_message(
                    chat_id=sub["user_id"],
                    text=text,
                    reply_markup=kb,
                )
            except Exception as e:
                log.warning(f"알림 전송 실패 uid={sub['user_id']}: {e}")


# ── 텍스트 검색 + 하단 버튼 처리 ─────────────────────────────────

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text     = update.message.text.strip()
    stations = await fetch_stations()

    # 하단 키보드 버튼 처리
    if text in ("📋 전체 목록", "/list"):
        await _send_list(update, stations, 1)
        return
    if text in ("⭐ 즐겨찾기",):
        await cmd_fav(update, context)
        return
    if text in ("📊 통계",):
        await cmd_stats(update, context)
        return
    if text in ("🔍 역사 검색",):
        await update.message.reply_text("검색할 역사명을 입력하세요.")
        return

    # 역사명 검색
    matches = search_stations(stations, text)

    if not matches:
        await update.message.reply_text(
            f"❌ '{text}' 역사를 찾을 수 없습니다.\n/list 로 전체 목록 확인"
        )
        return

    def make_buttons(s):
        return [
            InlineKeyboardButton(f"🗺️ {s['display']}", web_app=WebAppInfo(url=s["url"])),
            InlineKeyboardButton("⭐", callback_data=f"addfav_{s['name']}_{s['line']}"),
        ]

    if len(matches) == 1:
        s = matches[0]
        record_click(s["name"], s["line"])
        kb = InlineKeyboardMarkup([make_buttons(s)])
        await update.message.reply_text(f"✅ {s['display']}", reply_markup=kb)
    else:
        buttons = [make_buttons(s) for s in matches[:10]]
        kb = InlineKeyboardMarkup(buttons)
        await update.message.reply_text(
            f"🔍 '{text}' 검색 결과: {len(matches)}개",
            reply_markup=kb,
        )


# ── 인라인 모드 ───────────────────────────────────────────────────

async def handle_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query    = update.inline_query.query
    stations = await fetch_stations()
    matches  = search_stations(stations, query)[:20]

    results = []
    for s in matches:
        kb = InlineKeyboardMarkup([station_btn(s)])
        results.append(InlineQueryResultArticle(
            id=s["url"],
            title=s["display"],
            description=f"🗺️ 장비현황 열기",
            input_message_content=InputTextMessageContent(
                message_text=f"🗺️ {s['display']} 장비현황"
            ),
            reply_markup=kb,
        ))

    await update.inline_query.answer(results, cache_time=30)


# ── 메인 ─────────────────────────────────────────────────────────

def main():
    import asyncio
    asyncio.set_event_loop(asyncio.new_event_loop()) # ← 이 줄 추가!
    init_db()
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .build()
    )

    # 명령어
    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("list",        cmd_list))
    app.add_handler(CommandHandler("fav",         cmd_fav))
    app.add_handler(CommandHandler("stats",       cmd_stats))
    app.add_handler(CommandHandler("subscribe",   cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))

    # 콜백
    app.add_handler(CallbackQueryHandler(cb_list,   pattern=r"^list_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_addfav, pattern=r"^addfav_"))
    app.add_handler(CallbackQueryHandler(cb_delfav, pattern=r"^delfav_"))
    app.add_handler(CallbackQueryHandler(lambda u,c: u.callback_query.answer(), pattern="^noop$"))

    # 인라인 + 텍스트
    app.add_handler(InlineQueryHandler(handle_inline))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # 변경 감지 스케줄러
    app.job_queue.run_repeating(
        monitor_changes,
        interval=MONITOR_INTERVAL,
        first=60,   # 시작 1분 후 첫 실행
    )

    log.info("봇 시작!")
    app.run_polling()


if __name__ == "__main__":
    main()
