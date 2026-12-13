import XCTest
import SwiftUI
@testable import whicc_macui

final class CaptionTests: XCTestCase {
    private func line(_ text: String) -> Data {
        Data("{\"event_type\":\"partial\",\"text\":\"\(text)\"}\n".utf8)
    }

    func testByteBoundariesAndOversizedLine() {
        var decoder = EventLines()
        var decoded: [TranslationEvent] = []
        for byte in line("字幕🎤") {
            decoded += decoder.decode(Data([byte]))
        }
        XCTAssertEqual(decoded.map(\.text), ["字幕🎤"])
        XCTAssertTrue(decoder.decode(Data(repeating: 0x20, count: 1_000_001)).isEmpty)
        let valid = decoder.decode(line("丢弃") + Data("invalid\n".utf8) + line("恢复"))
        XCTAssertEqual(valid.map(\.text), ["恢复"])
    }

    @MainActor
    func testWatchRotationAndRestart() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("events.jsonl")
        try line("历史").write(to: url)
        var values: [String] = []
        let watcher = EventWatcher(path: url.path) { event in
            if let text = event.text { values.append(text) }
        }
        watcher.start()
        watcher.stop()
        watcher.start()
        let file = try FileHandle(forWritingTo: url)
        defer { try? file.close() }
        try file.seekToEnd()
        try file.write(contentsOf: line("一") + line("二"))
        for _ in 0..<100 where values.count < 2 { try await Task.sleep(for: .milliseconds(10)) }
        try line("三").write(to: url, options: .atomic)
        for _ in 0..<100 where values.count < 3 { try await Task.sleep(for: .milliseconds(10)) }
        watcher.stop()
        XCTAssertEqual(values, ["一", "二", "三"])
    }

    @MainActor
    func testHistoryAndOfflineCaptions() throws {
        let state = OverlayState()
        var lines = EventLines()
        for i in 0..<85 {
            let json = "{\"event_type\":\"translation_final\",\"source_key\":\"\(i)\",\"source_text\":\"原文\",\"translated_full_text\":\"\"}\n"
            state.apply(try XCTUnwrap(lines.decode(Data(json.utf8)).first))
        }
        XCTAssertEqual(state.captions.archive.count, state.captions.maxHistory)
        XCTAssertEqual(state.captions.archive.last?.id, "83")
        XCTAssertTrue(try XCTUnwrap(state.captions.current).showsSource(false))
    }

    @MainActor
    func testAppearanceAndNodes() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("lang_config.json")
        try Data(#"{"bg_opacity":0,"strong_shadow_radius":0,"audio_source":"mic","extra":1}"#.utf8).write(to: url)
        let config = LangConfig(outDir: dir.path)
        let state = OverlayState(langConfig: config)
        XCTAssertEqual(state.bgOpacity, 0)
        XCTAssertEqual(state.strongShadowRadius, 0)
        XCTAssertEqual(state.audioSource, .mic)
        config.setTranslationEnabled(true)
        let saved = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any]
        XCTAssertEqual(saved?["extra"] as? Int, 1)
        XCTAssertEqual(LangConfig.normalizeServiceBase(" localhost:1234/v1/ "), "http://localhost:1234")
        XCTAssertEqual(LangConfig.modelIDs(Data(#"{"data":[{"id":"a"},{"id":"b"}]}"#.utf8)), ["a", "b"])
        XCTAssertNil(LangConfig.modelIDs(Data("invalid".utf8)))
    }
}

extension CaptionTests {
    @MainActor
    func testDiscardIgnoresLateTranslation() throws {
        let state = OverlayState()
        var lines = EventLines()
        func decode(_ json: String) throws -> TranslationEvent {
            try XCTUnwrap(lines.decode(Data((json + "\n").utf8)).first)
        }
        state.applyTranscription(try decode(#"{"event_type":"partial","source_key":"asr-1","text":"The"}"#))
        XCTAssertEqual(state.captions.current?.sourceText, "The")
        state.applyTranscription(try decode(#"{"event_type":"discard","source_key":"asr-1"}"#))
        state.apply(try decode(#"{"event_type":"translation_partial","source_key":"asr-1","translated_full_text":"这个"}"#))
        XCTAssertTrue(state.captions.rows.isEmpty)
    }

    @MainActor
    func testLateTranslationCannotReplaceNewDraft() throws {
        let state = OverlayState()
        var lines = EventLines()
        func apply(_ json: String) throws {
            state.apply(try XCTUnwrap(lines.decode(Data((json + "\n").utf8)).first))
        }
        try apply(#"{"event_type":"partial","source_key":"asr-1","text":"I love this"}"#)
        try apply(#"{"event_type":"partial","source_key":"asr-2","text":"Next sentence"}"#)
        try apply(#"{"event_type":"translation_partial","source_key":"asr-1","translated_full_text":"旧译文","is_streaming_token":true}"#)
        XCTAssertEqual(state.captions.preview?.translatedText, "")
        let first = #"{"event_type":"translation_final","source_key":"asr-1","source_text":"I love this library.","translated_full_text":"我爱图书馆。"}"#
        try apply(first)
        XCTAssertEqual(state.captions.preview?.sourceText, "Next sentence")
        try apply(#"{"event_type":"translation_final","source_key":"asr-2","source_text":"Next sentence.","translated_full_text":""}"#)
        try apply(first)
        try apply(#"{"event_type":"partial","source_key":"asr-2","text":"Next"}"#)
        XCTAssertNil(state.captions.preview?.sourceText)
        XCTAssertEqual(state.captions.current?.id, "asr-2")
        XCTAssertEqual(state.captions.archive.map(\.id), ["asr-1"])
    }

    @MainActor
    func testDownloadProgressAcrossPartialWriteAndRotation() async throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: url) }
        let record = Data("{\"event\":\"started\",\"model_id\":\"语音\"}\n".utf8)
        let split = try XCTUnwrap(record.firstIndex(of: 0xE8)) + 1
        try record.prefix(split).write(to: url)
        let state = ModelDownloadState(stateFile: url)
        state.startPolling()
        defer { state.stopPolling() }
        try await Task.sleep(for: .milliseconds(120))
        let file = try FileHandle(forWritingTo: url)
        defer { try? file.close() }
        try file.seekToEnd()
        try file.write(contentsOf: record.dropFirst(split))
        for _ in 0..<100 where state.downloads.isEmpty { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertTrue(state.downloads["语音"]?.isActive == true)
        state.stopPolling()
        try Data("{\"event\":\"started\",\"model_id\":\"replacement\"}\n".utf8).write(to: url, options: .atomic)
        state.startPolling()
        for _ in 0..<100 where state.downloads["replacement"] == nil { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(Array(state.downloads.keys), ["replacement"])
    }
}

extension CaptionTests {
    @MainActor
    func testBilingualLayoutReplay() async throws {
        let state = OverlayState()
        var decoder = EventLines()
        func receive(_ spec: String) throws {
            let event = try XCTUnwrap(decoder.decode(Data((spec + "\n").utf8)).first)
            if event.isFinal || event.isPartial { state.applyTranscription(event) }
            else { state.apply(event) }
        }
        try receive(#"{"event_type":"translation_final","source_key":"asr-1","source_text":"Take the path along the river.","translated_full_text":"沿着河边的小路走。"}"#)
        try receive(#"{"event_type":"translation_final","source_key":"asr-2","source_text":"The library is just around the corner.","translated_full_text":"拐过街角就是图书馆。"}"#)
        try receive(#"{"event_type":"final","source_key":"asr-3","text":"When you look up, you can see the entire night sky."}"#)
        try receive(#"{"event_type":"translation_partial","source_key":"asr-3","source_text":"When you look up,","translated_full_text":"抬起头，就能看见整片星空","stable_translated_prefix":"抬起头，"}"#)
        try receive(#"{"event_type":"partial","source_key":"asr-4","text":"And if you wait a little longer"}"#)
        let captions = state.captions
        XCTAssertEqual(captions.current?.stableTranslation, "抬起头，")
        XCTAssertEqual(captions.current?.sourceText, "When you look up, you can see the entire night sky.")
        XCTAssertEqual(captions.preview?.id, "asr-4")
        XCTAssertEqual(captions.archive.count, 2)
        XCTAssertEqual(captions.finalized.count, 2)
        if let path = ProcessInfo.processInfo.environment["WHICC_PREVIEW_DIR"] {
            try FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
            let config = LangConfig(outDir: path)
            let readingPanel = HUDBar(state: state, langConfig: config, width: 460,
                                      appearanceOpen: .constant(true), onCycleAudio: {}, onOpenSettings: {})
            let quick = readingPanel.quickAppearance.background(Color(white: 0.12))
            let settings = AppearancePane(state: state, langConfig: config).frame(width: 600, height: 720)
                .background(Color(nsColor: .windowBackgroundColor))
            for (name, view) in [("quick", AnyView(quick)), ("settings", AnyView(settings))] {
                let host = NSHostingView(rootView: view)
                let frame = CGRect(origin: .zero, size: host.fittingSize)
                let panel = NSPanel(contentRect: frame, styleMask: [.borderless], backing: .buffered, defer: false)
                panel.contentView = host
                host.frame = frame
                host.layoutSubtreeIfNeeded()
                try await Task.sleep(for: .milliseconds(120))
                let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: frame))
                host.cacheDisplay(in: frame, to: rep)
                let png = try XCTUnwrap(rep.representation(using: .png, properties: [:]))
                try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("stage-\(name).png"))
            }
            let reader = OverlayState()
            var readerLines = EventLines()
            let samples = [
                "天文台建在山脊上。", "白天从城里望过去，屋顶只是一个小小的白点。",
                "到了晚上，山路上最后一盏灯也会熄灭。",
                "我们到的时候，月亮刚刚落下。", "向导让大家关掉手电，等眼睛适应黑暗。",
                "起初，我只能认出北斗七星。",
                "几分钟后，银河慢慢浮现出来，像一条横穿山谷的河流。", "远处的山只剩下一道轮廓。"
            ]
            for (i, sample) in samples.enumerated() {
                let event = ["source_key": "asr-\(i+1)", "event_type": i == samples.count-1 ? "translation_partial" : "translation_final",
                             "source_text": "PROTECTED_SOURCE", "translated_full_text": sample]
                let bytes = try JSONSerialization.data(withJSONObject: event) + Data([10])
                reader.apply(try XCTUnwrap(readerLines.decode(bytes).first))
            }
            for (width, height, name) in [(490, 440, "hub"), (490, 440, "hub-center"), (490, 440, "article"), (490, 440, "clear"),
                                         (380, 220, "article-mini"), (490, 440, "clear-dual"), (960, 232, "232"), (520, 100, "100"), (520, 68, "68"),
                                         (740, 380, "380"), (500, 100, "compact"), (960, 232, "hud"),
                                         (960, 232, "review"), (360, 68, "mini"), (360, 164, "narrow"),
                                         (360, 132, "review-mini"), (610, 120, "toolbar"),
                                         (640, 198, "custom"), (840, 240, "bright"), (1440, 196, "wide"),
                                         (510, 226, "large"), (380, 300, "long"), (380, 300, "long-center"),
                                         (960, 232, "review-center"), (960, 232, "clear-center"), (760, 132, "single")] {
                let isArticle = ["article", "clear", "article-mini"].contains(name)
                let state = isArticle ? reader : state
                state.returnToLive()
                state.showSource = !isArticle && name != "single"
                state.reading.alignment = name.hasSuffix("-center") || isArticle ? .center : .left
                state.bilingualLayout = ["narrow", "long-center"].contains(name) ? .sourceTop : .translationTop
                state.style = ["custom": .custom, "bright": .blue, "narrow": .yellow,
                               "large": .purple, "wide": .green, "long": .orange][name] ?? .white
                state.customColor = name == "custom" ? Color(white: 0.09) : nil
                let clear = name.hasPrefix("clear")
                state.bgOpacity = clear ? 0 : (name == "narrow" ? 0.65 : 0.85)
                state.transFontSize = name == "large" ? 52 : 32
                state.srcFontSize = name == "large" ? 36 : 18
                state.fontChoice = name == "wide" ? .serif : .rounded
                if name == "wide" {
                    try receive(#"{"event_type":"translation_partial","source_key":"asr-3","translated_full_text":"抬起头，就能看见整片星空。只要再耐心等待几分钟，你就会发现，有一颗流星正从夜空的另一端飞过来。","stable_translated_prefix":"抬起头，就能看见整片星空。"}"#)
                }
                state.isChromeVisible = ["compact", "hud", "review", "mini", "narrow", "toolbar", "hub", "hub-center", "article"].contains(name)
                if name.hasPrefix("review") { state.beginReview() }
                let frame = CGRect(x: 0, y: 0, width: width, height: height)
                let stage = ContentView(state: state, langConfig: config,
                                        glossaryState: GlossaryState(glossaryDir: path),
                                        eventAgent: EventAgentState(outDir: path),
                                        onOpenSettings: {}, onHoverChanged: { _ in })
                let host = NSHostingView(rootView: stage.frame(width: frame.width, height: frame.height)
                    .background(Color(nsColor: state.panelColor))
                    .background {
                        if !clear {
                            LinearGradient(colors: name == "bright" ? [.white, .white] : [.gray, .black],
                                           startPoint: .topLeading, endPoint: .bottomTrailing)
                        }
                    })
                host.safeAreaRegions = []
                let panel = NSPanel(contentRect: frame, styleMask: [.titled, .resizable, .closable, .miniaturizable,
                                     .nonactivatingPanel, .fullSizeContentView], backing: .buffered, defer: false)
                panel.isOpaque = false
                panel.backgroundColor = .clear
                panel.titlebarAppearsTransparent = true
                panel.titleVisibility = .hidden
                panel.contentView = host
                host.frame = frame
                host.layoutSubtreeIfNeeded()
                try await Task.sleep(for: .milliseconds(200))
                let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: frame))
                host.cacheDisplay(in: frame, to: rep)
                if clear {
                    XCTAssertTrue(rep.hasAlpha)
                    var visible = 0
                    var background = 0
                    for y in stride(from: 0, to: rep.pixelsHigh, by: 4) {
                        for x in stride(from: 0, to: rep.pixelsWide, by: 4) {
                            let c = try XCTUnwrap(rep.colorAt(x: x, y: y)?.usingColorSpace(.sRGB))
                            if c.alphaComponent > 0.1 {
                                visible += 1
                                if c.redComponent < 0.50 { background += 1 }
                            }
                        }
                    }
                    XCTAssertGreaterThan(visible, 50)
                    XCTAssertEqual(background, 0, name)
                }
                let png = try XCTUnwrap(rep.representation(using: .png, properties: [:]))
                try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("stage-\(name).png"))
            }
        }
        state.beginReview()
        try receive(#"{"event_type":"translation_final","source_key":"asr-3","source_text":"When you look up, you can see the entire night sky.","translated_full_text":"抬起头，就能看见整片星空。"}"#)
        XCTAssertEqual(captions.current?.id, "asr-3")
        XCTAssertEqual(captions.archive.count, 2)
        try receive(#"{"event_type":"translation_partial","source_key":"asr-4","source_text":"And if you wait","translated_full_text":"再等一会儿"}"#)
        XCTAssertEqual(captions.current?.id, "asr-4")
        XCTAssertEqual(captions.archive.last?.id, "asr-3")
        XCTAssertNil(captions.preview)
        XCTAssertEqual(state.review?.map(\.id), ["asr-1", "asr-2"])
        state.returnToLive()
        XCTAssertNil(state.review)
        XCTAssertEqual(captions.finalized.count, 3)
    }

    @MainActor
    func testLateFinalAndRepeatedSpeechUseIdentity() throws {
        let state = OverlayState()
        var lines = EventLines()
        for id in [3, 1, 2, 1] {
            let json = "{\"event_type\":\"translation_final\",\"source_key\":\"asr-\(id)\",\"source_text\":\"Again\",\"translated_full_text\":\"再来一次\"}\n"
            state.apply(try XCTUnwrap(lines.decode(Data(json.utf8)).first))
        }
        XCTAssertEqual(state.captions.finalized.map(\.id), ["asr-1", "asr-2", "asr-3"])
        XCTAssertEqual(state.captions.current?.id, "asr-3")
        let notice = "{\"event_type\":\"translation_final\",\"source_key\":\"monitor-1\",\"translated_full_text\":\"重连\"}\n"
        state.apply(try XCTUnwrap(lines.decode(Data(notice.utf8)).first))
        XCTAssertEqual(state.notice, "重连")
        XCTAssertEqual(state.captions.finalized.count, 3)
    }

    @MainActor
    func testControlsFollowHoverDuringPlayback() throws {
        let state = OverlayState()
        var decoder = EventLines()
        XCTAssertTrue(state.controlsVisible)
        state.applyTranscription(try XCTUnwrap(decoder.decode(line("Hello")).first))
        XCTAssertFalse(state.controlsVisible)
        state.isWindowActive = false
        state.isChromeVisible = true
        XCTAssertTrue(state.controlsVisible)
        state.isChromeVisible = false
        XCTAssertFalse(state.controlsVisible)
    }

    @MainActor
    func testWindowSizeAndScreenBounds() throws {
        let screen = NSRect(x: -1440, y: 90, width: 1440, height: 900)
        let auto = try parseConfig(from: ["whicc", "events"])
        let window = OverlayWindowController.overlayRect(config: auto, visible: screen, fontSize: 32)
        XCTAssertEqual(window.maxX, screen.maxX - 18, accuracy: 1)
        XCTAssertEqual(window.maxY, screen.maxY - 18, accuracy: 1)
        XCTAssertTrue(screen.contains(window))
        let bar = OverlayWindowController.overlayRect(config: auto, visible: screen, fontSize: 32, placement: .bottom)
        XCTAssertEqual(bar.midX, screen.midX, accuracy: 1)
        XCTAssertEqual(bar.height, Palette.defaultWindowHeight)
        let explicit = try parseConfig(from: ["whicc", "events", "--x", "95", "--y", "98",
                                              "--w", "65", "--h", "20"])
        let moved = OverlayWindowController.overlayRect(config: explicit, visible: screen, fontSize: 52)
        XCTAssertEqual(moved.height, 180)
        XCTAssertTrue(screen.contains(moved))
        let small = NSRect(x: 0, y: 0, width: 800, height: 540)
        let compact = OverlayWindowController.overlayRect(config: auto, visible: small, fontSize: 52, placement: .bottom)
        XCTAssertLessThanOrEqual(compact.height, small.height * 0.30)
    }

    @MainActor
    func testReadableColorsAndCustomReset() {
        let state = OverlayState()
        state.customColor = .black
        state.style = .custom
        let light = CaptionInk(accent: state.resolvedAccent, opacity: 0.85,
                               custom: true, increasedContrast: false)
        XCTAssertTrue(light.darkText)
        XCTAssertEqual(light.primary, .black)
        for style in OverlayStyle.allCases where style != .custom {
            state.style = style
            XCTAssertEqual(state.resolvedAccent, style.accent)
            for highContrast in [true, false] {
                let ink = CaptionInk(accent: state.resolvedAccent, opacity: 0.85,
                                     custom: false, increasedContrast: highContrast)
                let whiteVideo = NSColor(srgbRed: 0.20, green: 0.21, blue: 0.222, alpha: 1)
                for color in [ink.primary, ink.secondary, ink.history] {
                    let text = CaptionInk.luminance(NSColor(color))
                    let contrast = (text + 0.05) / (CaptionInk.luminance(whiteVideo) + 0.05)
                    XCTAssertGreaterThanOrEqual(contrast, highContrast ? 7 : 4.5, style.rawValue)
                }
            }
        }
    }

    @MainActor
    func testReadingPreferencesPersistTogether() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let config = LangConfig(outDir: dir.path)
        let overlay = OverlayState(langConfig: config)
        XCTAssertTrue(overlay.showSource)
        XCTAssertEqual(overlay.reading.placement, .corner)
        XCTAssertEqual(overlay.reading.alignment, .left)
        XCTAssertEqual(ReadingPreferences(json: ["bilingual_alignment": "invalid"]).alignment, .left)
        overlay.reading.alignment = .center
        XCTAssertEqual(overlay.reading.textAlignment, .center)
        XCTAssertEqual(LangConfig(outDir: dir.path).reading.alignment, .center)
        overlay.bilingualLayout = .sourceTop
        overlay.reading.placement = .bottom
        overlay.toggleSourceVisibility()
        overlay.increaseFontSize()
        overlay.toggleBackground()
        XCTAssertEqual(overlay.panelColor.alphaComponent, 0)
        let restored = OverlayState(langConfig: LangConfig(outDir: dir.path))
        XCTAssertEqual(restored.reading, overlay.reading)
        XCTAssertEqual(restored.reading.articleSize, 21)
        XCTAssertEqual(restored.reading.textAlignment, .leading)
        XCTAssertEqual(restored.bgOpacity, 0)
        restored.toggleBackground()
        XCTAssertEqual(restored.bgOpacity, 0.85)
        restored.toggleSourceVisibility()
        XCTAssertEqual(restored.transFontSize, 32)
        XCTAssertEqual(restored.bilingualLayout, .sourceTop)
        XCTAssertEqual(restored.reading.textAlignment, .center)
    }

    @MainActor
    func testLiveAlignmentChangesWithoutAnotherEvent() async throws {
        let state = OverlayState()
        state.bgOpacity = 0
        var decoder = EventLines()
        for json in [
            #"{"event_type":"translation_final","source_key":"asr-1","source_text":"HH","translated_full_text":"HHHH"}"#,
            #"{"event_type":"translation_partial","source_key":"asr-2","source_text":"HHHHHH","translated_full_text":"HHH"}"#,
            #"{"event_type":"partial","source_key":"asr-3","text":"HHHH"}"#
        ] {
            state.apply(try XCTUnwrap(decoder.decode(Data((json + "\n").utf8)).first))
        }
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let view = ContentView(state: state, langConfig: LangConfig(outDir: dir.path),
                               glossaryState: GlossaryState(glossaryDir: dir.path),
                               eventAgent: EventAgentState(outDir: dir.path),
                               onOpenSettings: {}, onHoverChanged: { _ in })
        let rect = CGRect(x: 0, y: 0, width: 640, height: 300)
        let host = NSHostingView(rootView: view.frame(width: rect.width, height: rect.height))
        let panel = NSPanel(contentRect: rect, styleMask: .borderless, backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.contentView = host
        host.frame = rect

        // 同一浮窗里来回切换。用各行的不透明像素验证历史、双语正文及下一句预览。
        for alignment in [ReadingPreferences.Alignment.left, .center, .left] {
            state.reading.alignment = alignment
            try await Task.sleep(for: .milliseconds(120))
            host.layoutSubtreeIfNeeded()
            let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: rect))
            host.cacheDisplay(in: rect, to: rep)
            var lines = 0
            var inLine = false
            for y in stride(from: 0, to: rep.pixelsHigh, by: 3) {
                let pixels = stride(from: 0, to: rep.pixelsWide, by: 2).filter {
                    (rep.colorAt(x: $0, y: y)?.alphaComponent ?? 0) > 0.3
                }
                guard let first = pixels.first, let last = pixels.last else {
                    inLine = false
                    continue
                }
                if !inLine { lines += 1 }
                inLine = true
                let midpoint = Double(first + last) / (2 * Double(rep.pixelsWide))
                if alignment == .center { XCTAssertEqual(midpoint, 0.5, accuracy: 0.035) }
                else { XCTAssertLessThan(midpoint, 0.20) }
            }
            XCTAssertEqual(lines, 5)
        }
    }

    func testArticleSkipsSourcesAndReplacesDraft() {
        func row(_ n: Int, _ text: String, final: Bool = true) -> OverlayCaption {
            OverlayCaption(id: String(n), sourceText: "Do not display", translatedText: text, mode: "test",
                           translateMs: 0, isFinal: final)
        }
        let head = [row(1, "一句。"), row(2, ""), row(3, "第二句。")]
        let first = TranslationParagraph.make(head + [row(4, "未完", final: false)])
        XCTAssertEqual(first.first?.text, "一句。第二句。")
        XCTAssertEqual(first.first?.pending, "未完")
        let final = TranslationParagraph.make(head + [row(4, "说完了。"), row(5, "Next."), row(6, "Here.")])
        XCTAssertEqual(first.first?.id, final.first?.id)
        XCTAssertEqual(final.map(\.text), ["一句。第二句。说完了。", "Next. Here."])
    }

    @MainActor
    func testTrimmingHistoryPreservesArticleBreaks() throws {
        let state = OverlayState()
        var lines = EventLines()
        for i in 1...82 {
            let json = #"{"event_type":"translation_final","source_key":"asr-\#(i)","translated_full_text":"句\#(i)。"}"#
            state.apply(try XCTUnwrap(lines.decode(Data((json + "\n").utf8)).first))
        }
        state.toggleSourceVisibility()
        state.beginReview()
        let paragraphs = TranslationParagraph.make(try XCTUnwrap(state.review), initialCount: state.reviewOffset)
        XCTAssertEqual(paragraphs[0].text, "句2。句3。")
        XCTAssertEqual(paragraphs[1].text, "句4。句5。句6。")
    }

    func testCaptionLayoutPriorities() {
        for width: CGFloat in [360, 470, 500, 600, 760, 960, 1440, 2560] {
            for height in stride(from: CGFloat(68), through: 500, by: 3) {
                for (primary, secondary) in [(12, 9), (18, 36), (32, 18), (52, 12), (52, 36)] {
                    for bilingual in [true, false] {
                        let layout = CaptionLayout(size: CGSize(width: width, height: height),
                                                   translation: CGFloat(primary), source: CGFloat(secondary),
                                                   showSource: bilingual)
                        let header = layout.headerInset(width: width, controls: true)
                        let lines = ceil(layout.translationSize * 1.30) * CGFloat(layout.translationLines)
                        let source = ceil(layout.sourceSize * 1.30) * CGFloat(layout.sourceLines)
                        let used = lines + source + (layout.sourceLines == 0 ? 0 : 4) + layout.previewHeight
                        XCTAssertLessThanOrEqual(used + header + 2 * Palette.subtitleVPadding, height)
                        XCTAssertLessThanOrEqual(layout.columnWidth, width)
                        XCTAssertGreaterThanOrEqual(layout.translationLines, 1)
                        XCTAssertGreaterThanOrEqual(layout.translationSize, 12)
                        XCTAssertGreaterThanOrEqual(layout.sourceSize, 9)
                        if !bilingual { XCTAssertEqual(layout.sourceLines, 0) }
                        if layout.sourceLines == 0 { XCTAssertEqual(layout.previewHeight, 0) }
                    }
                }
            }
        }
        let normal = CaptionLayout(size: CGSize(width: 960, height: Palette.defaultWindowHeight),
                                   translation: 32, source: 18, showSource: true)
        XCTAssertEqual(normal.translationLines, 2)
        XCTAssertEqual(normal.sourceLines, 1)
        XCTAssertGreaterThan(normal.previewHeight, 0)
    }
}

final class GlossaryTests: XCTestCase {
    @MainActor
    func testRenameConflictsAndDamagedDataPreserveOriginal() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let state = GlossaryState(glossaryDir: dir.path, eventDir: dir.path)
        let file = URL(fileURLWithPath: state.glossaryPath)
        XCTAssertTrue(state.addEntry(zh: "  苹果 ", en: "apple"))
        XCTAssertTrue(state.addEntry(zh: "梨", en: "pear"))
        let original = try Data(contentsOf: file)
        XCTAssertFalse(state.updateEntry(oldZh: "苹果", newZh: "梨", newEn: "new"))
        XCTAssertFalse(state.updateEntry(oldZh: "苹果", newZh: "水果", newEn: "pear"))
        XCTAssertFalse(state.addEntry(zh: "水果", en: "pear"))
        XCTAssertEqual(try Data(contentsOf: file), original)
        XCTAssertTrue(state.updateEntry(oldZh: "苹果", newZh: "红苹果", newEn: "red apple"))
        let data = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any]
        XCTAssertEqual(data?["en2zh"] as? [String: String], ["red apple": "红苹果", "pear": "梨"])
        XCTAssertTrue(state.deleteEntry(zh: "梨"))
        for bad in ["{", #"{"zh2en":[]}"#, #"{"_meta":{"a":"invalid"}}"#] {
            try Data(bad.utf8).write(to: file)
            XCTAssertFalse(state.addEntry(zh: "新", en: "new"))
            XCTAssertFalse(state.clearGlossary())
            XCTAssertEqual(try Data(contentsOf: file), Data(bad.utf8))
        }
    }

    @MainActor
    func testEventTermsAndStatusExpireTogether() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let state = GlossaryState(glossaryDir: dir.path, eventDir: dir.path)
        let file = URL(fileURLWithPath: state.eventGlossaryPath)
        let terms = #"{"zh2en":{"苹果":"apple"},"en2zh":{"apple":"苹果","pear":"梨"}}"#
        try Data(terms.utf8).write(to: file)
        state.startPolling()
        defer { state.stopPolling() }
        XCTAssertEqual(state.entries.count, 2)
        XCTAssertEqual(state.entries.first { $0.en == "pear" }?.zh, "梨")
        let expired = #"{"status":"applied","expires_at_epoch":1,"zh2en":{"苹果":"apple"}}"#
        try Data(expired.utf8).write(to: file)
        try Data(expired.utf8).write(to: dir.appendingPathComponent("event_state.json"))
        let event = EventAgentState(outDir: dir.path)
        event.startPolling()
        defer { event.stopPolling() }
        XCTAssertEqual(event.status, "idle")
        XCTAssertTrue(state.addEntry(zh: "橙子", en: "orange"))
        XCTAssertEqual(state.entries.map(\.zh), ["橙子"])
    }
}

final class DownloadTests: XCTestCase {
    @MainActor
    func testInterruptedModelAndDownloadRequests() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let model = dir.appendingPathComponent("org--model")
        try FileManager.default.createDirectory(at: model, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        func complete() -> Bool? {
            ModelState(modelsDir: dir, stateFile: dir.appendingPathComponent("state.json")).models.first?.isComplete
        }
        try Data().write(to: dir.appendingPathComponent("org--model.complete"))
        XCTAssertEqual(complete(), false)
        try Data([1]).write(to: model.appendingPathComponent("model.safetensors"))
        XCTAssertEqual(complete(), true)
        try Data().write(to: dir.appendingPathComponent("org--model.downloading"))
        XCTAssertEqual(complete(), false)
        let downloads = ModelDownloadState(stateFile: dir.appendingPathComponent("events.jsonl"))
        let request = dir.appendingPathComponent("model_download_request.json")
        downloads.requestDownload(modelId: "org/model")
        let payload = try JSONDecoder().decode([String: String].self, from: Data(contentsOf: request))
        XCTAssertEqual(payload["model_id"], "org/model")
        XCTAssertEqual(payload["action"], "download")
        downloads.requestCancel(modelId: "org/model")
        let cancel = try JSONDecoder().decode([String: String].self, from: Data(contentsOf: request))
        XCTAssertEqual(cancel["action"], "cancel")
    }
}
