import asyncio
import csv
import os
import sqlite3
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

DB_PATH = Path(os.getenv("DB_PATH", "readings.db"))
PAYMENT_DIR = Path(os.getenv("PAYMENT_DIR", "payment_proofs"))
(
    STATE_PLOT,
    STATE_M1_START,
    STATE_M1_END,
    STATE_M2_START,
    STATE_M2_END,
    STATE_REGISTER_PLOT,
    STATE_REGISTER_OWNER,
    STATE_PAYMENT_FILE,
) = range(8)
PSK_CONTRACT_YES = "Да, прямой договор с ПСК"
PSK_CONTRACT_NO = "Нет, прямого договора нет"
MENU_PAYMENT_PROOF = "Отправить подтверждение оплаты"


def get_tz() -> ZoneInfo:
    return ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Moscow"))


def current_period_key() -> str:
    return datetime.now(get_tz()).strftime("%Y-%m")


def submission_allowed_today() -> bool:
    return datetime.now(get_tz()).day <= 25


def parse_admin_ids() -> set[int]:
    return {
        int(item.strip())
        for item in os.getenv("ADMIN_IDS", "").split(",")
        if item.strip().isdigit()
    }


def parse_tariff(env_key: str) -> float:
    raw = os.getenv(env_key, "").strip().replace(",", ".")
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"Неверное значение {env_key} в .env: {raw!r}")


def get_tariffs() -> tuple[float, float]:
    return parse_tariff("DAY_TARIFF"), parse_tariff("NIGHT_TARIFF")


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAYMENT_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS members (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL,
                plot INTEGER NOT NULL UNIQUE,
                registered_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_key TEXT NOT NULL,
                plot INTEGER NOT NULL,
                meter1_start INTEGER NOT NULL,
                meter1_end INTEGER NOT NULL,
                meter2_start INTEGER NOT NULL,
                meter2_end INTEGER NOT NULL,
                meter1_usage INTEGER NOT NULL,
                meter2_usage INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                submitted_at TEXT NOT NULL,
                UNIQUE(period_key, plot)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                has_psk_contract INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_proofs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_key TEXT NOT NULL,
                plot INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                owner_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_type TEXT NOT NULL,
                submitted_at TEXT NOT NULL
            )
            """
        )


def upsert_member(user_id: int, username: str, full_name: str, plot: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO members (user_id, username, full_name, plot, registered_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                plot=excluded.plot
            """,
            (user_id, username, full_name, plot, datetime.now(get_tz()).isoformat(timespec="seconds")),
        )


def get_member_plot(user_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT plot FROM members WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row[0] if row else None


def get_psk_contract(user_id: int) -> bool | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT has_psk_contract FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row or row[0] is None:
        return None
    return bool(row[0])


def set_psk_contract(user_id: int, has_contract: bool) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO user_settings (user_id, has_psk_contract)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                has_psk_contract=excluded.has_psk_contract
            """,
            (user_id, 1 if has_contract else 0),
        )


def calc_total_payment(m1_usage: int, m2_usage: int) -> tuple[float, float, float]:
    day_tariff, night_tariff = get_tariffs()
    total = m1_usage * day_tariff + m2_usage * night_tariff
    return day_tariff, night_tariff, total


def get_reading_for_user(period_key: str, user_id: int) -> tuple[int, int, int] | None:
    plot = get_member_plot(user_id)
    if plot is None:
        return None

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT plot, meter1_usage, meter2_usage
            FROM readings
            WHERE period_key = ? AND plot = ?
            """,
            (period_key, plot),
        ).fetchone()
    return row


def contract_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[PSK_CONTRACT_YES], [PSK_CONTRACT_NO]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["/submit", "/pay"], ["/settings", MENU_PAYMENT_PROOF]],
        resize_keyboard=True,
    )


def get_member_owner_name(user_id: int) -> str | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT full_name FROM members WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return row[0] if row else None


def save_payment_proof(
    period_key: str,
    plot: int,
    user_id: int,
    username: str,
    owner_name: str,
    file_path: Path,
    file_type: str,
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO payment_proofs (
                period_key, plot, user_id, username, owner_name, file_path, file_type, submitted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                period_key,
                plot,
                user_id,
                username,
                owner_name,
                str(file_path),
                file_type,
                datetime.now(get_tz()).isoformat(timespec="seconds"),
            ),
        )


