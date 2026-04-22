import asyncio
import os
import sys
import random
import re
import logging
import time
import shutil
import base64
from datetime import datetime, timedelta
import aiosqlite
import boto3
from aiohttp import web
from dotenv import load_dotenv

# Telegram & AI
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, ErrorEvent

import google.generativeai as genai

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError, Page

# استيراد آمن يتوافق مع إصدارات المكتبة المختلفة لـ Stealth
try:
    from playwright_stealth import stealth_async
except ImportError:
    from playwright_stealth.stealth import stealth_async

import sentry_sdk
from prometheus_client import Counter, Gauge, generate_latest, CONTENT_TYPE_LATEST

# ==========================================
# 1. إعدادات البيئة والمراقبة (Config & Monitoring)
# ==========================================
load_dotenv()

BOT_TOKEN = os.environ.get('BOT_TOKEN')
ADMIN_IDS = [int(id.strip()) for id in os.environ.get('ADMIN_IDS', '').split(',') if id.strip()]
PORT = int(os.environ.get('PORT', 3000))
MAX_CONCURRENT_BROWSERS = int(os.environ.get('MAX_CONCURRENT_BROWSERS', 2))
MAX_TASK_RETRIES = int(os.environ.get('MAX_TASK_RETRIES', 3))
BROWSER_TYPE_ENV = os.environ.get('BROWSER_TYPE', 'chromium')

# Web Dashboard Auth
DASHBOARD_USER = os.environ.get('DASHBOARD_USER', 'admin')
DASHBOARD_PASS = os.environ.get('DASHBOARD_PASS', 'admin123')

# إعدادات Gemini (التعامل مع غياب المفتاح)
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
if GEMINI_API_KEY and GEMINI_API_KEY.strip():
    genai.configure(api_key=GEMINI_API_KEY)
    AI_ENABLED = True
else:
    AI_ENABLED = False

try:
    SENTRY_DSN = os.environ.get('SENTRY_DSN')
    if SENTRY_DSN:
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            traces_sample_rate=1.0,
            profiles_sample_rate=1.0,
        )
        print("✅ Sentry initialized successfully.")
    else:
        print("⚠️ Sentry DSN not found, skipping initialization...")
except Exception as e:
    print(f"❌ Failed to initialize Sentry: {e}")

# إعدادات AWS S3
S3_BUCKET = os.environ.get('S3_BUCKET_NAME')
s3_client = boto3.client(
    's3',
    aws_access_key_id=os.environ.get('AWS_ACCESS_KEY_ID'),
    aws_secret_access_key=os.environ.get('AWS_SECRET_ACCESS_KEY'),
    region_name=os.environ.get('AWS_REGION')
) if S3_BUCKET else None

DB_NAME = "enterprise_queue.db"
BACKUP_DIR = "backups"
LOCAL_MEDIA_DIR = "media"
os.makedirs(LOCAL_MEDIA_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)

# مقاييس أداء Prometheus
PROMETHEUS_TASKS_PROCESSED = Counter('tasks_processed_total', 'Total processed tasks')
PROMETHEUS_TASKS_FAILED = Counter('tasks_failed_total', 'Total failed tasks')
PROMETHEUS_QUEUE_SIZE = Gauge('tasks_queue_size', 'Current pending tasks in queue')

