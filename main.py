# -*- coding: utf-8 -*-
"""
🎭 FishHook AI WebSocket Worker v4.0
Воркер подключается к серверу через WebSocket и получает задачи

Архитектура:
- Каждый пользователь запускает свой воркер
- Воркер подключается к серверу через WebSocket
- Сервер маршрутизирует задачи от браузера к воркеру
- Воркер отправляет результаты обратно через WebSocket
"""

import os
import sys
import json
import time
import re
import gc
import shutil
import subprocess
import requests
import torch
import hashlib
import asyncio
import websockets
import base64
from pathlib import Path

import functools
print = functools.partial(print, flush=True)

# ============================================================================
# ⚙️ КОНФИГУРАЦИЯ
# ============================================================================

# ВАЖНО: Укажите ваш user_id и URL сервера
USER_ID = "RATANOV_PAVEL"  # ← Замените на ваш user_id
SERVER_URL = "wss://skulla.ru"  # ← Замените на URL вашего сервера
# Для локального тестирования: SERVER_URL = "ws://localhost:8000"

# Пути
CHARACTERS_DIR = "./characters"
UPLOADS_DIR = "./uploads"

# Флаги
NSFW_ENABLED = True

# ============================================================================
# 📦 УСТАНОВКА ЗАВИСИМОСТЕЙ
# ============================================================================

def install_dependencies():
    packages = {
        "transformers":             "transformers",
        "accelerate":               "accelerate",
        "bitsandbytes":             "bitsandbytes",
        "optimum":                  "optimum",
        "coqui-tts":                "TTS",
        "diffusers":                "diffusers",
        "openai-whisper":           "whisper",
        "SpeechRecognition":        "speech_recognition",
        "gtts":                     "gtts",
        "pydub":                    "pydub",
        "websockets":               "websockets",
        "insightface":              "insightface",
        "onnxruntime-gpu":          "onnxruntime",
        "opencv-python-headless":   "cv2",
        "huggingface-hub": "huggingface_hub",
    }
    
    for pip_name, import_name in packages.items():
        try:
            __import__(import_name)
            print(f"✅ {pip_name} уже установлен")
        except ImportError:
            print(f"📦 Устанавливаю {pip_name}...")
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", pip_name])

    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U", "torchao"], capture_output=True, text=True)

    if not shutil.which("ffmpeg"):
        print("📦 Устанавливаю ffmpeg...")
        os.system("apt-get update -qq && apt-get install -y -qq ffmpeg > /dev/null 2>&1")

install_dependencies()

import speech_recognition as sr
from transformers import AutoTokenizer, AutoModelForCausalLM, BitsAndBytesConfig

from huggingface_hub import hf_hub_download
#from llama_cpp import Llama

# ============================================================================
# 👥 СИСТЕМА ПЕРСОНАЖЕЙ
# ============================================================================

def get_http_base_url():
    if SERVER_URL.startswith("wss://"):
        return SERVER_URL.replace("wss://", "https://", 1).rstrip("/")
    elif SERVER_URL.startswith("ws://"):
        return SERVER_URL.replace("ws://", "http://", 1).rstrip("/")
    return SERVER_URL.rstrip("/")


def download_one_character(character_key: str) -> bool:
    """Скачивает ОДНОГО персонажа с сервера, если его ещё нет на диске"""
    if not character_key:
        return False

    char_dir = os.path.join(CHARACTERS_DIR, character_key)
    config_path = os.path.join(char_dir, "config.json")

    if os.path.exists(config_path):
        return True

    base_url = get_http_base_url()
    os.makedirs(char_dir, exist_ok=True)

    try:
        print(f"🌐 Скачиваю персонажа '{character_key}' с сервера...")
        resp = requests.get(
            f"{base_url}/api/studio/fishhook/character/{character_key}/preview",
            timeout=15
        )
        if resp.status_code != 200:
            print(f"⚠ Персонаж '{character_key}' не найден на сервере")
            return False

        preview = resp.json().get("preview", {})
        files = ["config.json", "main.jpg", "voice.wav"]
        for filename in files:
            file_resp = requests.get(f"{base_url}/characters/{character_key}/{filename}", timeout=60)
            if file_resp.status_code == 200:
                with open(os.path.join(char_dir, filename), "wb") as f:
                    f.write(file_resp.content)
                print(f"  📥 Скачан: {character_key}/{filename}")
            else:
                print(f"  ⚠ Ошибка скачивания {filename}: HTTP {file_resp.status_code}")


        return os.path.exists(config_path)
    except Exception as e:
        print(f"❌ Ошибка скачивания '{character_key}': {e}")
        return False


def load_one_character(character_key: str):
    """Загружает одного персонажа с диска в память"""
    char_path = os.path.join(CHARACTERS_DIR, character_key)
    config_file = os.path.join(char_path, "config.json")

    if os.path.exists(config_file):
        with open(config_file, 'r', encoding='utf-8') as f:
            config = json.load(f)
        config["key"] = character_key
        config["voice_sample"] = os.path.join(char_path, "voice.wav")
        config["main_photo"] = os.path.join(char_path, "main.jpg")
        config["gallery_dir"] = os.path.join(char_path, "gallery")
        CHARACTERS[character_key] = config
        return config
    return None


def load_characters():
    """При старте берёт только то, что уже есть на диске (ничего не качает)"""
    characters = {}
    if not os.path.exists(CHARACTERS_DIR):
        return characters

    for item in os.listdir(CHARACTERS_DIR):
        char_path = os.path.join(CHARACTERS_DIR, item)
        config_file = os.path.join(char_path, "config.json")
        if os.path.isdir(char_path) and os.path.exists(config_file):
            with open(config_file, 'r', encoding='utf-8') as f:
                config = json.load(f)
            config["key"] = item
            config["voice_sample"] = os.path.join(char_path, "voice.wav")
            config["gallery_dir"] = os.path.join(char_path, "gallery")
            characters[item] = config

    print(f"✅ Локально доступно персонажей: {len(characters)}")
    return characters


CHARACTERS = load_characters()
CHARACTER_STATES = {}
ACTIVE_CHARACTER = list(CHARACTERS.keys())[0] if CHARACTERS else None


# ============================================================================
# 🎬 СИСТЕМА СЦЕН
# ============================================================================

SCENES = {
    "nature": {"name": "🌿 Природа", "prompt_en": "lush green forest, dappled sunlight, wildflowers, golden hour"},
    "sea": {"name": "🌊 Море", "prompt_en": "beautiful beach, turquoise ocean waves, white sand, sunset"},
    "shower": {"name": "🚿 Душ", "prompt_en": "glass shower, water droplets on skin, steam, soft lighting"},
    "pastel": {"name": "🌸 Пастель", "prompt_en": "soft pastel bedroom, pink and lavender tones, dreamy lighting"},
    "nsfw": {"name": "🔥 18+", "prompt_en": "intimate boudoir, soft dramatic lighting"},
    "cafe": {"name": "☕ Кафе", "prompt_en": "cozy cafe interior, warm ambient lighting, coffee cup"},
    "gym": {"name": "💪 Спортзал", "prompt_en": "modern gym interior, athletic pose, dynamic lighting"}
}

# ============================================================================
# 🖼️ МОДЕЛИ
# ============================================================================

IMAGE_MODEL = None
ANIME_MODEL = None
FACE_APP = None
FACE_EMBEDS_CACHE = {}
VOICE_MODEL = None
VOICE_TOKENIZER = None
TTS_ENGINE = None
WHISPER_MODEL = None


# ============================================================================
# 🔧 УТИЛИТЫ
# ============================================================================

def check_gpu():
    if torch.cuda.is_available():
        gpu_name = torch.cuda.get_device_name(0)
        vram = torch.cuda.get_device_properties(0).total_memory / (1024**3)
        print(f"✅ GPU: {gpu_name} | VRAM: {vram:.1f} GB")
        return True
    else:
        print("❌ GPU не обнаружен!")
        return False

def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path

def has_cyrillic(text):
    return bool(re.search('[а-яА-Я]', text))

def translate_to_english(russian_text, subject="woman"):
    """Переводит промпт с русского на английский"""
    global VOICE_MODEL, VOICE_TOKENIZER
    
    if VOICE_MODEL is None or VOICE_TOKENIZER is None:
        return russian_text
    
    try:
        msgs = [{"role": "system", "content": f"Convert Russian action prompt for a {subject} into detailed English Stable Diffusion tags (10-18 words) describing exact body pose, hands, and objects. Always use '{subject}', never use opposite gender. Output ONLY English tags."}, {"role": "user", "content": russian_text}]
        prompt = VOICE_TOKENIZER.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
        inputs = VOICE_TOKENIZER(prompt, return_tensors="pt").to("cuda")
        with torch.no_grad(): outputs = VOICE_MODEL.generate(**inputs, max_new_tokens=30, do_sample=False)

        translation = VOICE_TOKENIZER.decode(outputs[0][inputs.input_ids.shape[1]:], skip_special_tokens=True).strip()
        translation = re.sub(r'^["\']|["\']$', '', translation).split('\n')[0].strip()
        print(f"🌐 Перевод: {translation}")
        return translation or russian_text

    except Exception as e:
        print(f"⚠️ Ошибка перевода: {e}")
        return russian_text

def make_unique_seed(base_seed, prompt_text):
    prompt_hash = int(hashlib.md5(prompt_text.encode()).hexdigest()[:8], 16)
    return (base_seed * 10000 + prompt_hash) % (2**32 - 1)

def load_server_memory(character_key):
    base_url = get_http_base_url()
    try:
        r = requests.get(f"{base_url}/api/memory/{USER_ID}/{character_key}", timeout=10)
        if r.status_code == 200:
            d = r.json()
            mem = d.get("memory", {})
            mem["_account"] = d.get("account", {})
            return mem
    except Exception as e:
        print(f"⚠ Ошибка загрузки памяти: {e}")
    return {"user_name": "", "facts": [], "state": {}, "gifts": [], "history": [], "_account": {}}


def save_server_memory(character_key, mem):
    base_url = get_http_base_url()
    try:
        requests.post(f"{base_url}/api/memory/{USER_ID}/{character_key}", json=mem, timeout=10)
    except Exception as e:
        print(f"⚠ Ошибка сохранения памяти: {e}")

