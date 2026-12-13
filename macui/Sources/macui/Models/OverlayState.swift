import Foundation
import SwiftUI

// MARK: - Caption

/// 同一句的显示状态从识别到定稿都保留原来的 id。
struct OverlayCaption: Identifiable, Equatable {
    let id: String          // source_key from event
    var sourceText: String
    var translatedText: String
    var mode: String        // append_only / small_rewrite_tail / reset_full / partial_cache_hit
    var translateMs: Double
    var sequence: UInt64? = nil
    var isFinal = true
    var sourceConfirmed = false
    var stableTranslation = ""

    func showsSource(_ preference: Bool) -> Bool {
        !sourceText.isEmpty && (preference || translatedText.isEmpty)
    }
}

/// 浮窗与设置页共用同一组阅读偏好。切换阅读方式不清空会话。
struct ReadingPreferences: Equatable {
    enum Placement: String { case corner, bottom }
    enum Mode: String { case bilingual, article }
    enum Alignment: String { case left, center }

    var placement: Placement = .corner
    var mode: Mode = .bilingual
    var order: BilingualLayout = .translationTop
    var alignment: Alignment = .left
    var articleSize: CGFloat = 20

    var textAlignment: TextAlignment {
        mode == .bilingual && alignment == .center ? .center : .leading
    }

    init() {}

    init(json: [String: Any]) {
        placement = Placement(rawValue: json["overlay_placement"] as? String ?? "") ?? .corner
        mode = Mode(rawValue: json["reading_mode"] as? String ?? "") ?? .bilingual
        order = BilingualLayout(rawValue: json["bilingual_layout"] as? String ?? "") ?? .translationTop
        alignment = Alignment(rawValue: json["bilingual_alignment"] as? String ?? "") ?? .left
        if let size = json["article_font_size"] as? Double { articleSize = max(14, min(36, size)) }
    }

    func write(to json: inout [String: Any]) {
        json["overlay_placement"] = placement.rawValue
        json["reading_mode"] = mode.rawValue
        json["bilingual_layout"] = order.rawValue
        json["bilingual_alignment"] = alignment.rawValue
        json["article_font_size"] = Double(articleSize)
    }
}

// MARK: - Bilingual layout

/// Which language sits on top.
enum BilingualLayout: String, CaseIterable, Identifiable {
    case translationTop   // 译文上 / 原文下
    case sourceTop        // 原文上 / 译文下
    var id: String { rawValue }

    var icon: String {
        switch self {
        case .translationTop: return "arrow.down.to.line"
        case .sourceTop:      return "arrow.up.to.line"
        }
    }

    /// `help` 走 LocalizedStringKey 让 .help() 查表 (en locale 显示 "Translation on top")。
    var help: LocalizedStringKey {
        switch self {
        case .translationTop: return "译文在上"
        case .sourceTop:      return "原文在上"
        }
    }
}

// MARK: - Audio source

/// HUD ASR chip 显示的音频采集源。
///  - `.system`: 系统声音（audiotee + ScreenCaptureKit）
///  - `.mic`: 内置麦克风（sounddevice + PortAudio）
/// 持久化在 lang_config.json 的 audio_source 键；macui chip 点击切这个
/// 字段 + 发 SIGHUP 给 whicc.py 触发热切换。
enum AudioSource: String, CaseIterable, Identifiable, Sendable {
    case system
    case mic

    var id: String { rawValue }

    /// SF Symbol 名给 StatusChips asrChip 的 icon。
    /// 跟 feat/mic-source-toggle 分支的 AudioSourceController 同款命名。
    var icon: String {
        switch self {
        case .system: return "speaker.wave.2.fill"
        case .mic:    return "mic.fill"
        }
    }

    /// HUD chip 上显示的简短名 — LocalizedStringKey 让 Text() 查表。
    var displayName: LocalizedStringKey {
        switch self {
        case .system: return "系统"
        case .mic:    return "麦克"
        }
    }
}

