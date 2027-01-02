"""Per-site UI specs for browser-driven web adapters.

>>> When ChatGPT / Claude / DeepSeek change their web UI, THIS is the only file to update. <<<

Selectors were chosen to be as stable as possible (data-testid / aria attributes), but sites change.
Use the dashboard "Test" button after editing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

VERIFICATION_MARKERS = ("verify you are human", "just a moment", "checking your browser",
                        "captcha", "unusual activity", "are you a robot")


@dataclass(frozen=True)
class SiteSpec:
    slug: str
    name: str
    login_url: str
    new_chat_url: str                     # may contain {param} for a model hint
    input_selector: str
    assistant_selector: str
    send_selector: str | None = None      # None -> press Enter
    generating_selector: str | None = None  # present while the reply is still streaming
    login_wall_selector: str | None = None
    login_url_markers: tuple[str, ...] = ()
    limit_markers: tuple[str, ...] = ()
    # Login success detection (any of):
    auth_cookie_prefixes: tuple[str, ...] = ()
    auth_cookie_url: str = ""
    auth_js_check: str | None = None      # JS expression returning truthy when logged in
    model_param_template: str = ""        # appended to new_chat_url when a model param is set
    settle_seconds: float = 1.5           # text must be stable this long (and not generating) to finish
    extra: dict = field(default_factory=dict)

    def chat_url(self, param: str | None) -> str:
        if param and self.model_param_template:
            return self.new_chat_url + self.model_param_template.format(param=param)
        return self.new_chat_url


CHATGPT = SiteSpec(
    slug="chatgpt-web",
    name="ChatGPT",
    login_url="https://chatgpt.com/auth/login",
    new_chat_url="https://chatgpt.com/?temporary-chat=true",
    model_param_template="&model={param}",
    input_selector="#prompt-textarea",
    send_selector='button[data-testid="send-button"]',
    assistant_selector='[data-message-author-role="assistant"]',
    generating_selector='button[data-testid="stop-button"]',
    login_wall_selector='button[data-testid="login-button"]',
    login_url_markers=("/auth/login", "auth.openai.com", "auth0.openai.com"),
    limit_markers=("you've reached", "usage cap", "reached our limit", "hit the free plan limit",
                   "too many requests", "limit for gpt"),
    auth_cookie_prefixes=("__Secure-next-auth.session-token",),
    auth_cookie_url="https://chatgpt.com",
)

CLAUDE = SiteSpec(
    slug="claude-web",
    name="Claude",
    login_url="https://claude.ai/login",
    new_chat_url="https://claude.ai/new",
    input_selector='div[contenteditable="true"]',
    send_selector='button[aria-label="Send message"]',
    assistant_selector="div[data-is-streaming]",
    generating_selector='div[data-is-streaming="true"]',
    login_url_markers=("/login", "/logout"),
    limit_markers=("out of free messages", "message limit", "usage limit", "you are out of",
                   "reached your limit"),
    auth_cookie_prefixes=("sessionKey",),
    auth_cookie_url="https://claude.ai",
)

DEEPSEEK = SiteSpec(
    slug="deepseek-web",
    name="DeepSeek",
    login_url="https://chat.deepseek.com/sign_in",
    new_chat_url="https://chat.deepseek.com/",
    input_selector="textarea",
    assistant_selector=".ds-markdown",
    login_url_markers=("/sign_in", "/sign_up"),
    limit_markers=("server is busy", "rate limit", "too many requests", "try again later"),
    auth_js_check="!!localStorage.getItem('userToken')",
    settle_seconds=3.0,
)

SITES: dict[str, SiteSpec] = {s.slug: s for s in (CHATGPT, CLAUDE, DEEPSEEK)}

# Gemini login (cookies are captured and then used over HTTP by gemini_web.py).
GEMINI_LOGIN_URL = "https://gemini.google.com/app"
GEMINI_COOKIE_URLS = ["https://gemini.google.com", "https://google.com", "https://accounts.google.com"]

# Converts the last assistant message DOM into Markdown (keeps code fences, lists, emphasis).
EXTRACT_MARKDOWN_JS = r"""
(sel) => {
  const nodes = document.querySelectorAll(sel);
  if (!nodes.length) return "";
  const root = nodes[nodes.length - 1];
  const md = (node) => {
    if (node.nodeType === 3) return node.textContent;
    if (node.nodeType !== 1) return "";
    const tag = node.tagName.toLowerCase();
    if (["button", "svg", "style", "script", "noscript"].includes(tag)) return "";
    const kids = () => Array.from(node.childNodes).map(md).join("");
    switch (tag) {
      case "pre": {
        const code = node.querySelector("code");
        const m = code ? (code.className || "").match(/language-([\w+#.-]+)/) : null;
        const body = (code || node).innerText.replace(/\n$/, "");
        return "\n```" + (m ? m[1] : "") + "\n" + body + "\n```\n";
      }
      case "code": return "`" + node.innerText + "`";
      case "strong": case "b": return "**" + kids() + "**";
      case "em": case "i": return "*" + kids() + "*";
      case "h1": return "\n# " + kids() + "\n";
      case "h2": return "\n## " + kids() + "\n";
      case "h3": return "\n### " + kids() + "\n";
      case "h4": case "h5": case "h6": return "\n#### " + kids() + "\n";
      case "li": {
        const p = node.parentElement;
        const ordered = p && p.tagName.toLowerCase() === "ol";
        const idx = p ? Array.from(p.children).indexOf(node) + 1 : 1;
        return "\n" + (ordered ? idx + ". " : "- ") + kids().trim();
      }
      case "ul": case "ol": return kids() + "\n";
      case "p": return "\n" + kids() + "\n";
      case "br": return "\n";
      case "hr": return "\n---\n";
      case "table": return "\n" + node.innerText + "\n";
      default: return kids();
    }
  };
  return md(root).replace(/\n{3,}/g, "\n\n").trim();
}
"""
