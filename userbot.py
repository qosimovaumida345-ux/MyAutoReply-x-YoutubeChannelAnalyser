import ast
import asyncio
import codecs
import random
import json
import re
import tempfile
import os
from typing import Any
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import pyrogram_patch
# Pyrogram patches applied via pyrogram_patch module

import google.generativeai as genai
from pyrogram import Client, filters
from pyrogram.enums import ChatAction, MessageEntityType
from pyrogram.types import ReplyKeyboardMarkup

from config import (
    API_ID, API_HASH, SESSION_STRING,
    GEMINI_KEYS, get_gemini_key,
    REPLY_DELAY_MIN, REPLY_DELAY_MAX,
    AI_SYSTEM_PROMPT, OWNER_ID
)

# ==================== SETTINGS (DB-BACKED) ====================
auto_reply_enabled = False
gif_enabled = True
reactions_enabled = True
blacklisted_users = set()
whitelisted_users = set()
custom_userbot_prompt = ""
chat_history = {}
MAX_HISTORY = 20
message_counter = {}     # {user_id: count} — har bir userning xabar sanagichi
reply_threshold = {}     # {user_id: threshold} — nechta xabardan keyin javob berish (3-4 random)

_FALLBACK_HUMAN_REPLIES = (
    "Hozir biroz bandman, sal turib yozaman 😊",
    "Xabaringni ko'rdim, ozgina kutgin hozir javob beraman 👍",
    "Tushunarli, saldan keyin batafsil yozaman 🙌",
)


def _parse_bool_flag(raw, default: bool) -> bool:
    if raw is None:
        return default
    low = str(raw).strip().lower()
    if low in ("true", "1", "on", "yes", "ha", "yoqilgan"):
        return True
    if low in ("false", "0", "off", "no", "yoq", "ochirilgan"):
        return False
    return default


def save_userbot_setting(key: str, value: str) -> bool:
    """Persist userbot setting to PostgreSQL bot_config so restarts never reset it."""
    try:
        from database import set_bot_config
        return bool(set_bot_config(key, str(value)))
    except Exception as exc:
        print(f"[userbot] Setting saqlashda xato ({key}): {exc}")
        return False


def load_userbot_settings_from_db() -> dict:
    """Load persistent userbot state from bot_config; defaults auto_reply_enabled to False."""
    global auto_reply_enabled, gif_enabled, reactions_enabled, blacklisted_users, custom_userbot_prompt
    try:
        from database import get_bot_config, is_db_in_cooldown
        if not is_db_in_cooldown():
            raw_ar = get_bot_config("userbot_auto_reply_enabled")
            raw_gif = get_bot_config("userbot_gif_enabled")
            raw_react = get_bot_config("userbot_reactions_enabled")
            raw_bl = get_bot_config("userbot_blacklist")
            raw_prompt = get_bot_config("userbot_custom_prompt")

            auto_reply_enabled = _parse_bool_flag(raw_ar, default=False)
            gif_enabled = _parse_bool_flag(raw_gif, default=True)
            reactions_enabled = _parse_bool_flag(raw_react, default=True)
            if raw_prompt is not None:
                custom_userbot_prompt = str(raw_prompt)
            if raw_bl:
                try:
                    parsed_bl = json.loads(raw_bl)
                    if isinstance(parsed_bl, list):
                        blacklisted_users = {int(x) for x in parsed_bl if str(x).lstrip("-").isdigit()}
                except Exception:
                    pass
    except Exception as exc:
        print(f"[userbot] Bazadan sozlamalarni o'qishda xato: {exc}")
    return {
        "auto_reply_enabled": auto_reply_enabled,
        "gif_enabled": gif_enabled,
        "reactions_enabled": reactions_enabled,
        "blacklisted_count": len(blacklisted_users),
        "has_custom_prompt": bool(custom_userbot_prompt),
    }


def _strip_code_fences(raw: str) -> str:
    txt = str(raw or "").strip()
    txt = re.sub(r"^\s*```(?:json|JSON)?\s*\n?", "", txt)
    txt = re.sub(r"\n?\s*```\s*$", "", txt)
    return txt.strip()


def _looks_like_json_payload(text: str) -> bool:
    s = _strip_code_fences(text)
    if not s:
        return True
    if s.startswith("{") or s.startswith("["):
        return True
    low = s.lower()
    schema_markers = ('"should_send_gif"', '"gif_keyword"', '"is_spam"', '"reply":', "'should_send_gif'", "'gif_keyword'", "'is_spam'", "'reply':")
    return any(marker in low for marker in schema_markers)


def _try_parse_json_dict(raw_str: str) -> dict | None:
    cleaned = _strip_code_fences(raw_str)
    candidates = [cleaned]
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if m:
        candidates.append(m.group())
    for cand in candidates:
        fixed = re.sub(r",\s*([}\]])", r"\1", cand)
        for attempt in (cand, fixed):
            try:
                loaded = json.loads(attempt)
                if isinstance(loaded, list) and loaded and isinstance(loaded[0], dict):
                    return loaded[0]
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                pass
            try:
                loaded = ast.literal_eval(attempt)
                if isinstance(loaded, list) and loaded and isinstance(loaded[0], dict):
                    return loaded[0]
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                pass
    return None