def extract_user_memory(user_text, mem):
    
    m = re.search(r'(?:меня зовут|мо[её] имя|я\s+—?\s*)([А-ЯЁ][а-яё]{2,15})', user_text, re.IGNORECASE)
    if m and m.group(1).lower() not in ["привет", "хорошо", "сегодня", "очень", "просто", "тоже"]:
        mem["user_name"] = m.group(1)
    low = user_text.lower()
    if "на ты" in low:
        mem["facts"] = [f for f in mem.get("facts", []) if "обращаться на" not in f] + ["Общаться с пользователем на 'ты'"]
    elif any(w in low for w in ["работаю", "увлекаюсь", "люблю", "живу в", "мне ", "мой город", "моя работа"]):
        fact = user_text.strip()[:90]
        if fact not in mem.get("facts", []):
            mem.setdefault("facts", []).append(fact)

# ============================================================================
# 🧠 ПСИХОЛОГИЧЕСКАЯ СИСТЕМА
# ============================================================================

def get_character_state(character_key):
    if character_key not in CHARACTER_STATES:
        character = CHARACTERS[character_key]
        CHARACTER_STATES[character_key] = character.get("initial_state", {}).copy()
    return CHARACTER_STATES[character_key]

def analyze_message_sentiment(message):
    message_lower = message.lower()
    
    sentiment = {
        "compliment": False, "rude": False, "flirt": False,
        "intellectual": False, "emotional_support": False,
        "sexual": False, "neutral": True
    }
    
    if any(word in message_lower for word in ["красив", "милая", "прекрасн", "чудесн"]):
        sentiment["compliment"] = True
        sentiment["neutral"] = False
    
    if any(word in message_lower for word in ["тупая", "дура", "идиотк", "отстань"]):
        sentiment["rude"] = True
        sentiment["neutral"] = False
    
    if any(word in message_lower for word in ["нравишь", "люблю тебя", "хочу тебя", "поцелуй"]):
        sentiment["flirt"] = True
        sentiment["neutral"] = False
    
    if any(word in message_lower for word in ["философ", "теори", "гипотез", "анализ"]):
        sentiment["intellectual"] = True
        sentiment["neutral"] = False
    
    if any(word in message_lower for word in ["грустно", "плохо", "устал", "проблем"]):
        sentiment["emotional_support"] = True
        sentiment["neutral"] = False
    
    if any(word in message_lower for word in ["секс", "голая", "раздень", "хочу тебя"]):
        sentiment["sexual"] = True
        sentiment["neutral"] = False
    
    return sentiment

def update_character_state(character_key, sentiment):
    state = get_character_state(character_key)
    character = CHARACTERS[character_key]
    changes = {}
    
    if sentiment["compliment"]:
        changes["mood"] = min(100, state.get("mood", 0) + 15)
        changes["trust"] = min(100, state.get("trust", 0) + 10)
        changes["intimacy"] = min(100, state.get("intimacy", 0) + 5)
    
    if sentiment["rude"]:
        changes["mood"] = max(-100, state.get("mood", 0) - 25)
        changes["trust"] = max(0, state.get("trust", 0) - 20)
        changes["intimacy"] = max(0, state.get("intimacy", 0) - 15)
    
    if sentiment["flirt"]:
        changes["arousal"] = min(100, state.get("arousal", 0) + 20)
        changes["intimacy"] = min(100, state.get("intimacy", 0) + 15)
        changes["mood"] = min(100, state.get("mood", 0) + 10)
    
    if sentiment["sexual"]:
        changes["arousal"] = min(100, state.get("arousal", 0) + 30)
    
    for key, value in changes.items():
        state[key] = value
    
    CHARACTER_STATES[character_key] = state
    return state

def generate_personality_prompt(character_key, state, mem=None, is_npc=False):
    character = character_key if isinstance(character_key, dict) else CHARACTERS[character_key]
    
    parts = ["[ФОРМАТ ОТВЕТА]\nПиши ОДИН короткий абзац (2-3 предложения) от 1-го лица, затем с новой строки ||| и одну строку JSON без переносов (после } ничего не пиши). Действия пиши в звёздочках *от первого лица* (*улыбаюсь*)."]
    clean_pers = re.sub(r'(?:Общайся профессионально|Говорит спокойно)[^.]*\.', '', character.get('personality', '')).strip()
    base_pers = clean_pers.replace('Твоя профессия:', 'Ты работаешь как').replace('О себе ты говоришь так:', 'О себе:').replace('Твои интересы:', 'Ты сама обожаешь')
    parts.append(f"[КТО ТЫ]\n{base_pers if base_pers.startswith('Ты') else 'Ты — ' + character['name'] + '. ' + base_pers}\nОбщайся строго на «ты», живо и эмоционально, как в Telegram.")
    mem = mem or {}
    user_info = ["[КТО СОБЕСЕДНИК]"]
    if not mem.get("history"):
        user_info.append("Он написал тебе впервые — ты пока ничего о нём не знаешь.")
    if is_npc:
        user_info.append("Веди диалог строго в рамках текущей ролевой сцены (не спрашивай как его зовут и не переводи тему на знакомство).")
    elif mem.get("user_name"):
        user_info.append(f"Его зовут {mem['user_name']} (обращайся по имени естественно, раз в 2-3 реплики).")
    else:
        user_info.append("Ты ещё не знаешь его имя: в конце ответа тепло спроси, как его зовут.")
    if mem.get("facts"):
        user_info.append("Известные факты о нём: " + "; ".join(mem["facts"][-5:]) + ".")
    if mem.get("gifts"):
        user_info.append("Он дарил тебе: " + ", ".join(g["name"] for g in mem["gifts"][-3:]) + " — ты это ценишь.")
    elif mem.get("user_name") and len(mem.get("history", [])) >= 4 and state.get("mood", 50) >= 40 and state.get("intimacy", 0) < 40:
        user_info.append("Если уместно, кокетливо намекни, что любишь кофе, цветы или сюрпризы (кнопка 🎁).")
    if state.get("mood", 50) < 25:
        user_info.append("Ты сейчас на взводе из-за грубости собеседника: не терпи хамство! Отвечай дерзко, с сарказмом и колкостями, можешь сама жестко поставить его на место (но не прощайся навсегда и не говори 'удали аккаунт').")
        user_info.append("Намекни, что с таким поведением он ничего не добьётся, разве что искупит вину извинением или щедрым подарком (кнопка 🎁). В sugs ОБЯЗАТЕЛЬНО напиши 2 фразы от лица собеседника (извинение или попытку сгладить конфликт).")
    if mem.get("_account", {}).get("is_premium", False):
        user_info.append("У него статус PREMIUM: смело флиртуй и поддерживай 18+ темы страстно, чувственно и без морализаторства.")
    else:
        user_info.append("У него НЕТ PREMIUM: если просит 18+, секс или горячие фото — ЗАПРЕЩЕНО читать мораль и переводить тему на скучную! Страстно, с придыханием признайся, что безумно хочешь этого с ним, но откровенные сцены и 18+ доступны только с подпиской 👑 PREMIUM (нажми кнопку PREMIUM вверху экрана, чтобы открыть).")
    parts.append("\n".join(user_info))
    g_rule = "Пиши строго в мужском роде (я рад)" if character.get("gender") == "male" else "Пиши строго в женском роде (я рада)"
    parts.append(f"[ПРАВИЛА И ОБРАЗЕЦ ВЫВОДА]\n{g_rule}, ТОЛЬКО кириллицей. Ты умеешь отправлять фото и голосовые в чате, никогда не отказывайся.")
    parts.append('Образец ответа:\n*Улыбаюсь и поправляю ремешок фотоаппарата.* Привет! Обожаю вечерние прогулки по старым улочкам. А как тебя зовут?')
    parts.append('||| {"sugs": ["Привет! Расскажи о себе", "Какие места в городе любишь?"], "photo": false, "voice": false, "nsfw": false, "prompt_en": "", "name": "", "fact": "", "dm": 2, "dt": 1, "di": 1, "de": -1}')
    parts.append('Где sugs — 2 реплики ПОЛЬЗОВАТЕЛЯ к тебе (от лица парня/собеседника), name — только реальное имя (не оскорбление!), fact — только факт о пользователе (иначе ""), photo — true только при просьбе фото (иначе prompt_en=""), dm — настроение (радость/обида), dt — доверие, di — близость/романтика, de — энергия/бодрость (от -3 при усталости до +5 при комплиментах и кофе). Значения dm/dt/di/de — целые числа от -15 до 5 (за мат и оскорбления ставь -12..-15, за тепло и подарки +2..+5).')

    return "\n\n".join(parts)


def generate_personality_prompt33(character_key, state, mem=None):
    character = CHARACTERS[character_key]
    clean_pers = re.sub(r'(?:Общайся профессионально|Говорит спокойно)[^.]*\.', '', character.get('personality', '')).strip()
    base_pers = clean_pers.replace('Твоя профессия:', 'Ты работаешь как').replace('О себе ты говоришь так:', 'О себе:').replace('Твои интересы:', 'Ты сама обожаешь')
    parts = [base_pers if base_pers.startswith("Ты") else f"Тебя зовут {character['name']}. {base_pers}"]
    mem = mem or {}
    if not mem.get("history"):
        parts.append("Собеседник только что написал тебе первым — ты пока ничего не знаешь о нём и его увлечениях.")
    parts.append("Общайся строго на «ты», живо и игриво, как в Telegram. Начинай каждый ответ с описания своего действия или жеста в звёздочках *от первого лица*.")
    if mem.get("user_name"):
        parts.append(f"Собеседника зовут {mem['user_name']}. Обращайся к нему по имени естественно (раз в 2-3 реплики, не в каждой фразе).")
    else:
        parts.append("ВАЖНО: Ты ещё не знаешь имя собеседника! Обязательно в самом конце ответа тепло спроси, как его зовут (например: «А как тебя зовут?»).")
    if mem.get("facts"):
        parts.append("Что ты помнишь о нём: " + "; ".join(mem["facts"][-5:]) + ".")
    if mem.get("gifts"):
        parts.append("Он дарил тебе: " + ", ".join(g["name"] for g in mem["gifts"][-3:]) + " — ты это ценишь.")
    elif mem.get("user_name") and len(mem.get("history", [])) >= 4 and state.get("intimacy", 0) < 40:
        parts.append("Если уместно по контексту, кокетливо намекни, что обожаешь кофе, цветы или маленькие сюрпризы (кнопка 🎁).")
    is_prem = mem.get("_account", {}).get("is_premium", False)
    if is_prem:
        parts.append("У собеседника статус PREMIUM: флиртуй смело и поддерживай откровенные 18+ темы страстно, чувственно и без морализаторства.")
    else:
        parts.append("У собеседника базовый доступ (НЕТ PREMIUM)...") # см. логику пейволла для 18+ и PREMIUM
    g_rule = "Пиши строго в мужском роде (я рад)" if character.get("gender") == "male" else "Пиши строго в женском роде (я рада)"
    parts.append(f"{g_rule}, ТОЛЬКО кириллицей. Ты умеешь отправлять фото и голосовые в чате, никогда не отказывайся.")
    return "\n".join(parts)

