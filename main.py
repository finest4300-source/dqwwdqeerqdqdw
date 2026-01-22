import logging
import sqlite3
import pandas as pd
import textwrap
from datetime import datetime, timedelta
from pathlib import Path
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    ConversationHandler,
    filters,
    CallbackQueryHandler
)

# ========== НАСТРОЙКИ ==========
BOT_TOKEN = "8474799656:AAFknLUpwOtXV7VIzQFOksKpu9v54LeKJ74"
ADMIN_ID = 7387143123

# Настройки защиты от спама
MESSAGE_LIMIT_PER_HOUR = 5  # Максимум сообщений в час с одного аккаунта
MESSAGE_COOLDOWN_SECONDS = 30  # Минимальный интервал между сообщениями

# Состояния для ConversationHandler
START, AWAIT_MESSAGE = range(2)

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Создаем необходимые папки и БД
Path("reports").mkdir(exist_ok=True)
DB_PATH = "data.db"

def init_database():
    """Инициализация базы данных SQLite"""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    # Таблица для сообщений (теперь каждая отправка - отдельная запись)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            first_name TEXT,
            phone TEXT DEFAULT 'Отсутствует',
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # Таблица для пользователей (основная информация)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_message_at TIMESTAMP,
            message_count_today INTEGER DEFAULT 0,
            last_reset_date DATE DEFAULT CURRENT_DATE
        )
    """)
    
    # Таблица для хранения ID администраторов
    cur.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY
        )
    """)
    
    # Таблица для защиты от спама (временное хранилище)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS spam_protection (
            user_id INTEGER PRIMARY KEY,
            last_message_time TIMESTAMP,
            message_count_hour INTEGER DEFAULT 0,
            count_start_time TIMESTAMP
        )
    """)
    
    # Создаем индексы для оптимизации
    cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_users_last_message ON users(last_message_at)")
    
    # Добавляем основного админа, если его нет
    cur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (ADMIN_ID,))
    conn.commit()
    conn.close()

# ========== ПРОВЕРКА АДМИНИСТРАТОРА ==========
def is_admin(user_id: int) -> bool:
    """Проверяет, является ли пользователь администратором."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    result = cur.fetchone()
    conn.close()
    return result is not None

# ========== ФУНКЦИИ ЗАЩИТЫ ОТ СПАМА ==========
def check_spam_protection(user_id: int) -> tuple[bool, str]:
    """
    Проверяет, не превышает ли пользователь лимиты отправки сообщений.
    Возвращает (можно_отправлять, сообщение_об_ошибке)
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    now = datetime.now()
    
    # Проверяем существующую запись
    cur.execute("""
        SELECT last_message_time, message_count_hour, count_start_time 
        FROM spam_protection 
        WHERE user_id = ?
    """, (user_id,))
    
    result = cur.fetchone()
    
    if result:
        last_message_time_str, message_count_hour, count_start_time_str = result
        
        if last_message_time_str:
            last_message_time = datetime.fromisoformat(last_message_time_str)
            
            # Проверка минимального интервала между сообщениями
            time_diff = (now - last_message_time).total_seconds()
            if time_diff < MESSAGE_COOLDOWN_SECONDS:
                remaining = MESSAGE_COOLDOWN_SECONDS - int(time_diff)
                conn.close()
                return False, f"⚠️ Пожалуйста, подождите {remaining} секунд перед отправкой следующего сообщения."
        
        if count_start_time_str:
            count_start_time = datetime.fromisoformat(count_start_time_str)
            
            # Сбрасываем счетчик, если прошло больше часа
            if (now - count_start_time).total_seconds() > 3600:
                message_count_hour = 0
                count_start_time = now
                cur.execute("""
                    UPDATE spam_protection 
                    SET message_count_hour = 0, count_start_time = ?
                    WHERE user_id = ?
                """, (now.isoformat(), user_id))
                conn.commit()
            
            # Проверяем лимит сообщений в час
            if message_count_hour >= MESSAGE_LIMIT_PER_HOUR:
                time_passed = (now - count_start_time).total_seconds()
                time_left = 3600 - time_passed
                minutes_left = int(time_left // 60)
                conn.close()
                return False, f"🚫 Вы превысили лимит сообщений ({MESSAGE_LIMIT_PER_HOUR} в час). Подождите {minutes_left} минут."
    
    conn.close()
    return True, ""

def update_spam_protection(user_id: int):
    """Обновляет информацию о защите от спама после успешной отправки сообщения."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    now = datetime.now()
    now_str = now.isoformat()
    
    # Проверяем, есть ли уже запись
    cur.execute("SELECT 1 FROM spam_protection WHERE user_id = ?", (user_id,))
    exists = cur.fetchone()
    
    if exists:
        # Обновляем существующую запись
        cur.execute("""
            UPDATE spam_protection 
            SET last_message_time = ?,
                message_count_hour = message_count_hour + 1,
                count_start_time = CASE 
                    WHEN count_start_time IS NULL OR 
                         (strftime('%s', ?) - strftime('%s', count_start_time)) > 3600 
                    THEN ? 
                    ELSE count_start_time 
                END
            WHERE user_id = ?
        """, (now_str, now_str, now_str, user_id))
    else:
        # Создаем новую запись
        cur.execute("""
            INSERT INTO spam_protection (user_id, last_message_time, message_count_hour, count_start_time)
            VALUES (?, ?, 1, ?)
        """, (user_id, now_str, now_str))
    
    conn.commit()
    conn.close()

