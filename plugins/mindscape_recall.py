# -*- coding: utf-8 -*-
"""mindscape_recall —— 认知层：按需检索长期记忆

注入只能覆盖「最近」一段记忆，更早的事靠检索：
给 bot 一个工具，当有人问「几天前」「上次」的事，它自己去翻日记。
"""
import os
import re
import time
from collections import deque

from astrbot.api import llm_tool, logger
from astrbot.api.event import filter

import mindscape_config as cfg

DEFAULT_LIMIT = 15
FULL_CAP = 25          # full 模式的**条数**上限：要数数就得多给，但也不能把 prompt 撑爆
FULL_CHARS = 1200      # full 模式的**总字数**上限 ✗ —— 只限条数不够：2026-10-11 真事故，
SCAN_LINE_CAP = 200000


def _bot_entries():
    return cfg.bot_entries()


def _diary_for(self_id):
    for b in _bot_entries():
        if str(b.get("self_id", "")) == str(self_id):
            p = b.get("diary") or ""
            if p and not os.path.isabs(p):
                p = os.path.join(os.path.dirname(cfg.config_path()), p)
            return p
    return ""


# 常见虚词：模糊匹配时忽略，否则「的了是不」会把所有行都命中
STOP_CHARS = set("的了是不在有和与就都也很才没我你他她它们这那什么怎么")


def score_line(text, kw, min_ratio=0.6, min_chars=2):
    """给一行文字和查询词打分（混合检索的轻量实现）。

 策略：
      1. 完整子串命中 -> 100 分（最可靠）
      2. 去掉虚词后按单字命中比例给分（最高 60 分）
         「爬楼」能捞到「爬到对面6楼」，但「完全不存在」不会命中所有行
      3. 连续两字命中额外加权
 不引入向量模型，零额外内存占用。
    """
    t = (text or "").lower()
    q = (kw or "").strip().lower()
    if not q or not t:
        return 0.0
    if q in t:
        return 100.0
    if not any(c.isalpha() for c in q):
        # 纯数字/符号的词（日期、编号）只认精确命中，不做逐字模糊 ——
        # 「09-16」曾因为 0 / 9 / - 三个字符就凑够 0.6 的命中率，
        # 把整本日记都算成命中，报出「共命中 7478 条」这种假数字。
        return 0.0
    chars = [c for c in q if not c.isspace() and c not in STOP_CHARS]
    if len(chars) < min_chars:
        return 0.0
    hit = sum(1 for c in chars if c in t)
    ratio = hit / len(chars)
    if ratio < min_ratio:          # 命中率不够，直接判为不相关
        return 0.0
    base = ratio * 60.0
    bonus = 0.0
    for i in range(len(chars) - 1):
        if chars[i] + chars[i + 1] in t:
            bonus += 5.0
    return base + bonus


def split_terms(keyword):
    """把查询词拆成一组近义词：空格、逗号、顿号、斜杠都算分隔。"""
    return [x.strip() for x in re.split(r"[\s,，、/|]+", keyword or "") if x.strip()]

# 日期只认「整词就是日期」的形状，免得把「4+1」这种也当成日期。
# 年份**可选**：写了就按完整年月日比，没写就只比月日（保持跨年检索）。
_DATE_TOKEN = re.compile(r"(?:(\d{4})\s*[-/年]\s*)?(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*号?")


def date_key(s):
    """从文本里抠出 (年, 月, 日)。**年可能是 None**（只写了「9月16号」）。认不出返回 None。

 取第一个匹配 —— 日记的日期写在条目头上（## 2026-09-16 23:57），
 正文里提到别的日期不该盖过它（调用方优先拿 head）。
    """
    for m in _DATE_TOKEN.finditer(s or ""):
        y, mo, dy = m.group(1), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return (int(y) if y else None, mo, dy)
    return None


def date_filter(term):
    """这个查询词是不是一个「日期」？是就返回 (年,月,日)（**年可为 None**），否则 None。"""
    t = (term or "").strip()
    if not t or len(t) > 12:
        return None
    if not _DATE_TOKEN.fullmatch(t):
        return None
    return date_key(t)