def save_reading(
    period_key: str,
    plot: int,
    m1_start: int,
    m1_end: int,
    m2_start: int,
    m2_end: int,
    user_id: int,
    username: str,
) -> tuple[int, int]:
    m1_usage = m1_end - m1_start
    m2_usage = m2_end - m2_start

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO readings (
                period_key, plot, meter1_start, meter1_end,
                meter2_start, meter2_end, meter1_usage, meter2_usage,
                user_id, username, submitted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(period_key, plot) DO UPDATE SET
                meter1_start=excluded.meter1_start,
                meter1_end=excluded.meter1_end,
                meter2_start=excluded.meter2_start,
                meter2_end=excluded.meter2_end,
                meter1_usage=excluded.meter1_usage,
                meter2_usage=excluded.meter2_usage,
                user_id=excluded.user_id,
                username=excluded.username,
                submitted_at=excluded.submitted_at
            """,
            (
                period_key,
                plot,
                m1_start,
                m1_end,
                m2_start,
                m2_end,
                m1_usage,
                m2_usage,
                user_id,
                username,
                datetime.now(get_tz()).isoformat(timespec="seconds"),
            ),
        )

    return m1_usage, m2_usage


def get_report_rows(period_key: str) -> list[tuple]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT period_key, plot, meter1_start, meter1_end, meter1_usage,
                   meter2_start, meter2_end, meter2_usage,
                   username, user_id, submitted_at
            FROM readings
            WHERE period_key = ?
            ORDER BY plot
            """,
            (period_key,),
        ).fetchall()
    return rows


