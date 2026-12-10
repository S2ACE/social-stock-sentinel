import asyncio
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import threading
from google import genai
from google.genai import types
import requests
from twikit import Client
import yfinance as yf

# ==========================================
# 🔑 1. 從 Render Environment Variables 讀取設定（完全免改 Code 換追蹤對象）
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
X_AUTH_TOKEN = os.environ.get("X_AUTH_TOKEN", "")
X_CT0 = os.environ.get("X_CT0", "")
TARGET_USERNAME = os.environ.get("TARGET_USERNAME", "aleabitoreddit")

CHECK_INTERVAL = 30  # 每 30 秒掃描一次
COOKIES_FILE = "x_cookies.json"

genai_client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 25000})


# ==========================================
# 🌐 2. Render 專用迷你網頁伺服器（防休眠 + 支援 GET / HEAD）
# ==========================================
class HealthCheckHandler(BaseHTTPRequestHandler):

  def do_GET(self):
    self.send_response(200)
    self.send_header("Content-type", "text/plain; charset=utf-8")
    self.end_headers()
    msg = f"Social Stock Sentinel is monitoring @{TARGET_USERNAME} 24/7!".encode("utf-8")
    self.wfile.write(msg)

  def do_HEAD(self):
    self.send_response(200)
    self.end_headers()

  def log_message(self, format, *args):
    return


def start_keepalive_server():
  port = int(os.environ.get("PORT", 10000))
  server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
  print(f"🌐 防休眠 Health Check 伺服器已啟動於 Port {port}")
  server.serve_forever()


# ==========================================
# 📈 3. Yahoo Finance 實時股價與 Gemini 分析推播
# ==========================================
def get_live_market_data(yf_symbol):
  if not yf_symbol or yf_symbol == "PRIVATE":
    return "未上市", "-", "-"
  try:
    stock = yf.Ticker(yf_symbol)
    hist = stock.history(period="1y").dropna(subset=["Close"])
    if hist.empty:
      return "無數據", "-", "-"
    latest_price = float(hist["Close"].iloc[-1])
    prev_price = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else latest_price
    daily_change_pct = ((latest_price - prev_price) / prev_price) * 100
    year_high = float(hist["High"].max())

    currency = "TWD" if ".TW" in yf_symbol else ("SEK" if ".ST" in yf_symbol else "USD")
    price_str = f"{latest_price:.2f} {currency}"
    sign = "🟢 +" if daily_change_pct >= 0 else "🔴 "
    change_str = f"{sign}{daily_change_pct:.2f}%"
    from_high_pct = ((latest_price - year_high) / year_high) * 100
    high_str = f"{year_high:.2f} ({from_high_pct:.1f}%)"
    return price_str, change_str, high_str
  except Exception:
    return "查詢失敗", "-", "-"


