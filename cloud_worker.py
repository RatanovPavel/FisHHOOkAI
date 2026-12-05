import os, json, re, time, base64, asyncio, requests, websockets

WS_URL = os.getenv("WS_URL", "ws://localhost:8000/ws/worker/SYSTEM_WORKER")
API_BASE = os.getenv("API_BASE", "http://localhost:8000")
LLM_URL = os.getenv("LLM_URL", "https://vsegpt.ru")
LLM_KEY = os.getenv("LLM_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "OMF-Gemma3-27B-abliterated")

PRICES = {"OMF-Gemma3-27B-abliterated": (0.15, 0.15), "OMF-gemma3-27b-abliterated-dpo": (0.15, 0.15), "OMF-R-Moraliane/SAINEMO-reMIX": (0.10, 0.10), "deepseek/deepseek-v4.1-flash-alt": (0.09, 0.36), "nousresearch/hermes-4-405b": (0.15, 0.45)}
STRUCTURED = {"deepseek/deepseek-v4.1-flash-alt", "meta-llama/llama-3.3-70b-structured", "qwen/qwen-2.5-72b-structured"}

def call_llm(messages, chosen_model=None):
    t0 = time.time()
    primary = chosen_model or LLM_MODEL
    models = [primary] + [m for m in ["OMF-Gemma3-27B-abliterated", "OMF-gemma3-27b-abliterated-dpo", "OMF-R-Moraliane/SAINEMO-reMIX", "deepseek/deepseek-v4.1-flash-alt"] if m != primary]
    if not LLM_KEY:
        return json.dumps({"reply": "Настрой LLM_KEY 😉", "suggestions": ["Привет!", "Как дела?"]}, ensure_ascii=False), {"model": "none", "elapsed": 0, "cost_rub": 0, "tokens": "0/0"}
    for m_id in models:
        try:
            payload = {"model": m_id, "messages": messages, "temperature": 0.72, "frequency_penalty": 0.25, "max_tokens": 350}
            if m_id in STRUCTURED: payload["response_format"] = {"type": "json_object"}
            r = requests.post(LLM_URL, headers={"Authorization": f"Bearer {LLM_KEY}", "Content-Type": "application/json"}, json=payload, timeout=30)
            j = r.json()
            if "choices" in j and j["choices"][0]["message"].get("content", "").strip() not in ("", "{}"):
                elapsed = round(time.time() - t0, 2)
                u = j.get("usage", {})
                p_tok, c_tok = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
                pin, pout = PRICES.get(m_id, (0.15, 0.15))
                raw_cost = u.get("cost") if u.get("cost") is not None else (p_tok * pin + c_tok * pout) / 1_000_000.0
                return j["choices"][0]["message"]["content"], {"model": m_id, "elapsed": elapsed, "cost_rub": round(float(raw_cost), 4), "tokens": f"{p_tok}->{c_tok}"}
        except Exception as e:
            print(f"⚠ Error ({m_id}): {e}")
    return json.dumps({"reply": "Задумалась на секунду 😉 Напиши ещё раз!", "suggestions": ["О чём задумалась?", "Какие планы?"]}, ensure_ascii=False), {"model": "fallback", "elapsed": round(time.time() - t0, 2), "cost_rub": 0, "tokens": "0/0"}

async def make_voice_b64(text, gender="female"):
    try:
        import edge_tts
        clean = re.sub(r'[\*\#\_\U0001F600-\U0001F64F]', '', text).strip()
        if not clean: return None
        voice = "ru-RU-DmitryNeural" if gender == "male" else "ru-RU-SvetlanaNeural"
        out = f"/tmp/tts_{int(time.time()*1000)}.mp3"
        await edge_tts.Communicate(clean, voice).save(out)
        b64 = base64.b64encode(open(out, "rb").read()).decode("utf-8")
        os.remove(out)
        return f"data:audio/mp3;base64,{b64}"
    except Exception: return None

async def handle_task(task, ws):

async def handle_task(task, ws):
    tid, d = task.get("task_id"), task.get("task_data", {})
    uid, ck = d.get("user_id", "guest"), d.get("character", "realistic_female_20")
    txt, sc_prompt, node_id = d.get("text_message", ""), d.get("scenario_prompt", ""), d.get("scenario_node_id", "")
    gen_img, img_prompt, dbg_model = d.get("generate_image", False), d.get("image_prompt", ""), d.get("debug_model")
    cfg = json.load(open(f"/app/characters/{ck}/config.json", encoding="utf-8")) if os.path.exists(f"/app/characters/{ck}/config.json") else {"name": ck}
    mem = requests.get(f"{API_BASE}/api/memory/{uid}/{ck}", timeout=5).json().get("memory", {})
    if img_prompt: mem["current_location"] = re.sub(r'^(young\s+)?(woman|man|girl|boy)\s+', '', img_prompt, flags=re.I)
    is_scene_step = any(txt.startswith(x) for x in ("🎭", "👊", "☕", "🚕", "🏃", "🏠", "💋"))
    loc_now = mem.get("current_location", "")
    scene_txt = sc_prompt if (sc_prompt and is_scene_step) else (loc_now or "свободная переписка в чате")
    pers = re.sub(r'(?:Общайся профессионально|Говорит спокойно)[^.]*\.', '', cfg.get('personality', '')).strip()
    sys_p = (f"{pers}\n\nТвой стиль общения:\n"
             f"- Переписываешься в мессенджере: сообщения живые, естественные, без канцелярита и книжных оборотов.\n"
             f"- Говоришь как живой 18-летний человек, а не как психолог или диктор.\n"
             f"- Обращаешься к собеседнику строго на «ты» (используй «ты», «тебе», «пойдём», «расскажи»).\n\n"
             f"Текущая сцена: {scene_txt}\n\n"
             f"Технические правила вывода:\n"
             f"Отвечай ТОЛЬКО валидным JSON-объектом без markdown-разметки (без ```json).\n"
             f"Поле \"photo_prompt\" заполняй на английском языке только если \"want_photo\": true, иначе оставляй пустым.\n\n"
             f"Пример правильного формата:\n"
             f"{{\"reply\": \"Фух, вроде оторвались... Сердце до сих пор колотится. Слушай, тут за углом есть тихая кофейня, забежим погреться?\", "
             f"\"suggestions\": [\"Да, отличная идея, пошли туда\", \"Лучше давай сразу вызовем такси\"], "
             f"\"want_photo\": false, \"want_voice\": false, \"photo_prompt\": \"\"}}")
    hist = [{"role": "system", "content": sys_p}] + mem.get("history", [])[-8:] + [{"role": "user", "content": txt or "Привет!"}]
    raw, meta = await asyncio.to_thread(call_llm, hist, dbg_model)
    m = re.search(r'\{.*\}', raw, re.S)
    try:
        res_j = json.loads(m.group(0)) if m else None
    except Exception:
        res_j = None
    if not isinstance(res_j, dict) or not res_j.get("reply"):
        clean_txt = re.sub(r'^reply\s*:\s*', '', re.split(r'(?:suggestions|want_photo|want_voice|photo_prompt)\s*:', raw, flags=re.I)[0], flags=re.I).strip(' "\'\n{}')
        res_j = {"reply": clean_txt or "Ммм, расскажи подробнее 😉", "suggestions": ["Расскажи об этом подробнее", "А что тебе самой нравится?"], "want_photo": False, "want_voice": False, "photo_prompt": ""}
    reply = str(res_j.get("reply", "")).strip()
    raw_sugs = [s for s in res_j.get("suggestions", []) if isinstance(s, str) and len(s.strip()) > 2][:2]
    if len(raw_sugs) < 2: raw_sugs = ["Расскажи об этом подробнее", "А что тебе самой нравится?"]
    sugs = [f"💬 {s.strip()}" for s in raw_sugs] + ["📸 Пришли фоточку", "🎤 Ответь голосом"]
    mem["history"] = (mem.get("history", []) + [{"role": "user", "content": txt}, {"role": "assistant", "content": reply}])[-16:]
    requests.post(f"{API_BASE}/api/memory/{uid}/{ck}", json=mem, timeout=5)
    img_out = f"/characters/{ck}/scenarios/{node_id}.jpg" if (gen_img and node_id and os.path.exists(f"/app/characters/{ck}/scenarios/{node_id}.jpg")) else None
    aud_out = await make_voice_b64(reply, cfg.get("gender", "female")) if (res_j.get("want_voice") or "🎁" in txt or "🎤" in txt) else None
    dbg_img = img_prompt or (res_j.get("photo_prompt", "") if res_j.get("want_photo") else "")
    await ws.send(json.dumps({"type": "task_result", "task_id": tid, "user_text": txt, "bot_text": reply, "suggestions": sugs, "image_url": img_out, "audio_url": aud_out,
        "debug_info": {"system_prompt": sys_p, "history_len": len(hist), "raw_llm": raw, "image_prompt": dbg_img, **meta}}))

async def main():
    while True:
        try:
            async with websockets.connect(WS_URL, ping_interval=20) as ws:
                print("✅ SYSTEM_WORKER подключён к серверу!")
                async for msg in ws:
                    data = json.loads(msg)
                    if data.get("type") == "task": asyncio.create_task(handle_task(data, ws))
        except Exception as e:
            print(f"⚠ Reconnect: {e}"); await asyncio.sleep(3)

if __name__ == "__main__": asyncio.run(main())
