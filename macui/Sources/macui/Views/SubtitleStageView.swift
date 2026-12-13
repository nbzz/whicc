import SwiftUI

/// 只在窗口、字体或用户偏好改变时重新分配空间。先保正文，再分给原文、预览和历史。
struct CaptionLayout {
    let columnWidth: CGFloat
    let translationSize: CGFloat
    let sourceSize: CGFloat
    let translationLines: Int
    let sourceLines: Int
    let previewHeight: CGFloat
    let historyHeight: CGFloat
    let bodyHeight: CGFloat

    init(size: CGSize, translation: CGFloat, source: CGFloat, showSource: Bool,
         font: SubtitleFont = .rounded) {
        let width = max(1, size.width - 2 * Palette.subtitleHPadding)
        let inner = max(0, size.height - 2 * Palette.subtitleVPadding)
        // 即使鼠标移出也保留一行操作空间，标题栏按钮不挡字，移入时不挤动字幕。
        let room = max(0, inner - 30)
        let ratio = font.lineHeightRatio
        let preferred = min(translation, max(18, floor(width / 12)))
        var primary = min(preferred, max(12, floor(room / ratio)))
        var secondary = min(source, max(12, floor(width / 19)))
        let gap: CGFloat = 4
        // 矮窗允许双语字号同时缩小一档。再矮就只保留主行。
        let scale = min(1, (room - gap - 1) / ((primary + secondary) * ratio))
        if showSource && scale >= 0.76 && scale < 1 {
            primary = max(12, floor(primary * scale))
            secondary = max(9, floor(secondary * scale))
        }
        translationSize = primary
        sourceSize = secondary
        columnWidth = min(size.width, max(640, primary * 28 + 2 * Palette.subtitleHPadding))
        let line = ceil(primary * ratio)
        let sub = ceil(secondary * ratio)
        let bilingual = showSource && room >= line + sub + gap
        let sourceBlock = bilingual ? sub + gap : 0
        let narrow = width < primary * 20
        let desired = narrow ? 3 : 2
        let base = line * CGFloat(desired) + sourceBlock
        let peek = sub + 12
        previewHeight = bilingual && room >= base + peek ? peek : 0
        let free = room - previewHeight - sourceBlock
        let maxLines = min(5, desired + Int(max(0, room - base - peek - 75) / line))
        translationLines = max(1, min(maxLines, Int(free / line)))
        let extraSource = bilingual && free - CGFloat(translationLines) * line >= sub + (narrow ? 0 : 42)
        sourceLines = bilingual ? (extraSource ? 2 : 1) : 0
        bodyHeight = min(room, line * CGFloat(translationLines) + sourceBlock + (extraSource ? sub : 0))
        historyHeight = max(0, inner - bodyHeight - previewHeight)
    }

    func headerInset(width: CGFloat, controls: Bool) -> CGFloat {
        let trafficLights: CGFloat = width - columnWidth >= 2 * Palette.windowButtonsWidth ? 0 : 26
        return controls ? 30 : trafficLights
    }
}

struct SubtitleStageView: View {
    let captions: CaptionTimeline
    let controlsVisible: Bool
    let showSource: Bool
    let showHistory: Bool
    let bilingualLayout: BilingualLayout
    let layout: CaptionLayout
    let ink: CaptionInk
    let fontChoice: SubtitleFont
    let shadowStrong: Double
    let shadowSoft: Double
    let shadowStrongRadius: CGFloat
    let shadowSoftRadius: CGFloat
    /// 用户在 Settings 调节外观时 = true，字幕区显示双语样例作为视觉
    /// 参考；其他时候字幕区干净（即使没真实字幕也不显示占位）。
    let showIdlePreview: Bool
    @Environment(\.multilineTextAlignment) private var alignment
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        GeometryReader { geo in
            let inset = layout.headerInset(width: geo.size.width, controls: controlsVisible)
            let history = captions.archive
            let current = captions.current ?? (showIdlePreview ? Self.idlePreviewCaption() : nil)
            VStack(spacing: 0) {
                if showHistory && !history.isEmpty {
                    GeometryReader { remaining in
                        let available = remaining.size.height - inset - 12
                        if available >= 32 {
                            HistorySection(
                                history: history, ink: ink,
                                maxHeight: available, bilingualLayout: bilingualLayout,
                                showSource: showSource, srcFontSize: layout.sourceSize,
                                transFontSize: layout.translationSize, fontChoice: fontChoice
                            )
                            .equatable()
                            .padding(.top, inset)
                        }
                    }
                }
                if let current {
                    SubtitleCaption(
                        caption: current, ink: ink, showSource: showSource,
                        srcFontSize: layout.sourceSize, transFontSize: layout.translationSize,
                        bilingualLayout: bilingualLayout, fontChoice: fontChoice,
                        shadowStrong: shadowStrong, shadowSoft: shadowSoft,
                        shadowStrongRadius: shadowStrongRadius, shadowSoftRadius: shadowSoftRadius,
                        translationLines: layout.translationLines, sourceLines: layout.sourceLines
                    )
                    .equatable()
                    .id(current.id)
                    .transition(.opacity)
                    .fixedSize(horizontal: false, vertical: true)
                    .layoutPriority(1)
                    .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: current.id)
                    if layout.previewHeight > 0 {
                        Color.clear.overlay(alignment: alignment == .center ? .center : .leading) {
                            if let next = captions.preview, !next.sourceText.isEmpty {
                                DraftSubtitle(source: next.sourceText, srcFontSize: layout.sourceSize,
                                              ink: ink, fontChoice: fontChoice)
                                    .equatable()
                            }
                        }
                            .frame(height: layout.previewHeight)
                            .layoutPriority(1)
                    }
                }
            }
            .padding(.vertical, Palette.subtitleVPadding)
            .frame(maxWidth: layout.columnWidth)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
        }
    }

    static func idlePreviewCaption() -> OverlayCaption {
        OverlayCaption(
            id: "idle-preview",
            sourceText: "You can read the translation while the speaker is still talking.",
            translatedText: "说话的同时，你就能看到译文。",
            mode: "reset_full",
            translateMs: 0
        )
    }
}