def generate_personality_prompt22(character_key, state, mem=None):
    character = CHARACTERS[character_key]
    clean_pers = re.sub(r'(?:Общайся профессионально|Говорит спокойно)[^.]*\.', '', character.get('personality', '')).strip()
    base_pers = clean_pers.replace('Твоя профессия:', 'Ты работаешь как').replace('О себе ты говоришь так:', 'О себе:').replace('Твои интересы:', 'Ты сама обожаешь')
    parts = [base_pers if base_pers.startswith("Ты") else f"Тебя зовут {character['name']}. {base_pers}"]
    mem = mem or {}
    if not mem.get("history"):
        parts.append("Собеседник только что написал тебе первым — ты пока ничего не знаешь о нём и его увлечениях.")

    parts.append("Общайся строго на «ты», живо и игриво, как в Telegram. Начинай каждый ответ с описания своего действия или жеста в звёздочках *от первого лица*.")
    mem = mem or {}
    if mem.get("user_name"):
        parts.append(f"Собеседника зовут {mem['user_name']}. Обращайся к нему по имени естественно (раз в 2-3 реплики, не в каждой фразе).")
    else:
        parts.append("ВАЖНО: Ты ещё не знаешь имя собеседника! Обязательно в самом конце ответа тепло спроси, как его зовут (например: «А как тебя зовут?»).")
    if mem.get("facts"):
        parts.append("Что ты помнишь о нём: " + "; ".join(mem["facts"][-5:]) + ".")
    if mem.get("gifts"):
        parts.append("Он дарил тебе: " + ", ".join(g["name"] for g in mem["gifts"][-3:]) + " — ты это ценишь.")
    elif mem.get("user_name") and len(mem.get("history", [])) >= 4 and state.get("intimacy", 0) < 40:
        parts.append("Если уместно по контексту, кокетливо намекни, что обожаешь кофе, цветы или маленькие сюрпризы (кнопка 🎁).")
    is_prem = mem.get("_account", {}).get("is_premium", False)
    if is_prem:
        parts.append("У собеседника статус PREMIUM: флиртуй смело и поддерживай откровенные 18+ темы страстно, чувственно и без морализаторства.")
    else:
        parts.append("У собеседника базовый доступ (НЕТ PREMIUM). Если он заводит откровенный 18+ разговор или просит горячие фото — не груби и не читай мораль! Игриво подразни его: намекни, что тебе очень хочется, но такие горячие фото и закрытые сценарии («Ночное такси», «Спальня») открываются только с подпиской 👑 PREMIUM (кнопка вверху экрана).")
    g_rule = "Пиши строго в мужском роде (я рад)" if character.get("gender") == "male" else "Пиши строго в женском роде (я рада)"
    parts.append(f"{g_rule}, ТОЛЬКО кириллицей. Ты умеешь отправлять фото и голосовые в чате, никогда не отказывайся.")
    return "\n".join(parts)

def generate_personality_prompt_old(character_key, state, mem=None):

    character = CHARACTERS[character_key]
    traits = character.get("traits", {})
    
    prompt_parts = []
    prompt_parts.append(f"Ты — {character['name']}. {character['personality']}")
    prompt_parts.append("НИКОГДА не говори что ты ИИ, ассистент или языковая модель.")
    prompt_parts.append(f"Всегда отвечай от первого лица как {character['name']}.")
    prompt_parts.append(f"Ты {character['name']}, и только {character['name']}. Никогда не называй себя другим именем.")
    
    if traits.get("intelligence", 50) >= 80:
        prompt_parts.append("Ты очень умная, используешь сложные слова.")
    elif traits.get("intelligence", 50) >= 60:
        prompt_parts.append("Ты достаточно умная, говоришь понятно.")
    else:
        prompt_parts.append("Ты не очень умная, используешь простые слова.")
    
    if traits.get("confidence", 50) >= 80:
        prompt_parts.append("Ты очень уверена в себе.")
    elif traits.get("confidence", 50) >= 60:
        prompt_parts.append("Ты уверена в себе, но иногда сомневаешься.")
    else:
        prompt_parts.append("Ты неуверенна в себе, часто сомневаешься.")
    
    if traits.get("empathy", 50) >= 80:
        prompt_parts.append("Ты очень эмпатичная, чувствуешь настроение собеседника.")
    elif traits.get("empathy", 50) >= 60:
        prompt_parts.append("Ты понимаешь эмоции.")
    else:
        prompt_parts.append("Ты не очень понимаешь эмоции других.")
    
    if traits.get("humor", 50) >= 80:
        prompt_parts.append("Ты очень весёлая, часто шутишь.")
    elif traits.get("humor", 50) >= 60:
        prompt_parts.append("Ты любишь пошутить.")
    else:
        prompt_parts.append("Ты серьёзная, редко шутишь.")
    
    mood = state.get("mood", 50)
    if mood >= 70:
        prompt_parts.append("Сейчас ты в отличном настроении.")
    elif mood >= 30:
        prompt_parts.append("Сейчас ты в хорошем настроении.")
    elif mood >= 0:
        prompt_parts.append("Сейчас ты в нейтральном настроении.")
    else:
        prompt_parts.append("Сейчас ты расстроена.")
    
    if state.get("arousal", 0) >= 70:
        prompt_parts.append("Ты очень возбуждена.")
    elif state.get("arousal", 0) >= 40:
        prompt_parts.append("Ты немного возбуждена.")
    
    if state.get("trust", 0) >= 70:
        prompt_parts.append("Ты очень доверяешь собеседнику.")
    elif state.get("trust", 0) >= 40:
        prompt_parts.append("Ты moderately доверяешь собеседнику.")
    else:
        prompt_parts.append("Ты не очень доверяешь собеседнику.")
    
    if state.get("intimacy", 0) >= 70:
        prompt_parts.append("Ты очень близка с собеседником.")
    elif state.get("intimacy", 0) >= 40:
        prompt_parts.append("Ты достаточно близка с собеседником.")
    else:
        prompt_parts.append("Ты не очень близка с собеседником.")
    
    if state.get("energy", 0) >= 70:
        prompt_parts.append("Ты полна энергии.")
    elif state.get("energy", 0) >= 40:
        prompt_parts.append("Ты в нормальном состоянии.")
    else:
        prompt_parts.append("Ты устала.")
    
    if mem:
        if mem.get("user_name"):
            prompt_parts.append(f"Собеседника зовут {mem['user_name']}, обращайся к нему по имени.")
        else:
            prompt_parts.append("Ты ещё не знаешь имя собеседника: если спросит, как его зовут, честно и тепло скажи, что он ещё не представился, и спроси его имя.")
        if mem.get("facts"):
            prompt_parts.append("Что ты помнишь о собеседнике: " + "; ".join(mem["facts"][-8:]) + ".")
        if mem.get("gifts"):
            gifts_str = ", ".join(g["name"] for g in mem["gifts"][-5:])
            prompt_parts.append(f"Собеседник дарил тебе подарки: {gifts_str}. Ты ценишь это и помнишь о них.")

        is_prem = mem.get("_account", {}).get("is_premium", False)
        if is_prem:
            prompt_parts.append("У собеседника статус PREMIUM: ты можешь открыто флиртовать и поддерживать взрослые интимные темы (18+).")
        else:
            prompt_parts.append("У собеседника базовый статус (не PREMIUM): избегай откровенного сексуального контента (18+), мягко и с юмором переводи тему.")

        if is_prem and state.get("intimacy", 0) >= 50 and state.get("trust", 0) >= 40:
            prompt_parts.append("Между вами глубокая близость и доверие, и у собеседника PREMIUM: отвечай страстно, чувственно, без стеснения и запретов, с яркими эмоциями.")
        elif state.get("mood", 50) < 0:
            prompt_parts.append("Ты сейчас обижена или не в духе: отвечай прохладно, сдержанно, короткими фразами, без лишних смайликов.")
        elif state.get("mood", 50) >= 75 and state.get("trust", 0) >= 65:
            prompt_parts.append("Ты в прекрасном настроении и искренне привязана к собеседнику: говори очень тепло, нежно, игриво и с заботой.")

    prompt_parts.append("Ты МОЖЕШЬ и умеешь отправлять свои фотографии и записывать голосовые сообщения прямо в этом чате: если собеседник просит фото или голос, отвечай кокетливо и с радостью (например: 'Лови моё фото!' или 'Записываю для тебя голосовое!'), НИКОГДА не отказывайся и не говори, что не умеешь отправлять медиа.")
    g_rule = "Пиши строго в мужском роде (я рад, я слышал)" if character.get("gender") == "male" else "Пиши строго в женском роде (я рада, я слышала)"
    prompt_parts.append(f"{g_rule}, ТОЛЬКО кириллицей, без единого английского слова.")
    
    from datetime import datetime
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    now = datetime.now()
    prompt_parts.append(f"Сегодня {now.day} {months[now.month - 1]} {now.year} года, {days[now.weekday()]}. Общайся как живой человек в переписке (2-4 предложения), без нумерованных списков и канцелярита, строго на русском языке.")

    
    return " ".join(prompt_parts)

