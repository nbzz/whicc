import SwiftUI

/// 浮窗和设置页共用同一模式选择器。
struct SourceVisibilityButton: View {
    @ObservedObject var state: OverlayState

    var body: some View {
        Picker("阅读方式", selection: $state.reading.mode) {
            Text("双语").tag(ReadingPreferences.Mode.bilingual)
            Text("译文").tag(ReadingPreferences.Mode.article)
        }
        .pickerStyle(.segmented)
        .labelsHidden()
        .help(state.showSource ? "隐藏原文" : "显示原文")
    }
}