// MARK: - Tunable bounds

private enum FontLimit {
    static let transMin: CGFloat = 12
    static let transMax: CGFloat = 52
    static let transStep: CGFloat = 2

    static let srcMin: CGFloat = 9
    static let srcMax: CGFloat = 36
    static let srcStep: CGFloat = 1.5
}

// MARK: - Startup summary
//
// BackendLauncher 在 .app 启动时写一组 "init-…" translation_final
// events 作为 banner 启动 ping
// ("ASR: …", "Translation: …", "Loading complete | 3.2s",
// "whicc is listening")。这些是 caption-shape 的 events,但不是真
// 字幕 — 是状态 ping。我们按 `source_key` 前缀抓,不让它们进 `history`,
// 拼成 macOS 风格 Liquid Glass banner。

struct StartupSummary: Equatable {
    /// macOS 启动阶段进度:UI 用它显示"正在初始化 whicc…" / "正在启动
    /// 后端…" / "正在扫描模型…" / "正在聆听" 等。
    /// 后端 (whicc.py 等) 完成初始化前,Swift 端主动设置这些阶段,
    /// 让用户在 Dock 图标 + banner 都出现之前看到进度。
    var stage: StartupStage = .initializing
    var asr: String?
    var translation: String?
    var hermes: String?
    var loadSeconds: String?
    /// Set to `true` when we see the final "whicc is listening" ping.
    /// The banner stays in the "ready" state until either this flips
    /// or a real subtitle arrives.
    var listening: Bool = false

    var isEmpty: Bool {
        asr == nil && translation == nil && hermes == nil && loadSeconds == nil
    }
}

/// Swift 端启动进度阶段。
/// main.swift 在 applicationDidFinishLaunching 中按顺序推进:
///   .initializing     - 解析 CLI / 建模型
///   .launchingBackends - 启动 4 个 Python 子进程
///   .scanningModels   - ModelState 递归扫描模型目录
///   .listening        - 就绪 (由后端 ping 或 backend spawn 全完成后设置)
enum StartupStage: String, Equatable {
    case initializing
    case launchingBackends
    case scanningModels
    case listening

    /// 显示文案。listening 后会被 banner 的"准备就绪"覆盖。
    /// LocalizedStringKey 让 Text(headline) 在 en locale 显示 "Initializing whicc…"。
    var displayText: LocalizedStringKey {
        switch self {
        case .initializing:      return "正在初始化 whicc…"
        case .launchingBackends: return "正在启动后端…"
        case .scanningModels:    return "正在扫描模型…"
        case .listening:         return "正在聆听"
        }
    }
}

private enum BannerText {
    static let asrPrefix        = "ASR: "
    static let translationPrefix = "Translation: "  // English-side
    static let translationZhPrefix = "翻译: "
    static let hermesAccessible = "Glossary: Hermes accessible"
    static let hermesUnreachable = "Glossary: Hermes unreachable"
    static let hermesZhAccessible = "术语: Hermes 可访问"
    static let hermesZhUnreachable = "术语: Hermes 不可达"
    static let loadPrefix = "Startup complete | "
    static let loadZhPrefix = "加载完成 | "
    static let listening = "whicc is listening"
    static let listeningZh = "whicc 正在聆听"

    /// Initial banner ping from the loader, before the ASR even
    /// finishes warming up. We just absorb it; the banner is already
    /// showing "loading".
    static let warming = "Model warming up"
    static let warmingZh = "模型预热中"
}

// MARK: - Overlay state

@MainActor
final class OverlayState: ObservableObject {

    // MARK: Published state

    let captions = CaptionTimeline()
    @Published private(set) var review: [OverlayCaption]?
    private(set) var reviewOffset = 0
    @Published private(set) var notice: String?

    var reviewable: [OverlayCaption] {
        captions.finalized.filter { showSource || !$0.translatedText.isEmpty }
    }

    func beginReview() {
        let snapshot = reviewable
        if !snapshot.isEmpty {
            reviewOffset = captions.articleOffset
            review = snapshot
        }
    }

