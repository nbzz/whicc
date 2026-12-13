"""离线验证实时链路。替身仅替换采集、推理和翻译服务。"""
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import signal
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import audio
import translate_stream as ts
import whicc


class SpeechTests(unittest.TestCase):
    def test_safe_cuts(self):
        for text in ("The price is 1,000 dollars", "We meet at 12:30", "Go to https://example.com"):
            self.assertIsNone(whicc._clause_cut(text, 5))
        self.assertEqual(whicc._sentence_boundary_cut("We are finished. Dr. Li"), 16)
        self.assertIsNone(whicc._sentence_boundary_cut("I met J. Smith"))
        self.assertEqual(whicc.postprocess("So, so, so, what next?"), "So, what next?")

    def test_wait_for_complete_words_without_punctuation(self):
        def cut(text, gap):
            return whicc.decide_stream_cut(text, elapsed=1.5, gap=gap, soft_sec=4.6,
                                           hard_sec=7.5, soft_chars=110,
                                           hard_chars=225, min_chars_pre=8)
        self.assertIsNone(cut("I love this", 0.64))
        self.assertEqual(cut("I love this library.", 0.32), (20, "punct_vad"))
        self.assertEqual(cut("I love this", 0.96), (11, "pause"))

    def test_mps_precision_falls_back_to_original_weights(self):
        import torch
        from transformers import AutoProcessor, AutoModelForRNNT
        with patch.object(whicc, "_nemotron_bundle", None), \
             patch.dict(os.environ, {"WHICC_ASR_PRECISION": "auto"}), \
             patch.object(torch.backends.mps, "is_available", return_value=True), \
             patch.object(AutoProcessor, "from_pretrained"), \
             patch.object(AutoModelForRNNT, "from_pretrained") as load, \
             patch.object(whicc, "_warmup_nemotron", side_effect=[RuntimeError("fp16"), None]) as warm, \
             contextlib.redirect_stdout(io.StringIO()):
            bundle = whicc._load_nemotron_hf("local", live=True)
            self.assertEqual(load.call_count, 2)
            self.assertEqual([call.args[0][3] for call in warm.call_args_list], [torch.float16, torch.float32])
            self.assertEqual(bundle[3], torch.float32)

    def test_prompt_codes(self):
        proc = SimpleNamespace(prompt_dictionary={"auto": 1, "zh-CN": 2, "en": 3})
        self.assertEqual(whicc._prompt_language(proc, "zh-cn"), "zh-CN")
        self.assertEqual(whicc._prompt_language(proc, "unknown"), "auto")

    def test_ring_boundaries(self):
        ring = audio.AudioRing(max_blocks=2)
        for i in range(3):
            ring.append(np.array([i, i], dtype=np.float32))
        np.testing.assert_array_equal(ring.read(1, 8), [0, 1, 1, 2, 2, 0, 0])
        ring.trim(4)
        np.testing.assert_array_equal(ring.read(3, 6), [0, 2, 2])

    def test_live_switch_drains_once_and_keeps_clock(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "lang_config.json"
            output = Path(folder) / "events.jsonl"
            config.write_text('{"audio_source":"mic","source_lang":"zh-cn"}')
            sources = []

            class Source(audio.AudioSource):
                def start(self):
                    sources.append(self.label)
                    self.ring.append(np.ones(16000, dtype=np.float32))
                def stop(self):
                    self.shutdown()

            class Runner:
                def __init__(self, ring, source_done, language):
                    self.processed_samples = ring.available
                    self._token_queue = queue.Queue()
                    self._thread = SimpleNamespace(join=lambda timeout: None)
                    self.language = language
                    self.error = None
                def start(self):
                    self._token_queue.put(whicc.StreamUpdate(f"Captured {sources[-1]} {self.language}", 16000))
                    if len(sources) == 1:
                        config.write_text('{"audio_source":"system"}')
                        signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
                    self._token_queue.put(None)
                def stop(self):
                    pass

            proc = SimpleNamespace(prompt_dictionary={"auto": 1, "zh-CN": 2})
            argv = ["whicc", "--lang-config", str(config), "--events-jsonl", str(output)]
            old_handler = signal.getsignal(signal.SIGHUP)
            try:
                with patch.object(sys, "argv", argv), patch.object(whicc, "NemotronStreamRunner", Runner), \
                     patch.object(whicc, "_nemotron_bundle", (None, proc, None, None)), \
                     patch.object(audio, "make_source", lambda mode, **kw: Source(mode)), \
                     contextlib.redirect_stdout(io.StringIO()):
                    whicc.main()
            finally:
                signal.signal(signal.SIGHUP, old_handler)
            events = map(json.loads, output.read_text().splitlines())
            finals = [(e["text"], e["audio_end_sec"]) for e in events if e["event_type"] == "final"]
            self.assertEqual(finals, [("Captured mic zh-CN", 1), ("Captured system zh-CN", 2)])


class TranslationTests(unittest.TestCase):
    def test_queue_compaction(self):
        batch = [("partial", {}, "Hello"), ("partial", {}, "Hello again"),
                 ("final", {}, "Hello"), ("partial", {}, "Hello again"),
                 ("final", {}, "Hello again!"), ("partial", {}, "New")]
        self.assertEqual(ts._compact_batch(batch), [batch[i] for i in (1, 2, 4, 5)])

    def test_new_key_without_previous_final_resets_translation(self):
        worker = ts.TranslateWorker(None, ts.TranslationState(), io.StringIO(), io.StringIO(),
                                    io.StringIO(), threading.Lock(), dict(errors=0), True)
        seen = []
        def partial(event, text, key):
            worker.utt.commit(text, "撤回的译文")

        def final(event, text, key):
            seen.append(worker.utt.tgt)

        with patch.object(worker, "_do_partial", partial), patch.object(worker, "_do_final", final), \
             patch.object(worker, "_write_final_output"):
            worker.dispatch_partial({}, "The", "asr-1")
            worker.dispatch_final({}, "A new sentence.", "asr-2", 0)
            worker.start()
            worker.stop()
        self.assertEqual(seen, [""])

    def test_interrupted_stream_never_reused(self):
        class Broken:
            def translate_streaming(self, text, on_token, target_lang):
                on_token("半", "半")
                raise TimeoutError("test")
            def translate(self, *args, **kwargs):
                raise TimeoutError("test")

        log = io.StringIO()
        worker = ts.TranslateWorker(Broken(), ts.TranslationState(), log, io.StringIO(),
                                    io.StringIO(), threading.Lock(),
                                    dict(errors=0, deltas=0, fallbacks=0, translated=0), True)
        text = "A full sentence with several words"
        event = dict(text=text, seg_start=1, seg_end=2)
        with contextlib.redirect_stdout(io.StringIO()):
            worker._do_partial(event, text, "draft")
            result = worker._do_final(event, text, "final")
            worker._write_final_output(result, event)
        records = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(records[-1]["translated_full_text"], "")
        self.assertEqual(records[-1]["source_text"], text)
        self.assertEqual(records[-1]["event_type"], "translation_final")
        self.assertFalse(worker.utt.seen)

    def test_utf8_resume_and_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "events.jsonl"
            config = root / "lang_config.json"
            config.write_text('{"translation_enabled":true,"target_lang":"ja","translation_url":"http://test"}')
            record = dict(event_type="final", text="你好世界", seg_start=1, seg_end=2, accepted=True)
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
            split = line.index("你".encode()) + 1
            path.write_bytes(line[:split])
            argv = ["translate", "--out-dir", folder, "--events", str(path), "--mode", "partial", "--once"]
            with patch.object(sys, "argv", argv), patch.object(ts, "HyMT2Translator") as factory, \
                 contextlib.redirect_stdout(io.StringIO()):
                service = factory.return_value
                service.glossary = {}
                service.translate.return_value = ("こんにちは", 4)
                ts.main()
                service.translate.assert_not_called()
                with path.open("ab") as f:
                    f.write(line[split:])
                ts.main()
                ts.main()
                service.translate.assert_called_once_with("你好世界", target_lang="Japanese")
                replacement = root / "replacement"
                replacement.write_bytes(b"null\n" + line)
                replacement.replace(path)
                ts.main()
                self.assertEqual(service.translate.call_count, 2)

    def test_disabled_never_contacts_endpoint(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "lang_config.json").write_text('{"translation_enabled":false,"translation_url":"http://test"}')
            path = root / "events.jsonl"
            path.write_text(json.dumps(dict(event_type="final", accepted=True, text="原文",
                                            seg_start=0, seg_end=0)) + "\n")
            with patch.object(sys, "argv", ["translate", "--events", str(path), "--out-dir", folder]), \
                 patch.object(ts, "HyMT2Translator") as factory, \
                 patch.object(ts.time, "sleep", side_effect=KeyboardInterrupt), \
                 contextlib.redirect_stdout(io.StringIO()):
                ts.main()
                factory.assert_not_called()
            self.assertEqual(json.loads((root / "translation_events.jsonl").read_text())["source_text"], "原文")


class GlossaryTests(unittest.TestCase):
    def test_preserve_manual_edits_and_ignore_temporary_terms(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "glossary.json")
            saved = {"zh2en": {"猫": "cat", "狗": "dog"}, "_meta": {"猫": {"hits": 8}}}
            Path(path).write_text(json.dumps(saved))
            terms = {"cat": "猫", "bird": "鸟"}
            ts._track_hits(path, {"en2zh": terms}, terms)
            ts._flush_glossary_meta(path)
            result = json.loads(Path(path).read_text())
            self.assertEqual(result["zh2en"], saved["zh2en"])
            self.assertEqual(list(result["_meta"]), ["猫"])
            self.assertEqual(result["_meta"]["猫"]["hits"], 9)

    def test_recent_events_across_chunks(self):
        import glossary_refresher as gr
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.jsonl"
            with path.open("w") as f:
                for i in range(3):
                    e = dict(event_type="translation_final", source_text=f"第{i}句", extra="中" * 24000)
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                f.write('{"event_type":"translation_final","source_key":"init-x","source_text":"启动"}\n')
                f.write('{"event_type":"translation_final"')
            with patch.object(gr, "EVENTS_PATH", str(path)):
                self.assertEqual(gr.load_events(2), ["第1句", "第2句"])


class PauseTests(unittest.TestCase):
    def test_stalled_capture_ends_once_and_overflow_skips_missing_audio(self):
        ring = audio.AudioRing(max_blocks=1)
        done, stop = threading.Event(), threading.Event()
        with patch.object(audio.time, "monotonic", side_effect=[1, 1.6, 1.7]):
            ring.append(np.ones(10))
            self.assertEqual(ring.wait_chunk(0, 15, done, stop), (10, "audio_starve"))
            ring.append(np.ones(8))
        self.assertEqual(ring.wait_chunk(0, 6, done, stop), (10, "overflow"))
        self.assertEqual(ring.wait_chunk(10, 18, done, stop), (18, ""))
        stop.set()
        self.assertEqual(ring.wait_chunk(18, 30, done, stop), (18, "stop"))

    def test_reused_audio_pipe_skips_stale_samples(self):
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b"old")
            audio.SystemAudioSource._discard_backlog(read_fd)
            os.write(write_fd, b"new")
            self.assertEqual(os.read(read_fd, 6), b"new")
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_gap_and_rapid_resume_while_decoder_busy(self):
        ring = audio.AudioRing()
        done, stop = threading.Event(), threading.Event()
        with patch.object(audio.time, "monotonic", side_effect=[1, 1.25, 1.8]):
            for value in (1, 2, 3):
                ring.append(np.array([value, value], dtype=np.float32))
        self.assertEqual(ring.wait_chunk(0, 4, done, stop), (4, ""))
        self.assertEqual(ring.wait_chunk(0, 6, done, stop), (4, "audio_starve"))
        np.testing.assert_array_equal(ring.read(2, 6, limit=4), [2, 2, 0, 0])
        self.assertEqual(ring.wait_chunk(4, 6, done, stop), (6, ""))
        done.set()
        self.assertEqual(ring.wait_chunk(4, 9, done, stop), (6, "eof"))

    def test_padding_does_not_steal_next_chunk_or_move_clock(self):
        class Inputs(dict):
            input_features = np.ones((1, 4, 1))
            def to(self, *args, **kwargs):
                return self

        class Processor:
            feature_extractor = SimpleNamespace(sampling_rate=16000, hop_length=1, n_fft=2)
            num_samples_first_audio_chunk = num_mel_frames_first_audio_chunk = 4
            num_samples_per_audio_chunk = 6
            num_mel_frames_per_audio_chunk = 4
            def __call__(self, wav, **kw):
                frames.append(wav.tolist())
                return Inputs()

        def generate(input_features, **kwargs):
            list(input_features)

        frames = []
        ring, done = audio.AudioRing(), threading.Event()
        with patch.object(audio.time, "monotonic", side_effect=[1, 2]):
            ring.append(np.ones(7, dtype=np.float32))
            ring.append(np.ones(2, dtype=np.float32) * 2)
        done.set()
        with patch.object(whicc, "_nemotron_bundle", (SimpleNamespace(generate=generate), Processor(), None, None)), \
             patch.object(whicc, "_caption_streamer"):
            runner = whicc.NemotronStreamRunner(ring, done)
            self.assertEqual(runner._session(0), "audio_starve")
            self.assertEqual(runner.processed_samples, 7)
            self.assertEqual(frames, [[1]*4, [1]*4 + [0]*2, [0]*6])
            self.assertEqual(runner._session(7), "eof")
            self.assertEqual(runner.processed_samples, 9)
            self.assertEqual(frames[3], [2, 2, 0, 0])
            self.assertEqual(runner._session(9), "eof")

    def test_idle_word_is_emitted_once_then_stream_continues(self):
        import torch
        words = {1: "this", 2: " library", 3: " again"}
        tokenizer = SimpleNamespace(decode=lambda ids, **kw: "".join(words[i] for i in ids))
        runner = SimpleNamespace(model=SimpleNamespace(config=SimpleNamespace(blank_token_id=0)),
                                 processor=SimpleNamespace(tokenizer=tokenizer),
                                 processed_samples=1000, _token_queue=queue.Queue())
        stream = whicc._caption_streamer(runner)
        stream.put(torch.tensor([1]))
        stream.put(torch.tensor([2]))
        runner.processed_samples += 10240
        stream.flush_idle()
        self.assertEqual(runner._token_queue.get_nowait().text, "this ")
        self.assertTrue(runner._token_queue.empty())
        stream.put(torch.tensor([0]))
        runner.processed_samples += 5120
        stream.flush_idle()
        stream.flush_idle()
        tail = runner._token_queue.get_nowait()
        self.assertEqual((tail.text, tail.reason), ("library", "pause"))
        stream.on_finalized_text(". ")
        stream.put(torch.tensor([3]))
        stream.end()
        self.assertEqual("".join(t.text for t in runner._token_queue.queue), " again")

    def test_discard_withdraws_only_visible_draft_and_rotates_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "log"
            writer = whicc.EventLogger(str(path))
            writer.log_partial(0, 0, 0, 1, "The")
            writer.discard_partial()
            writer.discard_partial()
            writer.log_partial(0, 0, 0, 2, "Something else")
            writer.close()
            a, b, c = map(json.loads, path.read_text().splitlines())
            self.assertEqual(b, {"event_type": "discard", "source_key": a["source_key"]})
            self.assertNotEqual(b["source_key"], c["source_key"])

    def test_shared_key_rotates_on_final(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "log"
            writer = whicc.EventLogger(str(path))
            writer.log_partial(0, 0, 0, 1, "One")
            writer.log_final(0, 0, 0, 2, 2, 0, 0, 1, "", 0, "One two.")
            writer.log_partial(1, 1, 2, 3, "Three")
            writer.close()
            a, b, c = [ts._source_key(json.loads(line)) for line in path.read_text().splitlines()]
            self.assertEqual(a, b)
            self.assertNotEqual(b, c)


class RecoveryTests(unittest.TestCase):
    def test_checkpoint_waits_for_final_and_recovers_on_error(self):
        log = io.StringIO()
        worker = ts.TranslateWorker(None, ts.TranslationState(), log, io.StringIO(), io.StringIO(),
                                    threading.Lock(), dict(errors=0), True)
        event = dict(text="Keep me", seg_start=1, seg_end=1)
        worker.dispatch_final(event, event["text"], "key", 32)
        self.assertEqual(worker.safe_offset(100), 32)
        with patch.object(worker, "_do_final", side_effect=ValueError("broken")), \
             contextlib.redirect_stdout(io.StringIO()):
            worker.start()
            worker.stop()
        self.assertEqual(worker.safe_offset(100), 100)
        self.assertEqual(json.loads(log.getvalue())["source_text"], "Keep me")

    def test_glossary_reload_and_expiry_without_new_file_write(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("base", "temp", "scene")]
            paths[0].write_text('{"en2zh":{"apple":"苹果"}}')
            paths[1].write_text('{"en2zh":{"apple":{"translation":"苹果公司"}}}')
            paths[2].write_text('{"status":"applied","temp_scene_text":"科技","expires_at":"1970-01-01T00:01:00Z"}')
            glossary, scene, expiry = ts._translation_context(paths, "日常", 58)
            self.assertEqual((glossary["en2zh"]["apple"], scene, expiry), ("苹果公司", "科技", 60))
            paths[0].write_text('{"en2zh":{"apple":"水果"}}')
            glossary, scene, expiry = ts._translation_context(paths, "日常", 60)
            self.assertEqual((glossary["en2zh"]["apple"], scene, expiry), ("水果", "日常", None))


class StreamingDisplayTests(unittest.TestCase):
    def test_translation_prefix_changes_without_new_characters(self):
        log = io.StringIO()
        worker = ts.TranslateWorker(None, ts.TranslationState(), log, io.StringIO(), io.StringIO(),
                                    threading.Lock(), {}, True)
        text = "一起走吧👨‍👩‍👧"
        worker._emit_partial("asr-1", "Let's go", text)
        worker._emit_partial("asr-1", "Let's go", text)
        worker.utt.commit("Let's go", text)
        worker._emit_partial("asr-1", "Let's go", text)
        worker.utt.reset()
        worker._emit_partial("asr-2", "Let's go", text)
        events = list(map(json.loads, log.getvalue().splitlines()))
        self.assertEqual([e["stable_translated_prefix"] for e in events], ["", text, ""])
        self.assertEqual([e["source_key"] for e in events], ["asr-1", "asr-1", "asr-2"])
