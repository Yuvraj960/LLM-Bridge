# ✨ MAJOR OVERHAUL NOTICE ✨ 

# LLM-Bridge

**Turn your own frontier AI web sessions (Google Gemini, ChatGPT, Claude, DeepSeek) and free-tier / local API keys into one OpenAI & Anthropic-compatible LLM Gateway — with automatic fallback routing.**
---

## Core Features

1. **Pure Python, Single Process** — FastAPI + SQLite + Jinja2 dashboard. Zero Node.js, zero frontend build step, zero CDN dependencies.
2. **4 Frontier Lab Web-UI Bridges** — Connect your own logged-in accounts for **Google Gemini**, **OpenAI ChatGPT**, **Anthropic Claude**, and **DeepSeek** (with multi-account pooling per lab):
   - **Gemini Web**: Fast cookie-based HTTPS adapter (`__Secure-1PSID` / `__Secure-1PSIDTS`) with automatic cookie refresh & persistence, plus interactive browser login or manual cookie paste.
   - **ChatGPT, Claude, DeepSeek Web**: Persistent local Playwright browser profiles where *you* log in directly in a real browser window (plus optional `sessionKey` mode for Claude).
3. **Free & Custom API Keys Hub** — Dedicated dashboard page (inspired by `free-claude-code`) with 1-click presets for **OpenRouter**, **Groq**, **NVIDIA Build (NIM)**, **Google AI Studio**, **Cerebras**, **Mistral**, **Ollama**, **LM Studio**, and **any Custom OpenAI-compatible provider**. Supports **multi-key rotation** and live model discovery.
### **MORE FEATURES ANNOUNCING SOON**

## License

MIT — see [LICENSE](LICENSE).
