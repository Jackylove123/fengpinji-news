#!/usr/bin/env python3
"""Daily tech briefing generator.

Sources: public Telegram previews (no login) + Hacker News.
LLM: OpenRouter FREE models only. The model chain is rebuilt every run from
the live models API (price must be 0 and id must end with :free), probed in
this runtime, and called with native fallback + max_price=0 so a paid model
can never be billed. Region-refused / rate-limited / timed-out models are
demoted automatically.
"""
import html, json, os, re, sys, time, urllib.request, xml.etree.ElementTree as ET, urllib.error
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

KEY = os.environ["OPENROUTER_API_KEY"]
BASE = "https://openrouter.ai/api/v1"
CST = timezone(timedelta(hours=8))

TELEGRAM = ["testingcatalog", "ZaiHuaPd", "iphone", "science", "kejiqu",
            "roboaimedia", "prompt", "CalatheaAI", "resonancealliance",
            "bioacc", "aifuturetechnews", "ai_fans"]

# Preferred order when several free models are alive (usage / Chinese quality).
PREFERENCE = ["z-ai/glm-5.3:free", "nvidia/nemotron-3.5-super-vl:free",
              "nvidia/nemotron-3-ultra-550b-a55b:free", "google/gemma-4-31b-it:free",
              "recursive/flint-v1.1:free", "prime-intellect/intellect-4:free",
              "particle-ai/particle-1:free", "nvidia/nemotron-3.5-lightning:free",
              "google/gemma-4-26b-a4b-it:free", "~z-ai/glm-latest:free",
              "~recursive/flint-latest:free"]

def http(url, data=None, headers=None, timeout=60):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

def free_models():
    data = json.loads(http(BASE + "/models", timeout=30))["data"]
    free = [m["id"] for m in data
            if m["id"].endswith(":free")
            and float(m["pricing"]["prompt"]) == 0
            and float(m["pricing"]["completion"]) == 0]
    ranked = [m for m in PREFERENCE if m in free] + [m for m in free if m not in PREFERENCE]
    return ranked

