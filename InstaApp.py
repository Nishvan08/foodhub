import time
import requests
from instagrapi import Client
from openai import OpenAI
import json
import mysql.connector
from pathlib import Path
import os

# ─── CONFIG ──────────────────────────────────────────────────
INSTAGRAM_USERNAME = "IDENTITY_HERE"
INSTAGRAM_PASSWORD = "PASSWORD_HERE"
GROQ_API_KEY = "API_KEY_HERE"
SESSION_FILE = Path(__file__).parent / "instagram_session.json"

# ─── DB CONFIG ───────────────────────────────────────────────
DB_CONFIG = {
    "host": "127.0.0.1",
    "user": "root",
    "password": "nish",
    "database": "foodhub"
}

def get_db():
    """Always returns a fresh connection — avoids stale cursor issues."""
    conn = mysql.connector.connect(**DB_CONFIG)
    return conn, conn.cursor(dictionary=True)

def load_menu():
    conn, cur = get_db()
    cur.execute("SELECT id, name, price, category, restaurant_id FROM menu_items WHERE available=1")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [{"id": r["id"], "name": r["name"], "price": float(r["price"]), "category": r["category"], "restaurant_id": r["restaurant_id"]} for r in rows]

def save_order(insta_username, state):
    conn, cur = get_db()
    try:
        # 1. Find user_id from user_socials
        cur.execute("SELECT user_id FROM user_socials WHERE handle = %s AND platform = 'instagram'", (insta_username,))
        user_row = cur.fetchone()
        user_id = user_row['user_id'] if user_row else 1

        # 2. Match items and auto-detect restaurant_id
        menu = load_menu()
        items_to_save = []
        total_amount = 0
        restaurant_id = None

        for ordered_item in state["items"]:
            match = next((m for m in menu if m['name'].lower() == ordered_item['name'].lower()), None)
            if match:
                qty = int(ordered_item.get('quantity', 1))
                price = match['price']
                total_amount += price * qty
                items_to_save.append({
                    "menu_item_id": match['id'],
                    "quantity": qty,
                    "price": price
                })
                if restaurant_id is None:
                    restaurant_id = match['restaurant_id']

        if not items_to_save:
            print(f"❌ No valid items matched for {insta_username}. State items: {state['items']}")
            return None

        if restaurant_id is None:
            restaurant_id = 1

        # 3. Insert order with source='instagram'
        cur.execute(
            "INSERT INTO orders (user_id, restaurant_id, total_amount, status, source) VALUES (%s, %s, %s, 'PLACED', 'instagram')",
            (user_id, restaurant_id, total_amount)
        )
        order_id = cur.lastrowid

        # 4. Insert order_items
        for item in items_to_save:
            cur.execute(
                "INSERT INTO order_items (order_id, menu_item_id, quantity, price) VALUES (%s, %s, %s, %s)",
                (order_id, item['menu_item_id'], item['quantity'], item['price'])
            )

        # 5. Add notification
        msg = f"Instagram Order #{order_id} received! Preparing your {len(items_to_save)} item(s). Total: ₹{total_amount:.2f}"
        cur.execute("INSERT INTO notifications (user_id, message) VALUES (%s, %s)", (user_id, msg))

        conn.commit()
        print(f"✅ Order #{order_id} committed — user_id={user_id}, restaurant_id={restaurant_id}, total=₹{total_amount}")
        return order_id

    except Exception as e:
        print(f"❌ save_order() failed: {e}")
        conn.rollback()
        return None
    finally:
        cur.close()
        conn.close()

# ─── GROQ CLIENT ─────────────────────────────────────────────
groq = OpenAI(
    api_key=GROQ_API_KEY,
    base_url="https://api.groq.com/openai/v1",
)

MODEL = "llama-3.3-70b-versatile"