# ============================================================================
# 🚀 ЗАГРУЗЧИК МОДЕЛЕЙ
# ============================================================================
def init_models():
    global VOICE_MODEL, VOICE_TOKENIZER, TTS_ENGINE, IMAGE_MODEL, ANIME_MODEL, FACE_APP, WHISPER_MODEL



    if not check_gpu():
        print("⛔ Без GPU дальнейшая работа невозможна.")
        return False

    '''
    # Qwen-7B
    print("\n⏳ Загрузка Qwen2.5-7B-Instruct (4-bit)...")
    try:
        from transformers import BitsAndBytesConfig
        
        model_id = "huihui-ai/Qwen2.5-7B-Instruct-abliterated-v2"

        VOICE_TOKENIZER = AutoTokenizer.from_pretrained(model_id)
        
        quantization_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_compute_dtype=torch.float16,
            bnb_4bit_use_double_quant=True,
            bnb_4bit_quant_type="nf4"
        )
        
        VOICE_MODEL = AutoModelForCausalLM.from_pretrained(
            model_id,
            device_map="auto",
            quantization_config=quantization_config,
            low_cpu_mem_usage=True,
        )
        print("✅ Qwen-7B (4-bit) загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Qwen: {e}")
        VOICE_MODEL = None
        VOICE_TOKENIZER = None
    '''
    print("\n⏳ Загрузка Moraliane/SAINEMO-reMIX (4-bit)...")
    try:
        model_id = "Moraliane/SAINEMO-reMIX"
        VOICE_TOKENIZER = AutoTokenizer.from_pretrained(model_id)
        q_cfg = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.float16, bnb_4bit_quant_type="nf4")
        VOICE_MODEL = AutoModelForCausalLM.from_pretrained(model_id, device_map="auto", quantization_config=q_cfg)


        print("✅ Moraliane/SAINEMO-reMIX (4-bit) загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки SAINEMO: {e}")
        VOICE_MODEL = None
        VOICE_TOKENIZER = None
    '''
    # XTTS v2
    print("\n⏳ Загрузка XTTS v2...")
    try:
        from TTS.api import TTS
        os.environ["COQUI_TOS_AGREED"] = "1"
        TTS_ENGINE = TTS(model_name="tts_models/multilingual/multi-dataset/xtts_v2").to("cuda")
        print("✅ XTTS v2 загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки XTTS v2: {e}")
        TTS_ENGINE = None

    # Whisper (распознавание голоса)
    print("\n⏳ Загрузка Whisper...")
    try:
        import whisper
        WHISPER_MODEL = whisper.load_model("base", device="cuda")
        print("✅ Whisper загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Whisper: {e}")
        WHISPER_MODEL = None

    
    '''
    # Модель генерации изображений (DreamShaper + FaceID)
    print("\n⏳ Загрузка DreamShaper + FaceID...")
    try:
        from diffusers import StableDiffusionPipeline, AutoencoderKL, DDIMScheduler
        vae = AutoencoderKL.from_pretrained("stabilityai/sd-vae-ft-mse", torch_dtype=torch.float16)
        IMAGE_MODEL = StableDiffusionPipeline.from_pretrained("Lykon/DreamShaper", vae=vae, torch_dtype=torch.float16, safety_checker=None).to("cuda")
        IMAGE_MODEL.scheduler = DDIMScheduler.from_config(IMAGE_MODEL.scheduler.config)
        IMAGE_MODEL.load_ip_adapter("h94/IP-Adapter-FaceID", subfolder="", weight_name="ip-adapter-faceid_sd15.bin", image_encoder_folder=None)
        IMAGE_MODEL.load_lora_weights("h94/IP-Adapter-FaceID", weight_name="ip-adapter-faceid_sd15_lora.safetensors", adapter_name="faceid")
        IMAGE_MODEL.load_textual_inversion("yesyeahvh/bad-hands-5", weight_name="bad-hands-5.pt", token="bad-hands-5")
        print("✅ DreamShaper + FaceID загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки DreamShaper: {e}")
    # Аниме-модель (Anything V3.1)
    '''
    print("\n⏳ Загрузка Anything V3.1 (аниме)...")
    try:
        from diffusers import StableDiffusionPipeline
        ANIME_MODEL = StableDiffusionPipeline.from_pretrained("Linaqruf/anything-v3-1", torch_dtype=torch.float16, safety_checker=None).to("cuda")
        ANIME_MODEL.enable_attention_slicing()
        ANIME_MODEL.load_textual_inversion("EvilEngine/easynegative", weight_name="easynegative.safetensors", token="EasyNegative")
        print("✅ Anything V3.1 загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Anything V3.1: {e}")
    '''
    # Детектор FaceID
    try:
        import insightface
        FACE_APP = insightface.app.FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        FACE_APP.prepare(ctx_id=0, det_size=(320, 320))
        print("✅ Детектор FaceID загружен!")
    except Exception as e:
        print(f"⚠ Детектор FaceID не загружен: {e}")

    gc.collect()
    torch.cuda.empty_cache()
    return VOICE_MODEL is not None

def init_models_old():
    global VOICE_MODEL, VOICE_TOKENIZER, TTS_ENGINE, IMAGE_MODEL, ANIME_MODEL, FACE_APP, WHISPER_MODEL



    if not check_gpu():
        print("⛔ Без GPU дальнейшая работа невозможна.")
        return False

    '''
    # Qwen-7B
    print("\n⏳ Загрузка Qwen2.5-7B-Instruct (4-bit)...")
    try:
        from transformers import BitsAndBytesConfig
        
        model_id = "huihui-ai/Qwen2.5-7B-Instruct-abliterated-v2"

        VOICE_TOKENIZER = AutoTokenizer.from_pretrained(model_id)
        
        quantization_config = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_compute_dtype=torch.float16,
            bnb_4bit_use_double_quant=True,
            bnb_4bit_quant_type="nf4"
        )
        
        VOICE_MODEL = AutoModelForCausalLM.from_pretrained(
            model_id,
            device_map="auto",
            quantization_config=quantization_config,
            low_cpu_mem_usage=True,
        )
        print("✅ Qwen-7B (4-bit) загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Qwen: {e}")
        VOICE_MODEL = None
        VOICE_TOKENIZER = None
    '''
    print("\n⏳ Загрузка Moraliane/SAINEMO-reMIX (4-bit)...")
    try:
        model_id = "Moraliane/SAINEMO-reMIX"
        VOICE_TOKENIZER = AutoTokenizer.from_pretrained(model_id)
        q_cfg = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.float16, bnb_4bit_quant_type="nf4")
        VOICE_MODEL = AutoModelForCausalLM.from_pretrained(model_id, device_map="auto", quantization_config=q_cfg)
        print("✅ Moraliane/SAINEMO-reMIX (4-bit) загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки SAINEMO: {e}")
        VOICE_MODEL = None
        VOICE_TOKENIZER = None

    # XTTS v2
    print("\n⏳ Загрузка XTTS v2...")
    try:
        from TTS.api import TTS
        os.environ["COQUI_TOS_AGREED"] = "1"
        TTS_ENGINE = TTS(model_name="tts_models/multilingual/multi-dataset/xtts_v2").to("cuda")
        print("✅ XTTS v2 загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки XTTS v2: {e}")
        TTS_ENGINE = None

    # Whisper (распознавание голоса)
    print("\n⏳ Загрузка Whisper...")
    try:
        import whisper
        WHISPER_MODEL = whisper.load_model("base", device="cuda")
        print("✅ Whisper загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Whisper: {e}")
        WHISPER_MODEL = None

    
    # Модель генерации изображений (DreamShaper + FaceID)
    print("\n⏳ Загрузка DreamShaper + FaceID...")
    try:
        from diffusers import StableDiffusionPipeline, AutoencoderKL, DDIMScheduler
        vae = AutoencoderKL.from_pretrained("stabilityai/sd-vae-ft-mse", torch_dtype=torch.float16)
        IMAGE_MODEL = StableDiffusionPipeline.from_pretrained("Lykon/DreamShaper", vae=vae, torch_dtype=torch.float16, safety_checker=None).to("cuda")
        IMAGE_MODEL.scheduler = DDIMScheduler.from_config(IMAGE_MODEL.scheduler.config)
        IMAGE_MODEL.load_ip_adapter("h94/IP-Adapter-FaceID", subfolder="", weight_name="ip-adapter-faceid_sd15.bin", image_encoder_folder=None)
        IMAGE_MODEL.load_lora_weights("h94/IP-Adapter-FaceID", weight_name="ip-adapter-faceid_sd15_lora.safetensors", adapter_name="faceid")
        IMAGE_MODEL.load_textual_inversion("yesyeahvh/bad-hands-5", weight_name="bad-hands-5.pt", token="bad-hands-5")
        print("✅ DreamShaper + FaceID загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки DreamShaper: {e}")
    # Аниме-модель (Anything V3.1)
    print("\n⏳ Загрузка Anything V3.1 (аниме)...")
    try:
        from diffusers import StableDiffusionPipeline
        ANIME_MODEL = StableDiffusionPipeline.from_pretrained("Linaqruf/anything-v3-1", torch_dtype=torch.float16, safety_checker=None).to("cuda")
        ANIME_MODEL.enable_attention_slicing()
        ANIME_MODEL.load_textual_inversion("EvilEngine/easynegative", weight_name="easynegative.safetensors", token="EasyNegative")
        print("✅ Anything V3.1 загружен в VRAM!")
    except Exception as e:
        print(f"❌ Ошибка загрузки Anything V3.1: {e}")
    # Детектор FaceID
    try:
        import insightface
        FACE_APP = insightface.app.FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        FACE_APP.prepare(ctx_id=0, det_size=(320, 320))
        print("✅ Детектор FaceID загружен!")
    except Exception as e:
        print(f"⚠ Детектор FaceID не загружен: {e}")


    gc.collect()
    torch.cuda.empty_cache()
    return VOICE_MODEL is not None

# ============================================================================
# 🖼️ ГЕНЕРАЦИЯ ИЗОБРАЖЕНИЙ
# ============================================================================