# ========== ФУНКЦИИ ДЛЯ ФОРМАТИРОВАНИЯ ==========
def format_message_for_excel(message, max_line_length=80):
    """Форматирует сообщение для Excel с автоматическим переносом строк."""
    if not message or not isinstance(message, str):
        return message
    
    # Убираем лишние пробелы
    message = message.strip()
    
    # Если сообщение короткое, возвращаем как есть
    if len(message) <= max_line_length:
        return message
    
    # Разбиваем сообщение на строки с переносом
    lines = textwrap.wrap(message, width=max_line_length, break_long_words=True, 
                         break_on_hyphens=True, replace_whitespace=False)
    
    # Объединяем строки с переносами
    return '\n'.join(lines)

def adjust_column_widths(worksheet, df):
    """Автоматически настраивает ширину колонок в Excel."""
    from openpyxl.utils import get_column_letter
    
    for column in worksheet.columns:
        max_length = 0
        column_letter = get_column_letter(column[0].column)
        
        for cell in column:
            try:
                if cell.value:
                    # Для ячеек с переносами считаем максимальную длину строки
                    if isinstance(cell.value, str) and '\n' in cell.value:
                        lines = cell.value.split('\n')
                        max_line_length = max(len(line) for line in lines)
                        if max_line_length > max_length:
                            max_length = max_line_length
                    else:
                        cell_length = len(str(cell.value))
                        if cell_length > max_length:
                            max_length = cell_length
            except:
                pass
        
        # Устанавливаем ширину с небольшим запасом
        adjusted_width = min(max_length + 2, 100)  # Максимальная ширина 100 символов
        worksheet.column_dimensions[column_letter].width = adjusted_width

