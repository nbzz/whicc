import SwiftUI

/// 阅读时只显示文字。鼠标移入后，顶栏提供模式切换和常用动作。
struct HUDView: View {
    @ObservedObject var state: OverlayState
    @ObservedObject var langConfig: LangConfig
    let width: CGFloat
    @State private var appearanceOpen = false
    var onOpenSettings: () -> Void

    /// 切换音频采集源: 写 lang_config.json + 发 SIGHUP 给 whicc.py
    /// 触发热切换。SIGHUP 期间 statusText 切到 "切换音频源…"(橙色
    /// 指示), 等 whicc.py 写回 status 状态或下一次 ASR partial
    /// 到达时橙色自然消失。
    private func cycleAudioSource() {
        let next: AudioSource = (state.audioSource == .system) ? .mic : .system
        state.audioSource = next
        langConfig.setAudioSource(next.rawValue)
        state.setTransientStatus("切换音频源…", color: .orange)
        // SIGHUP whicc.py
        BackendShutdown.signalWhiccForAudioSwitch()
    }

    var body: some View {
        if state.controlsVisible || appearanceOpen {
            HUDBar(state: state, langConfig: langConfig, width: width,
                   appearanceOpen: $appearanceOpen, onCycleAudio: cycleAudioSource,
                   onOpenSettings: onOpenSettings)
                .padding(.horizontal, 6)
                .frame(height: 30)
                .background(Color(white: 0.09).opacity(0.97), in: RoundedRectangle(cornerRadius: 9))
                .environment(\.colorScheme, .dark)
                .padding(.leading, width < 680 ? Palette.windowButtonsWidth : 8)
                .padding(.trailing, 8)
                .padding(.top, 2)
                .frame(maxWidth: .infinity, alignment: .top)
                .transition(.opacity)
        }
    }
}