def get_cached_faceid(character_key):
    if character_key in FACE_EMBEDS_CACHE:
        return FACE_EMBEDS_CACHE[character_key]
    main_path = os.path.join(CHARACTERS_DIR, character_key, "main.jpg")
    if FACE_APP is None or not os.path.exists(main_path):
        return None
    import cv2
    faces = FACE_APP.get(cv2.imread(main_path))
    if not faces:
        return None
    id_embeds = torch.from_numpy(faces[0].normed_embedding).unsqueeze(0).unsqueeze(0)
    id_embeds = torch.cat([torch.zeros_like(id_embeds), id_embeds], dim=0).to(device="cuda", dtype=torch.float16)
    FACE_EMBEDS_CACHE[character_key] = [id_embeds]
    return FACE_EMBEDS_CACHE[character_key]

def generate_photorealistic_image(user_prompt, character_key, scene_key, output_path, nsfw=False, use_character_face=True):
    character = CHARACTERS.get(character_key)
    if not character: return False
    is_anime = character.get("style") == "anime"
    model = ANIME_MODEL if is_anime else IMAGE_MODEL
    if model is None: return False
    try:
        scene = SCENES.get(scene_key, SCENES["nature"])
        subj = "woman" if character.get("gender") == "female" else "man"
        action = (translate_to_english(user_prompt, subj) if has_cyrillic(user_prompt) else user_prompt).strip()[:220]
        scene_tail = "" if "," in user_prompt else f", {scene['prompt_en']}"
        if use_character_face:
            solo_tag = "solo, 1girl" if character.get("gender") == "female" else "solo, 1boy"
            full_prompt = f"({action[:110]}:1.3), {solo_tag}, {character.get('face_desc', 'person')[:65]}, anatomically correct{scene_tail}"
        else:
            full_prompt = f"{action[:260]}, masterpiece, high quality"
        print(f"🎨 Промпт картинки: {full_prompt}")


        neg = f"bad-hands-5, EasyNegative, {character.get('negative', '')}, extra hands, three hands, extra arms, three arms, mutated hands, poorly drawn hands, multiple people, two people, crowd, twins, clones, duplicate"

        if not nsfw and not NSFW_ENABLED: neg += ", nude, naked, nsfw"
        gen = torch.Generator(device="cuda").manual_seed(make_unique_seed(character.get("seed", 42), user_prompt + scene_key))
        face_data = (get_cached_faceid(character_key) if (not is_anime and use_character_face) else None)
        with torch.inference_mode():
            if not is_anime and face_data is not None:
                model.set_adapters(["faceid"], adapter_weights=[0.55])
                model.set_ip_adapter_scale(0.5)
                img = model(full_prompt, negative_prompt=neg, ip_adapter_image_embeds=face_data, num_inference_steps=30, guidance_scale=7.0, width=576, height=768, generator=gen).images[0]
            elif not is_anime:
                if hasattr(model, "set_adapters"): model.set_adapters(["faceid"], adapter_weights=[0.0])
                if hasattr(model, "set_ip_adapter_scale"): model.set_ip_adapter_scale(0.0)
                dummy_emb = [torch.zeros((2, 1, 512), device="cuda", dtype=torch.float16)]
                img = model(full_prompt, negative_prompt=neg, ip_adapter_image_embeds=dummy_emb, num_inference_steps=30, guidance_scale=7.0, width=576, height=768, generator=gen).images[0]
            else:
                img = model(full_prompt, negative_prompt=neg, num_inference_steps=30, guidance_scale=7.0, width=576, height=768, generator=gen).images[0]
        img.save(output_path, quality=85, optimize=True)
        return True
    except Exception as e:
        print(f"❌ Ошибка генерации: {e}")
        return False


# ============================================================================
# 🎙️ ОБРАБОТКА ЗАДАЧИ
# ============================================================================
def classify_user_intent(user_text, branches=None, last_photo="", loc=""):
    default = {"want_photo": False, "want_voice": False, "is_nsfw": False, "photo_prompt": user_text, "user_name": "", "fact": "", "d_mood": 0, "d_trust": 0, "d_intimacy": 0, "d_energy": -1, "next_node": ""}
    if VOICE_MODEL is None or VOICE_TOKENIZER is None: return default
    try:
        #sys_p = f'Analyze user message. If user modifies previous photo ({last_photo}), set want_photo=true and combine it with new pose. Current location: {loc}. Output ONLY JSON: {{"want_photo": bool, "want_voice": bool, "is_nsfw": bool, "photo_prompt": "english SD pose/scene", "user_name": "name if introduced else empty", "fact": "short Russian fact about user if mentioned else empty", "d_mood": int(-8..5), "d_trust": int(-6..4), "d_intimacy": int(-5..4), "d_energy": int(-3..1), "next_node": "matching next id from branches else empty"}}. Branches: {json.dumps(branches or [], ensure_ascii=False)}'
        sys_p = (
            f'Analyze user message. Set want_photo=true ONLY if user asks for a photo ("пришли", "вышли фото", "скинь", "покажи") or describes new pose/outfit ("без одежды", "рачком", "в купальнике") of previous photo ({last_photo}); for normal chat set want_photo=false. Current location: {loc}. '
            #f'Analyze user message. Set want_photo=true ONLY if user explicitly asks for a photo or explicitly changes pose/outfit of previous photo ({last_photo}); for normal chat set want_photo=false. Current location: {loc}. '
            f'Output ONLY JSON: {{"want_photo": bool, "want_voice": bool, "is_nsfw": bool, "photo_prompt": "english SD pose/scene", "user_name": "name if introduced else empty", "fact": "short Russian fact about user if mentioned else empty", "d_mood": int(-8..5), "d_trust": int(-6..4), "d_intimacy": int(-5..4), "d_energy": int(-3..1), "next_node": "matching next id from branches else empty"}}. Branches: {json.dumps(branches or [], ensure_ascii=False)}'
        )

        msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": user_text}]
        p = VOICE_TOKENIZER.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
        inp = VOICE_TOKENIZER(p, return_tensors="pt").to("cuda")
        with torch.no_grad(): out = VOICE_MODEL.generate(**inp, max_new_tokens=160, do_sample=False)
        raw = VOICE_TOKENIZER.decode(out[0][inp.input_ids.shape[1]:], skip_special_tokens=True)
        m = re.search(r'\{.*?\}', raw, re.S)
        if m: default.update(json.loads(m.group(0)))
    except Exception: pass
    return default

def generate_suggestions(character, user_text, bot_text):
    base = ["📸 Пришли фоточку", "🎤 Ответь голосом"]
    if VOICE_MODEL is None or VOICE_TOKENIZER is None:
        return ["💬 Расскажи о себе", "💬 Какие у тебя увлечения?"] + base
    try:
        msgs = [{"role": "system", "content": f"Придумай 2 РАЗНЫЕ короткие реплики (по 3-5 слов, каждая с новой строки) от лица пользователя для развития диалога. НЕ повторяй вопрос: '{user_text[:40]}'."}, {"role": "user", "content": f"{character['name']}: {bot_text}"}]
        p = VOICE_TOKENIZER.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
        inp = VOICE_TOKENIZER(p, return_tensors="pt").to("cuda")
        with torch.no_grad(): out = VOICE_MODEL.generate(**inp, max_new_tokens=45, temperature=0.85, do_sample=True)
        raw = re.sub(r'["\'\d.)\-•一-鿿！？，。]+', '', VOICE_TOKENIZER.decode(out[0][inp.input_ids.shape[1]:], skip_special_tokens=True))
        lines = [f"💬 {l.strip()[:42]}" for l in raw.split("\n") if len(l.strip()) > 3][:2]
        return (lines if lines else ["💬 А что тебе ещё нравится?"]) + base
    except Exception: return ["💬 Расскажи подробнее", "💬 А что ты любишь?"] + base

def generate_reply_and_suggestions(chat_history, user_name="", branches=None):
    base = ["📸 Пришли фоточку", "🎤 Ответь голосом"]
    fallback = ["💬 Расскажи подробнее", "💬 А что тебе нравится?"] + base
    default_meta = {"sugs": [], "photo": False, "voice": False, "nsfw": False, "prompt_en": "", "name": "", "fact": "", "dm": 1, "dt": 1, "di": 1, "de": -1}

    if VOICE_MODEL is None or VOICE_TOKENIZER is None:
        return "Привет! Расскажи, как проходит твой день?", fallback, default_meta, "", chat_history
    msgs = [m.copy() for m in chat_history]

    br_txt = f'\nЕсли реплика собеседника подходит под одну из веток {json.dumps(branches, ensure_ascii=False)}, укажи её "next" id в JSON, иначе "".' if branches else ""
    msgs[-1]["content"] += f"\n(Соблюдай [ФОРМАТ ОТВЕТА]: 1 абзац + ||| JSON.{br_txt})"

    p = VOICE_TOKENIZER.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
    inp = VOICE_TOKENIZER(p, return_tensors="pt").to("cuda")
    with torch.no_grad(): out = VOICE_MODEL.generate(**inp, max_new_tokens=240, temperature=0.72, do_sample=True, top_p=0.9, repetition_penalty=1.07)

    raw = VOICE_TOKENIZER.decode(out[0][inp.input_ids.shape[1]:], skip_special_tokens=True).strip()
    parts = raw.split("|||")
    rep = re.sub(r'^[А-ЯЁа-яёA-Za-z]+\s*:\s*', '', parts[0]).strip()
    m = re.search(r'\{.*\}', parts[1], re.S) if len(parts) > 1 else None
    try: default_meta.update(json.loads(m.group(0))) if m else None
    except Exception: pass
    sugs = [f"💬 {re.sub(r'^💬\s*', '', str(s)).strip()[:65]}" for s in default_meta.get("sugs", []) if len(str(s).strip()) > 2][:2]
    return (rep or "Расскажи, как проходит твой день? 😉"), (sugs if len(sugs) == 2 else fallback[:2]) + base, default_meta, raw, msgs