# ========== ОСНОВНЫЕ КОМАНДЫ ==========
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик команды /start. Сохраняет данные пользователя."""
    user = update.effective_user
    
    # Сохраняем/обновляем информацию о пользователе в БД
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    # Подготавливаем значения
    username_val = f"@{user.username}" if user.username else "Отсутствует"
    first_name_val = user.first_name if user.first_name else "Не указано"
    
    # Обновляем или создаем запись пользователя
    cur.execute("""
        INSERT OR REPLACE INTO users (user_id, username, first_name, last_message_at)
        VALUES (?, ?, ?, COALESCE((SELECT last_message_at FROM users WHERE user_id = ?), NULL))
    """, (user.id, username_val, first_name_val, user.id))
    
    conn.commit()
    conn.close()
    
    # Приветственное сообщение
    welcome_text = (
        "Здравствуйте! Бот телеграм-канала [«Антитеррор Забайкалья»](https://t.me/antiterror_zab) "
        "создан для того, чтобы вы могли анонимно сообщать о подозрительных ситуациях и личностях. "
        "Ваша информация может сыграть большую роль в обеспечении безопасности "
        "нашего региона и его жителей. Спасибо за вашу бдительность!\n\n"
        f"⚠️ Ограничения:\n"
        f"• Не более {MESSAGE_LIMIT_PER_HOUR} сообщений в час\n"
        f"• Минимальный интервал: {MESSAGE_COOLDOWN_SECONDS} секунд\n\n"
        "Выберите действие:"
    )
    
    # Создаем клавиатуру
    keyboard = [
        [KeyboardButton("Поделиться информацией 📨")],
        [KeyboardButton("Завершить разговор 🏃")]
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=False)
    
    await update.message.reply_text(welcome_text, reply_markup=reply_markup, parse_mode='Markdown')
    return START

async def handle_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает нажатия кнопок главного меню."""
    user_choice = update.message.text
    
    if user_choice == "Поделиться информацией 📨":
        # Проверяем защиту от спама
        user_id = update.effective_user.id
        can_send, error_message = check_spam_protection(user_id)
        
        if not can_send:
            await update.message.reply_text(
                error_message,
                reply_markup=ReplyKeyboardMarkup([
                    [KeyboardButton("Поделиться информацией 📨")],
                    [KeyboardButton("Завершить разговор 🏃")]
                ], resize_keyboard=True)
            )
            return START
        
        await update.message.reply_text(
            "Пожалуйста, опишите ситуацию в одном сообщении. "
            "Все переданные данные сохраняются анонимно.\n",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("⬅️ Отмена")]], resize_keyboard=True)
        )
        return AWAIT_MESSAGE
    
    elif user_choice == "Завершить разговор 🏃":
        await update.message.reply_text(
            "Диалог завершен. Спасибо! Если у вас появится новая информация, "
            "просто снова нажмите /start.",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("/start")]], resize_keyboard=True)
        )
        return ConversationHandler.END
    
    return START

async def receive_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Принимает и сохраняет сообщение пользователя."""
    user_message = update.message.text
    
    if user_message == "⬅️ Отмена":
        await update.message.reply_text(
            "Отправка информации отменена.",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Поделиться информацией 📨")],
                [KeyboardButton("Завершить разговор 🏃")]
            ], resize_keyboard=True)
        )
        return START
    
    user = update.effective_user
    
    # Проверяем защиту от спама еще раз
    user_id = user.id
    can_send, error_message = check_spam_protection(user_id)
    
    if not can_send:
        await update.message.reply_text(
            error_message,
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Поделиться информацией 📨")],
                [KeyboardButton("Завершить разговор 🏃")]
            ], resize_keyboard=True)
        )
        return START
    
    # Подготавливаем значения для базы данных
    username_val = f"@{user.username}" if user.username else "Отсутствует"
    first_name_val = user.first_name if user.first_name else "Не указано"
    
    # Сохраняем сообщение в БД (всегда новая запись)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    try:
        # Сохраняем сообщение
        cur.execute("""
            INSERT INTO messages (user_id, username, first_name, message)
            VALUES (?, ?, ?, ?)
        """, (user.id, username_val, first_name_val, user_message))
        
        # Обновляем информацию о пользователе
        now = datetime.now().isoformat()
        cur.execute("""
            UPDATE users 
            SET last_message_at = ?
            WHERE user_id = ?
        """, (now, user.id))
        
        # Обновляем защиту от спама
        cur.execute("""
            INSERT OR REPLACE INTO spam_protection 
            (user_id, last_message_time, message_count_hour, count_start_time)
            VALUES (?, ?, 
                COALESCE((SELECT message_count_hour FROM spam_protection WHERE user_id = ?), 0) + 1,
                COALESCE((SELECT count_start_time FROM spam_protection WHERE user_id = ?), ?)
            )
        """, (user.id, now, user.id, user.id, now))
        
        conn.commit()
        
        logger.info(f"Сообщение #{cur.lastrowid} от {user.id} ({username_val}): {user_message[:50]}...")
        
        # Отправляем подтверждение пользователю
        await update.message.reply_text(
            "✅ Ваше сообщение сохранено. Спасибо за бдительность! "
            "Информация будет проверена компетентными органами.\n\n"
            "Если хотите сообщить что-то еще, нажмите кнопку ниже.",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Поделиться информацией 📨")],
                [KeyboardButton("Завершить разговор 🏃")]
            ], resize_keyboard=True)
        )
        
        # Уведомляем администратора о новом сообщении
        try:
            # Получаем количество сообщений от этого пользователя
            cur.execute("SELECT COUNT(*) FROM messages WHERE user_id = ?", (user.id,))
            message_count = cur.fetchone()[0]
            
            # Форматируем сообщение для лучшей читаемости
            formatted_message = user_message[:300] + ("..." if len(user_message) > 300 else "")
            
            # Отправляем уведомление админу
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"📨 Новое сообщение (#{message_count}) от пользователя:\n"
                     f"ID: {user.id}\n"
                     f"Имя: {first_name_val}\n"
                     f"Username: {username_val}\n"
                     f"Сообщение: {formatted_message}"
            )
        except Exception as e:
            logger.error(f"Не удалось уведомить администратора: {e}")
            
    except Exception as e:
        logger.error(f"Ошибка при сохранении сообщения: {e}")
        await update.message.reply_text(
            "❌ Произошла ошибка при сохранении сообщения. Пожалуйста, попробуйте позже.",
            reply_markup=ReplyKeyboardMarkup([
                [KeyboardButton("Поделиться информацией 📨")],
                [KeyboardButton("Завершить разговор 🏃")]
            ], resize_keyboard=True)
        )
    finally:
        conn.close()
    
    return START

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Завершает диалог."""
    await update.message.reply_text(
        "Диалог завершен. Для начала нового нажмите /start.",
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("/start")]], resize_keyboard=True)
    )
    return ConversationHandler.END

