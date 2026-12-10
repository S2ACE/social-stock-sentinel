import asyncio
import json
import os
import re
import requests
import yfinance as yf
from google import genai
from google.genai import types
from twifork import Client

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
DISCORD_WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"].strip()
X_AUTH_TOKEN = os.environ["X_AUTH_TOKEN"].strip()
X_CT0 = os.environ["X_CT0"].strip()
TARGET_USERNAME = os.environ.get("TARGET_USERNAME", "aleabitoreddit").strip()
TEST_LATEST = os.environ.get("TEST_LATEST", "false").lower() == "true"

STATE_FILE = "seen_ids.json"
MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
]

gemini_client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 25000})


def load_seen_ids() -> list[str]:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_seen_ids(ids: list[str]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(ids[-100:], f, indent=2)


def get_stock_info(ticker: str) -> str:
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        price = info.get("currentPrice") or info.get("regularMarketPrice")
        high_52 = info.get("fiftyTwoWeekHigh")
        currency = info.get("currency", "")
        if price and high_52:
            drawdown = ((price - high_52) / high_52) * 100
            return f"{currency} {price:.2f}（距52週高位 {drawdown:+.1f}%）"
        if price:
            return f"{currency} {price:.2f}"
    except Exception as e:
        print(f"⚠️ yfinance 查詢 {ticker} 失敗: {e}")
    return "暫無即時報價"


def analyze_tweet(text: str) -> dict:
    prompt = f"""你係一位資深美股及半導體／AI 供應鏈分析師，請用香港財經廣東話（繁體中文）分析以下來自 @{TARGET_USERNAME} 嘅貼文。

貼文內容：
\"\"\"{text}\"\"\"

請嚴格只輸出 JSON（不要加 markdown 標記或額外文字），格式如下：
{{
  "has_stock": true/false,
  "sentiment": "Bullish" 或 "Bearish" 或 "Neutral",
  "conviction": 1至10整數（1-3=順口提及/觀望，4-6=有明確觀點但未算重倉，7-8=強烈看好/看淡並附估值或催化劑，9-10=極高確信度/核心重倉/重大轉折點）,
  "summary": "2至3句精煉廣東話重點（點解睇好/睇淡、關鍵催化劑或估值邏輯）",
  "stocks": [
    {{
      "ticker": "Yahoo Finance 可查代號，例如 NVDA、3006.TW、SIVE.ST",
      "company_desc": "一句廣東話簡介間公司做咩同喺 AI/行業嘅定位"
    }}
  ]
}}"""

    last_err = None
    for model_name in MODELS:
        try:
            resp = gemini_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.0),
            )
            raw = resp.text.strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception as e:
            print(f"⚠️ 模型 {model_name} 失敗: {e}")
            last_err = e
    raise RuntimeError(f"所有 Gemini 模型均失敗: {last_err}")


def send_discord(tweet_url: str, tweet_text: str, analysis: dict) -> None:
    sentiment = analysis.get("sentiment", "Neutral")
    color_map = {"Bullish": 0x2ECC71, "Bearish": 0xE74C3C, "Neutral": 0x95A5A6}
    emoji_map = {"Bullish": "🟢 看好", "Bearish": "🔴 看淡", "Neutral": "⚪ 中性"}

    fields = [
        {
            "name": "情緒與確信度",
            "value": f"{emoji_map.get(sentiment, sentiment)}｜**{analysis.get('conviction', '-')}/10**",
            "inline": True,
        },
        {
            "name": "AI 核心解讀",
            "value": analysis.get("summary", "無"),
            "inline": False,
        },
    ]

    for s in analysis.get("stocks", []):
        ticker = s.get("ticker", "").strip()
        desc = s.get("company_desc", "")
        if ticker:
            quote = get_stock_info(ticker)
            fields.append(
                {
                    "name": f"📈 {ticker}｜{quote}",
                    "value": desc or "無簡介",
                    "inline": False,
                }
            )

    fields.append(
        {
            "name": "原文摘錄",
            "value": (tweet_text[:400] + "...") if len(tweet_text) > 400 else tweet_text,
            "inline": False,
        }
    )

    payload = {
        "embeds": [
            {
                "title": f"🔔 @{TARGET_USERNAME} 新貼文分析",
                "url": tweet_url,
                "color": color_map.get(sentiment, 0x95A5A6),
                "fields": fields,
            }
        ]
    }
    r = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=15)
    r.raise_for_status()
    print(f"✅ 已推送至 Discord: {tweet_url}")


async def main() -> None:
    client = Client("en-US")
    client.set_cookies({"auth_token": X_AUTH_TOKEN, "ct0": X_CT0})

    user = await client.get_user_by_screen_name(TARGET_USERNAME)
    tweets = await user.get_tweets("Tweets", count=5)
    if not tweets:
        print("⚠️ 未搵到任何貼文")
        return

    seen_ids = load_seen_ids()

    if TEST_LATEST:
        print("🧪 手動測試模式：強制分析最新 1 篇貼文並推送...")
        t = tweets[0]
        url = f"https://x.com/{TARGET_USERNAME}/status/{t.id}"
        analysis = analyze_tweet(t.text)
        send_discord(url, t.text, analysis)
        if not seen_ids:
            save_seen_ids([tw.id for tw in reversed(tweets)])
        return

    if not seen_ids:
        save_seen_ids([tw.id for tw in reversed(tweets)])
        print(f"🚀 初次啟動完成！已記錄最新 {len(tweets)} 篇貼文作基準，之後每 5 分鐘自動掃描 @{TARGET_USERNAME}。")
        return

    new_tweets = [tw for tw in reversed(tweets) if tw.id not in seen_ids]
    if not new_tweets:
        print(f"😴 @{TARGET_USERNAME} 暫無新貼文。")
        return

    for tw in new_tweets:
        url = f"https://x.com/{TARGET_USERNAME}/status/{tw.id}"
        print(f"🆕 發現新貼文: {url}")
        analysis = analyze_tweet(tw.text)
        if analysis.get("has_stock", False):
            send_discord(url, tw.text, analysis)
        else:
            print("ℹ️ 貼文未涉及具體股票，跳過推送。")
        seen_ids.append(tw.id)

    save_seen_ids(seen_ids)


if __name__ == "__main__":
    asyncio.run(main())