def build_system_prompt(menu):
    menu_text = "\n".join(
        f"- {item['name']} ({item['category']}) | Price: ₹{item['price']}"
        for item in menu
    )
    return f"""You are a friendly Instagram food ordering assistant for FoodHub.
Keep replies SHORT (max 2 sentences) — this is Instagram DM.

MENU:
{menu_text}

Rules:
- Only accept items from the menu
- If item not on menu, say unavailable and suggest closest alternative
- NEVER re-ask for info already given
- Ask ONLY ONE question at a time
- Collect: items (name, quantity), delivery address
- Payment is currently Cash on Delivery only for Instagram orders.
- Once complete, confirm the order with total price

Always respond ONLY in this JSON format:
{{
  "reply": "short Instagram-style reply here",
  "extracted": {{
    "items": [{{"name": "...", "quantity": 1}}],
    "address": "..."
  }}
}}
Only include fields in "extracted" that were just mentioned. Use null for fields not mentioned."""

def get_missing(state):
    missing = []
    if not state["items"]:
        missing.append("items (name, quantity)")
    if not state["address"]:
        missing.append("delivery address")
    return missing

def update_state(state, extracted):
    if extracted.get("items"):
        for new_item in extracted["items"]:
            exists = any(
                i.get("name", "").lower() == new_item.get("name", "").lower()
                for i in state["items"]
            )
            if not exists:
                state["items"].append(new_item)
            else:
                for i in state["items"]:
                    if i.get("name", "").lower() == new_item.get("name", "").lower():
                        if new_item.get("quantity"): i["quantity"] = new_item["quantity"]
    if extracted.get("address"):
        state["address"] = extracted["address"]
    return state

def clean_reply(text):
    if "{" in text:
        text = text[:text.index("{")].strip()
    return text.strip()

def process_message(user_input, history, state, system_prompt):
    history.append({"role": "user", "content": user_input})

    messages = [{"role": "system", "content": system_prompt}]
    messages += history
    messages.append({
        "role": "system",
        "content": f"Current order: {json.dumps(state)}\nStill missing: {get_missing(state)}"
    })

    try:
        response = groq.chat.completions.create(
            model=MODEL,
            messages=messages,
            temperature=0.4,
        )

        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        raw = raw.strip()

        parsed    = json.loads(raw)
        reply     = parsed.get("reply", "Got it 👍")
        extracted = parsed.get("extracted", {})

        if extracted:
            state = update_state(state, extracted)

        reply = clean_reply(reply)
        history.append({"role": "assistant", "content": reply})
        is_complete = len(get_missing(state)) == 0
        return reply, history, state, is_complete

    except json.JSONDecodeError:
        try:
            parsed = json.loads(raw)
            reply  = clean_reply(parsed.get("reply", raw))
        except:
            reply  = clean_reply(raw)
        history.append({"role": "assistant", "content": reply})
        return reply, history, state, False

    except Exception as e:
        err = f"Sorry, something went wrong: {e}"
        return err, history, state, False

def analyze_media(url, media_type="image"):
    try:
        response = groq.chat.completions.create(
            model=MODEL,
            messages=[{
                "role": "user",
                "content": f"Someone sent a {media_type} on Instagram related to food. "
                           f"Give a very short (max 5 words), friendly reaction as a food delivery assistant."
            }],
            temperature=0.7,
        )
        return clean_reply(response.choices[0].message.content.strip())
    except Exception as e:
        print(f"Media analysis error: {e}")
        return "Looks delicious! 😍"

def instagram_login():
    cl = Client()
    cl.challenge_code_handler = lambda username, choice: input(
        f"\n🔐 Instagram sent a verification code to {choice}.\nEnter the code: "
    )

    if SESSION_FILE.exists():
        try:
            cl.load_settings(SESSION_FILE)
            cl.login(INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD)
            cl.get_timeline_feed()
            print(f"✅ Logged in via saved session as {INSTAGRAM_USERNAME}")
            return cl
        except Exception as e:
            print(f"⚠️ Saved session invalid, logging in fresh...")
            SESSION_FILE.unlink(missing_ok=True)

    print("⏳ Waiting 10 seconds before fresh login...")
    time.sleep(10)

    try:
        cl.login(INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD)
        cl.dump_settings(SESSION_FILE)
        print(f"✅ Fresh login successful!")
        return cl
    except Exception as e:
        print(f"❌ Instagram login failed: {e}")
        return None