def analyze_and_push_sync(tweets_text):
  prompt = f"""
你是一位專業的全球對沖基金分析師。以下是 X (Twitter) 投資帳號 (@{TARGET_USERNAME}) 剛剛發布的最新貼文。
請提取出他提及的每一隻上市股票，判斷他係「睇升 (Bullish)」、「睇跌 (Bearish)」定「中立觀望 (Neutral)」，並用香港繁體中文（廣東話財經用語）濃縮原因與公司業務簡介。
如果是海外上市股票（例如台灣晶豪科 ESMT 為 3006.TW，瑞典 Sivers 為 SIVE.ST），請在 yahoo_ticker 提供正確的 Yahoo Finance 代號！

請嚴格遵守以下「信心指數 (conviction_score)」評分標準（1至10分）：
- 9-10分：明確表示買入/重倉/極度低估，且有具體財報、合約或估值數據支撐
- 7-8分：明確睇好方向，但屬宏觀/行業觀點或未有具體目標價
- 4-6分：中立觀望，或基本面與股價催化劑好壞參半
- 1-3分：明確看淡、減倉或清倉

如果這篇貼文純屬閒聊且無提及任何具體股票，請將 signals 設為空陣列 []。
請嚴格只輸出 JSON 格式（不要加 ```json 標籤）：
{{
  "overall_summary": "一句話總結最新貼文的核心交易訊號",
  "signals": [
    {{
      "ticker": "股票代號，例如 LITE",
      "yahoo_ticker": "Yahoo Finance 代號，例如 LITE, 3006.TW, SIVE.ST",
      "company_name": "公司名稱",
      "company_description": "用 1 至 2 句繁體中文簡介呢間公司嘅背景同核心業務",
      "sentiment": "睇升 (Bullish) 或 睇跌 (Bearish) 或 中立觀望 (Neutral)",
      "conviction_score": 8,
      "target_or_valuation": "目標價、估值或關鍵催化劑（如無提及填 未提及）",
      "reasoning_zh": "用繁體中文（廣東話財經用語）濃縮核心睇好或睇淡理據"
    }}
  ]
}}

最新貼文內容：
{tweets_text}
"""
  fast_models = [
      "gemini-3.1-flash-lite", "gemini-3.5-flash-lite",
      "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash",
  ]
  response = None
  for model_name in fast_models:
    try:
      response = genai_client.models.generate_content(
          model=model_name,
          contents=prompt,
          config=types.GenerateContentConfig(
              response_mime_type="application/json", temperature=0.0
          ),
      )
      break
    except Exception as e:
      print(f"⚠️ [{model_name}] 切換備援原因: {e}")
      continue

  if not response:
    print("⚠️ Gemini 通道暫時忙碌。")
    return

  clean_text = response.text.strip().removeprefix("```json").removesuffix("```").strip()
  result_data = json.loads(clean_text)

  if not result_data.get("signals"):
    print("ℹ️ 新貼文無提及具體股票，已略過推播。")
    return

  now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  embeds = []

  for s in result_data["signals"][:10]:
    yf_sym = s.get("yahoo_ticker", s.get("ticker"))
    price_str, change_str, high_str = get_live_market_data(yf_sym)
    color = 0x2ECC71 if ("睇升" in s["sentiment"] or "Bullish" in s["sentiment"]) else (
        0xE74C3C if ("睇跌" in s["sentiment"] or "Bearish" in s["sentiment"]) else 0x95A5A6
    )
    embeds.append({
        "title": f"⚡ ${s['ticker']} - {s['company_name']} ({s['sentiment']})",
        "description": f"🏢 **公司簡介：** {s.get('company_description', '')}",
        "color": color,
        "fields": [
            {"name": "🔥 信心指數", "value": f"`{s['conviction_score']} / 10`", "inline": True},
            {"name": "💰 實時股價", "value": f"`{price_str}` ({change_str})", "inline": True},
            {"name": "🏔️ 52週高位 (回調)", "value": f"`{high_str}`", "inline": True},
            {"name": "🎯 估值 / 催化劑", "value": str(s["target_or_valuation"]), "inline": False},
            {"name": "🧠 核心觀點", "value": str(s["reasoning_zh"]), "inline": False},
        ],
    })

  payload = {
      "username": f"AI 股市訊號雷達 (@{TARGET_USERNAME})",
      "content": f"## 🚨 @{TARGET_USERNAME} 剛剛發布新貼文！({now_str})\n**💡 核心重點：** {result_data['overall_summary']}",
      "embeds": embeds,
  }
  requests.post(DISCORD_WEBHOOK_URL, json=payload)
  print(f"✅ [{now_str}] 已完成分析並秒速推播到 Discord！")


async def monitor_loop():
  if X_AUTH_TOKEN and X_CT0:
    with open(COOKIES_FILE, "w", encoding="utf-8") as f:
      json.dump({"auth_token": X_AUTH_TOKEN, "ct0": X_CT0}, f)

  x_client = Client("en-US")
  if os.path.exists(COOKIES_FILE):
    x_client.load_cookies(COOKIES_FILE)
    print("🍪 已成功載入 X Cookie，準備連線...")
  else:
    raise RuntimeError("⚠️ 找不到 X Cookie！請檢查 Render Environment Variables 是否已設定 X_AUTH_TOKEN 與 X_CT0。")

  target_user = await x_client.get_user_by_screen_name(TARGET_USERNAME)
  user_id = target_user.id

  seen_ids = set()
  initial_tweets = await x_client.get_user_tweets(user_id, "Tweets", count=5)
  for t in initial_tweets:
    seen_ids.add(str(t.id))
  print(f"🚀 啟動成功！已記錄最新 {len(seen_ids)} 篇貼文作基準，每 {CHECK_INTERVAL} 秒掃描 @{TARGET_USERNAME}...")

  while True:
    await asyncio.sleep(CHECK_INTERVAL)
    now_time = datetime.now().strftime("%H:%M:%S")
    try:
      tweets = await x_client.get_user_tweets(user_id, "Tweets", count=5)
      new_texts = []
      for t in tweets:
        tid = str(t.id)
        if tid not in seen_ids:
          seen_ids.add(tid)
          new_texts.append(f"[{t.created_at}] {t.text}")

      if new_texts:
        print(f"\n🔥 [{now_time}] 捕捉到 {len(new_texts)} 篇全新貼文！正在分析...")
        joined = "\n\n---\n\n".join(new_texts)
        await asyncio.to_thread(analyze_and_push_sync, joined)
      else:
        print(f"👀 [{now_time}] 暫無新貼文，繼續監聽中...")
    except Exception as e:
      print(f"⚠️ [{now_time}] 暫時連線異常（稍後自動重試）：{e}")


if __name__ == "__main__":
  threading.Thread(target=start_keepalive_server, daemon=True).start()
  asyncio.run(monitor_loop())
