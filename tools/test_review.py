"""词库、事件识别和模型下载回归测试。文件全部写入临时目录，服务均离线模拟。"""
import json
import signal
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import event_agent as agent
import glossary_refresher as gr
import model_downloader as md
import model_state as ms
import translate_stream as stream
import translator_hy_mt2 as mt
import whicc
sys.path.insert(0, str(Path(__file__).resolve().parent))
import whicc_file_audio as feeder


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class SegmentTests(FilesTest):
    def test_last_fractional_second_is_preserved_for_slow_consumer(self):
        original = self.root / "original.pcm"
        audio = bytes(feeder.SEG_BYTES + 400)
        original.write_bytes(audio)
        with patch.object(feeder, "SEG_DIR", str(self.root)), patch.object(feeder.time, "sleep"), \
                patch.object(signal, "signal"), patch.object(sys, "argv", ["feed", str(original)]):
            feeder.main()
        with patch.object(whicc, "SEG_DIR", str(self.root)):
            segments, index = whicc.read_segments(0)
        self.assertEqual(index, 2)
        self.assertEqual(b"".join(segments), audio)
        self.assertEqual(original.read_bytes(), audio)

    def test_repeated_finals_and_timestamps_match_export(self):
        output = self.root / "events.jsonl"
        text = self.root / "output.txt"
        proc = SimpleNamespace(prompt_dictionary={"auto": 1})
        argv = ["whicc", "--audio-source", "segdir", "--events-jsonl", str(output), "--output-text", str(text)]
        result = dict(text="Please repeat.", language="en", avg_logprob=-0.3, avg_compression=0.0)
        reads = [([bytes(64000)], 1), ([], 1), ([bytes(32000)], 2), ([], 2), ([], 2)]
        with patch.object(sys, "argv", argv), patch.object(signal, "signal"), \
                patch.object(whicc, "_nemotron_bundle", (None, proc, None, None)), \
                patch.object(whicc, "read_segments", side_effect=reads), \
                patch.object(whicc, "_segdir_transcribe", return_value=result), \
                patch.object(whicc.time, "sleep"), patch.object(whicc, "SEG_DIR", str(self.root)):
            clock = iter(range(200))
            with patch.object(whicc.time, "monotonic", side_effect=lambda: next(clock)):
                whicc.main()
        events = [json.loads(line) for line in output.read_text().splitlines()]
        finals = [e for e in events if e["event_type"] == "final"]
        self.assertEqual([(e["audio_start_sec"], e["audio_end_sec"]) for e in finals], [(0, 1), (1, 1.5)])
        self.assertEqual(text.read_text().splitlines(), ["Please repeat."] * 2)


class GlossaryTests(FilesTest):
    def test_expire_only_learned_terms_and_preserve_alias_owner(self):
        old = {"added": "2000-01-01 00:00:00", "hits": 0}
        data = {
            "zh2en": {"AI模型": "model", "模型": "model", "旧版v2": "legacy"},
            "en2zh": {"model": "AI模型", "legacy": "旧版v2"},
            "_meta": {"AI模型": dict(old, source="manual"), "模型": dict(old, source="hermes")},
        }
        self.assertEqual(gr.cleanup_glossary(data), ["模型"])
        self.assertEqual(data["zh2en"], {"AI模型": "model", "旧版v2": "legacy"})
        self.assertEqual(data["en2zh"]["model"], "AI模型")

    def test_damaged_glossary_cannot_be_replaced_by_empty_data(self):
        path = self.root / "glossary.json"
        with patch.object(gr, "GLOSSARY_PATH", str(path)):
            self.assertEqual(gr.load_glossary()["en2zh"], {})
            for bad in ("[", "[]", '{"zh2en":[]}', '{"_meta":{"term":null}}'):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    gr.load_glossary()
                self.assertEqual(path.read_text(), bad)

    def test_scene_in_both_prompts_without_dropping_first_word(self):
        with patch.object(mt, "_scene_context", "AI"):
            for build in (mt.build_messages, mt.build_delta_messages):
                for lang, label in (("Simplified Chinese", "翻译场景：AI"), ("French", "Translation context: AI")):
                    message = build("Machine learning", target_lang=lang)[0]["content"]
                    self.assertIn(label, message)
                    self.assertEqual(mt._strip_scene_echo(label + "\n译文"), ("译文", True))
            self.assertEqual(mt._strip_scene_echo("AI技术"), ("AI技术", False))
            self.assertEqual(mt._strip_scene_echo("AI\n正文"), ("正文", True))
            mt.set_scene_context("")
            self.assertNotIn("翻译场景", mt.build_messages("Hello")[0]["content"])