def date_match(line_date, want):
    """条目日期是否命中查询日期。

 月日必须一致；**只有查询里写了年份时才比年份** ——
 否则「2026-09-16」会把 2025-09-16 一起捞进来（年份被丢掉的老 bug）。
 条目年份认不出来时不否决，避免误杀。
    """
    if not line_date or not want:
        return False
    wy, wm, wd = want
    ly, lm, ld = line_date
    if (wm, wd) != (lm, ld):
        return False
    if wy is not None and ly is not None and wy != ly:
        return False
    return True


def search_diary(path, keyword, limit=DEFAULT_LIMIT, scan_lines=SCAN_LINE_CAP,
                 full=False):
    """在记忆中检索相关条目（混合检索：精确 + 模糊）。

 返回 (行列表, 真实命中总数)。

 为什么要单独返回总数：模型只看到「给了它几条」，就会把这几条当成全部。
 实测它只翻到最近的一条就下了结论，而同一个话题在日记里其实命中几十条。
 把总数单独告诉它，它才知道自己没看全。

 为什么要接受多个词：提问用的词往往不是记日记时用的词。实测同一件事换个
 说法，命中数量能差近十倍。所以关键词允许给一组近义词，命中任意一个都算。
    """
    paths = [path] if isinstance(path, str) else list(path or [])
    if not paths:
        return [], 0, (0, 0)
    terms = split_terms(keyword)
    if not terms:
        return [], 0
    # 日期词当【过滤条件】，不当打分项。
    # 否则问「9-16」时，别的日子只要沾上同一个名字就会被一起捞回来，
    # 再按新旧排序 —— 结果就是「今天的记忆」把「那一天」挤出去。
    # 外部症状：她能想起很久以前的事，但把好几天混成一团。
    wants = [d for d in (date_filter(t) for t in terms) if d]
    words = [t for t in terms if date_filter(t) is None]
    scored = []
    n = 0
    for source in paths:
        if not source or not os.path.exists(source):
            continue
        head = ""
        with open(source, "r", encoding="utf-8", errors="replace") as f:
            # ponytail: O(file) to retain the latest lines; seek backwards if archives grow large.
            tail = deque(maxlen=max(0, scan_lines))
            for line in f:
                if line.startswith("## "):
                    head = line[3:].strip()
                tail.append((head, line))
            for head, line in tail:
                n += 1
                line = line.rstrip()
                if line.startswith("## "):
                    continue
                if not line.startswith("-"):
                    continue
                body = line.lstrip("- ").strip()
                text = head + " " + body
                if wants:
                    ld = date_key(head) or date_key(body)
                    if not any(date_match(ld, w) for w in wants):
                        continue
                if words:
                    per = [score_line(text, t) for t in words]
                    hit = sum(1 for s in per if s > 0)
                    if not hit:
                        continue
                    sc = hit * 100.0 + max(per)
                else:
                    sc = 100.0
                scored.append((sc, n, "[%s] %s" % (head, body)))
    if not scored:
        return [], 0
    # 先按分数降序；同分时越新越靠前
    scored.sort(key=lambda x: (-x[0], -x[1]))
    total = len(scored)
    picked = scored[:FULL_CAP] if full else scored[:limit]
    if full:                       # 条数够了还要卡**体积**（条数上限 != 体积上限）
        budget, keep = FULL_CHARS, []
        for s in picked:
            if keep and budget - len(s[2]) < 0:
                break
            keep.append(s); budget -= len(s[2])
        picked = keep
    return [s[2] for s in picked], total


def _first_str(args):
    for a in args or ():
        if isinstance(a, str) and a.strip():
            return a.strip()
    return ""


