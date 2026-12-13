import SwiftUI

/// Accent swatch group. The HUD only offers the
/// presets — the `.custom` case (full color picker) is a Settings-only
/// affordance because the HUD has no place to render a `ColorPicker`.
struct AccentSwatchGroup: View {
    @Binding var style: OverlayStyle

    /// All non-custom presets. `OverlayStyle.allCases` also includes
    /// `.custom` for the Settings pane to enumerate, but the HUD
    /// skips it so a HUD-only user can never accidentally land on
    /// "custom" without a way to pick a color.
    private var presets: [OverlayStyle] {
        OverlayStyle.allCases.filter { $0 != .custom }
    }

    var body: some View {
        HStack(spacing: 1) {
            ForEach(presets) { candidate in
                Button {
                    withAnimation(.spring(response: 0.28, dampingFraction: 0.86)) {
                        style = candidate
                    }
                } label: {
                    Circle()
                        .fill(candidate.accent)
                        .frame(width: 11, height: 11)
                        .overlay {
                            if style == candidate {
                                Circle().stroke(.white, lineWidth: 1.4).padding(-2.5)
                            }
                        }
                        .frame(width: 17, height: 20)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .help(candidate.label)
                .accessibilityLabel(candidate.label)
                .accessibilityAddTraits(style == candidate ? .isSelected : [])
            }
        }
        .padding(.horizontal, 6)
        .frame(height: Palette.controlHeight)
        .background(Capsule().fill(Palette.controlFill))
    }
}
