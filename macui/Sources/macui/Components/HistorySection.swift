import SwiftUI

/// History list above the committed caption. Uses macOS 26's
/// `ScrollPosition` to auto-pin the newest row to the bottom.
///
/// `Equatable` so SwiftUI can skip re-renders when none of the
/// inputs change. Without this gate, every unrelated state change
/// (window focus, hover, bg slider) would reflow the scroll view
/// and nudge individual rows 1-2px — visible as jitter and enough
/// to break drag-selections on the history rows themselves.
struct HistorySection: View, Equatable {
    let history: [OverlayCaption]
    let ink: CaptionInk
    let maxHeight: CGFloat
    let bilingualLayout: BilingualLayout
    let showSource: Bool
    let srcFontSize: CGFloat
    let transFontSize: CGFloat
    let fontChoice: SubtitleFont

    @State private var position = ScrollPosition(edge: .bottom)
    @State private var reading: [OverlayCaption]?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    static func == (lhs: HistorySection, rhs: HistorySection) -> Bool {
        lhs.history == rhs.history
            && lhs.ink == rhs.ink
            && lhs.maxHeight == rhs.maxHeight
            && lhs.bilingualLayout == rhs.bilingualLayout
            && lhs.showSource == rhs.showSource
            && lhs.srcFontSize == rhs.srcFontSize
            && lhs.transFontSize == rhs.transFontSize
            && lhs.fontChoice == rhs.fontChoice
    }

    var body: some View {
        let ratio = fontChoice.lineHeightRatio
        let pair = (max(14, transFontSize * 0.65) + max(12, srcFontSize * 0.75)) * ratio
        if reading == nil, maxHeight < max(100, pair * 2 + 30), let last = history.last {
            // 只放得下一句时不显示上一句残缺的半行。
            HistoryRow(
                caption: last, reviewing: false, compact: true, ink: ink,
                showSource: showSource && maxHeight >= pair + 12,
                srcFontSize: min(srcFontSize, (maxHeight - 8) / (0.75 * ratio)),
                transFontSize: min(transFontSize, (maxHeight - 8) / (0.65 * ratio)),
                bilingualLayout: bilingualLayout, fontChoice: fontChoice
            )
            .padding(.horizontal, Palette.subtitleHPadding)
            .frame(height: maxHeight, alignment: .bottomLeading)
        } else {
            scrollableHistory
        }
    }

    private var scrollableHistory: some View {
        let items = reading ?? history
        return ScrollView(.vertical) {
            LazyVStack(alignment: .leading, spacing: 4) {
                ForEach(items) { cap in
                    HistoryRow(
                        caption: cap,
                        reviewing: reading != nil,
                        ink: ink,
                        showSource: showSource,
                        srcFontSize: srcFontSize,
                        transFontSize: transFontSize,
                        bilingualLayout: bilingualLayout,
                        fontChoice: fontChoice
                    )
                }
            }
            .padding(.horizontal, Palette.subtitleHPadding)
            .padding(.vertical, 4)
        }
        .frame(height: maxHeight)
        .scrollIndicators(.hidden)
        .defaultScrollAnchor(.bottom)
        .scrollPosition($position, anchor: .bottom)
        .onScrollPhaseChange { _, phase, context in
            if phase == .interacting && reading == nil {
                reading = history
            } else if phase == .idle && reading != nil {
                let bounds = context.geometry
                if bounds.visibleRect.maxY >= bounds.contentSize.height - 5 {
                    followLive()
                }
            }
        }
        .onChange(of: history.last?.id) {
            if reading == nil { followLive() }
        }
        .overlay(alignment: .bottomTrailing) {
            if reading != nil {
                Button(action: followLive) {
                    Image(systemName: "arrow.down.to.line")
                        .font(.system(size: 12, weight: .semibold))
                        .padding(7)
                        .background(.regularMaterial, in: Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("回到实时字幕")
                .help("回到实时字幕")
                .padding(.trailing, 12)
            }
        }
        .mask(alignment: .bottom) {
            LinearGradient(
                stops: [.init(color: .clear, location: 0),
                        .init(color: .white, location: reading == nil ? min(0.4, 26 / maxHeight) : 0.02)],
                startPoint: .top, endPoint: .bottom
            )
        }
    }

    private func followLive() {
        reading = nil
        withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) {
            position.scrollTo(edge: .bottom)
        }
    }
}

struct HistoryRow: View, Equatable {
    let caption: OverlayCaption
    let reviewing: Bool
    var compact = false
    let ink: CaptionInk
    let showSource: Bool
    let srcFontSize: CGFloat
    let transFontSize: CGFloat
    let bilingualLayout: BilingualLayout
    let fontChoice: SubtitleFont