def format_hits(kw, hits, total, full):
    """组织给模型看的检索结果。

 唯一不能含糊的事：**给了几条 / 一共命中几条**。
 曾经这里写「以下是……共 %d 条」，模型就把这个数当成了全部 —— 它只拿到
 十几条，真实命中几十条，于是下了个偏小的结论。现在只要没给全就明说，
 连 full 模式被 FULL_CAP 截断时也要说清（曾经写成「全部 N 条」而只列了
 上限那么多条，等于自己又犯了同一个毛病）。
    """
    short = total > len(hits)
    tail_extra = ""
    if short and full:
        head = ("以下是记忆里与「%s」有关的记录（共命中 %d 条，"
                "这里按相关度列出前 %d 条）：" % (kw, total, len(hits)))
    elif short:
        head = ("以下是记忆里与「%s」有关的记录（共命中 %d 条，"
                "这里只给你最相关的 %d 条）：" % (kw, total, len(hits)))
    else:
        head = "以下是记忆里与「%s」有关的记录（共 %d 条，已全部列出）：" % (kw, total)
        if full:
            tail_extra = ("\n⚠️ **命中条数不等于个数** —— 同一件事会在好几天被反复记到，"
                          "回答「一共多少」时要自己归并，别把条数直接当答案。")
    tail = tail_extra + ("\n\n⚠️ 只依据上面的记录回答。记录里没提到的人或事，就说想不起来，"
                         "绝对不要凭印象补充细节。\n"
                         "⚠️ 记录里如果是「某人说……」，那只是**他讲过这句话**，"
                         "不等于事情成立 —— 别替它背书。用你自己的方式讲就行，"
                         "不用原样复述，也不必每次都点名是谁说的。")
    if short and not full:
        tail += ("\n⚠️ 上面不是全部（共命中 %d 条）。如果对方问的是数量、名单这类"
                 "要翻遍全部的，用 full=true 再查一次，否则一定漏。" % total)
    elif short:
        tail += ("\n⚠️ 还有 %d 条没列出来。另外：**命中条数不等于个数** ——"
                 "同一件事会在好几天被反复记到，回答「一共多少」时要自己归并，"
                 "别把条数直接当答案。" % (total - len(hits)))
    return head + "\n" + "\n".join(hits) + tail


def _as_bool(v):
    """模型给的布尔值可能是字符串（"true" / "是"），bool("false") 会是 True。"""
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y", "on", "是", "对", "要")


@llm_tool(name="recall_memory")
async def recall_memory(*args, **kwargs):
    """翻自己的长期记忆，回忆过去发生过的事。

 你眼前只有**最近一小段**记忆，不是全部 —— 手头没有，不等于没发生过。
 所以当答案要「翻遍全部」才给得准（数量、名单、最值、有没有发生过）、
 当问题指的是更早的时间（以前、上次、第一次、这几天），或者你打算回答
    「只有」「就这些」「没有」的时候，都必须先用这个工具查一遍再开口。

 返回的是你当时记下的原话（**也包括你自己以前在群里说过的话** ），
 可以自然地讲出来，别照本宣科念。

    Args:
        keyword(string): 搜索关键词。可以给**一组近义词**，用空格或逗号分开
            —— 你记日记时用的词，和对方问话时用的词经常不一样，多给几个才不会漏。
 要指定**日期**就直接写（2026-09-16 / 09-16 / 9月16号）：给了日期就只翻那一天。
 问「某天谁干了什么」时，**日期和人名一起给**，比只给日期准得多
        full(boolean): 数数/汇总时必须设为 true —— 默认只给最相关的十几条，
 数数一定漏；设为 true 会返回全部命中
    """
    kw = str(kwargs.get("keyword") or _first_str(args)).strip()
    if not kw:
        return "你想让我回忆谁或什么事？给个关键词。"
    # 框架会把插件实例绑到第一个位置参数（functools.partial），
    # 真正的 event 混在 args 里 —— 必须自己找出来，否则拿不到 self_id。
    ev = None
    for a in args:
        if hasattr(a, "get_self_id"):
            ev = a
            break
    try:
        sid = str(ev.get_self_id()) if ev is not None else ""
    except Exception:
        sid = ""
    # 记一笔「这一轮真的调过工具」✓（给文件末尾的"声称查过"观测用）
    try:
        RC_LOOKED["%s|%s" % (sid, str(getattr(ev, "get_group_id", lambda: "")() or ""))] = (
            time.time(), id(ev))
    except Exception:
        pass
    path = _diary_for(sid)
    # 日记 + 发言档案（她自己以前说过的话）一起翻 ——
    # 会话里只留最近几条，所以「我上次说过什么」必须来档案里找 ✓。
    paths = ([path] if path else []) + rc_archives(sid)
    for bot in _bot_entries():
        if str(bot.get("self_id")) == sid and bot.get("notes"):
            note = str(bot["notes"])
            if not os.path.isabs(note):
                note = os.path.join(os.path.dirname(cfg.config_path()), note)
            paths.append(note)
            break
    if not paths:
        return "我还没有长期记忆文件。"
    full = _as_bool(kwargs.get("full"))
    hits, total = search_diary(paths, kw, full=full)
    if not hits:
        # 找不到就明确说找不到 —— 这是防幻觉的第一道闸
        return ("翻了翻记忆，没有找到跟「%s」有关的记录。"
                "可以换个更接近你当时记法的词再查一次（人名、别称，"
                "或者那件事里的另一个说法）；如果还是没有，就直接说你想不起来了，"
                "不要编。") % kw
    return format_hits(kw, hits, total, full)