def get_missing_members(period_key: str) -> list[tuple[int, int, str]]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT m.user_id, m.plot, m.full_name
            FROM members m
            LEFT JOIN readings r
              ON r.plot = m.plot AND r.period_key = ?
            WHERE r.id IS NULL
            ORDER BY m.plot
            """,
            (period_key,),
        ).fetchall()
    return rows


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(get_tz())
    deadline_text = f"до 25.{today.strftime('%m.%Y')}"
    has_contract = get_psk_contract(update.effective_user.id)
    text = (
        "Бот для ежемесячного приема показаний счетчиков (дневной и ночной тариф).\n"
        f"Показания подаются каждый месяц {deadline_text}.\n\n"
        "1) Зарегистрируйте участок: /register\n"
        "2) Введите показания: /submit\n\n"
        "Команды:\n"
        "/register [участок] - привязка участка и ФИО собственника\n"
        "/submit - пошаговый ввод показаний\n"
        "/payment - отправить подтверждение оплаты (PDF/JPEG)\n"
        "/settings - настройки договора с ПСК\n"
        "/pay [YYYY-MM] - расчет оплаты за месяц\n"
        "/report [YYYY-MM] - отчет за месяц (админ)\n"
        "/remind - разослать напоминания вручную (админ)"
    )
    await update.message.reply_text(text, reply_markup=main_menu_keyboard())
    if has_contract is None:
        await update.message.reply_text(
            "У вас есть прямой договор с ПСК?",
            reply_markup=contract_keyboard(),
        )


async def register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if len(context.args) == 1 and context.args[0].isdigit():
        context.user_data["register_plot"] = int(context.args[0])
        await update.message.reply_text("Введите ФИО собственника:")
        return STATE_REGISTER_OWNER

    await update.message.reply_text("Введите номер участка:")
    return STATE_REGISTER_PLOT


async def register_plot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Номер участка должен быть целым числом. Введите снова:")
        return STATE_REGISTER_PLOT

    context.user_data["register_plot"] = int(text)
    await update.message.reply_text("Введите ФИО собственника:")
    return STATE_REGISTER_OWNER


async def register_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    owner_name = (update.message.text or "").strip()
    if len(owner_name) < 5:
        await update.message.reply_text("Введите корректное ФИО собственника:")
        return STATE_REGISTER_OWNER

    plot = context.user_data["register_plot"]
    user = update.effective_user
    try:
        upsert_member(
            user_id=user.id,
            username=user.username or "",
            full_name=owner_name,
            plot=plot,
        )
    except sqlite3.IntegrityError:
        await update.message.reply_text("Этот участок уже привязан к другому аккаунту.")
        context.user_data.pop("register_plot", None)
        return ConversationHandler.END

    context.user_data.pop("register_plot", None)
    await update.message.reply_text(
        f"Участок {plot} зарегистрирован.\nСобственник: {owner_name}\nТеперь используйте /submit"
    )
    return ConversationHandler.END


async def set_psk_contract_from_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    text = (update.message.text or "").strip()
    has_contract = text == PSK_CONTRACT_YES
    set_psk_contract(user.id, has_contract)
    status = "прямой договор с ПСК есть" if has_contract else "прямого договора с ПСК нет"
    await update.message.reply_text(
        f"Сохранил: {status}.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    has_contract = get_psk_contract(user.id)
    if has_contract is None:
        status_line = "Текущий статус: не выбран."
    elif has_contract:
        status_line = "Текущий статус: есть прямой договор с ПСК."
    else:
        status_line = "Текущий статус: прямого договора с ПСК нет."

    await update.message.reply_text(
        f"{status_line}\nВыберите актуальный вариант:",
        reply_markup=contract_keyboard(),
    )


async def payment_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    plot = get_member_plot(update.effective_user.id)
    if plot is None:
        await update.message.reply_text(
            "Сначала зарегистрируйте участок: /register"
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "Пришлите подтверждение оплаты за текущий месяц.\n"
        "Поддерживаются PDF и JPEG (фото или документ)."
    )
    return STATE_PAYMENT_FILE


async def payment_receive_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    plot = get_member_plot(user.id)
    owner_name = get_member_owner_name(user.id)
    if plot is None or owner_name is None:
        await update.message.reply_text("Сначала зарегистрируйте участок: /register")
        return ConversationHandler.END

    period_key = current_period_key()
    period_dir = PAYMENT_DIR / period_key
    period_dir.mkdir(parents=True, exist_ok=True)
    now_key = datetime.now(get_tz()).strftime("%Y%m%d-%H%M%S")

    file_obj = None
    file_type = ""
    suffix = ""
    if update.message.document:
        doc = update.message.document
        mime = (doc.mime_type or "").lower()
        name = (doc.file_name or "").lower()
        if mime == "application/pdf" or name.endswith(".pdf"):
            file_type = "pdf"
            suffix = ".pdf"
        elif mime == "image/jpeg" or name.endswith(".jpg") or name.endswith(".jpeg"):
            file_type = "jpeg"
            suffix = ".jpg"
        else:
            await update.message.reply_text(
                "Нужен PDF или JPEG. Отправьте файл заново."
            )
            return STATE_PAYMENT_FILE
        file_obj = await context.bot.get_file(doc.file_id)
    elif update.message.photo:
        file_type = "jpeg"
        suffix = ".jpg"
        file_obj = await context.bot.get_file(update.message.photo[-1].file_id)
    else:
        await update.message.reply_text("Пришлите PDF или JPEG (фото/документ).")
        return STATE_PAYMENT_FILE

    file_path = period_dir / f"plot{plot}-u{user.id}-{now_key}{suffix}"
    await file_obj.download_to_drive(custom_path=str(file_path))
    save_payment_proof(
        period_key=period_key,
        plot=plot,
        user_id=user.id,
        username=user.username or "",
        owner_name=owner_name,
        file_path=file_path,
        file_type=file_type,
    )
    await update.message.reply_text(
        f"Подтверждение оплаты сохранено за {period_key}."
    )
    return ConversationHandler.END


async def payment_receive_invalid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Пришлите PDF или JPEG (фото/документ).")
    return STATE_PAYMENT_FILE


async def submit_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not submission_allowed_today():
        await update.message.reply_text(
            "Прием показаний закрыт: показания принимаются только до 25 числа включительно."
        )
        return ConversationHandler.END

    plot = get_member_plot(update.effective_user.id)
    if plot is not None:
        context.user_data["plot"] = plot
        await update.message.reply_text(
            f"Участок: {plot}.\nВведите начальные показания дневного тарифа:"
        )
        return STATE_M1_START

    await update.message.reply_text("Введите номер участка:")
    return STATE_PLOT


async def submit_plot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Номер участка должен быть целым числом. Введите снова:")
        return STATE_PLOT

    context.user_data["plot"] = int(text)
    await update.message.reply_text("Введите начальные показания дневного тарифа:")
    return STATE_M1_START


async def submit_m1_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Введите целое число для дневного тарифа (начальные):")
        return STATE_M1_START

    context.user_data["m1_start"] = int(text)
    await update.message.reply_text("Введите конечные показания дневного тарифа:")
    return STATE_M1_END


async def submit_m1_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Введите целое число для дневного тарифа (конечные):")
        return STATE_M1_END

    m1_end = int(text)
    if m1_end < context.user_data["m1_start"]:
        await update.message.reply_text("Конечные показания дневного тарифа меньше начальных. Введите снова:")
        return STATE_M1_END

    context.user_data["m1_end"] = m1_end
    await update.message.reply_text("Введите начальные показания ночного тарифа:")
    return STATE_M2_START


async def submit_m2_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Введите целое число для ночного тарифа (начальные):")
        return STATE_M2_START

    context.user_data["m2_start"] = int(text)
    await update.message.reply_text("Введите конечные показания ночного тарифа:")
    return STATE_M2_END


async def submit_m2_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = (update.message.text or "").strip()
    if not text.isdigit():
        await update.message.reply_text("Введите целое число для ночного тарифа (конечные):")
        return STATE_M2_END

    m2_end = int(text)
    if m2_end < context.user_data["m2_start"]:
        await update.message.reply_text("Конечные показания ночного тарифа меньше начальных. Введите снова:")
        return STATE_M2_END

    period_key = current_period_key()
    plot = context.user_data["plot"]
    m1_start = context.user_data["m1_start"]
    m1_end = context.user_data["m1_end"]
    m2_start = context.user_data["m2_start"]
    user = update.effective_user

    if get_member_plot(user.id) is None:
        try:
            upsert_member(
                user_id=user.id,
                username=user.username or "",
                full_name=user.full_name,
                plot=plot,
            )
        except sqlite3.IntegrityError:
            await update.message.reply_text(
                "Этот участок уже привязан к другому аккаунту. "
                "Обратитесь к администратору."
            )
            context.user_data.clear()
            return ConversationHandler.END

    m1_usage, m2_usage = save_reading(
        period_key=period_key,
        plot=plot,
        m1_start=m1_start,
        m1_end=m1_end,
        m2_start=m2_start,
        m2_end=m2_end,
        user_id=user.id,
        username=user.username or "",
    )

    await update.message.reply_text(
        "Показания сохранены.\n"
        f"Месяц: {period_key}\n"
        f"Участок: {plot}\n"
        f"Дневной тариф: {m1_start} -> {m1_end} (расход {m1_usage})\n"
        f"Ночной тариф: {m2_start} -> {m2_end} (расход {m2_usage})"
    )
    has_contract = get_psk_contract(user.id)
    if has_contract is False:
        day_tariff, night_tariff, total = calc_total_payment(m1_usage, m2_usage)
        await update.message.reply_text(
            "К оплате (без прямого договора с ПСК):\n"
            f"Тариф день: {day_tariff:.4f} руб/кВтч\n"
            f"Тариф ночь: {night_tariff:.4f} руб/кВтч\n"
            f"Итого: {total:.2f} руб"
        )

    context.user_data.clear()
    return ConversationHandler.END


async def cancel_submit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Ввод отменен.")
    return ConversationHandler.END


async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admin_ids = parse_admin_ids()
    if admin_ids and update.effective_user.id not in admin_ids:
        await update.message.reply_text("Команда доступна только администратору.")
        return

    period_key = context.args[0] if context.args else current_period_key()
    rows = get_report_rows(period_key)

    if not rows:
        await update.message.reply_text(f"За {period_key} пока нет ни одной записи.")
        return

    report_path = Path(f"report-{period_key}.csv")
    with report_path.open("w", newline="", encoding="utf-8") as file_obj:
        writer = csv.writer(file_obj, delimiter=";")
        writer.writerow(
            [
                "Период",
                "Участок",
                "Дневной_нач",
                "Дневной_кон",
                "Расход_день",
                "Ночной_нач",
                "Ночной_кон",
                "Расход_ночь",
                "Username",
                "UserID",
                "Дата_отправки",
            ]
        )
        writer.writerows(rows)

    await update.message.reply_document(document=report_path.open("rb"))


async def pay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if get_member_plot(user.id) is None:
        await update.message.reply_text(
            "Сначала зарегистрируйте участок: /register <номер_участка>"
        )
        return

    has_contract = get_psk_contract(user.id)
    if has_contract is None:
        await update.message.reply_text(
            "Не выбран статус договора с ПСК. Укажите через /settings."
        )
        return
    if has_contract:
        await update.message.reply_text(
            "У вас есть прямой договор с ПСК, расчет в этом боте не требуется."
        )
        return

    period_key = context.args[0] if context.args else current_period_key()
    reading = get_reading_for_user(period_key, user.id)
    if reading is None:
        await update.message.reply_text(
            f"Нет показаний за {period_key}. Сначала отправьте их через /submit."
        )
        return

    plot, m1_usage, m2_usage = reading
    day_tariff, night_tariff, total = calc_total_payment(m1_usage, m2_usage)
    await update.message.reply_text(
        f"Расчет за {period_key} (участок {plot}):\n"
        f"Дневной расход: {m1_usage} кВтч x {day_tariff:.4f} руб = {m1_usage * day_tariff:.2f} руб\n"
        f"Ночной расход: {m2_usage} кВтч x {night_tariff:.4f} руб = {m2_usage * night_tariff:.2f} руб\n"
        f"Итого к оплате: {total:.2f} руб"
    )


async def send_missing_reminders(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(get_tz())
    if now.day > 25:
        return

    period_key = now.strftime("%Y-%m")
    missing = get_missing_members(period_key)
    if not missing:
        return

    for user_id, plot, full_name in missing:
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    f"Напоминание: участок {plot} ({full_name}), "
                    f"не сданы показания за {period_key}. "
                    "Отправьте, пожалуйста, через /submit до 25 числа."
                ),
            )
        except Exception:
            continue


async def remind_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    admin_ids = parse_admin_ids()
    if admin_ids and update.effective_user.id not in admin_ids:
        await update.message.reply_text("Команда доступна только администратору.")
        return

    period_key = current_period_key()
    missing = get_missing_members(period_key)

    if not missing:
        await update.message.reply_text(f"Все участки сдали показания за {period_key}.")
        return

    await send_missing_reminders(context)
    await update.message.reply_text(
        f"Напоминания отправлены. Не сдали за {period_key}: {len(missing)} участков."
    )


def build_submit_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("submit", submit_start)],
        states={
            STATE_PLOT: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_plot)],
            STATE_M1_START: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_m1_start)],
            STATE_M1_END: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_m1_end)],
            STATE_M2_START: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_m2_start)],
            STATE_M2_END: [MessageHandler(filters.TEXT & ~filters.COMMAND, submit_m2_end)],
        },
        fallbacks=[CommandHandler("cancel", cancel_submit)],
    )


def build_register_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("register", register)],
        states={
            STATE_REGISTER_PLOT: [MessageHandler(filters.TEXT & ~filters.COMMAND, register_plot)],
            STATE_REGISTER_OWNER: [MessageHandler(filters.TEXT & ~filters.COMMAND, register_owner)],
        },
        fallbacks=[CommandHandler("cancel", cancel_submit)],
    )


def build_payment_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("payment", payment_start),
            MessageHandler(filters.Regex(f"^{MENU_PAYMENT_PROOF}$"), payment_start),
        ],
        states={
            STATE_PAYMENT_FILE: [
                MessageHandler(filters.Document.ALL | filters.PHOTO, payment_receive_file),
                MessageHandler(filters.TEXT & ~filters.COMMAND, payment_receive_invalid),
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel_submit)],
    )


def schedule_reminders(app: Application) -> None:
    reminder_hour = int(os.getenv("REMINDER_HOUR", "10"))
    reminder_minute = int(os.getenv("REMINDER_MINUTE", "0"))
    app.job_queue.run_daily(
        send_missing_reminders,
        time=time(hour=reminder_hour, minute=reminder_minute, tzinfo=get_tz()),
        name="missing-readings-reminder",
    )


def main() -> None:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в .env")

    init_db()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(build_register_conversation())
    app.add_handler(CommandHandler("settings", settings))
    app.add_handler(CommandHandler("pay", pay))
    app.add_handler(build_submit_conversation())
    app.add_handler(build_payment_conversation())
    app.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND
            & (filters.Regex(f"^{PSK_CONTRACT_YES}$") | filters.Regex(f"^{PSK_CONTRACT_NO}$")),
            set_psk_contract_from_buttons,
        )
    )
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("remind", remind_now))

    schedule_reminders(app)
    # Python 3.14 no longer creates a default loop for the main thread.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling()


if __name__ == "__main__":
    main()