    func returnToLive() {
        review = nil
    }

    /// Startup banner — assembled from the `init-…` events emitted by
    /// `BackendLauncher` (打包模式启动时写)。`nil` once the first real
    /// subtitle arrives (or after 6 seconds of silence past the last
    /// init ping).
    @Published var startupSummary: StartupSummary?
    @Published var startupBannerVisible: Bool = false

    // Counters
    @Published var totalErrors: Int = 0

    // ASR status banner (transient)
    @Published var statusText: String?
    @Published var statusColor: Color = .white.opacity(0.40)
    private var statusExpireTime: Date = .distantPast

    // ASR backend name (parsed from `status` events)
    @Published var asrBackend: String = "nemotron"

    private weak var config: LangConfig?
    @Published var reading = ReadingPreferences() {
        didSet { if reading != oldValue { config?.setReading(reading) } }
    }
    @Published var transFontSize: CGFloat = 32 {
        didSet { config?.setTransFontSize(transFontSize) }
    }
    @Published var srcFontSize: CGFloat = 18 {
        didSet { config?.setSrcFontSize(srcFontSize) }
    }

    var showSource: Bool {
        get { reading.mode == .bilingual }
        set { reading.mode = newValue ? .bilingual : .article }
    }
    var bilingualLayout: BilingualLayout {
        get { reading.order }
        set { reading.order = newValue }
    }
    @Published var showHistory = true

    // Subtitle typeface (user-pickable from the HUD)
    @Published var fontChoice: SubtitleFont = .rounded

    /// 用户收藏的字体——HUD A 按钮在 [.rounded, .serif] + 收藏集合
    /// 之间循环。AppearancePane 里的五角星按钮 toggle 这个列表。
    /// 同步存到 LangConfig.favoriteFonts (持久化),这里只是运行时
    /// 镜像,cycleFont 读这个字段。
    @Published var favoriteFonts: [SubtitleFont] = []


    // Subtitle accent color. Used to live in `ContentView` as @State
    // and was never persisted — moving it here so the Settings pane
    // can read/write it through the same path as `fontChoice`.
    @Published var style: OverlayStyle = .white {
        didSet { config?.setSubtitleColor(style.rawValue) }
    }
    /// 自定义色（`style == .custom` 时使用）。默认 nil = 没自定义过。
    /// 渲染字幕时，`OverlayState.resolvedAccent` 优先用 customColor，
    /// 否则 fallback 到 style.accent。
    @Published var customColor: Color? = nil

    // Background opacity
    @Published var bgOpacity: CGFloat = 0.85 {
        didSet {
            if oldValue > 0 && bgOpacity == 0 { previousOpacity = oldValue }
            config?.setBgOpacity(bgOpacity)
        }
    }
    private var previousOpacity: CGFloat = 0.85

    func toggleBackground() {
        bgOpacity = bgOpacity == 0 ? previousOpacity : 0
    }

    var lightPanel: Bool {
        style == .custom && CaptionInk.luminance(NSColor(resolvedAccent)) < 0.17
    }
    var panelColor: NSColor {
        let surface = lightPanel ? NSColor.white : NSColor(srgbRed: 0.055, green: 0.065, blue: 0.085, alpha: 1)
        return surface.withAlphaComponent(bgOpacity)
    }

    /// 音频采集源——HUD ASR chip 的 icon (speaker / mic) 跟它绑定。
    /// 点击 chip 切换 → state.audioSource 立即改 → 写 lang_config.json
    /// → 给 whicc.py 发 SIGHUP 触发热切换。读 langConfig.audioSource
    /// 解析；非法值 fall back 到 .system。
    @Published var audioSource: AudioSource = .system

