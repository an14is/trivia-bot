import telebot
from telebot import types
import json
import time
import threading
import os
import sys
import random
import psycopg2
from psycopg2.extras import RealDictCursor
from admin_handlers import process_sub_setting, process_welcome_setting

# --- الإعدادات ---
TOKEN = os.environ.get('BOT_TOKEN')
DATABASE_URL = os.environ.get('DATABASE_URL')
ADMIN_ID = 425366432  # تأكد من تغييره

if not TOKEN:
    print("Error: BOT_TOKEN not found.")
    sys.exit(1)

bot = telebot.TeleBot(TOKEN)
active_games = {}

# --- إدارة قاعدة البيانات ---
def get_db_connection():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def get_setting(key, default=None):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
            row = cur.fetchone()
            if row:
                return row.get('value', default)
            return default
        finally:
            cur.close()
            conn.close()
    except Exception as e:
        print(f"Error getting setting {key}: {e}")
        return default

def set_setting(key, value):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
    conn.commit()
    cur.close()
    conn.close()

def init_user(user):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = %s", (user.id,))
    if not cur.fetchone():
        # إشعار للمطور بدخول مستخدم جديد
        try:
            admin_msg = (
                f"👤 **مستخدم جديد دخل البوت!**\n\n"
                f"الاسم: {user.first_name}\n"
                f"المعرف: @{user.username if user.username else 'لا يوجد'}\n"
                f"الأيدي: `{user.id}`"
            )
            bot.send_message(ADMIN_ID, admin_msg, parse_mode="Markdown")
        except Exception as e:
            print(f"Error sending entry notification: {e}")

    cur.execute("""
        INSERT INTO users (user_id, username, full_name)
        VALUES (%s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE 
        SET username = EXCLUDED.username, full_name = EXCLUDED.full_name
    """, (user.id, user.username, user.first_name))
    conn.commit()
    cur.close()
    conn.close()

