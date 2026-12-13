import SwiftUI

/// The root view hosted inside `NSHostingView` for the floating panel.
/// Wires the subtitle stage, the top HUD, and a periodic status-expiry
/// ticker.
struct ContentView: View {
    @ObservedObject var state: OverlayState
    @ObservedObject var langConfig: LangConfig
    @ObservedObject var glossaryState: GlossaryState
    @ObservedObject var eventAgent: EventAgentState
    var onOpenSettings: () -> Void
    var onHoverChanged: (Bool) -> Void

    @Environment(\.colorSchemeContrast) private var contrast
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    var body: some View {
        GeometryReader { geo in
            let layout = CaptionLayout(
                size: geo.size, translation: state.transFontSize, source: state.srcFontSize,
                showSource: state.showSource && (langConfig.translationEnabled || state.showIdlePreview
                    || state.captions.current?.translatedText.isEmpty == false),
                font: state.fontChoice
            )
            let ink = CaptionInk(accent: state.resolvedAccent, opacity: state.bgOpacity,
                                 custom: state.style == .custom,
                                 increasedContrast: contrast == .increased || reduceTransparency)
            ZStack(alignment: .top) {
                if let review = state.review {
                    CaptionReview(captions: review, ink: ink, state: state)
                } else if state.reading.mode == .article {
                    TranslationArticle(state: state, ink: ink, translationEnabled: langConfig.translationEnabled)
                } else {
                    SubtitleStageView(
                        captions: state.captions,
                        controlsVisible: state.controlsVisible,
                        showSource: state.showSource,
                        showHistory: state.showHistory,
                        bilingualLayout: state.bilingualLayout,
                        layout: layout, ink: ink,
                        fontChoice: state.fontChoice,
                        shadowStrong: state.bgOpacity == 0 ? 0 : state.strongShadowOpacity,
                        shadowSoft: state.bgOpacity == 0 ? 0 : state.softShadowOpacity,
                        shadowStrongRadius: state.strongShadowRadius,
                        shadowSoftRadius: state.softShadowRadius,
                        showIdlePreview: state.showIdlePreview
                    )
                }
            }
            .multilineTextAlignment(state.reading.textAlignment)
            // Startup banner and HUD both float on top of the subtitle area
            // instead of sitting in the ZStack. That way neither
            // participates in the subtitle's layout pass — the
            // committed baseline stays put while the banner fades or
            // the HUD mounts/unmounts. Critical for drag-select
            // reliability, which breaks if the layout shifts 1-2px
            // under the user's mouse.
            //
            // Mount order matters: the banner overlay is installed
            // LAST, so it draws on top of the HUD. Startup banner is
            // a transient boot-time notification; letting it cover
            // the HUD is fine (the banner auto-dismisses when the
            // first real subtitle arrives).
            .overlay(alignment: .top) {
                HUDView(
                    state: state,
                    langConfig: langConfig,
                    width: geo.size.width,
                    onOpenSettings: onOpenSettings
                )
            }
            .overlay(alignment: .top) {
                if let notice = state.notice, state.review == nil && !state.controlsVisible {
                    Text(verbatim: notice)
                        .font(.callout)
                        .lineLimit(1)
                        .foregroundStyle(.white)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 6)
                        .background(.black.opacity(0.85), in: Capsule())
                        .padding(.leading, Palette.windowButtonsWidth)
                        .allowsHitTesting(false)
                } else if state.startupBannerVisible, let summary = state.startupSummary {
                    StartupBanner(
                        summary: summary,
                        onDismiss: { state.dismissStartupBanner(animated: true) }
                    )
                    .environment(\.colorScheme, .dark)
                    .padding(.leading, Palette.windowButtonsWidth)
                    .frame(maxWidth: .infinity, alignment: .top)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            // SwiftUI-native hover. Avoids inserting a custom NSView into
            // the NSPanel's view tree (which AppKit 26 now flags as
            // "unknown subview").
            .onHover(perform: onHoverChanged)
        }
        // Status banner expires itself; we just tick it.
        .onReceive(Timer.publish(every: 0.5, on: .main, in: .common).autoconnect()) { _ in
            state.tickStatus()
            state.tickIdlePreview()  // 5s 过期检查 showIdlePreview
        }
    }
}