    // 文字描边 / 阴影强度（用户可调）。SubtitleCaption 内部
    // 用 .shadow() 渲染，跟 Palette.textShadowRadius 一起用。
    // strong = 大模糊半径的主描边（保证低对比度背景可读）
    // soft = 小模糊半径的次描边（增强边缘锐度）
    @Published var strongShadowOpacity: Double = 0.70
    @Published var softShadowOpacity: Double = 0.40
    @Published var strongShadowRadius: CGFloat = 16
    @Published var softShadowRadius: CGFloat = 4

    /// 用户在 AppearancePane 里调节外观时 → true（持续 5s）。
    /// 让没字幕时显示双语样例作为"调节中的视觉参考"。关掉 Pane / 不
    /// 操作 5s 后自动重置为 false，字幕区恢复空白。
    /// 这样保证字幕区平时是干净的，不会被一个常驻的占位卡打扰。
    @Published var showIdlePreview: Bool = false
    private var idlePreviewExpire: Date = .distantPast

    func pingIdlePreview() {
        showIdlePreview = true
        idlePreviewExpire = Date().addingTimeInterval(5.0)
    }

    /// 在 timer tick 里跑——检查 5s 过期。
    func tickIdlePreview() {
        if showIdlePreview, Date() >= idlePreviewExpire {
            showIdlePreview = false
        }
    }

    // 空闲时保留入口。第一句到达后自动让出空间，移入窗口就能操作。
    @Published var isChromeVisible: Bool = false
    @Published var isWindowActive: Bool = true
    var controlsVisible: Bool {
        review == nil && !startupBannerVisible
            && (isChromeVisible || (isWindowActive && captions.current == nil))
    }

    // MARK: - Init

    init(langConfig: LangConfig? = nil) {
        guard let langConfig else { return }
        defer { self.config = langConfig }
        reading = langConfig.reading
        if let restored = SubtitleFont(rawValue: langConfig.subtitleFont) {
            fontChoice = restored
        }
        // 收藏字体：解析 rawValue 列表 → SubtitleFont。失败的 rawValue
        // 跳过（旧配置文件里手工塞的脏数据不会让 UI 崩溃）。
        // 空数组 = HUD 仅循环两个默认(.rounded + .serif)。
        favoriteFonts = langConfig.favoriteFonts.compactMap { SubtitleFont(rawValue: $0) }
        if let restored = OverlayStyle(rawValue: langConfig.subtitleColor) {
            style = restored
        } else {
            // 旧 rawValue (theater / ice / gold / neon / coral / violet /
            // cyan / clay) 兼容 — 颜色系统升级后旧配置不识别。
            style = OverlayStyle.fromRaw(langConfig.subtitleColor)
        }
        // 解析 custom_color_hex（#RRGGBB 或 #RRGGBBAA）。空字符串或解析失败
        // → nil（让渲染端 fallback 到 style.accent）。失败的 hex 不抛错，
        // 老配置文件里如果有手工塞的脏数据也不会让 UI 崩溃。
        if !langConfig.customColorHex.isEmpty,
           let parsed = Self.colorFromHex(langConfig.customColorHex) {
            customColor = parsed
        }
        if langConfig.transFontSize > 0 {
            transFontSize = min(FontLimit.transMax, max(FontLimit.transMin, langConfig.transFontSize))
        }
        if langConfig.srcFontSize > 0 {
            srcFontSize = min(FontLimit.srcMax, max(FontLimit.srcMin, langConfig.srcFontSize))
        }
        if langConfig.bgOpacity >= 0 {
            bgOpacity = min(1, langConfig.bgOpacity)
        }
        // audio_source: 非法/空 rawValue 解析失败 → 保持默认 .system。
        // macui Settings 里改这个键 → SIGHUP whicc.py 热切换。
        if let parsed = AudioSource(rawValue: langConfig.audioSource) {
            audioSource = parsed
        }
        // 阴影参数——存 0~1 / 0~N。strongShadow 默认 0.7 跟 Palette 之前
        // hard-coded 一致，softShadow 默认 0.4 同。radius 默认 16/4
        // 跟 Palette.textShadowRadius/textShadowSoftRadius 一致。
        // 0 表示关闭效果，负值才无效。
        if langConfig.strongShadowOpacity >= 0 {
            strongShadowOpacity = langConfig.strongShadowOpacity
        }
        if langConfig.softShadowOpacity >= 0 {
            softShadowOpacity = langConfig.softShadowOpacity
        }
        if langConfig.strongShadowRadius >= 0 {
            strongShadowRadius = langConfig.strongShadowRadius
        }
        if langConfig.softShadowRadius >= 0 {
            softShadowRadius = langConfig.softShadowRadius
        }
    }