class SettingsTests(FilesTest):
    def test_bad_config_does_not_block_source_or_get_overwritten(self):
        cfg = self.root / "lang_config.json"
        events = self.root / "events.jsonl"
        events.write_text(json.dumps(dict(event_type="final", accepted=True, text="原文",
                                          seg_start=0, seg_end=0)) + "\n")
        for raw in ('{"translation_url":42,"translation_model":[],"target_lang":{}}', '{'):
            cfg.write_text(raw)
            argv = ["translate", "--events", str(events), "--out-dir", str(self.root)]
            if raw == "{":
                argv.extend(["--vllm-url", "http://test"])
            with patch.object(sys, "argv", argv), patch.object(stream.time, "sleep", side_effect=KeyboardInterrupt), \
                    patch.object(stream, "HyMT2Translator") as service:
                stream.main()
                service.assert_not_called()
            self.assertEqual(cfg.read_text(), raw)
        output = (self.root / "translation_events.jsonl").read_text()
        self.assertEqual(json.loads(output.splitlines()[0])["source_text"], "原文")


class EventTests(FilesTest):
    def setUp(self):
        super().setUp()
        paths = {name: str(self.root / name) for name in
                 ("STATE_PATH", "GLOSSARY_PATH", "SCENE_PATH", "LANG_CONFIG_PATH", "EVENTS_PATH")}
        self.enterContext(patch.multiple(agent, **paths))

    def test_expiry_and_clear_leave_language_settings_untouched(self):
        cfg = Path(agent.LANG_CONFIG_PATH)
        cfg.write_text('{"scene": "用户场景", "other": 4}')
        original = cfg.read_bytes()
        agent._write_json(agent.STATE_PATH, {"event_name": "比赛", "status": "needs_confirmation"})
        response = '{"temp_scene_text":"赛事","ttl_sec":"60","glossary":{"en2zh":{"ball":"球"}}}'
        with patch.object(agent, "_call_hermes", return_value=response):
            agent.run_confirm()
        state = agent._read_json(agent.STATE_PATH)
        self.assertEqual(state["status"], "applied")
        expiry = state["expires_at_epoch"]
        paths = self.root / "base", agent.GLOSSARY_PATH, agent.SCENE_PATH
        terms, scene, deadline = stream._translation_context(paths, "用户场景", expiry - 1)
        self.assertAlmostEqual(expiry, deadline, places=5)
        self.assertEqual((terms["en2zh"], scene), ({"ball": "球"}, "赛事"))
        self.assertEqual(stream._translation_context(paths, "用户场景", expiry + 1)[1], "用户场景")
        agent.clear_event()
        self.assertEqual(cfg.read_bytes(), original)
        self.assertEqual(agent._read_json(agent.STATE_PATH)["status"], "idle")
        self.assertEqual(stream._translation_context(paths, "用户场景", 0)[1], "用户场景")

    def test_response_validation(self):
        with patch.object(agent, "_call_hermes") as call:
            call.return_value = '{"event_name":"A","confidence":"0.9"}'
            self.assertEqual(agent.identify_event({})["status"], "high_confidence")
            for call.return_value in ("[1]", '{"confidence":"NaN","event_name":"A"}', '{"confidence":[]}',
                                      '{"glossary":{"en2zh":["a"]}}'):
                self.assertEqual(agent.identify_event({})["status"], "no_match")
                self.assertEqual(agent.generate_glossary("A", "sports", []), {})

    def test_status_reset_and_recent_transcript(self):
        items = [dict(event_type="translation_final", source_key=k, source_text=k)
                 for k in ("init-a", "speech", "notice-a", "monitor-a")]
        Path(agent.EVENTS_PATH).write_text("\n".join(map(json.dumps, items)) + "\n[1]\n{")
        self.assertEqual(agent.load_recent_texts(), ["speech"])
        agent._write_json(agent.STATE_PATH, {"user_hint": "提示", "event_name": "旧", "confidence": 1})
        with patch.object(agent, "_hermes_available", return_value=False):
            agent.run_identify()
        state = agent._read_json(agent.STATE_PATH)
        self.assertNotIn("event_name", state)
        self.assertNotIn("confidence", state)
        self.assertEqual(state["user_hint"], "提示")