# ========== АДМИН-КОМАНДЫ ==========
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает админ-панель, если пользователь - администратор."""
    user_id = update.effective_user.id
    
    # Проверяем права администратора
    if not is_admin(user_id):
        await update.message.reply_text("У вас нет прав для доступа к этой команде.")
        return
    
    # Создаем клавиатуру для админ-панели
    keyboard = [
        [InlineKeyboardButton("📊 Сгенерировать отчет Excel", callback_data="admin_excel")],
        [InlineKeyboardButton("👥 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton("🛡️ Инфо о спам-защите", callback_data="admin_spam_info")],
        [InlineKeyboardButton("🔙 Главное меню", callback_data="admin_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "🛠 Панель администратора\n\nВыберите действие:",
        reply_markup=reply_markup
    )

async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает нажатия кнопок админ-панели."""
    query = update.callback_query
    await query.answer()
    
    user_id = update.effective_user.id
    
    # Проверяем права администратора
    if not is_admin(user_id):
        await query.edit_message_text("У вас нет прав для выполнения этого действия.")
        return
    
    callback_data = query.data
    
    if callback_data == "admin_excel":
        await generate_excel_report_admin(query, context)
    elif callback_data == "admin_stats":
        await show_stats_admin(query, context)
    elif callback_data == "admin_spam_info":
        await show_spam_info_admin(query, context)
    elif callback_data == "admin_main":
        await query.edit_message_text("Возврат в главное меню. Используйте /start для начала работы.")