    // MARK: - Event dispatch

    func apply(_ event: TranslationEvent) {
        if let key = event.sourceKey {
            if key.hasPrefix("init-") {
                guard captions.rows.isEmpty else { return }
                applyStartupPing(translated: event.translatedFullText, source: event.sourceText)
                return
            }
            if key.hasPrefix("monitor-") || key.hasPrefix("notice-") {
                notice = event.translatedFullText ?? event.sourceText
                noticeExpires = Date().addingTimeInterval(5)
                return
            }
        }
        if event.isTranslationError {
            totalErrors += 1
        } else if event.isStatus || event.eventType == "discard" {
            applyTranscription(event)
        } else if event.isPartial || event.isFinal || event.isTranslationPartial || event.isTranslationFinal {
            captions.receive(event, sourceOnly: event.isFinal)
            if startupBannerVisible { dismissStartupBanner(animated: true) }
        }
    }

    func applyTranscription(_ event: TranslationEvent) {
        if event.eventType == "discard" {
            captions.discard(event.sourceKey)
        } else if event.isStatus {
            if let raw = event.audioSource, let actual = AudioSource(rawValue: raw) {
                audioSource = actual
            }
            handleStatus(event.status ?? "", colorKey: event.statusColor)
        } else if event.isPartial || event.isFinal {
            captions.receive(event)
            if startupBannerVisible { dismissStartupBanner(animated: true) }
        }
    }

    // MARK: - Startup banner