# ==========================================
# 2. السجلات وحماية الخصوصية (Logging & PII Redaction)
# ==========================================
class PIIFilter(logging.Filter):
    def filter(self, record):
        record.msg = re.sub(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', '[REDACTED_EMAIL]', str(record.msg))
        record.msg = re.sub(r'\+?\d{8,15}', '[REDACTED_PHONE]', str(record.msg))
        return True

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
logger.addFilter(PIIFilter())

# استخدام DefaultBotProperties
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()

LANG = {
    'ar': {
        'start': "<b>مرحباً بك في نظام الدعم الآلي المتقدم 👑</b>\n" + ("النظام متصل بالذكاء الاصطناعي." if AI_ENABLED else "النظام يعمل بالوضع القياسي (بدون ذكاء اصطناعي)."),
        'btn_new': "🚀 إرسال طلب جديد",
        'btn_status': "📊 حالة النظام",
        'btn_cancel': "❌ إلغاء",
        'spam_warn': "⚠️ يرجى الانتظار لتجنب الحظر (Rate Limit).",
        'unauthorized': "⛔ غير مصرح لك باستخدام هذا النظام.",
        'invalid_phone': "⚠️ رقم الهاتف غير صالح. يرجى إدخال أرقام فقط.",
        'invalid_email': "⚠️ البريد الإلكتروني غير صالح. يرجى إدخال بريد صحيح.",
        'invalid_text': "⚠️ النص قصير جداً. يرجى توضيح المشكلة بشكل أفضل.",
        'cancel_msg': "✅ تم إلغاء العملية.",
        'choose_country': "اختر رمز الدولة:",
        'enter_phone': "أرسل رقم الهاتف (أرقام فقط):",
        'enter_email': "📧 أرسل البريد الإلكتروني:",
        'enter_message': "📝 أرسل تفاصيل المشكلة:",
        'processing': "⏳ جاري المعالجة والحفظ في الطابور...",
        'saved': "🔄 <b>تم الحفظ في الطابور!</b>\nرقم التذكرة: #{id}\n\n<b>النص المعتمد:</b>\n<i>{msg}</i>"
    }
}

def get_text(user_lang, key, **kwargs):
    lang_code = 'ar'
    text = LANG[lang_code].get(key, f"Missing text: {key}")
    return text.format(**kwargs) if kwargs else text

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute('''
            CREATE TABLE IF NOT EXISTS queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                country_code TEXT,
                local_phone TEXT,
                email TEXT,
                original_msg TEXT,
                ai_rewritten_msg TEXT,
                status TEXT DEFAULT 'pending',
                retries INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        await db.execute("CREATE INDEX IF NOT EXISTS idx_status ON queue(status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_created_at ON queue(created_at)")
        await db.execute("UPDATE queue SET status = 'pending' WHERE status = 'processing'")
        await db.commit()
    logger.info("🗄️ Database and indexes initialized.")

async def rewrite_with_gemini(text: str) -> str:
    if not AI_ENABLED:
        return text
    try:
        model = genai.GenerativeModel('gemini-1.5-flash')
        prompt = f"قم بإعادة صياغة طلب الدعم التالي ليكون احترافياً، واضحاً، ومباشراً وموجهاً لفريق دعم فني، دون إضافة معلومات غير موجودة في النص الأصلي:\n\n{text}"
        response = await model.generate_content_async(prompt)
        return response.text.strip()
    except Exception as e:
        logger.error(f"Gemini API Error: {e}")
        return text

async def upload_media(file_path: str, task_id: int, type_str: str) -> str:
    filename = f"{type_str}_task_{task_id}_{int(time.time())}.png"
    if s3_client and S3_BUCKET:
        try:
            await asyncio.to_thread(s3_client.upload_file, file_path, S3_BUCKET, filename)
            os.remove(file_path)
            return f"S3: {filename}"
        except Exception as e:
            logger.error(f"S3 Upload failed: {e}")
    
    local_path = os.path.join(LOCAL_MEDIA_DIR, filename)
    shutil.move(file_path, local_path)
    return local_path

user_rate_limit = {}

@dp.message.outer_middleware()
@dp.callback_query.outer_middleware()
async def security_middleware(handler, event, data):
    user_id = event.from_user.id
    lang = 'ar'
    data['lang'] = lang

    if user_id not in ADMIN_IDS:
        logger.warning(f"Unauthorized access attempt! UserID: {user_id}")
        if isinstance(event, Message): 
            await event.answer(get_text(data['lang'], 'unauthorized'))
        return
    
    now = time.time()
    if user_id in user_rate_limit and now - user_rate_limit[user_id] < 1.0:
        if isinstance(event, Message): 
            await event.answer(get_text(data['lang'], 'spam_warn'))
        return
    user_rate_limit[user_id] = now
    return await handler(event, data)

class FormSteps(StatesGroup):
    get_phone = State()
    get_email = State()
    get_message = State()

def get_main_menu(lang):
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text=get_text(lang, 'btn_new')), KeyboardButton(text=get_text(lang, 'btn_status'))],
        [KeyboardButton(text=get_text(lang, 'btn_cancel'))]
    ], resize_keyboard=True)

@dp.message(CommandStart())
async def start_cmd(message: Message, state: FSMContext, lang: str):
    await state.clear()
    await message.answer(get_text(lang, 'start'), reply_markup=get_main_menu(lang))

@dp.message(F.text.in_([LANG['ar']['btn_cancel']]))
async def cancel_process(message: Message, state: FSMContext, lang: str):
    await state.clear()
    await message.answer(get_text(lang, 'cancel_msg'), reply_markup=get_main_menu(lang))

@dp.message(F.text.in_([LANG['ar']['btn_new']]))
async def new_request(message: Message, state: FSMContext, lang: str):
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='🇾🇪 +967', callback_data='code_+967'), InlineKeyboardButton(text='🇸🇦 +966', callback_data='code_+966')],
        [InlineKeyboardButton(text='🇪🇬 +20', callback_data='code_+20'), InlineKeyboardButton(text='🇺🇸 +1', callback_data='code_+1')]
    ])
    await message.answer(get_text(lang, 'choose_country'), reply_markup=markup)

@dp.callback_query(F.data.startswith('code_'))
async def process_country(callback: CallbackQuery, state: FSMContext, lang: str):
    code = callback.data.replace('code_', '')
    await state.update_data(country_code=code)
    await state.set_state(FormSteps.get_phone)
    await callback.message.edit_text(f"✅ ({code})\n{get_text(lang, 'enter_phone')}")

@dp.message(FormSteps.get_phone)
async def process_phone(message: Message, state: FSMContext, lang: str):
    if not message.text.isdigit() or len(message.text) < 5:
        return await message.answer(get_text(lang, 'invalid_phone'))
    await state.update_data(local_phone=message.text)
    await state.set_state(FormSteps.get_email)
    await message.answer(get_text(lang, 'enter_email'))

@dp.message(FormSteps.get_email)
async def process_email(message: Message, state: FSMContext, lang: str):
    if not re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", message.text):
        return await message.answer(get_text(lang, 'invalid_email'))
    await state.update_data(email=message.text)
    await state.set_state(FormSteps.get_message)
    await message.answer(get_text(lang, 'enter_message'))

@dp.message(FormSteps.get_message)
async def process_message(message: Message, state: FSMContext, lang: str):
    if len(message.text.strip()) < 10:
        return await message.answer(get_text(lang, 'invalid_text'))
        
    processing_msg = await message.answer(get_text(lang, 'processing'))
    
    data = await state.get_data()
    original_msg = message.text
    ai_msg = await rewrite_with_gemini(original_msg)
    
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            '''INSERT INTO queue (country_code, local_phone, email, original_msg, ai_rewritten_msg) VALUES (?, ?, ?, ?, ?)''', 
            (data['country_code'], data['local_phone'], data['email'], original_msg, ai_msg)
        )
        await db.commit()
        task_id = cursor.lastrowid
        
        cursor = await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'pending'")
        PROMETHEUS_QUEUE_SIZE.set((await cursor.fetchone())[0])

    await processing_msg.edit_text(get_text(lang, 'saved', id=task_id, msg=ai_msg))
    await state.clear()


# ==========================================
# 9. محرك الأتمتة (Playwright Engine - Fixed)
# ==========================================
async def safe_page_goto(page: Page, url: str):
    """الذهاب للصفحة مع Backoff"""
    delay = 2
    for attempt in range(3): # المحاولة حتى 3 مرات
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=30000)
            return True
        except PlaywrightTimeoutError:
            if attempt == 2: raise
            logger.warning(f"Timeout on navigating to {url}. Retrying in {delay}s...")
            await asyncio.sleep(delay)
            delay *= 2

async def safe_fill_locator(locator, text: str, retries=3):
    """دالة مساعدة للعثور على العناصر وتعبئتها مع إعادة المحاولة الذكية (Exponential Backoff)"""
    delay = 2
    for attempt in range(retries):
        try:
            await locator.wait_for(state='visible', timeout=15000)
            await locator.fill(text)
            return True
        except Exception as e:
            if attempt == retries - 1:
                raise e
            logger.warning(f"Failed to fill element, retrying in {delay}s... Error: {e}")
            await asyncio.sleep(delay)
            delay *= 2

async def run_playwright_task(task: dict):
    browser, context, page = None, None, None
    try:
        async with async_playwright() as p:
            browser_launcher = getattr(p, BROWSER_TYPE_ENV)
            
            # إعدادات خاصة بمنصة Render لتقليل استهلاك الذاكرة وحل مشاكل انهيار المتصفح
            args = [
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-gpu',
                '--single-process'
            ]
            
            browser = await browser_launcher.launch(headless=True, args=args)
            
            # إضافة User-Agent واقعي لتعزيز التخفي والعمل مع Stealth بشكل أفضل
            context = await browser.new_context(
                user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36'
            )
            page = await context.new_page()
            
            # استدعاء stealth_async مباشرة في بداية تهيئة الصفحة لضمان عمله بقوة
            try:
                await stealth_async(page)
            except Exception as e:
                logger.warning(f"Stealth warning: {e}")

            await safe_page_goto(page, 'https://www.whatsapp.com/contact/noclient/?lang=en')
            await asyncio.sleep(2)

            # 1. محددات رقم الهاتف مرنة أكثر تحسباً لتغيير name مع إستراتيجية Retry
            phone_input = page.locator('input[name="phone_number"], input[type="tel"]').first
            await safe_fill_locator(phone_input, task['local_phone'])
            
            # 2. محددات الإيميل (الدعم يتطلب الإيميل مرتين أحياناً)
            email_input = page.locator('input[type="email"], input[name="email"]').first
            await safe_fill_locator(email_input, task['email'])
            
            email_confirm = page.locator('input[name="email_confirm"], input[name="emailConfirm"]').first
            if await email_confirm.count() > 0 and await email_confirm.is_visible():
                await safe_fill_locator(email_confirm, task['email'])

            # 3. اختيار نوع المنصة (Android مثلاً) إن وجدت
            try:
                android_radio = page.locator('input[type="radio"][value="android"]').first
                if await android_radio.is_visible(timeout=5000):
                    await android_radio.check()
            except:
                pass
            
            # 4. محددات نص الشكوى
            msg_box = page.locator('textarea, textarea[name="body"]').first
            await safe_fill_locator(msg_box, task['ai_rewritten_msg'])
            
            temp_img = f"temp_success_{task['id']}.png"
            await page.screenshot(path=temp_img, full_page=True)
            saved_path = await upload_media(temp_img, task['id'], "success")
            
            PROMETHEUS_TASKS_PROCESSED.inc()
            return True, saved_path
            
    except Exception as e:
        logger.error(f"Task #{task['id']} failed: {e}")
        PROMETHEUS_TASKS_FAILED.inc()
        if page:
            try:
                temp_err = f"temp_err_{task['id']}.png"
                await page.screenshot(path=temp_err, full_page=True)
                await upload_media(temp_err, task['id'], "error")
            except: pass
        return False, str(e)
    finally:
        # إغلاق المتصفح بشكل كامل وإجباري لمنع Memory Leaks
        if page and not page.is_closed():
            await page.close()
        if context:
            await context.close()
        if browser:
            await browser.close()

# ==========================================
# 10. العمال الخلفية والتقارير (Workers & Reports - Fixed)
# ==========================================
async def browser_worker(worker_id: int):
    while True:
        try:
            task = None
            async with aiosqlite.connect(DB_NAME) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute("SELECT * FROM queue WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1")
                task = await cursor.fetchone()
                if task:
                    await db.execute("UPDATE queue SET status = 'processing' WHERE id = ?", (task['id'],))
                    await db.commit()
                    
            if task:
                task_dict = dict(task)
                
                try:
                    await bot.send_message(ADMIN_IDS[0], f"⚙️ بدء معالجة التذكرة #{task_dict['id']} (المنفذ {worker_id})...")
                except: pass

                success, info = await run_playwright_task(task_dict)
                
                async with aiosqlite.connect(DB_NAME) as db:
                    if success:
                        await db.execute("UPDATE queue SET status = 'completed' WHERE id = ?", (task_dict['id'],))
                        msg = f"✅ <b>تمت بنجاح: تذكرة #{task_dict['id']}</b>\nالمسار: {info}"
                    else:
                        new_retries = task_dict['retries'] + 1
                        if new_retries >= MAX_TASK_RETRIES:
                            await db.execute("UPDATE queue SET status = 'failed', retries = ? WHERE id = ?", (new_retries, task_dict['id']))
                            msg = f"❌ <b>فشل نهائي: تذكرة #{task_dict['id']}</b>\nالسبب: {info}"
                        else:
                            await db.execute("UPDATE queue SET status = 'pending', retries = ? WHERE id = ?", (new_retries, task_dict['id']))
                            msg = f"⚠️ <b>تأجيل: تذكرة #{task_dict['id']}</b> سيتم إعادة المحاولة (المحاولة {new_retries})."
                    await db.commit()
                    
                    cursor = await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'pending'")
                    PROMETHEUS_QUEUE_SIZE.set((await cursor.fetchone())[0])

                try:
                    await bot.send_message(ADMIN_IDS[0], msg)
                except: pass
            else:
                await asyncio.sleep(2)
        except Exception as e:
            # حماية الـ Worker من التعليق في حال حدوث خطأ كارثي
            logger.error(f"Worker {worker_id} crashed and resurrected. Error: {e}")
            await asyncio.sleep(5)

async def system_maintenance_worker():
    while True:
        try:
            backup_file = os.path.join(BACKUP_DIR, f"db_backup_{datetime.now().strftime('%Y%m%d')}.sqlite")
            shutil.copy2(DB_NAME, backup_file)
            
            async with aiosqlite.connect(DB_NAME) as db:
                seven_days_ago = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
                await db.execute("DELETE FROM queue WHERE status IN ('completed', 'failed') AND created_at < ?", (seven_days_ago,))
                await db.commit()
                await db.execute("VACUUM")
                
            logger.info("🧹 System maintenance completed.")
        except Exception as e:
            logger.error(f"Maintenance Error: {e}")
        await asyncio.sleep(86400)

async def daily_report_worker():
    while True:
        await asyncio.sleep(86400)
        try:
            async with aiosqlite.connect(DB_NAME) as db:
                cursor = await db.execute("SELECT status, COUNT(*) FROM queue GROUP BY status")
                stats = dict(await cursor.fetchall())
                
            report = f"📅 <b>التقرير اليومي الآلي</b>\n\n✅ المنجزة: {stats.get('completed', 0)}\n❌ الفاشلة: {stats.get('failed', 0)}\n⏳ قيد الانتظار: {stats.get('pending', 0)}"
            for admin_id in ADMIN_IDS:
                await bot.send_message(admin_id, report)
        except Exception: pass

# ==========================================
# 11. خادم الويب (Health check & Dashboard)
# ==========================================
@web.middleware
async def auth_middleware(request, handler):
    """حماية لوحة التحكم مع السماح للـ Health Check بالمرور"""
    if request.path == '/':
        auth_header = request.headers.get('Authorization')
        expected_auth = f"Basic {base64.b64encode(f'{DASHBOARD_USER}:{DASHBOARD_PASS}'.encode('utf-8')).decode('utf-8')}"
        if not auth_header or auth_header != expected_auth:
            return web.Response(status=401, headers={'WWW-Authenticate': 'Basic realm="Dashboard Login"'})
    return await handler(request)

async def web_dashboard(request):
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            cursor = await db.execute("SELECT status, COUNT(*) FROM queue GROUP BY status")
            stats = dict(await cursor.fetchall())
        html = f"<html><body><h2>Status</h2><p>Pending: {stats.get('pending', 0)}</p></body></html>"
        return web.Response(text=html, content_type='text/html')
    except:
        return web.Response(text="Booting...")

async def metrics_handler(request):
    return web.Response(body=generate_latest(), content_type=CONTENT_TYPE_LATEST)

async def health_check(request):
    """مسار (Health Check) لإبقاء البوت نشطاً في Render"""
    return web.Response(text="OK", status=200)

async def healthz_check(request):
    """فحص متقدم لصحة قاعدة البيانات وعمل البوت"""
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("SELECT 1")
        return web.Response(text="Healthy: Database is reachable", status=200)
    except Exception as e:
        logger.error(f"Healthz check failed: {e}")
        return web.Response(text=f"Unhealthy: {e}", status=503)

async def start_web_server():
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get('/', web_dashboard)
    app.router.add_get('/metrics', metrics_handler)
    app.router.add_get('/health', health_check) # إضافة المسار الصحي
    app.router.add_get('/healthz', healthz_check) # إضافة مسار الفحص المتقدم
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, '0.0.0.0', PORT).start()
    logger.info(f"🌐 Server running on port {PORT} with /health and /healthz endpoints.")

# ==========================================
# 12. حلقة التشغيل الرئيسية (Main Loop)
# ==========================================
async def main():
    if not BOT_TOKEN or not ADMIN_IDS:
        logger.critical("❌ Missing Env Vars!")
        sys.exit(1)
        
    await init_db()
    for i in range(MAX_CONCURRENT_BROWSERS): asyncio.create_task(browser_worker(i + 1))
    asyncio.create_task(system_maintenance_worker())
    asyncio.create_task(daily_report_worker())
    
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Stopped.")