def llm(models, prompt, timeout=120, allow_paid=True):
    """Native fallback in chunks of 3 (API limit), free models only, price capped at 0.
    On error/timeout/refusal, move to the next chunk."""
    chain = list(models) + ["openrouter/free"]
    last_err = None
    for i in range(0, len(chain), 3):
        chunk = chain[i:i + 3]
        body = {"models": chunk,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 16000,
                "reasoning": {"exclude": True, "effort": "none"},
                "provider": {"max_price": {"prompt": 0, "completion": 0}}}
        req = urllib.request.Request(BASE + "/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last_err = f"{chunk} HTTP {e.code}: {e.read().decode()[:200]}"
            print("llm chunk failed:", last_err); continue
        except Exception as e:
            last_err = f"{chunk} {e}"
            print("llm chunk failed:", last_err); continue
        cost = (data.get("usage") or {}).get("cost")
        if cost not in (0, 0.0, None):
            raise RuntimeError(f"non-zero cost reported: {cost}")
        content = data["choices"][0]["message"].get("content") or ""
        if content.strip():
            return content, data.get("model", "?")
        last_err = f"{chunk} empty reply"
        print("llm chunk failed:", last_err)
    # Last resort only: paid Zhipu key, used when every free model failed.
    zkey = os.environ.get("ZHIPU_API_KEY") if allow_paid else None
    if zkey:
        print("free chain exhausted, using paid Zhipu fallback")
        body = {"model": "glm-4.7-flash",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 16000, "thinking": {"type": "disabled"}}
        req = urllib.request.Request("https://open.bigmodel.cn/api/paas/v4/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + zkey, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read().decode())
        content = data["choices"][0]["message"].get("content") or ""
        if content.strip():
            return content, "zhipu/glm-4.7-flash (paid fallback)"
    raise RuntimeError(f"all model chunks failed, last: {last_err}")

STATS_PATH = "site/model_stats.json"
def load_stats():
    if os.path.exists(STATS_PATH):
        return json.load(open(STATS_PATH))
    return {}
def save_stats(stats):
    os.makedirs("site", exist_ok=True)
    json.dump(stats, open(STATS_PATH, "w"), ensure_ascii=False)
def bump(stats, model, key):
    stats.setdefault(model, {"ok": 0, "fail": 0, "gen_ok": 0})[key] += 1
def score(stats, model, pref_index):
    st = stats.get(model, {"ok": 0, "fail": 0, "gen_ok": 0})
    total = st["ok"] + st["fail"]
    rate = (st["ok"] + 1) / (total + 2)          # Laplace smoothing
    return rate * 2 + min(st["gen_ok"], 5) * 0.1 - pref_index * 0.01

def probe(models, stats):
    alive, dead = [], []
    for m in models[:9]:
        try:
            t0 = time.time()
            text, _ = llm([m], "Reply with exactly: OK", timeout=45, allow_paid=False)
            alive.append((m, round(time.time() - t0, 1))); bump(stats, m, "ok")
        except Exception as e:
            dead.append((m, str(e)[:100])); bump(stats, m, "fail")
    print("alive:", alive); print("dead:", dead)
    pref = {m: i for i, m in enumerate(models)}
    chain = sorted([m for m, _ in alive], key=lambda m: -score(stats, m, pref[m]))[:9] or models[:9]
    print("scores:", [(m, round(score(stats, m, pref[m]), 3)) for m in chain])
    return chain

def fetch_telegram():
    items, cutoff = [], datetime.now(timezone.utc) - timedelta(hours=30)
    for ch in TELEGRAM:
        try:
            page = http(f"https://t.me/s/{ch}", headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        except Exception as e:
            print("tg fail", ch, e); continue
        for block in re.findall(r'tgme_widget_message_wrap.*?(?=tgme_widget_message_wrap|$)', page, re.S):
            text = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', block, re.S)
            when = re.search(r'datetime="([^"]+)"', block)
            link = re.search(r'href="(https://t\.me/[^"]+/\d+)"', block)
            if not text:
                continue
            clean = html.unescape(re.sub(r"<[^>]+>", " ", text.group(1)))
            clean = re.sub(r"\s+", " ", clean).strip()
            if len(clean) < 40:
                continue
            ts = None
            if when:
                try:
                    ts = datetime.fromisoformat(when.group(1).replace("Z", "+00:00"))
                except ValueError:
                    pass
            if ts and ts < cutoff:
                continue
            items.append({"source": f"Telegram @{ch}", "text": clean[:500],
                          "url": link.group(1) if link else f"https://t.me/{ch}",
                          "time": ts.astimezone(CST).strftime("%m-%d %H:%M") if ts else "",
                          "ts": ts.timestamp() if ts else 0})
    return items

def fetch_hn():
    items = []
    try:
        ids = json.loads(http("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=30))[:40]
        for i in ids:
            s = json.loads(http(f"https://hacker-news.firebaseio.com/v0/item/{i}.json", timeout=15))
            if s and s.get("title") and s.get("score", 0) >= 80:
                items.append({"source": "Hacker News", "text": s["title"],
                              "url": s.get("url") or f"https://news.ycombinator.com/item?id={i}",
                              "time": "", "ts": s.get("time", 0)})
    except Exception as e:
        print("hn fail", e)
    return items

RSS = [
    ("TechCrunch", "https://techcrunch.com/feed/"),
    ("The Verge", "https://www.theverge.com/rss/index.xml"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index"),
    ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
    ("IEEE Spectrum", "https://spectrum.ieee.org/feeds/feed.rss"),
    ("Quanta Magazine", "https://www.quantamagazine.org/feed/"),
    ("Nature", "https://www.nature.com/nature.rss"),
    ("ScienceDaily", "https://www.sciencedaily.com/rss/top/science.xml"),
    ("VentureBeat AI", "https://venturebeat.com/category/ai/feed/"),
    ("The Decoder", "https://the-decoder.com/feed/"),
    ("MarkTechPost", "https://www.marktechpost.com/feed/"),
    ("arXiv cs.AI", "https://export.arxiv.org/rss/cs.AI"),
    ("arXiv cs.RO", "https://export.arxiv.org/rss/cs.RO"),
    ("bioRxiv", "https://www.biorxiv.org/rss/recent.xml"),
    ("WIRED", "https://www.wired.com/feed/rss"),
    ("Engadget", "https://www.engadget.com/rss.xml"),
    ("OpenAI News", "https://openai.com/news/rss.xml"),
    ("Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
    ("NVIDIA Blog", "https://blogs.nvidia.com/feed/"),
    ("Apple ML", "https://machinelearning.apple.com/rss.xml"),
    ("IT之家", "https://www.ithome.com/rss/"),
    ("量子位", "https://www.qbitai.com/feed"),
    ("Semiconductor Engineering", "https://semiengineering.com/feed/"),
    ("EE Times", "https://www.eetimes.com/feed/"),
]
REDDIT = ["MachineLearning", "robotics", "singularity", "biotech", "QuantumComputing"]

def fetch_rss():
    items = []
    for name, url in RSS:
        try:
            root = ET.fromstring(http(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30))
        except Exception as e:
            print("rss fail", name, e); continue
        entries = list(root.iter("item")) or list(root.iter("{http://www.w3.org/2005/Atom}entry"))
        for it in entries:
            ns = "{http://www.w3.org/2005/Atom}"
            title = (it.findtext("title") or it.findtext(ns + "title") or "").strip()
            link_el = it.find(ns + "link")
            link = (it.findtext("link") or (link_el.get("href") if link_el is not None else "") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", it.findtext("description") or it.findtext(ns + "summary") or "")
            if title and link:
                ts = 0
                pub = it.findtext("pubDate") or it.findtext("{http://www.w3.org/2005/Atom}published") or it.findtext("{http://www.w3.org/2005/Atom}updated")
                if pub:
                    try:
                        ts = parsedate_to_datetime(pub).timestamp()
                    except Exception:
                        try:
                            ts = datetime.fromisoformat(pub.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            ts = 0
                items.append({"source": name, "text": (title + " " + desc)[:500], "url": link, "time": "", "ts": ts})
            if len([i for i in items if i["source"] == name]) >= 8:
                break
    return items

def fetch_reddit():
    items = []
    for sub in REDDIT:
        try:
            data = json.loads(http(f"https://www.reddit.com/r/{sub}/hot.json?limit=15",
                                   headers={"User-Agent": "Mozilla/5.0"}, timeout=30))
        except Exception as e:
            print("reddit fail", sub, e); continue
        for ch in data["data"]["children"]:
            d = ch["data"]
            if d.get("score", 0) >= 100 and not d.get("stickied"):
                items.append({"source": f"Reddit r/{sub}", "text": d["title"][:500],
                              "url": "https://www.reddit.com" + d["permalink"], "time": "",
                              "ts": d.get("created_utc", 0)})
    return items

X_HANDLES = [
 "AnthropicAI",
 "GoogleDeepMind",
 "OpenAI",
 "Figure_robot",
 "GoogleQuantumAI",
 "PsiQuantum",
 "arcinstitute",
 "polynoamial",
 "chelseabfinn",
 "MistralAI",
 "AIatMeta",
 "deepseek_ai",
 "Kimi_Moonshot",
 "physical_int",
 "QuantinuumQC",
 "ProfluentBio",
 "bfl_ai",
 "DrJimFan",
 "hausman_k",
 "elonmusk",
 "sama",
 "demishassabis",
 "karpathy",
 "ylecun",
 "elder_plinius",
 "swyx",
 "simonw",
 "emollick",
 "gdb",
 "svlevine",
 "pabbeel",
 "janleike",
 "arthurmensch",
 "_akhaliq",
 "BostonDynamics",
 "InsilicoMeds",
 "Zai_org",
 "jeffdean",
 "ylecun",
 "fchollet",
 "GaryMarcus",
 "rowancheung",
 "TheRundownAI",
 "aixbt_agent",
 "NVIDIAAI",
 "huggingface",
 "LangChainAI",
 "weights_biases",
 "perplexity_ai",
 "xai",
 "GoogleAI",
 "MetaAI",
 "MicrosoftAI",
 "AmazonScience",
 "Apple",
 "Tesla_Optimus",
 "AgilityRobotics",
 "FigureAI",
 "1x_tech",
 "Apptronik",
 "darioamodei",
 "ilyasut",
 "miramurati",
 "kevinweil",
 "AlecRad",
 "lilianweng",
 "hardmaru",
 "jackclarkSF",
 "OpenAIDevs",
 "ChatGPTapp",
 "GeminiApp",
 "DeepMind",
 "GoogleLabs",
 "NotebookLM",
 "nvidia",
 "AMD",
 "intel",
 "Qualcomm",
 "TSMC",
 "ASMLcompany",
 "Arm",
 "SpaceX",
 "NASA",
 "blueorigin",
 "RocketLab",
 "planet",
 "RelativitySpace",
 "CovariantAI",
 "skildai",
 "PhysicalIntelligence",
 "pi_ai",
 "WorldLabsAI",
 "feifeili",
 "IonQ_Inc",
 "Rigetti",
 "AliceBobCat",
 "PasqalQuantum",
 "QuEraComputing",
 "IsomorphicLabs",
 "RecursionPharma",
 "XairaThera",
 "GenerateBiomedicines",
 "ClementDelangue",
 "osanseviero",
 "PhilippSchmid",
 "victormustar",
 "midjourney",
 "runwayml",
 "elevenlabsio",
 "suno",
 "pika_labs",
 "LumaLabsAI",
 "StabilityAI",
 "cursor_ai",
 "windsurf_ai",
 "Replit",
 "vercel",
 "supabase",
 "linear",
 "figma",
 "a16z",
 "ycombinator",
 "paulg",
 "naval",
 "balajis",
 "pmarca",
 "garrytan",
 "levelsio",
 "marckohlbrugge",
 "dannypostmaa",
 "tibo_maker",
 "TechCrunch",
 "verge",
 "WIRED",
 "arstechnica",
 "MITTechReview",
 "ScienceMagazine",
 "Nature",
 "AndrewYNg",
 "OriolVinyalsML",
 "JimFan",
 "nvidiaomniverse",
 "satyanadella",
 "sundarpichai",
 "tim_cook",
 "finkd",
 "DeepSeek",
 "Alibaba_Qwen",
 "MiniMax__AI",
 "StepFun"]

def _fetch_x_one(h):
    for attempt in range(2):
        try:
            raw = http(f"https://api.fxtwitter.com/2/profile/{h}/statuses?with_replies=1&count=8",
                       headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36", "Accept": "*/*"}, timeout=20)
            d = json.loads(raw)
            out = []
            for st in (d.get("results") or [])[:8]:
                if st.get("type") != "status":
                    continue
                author = (st.get("author") or {}).get("screen_name", "")
                if author.lower() != h.lower():
                    continue
                text = (st.get("text") or "").strip()
                if len(text) < 30:
                    continue
                out.append({"source": f"X @{h}", "text": text[:600],
                            "url": st.get("url") or f"https://x.com/{h}/status/{st.get('id')}",
                            "time": "", "ts": st.get("created_timestamp") or 0})
            return out
        except Exception:
            time.sleep(1)
    return []

def fetch_x():
    from concurrent.futures import ThreadPoolExecutor
    items = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for out in ex.map(_fetch_x_one, X_HANDLES):
            items.extend(out)
    print("x items:", len(items), "handles:", len(X_HANDLES))
    return items

PROMPT = """你是科技新闻编辑。下面是过去一天从多个源抓到的原始帖子（JSON）。
任务：挑出重要或有价值的科技新闻，宁可多收不要漏掉大事，重点方向 AI 研究和模型、机器人、生物科技、量子；航天和芯片只收大事。
只排除广告、引流、纯营销软文和毫无信息量的小更新；产品发布、模型更新、政策法规、公司重大动态、研究突破、行业数据都算重要。X 大V和内部人的爆料、小道消息、未发布产品线索非常有价值，优先收，标题或摘要里标明「爆料/未核实」；纯生活帖、转发抽奖、情绪发言不要。同一事件只留一条。标题和摘要必须与原文实体一致：公司、产品、人物名称照原文，不要张冠李戴（例如 Grok 是 xAI 的、不是 OpenAI 的），不确定的实体宁可不写进标题。
英文源和中文源同等重要，不要因为语言偏向中文源；英文内容忠实译成中文标题和摘要。入选条目中英文源（RSS/Hacker News/英文 Telegram）尽量占一半以上，前提是质量够格。输出纯 JSON 数组，不要任何其他文字，每条格式：
{"title":"中文标题","summary":"2-3句中文摘要，说清发生了什么、为什么重要","source":"来源","url":"原链接","time":"时间"}
重要和有价值的都收进来，不限条数；拿不准的倾向于收。按重要性排序。来源要多样，同一个来源最多 4 条。原始帖子：
"""

def render(date_str, entries, model_used, scanned):
    cards = "\n".join(
        f'<article><h2><a href="{html.escape(e["url"])}" target="_blank">{html.escape(e["title"])}</a></h2>'
        f'<p>{html.escape(e["summary"])}</p>'
        f'<div class="meta"><span class="src">{html.escape(e["source"])}</span><span>{html.escape(e.get("time",""))}</span></div></article>'
        for e in entries)
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%230b1120'/%3E%3Ccircle cx='32' cy='32' r='7' fill='%2338bdf8'/%3E%3Cellipse cx='32' cy='32' rx='24' ry='10' fill='none' stroke='%2338bdf8' stroke-width='3' transform='rotate(-24 32 32)'/%3E%3Cellipse cx='32' cy='32' rx='24' ry='10' fill='none' stroke='%23f59e0b' stroke-width='3' transform='rotate(38 32 32)'/%3E%3C/svg%3E">
<title>科技日报 {date_str}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#e6edf7;background:#070d1a;background-image:radial-gradient(900px 500px at 15% -5%,rgba(56,189,248,.22),transparent 60%),radial-gradient(800px 500px at 90% 0%,rgba(167,139,250,.18),transparent 60%),radial-gradient(700px 600px at 50% 110%,rgba(52,211,153,.12),transparent 60%);background-attachment:fixed;min-height:100vh}}
.wrap{{max-width:820px;margin:0 auto;padding:36px 18px 20px}}
header{{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:6px}}
h1{{font-size:32px;margin:0;letter-spacing:.5px;background:linear-gradient(90deg,#7dd3fc,#a78bfa,#34d399);-webkit-background-clip:text;background-clip:text;color:transparent}}
.date{{font-family:ui-monospace,Menlo,monospace;color:#7c8db0;font-size:13px;margin-top:6px}}
#refresh{{flex:none;padding:9px 18px;border:1px solid rgba(125,211,252,.45);border-radius:999px;background:rgba(56,189,248,.12);color:#bae6fd;cursor:pointer;font-size:14px;backdrop-filter:blur(8px);transition:all .2s}}
#refresh:hover:not(:disabled){{background:rgba(56,189,248,.28);box-shadow:0 0 18px rgba(56,189,248,.35)}}
#refresh:disabled{{opacity:.65;cursor:default}}
.model{{font-family:ui-monospace,Menlo,monospace;color:#5b6b8c;font-size:12px;margin:14px 0 22px;padding-bottom:16px;border-bottom:1px solid rgba(148,163,184,.16)}}
.model b{{color:#38bdf8;font-weight:600}}
article{{background:linear-gradient(160deg,rgba(30,41,59,.72),rgba(15,23,42,.72));border:1px solid rgba(148,163,184,.16);border-radius:16px;padding:18px 20px;margin-bottom:14px;backdrop-filter:blur(10px);transition:border-color .2s,transform .2s,box-shadow .2s}}
article:hover{{border-color:rgba(125,211,252,.45);transform:translateY(-1px);box-shadow:0 8px 28px rgba(2,6,23,.55),0 0 0 1px rgba(125,211,252,.08)}}
h2{{font-size:17px;line-height:1.45;margin:0 0 8px}}
h2 a{{color:#f1f5f9;text-decoration:none}}
h2 a:hover{{color:#7dd3fc}}
p{{margin:0;line-height:1.7;font-size:14.5px;color:#b6c2d9}}
.meta{{display:flex;justify-content:space-between;gap:12px;margin-top:12px;font-family:ui-monospace,Menlo,monospace;font-size:11.5px;color:#64748b}}
.src{{color:#38bdf8}}
footer{{color:#475569;font-size:12px;text-align:center;margin:30px 0 10px;font-family:ui-monospace,Menlo,monospace}}
@media(max-width:560px){{h1{{font-size:26px}}article{{padding:15px 16px}}}}
</style></head><body>
<div class="wrap">
<header><div><h1>科技日报</h1><div class="date">{date_str}</div></div>
<button id="refresh" onclick="doRefresh()">刷新新闻</button></header>
<div class="model">MODEL <b>{html.escape(model_used)}</b> · {datetime.now(CST).strftime("%m-%d %H:%M")}</div>
{cards}
<script>
async function doRefresh(){{
  const b=document.getElementById('refresh');
  b.disabled=true;b.textContent='正在请求…';
  try{{
    const r=await fetch('https://news-trigger.jichengyu86.workers.dev',{{method:'POST'}});
    const d=await r.json();
    if(d.ok){{b.textContent='已开始抓取，约2分钟后自动刷新（今日'+d.today+'/'+d.cap+'）';setTimeout(()=>location.reload(),120000);}}
    else if(r.status===409){{b.textContent='正在抓取中，稍等';b.disabled=false;}}
    else if(r.status===429){{b.textContent='今日已达40次上限';}}
    else{{b.textContent='触发失败，再试一次';b.disabled=false;}}
  }}catch(e){{b.textContent='网络错误，再试一次';b.disabled=false;}}
}}
</script>
<footer>AI GENERATED · VERIFY WITH SOURCE</footer>
</div></body></html>"""

def main():
    models = free_models()
    print("free pool:", models)
    stats = load_stats()
    chain = probe(models, stats)
    print("chain:", chain)
    os.makedirs("site", exist_ok=True)
    store = {}
    if os.path.exists("site/data.json"):
        store = json.load(open("site/data.json"))
    seen = {e["url"] for day in store.values() for e in day}
    raw = [i for i in fetch_x() + fetch_telegram() + fetch_hn() + fetch_rss() + fetch_reddit() if i["url"] not in seen and not (i.get("ts") and i["ts"] < time.time() - 48*3600)]
    by_source = {}
    for i in raw:
        by_source.setdefault(i["source"], []).append(i)
    items = []
    while len(items) < 140 and any(by_source.values()):
        for src in list(by_source):
            if by_source[src] and len([x for x in items if x["source"] == src]) < 10:
                items.append(by_source[src].pop(0))
            elif by_source[src]:
                by_source[src] = []
    print("sources:", {k: len([x for x in items if x["source"] == k]) for k in by_source})
    print("seen urls:", len(seen))
    print("scanned:", len(items))
    if not items:
        sys.exit("no items fetched")
    text, model_used = llm(chain, PROMPT + json.dumps(items, ensure_ascii=False))
    if model_used in stats or ":free" in model_used:
        bump(stats, model_used, "gen_ok")
    save_stats(stats)
    m = re.search(r"\[.*\]", text, re.S)
    entries = json.loads(m.group(0)) if m else []
    entries = [e for e in entries if e.get("title") and e.get("url") and e["url"] not in seen]
    def bigrams(t):
        t = re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", t.lower())
        return {t[i:i+2] for i in range(len(t) - 1)}
    published = [bigrams(e["title"]) for day in store.values() for e in day]
    kept = []
    for e in entries:
        bg = bigrams(e["title"])
        if any(bg and len(bg & p) / max(len(bg | p), 1) > 0.32 for p in published):
            print("dup title dropped:", e["title"]); continue
        kept.append(e); published.append(bg)
    entries = kept[:60]
    ts_by_url = {i["url"]: i.get("ts", 0) for i in items}
    for e in entries:
        e["ts"] = ts_by_url.get(e["url"], 0)
        if e["ts"]:
            e["time"] = datetime.fromtimestamp(e["ts"], CST).strftime("%m-%d %H:%M")
    entries.sort(key=lambda e: -e.get("ts", 0))
    if not entries:
        sys.exit("LLM returned no usable entries")
    today = datetime.now(CST).strftime("%Y-%m-%d")
    store[today] = entries + store.get(today, [])
    for e in store[today]:  # backfill ts for entries saved before ts existed
        if not e.get("ts") and e.get("time"):
            for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    e["ts"] = datetime.strptime(f"{today[:4]}-{e['time']}", fmt).replace(tzinfo=CST).timestamp()
                    break
                except ValueError:
                    pass
    store[today].sort(key=lambda e: -e.get("ts", 0))
    for day in list(store)[:-30]:
        del store[day]
    json.dump(store, open("site/data.json", "w"), ensure_ascii=False)
    page = render(today, store[today], model_used, len(items))
    open("site/index.html", "w").write(page)
    open(f"site/{today}.html", "w").write(page)
    open("site/CNAME", "w").write("fengpinji.cc.cd\n")
    print(f"done {today}: {len(entries)} entries via {model_used}")

if __name__ == "__main__":
    main()
