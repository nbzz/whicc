import SwiftUI

/// 保持句子的时间顺序。段落只在已完成的句子后换行，草稿增长不改变段首。
struct TranslationParagraph: Identifiable, Equatable {
    let id: String
    var text = ""
    var pending = ""
    static let sentencesPerParagraph = 3
    private var sentences = 0

    static func make(_ captions: [OverlayCaption], initialCount: Int = 0) -> [Self] {
        var paragraphs: [Self] = []
        for row in captions {
            let value = row.translatedText.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !value.isEmpty else { continue }
            if paragraphs.last?.canAppend != true {
                paragraphs.append(Self(id: row.id, sentences: paragraphs.isEmpty ? initialCount : 0))
            }
            paragraphs[paragraphs.count - 1].append(value, row: row)
        }
        return paragraphs
    }

    private var canAppend: Bool { pending.isEmpty && sentences < Self.sentencesPerParagraph }

    private mutating func append(_ value: String, row: OverlayCaption) {
        if let end = text.last, let first = value.first,
           !end.isWhitespace, !isCompactScript(end), !isCompactScript(first),
           !",.!?;:)]”»".contains(first) {
            text.append(" ")
        }
        let prefix = row.stableTranslation
        if row.isFinal {
            text += value
        } else if !prefix.isEmpty && value.hasPrefix(prefix) {
            text += prefix
            pending = String(value.dropFirst(prefix.count))
        } else {
            pending = value
        }
        sentences += 1
    }

    private func isCompactScript(_ character: Character) -> Bool {
        guard let code = character.unicodeScalars.first?.value else { return false }
        return (0x3000...0x30FF).contains(code) || (0x3400...0x9FFF).contains(code)
            || (0xFF01...0xFF65).contains(code) || (0x20000...0x323AF).contains(code)
    }
}

struct ArticleText: View {
    let paragraphs: [TranslationParagraph]
    let ink: CaptionInk
    let font: SubtitleFont
    let size: CGFloat

    var body: some View {
        VStack(alignment: .leading, spacing: size * 0.8) {
            ForEach(paragraphs) { paragraph in
                let body = Text(verbatim: paragraph.text).foregroundStyle(ink.primary)
                let tail = Text(verbatim: paragraph.pending).foregroundStyle(ink.primary.opacity(0.72))
                Text("\(body)\(tail)")
                    .font(font.font(size: size, weight: .regular))
                    .lineSpacing(size * 0.34)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(maxWidth: size * 32, alignment: .leading)
        .padding(.horizontal, 20)
        .frame(maxWidth: .infinity)
    }
}

struct TranslationArticle: View {
    @ObservedObject var state: OverlayState
    let ink: CaptionInk
    let translationEnabled: Bool
    @State private var position = ScrollPosition(edge: .bottom)
    @State private var snapshot: [TranslationParagraph]?
    @State private var clippedTop = false

    var body: some View {
        let content = snapshot ?? TranslationParagraph.make(state.captions.rows, initialCount: state.captions.articleOffset)
        GeometryReader { geo in
            let size = min(state.reading.articleSize, max(14, floor((geo.size.height - 4) / 1.4)))
            if content.isEmpty {
                if state.showIdlePreview {
                    ArticleText(paragraphs: TranslationParagraph.make([SubtitleStageView.idlePreviewCaption()]),
                                ink: ink, font: state.fontChoice, size: size)
                } else {
                    Text(translationEnabled ? "等待译文…" : "翻译未开启，可切回双语查看原文")
                        .foregroundStyle(ink.secondary)
                        .font(.callout)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            } else {
                ScrollView {
                    ArticleText(paragraphs: content, ink: ink, font: state.fontChoice, size: size)
                        .padding(.vertical, geo.size.height < 116 ? 2 : 12)
                }
                .scrollIndicators(.hidden)
                .defaultScrollAnchor(.bottom)
                .defaultScrollAnchor(.top, for: .alignment)
                .scrollPosition($position, anchor: .bottom)
                .onScrollGeometryChange(for: Bool.self) { $0.visibleRect.minY > 2 } action: { _, value in
                    clippedTop = value
                }
                .mask {
                    if clippedTop && geo.size.height > 90 {
                        LinearGradient(stops: [.init(color: .clear, location: 8 / geo.size.height),
                                               .init(color: .white, location: 24 / geo.size.height)],
                                       startPoint: .top, endPoint: .bottom)
                    } else {
                        Color.white
                    }
                }
                .onScrollGeometryChange(for: CGFloat.self) { $0.contentSize.height } action: { _, _ in
                    if snapshot == nil { position.scrollTo(edge: .bottom) }
                }
                .onScrollPhaseChange { _, phase, context in
                    if phase == .interacting && snapshot == nil {
                        snapshot = content
                    } else if phase == .idle, snapshot != nil,
                              context.geometry.visibleRect.maxY >= context.geometry.contentSize.height - 4 {
                        follow()
                    }
                }
                .overlay(alignment: .bottomTrailing) {
                    if snapshot != nil {
                        Button(action: follow) {
                            Label("回到实时字幕", systemImage: "arrow.down.to.line")
                        }
                        .buttonStyle(.borderedProminent)
                        .padding(10)
                    }
                }
            }
        }
        .padding(.top, 32)
        .padding(.bottom, 4)
    }

    private func follow() {
        snapshot = nil
        position.scrollTo(edge: .bottom)
    }
}
