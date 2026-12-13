import SwiftUI

/// 实时译文与定稿共用同一个文字视图，确认时只改变颜色。
///
/// Honors `bilingualLayout` so the user can flip between translation-top
/// and source-top without restarting. When `showSource` is off, the
/// secondary line is dropped entirely.
///
/// Conforms to `Equatable` so SwiftUI can skip re-renders when none
/// of the inputs change. This is critical for drag-select stability
/// — without it, every unrelated state change (window focus, hover,
/// bg slider) would re-flow the layout and nudge the text baseline
/// 1-2px under the user's mouse.
struct SubtitleCaption: View, Equatable {
    let caption: OverlayCaption
    let ink: CaptionInk
    let showSource: Bool
    let srcFontSize: CGFloat
    let transFontSize: CGFloat
    let bilingualLayout: BilingualLayout
    let fontChoice: SubtitleFont
    let shadowStrong: Double
    let shadowSoft: Double
    let shadowStrongRadius: CGFloat
    let shadowSoftRadius: CGFloat

    let translationLines: Int
    let sourceLines: Int

    var body: some View {
        BilingualStack(layout: bilingualLayout) {
            if !caption.translatedText.isEmpty {
                SubtitleText(
                    caption.translatedText,
                    font: fontChoice.font(size: transFontSize, weight: .bold),
                    color: ink.primary,
                    lineLimit: translationLines,
                    stablePrefix: caption.stableTranslation,
                    streaming: !caption.isFinal,
                    shadowStrong: ink.darkText ? 0 : shadowStrong,
                    shadowSoft: ink.darkText ? 0 : shadowSoft,
                    shadowStrongRadius: shadowStrongRadius,
                    shadowSoftRadius: shadowSoftRadius
                )
            }
        } source: {
            if caption.translatedText.isEmpty || (showSource && sourceLines > 0 && !caption.sourceText.isEmpty) {
                SubtitleText(
                    caption.sourceText,
                    font: fontChoice.font(size: caption.translatedText.isEmpty ? transFontSize : srcFontSize,
                                          weight: caption.translatedText.isEmpty ? .semibold : .regular),
                    color: caption.translatedText.isEmpty ? ink.primary : ink.secondary,
                    lineLimit: caption.translatedText.isEmpty ? translationLines : sourceLines,
                    streaming: caption.translatedText.isEmpty && !caption.isFinal,
                    shadowStrong: ink.darkText ? 0 : shadowStrong,
                    shadowSoft: ink.darkText ? 0 : shadowSoft,
                    shadowStrongRadius: shadowStrongRadius,
                    shadowSoftRadius: shadowSoftRadius
                )
            }
        }
        .padding(.horizontal, Palette.subtitleHPadding)
    }
}

// MARK: - Reusable subtitle line

/// One rendered subtitle line. The caller hands it a concrete
/// `Font` (built from `SubtitleFont`) so this view never has to
/// know which typeface the user picked.
struct SubtitleText: View {
    @Environment(\.multilineTextAlignment) private var alignment
    let text: String
    let font: Font
    let color: Color
    let lineLimit: Int
    let stablePrefix: String
    let streaming: Bool
    let shadowStrong: Double
    let shadowSoft: Double
    let shadowStrongRadius: CGFloat
    let shadowSoftRadius: CGFloat

    init(_ text: String,
         font: Font,
         color: Color,
         lineLimit: Int,
         stablePrefix: String = "",
         streaming: Bool = false,
         shadowStrong: Double,
         shadowSoft: Double,
         shadowStrongRadius: CGFloat = Palette.textShadowRadius,
         shadowSoftRadius: CGFloat = Palette.textShadowSoftRadius) {
        self.text = text
        self.stablePrefix = stablePrefix
        self.streaming = streaming
        self.font = font
        self.color = color
        self.lineLimit = lineLimit
        self.shadowStrong = shadowStrong
        self.shadowSoft = shadowSoft
        self.shadowStrongRadius = shadowStrongRadius
        self.shadowSoftRadius = shadowSoftRadius
    }

    private var line: Text {
        guard streaming else { return Text(verbatim: text).foregroundStyle(color) }
        let soft = color.opacity(0.88)
        guard !stablePrefix.isEmpty, text.hasPrefix(stablePrefix) else {
            return Text(verbatim: text).foregroundStyle(soft)
        }
        let confirmed = Text(verbatim: stablePrefix).foregroundStyle(color)
        let tail = Text(verbatim: String(text.dropFirst(stablePrefix.count))).foregroundStyle(soft)
        return Text("\(confirmed)\(tail)")
    }

    var body: some View {
        Group {
            if lineLimit == 1 {
                line.lineLimit(1).truncationMode(.head)
            } else {
                // 多行 .head 只截最后一行，会跳过中间的话。按真实字体量出行高，
                // 再从底部显示连续的最近几行，保留完整文本供选择。
                line.lineLimit(lineLimit)
                    .hidden()
                    .accessibilityHidden(true)
                    .overlay(alignment: alignment == .center ? .bottom : .bottomLeading) {
                        line.fixedSize(horizontal: false, vertical: true)
                    }
                    .clipped()
                    .contentShape(Rectangle())
            }
        }
            .font(font)
            .textSelection(.enabled)
            .shadow(color: .black.opacity(shadowStrong),
                    radius: shadowStrongRadius, x: 0, y: 6)
            .shadow(color: .black.opacity(shadowSoft),
                    radius: shadowSoftRadius, x: 0, y: 1)
    }
}