def rc_archives(self_id):
    """这个 bot 的「发言档案」文件 —— 她自己以前说过的话（按群归档、原样保存）。

 档案是 janitor 搬出来的（会话里只留最近几条，免得她照着自己的旧口气抄），
 所以她要看自己说过什么，就来这里翻 。路径与归属都由 `archive.targets` 配 。
    """
    out = []
    for t in (cfg.section("archive") or {}).get("targets") or []:
        if not isinstance(t, dict):
            continue
        if str(t.get("self_id") or "") != str(self_id):
            continue
        p = str(t.get("file") or "")
        if p and not os.path.isabs(p):
            p = os.path.join(os.path.dirname(cfg.config_path()), p)
        if p and os.path.exists(p):
            out.append(p)
    # 顺带把「额外记忆文件」（extra_diaries：人格档案、私聊日记这类）也纳入检索 ✓ ——
    # 它们平时是整份注入的，但问到细节（「你上次私聊我说了什么」）还得靠检索 ✓。
    for b in _bot_entries():
        if str(b.get("self_id", "")) != str(self_id):
            continue
        for x in (b.get("extra_diaries") or []):
            p = str(x or "")
            if p and not os.path.isabs(p):
                p = os.path.join(os.path.dirname(cfg.config_path()), p)
            if p and os.path.exists(p) and p not in out:
                out.append(p)
    return out


def rc_knowledge_for(self_id):
    """取这个 bot 配置的「查阅型文档」（平时不注入，问到才查）。"""
    for b in _bot_entries():
        if str(b.get("self_id", "")) != str(self_id):
            continue
        ks = b.get("knowledge")
        out = []
        if isinstance(ks, list):
            for k in ks:
                if not isinstance(k, dict):
                    continue
                p = str(k.get("path") or "")
                if p and not os.path.isabs(p):
                    p = os.path.join(os.path.dirname(cfg.config_path()), p)
                if p:
                    out.append({"name": str(k.get("name") or "资料"),
                                "desc": str(k.get("desc") or ""),
                                "boost": k.get("boost") or [],
                                "path": p})
        return out
    return []


def rc_sections(text):
    """按二级标题切段（段头一起保留）。"""
    secs, cur = [], []
    for line in (text or "").splitlines():
        if line.startswith("## ") and cur:
            secs.append("\n".join(cur).strip())
            cur = [line]
        else:
            cur.append(line)
    if cur:
        secs.append("\n".join(cur).strip())
    return [s for s in secs if s]


def _rc_window(sec, terms, max_chars):
    """超长段落：围绕**命中词**取窗口，而不是从头砍 （返回带说明的一段）。

    - 找命中词出现的位置，取 [pos-200, pos+max_chars-400] 这一窗
    - 多个命中词时取**最密集**的那处
    - 窗的两端对齐到换行，别切半个词
    """
    low = sec.lower()
    pos = -1
    best = 0
    for t in terms:
        p = low.find(t.lower())
        if p < 0:
            continue
        # 统计这个位置附近 1500 字内命中了几个词 ⇒ 取更"密集"的地方 ✓
        seg = low[max(0, p - 300):p + 1500]
        dense = sum(1 for x in terms if x.lower() in seg)
        if dense > best or pos < 0:
            best, pos = dense, p
    if pos < 0:
        pos = 0
    head = max(0, pos - 200)
    tail = min(len(sec), head + max_chars - 400)
    win = sec[head:tail]
    # 对齐到换行（前后各让一步，避免切半句）
    if head > 0:
        nl = win.find("\n")
        if 0 <= nl < 120:
            win = win[nl + 1:]
    if tail < len(sec):
        nl = win.rfind("\n")
        if nl > len(win) - 160:
            win = win[:nl]
    note = []
    if head > 0:
        note.append("前面还有 %d 字" % head)
    if tail < len(sec):
        note.append("后面还有 %d 字" % (len(sec) - tail))
    tail_note = ("\n\n（这一节很长，只给了**跟关键词相关的那一段**"
                 + ("；" + "、".join(note) if note else "")
                 + " —— 想看别处，换个更具体的词再查一次）") if note else ""
    return "…" + win.strip() + tail_note


