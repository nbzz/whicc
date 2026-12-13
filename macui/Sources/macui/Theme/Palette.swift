import SwiftUI

/// Centralized tokens for layout, spacing, radius, and shadow.
enum Palette {
    // Window
    // 最窄档只保留常用操作，左侧给系统窗口按钮留位。
    static let minWindowWidth: CGFloat = 360
    static let minWindowHeight: CGFloat = 68
    // 首次启动能同时看到上一句、当前双语和下一句预览。
    static let defaultWindowHeight: CGFloat = 232
    static let windowButtonsWidth: CGFloat = 86

    // Backwards-compat aliases used in a few spots.
    static let minWidth: CGFloat = minWindowWidth
    static let minHeight: CGFloat = minWindowHeight

    // Padding
    static let hudHPadding: CGFloat = 12
    static let hudVPadding: CGFloat = 8
    static let subtitleHPadding: CGFloat = 16
    static let subtitleVPadding: CGFloat = 6

    // Radius
    static let hudCorner: CGFloat = 14
    static let controlCorner: CGFloat = 8

    // HUD control sizing
    static let controlHeight: CGFloat = 22

    // Shadow (for subtitle text legibility)
    static let textShadowRadius: CGFloat = 16
    static let textShadowSoftRadius: CGFloat = 4

    // Glass overlay tints
    static let plateBorder: Color = .white.opacity(0.12)
    static let plateInner: Color = .white.opacity(0.05)
    static let plateTint: Color = .black.opacity(0.46)
    static let plateShadow: Color = .black.opacity(0.30)

    // HUD text colors (always explicit white-tinted for guaranteed contrast)
    static let textPrimary: Color = .white.opacity(0.96)
    static let textSecondary: Color = .white.opacity(0.72)
    static let textTertiary: Color = .white.opacity(0.48)

    // Control fill (frosted background)
    static let controlFill: Color = .white.opacity(0.08)
    static let controlFillSubtle: Color = .white.opacity(0.04)
    static let controlSelected: Color = .white.opacity(0.18)
}

/// 只控制文字。背景完全由窗口绘制，透明时保留用户指定的字色。
struct CaptionInk: Equatable {
    let primary: Color
    let secondary: Color
    let history: Color
    let darkText: Bool

    init(accent: Color, opacity: CGFloat, custom: Bool, increasedContrast: Bool) {
        let rgb = NSColor(accent).usingColorSpace(.sRGB) ?? .white
        darkText = custom && Self.luminance(rgb) < 0.17
        if darkText {
            primary = accent
            secondary = Color(white: 0.18)
            history = Color(white: 0.27)
        } else {
            // 饱和蓝、紫和红在黑底上偏暗。保留色相，只提亮到可读范围。
            var adjusted = rgb
            let minimum: CGFloat = increasedContrast ? 0.63 : 0.43
            for _ in 0..<12 {
                if Self.luminance(adjusted) >= minimum { break }
                adjusted = adjusted.blended(withFraction: 0.10, of: .white) ?? .white
            }
            primary = opacity < 0.5 ? accent : Color(nsColor: adjusted)
            secondary = Color(white: increasedContrast ? 0.96 : 0.82)
            history = Color(white: increasedContrast ? 0.88 : 0.69)
        }
    }

    static func luminance(_ color: NSColor) -> CGFloat {
        func linear(_ value: CGFloat) -> CGFloat {
            value <= 0.04045 ? value / 12.92 : pow((value + 0.055) / 1.055, 2.4)
        }
        let rgb = color.usingColorSpace(.sRGB) ?? .white
        return 0.2126 * linear(rgb.redComponent) + 0.7152 * linear(rgb.greenComponent)
            + 0.0722 * linear(rgb.blueComponent)
    }
}