async def generate_excel_report_admin(query, context: ContextTypes.DEFAULT_TYPE):
    """Генерирует Excel-файл с данными пользователей для админа."""
    user_id = query.from_user.id
    
    # Загружаем данные из БД (все сообщения)
    conn = sqlite3.connect(DB_PATH)
    
    try:
        df = pd.read_sql_query("""
            SELECT 
                m.id as 'ID сообщения',
                m.user_id as 'ID пользователя',
                m.username as 'Username',
                m.first_name as 'Имя',
                m.phone as 'Телефон',
                m.message as 'Сообщение',
                m.created_at as 'Дата обращения',
                (SELECT COUNT(*) FROM messages m2 WHERE m2.user_id = m.user_id) as 'Всего сообщений от пользователя'
            FROM messages m
            ORDER BY m.created_at DESC
        """, conn)
        
        if df.empty:
            await query.edit_message_text("В базе данных пока нет сообщений.")
            return
        
        # Заменяем NaN значения
        df.fillna({
            'Username': 'Отсутствует',
            'Имя': 'Не указано',
            'Телефон': 'Отсутствует',
            'Сообщение': '(нет сообщения)',
            'Всего сообщений от пользователя': 0
        }, inplace=True)
        
        # Форматируем сообщения для Excel
        df['Сообщение'] = df['Сообщение'].apply(lambda x: format_message_for_excel(x))
        
        # Создаем Excel-файл
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filename = f"reports/antiterror_report_{timestamp}.xlsx"
        
        Path("reports").mkdir(exist_ok=True)
        
        with pd.ExcelWriter(filename, engine='openpyxl') as writer:
            # Основные данные
            df.to_excel(writer, sheet_name='Сообщения', index=False)
            
            # Дополнительный лист с пользователями
            df_users = pd.read_sql_query("""
                SELECT 
                    u.user_id as 'ID пользователя',
                    u.username as 'Username',
                    u.first_name as 'Имя',
                    u.last_message_at as 'Последнее сообщение',
                    COUNT(m.id) as 'Количество сообщений'
                FROM users u
                LEFT JOIN messages m ON u.user_id = m.user_id
                GROUP BY u.user_id, u.username, u.first_name, u.last_message_at
                ORDER BY COUNT(m.id) DESC
            """, conn)
            
            if not df_users.empty:
                df_users.to_excel(writer, sheet_name='Пользователи', index=False)
            
            # Форматирование листа с сообщениями
            worksheet = writer.sheets['Сообщения']
            from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
            
            header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=11)
            normal_font = Font(size=10)
            border_style = Border(
                left=Side(style='thin'),
                right=Side(style='thin'),
                top=Side(style='thin'),
                bottom=Side(style='thin')
            )
            
            # Форматируем заголовки
            for col in range(1, len(df.columns) + 1):
                cell = worksheet.cell(row=1, column=col)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
                cell.border = border_style
            
            # Форматируем ячейки с данными
            for row in range(2, len(df) + 2):
                for col in range(1, len(df.columns) + 1):
                    cell = worksheet.cell(row=row, column=col)
                    cell.font = normal_font
                    cell.border = border_style
                    
                    if col == 6:  # Колонка "Сообщение"
                        cell.alignment = Alignment(
                            wrap_text=True,
                            vertical='top',
                            horizontal='left'
                        )
                        if cell.value and isinstance(cell.value, str):
                            line_count = cell.value.count('\n') + 1
                            worksheet.row_dimensions[row].height = min(line_count * 15, 300)
                    else:
                        cell.alignment = Alignment(vertical='top', horizontal='left')
            
            adjust_column_widths(worksheet, df)
            worksheet.row_dimensions[1].height = 25
        
        # Отправляем файл администратору
        with open(filename, 'rb') as file:
            await context.bot.send_document(
                chat_id=user_id,
                document=file,
                caption=f"📈 Отчет сгенерирован.\n"
                        f"• Всего сообщений: {len(df)}\n"
                        f"• Уникальных пользователей: {df['ID пользователя'].nunique()}\n"
                        f"• Период: {df['Дата обращения'].min()} — {df['Дата обращения'].max()}"
            )
        
        await query.edit_message_text("✅ Отчет успешно сгенерирован и отправлен вам в чат.")
        logger.info(f"Админ {user_id} сгенерировал отчет: {filename}")
        
    except Exception as e:
        logger.error(f"Ошибка при создании отчетов: {e}")
        await query.edit_message_text(f"Произошла ошибка при создании отчетов: {str(e)}")
    finally:
        conn.close()

