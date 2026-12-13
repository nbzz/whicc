import SwiftUI

/// 顶栏保留阅读动作。字体、配色、位置和背景统一收进 Aa 面板。
struct HUDBar: View {
    @ObservedObject var state: OverlayState
    @ObservedObject var langConfig: LangConfig
    let width: CGFloat
    @Binding var appearanceOpen: Bool
    var onCycleAudio: () -> Void
    var onOpenSettings: () -> Void

    var body: some View {
        HStack(spacing: width < 460 ? 2 : 6) {
            if width < 460 {
                Button(action: state.toggleSourceVisibility) {
                    Image(systemName: state.showSource ? "text.bubble" : "doc.plaintext")
                        .frame(width: 26, height: 22)
                }
                .buttonStyle(.plain)
                .help(state.showSource ? "隐藏原文" : "显示原文")
                .accessibilityLabel(state.showSource ? "隐藏原文" : "显示原文")
            } else {
                SourceVisibilityButton(state: state)
                    .controlSize(.small)
                    .frame(width: 126)
            }
            Divider().frame(height: 14)
            Button(action: onCycleAudio) {
                Image(systemName: state.audioSource.icon)
                    .font(.system(size: 12))
                    .frame(width: 24, height: 22)
                    .overlay(alignment: .topTrailing) {
                        Circle().fill(state.statusText == nil ? Color.green : state.statusColor)
                            .frame(width: 5, height: 5)
                    }
            }
            .buttonStyle(.plain)
            .help("切换音频源")
            .accessibilityLabel("切换音频源")
            LanguageMenuButton(langConfig: langConfig)
            Button { appearanceOpen.toggle() } label: {
                Text(verbatim: "Aa")
                    .font(.system(size: 13, weight: .medium, design: .serif))
                    .frame(width: 26, height: 22)
            }
            .buttonStyle(.plain)
            .help("阅读与外观")
            .accessibilityLabel("阅读与外观")
            .popover(isPresented: $appearanceOpen, arrowEdge: .bottom) {
                quickAppearance
            }
            Button(action: state.beginReview) {
                Image(systemName: "clock.arrow.circlepath")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(Palette.textPrimary)
                    .frame(width: 18, height: 18)
            }
            .buttonStyle(.plain)
            .help("回看字幕")
            .accessibilityLabel("回看字幕")
            .disabled(state.reviewable.isEmpty)
            .hudControl()
            CopyButton(state: state)
            SettingsButton(action: onOpenSettings)
        }
        .frame(height: Palette.controlHeight)
    }

    var quickAppearance: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("阅读与外观").font(.headline)
                Spacer()
                FontPickerButton(state: state, langConfig: langConfig)
                Text((state.showSource ? state.transFontSize : state.reading.articleSize).formatted())
                    .monospacedDigit()
                FontSizeStepper(state: state)
            }
            HStack {
                Text("字幕颜色")
                Spacer()
                AccentSwatchGroup(style: $state.style)
            }
            Divider()
            ReadingControls(state: state, showMode: false)
            Divider()
            StatusChips(state: state, langConfig: langConfig, onCycleAudioSource: onCycleAudio)
                .lineLimit(1)
        }
        .padding(18)
        .frame(width: 324)
        .environment(\.colorScheme, .dark)
    }
}