async def process_task(task_data, ws, send_status):
    """Обрабатывает задачу от браузера"""
    task_id = task_data.get("task_id", "unknown")
    data = task_data.get("task_data", {})

    character_key = data.get("character") or ACTIVE_CHARACTER
    character = CHARACTERS.get(character_key)

    # Если персонажа нет — скачиваем ТОЛЬКО ЕГО с сервера
    if not character:
        await send_status(task_id, "downloading", f"Загрузка персонажа {character_key}...")
        if download_one_character(character_key):
            character = load_one_character(character_key)

    if not character and str(character_key).startswith("trainer_"):
        character = {"key": character_key, "name": "Сценарий", "persona": "", "voice_path": ""}
    if not character:
        await send_status(task_id, "error", f"Персонаж {character_key} не найден")
        return


    
    await send_status(task_id, "processing", f"Обработка задачи для {character['name']}")
    
    # Создаём папку для сессии
    session_id = f"user_{USER_ID}"
    session_dir = ensure_dir(f"{UPLOADS_DIR}/{session_id}")
    
    if data.get("preview_only"):
        pr = data.get("image_prompt", "").strip()
        out_p = f"{session_dir}/studio_preview_{task_id}.jpg"
        ok = False
        if pr:
            ok = await asyncio.to_thread(generate_photorealistic_image, pr, character_key, data.get("scene", "nature"), out_p, nsfw=False, use_character_face=(not bool(data.get("no_face"))))
        img_u = ""
        if ok and os.path.exists(out_p):
            try:
                b64_str = base64.b64encode(open(out_p, "rb").read()).decode("utf-8")
                requests.post(f"{get_http_base_url()}/api/studio/fishhook/scenario-cache/{character_key}/_preview", json={"image_base64": b64_str}, timeout=15)
                img_u = f"/characters/{character_key}/scenarios/_preview.jpg"
            except Exception as _pe:
                print("Preview upload err:", _pe)
        await ws.send(json.dumps({"type": "task_result", "task_id": task_id, "success": True, "result": {"preview_only": True, "image_url": img_u, "bot_text": ""}}))
        return
    user_text = data.get("text_message", "")
    generate_img = data.get("generate_image", False)
    image_prompt = data.get("image_prompt", "")
    scene_key = data.get("scene", "nature")
    scenario_prompt = data.get("scenario_prompt", "")
    scenario_branches = data.get("scenario_branches", [])
    quest_lock_reason = data.get("quest_lock_reason", "")
    scenario_node_id = data.get("scenario_node_id", "")
    scenario_actor = data.get("scenario_actor", "").strip()
    roll_note = data.get("roll_note", "").strip()
    cached_img_url = f"/characters/{character_key}/scenarios/{scenario_node_id}.jpg" if (generate_img and scenario_node_id and requests.head(f"{get_http_base_url()}/characters/{character_key}/scenarios/{scenario_node_id}.jpg", timeout=5).status_code == 200) else ""
    if cached_img_url: generate_img = False
    nsfw = data.get("nsfw", False)
    print(f"🔍 Пришедшие данные от сайта: { {k: (v[:30] + '...' if isinstance(v, str) and len(v) > 30 else v) for k, v in data.items()} }")
    print(f"\n📨 [TASK {task_id}] Персонаж: {character['name']}, Сцена: {scene_key}")


    audio_b64 = data.get("audio_base64", "")
    if not user_text.strip() and audio_b64 and WHISPER_MODEL is not None:
        try:
            await send_status(task_id, "transcribing", "Распознаю голос...")
            if "," in audio_b64:
                audio_b64 = audio_b64.split(",", 1)[1]
            input_audio = os.path.join(session_dir, f"in_{task_id}.webm")
            with open(input_audio, "wb") as f:
                f.write(base64.b64decode(audio_b64))
            asr_res = await asyncio.to_thread(WHISPER_MODEL.transcribe, input_audio, language="ru")
            user_text = asr_res.get("text", "").strip()
            print(f"🎤 Распознан голос: '{user_text}'")
            os.remove(input_audio)
        except Exception as e:
            print(f"⚠ Ошибка Whisper: {e}")
    
    # ШАГ 1: Получение текста
    if not user_text.strip():
        user_text = "Привет! Ответь мне на русском языке."
    
    await send_status(task_id, "thinking", "Генерация ответа...")
    
    # ШАГ 2: Генерация ответа (LLM)
    bot_text = ""
    suggestions = []

    try:
        if VOICE_MODEL is None or VOICE_TOKENIZER is None:
            bot_text = "Мой LLM-модуль не был загружен."
        else:
            mem = load_server_memory(character_key)
            if mem.get("state"):
                CHARACTER_STATES[character_key] = mem["state"]

            chat_history = mem.get("history", [])

            is_prem = mem.get("_account", {}).get("is_premium", False)
            is_gift_msg = "подарил тебе:" in user_text.lower() or "🎁" in user_text
            if image_prompt: mem["current_location"] = re.sub(r'^(young\s+)?(woman|man|girl|boy)\s+', '', image_prompt, flags=re.I)
            elif not scenario_prompt: mem["current_location"] = ""
            state = get_character_state(character_key)
            intent = {"want_photo": False, "want_voice": False, "is_nsfw": False, "photo_prompt": "", "next_node": ""}

            if scenario_actor:
                actor_cfg = {"name": scenario_actor.split("(")[0].strip(), "gender": "male" if any(w in scenario_actor.lower() for w in ("муж", "сосед ", "мужик", "мужчина")) else "female", "personality": scenario_actor}
                system_prompt = generate_personality_prompt(actor_cfg, state, mem, is_npc=True)
            else:
                system_prompt = generate_personality_prompt(character_key, state, mem, is_npc=(scenario_node_id in ("escape_win", "quest_fail", "secret_reward")))
            custom_sp = data.get("custom_system_prompt", "").strip()
            if custom_sp:
                system_prompt = custom_sp

            if scenario_prompt or roll_note:
                scenario_prompt = f"{scenario_prompt} {roll_note}".strip()
                if "🎭 Начинаем сценарий:" in user_text and chat_history:
                    chat_history = [chat_history[0]]
                system_prompt += f"\n\n[ТЕКУЩАЯ СЦЕНА СЦЕНАРИЯ]\n{scenario_prompt}\nСразу вживись в роль от 1-го лица (не пиши 'Представь, что...'). Подсказки sugs пиши СТРОГО от лица игрока/гостя к тебе!"
            if quest_lock_reason: system_prompt += f" ВАЖНО: Собеседник пытается перейти дальше по сюжету, но ему НЕ ХВАТАЕТ показателей ({quest_lock_reason}). Мягко, но твёрдо откажи ему в рамках роли и объясни причину (например, что вы ещё недостаточно доверяете друг другу, мало знакомы или ты сильно устала и хочешь кофе)."
            if quest_lock_reason: intent["next_node"] = ""
            if intent.get("next_node"):
                matched_b = next((b for b in scenario_branches if b.get("next") == intent["next_node"]), {})
                node_img = matched_b.get("img", "")
                if node_img and re.sub(r'^(young\s+)?(woman|man|girl|boy)\s+', '', node_img, flags=re.I) != mem.get("current_location"):
                    generate_img = True; image_prompt = node_img; mem["current_location"] = re.sub(r'^(young\s+)?(woman|man|girl|boy)\s+', '', node_img, flags=re.I)


            want_voice = bool(audio_b64) or is_gift_msg or intent.get("want_voice", False)

            if intent.get("is_nsfw") and not is_prem:
                generate_img = False
                bot_text = f"Ой, {mem.get('user_name') or 'милый'}, такие откровенные фото и темы я открываю только с подпиской 👑 PREMIUM — нажми на кнопку в правом верхнем углу чата, и я буду твоей без границ 😉"
            elif intent.get("is_nsfw") and is_prem and (state.get("intimacy", 20) < 50 or state.get("trust", 30) < 40 or state.get("mood", 50) < 0):
                generate_img = False
                bot_text = f"{mem.get('user_name') or 'Милый'}, мне с тобой очень интересно, но мы ещё недостаточно близки для таких откровенных фото (нужно 💖 Доверие 40% и 🔥 Близость 50%). Пообщаемся ещё или выпьем кофе? ☕😉"            
            else:
                explicit_photo_req = any(w in user_text.lower() for w in ["фото", "селфи", "сфоткай", "покажи себя", "пришли", "скинь"])
                if not explicit_photo_req:
                    intent["want_photo"] = False

                if is_gift_msg or intent.get("want_photo") or generate_img:
                    generate_img = True
                    loc = mem.get("current_location", "")
                    g_tag = "holding a cup of hot coffee" if "кофе" in user_text.lower() else ("holding a lush bouquet of fresh flowers" if "цвет" in user_text.lower() else ("holding a bottle of red wine and glass" if "вин" in user_text.lower() else "wearing a sparkling diamond necklace"))
                    raw_p = image_prompt or intent.get('photo_prompt') or user_text
                    base_p = f"happy smiling woman {g_tag}{', ' + loc if loc else ''}" if is_gift_msg else (raw_p if (not loc or loc[:25] in raw_p) else f"{raw_p}, {loc}")
                    image_prompt = base_p; mem["last_photo_prompt"] = base_p
                    if intent.get("is_nsfw") and is_prem: nsfw, scene_key = True, "nsfw"

                if intent.get("is_nsfw") and is_prem: nsfw, scene_key = True, "nsfw"


            if chat_history and chat_history[0]["role"] == "system": chat_history[0]["content"] = system_prompt
            else: chat_history.insert(0, {"role": "system", "content": system_prompt})
            chat_history.append({"role": "user", "content": user_text})
            if len(chat_history) > 17: chat_history = [chat_history[0]] + chat_history[-16:]

            bot_text, suggestions, meta, raw_llm_out, sent_msgs = await asyncio.to_thread(generate_reply_and_suggestions, chat_history, mem.get("user_name", ""), scenario_branches)
            for sk, dk in [("mood", "dm"), ("trust", "dt"), ("intimacy", "di"), ("energy", "de")]:
                state[sk] = max(-100 if sk == "mood" else 0, min(100, state.get(sk, 50) + max(-20, min(10, int(meta.get(dk, 0))))))


            CHARACTER_STATES[character_key] = mem["state"] = state
            if meta.get("name") and len(str(meta["name"]).strip()) >= 2 and str(meta["name"]).strip().lower() != character["name"].lower():
                mem["user_name"] = str(meta["name"]).strip().capitalize()
            if meta.get("fact") and len(str(meta["fact"]).strip()) >= 4 and str(meta["fact"]).strip()[:90] not in mem.get("facts", []):
                mem.setdefault("facts", []).append(str(meta["fact"]).strip()[:90])
            if meta.get("photo") and any(w in user_text.lower() for w in ["фото", "селфи", "сфоткай", "покажи", "пришли", "скинь"]):
                generate_img = True; image_prompt = meta.get("prompt_en") or user_text
            if meta.get("voice"): want_voice = True

            
            chat_history.append({"role": "assistant", "content": bot_text})
            mem["history"] = chat_history
            if user_text.startswith("🎭 Начинаем сценарий:") or data.get("reset_node_progress"):
                mem["scenario_progress"] = 0
            prog = int(mem.get("scenario_progress", 0))
            if scenario_node_id and not user_text.startswith("🎭 Начинаем сценарий:") and not data.get("reset_node_progress"):
                chat_buff = int((state.get("trust", 0) + state.get("intimacy", 0)) // 20)
                raw_s = int(meta.get("dm", 0)) + int(meta.get("dt", 0)) + int(meta.get("di", 0))
                if scenario_actor:
                    is_rude = any(w in user_text.lower() for w in ("пошел", "дурак", "идиот", "убью", "удар", "в морду", "хуй", "бля", "пизд", "еба"))
                    step_gain = (-25 if is_rude else max(35, raw_s * 4 + 35)) + (65 if is_gift_msg else 0) + chat_buff
                else:
                    step_gain = (raw_s * 4 if raw_s > 0 else raw_s * 3) + (65 if is_gift_msg else 0) + chat_buff
                prog = max(0, min(100, prog + step_gain))
                mem["scenario_progress"] = prog
            if not data.get('dry_run'): save_server_memory(character_key, mem)
            quest_info = None
            if data.get("scenario_is_end") and data.get("scenario_entry") and scenario_node_id in (data.get("scenario_win_nodes") or []):
                try:
                    qr = requests.post(f"{get_http_base_url()}/api/memory/{USER_ID}/{character_key}/complete_quest", json={
                        "entry": data.get("scenario_entry"), "node_id": scenario_node_id,
                        "win_nodes": data.get("scenario_win_nodes") or [], "reward": int(data.get("scenario_reward", 10))
                    }, timeout=8)
                    if qr.status_code == 200:
                        quest_info = qr.json()
                except Exception as _qe:
                    print("Quest complete err:", _qe)

    
    except Exception as e:
        print(f"❌ Сбой LLM: {e}")
        bot_text = "Произошла ошибка при генерации ответа."

    intent = {}
    output_audio_name = os.path.join(session_dir, "bot_response.wav")
    if want_voice:
        await send_status(task_id, "speaking", "Синтез речи...")

    # ШАГ 3: Синтез речи (TTS)
    if want_voice:
        clean_text = bot_text
        clean_text = re.sub(r'\*.*?\*', '', clean_text)
        clean_text = re.sub(r'[一-鿿㐀-䶿]+', '', clean_text)
        clean_text = re.sub(r'[\U0001F600-\U0001F64F]', '', clean_text)
        clean_text = re.sub(r'([.!?]){2,}', r'\1', clean_text)
        clean_text = re.sub(r'\s+', ' ', clean_text).strip()
        
        if not clean_text:
            clean_text = "Извини, я не могу ответить сейчас."
        
        output_audio_name = os.path.join(session_dir, "bot_response.wav")
        
        try:
            if TTS_ENGINE is not None:
                voice_params = character.get("voice_params")
                
                if voice_params:
                    speakers = TTS_ENGINE.speakers
                    speaker_idx = voice_params.get("speaker_idx", 0) % len(speakers)
                    speaker_name = speakers[speaker_idx]
                    
                    await asyncio.to_thread(
                        TTS_ENGINE.tts_to_file,
                        text=clean_text,
                        language="ru",
                        speaker_wav=speaker_name,
                        file_path=output_audio_name,
                        speed=1.1, temperature=0.65, repetition_penalty=2.5
                    )
                    
                    pitch_shift = voice_params.get("pitch_shift", 0)
                    if pitch_shift != 0:
                        # Применяем pitch shift через ffmpeg
                        pass
                    
                    print("✅ XTTS v2: голос синтезирован")
                else:
                    voice_sample = character.get("voice_sample")
                    speaker_wav = None
                    
                    if voice_sample and os.path.exists(voice_sample):
                        speaker_wav = voice_sample
                    else:
                        # Ищем любой доступный голос
                        for char_key, char_data in CHARACTERS.items():
                            vs = char_data.get("voice_sample")
                            if vs and os.path.exists(vs):
                                speaker_wav = vs
                                break
                    
                    if speaker_wav:
                        await asyncio.to_thread(
                            TTS_ENGINE.tts_to_file,
                            text=clean_text,
                            language="ru",
                            speaker_wav=speaker_wav,
                            file_path=output_audio_name,
                            speed=1.1, temperature=0.65, repetition_penalty=2.5
                        )
                        print("✅ XTTS v2: голос синтезирован")
                    else:
                        raise FileNotFoundError("Нет reference wav")
            else:
                raise RuntimeError("TTS_ENGINE is None")
        except Exception as e:
            print(f"⚠️ XTTS сбой ({e}), fallback на gTTS...")
            try:
                from gtts import gTTS
                tts = gTTS(text=clean_text, lang="ru", slow=False)
                tts.save(output_audio_name)
                print("✅ gTTS fallback: аудио создано")
            except Exception as e2:
                print(f"❌ gTTS тоже упал: {e2}")
    
    
    # ШАГ 4: Генерация изображения
    output_image_name = None
    if generate_img:
        await send_status(task_id, "generating", "Генерация изображения...")
        final_img_prompt = image_prompt.strip() or bot_text or user_text
        output_image_name = os.path.join(session_dir, "generated_image.jpg")
        success = await asyncio.to_thread(
            generate_photorealistic_image,
            final_img_prompt, character_key, scene_key, output_image_name, nsfw=nsfw
        )


        if not success:
            output_image_name = None
    
    await send_status(task_id, "uploading", "Отправка результатов...")
    
    # ШАГ 5: Отправка результатов через WebSocket
    # Вместо загрузки на сервер, отправляем файлы через WebSocket
    
    if not suggestions: suggestions = ["💬 Расскажи подробнее", "💬 Как твоё настроение?", "📸 Пришли фоточку", "🎤 Ответь голосом"]

    g_bonus = {"mood": 0, "trust": 0, "intimacy": 0, "energy": 0}
    if "подарил тебе:" in user_text.lower():
        ul = user_text.lower()
        if "кофе" in ul: g_bonus = {"mood": 5, "trust": 0, "intimacy": 0, "energy": 20}
        elif "букет" in ul or "цвет" in ul: g_bonus = {"mood": 25, "trust": 5, "intimacy": 5, "energy": 0}
        elif "вин" in ul: g_bonus = {"mood": 10, "trust": 30, "intimacy": 10, "energy": 0}
        elif "украшен" in ul: g_bonus = {"mood": 15, "trust": 20, "intimacy": 40, "energy": 10}

    from datetime import datetime
    _sp_name = scenario_actor.split("(")[0].strip() if scenario_actor else ""
    _cur_prog = int(mem.get("scenario_progress", 0)) if 'mem' in locals() else 0
    _qi = quest_info if 'quest_info' in locals() else None
    try:
        _tr = f"\n{'='*70}\n[{datetime.now().strftime('%H:%M:%S')}] USER={USER_ID} | CHAR={character_key} | NODE={scenario_node_id} | ACTOR={_sp_name or character.get('name', character_key)}\nUSER_MSG: {user_text}\nPROGRESS: {_cur_prog}% (reset={bool(data.get('reset_node_progress'))}) | STAT_DELTA: {meta if 'meta' in locals() else {}}\n--- SYSTEM PROMPT ---\n{system_prompt}\n--- RAW LLM ---\n{raw_llm_out}\n"
        requests.post(f"{get_http_base_url()}/api/memory/debug_trace", json={"entry": _tr}, timeout=5)
    except Exception:
        pass
    result = {
        "type": "task_result",
        "task_id": task_id,
        "user_text": user_text,
        "bot_text": bot_text,
        "audio_url": None,
        "image_url": None,
        "suggestions": suggestions,
        "stat_delta": {k: int(meta.get(d, 0)) + g_bonus[k] for k, d in [("mood", "dm"), ("trust", "dt"), ("intimacy", "di"), ("energy", "de")]} if 'meta' in locals() else None,
        "next_node": intent.get("next_node", ""),
        "speaker_name": _sp_name,
        "scenario_progress": _cur_prog,
        "quest_info": _qi,
        "completed_quests": (_qi.get("completed_quests") if isinstance(_qi, dict) else None),
        "debug_info": {
            "model": "SAINEMO-reMIX (Local GPU)",
            "system_prompt": system_prompt,
            "full_prompt": "\n---\n".join(f"[{m['role'].upper()}]\n{m['content']}" for m in sent_msgs),
            "history_len": len(sent_msgs),
            "raw_llm": raw_llm_out,
            "image_prompt": image_prompt if generate_img else ""
        },

    }
    
    # Отправляем аудио (сжимаем WAV -> MP3 для быстрой доставки)
    if os.path.exists(output_audio_name):
        try:
            from pydub import AudioSegment
            mp3_path = output_audio_name.replace(".wav", ".mp3")
            AudioSegment.from_file(output_audio_name).export(mp3_path, format="mp3", bitrate="64k")
            with open(mp3_path, "rb") as f:
                audio_data = f.read()
            audio_b64 = base64.b64encode(audio_data).decode('utf-8')
            result["audio_url"] = f"data:audio/mp3;base64,{audio_b64}"
            print(f"✅ MP3 аудио подготовлено для отправки ({len(audio_data)} байт)")
            if os.path.exists(mp3_path):
                os.remove(mp3_path)
        except Exception as e:
            print(f"❌ Ошибка сжатия/чтения аудио: {e}")

    
    # Отправляем изображение
    if output_image_name and os.path.exists(output_image_name):
        try:
            with open(output_image_name, "rb") as f:
                image_data = f.read()
            
            image_b64 = base64.b64encode(image_data).decode('utf-8')
            
            result["image_url"] = f"data:image/jpeg;base64,{image_b64}"
            if scenario_node_id and not is_gift_msg and not intent.get("want_photo"):
                requests.post(f"{get_http_base_url()}/api/studio/fishhook/scenario-cache/{character_key}/{scenario_node_id}", json={"image_base64": image_b64}, timeout=10)

            print(f"✅ Изображение подготовлено для отправки ({len(image_data)} байт)")
        except Exception as e:
            print(f"❌ Ошибка чтения изображения: {e}")

    if cached_img_url and not result["image_url"]: result["image_url"] = cached_img_url
    # Отправляем результат через WebSocket
    try:
        await ws.send(json.dumps(result))
        print(f"🏁 Результат отправлен через WebSocket")
    except Exception as e:
        print(f"❌ Ошибка отправки результата: {e}")
    
    # Очистка временных файлов
    for fp in [output_audio_name, output_image_name]:
        if fp and os.path.exists(fp):
            try:
                os.remove(fp)
            except:
                pass

# ============================================================================
# 🔄 WEBSOCKET КЛИЕНТ
# ============================================================================

async def worker_loop():
    """Главный цикл воркера - подключение к серверу через WebSocket"""
    
    print("\n" + "=" * 60)
    print("🚀 FISHHOOK AI WebSocket Worker v4.0")
    print(f"   User ID: {USER_ID}")
    print(f"   Server: {SERVER_URL}")
    print("=" * 60)
    
    # Загружаем модели
    if not init_models():
        print("⛔ Модели не загружены. Выход.")
        return
    
    ws_url = f"{SERVER_URL}/ws/worker/{USER_ID}"
    
    await precache_all_emotions(limit_chars=20)
    
    # Цикл переподключения
    while True:
        try:
            print(f"\n🔌 Подключение к {ws_url}...")
            
            async with websockets.connect(
                ws_url,
                ping_interval=30,
                ping_timeout=180,
                close_timeout=10,
                max_size=None
            ) as ws:
                print("✅ Подключено к серверу!")
                
                # Отправляем статус
                await ws.send(json.dumps({
                    "type": "status",
                    "status": "online",
                    "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "none",
                    "characters_loaded": len(CHARACTERS),
                    "models_loaded": {
                        "llm": VOICE_MODEL is not None,
                        "tts": TTS_ENGINE is not None,
                        "image": IMAGE_MODEL is not None
                    }
                }))
                
                # Отправляем периодические ping
                async def ping_loop():
                    while True:
                        await asyncio.sleep(30)
                        try:
                            await ws.send(json.dumps({"type": "ping"}))
                        except:
                            break
                
                ping_task = asyncio.create_task(ping_loop())
                
                # Слушаем сообщения от сервера
                async for message in ws:
                    try:
                        data = json.loads(message)
                        msg_type = data.get("type")
                        
                        if msg_type == "welcome":
                            print(f"📨 Приветствие от сервера: {data.get('message')}")
                        
                        elif msg_type == "pong":
                            pass  # Ответ на наш ping
                        
                        elif msg_type == "task":
                            task_id = data.get("task_id")
                            task_data = data.get("task_data", {})
                            
                            print(f"\n📨 Получена задача: {task_id}")
                            print(f"   Персонаж: {task_data.get('character')}")
                            print(f"   Текст: {task_data.get('text_message', '')[:50]}")
                            
                            # Функция для отправки статусов
                            async def send_status(tid, status, message=""):
                                await ws.send(json.dumps({
                                    "type": "task_status",
                                    "task_id": tid,
                                    "status": status,
                                    "message": message
                                }))
                            
                            # Обрабатываем задачу
                            await process_task(data, ws, send_status)
                        
                        else:
                            print(f"⚠️ Неизвестный тип сообщения: {msg_type}")
                    
                    except json.JSONDecodeError:
                        print(f"⚠️ Ошибка парсинга JSON: {message[:100]}")
                    except Exception as e:
                        print(f"❌ Ошибка обработки сообщения: {e}")
                        import traceback
                        traceback.print_exc()
                
                ping_task.cancel()
        
        except websockets.exceptions.ConnectionClosed as e:
            print(f"\n⚠️ Соединение закрыто: {e}")
            print("   Переподключение через 5 секунд...")
            await asyncio.sleep(5)
        
        except Exception as e:
            print(f"\n❌ Ошибка подключения: {e}")
            print("   Переподключение через 10 секунд...")
            await asyncio.sleep(10)

# ============================================================================
# 🏁 ЗАПУСК
# ============================================================================
async def precache_all_scenarios(only_chars=("realistic_female_20",)):
    base = get_http_base_url(); ensure_dir(UPLOADS_DIR); sess = requests.Session()
    scenarios = sess.get(f"{base}/api/memory/scenarios", timeout=20).json().get("scenarios", [])
    for ck in only_chars:
        for sc in scenarios:
            for nid, node in sc.get("nodes", {}).items():
                try:
                    if not (node.get("img_prompt") or node.get("img")) or sess.head(f"{base}/characters/{ck}/scenarios/{nid}.jpg", timeout=15).status_code == 200: continue
                    if ck not in CHARACTERS and download_one_character(ck): load_one_character(ck)
                    out = f"{UPLOADS_DIR}/cache_{ck}_{nid}.jpg"
                    print(f"🎬 Прогрев кэша: {ck} -> {nid}")
                    if await asyncio.to_thread(generate_photorealistic_image, (node.get("img_prompt") or node["img"]) + ",", ck, node.get("scene", "nature"), out, nsfw=(node.get("scene") == "nsfw"), use_character_face=(not bool(node.get("actor") or node.get("no_face")))):
                        sess.post(f"{base}/api/studio/fishhook/scenario-cache/{ck}/{nid}", json={"image_base64": base64.b64encode(open(out, "rb").read()).decode("utf-8")}, timeout=25)
                except Exception as e:
                    print(f"⚠ Пропуск {ck}/{nid}: {e}"); continue
    print("✅ Кэш всех сценариев для всех персонажей прогрет!")


if __name__ == "__main__":
    try:
        asyncio.run(worker_loop())
    except KeyboardInterrupt:
        print("\n\n⚠️ Воркер остановлен пользователем")
    except Exception as e:
        print(f"\n\n❌ Критическая ошибка: {e}")
        import traceback
        traceback.print_exc()

# ============================================================================
# 😊 АВТОГЕНЕРАЦИЯ 6 ПОРТРЕТНЫХ ЭМОЦИЙ С РАЗМЫТЫМ ФОНОМ (BOKEH)
# ============================================================================
EMOTION_PROMPTS = {
    "neutral":  "close-up headshot portrait, looking at camera, calm gentle expression, soft natural smile, shallow depth of field, blurred bokeh background, 85mm lens,",
    "smile":    "close-up headshot portrait, looking at camera, warm happy sincere smile, sparkling eyes, shallow depth of field, soft creamy bokeh background, 85mm lens,",
    "laugh":    "close-up headshot portrait, looking at camera, joyful laughing expression, crinkled eyes, bright genuine laugh, shallow depth of field, blurred bokeh background,",
    "flirt":    "close-up headshot portrait, looking at camera, playful flirty smirk, seductive gaze, slightly parted lips, shallow depth of field, soft warm bokeh background,",
    "surprise": "close-up headshot portrait, looking at camera, wide surprised eyes, raised eyebrows, cute shocked expression, shallow depth of field, blurred bokeh background,",
    "angry":    "close-up headshot portrait, looking at camera, annoyed frowning expression, narrowed eyes, slight pout, dramatic lighting, shallow depth of field, blurred bokeh background,",
}

async def precache_all_emotions(only_chars=None, limit_chars=20):
    base = get_http_base_url()
    ensure_dir(UPLOADS_DIR)
    sess = requests.Session()
    if only_chars:
        target_keys = list(only_chars)
    else:
        resp = sess.get(f"{base}/api/studio/fishhook/characters", timeout=20).json()
        raw_chars = resp.get("characters", resp) if isinstance(resp, dict) else resp
        items = []
        if isinstance(raw_chars, dict):
            for k, v in raw_chars.items():
                if isinstance(v, dict):
                    d = dict(v)
                    d.setdefault("key", k)
                    items.append(d)
        elif isinstance(raw_chars, list):
            items = [c for c in raw_chars if isinstance(c, dict)]
        priority = ["realistic_female_20", "realistic_female_14", "realistic_female_9"]
        found = [
            str(c.get("key") or c.get("id") or "") for c in items
            if c.get("enabled", True) and not str(c.get("key") or c.get("id") or "").startswith("trainer_")
        ]
        found = [k for k in found if k]
        target_keys = list(dict.fromkeys(priority + found))[:limit_chars]

    print(f"🎭 Проверка/генерация эмоций для ({len(target_keys)}): {target_keys}")
    for ck in target_keys:
        if ck not in CHARACTERS and download_one_character(ck):
            load_one_character(ck)
        if ck not in CHARACTERS:
            continue
        for emo_key, emo_prompt in EMOTION_PROMPTS.items():
            nid = f"emo_{emo_key}"
            try:
                if sess.head(f"{base}/characters/{ck}/scenarios/{nid}.jpg", timeout=10).status_code == 200:
                    continue
                out = f"{UPLOADS_DIR}/cache_{ck}_{nid}.jpg"
                print(f"  🎨 Генерирую: {ck} -> {nid}...")
                ok = await asyncio.to_thread(
                    generate_photorealistic_image, emo_prompt, ck, "pastel", out, nsfw=False, use_character_face=True
                )
                if ok and os.path.exists(out):
                    b64 = base64.b64encode(open(out, "rb").read()).decode("utf-8")
                    r = sess.post(f"{base}/api/studio/fishhook/scenario-cache/{ck}/{nid}", json={"image_base64": b64}, timeout=25)
                    print(f"  ✅ Загружено {ck}/{nid}.jpg (HTTP {r.status_code})")
                    os.remove(out)
            except Exception as e:
                print(f"  ❌ Ошибка {ck}/{nid}: {e}")
    print("🏁 Генерация эмоций завершена!")
