"""稳定前缀翻译 (translate_stream.py) 的纯逻辑单元测试 — 不需要模型。

    cd whicc && ./venv-standalone/bin/python -m unittest tools.test_stable_prefix -v

覆盖三块:
  - split_source_clauses / source_blocks: 源文按子句边界切分
  - merge_shown: 稳定前缀显示规则 (只追加 / 只改尾部 / 新内容够多才整体换)
  - UtteranceState: 一句话的提交计划 (partial 节流, final 复用, 切在块中间)
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import translate_stream as ts  # noqa: E402


class FakeWorker:
    """按真实 worker 的方式驱动状态机: 计划 → 提交 → 记 seen / 请求时刻。
    译文用占位符, 不发请求。"""

    def __init__(self):
        self.u = ts.UtteranceState()
        self.now = 100.0
        self.calls = []

    def partial(self, source, dt):
        self.now += dt
        u = self.u
        plan = u.plan_partial(source, self.now)
        for block in plan["commit"]:
            u.commit(block, f"<{block[:6]}>")
            u.last_req_at = self.now
            self.calls.append(("commit", block))
        if plan["open"]:
            u.open_req = u.open_src = plan["open"]
            u.open_tgt = "<tmp>"
            u.last_req_at = self.now
            self.calls.append(("open", plan["open"]))
        u.seen = source
        return plan

    def final(self, source):
        u = self.u
        plan = u.plan_final(source)
        for block in plan["commit"]:
            u.commit(block, f"<{block[:6]}>")
            self.calls.append(("commit", block))
        return plan, u.final_text(source)


class SplitClauses(unittest.TestCase):
    def test_english(self):
        self.assertEqual(
            ts.split_source_clauses("I worked there for three years, and then I moved, because I wanted more."),
            (["I worked there for three years,", "and then I moved,", "because I wanted more."], ""))
        self.assertEqual(ts.split_source_clauses("Exactly. Employers usually don't expect"),
                         (["Exactly."], "Employers usually don't expect"))

    def test_abbreviations_and_decimals_do_not_split(self):
        self.assertEqual(ts.split_source_clauses("I talked to Dr. Smith about the role"),
                         ([], "I talked to Dr. Smith about the role"))
        self.assertEqual(ts.split_source_clauses("it costs 3.5 million dollars"),
                         ([], "it costs 3.5 million dollars"))
        self.assertEqual(ts.split_source_clauses("The cost was 3.5. Then we left"),
                         (["The cost was 3.5."], "Then we left"))

    def test_full_width_punctuation_closes_without_space(self):
        self.assertEqual(ts.split_source_clauses("我觉得很难，因为时间不够，所以先做了。后来我们"),
                         (["我觉得很难，", "因为时间不够，", "所以先做了。"], "后来我们"))
        self.assertEqual(ts.split_source_clauses("真的吗？真的！"), (["真的吗？", "真的！"], ""))

    def test_first_short_block_merges_into_next(self):
        # "So," 单独翻是 "所以，", 连着下文才是 "那么，"
        self.assertEqual(ts.source_blocks("So, tell me about yourself, and why"),
                         (["So, tell me about yourself,"], "and why"))
        self.assertEqual(ts.source_blocks("So, tell me about"), ([], "So, tell me about"))
        self.assertEqual(ts.source_blocks("Exactly. Employers usually"),
                         (["Exactly."], "Employers usually"))

    def test_lone_short_lead_stays_open(self):
        # 源文恰好只是一个短引导语: 不提交, 留着当开子句 — 否则下文一来它被
        # 并进下一块, 已提交的块被丢弃, 草稿从第一个字重新长 ("啊，对，" → "啊")
        self.assertEqual(ts.source_blocks("Ah yes,"), ([], "Ah yes,"))
        self.assertEqual(ts.source_blocks("Ah yes, some learners"), ([], "Ah yes, some learners"))
        self.assertEqual(ts.source_blocks("Ah yes, some learners say sorry,"),
                         (["Ah yes, some learners say sorry,"], ""))
        # 句末的短块 ("Exactly.") 照常闭合; 够长的首块 ("For example,") 不受影响
        self.assertEqual(ts.source_blocks("Exactly."), (["Exactly."], ""))
        self.assertEqual(ts.source_blocks("For example,"), (["For example,"], ""))

    def test_blocks_only_grow_while_source_grows(self):
        # 源文变长时已闭合的块只能追加 — 状态机靠这个判断 ASR 有没有改写已提交的内容
        for sources in (
            ["Ah yes,", "Ah yes, some", "Ah yes, some learners", "Ah yes, some learners say",
             "Ah yes, some learners say sorry,", "Ah yes, some learners say sorry, and then I"],
            ["So,", "So, tell me", "So, tell me about yourself,", "So, tell me about yourself, and why"],
            ["Well,", "Well, I think", "Well, I think that's a great question,",
             "Well, I think that's a great question, and here is why. Let me explain"],
        ):
            done = []
            for src in sources:
                ready, _open = ts.source_blocks(src)
                self.assertEqual(ready[:len(done)], done, src)
                done = ready


class MergeShown(unittest.TestCase):
    def test_append(self):
        self.assertEqual(ts.merge_shown("我认为最重要的是", "我认为最重要的是要诚实"),
                         (True, "我认为最重要的是要诚实"))

    def test_never_shrinks(self):
        shown = "我认为最重要的是要诚实"
        self.assertEqual(ts.merge_shown(shown, "我认为"), (False, shown))

    def test_tail_revision(self):
        self.assertEqual(ts.merge_shown("我最喜欢的是合作", "我最喜欢的是与设计"),
                         (True, "我最喜欢的是与设计"))
        # 尾部要改, 但新译文还比屏幕上的短 → 等它长过来再换
        self.assertEqual(ts.merge_shown("我最喜欢的是合作", "我最喜欢的是"),
                         (False, "我最喜欢的是合作"))

    def test_head_rewrite_never_replaces_mid_clause(self):
        shown = "我参与过的最具挑战性的项目"
        self.assertEqual(ts.merge_shown(shown, "我去年参与过的最具挑战性的项目是一个客户数据平台。"),
                         (False, shown))

    def test_reword_flip_flop_is_held(self):
        # 新旧长度相近、只是说法不同: 改 7 字只新带 3 字 → 不换, 不来回跳
        shown = "所以我们可以一个"
        self.assertEqual(ts.merge_shown(shown, "这样我们就能多一点点"), (False, shown))
        shown = "所以我们能稍微更随意一点"
        self.assertEqual(ts.merge_shown(shown, "这样我们就能多一点非正式的替代方案"), (False, shown))

    def test_small_mid_edit_with_lots_of_new_content_replaces(self):
        # "你"→"你们" 这种小改动不该挡住后面 30 个字的新内容
        self.assertEqual(
            ts.merge_shown("所以你可能会打个招呼",
                           "所以你们可能会互相打个招呼，大家好，我叫约翰·史密斯，大概就是那样非正式的说法"),
            (True, "所以你们可能会互相打个招呼，大家好，我叫约翰·史密斯，大概就是那样非正式的说法"))


class JoinText(unittest.TestCase):
    def test_cjk_joins_directly_and_latin_gets_a_space(self):
        self.assertEqual(ts.join_text("许多学习者过于担心", "但清晰的发音"),
                         "许多学习者过于担心但清晰的发音")
        self.assertEqual(ts.join_text("I worked there for three years,", "and then I moved"),
                         "I worked there for three years, and then I moved")


class UtteranceState(unittest.TestCase):
    def test_clause_without_comma_is_retranslated_with_throttling(self):
        sentence = "Many learners worry too much about sounding like native speakers"
        a = "Many learners worry too much"
        b = "Many learners worry too much about"            # +6 字符
        c = "Many learners worry too much about sounding like"  # +14 字符
        w = FakeWorker()
        self.assertEqual(w.partial(a, 0)["open"], a)        # 首帧 ≥ MIN_OPEN_CHARS
        self.assertIsNone(w.partial(b, 0.2)["open"])         # 间隔不够且只长 6 字符
        self.assertEqual(w.partial(c, 0.2)["open"], c)      # 间隔不够但新增 ≥ 8
        self.assertEqual(w.partial(sentence, 0.7)["open"], sentence)
        self.assertEqual([x for x in w.calls if x[0] == "commit"], [])  # 没标点不提交

    def test_comma_commits_and_freezes(self):
        head = "Many learners worry too much about sounding like native speakers,"
        sentence = head + " but clear pronunciation matters much more."
        w = FakeWorker()
        w.partial(head, 0.1)                                # 逗号到了 → 闭合
        self.assertEqual(w.calls[-1], ("commit", head))
        frozen = w.u.shown
        w.partial(sentence[:-1], 0.3)
        self.assertEqual(w.u.tgt, frozen)                    # 已提交部分不再变
        plan, zh = w.final(sentence)
        self.assertEqual(plan["commit"], ["but clear pronunciation matters much more."])
        self.assertEqual(w.calls.count(("commit", "but clear pronunciation matters much more.")), 1)
        self.assertEqual(zh, ts.join_text("<Many l>", "<but cl>"))

    def test_final_shorter_than_partial_on_block_boundary_reuses(self):
        w = FakeWorker()
        w.partial("Here's an example, sometimes I focus", 0)
        self.assertEqual(w.calls[0], ("commit", "Here's an example,"))
        n = len(w.calls)
        plan, zh = w.final("Here's an example,")
        self.assertEqual(plan["commit"], [])
        self.assertEqual(len(w.calls), n)                    # 不发新请求
        self.assertEqual(zh, "<Here's>")

    def test_final_cut_inside_committed_block_is_not_reused(self):
        # 回归: partial 带句号被整块提交, ASR 又在块里的连词前切了句。
        # 之前把整块译文当 final → 译文含下一句的内容, 下一句再翻一遍 (重复)。
        u = ts.UtteranceState()
        block = "Arrogance often sounds exaggerated or overly self focused."
        u.seen = block
        u.commit(block, "傲慢往往听起来言过其实或过于以自我为中心。")
        self.assertEqual(u.plan_final("Arrogance often sounds exaggerated"),
                         {"commit": [], "rewritten": True})

    def test_final_on_block_boundary_vs_inside_second_block(self):
        b1, b2 = "I think that's a great question,", "and here is why."
        self.assertEqual(ts.source_blocks(b1 + " " + b2 + " Let me explain")[0], [b1, b2])
        u = ts.UtteranceState()
        u.seen = b1 + " " + b2 + " Let me explain"
        u.commit(b1, "T1，")
        u.commit(b2, "T2。")
        self.assertEqual(u.plan_final(b1), {"commit": [], "rewritten": False})
        self.assertEqual(u.final_text(b1), "T1，")
        self.assertEqual(u.final_text(b1 + " " + b2), "T1，T2。")
        self.assertEqual(u.plan_final(b1 + " and here is"), {"commit": [], "rewritten": True})
        self.assertEqual(u.plan_final(b1 + " " + b2 + " Let me explain"),
                         {"commit": ["Let me explain"], "rewritten": False})

    def test_short_lead_does_not_reset_the_utterance(self):
        # 实时回归: partial "Ah yes," 被整块提交, 下一帧 "Ah yes, some learners"
        # 把它并进下一块 → 状态机当 ASR 改写, 整句重置, 草稿 "啊，对，" 缩回 "啊"
        w = FakeWorker()
        w.partial("Ah yes,", 0)
        self.assertEqual([x for x in w.calls if x[0] == "commit"], [])
        w.partial("Ah yes, some learners", 0.5)
        self.assertEqual(w.u.closed, [])
        w.partial("Ah yes, some learners say sorry,", 0.5)
        self.assertEqual(w.calls[-1], ("commit", "Ah yes, some learners say sorry,"))
        plan, _zh = w.final("Ah yes, some learners say sorry, and then I stopped")
        self.assertEqual(plan["commit"], ["and then I stopped"])

    def test_new_utterance_and_degraded(self):
        w = FakeWorker()
        w.partial("Exactly employers", 0)
        self.assertFalse(w.u.same_utterance("Self awareness is"))
        self.assertEqual(w.partial("Self awareness is a very important", 0)["open"],
                         "Self awareness is a very important")   # 新句不受上一句节流影响
        w.u.degraded = True
        self.assertIsNone(w.partial("Self awareness is a very important professional skill", 0.5)["open"])
        self.assertEqual(w.partial("Self awareness is a very important professional skill.", 0.5)["commit"], [])


if __name__ == "__main__":
    unittest.main()
