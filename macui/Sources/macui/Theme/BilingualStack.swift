import SwiftUI

/// 原文和译文共用同一对齐方式，短句和换行后的每一行都以字幕栏为准。
struct BilingualStack<Translation: View, Source: View>: View {
    @Environment(\.multilineTextAlignment) private var alignment
    let layout: BilingualLayout
    let spacing: CGFloat
    @ViewBuilder var translation: () -> Translation
    @ViewBuilder var source: () -> Source

    init(
        layout: BilingualLayout,
        spacing: CGFloat = 4,
        @ViewBuilder translation: @escaping () -> Translation,
        @ViewBuilder source: @escaping () -> Source
    ) {
        self.layout = layout
        self.spacing = spacing
        self.translation = translation
        self.source = source
    }

    var body: some View {
        VStack(alignment: alignment == .center ? .center : .leading, spacing: spacing) {
            switch layout {
            case .translationTop:
                translation()
                source()
            case .sourceTop:
                source()
                translation()
            }
        }
        .frame(maxWidth: .infinity, alignment: alignment == .center ? .center : .leading)
    }
}
