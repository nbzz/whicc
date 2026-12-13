import SwiftUI

/// 只预览下一句原文，当前句的译文一直在正文位置更新。
struct DraftSubtitle: View, Equatable {
    let source: String
    let srcFontSize: CGFloat
    let ink: CaptionInk
    let fontChoice: SubtitleFont

    var body: some View {
        HStack(spacing: 7) {
            Circle()
                .fill(ink.primary)
                .frame(width: 4, height: 4)
                .accessibilityHidden(true)
            Text(verbatim: source)
                .font(fontChoice.font(size: srcFontSize * 0.94, weight: .regular))
                .foregroundStyle(ink.secondary)
                .lineLimit(1)
                .truncationMode(.head)
                .textSelection(.enabled)
        }
        .padding(.horizontal, Palette.subtitleHPadding)
    }
}