def rc_boost_hit(doc, kw):
    """这份资料有没有被 `boost` 词表点名 —— 有就该排前面。

    2026-12-01 真事故：她问"下一轮是什么"，而那份"当前轮次"的资料写的是另一种说法，
    查询词只命中一个版本号，被打分压到第 5 名，于是她读到别处的内容、答错了对象。
    所以配置里可以给资料标注 `boost: [词...]`：查询命中这些词就优先取它。
    """
    try:
        words = [str(x) for x in (doc.get("boost") or []) if str(x).strip()]
    except Exception:
        return 0
    if not words:
        return 0
    low = str(kw or "").lower()
    return 1 if any(w.lower() in low for w in words) else 0


def rc_search_sections(path, keyword, limit=3, max_chars=8000):
    """在结构化文档里按【段落】检索 —— 问到某个主题就给整段，不是散落的几行。

 返回 (段落列表, 总段数, 最佳分)。**最佳分 = (标题有没有命中, 正文命中几个词)** 
    ⚠️ 2026-10-29：标题必须加权 —— 否则「4.2」这种词在 4.1 节里（`4.2-03` 交叉引用）
 也会命中，再按"段长"排序就会把 4.1 排到 4.2 前面 
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            secs = rc_sections(f.read())
    except (OSError, TypeError, ValueError):
        return [], 0, (0, 0)
    terms = split_terms((keyword or "").lower())
    if not terms:
        return [], len(secs), (0, 0)
    scored = []
    for s in secs:
        low = s.lower()
        hit = sum(1 for t in terms if t in low)
        if not hit:
            continue
        head = s.splitlines()[0].lower() if s else ""
        head_hit = 1 if any(t in head for t in terms) else 0
        scored.append((head_hit, hit, -len(s), s))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    best = (scored[0][0], scored[0][1]) if scored else (0, 0)
    out, used, dropped = [], 0, 0
    for _, _, _, s in scored:
        if used + len(s) <= max_chars:
            out.append(s)
            used += len(s)
            if len(out) >= limit:
                break
            continue
        if not out:
            # ⚠️ 2026-10-29 实测：第一节自己就超过上限时，**截断但要告诉她后面还有** ✓
            # ⚠️ 2026-11-25 改进：**别砍头** ✗ —— 取「命中词附近」的窗口，
            # 否则她拿到的是这一节的开头（往往跟问题无关）⇒ 只能说"翻到一半卡住" ✗
            out.append(_rc_window(s, terms, max_chars))
            used = max_chars
            dropped += 1
            break
        if out and used + len(s) > max_chars:
            # ⚠️ 2026-10-29 实测：这里原来是**静默 break** ✗ ——
            # 第一段自己就超过上限时，后面所有段全被丢掉 ⇒ 她答「资料里没给」✗
            dropped = len(scored) - len(out)
            try:
                logger.info("[mindscape_recall] 段落超出上限被截掉 | 已给=%d 段 | 丢掉=%d 段 | 上限=%d 字",
                            len(out), dropped, max_chars)
            except Exception:
                pass
            break
        out.append(s)
        used += len(s)
        if len(out) >= limit:
            break
    return out, len(secs), best


@llm_tool(name="lookup_knowledge")
async def lookup_knowledge(*args, **kwargs):
    """查资料库：部署方配置的「查阅型资料」（平时不注入，问到才查）。

 什么时候查：**具体数值 / 谁是谁 / 外面发生过什么 / 某个说法的原始出处** ——
 凡是「答错会被当场抓住」的事实题，都先查再开口，**不要凭印象编**。
 具体有哪几份资料、各管什么，由部署方在配置里决定；**不带关键词调用会返回可用清单**
    （之后用 which 指定更准，不填就全查）。

 返回的是资料原文 —— 用你自己的口吻讲出来，别照本宣科念。
 资料里没有的，就直说不知道，**绝不要编**。

    Args:
        keyword(string): 查询关键词，可以给一组（空格或逗号分开）。
 例：某个名字 是谁 / 某个数值 是多少 / 某件事 的经过 / 某个说法 出处
        which(string): 只看某一份时填它的名字（见返回的「可用资料」清单），不填就全查
    """
    ev = None
    for a in args:
        if hasattr(a, "get_self_id"):
            ev = a
            break
    try:
        sid = str(ev.get_self_id()) if ev is not None else ""
    except Exception:
        sid = ""

    # 开关（2026-10-23）：**默认开启** —— 只有显式写 `knowledge_tool.enabled: false` 才关。
    # 通用框架不该假设每个 bot 都有资料库；关掉/没配时明说「不可用」，别让她反复来查 ✗
    off = (cfg.section("knowledge_tool") or {}).get("enabled") is False
    docs = [] if off else rc_knowledge_for(sid)
    if not docs:
        try:
            logger.info("[mindscape_recall] lookup_knowledge 不可用 | bot=%s | 开关=%s | 资料=0",
                        sid or "?", "off" if off else "on")
        except Exception:
            pass
        return ("我这边没有可查的资料库（这条通道没开）。别反复调用它 —— "
                "知道多少就说多少，不清楚就说不清楚。")

    catalog = "｜".join("%s（%s）" % (d["name"], d["desc"] or "无说明") for d in docs)
    kw = str(kwargs.get("keyword") or _first_str(args)).strip()
    if not kw:
        # 不带关键词 ⇒ 回清单（这是「有哪些资料」唯一的暴露点，不占 prompt 前缀 ✓）
        return "资料库里有这些，用哪份就填哪个名字（或直接给关键词我去搜）：\n" + catalog

    want = str(kwargs.get("which") or "").strip()
    blocks, names = [], []
    # ⚠️ 2026-10-29 实测：她给 kw=「言灵 寓言集其三 台词」⇒ 命中 5 份 / 8 段，
    # 目标那份《千星纪游PV》排在**最后** ⇒ 被噪音埋住，她答「没存货」✗
    #    ⇒ 多份命中时：① **最相关的排最前** ② **每份只给最优 1 段**（降噪 ✓）
    # ⚠️ 2026-11-25 真事故：她传 `which='A、B、C'`（一次给了三个资料名）⇒
    # 旧逻辑用「want 是否是名字的子串」判断 ⇒ **多名字必然 0 命中** ⇒ 她白查一次 ✗
    #   ⇒ ① 按分隔符拆开，任一命中即算 ✓ ② 拆完一个都没命中 ⇒ 当作没给 which（退化全库）✓
    wants = [x.strip() for x in re.split(r"[、,，/|；;\s]+", str(want or "")) if x.strip()]

    def _want_ok(name):
        if not wants:
            return True
        return any(w in name or name in w for w in wants)

    picked = []
    for d in docs:
        if not _want_ok(d["name"]):
            continue
        hits, total, score = rc_search_sections(d["path"], kw)
        boost = rc_boost_hit(d, kw)
        if boost and hits:
            # 被词表点名时，含这些词的段排前面（她要问的是"轮次"，不是别的杂项）
            _bw = [str(x).lower() for x in (d.get("boost") or []) if str(x).strip()]
            hits = sorted(hits, key=lambda s: -sum(1 for w in _bw if w in s.lower()))
        if hits:
            picked.append((score, d["name"], hits, boost))
        elif boost:
            # 被 boost 点名但正文没命中那些词 ⇒ 至少把那一段（含 boost 词的）给她 ✓
            bh, _, _ = rc_search_sections(d["path"], " ".join(d.get("boost") or []))
            if bh:
                picked.append((score, d["name"], bh, boost))
    if wants and not picked:
        # 给了 which 却什么都没查到 ⇒ 回退全库再找一遍（她说得出名字，说明她真想查这块 ✓）
        for d in docs:
            hits, total, score = rc_search_sections(d["path"], kw)
            if hits:
                picked.append((score, d["name"], hits, rc_boost_hit(d, kw)))
    multi = len(picked) > 1
    # ⚠️ 2026-10-29 实测：原来按"段长"排 ⇒ 4.1（更长）压过 4.2 ⇒ 她讲错版本 ✗
    #    ⇒ 先看**标题命中**，再看命中词数，最后才看长度；并且多份命中只给最相关 3 份（降噪）
    # boost 优先（2026-12-01）：被词表点名的资料排最前 ✓
    picked.sort(key=lambda x: (-x[3], -x[0][0], -x[0][1], -sum(len(h) for h in x[2])))
    if multi:
        picked = picked[:3]
    for _idx, (_score, name, hits, _boost) in enumerate(picked):
        names.append(name)
        if not multi:
            blocks.extend(hits)
        elif _idx == 0:
            # ⚠️ 2026-10-30 实测：最相关那份的"最佳段"可能只是**标题+前言**（几百字），
            # 正文干货在下一段 ⇒ 第一名给 2 段 ✓（其余仍 1 段，防噪音）
            blocks.extend(hits[:2])
        else:
            blocks.extend(hits[:1])
    try:
        logger.info("[mindscape_recall] lookup_knowledge | bot=%s | kw=%s | which=%s | 资料=%d | 命中份=%d | 段=%d",
                    sid or "?", kw[:40], want[:20] or "-", len(docs), len(names), len(blocks))
    except Exception:
        pass
    if not blocks:
        return ("查了资料库（可用：%s），没有跟「%s」直接相关的内容。"
                "换个更贴的说法再查一次；如果还是没有，就老实说这块你不清楚，"
                "不要凭印象编。" % ("、".join(d["name"] for d in docs), kw))
    head = "【资料原文 · %s】用你自己的口吻讲，别照念：\n\n" % "、".join(names)
    tail = ("\n\n（以上是资料，讲的时候不要提「资料」「文档」这些词。）"
            "\n（本次返回 %d 段 · 共 %d 字；不够就换个更贴的说法再查一次 —— "
            "别把「没读到」说成「没有」。）" % (len(blocks), sum(len(b) for b in blocks)))
    return head + "\n\n".join(blocks) + tail


# ── 观测：有没有「声称查过、其实没查」 ────────────────────────────────
# 2026-10-29 实况 ✗：她说「我翻过了~……伊德莉拉的名字我一次都没见着」，
# 但那一轮日志里**一条 lookup_knowledge 都没有** —— 她把 40 分钟前那次查询记成了「本轮」✗
# 口径：**只记告警、不改文本** ✓（先测出事实，再决定要不要动嘴 ✗）
RC_LOOKED = {}           # 会话键 → (时间戳, event id)
RC_CLAIM_RE = re.compile(r"我查过|我翻过|翻过了|查过资料|看过资料|查了资料|我查了一下|我去查了")
RC_CLAIM_SEEN = set()


def rc_text_of(result):
    """从结果链里拼纯文本 """
    parts = []
    for c in (getattr(result, "chain", None) or []):
        txt = getattr(c, "text", None)
        if isinstance(txt, str) and txt:
            parts.append(txt)
    return "".join(parts)


@filter.on_decorating_result(priority=-6)
async def rc_claim_hook(*args, **kwargs):
    """正文声称查过资料，但这一轮没调 lookup_knowledge ⇒ 记一条告警（**不改文本**）"""
    try:
        event = None
        for a in args:
            if hasattr(a, "get_self_id"):
                event = a
                break
        if event is None:
            return
        res = event.get_result()
        if res is None:
            return
        hit = RC_CLAIM_RE.search(rc_text_of(res))
        if not hit:
            return
        sid = str(event.get_self_id())
        key = "%s|%s" % (sid, str(getattr(event, "get_group_id", lambda: "")() or ""))
        looked = RC_LOOKED.get(key)
        if looked and (looked[1] == id(event) or time.time() - looked[0] < 180):
            return                                   # 本轮/近 3 分钟真查过 ⇒ 正常 ✓
        mid = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        if mid and mid in RC_CLAIM_SEEN:
            return
        if mid:
            RC_CLAIM_SEEN.add(mid)
        logger.warning("[mindscape_recall] 正文声称查过资料，但本轮没调 lookup_knowledge | bot=%s | 命中=%s",
                       sid, hit.group(0))
    except Exception as e:
        logger.debug("[mindscape_recall] 声称查过观测异常: %s", str(e)[:80])
