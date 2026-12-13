import SwiftUI

struct OpacitySlider: View {
    @ObservedObject var state: OverlayState

    var body: some View {
        HStack(spacing: 10) {
            Slider(value: $state.bgOpacity, in: 0...1)
                .accessibilityLabel("背景不透明度")
            Text(state.bgOpacity, format: .percent.precision(.fractionLength(0)))
                .monospacedDigit()
                .frame(width: 45, alignment: .trailing)
        }
    }
}

/// 同一个入口调整窗口位置、背景和阅读模式，设置页和快捷面板同步。
struct ReadingControls: View {
    @ObservedObject var state: OverlayState
    var showMode = true

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if showMode {
                HStack {
                    Text("阅读方式")
                    Spacer()
                    SourceVisibilityButton(state: state).frame(width: 164, alignment: .trailing)
                }
            }
            HStack {
                Text("浮窗位置")
                Spacer()
                Picker("浮窗位置", selection: $state.reading.placement) {
                    Text("右上角").tag(ReadingPreferences.Placement.corner)
                    Text("底部").tag(ReadingPreferences.Placement.bottom)
                }
                .labelsHidden()
                .pickerStyle(.segmented)
                .frame(width: 164, alignment: .trailing)
            }
            if state.showSource {
                HStack {
                    Text("双语顺序")
                    Spacer()
                    Picker("双语顺序", selection: $state.reading.order) {
                        Text("译文在上").tag(BilingualLayout.translationTop)
                        Text("原文在上").tag(BilingualLayout.sourceTop)
                    }
                    .labelsHidden()
                    .frame(width: 164, alignment: .trailing)
                }
                HStack {
                    Text("字幕对齐")
                    Spacer()
                    Picker("字幕对齐", selection: $state.reading.alignment) {
                        Text("左对齐").tag(ReadingPreferences.Alignment.left)
                        Text("居中").tag(ReadingPreferences.Alignment.center)
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .frame(width: 164, alignment: .trailing)
                }
            }
            Divider()
            HStack {
                Text("背景不透明度")
                Spacer()
                Button(state.bgOpacity == 0 ? "恢复背景" : "只留文字", action: state.toggleBackground)
                    .buttonStyle(.link)
            }
            OpacitySlider(state: state)
        }
        .onChange(of: state.reading) { state.pingIdlePreview() }
        .onChange(of: state.bgOpacity) { state.pingIdlePreview() }
    }
}