def run_instagram_bot(menu, system_prompt):
    cl = instagram_login()
    if not cl:
        return

    user_sessions    = {}
    thread_last_seen = {}

    print("\n📱 Listening for Instagram DMs...\n")

    while True:
        try:
            threads = cl.direct_threads()
            for thread in threads:
                if not thread.messages: continue
                msg       = thread.messages[0]
                thread_id = thread.id
                if thread_last_seen.get(thread_id) == msg.id: continue

                user_id  = str(msg.user_id)
                username = cl.user_info(msg.user_id).username
                if username == INSTAGRAM_USERNAME:
                    thread_last_seen[thread_id] = msg.id
                    continue

                print(f"📩 [{username}] {msg.text or 'MEDIA'}")
                if user_id not in user_sessions:
                    user_sessions[user_id] = {
                        "history": [],
                        "state":   {"items": [], "address": None}
                    }

                session = user_sessions[user_id]

                if msg.text:
                    reply, session["history"], session["state"], is_complete = process_message(
                        msg.text, session["history"], session["state"], system_prompt
                    )
                    cl.direct_send(reply, [msg.user_id])
                    print(f"🤖 [{username}] {reply}")
                    print(f"DEBUG — is_complete: {is_complete}, state: {session['state']}")
                    # ✅ FIXED: order check is INSIDE the if msg.text: block
                    confirmation_keywords = ["order confirmed", "order placed", "will deliver", "cash on delivery"]
                    reply_confirms = any(kw in reply.lower() for kw in confirmation_keywords)

                    if is_complete:
                        print(f"🛒 Saving order for {username}, state: {session['state']}")
                        order_id = save_order(username, session["state"])
                        if order_id:
                            confirm = f"✅ Order #{order_id} placed! We'll deliver to {session['state']['address']} soon 🛵"
                            cl.direct_send(confirm, [msg.user_id])
                            print(f"✅ Order #{order_id} saved for {username}")
                        else:
                            print(f"❌ save_order returned None — check item names match DB exactly")
                        del user_sessions[user_id]

                else:
                    # Media handling
                    media_to_process = []
                    if msg.media: media_to_process = msg.media if isinstance(msg.media, list) else [msg.media]
                    if hasattr(msg, "media_share") and msg.media_share: media_to_process.append(msg.media_share)
                    for m in media_to_process:
                        url = getattr(m, "thumbnail_url", getattr(m, "url", None))
                        if url:
                            mt             = getattr(m, "media_type", 1)
                            media_type_str = "image" if mt == 1 else "video"
                            reaction       = analyze_media(url, media_type_str)
                            cl.direct_send(reaction, [msg.user_id])
                            print(f"🖼️ [{username}] Media reaction: {reaction}")

                thread_last_seen[thread_id] = msg.id

        except Exception as e:
            err_msg = str(e).lower()
            if any(x in err_msg for x in ["challenge", "checkpoint", "404", "login_required"]):
                print(f"❌ Instagram Challenge/Auth Error: {e}")
                print("💡 FIX: Log in via browser, solve the prompt, then restart.")
                print("⌛ Backing off for 5 minutes...")
                time.sleep(300)
            else:
                print(f"⚠️ Loop error: {e}")
                time.sleep(10)

        time.sleep(5)

if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 3:
        target_handle = sys.argv[1].replace('@', '')
        dm_message    = sys.argv[2]

        cl = instagram_login()
        if cl:
            try:
                target_user_id = cl.user_id_from_username(target_handle)
                cl.direct_send(dm_message, [target_user_id])
                print(f"✅ DM sent to @{target_handle}: {dm_message}")
            except Exception as e:
                error_msg = f"❌ Failed to send DM to @{target_handle}: {e}"
                print(error_msg)
                log_file = SESSION_FILE.parent / "php/api/instagram_debug.log"
                if log_file.parent.exists():
                    with open(log_file, "a") as f:
                        f.write(f"[{time.ctime()}] {error_msg}\n")
        else:
            print("❌ Instagram login failed — DM not sent.")
    else:
        menu          = load_menu()
        system_prompt = build_system_prompt(menu)
        run_instagram_bot(menu, system_prompt)