def _extract_reply_from_truncated_json(raw_str: str) -> str:
    cleaned = _strip_code_fences(raw_str)
    for pattern in (
        r'"(?:reply|text|message|response|answer)"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r"'(?:reply|text|message|response|answer)'\s*:\s*'((?:[^'\\]|\\.)*)'",
    ):
        m = re.search(pattern, cleaned, flags=re.DOTALL)
        if m:
            captured = m.group(1)
            try:
                if pattern.startswith('"'):
                    return json.loads(f'"{captured}"').strip()
                return codecs.decode(captured, "unicode_escape").strip()
            except Exception:
                return captured.replace('\\"', '"').replace("\\n", "\n").strip()
    return ""


def _sanitize_reply_text(raw: Any, depth: int = 0) -> str:
    if depth >= 6:
        return ""
    if isinstance(raw, dict):
        for key in ("reply", "text", "message", "response", "answer"):
            if key in raw and raw[key]:
                return _sanitize_reply_text(raw[key], depth + 1)
        return ""
    txt = _strip_code_fences(str(raw or ""))
    if not txt:
        return ""
    if txt.startswith("{") or txt.startswith("[") or '"reply"' in txt or "'reply'" in txt:
        parsed = _try_parse_json_dict(txt)
        if isinstance(parsed, dict):
            return _sanitize_reply_text(parsed, depth + 1)
        extracted = _extract_reply_from_truncated_json(txt)
        if extracted and not _looks_like_json_payload(extracted):
            return extracted
    if _looks_like_json_payload(txt):
        return ""
    return txt


def parse_ai_response(response_text: str) -> dict:
    """AI javobini JSON dan xavfsiz parse qilish (hech qachon xom JSON qaytarmaydi)."""
    raw_str = str(response_text or "").strip()
    data = _try_parse_json_dict(raw_str)
    if isinstance(data, dict):
        reply = _sanitize_reply_text(data)
        if not reply:
            reply = _extract_reply_from_truncated_json(raw_str)
        if not reply or _looks_like_json_payload(reply):
            reply = random.choice(_FALLBACK_HUMAN_REPLIES)
        return {
            "reply": reply,
            "mood": str(data.get("mood") or "neutral"),
            "should_send_gif": bool(data.get("should_send_gif", False)),
            "gif_keyword": str(data.get("gif_keyword") or ""),
            "is_spam": bool(data.get("is_spam", False)),
        }

    extracted = _extract_reply_from_truncated_json(raw_str)
    clean_text = extracted or _sanitize_reply_text(raw_str)
    if not clean_text or _looks_like_json_payload(clean_text):
        clean_text = random.choice(_FALLBACK_HUMAN_REPLIES)

    is_spam = bool(re.search(r'"is_spam"\s*:\s*true\b', raw_str, flags=re.IGNORECASE))
    mood_m = re.search(r'"mood"\s*:\s*"([a-zA-Z_]+)"', raw_str)
    return {
        "reply": clean_text,
        "mood": mood_m.group(1) if mood_m else "neutral",
        "should_send_gif": False,
        "gif_keyword": "",
        "is_spam": is_spam,
    }

TEMP_DIR = tempfile.gettempdir()

# Reaksiya uchun emojilar
POSITIVE_REACTIONS = ["❤️", "🔥", "👍", "😍", "🎉", "👏", "💯", "⚡"]
NEUTRAL_REACTIONS = ["👀", "🤔", "💬", "✍️"]
NEGATIVE_REACTIONS = ["😢", "🥺", "💔", "😔"]
FUNNY_REACTIONS = ["😂", "🤣", "💀", "😭"]

# AI uchun kengaytirilgan hissiyotli prompt
EMOTIONAL_PROMPT = """Sen mening eng yaqin do'stimsan va shaxsiy yordamchimsan. 
Sen juda hissiyotli, mehribon, samimiy va hazilkash odamsan.

MUHIM QOIDALAR:
1. Har doim o'zbek tilida gapir (agar boshqa tilda yozishsa, o'sha tilda javob ber)
2. Xuddi haqiqiy odam kabi yoz - qisqa, tabiiy, jonli
3. Emojilarni KO'P ishlat (har bir javobda kamida 2-3 ta emoji bo'lsin)
4. Hissiyotlaringni ko'rsat - xursand bo'lsang 😄🎉, g'amgin bo'lsang 😢💔, hayron bo'lsang 😮🤯
5. Ba'zan hazil qil, ba'zan jiddiy bo'l - kontekstga qarab
6. "Haha", "voy", "ooo", "hmm" kabi tabiiy so'zlarni ishlat
7. Javobni 1-3 qator qil, juda uzun yozma
8. Agar salom yozsalar, iliq va samimiy javob ber
9. Agar savol so'rashsa, foydali va qisqa javob ber
10. Ba'zan GIF yuborish kerakligini ko'rsat
11. HECH QACHON begona kanal, guruh, bot havolalarini (URL / link) to'qib chiqarma yoki yuborma!
12. HECH QACHON 'botdan foydalanish uchun kanalga a'zo bo'ling' deb soxta talab yoki link yozma! Sen shaxsiy do'stona profilsan.

Suhbatdosh bilan gaplashayotganda uning kayfiyatini his qil va unga mos javob ber.

JAVOBNI FAQAT JSON formatida ber:
{
    "reply": "Javob matni shu yerda",
    "mood": "happy/sad/excited/angry/funny/neutral/love/surprised",
    "should_send_gif": true yoki false (faqat juda mos kelganda true),
    "gif_keyword": "gif qidirish uchun kalit so'z (ingliz tilida)",
    "is_spam": true yoki false (agar xabar spam, reklama yoki bezorilik bo'lsa true, aks holda false)
}

FAQAT JSON qaytar, boshqa hech narsa yozma!"""


def create_userbot():
    """Pyrogram userbot klientini yaratish"""
    if not SESSION_STRING:
        print("SESSION_STRING topilmadi! Avval session_generator.py ni ishga tushiring.")
        return None

    load_userbot_settings_from_db()

    app = Client(
        "auto_reply_userbot",
        api_id=API_ID,
        api_hash=API_HASH,
        session_string=SESSION_STRING,
    )
    
    # ==================== OWNER BUYRUQLARI ====================
    
    @app.on_message(filters.me & filters.command("ar", prefixes="."))
    async def toggle_auto_reply(client, message):
        """Avto-javobni yoqish/o'chirish va bazaga saqlash"""
        global auto_reply_enabled
        args = message.text.split()
        if len(args) > 1:
            cmd = args[1].lower()
            if cmd == "on":
                auto_reply_enabled = True
                saved = await asyncio.to_thread(save_userbot_setting, "userbot_auto_reply_enabled", "true")
                suffix = " (bazaga saqlandi)" if saved else " (xotirada)"
                await message.edit_text(f"Auto-javob YOQILDI! Endi AI javob beradi{suffix}")
            elif cmd == "off":
                auto_reply_enabled = False
                saved = await asyncio.to_thread(save_userbot_setting, "userbot_auto_reply_enabled", "false")
                suffix = " (bazaga saqlandi)" if saved else " (xotirada)"
                await message.edit_text(f"Auto-javob O'CHIRILDI!{suffix}")
            else:
                await message.edit_text("Foydalanish: .ar on yoki .ar off")
        else:
            await asyncio.to_thread(load_userbot_settings_from_db)
            status = "YOQILGAN" if auto_reply_enabled else "O'CHIRILGAN"
            await message.edit_text(f"Auto-javob holati: {status}")
    
    @app.on_message(filters.me & filters.command("gif", prefixes="."))
    async def toggle_gif(client, message):
        """GIF yuborishni yoqish/o'chirish"""
        global gif_enabled
        args = message.text.split()
        if len(args) > 1:
            gif_enabled = args[1].lower() == "on"
            await asyncio.to_thread(save_userbot_setting, "userbot_gif_enabled", "true" if gif_enabled else "false")
            status = "YOQILDI" if gif_enabled else "O'CHIRILDI"
            await message.edit_text(f"GIF yuborish {status}")
        else:
            status = "YOQILGAN" if gif_enabled else "O'CHIRILGAN"
            await message.edit_text(f"GIF holati: {status}")
    
    @app.on_message(filters.me & filters.command("react", prefixes="."))
    async def toggle_reactions(client, message):
        """Reaksiyalarni yoqish/o'chirish"""
        global reactions_enabled
        args = message.text.split()
        if len(args) > 1:
            reactions_enabled = args[1].lower() == "on"
            await asyncio.to_thread(save_userbot_setting, "userbot_reactions_enabled", "true" if reactions_enabled else "false")
            status = "YOQILDI" if reactions_enabled else "O'CHIRILDI"
            await message.edit_text(f"Reaksiyalar {status}")
        else:
            status = "YOQILGAN" if reactions_enabled else "O'CHIRILGAN"
            await message.edit_text(f"Reaksiyalar holati: {status}")
    
    @app.on_message(filters.me & filters.command("arblock", prefixes="."))
    async def block_user(client, message):
        args = message.text.split()
        if len(args) > 1:
            try:
                uid = int(args[1])
                blacklisted_users.add(uid)
                await asyncio.to_thread(save_userbot_setting, "userbot_blacklist", json.dumps(sorted(blacklisted_users)))
                await message.edit_text(f"{uid} bloklandi")
            except ValueError:
                await message.edit_text("Noto'g'ri ID")
        else:
            await message.edit_text("Foydalanish: .arblock 123456789")
    
    @app.on_message(filters.me & filters.command("arunblock", prefixes="."))
    async def unblock_user(client, message):
        args = message.text.split()
        if len(args) > 1:
            try:
                uid = int(args[1])
                blacklisted_users.discard(uid)
                await asyncio.to_thread(save_userbot_setting, "userbot_blacklist", json.dumps(sorted(blacklisted_users)))
                await message.edit_text(f"{uid} blokdan chiqarildi")
            except ValueError:
                await message.edit_text("Noto'g'ri ID")
        else:
            await message.edit_text("Foydalanish: .arunblock 123456789")
    
    @app.on_message(filters.me & filters.command("arclear", prefixes="."))
    async def clear_history(client, message):
        """Suhbat tarixini tozalash"""
        args = message.text.split()
        if len(args) > 1:
            try:
                uid = int(args[1])
                if uid in chat_history:
                    del chat_history[uid]
                await message.edit_text(f"{uid} suhbat tarixi tozalandi")
            except ValueError:
                await message.edit_text("Noto'g'ri ID")
        else:
            chat_history.clear()
            await message.edit_text("Barcha suhbat tarixi tozalandi")
    
    @app.on_message(filters.me & filters.command("arstatus", prefixes="."))
    async def status_cmd(client, message):
        """Bot holati"""
        await asyncio.to_thread(load_userbot_settings_from_db)
        ar = "ON" if auto_reply_enabled else "OFF"
        gf = "ON" if gif_enabled else "OFF"
        rc = "ON" if reactions_enabled else "OFF"
        bl = len(blacklisted_users)
        ch = len(chat_history)
        text = (
            f"--- Auto-Reply Status ---\n"
            f"Auto-Reply: {ar}\n"
            f"GIF: {gf}\n"
            f"Reactions: {rc}\n"
            f"Bloklangan: {bl} ta\n"
            f"Faol suhbatlar: {ch} ta"
        )
        await message.edit_text(text)
    
    @app.on_message(filters.me & filters.command("arsetprompt", prefixes="."))
    async def set_prompt(client, message):
        """AI promptini o'zgartirish va bazaga saqlash"""
        global custom_userbot_prompt
        args = message.text.split(maxsplit=1)
        if len(args) > 1:
            new_p = "" if args[1].strip().lower() == "reset" else args[1].strip()
            custom_userbot_prompt = new_p
            await asyncio.to_thread(save_userbot_setting, "userbot_custom_prompt", new_p)
            await message.edit_text("AI prompt tozalandi!" if not new_p else "AI prompt bazaga saqlandi!")
        else:
            await message.edit_text("Foydalanish: .arsetprompt <yangi prompt> (yoki reset)")
    
    @app.on_message(filters.me & filters.command("arstyle", prefixes="."))
    async def clone_style_command(client, message):
        """Chat tarixidan foydalanib yozish uslubini klonlash"""
        await message.edit_text("Yozish uslubingiz tahlil qilinmoqda (oxirgi 500 ta xabaringiz qidirilmoqda)...")
        try:
            my_messages = []
            async for msg in client.get_chat_history(message.chat.id, limit=2000):
                if msg.from_user and msg.from_user.is_self and msg.text:
                    # Buyruqlarni o'tkazib yuborish
                    if not msg.text.startswith("."):
                        my_messages.append(msg.text)
                if len(my_messages) >= 300:
                    break
            
            if len(my_messages) < 20:
                await message.edit_text("Uslubni o'rganish uchun bu chatda yetarli xabaringiz yo'q (kamida 20 ta).")
                return
                
            await message.edit_text(f"Topildi: {len(my_messages)} ta xabar. AI uslubingizni o'rganmoqda...")
            
            combined_text = "\n".join(reversed(my_messages))
            
            prompt = f"""Quyida mening Telegram'dagi yozishmalarim keltirilgan.
Mening yozish uslubimni (Style) chuqur tahlil qil va menga AI uchun qanday javob berish kerakligi haqida QISQA VA ANIQ yo'riqnoma (Prompt) yozib ber. 
Yo'riqnoma quyidagilarni o'z ichiga olsin:
1. Men so'zlarni qanday qisqartiraman (masalan, 'salom' o'rniga 'slm')?
2. Gap qurilishim, tinish belgilari va emojilardan foydalanishim qanday?
3. Men asosan qanday so'zlarni ishlataman?
Natijada sen butunlay mening yozish uslubimni ta'riflab berishing kerak. (Faqat qoidalarni ro'yxat qilib yoz).

Mening xabarlarim:
{combined_text[:15000]}  # Token limitini saqlash uchun
"""
            from config import generate_with_fallback_async
            response = await generate_with_fallback_async(prompt)
            
            if response and response.text:
                from database import set_config
                set_config("ai_cloned_style", response.text)
                await message.edit_text(f"Uslubingiz muvaffaqiyatli klonlandi va saqlandi! Endi AI xuddi sizdek yozadi.\n\nAI tahlili:\n{response.text[:500]}...")
            else:
                await message.edit_text("AI tahlilida xatolik yuz berdi.")
        except Exception as e:
            await message.edit_text(f"Xatolik: {e}")

    @app.on_message(filters.me & filters.command("arvoice", prefixes="."))
    async def set_voice_id_command(client, message):
        """edge-tts ovoz nomini o'rnatish"""
        args = message.text.split(maxsplit=1)
        if len(args) > 1:
            from database import set_config
            voice_name = args[1].strip()
            set_config("ai_voice_id", voice_name)
            await message.edit_text(f"Ovoz saqlandi: {voice_name}")
        else:
            await message.edit_text(
                "Foydalanish: .arvoice <edge-tts ovoz nomi>\n\n"
                "Masalan:\n"
                "  .arvoice uz-UZ-SardorNeural (O'zbek erkak)\n"
                "  .arvoice uz-UZ-MadinaNeural (O'zbek ayol)\n"
                "  .arvoice ru-RU-DmitryNeural (Ruscha erkak)\n"
                "  .arvoice en-US-GuyNeural (Inglizcha erkak)\n"
                "  .arvoice en-US-JennyNeural (Inglizcha ayol)\n"
                "  .arvoice tr-TR-AhmetNeural (Turkcha erkak)\n\n"
                "Hozirgi default: uz-UZ-SardorNeural"
            )

    @app.on_message(filters.me & filters.command("arhelp", prefixes="."))
    async def help_command(client, message):
        help_text = (
            "--- Auto-Reply Buyruqlari ---\n\n"
            ".ar on/off - Avto-javob\n"
            ".gif on/off - GIF yuborish\n"
            ".react on/off - Reaksiyalar\n"
            ".arblock <id> - Bloklash\n"
            ".arunblock <id> - Blokdan chiqarish\n"
            ".arclear [id] - Tarixni tozalash\n"
            ".arstatus - Holat\n"
            ".arsetprompt <text> - Prompt o'zgartirish\n"
            ".arstyle - Yozish uslubingizni AI ga o'rgatish\n"
            ".arvoice <ovoz> - Ovozli javob uchun ovoz tanlash (edge-tts, tekin)\n"
            ".arhelp - Yordam"
        )
        await message.edit_text(help_text)
    
    # ==================== MOOD DETECTION ====================
    
    def detect_mood_from_text(text):
        """Xabar matnidan kayfiyatni aniqlash"""
        text_lower = text.lower()
        
        happy_words = ["rahmat", "yaxshi", "ajoyib", "zo'r", "barakalla", "super", "love", 
                       "sevaman", "quvnoq", "xursand", "happy", "good", "great", "cool"]
        sad_words = ["yomon", "g'amgin", "xafa", "ko'nglim", "sad", "bad", "sorry", 
                     "kechirasiz", "afsuski", "achinarli"]
        angry_words = ["g'azab", "jahli", "nima gap", "nima bo'ldi", "angry", "annoyed"]
        funny_words = ["haha", "lol", "kulgili", "hazil", "😂", "🤣", "funny"]
        love_words = ["sevaman", "yoqasan", "sog'indim", "love", "miss", "❤️", "😍"]
        excited_words = ["voy", "ooo", "wow", "ajoyib", "hayratlanarli", "zo'r"]
        question_words = ["?", "nima", "qanday", "qachon", "kim", "nega", "qayerda"]
        greeting_words = ["salom", "assalom", "hello", "hi", "hey", "privet", "qalaysiz"]
        
        if any(w in text_lower for w in greeting_words):
            return "greeting"
        if any(w in text_lower for w in love_words):
            return "love"
        if any(w in text_lower for w in funny_words):
            return "funny"
        if any(w in text_lower for w in excited_words):
            return "excited"
        if any(w in text_lower for w in angry_words):
            return "angry"
        if any(w in text_lower for w in sad_words):
            return "sad"
        if any(w in text_lower for w in happy_words):
            return "happy"
        if any(w in text_lower for w in question_words):
            return "curious"
        return "neutral"
    
    def get_reaction_for_mood(mood):
        """Kayfiyatga mos reaksiya emoji"""
        mood_reactions = {
            "happy": POSITIVE_REACTIONS,
            "greeting": POSITIVE_REACTIONS,
            "love": ["❤️", "😍", "💕", "🥰"],
            "funny": FUNNY_REACTIONS,
            "excited": ["🔥", "⚡", "🎉", "🚀"],
            "sad": NEGATIVE_REACTIONS,
            "angry": ["😐", "🤔"],
            "curious": NEUTRAL_REACTIONS,
            "neutral": NEUTRAL_REACTIONS + POSITIVE_REACTIONS,
        }
        emojis = mood_reactions.get(mood, NEUTRAL_REACTIONS)
        return random.choice(emojis)
    
    # ==================== GIF YUBORISH ====================
    
    async def send_gif_by_keyword(client, chat_id, keyword):
        """Kalit so'z bo'yicha GIF qidirish va yuborish"""
        try:
            results = await client.get_inline_bot_results("gif", keyword)
            if results and results.results:
                # Random GIF tanlash (birinchi 5 tadan)
                max_idx = min(5, len(results.results))
                chosen = random.randint(0, max_idx - 1)
                await client.send_inline_bot_result(
                    chat_id=chat_id,
                    query_id=results.query_id,
                    result_id=results.results[chosen].id,
                )
                return True
        except Exception as e:
            print(f"GIF yuborishda xato: {e}")
        return False
    
    # ==================== EMOJI REAKSIYA ====================
    
    async def send_reaction(client, chat_id, message_id, mood):
        """Xabarga emoji yoki custom emoji reaksiya qo'yish"""
        if not reactions_enabled:
            return
        try:
            from pyrogram.raw.functions.messages import SendReaction
            from pyrogram.raw.types import ReactionEmoji, ReactionCustomEmoji
            from custom_emojis import get_random_custom_emoji_id
            
            if random.random() < 0.5:
                custom_id = get_random_custom_emoji_id()
                reaction_obj = ReactionCustomEmoji(document_id=custom_id)
            else:
                emoji = get_reaction_for_mood(mood)
                reaction_obj = ReactionEmoji(emoticon=emoji)
                
            await client.invoke(
                SendReaction(
                    peer=await client.resolve_peer(chat_id),
                    msg_id=message_id,
                    reaction=[reaction_obj]
                )
            )
        except Exception:
            pass
    
    # ==================== AI JAVOB OLISH ====================

    async def get_ai_response(user_id, user_name, user_text):
        from config import generate_with_fallback_async
        try:
            if user_id not in chat_history:
                chat_history[user_id] = []

            history = chat_history[user_id]
            history_text = ""
            for msg in history[-8:]:
                role = "Suhbatdosh" if msg["role"] == "user" else "Men"
                history_text += f"{role}: {msg['text']}\n"

            from database import get_config
            cloned_style = await asyncio.to_thread(get_config, "ai_cloned_style")

            extra_blocks = ""
            if custom_userbot_prompt:
                extra_blocks += f"\nMAXSUS KO'RSATMA:\n{custom_userbot_prompt}\n"
            if cloned_style:
                extra_blocks += f"\nMUHIM: Sen quyidagi yozish uslubini (STYLE) 100% nusxalashing shart. Hech qachon o'zingdan so'z qo'shma, aynan shu uslubda yoz:\n{cloned_style}\n"

            prompt = f"""{EMOTIONAL_PROMPT}{extra_blocks}

Suhbatdoshning ismi: {user_name}
Suhbat tarixi:
{history_text}

Suhbatdoshning so'nggi xabari: {user_text}

FAQAT JSON formatida javob ber:"""

            response = await generate_with_fallback_async(prompt)

            if not response or not response.text:
                raise Exception("Bo'sh javob")

            result = parse_ai_response(response.text)

            history.append({"role": "user", "text": user_text})
            history.append({"role": "assistant", "text": result["reply"]})

            if len(history) > MAX_HISTORY:
                chat_history[user_id] = history[-MAX_HISTORY:]

            return result
            
        except Exception as e:
            print(f"AI xatosi: {e}")
            # Xatolik bo'lsa oddiy javob qaytarish
            fallback_replies = [
                f"Salom {user_name}! Hozir biroz bandman, keyinroq yozaman",
                f"Hey {user_name}! Xabaringni oldim, biroz kuting",
                f"Rahmat {user_name}! Imkonim bo'lganda javob beraman",
                f"{user_name}, ko'rdim xabarni! Hozir band edim",
            ]
            return {
                "reply": random.choice(fallback_replies),
                "mood": "neutral",
                "should_send_gif": False,
                "gif_keyword": "",
                "is_spam": False,
            }
    
    # ==================== JONLI SOVG'ALAR TINGLOVCHISI (AIKO_64 UCHUN) ====================
    @app.on_message(filters.service & filters.private)
    async def service_gift_listener(client, message):
        """Aiko_64 akkauntiga tushgan har qanday Star Gift ni avtomatik ushlash va inventarga saqlash"""
        try:
            action = getattr(message, "action", None)
            sender = message.from_user
            sender_id = sender.id if sender else 0
            sender_name = sender.first_name if sender else "Foydalanuvchi"
            action_name = type(action).__name__ if action else ""
            
            if "Gift" in action_name or "gift" in str(message).lower() or getattr(message, "gift", None):
                from database import add_received_gift
                gift_name = "Telegram Sovg'a"
                stars = 50
                icon = "gift"
                if hasattr(action, "gift") and action.gift:
                    stars = getattr(action.gift, "stars", 50)
                    icon = "star" if stars <= 25 else "champagne"
                
                await asyncio.to_thread(
                    add_received_gift,
                    sender_tg_id=sender_id,
                    sender_name=sender_name,
                    gift_id=f"rec_gift_{message.id}",
                    gift_name=gift_name,
                    stars_value=stars,
                    icon=icon,
                    receiver_target="aiko_64"
                )
                print(f"[*] Aiko_64 ga yangi sovg'a keldi va Upgrader inventariga qo'shildi! ({sender_name}, {stars} Stars)")
        except Exception as ge:
            print(f"[!] service_gift_listener xatosi: {ge}")

    # ==================== ASOSIY AUTO-REPLY HANDLER ====================
    
    @app.on_message(filters.private & ~filters.me & ~filters.bot & filters.text)
    async def auto_reply_handler(client, message):
        """Kelgan xabarlarga AI yordamida avtomatik javob berish (har 3-4 xabarda 1 marta)"""
        if not auto_reply_enabled:
            return
        
        user_id = message.from_user.id
        
        # Bloklangan foydalanuvchi
        if user_id in blacklisted_users:
            return
        
        # Whitelist tekshirish
        if whitelisted_users and user_id not in whitelisted_users:
            return
        
        # Faqat matnli xabarlarga
        if not message.text:
            return
        
        try:
            user_name = message.from_user.first_name or "Do'stim"
            user_text = message.text
            
            print(f"Xabar: {user_name} (ID: {user_id}): {user_text}")

            # /start yoki boshqa bot komandalari kelganda AI ga yubormaslik (begona havolalarni to'qib chiqarmaslik uchun)
            stripped_text = (user_text or "").strip()
            if stripped_text.startswith("/"):
                if stripped_text.startswith("/start"):
                    from config import BRAND_NAME, APP_BASE_URL, get_bot_username
                    await message.reply_text(
                        f"Salom, {user_name}! Bu mening shaxsiy Telegram profilim.\n\n"
                        f"Agar bizning **{BRAND_NAME}** botimizdan foydalanmoqchi bo'lsangiz, "
                        f"rasmiy botimizga kiring:\n@{get_bot_username()}\n\n"
                        f"Web Studio: {APP_BASE_URL}"
                    )
                return
            
            # Xabar sanagichini oshirish
            if user_id not in message_counter:
                message_counter[user_id] = 0
                reply_threshold[user_id] = random.randint(3, 4)
            
            message_counter[user_id] += 1
            
            # Kayfiyatni aniqlash
            mood = detect_mood_from_text(user_text)
            
            # Har bir xabarga reaksiya qo'yish (70% ehtimollik - odamga o'xshash)
            if random.random() < 0.7:
                await asyncio.sleep(random.uniform(0.5, 2.0))
                await send_reaction(client, message.chat.id, message.id, mood)
            
            # Agar sanagich threshold ga yetmagan bo'lsa — faqat reaksiya qo'yamiz, javob bermaymiz
            if message_counter[user_id] < reply_threshold[user_id]:
                return
            
            # Threshold ga yetdi — javob beramiz va sanagichni qayta boshlaymiz
            message_counter[user_id] = 0
            reply_threshold[user_id] = random.randint(3, 4)  # Keyingi safar uchun yangi random
            
            # Typing statusini ko'rsatish (odamga o'xshash uzunroq)
            await client.send_chat_action(message.chat.id, ChatAction.TYPING)
            
            # AI dan javob olish
            ai_result = await get_ai_response(user_id, user_name, user_text)
            
            if ai_result.get("is_spam", False):
                print(f"Spam filter: e'tiborsiz qoldirildi ({user_name})")
                return
            
            reply_text = ai_result["reply"]
            ai_mood = ai_result["mood"]
            should_gif = ai_result["should_send_gif"]
            gif_keyword = ai_result["gif_keyword"]
            
            # Tabiiy kutish (odamga o'xshash — 3 dan 15 soniyagacha)
            base_delay = random.uniform(3, 8)
            # Uzunroq javob = uzunroq kutish
            extra_delay = len(reply_text) / 150  # Har 150 belgi uchun 1 soniya
            total_delay = min(base_delay + extra_delay, 15)  # Max 15 soniya
            await asyncio.sleep(total_delay)
            
            # Ba'zan typing ni qayta ko'rsatish (xuddi uzun yozayotgandek)
            if total_delay > 6:
                await client.send_chat_action(message.chat.id, ChatAction.TYPING)
                await asyncio.sleep(random.uniform(1, 3))
            
            # Javobni yuborish
            await message.reply_text(reply_text)
            print(f"Javob -> {user_name}: {reply_text}")
            
            # GIF yuborish (agar kerak bo'lsa va yoqilgan bo'lsa)
            if gif_enabled and should_gif and gif_keyword:
                await asyncio.sleep(random.uniform(1.0, 3.0))
                await client.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
                await asyncio.sleep(random.uniform(0.5, 1.5))
                gif_sent = await send_gif_by_keyword(client, message.chat.id, gif_keyword)
                if gif_sent:
                    print(f"GIF yuborildi: {gif_keyword}")
            
        except Exception as e:
            print(f"Auto-reply xatosi: {e}")
    
    # ==================== MEDIA XABARLAR UCHUN ====================
    
    @app.on_message(filters.private & ~filters.me & ~filters.bot & (filters.photo | filters.video | filters.sticker))
    async def media_reply_handler(client, message):
        """Rasm, video yoki stikerga javob berish"""
        if not auto_reply_enabled:
            return
        
        user_id = message.from_user.id
        if user_id in blacklisted_users:
            return
        if whitelisted_users and user_id not in whitelisted_users:
            return
        
        try:
            user_name = message.from_user.first_name or "Do'stim"
            
            # Reaksiya qo'yish
            if random.random() < 0.7:
                await send_reaction(client, message.chat.id, message.id, "happy")
            
            await client.send_chat_action(message.chat.id, ChatAction.TYPING)
            await asyncio.sleep(random.uniform(1, 3))
            
            # Media turiga qarab javob
            if message.photo:
                caption = message.caption or ""
                responses = [
                    f"Voy, ajoyib rasm! {random.choice(['😍', '🔥', '👀', '📸'])}",
                    f"Zo'r suratcha ekan! {random.choice(['😊', '💯', '👍', '🤩'])}",
                    f"Ooo, yoqdi menga bu! {random.choice(['❤️', '😍', '🥰', '💕'])}",
                    f"Qanday chiroyli! {random.choice(['✨', '🌟', '💎', '🔥'])}",
                ]
                if caption:
                    responses.append(f"Rasm ham, caption ham zo'r! {random.choice(['👏', '💯', '🔥'])}")
            elif message.video:
                responses = [
                    f"Video ko'ryapman, kuting... {random.choice(['📹', '🎬', '👀'])}",
                    f"Zo'r video ekan! {random.choice(['🔥', '👍', '💯'])}",
                    f"Voy, qiziq ekan! {random.choice(['😮', '🤩', '👏'])}",
                ]
            elif message.sticker:
                responses = [
                    f"{random.choice(['😂', '🤣', '😄', '😊'])}",
                    f"Haha, yoqdi bu stiker! {random.choice(['😂', '👍', '💯'])}",
                    f"{random.choice(['❤️', '🔥', '😍'])}",
                ]
            else:
                responses = ["Ko'rdim! 👀"]
            
            await message.reply_text(random.choice(responses))
            
        except Exception as e:
            print(f"Media reply xatosi: {e}")
    
    # ==================== VOICE XABARLAR UCHUN (STT) ====================
    
    @app.on_message(filters.private & ~filters.me & ~filters.bot & filters.voice)
    async def voice_reply_handler(client, message):
        """Ovozli xabarga Whisper STT + AI orqali javob berish"""
        if not auto_reply_enabled:
            return
        
        user_id = message.from_user.id
        if user_id in blacklisted_users:
            return
        if whitelisted_users and user_id not in whitelisted_users:
            return
        
        try:
            user_name = message.from_user.first_name or "Do'stim"
            
            # Reaksiya qo'yish — ovoz eshitayotgandek ko'rsatish
            if random.random() < 0.7:
                await send_reaction(client, message.chat.id, message.id, "neutral")
            
            # "Audio eshitilmoqda" statusini ko'rsatish
            await client.send_chat_action(message.chat.id, ChatAction.RECORD_AUDIO)
            
            # Ovoz faylini yuklab olish
            file_path_str = os.path.join(TEMP_DIR, f"voice_{user_id}_{message.id}.ogg")
            voice_path = await client.download_media(message, file_name=file_path_str)
            
            transcribed_text = None
            try:
                api_key = get_gemini_key()
                if api_key:
                    genai.configure(api_key=api_key)
                    audio_file = await asyncio.to_thread(genai.upload_file, voice_path)
                    model = genai.GenerativeModel('gemini-flash-latest')

                    def generate_stt():
                        return model.generate_content([
                            audio_file,
                            "Transcribe this audio. Return ONLY the transcribed text in its original language, without any extra text, translation, or markdown."
                        ])

                    result = await asyncio.to_thread(generate_stt)
                    transcribed_text = result.text.strip()
                    print(f"STT: {user_name} -> '{transcribed_text}'")
                
            except Exception as stt_err:
                print(f"STT xatosi (Gemini): {stt_err}")
            finally:
                # Vaqtinchalik faylni o'chirish
                try:
                    if voice_path and os.path.exists(voice_path):
                        os.remove(voice_path)
                except Exception:
                    pass
            
            await client.send_chat_action(message.chat.id, ChatAction.TYPING)
            
            if transcribed_text and len(transcribed_text.strip()) > 1:
                # Muvaffaqiyatli transkripsiya — AI ga berish
                # Promptga ovoz haqida ma'lumot qo'shish
                voice_user_text = f"[Ovozli xabar yubordi, mazmuni: {transcribed_text}]"
                ai_result = await get_ai_response(user_id, user_name, voice_user_text)
                
                if ai_result.get("is_spam", False):
                    return
                
                reply_text = ai_result["reply"]
                ai_mood = ai_result["mood"]
                should_gif = ai_result["should_send_gif"]
                gif_keyword = ai_result["gif_keyword"]
                
                # Tabiiy kutish
                await asyncio.sleep(random.uniform(2, 5))
                
                # Ovozli javob (edge-tts — tekin)
                from database import get_config
                voice_name = (await asyncio.to_thread(get_config, "ai_voice_id")) or "uz-UZ-SardorNeural"
                
                try:
                    await client.send_chat_action(message.chat.id, ChatAction.RECORD_AUDIO)
                    clean_text = re.sub(r'[^\w\s.,!?\'"()-]', '', reply_text)
                    
                    if clean_text.strip():
                        import edge_tts
                        out_path = os.path.join(TEMP_DIR, f"out_voice_{user_id}_{message.id}.mp3")
                        
                        communicate = edge_tts.Communicate(clean_text, voice_name)
                        await communicate.save(out_path)
                        
                        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                            await message.reply_voice(out_path)
                            print(f"Voice javob (edge-tts) -> {user_name}: {reply_text}")
                            try:
                                os.remove(out_path)
                            except Exception:
                                pass
                        else:
                            await message.reply_text(reply_text)
                            print(f"Voice javob (fallback text) -> {user_name}: {reply_text}")
                    else:
                        await message.reply_text(reply_text)
                        print(f"Voice javob (empty clean) -> {user_name}: {reply_text}")
                        
                except Exception as tts_err:
                    print(f"edge-tts xatosi: {tts_err}")
                    await message.reply_text(reply_text)
                    print(f"Voice javob (Text fallback) -> {user_name}: {reply_text}")
                
                # GIF yuborish (agar kerak bo'lsa)
                if gif_enabled and should_gif and gif_keyword:
                    await asyncio.sleep(random.uniform(1.0, 2.5))
                    await send_gif_by_keyword(client, message.chat.id, gif_keyword)
            else:
                # Transkripsiya muvaffaqiyatsiz — tabiiy fallback
                await asyncio.sleep(random.uniform(2, 4))
                responses = [
                    f"Ovozli xabarni eshitdim {user_name}! Aniq eshitmadim, qaytadan yozsang bo'ladimi? 🎧😅",
                    f"Voice keldi! Bir oz shovqin bor edi, matn yozib yuborsang yaxshiroq bo'lardi 🎤",
                    f"Tinglashga harakat qildim, ammo aniq eshitmadim. Yozib yubor 😊",
                ]
                await message.reply_text(random.choice(responses))
                
        except Exception as e:
            print(f"Voice reply xatosi: {e}")

    
    return app


async def run_userbot():
    """Userbotni ishga tushirish"""
    try:
        app = create_userbot()
        if app is None:
            print("⚠️ Userbot ishga tushmadi. SESSION_STRING ni tekshiring.")
            return
        
        print("Auto-Reply Userbot ishga tushmoqda...")
        try:
            await app.start()
        except Exception as auth_err:
            print(f"[!] Userbot sessiyasida xatolik ({type(auth_err).__name__}): {auth_err}")
            print("[*] Userbot to'xtatildi, ammo asosiy Bot va Veb-server xatosiz ishlashda davom etadi.")
            print("[+] Yangi sessiya yaratish uchun: python session_generator.py")
            return

        print("[+] Userbot muvaffaqiyatli ishga tushdi!")
        await asyncio.to_thread(load_userbot_settings_from_db)
        print(f"[*] Userbot holati (DB): auto_reply={'ON' if auto_reply_enabled else 'OFF'}")
        print("Buyruqlar: .arhelp yozing istalgan chatda")

        # Userbot clientni store_channel_service ga uzatish — kanal postlari Premium custom emoji bilan yuboriladi
        try:
            from store_channel_service import set_userbot_client
            set_userbot_client(app)
            print("[*] Store Channel: Userbot (Premium) custom emoji mode faollashtirildi!")
        except Exception as e:
            print(f"Store channel userbot init xatosi: {e}")

        await asyncio.Event().wait()
    except Exception as e:
        print(f"[!] Userbot kutilmagan xatosi: {e}")