async def show_stats_admin(query, context: ContextTypes.DEFAULT_TYPE):
    """Показывает статистику по сообщениям для админа."""
    user_id = query.from_user.id
    
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    try:
        # Общая статистика
        cur.execute("SELECT COUNT(*) FROM messages")
        total_messages = cur.fetchone()[0]
        
        cur.execute("SELECT COUNT(DISTINCT user_id) FROM messages")
        unique_users = cur.fetchone()[0]
        
        cur.execute("SELECT COUNT(*) FROM users")
        total_users = cur.fetchone()[0]
        
        cur.execute("SELECT MIN(created_at), MAX(created_at) FROM messages")
        date_range = cur.fetchone()
        
        # Статистика по активности
        cur.execute("""
            SELECT 
                DATE(created_at) as date,
                COUNT(*) as message_count,
                COUNT(DISTINCT user_id) as user_count
            FROM messages
            GROUP BY DATE(created_at)
            ORDER BY date DESC
            LIMIT 7
        """)
        recent_activity = cur.fetchall()
        
        # Самые активные пользователи
        cur.execute("""
            SELECT 
                m.user_id,
                u.first_name,
                u.username,
                COUNT(m.id) as message_count,
                MAX(m.created_at) as last_message
            FROM messages m
            JOIN users u ON m.user_id = u.user_id
            GROUP BY m.user_id, u.first_name, u.username
            ORDER BY message_count DESC
            LIMIT 10
        """)
        top_users = cur.fetchall()
        
        stats_text = (
            f"📊 Статистика бота\n\n"
            f"• Всего зарегистрированных пользователей: {total_users}\n"
            f"• Пользователей, отправивших сообщения: {unique_users}\n"
            f"• Всего получено сообщений: {total_messages}\n"
        )
        
        if date_range[0] and date_range[1]:
            stats_text += f"• Период активности: {date_range[0]} — {date_range[1]}\n\n"
        
        # Активность за последние 7 дней
        if recent_activity:
            stats_text += "📅 Активность за последние 7 дней:\n"
            for date, msg_count, user_count in recent_activity:
                stats_text += f"  {date}: {msg_count} сообщ. от {user_count} польз.\n"
            stats_text += "\n"
        
        # Топ пользователей
        if top_users:
            stats_text += "👥 Самые активные пользователи:\n"
            for i, (uid, name, username, count, last_msg) in enumerate(top_users[:5], 1):
                name_display = name if name else f"ID:{uid}"
                username_display = f"({username})" if username and username != "Отсутствует" else ""
                stats_text += f"{i}. {name_display} {username_display}: {count} сообщ.\n"
        
        await query.edit_message_text(stats_text)
        
    except Exception as e:
        logger.error(f"Ошибка при получении статистики: {e}")
        await query.edit_message_text(f"Произошла ошибка при получении статистики: {str(e)}")
    finally:
        conn.close()

async def show_spam_info_admin(query, context: ContextTypes.DEFAULT_TYPE):
    """Показывает информацию о защите от спама."""
    user_id = query.from_user.id
    
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    try:
        # Пользователи с активными ограничениями
        cur.execute("""
            SELECT 
                sp.user_id,
                u.first_name,
                u.username,
                sp.message_count_hour,
                sp.last_message_time,
                sp.count_start_time
            FROM spam_protection sp
            JOIN users u ON sp.user_id = u.user_id
            WHERE sp.last_message_time IS NOT NULL
            ORDER BY sp.last_message_time DESC
            LIMIT 20
        """)
        spam_users = cur.fetchall()
        
        info_text = (
            f"🛡️ Информация о защите от спама\n\n"
            f"Настройки защиты:\n"
            f"• Лимит сообщений в час: {MESSAGE_LIMIT_PER_HOUR}\n"
            f"• Минимальный интервал: {MESSAGE_COOLDOWN_SECONDS} сек.\n\n"
        )
        
        if spam_users:
            info_text += "Пользователи с активными сессиями:\n"
            for uid, name, username, count, last_msg, start_time in spam_users:
                name_display = name if name else f"ID:{uid}"
                username_display = f"({username})" if username and username != "Отсутствует" else ""
                
                if last_msg:
                    last_msg_time = datetime.fromisoformat(last_msg)
                    time_diff = (datetime.now() - last_msg_time).total_seconds()
                    time_ago = f"{int(time_diff//60)} мин. назад" if time_diff > 60 else f"{int(time_diff)} сек. назад"
                else:
                    time_ago = "никогда"
                
                info_text += f"• {name_display} {username_display}: {count} сообщ., последнее: {time_ago}\n"
        else:
            info_text += "Нет активных пользовательских сессий."
        
        await query.edit_message_text(info_text)
        
    except Exception as e:
        logger.error(f"Ошибка при получении информации о спаме: {e}")
        await query.edit_message_text(f"Произошла ошибка: {str(e)}")
    finally:
        conn.close()

# ========== ЗАПУСК БОТА ==========
def main():
    """Основная функция запуска бота."""
    # Инициализируем базу данных
    init_database()
    
    # Создаем приложение
    application = Application.builder().token(BOT_TOKEN).build()
    
    # Регистрируем команду /admin
    application.add_handler(CommandHandler("admin", admin_panel))
    
    # Регистрируем ConversationHandler для /start и диалога
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler('start', start)],
        states={
            START: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_action)
            ],
            AWAIT_MESSAGE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_message)
            ]
        },
        fallbacks=[CommandHandler('cancel', cancel)]
    )
    
    application.add_handler(conv_handler)
    application.add_handler(CallbackQueryHandler(handle_admin_callback, pattern="^admin_"))
    
    # Запускаем бота
    logger.info("Бот запущен...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()