def update_score(user_id, points, win=False):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        UPDATE users 
        SET score = score + %s, 
            games_played = games_played + 1,
            wins = wins + %s
        WHERE user_id = %s
    """, (points, 1 if win else 0, user_id))
    conn.commit()
    cur.close()
    conn.close()

# --- تحميل الأسئلة ---
def load_questions(category=None):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            if category and category != "الكل":
                cur.execute("SELECT question, options, answer FROM questions WHERE category = %s", (category,))
            else:
                cur.execute("SELECT question, options, answer FROM questions")
            qs = cur.fetchall()
            return qs
        finally:
            cur.close()
            conn.close()
    except Exception as e:
        print(f"Error loading questions: {e}")
        return []

# --- كلاس إدارة اللعبة ---
class TriviaGame:
    def __init__(self, chat_id, creator_name, creator_id, category="الكل"):
        self.chat_id = chat_id
        self.creator_name = creator_name
        self.creator_id = creator_id
        self.category = category
        self.players = {} # {user_id: {"name": name, "score": 0, "wrong_count": 0, "last_ans_time": 0, "last_status": ""}}
        self.state = "waiting"
        self.current_q = None
        self.round_time = 15
        self.game_questions = []
        self.answered_users = []
        self.max_players = 20
        self.round_start_time = 0

    def start_game_loop(self):
        self.state = "running"
        pool = load_questions(self.category)
        if not pool:
            bot.send_message(self.chat_id, "❌ لا توجد أسئلة في هذا القسم حالياً.")
            if self.chat_id in active_games: del active_games[self.chat_id]
            return

        round_num = 1
        winner = None
        
        while not winner:
            # إذا بقي لاعب واحد فقط، فهو الفائز تلقائياً
            if len(self.players) == 1:
                winner = list(self.players.values())[0]['name']
                break
            elif len(self.players) == 0:
                break

            q = random.choice(pool)
            self.current_q = q
            self.answered_users = []
            self.round_start_time = time.time()
            
            for pid in self.players:
                self.players[pid]['last_status'] = "⏳"
                self.players[pid]['last_ans_time'] = 0

            markup = types.InlineKeyboardMarkup(row_width=1)
            options = q.get('options', [])
            btns = [types.InlineKeyboardButton(str(opt), callback_data=f"ans_{i}") for i, opt in enumerate(options)]
            # Check if any option is long (>20 chars) to force single column
            is_long = any(len(str(opt)) > 20 for opt in options)
            if is_long:
                markup.row_width = 1
            else:
                markup.row_width = 2
            
            random.shuffle(btns)
            markup.add(*btns)
            
            player_list = "\n".join([f"👤 {p['name']}: {p['score']} {p['last_status']} (💔{5-p['wrong_count']})" for p in self.players.values()])
            question_text = q.get('question', 'لا يوجد نص')
            msg_text = f"🎮 **الجولة {round_num}**\n\n**السؤال:** {question_text}\n\n⏱ الوقت: {self.round_time} ثانية\n\n**اللاعبون:**\n{player_list}"
            
            try:
                # Check if chat_id is a real chat ID or an inline_message_id
                is_inline = False
                try:
                    int(self.chat_id)
                except:
                    is_inline = True

                if round_num == 1:
                    if is_inline:
                        # For inline, we must edit the original message since we can't send a new one
                        bot.edit_message_text(msg_text, inline_message_id=self.chat_id, reply_markup=markup, parse_mode="Markdown")
                        self.game_msg = type('obj', (object,), {'message_id': None, 'chat': type('obj', (object,), {'id': self.chat_id})})
                    else:
                        self.game_msg = bot.send_message(self.chat_id, msg_text, reply_markup=markup, parse_mode="Markdown")
                else:
                    if is_inline:
                        bot.edit_message_text(msg_text, inline_message_id=self.chat_id, reply_markup=markup, parse_mode="Markdown")
                    else:
                        try:
                            bot.edit_message_text(msg_text, self.chat_id, self.game_msg.message_id, reply_markup=markup, parse_mode="Markdown")
                        except:
                            self.game_msg = bot.send_message(self.chat_id, msg_text, reply_markup=markup, parse_mode="Markdown")
            except Exception as e:
                print(f"Game Loop Error: {e}")
                if not is_inline:
                    try: self.game_msg = bot.send_message(self.chat_id, msg_text, reply_markup=markup, parse_mode="Markdown")
                    except: pass
            
            time.sleep(self.round_time)
            
            correct_answer = q.get('answer', '')
            res_list = []
            # تحديث النقاط: كل إجابة صحيحة نقطة واحدة
            for pid, pdata in list(self.players.items()):
                status = pdata['last_status'] if pdata['last_status'] in ["✅", "❌"] else "💤"
                if status == "✅":
                    pdata['score'] += 1
                elif status == "💤": 
                    pdata['wrong_count'] += 1
                    pdata['last_status'] = "❌"
                
                # حساب النتيجة المئوية (عدد الإجابات الصحيحة / عدد الجولات حتى الآن) * 100
                total_rounds = round_num
                percentage = (pdata['score'] / total_rounds) * 100 if total_rounds > 0 else 0
                
                time_str = f"({pdata['last_ans_time']:.1f}s)" if pdata['last_ans_time'] > 0 else ""
                
                if pdata['wrong_count'] >= 5:
                    res_list.append(f"🚫 {pdata['name']} (مستبعد)")
                    del self.players[pid]
                else:
                    res_list.append(f"{status} {pdata['name']}: {pdata['score']} ({percentage:.0f}%) {time_str}")
                    if pdata['score'] >= 10: # الفوز عند الوصول لـ 10 إجابات صحيحة
                        winner = pdata['name']

            res_text = f"✅ الإجابة الصحيحة: {correct_answer}\n\n**نتائج الجولة:**\n" + "\n".join(res_list)
            try:
                # التحقق إذا كان chat_id هو معرف رسالة إنلاين
                is_inline = False
                try:
                    int(self.chat_id)
                except:
                    is_inline = True

                if is_inline:
                    bot.edit_message_text(res_text, inline_message_id=self.chat_id, parse_mode="Markdown")
                else:
                    try:
                        bot.edit_message_text(res_text, self.chat_id, self.game_msg.message_id, parse_mode="Markdown")
                    except Exception as e:
                        print(f"Edit result error: {e}")
                        bot.send_message(self.chat_id, res_text, parse_mode="Markdown")
            except Exception as e:
                print(f"General result display error: {e}")
            
            if winner or len(self.players) <= 1: 
                if not winner and len(self.players) == 1:
                    winner = list(self.players.values())[0]['name']
                break
            
            round_num += 1
            time.sleep(3)

        self.end_game(winner if winner else "لا يوجد")

    def end_game(self, winner_name):
        self.state = "finished"
        msg = f"🏆 **انتهت اللعبة!**\n\nالفائز الأول الذي وصل لـ 10 نقاط هو: **{winner_name}** 👑"
        
        # تحديث قاعدة البيانات
        for uid, data in self.players.items():
            try:
                update_score(uid, data['score'], win=(data['name'] == winner_name))
            except Exception as e:
                print(f"Error updating score for {uid}: {e}")
            
        try:
            # التحقق إذا كان chat_id هو معرف رسالة إنلاين
            is_inline = False
            try:
                int(self.chat_id)
            except:
                is_inline = True

            if is_inline:
                bot.edit_message_text(msg, inline_message_id=self.chat_id, parse_mode="Markdown")
            else:
                bot.send_message(self.chat_id, msg, parse_mode="Markdown")
        except Exception as e:
            print(f"Error sending end game message: {e}")
            
        if self.chat_id in active_games: del active_games[self.chat_id]

# --- وظيفة معالجة إضافة السؤال ---
def add_question_handler(message):
    if message.from_user.id != ADMIN_ID: return
    try:
        # التنسيق: القسم | السؤال | ج1,ج2,ج3,ج4 | الجواب_الصحيح
        parts = message.text.split("|")
        if len(parts) < 4:
            raise ValueError("Invalid format")
            
        cat = parts[0].strip()
        q_text = parts[1].strip()
        opts = [o.strip() for o in parts[2].split(",")]
        ans = parts[3].strip()
        
        if ans not in opts:
            bot.reply_to(message, "❌ خطأ: الجواب الصحيح يجب أن يكون أحد الخيارات!")
            return

        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("INSERT INTO questions (category, question, options, answer) VALUES (%s, %s, %s, %s)", (cat, q_text, opts, ans))
        conn.commit()
        cur.close()
        conn.close()
        bot.reply_to(message, f"✅ تم إضافة السؤال بنجاح في قسم: {cat}")
    except Exception as e:
        bot.reply_to(message, "❌ خطأ في التنسيق!\nالمثال:\n`عام | ما هو لون السماء؟ | ازرق,احمر,اخضر | ازرق`", parse_mode="Markdown")

# --- الأوامر ---
@bot.message_handler(commands=['add_q'])
def add_question_cmd(message):
    if message.from_user.id != ADMIN_ID: return
    msg = bot.reply_to(message, "📝 يرجى إرسال السؤال بالتنسيق التالي:\n\n`القسم | السؤال | ج1,ج2,ج3,ج4 | الجواب_الصحيح`", parse_mode="Markdown")
    bot.register_next_step_handler(msg, add_question_handler)

def handle_game_start_deep_link(message, cat):
    chat_id = message.chat.id
    user = message.from_user
    if chat_id in active_games:
        bot.send_message(chat_id, "⚠️ هناك لعبة جارية بالفعل في هذه الدردشة!")
        return
    
    game_id = "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ23456789", k=8))
    game = TriviaGame(chat_id, user.first_name, user.id, cat)
    game.id = game_id
    active_games[chat_id] = game
    
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("🎯 انضم للعبة", callback_data="join_game"),
        types.InlineKeyboardButton("🚀 بدء اللعبة", callback_data="start_now")
    )
    
    msg_text = (
        f"🎮 **لعبة Battle Royale جديدة!**\n\n"
        f"🆔 معرف اللعبة: `{game_id}`\n"
        f"👤 المنشئ: {user.first_name}\n"
        f"🎯 نوع الأسئلة: 🏎 {cat}\n\n"
        f"👥 اللاعبون: 0/15"
    )
    
    bot.send_message(chat_id, msg_text, reply_markup=markup, parse_mode="Markdown")

@bot.message_handler(func=lambda message: message.text and message.text.startswith("/start game_"))
def handle_direct_start_game(message):
    param = message.text.split(" ", 1)[1]
    cat = param.replace("game_", "")
    if cat == "game": cat = "الكل"
    
    if message.chat.type == 'private':
        bot.send_message(message.chat.id, "🚀 للانضمام للعبة أو بدئها مع أصدقائك، يرجى إضافة البوت لمجموعة أو قناة أولاً!")
    else:
        handle_game_start_deep_link(message, cat)
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except:
            pass

@bot.message_handler(commands=['start'])
def send_welcome(message):
    init_user(message.from_user)
    
    # التحقق من الاشتراك الإجباري
    channel = get_setting('mandatory_channel', '')
    if channel and channel.startswith('@'):
        try:
            status = bot.get_chat_member(channel, message.from_user.id).status
            if status not in ['administrator', 'creator', 'member']:
                markup = types.InlineKeyboardMarkup()
                markup.add(types.InlineKeyboardButton("📢 اشترك هنا", url=f"https://t.me/{channel[1:]}"))
                markup.add(types.InlineKeyboardButton("✅ تم الاشتراك", callback_data="check_subs"))
                bot.send_message(message.chat.id, f"⚠️ يجب عليك الاشتراك في القناة {channel} أولاً لتتمكن من استخدام البوت!", reply_markup=markup)
                return
        except: pass

    # Dealing with deep linking (?start=game)
    if message.text and " " in message.text:
        param = message.text.split(" ", 1)[1]
        
        # Handle startgroup from link in group
        if param.startswith("game"):
            cat = param.replace("game_", "")
            if cat == "game": cat = "الكل"
            
            # التحقق من الاشتراك الإجباري أولاً (فقط في الخاص)
            if message.chat.type == 'private':
                channel = get_setting('mandatory_channel', '')
                if channel and channel.startswith('@'):
                    try:
                        status = bot.get_chat_member(channel, message.from_user.id).status
                        if status not in ['administrator', 'creator', 'member']:
                            markup = types.InlineKeyboardMarkup()
                            markup.add(types.InlineKeyboardButton("📢 اشترك هنا", url=f"https://t.me/{channel[1:]}"))
                            markup.add(types.InlineKeyboardButton("✅ تم الاشتراك", callback_data="check_subs"))
                            bot.send_message(message.chat.id, f"⚠️ يجب عليك الاشتراك في القناة {channel} أولاً لتتمكن من استخدام البوت!", reply_markup=markup)
                            return
                    except: pass
                bot.send_message(message.chat.id, "🚀 للانضمام للعبة أو بدئها مع أصدقائك، يرجى إضافة البوت لمجموعة أو قناة أولاً!")
            else:
                handle_game_start_deep_link(message, cat)
                try:
                    bot.delete_message(message.chat.id, message.message_id)
                except:
                    pass
                return
        elif param == "check":
            # For checking subscription status
            send_welcome(message)
            return

    markup = types.InlineKeyboardMarkup(row_width=2)
    # Sharing button to invite friends/groups/channels
    markup.add(
        types.InlineKeyboardButton("🚀 بدء لعبة هنا", callback_data="main_start")
    )
    markup.add(
        types.InlineKeyboardButton("📊 إحصائياتي", callback_data="my_stats"),
        types.InlineKeyboardButton("🏆 لوحة الصدارة", callback_data="leaderboard")
    )
    markup.add(
        types.InlineKeyboardButton("📜 التعليمات", callback_data="help_info")
    )
    markup.add(
        types.InlineKeyboardButton("💰 الدعم المالي", url="https://t.me/aerifbot")
    )
    markup.add(
        types.InlineKeyboardButton("👨‍💻 المطور", url="https://t.me/aerifbot")
    )
    if message.from_user.id == ADMIN_ID:
        markup.add(types.InlineKeyboardButton("⚙️ تحكم الإدمن", callback_data="admin_panel"))
    
    # Fetch user data from DB
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT score, wins FROM users WHERE user_id = %s", (message.from_user.id,))
        user_data = cur.fetchone()
        
        # جلب الأقسام الموجودة فعلياً في قاعدة البيانات
        cur.execute("SELECT DISTINCT category FROM questions")
        db_categories = cur.fetchall()
        
        # جلب عدد المستخدمين الكلي
        cur.execute("SELECT COUNT(*) as total FROM users")
        total_users = cur.fetchone()['total']
    except Exception as e:
        print(f"DB Error fetching data: {e}")
        user_data = None
        db_categories = []
        total_users = 0
    finally:
        cur.close()
        conn.close()
    
    cat_list_text = ""
    if db_categories:
        for cat_row in db_categories:
            cat_name = cat_row['category']
            cat_list_text += f"• `/start game_{cat_name}` - قسم {cat_name} 📂\n"
    else:
        cat_list_text = "• لا توجد أقسام مضافة حالياً."

    score = 0
    if user_data:
        score = user_data.get('score', 0)
    
    rank = "مبتدئ"
    if score > 100: rank = "محترف"
    elif score > 50: rank = "متوسط"

    welcome_text = (
        f"🎮 مرحباً اللاعب {message.from_user.first_name}\n\n"
        f"أهلاً بك في Battle Royale Trivia!\n\n"
        f"👤 عدد مستخدمي البوت: {total_users}\n"
        f"🏆 اختبر معرفتك وتحدى الآخرين\n"
        f"⚡ اختبر معرفتك واربح النقاط\n"
        f"🔥 كن آخر من يبقى لتفوز!\n\n"
        f"💰 رصيدك: {score}\n"
        f"🏅 رتبتك: {rank}\n\n"
        f"🚀 **رموز الأقسام للبدء السريع:**\n"
        f"{cat_list_text}"
    )
    
    bot.send_message(message.chat.id, welcome_text, reply_markup=markup, parse_mode="Markdown")

@bot.inline_handler(func=lambda query: query.query.startswith("start_game_"))
def query_text_start(inline_query):
    try:
        cat = inline_query.query.replace("start_game_", "")
        
        game_id = "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ23456789", k=8))
        msg_text = (
            f"🎮 **لعبة Battle Royale جديدة!**\n\n"
            f"🆔 معرف اللعبة: `{game_id}`\n"
            f"👤 المنشئ: {inline_query.from_user.first_name}\n"
            f"🎯 نوع الأسئلة: {cat}\n\n"
            f"👥 عدد اللاعبين: 0/15"
        )
        
        # استخدام المعرف الجديد للبوت
        bot_username = "aerifbot"
        start_link = f"t.me/{bot_username}?startgroup=game_{cat}"

        r = types.InlineQueryResultArticle(
            '1', f'🏁 بدء معركة: {cat}',
            types.InputTextMessageContent(msg_text, parse_mode="Markdown"),
            reply_markup=types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton(f"🎯 انضم للعبة", callback_data=f"join_game_{cat}")
            ),
            description=f"إرسال دعوة لبدء تحدي في قسم {cat}"
        )
        bot.answer_inline_query(inline_query.id, [r], cache_time=1)
    except Exception as e:
        print(f"Inline start error: {e}")

@bot.callback_query_handler(func=lambda call: True)
def handle_query(call):
    user = call.from_user
    init_user(user)
    # محاولة الحصول على chat_id من مصادر مختلفة
    chat_id = None
    if call.message:
        chat_id = call.message.chat.id
    elif call.inline_message_id:
        chat_id = call.inline_message_id

    if call.data == "main_start":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT category FROM questions")
        categories = cur.fetchall()
        cur.close()
        conn.close()
        
        markup = types.InlineKeyboardMarkup(row_width=2)
        for cat_row in categories:
            cat_name = cat_row['category']
            markup.add(types.InlineKeyboardButton(f"{cat_name} 📂", callback_data=f"selcat_{cat_name}"))
        
        markup.add(types.InlineKeyboardButton("رجوع 🔙", callback_data="back_home"))
        bot.edit_message_text("اختر قسم الأسئلة للبدء:", chat_id, call.message.message_id, reply_markup=markup)

    elif call.data.startswith("selcat_"):
        cat = call.data.split("_", 1)[1]
        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton("🚀 بدء اللعبة هنا", callback_data=f"cat_{cat}"),
            types.InlineKeyboardButton("📤 إرسال دعوة لمجموعة/قناة", switch_inline_query=f"start_game_{cat}"),
            types.InlineKeyboardButton("رجوع 🔙", callback_data="main_start")
        )
        bot.edit_message_text(f"قسم الأسئلة المختارة: **{cat}**\n\nأين تريد اللعب؟", chat_id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")

    elif call.data == "help_info":
        help_text = (
            "📜 **دليل استخدام بوت Battle Royale Trivia**\n\n"
            "🎮 **كيفية اللعب:**\n"
            "1️⃣ ابدأ اللعبة في مجموعة أو قناة.\n"
            "2️⃣ انضم للعبة عبر الضغط على زر '🎯 انضم للعبة'.\n"
            "3️⃣ انتظر المنشئ ليبدأ اللعبة أو اضغط '🚀 بدء اللعبة'.\n"
            "4️⃣ أجب على الأسئلة بسرعة! لديك 15 ثانية لكل سؤال.\n\n"
            "🏆 **نظام الفوز:**\n"
            "• أول لاعب يصل إلى **10 نقاط** يفوز بالمعركة.\n"
            "• إذا تم إقصاء الجميع وبقيت وحدك، تفوز تلقائياً.\n\n"
            "⚠️ **نظام الإقصاء:**\n"
            "• لديك **5 أرواح** فقط (💔). كل إجابة خاطئة أو تجاهل للسؤال ينقص من أرواحك.\n"
            "• عند نفاد الأرواح، يتم استبعادك من الجولة.\n\n"
            "📊 **الأقسام المتاحة:**\n"
            "تتغير الأقسام حسب ما يضيفه الإدمن، يمكنك رؤيتها في القائمة الرئيسية.\n\n"
            "💡 **نصيحة:** السرعة في الإجابة تظهر في لوحة النتائج!"
        )
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("رجوع 🔙", callback_data="back_home"))
        try:
            bot.edit_message_text(help_text, chat_id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")
        except:
            bot.send_message(chat_id, help_text, reply_markup=markup, parse_mode="Markdown")

    elif call.data == "back_home":
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("🚀 بدء لعبة", callback_data="main_start"),
            types.InlineKeyboardButton("📊 إحصائياتي", callback_data="my_stats")
        )
        markup.add(
            types.InlineKeyboardButton("🏆 لوحة الصدارة", callback_data="leaderboard"),
            types.InlineKeyboardButton("⚙️ تحكم الإدمن", callback_data="admin_panel")
        )
        bot.edit_message_text(f"👋 مرحباً بك مجدداً في **Battle Royale Trivia**!\n\nأقوى نظام مسابقات بنظام الإقصاء. اختر القسم المفضل لديك وتحدى العالم!", chat_id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")

    elif call.data.startswith("cat_"):
        cat = call.data.split("_")[1]
        if chat_id in active_games:
            bot.answer_callback_query(call.id, "⚠️ هناك لعبة جارية بالفعل!")
            return
        
        game = TriviaGame(chat_id, user.first_name, user.id, cat)
        active_games[chat_id] = game
        
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🎮 انضمام", callback_data="join_game"))
        markup.add(types.InlineKeyboardButton("🚀 بدء اللعبة", callback_data="start_now"))
        
        bot.send_message(chat_id, f"⚔️ **بدأت معركة Battle Royale جديدة!**\n👤 المنظم: {user.first_name}\n📂 القسم: {cat}\n\nانضموا الآن للتحدي!", reply_markup=markup, parse_mode="Markdown")
        bot.answer_callback_query(call.id)

    elif call.data == "start_now":
        if chat_id not in active_games:
            bot.answer_callback_query(call.id, "⚠️ لا توجد لعبة نشطة هنا!")
            return
        
        game = active_games[chat_id]
        # التحقق من المنشئ (id المنشئ)
        if user.id != game.creator_id:
            bot.answer_callback_query(call.id, "🚫 هذا الزر للمنظم فقط!", show_alert=True)
            return
        
        # السماح بالبدء بلاعب واحد للتجربة، ويفضل 2 في المجموعات
        if len(game.players) < 1:
            bot.answer_callback_query(call.id, "⚠️ يجب انضمام لاعب واحد على الأقل!", show_alert=True)
            return
        
        bot.answer_callback_query(call.id, "🚀 تبدأ اللعبة الآن!")
        threading.Thread(target=game.start_game_loop).start()

    elif call.data.startswith("join_game"):
        # الحصول على البيانات الأساسية من الضغطة
        user = call.from_user
        
        # التحقق إذا كانت البيانات تحتوي على قسم (من دعوة Inline)
        cat = "الكل"
        if "_" in call.data:
            parts = call.data.split("_")
            if len(parts) >= 3: # join_game_{category}
                cat = "_".join(parts[2:])
        
        # في رسائل الـ Inline، call.message يكون None
        # سنستخدم inline_message_id كمعرف فريد للعبة في حال عدم وجود chat_id
        game_key = chat_id
        
        if not game_key:
            bot.answer_callback_query(call.id, "❌ خطأ في التعرف على المحادثة.", show_alert=True)
            return

        # إذا لم يكن هناك لعبة جارية في هذه الدردشة، ننشئ واحدة تلقائياً
        if game_key not in active_games:
            game = TriviaGame(game_key, user.first_name, user.id, cat)
            active_games[game_key] = game
        
        game = active_games[game_key]
        if game.state == "running":
            bot.answer_callback_query(call.id, "⚠️ اللعبة بدأت بالفعل!", show_alert=True)
            return

        if len(game.players) >= 15:
            bot.answer_callback_query(call.id, "🚫 عذراً، اكتمل عدد اللاعبين (15)!", show_alert=True)
            return
        
        if user.id not in game.players:
            order = len(game.players) + 1
            game.players[user.id] = {"name": user.first_name, "score": 0, "wrong_count": 0, "last_ans_time": 0, "last_status": "⏳", "order": order}
            
            markup = types.InlineKeyboardMarkup(row_width=1)
            markup.add(
                types.InlineKeyboardButton("🎯 انضم للعبة", callback_data=f"join_game_{game.category}"),
                types.InlineKeyboardButton("🚀 بدء اللعبة", callback_data="start_now")
            )
            
            msg_text = (
                f"🎮 **لعبة Battle Royale جديدة!**\n\n"
                f"🆔 معرف اللعبة: `{getattr(game, 'id', 'جديدة')}`\n"
                f"👤 المنشئ: {game.creator_name}\n"
                f"🎯 نوع الأسئلة: {game.category}\n\n"
                f"👥 اللاعبون: {len(game.players)}/15"
            )
            
            # محاولة التحديث باستخدام الطريقتين
            updated = False
            if call.message:
                try:
                    bot.edit_message_text(msg_text, call.message.chat.id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")
                    updated = True
                except: pass
            
            if not updated and call.inline_message_id:
                try:
                    bot.edit_message_text(msg_text, inline_message_id=call.inline_message_id, reply_markup=markup, parse_mode="Markdown")
                except: pass
            
            bot.answer_callback_query(call.id, f"✅ تم انضمامك! ترتيبك: {order}")
        else:
            bot.answer_callback_query(call.id, "⚠️ أنت منضم بالفعل.")

    elif call.data.startswith("ans_"):
        if chat_id not in active_games: return
        game = active_games[chat_id]
        if game.state != "running" or user.id in game.answered_users:
            try: bot.answer_callback_query(call.id)
            except: pass
            return
        
        if user.id not in game.players:
            try: bot.answer_callback_query(call.id, "🚫 يجب الانضمام أولاً!", show_alert=True)
            except: pass
            return

        ans_index = int(call.data.split("_")[1])
        selected_ans = game.current_q['options'][ans_index]
        game.answered_users.append(user.id)
        
    # حساب وقت الإجابة
        ans_time = time.time() - game.round_start_time
        game.players[user.id]['last_ans_time'] = ans_time
        
        if selected_ans == game.current_q['answer']:
            game.players[user.id]['score'] += 1
            game.players[user.id]['last_status'] = "✅"
            try: bot.answer_callback_query(call.id, f"✅ صح! (+1) الوقت: {ans_time:.1f}s")
            except: pass
        else:
            game.players[user.id]['wrong_count'] += 1
            game.players[user.id]['last_status'] = "❌"
            if game.players[user.id]['wrong_count'] >= 5:
                p_name = game.players[user.id]['name']
                # لا نحذف اللاعب فوراً من القائمة ليتم إقصاؤه في نهاية الجولة بشكل صحيح
                # سيتم معالجة الحذف في start_game_loop
                try: 
                    bot.answer_callback_query(call.id, "❌ تم إقصاؤك بسبب 5 إجابات خاطئة!", show_alert=True)
                except: pass
            else:
                try: bot.answer_callback_query(call.id, f"❌ خطأ! ({game.players[user.id]['wrong_count']}/5)")
                except: pass

    elif call.data == "my_stats":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT score, games_played, wins FROM users WHERE user_id = %s", (user.id,))
        u = cur.fetchone()
        cur.close()
        conn.close()
        if u:
            text = f"📊 **إحصائياتك:**\n\n💰 النقاط: {u['score']}\n🎮 ألعاب: {u['games_played']}\n🏆 فوز: {u['wins']}"
        else:
            text = "❌ لم يتم العثور على بياناتك."
        bot.send_message(chat_id, text, parse_mode="Markdown")

    elif call.data == "leaderboard":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT full_name, score FROM users ORDER BY score DESC LIMIT 10")
        top = cur.fetchall()
        cur.close()
        conn.close()
        text = "🏆 **لوحة الصدارة (أفضل 10):**\n\n"
        for i, r in enumerate(top):
            text += f"{i+1}. {r['full_name']} - {r['score']} نقطة\n"
        bot.send_message(chat_id, text, parse_mode="Markdown")

    elif call.data == "admin_panel":
        if user.id != ADMIN_ID:
            bot.answer_callback_query(call.id, "🚫 خاص للمطور فقط!", show_alert=True)
            return
        
        markup = types.InlineKeyboardMarkup(row_width=1)
        markup.add(
            types.InlineKeyboardButton("➕ إضافة سؤال", callback_data="adm_add_q"),
            types.InlineKeyboardButton("❌ حذف سؤال", callback_data="adm_del_q"),
            types.InlineKeyboardButton("🗑️ حذف قسم بالكامل", callback_data="adm_del_cat"),
            types.InlineKeyboardButton("📢 اشتراك إجباري", callback_data="adm_subs"),
            types.InlineKeyboardButton("✍️ تعديل الترحيب", callback_data="adm_welcome"),
            types.InlineKeyboardButton("🔙 رجوع", callback_data="back_home")
        )
        bot.edit_message_text("⚙️ **لوحة التحكم المتقدمة:**", chat_id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")

    elif call.data == "adm_del_cat":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT category FROM questions")
        categories = cur.fetchall()
        cur.close()
        conn.close()
        
        markup = types.InlineKeyboardMarkup(row_width=2)
        for cat_row in categories:
            cat_name = cat_row['category']
            markup.add(types.InlineKeyboardButton(f"❌ {cat_name}", callback_data=f"confirm_del_cat_{cat_name}"))
        
        markup.add(types.InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel"))
        bot.edit_message_text("⚠️ **اختر القسم الذي تريد حذفه بالكامل:**", chat_id, call.message.message_id, reply_markup=markup)

    elif call.data.startswith("confirm_del_cat_"):
        cat = call.data.replace("confirm_del_cat_", "")
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM questions WHERE category = %s", (cat,))
        conn.commit()
        count = cur.rowcount
        cur.close()
        conn.close()
        bot.answer_callback_query(call.id, f"✅ تم حذف القسم '{cat}' وحذف {count} سؤال.", show_alert=True)
        # العودة للوحة الإدارة بعد الحذف
        call.data = "admin_panel"
        handle_query(call)

    elif call.data == "adm_subs":
        msg = bot.send_message(chat_id, "📢 **إدارة الاشتراك الإجباري:**\n\nأرسل معرف القناة الآن (مثال: @YourChannel)\nأو أرسل `تعطيل` لإلغاء الاشتراك الإجباري.", parse_mode="Markdown")
        bot.register_next_step_handler(msg, lambda m: process_sub_setting(m, bot, set_setting))

    elif call.data == "adm_welcome":
        msg = bot.send_message(chat_id, "✍️ **تعديل رسالة الترحيب:**\n\nأرسل نص الترحيب الجديد الآن.\nيمكنك استخدام `{name}` لوضع اسم المستخدم.", parse_mode="Markdown")
        bot.register_next_step_handler(msg, lambda m: process_welcome_setting(m, bot, set_setting))

    elif call.data == "check_subs":
        # Redirect user to start with a check parameter to trigger verification
        bot.answer_callback_query(call.id, "🔄 يتم التحقق...")
        bot.send_message(chat_id, "تم التحقق، اضغط على الرابط مرة أخرى للبدء!")

    elif call.data == "adm_add_q":
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, "لإضافة سؤال، أرسل بالصيغة التالية:\n`/add_q القسم | السؤال | ج1,ج2,ج3,ج4 | الجواب_الصحيح`", parse_mode="Markdown")

    elif call.data == "adm_del_q":
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, "لحذف سؤال، استخدم الأمر `/del_q` متبوعاً بنص السؤال (أو جزء منه).")

@bot.message_handler(commands=['del_q'])
def del_question_cmd(message):
    if message.from_user.id != ADMIN_ID: return
    try:
        search_term = message.text.split(" ", 1)[1].strip()
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM questions WHERE question ILIKE %s", (f"%{search_term}%",))
        conn.commit()
        deleted_count = cur.rowcount
        cur.close()
        conn.close()
        if deleted_count > 0:
            bot.reply_to(message, f"✅ تم حذف {deleted_count} سؤال بنجاح!")
        else:
            bot.reply_to(message, "❌ لم يتم العثور على أسئلة بهذا النص.")
    except:
        bot.reply_to(message, "❌ استخدم الأمر كالتالي: `/del_q نص السؤال`", parse_mode="Markdown")

while True:
    try:
        print("Advanced Trivia Bot Started...")
        bot.infinity_polling(timeout=10, long_polling_timeout=5)
    except Exception as e:
        print(f"Bot crashed with error: {e}. Restarting in 5 seconds...")
        time.sleep(5)
