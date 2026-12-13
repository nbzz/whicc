import AppKit
import Combine
import SwiftUI

/// Owns the `SubtitlePanel`, its background layer, hover tracker, and
/// the key-window observers. The actual subtitle UI is hosted via an
/// `NSHostingView` whose root is `ContentView`.
@MainActor
final class OverlayWindowController: NSObject {

    let state: OverlayState
    let langConfig: LangConfig
    let glossaryState: GlossaryState
    let eventAgentState: EventAgentState
    let modelState: ModelState

    /// Called when the user clicks the settings icon in the HUD.
    var onOpenSettings: (() -> Void)?

    private(set) var panel: SubtitlePanel?
    private var observers = Set<AnyCancellable>()

    init(state: OverlayState,
         langConfig: LangConfig,
         glossaryState: GlossaryState,
         eventAgentState: EventAgentState,
         modelState: ModelState) {
        self.state = state
        self.langConfig = langConfig
        self.glossaryState = glossaryState
        self.eventAgentState = eventAgentState
        self.modelState = modelState
    }

    // MARK: - Show / Close

    func show(using config: OverlayConfig) throws {
        let screen = try resolveScreen()
        let rect = Self.overlayRect(config: config, visible: screen.visibleFrame, fontSize: state.transFontSize,
                                    placement: state.reading.placement)

        let panel = makePanel(rect: rect)
        let host = NSHostingView(
            rootView: ContentView(
                state: state,
                langConfig: langConfig,
                glossaryState: glossaryState,
                eventAgent: eventAgentState,
                onOpenSettings: { [weak self] in self?.onOpenSettings?() },
                onHoverChanged: { [weak self] inside in
                    guard let self else { return }
                    // Wrap the visibility change in withAnimation so
                    // HUDView's .transition(.opacity) actually fires
                    // (SwiftUI only animates transitions inside an
                    // animation context). Without this the HUD would
                    // pop in/out instantly, which feels jarring and
                    // also makes the subtitle baseline twitch under
                    // the user's mouse during drag-select.
                    withAnimation(.easeOut(duration: 0.18)) {
                        self.state.isChromeVisible = inside
                    }
                }
            )
        )
        // 标题栏透明，工具栏和字幕统一按整个窗口尺寸排版。
        host.safeAreaRegions = []
        host.frame = NSRect(origin: .zero, size: rect.size)
        host.autoresizingMask = [.width, .height]
        panel.contentView = host

        installKeyWindowObservers(for: panel)

        func paint(_ panel: NSPanel, _ state: OverlayState) {
            panel.backgroundColor = state.panelColor
            panel.hasShadow = state.bgOpacity > 0
            for button: NSWindow.ButtonType in [.closeButton, .miniaturizeButton, .zoomButton] {
                panel.standardWindowButton(button)?.isHidden = state.bgOpacity == 0 && !state.isChromeVisible
            }
        }
        paint(panel, state)
        Publishers.CombineLatest4(state.$bgOpacity, state.$style, state.$customColor, state.$isChromeVisible)
            .receive(on: DispatchQueue.main)
            .sink { [weak panel, weak state] _ in
                if let panel, let state { paint(panel, state) }
            }.store(in: &observers)

        // 仅切换停靠位置时移动窗口。调整字号或切换阅读模式保留手动尺寸。
        state.$reading.map(\.placement).removeDuplicates().dropFirst()
            .sink { [weak panel, weak state] placement in
                guard let panel, let state, let visible = panel.screen?.visibleFrame else { return }
                let frame = Self.overlayRect(config: .defaults, visible: visible,
                                             fontSize: state.transFontSize, placement: placement)
                panel.setFrame(frame, display: true)
            }.store(in: &observers)

        self.panel = panel
        panel.orderFrontRegardless()
        panel.makeKey()
    }

    func close() {
        langConfig.flushPendingChanges()
        observers.removeAll()
        panel?.close()
        panel = nil
    }

    // MARK: - Setup helpers

    private func resolveScreen() throws -> NSScreen {
        // Prefer the screen that physically contains the (0, 0) point.
        // That's the built-in laptop display when one is connected;
        // macOS coordinates are global across all screens, and the
        // built-in is always the one that includes the menu bar at
        // the origin. Using NSScreen.main (the one with keyboard
        // focus) here made the panel pop up on the wrong screen when
        // the user had an external 4K display connected — focus started
        // on the laptop, the main screen then shifted to the 4K,
        // and the panel landed off-screen at negative Y because
        // the rect was computed from a different screen's
        // visibleFrame than the one we ended up on.
        let origin = NSPoint.zero
        if let primary = NSScreen.screens.first(where: { $0.frame.contains(origin) }) {
            return primary
        }
        if let main = NSScreen.main { return main }
        if let first = NSScreen.screens.first { return first }
        throw OverlayWindowError.noScreenAvailable
    }