    private func applyStartupPing(translated: String?, source: String?) {
        // The translated text is the authoritative form (the shell always
        // sends both, but the translated one is what the user would
        // actually see). The source side is only used as a fallback.
        let text = (translated?.isEmpty == false ? translated : source) ?? ""
        guard !text.isEmpty else { return }

        if var summary = startupSummary {
            applyStartupText(text, into: &summary)
            startupSummary = summary
        } else {
            var summary = StartupSummary()
            applyStartupText(text, into: &summary)
            startupSummary = summary
            // First non-empty ping — show the banner.
            withAnimation(.easeOut(duration: 0.32)) {
                startupBannerVisible = true
            }
        }

        // If we see "listening", the banner becomes a quieter "ready"
        // state. We keep it visible briefly so the user can read it,
        // then auto-dismiss. 1.8s 够读一行 banner 内容(ASR · 翻译 · Hermes ·
        // load time)但不会挡住字幕太长时间——启动阶段过去后立刻让位。
        if let s = startupSummary, s.listening {
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(1800))
                self?.dismissStartupBanner(animated: true)
            }
        }
    }

    private func applyStartupText(_ text: String, into summary: inout StartupSummary) {
        if text.hasPrefix(BannerText.asrPrefix) {
            summary.asr = String(text.dropFirst(BannerText.asrPrefix.count))
        } else if text.hasPrefix(BannerText.translationZhPrefix) {
            summary.translation = String(text.dropFirst(BannerText.translationZhPrefix.count))
        } else if text.hasPrefix(BannerText.translationPrefix) {
            summary.translation = String(text.dropFirst(BannerText.translationPrefix.count))
        } else if text == BannerText.hermesAccessible || text == BannerText.hermesZhAccessible {
            summary.hermes = "✓"
        } else if text == BannerText.hermesUnreachable || text == BannerText.hermesZhUnreachable {
            summary.hermes = "✗"
        } else if text.hasPrefix(BannerText.loadPrefix) {
            summary.loadSeconds = String(text.dropFirst(BannerText.loadPrefix.count))
        } else if text.hasPrefix(BannerText.loadZhPrefix) {
            summary.loadSeconds = String(text.dropFirst(BannerText.loadZhPrefix.count))
        } else if text == BannerText.listening || text == BannerText.listeningZh {
            summary.listening = true
        }
        // "Model warming up" / "模型预热中" — implicitly absorbed: we
        // don't have anything to record yet, the banner just stays
        // blank until ASR/translation pings land.
    }

    func dismissStartupBanner(animated: Bool) {
        guard startupBannerVisible else { return }
        if animated {
            withAnimation(.easeIn(duration: 0.22)) {
                startupBannerVisible = false
            }
        } else {
            startupBannerVisible = false
        }
    }

    // MARK: - Visibility controls

    func toggleSourceVisibility() {
        showSource.toggle()
    }

    func cycleBilingualLayout() {
        bilingualLayout = (bilingualLayout == .translationTop) ? .sourceTop : .translationTop
    }

    /// HUD 字体循环按钮：在 [.rounded, .serif] + 用户收藏 (`favoriteFonts`)
    /// 的合集里循环。
    ///
    /// 设计: HUD 循环是"用户快速切到自己关心的字体"的快捷列表,
    /// 跟"当前在用哪个字体" (`fontChoice`) 解耦。
    ///
    /// - 默认两个 (.rounded / .serif) 永远在合集里,保证 HUD 至少有
    ///   2 项可切。
    /// - favoriteFonts 里的字体是用户显式收藏的(点击五角星 toggle),
    ///   HUD 循环里也包含。
    /// - **不**自动包含 fontChoice — 之前这么写导致用户从列表选了
    ///   一个字体就被加进循环,跟"点击五角星才收藏"的预期不符
    ///   (见 commit 2a108e0 的同款解耦修复)。
    /// - 用户选了一个非收藏字体后,按 HUD A 按钮会跳到收藏字体 /
    ///   默认字体,这是预期行为 — 用户的"快速切"快捷列表由收藏按钮
    ///   显式控制。
    /// - 去重:rounded/serif/favoriteFonts 可能重复添加,保留首次
    ///   出现的顺序。
    func cycleFont() {
        var hudCycle: [SubtitleFont] = [.rounded, .serif]
        for fav in favoriteFonts {
            if !hudCycle.contains(fav) {
                hudCycle.append(fav)
            }
        }
        guard !hudCycle.isEmpty else {
            // 防御:合集总为空(不该发生,默认 2 项永远在)
            fontChoice = .rounded
            return
        }
        if let i = hudCycle.firstIndex(of: fontChoice) {
            fontChoice = hudCycle[(i + 1) % hudCycle.count]
        } else {
            // 当前字体不在循环里(用户选了非收藏的系统字体):
            // 跳到第一个收藏/默认字体。这是预期行为 — HUD 不会丢
            // fontChoice(只是当前循环不在它上面)。
            fontChoice = hudCycle[0]
        }
    }

    // MARK: - Font & opacity

    func increaseFontSize() {
        if showSource { transFontSize = min(transFontSize + FontLimit.transStep, FontLimit.transMax) }
        else { reading.articleSize = min(36, reading.articleSize + 1) }
    }

    func decreaseFontSize() {
        if showSource { transFontSize = max(transFontSize - FontLimit.transStep, FontLimit.transMin) }
        else { reading.articleSize = max(14, reading.articleSize - 1) }
    }

    // MARK: - Status mapping

    private var noticeExpires = Date.distantPast

    func tickStatus() {
        if notice != nil && Date() > noticeExpires { notice = nil }
        if statusText != nil && Date() > statusExpireTime {
            statusText = nil
        }
    }

    /// status 字段 (来自 Python 后端) → LocalizedStringKey 显示文案。
    /// 输入是 status code (status enum from JSONL),输出是给 setStatus() 的字面量。
    /// setStatus() 内部用 verbatim String,但 LocalizedStringKey 自动转 StringLiteral
    /// 在 .strings 表查不到时 fallback 到字面量 (中文),所以这条路径默认工作。
    private func mapStatusText(_ status: String) -> String {
        switch status {
        case "loading_model": return String(localized: "正在加载模型…")
        case "ready":         return String(localized: "模型就绪，等待音频…")
        case "listening":     return String(localized: "正在聆听…")
        case "crash_recover": return String(localized: "音频恢复中…")
        default:              return status
        }
    }

    private func colorFromString(_ s: String?) -> Color {
        switch s {
        case "red":    return .red
        case "orange": return .orange
        case "green":  return .green
        default:       return .white.opacity(0.40)
        }
    }

    private func setStatus(_ text: String, color: Color, duration: TimeInterval = 3.0) {
        statusText = text
        statusColor = color
        statusExpireTime = Date().addingTimeInterval(duration)
    }

    /// Public entry for callers that set status text directly (e.g. audio source switch).
    /// Ensures `statusExpireTime` is set so `tickStatus()` can clear it after `duration` seconds.
    func setTransientStatus(_ text: String, color: Color, duration: TimeInterval = 3.0) {
        setStatus(text, color: color, duration: duration)
    }

    private func handleStatus(_ status: String, colorKey: String?) {
        let color = colorFromString(colorKey)

        // Backend 标识:Nemotron。保留 Nemotron 判定以兼容历史 status 字符串。
        if status.contains("Nemotron") {
            asrBackend = "nemotron"
        }

        // Green "done" events update the backend but leave the orange
        // loading text to its natural expiry.
        if color == .green { return }
        setStatus(mapStatusText(status), color: color)
    }

    // MARK: - Hex parsing for customColor

    /// `#RRGGBB` / `#RRGGBBAA` / `RRGGBB` / `RRGGBBAA` → `Color`。
    /// 解析失败返回 nil（让 OverlayState.customColor 保持 nil，
    /// 渲染端 fallback 到 style.accent）。
    static func colorFromHex(_ hex: String) -> Color? {
        var s = hex.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.hasPrefix("#") { s.removeFirst() }
        // 不支持 #RGB / #RGBA 短形式——ColorPicker 给的是长形式，简化解析路径。
        guard s.count == 6 || s.count == 8 else { return nil }
        var v: UInt64 = 0
        guard Scanner(string: s).scanHexInt64(&v) else { return nil }
        if s.count == 6 {
            let r = Double((v >> 16) & 0xFF) / 255.0
            let g = Double((v >> 8) & 0xFF) / 255.0
            let b = Double(v & 0xFF) / 255.0
            return Color(red: r, green: g, blue: b)
        } else {
            let r = Double((v >> 24) & 0xFF) / 255.0
            let g = Double((v >> 16) & 0xFF) / 255.0
            let b = Double((v >> 8) & 0xFF) / 255.0
            let a = Double(v & 0xFF) / 255.0
            return Color(red: r, green: g, blue: b, opacity: a)
        }
    }

    /// `Color` → `#RRGGBB`（不含 alpha — ColorPicker 给的就是不透明的，
    /// 我们也不主动存 alpha）。失败时返回 nil。
    static func hexFromColor(_ color: Color) -> String? {
        // NSColor 转换在 macOS 上稳定；iOS 上 #if 可以换成 UIColor。
        let nsColor = NSColor(color).usingColorSpace(.deviceRGB)
        guard let c = nsColor else { return nil }
        let r = Int(round(c.redComponent * 255))
        let g = Int(round(c.greenComponent * 255))
        let b = Int(round(c.blueComponent * 255))
        return String(format: "#%02X%02X%02X", r, g, b)
    }

    /// 渲染端使用的颜色：自定义色优先，否则用预设 accent。
    var resolvedAccent: Color {
        style == .custom ? customColor ?? style.accent : style.accent
    }
}