class ModelTests(FilesTest):
    def setUp(self):
        super().setUp()
        self.request = self.root / "request.json"
        self.enterContext(patch.multiple(md, MODELS_DIR=str(self.root), REQUEST_FILE=str(self.request),
                                         PROGRESS_FILE=str(self.root / "progress")))
        self.log = self.enterContext(patch.object(md, "_log"))

    def test_malformed_state_uses_defaults(self):
        for raw in ('{"current_model":[],"non_chinese_asr":2,"models_dir":true}', '[]', '{'):
            self.request.write_text(raw)
            state = ms.read_model_state(self.request)
            self.assertEqual(ms.resolve_model_id(state), ms.DEFAULT_MODEL)
            self.assertEqual(ms.resolve_models_dir(state, "/fallback"), "/fallback")

    def test_logging_after_write_failure_releases_progress_lock(self):
        lock = threading.Lock()
        self.log.side_effect = lambda msg: self.assertFalse(lock.locked())
        with patch.multiple(md, PROGRESS_FILE=str(self.root), _progress_lock=lock):
            md._emit_event("started", "org/model")
        self.log.assert_called_once()

    def test_requests_are_consumed_once_even_after_restart(self):
        watcher = md.RequestWatcher()
        with patch.object(md.DownloadTask, "start") as start:
            for item in ([], {"model_id": []}, {"model_id": ".."}, {"model_id": "../file"}):
                if isinstance(item, dict):
                    item["action"] = "download"
                self.request.write_text(json.dumps(item))
                watcher.poll()
            start.assert_not_called()
            self.request.write_text('{"action":"download","model_id":"org/model"}')
            watcher.poll()
            md.RequestWatcher().poll()
            start.assert_called_once()

    def test_interrupted_download_resumes_before_completed_event(self):
        task = md.DownloadTask("org/model")
        folder = Path(task.local_path)
        weight = folder / "model.safetensors"
        marker = Path(task.local_path + ".complete")
        cache = folder / ".cache" / "partial"
        api = SimpleNamespace(model_info=lambda *a, **kw: SimpleNamespace(siblings=[SimpleNamespace(size=4096)]))
        events = []

        def record(event, *args, **kwargs):
            events.append((event, marker.exists(), whicc._is_model_complete(task.local_path)))

        def partial(**kwargs):
            cache.parent.mkdir(exist_ok=True)
            cache.write_bytes(bytes(8000))
            weight.write_bytes(bytes(1500))

        fake = SimpleNamespace(HfApi=lambda **kw: api, snapshot_download=partial)
        with patch.dict(sys.modules, huggingface_hub=fake), patch.object(md, "_hf_endpoint", return_value=None), \
                patch.object(md, "_emit_event", side_effect=record):
            marker.touch()
            task.start()
            self.assertIsNotNone(task.thread)
            task.thread.join(5)
            self.assertEqual(events[-1], ("failed", False, False))
            self.assertTrue(cache.exists())
            fake.snapshot_download = lambda **kw: weight.write_bytes(bytes(4096))
            task._run()
            self.assertEqual(events[-1], ("completed", True, True))
            self.assertEqual(marker.read_text(), "4096")
            weight.unlink()
            self.assertFalse(whicc._is_model_complete(task.local_path))


if __name__ == "__main__":
    unittest.main()