    static func overlayRect(config: OverlayConfig, visible: NSRect, fontSize: CGFloat,
                            placement: ReadingPreferences.Placement = .corner) -> NSRect {
        if placement == .corner && !config.explicitGeometry {
            let gutter = min(18, max(0, (visible.width - Palette.minWidth) / 2),
                             max(0, (visible.height - Palette.minHeight) / 2))
            let width = min(visible.width - 2 * gutter, max(460, min(540, visible.width * 0.34)))
            let height = min(visible.height - 2 * gutter, max(264, min(560, visible.height * 0.49)))
            return NSRect(x: visible.maxX - width - gutter, y: visible.maxY - height - gutter,
                          width: width, height: height).integral
        }

        let width = min(visible.width, max(Palette.minWidth, visible.width * config.wPct / 100))
        // 小屏留出视频画面，大字号给双语多留一行。显式 --h 优先。
        let preferred = Palette.defaultWindowHeight + max(0, fontSize - 32) * 3
        let autoHeight = min(preferred, max(156, visible.height * 0.30))
        let requested = config.hPct.map { visible.height * $0 / 100 } ?? autoHeight
        let height = min(visible.height, max(Palette.minHeight, requested))
        let x = min(visible.maxX - width, visible.minX + visible.width * config.xPct / 100)
        let y = min(visible.maxY - height, visible.minY + visible.height * config.yPct / 100)
        return NSRect(x: x, y: y, width: width, height: height)
    }

    private func makePanel(rect: NSRect) -> SubtitlePanel {
        let panel = SubtitlePanel(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable,
                        .nonactivatingPanel, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        panel.title = ""
        panel.titlebarAppearsTransparent = true
        panel.titleVisibility = .hidden
        panel.titlebarSeparatorStyle = .none

        panel.isFloatingPanel = true
        panel.tabbingMode = .disallowed
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.level = .statusBar
        panel.collectionBehavior = [.fullScreenAuxiliary, .ignoresCycle, .canJoinAllSpaces]
        // Don't enable `isMovableByWindowBackground` — it would intercept
        // every mouseDown, including HUD sliders, as a window-drag gesture.
        // The panel's standard title bar (which we hide visually) still
        // accepts Cmd+drag, and users can grab the corner to resize.
        panel.isMovableByWindowBackground = false
        panel.minSize = NSSize(width: Palette.minWidth, height: Palette.minHeight)
        // `panel.minSize` is *advisory* on some macOS 26 resize paths,
        // so install a hard clamp in `windowWillResize`. The clamp
        // returns a corrected size; AppKit keeps the existing
        // origin (i.e. the edge the user grabbed), so there's no
        // y-axis jump.
        panel.resizeClamp = { [weak panel] proposed in
            guard panel != nil else { return proposed }
            let minSize = NSSize(
                width: Palette.minWindowWidth,
                height: Palette.minWindowHeight
            )
            return NSSize(
                width: max(proposed.width, minSize.width),
                height: max(proposed.height, minSize.height)
            )
        }
        // When the user clicks the red close button (or macOS routes ⌘W
        // to windowWillClose on the panel), AppKit fires windowWillClose
        // on the panel — but NOT applicationWillTerminate. Trigger
        // NSApp.terminate(nil) explicitly so applicationWillTerminate
        // fires and runs the full cleanup chain (watcher.stop,
        // BackendShutdown.terminateLocalBackend). Without this hook
        // the user-visible effect of ⌘W would be: backend dies but
        // the overlay process keeps running (and ⌘Q would be needed
        // to actually exit). Hook here so every exit path terminates
        // the process, not just ⌘Q.
        panel.onWillClose = {
            NSApp.terminate(nil)
        }
        return panel
    }

    private func installKeyWindowObservers(for panel: NSPanel) {
        NotificationCenter.default.addObserver(
            forName: NSWindow.didBecomeKeyNotification,
            object: panel, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                // Same reason as the hover handler: wrap in
                // withAnimation so the HUD's transition fires
                // smoothly instead of popping, which would shift the
                // subtitle baseline by 1-2 pixels and break an
                // in-progress drag-select.
                withAnimation(.easeOut(duration: 0.18)) {
                    self?.state.isWindowActive = true
                }
            }
        }
        NotificationCenter.default.addObserver(
            forName: NSWindow.didResignKeyNotification,
            object: panel, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                withAnimation(.easeOut(duration: 0.18)) {
                    self?.state.isWindowActive = false
                }
            }
        }
        // (No didResize clamp here: `panel.minSize` already blocks the
        // window from being resized below the floor. Re-clamping inside
        // the resize loop caused a y-axis jump because we were forcing
        // the bottom-anchor (`frame.maxY - newSize.height`) on every
        // didResize, which fought with AppKit's own resize logic when
        // the user dragged the top edge. AppKit's enforcement is good
        // enough on macOS 26.)
    }
}

// MARK: - Errors

enum OverlayWindowError: LocalizedError {
    case noScreenAvailable
    case frameViewUnavailable

    var errorDescription: String? {
        switch self {
        case .noScreenAvailable:    return "No screen available for overlay window."
        case .frameViewUnavailable: return "Failed to access NSWindow frame view."
        }
    }
}