    static func == (lhs: HistoryRow, rhs: HistoryRow) -> Bool {
        lhs.caption == rhs.caption
            && lhs.reviewing == rhs.reviewing
            && lhs.compact == rhs.compact
            && lhs.ink == rhs.ink
            && lhs.showSource == rhs.showSource
            && lhs.srcFontSize == rhs.srcFontSize
            && lhs.transFontSize == rhs.transFontSize
            && lhs.bilingualLayout == rhs.bilingualLayout
            && lhs.fontChoice == rhs.fontChoice
    }

    var body: some View {
        let primaryColor = reviewing ? ink.primary : ink.history
        let secondaryColor = reviewing ? ink.secondary : ink.history

        BilingualStack(layout: bilingualLayout) {
            if !caption.translatedText.isEmpty {
                Text(caption.translatedText)
                    .font(fontChoice.font(size: max(14, transFontSize * 0.65), weight: .medium))
                    .foregroundColor(primaryColor)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineLimit(compact ? 1 : nil)
                    .truncationMode(.tail)
                    .textSelection(.enabled)
            }
        } source: {
            if caption.showsSource(showSource) {
                Text(caption.sourceText)
                    .font(fontChoice.font(size: max(12, srcFontSize * 0.75), weight: .regular))
                    .foregroundColor(secondaryColor)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineLimit(compact ? 1 : nil)
                    .truncationMode(.tail)
                    .textSelection(.enabled)
            }
        }
        .padding(.vertical, 3)
    }
}
/// 回看使用打开时的定稿快照。新句继续进入实时列表，选中的文字不会被挤走。
struct CaptionReview: View {
    let captions: [OverlayCaption]
    let ink: CaptionInk
    @ObservedObject var state: OverlayState

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                ViewThatFits(in: .horizontal) {
                    Label("回看字幕", systemImage: "clock.arrow.circlepath").fixedSize()
                    Image(systemName: "clock.arrow.circlepath").accessibilityLabel("回看字幕")
                }
                Spacer()
                Button(action: state.returnToLive) {
                    Label("回到实时字幕", systemImage: "arrow.down.to.line")
                }
                .layoutPriority(1)
                .keyboardShortcut(.cancelAction)
                .buttonStyle(.bordered)
            }
            .font(.callout.weight(.medium))
            .lineLimit(1)
            .padding(.leading, Palette.windowButtonsWidth)
            .padding(.trailing, 12)
            .padding(.vertical, 4)
            .frame(maxWidth: .infinity)
            .background(.black.opacity(0.78))
            .environment(\.colorScheme, .dark)

            ScrollView {
                if state.reading.mode == .article {
                    ArticleText(paragraphs: TranslationParagraph.make(captions, initialCount: state.reviewOffset), ink: ink,
                                font: state.fontChoice, size: state.reading.articleSize)
                        .padding(.vertical, 12)
                } else {
                    LazyVStack(spacing: 12) {
                        ForEach(captions) { caption in
                            HistoryRow(
                                caption: caption, reviewing: true,
                                ink: ink, showSource: state.showSource,
                                srcFontSize: state.srcFontSize * 1.15,
                                transFontSize: state.transFontSize * 1.15,
                                bilingualLayout: state.bilingualLayout, fontChoice: state.fontChoice
                            )
                        }
                    }
                    .frame(maxWidth: max(640, 32 * state.transFontSize))
                    .padding(.horizontal, 24)
                    .padding(.vertical, 10)
                }
            }
            .defaultScrollAnchor(.bottom)
            .defaultScrollAnchor(.top, for: .alignment)
            .clipped()
        }
    }
}
